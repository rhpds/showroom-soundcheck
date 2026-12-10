import { WORKSHOP_SIZE_MIN, WORKSHOP_SIZE_MAX } from '$lib/utils';

/**
 * Persistence for the /workshops filter set.
 *
 * The URL stays the single source of truth for the filters; this only remembers
 * the *last explicit* filter query so a bare `/workshops` visit (sidebar link)
 * can be redirected back to it. Precedence in `routes/workshops/+page.ts` is:
 * URL params > saved query > built-in defaults.
 *
 * Plain `.ts` (no runes) so `load()` can import it. Every storage access is
 * guarded: localStorage throws in some private modes and when quota is hit, and
 * losing persistence must never break the page.
 */

// Bump the version suffix if the query format changes incompatibly, so stale
// values from older builds are ignored rather than misparsed.
export const WORKSHOP_FILTERS_STORAGE_KEY = 'soundcheck.workshops.filters.v1';

export interface WorkshopFilterQueryState {
	selectedClusters: string[];
	whiteGlove: boolean;
	multiAssetOnly: boolean;
	provisionType: string;
	selectedEnvironments: string[];
	selectedStatuses: string[];
	hasFailures: boolean;
	minSize: number;
	maxSize: number;
	search: string;
	timeWindow: string;
}

/**
 * Serialize filters to the `/workshops` query string (no leading `?`).
 *
 * `time` is always emitted, so the result is never empty. That matters: an
 * empty query means "first visit, apply the defaults" to `load()`, whereas a
 * user who cleared every filter must stay cleared.
 */
export function buildFilterQuery(f: WorkshopFilterQueryState): string {
	const params = new URLSearchParams();
	for (const c of f.selectedClusters) params.append('cluster', c);
	if (f.whiteGlove) params.set('white_glove', 'true');
	if (f.multiAssetOnly) params.set('multi_asset', 'true');
	if (f.provisionType !== 'all') params.set('provision_type', f.provisionType);
	for (const e of f.selectedEnvironments) params.append('environment', e);
	for (const s of f.selectedStatuses) params.append('status', s);
	if (f.hasFailures) params.set('has_failures', 'true');
	if (f.minSize > WORKSHOP_SIZE_MIN) params.set('size_min', String(f.minSize));
	if (f.maxSize < WORKSHOP_SIZE_MAX) params.set('size_max', String(f.maxSize));
	if (f.search) params.set('search', f.search);
	params.set('time', f.timeWindow);
	return params.toString();
}

/** The saved query string, or `null` if none / unusable. */
export function loadSavedFilterQuery(): string | null {
	try {
		const raw = localStorage.getItem(WORKSHOP_FILTERS_STORAGE_KEY);
		// Every query we write contains `time`; anything else is corrupt or
		// foreign, and treating it as "explicit params" would silently drop the
		// defaults.
		if (raw && new URLSearchParams(raw).has('time')) return raw;
	} catch {
		// storage unavailable
	}
	return null;
}

export function saveFilterQuery(query: string): void {
	try {
		localStorage.setItem(WORKSHOP_FILTERS_STORAGE_KEY, query);
	} catch {
		// storage unavailable or full: persistence is best-effort
	}
}

export function clearSavedFilterQuery(): void {
	try {
		localStorage.removeItem(WORKSHOP_FILTERS_STORAGE_KEY);
	} catch {
		// storage unavailable
	}
}

/**
 * Drop `cluster` values that are no longer configured, so a cluster removed
 * from the backend doesn't leave a filter the user can't see or remove.
 * `known` empty means the cluster list failed to load, so don't filter.
 */
export function pruneUnknownClusters(query: string, known: string[]): string {
	if (known.length === 0) return query;
	const params = new URLSearchParams(query);
	const kept = params.getAll('cluster').filter((c) => known.includes(c));
	params.delete('cluster');
	for (const c of kept) params.append('cluster', c);
	return params.toString();
}
