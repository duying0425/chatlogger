"""Configuration, read from environment variables.

Every knob has a default that works for a local checkout; deployments set
paths and the public URL. Names are listed in ``ENV`` so the CLI can print
them and the docs stay in step with the code.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class SettingsError(ValueError):
    """A configuration value is missing or invalid."""


def _int(env: Mapping[str, str], name: str, default: int, *, minimum: int = 0) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise SettingsError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise SettingsError(f"{name} must be >= {minimum}, got {value}")
    return value


def _float(env: Mapping[str, str], name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise SettingsError(f"{name} must be a number, got {raw!r}") from exc
    if value < minimum:
        raise SettingsError(f"{name} must be >= {minimum}, got {value}")
    return value


def _list(env: Mapping[str, str], name: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in env.get(name, "").split(",") if part.strip())


def _path(env: Mapping[str, str], *names: str, default: Path) -> Path:
    for name in names:
        raw = env.get(name, "").strip()
        if raw:
            return Path(raw).expanduser()
    return default


@dataclass(frozen=True)
class Settings:
    """All runtime settings. Build with ``Settings.from_env()``."""

    # --- archive (read-only) ---
    cache_dir: Path
    """chatlogger's Markdown cache root (``cache/{群名}_{chat_id}/``)."""
    source_db: Path
    """chatlogger's SQLite database; only the ``users`` and ``chats`` tables are read, never tokens."""
    archive_utc_offset_hours: float = 8.0
    """Time zone the archive writes its timestamps in (chatlogger uses Beijing time)."""

    # --- our own files (writable) ---
    index_db: Path = Path()
    """Derived index; safe to delete, ``index --rebuild`` recreates it."""
    state_db: Path = Path()
    """Whitelist, personal tokens and audit log; not derived, back it up."""

    # --- indexing ---
    index_interval: float = 60.0
    """Seconds between background index updates in the server; 0 disables them."""
    directory_ttl: float = 30.0
    """Seconds to cache what is read from chatlogger's database."""

    # --- result limits ---
    search_default_limit: int = 20
    search_max_limit: int = 100
    read_default_limit: int = 50
    read_max_limit: int = 200
    max_chars: int = 20_000
    """Upper bound on message text returned by one call; longer results are paged."""
    snippet_chars: int = 300
    message_max_chars: int = 4_000
    """A single message longer than this is cut in tool results (read it via its resource)."""
    digest_max_days: int = 7
    short_query_days: int = 0
    """Days of history searched when every term is too short for the full-text index and no chat or
    time range is given; 0 searches everything (measured: about 50 ms over 50,000 messages)."""
    rate_per_minute: int = 60
    """Tool and resource calls allowed per caller per minute; 0 disables the limit."""
    audit_retention_days: int = 90

    # --- HTTP transport ---
    http_host: str = "127.0.0.1"
    http_port: int = 5001
    public_url: str | None = None
    """Full URL clients use for the MCP endpoint, e.g. ``https://chatlogger.example.com/mcp``."""
    allowed_hosts: tuple[str, ...] = ()
    """Extra ``Host`` header values accepted besides localhost (DNS-rebinding protection)."""

    # --- stdio transport ---
    local_subject: str | None = None
    """open_id the stdio server acts as; unset: the local operator (every whitelisted thread)."""

    # --- OAuth resource server (stage 3) ---
    oauth_issuer: str | None = None
    """Authorization server that signs OAuth access tokens (the pm-assist Hub), e.g.
    ``https://pm.tmhcorps.cn/hub``. Setting it enables JWT verification and publishes
    RFC 9728 protected-resource metadata; requires ``public_url``."""
    oauth_jwks_url: str | None = None
    """Where the issuer publishes its public keys; defaults to ``{oauth_issuer}/oauth/jwks``."""
    oauth_audience: str | None = None
    """Expected ``aud`` of access tokens (RFC 8707); defaults to ``public_url``."""

    # --- pm-assist personal keys (``pk_``, checked by the business service) ---
    key_check_url: str | None = None
    """The business service's key-check endpoint, e.g. ``http://business:8000/api/keys/check``;
    unset means ``pk_`` keys are not accepted."""
    key_check_secret: str | None = None
    """The service secret registered in the business service's ``KEY_CHECK_CLIENTS``."""

    # --- pm-assist projects (thread ↔ project registry, synced every interval) ---
    projects_url: str | None = None
    """The business service's project-sync endpoint, e.g. ``http://business:8000/api/chatlog/sync``;
    unset means projects are not linked (no sync, no ``project`` filter). Uses ``key_check_secret``."""
    projects_interval: float = 60.0
    """Seconds between project syncs (minimum 10; the first sync runs at startup)."""

    @property
    def archive_tz(self) -> timezone:
        return timezone(timedelta(hours=self.archive_utc_offset_hours))

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Read settings from ``env`` (default ``os.environ``)."""
        env = os.environ if env is None else env
        cache_dir = _path(env, "CHATLOG_CACHE_DIR", "LOCAL_CACHE_DIR", default=REPO_ROOT / "cache")
        source_db = _path(env, "CHATLOG_SOURCE_DB", "DB_PATH", default=REPO_ROOT / "chatlogger.db")
        index_db = _path(env, "CHATLOG_INDEX_DB", default=REPO_ROOT / "data" / "chatlog_index.db")
        state_db = _path(env, "CHATLOG_STATE_DB", default=index_db.with_name("chatlog_state.db"))
        public_url = env.get("CHATLOG_PUBLIC_URL", "").strip() or None
        oauth_issuer = env.get("CHATLOG_OAUTH_ISSUER", "").strip() or None
        if oauth_issuer and not public_url:
            raise SettingsError(
                "CHATLOG_OAUTH_ISSUER requires CHATLOG_PUBLIC_URL"
                " (the resource URL access tokens are issued for and served under)"
            )
        oauth_jwks_url = env.get("CHATLOG_OAUTH_JWKS_URL", "").strip() or None
        if oauth_jwks_url is None and oauth_issuer:
            oauth_jwks_url = oauth_issuer.rstrip("/") + "/oauth/jwks"
        key_check_url = env.get("CHATLOG_KEY_CHECK_URL", "").strip() or None
        key_check_secret = env.get("CHATLOG_KEY_CHECK_SECRET", "").strip() or None
        if bool(key_check_url) != bool(key_check_secret):
            raise SettingsError(
                "CHATLOG_KEY_CHECK_URL and CHATLOG_KEY_CHECK_SECRET must be set together"
                " (both or neither) to accept pm-assist personal keys"
            )
        projects_url = env.get("CHATLOG_PROJECTS_URL", "").strip() or None
        if projects_url and not key_check_secret:
            raise SettingsError(
                "CHATLOG_PROJECTS_URL requires CHATLOG_KEY_CHECK_SECRET"
                " (the same service secret the business service checks)"
            )
        settings = cls(
            cache_dir=cache_dir,
            source_db=source_db,
            archive_utc_offset_hours=_float(env, "CHATLOG_ARCHIVE_UTC_OFFSET", 8.0, minimum=-14),
            index_db=index_db,
            state_db=state_db,
            index_interval=_float(env, "CHATLOG_INDEX_INTERVAL", 60.0),
            directory_ttl=_float(env, "CHATLOG_DIRECTORY_TTL", 30.0),
            search_default_limit=_int(env, "CHATLOG_SEARCH_DEFAULT_LIMIT", 20, minimum=1),
            search_max_limit=_int(env, "CHATLOG_SEARCH_MAX_LIMIT", 100, minimum=1),
            read_default_limit=_int(env, "CHATLOG_READ_DEFAULT_LIMIT", 50, minimum=1),
            read_max_limit=_int(env, "CHATLOG_READ_MAX_LIMIT", 200, minimum=1),
            max_chars=_int(env, "CHATLOG_MAX_CHARS", 20_000, minimum=1_000),
            snippet_chars=_int(env, "CHATLOG_SNIPPET_CHARS", 300, minimum=40),
            message_max_chars=_int(env, "CHATLOG_MESSAGE_MAX_CHARS", 4_000, minimum=200),
            digest_max_days=_int(env, "CHATLOG_DIGEST_MAX_DAYS", 7, minimum=1),
            short_query_days=_int(env, "CHATLOG_SHORT_QUERY_DAYS", 0, minimum=0),
            rate_per_minute=_int(env, "CHATLOG_RATE_PER_MINUTE", 60),
            audit_retention_days=_int(env, "CHATLOG_AUDIT_RETENTION_DAYS", 90, minimum=1),
            http_host=env.get("CHATLOG_HOST", "").strip() or "127.0.0.1",
            http_port=_int(env, "CHATLOG_PORT", 5001, minimum=1),
            public_url=public_url,
            allowed_hosts=_list(env, "CHATLOG_ALLOWED_HOSTS"),
            local_subject=env.get("CHATLOG_LOCAL_OPEN_ID", "").strip() or None,
            oauth_issuer=oauth_issuer,
            oauth_jwks_url=oauth_jwks_url,
            oauth_audience=env.get("CHATLOG_OAUTH_AUDIENCE", "").strip() or public_url,
            key_check_url=key_check_url,
            key_check_secret=key_check_secret,
            projects_url=projects_url,
            projects_interval=_float(env, "CHATLOG_PROJECTS_INTERVAL", 60.0, minimum=10),
        )
        if settings.search_default_limit > settings.search_max_limit:
            raise SettingsError("CHATLOG_SEARCH_DEFAULT_LIMIT exceeds CHATLOG_SEARCH_MAX_LIMIT")
        if settings.read_default_limit > settings.read_max_limit:
            raise SettingsError("CHATLOG_READ_DEFAULT_LIMIT exceeds CHATLOG_READ_MAX_LIMIT")
        return settings


ENV = (
    "CHATLOG_CACHE_DIR (or LOCAL_CACHE_DIR)",
    "CHATLOG_SOURCE_DB (or DB_PATH)",
    "CHATLOG_INDEX_DB",
    "CHATLOG_STATE_DB",
    "CHATLOG_ARCHIVE_UTC_OFFSET",
    "CHATLOG_INDEX_INTERVAL",
    "CHATLOG_DIRECTORY_TTL",
    "CHATLOG_SEARCH_DEFAULT_LIMIT",
    "CHATLOG_SEARCH_MAX_LIMIT",
    "CHATLOG_READ_DEFAULT_LIMIT",
    "CHATLOG_READ_MAX_LIMIT",
    "CHATLOG_MAX_CHARS",
    "CHATLOG_SNIPPET_CHARS",
    "CHATLOG_MESSAGE_MAX_CHARS",
    "CHATLOG_DIGEST_MAX_DAYS",
    "CHATLOG_SHORT_QUERY_DAYS",
    "CHATLOG_RATE_PER_MINUTE",
    "CHATLOG_AUDIT_RETENTION_DAYS",
    "CHATLOG_HOST",
    "CHATLOG_PORT",
    "CHATLOG_PUBLIC_URL",
    "CHATLOG_ALLOWED_HOSTS",
    "CHATLOG_LOCAL_OPEN_ID",
    "CHATLOG_OAUTH_ISSUER",
    "CHATLOG_OAUTH_JWKS_URL",
    "CHATLOG_OAUTH_AUDIENCE",
    "CHATLOG_KEY_CHECK_URL",
    "CHATLOG_KEY_CHECK_SECRET",
    "CHATLOG_PROJECTS_URL",
    "CHATLOG_PROJECTS_INTERVAL",
)
"""Environment variables understood by ``Settings.from_env``."""

__all__ = ["ENV", "REPO_ROOT", "Settings", "SettingsError"]
