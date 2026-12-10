"""Unit tests for the queued -> running start bookkeeping.

Splitting "queued" (enqueued, waiting for a worker) from "running" (a worker
actually started the check) rests on two compare-and-set helpers in
`session_service` and on `check_target` calling them before it does any work.

The atomicity itself is a PostgreSQL guarantee -- a concurrent
`UPDATE ... WHERE status='queued'` waits, then re-evaluates the WHERE clause
and matches 0 rows -- so these tests pin the *shape* (the guard is in the SQL,
the helper commits, `rowcount == 1` is what reports victory) and the wiring
(which events `check_target` publishes). They deliberately use fake sessions
rather than a DB, following the fake-based style of test_status_stream.py.
"""

import json

import pytest
from sqlalchemy.dialects import postgresql

from soundcheck.models import CheckSession, SessionTarget
from soundcheck.services import session_service
from soundcheck.services.check_service import TargetCheckResult
from soundcheck.tasks import checks


def compiled_sql(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


# ---------------------------------------------------------------------------
# Compare-and-set helpers
# ---------------------------------------------------------------------------


class _RowcountResult:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _CASSession:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount
        self.executed: list = []
        self.commits = 0

    async def execute(self, statement):
        self.executed.append(statement)
        return _RowcountResult(self.rowcount)

    async def commit(self) -> None:
        self.commits += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _CASFactory:
    """Callable session factory returning one recording session."""

    def __init__(self, rowcount: int) -> None:
        self.session = _CASSession(rowcount)

    def __call__(self):
        return self.session


class TestSessionStarted:
    async def test_only_a_queued_row_can_start(self) -> None:
        """The guard must be `status == 'queued'`: that is what makes the flip
        a compare-and-set and stops a retried job from re-reporting the start."""
        factory = _CASFactory(rowcount=1)
        await session_service.mark_session_started(factory, "sid-1")

        assert len(factory.session.executed) == 1
        sql = compiled_sql(factory.session.executed[0])
        assert "'queued'" in sql
        assert "'running'" in sql

    async def test_commits_the_flip(self) -> None:
        factory = _CASFactory(rowcount=1)
        await session_service.mark_session_started(factory, "sid-1")
        assert factory.session.commits == 1

    @pytest.mark.parametrize(("rowcount", "expected"), [(1, True), (0, False)])
    async def test_reports_whether_this_caller_won(self, rowcount: int, expected: bool) -> None:
        factory = _CASFactory(rowcount=rowcount)
        assert await session_service.mark_session_started(factory, "sid-1") is expected


class TestTargetStarted:
    async def test_guard_and_start_timestamp(self) -> None:
        """A target only starts from `queued`, and the start timestamp is
        written by the worker that flips it -- not at enqueue time."""
        factory = _CASFactory(rowcount=1)
        await session_service.mark_target_started(factory, 7)

        sql = compiled_sql(factory.session.executed[0])
        assert "'queued'" in sql
        assert "'running'" in sql
        assert "check_started_at" in sql

    async def test_commits_the_flip(self) -> None:
        factory = _CASFactory(rowcount=1)
        await session_service.mark_target_started(factory, 7)
        assert factory.session.commits == 1

    @pytest.mark.parametrize(("rowcount", "expected"), [(1, True), (0, False)])
    async def test_reports_whether_this_caller_won(self, rowcount: int, expected: bool) -> None:
        factory = _CASFactory(rowcount=rowcount)
        assert await session_service.mark_target_started(factory, 7) is expected


# ---------------------------------------------------------------------------
# check_target start path
# ---------------------------------------------------------------------------


class _FakeRedis:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict]] = []

    async def publish(self, channel: str, payload: str) -> None:
        self.published.append((channel, json.loads(payload)))

    def event_types(self) -> list[str]:
        return [payload["type"] for _, payload in self.published]

    def group_event_types(self) -> list[str]:
        return [payload["type"] for channel, payload in self.published if channel.startswith("group:")]


class _FakeClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Scalars:
    def __init__(self, rows) -> None:
        self._rows = rows

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)


class _FakeResult:
    def __init__(self, rows) -> None:
        self._rows = rows

    def scalars(self):
        return _Scalars(self._rows)


class _WriteSession:
    """Enough of a session for check_target's result write (no row required)."""

    async def execute(self, statement):
        return _FakeResult([])

    def add(self, obj) -> None:
        pass

    async def commit(self) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _WriteFactory:
    def __call__(self):
        return _WriteSession()


def _patch_start_helpers(monkeypatch, *, target_result=True, session_result=True, target_raises=False):
    checked: list[str] = []

    async def fake_mark_target_started(session_factory, target_id):
        if target_raises:
            raise RuntimeError("db down")
        return target_result

    async def fake_mark_session_started(session_factory, session_id):
        return session_result

    async def fake_check_single_target(url, **kwargs):
        checked.append(url)
        return TargetCheckResult(url=url, is_healthy=True)

    async def fake_finalize_session(session_factory, session_id):
        return False, None, None, None

    monkeypatch.setattr(checks, "mark_target_started", fake_mark_target_started)
    monkeypatch.setattr(checks, "mark_session_started", fake_mark_session_started)
    monkeypatch.setattr(checks, "check_single_target", fake_check_single_target)
    monkeypatch.setattr(checks, "create_client", lambda **kwargs: _FakeClient())
    monkeypatch.setattr(checks, "_try_finalize_session", fake_finalize_session)
    return checked


async def _run_check_target(monkeypatch, redis, **patch_kwargs):
    checked = _patch_start_helpers(monkeypatch, **patch_kwargs)
    ctx = {"session_factory": _WriteFactory(), "redis": redis}
    await checks.check_target(ctx, target_id=1, session_id="s1", url="https://showroom.example", group_id="g1")
    return checked


class TestCheckTargetStart:
    async def test_publishes_target_started_and_session_running_when_both_win(self, monkeypatch) -> None:
        redis = _FakeRedis()
        await _run_check_target(monkeypatch, redis)
        assert "target_started" in redis.event_types()
        assert "session_running" in redis.event_types()

    async def test_target_started_only_when_the_target_flip_wins(self, monkeypatch) -> None:
        redis = _FakeRedis()
        await _run_check_target(monkeypatch, redis, target_result=False)
        assert "target_started" not in redis.event_types()
        # The session flip is still attempted and can still win.
        assert "session_running" in redis.event_types()

    async def test_session_running_only_when_the_session_flip_wins(self, monkeypatch) -> None:
        """Of up to CHECK_CONCURRENCY simultaneous jobs, only the one whose
        compare-and-set matched a row publishes session_running."""
        redis = _FakeRedis()
        await _run_check_target(monkeypatch, redis, session_result=False)
        assert "session_running" not in redis.event_types()

    async def test_target_started_is_never_published_to_the_group_channel(self, monkeypatch) -> None:
        """The group page does not show queued vs running targets, and a group
        event costs a full GroupDetail re-query. Only session_running goes out."""
        redis = _FakeRedis()
        await _run_check_target(monkeypatch, redis)
        assert "target_started" not in redis.group_event_types()
        assert "session_running" in redis.group_event_types()

    async def test_start_bookkeeping_failure_does_not_stop_the_check(self, monkeypatch) -> None:
        """Losing the start event is cosmetic; losing the health check is not."""
        redis = _FakeRedis()
        checked = await _run_check_target(monkeypatch, redis, target_raises=True)
        assert checked == ["https://showroom.example"]
        assert "target_update" in redis.event_types()
        assert "target_started" not in redis.event_types()


# ---------------------------------------------------------------------------
# _try_finalize_session accepts a queued session
# ---------------------------------------------------------------------------


class _FinalizeResult:
    def __init__(self, rows) -> None:
        self._rows = rows

    def scalars(self):
        return _Scalars(self._rows)


class _FinalizeSession:
    """Routes the two reads _try_finalize_session makes to in-memory rows."""

    def __init__(self, cs, targets) -> None:
        self._cs = cs
        self._targets = targets
        self.commits = 0

    async def execute(self, statement):
        entity = statement.column_descriptions[0].get("entity")
        if entity is CheckSession:
            return _FinalizeResult([self._cs])
        if entity is SessionTarget:
            return _FinalizeResult(self._targets)
        raise AssertionError(f"unexpected statement: {statement}")

    def add(self, obj) -> None:
        pass

    async def commit(self) -> None:
        self.commits += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class TestFinalizeFromQueued:
    async def test_a_queued_session_with_terminal_targets_finalizes(self) -> None:
        """The "no checkable targets" path finalizes straight from the
        orchestrator while the session is still `queued`, and a fast
        check_target can finish before the start flip lands. Neither may be
        rejected by the guard. Limitation: this exercises _try_finalize_session
        against a fake DB, not real transaction isolation."""
        cs = CheckSession(session_id="s1", status="queued")
        targets = [SessionTarget(id=1, session_id="s1", status="healthy")]
        db = _FinalizeSession(cs, targets)

        finalized, final_status, _run_id, _group_id = await session_service._try_finalize_session(lambda: db, "s1")

        assert finalized is True
        assert final_status == "completed"
        assert cs.status == "completed"
        assert db.commits == 1
