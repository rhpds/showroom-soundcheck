"""Unit tests for soundcheck.config.Settings."""

import os

import pytest
from pydantic import ValidationError

from soundcheck.config import Settings, _derive_async_db_url, parse_endpoint_rule

# All env vars the Settings model reads. Cleared before every test so the
# real host environment / repo-root .env file can't leak into results.
_ENV_VARS = (
    "CHECK_CONCURRENCY",
    "PRIORITY_CHECK_CONCURRENCY",
    "ORCHESTRATION_CONCURRENCY",
    "DB_POOL_SIZE",
    "DB_MAX_OVERFLOW",
    "DB_POOL_RECYCLE",
    "MAX_SSE_CONNECTIONS",
    "QA_HEALTHCHECK_TIMEOUT",
    "STALE_SESSION_IDLE_MINUTES",
    "STALE_SESSION_MAX_MINUTES",
    "VERIFY_SSL",
    "LOG_FORMAT",
    "CORS_ORIGINS",
    "API_KEY",
    "DEVELOPER_API_KEYS",
    "DEVELOPER_API_ENDPOINTS",
    "DEVELOPER_API_PATHS",
    "BACKEND_URL",
    "ENABLE_DOCS",
    "REDIS_URL",
    "DEMO_TEAM_EMAILS",
    "ENVIRONMENT",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_DB",
    "DATABASE_URL",
    "ASYNC_DATABASE_URL",
    "ASYNC_DB_URL",
)


# The external contract, spelled out so changing it means editing this list on
# purpose. Mirrored in test_dev_api_gateway.DEFAULT_RULES and docker-compose.yml.
DEFAULT_DEVELOPER_ENDPOINTS = [
    "GET:/api/health",
    "POST:/api/sessions",
    "GET:/api/sessions/{session_id}",
    "GET:/api/sessions/{session_id}/summary",
    "PUT:/api/groups/by-key/{external_key}",
    "POST:/api/groups/{group_id}/runs",
    "GET:/api/groups/{group_id}/summary",
    "GET:/api/groups/summaries",
]


def make_settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    """Build a Settings instance from a clean environment (no .env file)."""
    for key in _ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None)


class TestDefaults:
    def test_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch)
        assert s.check_concurrency == 20
        assert s.priority_check_concurrency == 5
        assert s.orchestration_concurrency == 10
        assert s.db_pool_size == 10
        assert s.db_max_overflow == 20
        assert s.db_pool_recycle == 3600
        assert s.max_sse_connections == 200
        assert s.qa_healthcheck_timeout == 90
        assert s.stale_session_idle_minutes == 10
        assert s.stale_session_max_minutes == 120
        assert s.verify_ssl is True
        assert s.log_format == "text"
        assert s.cors_origins == ["http://localhost:5173"]
        assert s.api_key == ""
        assert s.developer_api_keys == []
        assert s.developer_api_endpoints == DEFAULT_DEVELOPER_ENDPOINTS
        assert s.backend_url == "http://localhost:8000"
        assert s.enable_docs is True
        assert s.redis_url == "redis://localhost:6379"
        assert s.demo_team_emails == frozenset()
        assert s.environment == "development"


class TestPositiveIntFallback:
    def test_non_numeric_falls_back_to_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, CHECK_CONCURRENCY="banana")
        assert s.check_concurrency == 20

    def test_empty_string_falls_back_to_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, DB_POOL_SIZE="")
        assert s.db_pool_size == 10

    def test_negative_value_clamped_to_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, CHECK_CONCURRENCY="-5")
        assert s.check_concurrency == 1

    def test_zero_clamped_to_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, ORCHESTRATION_CONCURRENCY="0")
        assert s.orchestration_concurrency == 1

    def test_valid_value_passed_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, MAX_SSE_CONNECTIONS="7")
        assert s.max_sse_connections == 7

    def test_qa_healthcheck_timeout_valid_value_passed_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, QA_HEALTHCHECK_TIMEOUT="45")
        assert s.qa_healthcheck_timeout == 45

    def test_qa_healthcheck_timeout_falls_back_to_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, QA_HEALTHCHECK_TIMEOUT="banana")
        assert s.qa_healthcheck_timeout == 90


class TestStaleSessionLimits:
    def test_valid_values_passed_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, STALE_SESSION_IDLE_MINUTES="15", STALE_SESSION_MAX_MINUTES="120")
        assert (s.stale_session_idle_minutes, s.stale_session_max_minutes) == (15, 120)

    def test_non_numeric_falls_back_to_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, STALE_SESSION_IDLE_MINUTES="banana", STALE_SESSION_MAX_MINUTES="")
        assert (s.stale_session_idle_minutes, s.stale_session_max_minutes) == (10, 120)

    @pytest.mark.parametrize("idle", ["1", "5", "0", "-3"])
    def test_idle_below_the_job_timeout_is_raised(self, monkeypatch: pytest.MonkeyPatch, idle: str) -> None:
        """`check_target` jobs run for up to 300 s, so a worker slot can go that
        long between a start and a finish. An idle limit at or under that would
        sweep a run whose workers are all busy -- the bug this setting fixes."""
        s = make_settings(monkeypatch, STALE_SESSION_IDLE_MINUTES=idle)
        assert s.stale_session_idle_minutes == 6

    def test_idle_just_above_the_job_timeout_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, STALE_SESSION_IDLE_MINUTES="6")
        assert s.stale_session_idle_minutes == 6

    def test_ceiling_below_idle_is_raised_to_idle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, STALE_SESSION_IDLE_MINUTES="20", STALE_SESSION_MAX_MINUTES="8")
        assert (s.stale_session_idle_minutes, s.stale_session_max_minutes) == (20, 20)


class TestCorsOrigins:
    def test_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch)
        assert s.cors_origins == ["http://localhost:5173"]

    def test_comma_split_and_strip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, CORS_ORIGINS="https://a.com, https://b.com")
        assert s.cors_origins == ["https://a.com", "https://b.com"]

    def test_wildcard_raises_runtime_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with pytest.raises(RuntimeError, match="CORS_ORIGINS must not contain"):
            make_settings(monkeypatch, CORS_ORIGINS="*")

    def test_wildcard_among_others_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with pytest.raises(RuntimeError, match="CORS_ORIGINS must not contain"):
            make_settings(monkeypatch, CORS_ORIGINS="https://a.com,*")


class TestDeveloperApiAccess:
    def test_developer_api_keys_default_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch)
        assert s.developer_api_keys == []

    def test_developer_api_keys_comma_split_and_strip(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, DEVELOPER_API_KEYS=" key-one ,key-two")
        assert s.developer_api_keys == ["key-one", "key-two"]

    def test_developer_api_keys_blank_entries_filtered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, DEVELOPER_API_KEYS="key-one,,  ,key-two")
        assert s.developer_api_keys == ["key-one", "key-two"]

    def test_developer_api_endpoints_default_is_exactly_the_documented_set(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Asserted as a set, not a membership check: an endpoint added to the
        default must fail this test rather than slip in unnoticed. The default
        is the external contract."""
        s = make_settings(monkeypatch)
        assert set(s.developer_api_endpoints) == set(DEFAULT_DEVELOPER_ENDPOINTS)

    def test_developer_api_endpoints_default_excludes_destructive_and_broad_group_routes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A developer key must not be able to delete sessions/groups, rename or
        re-source a group, list every group, or enumerate every session. Exactly
        four group routes are open; every other /api/groups entry is a defect."""
        s = make_settings(monkeypatch)
        joined = ",".join(s.developer_api_endpoints)
        assert "DELETE:" not in joined
        assert "PATCH:" not in joined
        group_routes = {e for e in s.developer_api_endpoints if "/api/groups" in e}
        assert group_routes == {
            "PUT:/api/groups/by-key/{external_key}",
            "POST:/api/groups/{group_id}/runs",
            "GET:/api/groups/{group_id}/summary",
            "GET:/api/groups/summaries",
        }
        # The list-all and detail routes (which carry every run and target) stay shut.
        assert "GET:/api/groups" not in s.developer_api_endpoints
        assert "GET:/api/groups/{group_id}" not in s.developer_api_endpoints
        assert "POST:/api/groups" not in s.developer_api_endpoints
        assert "/api/workshops" not in joined
        assert "/api/config/clusters" not in joined
        # GET /api/sessions (list-all) must not be present; the parameterised
        # detail route is a different, longer entry.
        assert "GET:/api/sessions" not in s.developer_api_endpoints

    def test_developer_api_endpoints_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, DEVELOPER_API_ENDPOINTS="GET:/api/health")
        assert s.developer_api_endpoints == ["GET:/api/health"]

    def test_developer_api_endpoints_whitespace_and_blanks_tolerated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, DEVELOPER_API_ENDPOINTS=" GET:/api/health , ,POST:/api/sessions ")
        assert s.developer_api_endpoints == ["GET:/api/health", "POST:/api/sessions"]

    @pytest.mark.parametrize(
        "entry",
        [
            "/api/sessions",  # no method -- the old prefix format
            "GET /api/sessions",  # space instead of colon
            "GET:api/sessions",  # path missing leading slash
            "GET:/api/sessions/",  # trailing slash would only ever 307
            "GET:/api/../sessions",  # dot-segment
            "GET:/api//sessions",  # empty segment
            "G3T:/api/sessions",  # non-alphabetic method
            ":/api/sessions",  # empty method
        ],
    )
    def test_malformed_endpoint_entry_fails_at_startup(self, monkeypatch: pytest.MonkeyPatch, entry: str) -> None:
        """Fail the process rather than silently narrowing or widening what's
        reachable -- a typo here is a security-relevant config error."""
        with pytest.raises(ValidationError):
            make_settings(monkeypatch, DEVELOPER_API_ENDPOINTS=entry)

    def test_legacy_developer_api_paths_is_rejected(self) -> None:
        """The format changed from prefixes to exact METHOD:/path entries.
        Silently ignoring an operator's old override would widen the exposed
        surface back to the code default without anyone noticing."""
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-c", "import soundcheck.config"],
            env={**os.environ, "DEVELOPER_API_PATHS": "/api/sessions"},
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert "DEVELOPER_API_ENDPOINTS" in result.stderr

    def test_backend_url_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, BACKEND_URL="http://showroom-soundcheck-app:8000")
        assert s.backend_url == "http://showroom-soundcheck-app:8000"


class TestParseEndpointRule:
    def test_splits_method_and_path_segments(self) -> None:
        assert parse_endpoint_rule("GET:/api/sessions/{session_id}/summary") == (
            "GET",
            ("api", "sessions", "{session_id}", "summary"),
        )

    def test_method_is_uppercased_and_whitespace_stripped(self) -> None:
        assert parse_endpoint_rule("  get : /api/health ") == ("GET", ("api", "health"))

    def test_bare_root_path_is_rejected(self) -> None:
        """No backend endpoint lives at "/", and it is indistinguishable from
        a trailing-slash path, which can only ever 307."""
        with pytest.raises(ValueError, match="must not end with"):
            parse_endpoint_rule("GET:/")


class TestDemoTeamEmails:
    def test_default_empty_and_warns(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("WARNING"):
            s = make_settings(monkeypatch)
        assert s.demo_team_emails == frozenset()
        assert any("DEMO_TEAM_EMAILS" in r.message for r in caplog.records)

    def test_lowercased_deduped_and_blank_filtered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, DEMO_TEAM_EMAILS="Foo@Example.com, bar@example.com,, foo@example.com")
        assert s.demo_team_emails == frozenset({"foo@example.com", "bar@example.com"})

    def test_non_empty_does_not_warn(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("WARNING"):
            make_settings(monkeypatch, DEMO_TEAM_EMAILS="foo@example.com")
        assert not any("DEMO_TEAM_EMAILS" in r.message for r in caplog.records)


class TestLegacyBooleanParsing:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("true", True),
            ("TRUE", True),
            ("1", True),
            ("yes", True),
            ("false", False),
            ("0", False),
            ("no", False),
            ("on", False),  # deliberately not treated as truthy (unlike pydantic's native bool coercion)
            ("", False),
        ],
    )
    def test_verify_ssl(self, monkeypatch: pytest.MonkeyPatch, raw: str, expected: bool) -> None:
        s = make_settings(monkeypatch, VERIFY_SSL=raw)
        assert s.verify_ssl is expected

    def test_enable_docs_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, ENABLE_DOCS="false")
        assert s.enable_docs is False


class TestLogFormatAndEnvironment:
    def test_log_format_lowercased(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, LOG_FORMAT="JSON")
        assert s.log_format == "json"

    def test_environment_lowercased(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, ENVIRONMENT="PRODUCTION")
        assert s.environment == "production"


class TestDeriveAsyncDbUrl:
    def test_postgres_scheme(self) -> None:
        assert _derive_async_db_url("postgres://u:p@h:5432/d") == "postgresql+asyncpg://u:p@h:5432/d"

    def test_postgresql_scheme(self) -> None:
        assert _derive_async_db_url("postgresql://u:p@h:5432/d") == "postgresql+asyncpg://u:p@h:5432/d"

    def test_already_asyncpg_is_idempotent(self) -> None:
        url = "postgresql+asyncpg://u:p@h:5432/d"
        assert _derive_async_db_url(url) == url

    def test_unsupported_scheme_raises(self) -> None:
        with pytest.raises(ValueError, match="Unsupported DB scheme"):
            _derive_async_db_url("mysql://u:p@h:3306/d")

    def test_none_raises(self) -> None:
        with pytest.raises(ValueError, match="must be a valid PostgreSQL URL"):
            _derive_async_db_url(None)

    def test_missing_scheme_separator_raises(self) -> None:
        with pytest.raises(ValueError, match="must be a valid PostgreSQL URL"):
            _derive_async_db_url("not-a-url")


class TestGetAsyncDbUrl:
    def test_explicit_async_database_url_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, ASYNC_DATABASE_URL="postgresql+asyncpg://x:y@z:5432/w")
        assert s.get_async_db_url() == "postgresql+asyncpg://x:y@z:5432/w"

    def test_explicit_async_db_url_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, ASYNC_DB_URL="postgresql+asyncpg://x:y@z:5432/w")
        assert s.get_async_db_url() == "postgresql+asyncpg://x:y@z:5432/w"

    def test_database_url_is_derived(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, DATABASE_URL="postgresql://x:y@z:5432/w")
        assert s.get_async_db_url() == "postgresql+asyncpg://x:y@z:5432/w"

    def test_default_derived_from_postgres_parts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(
            monkeypatch,
            POSTGRES_USER="u",
            POSTGRES_PASSWORD="p",
            POSTGRES_HOST="h",
            POSTGRES_PORT="1234",
            POSTGRES_DB="d",
        )
        assert s.get_async_db_url() == "postgresql+asyncpg://u:p@h:1234/d"

    def test_default_password_used_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch)
        assert s.get_async_db_url() == "postgresql+asyncpg://soundcheck:soundcheck_dev@localhost:5432/soundcheck"


class TestWarnDefaultCredentials:
    def test_development_with_defaults_warns_not_raises(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        s = make_settings(monkeypatch, ENVIRONMENT="development")
        with caplog.at_level("WARNING"):
            s.warn_default_credentials()
        assert any("default database credentials" in r.message for r in caplog.records)

    def test_non_development_without_password_or_url_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, ENVIRONMENT="production")
        with pytest.raises(RuntimeError, match="POSTGRES_PASSWORD or DATABASE_URL"):
            s.warn_default_credentials()

    def test_non_development_with_password_is_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, ENVIRONMENT="production", POSTGRES_PASSWORD="secret")
        s.warn_default_credentials()  # should not raise

    def test_non_development_with_database_url_is_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, ENVIRONMENT="staging", DATABASE_URL="postgresql://x:y@z/d")
        s.warn_default_credentials()  # should not raise

    def test_empty_string_password_still_counts_as_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s = make_settings(monkeypatch, ENVIRONMENT="production", POSTGRES_PASSWORD="")
        with pytest.raises(RuntimeError, match="POSTGRES_PASSWORD or DATABASE_URL"):
            s.warn_default_credentials()
