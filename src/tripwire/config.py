"""Process configuration from environment variables (secrets live only in .env)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

DEFAULT_MODEL = "claude-haiku-5-5"


class ConfigError(ValueError):
    pass


def load_dotenv(path: Path, environ: dict[str, str] | None = None) -> None:
    """Minimal .env reader: KEY=VALUE lines; never overrides variables already set."""
    environ = os.environ if environ is None else environ
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        environ.setdefault(key, value)


def _https_url(value: str) -> str | None:
    """Telegram opens Mini Apps only over HTTPS; anything else turns the analytics links off."""
    value = value.strip()
    if not value:
        return None
    if not value.startswith("https://"):
        raise ConfigError("ANALYTICS_URL must start with https://")
    return value if value.endswith("/") else value + "/"


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    owner_id: int
    anthropic_api_key: str | None = None
    llm_model: str = DEFAULT_MODEL
    llm_effort: str = "low"
    ai_enabled: bool = True
    ai_daily_budget_usd: float = 0.1
    ai_min_rule_score: int = 50
    ai_input: str = "headline"
    finnhub_api_key: str | None = None
    data_dir: Path = Path("data")
    sources_file: Path = Path("config/sources.toml")
    profile_file: Path = Path("config/profile.toml")
    timezone: str = "Europe/Kyiv"
    health_host: str = "127.0.0.1"
    health_port: int = 8080
    log_level: str = "INFO"
    log_format: str = "json"
    http_user_agent: str = "tripwire-news-bot/0.1"
    simulation: bool = False
    max_item_age_minutes: int = 180
    market_enabled: bool = True
    reaction_windows: tuple[str, ...] = ("5m", "1h", "1d")
    impact_z: float = 2.0
    impact_max_adjust: int = 15
    impact_prior_events: int = 10
    market_assets_file: Path | None = None
    urgent_rules_file: Path | None = None  # own copy of data/urgent.toml (URGENT_RULES_FILE)
    analytics_url: str | None = None  # public HTTPS address of the analytics page (ANALYTICS_URL, docs/ANALYTICS.md)
    imap_host: str | None = None  # broker reports mailbox (docs/BROKER_IMPORT.md); the password only in .env
    imap_user: str | None = None
    imap_password: str | None = None
    imap_folder: str = "INBOX"
    imap_senders: tuple[str, ...] = ("trading212.com",)
    imap_interval: int = 1800
    private_data_key: str | None = None
    portfolio_file: Path = Path("config/portfolio.toml")
    portfolio_interval: int = 300
    portfolio_constituent_feeds: int = 5
    portfolio_yahoo_rss: bool = True
    tax_rate: int = 15
    tax_fx_method: str = "daily"
    tax_value_test_includes_exempt: bool = True
    tax_reminder_hour: int = 9

    @property
    def db_path(self) -> Path:
        return self.data_dir / "tripwire.db"

    @property
    def ai_available(self) -> bool:
        return self.ai_enabled and bool(self.anthropic_api_key)

    def secrets(self) -> list[str]:
        """Values that must never appear in logs."""
        return [s for s in (self.telegram_bot_token, self.anthropic_api_key, self.finnhub_api_key,
                            self.private_data_key, self.imap_password) if s]

    @property
    def private_path(self) -> Path:
        return self.data_dir / "private.enc"


def load_settings(environ: Mapping[str, str] | None = None, *, require_telegram: bool = True) -> Settings:
    env = os.environ if environ is None else environ

    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    owner_raw = env.get("TELEGRAM_OWNER_ID", "").strip()
    if require_telegram:
        if not token:
            raise ConfigError("TELEGRAM_BOT_TOKEN is not set (put it in .env)")
        if not owner_raw:
            raise ConfigError("TELEGRAM_OWNER_ID is not set (your numeric Telegram user id)")
    try:
        owner_id = int(owner_raw) if owner_raw else 0
    except ValueError as exc:
        raise ConfigError("TELEGRAM_OWNER_ID must be a number") from exc

    def num(name: str, default, cast):
        raw = env.get(name, "").strip()
        if not raw:
            return default
        try:
            return cast(raw)
        except ValueError as exc:
            raise ConfigError(f"{name} must be a {cast.__name__}") from exc

    effort = env.get("LLM_EFFORT", "low").strip() or "low"
    if effort not in {"low", "medium", "high", "xhigh", "max"}:
        raise ConfigError("LLM_EFFORT must be one of low, medium, high, xhigh, max")

    ai_input = env.get("AI_INPUT", "headline").strip() or "headline"
    if ai_input not in {"headline", "full"}:
        raise ConfigError("AI_INPUT must be headline or full")

    log_format = env.get("LOG_FORMAT", "json").strip() or "json"
    if log_format not in {"json", "text"}:
        raise ConfigError("LOG_FORMAT must be json or text")

    windows = tuple(w.strip() for w in env.get("REACTION_WINDOWS", "5m,1h,1d").split(",") if w.strip())
    if not windows or not all(re.match(r"^\d+[mhd]$", w) for w in windows):
        raise ConfigError("REACTION_WINDOWS must be a comma-separated list like 5m,1h,1d")
    assets_file = env.get("MARKET_ASSETS_FILE", "").strip()

    tax_rate = num("TAX_RATE", 15, int)
    if tax_rate not in (15, 23):
        raise ConfigError("TAX_RATE must be 15 or 23")
    fx_method = env.get("TAX_FX_METHOD", "daily").strip() or "daily"
    if fx_method not in ("daily", "uniform"):
        raise ConfigError("TAX_FX_METHOD must be daily or uniform")

    return Settings(
        telegram_bot_token=token,
        owner_id=owner_id,
        anthropic_api_key=env.get("ANTHROPIC_API_KEY", "").strip() or None,
        llm_model=env.get("LLM_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL,
        llm_effort=effort,
        ai_enabled=_bool(env.get("AI_ENABLED"), True),
        ai_daily_budget_usd=num("AI_DAILY_BUDGET_USD", 0.1, float),
        ai_min_rule_score=num("AI_MIN_RULE_SCORE", 50, int),
        ai_input=ai_input,
        finnhub_api_key=env.get("FINNHUB_API_KEY", "").strip() or None,
        data_dir=Path(env.get("DATA_DIR", "data")),
        sources_file=Path(env.get("SOURCES_FILE", "config/sources.toml")),
        profile_file=Path(env.get("PROFILE_FILE", "config/profile.toml")),
        timezone=env.get("TZ_NAME", "Europe/Kyiv").strip() or "Europe/Kyiv",
        health_host=env.get("HEALTH_HOST", "127.0.0.1"),
        health_port=num("HEALTH_PORT", 8080, int),
        log_level=env.get("LOG_LEVEL", "INFO").upper(),
        log_format=log_format,
        http_user_agent=env.get("HTTP_USER_AGENT", "").strip() or "tripwire-news-bot/0.1",
        simulation=_bool(env.get("SIMULATION"), False),
        max_item_age_minutes=num("MAX_ITEM_AGE_MINUTES", 180, int),
        market_enabled=_bool(env.get("MARKET_ENABLED"), True),
        reaction_windows=windows,
        impact_z=num("IMPACT_Z", 2.0, float),
        impact_max_adjust=num("IMPACT_MAX_ADJUST", 15, int),
        impact_prior_events=num("IMPACT_PRIOR_EVENTS", 10, int),
        market_assets_file=Path(assets_file) if assets_file else None,
        urgent_rules_file=Path(env["URGENT_RULES_FILE"]) if env.get("URGENT_RULES_FILE") else None,
        analytics_url=_https_url(env.get("ANALYTICS_URL", "")),
        imap_host=env.get("IMAP_HOST", "").strip() or None,
        imap_user=env.get("IMAP_USER", "").strip() or None,
        imap_password=env.get("IMAP_PASSWORD", "").strip() or None,
        imap_folder=env.get("IMAP_FOLDER", "INBOX").strip() or "INBOX",
        imap_senders=tuple(s.strip() for s in env.get("IMAP_SENDERS", "trading212.com").split(",") if s.strip()),
        imap_interval=num("IMAP_INTERVAL", 1800, int),
        private_data_key=env.get("PRIVATE_DATA_KEY", "").strip() or None,
        portfolio_file=Path(env.get("PORTFOLIO_FILE", "config/portfolio.toml")),
        portfolio_interval=max(60, num("PORTFOLIO_INTERVAL", 300, int)),
        portfolio_constituent_feeds=num("PORTFOLIO_CONSTITUENT_FEEDS", 5, int),
        portfolio_yahoo_rss=_bool(env.get("PORTFOLIO_YAHOO_RSS"), True),
        tax_rate=tax_rate,
        tax_fx_method=fx_method,
        tax_value_test_includes_exempt=_bool(env.get("TAX_VALUE_TEST_INCLUDES_EXEMPT"), True),
        tax_reminder_hour=min(23, max(0, num("TAX_REMINDER_HOUR", 9, int))),
    )
