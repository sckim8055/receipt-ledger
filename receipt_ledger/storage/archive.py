"""원본 보관 — 처리 끝난 사진을 드라이브 동기화 폴더로 이동한다.

archive_dir 는 구글 드라이브 데스크톱(스트리밍 모드)의 로컬 경로이므로,
파일 이동만 하면 업로드는 구글 클라이언트가 담당한다.
보관 파일명은 「팀_올린사람_올린일시_ID.확장자」 — 사람이 드라이브에서
찾기 쉽고, ID(해시 축약) 덕분에 전역에서 유일하다.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

from ..models import PhotoUpload

log = logging.getLogger(__name__)


def archive_name(upload: PhotoUpload, entry_id: str) -> str:
    stamp = upload.sent_at.strftime("%Y%m%d_%H%M")
    suffix = upload.image_path.suffix.lower()
    return f"{upload.team}_{upload.sender}_{stamp}_{entry_id}{suffix}"


def archive_photo(upload: PhotoUpload, entry_id: str, archive_dir: Path) -> Path:
    """사진을 월별 폴더로 이동하고 최종 경로를 돌려준다."""
    month_dir = archive_dir / upload.sent_at.strftime("%Y-%m")
    month_dir.mkdir(parents=True, exist_ok=True)
    dest = month_dir / archive_name(upload, entry_id)
    if dest.exists():
        # 같은 내용(해시 동일)이 이미 보관되어 있음 — 원본만 정리
        upload.image_path.unlink(missing_ok=True)
        log.debug("이미 보관됨: %s", dest.name)
        return dest
    shutil.move(str(upload.image_path), str(dest))
    log.info("보관: %s", dest.name)
    return dest
