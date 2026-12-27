from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
PROJECT_ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(WORKSPACE_ROOT / ".env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    api_key: str = Field(default="", repr=False, validation_alias=AliasChoices("API_KEY"))
    connector_key: str = Field(default="", repr=False, validation_alias=AliasChoices("LBC_CONNECTOR_KEY"))
    # 0 = disabled by default so parallel agents are never blocked.
    rate_limit: int = Field(default=0, ge=0, validation_alias=AliasChoices("LBC_RATE_LIMIT"))
    # Bind loopback only: these services sit behind the local reverse proxy,
    # nothing should reach them from off-box. Override with LBC_HOST.
    host: str = Field(default="127.0.0.1", validation_alias=AliasChoices("LBC_HOST", "HOST"))
    port: int = Field(default=8092, validation_alias=AliasChoices("LBC_PORT", "PORT"))

    lbc_proxy: str | None = Field(default=None, validation_alias=AliasChoices("LBC_PROXY"))
    lbc_proxies: str | None = Field(default=None, validation_alias=AliasChoices("LBC_PROXIES"))
    decodo_proxy: str | None = Field(default=None, validation_alias=AliasChoices("DECODO_PROXY"))
    dataimpulse_proxy: str | None = Field(default=None, validation_alias=AliasChoices("DATAIMPULSE_PROXY"))
    evomi_proxy: str | None = Field(default=None, validation_alias=AliasChoices("EVOMI_PROXY"))
    vinted_proxy: str | None = Field(default=None, validation_alias=AliasChoices("VINTED_PROXY"))

    # Short on purpose: a tarpitted residential exit IP trickles at a few KB/s, so it is
    # cheaper to abandon it and reconnect (new exit IP) than to wait it out.
    lbc_timeout: float = Field(default=8.0, validation_alias=AliasChoices("LBC_TIMEOUT"))
    lbc_min_interval: float = Field(default=1.5, validation_alias=AliasChoices("LBC_MIN_INTERVAL"))
    lbc_max_retries: int = Field(default=3, validation_alias=AliasChoices("LBC_MAX_RETRIES"))
    # The mobile JSON API expects a mobile-app client: desktop TLS fingerprints get 403'd.
    lbc_impersonates: str = Field(default="safari_ios,chrome_android,firefox", validation_alias=AliasChoices("LBC_IMPERSONATES"))
    lbc_max_pages_per_search: int = Field(default=3, validation_alias=AliasChoices("LBC_MAX_PAGES_PER_SEARCH"))
    # A response slower than this retires the session: its exit IP is throttled.
    lbc_slow_session_seconds: float = Field(default=4.0, validation_alias=AliasChoices("LBC_SLOW_SESSION_SECONDS"))
    lbc_session_ttl: float = Field(default=600.0, validation_alias=AliasChoices("LBC_SESSION_TTL"))
    # Direct first; after a 403 the proxy pool takes over for this many seconds, then we retry direct.
    lbc_proxy_cooldown: float = Field(default=600.0, validation_alias=AliasChoices("LBC_PROXY_COOLDOWN"))
    # true : toujours passer par le proxy (nouvelle IP de sortie a chaque requete), jamais en direct.
    lbc_proxy_always: bool = Field(default=False, validation_alias=AliasChoices("LBC_PROXY_ALWAYS"))
    lbc_cache_ttl: float = Field(default=120.0, validation_alias=AliasChoices("LBC_CACHE_TTL"))
    # An ad is cached per id this long; a 404 ad is remembered as gone and never requested again.
    lbc_ad_cache_ttl: float = Field(default=900.0, validation_alias=AliasChoices("LBC_AD_CACHE_TTL"))
    # A proxy line that got a 403/429 rests this long before being used again.
    lbc_proxy_rest: float = Field(default=60.0, validation_alias=AliasChoices("LBC_PROXY_REST"))
    # File of sticky proxy lines (one per line); takes precedence over every *_PROXY variable when present.
    proxy_pool_file: str | None = Field(default=None, validation_alias=AliasChoices("LBC_PROXY_FILE", "PROXY_POOL_FILE"))
    # Per-IP pacing: one line is never reused within this many seconds (the pool waits rather than burst one IP).
    lbc_proxy_line_gap: float = Field(default=10.0, validation_alias=AliasChoices("LBC_PROXY_LINE_GAP"))
    # A caller never waits longer than this for the pacing; beyond it the pool relaxes the gap (and counts it).
    lbc_proxy_max_wait: float = Field(default=5.0, validation_alias=AliasChoices("LBC_PROXY_MAX_WAIT"))
    # Sticky session lifetime minus a margin: past it the provider swaps the IP, so the line's session is dropped.
    lbc_proxy_sticky_ttl: float = Field(default=1740.0, validation_alias=AliasChoices("LBC_PROXY_STICKY_TTL"))
    lbc_cache_max_entries: int = Field(default=512, validation_alias=AliasChoices("LBC_CACHE_MAX_ENTRIES"))
    lbc_ad_cache_max_entries: int = Field(default=2048, validation_alias=AliasChoices("LBC_AD_CACHE_MAX_ENTRIES"))
    # Cache resolved IPv4 addresses for proxy hostnames to avoid slow DNS lookups on the hot path.
    lbc_proxy_dns_ttl: float = Field(default=900.0, validation_alias=AliasChoices("LBC_PROXY_DNS_TTL"))
    # Race slow web/proxy exits against a second line after this many seconds (0 disables).
    lbc_hedge_after: float = Field(default=3.5, validation_alias=AliasChoices("LBC_HEDGE_AFTER"))
    # Optionally pre-warm a web session and Next.js buildId on startup in a background thread.
    lbc_warm_on_start: bool = Field(default=False, validation_alias=AliasChoices("LBC_WARM_ON_START"))

    @field_validator(
        "lbc_proxy",
        "lbc_proxies",
        "decodo_proxy",
        "dataimpulse_proxy",
        "evomi_proxy",
        "vinted_proxy",
        mode="before",
    )
    @classmethod
    def blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = str(value).strip()
        return clean or None

    def proxy_urls(self) -> list[str]:
        from app.proxy_pool import load_proxy_file

        pool = load_proxy_file(self.proxy_pool_file)
        if pool:
            return pool
        values: list[str] = []
        if self.lbc_proxies:
            for part in self.lbc_proxies.replace("\n", ",").replace(";", ",").split(","):
                clean = part.strip()
                if clean:
                    values.append(clean)
        for value in [
            self.lbc_proxy,
            self.decodo_proxy,
            self.dataimpulse_proxy,
            self.evomi_proxy,
            self.vinted_proxy,
        ]:
            if value and value not in values:
                values.append(value)
        return values

    def impersonates(self) -> list[str]:
        values = [part.strip() for part in self.lbc_impersonates.split(",") if part.strip()]
        return values or ["chrome"]


@lru_cache
def get_settings() -> Settings:
    return Settings()
