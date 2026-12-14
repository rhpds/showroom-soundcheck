"""Application configuration loaded via pydantic-settings.

Defines a single ``Settings(BaseSettings)`` model that reads from environment
variables (and, optionally, a ``.env`` file) with typed, validated fields.

A singleton ``settings`` instance is created at import time, and every
previously-exported ALL-CAPS module-level constant / helper function is
re-exported here so existing call sites (``from .config import X`` /
``from ..config import X``) keep working unchanged.
"""

import logging
import os
from typing import Annotated, Any, ClassVar

from pydantic import BeforeValidator, Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

logger = logging.getLogger(__name__)

# SAQ job timeout for one `check_target` job. A job older than this has been
# cancelled (or its worker is gone), so the stale sweep can treat a target still
# `running` past it as dead. Used by tasks/orchestration.py when enqueueing, by
# the idle-limit floor below, and by session_service's dead-target rule: keep
# them on this one value or they drift apart.
CHECK_JOB_TIMEOUT_SECONDS = 300


# ---------------------------------------------------------------------------
# Shared parsing helpers for comma-separated env vars.
#
# pydantic-settings normally tries to JSON-decode env values for complex
# field types (list, frozenset, etc). Our env vars are plain comma-separated
# strings, not JSON, so we opt out of that decoding (``NoDecode``) and parse
# them ourselves via a ``BeforeValidator``.
# ---------------------------------------------------------------------------


def _split_comma(value: Any) -> Any:
    """Split a comma-separated env var string into a stripped list."""
    if isinstance(value, str):
        return [item.strip() for item in value.split(",")]
    return value


def _split_comma_lower(value: Any) -> Any:
    """Split a comma-separated env var string into a lowercased, blank-filtered list."""
    if isinstance(value, str):
        return [item.strip().lower() for item in value.split(",") if item.strip()]
    return value


def _split_comma_filtered(value: Any) -> Any:
    """Split a comma-separated env var string into a stripped, blank-filtered list."""
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


CommaSeparatedList = Annotated[list[str], NoDecode, BeforeValidator(_split_comma)]
CommaSeparatedListFiltered = Annotated[list[str], NoDecode, BeforeValidator(_split_comma_filtered)]
LowercasedEmailSet = Annotated[frozenset[str], NoDecode, BeforeValidator(_split_comma_lower)]

# A parsed developer-API allowlist entry: (HTTP method, path template segments).
EndpointRule = tuple[str, tuple[str, ...]]


def parse_endpoint_rule(entry: str) -> EndpointRule:
    """Parse a ``"METHOD:/path/template"`` allowlist entry.

    Returns ``(METHOD, segments)`` where ``segments`` splits the path on ``/``
    with the leading empty element dropped. A ``{name}`` segment is a path
    parameter matching exactly one non-empty segment at request time.

    Raises ValueError on anything malformed, so bad config fails at startup
    rather than silently narrowing (or widening) what's reachable.
    """
    method, sep, path = entry.partition(":")
    if not sep:
        raise ValueError(f"developer API endpoint must be 'METHOD:/path', got {entry!r}")

    method = method.strip().upper()
    path = path.strip()
    if not method.isalpha():
        raise ValueError(f"developer API endpoint has an invalid HTTP method: {entry!r}")
    if not path.startswith("/"):
        raise ValueError(f"developer API endpoint path must start with '/', got {entry!r}")
    if path.endswith("/"):
        # Starlette's router has redirect_slashes=True, so a trailing-slash
        # request 307s rather than matching. Allowing one here would forward a
        # request that can only redirect -- and the redirect Location would
        # carry the backend's in-cluster host. Match exactly instead.
        # This also rejects a bare "/", which no backend endpoint uses.
        raise ValueError(f"developer API endpoint path must not end with '/', got {entry!r}")

    segments = tuple(path.split("/")[1:])
    if any(seg in (".", "..") for seg in segments):
        raise ValueError(f"developer API endpoint path must not contain '.' or '..': {entry!r}")
    if any(seg == "" for seg in segments):
        raise ValueError(f"developer API endpoint path must not contain empty segments: {entry!r}")

    return method, segments


def _derive_async_db_url(db_url: str | None) -> str:
    """Convert a sync PostgreSQL DB URL to its asyncpg equivalent."""
    if not db_url or "://" not in db_url:
        raise ValueError("DATABASE_URL must be a valid PostgreSQL URL")
    scheme, tail = db_url.split("://", 1)
    if scheme == "postgresql+asyncpg":
        return db_url
    if scheme in ("postgres", "postgresql") or scheme.startswith("postgresql+"):
        return f"postgresql+asyncpg://{tail}"
    raise ValueError(f"Unsupported DB scheme: {scheme}")


class Settings(BaseSettings):
    """Typed application configuration, loaded from env vars and ``.env``."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # -- Concurrency / pool tuning -----------------------------------------
    check_concurrency: int = 20
    # Slots on the priority checks queue (see worker.py). Small on purpose: it
    # only carries re-runs that must not wait behind a window run.
    priority_check_concurrency: int = 5
    orchestration_concurrency: int = 10
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_recycle: int = 3600
    max_sse_connections: int = 200
    qa_healthcheck_timeout: int = 90
    # Stale-session sweep. A session is swept when nothing has started or
    # finished across *all* active sessions for `stale_session_idle_minutes`
    # (workers are dead or the job was lost), or when it is older than
    # `stale_session_max_minutes` whatever else is happening (the ceiling for a
    # lost job sitting next to a busy, unrelated run). A target that is still
    # `running` well past the job timeout is handled separately and sooner (see
    # session_service.fail_dead_targets), so the ceiling only has to cover jobs
    # that vanished while still queued. See session_service.is_session_stale.
    stale_session_idle_minutes: int = 10
    stale_session_max_minutes: int = 120

    # `check_target` is enqueued with CHECK_JOB_TIMEOUT_SECONDS. A worker slot
    # can go that long between a start and a finish, so an idle limit at or
    # below it would sweep a run whose workers are all busy.
    _CHECK_JOB_TIMEOUT_SECONDS: ClassVar[int] = CHECK_JOB_TIMEOUT_SECONDS

    _POSITIVE_INT_DEFAULTS: ClassVar[dict[str, int]] = {
        "check_concurrency": 20,
        "priority_check_concurrency": 5,
        "orchestration_concurrency": 10,
        "db_pool_size": 10,
        "db_max_overflow": 20,
        "db_pool_recycle": 3600,
        "max_sse_connections": 200,
        "qa_healthcheck_timeout": 90,
        "stale_session_idle_minutes": 10,
        "stale_session_max_minutes": 120,
    }

    @field_validator(
        "check_concurrency",
        "priority_check_concurrency",
        "orchestration_concurrency",
        "db_pool_size",
        "db_max_overflow",
        "db_pool_recycle",
        "max_sse_connections",
        "qa_healthcheck_timeout",
        "stale_session_idle_minutes",
        "stale_session_max_minutes",
        mode="before",
    )
    @classmethod
    def _coerce_positive_int(cls, v: Any, info: ValidationInfo) -> int:
        """Reproduce the old ``_positive_int_env`` semantics.

        Non-numeric input falls back to the field's default; a numeric value
        below 1 is clamped up to 1 (it does *not* fall back to the default —
        this matches the pre-existing ``max(value, 1)`` behavior).
        """
        default = cls._POSITIVE_INT_DEFAULTS[info.field_name]
        try:
            value = int(v)
        except (TypeError, ValueError):
            return default
        return max(value, 1)

    @model_validator(mode="after")
    def _enforce_stale_session_limits(self) -> "Settings":
        """Keep the two sweep limits consistent with each other and with the job timeout.

        Clamped rather than rejected, matching ``_coerce_positive_int``: a bad
        value must not stop the API starting, but it must not silently turn the
        sweep back into one that kills healthy runs either.
        """
        floor = self._CHECK_JOB_TIMEOUT_SECONDS // 60 + 1
        if self.stale_session_idle_minutes < floor:
            logger.warning(
                "STALE_SESSION_IDLE_MINUTES=%d is not above the %ds check job timeout; using %d",
                self.stale_session_idle_minutes,
                self._CHECK_JOB_TIMEOUT_SECONDS,
                floor,
            )
            self.stale_session_idle_minutes = floor
        if self.stale_session_max_minutes < self.stale_session_idle_minutes:
            logger.warning(
                "STALE_SESSION_MAX_MINUTES=%d is below STALE_SESSION_IDLE_MINUTES=%d; using %d",
                self.stale_session_max_minutes,
                self.stale_session_idle_minutes,
                self.stale_session_idle_minutes,
            )
            self.stale_session_max_minutes = self.stale_session_idle_minutes
        return self

    # -- HTTP / API ----------------------------------------------------------
    verify_ssl: bool = True
    log_format: str = "text"
    cors_origins: CommaSeparatedList = Field(default_factory=lambda: ["http://localhost:5173"])
    api_key: str = ""

    # -- Developer API access -----------------------------------------------
    # Consumed by the standalone `dev_api_gateway` process (its own Deployment,
    # fronting the dedicated developer Route), *not* by this backend's own
    # api_key_guard -- the two are deliberately decoupled so human UI traffic
    # (authenticated by the oauth-proxy) and external machine traffic
    # (authenticated by the gateway) never need to share a credential. See
    # dev_api_gateway.py.
    #
    # Comma-separated keys, one per external consumer -- supports no-downtime
    # rotation (add a new key, confirm it works, then remove the old one).
    developer_api_keys: CommaSeparatedListFiltered = Field(default_factory=list)
    # Exact endpoints the gateway forwards to this backend, as
    # "METHOD:/path/template" entries. Everything else gets a 404 from the
    # gateway without ever reaching here.
    #
    # Deliberately an exact allowlist rather than path prefixes: a prefix
    # grants every current *and future* route beneath it, so adding a backend
    # route would silently publish it to every external key with no review
    # step. Closed by default is the property worth having here -- exposing a
    # new endpoint should be a deliberate config change someone signs off.
    #
    # The default is what a CI health gate needs, plus the four group routes a
    # scheduler (Labagator QA3) needs to run a set of showrooms and read back one
    # verdict:
    #   GET  /api/health                         backend readiness preflight
    #   POST /api/sessions                       create a check session
    #   GET  /api/sessions/{id}                  full detail (failure reporting)
    #   GET  /api/sessions/{id}/summary          the polling endpoint
    #   PUT  /api/groups/by-key/{key}            create/reconcile a keyed group
    #   POST /api/groups/{id}/runs               start a run (all or some sources)
    #   GET  /api/groups/{id}/summary            per-source verdicts, for polling
    #   GET  /api/groups/summaries               the same, for several keyed groups
    #
    # Notably absent: every DELETE/PATCH, the rest of /api/groups (list, detail,
    # rename, pin, add/remove source, delete), GET /api/sessions (lists every
    # session in the system), /api/workshops and /api/config/clusters
    # (live multi-cluster Babylon state).
    developer_api_endpoints: CommaSeparatedListFiltered = Field(
        default_factory=lambda: [
            "GET:/api/health",
            "POST:/api/sessions",
            "GET:/api/sessions/{session_id}",
            "GET:/api/sessions/{session_id}/summary",
            "PUT:/api/groups/by-key/{external_key}",
            "POST:/api/groups/{group_id}/runs",
            "GET:/api/groups/{group_id}/summary",
            "GET:/api/groups/summaries",
        ]
    )
    # Where dev_api_gateway.py forwards allowed requests. Mirrors the env var
    # name already used by the frontend's own Node proxy for the same role.
    backend_url: str = "http://localhost:8000"
    enable_docs: bool = True

    @field_validator("verify_ssl", "enable_docs", mode="before")
    @classmethod
    def _parse_legacy_bool(cls, v: Any) -> Any:
        """Match the old ``.lower() in ("true", "1", "yes")`` truthiness check.

        Deliberately narrower than pydantic's native bool coercion (which
        also accepts e.g. "on"/"y"/"t"), to avoid a behavior change.
        """
        if isinstance(v, bool):
            return v
        return str(v).lower() in ("true", "1", "yes")

    @field_validator("log_format", mode="before")
    @classmethod
    def _lowercase_log_format(cls, v: Any) -> Any:
        return v.lower() if isinstance(v, str) else v

    @field_validator("cors_origins", mode="after")
    @classmethod
    def _reject_wildcard_cors(cls, v: list[str]) -> list[str]:
        if "*" in v:
            raise RuntimeError(
                "CORS_ORIGINS must not contain '*' (wildcard is unsafe with allow_credentials=True). "
                "Set explicit origin(s) instead, e.g. CORS_ORIGINS=https://my-frontend.example.com"
            )
        return v

    @field_validator("developer_api_endpoints", mode="after")
    @classmethod
    def _validate_developer_api_endpoints(cls, v: list[str]) -> list[str]:
        """Parse every entry at startup so malformed config fails the process.

        A typo here would otherwise surface as a silently unreachable (or
        unexpectedly reachable) endpoint at request time.
        """
        for entry in v:
            parse_endpoint_rule(entry)
        return v

    # -- Redis / queues --------------------------------------------------
    redis_url: str = "redis://localhost:6379"

    # -- Demo team filter -------------------------------------------------
    demo_team_emails: LowercasedEmailSet = Field(default_factory=frozenset)

    @field_validator("demo_team_emails", mode="after")
    @classmethod
    def _warn_if_demo_team_empty(cls, v: frozenset[str]) -> frozenset[str]:
        if not v:
            logger.warning(
                "DEMO_TEAM_EMAILS is not set — the workshop 'Provisioned by: Demo team' filter "
                "will not match any workshops."
            )
        return v

    # -- Environment ---------------------------------------------------------
    environment: str = "development"

    @field_validator("environment", mode="before")
    @classmethod
    def _lowercase_environment(cls, v: Any) -> Any:
        return v.lower() if isinstance(v, str) else v

    # -- Database ----------------------------------------------------------
    postgres_user: str = "soundcheck"
    postgres_password: str | None = None
    postgres_host: str = "localhost"
    postgres_port: str = "5432"
    postgres_db: str = "soundcheck"
    database_url: str | None = None
    async_database_url: str | None = None
    async_db_url: str | None = None

    def _default_db_url(self) -> str:
        password = self.postgres_password or "soundcheck_dev"
        return (
            f"postgresql://{self.postgres_user}:{password}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    def get_async_db_url(self) -> str:
        explicit = self.async_database_url or self.async_db_url
        if explicit:
            return explicit
        db_url = self.database_url or self._default_db_url()
        return _derive_async_db_url(db_url)

    def warn_default_credentials(self) -> None:
        """Log a warning if using default database credentials.

        In non-development environments, refuse to start -- this prevents
        production deployments from silently running with insecure defaults
        when secrets are misconfigured.
        """
        if not self.postgres_password and not self.database_url:
            if self.environment != "development":
                raise RuntimeError(
                    "POSTGRES_PASSWORD or DATABASE_URL must be set in non-development environments. "
                    "Set ENVIRONMENT=development to use default credentials for local work."
                )
            logger.warning(
                "Using default database credentials (soundcheck_dev). "
                "Set POSTGRES_PASSWORD or DATABASE_URL for production."
            )


if os.environ.get("DEVELOPER_API_PATHS"):
    # Replaced by DEVELOPER_API_ENDPOINTS, which is an exact METHOD:/path
    # allowlist rather than path prefixes. Reject rather than ignore: silently
    # dropping an operator's override would widen the exposed surface back to
    # the code default without anyone noticing.
    raise RuntimeError(
        "DEVELOPER_API_PATHS is no longer supported -- use DEVELOPER_API_ENDPOINTS instead. "
        "The format changed from path prefixes to exact 'METHOD:/path' entries, e.g. "
        "DEVELOPER_API_ENDPOINTS='GET:/api/health,POST:/api/sessions'. "
        "A prefix no longer grants every route beneath it."
    )

settings = Settings()

# ---------------------------------------------------------------------------
# Backwards-compatible module-level constants.
#
# Other modules (main.py, worker.py, database.py, routes/*, services/*,
# tasks/*, alembic/env.py) import these as plain module-level names. Keep
# re-exporting them here so those call sites don't need to change.
# ---------------------------------------------------------------------------
CHECK_CONCURRENCY = settings.check_concurrency
PRIORITY_CHECK_CONCURRENCY = settings.priority_check_concurrency
ORCHESTRATION_CONCURRENCY = settings.orchestration_concurrency
DB_POOL_SIZE = settings.db_pool_size
DB_MAX_OVERFLOW = settings.db_max_overflow
DB_POOL_RECYCLE = settings.db_pool_recycle
VERIFY_SSL = settings.verify_ssl
LOG_FORMAT = settings.log_format
CORS_ORIGINS = settings.cors_origins
API_KEY = settings.api_key
DEVELOPER_API_KEYS = settings.developer_api_keys
DEVELOPER_API_ENDPOINTS = settings.developer_api_endpoints
# Pre-parsed for the gateway's per-request matcher -- parsing strings on every
# request would be wasteful and would move config errors to request time.
DEVELOPER_API_RULES: list[EndpointRule] = [parse_endpoint_rule(e) for e in settings.developer_api_endpoints]
BACKEND_URL = settings.backend_url
REDIS_URL = settings.redis_url
ENABLE_DOCS = settings.enable_docs
MAX_SSE_CONNECTIONS = settings.max_sse_connections
QA_HEALTHCHECK_TIMEOUT = settings.qa_healthcheck_timeout
STALE_SESSION_IDLE_MINUTES = settings.stale_session_idle_minutes
STALE_SESSION_MAX_MINUTES = settings.stale_session_max_minutes
DEMO_TEAM_EMAILS = settings.demo_team_emails
ENVIRONMENT = settings.environment


def get_async_db_url() -> str:
    return settings.get_async_db_url()


def warn_default_credentials() -> None:
    settings.warn_default_credentials()
