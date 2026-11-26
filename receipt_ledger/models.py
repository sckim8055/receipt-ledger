"""도메인 모델 — 파이프라인의 모든 단계가 공유하는 데이터 구조."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


class Status(enum.StrEnum):
    """원장 행의 상태. 전이 규칙은 기획서 §08 참조."""

    PENDING_PAYMENT = "지급대기"  # 정상 추출 완료, 팀장 확인 대기
    NEEDS_REVIEW = "확인필요"  # 매칭 모호·추출 실패 등, 사유는 note 에
    PAID = "지급완료"  # 팀장이 송금 완료 (팀장이 시트에서 변경)
    NOT_RECEIPT = "영수증아님"  # 영수증이 아닌 사진
    REJECTED = "반려"  # 팀 비용 불인정 (팀장이 시트에서 변경)


@dataclass(frozen=True)
class ChatMessage:
    """내보내기 txt 에서 파싱한 메시지 한 줄."""

    sender: str
    sent_at: datetime  # 분 단위 정밀도 (카톡 내보내기의 한계)
    text: str
    is_photo: bool


@dataclass
class PhotoUpload:
    """채팅 메시지와 매칭된 사진 파일 한 장 = 청구 후보 한 건."""

    team: str  # 감시 폴더의 하위 폴더명 (방 = 팀)
    sender: str
    sent_at: datetime
    image_path: Path
    image_sha256: str
    ambiguous_match: bool = False  # 같은 분(分)에 후보가 여럿이었는지
    context_text: str = ""  # 같은 사람이 비슷한 시각에 남긴 텍스트


@dataclass(frozen=True)
class LineItem:
    """영수증의 개별 품목 한 줄."""

    name: str
    amount: int | None = None  # 품목 합계 금액 (원)
    quantity: int | None = None
    # 자동 분류 결과 (키워드 규칙 우선, 없으면 AI 추천) — 품목상세 탭의 초기값.
    # 시트에서 사람이 고친 값은 프로그램이 다시 건드리지 않는다.
    category: str = ""

    def render(self) -> str:
        parts = [self.name]
        if self.quantity and self.quantity > 1:
            parts.append(f"x{self.quantity}")
        if self.amount is not None:
            parts.append(f"{self.amount:,}원")
        return " ".join(parts)


@dataclass
class Extraction:
    """추출 엔진(Gemini 등)의 판정·추출 결과."""

    is_receipt: bool
    merchant: str = ""
    transacted_at: datetime | None = None
    total_amount: int | None = None  # 원 단위 정수
    payment_method: str = ""
    confident: bool = True  # 낮으면 확인필요로 강등
    note: str = ""  # 확신이 낮은 이유 등
    line_items: list[LineItem] = field(default_factory=list)
    # 추가 결제 정보 (영수증에 없으면 빈 값)
    receipt_type: str = ""  # 신용카드전표 / 현금영수증 / 간이영수증 / 기타
    approval_no: str = ""  # 카드 또는 현금영수증 승인번호
    vat: int | None = None  # 부가세(세액), 원 단위 정수
    card_issuer: str = ""  # 카드사/발급사 (예: 신한카드)
    # 영수증 전체의 대표 카테고리 — 추출 엔진은 AI 추천값을 넣고,
    # categorize.apply_categories 가 규칙·품목 금액으로 최종값을 정한다.
    category: str = ""

    def items_text(self) -> str:
        """품목들을 시트 한 칸에 들어갈 텍스트로 (예: "등기 3,990원 ; 등기 4,590원")."""
        return " ; ".join(item.render() for item in self.line_items)


@dataclass
class LedgerEntry:
    """원장 시트의 한 행."""

    entry_id: str  # 이미지 해시 축약 — 중복 방지 키
    team: str
    uploader: str
    uploaded_at: datetime
    merchant: str
    transacted_at: datetime | None
    total_amount: int | None
    payment_method: str
    original_link: str
    status: Status
    paid_at: str = ""  # 팀장이 시트에서 기입
    note: str = ""
    items: str = ""  # 품목 상세 텍스트 (Extraction.items_text) — 원장 한 칸 요약용
    line_items: list[LineItem] = field(default_factory=list)  # 품목상세 탭에 행으로 펼칠 원본 목록
    receipt_type: str = ""  # 영수증 종류 (N열)
    approval_no: str = ""  # 승인번호 (O열)
    vat: int | None = None  # 부가세 (P열)
    card_issuer: str = ""  # 카드사/발급사 (Q열)
    category: str = ""  # 대표 카테고리 (R열) — 대시보드 집계 기준

    def to_row(self) -> list[str]:
        """구글시트 append 용 값 목록. 열 순서는 HEADER 와 일치해야 한다."""
        return [
            self.entry_id,
            self.team,
            self.uploader,
            _fmt(self.uploaded_at),
            self.merchant,
            _fmt(self.transacted_at),
            str(self.total_amount) if self.total_amount is not None else "",
            self.payment_method,
            self.original_link,
            self.status.value,
            self.paid_at,
            self.note,
            self.items,
            self.receipt_type,
            self.approval_no,
            str(self.vat) if self.vat is not None else "",
            self.card_issuer,
            self.category,
        ]

    def to_item_rows(self) -> list[list[str]]:
        """'품목상세' 탭에 추가할 행들 — 영수증 한 건이 품목 수만큼 여러 행이 된다.

        원장은 '영수증 1건 = 1행'을 유지해야 지급 상태(팀장 처리)가 흐트러지지
        않으므로, 품목 단위 분석은 별도 탭에 정규화 없이 풀어서(팀·이름·일시를
        각 행에 반복 기록) 담는다. 마지막 '카테고리' 열에는 자동 분류 결과가
        초기값으로 들어간다 — config 의 키워드 규칙이 우선이고, 규칙에 안 걸리면
        AI 가 config 의 카테고리 목록 중에서 고른다 (categorize.py 참조).
        행이 만들어진 뒤에는 프로그램이 이 열을 다시 쓰지 않으므로, 사용자가
        시트에서 고친 분류는 그대로 유지된다.
        """
        when = _fmt(self.transacted_at) or _fmt(self.uploaded_at)
        return [
            [
                self.entry_id,
                str(seq),
                self.team,
                self.uploader,
                when,
                self.merchant,
                item.name,
                str(item.quantity) if item.quantity is not None else "",
                str(item.amount) if item.amount is not None else "",
                item.category,  # 자동 분류 초기값 (없으면 빈칸) — 사람이 고치면 그대로 존중
            ]
            for seq, item in enumerate(self.line_items, start=1)
        ]


LEDGER_HEADER: list[str] = [
    "ID",
    "팀",
    "올린사람",
    "올린일시",
    "상호명",
    "거래일시",
    "금액",
    "결제수단",
    "원본링크",
    "상태",
    "지급일",
    "비고",
    "상세내역",
    # ── v0.5.0 에서 추가된 결제 정보 열 (기존 열 위치는 그대로 유지된다) ──
    "영수증종류",
    "승인번호",
    "부가세",
    "카드사",
    # ── v0.7.0: 영수증 단위 대표 카테고리 (품목 금액 최대 → 상호 규칙 → AI) ──
    "카테고리",
]

# '품목상세' 탭 헤더 — 영수증 품목을 한 행씩 풀어 담아 카테고리별 분석이 가능하게 한다.
ITEM_HEADER: list[str] = [
    "원장ID",
    "순번",
    "팀",
    "올린사람",
    "거래일시",
    "상호명",
    "품목명",
    "수량",
    "금액",
    "카테고리",  # 자동 분류 초기값 (규칙 → AI) — recategorize 명령으로 다시 계산 가능
]

_MINUTE = "%Y-%m-%d %H:%M"


def _fmt(dt: datetime | None) -> str:
    return dt.strftime(_MINUTE) if dt else ""


@dataclass
class RunReport:
    """1회 실행의 결과 요약 — 로그와 dry-run 보고서에 사용."""

    processed: list[LedgerEntry] = field(default_factory=list)
    skipped_duplicates: int = 0
    errors: list[str] = field(default_factory=list)
