# OpenShift Deployment

Plain YAML manifests for deploying Showroom Soundcheck to OpenShift.

Browser traffic is gated by an OpenShift OAuth Proxy sidecar — users must
authenticate to the cluster before they can reach the Soundcheck UI. A second,
dedicated Route bypasses the proxy entirely for external developer API access
(no cluster account required) — see
[Developer API Access](#developer-api-access) below.

## Architecture

Two fully independent, symmetric entry points converge on the same backend
`Service` -- the backend never needs to know which one a request came
through, and the two never need to share a credential:

```
Human:   Internet → Route (edge TLS)        → Service :4180 → oauth-proxy :4180 ← authenticates against OCP OAuth
                                                                  → frontend :5173 ← Node.js (SvelteKit static + /api proxy)
                                                                        → backend :8000 ← FastAPI API server
                                                                              ↑
Machine: Internet → Route (edge TLS, api- host) → Service :8001 → dev-api-gateway :8001 ← validates X-API-Key ─┘
                                                                  (scoped to DEVELOPER_API_ENDPOINTS)

backend ──┬──→ postgres :5432  (session/group/check data)
           └──→ redis :6379     (SAQ task queue + pub/sub events)

orchestration-worker ──→ redis + postgres  (fan-out session/group orchestration)
check-worker ──────────→ redis + postgres  (individual health checks)
priority-check-worker ─→ redis + postgres  (checks for priority=high runs, own queue)
```

`NetworkPolicy` enforces that the backend is reachable *only* from `frontend`
or `dev-api-gateway` pods -- never directly from the router. That's what lets
each front door own its own authentication scheme independently: the backend
and frontend have no idea `DEVELOPER_API_KEYS` exists, and the gateway has no
idea the oauth-proxy exists.

## Prerequisites

- `oc` CLI logged into an OpenShift cluster
- Images pushed to:
  - `quay.io/rhpds/showroom-soundcheck-backend`
  - `quay.io/rhpds/showroom-soundcheck-frontend`

## Quick Start

```bash
# Create the namespace (or use oc new-project)
oc apply -f deploy/namespace.yaml

# Update secrets with real credentials (see below), then deploy
oc apply -f deploy/
```

## Configuration

### Secrets

Secret template files (`*-secret.yaml`) are git-ignored. Copy the templates,
fill in real values, and apply them to the cluster before deploying.

#### PostgreSQL credentials (`postgres-secret.yaml`)

Update `stringData` values before deploying:

| Key               | Description             |
|-------------------|-------------------------|
| POSTGRES_USER     | PostgreSQL username      |
| POSTGRES_PASSWORD | PostgreSQL password      |
| POSTGRES_DB       | PostgreSQL database name |

#### OAuth proxy session secret (`app-oauth-secret.yaml`)

| Key            | Description                                                    |
|----------------|----------------------------------------------------------------|
| session-secret | Random 32-byte string for cookie encryption (`openssl rand -base64 32 \| head -c 32`) |

#### App secrets (`app-secret.yaml`)

| Key              | Description                                                                     |
|------------------|----------------------------------------------------------------------------------|
| DEMO_TEAM_EMAILS | Comma-separated emails treated as "Demo team" provisioners for the workshop dashboard's "Provisioned by" filter |
| API_KEY          | Optional, pre-existing credential for the backend's own `api_key_guard` -- if set, required via `X-API-Key` for mutating requests made directly to the backend. Distinct from `DEVELOPER_API_KEYS`. The dev-api-gateway reads it so it can substitute it on the upstream hop (see [Developer API Access](#developer-api-access)); external developers never see or send it. |

#### Developer API keys (`app-developer-api-key-secret.yaml`)

Consumed *only* by the `dev-api-gateway` Deployment (not the backend, not the
frontend) — see [Developer API Access](#developer-api-access). Optional; the
gateway Deployment references this secret with `optional: true`, so it's
safe to `oc apply -f deploy/` before this file exists (every request will
401 until it's created).

| Key                 | Description                                                                                   |
|---------------------|------------------------------------------------------------------------------------------------|
| DEVELOPER_API_KEYS  | Comma-separated keys for external developer integrations (one per consumer, generate with `openssl rand -hex 32`). Entirely separate from the internal `API_KEY` above, and never forwarded to the backend. |

### ConfigMap (`app-configmap.yaml`)

Shared by the backend and both workers:

| Key                       | Default | Description                                  |
|---------------------------|---------|----------------------------------------------|
| REDIS_URL                 | redis://redis:6379 | Redis connection URL (SAQ queue broker) |
| CHECK_CONCURRENCY         | 50 (code default 20) | Concurrent health checks per check-worker |
| PRIORITY_CHECK_CONCURRENCY | 5      | Concurrent health checks per priority-check-worker |
| STALE_SESSION_IDLE_MINUTES | 10     | Sweep fails active sessions after this long with no check progress anywhere |
| STALE_SESSION_MAX_MINUTES | 120     | Sweep fails any active session older than this, regardless of progress |
| ORCHESTRATION_CONCURRENCY | 10      | Concurrent orchestration tasks per worker    |
| VERIFY_SSL                | false   | Verify SSL certificates during checks        |
| ALLOWED_URL_PATTERNS      |         | Comma-separated URL patterns to allow        |
| POSTGRES_HOST             | postgres| PostgreSQL service hostname                  |
| POSTGRES_PORT             | 5432    | PostgreSQL service port                      |
| BABYLON_CLUSTERS          | (JSON)  | JSON array of kubeconfig paths               |
| BABYLON_CATALOG_URLS      | (JSON)  | JSON map of cluster→catalog URL              |
| BABYLON_DEFAULT_CLUSTERS  | (JSON, empty → all configured) | JSON array of clusters pre-selected on the workshop dashboard's cluster filter |
| CORS_ORIGINS              | (empty → localhost default in app) | Comma-separated browser origins allowed to call the API (no `*`) |
| DEVELOPER_API_ENDPOINTS   | see [Developer API Access](#developer-api-access) | Optional override. Also consumed by `dev-api-gateway` (shares this ConfigMap) -- exact `METHOD:/path` entries it forwards to the backend; everything else gets a 404 from the gateway. Malformed entries fail at startup |

### Updating Image Tags

After a new release, update the images across all deployments:

```bash
# Backend (API server + workers share the same image)
oc set image deployment/showroom-soundcheck-app \
  app=quay.io/rhpds/showroom-soundcheck-backend:v2.1.0 \
  -n showroom-soundcheck

oc set image deployment/showroom-soundcheck-orchestration-worker \
  worker=quay.io/rhpds/showroom-soundcheck-backend:v2.1.0 \
  -n showroom-soundcheck

oc set image deployment/showroom-soundcheck-check-worker \
  worker=quay.io/rhpds/showroom-soundcheck-backend:v2.1.0 \
  -n showroom-soundcheck

oc set image deployment/showroom-soundcheck-priority-check-worker \
  worker=quay.io/rhpds/showroom-soundcheck-backend:v2.1.0 \
  -n showroom-soundcheck

# Frontend
oc set image deployment/showroom-soundcheck-frontend \
  frontend=quay.io/rhpds/showroom-soundcheck-frontend:v2.1.0 \
  -n showroom-soundcheck
```

## Manifests

| File                        | Resource                                   |
|-----------------------------|--------------------------------------------|
| `namespace.yaml`            | Namespace                                  |
| `postgres-secret.yaml`      | Secret (DB credentials) — git-ignored      |
| `postgres-service.yaml`     | Headless Service (postgres)                |
| `postgres-statefulset.yaml` | StatefulSet (postgres)                     |
| `redis-deployment.yaml`     | PersistentVolumeClaim + Deployment (redis) |
| `redis-service.yaml`        | Service (redis)                            |
| `app-serviceaccount.yaml`   | ServiceAccount (OAuth redirect annotation) |
| `app-oauth-secret.yaml`     | Secret (proxy session cookie) — git-ignored |
| `app-secret.yaml`           | Secret (demo team email roster + optional, unrelated internal `API_KEY`) — git-ignored |
| `app-developer-api-key-secret.yaml` | Secret (`DEVELOPER_API_KEYS` for external developers) — git-ignored, optional |
| `app-configmap.yaml`        | ConfigMap (shared backend/worker/dev-api-gateway settings) |
| `app-deployment.yaml`       | Deployment (FastAPI backend)               |
| `app-service.yaml`          | Service (backend HTTP)                     |
| `frontend-deployment.yaml`  | Deployment (SvelteKit frontend)            |
| `frontend-service.yaml`     | Service (frontend HTTP)                    |
| `worker-deployment.yaml`    | Deployments (orchestration, check and priority-check workers)|
| `dev-api-gateway-deployment.yaml` | Deployment (developer-API gateway, same backend image, different command) |
| `dev-api-gateway-service.yaml`  | Service (gateway port 8001)           |
| `oauth-proxy-deployment.yaml` | Deployment (OAuth proxy)                 |
| `oauth-proxy-service.yaml`  | Service (proxy port 4180)                  |
| `app-route.yaml`            | Route (TLS edge → proxy, human UI)         |
| `app-api-route.yaml`        | Route (TLS edge → dev-api-gateway, developer API) |
| `app-pdb.yaml`              | PodDisruptionBudget (backend availability) |
| `networkpolicy.yaml`        | NetworkPolicies (ingress restrictions, incl. router → dev-api-gateway → backend for the developer Route) |

## How the OAuth Proxy Works

```
Internet → Route (edge TLS)
            → Service :4180
              → oauth-proxy :4180  ← authenticates against OCP OAuth
                → frontend :5173   ← only reachable after auth
                    → backend :8000  ← /api requests proxied by frontend
```

1. The Route terminates external TLS at the edge and routes to the Service on port 4180.
2. The Service forwards to the `oauth-proxy` sidecar on port 4180.
3. The proxy validates the user's OCP session. Unauthenticated users are
   redirected to the OpenShift login page.
4. Authenticated requests are forwarded to the frontend on port 5173.
5. The frontend serves static assets directly and reverse-proxies `/api`
   requests to the backend on port 8000.

The serving certificate for the proxy is automatically provisioned by
OpenShift via the `service.beta.openshift.io/serving-cert-secret-name`
annotation on the Service.

### API access with a Bearer token

Browser users log in as above. API clients such as RHDP Flow QA can't follow
the login redirect, so the proxy also accepts a Bearer token on `/api/`
(`-openshift-delegate-urls`). It validates the token with a TokenReview, then
checks that the caller can `get` services in this namespace.

The proxy's service account needs permission to run those reviews. A cluster
admin grants it once per namespace:

```bash
oc adm policy add-cluster-role-to-user system:auth-delegator \
  -z showroom-soundcheck-proxy -n showroom-soundcheck-dev
```

To issue a token for a client, create a service account it can use and give it
read access to services in the namespace:

```bash
NS=showroom-soundcheck-dev
oc create serviceaccount soundcheck-api-client -n "$NS"
oc create role soundcheck-api-client --verb=get --resource=services -n "$NS"
oc create rolebinding soundcheck-api-client --role=soundcheck-api-client \
  --serviceaccount="$NS:soundcheck-api-client" -n "$NS"
oc create token soundcheck-api-client -n "$NS" --duration=8760h
```

The client sends it as `Authorization: Bearer <token>`. For Flow, that's the
`SOUNDCHECK_TOKEN` secret value. A request without a valid token still gets the
login redirect, so `/api` is never open to anonymous callers.

Check it from outside the cluster:

```bash
curl -s -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer $TOKEN" \
  https://showroom-soundcheck-dev.apps.ocpv-infra01.dal12.infra.demo.redhat.com/api/ping
```

`200` means the token got through. `302` means the token is missing or invalid,
or the auth-delegator grant above hasn't been made. `403` means the token is
valid but can't `get` services in the namespace.

## Developer API Access

External developers integrating with Soundcheck have no OpenShift cluster
account, so they can't go through the oauth-proxy's browser login. Rather
than bolting a credential check onto the backend itself (which would force
the oauth-proxy-authenticated browser UI to *also* start carrying an API key,
just to prove it's still the trusted caller), machine traffic gets its own
dedicated front door that mirrors the human one's shape:

```
Internet → showroom-soundcheck-api Route (edge TLS) → dev-api-gateway Service :8001 → backend Service :8000
```

`dev-api-gateway-deployment.yaml` runs a small standalone reverse proxy
(`backend/soundcheck/dev_api_gateway.py` -- same backend container image,
different `command`, no DB/Redis/Babylon access) that:

1. Validates `X-API-Key` against `DEVELOPER_API_KEYS` (constant-time compare).
2. Only forwards requests matching an exact `DEVELOPER_API_ENDPOINTS` entry --
   method *and* path. Everything else gets a `404` from the gateway without
   ever reaching the backend. See [The exposed contract](#the-exposed-contract)
   below.
3. Strips the caller's `X-API-Key` and, when the backend has its own
   `API_KEY` set, substitutes that on the upstream hop. The developer key is
   never forwarded; without the swap the backend's `api_key_guard` would
   reject every mutating developer request, since most exposed paths are
   `POST`/`PATCH`/`DELETE`.
4. Streams the request/response through as-is (including SSE, for live
   session-progress streaming over `/api/sessions/{id}/stream`).

The backend's own `api_key_guard` (`backend/soundcheck/main.py`) is a
separate, pre-existing feature (an optional `API_KEY` for mutating requests)
that knows nothing about `DEVELOPER_API_KEYS` -- the gateway bridges the two
via the swap in step 3 rather than teaching the backend about developer
keys. The frontend carries the same `API_KEY` for the same reason.
`NetworkPolicy` already guarantees the backend is unreachable except via
`frontend` or `dev-api-gateway` pods, so each front door owns its own
external auth scheme without the other needing to know it exists.

This gateway is **server-to-server only** and sets no CORS headers, so a
browser calling the `api-` Route directly will fail preflight. Browser
traffic belongs on the human Route, where the backend's `CORS_ORIGINS`
applies.

### The exposed contract

`DEVELOPER_API_ENDPOINTS` is an **exact, method-aware allowlist**, not a set
of path prefixes. A developer key reaches these eight endpoints and nothing
else:

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/health` | backend readiness preflight |
| `POST` | `/api/sessions` | create a check session |
| `GET` | `/api/sessions/{session_id}` | full detail, for failure reporting |
| `GET` | `/api/sessions/{session_id}/summary` | the polling endpoint |
| `PUT` | `/api/groups/by-key/{external_key}` | create or reconcile a keyed group (idempotent; the body is the full desired source set) |
| `POST` | `/api/groups/{group_id}/runs` | start one run over all or some sources; returns `202` + `run_id`; `priority` `normal`\|`high` |
| `GET` | `/api/groups/{group_id}/summary` | per-source verdict of the newest sessions, for polling |
| `GET` | `/api/groups/summaries?external_keys=...` | the same for up to 100 keyed groups |

Deliberately **not** exposed, despite living under the same paths:

| Method | Path | Why not |
|---|---|---|
| `DELETE` | `/api/sessions/{id}` | hard-deletes any session by ID; no ownership check |
| `PATCH` | `/api/sessions/{id}/pin` | mutates UI state |
| `POST` | `/api/sessions/{id}/clone` | not needed by any machine client |
| `GET` | `/api/sessions` | lists **every** session in the system |
| `GET` | `/api/sessions/{id}/stream` | SSE; see the polling guidance below |
| `GET` | `/api/sessions/stream/status`, `/api/groups/stream/status` | multiplexed SSE for the UI's list pages. Kept to two path segments so the `{session_id}` rule above can never match it |
| *(others)* | `/api/groups/...` | list, detail, rename, pin, add/remove source, delete, `run`, `run-source`, `sync-metadata`: UI operations. Only the four routes above are open, and `PUT` only for groups that carry an external key |
| `GET` | `/api/workshops`, `/api/config/clusters` | live multi-cluster Babylon state |

**Matching rules.** Paths compare segment by segment. A `{name}` segment
matches exactly one non-empty segment. Trailing slashes do **not** match --
Starlette's router answers those with a 307 rather than the resource, so
forwarding one would only relay a redirect carrying the backend's in-cluster
host. `HEAD` is matched against the `GET` rule (RFC 9110). Dot-segments are
rejected outright.

**Rejections are `404`, never `405`**, even when only the method is wrong.
OWASP's REST guidance suggests 405 for a disallowed method, but that assumes
the allowlist sits behind authentication. Here it runs *before* the key
check, so a 405 -- and the `Allow` header the backend sends with it -- would
tell an unauthenticated caller exactly which endpoints and methods exist.
This is a deliberate deviation.

**Adding a backend route does not expose it.** The allowlist is closed by
default, so widening it is a deliberate config change that someone reviews.
If you add an entry, it is a security decision: prefer the narrowest
method+path that does the job.

> **Known gap.** `GET /api/sessions/{id}` returns `resource_metadata`, which
> for a GUID-resolved session includes the requester's email, who ordered the
> environment, and its stated purpose. A developer key issued for
> health-checking can therefore read that for any session whose ID it knows.
> Tekton needs this endpoint, so scoping alone cannot close it; redaction is
> tracked separately. URL-only sessions carry none of this metadata.

**We deliberately did *not* use the oauth-proxy's `-skip-auth-regex` flag to
bypass auth on a shared host/path instead.** `openshift/oauth-proxy` doesn't
strip client-supplied `X-Forwarded-User`/`X-Forwarded-Email`/
`X-Forwarded-Access-Token` headers on `-skip-auth-regex`-whitelisted paths
([CVE-2026-49331](https://access.redhat.com/security/cve/cve-2026-49331)), so
an unauthenticated caller could forge identity headers on any bypassed path.
A dedicated Route that never touches `oauth-proxy` avoids this class of issue
entirely.

### Setup

1. Set up `DEVELOPER_API_KEYS` in `app-developer-api-key-secret.yaml` (one
   key per external consumer).
2. `oc apply -f deploy/` (or re-apply after adding the secret).

If you also set `API_KEY` in `app-secret.yaml`, no extra step is needed
here: the gateway already reads that secret and will start sending it
upstream automatically.

### Usage (external developer)

```bash
curl -H "X-API-Key: <your-key>" \
  https://api-showroom-soundcheck-dev.apps.ocpv-infra01.dal12.infra.demo.redhat.com/api/sessions
```

### Running a check from CI

The intended shape for a pipeline gate (Tekton, GitHub Actions, Jenkins).
These are exactly the four endpoints in the default
`DEVELOPER_API_ENDPOINTS` allowlist.

```
1. GET  /api/health                  -> backend + Postgres + Redis ready?
2. POST /api/sessions                -> 201, session_id + Location + Retry-After
3. loop GET {Location}               -> until .terminal == true
4. classify .status / .reason        -> exit 0 or 1
```

```bash
GW=https://api-showroom-soundcheck-dev.apps.ocpv-infra01.dal12.infra.demo.redhat.com
KEY=<your-key>

# Preflight. 503 => Postgres/Redis down, so checks could never run;
# fail here rather than creating a session that can only time out.
curl -sf "$GW/api/health" -H "X-API-Key: $KEY"

# Create. Keep the response headers, not just the body.
curl -s -D headers.txt -X POST "$GW/api/sessions" \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"urls":["https://showroom-a.../"],"name":"ci-run-42"}'
# HTTP/1.1 201 Created
# location: /api/sessions/<id>/summary      <- poll here (relative)
# retry-after: 5                            <- first poll delay, seconds

# Poll until terminal.
curl -s "$GW/api/sessions/<id>/summary" -H "X-API-Key: $KEY"
```

**Poll `/summary`, not `GET /api/sessions/{id}`.** The latter returns the
session plus every target *and* every result on each poll; for a 50-seat
workshop that is a large payload several times a minute to read one field.
`/summary` is a fixed size regardless of how many showrooms are involved --
targets are tallied in SQL rather than returned. Measured on a 5-URL session:
373 bytes versus 7178, and only the latter grows with seat count:

```json
{"session_id":"...","status":"completed","reason":"ok","terminal":true,
 "counts":{"healthy":5,"unhealthy":0,"degraded":0,"error":0,
           "provisioning":0,"pending":0,"queued":0,"running":0},"total":5, ...}
```

While a session is still running its `status` moves through `pending`,
`queued` and `running` before it is terminal -- `pending` is "created, not yet
claimed", `queued` is "claimed and its checks are waiting for workers", and
`running` is "checks are executing". Loop on `terminal`, not on a list of
statuses, so a new non-terminal state never stalls the poll.

Fetch the full session once *after* the loop, only on failure, for the
per-target error detail.

**Exit on `terminal`, branch on `reason`.** `status` is binary
(`completed`/`failed`) for the UI; `reason` says why, and different causes
warrant different responses:

| `reason` | Meaning | CI should |
|---|---|---|
| `ok` | every target healthy | pass |
| `unhealthy` | reachable but unhealthy/degraded | **fail** -- a real problem |
| `unresolved` | URL unreachable, or a GUID matched nothing | fail; check the input |
| `not_ready` | targets still provisioning, or the Workshop is scheduled and has no instances yet -- too early, not broken | retry later |
| `timed_out` | abandoned mid-run by the stale-session sweep | retry |
| `null` | not finished yet (`terminal` is `false`) | keep polling |

Treating `timed_out` as a hard failure is the common mistake: the run was
abandoned server-side (a check job was lost, no check progress for 10 minutes, or older than 120) and
proves nothing about the showrooms. `not_ready` only arises from the GUID/workshop/pool resolution
path -- URL-only sessions never produce it.

**Use polling, not SSE.** `/api/sessions/{id}/stream` works through the
gateway, but it closes after an internal 600s cap *without* emitting a
terminal event, so a client cannot distinguish "finished" from "gave up" --
the worst failure mode for a gate, since it would pass a check that never
completed. Sessions finish in seconds, so polling costs only a few requests.
Stream alongside for live log output if you want, but take the verdict from a
poll.

**URLs are validated at `POST`, against `ALLOWED_URL_PATTERNS`.** A hostname
outside the allowlist is rejected synchronously:

```json
{"detail": "URL hostname not in allowlist: https://example.com/"}
```

That is a `422` and means *the pipeline is misconfigured*, not that the
showroom is unhealthy -- surface the `detail` string and don't retry. A URL
your pipeline discovered perfectly correctly will still be rejected if its
hostname isn't in this deployment's allowlist.

### Rotating a developer's key (no downtime)

1. Append the new key to the comma-separated `DEVELOPER_API_KEYS` value and
   `oc apply`.
2. Have the developer switch to the new key and confirm it works.
3. Remove the old key from `DEVELOPER_API_KEYS` and `oc apply` again.

## Workers

The app uses [SAQ](https://github.com/tobymao/saq) (Simple Async Queue) backed
by Redis for background task processing. Three worker deployments handle different
workloads:

**orchestration-worker** — Coordinates group runs and session fan-out. Low CPU,
needs access to Babylon kubeconfigs for metadata resolution.

**check-worker** — Executes individual HTTP health checks. Higher concurrency,
network-bound. Does not need kubeconfig access.

**priority-check-worker** — Runs the same `check_target` task from a second queue,
`checks-priority`. SAQ has no job priority and `checks` is one FIFO, so a run of
hundreds of targets (each broken showroom holds a slot for `QA_HEALTHCHECK_TIMEOUT`)
would make a one-workshop re-run wait behind it. Runs started with
`POST /api/groups/{id}/runs` and `priority: "high"` use this queue instead.
Low concurrency (`PRIORITY_CHECK_CONCURRENCY`, default 5). It needs a NetworkPolicy
rule to Redis and Postgres like the other workers (already in `networkpolicy.yaml`).
Until it is deployed, `priority: "high"` jobs sit unprocessed, so deploy it
**before** a client starts sending that value. The orchestration queue is still
shared, so a priority run's session setup queues behind other sessions' setup jobs
(cheap and quick, but not free).

All workers use the same backend container image — only the entrypoint
command differs.
