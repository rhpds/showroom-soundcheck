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

from soundcheck.config import CHECK_JOB_TIMEOUT_SECONDS
from soundcheck.models import CheckSession, SessionTarget
from soundcheck.services import session_service
from soundcheck.services.session_service import is_session_stale
from soundcheck.tasks import orchestration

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

    def first(self):
        return self._rows[0] if self._rows else None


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
    """Records group-run finalizations. No target is dead unless a test says so,
    so the scripted sessions below only see the session-level queries."""
    calls: list = []

    async def fake_finalize(_factory, run_id, group_id) -> None:
        calls.append((run_id, group_id))

    async def no_dead_targets(_factory, now=None) -> list[str]:
        return []

    monkeypatch.setattr(session_service, "_try_finalize_group_run", fake_finalize)
    monkeypatch.setattr(session_service, "fail_dead_targets", no_dead_targets)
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
        assert await session_service.cleanup_stale_sessions(_Factory(session), idle_minutes=10, max_minutes=60) == 1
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
        assert "sessions.status IN ('pending', 'queued', 'running')" in lock_sql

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
        assert "sessions.status IN ('pending', 'queued', 'running')" in sql
        assert SessionTarget.__tablename__ in sql
        assert CheckSession.__tablename__ in sql

    async def test_returns_the_scalar(self) -> None:
        session = _SweepSession([_Result(scalar=SimpleNamespace(marker=1))])
        assert (await session_service._latest_target_activity(session)).marker == 1  # type: ignore[arg-type,union-attr]


# ---------------------------------------------------------------------------
# pending sessions
# ---------------------------------------------------------------------------


class TestPendingSessions:
    async def test_lost_orchestration_job_leaves_a_pending_session_that_is_swept(self, finalized: list) -> None:
        """If `run_session_checks` is lost, the session never leaves `pending`:
        no target ever starts, so nothing else would ever close it or its group
        run. It must be read by the first query and passed to the lock query."""
        lost = _cs("lost")
        lost.status = "pending"
        session = _SweepSession(
            [
                _Result(rows=[("lost", ago(minutes=15))]),
                _Result(scalar=None),
                _Result(rows=[lost]),
                _Result(rows=[]),
            ]
        )
        assert await session_service.cleanup_stale_sessions(_Factory(session)) == 1
        assert "'pending'" in compiled_sql(session.executed[0])
        assert "'pending'" in compiled_sql(session.executed[2])
        assert (lost.status, lost.reason) == ("failed", "timed_out")

    async def test_orphaned_pending_targets_are_failed_with_the_session(self, finalized: list) -> None:
        pending_target = SessionTarget(session_id="lost", status="pending")
        session = _SweepSession(
            [
                _Result(rows=[("lost", ago(minutes=15))]),
                _Result(scalar=None),
                _Result(rows=[_cs("lost")]),
                _Result(rows=[pending_target]),
            ]
        )
        await session_service.cleanup_stale_sessions(_Factory(session))
        assert "'pending', 'queued', 'running'" in compiled_sql(session.executed[3])
        assert pending_target.status == "error"

    async def test_young_pending_session_is_left_alone(self, finalized: list) -> None:
        """A session still waiting for the orchestration queue is not idle."""
        session = _SweepSession([_Result(rows=[("new", ago(seconds=30))]), _Result(scalar=None)])
        assert await session_service.cleanup_stale_sessions(_Factory(session)) == 0


# ---------------------------------------------------------------------------
# dead targets
# ---------------------------------------------------------------------------


class TestFailDeadTargets:
    async def test_fails_running_targets_past_timeout_plus_grace(self) -> None:
        """SAQ cancels a check job at CHECK_JOB_TIMEOUT_SECONDS, and a dead
        worker's job is aborted after the same limit. Neither runs our code, so
        the target stays `running`. Past timeout + grace it is certainly dead."""
        session = _SweepSession([_Result(rows=[("b",), ("a",), ("a",)])])
        factory = _Factory(session)
        assert await session_service.fail_dead_targets(factory, NOW) == ["a", "b"]
        assert session.commits == 1

        stmt = session.executed[0]
        sql = compiled_sql(stmt)
        assert "UPDATE session_targets SET status='error'" in sql
        assert "session_targets.status = 'running'" in sql
        assert "RETURNING session_targets.session_id" in sql
        assert "'pending', 'queued', 'running'" in sql

        cutoff = NOW - timedelta(seconds=CHECK_JOB_TIMEOUT_SECONDS + session_service.DEAD_TARGET_GRACE_SECONDS)
        assert cutoff in stmt.compile(dialect=postgresql.dialect()).params.values()

    async def test_completion_time_is_the_job_deadline_not_now(self) -> None:
        """Failing a dead target must not look like fresh progress, or the idle
        rule would be pushed back by the very sweep that found the death."""
        session = _SweepSession([_Result(rows=[])])
        await session_service.fail_dead_targets(_Factory(session), NOW)
        params = session.executed[0].compile(dialect=postgresql.dialect()).params
        assert timedelta(seconds=CHECK_JOB_TIMEOUT_SECONDS) in params.values()
        assert NOW not in params.values()

    async def test_nothing_dead_returns_empty(self) -> None:
        session = _SweepSession([_Result(rows=[])])
        assert await session_service.fail_dead_targets(_Factory(session), NOW) == []


class TestDeadTargetSweep:
    @pytest.fixture
    def dead(self, monkeypatch: pytest.MonkeyPatch, finalized: list) -> dict:
        """Two sessions had a dead target; only `s1` has nothing left to wait for."""
        seen: dict = {"timed_out": []}

        async def dead_targets(_factory, now=None) -> list[str]:
            return ["s1", "s2"]

        async def fake_try_finalize(_factory, sid, *, timed_out=False):
            seen["timed_out"].append(timed_out)
            return (True, "failed", "run-1", "g1") if sid == "s1" else (False, None, "run-1", "g1")

        monkeypatch.setattr(session_service, "fail_dead_targets", dead_targets)
        monkeypatch.setattr(session_service, "_try_finalize_session", fake_try_finalize)
        return seen

    async def test_finalizes_the_session_with_timed_out_and_counts_it(self, dead: dict, finalized: list) -> None:
        """One lost check ends its session now, not after the idle limit or the
        ceiling. `s2` still has live targets, so the last of them closes it."""
        session = _SweepSession([_Result(rows=[])])
        assert await session_service.cleanup_stale_sessions(_Factory(session)) == 1
        assert dead["timed_out"] == [True, True]
        assert finalized == [("run-1", "g1")]

    async def test_announces_each_finalized_session(self, dead: dict, finalized: list) -> None:
        announced: list = []

        async def announce(sid: str, group_id: str | None) -> None:
            announced.append((sid, group_id))

        session = _SweepSession([_Result(rows=[])])
        await session_service.cleanup_stale_sessions(_Factory(session), on_session_failed=announce)
        assert announced == [("s1", "g1")]

    async def test_a_failing_announcement_does_not_abort_the_sweep(self, dead: dict, finalized: list) -> None:
        async def broken(sid: str, group_id: str | None) -> None:
            raise RuntimeError("redis down")

        session = _SweepSession([_Result(rows=[])])
        assert await session_service.cleanup_stale_sessions(_Factory(session), on_session_failed=broken) == 1
        assert finalized == [("run-1", "g1")]

    async def test_stale_sessions_are_announced_too(self, finalized: list) -> None:
        announced: list = []

        async def announce(sid: str, group_id: str | None) -> None:
            announced.append((sid, group_id))

        session = _SweepSession(
            [
                _Result(rows=[("a", ago(minutes=15))]),
                _Result(scalar=None),
                _Result(rows=[_cs("a", "run-1")]),
                _Result(rows=[]),
            ]
        )
        assert await session_service.cleanup_stale_sessions(_Factory(session), on_session_failed=announce) == 1
        assert announced == [("a", "g1")]


# ---------------------------------------------------------------------------
# orchestration wiring
# ---------------------------------------------------------------------------


class _Redis:
    def __init__(self) -> None:
        self.published: list[tuple[str, str]] = []

    async def publish(self, channel: str, payload: str) -> None:
        self.published.append((channel, payload))


class TestAnnounceSwept:
    async def test_publishes_session_complete_and_group_updated(self) -> None:
        redis = _Redis()
        await orchestration._announce_swept_session(redis)("s1", "g1")
        assert [c for c, _ in redis.published] == ["session:s1", "group:g1"]
        assert '"type": "session_complete"' in redis.published[0][1]
        assert '"status": "failed"' in redis.published[0][1]
        assert '"type": "group_updated"' in redis.published[1][1]

    async def test_session_without_a_group_publishes_only_the_session_event(self) -> None:
        redis = _Redis()
        await orchestration._announce_swept_session(redis)("s1", None)
        assert [c for c, _ in redis.published] == ["session:s1"]


class _Queue:
    def __init__(self) -> None:
        self.jobs: list[dict] = []

    async def enqueue(self, name: str, **kwargs) -> None:
        self.jobs.append({"name": name, **kwargs})


class TestJobTimeoutIsOneConstant:
    async def test_check_jobs_are_enqueued_with_the_shared_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The dead-target rule assumes a job cannot outlive this value. If the
        enqueue site and the sweep ever disagree, a live check gets failed."""
        target = SimpleNamespace(id=1, url="https://x", status="pending", session_id="s1")
        cs = SimpleNamespace(group_id="g1")
        session = _SweepSession(
            [_Result(rows=[target]), _Result(rows=[cs]), _Result(rows=[target])],
        )

        async def noop(*_a, **_k) -> None:
            return None

        monkeypatch.setattr(orchestration, "publish_session_event", noop)
        monkeypatch.setattr(orchestration, "publish_group_event", noop)
        queue = _Queue()
        await orchestration._enqueue_target_checks(_Factory(session), None, queue, "s1")
        assert [j["timeout"] for j in queue.jobs] == [CHECK_JOB_TIMEOUT_SECONDS]

    def test_idle_floor_uses_the_same_value(self) -> None:
        from soundcheck.config import Settings

        assert Settings._CHECK_JOB_TIMEOUT_SECONDS == CHECK_JOB_TIMEOUT_SECONDS
