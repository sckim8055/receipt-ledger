"""Gemini 구현체 — 영수증 판정과 핵심 필드 추출을 호출 한 번으로.

REST API 를 직접 호출한다 (별도 SDK 의존 없음). 응답은 JSON 스키마로
강제해 파싱 실패 가능성을 줄인다.
"""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
import time
from datetime import datetime
from pathlib import Path

import requests

from ..models import Extraction, LineItem
from . import ExtractorError, ReceiptExtractor

log = logging.getLogger(__name__)

_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
_TIMEOUT_SECONDS = 90
_MAX_AMOUNT = 100_000_000  # 1억 원 초과 금액은 오독으로 간주
_TRANSIENT_STATUSES = {500, 502, 503, 504}  # 구글 쪽 일시 장애 — 재시도 대상
# 시도 사이 대기(초); 마지막 0 = 더 기다리지 않고 포기.
# v0.7.0: 3회(약 20초)로는 Gemini 과부하(503)를 못 넘긴 건이 실제로 생겨 4회(약 65초)로 늘림.
_RETRY_WAITS = (5, 15, 45, 0)

_PROMPT = """당신은 한국 영수증 정리 도우미입니다. 첨부된 사진을 보고 JSON 으로만 답하세요.

판단 기준:
- is_receipt: 결제 영수증(카드전표, 현금영수증, 간이영수증 포함)이면 true.
  메뉴판, 일상 사진, 상품 사진, 계좌이체 화면은 false.
- merchant: 상호명 (지점명 포함, 없으면 빈 문자열)
- transacted_at: 결제 일시 "YYYY-MM-DD HH:MM" (시각을 모르면 "YYYY-MM-DD", 아예 없으면 빈 문자열)
- total_amount: 최종 결제 금액, 원 단위 정수 (합계/총액. 없으면 null)
- payment_method: "신용카드 (1234)" 처럼 수단과 카드 뒷4자리. 모르면 빈 문자열.
- receipt_type: 영수증 종류. "신용카드전표" / "현금영수증" / "간이영수증" / "기타" 중 하나.
  모르면 빈 문자열.
- approval_no: 카드 승인번호 또는 현금영수증 승인번호 (숫자만, 모르면 빈 문자열)
- vat: 영수증에 인쇄된 부가세(세액) 원 단위 정수. 안 보이면 null.
- card_issuer: 카드사/발급사 이름 (예: "신한카드"). 모르면 빈 문자열.
- line_items: 영수증에 인쇄된 개별 품목 목록. 각 항목은
  {"name": 품목명(수취인·비고 등 식별 정보 포함 가능), "quantity": 수량(모르면 null),
   "amount": 그 품목의 금액 원 단위 정수(모르면 null), "category": 품목 분류}.
  합계/부가세/카드승인 줄은 품목이 아니므로 제외. 품목이 안 보이면 빈 배열.
- confident: 위 값들을 흐림/잘림 없이 명확히 읽었으면 true, 하나라도 추측이면 false.
  (category, receipt_type 등 부가 정보의 추측은 confident 판단에서 제외)
- note: confident 가 false 인 이유를 한국어 한 문장으로.
"""

_CATEGORY_PROMPT = """
분류 규칙 (품목의 category 와 최상위 category 모두):
- 반드시 다음 목록 중 하나만 사용하고, 애매하면 빈 문자열로 두세요.
- 목록: {labels}
- 최상위 category: 영수증 전체를 대표하는 분류. 품목이 안 보여도 상호명·업종으로 판단하세요.
"""

_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "is_receipt": {"type": "BOOLEAN"},
        "merchant": {"type": "STRING"},
        "transacted_at": {"type": "STRING"},
        "total_amount": {"type": "INTEGER", "nullable": True},
        "payment_method": {"type": "STRING"},
        "receipt_type": {"type": "STRING"},
        "approval_no": {"type": "STRING"},
        "vat": {"type": "INTEGER", "nullable": True},
        "card_issuer": {"type": "STRING"},
        "category": {"type": "STRING"},
        "confident": {"type": "BOOLEAN"},
        "note": {"type": "STRING"},
        "line_items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "name": {"type": "STRING"},
                    "quantity": {"type": "INTEGER", "nullable": True},
                    "amount": {"type": "INTEGER", "nullable": True},
                    "category": {"type": "STRING"},
                },
                "required": ["name"],
            },
        },
    },
    "required": ["is_receipt", "confident"],
}


class GeminiExtractor(ReceiptExtractor):
    def __init__(self, api_key: str, model: str, category_labels: list[str] | None = None) -> None:
        self._api_key = api_key
        self._model = model
        self.set_category_labels(category_labels or [])

    def set_category_labels(self, labels: list[str]) -> None:
        """카테고리 목록이 있으면 프롬프트에 목록을 알려 그 안에서만 고르게 한다."""
        self._prompt = _PROMPT + (
            _CATEGORY_PROMPT.format(labels=", ".join(labels)) if labels else ""
        )

    def extract(self, image_path: Path) -> Extraction:
        raw = self._call_api(image_path)
        return self._to_extraction(raw)

    def _call_api(self, image_path: Path) -> dict:
        mime = mimetypes.guess_type(image_path.name)[0] or "image/jpeg"
        body = {
            "contents": [
                {
                    "parts": [
                        {"text": self._prompt},
                        {
                            "inline_data": {
                                "mime_type": mime,
                                "data": base64.b64encode(image_path.read_bytes()).decode(),
                            }
                        },
                    ],
                }
            ],
            "generationConfig": {
                "response_mime_type": "application/json",
                "response_schema": _RESPONSE_SCHEMA,
                "temperature": 0,
            },
        }
        resp = self._post_with_retry(body)

        if resp.status_code == 429:
            raise ExtractorError("Gemini 한도 초과(429) — 잠시 후 다시 실행하세요.")
        if resp.status_code in (401, 403):
            raise ExtractorError("Gemini 인증 실패 — config.yaml 의 gemini_api_key 를 확인하세요.")
        if resp.status_code != 200:
            raise ExtractorError(f"Gemini 오류 응답 {resp.status_code}: {resp.text[:200]}")

        try:
            text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(text)
        except (KeyError, IndexError, json.JSONDecodeError) as e:
            raise ExtractorError(f"Gemini 응답을 해석할 수 없음: {e}") from e

    def _post_with_retry(self, body: dict) -> requests.Response:
        """일시 장애(과부하 503, 응답 타임아웃 등)는 점점 길게 쉬며 재시도한다."""
        last_error: str = ""
        for attempt, wait_seconds in enumerate(_RETRY_WAITS, start=1):
            try:
                resp = requests.post(
                    _ENDPOINT.format(model=self._model),
                    params={"key": self._api_key},
                    json=body,
                    timeout=_TIMEOUT_SECONDS,
                )
            except (requests.Timeout, requests.ConnectionError) as e:
                # 타임아웃·순간 접속 오류도 과부하의 다른 얼굴 — 재시도한다.
                last_error = f"응답 없음: {e.__class__.__name__}"
                if wait_seconds:
                    log.warning(
                        "Gemini %s — %d초 후 재시도 (%d번째)",
                        last_error,
                        wait_seconds,
                        attempt,
                    )
                    time.sleep(wait_seconds)
                continue
            except requests.RequestException as e:
                raise ExtractorError(f"Gemini 호출 실패 (네트워크): {e}") from e
            if resp.status_code not in _TRANSIENT_STATUSES:
                return resp
            last_error = f"오류 응답 {resp.status_code}: {resp.text[:120]}"
            if wait_seconds:
                log.warning(
                    "Gemini 일시 장애(%d) — %d초 후 재시도 (%d번째)",
                    resp.status_code,
                    wait_seconds,
                    attempt,
                )
                time.sleep(wait_seconds)
        raise ExtractorError(f"Gemini 일시 장애가 계속됨 (재시도 소진): {last_error}")

    @staticmethod
    def _to_extraction(raw: dict) -> Extraction:
        amount = raw.get("total_amount")
        note = (raw.get("note") or "").strip()
        confident = bool(raw.get("confident", False))

        # 추출 후 유효성 검증 — 오독 의심 값은 확신 없음으로 강등한다.
        if amount is not None and not (0 < int(amount) <= _MAX_AMOUNT):
            confident = False
            note = f"금액 {amount} 이 비정상 범위 (원본 확인 필요)"
            amount = None

        vat = raw.get("vat")
        return Extraction(
            is_receipt=bool(raw.get("is_receipt", False)),
            merchant=(raw.get("merchant") or "").strip(),
            transacted_at=_parse_dt(raw.get("transacted_at") or ""),
            total_amount=int(amount) if amount is not None else None,
            payment_method=(raw.get("payment_method") or "").strip(),
            confident=confident,
            note=note,
            line_items=_parse_items(raw.get("line_items") or []),
            receipt_type=(raw.get("receipt_type") or "").strip(),
            approval_no=(raw.get("approval_no") or "").strip(),
            vat=int(vat) if isinstance(vat, int) and 0 < vat <= _MAX_AMOUNT else None,
            card_issuer=(raw.get("card_issuer") or "").strip(),
            # AI 추천 대표 분류 — 목록 검증·최종 결정은 categorize.py 가 담당한다
            category=str(raw.get("category") or "").strip(),
        )


def _parse_items(raw_items: list) -> list[LineItem]:
    """엔진 응답의 품목 배열을 검증하며 변환 — 이상한 항목은 조용히 버린다."""
    items: list[LineItem] = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        amount = it.get("amount")
        quantity = it.get("quantity")
        items.append(
            LineItem(
                name=name,
                amount=int(amount)
                if isinstance(amount, int) and 0 < amount <= _MAX_AMOUNT
                else None,
                quantity=int(quantity) if isinstance(quantity, int) and quantity > 0 else None,
                # AI 추천 분류 — 목록 검증은 categorize.py 가 담당한다
                category=str(it.get("category") or "").strip(),
            )
        )
    return items


def _parse_dt(value: str) -> datetime | None:
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(value.strip(), fmt)
        except ValueError:
            continue
    return None
