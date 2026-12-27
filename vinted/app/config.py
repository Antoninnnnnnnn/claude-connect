from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices
from pydantic import AnyHttpUrl
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    api_key: str = Field(default="", repr=False, validation_alias=AliasChoices("API_KEY"))
    connector_key: str = Field(default="", repr=False, validation_alias="VINTED_CONNECTOR_KEY")
    public_url: AnyHttpUrl | None = Field(default=None, validation_alias="VINTED_PUBLIC_URL")
    # Bind loopback only: these services sit behind the local reverse proxy,
    # nothing should reach them from off-box. Override with VINTED_HOST.
    host: str = Field(default="127.0.0.1", validation_alias=AliasChoices("VINTED_HOST", "HOST"))
    port: int = Field(default=8091, validation_alias=AliasChoices("VINTED_PORT", "PORT"))
    default_domain: str = Field(default="fr", validation_alias=AliasChoices("VINTED_DEFAULT_DOMAIN", "DEFAULT_DOMAIN"))
    # Direct first; after a 403/401 the proxy takes over for this many seconds, then we retry direct.
    # One or several proxy lines, comma-separated. A 403/429 rests the current line and switches to the next.
    vinted_proxy: str | None = Field(default=None, validation_alias=AliasChoices("VINTED_PROXY", "EVOMI_PROXY"))
    vinted_proxy_rest: float = Field(default=60.0, ge=0, validation_alias="VINTED_PROXY_REST")
    # File of sticky proxy lines (one per line). Takes precedence over VINTED_PROXY when present.
    proxy_pool_file: str | None = Field(default=None, validation_alias=AliasChoices("VINTED_PROXY_FILE", "PROXY_POOL_FILE"))
    # Per-IP pacing: one line is never reused within this many seconds (the pool waits rather than burst one IP).
    vinted_proxy_line_gap: float = Field(default=10.0, ge=0, validation_alias="VINTED_PROXY_LINE_GAP")
    # A caller never waits longer than this for the pacing; beyond it the pool relaxes the gap (and counts it).
    vinted_proxy_max_wait: float = Field(default=5.0, ge=0, validation_alias="VINTED_PROXY_MAX_WAIT")
    # Sticky session lifetime minus a margin: past it the provider swaps the IP, so the line's cookies are dropped.
    vinted_proxy_sticky_ttl: float = Field(default=1740.0, ge=0, validation_alias="VINTED_PROXY_STICKY_TTL")
    proxy_dns_ttl: float = Field(default=900.0, ge=0, validation_alias="VINTED_PROXY_DNS_TTL")
    hedge_after: float = Field(default=3.5, ge=0, le=30, validation_alias="VINTED_HEDGE_AFTER")
    vinted_proxy_cooldown: float = Field(default=600.0, ge=0, validation_alias="VINTED_PROXY_COOLDOWN")
    # true : toujours passer par le proxy (nouvelle IP de sortie a chaque requete), jamais en direct.
    vinted_proxy_always: bool = Field(default=False, validation_alias="VINTED_PROXY_ALWAYS")
    # Page downloads in flight at once. The link (VPS/proxy) gives ~2 MB/s in total: past ~8 simultaneous
    # 550 KB pages every one of them slows down until they all time out, so extra calls wait in line.
    vinted_max_concurrency: int = Field(default=10, ge=1, le=64, validation_alias="VINTED_MAX_CONCURRENCY")
    vinted_timeout: float = Field(default=8.0, gt=0, le=60, validation_alias="VINTED_TIMEOUT")
    vinted_deadline: float = Field(default=30.0, gt=0, le=40, validation_alias="VINTED_DEADLINE")
    # Distinct upstream loads in flight before new ones get "busy" (identical calls share one load).
    vinted_max_pending: int = Field(default=64, ge=1, le=512, validation_alias="VINTED_MAX_PENDING")
    vinted_min_interval: float = Field(default=1.2, ge=0, le=10, validation_alias="VINTED_MIN_INTERVAL")
    # Vinted itself caches a catalog search ~120 s per normalized filter set: re-asking sooner returns the same page.
    vinted_cache_ttl: float = Field(default=120.0, ge=0, le=600, validation_alias="VINTED_CACHE_TTL")
    vinted_item_cache_ttl: float = Field(default=900.0, ge=0, le=86400, validation_alias="VINTED_ITEM_CACHE_TTL")
    vinted_reference_cache_ttl: float = Field(default=3600.0, ge=0, le=86400, validation_alias="VINTED_REFERENCE_CACHE_TTL")
    vinted_search_cache_max_entries: int = Field(default=512, ge=16, le=10000, validation_alias="VINTED_SEARCH_CACHE_MAX_ENTRIES")
    vinted_item_cache_max_entries: int = Field(default=2048, ge=16, le=20000, validation_alias="VINTED_ITEM_CACHE_MAX_ENTRIES")
    vinted_reference_cache_max_entries: int = Field(default=128, ge=16, le=1024, validation_alias="VINTED_REFERENCE_CACHE_MAX_ENTRIES")


    def proxy_lines(self) -> list[str]:
        from app.proxy_pool import load_proxy_file

        return load_proxy_file(self.proxy_pool_file) or [
            part.strip() for part in (self.vinted_proxy or "").split(",") if part.strip()
        ]


@lru_cache
def get_settings() -> Settings:
    return Settings()
