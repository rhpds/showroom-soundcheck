"""Unit tests for the multiplexed list-page status streams.

`stream_status_changes` (routes/_sse.py) backs `GET /api/sessions/stream/status`
and `GET /api/groups/stream/status`: one SSE connection carrying status changes
for every in-flight row on a list page, instead of one `/{id}/stream` per row.
The properties worth pinning are the ones the frontend relies on -- what the
first event contains, when the stream ends, that per-target noise never costs
a DB read, and that the pub/sub subscription is always released.

Follows test_check_service_qa.py: no real Redis or DB (a scripted fake pub/sub
and status table), classes per behaviour, and docstrings that record *why*.
Time is a fake clock advanced by each `get_message` call, so the throttle and
the deadline are deterministic rather than sleeping.
"""

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from soundcheck.routes import _sse, groups, sessions
from soundcheck.routes._sse import STATUS_COMPLETE_EVENT, STATUS_UPDATE_EVENT, stream_status_changes
from soundcheck.services.session_service import GROUP_ACTIVE_STATUSES, SESSION_ACTIVE_STATUSES

REFRESH_ON = frozenset({"session_queued", "session_running", "session_complete"})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


class StatusTable:
    """Stands in for the DB: id -> status, and a record of every lookup."""

    def __init__(self, statuses: dict[str, str]) -> None:
        self.statuses = dict(statuses)
        self.calls: list[list[str]] = []

    async def fetch(self, ids) -> dict[str, str]:
        self.calls.append(list(ids))
        return {i: self.statuses[i] for i in ids if i in self.statuses}


class FakePubSub:
    """Delivers a scripted list of messages, one per get_message() call.

    Each script item is `(channel, payload, mutate)` or None (an idle poll).
    `mutate` is applied to the status table at the moment the message is
    delivered (a `None` value deletes the row), so the refetch the message
    triggers sees the new state -- the same ordering as the worker committing
    before it publishes. `text=True` delivers str channel/data instead of
    bytes, as redis-py does with decode_responses on.
    """

    def __init__(self, clock: Clock, table: StatusTable, script=(), *, text: bool = False) -> None:
        self._clock = clock
        self._table = table
        self._script = list(script)
        self._text = text
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.closed = False

    async def subscribe(self, *channels: str) -> None:
        self.subscribed.extend(channels)

    async def get_message(self, ignore_subscribe_messages: bool = False, timeout: float | None = 0.0):
        self._clock.now += timeout or 0.0
        if not self._script:
            return None
        item = self._script.pop(0)
        if item is None:
            return None
        channel, payload, mutate = item
        for item_id, status in (mutate or {}).items():
            if status is None:
                self._table.statuses.pop(item_id, None)
            else:
                self._table.statuses[item_id] = status
        data = payload if isinstance(payload, (bytes, str)) else json.dumps(payload)
        if not self._text:
            channel = channel.encode()
            data = data if isinstance(data, bytes) else data.encode()
        return {"type": "message", "channel": channel, "data": data}

    async def unsubscribe(self, *channels: str) -> None:
        self.unsubscribed.extend(channels)

    async def close(self) -> None:
        self.closed = True


class FakeRedis:
    def __init__(self, pubsub: FakePubSub) -> None:
        self._pubsub = pubsub

    def pubsub(self) -> FakePubSub:
        return self._pubsub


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


def msg(item_id: str, event_type: str, mutate: dict[str, str | None] | None = None):
    return (f"session:{item_id}", {"type": event_type, "session_id": item_id}, mutate)


def make_stream(clock: Clock, table: StatusTable, ids, script=(), request=None, *, text=False, **overrides):
    pubsub = FakePubSub(clock, table, script, text=text)
    kwargs = {
        "redis": FakeRedis(pubsub),
        "channel_prefix": "session",
        "ids": ids,
        "fetch_statuses": table.fetch,
        "active_statuses": SESSION_ACTIVE_STATUSES,
        "refresh_on": REFRESH_ON,
        "max_wait_seconds": 30,
        "throttle_seconds": 0,
        **overrides,
    }
    gen = stream_status_changes(request or FakeRequest(), **kwargs)
    return gen, pubsub


async def collect(gen) -> list[tuple[str | None, dict[str, str]]]:
    return [(e.event, e.data["statuses"]) async for e in gen]


class TestSnapshot:
    async def test_first_event_is_every_requested_status(self, clock: Clock) -> None:
        table = StatusTable({"a": "running", "b": "pending", "c": "completed"})
        gen, _ = make_stream(clock, table, ["a", "b", "c"], max_wait_seconds=2)
        events = await collect(gen)
        assert events[0] == (STATUS_UPDATE_EVENT, {"a": "running", "b": "pending", "c": "completed"})

    async def test_unknown_ids_are_absent_not_errors(self, clock: Clock) -> None:
        """A row deleted between the list fetch and the stream opening must
        not break the stream for the others."""
        table = StatusTable({"a": "running"})
        gen, _ = make_stream(clock, table, ["a", "gone"], max_wait_seconds=2)
        assert (await collect(gen))[0] == (STATUS_UPDATE_EVENT, {"a": "running"})

    async def test_all_terminal_snapshot_is_complete_and_ends(self, clock: Clock) -> None:
        """Nothing left to wait for, so say so and end. Without the
        `status_complete` name the client would treat the closed connection as
        an error and reconnect in a loop."""
        table = StatusTable({"a": "completed", "b": "failed"})
        gen, _ = make_stream(clock, table, ["a", "b"])
        assert await collect(gen) == [(STATUS_COMPLETE_EVENT, {"a": "completed", "b": "failed"})]
        assert table.calls == [["a", "b"]]

    async def test_no_known_ids_is_complete_and_ends(self, clock: Clock) -> None:
        gen, _ = make_stream(clock, StatusTable({}), ["gone"])
        assert await collect(gen) == [(STATUS_COMPLETE_EVENT, {})]

    async def test_duplicate_ids_subscribe_once(self, clock: Clock) -> None:
        table = StatusTable({"a": "completed"})
        gen, pubsub = make_stream(clock, table, ["a", "a"])
        await collect(gen)
        assert pubsub.subscribed == ["session:a"]
        assert table.calls == [["a"]]

    async def test_subscribes_before_reading_the_snapshot(self, clock: Clock) -> None:
        """A change landing between the snapshot query and the subscription
        would be lost for good; subscribing first means it arrives as a
        message instead."""
        order: list[str] = []
        table = StatusTable({"a": "completed"})
        pubsub = FakePubSub(clock, table)
        original_subscribe = pubsub.subscribe

        async def subscribe(*channels: str) -> None:
            order.append("subscribe")
            await original_subscribe(*channels)

        async def fetch(ids):
            order.append("fetch")
            return await table.fetch(ids)

        pubsub.subscribe = subscribe  # type: ignore[method-assign]
        gen = stream_status_changes(
            FakeRequest(),
            redis=FakeRedis(pubsub),
            channel_prefix="session",
            ids=["a"],
            fetch_statuses=fetch,
            active_statuses=SESSION_ACTIVE_STATUSES,
            refresh_on=REFRESH_ON,
        )
        await collect(gen)
        assert order == ["subscribe", "fetch"]


class TestUpdates:
    async def test_only_changed_ids_are_sent(self, clock: Clock) -> None:
        table = StatusTable({"a": "running", "b": "running"})
        script = [msg("a", "session_complete", {"a": "completed"})]
        gen, _ = make_stream(clock, table, ["a", "b"], script, max_wait_seconds=5)
        events = await collect(gen)
        assert events[1] == (STATUS_UPDATE_EVENT, {"a": "completed"})

    async def test_refetches_only_the_ids_that_signalled(self, clock: Clock) -> None:
        """One narrow query for the row that changed, not one for the whole
        page on every message."""
        table = StatusTable({"a": "running", "b": "running", "c": "running"})
        script = [msg("b", "session_complete", {"b": "failed"})]
        gen, _ = make_stream(clock, table, ["a", "b", "c"], script, max_wait_seconds=5)
        await collect(gen)
        assert table.calls == [["a", "b", "c"], ["b"]]

    async def test_last_active_id_finishing_completes_the_stream(self, clock: Clock) -> None:
        table = StatusTable({"a": "running", "b": "completed"})
        script = [msg("a", "session_complete", {"a": "failed"})]
        gen, _ = make_stream(clock, table, ["a", "b"], script)
        events = await collect(gen)
        assert events[-1] == (STATUS_COMPLETE_EVENT, {"a": "failed"})

    async def test_pending_to_running_is_a_change_but_not_completion(self, clock: Clock) -> None:
        table = StatusTable({"a": "pending"})
        script = [msg("a", "session_running", {"a": "running"})]
        gen, _ = make_stream(clock, table, ["a"], script, max_wait_seconds=5)
        events = await collect(gen)
        assert events[1] == (STATUS_UPDATE_EVENT, {"a": "running"})
        assert all(name == STATUS_UPDATE_EVENT for name, _ in events)

    async def test_pending_to_queued_refetches_and_updates(self, clock: Clock) -> None:
        """A session claimed by the orchestrator goes pending -> queued before
        any check starts; the list page must show that transition too."""
        table = StatusTable({"a": "pending"})
        script = [msg("a", "session_queued", {"a": "queued"})]
        gen, _ = make_stream(clock, table, ["a"], script, max_wait_seconds=5)
        events = await collect(gen)
        assert events[1] == (STATUS_UPDATE_EVENT, {"a": "queued"})
        assert table.calls == [["a"], ["a"]]

    async def test_per_target_noise_never_queries(self, clock: Clock) -> None:
        """A 500-target session publishes 500 target_update messages; none of
        them can change the session's own status, so none may cost a read."""
        table = StatusTable({"a": "running"})
        script = [msg("a", "target_update")] * 50 + [msg("a", "targets_queued")] * 5
        gen, _ = make_stream(clock, table, ["a"], script, max_wait_seconds=60)
        await collect(gen)
        assert table.calls == [["a"]]

    async def test_signal_with_unchanged_status_sends_nothing(self, clock: Clock) -> None:
        """The group channel's `group_updated` fires after *every* session
        finalizes, usually before the group itself has. Re-reading is right;
        telling the client nothing changed isn't news."""
        table = StatusTable({"a": "running"})
        script = [msg("a", "session_complete")]
        gen, _ = make_stream(clock, table, ["a"], script, max_wait_seconds=5)
        events = await collect(gen)
        assert len(events) == 1
        assert table.calls == [["a"], ["a"]]

    async def test_row_deleted_while_watching_ends_the_stream(self, clock: Clock) -> None:
        """A vanished row can never go terminal; waiting on it would hold the
        connection until the deadline."""
        table = StatusTable({"a": "running"})
        script = [msg("a", "session_complete", {"a": None})]  # None deletes the row
        gen, _ = make_stream(clock, table, ["a"], script)
        events = await collect(gen)
        assert events[-1] == (STATUS_COMPLETE_EVENT, {})

    async def test_ignores_messages_it_cannot_attribute(self, clock: Clock) -> None:
        """Malformed payloads, other channels and ids that are already
        terminal are skipped rather than raising mid-stream."""
        table = StatusTable({"a": "running", "done": "completed"})
        script = [
            ("session:a", b"not json", None),
            ("session:a", b"[1, 2]", None),
            ("session:other", {"type": "session_complete"}, None),
            msg("done", "session_complete"),
        ]
        gen, _ = make_stream(clock, table, ["a", "done"], script, max_wait_seconds=8)
        await collect(gen)
        assert table.calls == [["a", "done"]]

    async def test_str_channel_and_payload_are_accepted(self, clock: Clock) -> None:
        """redis-py yields bytes unless decode_responses is on; both must work."""
        table = StatusTable({"a": "running"})
        script = [msg("a", "session_complete", {"a": "completed"})]
        gen, _ = make_stream(clock, table, ["a"], script, text=True)
        assert (await collect(gen))[-1] == (STATUS_COMPLETE_EVENT, {"a": "completed"})


class TestThrottle:
    async def test_burst_across_rows_is_one_batched_query(self, clock: Clock) -> None:
        """Rows finishing together (one group run's sessions) are refreshed in
        a single query per throttle window, not one query each."""
        table = StatusTable({"a": "running", "b": "running"})
        script = [
            msg("a", "session_complete", {"a": "completed"}),
            msg("b", "session_complete", {"b": "completed"}),
        ]
        # Each fake poll advances the clock 1s, so a 2.5s window spans both messages.
        gen, _ = make_stream(clock, table, ["a", "b"], script, throttle_seconds=2.5)
        events = await collect(gen)
        assert table.calls == [["a", "b"], ["a", "b"]]
        assert events[-1] == (STATUS_COMPLETE_EVENT, {"a": "completed", "b": "completed"})

    async def test_deferred_refresh_still_happens_without_further_messages(self, clock: Clock) -> None:
        """A throttled change must not wait for another message to flush it."""
        table = StatusTable({"a": "running"})
        script = [msg("a", "session_complete", {"a": "completed"})]
        gen, _ = make_stream(clock, table, ["a"], script, throttle_seconds=3)
        assert (await collect(gen))[-1] == (STATUS_COMPLETE_EVENT, {"a": "completed"})


class TestLifetime:
    async def test_ends_at_the_deadline_without_a_complete_event(self, clock: Clock) -> None:
        """Ending without `status_complete` is the signal for the client to
        reconnect and take a fresh snapshot -- which is also how it picks up
        changes nothing published (the stale-session sweeper)."""
        table = StatusTable({"a": "running"})
        gen, pubsub = make_stream(clock, table, ["a"], max_wait_seconds=5)
        events = await collect(gen)
        assert [name for name, _ in events] == [STATUS_UPDATE_EVENT]
        assert pubsub.closed

    async def test_client_disconnect_ends_the_stream(self, clock: Clock) -> None:
        table = StatusTable({"a": "running"})
        request = FakeRequest()
        request.disconnected = True
        gen, pubsub = make_stream(clock, table, ["a"], request=request)
        assert [name for name, _ in await collect(gen)] == [STATUS_UPDATE_EVENT]
        assert pubsub.closed

    async def test_subscription_released_when_the_generator_is_closed_early(self, clock: Clock) -> None:
        """The route wraps this in aclosing() so a dropped client frees the
        Redis subscription immediately instead of at garbage collection."""
        table = StatusTable({"a": "running", "b": "running"})
        gen, pubsub = make_stream(clock, table, ["a", "b"])
        await gen.__anext__()
        await gen.aclose()
        assert pubsub.unsubscribed == ["session:a", "session:b"]
        assert pubsub.closed

    async def test_subscription_released_on_normal_completion(self, clock: Clock) -> None:
        gen, pubsub = make_stream(clock, StatusTable({"a": "completed"}), ["a"])
        await collect(gen)
        assert pubsub.unsubscribed == ["session:a"]
        assert pubsub.closed

    async def test_fetch_error_still_releases_the_subscription(self, clock: Clock) -> None:
        table = StatusTable({"a": "running"})

        async def boom(ids):
            raise RuntimeError("db down")

        gen, pubsub = make_stream(clock, table, ["a"], fetch_statuses=boom)
        with pytest.raises(RuntimeError):
            await collect(gen)
        assert pubsub.closed

    async def test_group_activity_is_running_only(self, clock: Clock) -> None:
        """A group is `pending` from creation until its first run, possibly
        forever. Treating that as active would hold a stream open for every
        never-run group on the page."""
        table = StatusTable({"g": "pending"})
        gen, _ = make_stream(clock, table, ["g"], channel_prefix="group", active_statuses=GROUP_ACTIVE_STATUSES)
        assert await collect(gen) == [(STATUS_COMPLETE_EVENT, {"g": "pending"})]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def app_client() -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(sessions.router, prefix="/api")
    app.include_router(groups.router, prefix="/api")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def parse_sse(body: str) -> list[tuple[str, dict]]:
    events = []
    for block in body.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(":"))
        if "event" in fields:
            events.append((fields["event"], json.loads(fields["data"])))
    return events


class TestRoutes:
    async def test_status_event_allowlist_is_pinned(self) -> None:
        """Only events that change a session's own status may trigger a refetch.
        Adding per-target events (target_started, targets_queued, target_update)
        here would turn every target update into a DB read on the multiplexed
        list stream, so pin the exact set."""
        assert frozenset({"session_queued", "session_running", "session_complete"}) == sessions._SESSION_STATUS_EVENTS
        assert "target_started" not in sessions._SESSION_STATUS_EVENTS

    @pytest.mark.parametrize("base", ["/api/sessions", "/api/groups"])
    @pytest.mark.parametrize(
        "query",
        [
            "",  # ids is required
            "?ids=",  # empty id fails the identifier pattern
            "?ids=a/b",  # charset is the same as every other identifier input
            "?ids=a%20b",
            "?" + "&".join(f"ids=id{i}" for i in range(101)),  # list endpoints cap per_page at 100
        ],
    )
    async def test_invalid_ids_are_rejected_before_streaming(self, base: str, query: str) -> None:
        """Validation must 422 up front: once the SSE response headers are
        sent, the status can no longer change."""
        async with app_client() as c:
            resp = await c.get(f"{base}/stream/status{query}")
        assert resp.status_code == 422

    async def test_sessions_route_is_not_swallowed_by_the_id_route(self) -> None:
        """`/sessions/stream/status` must reach the status stream rather than
        being parsed as `/{session_id}/<something>`; a missing `ids` 422s from
        *our* route, whereas a miss would 404/405 or hit the DB."""
        async with app_client() as c:
            resp = await c.get("/api/sessions/stream/status")
        assert resp.status_code == 422
        assert any(err["loc"][-1] == "ids" for err in resp.json()["detail"])

    async def test_sessions_end_to_end(self, clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
        table = StatusTable({"s1": "completed", "s2": "failed"})
        pubsub = FakePubSub(clock, table)
        monkeypatch.setattr(sessions, "queue", SimpleNamespace(redis=FakeRedis(pubsub)))
        monkeypatch.setattr(sessions, "_fetch_session_statuses", table.fetch)

        async with app_client() as c:
            resp = await c.get("/api/sessions/stream/status?ids=s1&ids=s2")

        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert parse_sse(resp.text) == [(STATUS_COMPLETE_EVENT, {"statuses": {"s1": "completed", "s2": "failed"}})]
        assert pubsub.subscribed == ["session:s1", "session:s2"]

    async def test_groups_end_to_end(self, clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
        table = StatusTable({"g1": "completed"})
        pubsub = FakePubSub(clock, table)
        monkeypatch.setattr(groups, "queue", SimpleNamespace(redis=FakeRedis(pubsub)))
        monkeypatch.setattr(groups, "_fetch_group_statuses", table.fetch)

        async with app_client() as c:
            resp = await c.get("/api/groups/stream/status?ids=g1")

        assert resp.status_code == 200
        assert parse_sse(resp.text) == [(STATUS_COMPLETE_EVENT, {"statuses": {"g1": "completed"}})]
        assert pubsub.subscribed == ["group:g1"]
