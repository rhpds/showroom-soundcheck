"""Tests for the incremental session stream (`/stream?mode=delta`).

Why this exists: the legacy stream answers every pub/sub message with the
whole session. Since #61 each target publishes `target_started` and
`target_update`, so a 1,099-target run produced ~2,200 snapshots of every
target (the targets array alone is ~626 KB): total bytes grow with targets
squared. The delta stream sends a snapshot, then only the targets that
changed, and folds bursts of messages into one event and one DB query.

Follows test_status_stream.py: a scripted fake pub/sub and a fake clock drive
the real generator, with the DB replaced by two small async callables.
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.dialects import postgresql

from soundcheck.database import get_db
from soundcheck.models import CheckResult, CheckSession, SessionTarget
from soundcheck.routes import _sse, sessions
from soundcheck.routes._sse import DELTA_COALESCE_SECONDS, stream_session_deltas
from soundcheck.services import session_service

NOW = datetime(2026, 12, 10, tzinfo=UTC)
WINDOW = DELTA_COALESCE_SECONDS


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


class FakeDb:
    """A session's rows. Each load builds fresh ORM objects, like a real read."""

    def __init__(
        self, statuses: dict[int, str], session_status: str | None = "running", *, then: str | None = None
    ) -> None:
        self.statuses = dict(statuses)
        self.session_status = session_status
        self.then = then  # session status from the second load on (the run moved on)
        self.session_loads = 0
        self.target_loads: list[list[int]] = []

    def _target(self, tid: int) -> SessionTarget:
        return SessionTarget(id=tid, session_id="s1", url=f"https://t{tid}/", status=self.statuses[tid])

    def _result(self, tid: int) -> CheckResult:
        return CheckResult(
            id=tid * 100,
            target_id=tid,
            tier=1,
            is_healthy=self.statuses[tid] == "healthy",
            response_time_ms=5,
            checked_at=NOW,
        )

    async def load_session(self, session_id: str) -> dict:
        self.session_loads += 1
        if self.session_loads > 1 and self.then is not None:
            self.session_status = self.then
        if self.session_status is None:
            return {"session": None, "targets": [], "results": []}
        cs = CheckSession(id=1, session_id="s1", name="n", status=self.session_status, created_at=NOW)
        done = [tid for tid, s in self.statuses.items() if s in ("healthy", "unhealthy")]
        return {
            "session": cs,
            "targets": [self._target(t) for t in self.statuses],
            "results": [self._result(t) for t in done],
        }

    async def load_targets(self, session_id: str, target_ids):
        self.target_loads.append(list(target_ids))
        ids = [t for t in target_ids if t in self.statuses]
        done = [t for t in ids if self.statuses[t] in ("healthy", "unhealthy")]
        return [self._target(t) for t in ids], [self._result(t) for t in done]


class FakePubSub:
    """Scripted messages. A payload dict is delivered immediately (optionally
    advancing the clock by `_dt` first); None, or an exhausted script, is an
    idle poll that advances the clock by the requested timeout."""

    def __init__(self, clock: Clock, script) -> None:
        self.clock = clock
        self.script = list(script)
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.closed = False

    async def subscribe(self, *channels: str) -> None:
        self.subscribed.extend(channels)

    async def get_message(self, ignore_subscribe_messages: bool = False, timeout: float | None = 0.0):
        item = self.script.pop(0) if self.script else None
        if item is None:
            self.clock.now += timeout or 0.0
            return None
        item = dict(item)
        self.clock.now += item.pop("_dt", 0.0)
        return {"type": "message", "channel": b"session:s1", "data": json.dumps(item).encode()}

    async def unsubscribe(self, *channels: str) -> None:
        self.unsubscribed.extend(channels)

    async def close(self) -> None:
        self.closed = True


class FakeRequest:
    def __init__(self) -> None:
        self.disconnected = False

    async def is_disconnected(self) -> bool:
        return self.disconnected


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(_sse, "time", SimpleNamespace(monotonic=c.monotonic))
    return c


def update(tid: int, **extra) -> dict:
    return {"type": "target_update", "target_id": tid, **extra}


def make(clock: Clock, db: FakeDb, script=(), request=None, **overrides):
    pubsub = FakePubSub(clock, script)
    gen = stream_session_deltas(
        request or FakeRequest(),
        redis=SimpleNamespace(pubsub=lambda: pubsub),
        session_id="s1",
        load_session=db.load_session,
        load_targets=db.load_targets,
        max_idle_seconds=30,
        **overrides,
    )
    return gen, pubsub


async def collect(gen, clock: Clock | None = None):
    """(event name, payload, clock reading when it was produced) per event."""
    return [(e.event, e.data.model_dump(mode="json"), clock.now if clock else None) async for e in gen]


def target_ids(payload: dict) -> list[int]:
    return sorted(t["id"] for t in payload["targets"])


class TestSnapshot:
    async def test_first_event_is_a_full_slim_snapshot(self, clock: Clock) -> None:
        db = FakeDb({1: "healthy", 2: "running", 3: "queued"})
        events = await collect(make(clock, db)[0])
        name, payload, _ = events[0]
        assert name == "session_update"
        assert payload["partial"] is False
        assert target_ids(payload) == [1, 2, 3]
        assert payload["session"]["session_id"] == "s1"
        assert [r["detail"] for r in payload["results"]] == [None]

    async def test_a_finished_session_gets_one_event_and_ends(self, clock: Clock) -> None:
        db = FakeDb({1: "healthy"}, session_status="completed")
        events = await collect(make(clock, db, [update(1)])[0])
        assert [e[0] for e in events] == ["session_complete"]
        assert db.target_loads == []

    async def test_unknown_session_sends_nothing(self, clock: Clock) -> None:
        db = FakeDb({}, session_status=None)
        gen, pubsub = make(clock, db)
        assert await collect(gen) == []
        assert pubsub.closed


class TestPartialUpdates:
    async def test_target_update_sends_only_that_target_and_its_results(self, clock: Clock) -> None:
        db = FakeDb({1: "running", 2: "running", 3: "running"})
        db.statuses[2] = "healthy"  # the worker committed before publishing
        events = await collect(make(clock, db, [update(2)])[0])
        _, payload, _ = events[1]
        assert payload["partial"] is True
        assert payload["session"] is None
        assert target_ids(payload) == [2]
        assert payload["targets"][0]["status"] == "healthy"
        assert [r["target_id"] for r in payload["results"]] == [2]
        assert db.target_loads == [[2]]

    async def test_partial_events_never_carry_detail(self, clock: Clock) -> None:
        db = FakeDb({1: "healthy"})
        events = await collect(make(clock, db, [update(1)])[0])
        assert all(r["detail"] is None for _, p, _ in events for r in p["results"])

    async def test_target_started_flips_in_memory_without_a_db_read(self, clock: Clock) -> None:
        db = FakeDb({1: "queued", 2: "queued"})
        events = await collect(make(clock, db, [{"type": "target_started", "target_id": 1}])[0])
        _, payload, _ = events[1]
        assert payload["partial"] is True
        assert [(t["id"], t["status"]) for t in payload["targets"]] == [(1, "running")]
        assert db.target_loads == []
        assert db.session_loads == 1

    async def test_targets_queued_sends_only_the_listed_targets(self, clock: Clock) -> None:
        db = FakeDb({1: "pending", 2: "pending", 3: "healthy"})
        events = await collect(make(clock, db, [{"type": "targets_queued", "target_ids": [1, 2]}])[0])
        _, payload, _ = events[1]
        assert payload["partial"] is True
        assert [(t["id"], t["status"]) for t in sorted(payload["targets"], key=lambda t: t["id"])] == [
            (1, "queued"),
            (2, "queued"),
        ]
        assert db.target_loads == []

    async def test_a_target_not_seen_before_triggers_a_full_snapshot(self, clock: Clock) -> None:
        """Without it the client would never learn about a target created after
        the snapshot, since a partial update only upserts what it carries."""
        db = FakeDb({1: "queued"})
        gen, _ = make(clock, db, [{"type": "target_started", "target_id": 9}])
        events = await collect(gen)
        assert events[1][1]["partial"] is False
        assert db.session_loads == 2


class TestCoalescing:
    async def test_a_burst_is_one_event_and_one_query(self, clock: Clock) -> None:
        db = FakeDb({i: "running" for i in range(1, 6)})
        for i in (1, 2, 3, 4):
            db.statuses[i] = "healthy"
        script = [update(3), update(1), update(2), update(4)]
        events = await collect(make(clock, db, script)[0])
        partials = [p for _, p, _ in events if p["partial"]]
        assert len(partials) == 1
        assert target_ids(partials[0]) == [1, 2, 3, 4]
        assert db.target_loads == [[1, 2, 3, 4]], "one batched read, ids sorted"

    async def test_the_same_target_twice_in_a_window_is_sent_once(self, clock: Clock) -> None:
        db = FakeDb({1: "running"})
        events = await collect(make(clock, db, [{"type": "target_started", "target_id": 1}, update(1)])[0])
        partials = [p for _, p, _ in events if p["partial"]]
        assert len(partials) == 1 and target_ids(partials[0]) == [1]

    async def test_a_lone_event_after_quiet_is_not_delayed(self, clock: Clock) -> None:
        """Leading edge: once the window has passed, the next event goes out as
        soon as it arrives rather than waiting a further window."""
        db = FakeDb({1: "healthy"})
        script = [None, None, None, update(1)]  # 3 s idle, then an update
        gen, _ = make(clock, db, script)
        events = await collect(gen, clock)
        _, _, produced_at = events[1]
        # Idle polls advanced the clock to 1003.0; the update arrives and is flushed in that same turn.
        assert produced_at == pytest.approx(1003.0)

    async def test_events_further_apart_than_the_window_are_separate(self, clock: Clock) -> None:
        db = FakeDb({1: "healthy", 2: "healthy"})
        script = [update(1), None, None, update(2)]
        events = await collect(make(clock, db, script)[0])
        partials = [p for _, p, _ in events if p["partial"]]
        assert [target_ids(p) for p in partials] == [[1], [2]]

    async def test_the_window_bounds_the_event_rate(self, clock: Clock) -> None:
        """A message every 50 ms for 2 s is ~40 messages; at most one event
        per window comes out."""
        db = FakeDb({i: "healthy" for i in range(1, 41)})
        script = [update(i, _dt=0.05) for i in range(1, 41)]
        events = await collect(make(clock, db, script)[0])
        partials = [p for _, p, _ in events if p["partial"]]
        assert len(partials) <= 2.0 / WINDOW + 2
        assert sum(len(p["targets"]) for p in partials) == 40, "nothing is dropped"


class TestSnapshotsDuringTheRun:
    @pytest.mark.parametrize("event_type", ["session_queued", "session_running"])
    async def test_status_changes_send_a_full_snapshot(self, clock: Clock, event_type: str) -> None:
        db = FakeDb({1: "queued", 2: "queued"}, session_status="queued", then="running")
        events = await collect(make(clock, db, [{"type": event_type}])[0])
        assert events[0][1]["status"] == "queued"
        name, payload, _ = events[1]
        assert (name, payload["partial"], payload["status"]) == ("session_update", False, "running")
        assert payload["session"] is not None
        assert target_ids(payload) == [1, 2]

    async def test_complete_flushes_immediately_ends_the_stream_and_supersedes_pending(self, clock: Clock) -> None:
        db = FakeDb({1: "healthy", 2: "healthy"}, session_status="running", then="completed")
        gen, pubsub = make(clock, db, [update(1), {"type": "session_complete"}])
        events = await collect(gen)
        assert [e[0] for e in events] == ["session_update", "session_complete"]
        final = events[-1][1]
        assert final["partial"] is False and final["status"] == "completed"
        assert db.target_loads == [], "the pending target update was folded into the final snapshot"
        assert pubsub.closed and pubsub.unsubscribed == ["session:s1"]

    async def test_complete_is_not_held_back_by_the_window(self, clock: Clock) -> None:
        db = FakeDb({1: "healthy"}, then="completed")
        events = await collect(make(clock, db, [{"type": "session_complete"}])[0], clock)
        assert events[-1][0] == "session_complete"
        assert events[-1][2] - 1000.0 < WINDOW


class TestSessionFieldContract:
    """`checkStatuses.svelte.ts` (the workshops page) opens this stream only to
    read `update.session.status`. It works with delta mode because `session` is
    populated on every full snapshot and absent on every partial event, so a
    status change always arrives on an event that carries it."""

    async def test_every_snapshot_carries_the_session_and_no_partial_does(self, clock: Clock) -> None:
        db = FakeDb({1: "queued", 2: "queued"}, session_status="queued", then="running")
        # Idle polls between messages keep them in separate coalescing windows.
        script = [
            {"type": "session_running"},
            None,
            None,
            update(1),
            None,
            None,
            {"type": "target_started", "target_id": 2},
        ]
        events = await collect(make(clock, db, script)[0])
        assert any(p["partial"] for _, p, _ in events), "script must exercise a partial event"
        assert any(not p["partial"] for _, p, _ in events[1:]), "script must exercise a resync"
        for _, payload, _ in events:
            assert (payload["session"] is not None) == (not payload["partial"])

    async def test_the_status_change_event_carries_the_new_status(self, clock: Clock) -> None:
        db = FakeDb({1: "healthy"}, session_status="running", then="completed")
        events = await collect(make(clock, db, [{"type": "session_complete"}])[0])
        name, payload, _ = events[-1]
        assert name == "session_complete"
        assert payload["session"]["status"] == "completed"


class TestLifetime:
    async def test_ends_after_the_idle_limit_and_cleans_up(self, clock: Clock) -> None:
        db = FakeDb({1: "running"})
        gen, pubsub = make(clock, db)
        events = await collect(gen)
        assert len(events) == 1
        assert pubsub.closed and pubsub.unsubscribed == ["session:s1"]

    async def test_stops_when_the_client_disconnects(self, clock: Clock) -> None:
        db = FakeDb({1: "running"})
        request = FakeRequest()
        gen, pubsub = make(clock, db, [update(1)] * 5, request=request)
        first = await gen.__anext__()
        assert first.event == "session_update"
        request.disconnected = True
        assert [e async for e in gen] == []
        assert pubsub.closed

    async def test_subscribes_before_reading(self, clock: Clock) -> None:
        """A change landing between the snapshot and the subscription would be lost."""
        order: list[str] = []
        db = FakeDb({1: "completed"}, session_status="completed")
        pubsub = FakePubSub(clock, [])
        orig_subscribe, orig_load = pubsub.subscribe, db.load_session

        async def subscribe(*c):
            order.append("subscribe")
            await orig_subscribe(*c)

        async def load(sid):
            order.append("load")
            return await orig_load(sid)

        pubsub.subscribe = subscribe
        gen = stream_session_deltas(
            FakeRequest(),
            redis=SimpleNamespace(pubsub=lambda: pubsub),
            session_id="s1",
            load_session=load,
            load_targets=db.load_targets,
        )
        await collect(gen)
        assert order == ["subscribe", "load"]


def app_client() -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(sessions.router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: None
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def parse_sse(body: str) -> list[tuple[str, dict]]:
    events = []
    for block in body.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(":"))
        if "event" in fields:
            events.append((fields["event"], json.loads(fields["data"])))
    return events


class TestRoute:
    async def test_mode_delta_uses_the_delta_generator(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict = {}

        async def fake_deltas(request, **kwargs):
            seen.update(kwargs)
            from fastapi.sse import ServerSentEvent

            yield ServerSentEvent(data={"session_id": "s1", "status": "completed", "partial": True}, event="x")

        monkeypatch.setattr(sessions, "stream_session_deltas", fake_deltas)
        monkeypatch.setattr(sessions, "queue", SimpleNamespace(redis="REDIS"))
        async with app_client() as c:
            resp = await c.get("/api/sessions/s1/stream", params={"mode": "delta"})
        assert resp.status_code == 200
        assert parse_sse(resp.text)[0][1]["partial"] is True
        assert seen["session_id"] == "s1" and seen["redis"] == "REDIS"

    async def test_default_mode_is_the_legacy_full_stream(self, monkeypatch: pytest.MonkeyPatch, clock: Clock) -> None:
        """Version skew: a browser tab running the previous frontend sends no
        `mode` and must keep getting complete snapshots."""
        db = FakeDb({1: "healthy", 2: "healthy"}, session_status="completed")

        async def fetch_session_data(_db, sid, *, with_detail=True):
            return await db.load_session(sid)

        monkeypatch.setattr(session_service, "fetch_session_data", fetch_session_data)
        monkeypatch.setattr(
            sessions, "queue", SimpleNamespace(redis=SimpleNamespace(pubsub=lambda: FakePubSub(clock, [])))
        )

        async def forbidden(*a, **k):
            raise AssertionError("the delta generator must not run without mode=delta")
            yield  # pragma: no cover

        monkeypatch.setattr(sessions, "stream_session_deltas", forbidden)
        async with app_client() as c:
            resp = await c.get("/api/sessions/s1/stream")
        name, payload = parse_sse(resp.text)[0]
        assert name == "session_complete"
        assert payload["partial"] is False
        assert sorted(t["id"] for t in payload["targets"]) == [1, 2]

    async def test_unknown_mode_is_rejected(self) -> None:
        async with app_client() as c:
            resp = await c.get("/api/sessions/s1/stream", params={"mode": "bogus"})
        assert resp.status_code == 422


class RecordingDb:
    """Stands in for AsyncSession: returns scripted rows, keeps each statement."""

    def __init__(self, *row_sets: list) -> None:
        self.statements: list = []
        self._row_sets = list(row_sets)

    async def execute(self, stmt):
        self.statements.append(stmt)
        rows = self._row_sets.pop(0)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(rows), first=lambda: rows[0]))

    def compiled(self, index: int):
        return self.statements[index].compile(dialect=postgresql.dialect())


class TestServiceQuery:
    """The batched loader is what the delta stream trusts with ids that arrive
    over pub/sub, so its SQL is pinned here rather than left to a manual run."""

    async def test_targets_are_scoped_to_the_session(self) -> None:
        """A stray id must not pull in another session's target."""
        db = RecordingDb([SimpleNamespace(id=1), SimpleNamespace(id=2)], [])
        await session_service.fetch_targets_with_results(db, "s1", [1, 2, 3])
        targets_q = db.compiled(0)
        assert "session_targets.session_id =" in str(targets_q)
        assert targets_q.params["session_id_1"] == "s1"
        assert sorted(targets_q.params["id_1"]) == [1, 2, 3]

    async def test_results_are_read_only_for_targets_that_passed_the_scope_check(self) -> None:
        """Ids belonging to another session are dropped by the first query, so
        the second must be keyed on what it returned, not on what was asked."""
        db = RecordingDb([SimpleNamespace(id=1), SimpleNamespace(id=2)], [])
        await session_service.fetch_targets_with_results(db, "s1", [1, 2, 3])
        assert db.compiled(1).params["target_id_1"] == [1, 2]

    async def test_results_are_slim_by_default(self) -> None:
        db = RecordingDb([SimpleNamespace(id=1)], [])
        await session_service.fetch_targets_with_results(db, "s1", [1])
        assert "check_results.detail" not in str(db.compiled(1))

    async def test_no_ids_means_no_queries(self) -> None:
        db = RecordingDb()
        assert await session_service.fetch_targets_with_results(db, "s1", []) == ([], [])
        assert db.statements == []

    async def test_no_matching_targets_skips_the_results_query(self) -> None:
        db = RecordingDb([])
        assert await session_service.fetch_targets_with_results(db, "s1", [9]) == ([], [])
        assert len(db.statements) == 1
