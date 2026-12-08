"""Configuration: secrets/machine values from env (.env), tunables from config/*.yaml.

Everything is validated by pydantic so a typo fails at startup, not mid-run.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    PositiveFloat,
    PositiveInt,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_DIR = PROJECT_ROOT / "config"


class Settings(BaseSettings):
    """Environment-driven settings. Variables are prefixed ``PM_``."""

    model_config = SettingsConfigDict(env_prefix="PM_", env_file=".env", extra="ignore")

    env: Literal["dev", "prod", "test"] = "dev"
    database_url: str | None = None
    admin_email: str | None = None
    log_dir: Path = Path("logs")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    config_dir: Path = DEFAULT_CONFIG_DIR
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None  # Gmail app password; never commit it
    smtp_from: str | None = None
    dashboard_secret: str | None = None  # signs session cookies; set a long random value
    dashboard_https: bool = False  # true behind HTTPS (VPS): cookies become Secure-only
    # The reverse proxy's address(es), trusted for X-Forwarded-For (client IPs for the login
    # throttle). Same-host proxy: keep the default. Comma-separated; never "*".
    dashboard_proxy_ips: str = "127.0.0.1"
    token_key: str | None = None  # Fernet key encrypting coordinators' Promise Tracker API keys


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ApiConfig(_Strict):
    base_url: HttpUrl
    public_site_url: HttpUrl
    public_promise_url: str
    user_agent: str
    min_interval_seconds: PositiveFloat
    timeout_seconds: PositiveFloat
    max_retries: int = Field(ge=0)
    backoff_base_seconds: PositiveFloat
    max_retry_after_seconds: PositiveFloat


class MonitorConfig(_Strict):
    full_sweep_weekday: int = Field(ge=0, le=6)
    anomaly_change_ratio: float = Field(gt=0, le=1)
    anomaly_min_changes: PositiveInt


class NewsConfig(_Strict):
    enabled: bool
    batch_size: PositiveInt
    max_calls_per_run: int = Field(ge=0)
    lookback_days: PositiveInt
    min_relevance: float = Field(ge=0, le=1)
    max_results_per_promise: PositiveInt
    # On-demand "Search news now" from a promise page (one Claude call each, ≈ $0.1-0.3).
    searches_per_user_per_day: PositiveInt = 10
    search_cooldown_minutes: int = Field(default=60, ge=0)  # per promise


class LLMModels(_Strict):
    news_scout: str
    writer: str
    default: str


class LLMConfig(_Strict):
    backend: Literal["claude_cli"]
    claude_bin: str
    timeout_seconds: PositiveFloat
    max_retries: int = Field(ge=0)
    models: LLMModels


class Outlet(_Strict):
    domain: str
    name: str


class NewsSourcesConfig(_Strict):
    outlets: tuple[Outlet, ...]  # known outlets: named on evidence rows, accepted on any TLD
    official_suffixes: tuple[str, ...] = ()
    nigerian_suffixes: tuple[str, ...] = ()  # any host under these is a Nigerian site
    blocked: tuple[str, ...] = ()  # never accepted, even if known or *.ng


class FetchConfig(_Strict):
    """SafeFetcher limits + cache for reading accepted evidence pages (domain/fetch.py)."""

    timeout_seconds: PositiveFloat
    max_redirects: PositiveInt
    max_retries: int = Field(ge=0)
    per_host_interval_seconds: PositiveFloat
    cache_days: PositiveInt
    max_bytes: PositiveInt
    min_text_chars: PositiveInt


class ArticleConfig(_Strict):
    target_words: PositiveInt
    min_words: PositiveInt
    max_words: PositiveInt
    house_examples: int = Field(ge=0, le=8)

    @model_validator(mode="after")
    def _ordered(self) -> ArticleConfig:
        return _check_article(self)

    min_links: PositiveInt
    max_rewrites: int = Field(ge=0)
    dedupe_similarity: float = Field(gt=0, le=1)
    dedupe_window_days: PositiveInt
    max_headline_words: PositiveInt
    max_quote_words: PositiveInt
    max_groups_per_run: PositiveInt


def _check_article(cfg: ArticleConfig) -> ArticleConfig:
    if not cfg.min_words <= cfg.target_words <= cfg.max_words:
        raise ValueError("article: need min_words <= target_words <= max_words")
    return cfg


class ReviewConfig(_Strict):
    dashboard_url: str  # linked from digests
    stale_after_days: PositiveInt
    briefs_per_user_per_day: PositiveInt = 20  # "Write an update" requests (LLM + fetch cost)


class SubmissionsConfig(_Strict):
    """Sending approved articles to Promise Tracker's review queue (PRD §8d, P12)."""

    enabled: bool
    base_url: HttpUrl
    timeout_seconds: PositiveFloat
    poll_max_per_run: int = Field(ge=0)

    @model_validator(mode="after")
    def _https(self) -> SubmissionsConfig:
        if self.base_url.scheme != "https":
            raise ValueError("submissions.base_url must be https (tokens travel in headers)")
        return self


class LogsConfig(_Strict):
    retention_days: PositiveInt


class NotifyConfig(_Strict):
    enabled: bool
    missed_run_hours: PositiveInt
    consecutive_failures_urgent: PositiveInt


class TunablesConfig(_Strict):
    api: ApiConfig
    monitor: MonitorConfig
    fetch: FetchConfig
    news: NewsConfig
    llm: LLMConfig
    article: ArticleConfig
    review: ReviewConfig
    submissions: SubmissionsConfig
    logs: LogsConfig
    notify: NotifyConfig
    timezone_display: str


class PriorityConfig(_Strict):
    default_rank: PositiveInt
    ranks: dict[str, PositiveInt]

    def rank_for(self, key: str) -> int:
        return self.ranks.get(key, self.default_rank)


class AppConfig(_Strict):
    tunables: TunablesConfig
    states: tuple[str, ...]
    priority: PriorityConfig
    banned_terms: tuple[str, ...]
    news_sources: NewsSourcesConfig


class ConfigError(RuntimeError):
    """Raised when a config file is missing or invalid."""


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigError(f"missing config file: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a mapping at top level")
    return data


def load_app_config(config_dir: Path = DEFAULT_CONFIG_DIR) -> AppConfig:
    """Load and validate all YAML config from ``config_dir``."""
    states = _read_yaml(config_dir / "states.yaml").get("states")
    if not isinstance(states, list) or not states:
        raise ConfigError("states.yaml: 'states' must be a non-empty list")
    if len(set(states)) != len(states):
        raise ConfigError("states.yaml: duplicate state names")

    terms = _read_yaml(config_dir / "banned_terms.yaml").get("terms", [])

    return AppConfig(
        tunables=TunablesConfig.model_validate(_read_yaml(config_dir / "settings.yaml")),
        states=tuple(states),
        priority=PriorityConfig.model_validate(_read_yaml(config_dir / "priority.yaml")),
        banned_terms=tuple(str(t).lower() for t in terms),
        news_sources=NewsSourcesConfig.model_validate(_read_yaml(config_dir / "news_sources.yaml")),
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
