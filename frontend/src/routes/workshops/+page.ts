import { redirect } from '@sveltejs/kit';
import type { PageLoad } from './$types';
import { getClusters } from '$lib/api';
import { loadSavedFilterQuery, parseFilters, pruneUnknownClusters } from '$lib/workshopFilters';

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

	// The cluster filter is the only default that comes from the server, so it is
	// needed to resolve the filters when the URL has no params at all.
	//
	// `load()` deliberately does NOT fetch the workshop list. Filters are
	// applied by the component (`loadData`), which is the one place that owns
	// fetching, aborting superseded requests and the refresh timer. Fetching
	// here as well would double-request on every filter change, since each
	// filter change navigates (and so re-runs `load`) to keep the URL in sync.
	const clustersResp = await loadClusters();

	return {
		clusters: clustersResp.clusters,
		// False when the filters are just the built-in defaults (bare URL, nothing
		// saved); those must not be saved as "last used".
		explicit: hasAnyParams,
		filters: parseFilters(url.searchParams, clustersResp.default_clusters)
	};
};
