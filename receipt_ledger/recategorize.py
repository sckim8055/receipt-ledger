"""recategorize 명령 — 이미 기록된 원장·품목상세의 카테고리를 다시 계산한다.

언제 쓰나:
  - 카테고리를 추가·삭제했거나 키워드 규칙을 고친 뒤, 과거 행에도 적용하고 싶을 때
  - 카테고리 이름을 바꿀 때 (--rename 식비=식대 : 설정 탭과 기존 행을 한 번에 변경)
  - 분류 기능이 생기기 전(v0.5.0 이전)에 기록된 행을 채울 때

동작:
  - 기본: Gemini 를 다시 부르지 않는다 (무료·즉시). 품목명·상호명에 규칙을 다시 적용하고,
    규칙에 안 걸리면 기존 값을 AI 추천값으로 간주해 목록 검증만 다시 한다
    (삭제된 카테고리 값은 이때 빈칸이 된다).
  - --ai: 보관된 원본 사진을 Gemini 로 다시 판독해 품목·분류를 새로 받는다.
    품목을 못 읽었던 영수증의 품목상세 행도 새로 생긴다.
    금액·상태·지급일 등 원장의 다른 열은 절대 바꾸지 않는다.
  - --only-empty: 빈칸(또는 목록에 없는 값)만 채우고, 값이 있는 칸은 그대로 둔다.
  - --dry-run: 시트를 건드리지 않고 '바뀔 내용' CSV 만 만든다.

'추출 실패' 행(금액도 못 읽은 건)은 여기서 다루지 않는다 — retry 명령이 먼저다.
텔레그램 상주 모드가 켜져 있으면 품목상세 재작성과 겹칠 수 있으므로 끄고 실행한다.
"""

from __future__ import annotations

import csv
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime

from .categorize import apply_categories, categorize_item, receipt_category
from .config import CategoryConfig, Config, require
from .dedupe import ProcessedStore
from .extractor import ExtractorError, ReceiptExtractor
from .models import Status
from .pipeline import FAIL_MARKER, _build_extractor, _sync_mirrors, archived_photo
from .storage.google_io import GoogleClients
from .storage.sheets import (
    COL_CATEGORY,
    COL_ID,
    COL_ITEMS,
    COL_MERCHANT,
    COL_NOTE,
    COL_STATUS,
    COL_TEAM,
    COL_UPLOADER,
    LedgerSheet,
    MirrorSheets,
    effective_categories,
)

log = logging.getLogger(__name__)

# 품목상세 열 (0-기준) — models.ITEM_HEADER 와 일치
_I_ID, _I_SEQ, _I_NAME, _I_AMOUNT, _I_CAT = 0, 1, 6, 8, 9
_I_WHEN, _I_MERCHANT = 4, 5


@dataclass
class Change:
    kind: str  # "원장" 또는 "품목"
    entry_id: str
    seq: str
    merchant: str
    name: str
    old: str
    new: str


@dataclass
class RecatReport:
    changes: list[Change] = field(default_factory=list)
    receipts_total: int = 0
    skipped_failed: int = 0  # '추출 실패' 행 — retry 필요
    ai_failed: int = 0  # --ai 재판독 실패로 규칙 방식으로 대체한 건
    renamed_settings: int = 0
    report_path: str = ""

    @property
    def receipt_changes(self) -> int:
        return sum(1 for c in self.changes if c.kind == "원장")

    @property
    def item_changes(self) -> int:
        return sum(1 for c in self.changes if c.kind == "품목")


def parse_renames(values: list[str]) -> dict[str, str]:
    """["식비=식대", "기타="] → {"식비": "식대", "기타": ""} (빈 값 = 그 카테고리 지우기)."""
    out: dict[str, str] = {}
    for v in values:
        if "=" not in v:
            raise ValueError(f"--rename 형식 오류: {v!r} (예: --rename 식비=식대)")
        old, new = (x.strip() for x in v.split("=", 1))
        if not old:
            raise ValueError(f"--rename 의 바꿀 이름이 비어 있습니다: {v!r}")
        out[old] = new
    return out


_ITEM_TAIL = re.compile(r"(\s+x\d+)?(\s+[\d,]+원)?$")


def _names_from_items_text(text: str) -> list[str]:
    """원장 상세내역("대추차 ; 디카페인 x4 ; 스콘 3,500원")에서 품목명만 뽑는다.

    품목상세 행이 없는 옛 영수증(품목상세 탭 생기기 전 기록)의 상호 외 단서로 쓴다.
    """
    return [_ITEM_TAIL.sub("", p.strip()).strip() for p in text.split(";") if p.strip()]


def _to_int(value: str) -> int | None:
    try:
        return int(str(value).replace(",", "").replace("₩", "").replace("원", "").strip())
    except ValueError:
        return None


def recompute(
    entries: list[tuple[int, list[str]]],
    items: list[list[str]],
    cats: CategoryConfig,
    *,
    renames: dict[str, str] | None = None,
    only_empty: bool = False,
    ai_results: dict[str, object] | None = None,
) -> tuple[dict[int, str], list[list[str]], RecatReport]:
    """시트를 건드리지 않는 순수 계산부 — (원장 갱신 {행번호: 값}, 새 품목상세 행들, 보고서).

    ai_results: {원장ID: apply_categories 를 거친 Extraction} — --ai 로 다시 판독한 결과.
    """
    renames = renames or {}
    report = RecatReport()
    ai_results = ai_results or {}

    def renamed(value: str) -> str:
        return renames.get(value, value)

    def keep(old: str) -> bool:
        return only_empty and old in cats.labels

    items_by_id: dict[str, list[list[str]]] = {}
    for r in items:
        items_by_id.setdefault(r[_I_ID], []).append(list(r))

    ledger_updates: dict[int, str] = {}
    new_items: list[list[str]] = []
    seen_ids: set[str] = set()

    for row_no, row in entries:
        entry_id, merchant = row[COL_ID], row[COL_MERCHANT]
        seen_ids.add(entry_id)
        old_receipt = row[COL_CATEGORY]
        rows = items_by_id.get(entry_id, [])

        if row[COL_STATUS] == Status.NOT_RECEIPT.value:
            new_items.extend(rows)  # 영수증아님은 분류 대상 아님 — 그대로 둔다
            continue
        if FAIL_MARKER in row[COL_NOTE]:
            report.skipped_failed += 1
            new_items.extend(rows)
            continue
        report.receipts_total += 1

        ex = ai_results.get(entry_id)
        if ex is not None and not ex.line_items and rows:
            # 재판독이 품목을 못 읽었는데 기존 품목 행이 있으면 기존 행을 지키고,
            # AI 의 영수증 대표 분류만 보완 후보로 쓴다.
            ai_receipt_hint = ex.category
            ex = None
        else:
            ai_receipt_hint = ""
        if ex is not None:
            # --ai: 새 판독 결과로 품목 행을 통째로 교체 (원장 금액·상태는 그대로)
            when = rows[0][_I_WHEN] if rows else (row[5] or row[3])
            fresh = []
            for seq, it in enumerate(ex.line_items, start=1):
                old = next((r[_I_CAT] for r in rows if r[_I_NAME] == it.name), "")
                cat = renamed(old) if keep(renamed(old)) else it.category
                fresh.append(
                    [
                        entry_id,
                        str(seq),
                        row[COL_TEAM],
                        row[COL_UPLOADER],
                        when,
                        merchant or ex.merchant,
                        it.name,
                        str(it.quantity) if it.quantity is not None else "",
                        str(it.amount) if it.amount is not None else "",
                        cat,
                    ]
                )
                if cat != old:
                    report.changes.append(
                        Change("품목", entry_id, str(seq), merchant, it.name, old, cat)
                    )
            new_items.extend(fresh)
            triples = [(r[_I_NAME], _to_int(r[_I_AMOUNT]), r[_I_CAT]) for r in fresh]
            candidate = receipt_category(merchant or ex.merchant, triples, ex.category, cats)
        else:
            triples = []
            for r in rows:
                old = r[_I_CAT]
                cur = renamed(old)
                cat = cur if keep(cur) else categorize_item(r[_I_NAME], cur, merchant, cats)
                if cat != old:
                    report.changes.append(
                        Change("품목", entry_id, r[_I_SEQ], merchant, r[_I_NAME], old, cat)
                    )
                r[_I_CAT] = cat
                new_items.append(r)
                triples.append((r[_I_NAME], _to_int(r[_I_AMOUNT]), cat))
            if not rows:  # 품목 행이 없는 옛 영수증 — 상세내역 텍스트의 품목명으로 보완
                triples = [(n, None, "") for n in _names_from_items_text(row[COL_ITEMS])]
            # 기존 원장 값은 'AI 추천'과 같은 마지막 보완 자리로만 쓴다 (목록 검증 포함)
            hint = ai_receipt_hint or renamed(old_receipt)
            candidate = receipt_category(merchant, triples, hint, cats)

        new_receipt = renamed(old_receipt) if keep(renamed(old_receipt)) else candidate
        if new_receipt != old_receipt:
            ledger_updates[row_no] = new_receipt
            report.changes.append(
                Change("원장", entry_id, "", merchant, "", old_receipt, new_receipt)
            )

    # 원장에 없는 ID 의 품목 행(수동 삭제된 원장 등)은 손대지 않고 그대로 보존
    new_items.extend(r for r in items if r[_I_ID] not in seen_ids)
    return ledger_updates, new_items, report


def recategorize(
    cfg: Config,
    *,
    dry_run: bool = False,
    only_empty: bool = False,
    use_ai: bool = False,
    renames: dict[str, str] | None = None,
) -> RecatReport:
    require(
        cfg.ledger_spreadsheet_id,
        "ledger_spreadsheet_id",
        "원장 스프레드시트 ID 를 config.yaml 에 넣으세요.",
    )
    if use_ai:
        require(cfg.gemini_api_key, "gemini_api_key", "--ai 재판독에는 Gemini API 키가 필요합니다.")
    renames = renames or {}
    clients = GoogleClients.from_config(cfg)
    ledger = LedgerSheet(clients, cfg.ledger_spreadsheet_id)

    ledger.ensure_structure()  # 원장 '카테고리' 헤더(R열)가 없던 시트도 확장
    ledger.ensure_category_settings(cfg.categories)
    renamed_settings = 0
    if renames and not dry_run:
        renamed_settings = ledger.rename_categories_in_settings(renames)
    settings = ledger.read_settings()
    if renames and dry_run:  # dry-run 은 설정 탭을 바꾸지 않으므로 메모리에서만 반영
        settings.category_labels = [renames.get(x, x) for x in settings.category_labels]
        settings.category_labels = [x for x in settings.category_labels if x]
        settings.category_rules = {
            k: renames.get(v, v) for k, v in settings.category_rules.items() if renames.get(v, v)
        }
    cats = effective_categories(cfg.categories, settings)
    if not cats.enabled:
        log.warning("카테고리 목록이 비어 있어 분류할 수 없습니다 (설정 탭 K열 또는 config.yaml).")

    entries = ledger.read_entries()
    items = ledger.read_items()

    ai_results: dict[str, object] = {}
    ai_failed = 0
    if use_ai and cats.enabled:
        extractor: ReceiptExtractor = _build_extractor(cfg)
        extractor.set_category_labels(cats.labels)
        store = ProcessedStore(cfg.state_file)
        for _, row in entries:
            if row[COL_STATUS] == Status.NOT_RECEIPT.value or FAIL_MARKER in row[COL_NOTE]:
                continue
            path = archived_photo(cfg, store, row)
            if not path:
                log.warning("%s: 보관 원본이 없어 규칙 방식으로 분류합니다", row[COL_ID])
                ai_failed += 1
                continue
            try:
                ai_results[row[COL_ID]] = apply_categories(extractor.extract(path), cats)
            except ExtractorError as e:
                log.warning("%s: 재판독 실패(%s) — 규칙 방식으로 분류합니다", row[COL_ID], e)
                ai_failed += 1

    ledger_updates, new_items, report = recompute(
        entries, items, cats, renames=renames, only_empty=only_empty, ai_results=ai_results
    )
    report.ai_failed = ai_failed
    report.renamed_settings = renamed_settings

    cfg.report_dir.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
    prefix = "recategorize_dryrun" if dry_run else "recategorize"
    out = cfg.report_dir / f"{prefix}_{stamp}.csv"
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["구분", "원장ID", "순번", "상호명", "품목명", "기존", "변경"])
        for c in report.changes:
            w.writerow([c.kind, c.entry_id, c.seq, c.merchant, c.name, c.old, c.new])
    report.report_path = str(out)

    if dry_run:
        log.info("[dry-run] 바뀔 내용: 원장 %d건 / 품목 %d행 → %s",
                 report.receipt_changes, report.item_changes, out)
        return report

    ledger.write_categories(ledger_updates)
    if report.item_changes or ai_results:
        ledger.rewrite_items(new_items)
    if ledger_updates:
        mirrors = MirrorSheets(clients, cfg.state_dir / "mirrors.json", cfg.mirror_folder_id)
        _sync_mirrors(ledger, mirrors, settings)
    log.info("재분류 완료: 원장 %d건 / 품목 %d행 변경 → %s",
             report.receipt_changes, report.item_changes, out)
    return report
