import type { PageLoad } from './$types';
import { getClusters, listWorkshops } from '$lib/api';
import type { WorkshopListResponse, WorkshopStatus } from '$lib/types';
import {
	VALID_PROVISION_TYPES,
	VALID_TIME_WINDOWS,
	ENVIRONMENT_VALUES,
	ALL_WORKSHOP_STATUSES,
	DEFAULT_WORKSHOP_STATUSES,
	WORKSHOP_SIZE_STEPS,
	WORKSHOP_SIZE_MIN,
	WORKSHOP_SIZE_MAX,
	getTimeRange,
	type ProvisionTypeFilter,
	type TimeWindowFilter,
	type EnvironmentType
} from '$lib/utils';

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

	const timeRange = getTimeRange(timeWindow);
	const paramsFor = (selectedClusters: string[]) => ({
		cluster: selectedClusters.length > 0 ? selectedClusters : undefined,
		status: selectedStatuses.length > 0 ? selectedStatuses : undefined,
		white_glove: whiteGlove ? ('true' as const) : undefined,
		provision_type:
			provisionType !== 'all' ? (provisionType as 'self_service' | 'demo_team') : undefined,
		has_failures: hasFailures || undefined,
		search: search || undefined,
		limit: 500,
		...timeRange
	});
	const fetchWorkshops = (selectedClusters: string[]) =>
		listWorkshops(paramsFor(selectedClusters)).catch((): WorkshopListResponse | null => null);

	// The cluster filter is the only default that comes from the server
	// (environment and status defaults are static). It is needed to build the
	// request only when the URL has no params at all (an explicit `cluster`
	// implies params). In every other case the workshops request doesn't depend
	// on the cluster list, so the two run concurrently instead of costing two
	// sequential round trips.
	let clustersResp: ClustersResponse;
	let selectedClusters: string[];
	let workshopsResult: WorkshopListResponse | null;
	if (hasAnyParams) {
		selectedClusters = rawClusters;
		[clustersResp, workshopsResult] = await Promise.all([
			loadClusters(),
			fetchWorkshops(selectedClusters)
		]);
	} else {
		clustersResp = await loadClusters();
		selectedClusters = clustersResp.default_clusters;
		workshopsResult = await fetchWorkshops(selectedClusters);
	}

	return {
		clusters: clustersResp.clusters,
		initialWorkshops: workshopsResult,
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
