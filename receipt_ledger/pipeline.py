"""파이프라인 오케스트레이션 — 수집 → 판정·추출 → 보관 → 기록.

각 단계는 모듈에 위임하고, 여기서는 흐름·부분 실패 격리·dry-run 만 다룬다.
"""

from __future__ import annotations

import csv
import logging
from datetime import datetime

from .categorize import apply_categories
from .config import Config, require
from .dedupe import ProcessedStore
from .extractor import ExtractorError, NullExtractor, ReceiptExtractor
from .extractor.gemini import GeminiExtractor
from .kakao_parser import ParseError, parse_export
from .models import (
    ITEM_HEADER,
    LEDGER_HEADER,
    Extraction,
    LedgerEntry,
    PhotoUpload,
    RunReport,
    Status,
)
from .photo_matcher import collect_images, match_photos
from .storage.archive import archive_photo
from .storage.google_io import GoogleClients, find_file_link
from .storage.sheets import (
    COL_ID,
    COL_LINK,
    COL_STATUS,
    COL_TEAM,
    COL_UPLOADER,
    LedgerSheet,
    MirrorSheets,
    Settings,
    effective_categories,
)

log = logging.getLogger(__name__)

_LINK_COLUMN = "I"  # 원장의 '원본링크' 열


def run_once(cfg: Config) -> RunReport:
    """감시 폴더 전체를 1회 처리한다. dry-run 이면 아무것도 바꾸지 않는다."""
    report = RunReport()
    store = ProcessedStore(cfg.state_file)
    extractor = _build_extractor(cfg)

    uploads = _collect(cfg, report)
    fresh = [u for u in uploads if not store.seen(u.image_sha256)]
    report.skipped_duplicates = len(uploads) - len(fresh)

    if cfg.dry_run:
        _dry_run(cfg, fresh, extractor, report)
        return report

    _real_run(cfg, fresh, extractor, store, report)
    return report


# ---------- 수집 ----------


def _collect(cfg: Config, report: RunReport) -> list[PhotoUpload]:
    """팀 하위 폴더(폴더명 = 팀)마다 내보내기 txt 와 사진을 매칭한다."""
    if not cfg.watch_dir.exists():
        raise FileNotFoundError(
            f"감시 폴더가 없습니다: {cfg.watch_dir}\n"
            "→ config.yaml 의 watch_dir 을 확인하거나 폴더를 만드세요."
        )
    uploads: list[PhotoUpload] = []
    team_dirs = [d for d in sorted(cfg.watch_dir.iterdir()) if d.is_dir()]
    if not team_dirs:
        log.warning("감시 폴더에 팀 하위 폴더가 없습니다: %s", cfg.watch_dir)
    for team_dir in team_dirs:
        team = team_dir.name
        txts = sorted(team_dir.rglob("*.txt"))
        if not txts:
            log.info("[%s] 내보내기 txt 없음 — 건너뜀", team)
            continue
        messages = []
        for txt in txts:
            try:
                messages.extend(parse_export(txt, cfg.parser.photo_markers))
            except ParseError as e:
                report.errors.append(str(e))
                log.warning("[%s] %s", team, e)
        # 내보내기 파일은 항상 대화 전체를 담으므로, 한 폴더에 내보내기가
        # 여러 개면 같은 메시지가 그대로 중복된다. 중복 사진 메시지는
        # '같은 분에 후보 여럿'으로 보여 전부 모호(확인필요) 처리되므로
        # 여기서 완전히 같은 메시지를 하나로 합친다. (ChatMessage 는 불변이라 집합 키가 됨)
        deduped = list(dict.fromkeys(messages))
        if len(deduped) < len(messages):
            log.info("[%s] 겹치는 내보내기 정리: 메시지 %d → %d", team, len(messages), len(deduped))
        matched, problems = match_photos(
            team, deduped, collect_images(team_dir), cfg.parser.photo_filename_patterns
        )
        uploads.extend(matched)
        report.errors.extend(f"[{team}] {p}" for p in problems)
        for p in problems:
            # 건수만 세고 넘어가면 사용자가 원인을 알 수 없다 — 사유를 로그에 남긴다.
            log.warning("[%s] %s", team, p)
    return uploads


# ---------- 판정·추출 ----------


def _build_extractor(cfg: Config) -> ReceiptExtractor:
    if cfg.gemini_api_key:
        return GeminiExtractor(cfg.gemini_api_key, cfg.gemini_model, cfg.categories.labels)
    log.warning("gemini_api_key 미설정 — 수집 검증 모드(NullExtractor)로 동작합니다.")
    return NullExtractor()


def _to_entry(upload: PhotoUpload, ex: Extraction, aliases: Settings | None) -> LedgerEntry:
    uploader = aliases.canonical(upload.sender) if aliases else upload.sender
    entry_id = upload.image_sha256[:12]

    notes = [t for t in (ex.note, upload.context_text) if t]
    if not ex.is_receipt:
        status = Status.NOT_RECEIPT
    elif upload.ambiguous_match:
        status = Status.NEEDS_REVIEW
        notes.insert(0, "같은 시각에 사진 여러 장 — 올린 사람 확인 필요")
    elif not ex.confident:
        status = Status.NEEDS_REVIEW
    else:
        status = Status.PENDING_PAYMENT

    return LedgerEntry(
        entry_id=entry_id,
        team=upload.team,
        uploader=uploader,
        uploaded_at=upload.sent_at,
        merchant=ex.merchant,
        transacted_at=ex.transacted_at,
        total_amount=ex.total_amount,
        payment_method=ex.payment_method,
        original_link="",
        status=status,
        note=" / ".join(notes),
        items=ex.items_text(),
        line_items=ex.line_items,
        receipt_type=ex.receipt_type,
        approval_no=ex.approval_no,
        vat=ex.vat,
        card_issuer=ex.card_issuer,
        category=ex.category,
    )


def _extract_all(
    cfg: Config,
    uploads: list[PhotoUpload],
    extractor: ReceiptExtractor,
    settings: Settings | None,
    report: RunReport,
) -> list[tuple[PhotoUpload, LedgerEntry]]:
    """부분 실패 격리 — 한 건의 오류는 그 건만 '확인필요'로 만든다."""
    # 분류 설정: 설정 탭에 목록이 있으면 그것을, 없으면 config.yaml 을 쓴다.
    # settings 는 영수증마다(텔레그램) 또는 실행마다 새로 읽으므로 시트 수정이 바로 반영된다.
    cats = effective_categories(cfg.categories, settings)
    extractor.set_category_labels(cats.labels)
    results = []
    for upload in uploads:
        try:
            ex = extractor.extract(upload.image_path)
        except ExtractorError as e:
            log.warning("%s: %s", upload.image_path.name, e)
            report.errors.append(f"{upload.image_path.name}: {e}")
            ex = Extraction(is_receipt=True, confident=False, note=f"추출 실패: {e}")
        # 카테고리 혼합 분류: 키워드 규칙 우선, AI 추천은 목록 검증 후 보완
        ex = apply_categories(ex, cats)
        results.append((upload, _to_entry(upload, ex, settings)))
    return results


# ---------- dry-run ----------


def _dry_run(
    cfg: Config,
    uploads: list[PhotoUpload],
    extractor: ReceiptExtractor,
    report: RunReport,
) -> None:
    """기록 예정 내용을 CSV 보고서로만 출력 — 시트·파일은 건드리지 않는다."""
    pairs = _extract_all(cfg, uploads, extractor, None, report)
    report.processed = [entry for _, entry in pairs]

    cfg.report_dir.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d_%H%M%S}"
    out = cfg.report_dir / f"dryrun_{stamp}.csv"
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(LEDGER_HEADER)
        writer.writerows(e.to_row() for e in report.processed)

    # 품목상세 미리보기 — 실제 시트를 건드리지 않고 행 분해 결과만 먼저 확인하게 한다.
    items_out = cfg.report_dir / f"dryrun_items_{stamp}.csv"
    with items_out.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(ITEM_HEADER)
        for entry in report.processed:
            writer.writerows(entry.to_item_rows())

    log.info(
        "[dry-run] 신규 %d건 / 중복 건너뜀 %d건 / 문제 %d건 → 보고서: %s (품목상세: %s)",
        len(report.processed),
        report.skipped_duplicates,
        len(report.errors),
        out,
        items_out,
    )


# ---------- 실제 기록 ----------


def _real_run(
    cfg: Config,
    uploads: list[PhotoUpload],
    extractor: ReceiptExtractor,
    store: ProcessedStore,
    report: RunReport,
) -> None:
    require(
        cfg.ledger_spreadsheet_id,
        "ledger_spreadsheet_id",
        "원장 스프레드시트를 만들고 URL 의 ID 를 config.yaml 에 넣으세요.",
    )
    clients = GoogleClients.from_config(cfg)
    ledger = LedgerSheet(clients, cfg.ledger_spreadsheet_id)
    mirrors = MirrorSheets(clients, cfg.state_dir / "mirrors.json", cfg.mirror_folder_id)

    ledger.ensure_structure()
    ledger.ensure_category_settings(cfg.categories)
    settings = ledger.read_settings()

    # 1) 팀장 처리(지급완료/반려) 역동기화 — 새 행을 넣기 전에 원장을 최신으로
    teams_in_ledger = sorted({row[COL_TEAM] for _, row in ledger.read_entries()})
    ledger.apply_leader_updates(mirrors.read_leader_updates(teams_in_ledger))

    # 2) 신규 건 추출 → 원장 기록 → 보관
    entries = record_uploads(cfg, uploads, extractor, store, ledger, settings, report)
    report.processed = entries

    # 3) 이전 실행에서 링크를 못 채운 행 재시도 (업로드 지연 대응)
    _refresh_links(cfg, clients, ledger, store)

    # 4) 팀/개인 미러 시트 갱신
    _sync_mirrors(ledger, mirrors, settings)

    log.info(
        "완료: 신규 %d건 / 중복 건너뜀 %d건 / 문제 %d건",
        len(entries),
        report.skipped_duplicates,
        len(report.errors),
    )


def record_uploads(
    cfg: Config,
    uploads: list[PhotoUpload],
    extractor: ReceiptExtractor,
    store: ProcessedStore,
    ledger: LedgerSheet,
    settings: Settings,
    report: RunReport,
) -> list[LedgerEntry]:
    """업로드 목록을 추출·원장 기록·보관까지 처리하고 새 행들을 돌려준다.

    파일 파이프라인과 텔레그램 실시간 수집이 공유하는 핵심 처리부.
    시트 ID 열로 이중 중복 방어를 하고, 시트를 먼저 쓴 뒤 사진을 옮겨
    중간 중단에도 원본이 남아 다음 실행이 복구할 수 있게 한다.
    """
    known_ids = ledger.existing_ids()
    all_pairs = _extract_all(cfg, uploads, extractor, settings, report)
    new_pairs = [(u, e) for u, e in all_pairs if e.entry_id not in known_ids]
    repair_pairs = [(u, e) for u, e in all_pairs if e.entry_id in known_ids]

    entries = [e for _, e in new_pairs]
    ledger.append_entries(entries)
    # 품목상세는 새로 기록되는 영수증에 대해서만 펼친다 — repair_pairs 는
    # 이미 원장에 있던(사진만 복구하는) 건이라 품목 행도 이미 있어야 정상이다.
    ledger.append_item_rows([row for e in entries for row in e.to_item_rows()])

    for upload, entry in new_pairs + repair_pairs:
        if entry.status is Status.NOT_RECEIPT:
            upload.image_path.unlink(missing_ok=True)  # 원본 보관 안 함 (확정 정책)
            store.mark(upload.image_sha256, entry.entry_id)
        else:
            dest = archive_photo(upload, entry.entry_id, cfg.archive_dir)
            store.mark(upload.image_sha256, entry.entry_id, dest.name)
        store.save()
    return entries


def _refresh_links(
    cfg: Config, clients: GoogleClients, ledger: LedgerSheet, store: ProcessedStore
) -> int:
    """원본링크가 빈 행에 드라이브 링크를 채운다. 채운 건수를 돌려준다.

    방금 보관한 사진은 구글 드라이브 데스크톱이 업로드를 끝내기 전이라 보통
    못 찾는다 — 그래서 다음 실행(또는 텔레그램 모드의 주기 점검)에서 다시 시도한다.
    """
    if not cfg.drive_archive_folder_id:
        return 0
    data = []
    for row_no, row in ledger.read_entries():
        if row[COL_LINK] or row[COL_STATUS] == Status.NOT_RECEIPT.value:
            continue
        name = store.archive_name_of(row[0])
        if not name:
            continue
        link = find_file_link(clients.drive, cfg.drive_archive_folder_id, name)
        if link:
            data.append((row_no, link))
    for row_no, link in data:
        clients.sheets.spreadsheets().values().update(
            spreadsheetId=cfg.ledger_spreadsheet_id,
            range=f"원장!{_LINK_COLUMN}{row_no}",
            valueInputOption="RAW",
            body={"values": [[link]]},
        ).execute()
    if data:
        log.info("원본 링크 %d건 보충", len(data))
    return len(data)


# ---------- 재추출 (retry 명령) ----------

FAIL_MARKER = "추출 실패"
_AMBIGUOUS_NOTE = "같은 시각에 사진 여러 장 — 올린 사람 확인 필요"
_COL_NOTE = 11  # 원장의 비고 열 (0-기준)
_MINUTE_FMT = "%Y-%m-%d %H:%M"


def archived_photo(cfg: Config, store: ProcessedStore, row: list[str]):
    """원장 행에 해당하는 보관 원본 사진 경로 (없으면 None)."""
    name = store.archive_name_of(row[COL_ID])
    month = row[3][:7]  # 올린일시의 "YYYY-MM"
    path = cfg.archive_dir / month / name if name else None
    return path if path and path.exists() else None


def retry_failed(cfg: Config) -> int:
    """일시 장애로 '추출 실패(확인필요)'가 된 행을 보관 원본으로 재추출해 갱신한다."""
    require(
        cfg.ledger_spreadsheet_id,
        "ledger_spreadsheet_id",
        "원장 스프레드시트 ID 를 config.yaml 에 넣으세요.",
    )
    require(cfg.gemini_api_key, "gemini_api_key", "재추출에는 Gemini API 키가 필요합니다.")
    clients = GoogleClients.from_config(cfg)
    ledger = LedgerSheet(clients, cfg.ledger_spreadsheet_id)
    mirrors = MirrorSheets(clients, cfg.state_dir / "mirrors.json", cfg.mirror_folder_id)
    store = ProcessedStore(cfg.state_file)
    extractor = _build_extractor(cfg)

    ledger.ensure_structure()  # 품목상세 탭 등이 아직 없던 옛 시트도 스스로 치유
    ledger.ensure_category_settings(cfg.categories)
    cats = effective_categories(cfg.categories, ledger.read_settings())
    extractor.set_category_labels(cats.labels)

    data = []
    updated = 0
    for row_no, row in ledger.read_entries():
        if row[COL_STATUS] != Status.NEEDS_REVIEW.value or FAIL_MARKER not in row[_COL_NOTE]:
            continue
        path = archived_photo(cfg, store, row)
        if not path:
            name = store.archive_name_of(row[COL_ID])
            log.warning("%s행: 보관 원본을 찾지 못해 건너뜀 (%s)", row_no, name or "이름 없음")
            continue
        try:
            ex = extractor.extract(path)
        except ExtractorError as e:
            log.warning("%s행 재추출 실패: %s", row_no, e)
            continue
        ex = apply_categories(ex, cats)

        still_ambiguous = _AMBIGUOUS_NOTE in row[_COL_NOTE]
        if not ex.is_receipt:
            new_status = Status.NOT_RECEIPT
        elif still_ambiguous or not ex.confident:
            new_status = Status.NEEDS_REVIEW
        else:
            new_status = Status.PENDING_PAYMENT
        new_note = " / ".join(
            p for p in ((_AMBIGUOUS_NOTE if still_ambiguous else ""), ex.note) if p
        )

        transacted = ex.transacted_at.strftime(_MINUTE_FMT) if ex.transacted_at else ""
        amount = str(ex.total_amount) if ex.total_amount is not None else ""
        data.append(
            {
                "range": f"원장!E{row_no}:H{row_no}",
                "values": [[ex.merchant, transacted, amount, ex.payment_method]],
            }
        )
        data.append({"range": f"원장!J{row_no}", "values": [[new_status.value]]})
        data.append({"range": f"원장!L{row_no}:M{row_no}", "values": [[new_note, ex.items_text()]]})
        vat = str(ex.vat) if ex.vat is not None else ""
        data.append(
            {
                "range": f"원장!N{row_no}:R{row_no}",
                "values": [[ex.receipt_type, ex.approval_no, vat, ex.card_issuer, ex.category]],
            }
        )
        when = transacted or row[3]  # 거래일시가 없으면 올린일시로 대체
        new_item_rows = [
            [
                row[COL_ID],
                str(seq),
                row[COL_TEAM],
                row[COL_UPLOADER],
                when,
                ex.merchant,
                it.name,
                str(it.quantity) if it.quantity is not None else "",
                str(it.amount) if it.amount is not None else "",
                it.category,
            ]
            for seq, it in enumerate(ex.line_items, start=1)
        ]
        ledger.replace_items_for(row[COL_ID], new_item_rows)
        updated += 1

    if data:
        clients.sheets.spreadsheets().values().batchUpdate(
            spreadsheetId=cfg.ledger_spreadsheet_id,
            body={"valueInputOption": "USER_ENTERED", "data": data},
        ).execute()
        _refresh_links(cfg, clients, ledger, store)
        _sync_mirrors(ledger, mirrors, ledger.read_settings())
    log.info("재추출: %d건 갱신", updated)
    return updated


def _sync_mirrors(ledger: LedgerSheet, mirrors: MirrorSheets, settings: Settings) -> None:
    rows = [row for _, row in ledger.read_entries()]
    deposits = ledger.deposits_by_team()

    by_team: dict[str, list[list[str]]] = {}
    by_person: dict[str, list[list[str]]] = {}
    for row in rows:
        by_team.setdefault(row[COL_TEAM], []).append(row)
        by_person.setdefault(row[COL_UPLOADER], []).append(row)

    for team, team_rows in by_team.items():
        mirrors.sync_team(
            team,
            team_rows,
            leader_email=settings.team_leaders.get(team, ""),
            deposits_total=deposits.get(team, 0),
        )
    for name, email in settings.member_emails.items():
        mirrors.sync_person(name, by_person.get(name, []), email)
