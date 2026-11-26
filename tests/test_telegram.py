"""텔레그램 수집 로직 테스트 — 네트워크 없이 파싱·매핑·답장·유실 방지 검증."""

import hashlib
from datetime import datetime
from pathlib import Path

from receipt_ledger import telegram_source
from receipt_ledger.config import Config, ParserConfig, TelegramConfig
from receipt_ledger.models import LedgerEntry, Status
from receipt_ledger.telegram_source import (
    TelegramCollector,
    _reply_text,
    largest_photo_id,
    sender_name,
)


def test_sender_name_first_and_last():
    msg = {"from": {"first_name": "길동", "last_name": "홍"}}
    assert sender_name(msg) == "길동 홍"


def test_sender_name_falls_back_to_username():
    msg = {"from": {"username": "gildong", "id": 5}}
    assert sender_name(msg) == "gildong"


def test_sender_name_last_resort_id():
    assert sender_name({"from": {"id": 42}}) == "user42"


def test_largest_photo_id_picks_last():
    msg = {"photo": [{"file_id": "small"}, {"file_id": "big"}]}
    assert largest_photo_id(msg) == "big"


def test_non_photo_message_has_no_photo_id():
    assert largest_photo_id({"text": "안녕"}) is None


def test_image_sent_as_document_is_accepted():
    """'파일'로 전송한 무압축 이미지도 영수증으로 받아야 한다."""
    msg = {"document": {"file_id": "doc1", "mime_type": "image/jpeg"}}
    assert largest_photo_id(msg) == "doc1"


def test_non_image_document_is_ignored():
    msg = {"document": {"file_id": "doc2", "mime_type": "application/pdf"}}
    assert largest_photo_id(msg) is None


def test_team_mapping_by_chat_id():
    tg = TelegramConfig(bot_token="t", teams={"-100111": "home", "-100222": "아내"})
    assert tg.team_of(-100111) == "home"
    assert tg.team_of(-100222) == "아내"
    assert tg.team_of(-100999) is None
    assert tg.enabled


def test_disabled_when_no_token():
    assert not TelegramConfig().enabled


def _entry(status, **kw):
    base = dict(
        entry_id="x",
        team="home",
        uploader="홍길동",
        uploaded_at=None,
        merchant="",
        transacted_at=None,
        total_amount=None,
        payment_method="",
        original_link="",
        status=status,
    )
    base.update(kw)
    return LedgerEntry(**base)


def test_reply_text_paid_pending():
    e = _entry(Status.PENDING_PAYMENT, merchant="스타벅스", total_amount=4500)
    assert _reply_text(e) == "✅ 홍길동 · 스타벅스 · 4,500원 기록됨 (지급대기)"


def test_reply_text_not_receipt():
    assert "영수증이 아닌" in _reply_text(_entry(Status.NOT_RECEIPT))


def test_reply_text_needs_review():
    e = _entry(Status.NEEDS_REVIEW, note="흐림")
    assert "확인필요" in _reply_text(e) and "흐림" in _reply_text(e)


# ---------- 수집 흐름 통합 테스트 (가짜 텔레그램 클라이언트) ----------


class FakeClient:
    """네트워크 없이 다운로드·답장만 흉내내는 텔레그램 클라이언트."""

    def __init__(self):
        self.sent: list[str] = []

    def download_photo(self, file_id: str, dest_dir: Path) -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)
        p = dest_dir / f"{file_id}.jpg"
        p.write_bytes(b"receipt-image-" + file_id.encode())
        return p

    def send_message(self, chat_id: int, text: str) -> None:
        self.sent.append(text)


def _collector(tmp_path, monkeypatch) -> tuple[TelegramCollector, FakeClient]:
    cfg = Config(
        watch_dir=tmp_path / "watch",
        archive_dir=tmp_path / "archive",
        drive_archive_folder_id="",
        ledger_spreadsheet_id="sheet-id",
        gemini_api_key="",
        gemini_model="x",
        dry_run=False,
        state_dir=tmp_path / "state",
        parser=ParserConfig(),
        telegram=TelegramConfig(bot_token="tok", teams={"-100": "home"}),
    )
    fake = FakeClient()
    collector = TelegramCollector(cfg, client=fake)
    return collector, fake


def _photo_msg():
    return {
        "chat": {"id": -100, "title": "영수증-home"},
        "from": {"first_name": "길동"},
        "date": int(datetime(2026, 8, 31, 12, 0).timestamp()),
        "photo": [{"file_id": "f1"}],
        "caption": "회식",
    }


def test_processing_failure_rescues_photo_and_warns(tmp_path, monkeypatch):
    collector, fake = _collector(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("시트 장애")

    monkeypatch.setattr(telegram_source, "record_uploads", boom)
    monkeypatch.setattr(collector._ledger, "read_settings", lambda: None, raising=False)
    collector._handle_message(_photo_msg())

    rescued = list((tmp_path / "state" / "failed").glob("home_길동_*.jpg"))
    assert len(rescued) == 1  # 원본이 유실되지 않고 구조됨
    assert any("오류" in t for t in fake.sent)


def test_unmapped_chat_is_ignored(tmp_path, monkeypatch):
    collector, fake = _collector(tmp_path, monkeypatch)
    msg = _photo_msg()
    msg["chat"]["id"] = -999  # 매핑 안 된 방
    collector._handle_message(msg)
    assert fake.sent == []


def test_duplicate_photo_gets_informative_reply(tmp_path, monkeypatch):
    collector, fake = _collector(tmp_path, monkeypatch)
    # 같은 파일을 미리 '처리됨'으로 기록
    sha = hashlib.sha256(b"receipt-image-f1").hexdigest()
    collector._store.mark(sha, sha[:12])
    collector._handle_message(_photo_msg())
    assert any("이미 기록" in t for t in fake.sent)


# ---------- FR-14: 요약 조회 명령 ----------


def _fake_ledger_rows():
    return [
        (2, ["id1", "home", "길동", "", "스타벅스", "", "4500", "", "", "지급대기", "", "", ""]),
        (3, ["id2", "home", "길동", "", "다이소", "", "10000", "", "", "지급완료", "9/7", "", ""]),
    ]


def test_summary_command_replies_team_status(tmp_path, monkeypatch):
    collector, fake = _collector(tmp_path, monkeypatch)
    monkeypatch.setattr(collector._ledger, "read_entries", _fake_ledger_rows, raising=False)
    monkeypatch.setattr(
        collector._ledger, "deposits_by_team", lambda: {"home": 50000}, raising=False
    )
    msg = {"chat": {"id": -100, "title": "t"}, "from": {"first_name": "길동"}, "text": "잔액"}
    collector._handle_message(msg)
    assert any("잔액 40,000원" in t and "지급대기 1건" in t for t in fake.sent)


def test_summary_command_with_bot_mention(tmp_path, monkeypatch):
    collector, fake = _collector(tmp_path, monkeypatch)
    monkeypatch.setattr(collector._ledger, "read_entries", _fake_ledger_rows, raising=False)
    monkeypatch.setattr(collector._ledger, "deposits_by_team", lambda: {}, raising=False)
    msg = {"chat": {"id": -100, "title": "t"}, "from": {}, "text": "/summary@my_bot"}
    collector._handle_message(msg)
    assert any("home 팀 현황" in t for t in fake.sent)


def test_ordinary_text_gets_no_reply(tmp_path, monkeypatch):
    collector, fake = _collector(tmp_path, monkeypatch)
    msg = {"chat": {"id": -100, "title": "t"}, "from": {}, "text": "오늘 회식 어디로?"}
    collector._handle_message(msg)
    assert fake.sent == []


# ---------- FR-13: 지급완료/반려 방 알림 ----------


def test_leader_paid_update_is_announced(tmp_path, monkeypatch):
    collector, fake = _collector(tmp_path, monkeypatch)
    paid = [
        "id2",
        "home",
        "길동",
        "",
        "스타벅스",
        "",
        "4500",
        "",
        "",
        "지급완료",
        "2026-09-07",
        "",
        "",
    ]
    monkeypatch.setattr(collector._ledger, "read_entries", lambda: [(2, paid)], raising=False)
    monkeypatch.setattr(collector._ledger, "apply_leader_updates", lambda u: [paid], raising=False)
    monkeypatch.setattr(collector._ledger, "read_settings", lambda: None, raising=False)
    monkeypatch.setattr(
        collector._ledger, "deposits_by_team", lambda: {"home": 50000}, raising=False
    )
    monkeypatch.setattr(
        collector._mirrors,
        "read_leader_updates",
        lambda teams: {"id2": ("지급완료", "")},
        raising=False,
    )
    monkeypatch.setattr(telegram_source, "_sync_mirrors", lambda *a, **k: None)
    collector._sync_leaders_now()
    joined = " ".join(fake.sent)
    assert "지급완료" in joined and "스타벅스" in joined and "4,500원" in joined
    assert "잔액" in joined  # 알림 꼬리에 팀 요약이 붙는다


def test_rejected_update_is_announced(tmp_path, monkeypatch):
    collector, fake = _collector(tmp_path, monkeypatch)
    rej = ["id3", "home", "길동", "", "편의점", "", "3000", "", "", "반려", "", "", ""]
    monkeypatch.setattr(collector._ledger, "read_entries", lambda: [(2, rej)], raising=False)
    monkeypatch.setattr(collector._ledger, "apply_leader_updates", lambda u: [rej], raising=False)
    monkeypatch.setattr(collector._ledger, "read_settings", lambda: None, raising=False)
    monkeypatch.setattr(collector._ledger, "deposits_by_team", lambda: {}, raising=False)
    monkeypatch.setattr(
        collector._mirrors,
        "read_leader_updates",
        lambda teams: {"id3": ("반려", "")},
        raising=False,
    )
    monkeypatch.setattr(telegram_source, "_sync_mirrors", lambda *a, **k: None)
    collector._sync_leaders_now()
    assert any("반려" in t and "편의점" in t for t in fake.sent)


def test_status_notification_can_be_disabled(tmp_path, monkeypatch):
    """notify_status_change=false 면 지급완료여도 방에 알리지 않는다."""
    collector, fake = _collector(tmp_path, monkeypatch)
    collector._tg.notify_status_change = False
    paid = ["id2", "home", "길동", "", "스타벅스", "", "4500", "", "", "지급완료", "", "", ""]
    monkeypatch.setattr(collector._ledger, "read_entries", lambda: [(2, paid)], raising=False)
    monkeypatch.setattr(collector._ledger, "apply_leader_updates", lambda u: [paid], raising=False)
    monkeypatch.setattr(collector._ledger, "read_settings", lambda: None, raising=False)
    monkeypatch.setattr(collector._mirrors, "read_leader_updates", lambda teams: {}, raising=False)
    monkeypatch.setattr(telegram_source, "_sync_mirrors", lambda *a, **k: None)
    collector._sync_leaders_now()
    assert fake.sent == []


# ---------- v0.8.1: 주기 점검 때 빈 원본링크 보충 ----------


def _bare_collector(minutes=5):
    from types import SimpleNamespace

    from receipt_ledger.telegram_source import TelegramCollector

    c = TelegramCollector.__new__(TelegramCollector)
    c._cfg = SimpleNamespace()
    c._tg = SimpleNamespace(leader_sync_minutes=minutes)
    c._last_leader_sync = -1e12  # 마지막 점검이 아주 오래전
    c._clients = c._ledger = c._mirrors = c._store = object()
    c._sync_leaders_now = lambda: setattr(c, "_last_leader_sync", 1e18)
    c._ledger = type("L", (), {"read_settings": lambda self: None})()
    return c


def test_periodic_check_refreshes_links_and_resyncs_mirrors(monkeypatch):
    import receipt_ledger.telegram_source as ts

    calls = []
    monkeypatch.setattr(ts, "_refresh_links", lambda *a: calls.append("refresh") or 1)
    monkeypatch.setattr(ts, "_sync_mirrors", lambda *a: calls.append("mirrors"))
    _bare_collector()._maybe_sync_leaders()
    assert calls == ["refresh", "mirrors"]


def test_periodic_check_skips_mirror_sync_when_nothing_filled(monkeypatch):
    import receipt_ledger.telegram_source as ts

    calls = []
    monkeypatch.setattr(ts, "_refresh_links", lambda *a: calls.append("refresh") or 0)
    monkeypatch.setattr(ts, "_sync_mirrors", lambda *a: calls.append("mirrors"))
    _bare_collector()._maybe_sync_leaders()
    assert calls == ["refresh"]


def test_periodic_link_failure_does_not_crash(monkeypatch):
    import receipt_ledger.telegram_source as ts

    def boom(*a):
        raise RuntimeError("drive down")

    monkeypatch.setattr(ts, "_refresh_links", boom)
    _bare_collector()._maybe_sync_leaders()  # 예외가 밖으로 나오지 않아야 한다
