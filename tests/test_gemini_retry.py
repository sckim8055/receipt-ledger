"""Gemini 일시 장애(503) 자동 재시도 테스트 — 네트워크 없이 requests 를 흉내낸다."""

import pytest

from receipt_ledger.extractor import ExtractorError
from receipt_ledger.extractor import gemini as gemini_mod
from receipt_ledger.extractor.gemini import GeminiExtractor


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self.text = "overloaded"
        self._payload = payload or {}

    def json(self):
        return self._payload


def _ok_payload():
    import json

    body = {"is_receipt": True, "confident": True, "merchant": "테스트상점"}
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(body)}]}}]}


def test_503_then_success_is_retried(monkeypatch, tmp_path):
    responses = [_FakeResponse(503), _FakeResponse(200, _ok_payload())]
    calls = []
    monkeypatch.setattr(
        gemini_mod.requests, "post", lambda *a, **k: calls.append(1) or responses.pop(0)
    )
    monkeypatch.setattr(gemini_mod.time, "sleep", lambda s: None)  # 대기 생략

    img = tmp_path / "r.jpg"
    img.write_bytes(b"img")
    ex = GeminiExtractor("key", "model").extract(img)
    assert ex.merchant == "테스트상점"
    assert len(calls) == 2  # 1회 실패 후 재시도로 성공


def test_persistent_503_gives_up_with_clear_error(monkeypatch, tmp_path):
    monkeypatch.setattr(gemini_mod.requests, "post", lambda *a, **k: _FakeResponse(503))
    monkeypatch.setattr(gemini_mod.time, "sleep", lambda s: None)

    img = tmp_path / "r.jpg"
    img.write_bytes(b"img")
    with pytest.raises(ExtractorError, match="일시 장애가 계속됨"):
        GeminiExtractor("key", "model").extract(img)


def test_non_transient_error_is_not_retried(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(
        gemini_mod.requests, "post", lambda *a, **k: calls.append(1) or _FakeResponse(403)
    )
    img = tmp_path / "r.jpg"
    img.write_bytes(b"img")
    with pytest.raises(ExtractorError, match="인증 실패"):
        GeminiExtractor("key", "model").extract(img)
    assert len(calls) == 1  # 인증 오류는 재시도해 봐야 소용없으므로 즉시 실패


def test_timeout_then_success_is_retried(monkeypatch, tmp_path):
    """읽기 타임아웃도 일시 장애로 보고 재시도해야 한다."""
    import requests as req

    responses = [None, _FakeResponse(200, _ok_payload())]

    def post(*a, **k):
        r = responses.pop(0)
        if r is None:
            raise req.Timeout("read timeout")
        return r

    monkeypatch.setattr(gemini_mod.requests, "post", post)
    monkeypatch.setattr(gemini_mod.time, "sleep", lambda s: None)

    img = tmp_path / "r.jpg"
    img.write_bytes(b"img")
    ex = GeminiExtractor("key", "model").extract(img)
    assert ex.merchant == "테스트상점"


def test_persistent_timeout_gives_up(monkeypatch, tmp_path):
    import requests as req

    def post(*a, **k):
        raise req.Timeout("read timeout")

    monkeypatch.setattr(gemini_mod.requests, "post", post)
    monkeypatch.setattr(gemini_mod.time, "sleep", lambda s: None)

    img = tmp_path / "r.jpg"
    img.write_bytes(b"img")
    with pytest.raises(ExtractorError, match="일시 장애가 계속됨"):
        GeminiExtractor("key", "model").extract(img)
