"""폴더 감시 — 내보내기 파일이 들어오면 잠잠해진 뒤 파이프라인을 돌린다.

내보내기는 파일 여러 개를 연달아 쓰므로, 마지막 변경 후 일정 시간
(조용해질 때까지) 기다렸다가 한 번만 실행한다 (디바운스).
"""

from __future__ import annotations

import logging
import threading
import time

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from .config import Config
from .pipeline import run_once

log = logging.getLogger(__name__)

_QUIET_SECONDS = 60  # 마지막 파일 변경 후 이만큼 조용하면 실행
_POLL_SECONDS = 5


class _Debouncer(FileSystemEventHandler):
    def __init__(self) -> None:
        self.last_event: float | None = None
        self._lock = threading.Lock()

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        with self._lock:
            self.last_event = time.monotonic()

    def take_if_quiet(self) -> bool:
        with self._lock:
            if self.last_event is None:
                return False
            if time.monotonic() - self.last_event < _QUIET_SECONDS:
                return False
            self.last_event = None
            return True


def watch(cfg: Config) -> None:
    """Ctrl+C 로 끌 때까지 감시 폴더를 지켜본다."""
    cfg.watch_dir.mkdir(parents=True, exist_ok=True)
    handler = _Debouncer()
    observer = Observer()
    observer.schedule(handler, str(cfg.watch_dir), recursive=True)
    observer.start()
    log.info("감시 시작: %s (종료: Ctrl+C)", cfg.watch_dir)
    try:
        while True:
            time.sleep(_POLL_SECONDS)
            if handler.take_if_quiet():
                log.info("새 파일 감지 — 처리 시작")
                _safe_run(cfg)
    except KeyboardInterrupt:
        log.info("감시 종료")
    finally:
        observer.stop()
        observer.join()


def _safe_run(cfg: Config) -> None:
    """실행 중 예외로 감시 자체가 죽지 않게 격리한다."""
    try:
        run_once(cfg)
    except Exception:
        log.exception("처리 중 오류 — 감시는 계속합니다")
