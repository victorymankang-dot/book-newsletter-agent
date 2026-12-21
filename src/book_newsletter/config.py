"""환경변수(.env) 기반 설정 관리 모듈."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - python-dotenv 미설치 환경 폴백
    load_dotenv = None


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    """애플리케이션 환경변수 설정.

    실제 API 키와 웹훅 주소는 `.env` 파일 또는 런타임 환경변수에서 주입합니다.
    """

    app_env: str = "development"
    log_level: str = "INFO"
    dry_run: bool = True

    # 1단계: 도서 수집 API
    aladin_ttb_key: str = ""
    naver_client_id: str = ""
    naver_client_secret: str = ""
    google_books_api_key: str = ""

    # 3~4단계: LLM 설정
    llm_provider: str = "gemini"
    llm_model: str = "gemini-3.5-flash-lite"
    gemini_api_key: str = ""
    openai_api_key: str = ""
    anthropic_api_key: str = ""

    # 5단계: 발행 웹훅 / 이메일
    slack_webhook_url: str = ""
    discord_webhook_url: str = ""
    newsletter_webhook_url: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    newsletter_from_email: str = ""
    newsletter_to_emails: tuple[str, ...] = ()

    # 프로젝트 경로
    base_dir: Path = Path(__file__).resolve().parents[2]

    @property
    def data_dir(self) -> Path:
        return self.base_dir / "data"

    @property
    def config_path(self) -> Path:
        return self.base_dir / "configs" / "pipeline.yaml"

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Settings:
        """`.env` 파일과 OS 환경변수로부터 설정을 로드합니다."""
        if load_dotenv is not None:
            load_dotenv(dotenv_path=env_file, override=False)

        raw_emails = os.getenv("NEWSLETTER_TO_EMAILS", "")
        to_emails = tuple(email.strip() for email in raw_emails.split(",") if email.strip())

        return cls(
            app_env=os.getenv("APP_ENV", "development"),
            log_level=os.getenv("LOG_LEVEL", "INFO"),
            dry_run=_parse_bool(os.getenv("DRY_RUN"), default=True),
            aladin_ttb_key=os.getenv("ALADIN_TTB_KEY", ""),
            naver_client_id=os.getenv("NAVER_CLIENT_ID", ""),
            naver_client_secret=os.getenv("NAVER_CLIENT_SECRET", ""),
            google_books_api_key=os.getenv("GOOGLE_BOOKS_API_KEY", ""),
            llm_provider=os.getenv("LLM_PROVIDER", "gemini"),
            llm_model=os.getenv("LLM_MODEL", "gemini-3.5-flash-lite"),
            gemini_api_key=os.getenv("GEMINI_API_KEY", ""),
            openai_api_key=os.getenv("OPENAI_API_KEY", ""),
            anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", ""),
            slack_webhook_url=os.getenv("SLACK_WEBHOOK_URL", ""),
            discord_webhook_url=os.getenv("DISCORD_WEBHOOK_URL", ""),
            newsletter_webhook_url=os.getenv("NEWSLETTER_WEBHOOK_URL", ""),
            smtp_host=os.getenv("SMTP_HOST", ""),
            smtp_port=int(os.getenv("SMTP_PORT", "587")),
            smtp_user=os.getenv("SMTP_USER", ""),
            smtp_password=os.getenv("SMTP_PASSWORD", ""),
            newsletter_from_email=os.getenv("NEWSLETTER_FROM_EMAIL", ""),
            newsletter_to_emails=to_emails,
        )
