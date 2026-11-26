"""카테고리 혼합 분류 — 키워드 규칙이 먼저, AI 추천은 보완.

품목 단위 (품목상세 탭의 '카테고리' 열), 위에서 아래로 먼저 정해지면 끝:
  1) 품목명에 규칙 키워드가 있으면 그 카테고리.
  2) 상호명에 규칙 키워드가 있으면 그 카테고리.
     — 품목명을 먼저 보므로 "다이소에서 산 볼펜"은 상호(다이소=소모품)가 아니라
       품목(볼펜=사무용품)으로 분류된다. (v0.7.0 이전에는 둘을 붙여 한 번에 봐서
       규칙 목록 순서에 따라 상호가 이기기도 했다.)
  3) AI(Gemini)가 추천한 category — 단, labels 목록에 있는 값만 인정.
  4) 아무것도 없으면 빈칸.

영수증 단위 (원장의 '카테고리' 열 = 대시보드 집계 기준), 먼저 정해지면 끝:
  1) 분류된 품목이 있으면 금액 합이 가장 큰 카테고리 (금액이 없으면 품목 수).
  2) 상호명(+품목명 전체)에 규칙 키워드가 있으면 그 카테고리.
  3) AI 가 영수증 전체를 보고 추천한 category (labels 에 있을 때만).
  4) 빈칸.
  — 품목을 하나도 못 읽은 영수증(예: 이마트 합계만 읽힘)도 상호 규칙이나 AI 로
    분류되므로, 품목 단위로만 분류하던 때처럼 영수증 전체가 미분류로 빠지지 않는다.

키워드 비교는 대소문자를 구분하지 않는다 ("A4" 규칙이 "a4 용지"에도 걸린다).
규칙은 적힌 순서대로 비교하며 먼저 걸린 규칙이 이긴다 — 더 구체적인 키워드
("이마트24")를 일반적인 키워드("이마트")보다 위에 두면 된다.
"""

from __future__ import annotations

from dataclasses import replace

from .config import CategoryConfig
from .models import Extraction


def apply_categories(ex: Extraction, cfg: CategoryConfig) -> Extraction:
    """품목과 영수증 전체에 카테고리를 매긴 새 Extraction 을 돌려준다."""
    if not cfg.enabled:
        return ex
    new_items = [
        replace(item, category=categorize_item(item.name, item.category, ex.merchant, cfg))
        for item in ex.line_items
    ]
    receipt = receipt_category(
        ex.merchant,
        [(item.name, item.amount, item.category) for item in new_items],
        ex.category,
        cfg,
    )
    return replace(ex, line_items=new_items, category=receipt)


def match_rule(text: str, cfg: CategoryConfig) -> str:
    """text 에 걸리는 첫 규칙의 카테고리 (없으면 빈 문자열). 대소문자 무시."""
    folded = text.casefold()
    for keyword, category in cfg.rules.items():
        if keyword.casefold() in folded:
            return category
    return ""


def categorize_item(name: str, ai_category: str, merchant: str, cfg: CategoryConfig) -> str:
    """품목 하나의 카테고리 — 품목명 규칙 → 상호명 규칙 → AI 추천(목록 검증) → 빈칸."""
    return (
        match_rule(name, cfg)
        or match_rule(merchant, cfg)
        or (ai_category if ai_category in cfg.labels else "")
    )


def receipt_category(
    merchant: str,
    items: list[tuple[str, int | None, str]],
    ai_category: str,
    cfg: CategoryConfig,
) -> str:
    """영수증 한 건의 대표 카테고리. items 는 (품목명, 금액, 이미 정해진 품목 카테고리)."""
    totals: dict[str, int] = {}
    counts: dict[str, int] = {}
    for _, amount, cat in items:
        if cat in cfg.labels:
            totals[cat] = totals.get(cat, 0) + (amount or 0)
            counts[cat] = counts.get(cat, 0) + 1
    if totals:
        # 금액 합 우선, 같으면 품목 수, 그래도 같으면 먼저 나온 카테고리
        order = list(totals)
        return max(order, key=lambda c: (totals[c], counts[c], -order.index(c)))
    names = " ".join(name for name, _, _ in items)
    return (
        match_rule(merchant, cfg)
        or match_rule(names, cfg)
        or (ai_category if ai_category in cfg.labels else "")
    )
