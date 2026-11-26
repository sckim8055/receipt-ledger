"""카카오톡 대화 내보내기(.txt) 파서 — 수집부.

두 가지 알려진 포맷을 자동 감지한다.

  PC(Windows) 포맷:
      --------------- 2026년 8월 21일 금요일 ---------------
      [김지훈] [오후 2:31] 사진
  모바일/메일 포맷:
      2026년 8월 21일 오후 2:31, 김지훈 : 사진

주의: 카카오톡 버전에 따라 포맷이 다를 수 있다. 실제 내보내기 샘플로
검증(0단계)한 뒤, 어긋나는 부분은 이 모듈의 패턴만 고치면 된다.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path

from .models import ChatMessage

log = logging.getLogger(__name__)

_DATE_LINE = re.compile(r"-*\s*(?P<y>\d{4})년\s*(?P<m>\d{1,2})월\s*(?P<d>\d{1,2})일.*")
_PC_MESSAGE = re.compile(
    r"^\[(?P<sender>[^\]]+)\]\s*\[(?P<ampm>오전|오후)\s*(?P<h>\d{1,2}):(?P<min>\d{2})\]\s?(?P<text>.*)$"
)
_MOBILE_MESSAGE = re.compile(
    r"^(?P<y>\d{4})년\s*(?P<m>\d{1,2})월\s*(?P<d>\d{1,2})일\s*"
    r"(?P<ampm>오전|오후)\s*(?P<h>\d{1,2}):(?P<min>\d{2}),\s*"
    r"(?P<sender>[^:]+?)\s*:\s?(?P<text>.*)$"
)


class ParseError(Exception):
    """파일 전체를 이해할 수 없을 때 — 부분 실패는 예외 대신 건너뛴다."""


def parse_export(path: Path, photo_markers: list[str]) -> list[ChatMessage]:
    """내보내기 txt 하나를 메시지 목록으로 변환한다.

    이해할 수 없는 줄(시스템 메시지, 여러 줄 메시지의 연속 줄 등)은
    조용히 건너뛴다 — 사진 수집 목적에는 메시지 줄만 있으면 충분하다.
    """
    text = _read_text(path)
    lines = text.splitlines()

    messages: list[ChatMessage] = []
    current_date: datetime | None = None
    unparsed = 0

    for line in lines:
        line = line.strip("﻿").rstrip()
        if not line:
            continue

        mobile = _MOBILE_MESSAGE.match(line)
        if mobile:
            messages.append(_from_mobile(mobile, photo_markers))
            continue

        date_m = _DATE_LINE.match(line)
        if date_m and "---" in line:
            current_date = datetime(int(date_m["y"]), int(date_m["m"]), int(date_m["d"]))
            continue

        pc = _PC_MESSAGE.match(line)
        if pc and current_date is not None:
            messages.append(_from_pc(pc, current_date, photo_markers))
            continue

        unparsed += 1

    if not messages:
        raise ParseError(
            f"{path.name}: 메시지를 한 줄도 인식하지 못했습니다. "
            "내보내기 포맷이 예상과 다릅니다 — 파일 앞부분 몇 줄을 확인해 "
            "kakao_parser.py 의 패턴(또는 설정)을 조정하세요."
        )
    if unparsed:
        log.debug("%s: 해석하지 않고 넘어간 줄 %d개", path.name, unparsed)
    return messages


def _from_pc(m: re.Match[str], date: datetime, markers: list[str]) -> ChatMessage:
    sent_at = date.replace(hour=_to_24h(m["ampm"], int(m["h"])), minute=int(m["min"]))
    text = m["text"].strip()
    return ChatMessage(
        sender=m["sender"].strip(),
        sent_at=sent_at,
        text=text,
        is_photo=_is_photo(text, markers),
    )


def _from_mobile(m: re.Match[str], markers: list[str]) -> ChatMessage:
    sent_at = datetime(
        int(m["y"]),
        int(m["m"]),
        int(m["d"]),
        _to_24h(m["ampm"], int(m["h"])),
        int(m["min"]),
    )
    text = m["text"].strip()
    return ChatMessage(
        sender=m["sender"].strip(),
        sent_at=sent_at,
        text=text,
        is_photo=_is_photo(text, markers),
    )


def _to_24h(ampm: str, hour: int) -> int:
    if ampm == "오후" and hour != 12:
        return hour + 12
    if ampm == "오전" and hour == 12:
        return 0
    return hour


def _is_photo(text: str, markers: list[str]) -> bool:
    return any(text == m or text.startswith(m + " ") for m in markers)


def _read_text(path: Path) -> str:
    """카톡 내보내기는 보통 UTF-8이지만, 옛 버전은 CP949인 경우가 있다."""
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp949"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ParseError(f"{path.name}: 텍스트 인코딩을 알 수 없습니다 (UTF-8/CP949 아님).")
