# Soundcheck UI lag: investigation and plan (2026-12-09)

Status: **investigation complete. Reviewed and re-planned 2026-12-10** (see [section 0](#0-review-update-2026-12-10)). **Phases 0 to 4 are implemented on branch `perf/ui-lag-fixes`; Phase 5 (verify on dev) is outstanding.** See [Implementation status](#implementation-status-2026-12-10) for what was measured locally.

### Implementation status (2026-12-10)

Measured on a local stack (Postgres 16, Redis, real backend, real `server.js`, headless Chrome), **not on dev**, so treat them as evidence the fixes work, not as the Phase 5 numbers.

| Phase | Result |
|---|---|
| 0: list row settle uses `/summary` | done; fetch is a fixed-size summary instead of the full session |
| 1: Node server | 22 tests; shell plus 9 assets about 1,970 KB to about 148 KB with brotli; `304` revalidation is 0 bytes; proxy leak test fails on the old server |
| 2: slim payload, lazy detail, gzip | 400-target seed: 24.0 MB to 0.2 MB (7 KB gzipped); drawer detail about 19 KB on open |
| 3: delta SSE | 200-target live run: 39.7 MB to 0.65 MB over the stream (about 60x) |
| 4: rendering and navigation | 1,099-target session: DOM 20,052 to 1,970 nodes; tab switch (Healthy / All) 95-166 ms / 117-119 ms to 30-33 ms / 35-36 ms; progress bar only after 150 ms; hover preload fetches the session route chunks; workshops loads clusters and workshops concurrently when the URL has params, and skips the cluster request on a revisit |

Not done or not verified: the OAuth-proxy hop, a real 1,000+ target run, main-thread cost during a live large run, the workshops refresh pausing in a hidden tab (headless Chrome can't toggle `document.hidden`), and `qa_healthcheck` truncation (product decision).

- Environment tested: dev, `https://showroom-soundcheck-dev.apps.ocpv-infra01.dal12.infra.demo.redhat.com`
- Repo state when investigated: `main` @ `7338cba` ("live-update sessions and groups list status via SSE (#60)"), deploy manifests at `v1.9.0`
- Repo state at review: `main` @ `d494617` (#61 to #64 merged since), plus uncommitted edits to `frontend/src/lib/utils.ts` and `frontend/src/routes/workshops/+page.svelte`
- Method: read the frontend, backend and deploy code, then drove a logged-in Chrome over the DevTools Protocol (CDP) and measured network and render behaviour. Scripts are in the [appendix](#appendix-measurement-scripts).

---

## 0. Review update (2026-12-10)

Four commits landed after the investigation: #61 (split Queued from Running), #62 (session runtime column), #63 (modifier-click on list rows), #64 (lint cleanup). I re-checked every claim in this report against `d494617`. The dev site is behind Red Hat SSO, so I could not re-measure it from here; **all numbers below are still the 2026-12-09 measurements**, and I do not know which image tag dev currently runs (the manifests in `deploy/` still say `v1.9.0`).

**Still true, unchanged in the code:** the 8 MB session payload (`get_session`, `result_to_public` and `CheckResultPublic.detail` are untouched), no `Content-Encoding` or `Cache-Control` anywhere (`server.js`, `main.py` have no gzip or caching), the proxy leak (`proxyToBackend` still has no teardown), `precompress` not set, serial `getClusters()` then `listWorkshops()`, no GZip middleware.

**Changed or new:**

| # | Finding | Effect on the plan |
|---|---|---|
| 1 | **#62 added a new heavy call.** `handleSettled` in `sessions/+page.svelte` calls `getSession(id)` (the full payload, up to 8 MB) whenever a row on the list finishes, only to read `completed_at`. `GET /api/sessions/{id}/summary` already returns `completed_at` in a fixed size. | New **Phase 0**, a small frontend fix. |
| 2 | **#61 roughly doubled the live-run event rate.** Each target now publishes `target_started` (in `tasks/checks.py`) as well as `target_update`, and `stream_session` answers **every** event with a full `_sse_update` of the whole targets and results cache. Plus `targets_queued`, `session_queued` and `session_running` events (the last two do a full DB refresh). | Section 2.6 is upgraded from a hypothesis to the likely top cause for live runs of large sessions. Phase 2's SSE item becomes its own **Phase 3** with event coalescing. Still unmeasured, so a baseline is a pre-flight step. |
| 3 | The report said there are no `setInterval` timers in `frontend/src`. That was **wrong at `7338cba` too**: `workshops/+page.svelte` refreshes every 60 s (the documented REST-only exception in `AGENTS.md`). It runs in background tabs as well, and each tick is a live Kubernetes read. | Section 2.7 corrected; optional item in Phase 4. |
| 4 | #63 added `rowNavigate`, and the Name cell on the sessions and groups lists already contains a real `<a href>` (`session-link`, `group-link`). So "make rows real anchors" is moot. Also, `/session/[id]` has **no `+page.ts`**: its data is fetched in the component behind a skeleton, so hover preload can only warm the lazy JS chunk, not the data. | The preload item is rewritten in Phase 4. Do not add a blocking `load` to that route. |
| 5 | `workshops/+page.ts` does fetch clusters first on purpose (the default cluster list is needed to build the request when there are no URL params). The report's "run concurrently" is only valid when the URL already has params or `cluster`. | Phase 4 item split into the two cases plus a module-level cache. |
| 6 | `GET /api/sessions/{id}` is in the developer gateway's default allowlist and documented as "full detail, for failure reporting". `GET .../stream` is **not** exposed. | Removing `detail` by default is a breaking change; the UI opts out with a query parameter instead. SSE can change freely but old browser tabs can talk to a new backend during a rollout, so the new stream mode is opt-in. |
| 7 | `data` in `SessionContent.svelte` is already `$state.raw` (no deep proxy cost), and #64 added keys to the `{#each}` blocks. | Nothing to do; noted so nobody re-investigates. |
| 8 | Context7 and local checks on the Phase 2 and 1 designs: FastAPI's `GZipMiddleware` (`minimum_size`, `compresslevel`, `thread_minimum_size`) and Starlette 1.10 exclude `text/event-stream` by default, but Starlette is **not pinned** in `pyproject.toml`; SQLAlchemy's `defer(..., raiseload=True)` can skip loading the JSON column in the database; adapter-static's `precompress: true` generates `.br` and `.gz` files; SvelteKit's `data-sveltekit-preload-data` and `navigating` from `$app/state` cover the navigation items. | Reflected in the revised plan. |

The working-tree edits (`extractEnvironment` now takes the whole item) are unrelated to performance but touch `workshops/+page.svelte`, which Phase 4 also edits, so land them first.

---

## 1. Summary

The UI feels laggy when clicking around, and **no single frontend bug is responsible**. I looked for runaway effects, timers and listeners and found none (one 60 s refresh on the workshops page, see 2.7). The lag comes from four things:

1. **Some sessions are enormous.** The largest one measured has 1,099 targets and an **8.0 MB** JSON response, which took **2.9 s** to fetch. 7.2 MB of it is `results[].detail`, which the list view never shows. The page then renders about 20,600 DOM nodes.
2. **Nothing is compressed or cached.** Both the Node static server and the FastAPI backend send no `Content-Encoding` and no `Cache-Control`. A cold load of `/sessions` transfers about 2.0 MB, of which `patternfly.min.css` is 1.8 MB.
3. **The Node proxy leaks SSE connections.** When the browser closes an `EventSource`, the proxy never closes the upstream connection to the backend. Each leaked stream keeps a backend semaphore slot, a Redis subscription and a polling loop alive for up to 10 minutes. This was reproduced locally and not measured on dev.
4. **Every request costs about 250-275 ms of round-trip latency**, even for a 1 KB static file. Navigation is therefore sensitive to the number of sequential requests, and the route loaders block the page with no loading feedback.

Items 1-3 are fixable in code. Item 4 can only be mitigated: preload data, issue fewer sequential requests, and show feedback during loads.

Update 2026-12-10: a fifth cause is now likely for **live runs**: since #61 every target start and finish makes the SSE stream resend the whole session (section 2.6), and #62 added a list-page call that downloads a full session just to read one timestamp (section 0).

---

## 2. Findings with evidence

### 2.1 Session detail payload is huge

Measured through the browser (`fetch('/api/sessions/{id}')`):

| Session | Targets | Results | Payload | Fetch time | `detail` share |
|---|---|---|---|---|---|
| `0d35acb1-dade-42ba-8731-b6a5680cc541` (largest of the first 40) | 1,099 | 1,013 | **8,017 KB** | **2,946 ms** | 7,213 KB |
| First list row (earlier run) | 120 | 100 | 404 KB | 1,909 ms | 316 KB |
| Typical row | 20 | 20 | 133 KB | about 285 ms | 116 KB |
| Small row | 2 | 0 | 3 KB | about 280 ms | 0 |

Breakdown of the big session: targets 626 KB, results 7,390 KB, of which `detail` is 7,213 KB.
Largest keys inside `detail`:

| Key | Size |
|---|---|
| `qa_healthcheck` | 5,227 KB |
| `tabs` | 1,069 KB |
| `content_pages` | 560 KB |
| `content` | 99 KB |
| `config_url` | 79 KB |

Response `content-encoding` was `-` (none) for every one of these.

Why it matters: `GET /api/sessions/{id}` (`fetch_session_data` in `backend/soundcheck/services/session_service.py`, serialized by `session_to_public` / `target_to_public` / `result_to_public` in `routes/_serializers.py`) returns every result's full `detail`. The frontend only needs `detail` for the one target the user opens in `TargetDetail.svelte` (`let detail = $derived(result?.detail ?? null)`).

### 2.2 Rendering a large session is heavy

On the 1,099-target session:

- DOM nodes after render: **20,624**. The `{#each targets}` in `SessionContent.svelte` renders all targets, with no virtualization or windowing.
- Filter tab switches, measured as click to second `requestAnimationFrame`:

| Tab | Time | DOM nodes after |
|---|---|---|
| Issues (146 targets) | 34 ms | 2,923 |
| Healthy (895) | 186 ms | 17,120 |
| All (1,099) | 167 ms | 20,624 |

- Selecting a target to open the drawer: 22 ms (fine).
- These numbers are from a fast desktop. A slower machine or a bigger session will be worse.

The 120-target session took 1,424 ms from click to rendered, which is dominated by the fetch.

### 2.3 Static assets are uncompressed and uncacheable

Cold load of `/sessions` (cache cleared): 24 requests, **about 2,042 KB** transferred. All responses were HTTP/1.1, `content-encoding: -`, `cache-control: -`.

| Asset | Size | Time |
|---|---|---|
| `/patternfly.min.css` | **1,818 KB** | about 2.0 s |
| `RedHatText` / `RedHatDisplay` woff2 | 38 / 39 KB | about 0.27-0.55 s |
| `_app/immutable/chunks/DrFarQU7.js` | 64 KB | about 1.3 s |
| Everything else | under 30 KB each | about 0.25-1.0 s |

A **warm** reload (cache enabled, no cache-clear) still downloaded the same 2,042 KB, so the browser is not reusing anything. There is no `Cache-Control`, `ETag` or `Last-Modified`. Hashed `_app/immutable/*` files should be cacheable forever.

Cause: `frontend/.docker/server.js` (`serveFile`) only sets `Content-Type` and `Content-Length`.

### 2.4 The proxy leaks SSE streams

`proxyToBackend()` in `frontend/.docker/server.js`:

```js
const proxy = httpRequest(opts, (upstream) => {
  res.writeHead(upstream.statusCode, upstream.headers);
  upstream.pipe(res);
});
...
req.pipe(proxy);
```

Nothing destroys `proxy` or `upstream` when `res` or `req` closes (the browser calls `EventSource.close()`, navigates away or the tab closes). The backend only learns about it through `request.is_disconnected()` when its own socket drops. With the upstream still open, the stream keeps running until `MAX_WAIT_SECONDS` (600 s) or until it completes.

Local reproduction (`/tmp/leaktest.mjs`, see appendix): a fake SSE backend, with the real `server.js` as the proxy. Ten streams were opened through the proxy and then destroyed on the client side:

```
backend open after 10 client opens : 10
backend open 2.5s after client closed all: 10 (peak 10)
```

Expected after the fix is 0. Related backend limits: `MAX_SSE_CONNECTIONS` defaults to 200 (`sse_capacity_guard`), and each `/{id}/stream` holds a Redis `pubsub` subscription and runs its loop. On a deployment with `replicas: 1` for the backend, clicking through in-flight sessions repeatedly could build up leaked streams. Whether this is the dominant cause on dev is **not measured**.

The list pages use the multiplexed `/stream/status` endpoint, which opens at most one stream per page. The per-session `/{id}/stream` is only opened for `pending`/`running` sessions on the detail page. All sessions in my sample were `completed` or `failed`, so no SSE connections were opened during my click-through (`EventSource total opened: 0`).

### 2.5 Latency floor and blocking route loads

- `GET /api/ping`: 274, 274, 815, 274, 274 ms. `/favicon.svg` (static, no-store): about 273 ms every time. `GET /api/sessions?page=1&per_page=20`: 280, 281, 281, 282, 303 ms.
- That is about 270 ms of round-trip time to the cluster regardless of work done, so it is not backend slowness. Occasional spikes (815 ms ping, 760-790 ms on some list loads) are unexplained and may be OAuth proxy or network jitter.
- `sessions/+page.ts`, `groups/+page.ts` and `workshops/+page.ts` are `load` functions that block navigation until the API answers. The old page stays visible with no indicator.
- Measured click-to-ready:

| Navigation | Time | Notes |
|---|---|---|
| Sessions list to back | 280-800 ms | |
| Sidebar to Groups | 1,109 ms | lazy chunk (816 ms TTFB) then API |
| Sidebar to Workshops | 1,419 ms | chunk, then `clusters`, then `workshops` (two sequential API calls in `+page.ts`) |

- Opening the first session: 510 ms to ready. My later "20 ms" readings for rows 1-3 were wrong, because my ready-selector (`.session-header`) also matches the loading skeleton. The real figure is the API round trip plus render, about 0.5-1 s, and 3 s for the big one.
- Only the sidebar has `data-sveltekit-preload-data="hover"`. Table rows use `onclick` on the `<tr>` (now via `rowNavigate`, #63), so there is no hover preload for session or group rows. The Name cell does contain a real anchor. `/session/[id]` has no `+page.ts`, so preloading it would only fetch the lazy JS chunk; the session data is fetched by `SessionContent.svelte` behind a skeleton.

### 2.6 Running-session SSE payloads (from code only, not measured)

`_sse_update()` in `backend/soundcheck/routes/sessions.py` builds a `SessionUpdate` from the **entire** `targets_cache` and `results_cache` on every event the stream handles, including each result's `detail`. For a running session like the 1,099-target one, that is potentially several MB re-sent per event, and the frontend's `applySessionUpdate` replaces `data` wholesale and re-derives everything (sort, filter, counts). This is the most likely source of lag **during a live run** of a large session. It needs to be measured against a running session before and after the fix.

**Update 2026-12-10 (#61):** `check_target` now publishes `target_started` when a worker picks a target up, in addition to `target_update` when it finishes, and `stream_session` handles both (and `targets_queued`) with a full `_sse_update`. A run of N targets therefore produces about 2N full snapshots instead of N. Only the targets array of the big session is already 626 KB, so the start phase alone is on the order of hundreds of MB over one connection (estimate: 1,099 events times 626 KB), before results and their `detail` accumulate. Total bytes grow roughly with N squared. The same stream is also opened by the workshops page for each in-flight check (`checkStatuses.svelte.ts`), which parses every full payload only to read `session.status`.

### 2.7 Things I checked that are fine

- Timers and observers in `frontend/src` (grep, re-run 2026-12-10): SSE backoff `setTimeout`s in `listStatuses.svelte.ts`, `checkStatuses.svelte.ts`, `SessionContent.svelte` and `group/[id]/+page.svelte`; a 1.5 s copy-feedback timeout in `TargetDetail.svelte`; a `ResizeObserver` with `requestAnimationFrame` in `WorkshopTimeline.svelte` (debounced); media-query `change` listeners in `+layout.svelte`; and **one `setInterval`**: the 60 s auto-refresh in `workshops/+page.svelte` (the documented REST-only exception; not paused in background tabs). The original wording "no `setInterval`" was incorrect. None of these looked like a lag source.
- `listStatuses.svelte.ts` (list status manager): one multiplexed stream per list page, backoff then resnapshot then reopen, and it follows `AGENTS.md`.
- `sessions/+page.svelte` effects use `untrack` correctly and no effect loop was observed.
- Backend list query (`load_sessions_paginated`) is a count plus a paged select with `ORDER BY pinned DESC, created_at DESC`. Response is 8 KB for 20 rows, and server time is hidden under the 270 ms RTT. I did not check DB indexes or query plans.
- No long main-thread tasks were recorded during navigation between list pages. (The observer returned `[]` in one run and nothing in the big-session run, so the long-task data is inconclusive for the big session.)

---

## 3. Plan

Revised 2026-12-10 after the review in [section 0](#0-review-update-2026-12-10). Phases are sequential and each is one PR (phases 0 to 2 are independent of each other and could be reordered; phase 3 depends on 2; phase 5 is last). Every phase ends with `make check`, `cd backend && python -m pytest` and `cd frontend && npm run check`.

Ordering rationale: phase 0 is a 30-line fix for a regression introduced after the investigation; phase 1 is the cheapest big win for every user; phases 2 and 3 fix the payload and the live-run stream; phase 4 is polish that matters less once the payload is small.

### Pre-flight (before any code)

- [ ] Land or park the uncommitted work in `frontend/src/lib/utils.ts` and `frontend/src/routes/workshops/+page.svelte` (the `extractEnvironment` change). Phase 4 edits `workshops/+page.svelte` and `+page.ts`, so avoid conflicts.
- [ ] Find out which image tag dev runs. The manifests in `deploy/` still say `v1.9.0`, but dev already ran #60 and may run #61 to #64. All SSE behaviour changed in #61, so the baseline must come from the version under test.
- [ ] Capture the **missing baseline: a running large session.** Create a URL-only session with a few hundred URLs (or re-run the 1,099-target one if its sources still resolve). With CDP, record `Network.eventSourceMessageReceived` for the `/stream` request: event count, bytes per event, total bytes, and main-thread long tasks. Add this as `sse.mjs` to the appendix. Without it, phase 3 has no before/after.
- [ ] For the 8 MB session, split server time from transfer time (`curl -w '%{time_starttransfer} %{time_total}'` against the gateway or from inside the cluster). The report assumed server time is hidden under the 270 ms RTT, which is untested for an 8 MB `SessionDetail` (pydantic validation of `dict[str, Any]` plus JSON encoding is not free).

### Phase 0: stop the list page fetching full sessions (regression from #62)

Frontend only.

- [ ] `frontend/src/lib/types.ts`: add `SessionSummary`, mirroring `schemas.SessionSummary` (`session_id, name, display_label, status, reason, terminal, counts, total, created_at, completed_at`).
- [ ] `frontend/src/lib/api.ts`: add `getSessionSummary(sessionId, init?)` calling `GET /sessions/{id}/summary`.
- [ ] `frontend/src/routes/sessions/+page.svelte`, `handleSettled`: call `getSessionSummary` instead of `getSession`. It only reads `completed_at`, and today each row that settles while the page is open downloads the whole session (up to 8 MB). Keep the existing no-retry-timer behaviour (AGENTS.md: no polling).
- [ ] `grep -rn "getSession(" frontend/src` afterwards: the only remaining caller should be `SessionContent.svelte`.

### Phase 1: delivery fixes in the Node server (small, low risk, high impact)

File: `frontend/.docker/server.js` (unchanged since the investigation).

- [ ] **Stop the SSE leak.** In `proxyToBackend`:
  - `res.on('close', () => { if (!res.writableFinished) proxy.destroy(); })` so a client disconnect destroys the upstream `ClientRequest` (`request.destroy()` drops the rest of the response and closes the socket).
  - If `upstream` errors or aborts mid-stream, `res.destroy()` so the browser's `EventSource` sees the failure and runs its backoff.
  - Do not use `stream.pipeline()` on `req`: the Node docs warn that with an `IncomingMessage` it can destroy the socket before a response is sent. Keep `req.pipe(proxy)`.
- [ ] **Caching headers**, chosen by path class in `serveFile`:

  | Path | `Cache-Control` |
  |---|---|
  | `/_app/immutable/**` | `public, max-age=31536000, immutable` |
  | `/`, `index.html`, SPA fallback | `no-cache` (with `ETag`) |
  | `/patternfly.min.css`, `/assets/**` (fonts), `/favicon.svg` (names are not fingerprinted) | `public, max-age=86400, stale-while-revalidate=604800` plus `ETag` |

  - Weak `ETag` from `stat` (size + mtime), `If-None-Match` answered with `304` without reading the file.
  - Do **not** use `no-cache` alone for `patternfly.min.css`: it is render-blocking, so a revalidation round trip (about 270 ms here) would delay first paint on every load.
  - Optional follow-up: fingerprint the PatternFly file name at build time so it can be `immutable` too.
- [ ] **Return 404 for missing `/_app/*` files** instead of the SPA fallback. After a redeploy, a stale tab requesting a removed chunk currently gets `index.html` with status 200 and a JavaScript content type mismatch. With `immutable` caching in place this would be worse to debug.
- [ ] **Compression via precompress.** Set `precompress: true` in `frontend/svelte.config.js` (`adapter-static` then writes `.br` and `.gz` next to each text file). In `serveFile`, pick `.br` then `.gz` by `Accept-Encoding`, set `Content-Encoding`, `Vary: Accept-Encoding` and the compressed `Content-Length`, and fall back to the plain file if no sibling exists. Never compress woff2, images, or anything under `/api/`.
  - `frontend/Dockerfile` copies `patternfly.min.css` into `static/` before `npm run build`, so it should be precompressed. **Verify** with `ls build/*.br` after a local build, rather than assuming (the adapter compresses by file extension).
  - Expectation (estimate, measure it): brotli takes the 1.8 MB stylesheet to a small fraction of that, which alone should reach the "cold load under about 400 KB" target without trimming PatternFly. Only pursue a trimmed PatternFly bundle if the measured number misses the target.
- [ ] **Proxy stays transparent.** `proxyToBackend` already forwards `accept-encoding` and passes `content-encoding` back, so phase 2's backend gzip works through it. Add a test that Node does not add or strip encoding on `/api/*` and that `text/event-stream` is passed through unbuffered.
- [ ] Verify on dev, through the OAuth proxy (`deploy/oauth-proxy-deployment.yaml`, `-upstream-timeout=3600s`): `Content-Encoding: br` and the `Cache-Control` values survive the extra hop.
- [ ] **Tests**: `frontend/.docker/server.test.mjs` using `node:test`. Spawn `server.js` as a child process (it listens on import, so this avoids refactoring) from a temp dir that holds a copy of it plus a fixture `build/`, with `BACKEND_URL` pointing at a fake SSE backend. This reuses the appendix `leaktest.mjs`. Cases: leak (expect 0 open upstream streams after client close), each `Cache-Control` row above, `304`, `.br`/`.gz` selection, `/_app/` 404, SSE passthrough. Add a `node --test` step to `.github/workflows/lint.yaml`.

### Phase 2: slim the session payload and compress API responses

Decisions (proposed defaults, change if you disagree):

- **D1, compatibility.** `GET /api/sessions/{id}` is in the developer gateway's default allowlist and documented as "full detail, for failure reporting" (`deploy/README.md`, `tekton-task-instructions.md`). So the default response keeps `detail`, and the UI **opts out** with `?include_detail=false`. Flipping the default is a separate, later PR once consumers (Tekton gate, RHDP Flow QA) are confirmed not to read it.
- **D2, lazy detail endpoint.** `GET /api/sessions/{session_id}/targets/{target_id}/results` returns that target's `CheckResultPublic[]` with `detail`. It must 404 if the target does not belong to `session_id`. It has more path segments than the allowlist's `{session_id}` rule, so it stays unexposed to external keys; add an assertion for that in `test_dev_api_gateway.py`.
- **D3, `has_detail`.** Slim results carry `has_detail: bool` so the drawer knows whether a fetch is needed. Check how `detail` is stored: `sa.JSON` with a Python `None` can persist as JSON `null` rather than SQL `NULL`, in which case `detail IS NOT NULL` is wrong. Test against real rows before relying on it.

Backend (`backend/soundcheck/`):

- [ ] `session_service.fetch_session_data` and `fetch_target_with_results`: add `with_detail: bool` and, when false, `select(CheckResult).options(defer(CheckResult.detail, raiseload=True))` (SQLAlchemy `defer`; `raiseload=True` turns an accidental access into an error instead of a lazy load, which would fail anyway under `AsyncSession`). This avoids reading the 7 MB of JSON from Postgres, not only serialising it. Add the `has_detail` expression to the same query.
- [ ] `schemas.py` / `routes/_serializers.py`: `CheckResultPublic.detail` stays but is `None` when slim; add `has_detail`. `result_to_public(r, *, with_detail)` must not touch `r.detail` when slim.
- [ ] `routes/sessions.py`: `get_session(include_detail: bool = True)`; add the lazy results route (D2).
- [ ] `main.py`: `app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)`. Level 5 rather than the default 9, because the 8 MB case would otherwise spend a lot of CPU; Starlette already moves bodies over `thread_minimum_size` (128 KiB) to a thread.
  - Starlette 1.10 (local, with FastAPI 0.162) excludes `text/event-stream` from gzip by default, but `pyproject.toml` only pins `fastapi>=0.135` and Starlette is not pinned, so do not rely on the default. Add a regression test that an SSE route called with `Accept-Encoding: gzip` has no `Content-Encoding` and that chunks arrive incrementally.
- [ ] Tests, following `test_check_service_qa.py` / `test_status_stream.py`: slim payload has no `detail` and has `has_detail`; default payload is byte-compatible with today's; lazy endpoint returns `detail` and 404s across sessions; gateway rejects the new route; gzip applied above 1 KB and not to SSE.

Frontend:

- [ ] `api.ts`: `getSession(id, { includeDetail: false })` (add the query param) and `getTargetResults(sessionId, targetId, init?)`; `types.ts`: `has_detail`.
- [ ] `SessionContent.svelte`: load with `includeDetail: false`.
- [ ] `TargetDetail.svelte` / `SessionContent.svelte`: render the drawer header from slim data immediately; fetch detail when `selectedTargetId` changes (abort the previous request, show `Spinner`, handle errors with a retry). Keep a per-session `Map` cache so reopening is instant, and drop a target's entry when an SSE update changes that target.
- [ ] Docs: README (new query parameter and endpoint), `AGENTS.md` (add a rule: list and stream payloads never carry `detail`; update the test file list).
- [ ] Still open (product decision, unchanged): whether `qa_healthcheck` (about 5.2 MB for the big session) should be truncated at write time in `check_service.py`.

### Phase 3: incremental, coalesced SSE for running sessions

Why this got bigger: since #61 each target emits `target_started` **and** `target_update`, and every event makes `stream_session` serialise the whole target and result cache. A 1,099-target run is therefore about 2,200 full snapshots, each already about 626 KB of targets alone (measured size of the targets array), so on the order of hundreds of MB through one connection even before results accumulate. This is an estimate until the pre-flight `sse.mjs` run confirms it.

- [ ] **Version skew.** The frontend and backend are separate Deployments, so an old tab can talk to a new backend during a rollout. Make the new protocol opt-in: `GET /api/sessions/{id}/stream?mode=delta`. Without it the stream behaves exactly as today (full snapshot, with `detail`). A later PR deletes the legacy path. Deploy the backend first, then the frontend.
- [ ] `SessionUpdate` gets `partial: bool = False`. In `mode=delta`:
  - snapshot events (first event, `session_queued`, `session_running`, `session_complete`): `partial=false`, full slim `targets` and `results`;
  - `target_started`, `targets_queued`, `target_update`: `partial=true`, only the changed targets and their (slim) results.
- [ ] **Coalesce** in the `stream_session` loop: after one pub/sub message, drain further messages with `get_message(timeout=0)` until empty or about 250 ms have elapsed on the loop clock, collect dirty target ids, then load them with one `IN (...)` query (new `fetch_targets_with_results(db, ids)`) and emit a single delta. This replaces one DB read per `target_update` and needs no new tasks or timers. Keep `request.is_disconnected()` and the cleanup in `finally`.
- [ ] Unknown target id in `targets_queued`/`target_started` still falls back to `_full_refresh`, as today.
- [ ] `SessionContent.svelte` `applySessionUpdate`: when `partial`, upsert targets and results by id into new arrays and assign to `data` (it is `$state.raw`, so assign a new object); never delete on a delta; when not partial, replace as now. Keep the existing malformed-payload guard. Send `mode=delta` from `sessionStream` only for this consumer.
- [ ] `checkStatuses.svelte.ts` (workshops page, one stream per in-flight check) only reads `update.session.status`. Leave it on the legacy mode or give it a status-only mode; either way it no longer gets 8 MB events. Confirm it still works because `session` is populated on every status-changing event.
- [ ] Tests (scripted fake pub/sub and fake clock, as in `test_status_stream.py`): delta shape; N events inside the window produce one delta and one DB query; legacy mode unchanged; no `detail` in delta mode; unknown target falls back to a full refresh; cleanup on disconnect.
- [ ] `AGENTS.md`: record the delta protocol, the coalescing window and the skew rule next to the existing streaming-first bullets. Update the README SSE section and the test list.

### Phase 4: frontend rendering and navigation

- [ ] `SessionContent.svelte`: render at most 100 targets with a "Show more (N remaining)" control (virtualisation is not worth it with variable row heights). Reset the cap when `filter` or `sessionId` changes. Keep `{#each ... (target.id)}` keyed (done in #64). Targets: filter-tab switch on the 1,099-target session under 50 ms, DOM nodes under about 3,000.
- [ ] Split `filteredTargets`: sort once per `data.targets` change and filter separately, so switching tabs does not re-sort; compute `targetCounts` from the same pass.
- [ ] **Preload.** Add `data-sveltekit-preload-data="hover"` to the `.session-link` and `.group-link` anchors (or their `<tbody>`). The `<tr onclick>` added in #63 does not preload and the anchor already exists, so no markup change is needed. Note the `/session/[id]` route has **no `+page.ts`**: data is fetched inside the component behind a skeleton. Preloading therefore only warms the lazy JS chunk (the 816 ms TTFB seen for Groups). That is still worth having. Do **not** add a blocking `load` to that route. Optional: call `preloadData(href)` from the row's `onmouseenter` so hovering anywhere on the row warms the chunk.
- [ ] **Navigation feedback.** In `+layout.svelte`, show a thin progress bar while `navigating` (from `$app/state`) is non-null, delayed by about 150 ms to avoid flicker. This covers the blocking loaders on sessions, groups and workshops.
- [ ] `workshops/+page.ts`: the serial `getClusters()` then `listWorkshops()` exists because default clusters are needed to build the request when no URL params are present. So:
  - when `rawClusters.length > 0 || hasAnyParams`, run both in `Promise.all` (defaults are not needed);
  - otherwise cache the `getClusters()` promise at module level (the list is static server config, an in-memory lookup on the backend), so only the first visit pays the extra round trip;
  - keep the explanatory comment, updated.
- [ ] Workshops auto-refresh: `workshops/+page.svelte` has a 60 s `setInterval` (a documented REST-only exception in AGENTS.md; the report originally said there were none). It keeps firing in background tabs and each tick is a live Kubernetes read with `limit: 500`. Optional: skip the tick while `document.hidden` and refresh once on `visibilitychange` if the data is older than 60 s.
- [ ] Respect `AGENTS.md`: no timer-based polling anywhere else.

### Phase 5: verify (compare against the baseline in section 4)

- [ ] Deploy to dev in order: backend (phases 2 and 3), then frontend. Re-run `load.mjs cold`, `load.mjs warm`, `click.mjs`, `detail.mjs`, `big.mjs` and the new `sse.mjs`, and record the numbers next to the baseline.
- [ ] Targets (suggested, adjust as you see fit):
  - cold `/sessions` transfer under about 400 KB
  - warm reload transfers about 0 KB of static assets (304s or cache hits only)
  - big session payload under about 1 MB raw and under about 150 KB gzipped
  - big session fetch under about 1 s
  - drawer detail fetch for the heaviest target under about 1 s
  - filter switch under 50 ms
  - running 1,099-target session: SSE bytes per event in the low KB, and total SSE bytes at least two orders of magnitude below the pre-flight baseline
  - leak test shows 0 leaked backend streams
- [ ] Watch backend SSE slot usage (`MAX_SSE_CONNECTIONS`) while clicking around and while a large run is live.
- [ ] Settle a list row on `/sessions` and confirm in the network panel that only `/summary` is requested (phase 0).
- [ ] `make check`, `cd backend && python -m pytest`, `cd frontend && npm run check`, `node --test frontend/.docker`.
- [ ] Update `README.md` and `AGENTS.md` for the API and SSE changes and list new test files. Close the throwaway Chrome profile (see section 5).

---

## 4. Baseline numbers (for before/after comparison)

| Metric | Baseline (2026-12-09, dev) |
|---|---|
| Cold `/sessions` total transfer | about 2,042 KB, 24 requests |
| `patternfly.min.css` | 1,818 KB, about 2.0 s, uncompressed |
| Warm reload transfer | about 2,042 KB (no caching) |
| Per-request RTT floor | about 250-275 ms (static and API alike) |
| `GET /api/sessions?page=1&per_page=20` | 8 KB, about 260-290 ms |
| Typical session (20 targets) | 133 KB, about 285 ms |
| 120-target session | 404 KB, about 1.9 s |
| 1,099-target session | 8,017 KB, about 2.9 s |
| DOM nodes, 1,099-target session | 20,624 |
| Filter switch, 1,099-target session | 34 ms (Issues), 186 ms (Healthy), 167 ms (All) |
| Sidebar to Groups / Workshops | about 1.1 s / about 1.4 s |
| Proxy SSE leak (local repro) | 10 of 10 backend streams still open after client close |
| Running large session: SSE events, bytes per event, total bytes, long tasks | **not measured** (pre-flight step in section 3) |
| Server time vs transfer time for the 8 MB `GET /api/sessions/{id}` | **not measured** (pre-flight step in section 3) |
| Bytes downloaded when a list row settles (#62 regression) | up to the full session payload (8 MB for the big one); expected a few hundred bytes after Phase 0 |

---

## 5. Open questions and caveats

- **Which version does dev run?** Manifests say `v1.9.0`, but dev has had at least #60 (the investigation used its list streaming). Record the image tag with every measurement run.
- **Do we need the full `detail` for every result?** `qa_healthcheck` alone is about 5.2 MB for the big session. Lazy loading fixes the transfer, but the DB and the SSE cache (`results_cache` in `stream_session`) still hold it. Truncating at write time is a bigger product decision.
- **External API consumers.** Removing `detail` from `GET /api/sessions/{id}` is a breaking change for anyone using it. Check the README API docs and whether RHDP Flow QA reads it. An opt-in `include=detail` query parameter would avoid the break.
- **Why are the sessions so large?** Session `0d35acb1…` has 1,099 targets, 58 of them still "In Progress" (while its overall status is `failed`). The 58 in-progress targets look odd for a finished session and may be a separate bug. I did not investigate.
- **Not measured:** live SSE behaviour for a running session, backend CPU and memory, DB query plans and indexes, the occasional 800 ms spikes, and behaviour on a slower client machine.
- **Long-task data is inconclusive** for the big session (the observer returned no usable value).
- **Dev vs prod.** All numbers are from dev, and the cluster (`dal12`) round trip may differ for other users.
- **Cleanup.** The Chrome window I launched uses a throwaway profile at `/tmp/soundcheck-chrome-profile` with remote debugging on `127.0.0.1:9222`. It may still be running. Close it and delete the profile when done: it holds your logged-in dev session.

---

## 6. Key files

| Area | File | What to look at |
|---|---|---|
| Node server / proxy | `frontend/.docker/server.js` | `proxyToBackend` (no teardown), `serveFile` (no cache or compression headers) |
| Frontend build | `frontend/Dockerfile`, `frontend/svelte.config.js` | `adapter-static` (`precompress` option), `patternfly.min.css` copy step |
| Session detail UI | `frontend/src/lib/components/SessionContent.svelte` | `applySessionUpdate`, `filteredTargets`, `{#each targets}`, `loadSession` / `startStreaming` |
| Target drawer | `frontend/src/lib/components/TargetDetail.svelte` | `detail = $derived(result?.detail ?? null)` |
| API client | `frontend/src/lib/api.ts` | `getSession`, `sessionStream` |
| List pages | `frontend/src/routes/sessions/+page.svelte`, `+page.ts`; same for groups; `frontend/src/lib/rowNavigation.ts` | blocking `load`, row `onclick` via `rowNavigate`, `handleSettled` calling `getSession` (Phase 0) |
| Workshops loader | `frontend/src/routes/workshops/+page.ts` | serial `getClusters()` then `listWorkshops()` |
| Layout / nav | `frontend/src/routes/+layout.svelte`, `frontend/src/lib/components/Sidebar.svelte` | preload only on sidebar |
| Session routes | `backend/soundcheck/routes/sessions.py` | `get_session`, `get_session_summary`, `_sse_update`, `stream_session` (per-event full snapshots, `target_started` since #61) |
| Task events | `backend/soundcheck/tasks/checks.py`, `tasks/events.py` | where `target_started` / `target_update` are published |
| Dev gateway | `backend/soundcheck/config.py` (`developer_api_endpoints`), `tests/test_dev_api_gateway.py` | allowlist that makes `include_detail` default and the new lazy route a compatibility question |
| Serializers / schemas | `backend/soundcheck/routes/_serializers.py`, `backend/soundcheck/schemas.py` | `result_to_public`, `CheckResultPublic`, `SessionDetail`, `SessionUpdate` |
| Session service | `backend/soundcheck/services/session_service.py` | `fetch_session_data`, `fetch_target_with_results`, `load_sessions_paginated` |
| App setup | `backend/soundcheck/main.py` | middleware stack (no GZip) |
| SSE helpers | `backend/soundcheck/routes/_sse.py` | `sse_capacity_guard`, `stream_status_changes` |
| Deploy | `deploy/oauth-proxy-deployment.yaml`, `deploy/frontend-deployment.yaml`, `deploy/app-deployment.yaml` | proxy timeouts, single replicas |
| Rules | `AGENTS.md` | streaming-first, SSE caps, dev gateway allowlist, test conventions |

---

## Appendix: measurement scripts

These lived in `/tmp` and drive a Chrome started with remote debugging. Requires Node 22+ (global `WebSocket` and `fetch`).

Start Chrome (then log in manually):

```bash
google-chrome --user-data-dir=/tmp/soundcheck-chrome-profile \
  --remote-debugging-port=9222 --remote-allow-origins=* \
  --no-first-run --no-default-browser-check \
  "https://showroom-soundcheck-dev.apps.ocpv-infra01.dal12.infra.demo.redhat.com/sessions"
```

### `cdp.mjs` (shared helper)

```js
export async function connect() {
  const list = await (await fetch('http://127.0.0.1:9222/json/list')).json();
  const tab = list.find(t => t.type === 'page' && t.url.includes('showroom-soundcheck'));
  const ws = new WebSocket(tab.webSocketDebuggerUrl);
  await new Promise(r => ws.addEventListener('open', r));
  let id = 0; const pending = new Map(); const handlers = [];
  ws.addEventListener('message', e => {
    const m = JSON.parse(e.data);
    if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
    else handlers.forEach(h => h(m));
  });
  const send = (method, params = {}) => new Promise(res => { const i = ++id; pending.set(i, res); ws.send(JSON.stringify({ id: i, method, params })); });
  const on = h => handlers.push(h);
  const evalJs = async (expression) => { const r = await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true }); return r.result?.result?.value ?? r.result; };
  return { send, on, evalJs, close: () => ws.close() };
}
```

### `load.mjs` (network waterfall for `/sessions`; usage `node load.mjs cold|warm`)

```js
import { connect } from './cdp.mjs';
const c = await connect();
const reqs = new Map();
c.on(m => {
  const p = m.params;
  if (m.method === 'Network.requestWillBeSent') reqs.set(p.requestId, { url: p.request.url.replace(/^https:\/\/[^/]+/, ''), type: p.type, t0: p.timestamp });
  if (m.method === 'Network.responseReceived') { const r = reqs.get(p.requestId); if (r) Object.assign(r, { status: p.response.status, proto: p.response.protocol, enc: p.response.headers['content-encoding'] || p.response.headers['Content-Encoding'] || '-', cc: p.response.headers['cache-control'] || p.response.headers['Cache-Control'] || '-', cache: p.response.fromDiskCache ? 'disk' : 'net', ttfb: p.response.timing ? Math.round(p.response.timing.receiveHeadersEnd) : null, tResp: p.timestamp }); }
  if (m.method === 'Network.loadingFinished') { const r = reqs.get(p.requestId); if (r) Object.assign(r, { bytes: p.encodedDataLength, tEnd: p.timestamp }); }
});
await c.send('Network.enable'); await c.send('Page.enable');
await c.send('Network.setCacheDisabled', { cacheDisabled: false });
const mode = process.argv[2] || 'warm';
if (mode === 'cold') await c.send('Network.clearBrowserCache');
await c.send('Page.navigate', { url: 'https://showroom-soundcheck-dev.apps.ocpv-infra01.dal12.infra.demo.redhat.com/sessions' });
await new Promise(r => setTimeout(r, 8000));
const rows = [...reqs.values()].filter(r => r.status).sort((a,b)=>a.t0-b.t0);
let total = 0;
for (const r of rows) { total += r.bytes || 0; console.log([r.type.padEnd(11), String(r.status), (r.proto||'').padEnd(8), r.cache, ('enc:'+r.enc).padEnd(10), ('ttfb:'+r.ttfb+'ms').padEnd(12), ((r.bytes||0)/1024).toFixed(0).padStart(6)+'KB', ((r.tEnd-r.t0)*1000|0)+'ms', 'cc:'+r.cc, r.url.slice(0,70)].join(' ')); }
console.log('TOTAL KB', (total/1024).toFixed(0), 'requests', rows.length);
c.close();
```

### `click.mjs` (click-through timing: sessions, back, groups, workshops)

Note: the "ready" selector for opening a session must not match the loading skeleton. Use `.session-targets:not(.session-skeleton .session-targets)` or wait for the skeleton to disappear (`!document.querySelector('.session-skeleton')`). The version I ran used `.session-header`, which also appears in the skeleton, so the 20 ms readings for rows 1-3 were wrong.

```js
import { connect } from './cdp.mjs';
const c = await connect();
const reqs = new Map();
c.on(m => {
  const p = m.params;
  if (m.method === 'Network.requestWillBeSent') reqs.set(p.requestId, { url: p.request.url.replace(/^https:\/\/[^/]+/, ''), type: p.type, t0: p.timestamp });
  if (m.method === 'Network.responseReceived') { const r = reqs.get(p.requestId); if (r) Object.assign(r, { status: p.response.status, ttfb: Math.round(p.response.timing?.receiveHeadersEnd ?? -1) }); }
  if (m.method === 'Network.loadingFinished' || m.method === 'Network.loadingFailed') { const r = reqs.get(p.requestId); if (r) { r.tEnd = p.timestamp; r.done = true; } }
});
await c.send('Network.enable'); await c.send('Page.enable'); await c.send('Runtime.enable');
await c.send('Page.navigate', { url: 'https://showroom-soundcheck-dev.apps.ocpv-infra01.dal12.infra.demo.redhat.com/sessions' });
await new Promise(r => setTimeout(r, 6000));
await c.evalJs(`window.__lt=[]; new PerformanceObserver(l=>l.getEntries().forEach(e=>window.__lt.push(Math.round(e.duration)))).observe({entryTypes:['longtask']}); 0`);
const waitFor = (sel) => c.evalJs(`new Promise(res=>{const t0=performance.now();const iv=setInterval(()=>{if(${sel}){clearInterval(iv);res(Math.round(performance.now()-t0))}else if(performance.now()-t0>20000){clearInterval(iv);res(-1)}},20)})`);
const nav = async (label, clickJs, readySel) => {
  const before = reqs.size;
  await c.evalJs(clickJs);
  const ms = await waitFor(readySel);
  await new Promise(r => setTimeout(r, 400));
  console.log(label.padEnd(34), 'click->ready', String(ms).padStart(5)+'ms', ' reqs:', [...reqs.values()].slice(before).filter(r=>r.type!=='Other').map(r=>`${r.url.slice(0,48)}(${r.ttfb}ms)`).join(' | '));
};
for (let i = 0; i < 4; i++) {
  await nav(`open session row ${i}`, `document.querySelectorAll('tbody tr')[${i}].click()`, `document.querySelector('.session-targets, [role=alert]') && !document.querySelector('.session-skeleton')`);
  await nav('back via breadcrumb', `document.querySelector('.pf-v6-c-breadcrumb__link').click()`, `document.querySelectorAll('tbody tr').length>0`);
}
await nav('sidebar Groups', `[...document.querySelectorAll('.pf-v6-c-nav__link')].find(a=>a.textContent.includes('Groups')).click()`, `location.pathname==='/groups' && (document.querySelector('tbody tr, .pf-v6-c-empty-state'))`);
await nav('sidebar Workshops', `[...document.querySelectorAll('.pf-v6-c-nav__link')].find(a=>a.textContent.includes('Workshops')).click()`, `location.pathname==='/workshops' && document.querySelector('main h1')`);
await new Promise(r => setTimeout(r, 3000));
await nav('sidebar Sessions', `[...document.querySelectorAll('.pf-v6-c-nav__link')].find(a=>a.textContent.includes('Sessions')).click()`, `location.pathname==='/sessions' && document.querySelectorAll('tbody tr').length>0`);
console.log('long tasks (ms):', await c.evalJs(`JSON.stringify(window.__lt)`));
c.close();
```

### `big.mjs` (large-session payload, DOM size, filter switch timing)

Replace the session id with the largest one at the time. Find it by fetching `/api/sessions?per_page=100` and comparing `targets.length` of `/api/sessions/{id}` for each.

```js
import { connect } from './cdp.mjs';
const c = await connect();
await c.send('Runtime.enable'); await c.send('Page.enable'); await c.send('Network.enable');
const base='https://showroom-soundcheck-dev.apps.ocpv-infra01.dal12.infra.demo.redhat.com';
await c.send('Page.navigate', { url: base+'/sessions' });
await new Promise(r => setTimeout(r, 5000));
const info = await c.evalJs(`(async()=>{const t=performance.now(); const r=await fetch('/api/sessions/0d35acb1-dade-42ba-8731-b6a5680cc541'); const txt=await r.text(); const j=JSON.parse(txt); return JSON.stringify({kb:Math.round(txt.length/1024), fetchMs:Math.round(performance.now()-t), targets:j.targets.length, results:j.results.length, status:j.session.status})})()`);
console.log('big session payload:', info);
await c.evalJs(`window.location.href='/session/0d35acb1-dade-42ba-8731-b6a5680cc541'; 0`);
await new Promise(r => setTimeout(r, 8000));
console.log('DOM nodes:', await c.evalJs(`document.querySelectorAll('*').length`));
for (const name of ['Issues','Healthy','All']) {
  const ms = await c.evalJs(`(async()=>{const t=[...document.querySelectorAll('[role=tab]')].find(x=>x.textContent.includes('${name}')); if(!t) return -1; const s=performance.now(); t.click(); await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r))); return Math.round(performance.now()-s)})()`);
  console.log('filter', name, '-> next paint ms:', ms, ' DOM nodes now:', await c.evalJs(`document.querySelectorAll('*').length`));
}
c.close();
```

### `detailshape.mjs` (where the bytes are inside `results[].detail`)

```js
import { connect } from './cdp.mjs';
const c = await connect();
console.log(await c.evalJs(`(async()=>{const j=await (await fetch('/api/sessions/0d35acb1-dade-42ba-8731-b6a5680cc541')).json();
 const sz=o=>JSON.stringify(o).length;
 const detailKB=Math.round(j.results.reduce((a,r)=>a+sz(r.detail),0)/1024);
 const targetsKB=Math.round(sz(j.targets)/1024), resultsKB=Math.round(sz(j.results)/1024);
 const keys={}; j.results.forEach(r=>{ const d=typeof r.detail==='string'?JSON.parse(r.detail||'{}'):r.detail; Object.keys(d||{}).forEach(k=>keys[k]=(keys[k]||0)+sz(d[k])) });
 const top=Object.entries(keys).sort((a,b)=>b[1]-a[1]).slice(0,5).map(([k,v])=>k+':'+Math.round(v/1024)+'KB');
 return JSON.stringify({targetsKB,resultsKB,detailKB,top})})()`));
c.close();
```

### `leaktest.mjs` (proxy SSE leak; no browser needed, runs the real `server.js`)

Run it from a directory outside the repo, with the absolute path to `server.js` adjusted if your checkout differs. Expected result before the fix is `10`, after the fix `0`.

```js
import { createServer, request } from 'node:http';
let open = 0, peak = 0;
const backend = createServer((req, res) => {
  open++; peak = Math.max(peak, open);
  res.writeHead(200, { 'Content-Type': 'text/event-stream' });
  const iv = setInterval(() => res.write(': ping\n\n'), 200);
  res.on('close', () => { open--; clearInterval(iv); });
}).listen(18000);
process.env.BACKEND_URL = 'http://localhost:18000'; process.env.PORT = '15173';
await import('/home/andrjone/src/github.com/rhpds/showroom-soundcheck/frontend/.docker/server.js');
await new Promise(r => setTimeout(r, 500));
const reqs = [];
for (let i = 0; i < 10; i++) {
  const r = request({ host: 'localhost', port: 15173, path: '/api/sessions/x/stream' }, res => res.on('data', () => {}));
  r.on('error', () => {}); r.end(); reqs.push(r);
}
await new Promise(r => setTimeout(r, 800));
console.log('backend open after 10 client opens :', open);
reqs.forEach(r => r.destroy());
await new Promise(r => setTimeout(r, 2500));
console.log('backend open 2.5s after client closed all:', open, '(peak', peak + ')');
process.exit(0);
```
