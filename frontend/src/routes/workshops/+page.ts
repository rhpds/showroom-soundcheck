import { redirect } from '@sveltejs/kit';
import type { PageLoad } from './$types';
import { getClusters } from '$lib/api';
import type { WorkshopListResponse } from '$lib/types';
import {
	loadSavedFilterQuery,
	parseFilters,
	pruneUnknownClusters,
	type WorkshopFilters
} from '$lib/workshopFilters';
import { WORKSHOPS_DEPENDENCY, workshopFetcher } from '$lib/workshopData';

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

type WorkshopsResult =
	| { workshops: WorkshopListResponse; workshopsError: '' }
	| { workshops: null; workshopsError: string };

export const load: PageLoad = async ({ url, depends }) => {
	// The page refreshes the list (timer, Refresh button) with
	// `invalidate(WORKSHOPS_DEPENDENCY)`, which reruns only this load.
	depends(WORKSHOPS_DEPENDENCY);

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

	const fetchResult = (f: WorkshopFilters): Promise<WorkshopsResult> =>
		workshopFetcher.fetch(f).then(
			(workshops): WorkshopsResult => ({ workshops, workshopsError: '' }),
			(e: unknown): WorkshopsResult => ({
				workshops: null,
				workshopsError: e instanceof Error ? e.message : 'Failed to load workshops'
			})
		);

	// With params in the URL the request doesn't depend on the cluster list, so
	// the two run concurrently. A bare URL needs the server's default clusters to
	// know what to request.
	let clustersResp: ClustersResponse;
	let filters: WorkshopFilters;
	let result: WorkshopsResult;
	if (hasAnyParams) {
		filters = parseFilters(url.searchParams, []);
		[clustersResp, result] = await Promise.all([loadClusters(), fetchResult(filters)]);
	} else {
		clustersResp = await loadClusters();
		filters = parseFilters(url.searchParams, clustersResp.default_clusters);
		result = await fetchResult(filters);
	}

	return {
		clusters: clustersResp.clusters,
		// False when the filters are just the built-in defaults (bare URL, nothing
		// saved); those must not be saved as "last used".
		explicit: hasAnyParams,
		filters,
		...result
	};
};
