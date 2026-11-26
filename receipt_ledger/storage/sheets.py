"""구글시트 저장부 — 원장 기록, 팀/개인 미러 시트, 팀장 체크 역동기화.

시트 구조 (기획서 §04):
  원장 스프레드시트(관리자 전용): 원장 / 입금 / 팀현황 / 월별요약 / 설정
  팀 시트(팀장 공유):   청구내역(상태·지급일 편집 가능) + 요약(잔액)
  개인 시트(본인 공유): 청구내역(읽기 전용 미러)
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from googleapiclient.errors import HttpError

from ..config import CategoryConfig
from ..models import ITEM_HEADER, LEDGER_HEADER, LedgerEntry, Status
from .google_io import GoogleClients

log = logging.getLogger(__name__)

TAB_LEDGER = "원장"
TAB_DEPOSITS = "입금"
TAB_TEAMS = "팀현황"
TAB_MONTHLY = "월별요약"
TAB_SETTINGS = "설정"
TAB_ITEMS = "품목상세"  # 영수증 품목을 행 단위로 펼쳐 담는 탭 (models.py 의 ITEM_HEADER)
TAB_CLAIMS = "청구내역"
TAB_SUMMARY = "요약"

DEPOSIT_HEADER = ["날짜", "팀", "납부자", "금액", "비고"]
SETTINGS_HEADER = [
    "팀",
    "팀장이름",
    "팀장이메일",
    "",
    "원래이름",
    "통합이름",
    "",
    "구성원이름",
    "구성원이메일",
]
# v0.7.0: 카테고리 목록·키워드 규칙도 설정 탭에서 관리한다 (K열, M~N열).
# 시트에서 고치면 다음 영수증부터 바로 반영된다 (프로그램 재시작 불필요).
CATEGORY_SETTINGS_HEADER = ["", "카테고리", "", "키워드", "→ 카테고리"]  # J1:N1
_SETTINGS_LAST_COL = "N"

# 원장 열 위치 (0-기준) — LEDGER_HEADER 와 일치
COL_ID, COL_TEAM, COL_UPLOADER = 0, 1, 2
COL_MERCHANT = 4
COL_AMOUNT, COL_LINK, COL_STATUS, COL_PAID_AT = 6, 8, 9, 10
COL_NOTE, COL_ITEMS = 11, 12
COL_CATEGORY = LEDGER_HEADER.index("카테고리")  # R열 (0-기준 17)

# 원장의 마지막 열 문자 (예: 17열이면 "Q") — 헤더에 열을 추가하면 자동으로 늘어난다.
LAST_COL = chr(ord("A") + len(LEDGER_HEADER) - 1)

# 팀장이 팀 시트에서 바꿀 수 있는 상태 전이만 원장에 반영한다.
_LEADER_TRANSITIONS = {
    (Status.PENDING_PAYMENT.value, Status.PAID.value),
    (Status.PENDING_PAYMENT.value, Status.REJECTED.value),
}


@dataclass
class Settings:
    """원장의 '설정' 탭 내용."""

    team_leaders: dict[str, str] = field(default_factory=dict)  # 팀 → 팀장 이메일
    aliases: dict[str, str] = field(default_factory=dict)  # 원래이름 → 통합이름
    member_emails: dict[str, str] = field(default_factory=dict)  # 이름 → 이메일
    category_labels: list[str] = field(default_factory=list)  # K열 — 비어 있으면 config.yaml 사용
    category_rules: dict[str, str] = field(default_factory=dict)  # M→N열, 적힌 순서 유지

    def canonical(self, name: str) -> str:
        return self.aliases.get(name, name)


def effective_categories(base: CategoryConfig, settings: Settings | None) -> CategoryConfig:
    """실제로 쓸 분류 설정 — 설정 탭에 목록이 있으면 그것이, 없으면 config.yaml 이 쓰인다.

    목록에 없는 카테고리를 가리키는 규칙은 버린다 (오타로 새 분류가 생기는 것을 막음).
    """
    if not settings or not settings.category_labels:
        return base
    labels = settings.category_labels
    bad = {k: v for k, v in settings.category_rules.items() if v not in labels}
    if bad:
        log.warning(
            "설정 탭 규칙 중 카테고리 목록에 없는 값을 가리키는 %d개는 무시합니다: %s",
            len(bad),
            ", ".join(f"{k}→{v}" for k, v in list(bad.items())[:5]),
        )
    rules = {k: v for k, v in settings.category_rules.items() if v in labels}
    return CategoryConfig(labels=list(labels), rules=rules)


class LedgerSheet:
    """원장 스프레드시트 조작."""

    def __init__(self, clients: GoogleClients, spreadsheet_id: str) -> None:
        self._c = clients
        self._id = spreadsheet_id

    # ---------- 구조 ----------
    def ensure_structure(self) -> None:
        """탭·헤더가 없으면 만들고, 요약 수식은 항상 다시 심는다.

        수식은 INDIRECT 로 참조한다 — 원장에 행이 삽입될 때 구글시트가
        보통 참조(B2:B)를 함께 밀어버려 데이터를 건너뛰는 문제를 막는다.
        수식 셀은 프로그램 소유이므로 매번 덮어써도 안전하며, 밀렸던
        수식도 init 재실행으로 치유된다.
        """
        existing = self._tab_titles()
        wanted = [TAB_LEDGER, TAB_DEPOSITS, TAB_TEAMS, TAB_MONTHLY, TAB_SETTINGS, TAB_ITEMS]
        to_add = [t for t in wanted if t not in existing]
        if to_add:
            self._batch_add_tabs(self._id, to_add)
        # 원장 헤더는 항상 다시 쓴다 (멱등) — 버전업으로 열이 추가되면
        # (예: v0.5.0 의 영수증종류~카드사) 기존 시트도 스스로 확장된다.
        self._write(f"{TAB_LEDGER}!A1", [LEDGER_HEADER])
        if TAB_DEPOSITS in to_add:
            self._write(f"{TAB_DEPOSITS}!A1", [DEPOSIT_HEADER])
        if TAB_SETTINGS in to_add:
            self._write(f"{TAB_SETTINGS}!A1", [SETTINGS_HEADER])
        if TAB_ITEMS in to_add:
            self._write(f"{TAB_ITEMS}!A1", [ITEM_HEADER])
        self._write_summary_formulas()
        if to_add:
            log.info("원장 시트 구조 생성: %s", ", ".join(to_add))

    def _write_summary_formulas(self) -> None:
        """팀현황·월별요약의 헤더와 수식을 (재)작성한다 — 멱등."""

        def ind(rng: str) -> str:
            # INDIRECT 참조는 행 삽입/삭제에도 절대 밀리지 않는다.
            return f'INDIRECT("{rng}")'

        deposits_teams = ind(f"{TAB_DEPOSITS}!B2:B")
        ledger_teams = ind(f"{TAB_LEDGER}!B2:B")
        self._write(
            f"{TAB_TEAMS}!A1",
            [["팀", "입금합계", "지급완료합계", "잔액", "지급대기건수"]],
        )
        self._write(
            f"{TAB_TEAMS}!A2",
            [
                [
                    f"=SORT(UNIQUE(FILTER({{{deposits_teams};{ledger_teams}}},"
                    f"LEN({{{deposits_teams};{ledger_teams}}}))))",
                    f"=MAP(A2:A,LAMBDA(t,IF(LEN(t),"
                    f"SUMIF({ind(f'{TAB_DEPOSITS}!B:B')},t,{ind(f'{TAB_DEPOSITS}!D:D')}),)))",
                    f"=MAP(A2:A,LAMBDA(t,IF(LEN(t),"
                    f"SUMIFS({ind(f'{TAB_LEDGER}!G:G')},{ind(f'{TAB_LEDGER}!B:B')},t,"
                    f'{ind(f"{TAB_LEDGER}!J:J")},"{Status.PAID.value}"),)))',
                    "=ARRAYFORMULA(IF(LEN(A2:A),B2:B-C2:C,))",
                    f"=MAP(A2:A,LAMBDA(t,IF(LEN(t),"
                    f"COUNTIFS({ind(f'{TAB_LEDGER}!B:B')},t,"
                    f'{ind(f"{TAB_LEDGER}!J:J")},"{Status.PENDING_PAYMENT.value}"),)))',
                ]
            ],
        )
        self._write(
            f"{TAB_MONTHLY}!A1",
            [
                [
                    f"=IFERROR(QUERY({{{ind(f'{TAB_LEDGER}!B2:B')},{ind(f'{TAB_LEDGER}!C2:C')},"
                    f"ARRAYFORMULA(IF(LEN({ind(f'{TAB_LEDGER}!D2:D')}),"
                    f'TEXT({ind(f"{TAB_LEDGER}!D2:D")},"YYYY-MM"),)),'
                    f"{ind(f'{TAB_LEDGER}!G2:G')},{ind(f'{TAB_LEDGER}!J2:J')}}},"
                    f"\"select Col3,Col1,Col2,sum(Col4) where Col5='{Status.PAID.value}' "
                    f"group by Col3,Col1,Col2 order by Col3 desc "
                    f"label Col3 '월', Col1 '팀', Col2 '이름', sum(Col4) '지급완료 합계'\",0),"
                    f'"지급완료 건이 아직 없습니다")',
                ]
            ],
        )

    # ---------- 읽기 ----------
    def existing_ids(self) -> set[str]:
        rows = self._read(f"{TAB_LEDGER}!A2:A")
        return {r[0] for r in rows if r}

    def read_entries(self) -> list[tuple[int, list[str]]]:
        """(시트 행 번호, 행 값) 목록 — 행 번호는 1-기준, 데이터는 2행부터."""
        rows = self._read(f"{TAB_LEDGER}!A2:{LAST_COL}")
        return [(i + 2, _pad(r, len(LEDGER_HEADER))) for i, r in enumerate(rows) if r]

    def read_settings(self) -> Settings:
        rows = self._read(f"{TAB_SETTINGS}!A2:{_SETTINGS_LAST_COL}")
        s = Settings()
        for r in rows:
            r = _pad(r, 14)
            if r[0] and r[2]:
                s.team_leaders[r[0].strip()] = r[2].strip()
            if r[4] and r[5]:
                s.aliases[r[4].strip()] = r[5].strip()
            if r[7] and r[8]:
                s.member_emails[r[7].strip()] = r[8].strip()
            label = r[10].strip()
            if label and label not in s.category_labels:
                s.category_labels.append(label)
            keyword, target = r[12].strip(), r[13].strip()
            if keyword and target and keyword not in s.category_rules:
                s.category_rules[keyword] = target
        return s

    def read_items(self) -> list[list[str]]:
        """품목상세 탭의 데이터 행 전부 (헤더 제외, 열 수를 ITEM_HEADER 에 맞춰 채움)."""
        return [_pad(r, len(ITEM_HEADER)) for r in self._read(f"{TAB_ITEMS}!A2:J") if r]

    # ---------- 카테고리 설정 (설정 탭 K, M~N열) ----------
    def ensure_category_settings(self, base: CategoryConfig) -> bool:
        """설정 탭에 카테고리 머리글을 쓰고, 목록·규칙이 비어 있으면 config.yaml 값으로 채운다.

        이미 한 줄이라도 있으면 사람이 관리 중인 것이므로 건드리지 않는다.
        반환값: 이번에 config.yaml 값으로 채웠는지.
        """
        self._write(f"{TAB_SETTINGS}!J1:N1", [CATEGORY_SETTINGS_HEADER])
        current = self._read(f"{TAB_SETTINGS}!K2:N")
        if any(any(c.strip() for c in r) for r in current) or not base.enabled:
            return False
        labels = [[x] for x in base.labels]
        rules = [[k, v] for k, v in base.rules.items()]
        if labels:
            self._write(f"{TAB_SETTINGS}!K2:K{len(labels) + 1}", labels)
        if rules:
            self._write(f"{TAB_SETTINGS}!M2:N{len(rules) + 1}", rules)
        log.info("설정 탭에 카테고리 %d개·규칙 %d개를 채웠습니다", len(labels), len(rules))
        return True

    def rename_categories_in_settings(self, renames: dict[str, str]) -> int:
        """설정 탭의 카테고리 목록(K)과 규칙 대상(N)에서 이름을 바꾼다. 바뀐 칸 수를 돌려준다."""
        rows = self._read(f"{TAB_SETTINGS}!K2:N")
        if not rows:
            return 0
        changed = 0
        out = []
        for r in rows:
            r = _pad(r, 4)
            for col in (0, 3):  # K, N
                new = renames.get(r[col].strip())
                if new is not None:
                    r[col] = new
                    changed += 1
            out.append(r)
        if changed:
            self._write(f"{TAB_SETTINGS}!K2:N{len(out) + 1}", out)
        return changed

    def write_categories(self, updates: dict[int, str]) -> None:
        """원장 카테고리 열을 {시트 행 번호: 값} 으로 갱신한다."""
        if not updates:
            return
        col = chr(ord("A") + COL_CATEGORY)
        self._c.sheets.spreadsheets().values().batchUpdate(
            spreadsheetId=self._id,
            body={
                "valueInputOption": "RAW",
                "data": [
                    {"range": f"{TAB_LEDGER}!{col}{row_no}", "values": [[value]]}
                    for row_no, value in updates.items()
                ],
            },
        ).execute()

    def rewrite_items(self, rows: list[list[str]]) -> None:
        """품목상세 탭 전체를 주어진 행들로 다시 쓴다 (recategorize 용)."""
        self._c.sheets.spreadsheets().values().clear(
            spreadsheetId=self._id, range=f"{TAB_ITEMS}!A:Z"
        ).execute()
        self._write(f"{TAB_ITEMS}!A1", [ITEM_HEADER] + rows)

    # ---------- 쓰기 ----------
    def append_entries(self, entries: list[LedgerEntry]) -> None:
        if not entries:
            return
        self._c.sheets.spreadsheets().values().append(
            spreadsheetId=self._id,
            range=f"{TAB_LEDGER}!A1",
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": [e.to_row() for e in entries]},
        ).execute()
        log.info("원장에 %d행 추가", len(entries))

    def append_item_rows(self, rows: list[list[str]]) -> None:
        """'품목상세' 탭에 품목 행들을 추가한다 (LedgerEntry.to_item_rows 로 만든 값).

        영수증 자체가 품목 없이 인식될 수도 있으므로 빈 목록이면 API 를 호출하지 않는다.
        """
        if not rows:
            return
        self._c.sheets.spreadsheets().values().append(
            spreadsheetId=self._id,
            range=f"{TAB_ITEMS}!A1",
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": rows},
        ).execute()
        log.info("품목상세에 %d행 추가", len(rows))

    def replace_items_for(self, entry_id: str, new_rows: list[list[str]]) -> None:
        """재추출(retry) 시 특정 영수증의 기존 품목 행을 지우고 새 품목으로 교체한다.

        시트 API 에는 '조건에 맞는 행만 삭제'가 없어, 전체를 읽어 그 영수증의
        행만 걸러낸 뒤 통째로 다시 쓴다. retry 는 사람이 가끔 실행하는 유지보수
        명령이라 매 건마다 탭 전체를 다시 쓰는 비용은 감수할 만하다.
        """
        existing = self._read(f"{TAB_ITEMS}!A2:J")
        kept = [r for r in existing if r and r[0] != entry_id]
        self._c.sheets.spreadsheets().values().clear(
            spreadsheetId=self._id, range=f"{TAB_ITEMS}!A:Z"
        ).execute()
        self._write(f"{TAB_ITEMS}!A1", [ITEM_HEADER] + kept + new_rows)

    def apply_leader_updates(self, updates: dict[str, tuple[str, str]]) -> list[list[str]]:
        """팀 시트에서 읽어온 {ID: (상태, 지급일)} 을 원장에 반영한다.

        허용된 전이만 반영하고, 나머지는 무시한다 (팀장 실수 방어).
        반환값은 실제로 바뀐 행들(새 상태·지급일이 반영된 사본) — 텔레그램
        수집기가 이 목록으로 '지급완료/반려' 알림을 방에 보낸다.
        """
        if not updates:
            return []
        applied: list[list[str]] = []
        data = []
        for row_no, row in self.read_entries():
            entry_id, current = row[COL_ID], row[COL_STATUS]
            if entry_id not in updates:
                continue
            new_status, paid_at = updates[entry_id]
            if (current, new_status) not in _LEADER_TRANSITIONS:
                continue
            data.append(
                {
                    "range": f"{TAB_LEDGER}!J{row_no}:K{row_no}",
                    "values": [[new_status, paid_at]],
                }
            )
            changed = list(row)
            changed[COL_STATUS], changed[COL_PAID_AT] = new_status, paid_at
            applied.append(changed)
        if data:
            self._c.sheets.spreadsheets().values().batchUpdate(
                spreadsheetId=self._id,
                body={"valueInputOption": "USER_ENTERED", "data": data},
            ).execute()
            log.info("팀장 처리 %d건을 원장에 반영", len(applied))
        return applied

    def deposits_by_team(self) -> dict[str, int]:
        totals: dict[str, int] = {}
        for r in self._read(f"{TAB_DEPOSITS}!A2:E"):
            r = _pad(r, 5)
            team, amount = r[1].strip(), _to_int(r[3])
            if team:
                totals[team] = totals.get(team, 0) + amount
        return totals

    def ledger_gid(self) -> int | None:
        """원장 탭의 sheetId(gid) — 대시보드 연결 링크에 필요."""
        meta = (
            self._c.sheets.spreadsheets()
            .get(spreadsheetId=self._id, fields="sheets(properties(title,sheetId))")
            .execute()
        )
        for s in meta.get("sheets", []):
            props = s.get("properties", {})
            if props.get("title") == TAB_LEDGER:
                return int(props.get("sheetId", 0))
        return None

    # ---------- 내부 ----------
    def _tab_titles(self) -> set[str]:
        meta = (
            self._c.sheets.spreadsheets()
            .get(spreadsheetId=self._id, fields="sheets(properties(title))")
            .execute()
        )
        return {s["properties"]["title"] for s in meta.get("sheets", [])}

    def _batch_add_tabs(self, spreadsheet_id: str, titles: list[str]) -> None:
        self._c.sheets.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": [{"addSheet": {"properties": {"title": t}}} for t in titles]},
        ).execute()

    def _read(self, rng: str) -> list[list[str]]:
        try:
            result = (
                self._c.sheets.spreadsheets()
                .values()
                .get(spreadsheetId=self._id, range=rng)
                .execute()
            )
        except HttpError as e:
            if e.resp.status == 404:
                raise RuntimeError(
                    "원장 시트를 찾을 수 없습니다 — config.yaml 의 "
                    "ledger_spreadsheet_id 를 확인하세요."
                ) from e
            raise
        return result.get("values", [])

    def _write(self, rng: str, values: list[list[str]]) -> None:
        self._c.sheets.spreadsheets().values().update(
            spreadsheetId=self._id,
            range=rng,
            valueInputOption="USER_ENTERED",
            body={"values": values},
        ).execute()


class MirrorSheets:
    """팀/개인 미러 스프레드시트 — 자동 생성·갱신·공유·역동기화."""

    def __init__(self, clients: GoogleClients, registry_path: Path, folder_id: str = "") -> None:
        self._c = clients
        self._registry_path = registry_path
        self._folder_id = folder_id  # 새 미러 시트를 넣을 드라이브 폴더 (빈 값 = 내 드라이브)
        self._registry: dict[str, str] = self._load_registry()

    # ---------- 역동기화 (원장 반영 전에 호출) ----------
    def read_leader_updates(self, teams: list[str]) -> dict[str, tuple[str, str]]:
        """모든 팀 시트에서 {entry_id: (상태, 지급일)} 을 수집한다."""
        updates: dict[str, tuple[str, str]] = {}
        for team in teams:
            sid = self._registry.get(f"team:{team}")
            if not sid:
                continue
            rows = self._values(sid, f"{TAB_CLAIMS}!A2:{LAST_COL}")
            for r in rows:
                r = _pad(r, len(LEDGER_HEADER))
                if r[COL_ID]:
                    updates[r[COL_ID]] = (r[COL_STATUS].strip(), r[COL_PAID_AT].strip())
        return updates

    # ---------- 미러 갱신 (원장이 최신이 된 후 호출) ----------
    def sync_team(
        self,
        team: str,
        rows: list[list[str]],
        leader_email: str,
        deposits_total: int,
    ) -> None:
        sid = self._ensure_spreadsheet(
            f"team:{team}", f"영수증장부-{team}", [TAB_CLAIMS, TAB_SUMMARY]
        )
        if not sid:
            return
        paid = sum(_to_int(r[COL_AMOUNT]) for r in rows if r[COL_STATUS] == Status.PAID.value)
        pending = sum(1 for r in rows if r[COL_STATUS] == Status.PENDING_PAYMENT.value)
        self._overwrite(sid, TAB_CLAIMS, [LEDGER_HEADER] + rows)
        self._overwrite(
            sid,
            TAB_SUMMARY,
            [
                ["항목", "값"],
                ["입금합계", deposits_total],
                ["지급완료합계", paid],
                ["잔액", deposits_total - paid],
                ["지급대기건수", pending],
                [
                    "안내",
                    "청구내역 탭에서 송금 후 상태를 '지급완료'로 바꾸고 지급일을 적어주세요.",
                ],
            ],
        )
        if leader_email:
            self._share(sid, leader_email, role="writer")

    def sync_person(self, name: str, rows: list[list[str]], email: str) -> None:
        sid = self._ensure_spreadsheet(f"person:{name}", f"영수증장부-{name}", [TAB_CLAIMS])
        if not sid:
            return
        self._overwrite(sid, TAB_CLAIMS, [LEDGER_HEADER] + rows)
        if email:
            self._share(sid, email, role="reader")

    # ---------- 내부 ----------
    def _ensure_spreadsheet(self, key: str, title: str, tabs: list[str]) -> str:
        """미러 시트 ID 를 돌려준다. 못 구하면 빈 문자열 (그 미러는 이번에 건너뜀).

        순서: 등록부(mirrors.json) → 같은 이름으로 공유된 시트 검색 → 새로 생성.
        서비스 계정은 드라이브 저장 공간이 없어 새 시트를 만들 수 없으므로,
        사람이 '영수증장부-이름' 시트를 만들어 서비스 계정에 공유해 두면
        이름으로 찾아 자동 등록한다.
        """
        sid = self._registry.get(key)
        if sid:
            return sid
        sid = self._find_by_title(title)
        if sid:
            self._ensure_tabs(sid, tabs)
            log.info("미러 시트 등록(공유된 기존 시트 사용): %s", title)
        else:
            body = {
                "properties": {"title": title},
                "sheets": [{"properties": {"title": t}} for t in tabs],
            }
            try:
                created = (
                    self._c.sheets.spreadsheets()
                    .create(body=body, fields="spreadsheetId")
                    .execute()
                )
            except HttpError as e:
                if not self._c.uses_service_account:
                    raise
                log.error(
                    "미러 시트 '%s' 를 만들 수 없습니다 (서비스 계정은 새 파일 생성 불가: %s). "
                    "→ 구글 드라이브에서 빈 스프레드시트 '%s' 를 직접 만들고 %s 와 "
                    "'편집자'로 공유하세요. 다음 실행 때 이름으로 찾아 자동 등록합니다.",
                    title, e.resp.status, title, self._c.service_account_email,
                )
                return ""
            sid = created["spreadsheetId"]
            self._move_to_folder(sid, title)
            log.info("미러 시트 생성: %s", title)
        self._registry[key] = sid
        self._save_registry()
        return sid

    def _find_by_title(self, title: str) -> str:
        """이름이 정확히 같은 스프레드시트(나에게 보이는 것)의 ID. 없으면 빈 문자열."""
        safe = title.replace("\\", "\\\\").replace("'", "\\'")
        try:
            files = (
                self._c.drive.files()
                .list(
                    q=(
                        f"name = '{safe}' and trashed = false and "
                        "mimeType = 'application/vnd.google-apps.spreadsheet'"
                    ),
                    fields="files(id)",
                    pageSize=2,
                )
                .execute()
                .get("files", [])
            )
        except HttpError as e:
            log.warning("미러 시트 검색 실패(%s): %s", title, e)
            return ""
        if len(files) > 1:
            log.warning("이름이 같은 시트가 여러 개입니다 (%s) — 첫 번째를 사용합니다", title)
        return files[0]["id"] if files else ""

    def _ensure_tabs(self, sid: str, tabs: list[str]) -> None:
        meta = self._c.sheets.spreadsheets().get(
            spreadsheetId=sid, fields="sheets.properties.title"
        ).execute()
        existing = {s["properties"]["title"] for s in meta.get("sheets", [])}
        missing = [t for t in tabs if t not in existing]
        if missing:
            self._c.sheets.spreadsheets().batchUpdate(
                spreadsheetId=sid,
                body={"requests": [{"addSheet": {"properties": {"title": t}}} for t in missing]},
            ).execute()

    def _move_to_folder(self, sid: str, title: str) -> None:
        """새로 만든 미러 시트를 config 의 mirror_folder_id 폴더로 옮긴다.

        시트 API 의 create 는 항상 내 드라이브 최상위에 만들기 때문에,
        생성 직후 드라이브 API 로 부모 폴더를 바꿔준다. 이동에 실패해도
        시트 자체는 정상이므로 경고만 남기고 계속한다.
        """
        if not self._folder_id:
            return
        try:
            meta = self._c.drive.files().get(fileId=sid, fields="parents").execute()
            self._c.drive.files().update(
                fileId=sid,
                addParents=self._folder_id,
                removeParents=",".join(meta.get("parents", [])),
                fields="id",
            ).execute()
        except HttpError as e:
            log.warning("미러 시트 폴더 이동 실패(%s) — 내 드라이브에 남습니다: %s", title, e)

    def _overwrite(self, sid: str, tab: str, values: list[list]) -> None:
        self._c.sheets.spreadsheets().values().clear(
            spreadsheetId=sid, range=f"{tab}!A:Z"
        ).execute()
        self._c.sheets.spreadsheets().values().update(
            spreadsheetId=sid,
            range=f"{tab}!A1",
            valueInputOption="USER_ENTERED",
            body={"values": values},
        ).execute()

    def _share(self, sid: str, email: str, role: str) -> None:
        try:
            self._c.drive.permissions().create(
                fileId=sid,
                body={"type": "user", "role": role, "emailAddress": email},
                sendNotificationEmail=False,
            ).execute()
        except HttpError as e:
            # 이미 공유되어 있으면 무시, 그 외에는 경고만 남기고 계속
            if e.resp.status not in (400, 409):
                log.warning("공유 실패 (%s → %s): %s", sid, email, e)

    def _values(self, sid: str, rng: str) -> list[list[str]]:
        result = self._c.sheets.spreadsheets().values().get(spreadsheetId=sid, range=rng).execute()
        return result.get("values", [])

    def _load_registry(self) -> dict[str, str]:
        if self._registry_path.exists():
            return json.loads(self._registry_path.read_text(encoding="utf-8"))
        return {}

    def _save_registry(self) -> None:
        self._registry_path.parent.mkdir(parents=True, exist_ok=True)
        self._registry_path.write_text(
            json.dumps(self._registry, ensure_ascii=False, indent=1), encoding="utf-8"
        )


def _pad(row: list[str], size: int) -> list[str]:
    return row + [""] * (size - len(row))


def _to_int(value: str) -> int:
    try:
        return int(str(value).replace(",", "").replace("₩", "").strip() or 0)
    except ValueError:
        return 0
