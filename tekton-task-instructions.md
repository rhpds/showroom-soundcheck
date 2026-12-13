# Build a Tekton Task: Soundcheck showroom health gate (URL-only)

You are implementing a single reusable Tekton `Task` that calls the **Showroom
Soundcheck developer API gateway** to health-check one or more showroom URLs,
and fails the TaskRun if any of them is unhealthy.

This document is self-contained. Every API behaviour described below was
verified against a running Soundcheck instance — the status codes, error
strings and timings are observed, not inferred. Trust them over any
assumption you might otherwise make about how the API "probably" works.

---

## 1. Context

Soundcheck resolves showroom environments and runs async health checks against
them. Normally it resolves Babylon GUIDs / workshop GUIDs / resource pools to
URLs itself.

**In this integration none of that applies.** Your upstream pipeline has
*already discovered the showroom URL(s)*. You pass URLs directly. There is no
GUID, no workshop GUID, no resource pool, and no Babylon cluster involved.

This matters more than it first appears — see §3.3 and §6.

### Request path

```
Tekton Step → https://<gateway-host>/api/sessions   (X-API-Key)
                     ↓
              dev-api-gateway  (validates key, scopes paths)
                     ↓
              Soundcheck backend → async health checks
```

The gateway forwards an **exact, method-aware allowlist** — by default only
the four endpoints this Task needs:

```
GET  /api/health
POST /api/sessions
GET  /api/sessions/{session_id}
GET  /api/sessions/{session_id}/summary
```

Anything else returns `404` **from the gateway**, without reaching the
backend — including every `DELETE`/`PATCH`, all of `/api/groups`,
`GET /api/sessions` (the list endpoint), `/api/sessions/{id}/stream`, and
`/api/workshops`. A `404` on a path you expected to work usually means it
isn't in the allowlist, not that the resource is missing.

Trailing slashes are not matched (`/api/health/` → `404`), and a disallowed
method returns `404` rather than `405`.

---

## 2. Authentication

Send the key as an `X-API-Key` header on every `/api/*` request.

```
X-API-Key: <developer key>
```

**Requirements:**

- The key MUST come from a Kubernetes `Secret`, exposed to the Step as an env
  var via `secretKeyRef`.
- It MUST NOT be a Tekton `param`. Params are stored in the TaskRun CR and
  echoed by `tkn describe` / the Tekton Dashboard, which would leak the key to
  anyone with read access to the namespace.
- Do not log the key. Do not echo the full curl command with the header
  interpolated.

`GET /healthz` on the gateway needs **no** key. `GET /api/health` checks the
*backend* and does need the key. Use both — see §4.1.

---

## 3. API contract (verified)

### 3.1 Create a session

```
POST /api/sessions
Content-Type: application/json
X-API-Key: <key>

{"urls": ["https://showroom-a.../", "https://showroom-b.../"], "name": "optional label"}
```

Success → **`201`**:

```json
{"session_id": "dc986297-d1bf-4aa1-a7d6-45d40eaa22fa"}
```

Response headers (verified):

```
HTTP/1.1 201 Created
location: /api/sessions/dc986297-.../summary
retry-after: 5
```

Notes, all verified:

- `urls` is an **array**; up to 500 entries, each ≤ 2048 chars.
- `name` is optional and free-text; use it to label the run (e.g. the
  PipelineRun name) so a human can find the session in the Soundcheck UI.
- `Location` is the **poll URL**, as a *relative* reference. Resolve it against
  your `gateway-url` (`"$GATEWAY$LOCATION"`). It is relative on purpose: an
  absolute URL would carry the backend's in-cluster host, which you cannot
  reach. Prefer following it over hand-building the path.
- `Retry-After` is the suggested first poll delay in seconds. Prefer it over a
  hardcoded interval, falling back to your `poll-interval` param if absent.
- Response body is *only* `session_id`. There is no status in the create
  response.

### 3.2 Poll for the verdict

Poll the **summary** endpoint (the one `Location` points at):

```
GET /api/sessions/{session_id}/summary
X-API-Key: <key>
```

```json
{"session_id":"10981ce5-...","name":"phase1-e2e","display_label":"user1, user2",
 "status":"completed","reason":"ok","terminal":true,
 "counts":{"healthy":2,"unhealthy":0,"degraded":0,"error":0,
           "provisioning":0,"pending":0,"queued":0,"running":0},
 "total":2,"created_at":"...","completed_at":"..."}
```

| Field | Use |
|---|---|
| `terminal` | `true` once finished — **this is your loop exit condition** |
| `status` | `completed` \| `failed` once terminal; `pending` \| `queued` \| `running` before that |
| `reason` | why (§3.3) — `null` until terminal |
| `counts` | per-status tally, for the summary line you print |
| `total` | number of targets |

**Use `/summary`, not `GET /api/sessions/{id}`.** The latter returns the
session plus every target *and* every check result on each poll; for a 50-URL
session that is a large payload several times a minute to read one field. The
summary is a fixed size regardless of URL count — targets are tallied in SQL,
not returned. `terminal` also saves you hardcoding the set of finished states.

Fetch `GET /api/sessions/{id}` **once, after the loop**, only when you need
per-target detail for the failure report (§4.4).

`GET` with an unknown session id → `404` (both endpoints).

### 3.3 Status and reason semantics — the important part

`status` is a **verdict**, not just a lifecycle marker, and `reason` says why.

For **URL-only sessions** the outcome is binary, verified end to end:

| Target statuses | `status` | `reason` |
|---|---|---|
| all `healthy` | `completed` | `ok` |
| any `unhealthy` / `degraded` | `failed` | `unhealthy` |
| any `error` (DNS / unreachable) | `failed` | `unresolved` |

So: **`status == "completed"` → exit 0, `failed` → exit 1.** No client-side
aggregation of `targets[]` is needed to reach the verdict.

`reason` is what you should put in the failure message, and what distinguishes
"the showroom is broken" from "the URL never resolved" — a different team fixes
each. The full set:

| `reason` | Meaning | Retryable? |
|---|---|---|
| `ok` | every target healthy | n/a |
| `unhealthy` | reachable but unhealthy/degraded | **no** — real failure |
| `unresolved` | URL unreachable, or a GUID matched nothing | no |
| `not_ready` | targets still provisioning, or the Workshop is scheduled and has no instances yet — too early, not broken | yes |
| `timed_out` | abandoned mid-run and swept server-side | yes |
| `null` | not finished yet (`terminal` is `false`) | — |

> **Why URL-only is simpler.** When Soundcheck resolves GUIDs it can produce
> targets with status `provisioning` (environment not built yet), which yields
> `reason: "not_ready"`. That **cannot occur here**: `provisioning` is only set
> by the GUID/pool resolution path, and URL targets are created directly. This
> is enforced by a backend test (`test_session_verdict.py`), not just a
> convention. You may still *log* `not_ready` defensively if you like, but do
> not build logic around it.

The one reason you must handle beyond `ok`/`unhealthy`/`unresolved` is
`timed_out` — see §6.1.

### 3.4 Observed timing

A 2-URL session completed in **~5 seconds** (3 polls at 2s). A 5-URL
GUID-resolved session took ~20s; URL-only is faster because it skips Babylon
resolution. Individual probes returned in 800–880 ms.

Size your defaults accordingly: a 5s poll interval and a 10-minute timeout are
generous. Do not default the timeout to an hour.

---

## 4. Required call sequence

```
1. GET  /healthz                           (no key) → gateway reachable?
   GET  /api/health                        (key)    → backend ready?
2. POST /api/sessions                      (key)    → session_id + Location + Retry-After
3. loop: GET {Location}                    (key)    → until .terminal == true
4. classify status/reason → write results → exit 0 or 1
```

### 4.1 Step 1 — preflight

Two probes, both cheap:

| Request | Key? | Proves |
|---|---|---|
| `GET {gateway}/healthz` | no | the gateway process is up |
| `GET {gateway}/api/health` | yes | the backend is up, with Postgres + Redis |

Run both before the POST. `/healthz` isolates connectivity/URL problems from
auth problems (it needs no key, so a failure there is never about the key).
`/api/health` is the one that matters — it returns `503 {"status":"degraded",
"unavailable":[...]}` when Postgres or Redis is down, which means checks would
never run. Failing here avoids creating an orphan session that can only time
out.

A `401` on `/api/health` means a bad key: report that specifically rather than
as a generic preflight failure.

### 4.2 Step 2 — create

POST as in §3.1. Treat any non-`201` as an immediate, non-retryable failure and
**print the response body** — the backend returns actionable messages (§6.2).

Capture the `Location` and `Retry-After` response headers, not just the body.

### 4.3 Step 3 — poll

- Poll the URL from `Location`, resolved against your `gateway-url`. Fall back
  to `/api/sessions/{id}/summary` only if the header is absent.
- **Terminal when `.terminal == true`.** Don't re-derive it by comparing
  `status` against a hardcoded list.
- Use `Retry-After` from the create response as the initial delay; fall back to
  the `poll-interval` param.
- Enforce your own deadline, and make it **shorter than the Task `timeout`**.
  If Tekton kills the TaskRun on timeout it deletes the pod, and **the logs go
  with it** — you lose exactly the diagnostic output someone needs. Exiting
  yourself preserves the log and lets you print a clear timeout message.
- Suggested cadence: start at `Retry-After`, back off to a 10s ceiling.

**Use polling, not SSE.** Soundcheck does expose
`GET /api/sessions/{id}/stream` (SSE), and it works through the gateway — but
the stream closes silently after an internal 600s cap *without emitting a
terminal event*. A client cannot distinguish "finished" from "gave up", which
is the worst possible failure mode for a CI gate: it would pass a check that
never completed. Polling has no such ambiguity, is retry-safe across the two
HAProxy hops in front of the gateway, and costs only a handful of requests at
these timings. If you want live progress in the log, you may stream *in
addition* — but the verdict must come from a poll.

### 4.4 Step 4 — report and exit

Always print the one-line tally from `counts` (e.g. `3 healthy, 1 unhealthy,
0 error of 4`) — you already have it from the final poll, no extra request.

On `failed`, additionally fetch `GET /api/sessions/{id}` **once** and print a
per-target table: `status`, `url`, and `error_message` where present. The Task
log is the first place an engineer looks; a bare "exit 1" wastes their time.
This is the only call that needs the full payload, and it happens once per run
rather than once per poll.

Lead the failure output with `reason`, since it determines who acts:
`unhealthy` → the workshop owner; `unresolved` → whoever supplied the URL;
`timed_out` → re-run.

---

## 5. Task interface

### Params

| Param | Required | Default | Notes |
|---|---|---|---|
| `showroom-urls` | yes | — | `array`. Prefer a Tekton array param over a comma-joined string. |
| `gateway-url` | yes | — | e.g. `https://api-showroom-soundcheck-dev.apps.<cluster>` — no trailing slash. |
| `api-key-secret` | no | `soundcheck-api-key` | Secret name. |
| `api-key-secret-key` | no | `DEVELOPER_API_KEYS` | Key within the Secret. |
| `session-name` | no | `""` | Label for the Soundcheck UI; pass the PipelineRun name. |
| `poll-interval` | no | `5` | Seconds. Fallback only — prefer the `Retry-After` header. |
| `timeout` | no | `600` | Seconds; keep < Task `timeout`. |
| `fail-on-unhealthy` | no | `"true"` | `"false"` ⇒ report but always exit 0 (advisory mode). |
| `retryable-reasons` | no | `timed_out` | Comma-separated `reason` values treated as infrastructure flakes rather than check failures (§6.1). |

### Results

Tekton results are capped at **4096 bytes total** per TaskRun (Kubernetes
container termination-message limit), shared across all results. **Do not emit
the full session JSON as a result** — a 50-URL session will blow the cap and
fail the TaskRun with `Termination message above max allowed size`.

Emit small scalars only:

| Result | Example |
|---|---|
| `session-id` | `dc986297-…` |
| `status` | `completed` / `failed` |
| `reason` | `ok` / `unhealthy` / `unresolved` / `timed_out` |
| `healthy-count` | `4` |
| `total-count` | `5` |
| `session-url` | link to the session in the Soundcheck UI |

Emit `reason` as its own result: it lets a downstream task branch on *why* the
gate failed (e.g. auto-retry on `timed_out`, page someone on `unhealthy`)
without re-querying the API.

Full per-target detail belongs in **stdout**, not results.

---

## 6. Error handling — be precise here

### 6.1 Distinguish infrastructure flakes from real failures

A background sweep (`cleanup_stale_sessions`, cron every 5 min) marks a
`pending`, `queued` or `running` session as `failed` when a check job was lost
(a target still `running` over 6 minutes after it started), when no check has
made progress for **>10 minutes**, or when the session is older than 120
minutes. That is
**not** a health-check failure — the run was abandoned server-side and proved
nothing.

The API tells you directly: such sessions carry `reason: "timed_out"`. You do
not need to infer it from target state.

Treat any reason in `retryable-reasons` (default `timed_out`) as a flake:

```
Soundcheck run was abandoned server-side (reason: timed_out) — this does not
mean the showrooms are unhealthy. Re-run the pipeline.
```

Whether that exits non-zero is a policy choice; pair it with Tekton `retries`
so a transient sweep doesn't fail the build. **`unhealthy` must never be in
this list** — retrying a genuinely broken showroom just delays the failure.

### 6.2 Create-time failures are `422`, not check failures

URLs are validated **synchronously at POST**, against an allowlist
(`ALLOWED_URL_PATTERNS`). These are verified responses:

| Input | Status | Body |
|---|---|---|
| host not in allowlist | `422` | `{"detail":"URL hostname not in allowlist: https://example.com/"}` |
| missing scheme | `422` | `{"detail":"Invalid URL (must start with http:// or https://): showroom.redhatworkshops.io"}` |
| `urls` + `workshop_guids` together | `422` | `{"detail":"Provide only one of: URLs, ResourceClaim GUID, Workshop GUID, or ResourcePool name"}` |
| no input at all | `422` | `{"detail":"Provide at least one URL, GUID, Workshop GUID, or ResourcePool name"}` |

Surface the `detail` string verbatim. A `422` means *the pipeline is
misconfigured*, not that the showroom is unhealthy — the distinction is the
difference between "fix your Task params" and "page the workshop owner". Never
retry a `422`.

The allowlist point is the one most likely to bite you: a URL your pipeline
discovered perfectly correctly will still be rejected if its hostname isn't in
the Soundcheck deployment's `ALLOWED_URL_PATTERNS`. Make that explicit in the
error message you print.

Because `urls` is mutually exclusive with the GUID fields, **send only
`urls`** in the request body. Do not include empty `guids`/`workshop_guids`
keys "for completeness" — send the key only when non-empty.

### 6.3 HTTP status map

| Status | Meaning | Action |
|---|---|---|
| `201` | session created | proceed |
| `401` | bad/missing API key | fail, no retry |
| `404` on `/api/sessions/...` | unknown session id | fail |
| `404` on another path | path not exposed by gateway | fail; you called the wrong endpoint |
| `422` | invalid input (§6.2) | fail, no retry, print `detail` |
| `502` | backend unreachable | transient — retryable |
| `503` on `/api/health` | backend degraded (Postgres/Redis down) | fail preflight; checks can't run |
| `503` on `/api/sessions...` | gateway at capacity | transient — retryable, back off |

Use `curl -sS` (not `-f`) for requests whose body you need on error; `-f`
suppresses the body and you lose the `detail` message. Capture the status code
separately with `-w '%{http_code}'`.

---

## 7. Implementation constraints

- **Image:** `registry.access.redhat.com/ubi9/ubi-minimal` or similar. It has
  `curl` and `python3`. Do **not** assume `jq` is present — either use
  `python3 -c` for JSON parsing, or pick an image that documents `jq`. Don't
  install packages at runtime.
- **Shell:** `set -euo pipefail`.
- Build the JSON request body with `python3`/`jq`, never by string-concatenating
  URLs into a template — a URL containing a quote or backslash would produce
  malformed JSON or allow injection into the body.
- Quote all shell variable expansions.
- Write results with `printf '%s'` (no trailing newline) to
  `$(results.<name>.path)`.

---

## 8. Deliverables

1. `task-soundcheck.yaml` — the `Task`, per §5.
2. An example `Pipeline`/`PipelineRun` showing the Task consuming an upstream
   task's discovered URL(s), with `retries: 1` (covers transient `502`/`503`)
   and a commented-out `onError: continue` for advisory use.
3. An example `Secret` manifest (placeholder value) for the API key.
4. A short `README.md`: params, results, required Secret, the allowlist caveat
   from §6.2, and a worked example.

## 9. Acceptance criteria

- [ ] Happy path: all URLs healthy → `completed` / `ok`, exit 0, results
      populated including `reason`.
- [ ] Failure: one unreachable URL → `failed` / `unresolved`, exit 1,
      per-target table printed showing the `error_message`.
- [ ] Polls `/summary` (not the full session) — exactly one full
      `GET /api/sessions/{id}`, and only on failure.
- [ ] Follows the `Location` header rather than hand-building the poll path,
      resolving it as a relative reference against `gateway-url`.
- [ ] Honours `Retry-After` for the first poll delay.
- [ ] Loop exits on `.terminal == true`, not a hardcoded status list.
- [ ] Preflight catches a degraded backend (`/api/health` → `503`) before any
      session is created.
- [ ] `reason: timed_out` is reported as a retryable flake, not a check
      failure.
- [ ] `422` (allowlist / bad scheme): fails immediately with the `detail`
      string visible; does not poll; does not retry.
- [ ] `401`: fails with a clear auth message; key never appears in logs or in
      the TaskRun CR.
- [ ] Timeout: script exits on its own deadline *before* the Task timeout, with
      the session id and last-seen status in the log.
- [ ] `fail-on-unhealthy=false`: reports a failure but exits 0.
- [ ] Results stay well under 4096 bytes with 50 URLs.
- [ ] Multiple URLs in one session (not one session per URL).

---

## 10. Reference: verified end-to-end exchange

Captured from a live instance. Hostnames shortened; everything else verbatim.

```bash
GW=https://api-showroom-soundcheck-dev.apps.example.com
KEY=<developer key>

# 1. preflight
curl -s "$GW/healthz"                      # {"status":"ok"}  [200]  (no key)
curl -s "$GW/api/health" -H "X-API-Key: $KEY"   # {"status":"ok"}  [200]

# 2. create (URLs only) -- keep the response headers
curl -s -D headers.txt -X POST "$GW/api/sessions" \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"urls":["https://showroom-a.../","https://showroom-b.../"],"name":"tekton-ci"}'
```

```
HTTP/1.1 201 Created
location: /api/sessions/70f7cc4b-93b7-4bf2-a55c-86fd23ecf70d/summary
retry-after: 5

{"session_id":"70f7cc4b-93b7-4bf2-a55c-86fd23ecf70d"}
```

```bash
# 3. poll the advertised Location (relative -> resolve against $GW)
curl -s "$GW/api/sessions/70f7cc4b-.../summary" -H "X-API-Key: $KEY"
```

Observed sequence:

```
poll 1: status=running   reason=None terminal=False
poll 2: status=running   reason=None terminal=False
poll 3: status=completed reason=ok   terminal=True
```

Final summary body:

```json
{
  "session_id": "70f7cc4b-93b7-4bf2-a55c-86fd23ecf70d",
  "name": "doc-ref",
  "display_label": "user1, user2",
  "status": "completed",
  "reason": "ok",
  "terminal": true,
  "counts": {"healthy": 2, "unhealthy": 0, "degraded": 0, "error": 0,
             "provisioning": 0, "pending": 0, "queued": 0, "running": 0},
  "total": 2,
  "created_at": "2026-12-01T04:25:34.861109Z",
  "completed_at": "2026-12-01T04:25:37.608322Z"
}
```

Note `reason` is `null` while `terminal` is `false` — don't read it before the
loop ends.

A failing run (allowlisted hostname that does not resolve) reaches
`status: "failed"`, `reason: "unresolved"`, `counts.error: 1`. The per-target
detail, from the single post-loop `GET /api/sessions/{id}`:

```
error | Legacy probe 'showroom' unreachable: [Errno -2] Name or service not known; …
```

`tier_used` (on each target) reports which probe strategy succeeded (`2` =
Antora fallback, used when a showroom exposes no `ui-config.yml`). Useful
context for the log, but it **must not** affect pass/fail.
