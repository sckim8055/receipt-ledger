"""dry-run 통합 테스트 — 수집부터 보고서까지, 시트·구글 없이 끝까지 돈다."""

import csv
from pathlib import Path

from receipt_ledger.config import Config, ParserConfig, TelegramConfig
from receipt_ledger.models import Status
from receipt_ledger.pipeline import run_once

FIXTURES = Path(__file__).parent / "fixtures"


def _make_config(tmp_path: Path) -> Config:
    watch = tmp_path / "watch"
    team_dir = watch / "1팀"
    team_dir.mkdir(parents=True)
    (team_dir / "chat.txt").write_text(
        (FIXTURES / "sample_export_pc.txt").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (team_dir / "KakaoTalk_Photo_2026-08-21-14-31-07.jpeg").write_bytes(b"img-1")
    (team_dir / "KakaoTalk_Photo_2026-08-21-17-02-33.jpeg").write_bytes(b"img-2")
    return Config(
        watch_dir=watch,
        archive_dir=tmp_path / "archive",
        drive_archive_folder_id="",
        ledger_spreadsheet_id="",
        gemini_api_key="",  # NullExtractor 로 동작
        gemini_model="gemini-3.5-flash",
        dry_run=True,
        state_dir=tmp_path / "state",
        parser=ParserConfig(),
        telegram=TelegramConfig(),
    )


def test_dryrun_produces_report_and_touches_nothing(tmp_path):
    cfg = _make_config(tmp_path)
    report = run_once(cfg)

    assert len(report.processed) == 2
    assert report.skipped_duplicates == 0
    # 엔진 미설정이므로 전부 확인필요로 강등되어야 안전하다
    assert all(e.status is Status.NEEDS_REVIEW for e in report.processed)
    # dry-run 은 원본을 옮기지 않는다
    assert (cfg.watch_dir / "1팀" / "KakaoTalk_Photo_2026-08-21-14-31-07.jpeg").exists()
    # 보고서 CSV 생성 확인 (원장 미리보기 + 품목상세 미리보기, 두 개 생성)
    reports = list(cfg.report_dir.glob("dryrun_[0-9]*.csv"))
    assert len(reports) == 1
    with reports[0].open(encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    assert rows[0][0] == "ID"
    assert len(rows) == 3

    item_reports = list(cfg.report_dir.glob("dryrun_items_*.csv"))
    assert len(item_reports) == 1
    with item_reports[0].open(encoding="utf-8-sig") as f:
        item_rows = list(csv.reader(f))
    assert item_rows[0][0] == "원장ID"
    # 엔진 미설정(NullExtractor)이라 품목이 없으므로 헤더만 있어야 한다
    assert len(item_rows) == 1


def test_overlapping_exports_do_not_duplicate_or_ambiguate(tmp_path):
    """같은 방을 여러 번 내보낸 txt 가 한 폴더에 있어도 결과는 한 번 내보낸 것과 같아야 한다."""
    cfg = _make_config(tmp_path)
    team_dir = cfg.watch_dir / "1팀"
    # 같은 내용의 내보내기 파일을 두 개 더 추가 (총 3벌 — 실제 사용자 폴더에서 발견된 상황)
    original = (team_dir / "chat.txt").read_text(encoding="utf-8")
    (team_dir / "chat2.txt").write_text(original, encoding="utf-8")
    (team_dir / "chat3.txt").write_text(original, encoding="utf-8")

    report = run_once(cfg)
    assert len(report.processed) == 2  # 중복 메시지가 합쳐져 사진 2장 그대로
    # 중복 메시지 탓에 '같은 분에 후보 여럿'으로 오판되어 확인필요가 되면 안 된다
    assert all("사진 여러 장" not in e.note for e in report.processed)


def test_dryrun_is_idempotent_without_marking(tmp_path):
    """dry-run 은 처리 이력을 남기지 않는다 — 실제 실행이 나중에 전부 처리하도록."""
    cfg = _make_config(tmp_path)
    first = run_once(cfg)
    second = run_once(cfg)
    assert len(first.processed) == 2
    assert len(second.processed) == 2  # dry-run 반복 시에도 같은 결과
