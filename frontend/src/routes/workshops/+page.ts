import { redirect } from '@sveltejs/kit';
import type { PageLoad } from './$types';
import { getClusters } from '$lib/api';
import type { WorkshopStatus } from '$lib/types';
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
} from '$lib/utils';
import { loadSavedFilterQuery, pruneUnknownClusters } from '$lib/workshopFilters';

type ClustersResponse = Awaited<ReturnType<typeof getClusters>>;

// The cluster list and its defaults are static server config (an in-memory
// lookup on the backend), so fetch them once per page load of the app rather
// than on every visit to /workshops. A failure is not cached: the next visit
// retries.
let clustersPromise: Promise<ClustersResponse> | null = null;

function loadClusters(): Promise<ClustersResponse> {
	clustersPromise ??= getClusters().catch(() => {
		clustersPromise = null;
		return { clusters: [], default_clusters: [] };
	});
	return clustersPromise;
}

function parseSizeParam(raw: string | null, fallback: number): number {
	if (raw === null) return fallback;
	const parsed = Number(raw);
	return (WORKSHOP_SIZE_STEPS as readonly number[]).includes(parsed) ? parsed : fallback;
}

export const load: PageLoad = async ({ url }) => {
	const hasAnyParams = url.searchParams.toString().length > 0;

	// Precedence: URL params > last-used filters > built-in defaults. A bare
	// /workshops (e.g. the sidebar link) restores the last explicit filter set by
	// redirecting to it, so the URL stays the single source of truth: shareable,
	// and Back works. Explicit URLs are never overridden. `ssr` is off, so
	// localStorage is always available here.
	if (!hasAnyParams) {
		const saved = loadSavedFilterQuery();
		if (saved) {
			const { clusters } = await loadClusters();
			redirect(307, `${url.pathname}?${pruneUnknownClusters(saved, clusters)}`);
		}
	}

	const rawClusters = url.searchParams.getAll('cluster');
	const whiteGlove = url.searchParams.get('white_glove') === 'true';
	const multiAssetOnly = url.searchParams.get('multi_asset') === 'true';

	const rawProvType = url.searchParams.get('provision_type') || 'all';
	const provisionType: ProvisionTypeFilter = VALID_PROVISION_TYPES.includes(
		rawProvType as ProvisionTypeFilter
	)
		? (rawProvType as ProvisionTypeFilter)
		: 'all';

	const rawEnvironments = url.searchParams.getAll('environment');
	const selectedEnvironments: EnvironmentType[] =
		rawEnvironments.length > 0
			? rawEnvironments.filter((e): e is EnvironmentType =>
					ENVIRONMENT_VALUES.includes(e as EnvironmentType)
				)
			: hasAnyParams
				? []
				: (['prod', 'event'] as EnvironmentType[]);

	const rawStatuses = url.searchParams.getAll('status');
	const selectedStatuses =
		rawStatuses.length > 0
			? rawStatuses.filter((s): s is WorkshopStatus =>
					ALL_WORKSHOP_STATUSES.includes(s as WorkshopStatus)
				)
			: hasAnyParams
				? []
				: [...DEFAULT_WORKSHOP_STATUSES];

	const hasFailures = url.searchParams.get('has_failures') === 'true';

	const search = url.searchParams.get('search') ?? '';

	let minSize = parseSizeParam(url.searchParams.get('size_min'), WORKSHOP_SIZE_MIN);
	let maxSize = parseSizeParam(url.searchParams.get('size_max'), WORKSHOP_SIZE_MAX);
	if (minSize > maxSize) {
		[minSize, maxSize] = [maxSize, minSize];
	}

	const rawTime = url.searchParams.get('time') || (hasAnyParams ? 'all' : '24h');
	const timeWindow: TimeWindowFilter = VALID_TIME_WINDOWS.includes(rawTime as TimeWindowFilter)
		? (rawTime as TimeWindowFilter)
		: '24h';

	// The cluster filter is the only default that comes from the server
	// (environment and status defaults are static), so it is needed to resolve
	// the filters when the URL has no params at all.
	//
	// `load()` deliberately does NOT fetch the workshop list. Filters are
	// applied by the component (`loadData`), which is the one place that owns
	// fetching, aborting superseded requests and the refresh timer. Fetching
	// here as well would double-request on every filter change, since each
	// filter change navigates (and so re-runs `load`) to keep the URL in sync.
	const clustersResp = await loadClusters();
	const selectedClusters = hasAnyParams ? rawClusters : clustersResp.default_clusters;

	return {
		clusters: clustersResp.clusters,
		// False when the filters are just the built-in defaults (bare URL, nothing
		// saved); those must not be saved as "last used".
		explicit: hasAnyParams,
		filters: {
			selectedClusters,
			whiteGlove,
			multiAssetOnly,
			provisionType,
			selectedEnvironments,
			selectedStatuses,
			hasFailures,
			timeWindow,
			minSize,
			maxSize,
			search
		}
	};
};
