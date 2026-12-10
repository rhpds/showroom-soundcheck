import type { Status } from '$lib/types';

const MAX_RETRIES = 5;

// A CheckSession's own status is only ever pending/queued/running/completed/failed
// ('provisioning' etc. are target-level), and pending/queued are brief -- not yet
// claimed, or waiting for a worker -- so all three non-terminal states count.
export function isSessionInProgress(status: Status): boolean {
	return status === 'pending' || status === 'queued' || status === 'running';
}

// A SessionGroup is `pending` from creation until its first run, possibly
// forever, so only `running` counts. Mirrors the backend's GROUP_ACTIVE_STATUSES
// and the group detail page's isGroupActive.
export function isGroupInProgress(status: Status): boolean {
	return status === 'running';
}

export interface ListStatusOptions {
	/** Opens the multiplexed status stream for these ids (api.ts). */
	open: (ids: string[]) => EventSource;
	/** Whether a row in this status can still change. */
	isActive: (status: Status) => boolean;
	/**
	 * Called once when a watched row first reports a status that is no longer
	 * active, i.e. it just finished. The stream carries only `status`, so a
	 * caller that wants other fields of the finished row (sessions: the
	 * `completed_at` needed for a runtime) uses this to do one REST re-fetch.
	 * Not fired again for a row already terminal before the stream opened.
	 */
	onSettled?: (id: string, status: Status) => void;
}

type Row = { id: string; status: Status };

// idle: nothing in flight. open: socket live. retrying: backoff timer pending.
// done: the server said everything watched has finished. gaveUp: out of retries.
type Phase = 'idle' | 'open' | 'retrying' | 'done' | 'gaveUp';

/**
 * Live status for the rows of a list page (sessions, groups).
 *
 * Holds ONE EventSource for all in-flight rows on screen -- not one per row,
 * which would exhaust the browser's 6-connection-per-origin limit on HTTP/1.1
 * and the server's MAX_SSE_CONNECTIONS (see backend routes/_sse.py). The
 * server sends a snapshot first, then only changed ids, then `status_complete`
 * once nothing watched is still active.
 *
 * `overrides` holds statuses learned from the stream; render
 * `overrides[id] ?? item.status`. An override is dropped as soon as a list
 * fetch reports a different status than the last one we saw for that row,
 * because the fetch is then the fresher source (e.g. the row was re-run from
 * another tab).
 *
 * Recovery on error follows AGENTS.md's backoff -> refetch -> reopen: the
 * "refetch" is the snapshot every new connection starts with.
 */
export function createListStatusManager({ open, isActive, onSettled }: ListStatusOptions) {
	let overrides = $state.raw<Record<string, Status>>({});

	// Last status the list fetch reported per visible row. Also what decides
	// whether a row is in flight while it has no override yet.
	const baseline = new Map<string, Status>();

	let es: EventSource | null = null;
	let watched = new Set<string>(); // ids the current/last connection was opened for
	let phase: Phase = 'idle';
	let retryTimer: ReturnType<typeof setTimeout> | undefined;
	let retryCount = 0;

	function activeIds(): string[] {
		const ids: string[] = [];
		for (const [id, listed] of baseline) {
			if (isActive(overrides[id] ?? listed)) ids.push(id);
		}
		return ids.sort();
	}

	// closeSocket/clearRetryTimer leave retryCount alone: reconnecting must not
	// look like a fresh start, or every failure is "attempt 1" and backoff and
	// give-up never engage. It resets only when an event arrives or sync()
	// decides to start over.
	function closeSocket() {
		es?.close();
		es = null;
	}

	function clearRetryTimer() {
		if (retryTimer !== undefined) clearTimeout(retryTimer);
		retryTimer = undefined;
	}

	function connect(ids: string[]) {
		closeSocket();
		clearRetryTimer();
		watched = new Set(ids);
		if (ids.length === 0) {
			phase = 'idle';
			return;
		}

		phase = 'open';
		const source = open(ids);
		es = source;

		function handle(event: MessageEvent, final: boolean) {
			if (es !== source) return; // a superseded connection
			try {
				const { statuses } = JSON.parse(event.data) as { statuses: Record<string, Status> };
				retryCount = 0; // a delivered event means the connection works
				if (onSettled) {
					for (const [id, next] of Object.entries(statuses ?? {})) {
						const prev = overrides[id] ?? baseline.get(id);
						if (prev && isActive(prev) && !isActive(next)) onSettled(id, next);
					}
				}
				overrides = { ...overrides, ...statuses };
			} catch (e) {
				console.error('Failed to parse list-status SSE message', e);
			}
			if (final) {
				closeSocket(); // else EventSource would reconnect to a finished stream
				phase = 'done';
			}
		}

		source.addEventListener('status_update', (e) => handle(e as MessageEvent, false));
		source.addEventListener('status_complete', (e) => handle(e as MessageEvent, true));

		// Also fires when the server ends the stream at its time limit without
		// `status_complete`: same path -- reconnect and take a fresh snapshot.
		source.onerror = () => {
			if (es !== source) return;
			closeSocket();

			const ids = activeIds();
			if (ids.length === 0) {
				phase = 'done';
				return;
			}

			retryCount += 1;
			if (retryCount > MAX_RETRIES) {
				// Give up; the next sync() with in-flight rows (list reload,
				// pagination, search) starts over.
				retryCount = 0;
				phase = 'gaveUp';
				return;
			}

			phase = 'retrying';
			const jitter = Math.random() * 1000;
			const delay = Math.min(1000 * 2 ** retryCount + jitter, 30000);
			retryTimer = setTimeout(() => {
				retryTimer = undefined;
				connect(activeIds());
			}, delay);
		};
	}

	/**
	 * Reconcile with the rows currently on screen (call after every list
	 * load/pagination/search/mutation). Reconnects only when the watched set no
	 * longer matches: a newly in-flight row, a row that left the page, a row
	 * whose listed status changed under us, or a previous give-up.
	 */
	function sync(rows: Row[]) {
		const visible = new Set(rows.map((r) => r.id));
		const next = { ...overrides };
		let overridesChanged = false;
		let stale = false;

		for (const { id, status } of rows) {
			if (baseline.get(id) === status) continue;
			baseline.set(id, status);
			if (id in next) {
				delete next[id];
				overridesChanged = true;
			}
			if (watched.has(id)) stale = true; // we hold an older view of this row: resnapshot
		}

		for (const id of [...baseline.keys()]) {
			if (visible.has(id)) continue;
			baseline.delete(id);
			if (id in next) {
				delete next[id];
				overridesChanged = true;
			}
		}

		if (overridesChanged) overrides = next;

		const active = activeIds();
		const uncovered = active.some((id) => !watched.has(id));
		const orphaned = [...watched].some((id) => !visible.has(id));
		if (stale || uncovered || orphaned || (phase === 'gaveUp' && active.length > 0)) {
			retryCount = 0;
			connect(active);
		}
	}

	function destroy() {
		closeSocket();
		clearRetryTimer();
		retryCount = 0;
		watched = new Set();
		phase = 'idle';
	}

	return {
		get overrides() {
			return overrides;
		},
		sync,
		destroy
	};
}
