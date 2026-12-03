import { groupStream } from '$lib/api';
import type { Status } from '$lib/types';

const MAX_RETRIES = 5;

// A SessionGroup's own `status` (unlike a target's) is only ever one of
// these four (see backend session_service.py _try_finalize_group_run /
// create_group) -- 'provisioning' etc. are target-level statuses that never
// appear here, mirroring the check group/[id]/+page.svelte's isGroupActive
// uses for `group.status` rather than reusing types.ts's IN_PROGRESS_STATUSES.
function isInProgress(status: Status): boolean {
	return status === 'pending' || status === 'running';
}

/**
 * Tracks live status for groups shown on the groups list page.
 *
 * One EventSource per visible group that's still pending/running, keyed by
 * group id, so the list reflects run completion the same way the group
 * detail page does (SAQ -> Redis Pub/Sub -> SSE) instead of staying stale
 * until the next manual reload/pagination/search. Mirrors the shape of
 * createSessionListStatusManager() in sessionListStatuses.svelte.ts.
 */
export function createGroupListStatusManager() {
	let overrides = $state.raw<Record<string, Status>>({});

	const streams = new Map<string, EventSource>();
	const retryTimers = new Map<string, ReturnType<typeof setTimeout>>();
	const retryCounts = new Map<string, number>();

	function closeStream(groupId: string) {
		streams.get(groupId)?.close();
		streams.delete(groupId);
		const timer = retryTimers.get(groupId);
		if (timer) {
			clearTimeout(timer);
			retryTimers.delete(groupId);
		}
		retryCounts.delete(groupId);
	}

	function applyUpdate(groupId: string, status: Status) {
		overrides = { ...overrides, [groupId]: status };
	}

	function watchGroup(groupId: string) {
		closeStream(groupId);
		const es = groupStream(groupId);
		streams.set(groupId, es);

		function handleMessage(event: MessageEvent) {
			try {
				// Unlike the session stream, the group stream's payload *is* the
				// full GroupDetail (no outer {status, session} wrapper).
				const update = JSON.parse(event.data);
				const status = update?.group?.status as Status | undefined;
				if (status) applyUpdate(groupId, status);
			} catch (e) {
				console.error('Failed to parse group-list SSE message', e);
			}
		}

		es.addEventListener('group_update', handleMessage);
		es.addEventListener('group_complete', (event) => {
			handleMessage(event as MessageEvent);
			closeStream(groupId);
		});

		es.onerror = () => {
			closeStream(groupId);
			const currentStatus = overrides[groupId];
			if (!currentStatus || !isInProgress(currentStatus)) return;

			const attempt = (retryCounts.get(groupId) ?? 0) + 1;
			if (attempt > MAX_RETRIES) return; // give up; the next loadData() (manual refresh/pagination) will pick up the final state
			retryCounts.set(groupId, attempt);
			const jitter = Math.random() * 1000;
			const delay = Math.min(1000 * 2 ** attempt + jitter, 30000);
			const timer = setTimeout(() => {
				retryTimers.delete(groupId);
				watchGroup(groupId);
			}, delay);
			retryTimers.set(groupId, timer);
		};
	}

	/**
	 * (Re)synchronize which groups are being watched to match the currently
	 * visible list (e.g. after pagination/search/reload). Groups no longer in
	 * `items` stop streaming; newly-visible in-flight groups start.
	 */
	function sync(items: { group_id: string; status: Status }[]) {
		const visible = new Set(items.map((i) => i.group_id));

		for (const id of streams.keys()) {
			if (!visible.has(id)) closeStream(id);
		}

		for (const item of items) {
			const current = overrides[item.group_id] ?? item.status;
			if (isInProgress(current) && !streams.has(item.group_id)) {
				watchGroup(item.group_id);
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
