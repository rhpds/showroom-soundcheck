import { getTimeRange } from './utils.ts';
import type { WorkshopListParams } from './api';
import type { WorkshopListResponse } from './types';
import type { ServerFilters } from './workshopFilters.ts';

/**
 * The one place the server-applied filters become a `GET /api/workshops`
 * request, and the one place a fetched list is reused or refetched.
 *
 * `routes/workshops/+page.ts` calls this from `load()`, so the list arrives
 * with the navigation (concurrently with the cluster list) and every filter
 * change, Back/Forward and refresh goes through the same path.
 *
 * Why not just fetch in `load()`? `load()` reruns on *any* query change, and the
 * environment, size and multi-asset filters are applied in the browser. Each
 * request is a live Kubernetes read, so changing only those must not refetch:
 * the last result is reused while the server filters are unchanged and it is
 * recent. Kept free of `$app`/`$lib` imports (the request function is injected)
 * so it runs under `npm run test:unit`.
 */

/**
 * How long a result is reused for the same server filters. Keep it at or below
 * the page's auto-refresh interval; the refresh also calls `invalidate()`, so
 * this only bounds how stale a filter change or Back/Forward can show.
 */
export const WORKSHOP_REUSE_MS = 60_000;

type ListWorkshops = (params: WorkshopListParams) => Promise<WorkshopListResponse>;

/** The request for these filters, minus the time range (see `fetch`). */
function requestParams(f: ServerFilters): WorkshopListParams {
	return {
		cluster: f.selectedClusters.length > 0 ? f.selectedClusters : undefined,
		status: f.selectedStatuses.length > 0 ? f.selectedStatuses : undefined,
		white_glove: f.whiteGlove ? 'true' : undefined,
		provision_type: f.provisionType !== 'all' ? f.provisionType : undefined,
		has_failures: f.hasFailures || undefined,
		search: f.search || undefined,
		limit: 500
	};
}

export function createWorkshopFetcher(
	list: ListWorkshops,
	now: () => number = Date.now,
	reuseMs: number = WORKSHOP_REUSE_MS
) {
	let last: { key: string; at: number; promise: Promise<WorkshopListResponse> } | null = null;

	return {
		/**
		 * Fetch the list for these filters, or return the in-flight/recent request
		 * for the same filters. A failed request is never reused.
		 */
		fetch(filters: ServerFilters): Promise<WorkshopListResponse> {
			const base = requestParams(filters);
			// Keyed on the request without the time range: `from_time`/`to_time` are
			// absolute timestamps that differ on every call.
			const key = JSON.stringify(base);
			if (last && last.key === key && now() - last.at < reuseMs) return last.promise;

			const promise = list({ ...base, ...getTimeRange(filters.timeWindow) });
			const entry = { key, at: now(), promise };
			last = entry;
			promise.catch(() => {
				if (last === entry) last = null;
			});
			return promise;
		},

		/** Forget the last result, so the next `fetch` always hits the server. */
		invalidate(): void {
			last = null;
		}
	};
}
