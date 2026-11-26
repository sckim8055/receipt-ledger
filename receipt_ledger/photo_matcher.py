"""사진 파일 ↔ '사진' 메시지 매칭 — 누가 언제 올린 사진인지 복원한다.

원리: 내보내기 txt 에는 "사진"이라는 자리표시만 남고, 실제 파일은
같은 폴더에 저장된다. 파일명에 초 단위 시각이 들어 있으므로 이를
분 단위로 잘라 메시지 시각과 대조한다. 같은 분에 사진 메시지가
여러 개면 순서대로 짝짓되 ambiguous_match 로 표시해 사람이 검증하게 한다.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime
from pathlib import Path

from .models import ChatMessage, PhotoUpload

log = logging.getLogger(__name__)

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".heic"}
_CONTEXT_WINDOW_MINUTES = 2  # 사진 전후 몇 분 안의 같은 사람 텍스트를 문맥으로


def match_photos(
    team: str,
    messages: list[ChatMessage],
    image_paths: list[Path],
    filename_patterns: list[str],
) -> tuple[list[PhotoUpload], list[str]]:
    """(매칭 성공 목록, 문제 설명 목록) 을 돌려준다. 부분 실패는 격리한다."""
    compiled = [re.compile(p) for p in filename_patterns]
    photo_msgs = [m for m in messages if m.is_photo]
    by_minute: dict[datetime, list[ChatMessage]] = {}
    for m in photo_msgs:
        by_minute.setdefault(m.sent_at, []).append(m)

    # 분(minute)별로 파일도 모아, 메시지 순서 = 파일 시각 순서로 대응시킨다.
    files_by_minute: dict[datetime, list[tuple[datetime, Path]]] = {}
    problems: list[str] = []
    for path in sorted(image_paths):
        taken = _filename_time(path.name, compiled)
        if taken is None:
            problems.append(f"{path.name}: 파일명에서 시각을 읽지 못해 건너뜀")
            continue
        minute = taken.replace(second=0)
        files_by_minute.setdefault(minute, []).append((taken, path))

    uploads: list[PhotoUpload] = []
    for minute, files in sorted(files_by_minute.items()):
        candidates = by_minute.get(minute, [])
        ambiguous = len(files) > 1 or len(candidates) > 1
        if not candidates:
            problems.append(
                f"{files[0][1].name} 외 {len(files) - 1}건: "
                f"{minute:%Y-%m-%d %H:%M} 에 대응하는 '사진' 메시지가 없음"
            )
            continue
        files.sort(key=lambda t: t[0])
        for i, (_, path) in enumerate(files):
            msg = candidates[min(i, len(candidates) - 1)]
            uploads.append(
                PhotoUpload(
                    team=team,
                    sender=msg.sender,
                    sent_at=msg.sent_at,
                    image_path=path,
                    image_sha256=_sha256(path),
                    ambiguous_match=ambiguous,
                    context_text=_context(messages, msg),
                )
            )
    log.info(
        "[%s] 사진 메시지 %d건 / 이미지 파일 매칭 %d건 / 문제 %d건",
        team,
        len(photo_msgs),
        len(uploads),
        len(problems),
    )
    return uploads, problems


def collect_images(folder: Path) -> list[Path]:
    return [p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES]


def _filename_time(name: str, patterns: list[re.Pattern[str]]) -> datetime | None:
    for pattern in patterns:
        m = pattern.search(name)
        if m:
            try:
                return datetime(
                    int(m["y"]),
                    int(m["m"]),
                    int(m["d"]),
                    int(m["H"]),
                    int(m["M"]),
                    int(m["S"]),
                )
            except ValueError:
                continue
    return None


def _context(messages: list[ChatMessage], photo_msg: ChatMessage) -> str:
    """사진 전후에 같은 사람이 남긴 텍스트를 비고용 문맥으로 수집."""
    texts = [
        m.text
        for m in messages
        if not m.is_photo
        and m.sender == photo_msg.sender
        and abs((m.sent_at - photo_msg.sent_at).total_seconds()) <= _CONTEXT_WINDOW_MINUTES * 60
        and m.text
    ]
    return " / ".join(texts[:2])


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
