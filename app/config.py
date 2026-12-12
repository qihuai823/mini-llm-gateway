from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

# Shipped so a fresh clone can boot. It must never be accepted in a deployment, so the app refuses
# to start with it unless the operator explicitly opts in.
DEFAULT_MASTER_KEY = "dev-master-key-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MINI_GW_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://mini:mini@localhost:5432/mini_gw"
    redis_url: str = "redis://localhost:6379/0"
    master_key: str = DEFAULT_MASTER_KEY
    encryption_key: str = ""
    allow_insecure_defaults: bool = False
    ui_password: str = ""

    log_level: str = "INFO"
    request_max_bytes: int = 1_048_576
    enable_http2: bool = True

    key_cache_local_ttl_s: int = 5
    key_cache_local_size: int = 10_000
    key_cache_redis_ttl_s: int = 30

    reserve_ttl_s: int = 900
    # off   : record spend, never block
    # admit : reserve an estimate and block when it exceeds the limit (best effort, NOT a hard cap)
    # strict: admit only when the whole request cost has a provable upper bound; otherwise reject
    budget_enforcement: Literal["off", "admit", "strict"] = "admit"
    max_reserve_micros: int = 5_000_000
    # Reasoning tokens are billed but are NOT bounded by `max_tokens`, so a reservation that only
    # budgets `max_tokens` can underestimate the real cost by an order of magnitude.
    reasoning_reserve_tokens: int = 2_048
    default_max_tokens: int = 1024

    rate_limit_rpm: int = 120
    rate_limit_window_s: int = 60
    redis_max_connections: int = 64

    breaker_failure_threshold: int = 3
    breaker_base_cooldown_ms: int = 5_000
    breaker_max_cooldown_ms: int = 300_000

    spend_log_batch_size: int = 100
    spend_log_flush_ms: int = 200
    spend_log_enabled: bool = True

    budget_rebuild_interval_s: int = 300
    budget_window_sweep_interval_s: int = 60

    connect_timeout_ms: int = 3_000
    ttfb_timeout_ms: int = 30_000
    idle_timeout_ms: int = 60_000
    total_timeout_ms: int = 600_000

    max_upstream_attempts: int = 2
    retry_upstream_status: bool = False

    # Off by default: an upstream pointing at 127.0.0.1 can reach Redis, Postgres or cloud metadata.
    # Local models (ollama) need an explicit opt-in.
    allow_loopback_upstream: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()


def read_dotenv(path: str = ".env") -> dict[str, str]:
    """Provider credentials are not MINI_GW_ prefixed, so scripts read .env directly."""
    from pathlib import Path

    file = Path(path)
    if not file.exists():
        return {}
    values: dict[str, str] = {}
    for line in file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values
