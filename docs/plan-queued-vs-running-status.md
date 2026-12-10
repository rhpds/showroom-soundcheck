# Plan: split "Queued" from "Running" (sessions and targets)

> Status: **implemented (automated validation green); manual compose-stack verification (step 17) still open.** Scope is decided: **both levels, sessions and targets**.
> Read `AGENTS.md` first. Its architectural rules constrain this plan. The relevant ones are repeated under "Guardrails".

## 1. Problem

Soundcheck has two SAQ queues: `orchestration` (concurrency 10) and `checks` (concurrency 20). Work shows as "Running" while it is still waiting in them.

**Targets (the main problem)**
- `_enqueue_target_checks` (`backend/soundcheck/tasks/orchestration.py`) sets every checkable target to `running` and stamps `check_started_at` when it *enqueues* the jobs, not when a worker picks one up.
- A 50-target session on a busy `checks` queue shows 50 spinning targets, and only about 20 are being checked. `check_started_at` is also wrong, because it holds the enqueue time.
- `check_target` (`backend/soundcheck/tasks/checks.py`) never marks a target as started. It only writes the final result.

**Sessions**
- `mark_session_running` (`backend/soundcheck/services/session_service.py`) flips `pending` → `running` the moment the orchestrator claims the session. That is before targets are resolved and before any check starts.
- `pending` already exists, but only covers the short window before the orchestrator claims the session. It is labelled "Pending" and is blue in `checkStatuses.svelte.ts`, the same as "Running".

## 2. Target design

`queued` means "work is enqueued and is waiting for a worker that will do the actual checking".

| Level | Today | Proposed |
|---|---|---|
| Target | `pending` → `running` (at enqueue) → terminal | `pending` → **`queued`** (at enqueue) → `running` (a worker starts it) → terminal |
| Session | `pending` → `running` (at claim) → `completed`/`failed` | `pending` → **`queued`** (claimed and targets enqueued) → `running` (first check starts) → `completed`/`failed` |

Decisions already made:
- **No DB migration.** `CheckSession.status` and `SessionTarget.status` are plain `str` columns (`models.py`) with no enum or CHECK constraint.
- **Groups are unchanged.** A group is `running` while a run is active. Its sessions show Queued or Running individually.
- **`pending` stays** as the short "created, not yet claimed" state, labelled "Pending".
- **Colors and icons:** `queued` = gold with the clock icon, `pending` = gold with the clock icon (label differs), `running` = blue with the spinner.
- **Target start events go to the session channel only.** Publishing a per-target-start event on the *group* channel would add one `GroupDetail` re-query per target for no visible benefit, because the group page does not display queued vs running targets.
- **Out of scope:** the sweeper measures age from `created_at`, so a session that waits more than 10 minutes in a long queue is failed as `timed_out` even if healthy. This predates the change. Record it as a follow-up (add `queued_at`, or measure from the last status change). Do not fix it here.

## 3. Review against current library documentation (Context7)

| Topic | Source | Finding | Effect on the plan |
|---|---|---|---|
| Atomic `queued`→`running` flip | SQLAlchemy 2.0 docs, "ORM-enabled UPDATE and DELETE with WHERE criteria" and `CursorResult.rowcount` | `rowcount` is the number of rows **matched by the WHERE clause**, which is exactly what a compare-and-set needs. It is `-1` if the DBAPI cannot report it. | Use `update(...).where(status == "queued")` and check `rowcount == 1`. Use `execution_options(synchronize_session=False)`, because the helpers use short-lived sessions and nothing is held in the identity map. asyncpg reports rowcount for UPDATE. |
| Postgres concurrency (general Postgres behaviour, not from Context7) | PostgreSQL READ COMMITTED semantics | A concurrent `UPDATE ... WHERE status='queued'` waits for the first writer to commit, re-evaluates the WHERE clause, and matches 0 rows. | Only the first of up to 20 simultaneous `check_target` jobs sees `rowcount == 1` and publishes `session_running`. |
| SAQ job semantics | SAQ docs, "Controlling Job Execution" | `timeout` defaults to 10s. `retries` defaults to 1. A job `key` dedupes only while the job is incomplete. | The code already passes explicit timeouts (900 and 300). Handlers must be idempotent regardless of retry settings, so the target-start flip is also a compare-and-set. |
| SAQ queue model | SAQ docs | Enqueue is fire-and-forget, and job state lives in Redis. | Confirms the AGENTS.md two-queue rule. We add no cross-queue enqueue and no waiting. |
| FastAPI SSE | FastAPI docs (`fastapi.sse`) | `EventSourceResponse` and `ServerSentEvent` are the native SSE types. Comment lines are for keepalive. | No SSE framework change. Keep using `EventSourceResponse`, and do not hand-roll heartbeats (AGENTS.md). |

## 4. Guardrails (from AGENTS.md; do not violate)

- **Streaming-first, no polling.** Do not add timers or REST polling to show queued/running. Updates arrive through SAQ → Redis Pub/Sub → SSE.
- **`refresh_on` is an allowlist of events that change the *session's own* status.** `session_queued`, `session_running` and `session_complete` qualify. **Do not add `target_started`, `targets_queued` or `target_update` to it.** Per-target events must never cause a DB read on the multiplexed list stream.
- **Do not widen `SESSION_ACTIVE_STATUSES` to groups.** `GROUP_ACTIVE_STATUSES` stays `{"running"}`.
- **Do not enqueue onto the queue you are running on.** This change adds no enqueues.
- **`MAX_SSE_CONNECTIONS` / `sse_capacity_guard` stay untouched.**
- **Env vars** are read only in `config.py`. This change needs none.
- **Commit after writes.** `get_db()` does not auto-commit. The new helpers use `session_factory()` and must `await db.commit()`.
- **Developer API gateway allowlist** is untouched. No new routes.
- Follow `test_check_service_qa.py` and `test_status_stream.py` patterns for tests (classes per behaviour, docstrings that record *why*).

## 5. Implementation checklist

Do the steps in order. Steps 1–2 are deliberately first: both shipped consumers (the summary endpoint and the status type) must accept `queued` before anything starts producing it.

### Backend: contract first
- [x] **1. `SessionTargetCounts.queued`** (`backend/soundcheck/schemas.py`, class `SessionTargetCounts`).
  - Add `queued: int = 0`, placed before `running`.
  - **This is mandatory, not cosmetic.** `routes/sessions.py` builds `SessionTargetCounts(**counts)` and sets `total=sum(counts.values())`. Pydantic ignores unknown keys by default, so without this field `queued` targets would silently drop out of `counts` while still being included in `total`.
  - Update the docstring example if one lists statuses.

### Backend: service layer (`backend/soundcheck/services/session_service.py`)
- [x] **2. Claim step.** Rename `mark_session_running` to `mark_session_queued`.
  - Keep the existing `SELECT ... FOR UPDATE` body. Change only the guard and target value: `cs.status != "pending"` → return `False`, else set `cs.status = "queued"`.
  - Update the docstring ("Mark session as queued if it's still pending") and every import and caller. `grep -rn mark_session_running backend` must return nothing afterwards.
- [x] **3. Session start (compare-and-set).** Add `mark_session_started(session_factory, sid) -> bool`.
  ```python
  from sqlalchemy import delete, func, text, update   # add `update` to the existing import

  async def mark_session_started(session_factory: async_sessionmaker, sid: str) -> bool:
      """queued -> running, once. True only for the caller that made the flip.

      Up to CHECK_CONCURRENCY check_target jobs start at once; only the first
      should publish session_running. Postgres re-evaluates the WHERE clause
      after waiting on a concurrent writer, so the loser matches 0 rows.
      """
      async with session_factory() as db:
          result = await db.execute(
              update(CheckSession)
              .where(col(CheckSession.session_id) == sid, col(CheckSession.status) == "queued")
              .values(status="running")
              .execution_options(synchronize_session=False)
          )
          await db.commit()
          return result.rowcount == 1  # type: ignore[attr-defined]
  ```
  - Match the existing `# type: ignore[...]` style for mypy. `AsyncSession.execute` returns `Result`, which has no typed `rowcount`.
- [x] **4. Target start (compare-and-set).** Add `mark_target_started(session_factory, target_id) -> bool` in the same file.
  - Same shape as step 3, on `SessionTarget`: `WHERE id == target_id AND status == "queued"`, `.values(status="running", check_started_at=utc_now())`.
  - Return `rowcount == 1`.
  - Guarding on `queued` means a late or duplicate job cannot resurrect a target the sweeper already marked `error`, and a re-run is harmless.
- [x] **5. Finalize, sweep and active sets.**
  - `_try_finalize_session`: change `cs.status != "running"` to `cs.status not in ("queued", "running")`. Needed because the "no checkable targets" path finalizes straight from the orchestrator while the session is still `queued`, and a fast `check_target` can finish before the start flip lands.
  - `cleanup_stale_sessions`: `.where(CheckSession.status == "running")` → `.where(col(CheckSession.status).in_(("queued", "running")))`. Do the same for the orphaned-target query (`SessionTarget.status`). Update both docstrings and log messages ("stale queued/running").
  - `SESSION_ACTIVE_STATUSES = frozenset({"pending", "queued", "running"})`. Update the comment above it.
  - Leave `derive_session_verdict` and `TERMINAL_TARGET_STATUSES` alone. They only see terminal statuses.
  - Leave `_status_for_resolution_entry` returning `"pending"` for freshly resolved targets. `pending` → `queued` happens at enqueue.

### Backend: tasks
- [x] **6. Orchestration** (`backend/soundcheck/tasks/orchestration.py`).
  - `run_session_checks`: import and call `mark_session_queued`. Rename the two publishes after `resolve_session_targets` from `"session_running"` to `"session_queued"`, for both the session and the group channels.
  - `_enqueue_target_checks`: in the loop that sets `t.status = "running"`, set `t.status = "queued"` and **remove** `t.check_started_at = now` (and the now-unused `now = utc_now()` if nothing else uses it). Rename the event `targets_running` to `targets_queued`, for both the session and group publishes. Fix the docstring ("Mark checkable targets as queued…").
  - `sweep_stale_sessions` docstring: "stuck in 'queued' or 'running'".
  - Keep the early-finalize branches (no targets, or no checkable targets) exactly as they are. They finalize from `queued`, which step 5 allows.
- [x] **7. Leaf task** (`backend/soundcheck/tasks/checks.py`, top of `check_target`, *before* the `create_client` block).
  ```python
  try:
      if await mark_target_started(session_factory, target_id):
          await publish_session_event(redis, session_id, "target_started", {"target_id": target_id})
      if await mark_session_started(session_factory, session_id):
          await publish_session_event(redis, session_id, "session_running", {})
          await publish_group_event(redis, group_id, "session_running")
  except Exception:
      logger.exception("Failed to record check start for target %s", target_id, extra={"request_id": _rid})
  ```
  - The start bookkeeping must never stop the actual health check. If it fails, log and continue.
  - Call `mark_session_started` even when `mark_target_started` returned `False` (for example on a re-run), because it is itself a compare-and-set and harmless.
  - Do not publish a group event for `target_started` (see §2).
  - Add the new imports from `..services.session_service`.

### Backend: SSE (`backend/soundcheck/routes/sessions.py`)
- [x] **8. Event allowlist and stream handlers.**
  - `_SESSION_STATUS_EVENTS = frozenset({"session_queued", "session_running", "session_complete"})`. Update the comment above it ("pending → queued → running, and → completed/failed. Per-target events (target_started, targets_queued, target_update) never change it.").
  - In `stream_session`: handle `session_queued` exactly like the existing `session_running` branch (full refresh, then `_sse_update`). The condition becomes `elif event_type in ("session_queued", "session_running"):`.
  - Replace the `targets_running` branch with `targets_queued`. It keeps the same logic but sets `targets_cache[tid].status = "queued"`.
  - Add a `target_started` branch. If the target id is in `targets_cache`, set `targets_cache[tid].status = "running"` in memory (no DB read, same as the `targets_queued` branch); otherwise do a `_full_refresh`. Then `yield _sse_update(...)` with the unchanged `session_status`. Do not call the DB for the known-target case.
  - Do not touch `routes/groups.py`. `_GROUP_STATUS_EVENTS` stays `{"group_updated"}`, and `stream_group` already refreshes on any group event.

### Backend: tests (`backend/tests/`)
- [x] **9. Update and add tests.** The project has no DB test infrastructure (no conftest). Do **not** add one in this change.
  - `test_status_stream.py`: update `REFRESH_ON` to include `session_queued`. Add a case that a `session_queued` message triggers a refetch and emits an update. Add a test asserting `sessions._SESSION_STATUS_EVENTS == {"session_queued", "session_running", "session_complete"}` and that `"target_started"` is not in it (pins the guardrail).
  - New `test_session_start_lifecycle.py`, following the fake-based style:
    - `mark_session_started` / `mark_target_started`: use a fake `session_factory` whose `execute` records the statement and returns an object with a `rowcount`. Assert the compiled SQL contains the `status = 'queued'` guard (compile with the postgresql dialect and literal binds), that the helper commits, and that it returns `True` for `rowcount == 1` and `False` for `0`.
    - `check_target`: monkeypatch `check_single_target`, `mark_target_started`, `mark_session_started`, `_try_finalize_session`, `_try_finalize_group_run` and use a fake redis that records publishes. Assert: `session_running` is published only when `mark_session_started` returns `True`; `target_started` is published only when `mark_target_started` returns `True`; no group event is published for `target_started`; and if `mark_target_started` raises, the health check still runs and `target_update` is still published.
    - `_try_finalize_session` accepts a `queued` session. If this cannot be done without a DB, assert it through a fake `session_factory`/`db` and state the limitation in the docstring.
  - Be honest in test docstrings: the atomicity itself is a Postgres guarantee and is verified manually in step 16, not by unit tests.

### Docs and external contract
- [x] **10. CI-facing docs.**
  - `deploy/README.md` (around lines 397–399): add `"queued":0` to the `counts` example. Add a short note that a non-terminal session may be `pending`, `queued` or `running`, and that clients must loop on `.terminal`, not a status list. The existing text already says this. Keep it.
  - `tekton-task-instructions.md`: same `counts` example at ~lines 133 and 496. Add `queued` to the `status` row for non-terminal sessions (~line 140). Update the sweeper note (~line 330) to "stuck in `queued` or `running` for >10 minutes". The sample poll log (~line 480) may stay as is.
- [x] **11. `AGENTS.md`.** Add one bullet under "Architectural rules": the status lifecycle (`pending → queued → running → terminal` for sessions and targets), that `queued → running` transitions are compare-and-set (`mark_session_started`, `mark_target_started`), that `check_started_at` means "a worker started it", and that `SESSION_ACTIVE_STATUSES` and the sweeper must include `queued`. Keep it to a few lines.
- [x] **12. `README.md`.** Fix the stale-session sentence ("stuck in `running` for >30 minutes"). The code uses 10 minutes (`sweep_stale_sessions` → `max_age_minutes=10`) and now covers `queued`. Update it to "stuck in `queued` or `running` for more than 10 minutes".

### Frontend
Do these after the backend steps. `svelte-check` flags missing `queued` cases once the type is widened. That is intended, so use it as the checklist for anything missed.

- [x] **13. Types** (`frontend/src/lib/types.ts`).
  - Add `'queued'` to `Status` (between `'running'` and `'pending'`) and to `CheckSessionStatus`.
  - `IN_PROGRESS_STATUSES = ['running', 'queued', 'pending', 'provisioning']`.
  - `STATUS_SORT_ORDER` (a `Record<Status, number>`, so it must include the key): `running:0, error:1, degraded:2, provisioning:3, queued:4, pending:5, unhealthy:6, healthy:7, completed:8, failed:9`.
  - `statusColor()`: `case 'queued': return 'gold';` (add it next to `pending`).
- [x] **14. Labels, icons and in-flight checks.**
  - `StatusBadge.svelte`: add `queued: 'Queued'` to `labelMap`. Change the clock-icon branch to `{:else if status === 'pending' || status === 'queued'}`.
  - `checkStatuses.svelte.ts`:
    - `checkStatusColor`: add `case 'queued':` alongside `running`/`pending` (blue today). Keep it consistent with that function's existing palette.
    - `checkStatusLabel`: `case 'queued': return 'Queued';`
    - `load()` (~line 152): treat `queued` as in flight, using `['pending','queued','running'].includes(entry.status)`, so a reloaded page reattaches the SSE stream.
    - Update the comment at ~line 35 ("pending/queued/running").
    - `handleMessage` already reads `update.session.status` from `session_update`, so no event-name change is needed on the frontend. Confirm `grep -rn "session_running\|targets_running" frontend/src` returns nothing.
  - `GroupSourceList.svelte` `statusMeta`: add `queued: { label: 'Queued', color: 'pf-m-gold' }`.
  - `WorkshopTimeline.svelte` (~lines 669 and 918): the check dot already falls back to blue for any non-completed/failed status. No change is needed, but verify visually.
- [x] **15. In-progress logic and progress text.**
  - `listStatuses.svelte.ts`: `isSessionInProgress` returns true for `pending`, `queued` or `running`. Update the comment. `isGroupInProgress` is unchanged.
  - `SessionContent.svelte`:
    - Line ~86: `if (status === 'pending' || 'running')` → also `'queued'` (use `isSessionInProgress` if it is importable without a circular import, otherwise add the third case).
    - Line ~507: the progress block condition gets the same treatment.
    - Progress text (~line 512): keep "Checking X of N targets…" and append the breakdown, computed from `data.targets`: `{queued} queued, {running} running` (hide a zero part).
  - The "In Progress" counter and tab already group by `IN_PROGRESS_STATUSES`, so queued targets are included automatically.

### Validation
- [x] **16. Automated:** `make check`, `cd backend && python -m pytest`, `cd frontend && npm run check`. All must pass. Fix any `Status` exhaustiveness error from `svelte-check` by adding the missing `queued` case, never by widening to `string`.
- [ ] **17. Manual (compose stack):** `CHECK_CONCURRENCY=2 podman compose up -d`, then start a session with ~10 targets (a group or a multi-URL session).
  - Targets: 2 show Running and the rest Queued, and the counts shift as checks finish. Check `check_started_at` in the DB: it should be set only for targets that have started.
  - Session: Pending → Queued → Running (at the first check) → Passed/Issues Found.
  - List page: rows update over the single multiplexed stream (devtools Network: one `stream/status` request, no repeated REST polling).
  - Session detail page reload mid-run: reattaches and keeps updating.
  - Workshops dashboard: the check dot and tooltip show "Queued" then "Running".
  - `GET /api/sessions/{id}/summary`: `counts.queued` is populated mid-run and `total` equals the sum of `counts`.
  - Kill the `check-worker` mid-run: after the sweep (≤5 min cron, 10 min threshold), `queued` and `running` sessions become `failed` / `timed_out` and their targets become `error`.

## 6. Definition of done
- Queued and running are distinct for both sessions and targets, in the UI, the SSE payloads and the CI summary `counts`.
- `check_started_at` is set only when a worker starts the check.
- All three validation commands pass, with new tests for the start helpers, the `check_target` start path and the `refresh_on` allowlist.
- No new polling, no new SSE connections, no DB migration, no gateway allowlist change.
- `grep -rn "mark_session_running\|targets_running" backend frontend/src` returns nothing.

## 7. Known follow-ups (not in this change)
- Sweeper age should be measured from when a session was queued or last changed status. Today a session waiting more than 10 minutes in a long queue is failed as `timed_out` even if healthy.
- A `pending` session whose `run_session_checks` job was lost is never swept, because the sweeper only looks at active sessions. That gap existed before this change.
