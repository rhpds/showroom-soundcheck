import {
	VALID_PROVISION_TYPES,
	VALID_TIME_WINDOWS,
	ENVIRONMENT_VALUES,
	ALL_WORKSHOP_STATUSES,
	DEFAULT_WORKSHOP_STATUSES,
	WORKSHOP_SIZE_STEPS,
	WORKSHOP_SIZE_MIN,
	WORKSHOP_SIZE_MAX,
	type ProvisionTypeFilter,
	type TimeWindowFilter,
	type EnvironmentType
} from './utils.ts';
import type { WorkshopStatus } from './types';

/**
 * The /workshops filter set: its shape, how it maps to and from the URL query
 * string, and its persistence in `localStorage`.
 *
 * The URL stays the single source of truth for the filters; storage only
 * remembers the *last explicit* filter query so a bare `/workshops` visit
 * (sidebar link) can be redirected back to it. Precedence in
 * `routes/workshops/+page.ts` is: URL params > saved query > built-in defaults.
 *
 * Plain `.ts` (no runes, no `$app/*` or `$lib` imports) so `load()` can import
 * it and `npm run test:unit` can run it under Node. Every storage access is
 * guarded: localStorage throws in some private modes and when quota is hit, and
 * losing persistence must never break the page.
 */

// Bump the version suffix if the query format changes incompatibly, so stale
// values from older builds are ignored rather than misparsed.
export const WORKSHOP_FILTERS_STORAGE_KEY = 'soundcheck.workshops.filters.v1';

/** Filters the backend applies (they go into the `GET /api/workshops` request). */
export interface ServerFilters {
	selectedClusters: string[];
	selectedStatuses: WorkshopStatus[];
	whiteGlove: boolean;
	provisionType: ProvisionTypeFilter;
	hasFailures: boolean;
	timeWindow: TimeWindowFilter;
	search: string;
}

/** Every filter. The extras are applied in the browser, to already-fetched data. */
export interface WorkshopFilters extends ServerFilters {
	multiAssetOnly: boolean;
	selectedEnvironments: EnvironmentType[];
	minSize: number;
	maxSize: number;
}

function parseSizeParam(raw: string | null, fallback: number): number {
	if (raw === null) return fallback;
	const parsed = Number(raw);
	return (WORKSHOP_SIZE_STEPS as readonly number[]).includes(parsed) ? parsed : fallback;
}

/**
 * The built-in default view. `defaultClusters` is the one server-provided part
 * (environment, status and time defaults are static).
 */
export function defaultFilters(defaultClusters: string[]): WorkshopFilters {
	return {
		selectedClusters: defaultClusters,
		selectedStatuses: [...DEFAULT_WORKSHOP_STATUSES],
		whiteGlove: false,
		provisionType: 'all',
		hasFailures: false,
		timeWindow: '24h',
		search: '',
		multiAssetOnly: false,
		selectedEnvironments: ['prod', 'event'],
		minSize: WORKSHOP_SIZE_MIN,
		maxSize: WORKSHOP_SIZE_MAX
	};
}

/**
 * The server-applied filters of a query that has params. A missing param means
 * "no filter" here, not "the default": defaults only apply to a bare URL, see
 * `parseFilters`.
 *
 * Kept separate from the client-only filters so a `load()` that fetches data can
 * read just these params and not rerun when, say, only the environment changes
 * (SvelteKit tracks `searchParams.get/getAll/has` per param).
 */
export function parseServerFilters(params: URLSearchParams): ServerFilters {
	const rawProvType = params.get('provision_type') || 'all';
	const provisionType = VALID_PROVISION_TYPES.includes(rawProvType as ProvisionTypeFilter)
		? (rawProvType as ProvisionTypeFilter)
		: 'all';

	const rawTime = params.get('time') || 'all';
	const timeWindow = VALID_TIME_WINDOWS.includes(rawTime as TimeWindowFilter)
		? (rawTime as TimeWindowFilter)
		: '24h';

	return {
		selectedClusters: params.getAll('cluster'),
		selectedStatuses: params
			.getAll('status')
			.filter((s): s is WorkshopStatus => ALL_WORKSHOP_STATUSES.includes(s as WorkshopStatus)),
		whiteGlove: params.get('white_glove') === 'true',
		provisionType,
		hasFailures: params.get('has_failures') === 'true',
		timeWindow,
		search: params.get('search') ?? ''
	};
}

/**
 * Parse a `/workshops` query into filters. A bare URL (no params at all) is the
 * default view; once any param is present, anything missing means "no filter"
 * (so a user who cleared a filter stays cleared).
 */
export function parseFilters(params: URLSearchParams, defaultClusters: string[]): WorkshopFilters {
	if (params.toString().length === 0) return defaultFilters(defaultClusters);

	let minSize = parseSizeParam(params.get('size_min'), WORKSHOP_SIZE_MIN);
	let maxSize = parseSizeParam(params.get('size_max'), WORKSHOP_SIZE_MAX);
	if (minSize > maxSize) [minSize, maxSize] = [maxSize, minSize];

	return {
		...parseServerFilters(params),
		multiAssetOnly: params.get('multi_asset') === 'true',
		selectedEnvironments: params
			.getAll('environment')
			.filter((e): e is EnvironmentType => ENVIRONMENT_VALUES.includes(e as EnvironmentType)),
		minSize,
		maxSize
	};
}

/**
 * Serialize filters to the `/workshops` query string (no leading `?`).
 *
 * `time` is always emitted, so the result is never empty. That matters: an
 * empty query means "first visit, apply the defaults" to `load()`, whereas a
 * user who cleared every filter must stay cleared.
 */
export function buildFilterQuery(f: WorkshopFilters): string {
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
 *
 * Always returns a re-serialized query, never the raw input. If every saved
 * cluster is dropped the result has no `cluster` param, which means "all
 * clusters": the filter widens rather than leaving the user on an empty view.
 */
export function pruneUnknownClusters(query: string, known: string[]): string {
	const params = new URLSearchParams(query);
	if (known.length === 0) return params.toString();
	const kept = params.getAll('cluster').filter((c) => known.includes(c));
	params.delete('cluster');
	for (const c of kept) params.append('cluster', c);
	return params.toString();
}
