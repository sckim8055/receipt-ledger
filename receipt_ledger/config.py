"""설정 로드·검증 — 모든 조정 가능한 값은 config.yaml 한 곳에서."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_PHOTO_MARKERS = ["사진"]
DEFAULT_FILENAME_PATTERNS = [
    r"KakaoTalk_Photo_(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})-(?P<H>\d{2})-(?P<M>\d{2})-(?P<S>\d{2})",
    r"KakaoTalk_(?P<y>\d{4})(?P<m>\d{2})(?P<d>\d{2})_(?P<H>\d{2})(?P<M>\d{2})(?P<S>\d{2})",
    r"(?P<y>\d{4})(?P<m>\d{2})(?P<d>\d{2})_(?P<H>\d{2})(?P<M>\d{2})(?P<S>\d{2})",
]


class ConfigError(Exception):
    """설정이 없거나 값이 빠졌을 때 — 메시지에 조치 방법을 담는다."""


@dataclass
class ParserConfig:
    photo_markers: list[str] = field(default_factory=lambda: list(DEFAULT_PHOTO_MARKERS))
    photo_filename_patterns: list[str] = field(
        default_factory=lambda: list(DEFAULT_FILENAME_PATTERNS)
    )


@dataclass
class CategoryConfig:
    """품목 카테고리 자동 분류 설정 — 혼합 방식 (키워드 규칙 우선, AI 보완).

    labels 가 비어 있으면 자동 분류는 완전히 꺼진다 (카테고리 열은 빈칸).
    rules 는 '키워드 → 카테고리' 확정 규칙: 상호명이나 품목명에 키워드가
    포함되면 AI 판단과 무관하게 그 카테고리로 정해진다.
    """

    labels: list[str] = field(default_factory=list)  # 예: ["식비", "소모품", "교통", "기타"]
    rules: dict[str, str] = field(default_factory=dict)  # 예: {"커피": "식비"}

    @property
    def enabled(self) -> bool:
        return bool(self.labels)


@dataclass
class TelegramConfig:
    """텔레그램 실시간 수집 설정."""

    bot_token: str = ""
    teams: dict[str, str] = field(default_factory=dict)  # chat_id(문자열) → 팀명
    reply_in_chat: bool = True  # 사진 접수 결과("기록됨/확인필요")를 방에 답장할지
    notify_status_change: bool = True  # 팀장의 지급완료/반려를 방에 알릴지 (FR-13)
    leader_sync_minutes: int = 5  # 팀 시트 변경 확인 주기(분) = 지급 알림의 최대 지연

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token)

    def team_of(self, chat_id: int) -> str | None:
        return self.teams.get(str(chat_id))

    def chat_of(self, team: str) -> int | None:
        """팀명 → chat_id (teams 매핑의 역방향). 지급완료 알림을 보낼 방을 찾는다."""
        for cid, t in self.teams.items():
            if t == team:
                try:
                    return int(cid)
                except ValueError:
                    return None
        return None


# 배포용 대시보드 템플릿(샘플 데이터에 연결된 공개 보고서)
DEFAULT_DASHBOARD_TEMPLATE = "63d47398-93ee-46f4-b93c-67ba7c0e664a"


@dataclass
class Config:
    watch_dir: Path
    archive_dir: Path
    drive_archive_folder_id: str
    ledger_spreadsheet_id: str
    gemini_api_key: str
    gemini_model: str
    dry_run: bool
    state_dir: Path
    parser: ParserConfig
    telegram: TelegramConfig
    # 구글 OAuth 클라이언트 파일 위치 — 기본값은 프로그램 폴더의 credentials.json.
    # 다른 곳에 두고 싶으면 config.yaml 의 google_credentials 로 바꾼다.
    google_credentials: Path = Path("credentials.json")
    # v0.8.0: 서비스 계정 키(JSON). 파일이 있으면 브라우저 로그인 대신 이 키로 인증한다
    # (토큰 만료 없음 — 텔레그램 상주 모드용). 없으면 위 OAuth 방식 그대로.
    google_service_account: Path = Path("service_account.json")
    categories: CategoryConfig = field(default_factory=CategoryConfig)
    # 자동 생성되는 팀/개인 장부(영수증장부-*)를 넣을 드라이브 폴더 ID.
    # 비워두면 내 드라이브 최상위에 생성된다. 이미 만들어진 장부는 옮기지 않는다
    # (시트는 ID 로 참조하므로 드라이브에서 손으로 옮겨도 동작에 지장 없음).
    mirror_folder_id: str = ""
    # v0.9.0: 대시보드 템플릿(데이터 스튜디오/루커 스튜디오) 보고서 ID.
    # init 이 이 템플릿을 내 원장에 연결하는 '복사 링크'를 출력한다. 비우면 링크 생략.
    dashboard_template_report_id: str = DEFAULT_DASHBOARD_TEMPLATE

    @property
    def state_file(self) -> Path:
        return self.state_dir / "processed.json"

    @property
    def report_dir(self) -> Path:
        return self.state_dir / "reports"


_REQUIRED_KEYS = ["watch_dir", "state_dir"]
_PLACEHOLDER_PREFIX = "여기에"


def load_config(path: Path) -> Config:
    """config.yaml 을 읽어 Config 로 변환. 문제가 있으면 조치 방법과 함께 실패."""
    if not path.exists():
        raise ConfigError(
            f"설정 파일이 없습니다: {path}\n"
            "→ config.example.yaml 을 config.yaml 로 복사한 뒤 값을 채우세요."
        )
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    missing = [k for k in _REQUIRED_KEYS if not raw.get(k)]
    if missing:
        raise ConfigError(
            f"설정에 다음 항목이 비어 있습니다: {', '.join(missing)}\n"
            f"→ {path} 를 열어 해당 값을 채우세요."
        )

    parser_raw = raw.get("parser") or {}
    parser = ParserConfig(
        photo_markers=parser_raw.get("photo_markers") or list(DEFAULT_PHOTO_MARKERS),
        photo_filename_patterns=(
            parser_raw.get("photo_filename_patterns") or list(DEFAULT_FILENAME_PATTERNS)
        ),
    )

    cat_raw = raw.get("categories") or {}
    categories = CategoryConfig(
        labels=[str(x).strip() for x in (cat_raw.get("labels") or []) if str(x).strip()],
        rules={
            str(k).strip(): str(v).strip()
            for k, v in (cat_raw.get("rules") or {}).items()
            if str(k).strip() and str(v).strip()
        },
    )

    tg_raw = raw.get("telegram") or {}
    telegram = TelegramConfig(
        bot_token=_clean(tg_raw.get("bot_token", "")),
        teams={str(k): str(v) for k, v in (tg_raw.get("teams") or {}).items()},
        reply_in_chat=bool(tg_raw.get("reply_in_chat", True)),
        notify_status_change=bool(tg_raw.get("notify_status_change", True)),
        leader_sync_minutes=max(1, int(tg_raw.get("leader_sync_minutes", 5) or 5)),
    )

    return Config(
        watch_dir=Path(raw["watch_dir"]),
        archive_dir=Path(raw.get("archive_dir", "")),
        drive_archive_folder_id=_clean(raw.get("drive_archive_folder_id", "")),
        ledger_spreadsheet_id=_clean(raw.get("ledger_spreadsheet_id", "")),
        gemini_api_key=_clean(raw.get("gemini_api_key", "")),
        gemini_model=raw.get("gemini_model", "gemini-3.5-flash"),
        dry_run=bool(raw.get("dry_run", True)),
        state_dir=Path(raw["state_dir"]),
        parser=parser,
        telegram=telegram,
        google_credentials=Path(raw.get("google_credentials") or "credentials.json"),
        google_service_account=Path(
            raw.get("google_service_account") or "service_account.json"
        ),
        categories=categories,
        mirror_folder_id=_clean(raw.get("mirror_folder_id", "")),
        dashboard_template_report_id=_clean(
            str(raw.get("dashboard_template_report_id", DEFAULT_DASHBOARD_TEMPLATE) or "")
        ),
    )


def _clean(value: str) -> str:
    """예시 파일의 '여기에_...' 자리표시 값은 빈 값으로 취급한다."""
    value = (value or "").strip()
    return "" if value.startswith(_PLACEHOLDER_PREFIX) else value


def require(value: str, name: str, how: str) -> str:
    """실제 기록 모드에서만 필요한 값의 검증 — dry-run 은 없어도 돌게."""
    if not value:
        raise ConfigError(f"설정 '{name}' 이(가) 비어 있습니다.\n→ {how}")
    return value
