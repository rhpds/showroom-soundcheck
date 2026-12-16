"""Tests for the keyed-group / run / summary API (QA3 via Soundcheck).

Four routes, all reachable by developer keys through the gateway:

    PUT  /api/groups/by-key/{external_key}   create or reconcile a group
    POST /api/groups/{group_id}/runs         start a run over some or all sources
    GET  /api/groups/{group_id}/summary      per-source verdict of the newest sessions
    GET  /api/groups/summaries               the same for several keyed groups

plus the priority checks queue that ``priority="high"`` selects.

Follows test_session_detail_payload.py (a bare FastAPI app around the real
router, the service layer patched in place of a database) for the routes, and
test_stale_session_sweep.py (scripted fake sessions, compiled SQL) for the
service functions. The SQL itself -- DISTINCT ON, the backfill, the advisory
lock -- was also run against a real Postgres; see the PR description.
"""

import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI, Request
from sqlalchemy.dialects import postgresql

from soundcheck import worker
from soundcheck.database import get_db
from soundcheck.models import CheckSession, GroupRun, SessionGroup
from soundcheck.routes import groups
from soundcheck.schemas import GroupSummary
from soundcheck.services import session_service
from soundcheck.tasks import orchestration

NOW = datetime(2026, 12, 14, 3, 0, 0, tzinfo=UTC)


def ago(**kw: float) -> datetime:
    return NOW - timedelta(**kw)


def compiled_sql(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def make_group(**kw) -> SessionGroup:
    defaults = dict(
        id=1,
        group_id="g1",
        external_key="win-1",
        name="Window 1",
        babylon_cluster="",
        source_guids=[],
        source_workshop_guids=["ws-a", "ws-b"],
        source_resource_pools=[],
        member_metadata={},
        status="pending",
        created_at=NOW,
    )
    defaults.update(kw)
    return SessionGroup(**defaults)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _Result:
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


class _Db:
    """Returns one scripted result per ``execute``, in call order."""

    def __init__(self, results: list[_Result] | None = None) -> None:
        self._results = list(results or [])
        self.executed: list = []
        self.added: list = []
        self.commits = 0
        self.flushes = 0
        self.refreshed: list = []

    async def execute(self, statement, params=None):
        self.executed.append(statement)
        return self._results.pop(0) if self._results else _Result()

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushes += 1

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj) -> None:
        self.refreshed.append(obj)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Factory:
    def __init__(self, db: _Db) -> None:
        self.db = db

    def __call__(self):
        return self.db


class _Queue:
    def __init__(self, fail: bool = False) -> None:
        self.jobs: list[dict] = []
        self.published: list[tuple[str, str]] = []
        self.fail = fail
        self.redis = SimpleNamespace(publish=self._publish)

    async def _publish(self, channel: str, payload: str) -> None:
        self.published.append((channel, payload))

    async def enqueue(self, name: str, **kwargs) -> None:
        if self.fail:
            raise ConnectionError("redis down")
        self.jobs.append({"name": name, **kwargs})


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> _Queue:
    q = _Queue()
    monkeypatch.setattr(groups, "queue", q)

    async def syncing(_redis, _gid) -> None:
        q.jobs.append({"name": "mark_metadata_syncing", "group_id": _gid})

    monkeypatch.setattr(groups, "mark_metadata_syncing", syncing)
    return q


def app_with(db: _Db) -> FastAPI:
    app = FastAPI()

    @app.middleware("http")
    async def request_id(request: Request, call_next):  # mirrors main.py, which routes rely on
        request.state.request_id = "req-1"
        return await call_next(request)

    app.include_router(groups.router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: db
    return app


def client(db: _Db | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app_with(db or _Db())), base_url="http://test")


UPSERT_BODY = {"name": "Window 1", "workshop_guids": ["ws-a", "ws-b"]}


class TestUpsertRoute:
    @pytest.fixture
    def upsert(self, monkeypatch: pytest.MonkeyPatch) -> dict:
        seen: dict = {"result": (make_group(), True, True)}

        async def fake(db, **kwargs):
            seen["kwargs"] = kwargs
            return seen["result"]

        monkeypatch.setattr(session_service, "upsert_group_by_key", fake)
        return seen

    async def test_created_is_201_and_syncs_metadata(self, upsert: dict, queue: _Queue) -> None:
        async with client() as c:
            resp = await c.put("/api/groups/by-key/win-1", json=UPSERT_BODY)
        assert resp.status_code == 201
        assert resp.json() == {
            "group_id": "g1",
            "external_key": "win-1",
            "name": "Window 1",
            "created": True,
            "sources_changed": True,
            "source_count": 2,
        }
        assert upsert["kwargs"]["external_key"] == "win-1"
        assert [j["name"] for j in queue.jobs] == ["mark_metadata_syncing", "sync_metadata"]

    async def test_unchanged_repeat_is_200_and_does_no_work(self, upsert: dict, queue: _Queue) -> None:
        """Idempotent: the same body again must not enqueue a metadata sync,
        or a poller re-asserting its group every few seconds would flood the queue."""
        upsert["result"] = (make_group(), False, False)
        async with client() as c:
            resp = await c.put("/api/groups/by-key/win-1", json=UPSERT_BODY)
        assert resp.status_code == 200
        assert resp.json()["created"] is False
        assert queue.jobs == []

    async def test_changed_sources_on_existing_group_resync(self, upsert: dict, queue: _Queue) -> None:
        upsert["result"] = (make_group(), False, True)
        async with client() as c:
            resp = await c.put("/api/groups/by-key/win-1", json=UPSERT_BODY)
        assert resp.status_code == 200
        assert [j["name"] for j in queue.jobs] == ["mark_metadata_syncing", "sync_metadata"]

    @pytest.mark.parametrize(
        "body",
        [
            {"name": "  ", "workshop_guids": ["a"]},
            {"name": "W"},
            {"name": "W", "guids": [], "workshop_guids": [], "resource_pools": []},
            {"workshop_guids": ["a"]},
            {"name": "W", "workshop_guids": ["has space"]},
        ],
    )
    async def test_invalid_bodies_are_422(self, upsert: dict, queue: _Queue, body: dict) -> None:
        async with client() as c:
            resp = await c.put("/api/groups/by-key/win-1", json=body)
        assert resp.status_code == 422
        assert "kwargs" not in upsert

    @pytest.mark.parametrize("key", ["has:colon", "has space", "a" * 256])
    async def test_key_must_be_a_slug(self, upsert: dict, queue: _Queue, key: str) -> None:
        """Keys go in a URL path and a unique index. A colon is rejected so a
        caller can never produce one that collides with an internal key format."""
        async with client() as c:
            resp = await c.put(f"/api/groups/by-key/{key}", json=UPSERT_BODY)
        assert resp.status_code == 422

    async def test_auto_cluster_is_normalised_to_empty(self, upsert: dict, queue: _Queue) -> None:
        async with client() as c:
            await c.put("/api/groups/by-key/win-1", json={**UPSERT_BODY, "babylon_cluster": "(auto)"})
        assert upsert["kwargs"]["babylon_cluster"] == ""

    async def test_source_lists_are_capped_at_100(self, upsert: dict, queue: _Queue) -> None:
        async with client() as c:
            resp = await c.put(
                "/api/groups/by-key/win-1", json={"name": "W", "workshop_guids": [f"w{i}" for i in range(101)]}
            )
        assert resp.status_code == 422


class TestSummaryRoutes:
    def summary(self, key: str = "win-1") -> GroupSummary:
        return GroupSummary(
            group_id="g1", external_key=key, name="Window 1", terminal=True, latest_run=None, sources=[]
        )

    async def test_summary_404_for_unknown_group(self, queue: _Queue) -> None:
        async with client(_Db([_Result(rows=[])])) as c:
            resp = await c.get("/api/groups/nope/summary")
        assert resp.status_code == 404

    async def test_summary_returns_the_service_payload(self, queue: _Queue, monkeypatch: pytest.MonkeyPatch) -> None:
        async def fake(db, grps):
            assert [g.group_id for g in grps] == ["g1"]
            return [self.summary()]

        monkeypatch.setattr(session_service, "fetch_group_summaries", fake)
        async with client(_Db([_Result(rows=[make_group()])])) as c:
            resp = await c.get("/api/groups/g1/summary")
        assert resp.status_code == 200
        assert resp.json()["external_key"] == "win-1"

    async def test_summaries_is_not_swallowed_by_the_group_id_route(
        self, queue: _Queue, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`GET /groups/summaries` must reach the batch route. Registered after
        `/{group_id}` it would be read as group id "summaries" and 404 with
        "Group not found" -- a failure that only shows up at request time."""

        async def fake(db, grps):
            return [self.summary(g.external_key) for g in grps]

        monkeypatch.setattr(session_service, "fetch_group_summaries", fake)
        db = _Db([_Result(rows=[make_group(), make_group(group_id="g2", external_key="win-2")])])
        async with client(db) as c:
            resp = await c.get("/api/groups/summaries", params=[("external_keys", "win-1"), ("external_keys", "win-2")])
        assert resp.status_code == 200
        body = resp.json()
        assert [s["external_key"] for s in body["summaries"]] == ["win-1", "win-2"]
        assert body["not_found"] == []

    def test_route_order(self) -> None:
        paths = [(r.path, sorted(r.methods)) for r in groups.router.routes if hasattr(r, "methods")]
        order = [p for p, m in paths if "GET" in m]
        assert order.index("/groups/summaries") < order.index("/groups/{group_id}")

    async def test_unknown_keys_are_reported_not_fatal(self, queue: _Queue, monkeypatch: pytest.MonkeyPatch) -> None:
        async def fake(db, grps):
            return [self.summary(g.external_key) for g in grps]

        monkeypatch.setattr(session_service, "fetch_group_summaries", fake)
        async with client(_Db([_Result(rows=[make_group()])])) as c:
            resp = await c.get("/api/groups/summaries", params=[("external_keys", "win-1"), ("external_keys", "gone")])
        body = resp.json()
        assert [s["external_key"] for s in body["summaries"]] == ["win-1"]
        assert body["not_found"] == ["gone"]

    async def test_summaries_requires_keys(self, queue: _Queue) -> None:
        async with client() as c:
            assert (await c.get("/api/groups/summaries")).status_code == 422

    async def test_summaries_caps_keys_at_100(self, queue: _Queue) -> None:
        async with client() as c:
            resp = await c.get("/api/groups/summaries", params=[("external_keys", f"k{i}") for i in range(101)])
        assert resp.status_code == 422


class TestRunRoute:
    @pytest.fixture
    def run(self, queue: _Queue, monkeypatch: pytest.MonkeyPatch) -> dict:
        seen: dict = {}

        async def fake(factory, group_id, sources=None):
            seen["sources"] = sources
            return "run-1", [f"s{i}" for i, _ in enumerate(sources)]

        monkeypatch.setattr(session_service, "create_run_sessions", fake)
        return seen

    def db(self, grp: SessionGroup | None = None) -> _Db:
        return _Db([_Result(rows=[grp] if grp else [make_group()])])

    async def test_runs_every_source_when_none_given(self, run: dict, queue: _Queue) -> None:
        async with client(self.db()) as c:
            resp = await c.post("/api/groups/g1/runs", json={})
        assert resp.status_code == 202
        assert resp.json() == {"run_id": "run-1", "group_id": "g1", "session_count": 2, "priority": "normal"}
        assert run["sources"] == [("workshop_guid", "ws-a"), ("workshop_guid", "ws-b")]

    async def test_one_orchestration_job_per_session_with_priority(self, run: dict, queue: _Queue) -> None:
        async with client(self.db()) as c:
            await c.post(
                "/api/groups/g1/runs",
                json={"sources": [{"source_type": "workshop_guid", "source_value": "ws-a"}], "priority": "high"},
            )
        assert queue.jobs == [
            {
                "name": "run_session_checks",
                "session_id": "s0",
                "request_id": "req-1",
                "run_priority": "high",
                "timeout": 900,
            }
        ]
        assert run["sources"] == [("workshop_guid", "ws-a")]

    async def test_announces_run_started_to_open_streams(self, run: dict, queue: _Queue) -> None:
        async with client(self.db()) as c:
            await c.post("/api/groups/g1/runs", json={})
        assert queue.published and queue.published[0][0] == "group:g1"
        assert '"run_started"' in queue.published[0][1]

    async def test_poll_hints_are_returned(self, run: dict, queue: _Queue) -> None:
        async with client(self.db()) as c:
            resp = await c.post("/api/groups/g1/runs", json={})
        assert resp.headers["Location"] == "/api/groups/g1/summary"
        assert resp.headers["Retry-After"] == "3"

    async def test_empty_sources_list_is_rejected_not_read_as_all(self, run: dict, queue: _Queue) -> None:
        """A caller whose selection came out empty must not start a window-sized run."""
        async with client(self.db()) as c:
            resp = await c.post("/api/groups/g1/runs", json={"sources": []})
        assert resp.status_code == 422
        assert "sources" not in run
        assert queue.jobs == []

    async def test_source_outside_the_group_is_rejected(self, run: dict, queue: _Queue) -> None:
        async with client(self.db()) as c:
            resp = await c.post(
                "/api/groups/g1/runs",
                json={"sources": [{"source_type": "workshop_guid", "source_value": "other"}]},
            )
        assert resp.status_code == 422
        assert "workshop_guid:other" in resp.json()["detail"]
        assert queue.jobs == []

    async def test_duplicate_sources_run_once(self, run: dict, queue: _Queue) -> None:
        src = {"source_type": "workshop_guid", "source_value": "ws-a"}
        async with client(self.db()) as c:
            resp = await c.post("/api/groups/g1/runs", json={"sources": [src, src]})
        assert resp.json()["session_count"] == 1

    async def test_group_without_sources_is_rejected(self, run: dict, queue: _Queue) -> None:
        async with client(self.db(make_group(source_workshop_guids=[]))) as c:
            resp = await c.post("/api/groups/g1/runs", json={})
        assert resp.status_code == 422

    async def test_unknown_group_is_404(self, run: dict, queue: _Queue) -> None:
        async with client(_Db([_Result(rows=[])])) as c:
            assert (await c.post("/api/groups/nope/runs", json={})).status_code == 404

    @pytest.mark.parametrize(
        "body", [{"priority": "urgent"}, {"sources": [{"source_type": "bogus", "source_value": "x"}]}]
    )
    async def test_invalid_body_is_422(self, run: dict, queue: _Queue, body: dict) -> None:
        async with client(self.db()) as c:
            assert (await c.post("/api/groups/g1/runs", json=body)).status_code == 422

    async def test_no_active_run_guard(self, run: dict, queue: _Queue) -> None:
        """Deliberate (QA3 plan section 6.1): the guard lives in the caller. A
        second POST while a run is active creates a second run."""
        grp = make_group(status="running")
        async with client(_Db([_Result(rows=[grp]), _Result(rows=[grp])])) as c:
            assert (await c.post("/api/groups/g1/runs", json={})).status_code == 202
            assert (await c.post("/api/groups/g1/runs", json={})).status_code == 202

    async def test_queue_failure_is_503_and_names_the_backstop(self, run: dict, queue: _Queue) -> None:
        queue.fail = True
        async with client(self.db()) as c:
            resp = await c.post("/api/groups/g1/runs", json={})
        assert resp.status_code == 503
        assert "sweep" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Service: keyed upsert
# ---------------------------------------------------------------------------


def _lock_params(db: _Db) -> str:
    return compiled_sql(db.executed[0])


class TestUpsertGroupByKey:
    async def test_takes_the_advisory_lock_first(self) -> None:
        """Without it two concurrent first calls for one key both miss the SELECT
        and one dies on the unique index."""
        db = _Db([_Result(), _Result(rows=[])])
        await session_service.upsert_group_by_key(
            db, external_key="win-1", name="W", guids=[], workshop_guids=["a"], resource_pools=[]
        )
        assert "pg_advisory_xact_lock" in str(db.executed[0])

    async def test_creates_with_the_key_and_a_content_hash(self) -> None:
        db = _Db([_Result(), _Result(rows=[])])
        grp, created, changed = await session_service.upsert_group_by_key(
            db, external_key="win-1", name=" W ", guids=[], workshop_guids=["a", "b", "a", " "], resource_pools=[]
        )
        assert (created, changed) == (True, True)
        assert grp.external_key == "win-1"
        assert grp.name == "W"
        assert grp.source_workshop_guids == ["a", "b"]
        assert grp.content_hash
        assert db.commits == 1

    async def test_identical_repeat_writes_nothing(self) -> None:
        existing = make_group(source_workshop_guids=["a", "b"])
        db = _Db([_Result(), _Result(rows=[existing])])
        grp, created, changed = await session_service.upsert_group_by_key(
            db, external_key="win-1", name="Window 1", guids=[], workshop_guids=["a", "b"], resource_pools=[]
        )
        assert (created, changed) == (False, False)
        assert db.commits == 0

    async def test_reordered_sources_are_not_a_change(self) -> None:
        existing = make_group(source_workshop_guids=["a", "b"])
        db = _Db([_Result(), _Result(rows=[existing])])
        _grp, _created, changed = await session_service.upsert_group_by_key(
            db, external_key="win-1", name="Window 1", guids=[], workshop_guids=["b", "a"], resource_pools=[]
        )
        assert changed is False
        assert db.commits == 0

    async def test_reconcile_replaces_sources_prunes_metadata_and_refreshes_the_hash(self) -> None:
        existing = make_group(
            source_workshop_guids=["a", "b"],
            member_metadata={"workshop_guid:a": {"x": 1}, "workshop_guid:b": {"x": 2}},
            content_hash="stale",
        )
        db = _Db([_Result(), _Result(rows=[existing])])
        grp, created, changed = await session_service.upsert_group_by_key(
            db, external_key="win-1", name="Window 1", guids=[], workshop_guids=["a", "c"], resource_pools=["p"]
        )
        assert (created, changed) == (False, True)
        assert grp.source_workshop_guids == ["a", "c"]
        assert grp.source_resource_pools == ["p"]
        assert grp.member_metadata == {"workshop_guid:a": {"x": 1}}
        assert grp.content_hash != "stale"
        assert db.commits == 1

    async def test_rename_alone_commits_but_does_not_resync(self) -> None:
        existing = make_group(source_workshop_guids=["a"], content_hash="stale")
        db = _Db([_Result(), _Result(rows=[existing])])
        grp, _created, changed = await session_service.upsert_group_by_key(
            db, external_key="win-1", name="Renamed", guids=[], workshop_guids=["a"], resource_pools=[]
        )
        assert changed is False
        assert grp.name == "Renamed"
        assert grp.content_hash != "stale"
        assert db.commits == 1

    async def test_cluster_change_counts_as_a_source_change(self) -> None:
        existing = make_group(source_workshop_guids=["a"], babylon_cluster="c1")
        db = _Db([_Result(), _Result(rows=[existing])])
        _g, _c, changed = await session_service.upsert_group_by_key(
            db,
            external_key="win-1",
            name="Window 1",
            guids=[],
            workshop_guids=["a"],
            resource_pools=[],
            babylon_cluster="c2",
        )
        assert changed is True

    async def test_looks_up_by_key_only(self) -> None:
        """It must never match a UI group by content, or a PUT could edit a group
        a person made by hand."""
        db = _Db([_Result(), _Result(rows=[])])
        await session_service.upsert_group_by_key(
            db, external_key="win-1", name="W", guids=[], workshop_guids=["a"], resource_pools=[]
        )
        sql = compiled_sql(db.executed[1])
        where = sql.split("WHERE", 1)[1]
        assert where.strip() == "session_groups.external_key = 'win-1'"


# ---------------------------------------------------------------------------
# Service: creating a run
# ---------------------------------------------------------------------------


class TestCreateRunSessions:
    async def test_one_transaction_with_a_session_per_source(self) -> None:
        grp = make_group(source_guids=["rc1"], source_workshop_guids=["ws-a"], source_resource_pools=["p1"])
        db = _Db([_Result(rows=[grp])])
        run_id, sids = await session_service.create_run_sessions(_Factory(db), "g1")
        assert run_id and len(sids) == 3
        assert db.commits == 1, "a run is atomic: every session or none"
        assert grp.status == "running"

        runs = [o for o in db.added if isinstance(o, GroupRun)]
        sessions = [o for o in db.added if isinstance(o, CheckSession)]
        assert [r.run_id for r in runs] == [run_id] and runs[0].status == "running"
        assert {(s.source_type, s.source_value, s.name) for s in sessions} == {
            ("rc_guid", "rc1", "RC: rc1"),
            ("workshop_guid", "ws-a", "Workshop: ws-a"),
            ("pool", "p1", "Pool: p1"),
        }
        assert all(s.group_run_id == run_id and s.group_id == "g1" and s.status == "pending" for s in sessions)

    async def test_the_run_is_flushed_before_its_sessions_reference_it(self) -> None:
        db = _Db([_Result(rows=[make_group()])])
        await session_service.create_run_sessions(_Factory(db), "g1")
        assert db.flushes >= 1
        assert isinstance(db.added[1], GroupRun) or any(isinstance(o, GroupRun) for o in db.added[:2])

    async def test_explicit_sources_run_only_those(self) -> None:
        db = _Db([_Result(rows=[make_group()])])
        _run, sids = await session_service.create_run_sessions(_Factory(db), "g1", [("workshop_guid", "ws-b")])
        sessions = [o for o in db.added if isinstance(o, CheckSession)]
        assert len(sids) == 1 and sessions[0].source_value == "ws-b"
        assert sessions[0].source_workshop_guids == ["ws-b"]
        assert sessions[0].source_guids == [] and sessions[0].source_resource_pools == []

    async def test_unknown_group(self) -> None:
        db = _Db([_Result(rows=[])])
        assert await session_service.create_run_sessions(_Factory(db), "nope") == (None, [])
        assert db.commits == 0

    async def test_invalid_source_type_fails_before_anything_is_written(self) -> None:
        """The old helper committed an empty running GroupRun and *then* gave up."""
        db = _Db([_Result(rows=[make_group()])])
        with pytest.raises(ValueError, match="bogus"):
            await session_service.create_run_sessions(_Factory(db), "g1", [("bogus", "x")])
        assert db.added == [] and db.commits == 0

    async def test_create_session_without_commit_only_flushes(self) -> None:
        db = _Db()
        await session_service.create_session(db, name="n", urls=[], guids=[], commit=False)
        assert (db.commits, db.flushes) == (0, 1)
        await session_service.create_session(db, name="n", urls=[], guids=[])
        assert db.commits == 1


class TestOrchestrationHelpersDelegate:
    async def test_group_helper_runs_all_sources(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list = []

        async def fake(factory, group_id, sources=None):
            calls.append((group_id, sources))
            return "r", ["s"]

        monkeypatch.setattr(orchestration, "create_run_sessions", fake)
        assert await orchestration._create_group_sessions(object(), "g1") == ("r", ["s"])
        assert calls == [("g1", None)]

    async def test_single_source_helper_passes_the_one_source(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list = []

        async def fake(factory, group_id, sources=None):
            calls.append(sources)
            return "r", ["s1"]

        monkeypatch.setattr(orchestration, "create_run_sessions", fake)
        assert await orchestration._create_single_source_session(object(), "g1", "pool", "p") == ("r", "s1")
        assert calls == [[("pool", "p")]]

    async def test_single_source_helper_rejects_an_unknown_type_without_a_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def boom(*a, **k):
            raise AssertionError("must not create a run")

        monkeypatch.setattr(orchestration, "create_run_sessions", boom)
        assert await orchestration._create_single_source_session(object(), "g1", "bogus", "x") == (None, None)


# ---------------------------------------------------------------------------
# Service: summaries
# ---------------------------------------------------------------------------


def _newest(source_type: str, value: str, sid: str, status: str, reason: str | None = None, run: str = "r1", **kw):
    return SimpleNamespace(
        group_id=kw.get("group_id", "g1"),
        source_type=source_type,
        source_value=value,
        session_id=sid,
        group_run_id=run,
        status=status,
        reason=reason,
        created_at=kw.get("created_at", ago(minutes=5)),
        completed_at=kw.get("completed_at"),
    )


def _run_row(run_id: str = "r1", status: str = "running", group_id: str = "g1"):
    return SimpleNamespace(
        group_id=group_id, run_id=run_id, status=status, created_at=ago(minutes=5), completed_at=None
    )


class TestFetchGroupSummaries:
    async def test_no_groups_runs_no_queries(self) -> None:
        db = _Db()
        assert await session_service.fetch_group_summaries(db, []) == []
        assert db.executed == []

    async def test_per_source_verdicts_counts_and_timestamps(self) -> None:
        grp = make_group(source_workshop_guids=["ws-a", "ws-b", "ws-c"])
        db = _Db(
            [
                _Result(
                    rows=[
                        _newest("workshop_guid", "ws-a", "sa", "completed", "ok", completed_at=ago(minutes=1)),
                        _newest("workshop_guid", "ws-b", "sb", "running"),
                    ]
                ),
                _Result(
                    rows=[
                        ("sa", "healthy", 3, ago(minutes=4), ago(minutes=1)),
                        ("sb", "healthy", 1, ago(minutes=3), ago(seconds=40)),
                        ("sb", "running", 2, ago(minutes=2), ago(minutes=2)),
                        ("sb", "queued", 4, None, None),
                    ]
                ),
                _Result(rows=[_run_row()]),
            ]
        )
        (s,) = await session_service.fetch_group_summaries(db, [grp])
        a, b, c = s.sources

        assert (a.status, a.reason, a.terminal, a.total) == ("completed", "ok", True, 3)
        assert a.counts.healthy == 3 and a.completed_at == ago(minutes=1)

        assert (b.status, b.terminal, b.total) == ("running", False, 7)
        assert (b.counts.healthy, b.counts.running, b.counts.queued) == (1, 2, 4)
        assert b.started_at == ago(minutes=3), "first target start across status groups"
        assert b.last_progress_at == ago(seconds=40), "newest start or finish, as the sweep reads it"

        assert c.session_id is None and c.status is None and c.terminal is False and c.total == 0
        assert (c.created_at, c.started_at, c.last_progress_at) == (None, None, None)

        assert s.latest_run is not None and s.latest_run.run_id == "r1"
        assert s.external_key == "win-1"

    async def test_terminal_when_nothing_is_active_and_never_run_sources_do_not_hold_it_open(self) -> None:
        grp = make_group(source_workshop_guids=["ws-a", "ws-b"])
        db = _Db(
            [
                _Result(rows=[_newest("workshop_guid", "ws-a", "sa", "failed", "unhealthy")]),
                _Result(rows=[("sa", "unhealthy", 1, ago(minutes=2), ago(minutes=1))]),
                _Result(rows=[_run_row(status="failed")]),
            ]
        )
        (s,) = await session_service.fetch_group_summaries(db, [grp])
        assert s.terminal is True
        assert s.sources[1].session_id is None

    @pytest.mark.parametrize("status", ["pending", "queued", "running"])
    async def test_any_active_source_keeps_the_group_open(self, status: str) -> None:
        db = _Db(
            [
                _Result(rows=[_newest("workshop_guid", "ws-a", "sa", status)]),
                _Result(rows=[]),
                _Result(rows=[_run_row()]),
            ]
        )
        (s,) = await session_service.fetch_group_summaries(db, [make_group(source_workshop_guids=["ws-a"])])
        assert s.terminal is False

    async def test_session_with_no_targets_yet_has_empty_counts(self) -> None:
        """Between run creation and target resolution a session exists with no
        targets: it must read as pending with a zero total, not as an error."""
        db = _Db(
            [
                _Result(rows=[_newest("workshop_guid", "ws-a", "sa", "pending")]),
                _Result(rows=[]),
                _Result(rows=[_run_row()]),
            ]
        )
        (s,) = await session_service.fetch_group_summaries(db, [make_group(source_workshop_guids=["ws-a"])])
        src = s.sources[0]
        assert (src.status, src.total, src.started_at, src.last_progress_at) == ("pending", 0, None, None)

    async def test_a_removed_source_is_not_reported(self) -> None:
        """Past sessions of a source dropped from the group are history, not part
        of its current verdict."""
        db = _Db(
            [
                _Result(
                    rows=[
                        _newest("workshop_guid", "ws-a", "sa", "completed", "ok"),
                        _newest("workshop_guid", "gone", "sg", "failed", "unhealthy"),
                    ]
                ),
                _Result(rows=[]),
                _Result(rows=[_run_row()]),
            ]
        )
        (s,) = await session_service.fetch_group_summaries(db, [make_group(source_workshop_guids=["ws-a"])])
        assert [x.source_value for x in s.sources] == ["ws-a"]

    async def test_several_groups_share_four_queries_and_stay_separate(self) -> None:
        g1 = make_group(group_id="g1", external_key="k1", source_workshop_guids=["ws-a"])
        g2 = make_group(group_id="g2", external_key="k2", source_workshop_guids=["ws-a"])
        db = _Db(
            [
                _Result(
                    rows=[
                        _newest("workshop_guid", "ws-a", "s1", "completed", "ok", group_id="g1"),
                        _newest("workshop_guid", "ws-a", "s2", "failed", "unhealthy", group_id="g2"),
                    ]
                ),
                _Result(rows=[("s1", "healthy", 1, None, None), ("s2", "unhealthy", 1, None, None)]),
                _Result(rows=[_run_row("r1", group_id="g1"), _run_row("r2", "failed", group_id="g2")]),
            ]
        )
        s1, s2 = await session_service.fetch_group_summaries(db, [g1, g2])
        assert len(db.executed) == 3
        assert (s1.sources[0].session_id, s2.sources[0].session_id) == ("s1", "s2")
        assert (s1.latest_run.run_id, s2.latest_run.run_id) == ("r1", "r2")  # type: ignore[union-attr]

    async def test_group_never_run_has_no_latest_run(self) -> None:
        db = _Db([_Result(rows=[]), _Result(rows=[])])
        (s,) = await session_service.fetch_group_summaries(db, [make_group()])
        assert s.latest_run is None and s.terminal is True
        assert len(db.executed) == 2, "no sessions means no target query"

    async def test_sql_picks_the_newest_session_per_source_and_tallies_in_the_database(self) -> None:
        db = _Db(
            [
                _Result(rows=[_newest("workshop_guid", "ws-a", "sa", "running")]),
                _Result(rows=[]),
                _Result(rows=[]),
            ]
        )
        await session_service.fetch_group_summaries(db, [make_group()])
        newest, tally, latest_run = (compiled_sql(s) for s in db.executed)

        assert (
            "row_number() OVER (PARTITION BY sessions.group_id, sessions.source_type, sessions.source_value" in newest
        )
        assert "ORDER BY sessions.created_at DESC, sessions.id DESC" in newest
        assert "rn = 1" in newest
        assert "sessions.group_id IN ('g1')" in newest
        assert "sessions.source_type IS NOT NULL" in newest

        assert "GROUP BY session_targets.session_id, session_targets.status" in tally
        assert "min(session_targets.check_started_at)" in tally
        # Same expression _latest_target_activity gives the stale sweep.
        assert "max(greatest(session_targets.check_started_at, session_targets.check_completed_at))" in tally

        assert "row_number() OVER (PARTITION BY group_runs.group_id ORDER BY group_runs.created_at DESC" in latest_run
        assert "rn = 1" in latest_run


# ---------------------------------------------------------------------------
# Priority queue
# ---------------------------------------------------------------------------


class TestPriorityQueue:
    @pytest.fixture
    def fanout(self, monkeypatch: pytest.MonkeyPatch) -> dict:
        seen: dict = {}

        async def queued(_f, _sid) -> bool:
            return True

        async def resolve(_db, _sid) -> None:
            return None

        async def noop(*_a, **_k) -> None:
            return None

        async def enqueue(_f, _redis, queue, sid, *, request_id="") -> None:
            seen["queue"] = queue

        monkeypatch.setattr(orchestration, "mark_session_queued", queued)
        monkeypatch.setattr(orchestration, "resolve_session_targets", resolve)
        monkeypatch.setattr(orchestration, "publish_session_event", noop)
        monkeypatch.setattr(orchestration, "publish_group_event", noop)
        monkeypatch.setattr(orchestration, "_enqueue_target_checks", enqueue)
        return seen

    def ctx(self) -> dict:
        return {
            "session_factory": _Factory(_Db([_Result(rows=[SimpleNamespace(group_id="g1")])])),
            "redis": object(),
            "checks_queue": "normal-queue",
            "priority_checks_queue": "priority-queue",
        }

    async def test_normal_runs_use_the_normal_checks_queue(self, fanout: dict) -> None:
        await orchestration.run_session_checks(self.ctx(), session_id="s1")
        assert fanout["queue"] == "normal-queue"

    async def test_high_priority_uses_the_priority_queue(self, fanout: dict) -> None:
        await orchestration.run_session_checks(self.ctx(), session_id="s1", run_priority="high")
        assert fanout["queue"] == "priority-queue"

    def test_the_enqueue_kwarg_does_not_collide_with_a_saq_job_field(self) -> None:
        """Regression. The kwarg was once named `priority`, which is a field on
        saq.Job: enqueue() put the value on the job itself and never passed it to
        the task, so every "high" run silently used the normal queue. Fake queues
        cannot see this; only SAQ's own field list can."""
        from saq.job import Job

        assert "priority" in Job.__dataclass_fields__, "if SAQ drops this field the rename is merely harmless"
        params = inspect.signature(orchestration.run_session_checks).parameters
        task_kwargs = {n for n in params if n != "ctx"}
        assert not task_kwargs & set(Job.__dataclass_fields__), task_kwargs & set(Job.__dataclass_fields__)

    def test_it_is_a_separate_queue_drained_by_its_own_worker(self) -> None:
        """Same task, different queue: sharing the name would put priority jobs
        back in the FIFO they exist to skip."""
        assert worker.priority_checks_queue.name == "checks-priority"
        assert worker.checks_queue.name == "checks"
        assert worker.priority_check_settings["queue"] is worker.priority_checks_queue
        assert worker.priority_check_settings["functions"] == worker.check_settings["functions"]
        assert worker.priority_check_settings["concurrency"] >= 1

    def test_orchestration_worker_is_given_both_queues(self) -> None:
        """The startup hook also initialises Babylon clients, so read the wiring
        from source rather than run it. Without this key a `priority="high"` run
        raises KeyError in the worker and the session is failed."""
        src = inspect.getsource(worker._orchestration_startup)
        assert 'ctx["priority_checks_queue"] = priority_checks_queue' in src
        assert 'ctx["checks_queue"] = checks_queue' in src


# ---------------------------------------------------------------------------
# Schema / migration contract
# ---------------------------------------------------------------------------


class TestSchemaContract:
    def test_external_key_is_nullable_and_uniquely_indexed(self) -> None:
        table = SessionGroup.__table__  # type: ignore[attr-defined]
        col = table.c.external_key
        assert col.nullable is True
        assert any(i.unique and [c.name for c in i.columns] == ["external_key"] for i in table.indexes)

    def test_session_source_columns_and_index(self) -> None:
        table = CheckSession.__table__  # type: ignore[attr-defined]
        assert table.c.source_type.nullable and table.c.source_value.nullable
        idx = {i.name: [c.name for c in i.columns] for i in table.indexes}
        assert idx["ix_sessions_group_source"] == ["group_id", "source_type", "source_value", "created_at"]

    def test_migration_chain_has_a_single_head(self) -> None:
        """Two heads would make `alembic upgrade head` refuse to run in the
        container entrypoint."""
        cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
        cfg.set_main_option("script_location", str(Path(__file__).resolve().parent.parent / "alembic"))
        heads = ScriptDirectory.from_config(cfg).get_heads()
        assert heads == ["c9d0e1f2a3b4"]
