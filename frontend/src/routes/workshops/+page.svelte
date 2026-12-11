<script lang="ts">
	import { onMount, untrack } from 'svelte';
	import { goto, invalidate } from '$app/navigation';
	import { navigating, page } from '$app/state';
	import type { WorkshopDashboardItem, WorkshopListResponse, WorkshopStatus } from '$lib/types';
	import { createCheckStatusManager } from '$lib/checkStatuses.svelte';
	import {
		getTimeRange,
		extractEnvironment,
		buildWorkshopSummary,
		WORKSHOP_SIZE_MIN,
		WORKSHOP_SIZE_MAX,
		type ProvisionTypeFilter,
		type TimeWindowFilter,
		type EnvironmentType
	} from '$lib/utils';
	import WorkshopTimeline from '$lib/components/WorkshopTimeline.svelte';
	import WorkshopSummaryCards from '$lib/components/WorkshopSummaryCards.svelte';
	import WorkshopFilterBar from '$lib/components/WorkshopFilterBar.svelte';
	import { buildFilterQuery, clearSavedFilterQuery, saveFilterQuery } from '$lib/workshopFilters';
	import { WORKSHOPS_DEPENDENCY, workshopFetcher } from '$lib/workshopData';

	let { data: pageData } = $props();

	const emptyWorkshops: WorkshopListResponse = {
		items: [],
		multi_workshops: [],
		summary: {
			total: 0,
			scheduled: 0,
			provisioning: 0,
			running: 0,
			stopped: 0,
			degraded: 0,
			failed: 0,
			completed: 0,
			terminating: 0
		},
		cluster_errors: [],
		fetched_at: ''
	};

	// The list comes from `load()` (see +page.ts); a failed fetch arrives as
	// `workshopsError` with no data.
	let data = $derived(pageData.workshops ?? emptyWorkshops);
	let clusters = $derived(pageData.clusters);
	// Errors from user actions (e.g. starting a check), as opposed to loading.
	let actionError = $state('');
	let error = $derived(actionError || pageData.workshopsError);
	// True while a manual/timer refresh is in flight. Navigations (filter changes,
	// Back/Forward) are covered by `navigating`; `invalidate()` isn't a navigation.
	let invalidating = $state(false);
	let refreshing = $derived(invalidating || navigating.to !== null);

	// Track which MultiWorkshops are expanded
	let expandedMultiWorkshops = $state(new Set<string>());

	function toggleMultiWorkshop(name: string) {
		const next = new Set(expandedMultiWorkshops);
		if (next.has(name)) {
			next.delete(name);
		} else {
			next.add(name);
		}
		expandedMultiWorkshops = next;
	}

	// The URL is the source of truth: `load()` parses it into `pageData.filters`,
	// and these follow it. SvelteKit reuses this component across same-route
	// navigations (Back/Forward, the sidebar link), so they must be derived, not
	// copied once. They are deriveds the filter bar can still assign to (via
	// `bind:`): the edit shows immediately and is replaced by the URL's value once
	// the navigation that `handleFilterChange` starts has loaded.
	let selectedClusters = $derived(pageData.filters.selectedClusters);
	let whiteGlove = $derived(pageData.filters.whiteGlove);
	let multiAssetOnly = $derived(pageData.filters.multiAssetOnly);
	let provisionType = $derived<ProvisionTypeFilter>(pageData.filters.provisionType);
	let selectedEnvironments = $derived<EnvironmentType[]>(pageData.filters.selectedEnvironments);
	let selectedStatuses = $derived<WorkshopStatus[]>(pageData.filters.selectedStatuses);
	let hasFailures = $derived(pageData.filters.hasFailures);
	let timeWindow = $derived<TimeWindowFilter>(pageData.filters.timeWindow);
	let minSize = $derived(pageData.filters.minSize);
	let maxSize = $derived(pageData.filters.maxSize);
	let search = $derived(pageData.filters.search);

	// A new list (not the same one reused for a client-only filter change) is a
	// fresh load: reset the action error and re-read the workshops' check status.
	let workshops = $derived(pageData.workshops);
	$effect(() => {
		void workshops;
		untrack(() => {
			actionError = '';
			lastLoadAt = Date.now();
			checks.load();
		});
	});

	// Remember the last explicit filter set so a bare /workshops visit (sidebar
	// link) can restore it; see `load()` in +page.ts. Saved from `pageData`, not
	// the local state, so it covers user edits, shared links and back/forward
	// alike. `explicit` is false for the untouched built-in defaults, which are
	// not saved (see `load()`).
	$effect(() => {
		if (!pageData.explicit) return;
		saveFilterQuery(buildFilterQuery(pageData.filters));
	});

	// The one place that navigates to a filter URL. Keeps the user's scroll position
	// and focus (they are typing in or clicking the filter bar). These are the
	// SvelteKit 2 option names; SvelteKit 3 renamed them to `replace` and
	// `reset: false`, so update here only when upgrading.
	function navigateTo(href: string, opts: { replace: boolean }) {
		void goto(href, { replaceState: opts.replace, noScroll: true, keepFocus: true });
	}

	// Go back to the built-in default view. "Clear all" can't do this: it means
	// *no* filters, which is a different (and now persisted) state.
	function resetToDefaults() {
		clearSavedFilterQuery();
		navigateTo(page.url.pathname, { replace: false });
	}

	function matchesEnvironment(item: WorkshopDashboardItem): boolean {
		if (selectedEnvironments.length === 0) return true;
		const env = extractEnvironment(item);
		return env !== null && selectedEnvironments.includes(env);
	}

	// `users_total` only reflects users actually assigned to a provisioned
	// environment — it's 0 for every "scheduled" workshop that hasn't started
	// provisioning yet, and stays far below `provision_ordered` (the
	// intended/ordered instance count, populated as soon as the workshop is
	// ordered) while provisioning is still in progress. A single workshop can
	// therefore have very different user and instance counts at the same
	// time (e.g. 120 instances ordered but only 2 users assigned so far), so
	// collapsing them into one number (e.g. via `Math.max`) would make the
	// size filter spuriously exclude/include workshops based on whichever
	// count happens to be larger. Instead, match if *either* count falls
	// within the selected range.
	function matchesSize(item: WorkshopDashboardItem): boolean {
		const inRange = (n: number) => n >= minSize && (maxSize >= WORKSHOP_SIZE_MAX || n <= maxSize);
		return inRange(item.users_total) || inRange(item.provision_ordered);
	}

	let filteredItems = $derived(data.items.filter((w) => matchesEnvironment(w) && matchesSize(w)));

	let filteredMultiWorkshops = $derived(
		(data.multi_workshops ?? []).filter((mw) =>
			mw.children.some((child) => matchesEnvironment(child) && matchesSize(child))
		)
	);

	let hasContent = $derived(filteredItems.length > 0 || filteredMultiWorkshops.length > 0);

	// The server's `data.summary` only accounts for filters sent to the API
	// (cluster, status, white_glove, provision_type, has_failures, time
	// window, search). Environment, size range, and "multi-asset only" are
	// applied purely client-side, so once any of those narrow what's
	// rendered, `data.summary` goes stale relative to what's on screen.
	// Recompute the summary from the same items actually being displayed so
	// the counters always match the timeline below.
	let displayedSummary = $derived(
		buildWorkshopSummary([
			...(multiAssetOnly ? [] : filteredItems),
			...(data.multi_workshops ?? []).flatMap((mw) =>
				mw.children.filter((child) => matchesEnvironment(child) && matchesSize(child))
			)
		])
	);

	let hasActiveFilters = $derived(
		selectedClusters.length > 0 ||
			whiteGlove ||
			provisionType !== 'all' ||
			selectedEnvironments.length > 0 ||
			selectedStatuses.length > 0 ||
			hasFailures ||
			timeWindow !== 'all' ||
			minSize > WORKSHOP_SIZE_MIN ||
			maxSize < WORKSHOP_SIZE_MAX ||
			search !== ''
	);

	function clearAllFilters() {
		selectedClusters = [];
		whiteGlove = false;
		provisionType = 'all';
		selectedEnvironments = [];
		selectedStatuses = [];
		hasFailures = false;
		timeWindow = 'all';
		minSize = WORKSHOP_SIZE_MIN;
		maxSize = WORKSHOP_SIZE_MAX;
		search = '';
		handleFilterChange();
	}

	const REFRESH_INTERVAL_MS = 60_000;
	let lastLoadAt = Date.now();

	// Refetch the list (timer, Refresh button). Filter changes and Back/Forward
	// don't come through here: they navigate, which reruns `load()` itself.
	async function refresh() {
		invalidating = true;
		try {
			// Otherwise the fetcher would hand back the list it already has.
			workshopFetcher.invalidate();
			await invalidate(WORKSHOPS_DEPENDENCY);
		} finally {
			invalidating = false;
		}
	}

	function syncFiltersToUrl() {
		const qs = buildFilterQuery({
			selectedClusters,
			whiteGlove,
			multiAssetOnly,
			provisionType,
			selectedEnvironments,
			selectedStatuses,
			hasFailures,
			minSize,
			maxSize,
			search,
			timeWindow
		});
		navigateTo(`${page.url.pathname}?${qs}`, { replace: true });
	}

	// A filter change is a navigation: `load()` reruns for the new URL and
	// refetches only if a server-applied filter changed (see workshopFetch.ts).
	function handleFilterChange() {
		syncFiltersToUrl();
	}

	function formatFetchedAt(iso: string): string {
		if (!iso) return '';
		try {
			return new Date(iso).toLocaleTimeString(undefined, {
				hour: '2-digit',
				minute: '2-digit',
				second: '2-digit'
			});
		} catch {
			return '';
		}
	}

	// ---------------------------------------------------------------------------
	// Check status management
	// ---------------------------------------------------------------------------

	const checks = createCheckStatusManager(() => {
		const ids = new Set<string>();
		for (const ws of data.items) {
			if (ws.workshop_id) ids.add(ws.workshop_id);
		}
		for (const mws of data.multi_workshops ?? []) {
			for (const child of mws.children) {
				if (child.workshop_id) ids.add(child.workshop_id);
			}
		}
		return [...ids];
	});

	let checkStatuses = $derived(checks.statuses);

	async function runCheck(workshopId: string, cluster: string, displayName: string) {
		const err = await checks.run(workshopId, cluster, displayName);
		if (err) actionError = err;
	}

	onMount(() => {
		// Each refresh is a live Kubernetes read, so don't spend one on a tab nobody
		// is looking at; catch up as soon as it becomes visible again.
		const refreshInterval = setInterval(() => {
			if (!error && !document.hidden) void refresh();
		}, REFRESH_INTERVAL_MS);
		function onVisibilityChange() {
			if (!document.hidden && !error && Date.now() - lastLoadAt >= REFRESH_INTERVAL_MS)
				void refresh();
		}
		document.addEventListener('visibilitychange', onVisibilityChange);
		return () => {
			clearInterval(refreshInterval);
			document.removeEventListener('visibilitychange', onVisibilityChange);
			checks.destroy();
		};
	});
</script>

<div class="page-header">
	<h1 class="pf-v6-c-title pf-m-2xl">Workshops</h1>
	<div class="page-header__actions">
		{#if data.fetched_at}
			<span class="data-freshness" title="Cluster data fetched at {data.fetched_at}">
				{formatFetchedAt(data.fetched_at)}
			</span>
		{/if}
		<button
			class="pf-v6-c-button pf-m-plain"
			aria-label="Refresh"
			title="Refresh"
			onclick={() => void refresh()}
			disabled={refreshing}
		>
			<svg
				viewBox="0 0 16 16"
				width="16"
				height="16"
				fill="currentColor"
				aria-hidden="true"
				class:spin={refreshing}
			>
				<path
					d="M11.534 7h3.932a.25.25 0 0 1 .192.41l-1.966 2.36a.25.25 0 0 1-.384 0l-1.966-2.36A.25.25 0 0 1 11.534 7zm-7.068 2H.534a.25.25 0 0 1-.192-.41l1.966-2.36a.25.25 0 0 1 .384 0l1.966 2.36A.25.25 0 0 1 4.466 9zM8 3a5 5 0 0 0-4.546 2.914.5.5 0 1 1-.908-.428A6 6 0 0 1 13.938 7H12.5A5.002 5.002 0 0 0 8 3zm5.454 7.086A5 5 0 0 1 3.5 9h1.438a4.002 4.002 0 0 0 7.646.914.5.5 0 0 1 .87.172z"
				/>
			</svg>
		</button>
	</div>
</div>

<WorkshopSummaryCards summary={displayedSummary} />

<WorkshopFilterBar
	{clusters}
	bind:selectedClusters
	bind:whiteGlove
	bind:multiAssetOnly
	bind:provisionType
	bind:selectedEnvironments
	bind:selectedStatuses
	bind:hasFailures
	bind:timeWindow
	bind:minSize
	bind:maxSize
	bind:search
	onchange={handleFilterChange}
	onreset={pageData.explicit ? resetToDefaults : undefined}
/>

<!-- Content -->
{#if error}
	<div class="pf-v6-c-alert pf-m-danger pf-m-inline" role="alert">
		<div class="pf-v6-c-alert__icon">
			<svg viewBox="0 0 16 16" width="16" height="16" fill="currentColor" aria-hidden="true">
				<path
					d="M8.58 1.55a.67.67 0 0 0-1.16 0l-6.25 11A.67.67 0 0 0 1.75 14h12.5a.67.67 0 0 0 .58-1.01l-6.25-11ZM8 5.5a.5.5 0 0 1 .5.5v3a.5.5 0 0 1-1 0V6a.5.5 0 0 1 .5-.5Zm.56 5.56a.56.56 0 1 1-1.12 0 .56.56 0 0 1 1.12 0Z"
				/>
			</svg>
		</div>
		<p class="pf-v6-c-alert__title">{error}</p>
	</div>
{:else if !hasContent}
	<div class="pf-v6-c-empty-state">
		<div class="pf-v6-c-empty-state__content">
			<h2 class="pf-v6-c-empty-state__title-text">No workshops found</h2>
			<div class="pf-v6-c-empty-state__body">
				{#if hasActiveFilters}
					No workshops match the current filters.
				{:else}
					No workshops are currently active across configured clusters.
				{/if}
			</div>
			{#if hasActiveFilters}
				<div class="pf-v6-c-empty-state__actions">
					<button class="pf-v6-c-button pf-m-link" onclick={clearAllFilters}>
						Clear filters
					</button>
				</div>
			{/if}
		</div>
	</div>
{:else}
	{@const timeRange = getTimeRange(timeWindow)}
	<div class="timeline-wrapper" class:timeline-wrapper--refreshing={refreshing}>
		<WorkshopTimeline
			items={multiAssetOnly ? [] : filteredItems}
			multiWorkshops={filteredMultiWorkshops}
			filterFrom={timeRange.from_time}
			filterTo={timeRange.to_time}
			{timeWindow}
			{checkStatuses}
			onRunCheck={runCheck}
			{expandedMultiWorkshops}
			onToggleMultiWorkshop={toggleMultiWorkshop}
		/>
	</div>
{/if}

<style>
	.page-header {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: var(--pf-t--global--spacer--md, 16px);
		flex-wrap: wrap;
		margin-bottom: var(--pf-t--global--spacer--md, 16px);
	}

	.page-header__actions {
		display: flex;
		align-items: center;
		gap: var(--pf-t--global--spacer--sm, 8px);
	}

	.data-freshness {
		font-size: 0.72rem;
		color: var(--pf-t--global--icon--color--regular, #6a6e73);
		white-space: nowrap;
	}

	.timeline-wrapper {
		transition: opacity 0.2s;
	}

	.timeline-wrapper--refreshing {
		opacity: 0.6;
		pointer-events: none;
	}

	@keyframes spin {
		from {
			transform: rotate(0deg);
		}
		to {
			transform: rotate(360deg);
		}
	}

	.spin {
		animation: spin 1s linear infinite;
	}

	.pf-v6-c-empty-state {
		padding: var(--pf-t--global--spacer--2xl, 48px);
		text-align: center;
	}

	.pf-v6-c-empty-state__title-text {
		margin-bottom: var(--pf-t--global--spacer--sm, 8px);
	}

	.pf-v6-c-empty-state__body {
		margin-bottom: var(--pf-t--global--spacer--md, 16px);
	}
</style>
