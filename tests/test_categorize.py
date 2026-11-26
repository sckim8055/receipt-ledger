"""혼합 카테고리 분류 — 규칙 우선, AI 보완, 목록 검증."""

from receipt_ledger.categorize import apply_categories
from receipt_ledger.config import CategoryConfig
from receipt_ledger.models import Extraction, LineItem

CFG = CategoryConfig(
    labels=["식비", "소모품", "교통", "기타"],
    rules={"커피": "식비", "다이소": "소모품"},
)


def _ex(merchant: str, items: list[LineItem]) -> Extraction:
    return Extraction(is_receipt=True, merchant=merchant, line_items=items)


def test_rule_on_item_name_wins_over_ai():
    ex = _ex("아무상점", [LineItem("아이스커피", category="교통")])  # AI 가 엉뚱하게 교통이라 해도
    out = apply_categories(ex, CFG)
    assert out.line_items[0].category == "식비"  # 키워드 규칙이 이긴다


def test_rule_on_merchant_applies_to_all_items():
    ex = _ex("다이소 강남점", [LineItem("건전지"), LineItem("수납함")])
    out = apply_categories(ex, CFG)
    assert [i.category for i in out.line_items] == ["소모품", "소모품"]


def test_ai_value_kept_only_if_in_labels():
    ex = _ex("상점", [LineItem("품목A", category="교통"), LineItem("품목B", category="유흥비")])
    out = apply_categories(ex, CFG)
    assert out.line_items[0].category == "교통"  # 목록에 있음 → 인정
    assert out.line_items[1].category == ""  # 목록 밖 창작 값 → 빈칸으로


def test_disabled_when_labels_empty():
    ex = _ex("커피집", [LineItem("아메리카노", category="식비")])
    out = apply_categories(ex, CategoryConfig())
    assert out.line_items[0].category == "식비"  # 손대지 않고 그대로 반환


def test_rule_order_first_match_wins():
    cfg = CategoryConfig(labels=["A", "B"], rules={"커피": "A", "커피믹스": "B"})
    ex = _ex("상점", [LineItem("커피믹스 1박스")])
    out = apply_categories(ex, cfg)
    assert out.line_items[0].category == "A"  # 먼저 적힌 규칙이 이긴다 (문서화된 동작)


# ---------- v0.7.0: 품목명 우선·대소문자 무시·영수증 대표 카테고리 ----------

from receipt_ledger.categorize import receipt_category  # noqa: E402

CFG2 = CategoryConfig(
    labels=["식비", "카페/간식", "식자재", "소모품", "사무용품"],
    rules={
        "다이소": "소모품",
        "볼펜": "사무용품",
        "a4": "사무용품",
        "이마트": "식자재",
        "커피": "카페/간식",
    },
)


def test_item_name_rule_beats_merchant_rule_regardless_of_order():
    # 규칙 목록에서는 다이소가 볼펜보다 위지만, 품목명을 먼저 본다
    out = apply_categories(_ex("다이소 구로점", [LineItem("모나미 볼펜")]), CFG2)
    assert out.line_items[0].category == "사무용품"


def test_rule_match_is_case_insensitive():
    out = apply_categories(_ex("문구점", [LineItem("A4 복사지")]), CFG2)
    assert out.line_items[0].category == "사무용품"


def test_receipt_category_is_largest_amount():
    ex = _ex(
        "편의점",
        [
            LineItem("커피", amount=2000),
            LineItem("볼펜", amount=1500),
            LineItem("볼펜", amount=1500),
        ],
    )
    assert apply_categories(ex, CFG2).category == "사무용품"  # 3000 > 2000


def test_receipt_without_items_uses_merchant_rule():
    """이마트 영수증처럼 품목을 못 읽어도 상호 규칙으로 분류된다 (실제 미분류 사례)."""
    ex = _ex("이마트 구로점", [])
    assert apply_categories(ex, CFG2).category == "식자재"


def test_receipt_falls_back_to_ai_hint_only_if_in_labels():
    ex = Extraction(is_receipt=True, merchant="알수없는가게", category="식비")
    assert apply_categories(ex, CFG2).category == "식비"
    ex2 = Extraction(is_receipt=True, merchant="알수없는가게", category="유흥비")
    assert apply_categories(ex2, CFG2).category == ""


def test_receipt_category_uses_item_count_when_amounts_missing():
    items = [("a", None, "식비"), ("b", None, "식비"), ("c", None, "소모품")]
    assert receipt_category("가게", items, "", CFG2) == "식비"
