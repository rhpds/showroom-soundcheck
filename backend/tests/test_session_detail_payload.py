"""Tests for the slim session payload and the lazy per-target detail endpoint.

Why this exists: `GET /api/sessions/{id}` used to return every result's
`detail` (tabs, content pages, qa-automation log). For a 1,099-target session
that was 7 MB of an 8 MB response, and the SSE stream resent it on every
event, yet the UI only needs `detail` for the one target a user opens.

The contract these tests pin:
  * the default `GET /api/sessions/{id}` is unchanged (the developer gateway
    exposes it, and CI gates read it for failure reporting);
  * `?include_detail=false` and the SSE stream never carry `detail`, and the
    slim loaders don't even SELECT the column;
  * `GET /api/sessions/{id}/targets/{target_id}/results` returns the detail,
    and only for a target that belongs to that session.

That the new route is unreachable by developer API keys is pinned in
test_dev_api_gateway.py (TestPathScoping).

Follows test_status_stream.py: a bare FastAPI app around the real router, and
the service layer monkeypatched in place of a database.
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
from soundcheck.routes import sessions
from soundcheck.routes._serializers import result_to_public
from soundcheck.routes._sse import session_update_event
from soundcheck.services import session_service

NOW = datetime(2026, 12, 10, tzinfo=UTC)
DETAIL = {"tabs": [{"name": "Lab", "url": "https://x/lab"}], "qa_healthcheck": {"available": True, "log": "x" * 100}}


def make_result(rid: int = 1, target_id: int = 10, detail: dict | None = DETAIL) -> CheckResult:
    return CheckResult(
        id=rid,
        target_id=target_id,
        tier=1,
        is_healthy=True,
        status_code=200,
        response_time_ms=12,
        detail=detail,
        checked_at=NOW,
    )


def make_target(tid: int = 10, session_id: str = "s1") -> SessionTarget:
    return SessionTarget(id=tid, session_id=session_id, url="https://x/", status="healthy")


def make_session(session_id: str = "s1") -> CheckSession:
    return CheckSession(id=1, session_id=session_id, name="n", status="completed", created_at=NOW)


class DetailTripwire(SimpleNamespace):
    """A result whose `detail` raises, like a column deferred with raiseload."""

    @property
    def detail(self):
        raise AssertionError("detail was read on a slim result")


def tripwire_result(rid: int = 1, target_id: int = 10) -> DetailTripwire:
    return DetailTripwire(
        id=rid,
        target_id=target_id,
        tier=1,
        is_healthy=True,
        status_code=200,
        response_time_ms=12,
        error_message=None,
        checked_at=NOW,
    )


class TestSerializer:
    def test_default_includes_detail(self) -> None:
        assert result_to_public(make_result()).detail == DETAIL

    def test_slim_omits_detail(self) -> None:
        assert result_to_public(make_result(), with_detail=False).detail is None

    def test_slim_never_reads_the_column(self) -> None:
        """The slim loaders defer `detail` with raiseload=True, so merely
        reading it on such a row raises. The serializer must not."""
        r = tripwire_result()
        assert result_to_public(r, with_detail=False).detail is None  # type: ignore[arg-type]
        with pytest.raises(AssertionError):
            result_to_public(r)  # type: ignore[arg-type]


class TestLoaders:
    @staticmethod
    def _sql(with_detail: bool) -> str:
        stmt = session_service._results_select(with_detail=with_detail)
        return str(stmt.compile(dialect=postgresql.dialect()))

    def test_full_select_includes_detail(self) -> None:
        assert "check_results.detail" in self._sql(True)

    def test_slim_select_leaves_the_column_out_of_the_query(self) -> None:
        """Deferring (not just dropping at serialisation) is what stops
        Postgres reading and shipping the 7 MB."""
        sql = self._sql(False)
        assert "check_results.detail" not in sql
        assert "check_results.checked_at" in sql, "other columns must still load"


class RecordingDb:
    """Stands in for AsyncSession: returns scripted rows, keeps each statement."""

    def __init__(self, *row_sets: list) -> None:
        self.statements: list = []
        self._row_sets = list(row_sets)

    async def execute(self, stmt):
        self.statements.append(stmt)
        rows = self._row_sets.pop(0)
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: list(rows), first=lambda: rows[0] if rows else None)
        )

    def compiled(self, index: int):
        return self.statements[index].compile(dialect=postgresql.dialect())


class TestFetchTargetResults:
    """The lazy route's only authorisation is that the target belongs to the
    session in the URL, and that lives in this SQL, not in the route."""

    async def test_target_lookup_is_scoped_to_the_session(self) -> None:
        db = RecordingDb([make_target()], [make_result()])
        await session_service.fetch_target_results(db, "s1", 10)
        q = db.compiled(0)
        assert "session_targets.session_id =" in str(q)
        assert "session_targets.id =" in str(q)
        assert q.params["session_id_1"] == "s1"
        assert q.params["id_1"] == 10

    async def test_a_target_outside_the_session_reads_no_results(self) -> None:
        db = RecordingDb([])
        assert await session_service.fetch_target_results(db, "other", 10) is None
        assert len(db.statements) == 1, "results must not be queried for a target that failed the scope check"

    async def test_results_include_detail_newest_first(self) -> None:
        db = RecordingDb([make_target()], [make_result()])
        await session_service.fetch_target_results(db, "s1", 10)
        q = db.compiled(1)
        assert "check_results.detail" in str(q)
        assert q.params["target_id_1"] == 10
        assert "ORDER BY check_results.checked_at DESC" in str(q)


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict]]:
    """Fake the service layer and record how the routes call it."""
    recorded: list[tuple[str, dict]] = []

    async def fetch_session_data(db, sid, *, with_detail=True):
        recorded.append(("fetch_session_data", {"with_detail": with_detail}))
        if sid != "s1":
            return {"session": None, "targets": [], "results": []}
        # A slim load hands back rows that raise if `detail` is touched.
        result = make_result(1, 10) if with_detail else tripwire_result(1, 10)
        return {"session": make_session(), "targets": [make_target()], "results": [result]}

    async def fetch_target_results(db, session_id, target_id):
        recorded.append(("fetch_target_results", {"session_id": session_id, "target_id": target_id}))
        if (session_id, target_id) != ("s1", 10):
            return None
        return [make_result(2, 10), make_result(1, 10, detail=None)]

    monkeypatch.setattr(session_service, "fetch_session_data", fetch_session_data)
    monkeypatch.setattr(session_service, "fetch_target_results", fetch_target_results)
    return recorded


def app_client() -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(sessions.router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: None
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


class TestGetSession:
    async def test_default_response_still_carries_detail(self, calls) -> None:
        """Backwards compatibility: the developer gateway exposes this route
        and the Tekton gate reads it for failure reporting."""
        async with app_client() as c:
            resp = await c.get("/api/sessions/s1")
        assert resp.status_code == 200
        assert resp.json()["results"][0]["detail"] == DETAIL
        assert calls == [("fetch_session_data", {"with_detail": True})]

    async def test_include_detail_false_is_slim_and_not_loaded(self, calls) -> None:
        async with app_client() as c:
            resp = await c.get("/api/sessions/s1", params={"include_detail": "false"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["results"][0]["detail"] is None
        assert body["results"][0]["id"] == 1, "everything but detail is still there"
        assert len(body["targets"]) == 1
        assert calls == [("fetch_session_data", {"with_detail": False})]

    async def test_unknown_session_is_404(self, calls) -> None:
        async with app_client() as c:
            resp = await c.get("/api/sessions/nope", params={"include_detail": "false"})
        assert resp.status_code == 404


class TestTargetResultsRoute:
    async def test_returns_detail_newest_first(self, calls) -> None:
        async with app_client() as c:
            resp = await c.get("/api/sessions/s1/targets/10/results")
        assert resp.status_code == 200
        body = resp.json()
        assert [r["id"] for r in body] == [2, 1]
        assert body[0]["detail"] == DETAIL
        assert body[1]["detail"] is None, "a result with no stored detail is returned as null, not an error"

    @pytest.mark.parametrize(("session_id", "target_id"), [("s1", 999), ("other-session", 10)])
    async def test_target_outside_the_session_is_404(self, calls, session_id: str, target_id: int) -> None:
        """The service reports a target that doesn't exist *or* belongs to
        another session as None; either way this URL must not leak it."""
        async with app_client() as c:
            resp = await c.get(f"/api/sessions/{session_id}/targets/{target_id}/results")
        assert resp.status_code == 404

    async def test_non_numeric_target_id_is_rejected(self, calls) -> None:
        async with app_client() as c:
            resp = await c.get("/api/sessions/s1/targets/abc/results")
        assert resp.status_code == 422
        assert calls == []


class TestStreamIsSlim:
    def test_sse_update_carries_no_detail(self) -> None:
        """Every stream event resends the whole cache, so a detail in it would
        be multiplied by the number of events."""
        event = session_update_event(
            "s1",
            "running",
            {10: make_target()},
            {1: make_result(1, 10)},
            session=make_session(),
        )
        update = event.data
        assert update.results[0].detail is None
        assert update.results[0].id == 1
        assert "tabs" not in json.dumps(update.model_dump(mode="json"))
