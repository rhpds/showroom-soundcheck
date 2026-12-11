"""Unit tests for the stale-session sweep (session_service.is_session_stale / cleanup_stale_sessions).

The sweep used to fail any `queued`/`running` session older than 10 minutes,
measured from `created_at`. All sessions of a group run are created together, so
a healthy window run that simply took longer than 10 minutes had every
unfinished session failed as `timed_out` -- on the 5-minute cron, and again on
every API start. Reproduced locally: 16 sessions created at 05:09:54 were all
swept at 05:20:01 while the check worker was still working through the queue;
restarting the API after the run passed 10 minutes did the same, and restarting
it before then did nothing.

The rule is now "idle across all active sessions, or older than a ceiling", and
the same rule runs on the cron and at startup. These tests pin each side of it.

Follows test_session_verdict.py (the rule is a pure function, so most tests need
no fixtures) and test_session_start_lifecycle.py (fake sessions for the SQL wiring).
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from soundcheck.models import CheckSession, SessionTarget
from soundcheck.services import session_service
from soundcheck.services.session_service import is_session_stale

NOW = datetime(2026, 12, 11, 5, 30, 0, tzinfo=UTC)
IDLE = timedelta(minutes=10)
MAX_AGE = timedelta(minutes=60)


def ago(**kw: float) -> datetime:
    return NOW - timedelta(**kw)


def stale(*, created: datetime, activity: datetime | None) -> bool:
    return is_session_stale(created_at=created, latest_activity=activity, now=NOW, idle=IDLE, max_age=MAX_AGE)


def compiled_sql(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


class TestLongRunSurvives:
    def test_run_past_ten_minutes_survives_while_workers_make_progress(self) -> None:
        """The regression. 25 minutes old, a check finished 30 seconds ago:
        the run is slow, not dead. The old rule failed it at 10 minutes."""
        assert not stale(created=ago(minutes=25), activity=ago(seconds=30))

    def test_session_still_queued_behind_siblings_survives(self) -> None:
        """A session with no targets started yet is older than any age limit
        because its group created it with the rest. Progress on *other*
        sessions is what shows the workers are alive."""
        assert not stale(created=ago(minutes=40), activity=ago(minutes=1))

    def test_brand_new_session_is_never_idle(self) -> None:
        """No activity at all yet (workers have not picked anything up) is not
        evidence of death for a session created a moment ago."""
        assert not stale(created=ago(seconds=20), activity=None)


class TestDeadRunIsSwept:
    def test_idle_past_the_limit_is_swept(self) -> None:
        """Workers were killed: nothing has started or finished for 11 minutes."""
        assert stale(created=ago(minutes=15), activity=ago(minutes=11))

    def test_no_activity_ever_and_older_than_idle_is_swept(self) -> None:
        """The `run_session_checks` job was lost before any target started."""
        assert stale(created=ago(minutes=11), activity=None)

    def test_old_activity_does_not_protect_a_session_created_since(self) -> None:
        """Activity from before this session existed says nothing about it,
        but nor should it sweep it: age from `created_at` is the floor."""
        assert not stale(created=ago(minutes=2), activity=ago(minutes=30))

    def test_idle_boundary_is_exclusive(self) -> None:
        """Exactly the idle limit is not yet idle, matching the old `<` cutoff."""
        assert not stale(created=ago(minutes=30), activity=ago(minutes=10))
        assert stale(created=ago(minutes=30), activity=ago(minutes=10, seconds=1))


class TestCeiling:
    def test_lost_job_is_swept_even_while_other_work_keeps_workers_busy(self) -> None:
        """The case the idle rule cannot see: one session's job was lost, but an
        unrelated run keeps `latest_activity` fresh. The ceiling bounds it."""
        assert stale(created=ago(minutes=61), activity=ago(seconds=5))

    def test_ceiling_boundary_is_exclusive(self) -> None:
        assert not stale(created=ago(minutes=60), activity=ago(seconds=5))


@pytest.mark.parametrize("activity", [None, ago(seconds=1), ago(minutes=9), ago(minutes=11)])
def test_startup_and_cron_share_the_rule(activity: datetime | None) -> None:
    """Both call `cleanup_stale_sessions`, which calls `is_session_stale` and
    nothing else decides. This is the guard against a second, stricter rule
    growing back on the startup path (it did: 0.4 killed a healthy run at API
    restart because both paths shared the 10-minute age cutoff)."""
    assert stale(created=ago(minutes=20), activity=activity) == is_session_stale(
        created_at=ago(minutes=20), latest_activity=activity, now=NOW, idle=IDLE, max_age=MAX_AGE
    )


# ---------------------------------------------------------------------------
# cleanup_stale_sessions wiring
# ---------------------------------------------------------------------------


class _Result:
    """Stands in for every result shape the sweep reads."""

    def __init__(self, rows: list | None = None, scalar=None) -> None:
        self._rows = rows or []
        self._scalar = scalar

    def all(self) -> list:
        return self._rows

    def scalar(self):
        return self._scalar

    def scalars(self) -> "_Result":
        return self


class _SweepSession:
    """Returns one scripted result per `execute`, in call order."""

    def __init__(self, results: list[_Result]) -> None:
        self._results = list(results)
        self.executed: list = []
        self.added: list = []
        self.commits = 0

    async def execute(self, statement):
        self.executed.append(statement)
        return self._results.pop(0)

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Factory:
    def __init__(self, session: _SweepSession) -> None:
        self.session = session

    def __call__(self):
        return self.session


@pytest.fixture
def finalized(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []

    async def fake_finalize(_factory, run_id, group_id) -> None:
        calls.append((run_id, group_id))

    monkeypatch.setattr(session_service, "_try_finalize_group_run", fake_finalize)
    monkeypatch.setattr(session_service, "utc_now", lambda: NOW)
    return calls


def _cs(sid: str, run_id: str | None = None) -> CheckSession:
    return CheckSession(session_id=sid, status="queued", group_run_id=run_id, group_id="g1" if run_id else None)


class TestCleanupStaleSessions:
    async def test_no_active_sessions_does_one_read_and_returns(self, finalized: list) -> None:
        session = _SweepSession([_Result(rows=[])])
        assert await session_service.cleanup_stale_sessions(_Factory(session)) == 0
        assert len(session.executed) == 1
        assert session.commits == 0

    async def test_healthy_long_run_is_not_touched(self, finalized: list) -> None:
        """0.3 as a test: sessions 25 minutes old with a check finished 30 s
        ago. No lock is taken, nothing is written, no group run is finalized."""
        session = _SweepSession(
            [
                _Result(rows=[("a", ago(minutes=25)), ("b", ago(minutes=25))]),
                _Result(scalar=ago(seconds=30)),
            ]
        )
        assert await session_service.cleanup_stale_sessions(_Factory(session)) == 0
        assert len(session.executed) == 2
        assert session.added == []
        assert session.commits == 0
        assert finalized == []

    async def test_idle_run_is_failed_as_timed_out(self, finalized: list) -> None:
        """Dead workers: both sessions are swept, marked `failed`/`timed_out`
        (retryable for a CI gate, unlike `unhealthy`), and their run is finalized."""
        a, b = _cs("a", "run-1"), _cs("b", "run-1")
        session = _SweepSession(
            [
                _Result(rows=[("a", ago(minutes=15)), ("b", ago(minutes=15))]),
                _Result(scalar=ago(minutes=12)),
                _Result(rows=[a, b]),
                _Result(rows=[]),
            ]
        )
        assert await session_service.cleanup_stale_sessions(_Factory(session)) == 2
        assert {(s.status, s.reason) for s in (a, b)} == {("failed", "timed_out")}
        assert a.completed_at == NOW
        assert finalized == [("run-1", "g1")]

    async def test_only_the_stale_sessions_are_locked_and_rewritten(self, finalized: list) -> None:
        """Workers are busy (activity 5 s ago), but `old` is past the ceiling.
        `young` must not be passed to the locking query."""
        old = _cs("old")
        session = _SweepSession(
            [
                _Result(rows=[("old", ago(minutes=61)), ("young", ago(minutes=20))]),
                _Result(scalar=ago(seconds=5)),
                _Result(rows=[old]),
                _Result(rows=[]),
            ]
        )
        assert await session_service.cleanup_stale_sessions(_Factory(session)) == 1
        lock_sql = compiled_sql(session.executed[2])
        assert "'old'" in lock_sql
        assert "'young'" not in lock_sql

    async def test_lock_query_rechecks_status_and_skips_locked_rows(self, finalized: list) -> None:
        """A session can finish between the read and the lock. Without the
        status re-check the sweep would overwrite a completed session."""
        session = _SweepSession(
            [
                _Result(rows=[("a", ago(minutes=15))]),
                _Result(scalar=None),
                _Result(rows=[_cs("a")]),
                _Result(rows=[]),
            ]
        )
        await session_service.cleanup_stale_sessions(_Factory(session))
        lock_sql = compiled_sql(session.executed[2])
        assert "FOR UPDATE SKIP LOCKED" in lock_sql
        assert "sessions.status IN ('queued', 'running')" in lock_sql

    async def test_custom_limits_are_honoured(self, finalized: list) -> None:
        """The limits are settings, not constants: a 3-minute ceiling sweeps a
        session the 60-minute default leaves alone."""
        sessions = [("a", ago(minutes=5))]
        keep = _SweepSession([_Result(rows=sessions), _Result(scalar=ago(seconds=5))])
        assert await session_service.cleanup_stale_sessions(_Factory(keep)) == 0

        sweep = _SweepSession(
            [_Result(rows=sessions), _Result(scalar=ago(seconds=5)), _Result(rows=[_cs("a")]), _Result(rows=[])]
        )
        assert await session_service.cleanup_stale_sessions(_Factory(sweep), idle_minutes=1, max_minutes=3) == 1


class TestLatestActivityQuery:
    async def test_is_bounded_to_active_sessions_and_counts_starts_and_finishes(self) -> None:
        """Bounded so the scan does not grow with history; GREATEST so a target
        that has started but not finished still counts as progress."""
        session = _SweepSession([_Result(scalar=None)])
        assert await session_service._latest_target_activity(session) is None  # type: ignore[arg-type]

        sql = compiled_sql(session.executed[0])
        assert "max(greatest(session_targets.check_started_at, session_targets.check_completed_at))" in sql
        assert "sessions.status IN ('queued', 'running')" in sql
        assert SessionTarget.__tablename__ in sql
        assert CheckSession.__tablename__ in sql

    async def test_returns_the_scalar(self) -> None:
        session = _SweepSession([_Result(scalar=SimpleNamespace(marker=1))])
        assert (await session_service._latest_target_activity(session)).marker == 1  # type: ignore[arg-type,union-attr]
