"""카톡 내보내기 파서 테스트 — 포맷이 바뀌면 여기가 먼저 깨진다."""

from datetime import datetime
from pathlib import Path

import pytest

from receipt_ledger.kakao_parser import ParseError, parse_export

FIXTURES = Path(__file__).parent / "fixtures"
MARKERS = ["사진"]


def test_pc_format_parses_all_messages():
    messages = parse_export(FIXTURES / "sample_export_pc.txt", MARKERS)
    assert len(messages) == 8


def test_pc_format_photo_detection():
    messages = parse_export(FIXTURES / "sample_export_pc.txt", MARKERS)
    photos = [m for m in messages if m.is_photo]
    assert len(photos) == 4
    assert photos[0].sender == "김지훈"
    assert photos[0].sent_at == datetime(2026, 8, 21, 14, 31)


def test_pc_format_afternoon_conversion():
    messages = parse_export(FIXTURES / "sample_export_pc.txt", MARKERS)
    seoyeon = [m for m in messages if m.sender == "박서연" and m.is_photo]
    assert seoyeon[0].sent_at == datetime(2026, 8, 21, 17, 2)


def test_pc_format_morning_hours():
    messages = parse_export(FIXTURES / "sample_export_pc.txt", MARKERS)
    morning = [m for m in messages if m.sent_at == datetime(2026, 8, 22, 9, 15)]
    assert len(morning) == 2


def test_mobile_format():
    messages = parse_export(FIXTURES / "sample_export_mobile.txt", MARKERS)
    assert len(messages) == 4
    assert sum(m.is_photo for m in messages) == 3
    assert messages[0].sent_at == datetime(2026, 8, 21, 14, 31)


def test_text_message_is_not_photo():
    messages = parse_export(FIXTURES / "sample_export_pc.txt", MARKERS)
    texts = [m for m in messages if not m.is_photo]
    assert "오늘 회식 영수증이요~" in [m.text for m in texts]


def test_unknown_format_raises(tmp_path):
    bad = tmp_path / "bad.txt"
    bad.write_text("이건 카톡 내보내기가 아닙니다\n그냥 텍스트\n", encoding="utf-8")
    with pytest.raises(ParseError):
        parse_export(bad, MARKERS)


def test_cp949_encoding(tmp_path):
    content = "--------------- 2026년 8월 21일 금요일 ---------------\n[김지훈] [오후 2:31] 사진\n"
    f = tmp_path / "cp949.txt"
    f.write_bytes(content.encode("cp949"))
    messages = parse_export(f, MARKERS)
    assert messages[0].is_photo
