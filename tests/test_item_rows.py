"""LedgerEntry.to_item_rows() — 품목상세 탭에 한 줄씩 풀어내는 로직만 검증."""

from datetime import datetime

from receipt_ledger.models import ITEM_HEADER, LedgerEntry, LineItem, Status


def _entry(**overrides) -> LedgerEntry:
    base = dict(
        entry_id="abc123",
        team="1팀",
        uploader="김철수",
        uploaded_at=datetime(2026, 8, 21, 14, 31),
        merchant="스타벅스 강남점",
        transacted_at=datetime(2026, 8, 21, 14, 30),
        total_amount=12500,
        payment_method="신용카드 (1234)",
        original_link="",
        status=Status.PENDING_PAYMENT,
    )
    base.update(overrides)
    return LedgerEntry(**base)


def test_each_line_item_becomes_its_own_row():
    entry = _entry(
        line_items=[
            LineItem("아메리카노", amount=4500, quantity=2),
            LineItem("케이크", amount=6500),
        ]
    )
    rows = entry.to_item_rows()

    assert len(rows) == 2  # 한 셀에 뭉치지 않고 품목 수만큼 행이 생긴다
    assert rows[0] == [
        "abc123",
        "1",
        "1팀",
        "김철수",
        "2026-08-21 14:30",
        "스타벅스 강남점",
        "아메리카노",
        "2",
        "4500",
        "",
    ]
    assert rows[1][1] == "2"  # 순번이 1부터 증가
    assert rows[1][6:9] == ["케이크", "", "6500"]  # 수량 없으면 빈 문자열
    assert rows[0][-1] == "" and rows[1][-1] == ""  # 카테고리는 항상 비워둔다 — 사용자 몫


def test_no_line_items_yields_no_rows():
    assert _entry(line_items=[]).to_item_rows() == []


def test_missing_transacted_at_falls_back_to_uploaded_at():
    entry = _entry(transacted_at=None, line_items=[LineItem("품목")])
    rows = entry.to_item_rows()
    assert rows[0][4] == "2026-08-21 14:31"  # 올린일시로 대체


def test_item_header_matches_row_shape():
    entry = _entry(line_items=[LineItem("품목", amount=1000)])
    assert len(entry.to_item_rows()[0]) == len(ITEM_HEADER)
