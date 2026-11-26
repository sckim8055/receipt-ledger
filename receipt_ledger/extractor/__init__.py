"""추출 엔진 인터페이스 (DIP) — 파이프라인은 이 추상에만 의존한다.

구현체를 바꾸면(Gemini → Cloud Vision → 유료 모델) 파이프라인 코드는
한 줄도 바뀌지 않는다. 새 엔진은 ReceiptExtractor 를 구현하면 된다.
"""

from __future__ import annotations

import abc
from pathlib import Path

from ..models import Extraction


class ExtractorError(Exception):
    """엔진 호출 실패 — 해당 건만 '확인필요'로 격리되고 파이프라인은 계속."""


class ReceiptExtractor(abc.ABC):
    """영수증 판정 + 핵심 필드 추출 엔진의 계약."""

    @abc.abstractmethod
    def extract(self, image_path: Path) -> Extraction:
        """이미지 하나를 판정·추출한다. 실패 시 ExtractorError."""

    def set_category_labels(self, labels: list[str]) -> None:  # noqa: B027 — 선택 구현
        """분류 목록을 바꾼다 (설정 탭에서 목록이 바뀌었을 때). 기본은 아무것도 안 함."""


class NullExtractor(ReceiptExtractor):
    """엔진 없이 수집부만 검증할 때(로드맵 1단계, dry-run) 쓰는 자리채움."""

    def extract(self, image_path: Path) -> Extraction:
        return Extraction(
            is_receipt=True,
            confident=False,
            note="추출 엔진 미설정 — 수집 검증 모드",
        )
