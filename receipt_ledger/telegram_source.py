"""텔레그램 실시간 수집 — 봇이 받은 사진을 즉시 처리부로 넘긴다.

카카오톡과 달리 텔레그램은 보낸 사람·시각·사진을 봇에게 직접 주므로
내보내기·파일명 매칭이 필요 없다. 여기서는 롱폴링으로 업데이트를 받아
사진을 내려받고 PhotoUpload 로 만들어 기존 파이프라인(record_uploads)에
넘긴 뒤, 결과를 방에 답장한다.
"""

from __future__ import annotations

import hashlib
import logging
import tempfile
import time
from datetime import datetime
from pathlib import Path

import requests

from .config import Config, TelegramConfig, require
from .dedupe import ProcessedStore
from .models import PhotoUpload, RunReport, Status
from .pipeline import _build_extractor, _refresh_links, _sync_mirrors, record_uploads
from .storage.google_io import GoogleClients
from .storage.sheets import (
    COL_AMOUNT,
    COL_MERCHANT,
    COL_PAID_AT,
    COL_STATUS,
    COL_TEAM,
    COL_UPLOADER,
    LedgerSheet,
    MirrorSheets,
    _to_int,
)

log = logging.getLogger(__name__)

_API = "https://api.telegram.org/bot{token}/{method}"
_FILE = "https://api.telegram.org/file/bot{token}/{path}"
_POLL_TIMEOUT = 50  # 롱폴링 대기(초)
_HTTP_TIMEOUT = _POLL_TIMEOUT + 15
# 팀장 처리 역동기화 주기는 config 의 telegram.leader_sync_minutes 로 조절한다 (기본 5분)
# 방에서 이 단어를 치면 봇이 팀 현황을 답장한다 ("/summary@봇이름" 형태도 인식)
_SUMMARY_COMMANDS = {"잔액", "요약", "/summary"}


class TelegramError(Exception):
    """텔레그램 API 호출 실패."""


class TelegramClient:
    """텔레그램 Bot API 얇은 래퍼 (requests 기반이라 테스트에서 대체하기 쉽다)."""

    def __init__(self, token: str) -> None:
        self._token = token

    def call(self, method: str, **params) -> dict:
        try:
            resp = requests.get(
                _API.format(token=self._token, method=method),
                params=params,
                timeout=_HTTP_TIMEOUT,
            )
        except requests.RequestException as e:
            raise TelegramError(f"텔레그램 호출 실패({method}): {e}") from e
        data = resp.json()
        if not data.get("ok"):
            raise TelegramError(f"텔레그램 오류({method}): {data.get('description')}")
        return data["result"]

    def get_me(self) -> dict:
        return self.call("getMe")

    def get_updates(self, offset: int) -> list[dict]:
        return self.call(
            "getUpdates",
            offset=offset,
            timeout=_POLL_TIMEOUT,
            allowed_updates='["message"]',
        )

    def download_photo(self, file_id: str, dest_dir: Path) -> Path:
        info = self.call("getFile", file_id=file_id)
        remote_path = info["file_path"]
        suffix = Path(remote_path).suffix or ".jpg"
        url = _FILE.format(token=self._token, path=remote_path)
        try:
            resp = requests.get(url, timeout=_HTTP_TIMEOUT)
            resp.raise_for_status()
        except requests.RequestException as e:
            raise TelegramError(f"사진 다운로드 실패: {e}") from e
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{file_id}{suffix}"
        dest.write_bytes(resp.content)
        return dest

    def send_message(self, chat_id: int, text: str) -> None:
        try:
            self.call("sendMessage", chat_id=chat_id, text=text)
        except TelegramError as e:
            log.warning("답장 전송 실패: %s", e)  # 답장 실패가 처리를 막지는 않는다


def sender_name(msg: dict) -> str:
    """메시지의 보낸 사람 표시 이름 — first+last, 없으면 username, 그도 없으면 id."""
    frm = msg.get("from", {})
    name = " ".join(p for p in (frm.get("first_name"), frm.get("last_name")) if p).strip()
    return name or frm.get("username") or f"user{frm.get('id', '?')}"


def largest_photo_id(msg: dict) -> str | None:
    """메시지에서 처리할 이미지의 file_id.

    일반 '사진' 전송은 photo 배열의 가장 큰(마지막) 사이즈를,
    '파일'로 전송한 무압축 이미지는 document 를 집는다. 이미지가 없으면 None.
    """
    photos = msg.get("photo")
    if photos:
        return photos[-1]["file_id"]
    doc = msg.get("document") or {}
    if str(doc.get("mime_type", "")).startswith("image/"):
        return doc.get("file_id")
    return None


class TelegramCollector:
    """롱폴링으로 사진을 받아 처리부로 넘기고 결과를 방에 답장한다."""

    def __init__(self, cfg: Config, client: TelegramClient | None = None) -> None:
        self._cfg = cfg
        self._tg = cfg.telegram
        self._client = client or TelegramClient(self._tg.bot_token)
        self._offset = 0
        self._last_leader_sync = 0.0
        self._clients = GoogleClients.from_config(cfg)
        self._ledger = LedgerSheet(self._clients, cfg.ledger_spreadsheet_id)
        self._mirrors = MirrorSheets(
            self._clients, cfg.state_dir / "mirrors.json", cfg.mirror_folder_id
        )
        self._store = ProcessedStore(cfg.state_file)
        self._extractor = _build_extractor(cfg)

    def run_forever(self) -> None:
        """Ctrl+C 로 끌 때까지 텔레그램 방을 지켜본다."""
        me = self._client.get_me()
        self._ledger.ensure_structure()
        self._ledger.ensure_category_settings(self._cfg.categories)
        log.info(
            "텔레그램 수집 시작: @%s / 매핑된 방 %d개 (종료: Ctrl+C)",
            me.get("username", "?"),
            len(self._tg.teams),
        )
        while True:
            try:
                self._tick()
            except KeyboardInterrupt:
                log.info("텔레그램 수집 종료")
                return
            except TelegramError as e:
                log.warning("%s — 5초 후 재시도", e)
                time.sleep(5)
            except Exception:
                log.exception("처리 중 오류 — 계속 진행")

    def _tick(self) -> None:
        self._maybe_sync_leaders()
        for update in self._client.get_updates(self._offset):
            self._offset = update["update_id"] + 1
            msg = update.get("message")
            if msg:
                self._handle_message(msg)

    def _handle_message(self, msg: dict) -> None:
        chat = msg.get("chat", {})
        chat_id = chat.get("id")
        team = self._tg.team_of(chat_id)
        if team is None:
            # 매핑되지 않은 방 — chat_id 를 로그로 알려 설정에 넣게 한다.
            log.info(
                "미매핑 방 chat_id=%s (제목: %s) — config 의 telegram.teams 에 추가하세요",
                chat_id,
                chat.get("title", "?"),
            )
            return
        text = (msg.get("text") or "").strip()
        if text and text.split("@")[0].lower() in _SUMMARY_COMMANDS:
            # 사용자가 직접 물어본 것이므로 reply_in_chat 설정과 무관하게 답한다.
            self._client.send_message(chat_id, self._team_summary_text(team))
            return
        file_id = largest_photo_id(msg)
        if not file_id:
            return  # 사진·명령이 아닌 메시지는 무시
        self._process_photo(msg, team, file_id, chat_id)

    def _process_photo(self, msg: dict, team: str, file_id: str, chat_id: int) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            image_path = self._client.download_photo(file_id, Path(tmp))
            sha = _sha256(image_path)
            if self._store.seen(sha):
                log.info("[%s] 이미 처리된 사진 — 건너뜀", team)
                self._reply(chat_id, f"ℹ️ {sender_name(msg)}: 이미 기록된 사진입니다.")
                return
            upload = PhotoUpload(
                team=team,
                sender=sender_name(msg),
                sent_at=datetime.fromtimestamp(msg.get("date", time.time())),
                image_path=image_path,
                image_sha256=sha,
                ambiguous_match=False,  # 텔레그램은 보낸 사람이 확실하다
                context_text=(msg.get("caption") or "").strip(),
            )
            try:
                settings = self._ledger.read_settings()
                entries = record_uploads(
                    self._cfg,
                    [upload],
                    self._extractor,
                    self._store,
                    self._ledger,
                    settings,
                    RunReport(),
                )
            except Exception:
                # 텔레그램은 이 사진을 다시 보내주지 않는다 — 유실 방지를 위해
                # 원본을 구조해 두고, 방에는 실패 사실을 알린다.
                rescued = self._rescue(upload)
                log.exception("[%s] 처리 실패 — 원본을 보관했습니다: %s", team, rescued)
                self._reply(
                    chat_id,
                    f"⚠️ {upload.sender}: 처리 중 오류가 나서 기록하지 못했습니다. "
                    "운영자가 확인 후 다시 올려달라고 요청할 수 있어요.",
                )
                return
        if not entries:
            return  # 원장에 이미 있던 건 (복구 처리만 됨)
        entry = entries[0]
        _refresh_links(self._cfg, self._clients, self._ledger, self._store)
        # 미러를 다시 쓰기 전에 팀장이 팀 시트에서 바꿔둔 상태(지급완료 등)를
        # 먼저 원장에 흡수한다 — 그러지 않으면 재작성이 그 수정을 덮어쓴다.
        self._sync_leaders_now()
        _sync_mirrors(self._ledger, self._mirrors, settings)
        self._reply(chat_id, _reply_text(entry))
        log.info("[%s] 기록: %s / %s", team, entry.uploader, entry.status.value)

    def _rescue(self, upload: PhotoUpload) -> Path:
        """처리 실패한 사진을 잃지 않도록 로컬 실패 보관함에 복사한다."""
        failed_dir = self._cfg.state_dir / "failed"
        failed_dir.mkdir(parents=True, exist_ok=True)
        stamp = upload.sent_at.strftime("%Y%m%d_%H%M%S")
        dest = failed_dir / (f"{upload.team}_{upload.sender}_{stamp}{upload.image_path.suffix}")
        dest.write_bytes(upload.image_path.read_bytes())
        return dest

    def _reply(self, chat_id: int, text: str) -> None:
        if self._tg.reply_in_chat:
            self._client.send_message(chat_id, text)

    def _maybe_sync_leaders(self) -> None:
        now = time.monotonic()
        if now - self._last_leader_sync < self._tg.leader_sync_minutes * 60:
            return
        self._sync_leaders_now()
        # v0.8.1: 방금 올린 사진은 드라이브 업로드가 끝나기 전이라 링크를 못 찾는다.
        # 다음 사진이 올 때까지 기다리지 않고, 주기 점검 때마다 빈 링크를 다시 채운다.
        try:
            if _refresh_links(self._cfg, self._clients, self._ledger, self._store):
                _sync_mirrors(self._ledger, self._mirrors, self._ledger.read_settings())
        except Exception:  # 링크 보충 실패가 상주 루프를 멈추면 안 된다
            log.exception("원본 링크 주기 보충 실패 — 다음 주기에 다시 시도합니다")

    def _sync_leaders_now(self) -> None:
        """팀 시트들의 팀장 처리(지급완료/반려)를 원장에 반영하고 방에 알린다."""
        self._last_leader_sync = time.monotonic()
        teams = sorted({row[1] for _, row in self._ledger.read_entries()})
        if not teams:
            return
        applied = self._ledger.apply_leader_updates(self._mirrors.read_leader_updates(teams))
        if not applied:
            return
        _sync_mirrors(self._ledger, self._mirrors, self._ledger.read_settings())
        self._announce_leader_updates(applied)

    def _announce_leader_updates(self, applied: list[list[str]]) -> None:
        """팀장이 시트에서 바꾼 지급완료/반려 건을 해당 팀 방에 알린다 (FR-13).

        올린 사람이 자기 돈을 받았는지 방에서 바로 알 수 있게 하기 위한 알림.
        방 매핑이 없는 팀(카카오톡 전용 팀 등)은 조용히 건너뛴다.
        접수 답장(reply_in_chat)과는 별개의 스위치(notify_status_change)로 켜고 끈다.
        """
        if not self._tg.notify_status_change:
            return
        for row in applied:
            chat_id = self._tg.chat_of(row[COL_TEAM])
            if chat_id is None:
                continue
            merchant = row[COL_MERCHANT] or "상호 미상"
            amount = f"{_to_int(row[COL_AMOUNT]):,}원" if row[COL_AMOUNT] else "금액 미상"
            if row[COL_STATUS] == Status.PAID.value:
                paid_at = f" (지급일 {row[COL_PAID_AT]})" if row[COL_PAID_AT] else ""
                head = f"💸 지급완료: {row[COL_UPLOADER]} · {merchant} · {amount}{paid_at}"
            elif row[COL_STATUS] == Status.REJECTED.value:
                head = f"⛔ 반려: {row[COL_UPLOADER]} · {merchant} · {amount}"
            else:
                continue  # 그 외 전이는 알리지 않는다
            # reply_in_chat(접수 답장)과 독립적으로 동작해야 하므로 직접 보낸다
            self._client.send_message(
                chat_id, f"{head}\n{self._team_summary_text(row[COL_TEAM], brief=True)}"
            )

    def _team_summary_text(self, team: str, brief: bool = False) -> str:
        """팀 현황 요약 (FR-14) — '잔액'/'요약'/'/summary' 명령과 지급 알림 꼬리에 쓴다."""
        rows = [r for _, r in self._ledger.read_entries() if r[COL_TEAM] == team]
        deposits = self._ledger.deposits_by_team().get(team, 0)
        paid = sum(_to_int(r[COL_AMOUNT]) for r in rows if r[COL_STATUS] == Status.PAID.value)
        pending = [r for r in rows if r[COL_STATUS] == Status.PENDING_PAYMENT.value]
        pending_sum = sum(_to_int(r[COL_AMOUNT]) for r in pending)
        balance = deposits - paid
        if brief:
            return f"팀 잔액 {balance:,}원 · 지급대기 {len(pending)}건"
        return (
            f"📊 {team} 팀 현황\n"
            f"입금 {deposits:,}원 · 지급완료 {paid:,}원 · 잔액 {balance:,}원\n"
            f"지급대기 {len(pending)}건 ({pending_sum:,}원)"
        )


def _reply_text(entry) -> str:
    """방에 남길 처리 결과 한 줄. 긴 기술 오류문은 방에 쏟지 않는다."""
    if entry.status is Status.NOT_RECEIPT:
        return f"ℹ️ {entry.uploader}: 영수증이 아닌 것으로 판단해 기록만 남겼습니다."
    if entry.status is Status.NEEDS_REVIEW:
        reason = (
            "일시 오류 — 잠시 후 자동 재추출 대상"
            if "추출 실패" in entry.note
            else (entry.note or "추출 불확실")
        )
        if len(reason) > 60:
            reason = reason[:60] + "…"
        return f"⚠️ {entry.uploader}: 확인필요로 기록했습니다 ({reason})."
    amount = f"{entry.total_amount:,}원" if entry.total_amount is not None else "금액 미상"
    merchant = entry.merchant or "상호 미상"
    return f"✅ {entry.uploader} · {merchant} · {amount} 기록됨 (지급대기)"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run_telegram(cfg: Config) -> None:
    require(cfg.telegram.bot_token, "telegram.bot_token", "BotFather 에서 받은 봇 토큰을 넣으세요.")
    require(
        cfg.ledger_spreadsheet_id,
        "ledger_spreadsheet_id",
        "원장 스프레드시트 ID 를 config.yaml 에 넣으세요.",
    )
    if cfg.dry_run:
        log.warning(
            "dry_run=true 상태입니다 — 텔레그램 수집은 실제 기록이 필요하므로 무시하고 진행합니다."
        )
    TelegramCollector(cfg).run_forever()


def discover_chat_ids(tg: TelegramConfig) -> None:
    """방에 봇을 넣고 아무 메시지나 보낸 뒤 실행하면 방들의 chat_id 를 출력한다."""
    require(tg.bot_token, "telegram.bot_token", "BotFather 에서 받은 봇 토큰을 넣으세요.")
    client = TelegramClient(tg.bot_token)
    me = client.get_me()
    print(f"봇: @{me.get('username')} — 방에 봇을 초대하고 메시지를 하나 보낸 뒤 기다리세요.")
    print("(Ctrl+C 로 종료)")
    seen: dict[int, str] = {}
    offset = 0
    while True:
        for update in client.get_updates(offset):
            offset = update["update_id"] + 1
            chat = (update.get("message") or {}).get("chat", {})
            cid = chat.get("id")
            if cid is not None and cid not in seen:
                seen[cid] = chat.get("title") or chat.get("username") or "(개인)"
                print(f"  chat_id: {cid}   제목: {seen[cid]}")
