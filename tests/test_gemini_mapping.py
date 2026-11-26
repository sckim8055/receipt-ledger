"""Gemini 응답 → Extraction 매핑 테스트 (네트워크 없이 매핑 로직만)."""

from receipt_ledger.extractor.gemini import GeminiExtractor
from receipt_ledger.models import LineItem


def _map(raw: dict):
    return GeminiExtractor._to_extraction(raw)


def test_full_receipt_with_line_items():
    ex = _map(
        {
            "is_receipt": True,
            "merchant": "서울가산디지털우체국",
            "transacted_at": "2026-08-21 10:42",
            "total_amount": 8580,
            "payment_method": "신용카드 (586*)",
            "confident": True,
            "note": "",
            "line_items": [
                {"name": "등기 익일특급 (고려대학교)", "amount": 3990, "quantity": 1},
                {"name": "등기 익일특급 (성균관대학교)", "amount": 4590},
            ],
        }
    )
    assert ex.is_receipt and ex.confident
    assert ex.total_amount == 8580
    assert len(ex.line_items) == 2
    assert (
        ex.items_text()
        == "등기 익일특급 (고려대학교) 3,990원 ; 등기 익일특급 (성균관대학교) 4,590원"
    )


def test_abnormal_amount_demoted_to_needs_review():
    ex = _map({"is_receipt": True, "confident": True, "total_amount": 999_999_999_999})
    assert ex.total_amount is None
    assert not ex.confident


def test_bad_line_items_are_dropped_silently():
    ex = _map(
        {
            "is_receipt": True,
            "confident": True,
            "line_items": [
                {"name": ""},  # 이름 없음 → 버림
                "문자열",  # dict 아님 → 버림
                {"name": "정상 품목", "amount": -5},  # 음수 금액 → 금액만 무시
            ],
        }
    )
    assert ex.line_items == [LineItem(name="정상 품목", amount=None, quantity=None)]


def test_payment_detail_fields_are_mapped():
    ex = _map(
        {
            "is_receipt": True,
            "confident": True,
            "receipt_type": "현금영수증",
            "approval_no": "123456789",
            "vat": 780,
            "card_issuer": "신한카드",
            "line_items": [{"name": "커피", "amount": 4500, "category": "식비"}],
        }
    )
    assert ex.receipt_type == "현금영수증"
    assert ex.approval_no == "123456789"
    assert ex.vat == 780
    assert ex.card_issuer == "신한카드"
    assert ex.line_items[0].category == "식비"  # AI 추천값은 일단 통과 (검증은 categorize)


def test_abnormal_vat_is_dropped():
    ex = _map({"is_receipt": True, "confident": True, "vat": -5})
    assert ex.vat is None


def test_line_item_render_variants():
    assert LineItem("커피").render() == "커피"
    assert LineItem("커피", amount=4500).render() == "커피 4,500원"
    assert LineItem("커피", amount=9000, quantity=2).render() == "커피 x2 9,000원"


def test_top_level_category_is_mapped():
    from receipt_ledger.extractor.gemini import GeminiExtractor

    ex = GeminiExtractor._to_extraction(
        {"is_receipt": True, "confident": True, "category": " 식자재 "}
    )
    assert ex.category == "식자재"


def test_category_labels_can_be_changed_at_runtime():
    from receipt_ledger.extractor.gemini import GeminiExtractor

    g = GeminiExtractor("k", "m", ["식비"])
    assert "식비" in g._prompt
    g.set_category_labels(["식대", "교통"])
    assert "식대, 교통" in g._prompt and "목록: 식비" not in g._prompt
    g.set_category_labels([])
    assert "분류 규칙" not in g._prompt
