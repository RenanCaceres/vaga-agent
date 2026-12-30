from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _as_int(value: str | None, default: int) -> int:
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


@dataclass
class Settings:
    # Execution & safety
    dry_run: bool = True
    auto_send_email: bool = False
    auto_apply_browser: bool = False
    min_match_score: int = 65
    max_email_applications_per_day: int = 15
    max_browser_applications_per_day: int = 10

    # Scheduling
    timezone: str = "America/Sao_Paulo"
    collect_interval_minutes: int = 120
    reply_poll_interval_minutes: int = 10
    apply_interval_minutes: int = 15
    daily_report_hour: int = 20
    daily_report_minute: int = 0

    # LLM
    llm_provider: str = "gemini"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-flash-lite-latest"
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    openai_base_url: str = "https://api.openai.com/v1"

    # Email SMTP + IMAP
    email_address: str = ""
    email_app_password: str = ""
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    report_recipient_email: str = ""

    # Search APIs with automatic cascading failover (Plan A -> Plan B -> Plan C -> Plan D)
    search_provider_order: str = "serper,tavily,serpapi,brave"
    serper_api_key: str = ""
    tavily_api_key: str = ""
    serpapi_api_key: str = ""
    brave_api_key: str = ""

    # Optional job APIs
    github_token: str = ""
    adzuna_app_id: str = ""
    adzuna_app_key: str = ""
    jooble_api_key: str = ""

    # Optional Telegram
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # When False (default when Telegram is configured), ALL agent alerts, Q&A prompts and daily reports
    # go exclusively to Telegram so your Gmail inbox stays clean (Gmail is still used for recruiter emails!).
    notify_via_email: bool = False

    # Optional WAHA (reuses an existing WhatsApp HTTP API container in read-only mode)
    waha_base_url: str = ""
    waha_api_key: str = ""
    waha_session: str = "default"

    # Optional Browser Extension Companion API (Opera GX / Chrome Manifest V3)
    extension_api_enabled: bool = True
    extension_api_port: int = 8765
    extension_api_key: str = ""

    # Browser / noVNC
    browser_headless: bool = True
    browser_profile_dir: Path = field(default_factory=lambda: Path("browser_profile"))
    novnc_public_url: str = "http://localhost:6080/vnc.html"

    # Paths
    root_dir: Path = field(default_factory=lambda: Path.cwd())
    data_dir: Path = field(default_factory=lambda: Path("data"))
    resumes_dir: Path = field(default_factory=lambda: Path("generated_resumes"))
    config_dir: Path = field(default_factory=lambda: Path("config"))
    templates_dir: Path = field(default_factory=lambda: Path("templates"))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "vaga_agent.db"

    @property
    def screenshots_dir(self) -> Path:
        return self.data_dir / "screenshots"

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.resumes_dir.mkdir(parents=True, exist_ok=True)
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        self.browser_profile_dir.mkdir(parents=True, exist_ok=True)

    def _load_yaml_with_example(self, filename: str, example_filename: str) -> dict[str, Any]:
        primary = self.config_dir / filename
        fallback = self.config_dir / example_filename
        target = primary if primary.exists() else fallback
        with open(target, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}

    def load_master_profile(self) -> dict[str, Any]:
        return self._load_yaml_with_example("master_profile.yaml", "master_profile.example.yaml")

    def load_qa_bank(self) -> dict[str, Any]:
        return self._load_yaml_with_example("qa_bank.yaml", "qa_bank.example.yaml")

    def load_search_queries(self) -> dict[str, Any]:
        return self._load_yaml_with_example("search_queries.yaml", "search_queries.yaml")

    def load_whatsapp_groups(self) -> dict[str, Any]:
        primary = self.config_dir / "whatsapp_groups.yaml"
        if not primary.exists():
            return {"enabled": False, "groups": []}
        with open(primary, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {"enabled": False, "groups": []}


def load_settings(root_dir: Path | None = None) -> Settings:
    base = (root_dir or Path(__file__).resolve().parents[2]).resolve()
    env_file = base / ".env"
    if env_file.exists():
        load_dotenv(env_file)

    def _resolve_path(env_key: str, default_rel: str) -> Path:
        raw = os.getenv(env_key)
        if not raw:
            return base / default_rel
        p = Path(raw)
        # If .env came from Docker (/app/...) while running locally outside Docker, resolve relative to project root
        if p.is_absolute() and str(p).startswith("/app/") and not Path("/app").exists():
            return base / str(p).removeprefix("/app/")
        return p if p.is_absolute() else base / p

    s = Settings(
        dry_run=_as_bool(os.getenv("DRY_RUN"), True),
        auto_send_email=_as_bool(os.getenv("AUTO_SEND_EMAIL"), False),
        auto_apply_browser=_as_bool(os.getenv("AUTO_APPLY_BROWSER"), False),
        min_match_score=_as_int(os.getenv("MIN_MATCH_SCORE"), 65),
        max_email_applications_per_day=_as_int(os.getenv("MAX_EMAIL_APPLICATIONS_PER_DAY"), 15),
        max_browser_applications_per_day=_as_int(os.getenv("MAX_BROWSER_APPLICATIONS_PER_DAY"), 10),
        timezone=os.getenv("TIMEZONE", "America/Sao_Paulo"),
        collect_interval_minutes=_as_int(os.getenv("COLLECT_INTERVAL_MINUTES"), 120),
        reply_poll_interval_minutes=_as_int(os.getenv("REPLY_POLL_INTERVAL_MINUTES"), 10),
        apply_interval_minutes=_as_int(os.getenv("APPLY_INTERVAL_MINUTES"), 15),
        daily_report_hour=_as_int(os.getenv("DAILY_REPORT_HOUR"), 20),
        daily_report_minute=_as_int(os.getenv("DAILY_REPORT_MINUTE"), 0),
        llm_provider=os.getenv("LLM_PROVIDER", "gemini").strip().lower(),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-flash-lite-latest").strip(),
        openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
        openai_model=os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip(),
        openai_base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").strip(),
        email_address=os.getenv("EMAIL_ADDRESS", "").strip(),
        email_app_password=os.getenv("EMAIL_APP_PASSWORD", "").replace(" ", "").strip(),
        smtp_host=os.getenv("SMTP_HOST", "smtp.gmail.com").strip(),
        smtp_port=_as_int(os.getenv("SMTP_PORT"), 587),
        imap_host=os.getenv("IMAP_HOST", "imap.gmail.com").strip(),
        imap_port=_as_int(os.getenv("IMAP_PORT"), 993),
        report_recipient_email=(
            os.getenv("REPORT_RECIPIENT_EMAIL", "").strip()
            or os.getenv("EMAIL_ADDRESS", "").strip()
        ),
        search_provider_order=os.getenv("SEARCH_PROVIDER_ORDER", "serper,tavily,serpapi,brave").strip(),
        serper_api_key=os.getenv("SERPER_API_KEY", "").strip(),
        tavily_api_key=os.getenv("TAVILY_API_KEY", "").strip(),
        serpapi_api_key=os.getenv("SERPAPI_API_KEY", "").strip(),
        brave_api_key=os.getenv("BRAVE_API_KEY", "").strip(),
        github_token=os.getenv("GITHUB_TOKEN", "").strip(),
        adzuna_app_id=os.getenv("ADZUNA_APP_ID", "").strip(),
        adzuna_app_key=os.getenv("ADZUNA_APP_KEY", "").strip(),
        jooble_api_key=os.getenv("JOOBLE_API_KEY", "").strip(),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        notify_via_email=_as_bool(
            os.getenv("NOTIFY_VIA_EMAIL"),
            default=not bool(os.getenv("TELEGRAM_BOT_TOKEN", "").strip() and os.getenv("TELEGRAM_CHAT_ID", "").strip()),
        ),
        waha_base_url=os.getenv("WAHA_BASE_URL", "").strip().rstrip("/"),
        waha_api_key=os.getenv("WAHA_API_KEY", "").strip(),
        waha_session=os.getenv("WAHA_SESSION", "default").strip() or "default",
        extension_api_enabled=_as_bool(os.getenv("EXTENSION_API_ENABLED"), True),
        extension_api_port=_as_int(os.getenv("EXTENSION_API_PORT"), 8765),
        extension_api_key=os.getenv("EXTENSION_API_KEY", "").strip(),
        browser_headless=_as_bool(os.getenv("BROWSER_HEADLESS"), True),
        browser_profile_dir=_resolve_path("BROWSER_PROFILE_DIR", "browser_profile"),
        novnc_public_url=os.getenv("NOVNC_PUBLIC_URL", "http://localhost:6080/vnc.html").strip(),
        root_dir=base,
        data_dir=_resolve_path("DATA_DIR", "data"),
        resumes_dir=_resolve_path("RESUMES_DIR", "generated_resumes"),
        config_dir=_resolve_path("CONFIG_DIR", "config"),
        templates_dir=_resolve_path("TEMPLATES_DIR", "templates"),
    )
    s.ensure_directories()
    return s
