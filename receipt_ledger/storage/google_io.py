"""구글 인증과 서비스 클라이언트.

두 가지 방식 (v0.8.0):
  1) 서비스 계정 (권장, 상주 모드용) — service_account.json 키 파일이 있으면 사용.
     토큰 만료·브라우저 로그인이 없다. 대신 원장·보관 폴더·장부 시트를
     서비스 계정 이메일에 '공유'해야 접근할 수 있다 (README '서비스 계정 설정').
  2) OAuth (기존) — 최초 1회 브라우저로 본인 계정 로그인, state_dir/token.json 재사용.
     동의 화면이 '테스트' 상태면 구글이 7일마다 토큰을 폐기한다.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

log = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]


class GoogleClients:
    """Sheets/Drive API 클라이언트 묶음 (지연 초기화)."""

    def __init__(
        self,
        state_dir: Path,
        credentials_file: Path,
        service_account_file: Path | None = None,
    ) -> None:
        self._token_path = state_dir / "token.json"
        self._credentials_file = credentials_file
        self._sa_file = service_account_file
        self._sheets = None
        self._drive = None
        self._creds = None
        # 서비스 계정 모드면 그 이메일 (안내 메시지·공유 대상 표시용), OAuth 면 빈 문자열
        self.service_account_email = ""
        if self.uses_service_account:
            self.service_account_email = _read_sa_email(service_account_file)

    @classmethod
    def from_config(cls, cfg) -> GoogleClients:
        return cls(cfg.state_dir, cfg.google_credentials, cfg.google_service_account)

    @property
    def uses_service_account(self) -> bool:
        return bool(self._sa_file) and self._sa_file.exists()

    @property
    def sheets(self):
        if self._sheets is None:
            self._sheets = build(
                "sheets", "v4", credentials=self._credentials(), cache_discovery=False
            )
        return self._sheets

    @property
    def drive(self):
        if self._drive is None:
            self._drive = build(
                "drive", "v3", credentials=self._credentials(), cache_discovery=False
            )
        return self._drive

    def _credentials(self):
        if self._creds is None:
            if self.uses_service_account:
                self._creds = service_account.Credentials.from_service_account_file(
                    str(self._sa_file), scopes=SCOPES
                )
                log.info("구글 인증: 서비스 계정 %s", self.service_account_email)
            else:
                self._creds = self._oauth_credentials()
        return self._creds

    def _oauth_credentials(self) -> Credentials:
        creds: Credentials | None = None
        if self._token_path.exists():
            creds = Credentials.from_authorized_user_file(str(self._token_path), SCOPES)
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                self._save(creds)
            except RefreshError as e:
                # 저장된 토큰이 만료·폐기됨 (invalid_grant). OAuth 동의 화면이 '테스트' 상태면
                # 구글이 7일마다 토큰을 폐기한다. 멈추지 말고 다시 로그인 받는다.
                log.warning(
                    "저장된 구글 토큰이 만료되었습니다(%s) — 브라우저로 다시 로그인합니다. "
                    "자주 반복되면 클라우드 콘솔의 OAuth 동의 화면을 '프로덕션'으로 게시하세요.",
                    e,
                )
                creds = None
        if not creds or not creds.valid:
            if not self._credentials_file.exists():
                raise FileNotFoundError(
                    f"구글 인증 파일이 없습니다: {self._credentials_file}\n"
                    "→ README 의 '구글 인증 설정' 절차대로 credentials.json 을 "
                    "받아 프로그램 폴더에 두세요."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(self._credentials_file), SCOPES)
            creds = flow.run_local_server(port=0)
            self._save(creds)
            log.info("구글 로그인 완료 — 토큰 저장: %s", self._token_path)
        return creds

    def _save(self, creds: Credentials) -> None:
        self._token_path.parent.mkdir(parents=True, exist_ok=True)
        self._token_path.write_text(creds.to_json(), encoding="utf-8")


def _read_sa_email(path: Path) -> str:
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("client_email", "")
    except (OSError, ValueError):
        return ""


def access_hint(err: Exception, clients: GoogleClients | None) -> str:
    """권한 오류(403/404)일 때 사용자에게 보여줄 해결 안내. 해당 없으면 빈 문자열."""
    status = getattr(getattr(err, "resp", None), "status", None)
    if status not in (403, 404) or not clients or not clients.uses_service_account:
        return ""
    return (
        f"서비스 계정({clients.service_account_email})이 이 파일에 접근할 수 없습니다.\n"
        "→ 원장 스프레드시트·원본보관 폴더·장부 폴더를 위 이메일과 '편집자'로 공유했는지 "
        "확인하세요 (README '서비스 계정 설정')."
    )


def find_file_link(drive, folder_id: str, filename: str) -> str:
    """보관 폴더(하위 포함)에서 파일명으로 찾아 웹 링크를 돌려준다.

    드라이브 데스크톱이 업로드를 끝내기 전이면 못 찾을 수 있다 —
    그 경우 빈 문자열을 돌려주고, 다음 실행에서 링크가 채워진다.
    """
    safe_name = filename.replace("'", "\\'")
    result = (
        drive.files()
        .list(
            q=f"name = '{safe_name}' and trashed = false",
            fields="files(id, webViewLink, parents)",
            pageSize=5,
        )
        .execute()
    )
    files = result.get("files", [])
    if not files:
        return ""
    return files[0].get("webViewLink", "")
