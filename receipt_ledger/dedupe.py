"""처리 이력 — 멱등성의 근거.

내보내기는 매번 과거 대화 전체를 포함하므로, "이미 기록한 건"을
이미지 SHA-256 해시로 기억해 두고 건너뛴다. 같은 파일을 언제, 몇 번
다시 처리해도 시트 결과는 동일하다 (기획서 §08의 핵심 요구사항).

보관 파일명도 함께 기억해, 드라이브 업로드가 늦어 링크를 못 채운 행을
다음 실행에서 다시 조회할 수 있게 한다.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)

_SCHEMA_VERSION = 2


class ProcessedStore:
    """처리 완료된 이미지의 로컬 저장소 (JSON 파일 하나)."""

    def __init__(self, path: Path) -> None:
        self._path = path
        # sha256 → {"entry_id": ..., "archive": 보관 파일명}
        self._items: dict[str, dict[str, str]] = {}
        self._load()

    def seen(self, sha256: str) -> bool:
        return sha256 in self._items

    def mark(self, sha256: str, entry_id: str, archive_name: str = "") -> None:
        self._items[sha256] = {"entry_id": entry_id, "archive": archive_name}

    def archive_name_of(self, entry_id: str) -> str:
        for item in self._items.values():
            if item.get("entry_id") == entry_id:
                return item.get("archive", "")
        return ""

    def save(self) -> None:
        """원자적 저장 — 쓰다 만 파일로 이력이 깨지지 않게 임시 파일 후 교체."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {"version": _SCHEMA_VERSION, "items": self._items},
                ensure_ascii=False,
                indent=1,
            ),
            encoding="utf-8",
        )
        tmp.replace(self._path)

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if "items" in data:
                self._items = data["items"]
            else:  # v1 포맷 호환 (해시 목록만 있던 시절)
                self._items = {
                    h: {"entry_id": h[:12], "archive": ""} for h in data.get("hashes", [])
                }
            log.info("처리 이력 %d건 로드: %s", len(self._items), self._path)
        except (json.JSONDecodeError, OSError) as e:
            # 이력이 깨졌으면 중복 행이 생길 수 있으므로 멈추는 쪽이 안전하다.
            raise RuntimeError(
                f"처리 이력 파일이 손상되었습니다: {self._path} ({e})\n"
                "→ 파일을 백업 후 삭제하면 처음부터 다시 대조합니다. "
                "시트의 ID 열과 대조해 중복을 확인하세요."
            ) from e
