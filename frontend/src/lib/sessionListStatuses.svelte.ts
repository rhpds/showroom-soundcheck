import { sessionStream } from '$lib/api';
import type { Status } from '$lib/types';

const MAX_RETRIES = 5;

// A CheckSession's own `status` (unlike a target's) is only ever one of
// these four (see backend session_service.py) -- 'provisioning' etc. are
// target-level statuses that never appear here, so this mirrors the check
// SessionContent.svelte uses rather than reusing types.ts's IN_PROGRESS_STATUSES.
function isInProgress(status: Status): boolean {
	return status === 'pending' || status === 'running';
}

/**
 * Tracks live status for sessions shown on the sessions list page.
 *
 * One EventSource per visible session that's still pending/running, keyed by
 * session id, so the list reflects completion the same way the session
 * detail page does (SAQ -> Redis Pub/Sub -> SSE) instead of staying stale
 * until the next manual reload/pagination/search. Mirrors the shape of
 * createCheckStatusManager() in checkStatuses.svelte.ts.
 */
export function createSessionListStatusManager() {
	let overrides = $state.raw<Record<string, Status>>({});

	const streams = new Map<string, EventSource>();
	const retryTimers = new Map<string, ReturnType<typeof setTimeout>>();
	const retryCounts = new Map<string, number>();

	function closeStream(sessionId: string) {
		streams.get(sessionId)?.close();
		streams.delete(sessionId);
		const timer = retryTimers.get(sessionId);
		if (timer) {
			clearTimeout(timer);
			retryTimers.delete(sessionId);
		}
		retryCounts.delete(sessionId);
	}

	function applyUpdate(sessionId: string, status: Status) {
		overrides = { ...overrides, [sessionId]: status };
	}

	function watchSession(sessionId: string) {
		closeStream(sessionId);
		const es = sessionStream(sessionId);
		streams.set(sessionId, es);

		function handleMessage(event: MessageEvent) {
			try {
				const update = JSON.parse(event.data);
				const status = (update?.session?.status ?? update?.status) as Status | undefined;
				if (status) applyUpdate(sessionId, status);
			} catch (e) {
				console.error('Failed to parse session-list SSE message', e);
			}
		}

		es.addEventListener('session_update', handleMessage);
		es.addEventListener('session_complete', (event) => {
			handleMessage(event as MessageEvent);
			closeStream(sessionId);
		});

		es.onerror = () => {
			closeStream(sessionId);
			const currentStatus = overrides[sessionId];
			if (!currentStatus || !isInProgress(currentStatus)) return;

			const attempt = (retryCounts.get(sessionId) ?? 0) + 1;
			if (attempt > MAX_RETRIES) return; // give up; the next loadData() (manual refresh/pagination) will pick up the final state
			retryCounts.set(sessionId, attempt);
			const jitter = Math.random() * 1000;
			const delay = Math.min(1000 * 2 ** attempt + jitter, 30000);
			const timer = setTimeout(() => {
				retryTimers.delete(sessionId);
				watchSession(sessionId);
			}, delay);
			retryTimers.set(sessionId, timer);
		};
	}

	/**
	 * (Re)synchronize which sessions are being watched to match the
	 * currently visible list (e.g. after pagination/search/reload). Sessions
	 * no longer in `items` stop streaming; newly-visible in-flight sessions
	 * start.
	 */
	function sync(items: { session_id: string; status: Status }[]) {
		const visible = new Set(items.map((i) => i.session_id));

		for (const id of streams.keys()) {
			if (!visible.has(id)) closeStream(id);
		}

		for (const item of items) {
			const current = overrides[item.session_id] ?? item.status;
			if (isInProgress(current) && !streams.has(item.session_id)) {
				watchSession(item.session_id);
			}
		}
	}

	function destroy() {
		for (const id of [...streams.keys()]) closeStream(id);
	}

	return {
		get overrides() {
			return overrides;
		},
		sync,
		destroy
	};
}
