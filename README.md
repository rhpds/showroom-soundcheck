# Showroom Soundcheck

Session-based health check tool for showroom environments. Resolves Babylon GUIDs, workshops, and resource pools to showroom URLs and runs async health checks with live-streamed results.

> This README covers user-facing and developer setup docs. If you're an AI coding agent (or looking for conventions/architectural rules an agent should follow), see [AGENTS.md](AGENTS.md).

---

## Quick Start

```bash
podman compose up -d   # or: docker compose up -d
```

| Service | URL |
|---------|-----|
| Frontend | http://localhost:5173 |
| Backend API | http://localhost:8000 |
| API docs | http://localhost:8000/docs |
| Developer API gateway | http://localhost:8001 |
| SAQ monitor | http://localhost:8080 |
| SAQ monitor (embedded) | http://localhost:8000/monitor |

The developer API gateway mirrors the deployed `Route -> dev-api-gateway ->
backend` path for external (non-browser) clients. Compose gives it a
throwaway key so it works immediately:

```bash
curl -H "X-API-Key: local-dev-key" http://localhost:8001/api/sessions
```

It only forwards the exact `METHOD:/path` entries in
`DEVELOPER_API_ENDPOINTS` — by default `GET /api/health`,
`POST /api/sessions`, `GET /api/sessions/{id}` and its `/summary`, plus four
group routes (`PUT /api/groups/by-key/{key}`, `POST /api/groups/{id}/runs`,
`GET /api/groups/{id}/summary`, `GET /api/groups/summaries`). Anything
else, including every `DELETE` and `GET /api/sessions` itself, returns `404`
from the gateway without reaching the backend. Override the key with
`DEVELOPER_API_KEYS` in your `.env`.

See [Developer API Access](deploy/README.md#developer-api-access) for the
deployed setup, and [Running a check from CI](deploy/README.md#running-a-check-from-ci)
for the create/poll sequence a pipeline gate should use.

---

## User Guide

### Creating Sessions

From the UI at `/sessions/new`, provide one of:

- **URLs** — direct showroom URLs to check
- **GUID** — Babylon ResourceClaim provision GUID
- **Workshop / SelfPacedLab GUID** — Babylon workshop GUID or SelfPacedLab GUID (resolved the same way — see below)
- **Resource Pool** — Babylon resource pool name

### Deep-Link Creation

Create sessions via URL by navigating to `/check` with query parameters:

```
/check?urls=https://showroom1.example.com,https://showroom2.example.com
/check?guid=abc12
/check?workshop=9ucgv5
/check?pool=my-pool
/check?guid=abc12&cluster=east&name=My+Session
```

| Parameter  | Description |
|------------|-------------|
| `urls`     | Comma-separated showroom URLs |
| `guid`     | Babylon ResourceClaim provision GUID |
| `workshop` | Babylon workshop GUID *or* SelfPacedLab GUID — resolution tries Workshop first, then falls back to SelfPacedLab |
| `pool`     | Babylon resource pool name |
| `name`     | Optional session label |
| `cluster`  | Babylon cluster name (searches all if omitted) |

At least one of `urls`, `guid`, `workshop`, or `pool` is required.

### Idempotent workshop deep-link

External tools (Admin Ops, Flow, provisioning) can point at a stable per-workshop URL (this also works for a SelfPacedLab GUID):

```
/session/workshop/{workshop_guid}
```

- If a session already exists for that workshop/SelfPacedLab GUID (any status), the user is redirected to it.
- If none exists, Soundcheck creates one (same as “Run check”), enqueues checks, then redirects.
- Concurrent clicks for the same GUID are serialized (Postgres advisory lock) so duplicate sessions are not spawned.
- Users can still manually re-run via **Re-run / clone** on the session page.
- The Workshops dashboard **Run check** button is unchanged — it always starts a fresh session.

### Groups

Groups are named collections of sources (GUIDs, workshops, pools) that can be run repeatedly. Each run creates child sessions for every source. Manage groups at `/groups`.

Group management actions: rename, add/remove sources, sync metadata from Babylon, run all sources or a single source, pin/unpin.

#### Keyed groups, runs and summaries (for schedulers)

A machine client that owns a set of showrooms (Labagator's QA3 keeps one group per session window) can manage a group without ever storing a Soundcheck id. All four routes are on the developer API gateway.

| Call | What it does |
|---|---|
| `PUT /api/groups/by-key/{external_key}` | Create or reconcile the group with this key. The body (`name`, `guids`, `workshop_guids`, `resource_pools`, `babylon_cluster`) is the **full desired definition**: sources not listed are removed (their past sessions stay as history). `201` on create, `200` otherwise, and an identical repeat writes nothing and enqueues nothing. Keys are slugs (`[A-Za-z0-9._-]`, no colons). Only groups that carry a key can be reached this way, so a UI-created group can never be edited by it. |
| `POST /api/groups/{group_id}/runs` | Body `{"sources": [{"source_type", "source_value"}], "priority": "normal"\|"high"}`. Omit `sources` to run every source; an empty list is `422`, and every listed source must belong to the group. Creates **one run and its sessions in one transaction** and returns `202` with `run_id`, so the caller can poll at once. `Location` and `Retry-After` point at the summary. There is **no active-run guard**: a second call while a run is active starts a second run. |
| `GET /api/groups/{group_id}/summary` | One entry per current source: the **newest** session's `status`, `reason`, target `counts`, `total`, `created_at`, `started_at`, `last_progress_at`, `completed_at`, `session_id` and `run_id`. A source that has never run is listed with a null `session_id`. Top level: `terminal` (no source is `pending`/`queued`/`running`) and `latest_run`. Fixed size: targets are tallied in SQL, so cost does not grow with showrooms or past runs. |
| `GET /api/groups/summaries?external_keys=a&external_keys=b` | The same, for up to 100 keyed groups in four queries. Unknown keys come back in `not_found` instead of failing the call. |

`last_progress_at` is the newest target start or finish in the session, the same expression the stale-session sweep uses to decide a run is alive, so a client's "looks stuck" hint and the sweep agree.

`priority: "high"` sends the run's checks to a separate `checks-priority` queue with its own worker (`PRIORITY_CHECK_CONCURRENCY`, default 5), so a one-workshop re-run does not wait behind a window-sized run on the normal queue.

### Session Management

Sessions support clone (re-run with same inputs), pin/unpin, and delete. Live results stream via SSE, and the sessions and groups list pages live-update each row's status over a single multiplexed SSE connection (`GET /api/{sessions,groups}/stream/status?ids=…`). A target may report **degraded** status when deferred tabs fail but all active tabs pass.

A result's `detail` (tabs, content pages, qa-automation log) is by far the largest part of a session. `GET /api/sessions/{id}` includes it by default, so existing API consumers are unaffected; pass `?include_detail=false` to omit it. The UI does, and loads a target's detail only when it is opened, from `GET /api/sessions/{id}/targets/{target_id}/results`. The live stream (`/api/sessions/{id}/stream`) never carries `detail`. By default it sends the whole session on every event; the UI opens it with `?mode=delta`, which sends one snapshot and then only the targets that changed (`"partial": true`), coalescing bursts to at most four events a second. Measured on a 200-target run: 39.7 MB over the stream in default mode versus 0.65 MB in delta mode. JSON responses over 1 KB are gzip-compressed; event streams are not.

Abandoned sessions are cleaned up on startup and every 5 minutes by the sweep cron task, and marked `failed` with reason `timed_out`. The sweep does two things:

1. **A check whose job was lost** (a target still `running` more than the 300 s job timeout plus 60 s after it started: the worker died or the job was cancelled) is failed on its own, and its session is finalized straight away with `timed_out`, unless a sibling target is really `unhealthy`, which still wins. One lost check no longer holds a session open.
2. **Any other `pending`, `queued` or `running` session** counts as abandoned when **no check has started or finished across any active session for `STALE_SESSION_IDLE_MINUTES`** (default 10), or when it is **older than `STALE_SESSION_MAX_MINUTES`** (default 120) regardless. A long group run whose workers are still making progress is therefore left alone, however long it takes. Restarting the API does not fail a healthy run for the same reason.

Swept sessions are announced on the live streams (`session_complete`, `group_updated`), so an open page sees them end.

### Workshops Dashboard

At `/workshops`, view a real-time timeline of Workshop, SelfPacedLab, and MultiWorkshop custom resources across every configured Babylon cluster — independent of soundcheck's own sessions/groups. Filter by cluster, status, provision type, environment, white-glove flag, presence of provisioning failures, time window, and workshop size (seat count). Multi-workshop events group their child workshops/selfpacedlabs, expandable/collapsible in the timeline.

#### Filter persistence

The filter set lives in the URL (so it's shareable and Back/Forward work) and the last explicit set is also remembered in the browser's `localStorage`. A bare `/workshops` — e.g. via the sidebar — always redirects to a URL that spells the filters out: the remembered set if there is one, otherwise the built-in defaults. So a copied link always shows exactly what the sender saw, and opening one replaces your remembered set. Precedence is **URL params → last-used filters → built-in defaults**. **Clear all** means *no* filters and is itself remembered; **Reset to defaults** (shown only when something other than the untouched defaults is in effect) forgets the remembered set and returns to the built-in default view (prod/event, attention-needing statuses, last 24h, default clusters). The untouched defaults are deliberately not remembered, so changing the server's default clusters still reaches users who never customized. Saved clusters that are no longer configured are dropped on restore.

The workshop list is fetched by the route's `load()` (concurrently with the cluster list), so it arrives with the navigation. Changing only a client-side filter (environment, size, multi-asset) reuses the last result instead of making another live Kubernetes read; the 60 s auto-refresh and the Refresh button always refetch.

#### Terminating workshops

Babylon CRDs carry a `demo.redhat.com/reporting` finalizer. When the reporting operator/API behind it is unhealthy, deletion never completes: the object gets a `metadata.deletionTimestamp` but is never removed from the cluster, and can sit that way for weeks. Soundcheck reports these as a distinct **terminating** status instead of letting their stale provision counts flow through normal status derivation (which made them look like live workshops that "wouldn't go away").

**Terminating** is an ordinary status chip in the filter bar, alongside Running, Completed and the rest. It's simply **not selected by default** — for the same reason Stopped and Completed aren't: the default view is about workshops needing attention. Click the chip (or deep-link `?status=terminating`) to see them, and a purple Terminating summary card shows the count. Clearing all filters shows every status, this one included. A growing pile of them is the signal that the reporting finalizer is wedged.

For a MultiWorkshop, *terminating* reflects only the event CRD's own deletion timestamp; terminating children are excluded from the event's aggregated status so one stuck child can't hide an otherwise-healthy event.

A fresh visit (no filters in the URL) only shows clusters named in `BABYLON_DEFAULT_CLUSTERS`; every other configured cluster still appears as a selectable chip in the cluster filter, and "Clear filters" reveals all of them, same as every other filter in that bar. This lets a newly-added cluster (e.g. a staging/integration Babylon instance) be onboarded without flooding the default dashboard view.

Trigger a soundcheck run directly from a workshop's row; its live status streams back via SSE without leaving the dashboard. Unlike session/group pages, the workshop list itself is fetched via plain REST (it reads live from the Kubernetes API rather than SAQ/DB state) and is served from a short-lived in-memory cache that's kept warm by a background refresh loop.

---

## Developer Guide

### Local Development (without containers)

Requires PostgreSQL and Redis running locally.

```bash
# Backend
cd backend
pip install -r requirements.txt
alembic upgrade head
export ALLOWED_URL_PATTERNS="*.example.com,*.opentlc.com"  # required for URL validation
uvicorn soundcheck.main:app --reload --port 8000

# Workers (separate terminals)
saq soundcheck.worker.orchestration_settings --workers 1
saq soundcheck.worker.check_settings --workers 1

# Frontend (separate terminal)
cd frontend
npm install
npm run dev
```

### Environment Variables

#### Database

| Variable | Default | Description |
|----------|---------|-------------|
| `DATABASE_URL` | _(built from below)_ | Full Postgres URL (overrides individual vars) |
| `ASYNC_DATABASE_URL` | _(derived)_ | Explicit asyncpg URL (overrides `DATABASE_URL` conversion) |
| `POSTGRES_USER` | `soundcheck` | PostgreSQL username |
| `POSTGRES_PASSWORD` | `soundcheck_dev` | PostgreSQL password |
| `POSTGRES_DB` | `soundcheck` | Database name |
| `POSTGRES_HOST` | `localhost` | PostgreSQL host |
| `POSTGRES_PORT` | `5432` | PostgreSQL port |
| `DB_POOL_SIZE` | `10` | SQLAlchemy connection pool size |
| `DB_MAX_OVERFLOW` | `20` | Max overflow connections above pool size |
| `DB_POOL_RECYCLE` | `3600` | Seconds before recycling idle connections |

#### Application

| Variable | Default | Description |
|----------|---------|-------------|
| `REDIS_URL` | `redis://localhost:6379` | Redis URL for SAQ + Pub/Sub |
| `CHECK_CONCURRENCY` | `20` | Max concurrent health checks per worker |
| `ORCHESTRATION_CONCURRENCY` | `10` | Max concurrent orchestration tasks |
| `VERIFY_SSL` | `true` | TLS verification for checks (compose defaults to `false`) |
| `ALLOWED_URL_PATTERNS` | **required** | Comma-separated hostname globs for URL allowlist (e.g. `*.example.com,*.opentlc.com`) |
| `CORS_ORIGINS` | `http://localhost:5173` | Comma-separated CORS origins. A wildcard `*` is rejected at startup (unsafe combined with `allow_credentials=True`) |
| `DEMO_TEAM_EMAILS` | _(empty)_ | Comma-separated emails treated as "Demo team" provisioners for the workshop "Provisioned by" filter (set in local `.env`; in OpenShift via `deploy/app-secret.yaml` — see `deploy/README.md`) |
| `API_KEY` | _(empty)_ | If set, required via `X-API-Key` header for mutating requests directly against the backend. Distinct from `DEVELOPER_API_KEYS` below, but the dev-api-gateway reads it so it can substitute it on the upstream hop — without that, mutating developer requests would fail `api_key_guard`. External callers never see or send it |
| `DEVELOPER_API_KEYS` | _(empty)_ | **Read by `dev_api_gateway.py`, not the main backend.** Comma-separated `X-API-Key` values for external developer integrations, each independently rotatable. Never forwarded to the backend. Compose defaults this to `local-dev-key` so the gateway is usable immediately; in OpenShift it comes from the developer-api-keys Secret. See `deploy/README.md`'s **Developer API Access** section |
| `DEVELOPER_API_ENDPOINTS` | `GET:/api/health,POST:/api/sessions,GET:/api/sessions/{session_id},GET:/api/sessions/{session_id}/summary,PUT:/api/groups/by-key/{external_key},POST:/api/groups/{group_id}/runs,GET:/api/groups/{group_id}/summary,GET:/api/groups/summaries` | **Read by `dev_api_gateway.py`, not the main backend.** Comma-separated exact `METHOD:/path` entries the gateway forwards; everything else gets a `404`. Method-aware and closed by default — a new backend route is not exposed until added here. Malformed entries fail at startup. Replaced the prefix-based `DEVELOPER_API_PATHS`, which is now rejected |
| `LOG_FORMAT` | `text` | Log output format: `text` or `json` |
| `ENVIRONMENT` | `development` | Deployment environment name. In any value other than `development`, startup fails closed if neither `POSTGRES_PASSWORD` nor `DATABASE_URL` is set (instead of silently using default credentials) |
| `ENABLE_DOCS` | `true` | Whether to expose `/docs`, `/redoc`, and `/openapi.json` |
| `MAX_SSE_CONNECTIONS` | `200` | Max concurrent SSE connections (session/group streams, including the list-page status streams, which take one slot per open list page rather than per row); additional connections receive `503` |
| `QA_HEALTHCHECK_TIMEOUT` | `90` | Max seconds to wait for a showroom's qa-automation healthcheck stream to finish (see [QA Automation Healthcheck](#qa-automation-healthcheck) below) |
| `PRIORITY_CHECK_CONCURRENCY` | `5` | Concurrent checks on the priority queue's worker (`priority-check-worker`): runs started with `priority: "high"`. Kept small on purpose |
| `STALE_SESSION_IDLE_MINUTES` | `10` | The sweep fails active sessions when no target has started or finished across all active sessions for this long. Raised to 6 if set lower: a `check_target` job can run 300 s, so a shorter limit would sweep busy workers |
| `STALE_SESSION_MAX_MINUTES` | `120` | Ceiling: the sweep fails any active session older than this, even while other work keeps the workers busy (covers a job lost while still queued; a lost *running* check is handled sooner, see above). Raised to the idle value if set lower. A window of many broken showrooms is slow, since each failing QA healthcheck holds a worker slot for up to `QA_HEALTHCHECK_TIMEOUT`; size this for `targets x timeout / CHECK_CONCURRENCY` |

#### Babylon

| Variable | Default | Description |
|----------|---------|-------------|
| `BABYLON_CLUSTERS` | `[]` | JSON array of kubeconfig paths; order = search priority |
| `BABYLON_CATALOG_URLS` | _(empty)_ | JSON object mapping cluster name to catalog UI base URL |
| `BABYLON_DEFAULT_CLUSTERS` | `[]` → all configured | JSON array of cluster names pre-selected on the workshop dashboard's cluster filter. A cluster left out is still fully usable via the filter, just not selected by default. Unknown names are ignored with a warning |
| `BABYLON_KUBECONFIG_DIR` | `./secrets` | Host directory mounted for kubeconfigs (compose only) |

Cluster names are derived from filenames by stripping `.kubeconfig` (and any leading `NN-` prefix). The legacy JSON object format is also accepted.

### Architecture

```
backend/soundcheck/
├── main.py                     # FastAPI entry point
├── dev_api_gateway.py          # Standalone reverse-proxy app for external developer API access (own Deployment, same image)
├── config.py                   # Settings from env vars
├── database.py                 # Async SQLAlchemy session
├── models.py                   # SQLModel tables
├── schemas.py                  # Pydantic request/response models
├── schemas_workshops.py        # Pydantic models for the workshops dashboard
├── utils.py                    # Input parsing, URL validation
├── worker.py                   # SAQ queue definitions
├── routes/
│   ├── sessions.py             # Session CRUD + SSE (+ /sessions/stream/status list-page status stream) + GET /sessions/workshop/{guid} get-or-create
│   ├── groups.py               # Group CRUD + run management (+ /groups/stream/status list-page status stream)
│   ├── workshops.py            # Workshop dashboard: list/filter Workshop CRDs, check-status lookup
│   ├── health.py                # /api/ping, /api/health, /api/config/clusters
│   ├── check.py                 # Deep-link /api/check redirect
│   ├── _serializers.py          # Model → schema serialization helpers
│   └── _sse.py                  # Shared SSE helpers: connection-limit guard (`MAX_SSE_CONNECTIONS`), multiplexed status-stream generator, per-session delta-stream generator
├── services/
│   ├── check_service.py        # Two-tier health check logic
│   ├── babylon_service.py      # GUID/workshop/pool → URL resolution
│   ├── babylon_client.py       # K8s API client via kubeconfigs
│   ├── session_service.py      # Session/group orchestration (+ find_latest_session_for_workshop_guid)
│   └── workshop_service.py     # Workshop dashboard: K8s fetching, status derivation, in-memory caching
└── tasks/
    ├── orchestration.py        # Session/group fan-out coordinator
    ├── checks.py               # Per-target health check task
    └── events.py               # Redis Pub/Sub event helpers

frontend/src/                   # SvelteKit SPA + PatternFly 6
├── routes/
│   ├── sessions/               # Session list
│   ├── sessions/new/           # Create session form
│   ├── session/[id]/           # Session detail with live updates
│   ├── session/workshop/[guid]/ # Idempotent workshop deep-link (get-or-create)
│   ├── groups/                 # Group list + create
│   ├── group/[id]/             # Group management + run history
│   ├── workshops/              # Workshops dashboard (cross-cluster Workshop CRD timeline)
│   └── check/                  # Deep-link redirect
└── lib/
    ├── api.ts                  # Typed API client
    ├── types.ts                # TypeScript types
    ├── utils.ts                # Relative time formatting + workshop filter helpers
    ├── workshopFilters.ts      # Workshop filter parsing/query building + localStorage persistence
    ├── workshopFetch.ts        # Turns server-side workshop filters into the list request; reuses a recent result
    ├── workshopData.ts         # The shared fetcher instance + `invalidate()` key used by /workshops
    ├── checkStatuses.svelte.ts # Runes-based per-workshop check status tracking (SSE)
    ├── listStatuses.svelte.ts  # Runes-based live row status for the sessions/groups lists (one multiplexed SSE connection)
    ├── sessionMerge.ts         # Pure functions that apply a session stream event (snapshot or `partial` delta) to the loaded session
    ├── actions/                # Svelte use: actions (portal, focusTrap)
    └── components/             # Shared UI components
```

### Two-Tier Readiness Check (`readyz`)

**Tier 1 (nookbag-style):** Fetches `ui-config.yml` (or `zero-touch-config.yml`) from the showroom, parses it, probes the Antora content URLs and tab URLs for reachability and iframe-blocking headers.

**Tier 2 (legacy Antora fallback):** If Tier 1 finds no config on a non-nookbag showroom, falls back to probing the root URL and `/content/` path.

Both tiers retry failed requests (2 retries with linear backoff).

#### Tab `initial_state`

Tabs in `ui-config.yml` support an optional `initial_state` field that controls how soundcheck treats them during health checks:

| Value | Default | Behaviour |
|-------|---------|-----------|
| `active` | Yes | Tab is probed and failures count toward health status |
| `deferred` | | Tab is probed but failures do **not** count toward health status — useful for tabs that come online later during the workshop (e.g. a pod started in a lab, a service the user fixes) |
| `skip` | | Tab is not probed at all — useful for tabs soundcheck can never reach (VPN-only, requires auth) |

Example:

```yaml
tabs:
  - name: Terminal
    type: terminal

  - name: HAProxy Stats
    path: /haproxy-stats
    port: 8404
    initial_state: deferred

  - name: Debug Console
    url: https://vpn-only.internal/debug
    initial_state: skip
```

**`/placeholder` tabs are always skipped, regardless of `initial_state`.** Nookbag has a special-case tab path — `url: /placeholder` — that renders a local stub panel without the URL needing to resolve against a real backend (see [showroom-template's `ui-config.yml`](https://github.com/rhpds/showroom-template/blob/main/ui-config.yml) for the canonical example). Soundcheck auto-detects this path and never probes it or counts it toward health, even if `initial_state` is left at its `active` default:

```yaml
tabs:
  - name: ">_ terminal"
    url: /placeholder
```

#### Tab `accepted_status_codes`

Some tabs sit behind an SSO/oauth-proxy that returns a non-2xx status (commonly `401` or `403`) for its login page. That response is proof the endpoint is live and routed — the user can still log in — so it should not be treated as a failure. Tabs in `ui-config.yml` support an optional `accepted_status_codes` field: a list of additional HTTP status codes that count as a successful probe for that tab, in addition to the normal 2xx/3xx range.

```yaml
tabs:
  - name: Grafana
    url: 'https://grafana-route-wksp-user1.apps.cluster-ztkng.dyn.redhatworkshops.io'
    accepted_status_codes: [403]
```

The target detail panel marks a tab probed this way with an "auth expected" badge alongside its status code, so it's visible this wasn't an ordinary 2xx success. `accepted_status_codes` applies to both the tab's primary and secondary URL (e.g. for a `double-terminal` tab) since it's declared once per tab.

### QA Automation Healthcheck

Independently of the two-tier readiness check above, soundcheck also probes each target for an optional [qa-automation healthcheck](https://rhpds.github.io/rhdp-publishing-house/user/qa-automation/) exposed by the showroom's runtime-automation sidecar ([zerotouch-automation](https://github.com/rhpds/zerotouch-automation)):

1. `GET {showroom}/runner/api/config` is fetched (falling back to `GET {showroom}/api/config` for deployments without the `/runner/` nginx prefix); if the response's `"qa"` key lists a `"healthcheck"` stage, it's available.
2. If available, `GET {showroom}/stream/qa/healthcheck` is run (an SSE stream of the `qa-automation/healthcheck.yml` ansible-playbook run) and its full output is captured.

A showroom that doesn't implement this (no runtime-automation sidecar, or no `qa-automation/healthcheck.yml`) is **not a failure** — it's simply omitted from the check result. When it *is* available, a failing/timed-out/erroring run is treated as a hard failure, the same weight as a failing active tab or content probe. The captured log is viewable via a "View Log" button on the target detail panel in the UI.

### Database

Five tables: `sessions`, `session_targets`, `check_results`, `session_groups`, `group_runs`. Migrations are managed via Alembic and run automatically on container startup via `backend/entrypoint.sh`.

### Linting

```bash
make lint       # ruff + eslint + svelte-check
make format     # ruff format + prettier
make check      # lint + format-check
```

### Container Images

| Image | Pull URL |
|-------|----------|
| Backend  | `quay.io/rhpds/showroom-soundcheck-backend` |
| Frontend | `quay.io/rhpds/showroom-soundcheck-frontend` |

Built and pushed on tagged releases (`v*`) via GitHub Actions. Each release produces `latest` plus semver tags (e.g. `v1.0.0`, `v1.0`, `v1`).

### OpenShift Deployment

See `deploy/` directory for Kubernetes/OpenShift manifests.

### External Developer API Access

Soundcheck's UI normally sits behind an OpenShift OAuth proxy, so API clients
without a cluster account can't reach it through the usual browser-login
flow. Rather than making the backend (and by extension, the oauth-proxy-
authenticated browser UI) aware of a second credential, a small standalone
gateway process (`backend/soundcheck/dev_api_gateway.py`) fronts its own
dedicated `showroom-soundcheck-api` Route, validates an `X-API-Key` header,
and only then forwards the request to the backend:

```bash
curl -X POST -H "X-API-Key: <your-key>" -H "Content-Type: application/json" \
  -d '{"urls":["https://showroom-.../"]}' \
  https://api-showroom-soundcheck-dev.apps.ocpv-infra01.dal12.infra.demo.redhat.com/api/sessions
```

`DEVELOPER_API_ENDPOINTS` is an exact, method-aware allowlist — by default
`GET /api/health`, `POST /api/sessions`, `GET /api/sessions/{id}` and its
`/summary`, plus the four keyed-group routes under
[Keyed groups, runs and summaries](#keyed-groups-runs-and-summaries-for-schedulers).
Every `DELETE` and `PATCH`, the rest of `/api/groups` (list, detail, rename,
pin, add/remove source, delete),
`GET /api/sessions` (which lists every session) and the Babylon/workshop
dashboard endpoints stay unreachable even with a valid key. Adding a route
to the backend does **not** expose it. The backend itself has no knowledge
of developer keys at all. See `deploy/README.md`'s
[The exposed contract](deploy/README.md#the-exposed-contract) for the full
table, and **Developer API Access** for setup and key rotation.

### Standalone URL Discovery Script

For users with `oc` CLI access to a Babylon cluster:

```bash
./scripts/showroom-urls.sh -w <workshop-guid>
./scripts/showroom-urls.sh -r <rc-guid>
./scripts/showroom-urls.sh -w <workshop-guid> -n <namespace>
```

Requires `oc` (logged in) and `jq`. Run `./scripts/showroom-urls.sh -h` for full usage.
