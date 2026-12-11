import { redirect } from '@sveltejs/kit';
import type { PageLoad } from './$types';
import { getClusters } from '$lib/api';
import type { WorkshopListResponse } from '$lib/types';
import {
	buildFilterQuery,
	defaultFilters,
	loadSavedFilterQuery,
	parseFilters,
	pruneUnknownClusters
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

	// A bare /workshops always redirects, so the URL is the single source of
	// truth: shareable, and Back works. Explicit URLs are never overridden.
	//   precedence: URL params > last-used filters > built-in defaults
	// The sidebar link restores the last explicit filter set; with nothing saved
	// the built-in defaults are written into the URL, so a link copied from the
	// default view shows the same thing to everyone. `ssr` is off, so
	// localStorage is always available here.
	if (!hasAnyParams) {
		const clustersResp = await loadClusters();
		const saved = loadSavedFilterQuery();
		const query = saved
			? pruneUnknownClusters(saved, clustersResp.clusters)
			: buildFilterQuery(defaultFilters(clustersResp.default_clusters));
		redirect(307, `${url.pathname}?${query}${url.hash}`);
	}

	// With params in the URL the request doesn't depend on the cluster list, so
	// the two run concurrently.
	const filters = parseFilters(url.searchParams, []);
	const [clustersResp, result] = await Promise.all([
		loadClusters(),
		workshopFetcher.fetch(filters).then(
			(workshops): WorkshopsResult => ({ workshops, workshopsError: '' }),
			(e: unknown): WorkshopsResult => ({
				workshops: null,
				workshopsError: e instanceof Error ? e.message : 'Failed to load workshops'
			})
		)
	]);

	// Whether these filters should be remembered as "last used". The built-in
	// defaults must not be, unless something else is already remembered: saving
	// them would freeze today's server-provided default clusters into the user's
	// preferences, but a user who opens a default-looking link while a different
	// set is saved expects the link to win.
	const isDefaultView =
		buildFilterQuery(filters) === buildFilterQuery(defaultFilters(clustersResp.default_clusters));
	const explicit = !isDefaultView || loadSavedFilterQuery() !== null;

	return {
		clusters: clustersResp.clusters,
		explicit,
		filters,
		...result
	};
};
