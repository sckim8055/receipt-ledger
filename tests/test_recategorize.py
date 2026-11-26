"""recategorize 의 순수 계산부·설정 탭 연동 테스트 — 실제 원장에서 미분류였던 사례 기반."""

import pytest

from receipt_ledger.config import CategoryConfig
from receipt_ledger.models import LEDGER_HEADER, Extraction, LineItem
from receipt_ledger.recategorize import (
    _names_from_items_text,
    parse_renames,
    recompute,
)
from receipt_ledger.storage.sheets import LedgerSheet, Settings, effective_categories

CATS = CategoryConfig(
    labels=["식비", "카페/간식", "식자재", "소모품"],
    rules={"카페": "카페/간식", "커피": "카페/간식", "이마트": "식자재", "농협": "식자재"},
)


def _row(entry_id, merchant, status="지급대기", note="", items="", category=""):
    r = [""] * len(LEDGER_HEADER)
    r[0], r[1], r[2], r[3], r[4] = entry_id, "home", "Paul", "2026-09-07 15:32", merchant
    r[9], r[11], r[12], r[17] = status, note, items, category
    return r


def _item(entry_id, seq, name, amount, cat="", merchant="가게"):
    return [entry_id, str(seq), "home", "Paul", "2026-09-02 14:33", merchant, name, "1",
            str(amount), cat]


def test_old_rows_without_category_get_filled():
    entries = [
        (2, _row("a1", "아티제 선릉점")),  # 분류 기능 생기기 전 기록
        (3, _row("b2", "이마트 구로점")),  # 품목을 못 읽은 영수증
        (4, _row("c3", "파하르커피", items="대추차 ; 디카페인 콜롬비아 x4 ; 스콘 3,500원")),
    ]
    items = [_item("a1", 1, "카모마일", 5800), _item("a1", 2, "카페아메리카노", 4900)]
    upd, new_items, rep = recompute(entries, items, CATS)
    assert upd == {2: "카페/간식", 3: "식자재", 4: "카페/간식"}
    assert [r[9] for r in new_items] == ["", "카페/간식"]  # 카모마일은 규칙·AI 모두 없음 → 빈칸
    assert rep.receipt_changes == 3 and rep.item_changes == 1


def test_unknown_receipt_stays_empty_honestly():
    entries = [(2, _row("d4", ""))]  # 상호도 못 읽은 영수증
    items = [_item("d4", 1, "포테이토", ""), _item("d4", 2, "콜라(R)", "")]
    upd, _, _ = recompute(entries, items, CATS)
    assert upd == {}  # 억지로 채우지 않는다


def test_not_receipt_and_failed_rows_are_skipped():
    entries = [
        (2, _row("e5", "kt", status="영수증아님")),
        (3, _row("f6", "", status="확인필요", note="추출 실패: Gemini 오류 응답 503")),
    ]
    upd, _, rep = recompute(entries, [], CATS)
    assert upd == {} and rep.skipped_failed == 1 and rep.receipts_total == 0


def test_deleted_category_values_are_recomputed():
    entries = [(2, _row("g7", "동네가게", category="교통"))]  # '교통'은 목록에서 삭제됨
    items = [_item("g7", 1, "아이스커피", 3000, cat="교통")]
    upd, new_items, _ = recompute(entries, items, CATS)
    assert new_items[0][9] == "카페/간식" and upd == {2: "카페/간식"}


def test_rename_applies_to_existing_values():
    cats = CategoryConfig(labels=["식대", "식자재"], rules={})
    entries = [(2, _row("h8", "식당", category="식비"))]
    items = [_item("h8", 1, "국밥", 9000, cat="식비")]
    upd, new_items, _ = recompute(entries, items, cats, renames={"식비": "식대"})
    assert new_items[0][9] == "식대" and upd == {2: "식대"}


def test_only_empty_keeps_existing_valid_values():
    entries = [(2, _row("i9", "이마트", category="소모품"))]  # 사람이 고친 값이라고 가정
    items = [_item("i9", 1, "커피", 3000, cat="소모품")]
    upd, new_items, _ = recompute(entries, items, CATS, only_empty=True)
    assert upd == {} and new_items[0][9] == "소모품"


def test_ai_results_replace_items_but_not_amounts():
    entries = [(2, _row("j1", "이마트 구로점"))]
    ex = Extraction(
        is_receipt=True,
        merchant="이마트 구로점",
        line_items=[LineItem("두부", amount=2000, category="식자재")],
        category="식자재",
    )
    upd, new_items, rep = recompute(entries, [], CATS, ai_results={"j1": ex})
    assert len(new_items) == 1 and new_items[0][6] == "두부" and new_items[0][9] == "식자재"
    assert upd == {2: "식자재"}


def test_ai_without_items_keeps_existing_rows():
    entries = [(2, _row("k2", "가게"))]
    items = [_item("k2", 1, "기존품목", 1000, cat="식비")]
    ex = Extraction(is_receipt=True, merchant="가게", line_items=[], category="식비")
    _, new_items, _ = recompute(entries, items, CATS, ai_results={"k2": ex})
    assert [r[6] for r in new_items] == ["기존품목"]


def test_items_of_unknown_ledger_ids_are_preserved():
    _, new_items, _ = recompute([], [_item("zz", 1, "고아행", 100)], CATS)
    assert len(new_items) == 1


def test_parse_renames():
    assert parse_renames(["식비=식대", "기타="]) == {"식비": "식대", "기타": ""}
    with pytest.raises(ValueError):
        parse_renames(["식비"])


def test_names_from_items_text():
    assert _names_from_items_text("대추차 ; 디카페인 x4 ; 스콘 3,500원") == [
        "대추차",
        "디카페인",
        "스콘",
    ]


# ---------- 설정 탭 연동 ----------


def test_effective_categories_prefers_settings_tab():
    base = CategoryConfig(labels=["A"], rules={"x": "A"})
    s = Settings(category_labels=["식대", "교통"], category_rules={"택시": "교통", "오타": "교퉁"})
    eff = effective_categories(base, s)
    assert eff.labels == ["식대", "교통"]
    assert eff.rules == {"택시": "교통"}  # 목록에 없는 카테고리를 가리키는 규칙은 버림
    assert effective_categories(base, Settings()) is base
    assert effective_categories(base, None) is base


def test_read_settings_parses_category_columns(monkeypatch):
    ledger = LedgerSheet.__new__(LedgerSheet)
    rows = [
        ["1팀", "팀장", "a@b.c", "", "", "", "", "", "", "", "식비", "", "국밥", "식비"],
        ["", "", "", "", "", "", "", "", "", "", "교통", "", "Taxi", "교통"],
        ["", "", "", "", "", "", "", "", "", "", "", "", "국밥", "교통"],  # 중복 키워드 무시
    ]
    monkeypatch.setattr(ledger, "_read", lambda rng: rows)
    s = ledger.read_settings()
    assert s.team_leaders == {"1팀": "a@b.c"}
    assert s.category_labels == ["식비", "교통"]
    assert s.category_rules == {"국밥": "식비", "Taxi": "교통"}


def test_ensure_category_settings_seeds_only_when_empty(monkeypatch):
    ledger = LedgerSheet.__new__(LedgerSheet)
    writes = []
    monkeypatch.setattr(ledger, "_write", lambda rng, v: writes.append(rng))
    monkeypatch.setattr(ledger, "_read", lambda rng: [])
    assert ledger.ensure_category_settings(CATS) is True
    assert any(w.startswith("설정!K2") for w in writes)
    assert any(w.startswith("설정!M2") for w in writes)

    writes.clear()
    monkeypatch.setattr(ledger, "_read", lambda rng: [["식비"]])  # 이미 사람이 관리 중
    assert ledger.ensure_category_settings(CATS) is False
    assert writes == ["설정!J1:N1"]  # 머리글만 쓰고 내용은 안 건드림


def test_rename_in_settings(monkeypatch):
    ledger = LedgerSheet.__new__(LedgerSheet)
    written = {}
    monkeypatch.setattr(ledger, "_read", lambda rng: [["식비", "", "국밥", "식비"], ["교통"]])
    monkeypatch.setattr(ledger, "_write", lambda rng, v: written.update({rng: v}))
    n = ledger.rename_categories_in_settings({"식비": "식대"})
    assert n == 2
    assert written["설정!K2:N3"][0] == ["식대", "", "국밥", "식대"]
