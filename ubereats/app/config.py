from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, AnyHttpUrl, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    api_key: str = Field(default="", repr=False, validation_alias="API_KEY")
    # Dedicated key for the MCP connector (Claude.ai custom connector). The HTTP API accepts it too.
    connector_key: str = Field(default="", repr=False, validation_alias="UBEREATS_CONNECTOR_KEY")
    # Key handed to assistants through the skill files (HTTP API only, never the MCP endpoint): revocable on its own.
    skill_key: str = Field(default="", repr=False, validation_alias="UBEREATS_SKILL_KEY")
    # Calls per minute and per key (0 disables). One runaway client must not burn the proxy pool.
    rate_limit: int = Field(default=120, ge=0, validation_alias="UBEREATS_RATE_LIMIT")
    public_url: AnyHttpUrl | None = Field(default=None, validation_alias="UBEREATS_PUBLIC_URL")
    # Loopback only: the service sits behind the local reverse proxy / tunnel.
    host: str = Field(default="127.0.0.1", validation_alias=AliasChoices("UBEREATS_HOST", "HOST"))
    port: int = Field(default=8097, validation_alias=AliasChoices("UBEREATS_PORT", "PORT"))
    # Market: site prefix sent as localeCode (fr, be, ch...). Prices come in the market currency.
    locale: str = Field(default="fr", validation_alias="UBEREATS_LOCALE")
    # Country name as Uber writes it at the end of an address line: other countries' homonyms are discarded.
    country_name: str = Field(default="France", validation_alias="UBEREATS_COUNTRY")
    # Browser fingerprints (curl_cffi names) rotated over sessions; one refused three times in 2 min is avoided for 10 min.
    # Measured 2026-12-03 (>= 5 passes out of 6 on search + store): the plain "chrome" alias and recent chrome versions got a
    # reCAPTCHA on every call, from fresh IPs and the server IP alike.
    impersonate: str = Field(default="firefox133,safari17_0,safari184_ios,chrome104,chrome100,chrome99_android",
                             validation_alias="UBEREATS_IMPERSONATE")
    accept_language: str = Field(default="fr-FR,fr;q=0.9", validation_alias="UBEREATS_ACCEPT_LANGUAGE")

    # --- network -----------------------------------------------------------------------------
    # One or several proxy lines (comma-separated); PROXY_POOL_FILE takes precedence when present.
    proxy: str | None = Field(default=None, repr=False, validation_alias="UBEREATS_PROXY")
    proxy_pool_file: str | None = Field(default=None, validation_alias=AliasChoices("UBEREATS_PROXY_FILE", "PROXY_POOL_FILE"))
    # true: every request goes through the pool and the server IP is never used, even if the pool fails.
    # false: direct first; after a block (403/429/reCAPTCHA) the pool takes over for proxy_cooldown seconds.
    proxy_always: bool = Field(default=False, validation_alias="UBEREATS_PROXY_ALWAYS")
    proxy_cooldown: float = Field(default=900.0, ge=0, validation_alias="UBEREATS_PROXY_COOLDOWN")
    # Per-IP pacing: Uber's bot defence counts calls per IP, so the load is spread over every line.
    proxy_line_gap: float = Field(default=4.0, ge=0, validation_alias="UBEREATS_PROXY_LINE_GAP")
    proxy_max_wait: float = Field(default=2.0, ge=0, validation_alias="UBEREATS_PROXY_MAX_WAIT")
    # Rest of a refused line: this long the first time, x3 on repeat, capped at 15 min.
    proxy_rest: float = Field(default=120.0, ge=0, validation_alias="UBEREATS_PROXY_REST")
    # Sticky session lifetime minus a margin: past it the provider swaps the IP and the connection is dropped.
    proxy_sticky_ttl: float = Field(default=1740.0, ge=0, validation_alias="UBEREATS_PROXY_STICKY_TTL")
    # Proxy host name resolved once and cached: the local resolver sometimes takes >5 s or fails.
    proxy_dns_ttl: float = Field(default=900.0, ge=0, validation_alias="UBEREATS_PROXY_DNS_TTL")
    # Open the proxy connection (TLS) at startup so the first real call does not pay for it (~1 KB).
    warm_on_start: bool = Field(default=True, validation_alias="UBEREATS_WARM_ON_START")
    # A call still pending after this many seconds also starts on another IP, the first answer wins (0 disables).
    hedge_after: float = Field(default=3.5, ge=0, le=30, validation_alias="UBEREATS_HEDGE_AFTER")
    connect_timeout: float = Field(default=4.0, gt=0, le=30, validation_alias="UBEREATS_CONNECT_TIMEOUT")
    timeout: float = Field(default=9.0, gt=0, le=60, validation_alias="UBEREATS_TIMEOUT")
    # Bound of one API call, retries included (Cloudflare cuts a request at 100 s).
    deadline: float = Field(default=35.0, gt=0, le=90, validation_alias="UBEREATS_DEADLINE")
    max_attempts: int = Field(default=3, ge=1, le=6, validation_alias="UBEREATS_MAX_ATTEMPTS")
    max_concurrency: int = Field(default=8, ge=1, le=32, validation_alias="UBEREATS_MAX_CONCURRENCY")
    max_pending: int = Field(default=64, ge=1, le=512, validation_alias="UBEREATS_MAX_PENDING")

    # --- caches (seconds; 0 disables one) ------------------------------------------------------
    cache_enabled: bool = Field(default=True, validation_alias="UBEREATS_CACHE")
    address_ttl: float = Field(default=7 * 86400.0, ge=0, validation_alias="UBEREATS_ADDRESS_TTL")
    # ETAs and open/closed states move by the minute.
    search_ttl: float = Field(default=180.0, ge=0, validation_alias="UBEREATS_SEARCH_TTL")
    suggest_ttl: float = Field(default=3600.0, ge=0, validation_alias="UBEREATS_SUGGEST_TTL")
    categories_ttl: float = Field(default=6 * 3600.0, ge=0, validation_alias="UBEREATS_CATEGORIES_TTL")
    # A menu changes a few times a day; the store answer is the heavy one (60-90 KB on the wire).
    store_ttl: float = Field(default=1800.0, ge=0, validation_alias="UBEREATS_STORE_TTL")
    catalog_ttl: float = Field(default=1800.0, ge=0, validation_alias="UBEREATS_CATALOG_TTL")
    item_ttl: float = Field(default=3600.0, ge=0, validation_alias="UBEREATS_ITEM_TTL")
    cache_max_entries: int = Field(default=512, ge=16, le=10000, validation_alias="UBEREATS_CACHE_MAX_ENTRIES")
    store_cache_max_entries: int = Field(default=64, ge=4, le=1000, validation_alias="UBEREATS_STORE_CACHE_MAX_ENTRIES")

    def proxy_lines(self) -> list[str]:
        from app.proxy_pool import load_proxy_file, parse_proxy_line

        pool = load_proxy_file(self.proxy_pool_file)
        if pool:
            return pool
        lines = [parse_proxy_line(part) for part in (self.proxy or "").split(",")]
        return list(dict.fromkeys(line for line in lines if line))


@lru_cache
def get_settings() -> Settings:
    return Settings()
