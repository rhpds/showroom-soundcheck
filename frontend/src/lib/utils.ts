// Sessions created from a group source are named "<Prefix>: <value>" at
// creation time (see tasks/orchestration.py's create_session calls), before
// metadata resolution has run. GroupSourceList matches a session back to its
// source by this name, so keep it in one place rather than hardcoding the
// prefix in every component that builds or parses it.
export const WORKSHOP_SESSION_PREFIX = 'Workshop: ';

export function sourceSessionName(type: string, value: string): string {
	if (type === 'rc_guid') return `RC: ${value}`;
	if (type === 'workshop_guid') return `${WORKSHOP_SESSION_PREFIX}${value}`;
	if (type === 'pool') return `Pool: ${value}`;
	return value;
}

export function relativeTime(dateStr: string): string {
	const diff = Date.now() - new Date(dateStr).getTime();
	const mins = Math.floor(diff / 60000);
	if (mins < 1) return 'just now';
	if (mins < 60) return `${mins}m ago`;
	const hours = Math.floor(mins / 60);
	if (hours < 24) return `${hours}h ago`;
	const days = Math.floor(hours / 24);
	return `${days}d ago`;
}

/**
 * Full local timestamp with seconds and timezone, for tooltips and detail rows
 * where `relativeTime` is too coarse. `timeStyle: 'long'` is what adds the
 * zone; `dateStyle`/`timeStyle` cannot be combined with component options
 * (MDN `Intl.DateTimeFormat`), so don't add `hour`/`month` alongside them.
 * Returns '' for an unparseable value so callers can render it unconditionally.
 */
export function formatTimestamp(dateStr: string): string {
	const d = new Date(dateStr);
	if (isNaN(d.getTime())) return '';
	return d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'long' });
}

/** Compact elapsed time: `850ms`, `42s`, `3m 12s`, `1h 05m`. */
export function formatDuration(ms: number): string {
	if (!Number.isFinite(ms)) return '';
	const total = Math.max(0, Math.round(ms));
	if (total < 1000) return `${total}ms`;
	const totalSecs = Math.floor(total / 1000);
	if (totalSecs < 60) return `${totalSecs}s`;
	const mins = Math.floor(totalSecs / 60);
	const secs = totalSecs % 60;
	if (mins < 60) return `${mins}m ${String(secs).padStart(2, '0')}s`;
	const hours = Math.floor(mins / 60);
	return `${hours}h ${String(mins % 60).padStart(2, '0')}m`;
}

/**
 * Wall-clock runtime of one session run: created -> completed, so it includes
 * any time spent `pending`/`queued` (sessions have no `started_at`; a re-run is
 * a fresh session, so `created_at` is when this run was kicked off).
 * `null` while the session has not completed, or if either timestamp is junk.
 */
export function sessionRuntimeMs(createdAt: string, completedAt: string | null): number | null {
	if (!completedAt) return null;
	const start = new Date(createdAt).getTime();
	const end = new Date(completedAt).getTime();
	if (isNaN(start) || isNaN(end)) return null;
	return Math.max(0, end - start);
}

export function getTimeRange(timeWindow: TimeWindowFilter): {
	from_time?: string;
	to_time?: string;
} {
	const now = new Date();
	switch (timeWindow) {
		case 'today': {
			const start = new Date(now);
			start.setHours(0, 0, 0, 0);
			const end = new Date(now);
			end.setHours(23, 59, 59, 999);
			return { from_time: start.toISOString(), to_time: end.toISOString() };
		}
		case '24h': {
			const end = new Date(now.getTime() + 24 * 60 * 60 * 1000);
			return { from_time: now.toISOString(), to_time: end.toISOString() };
		}
		case 'week': {
			const end = new Date(now.getTime() + 7 * 24 * 60 * 60 * 1000);
			return { from_time: now.toISOString(), to_time: end.toISOString() };
		}
		default:
			return {};
	}
}

import type { WorkshopDashboardItem, WorkshopStatus, WorkshopSummary } from './types';

export interface WorkshopStatusStyle {
	bg: string;
	text: string;
	border: string;
	label: string;
	colorName: string;
}

const WORKSHOP_STATUS_MAP: Record<WorkshopStatus, WorkshopStatusStyle> = {
	running: {
		bg: 'var(--sc-green-bg)',
		text: 'var(--sc-green-text)',
		border: 'var(--sc-green-border)',
		label: 'Running',
		colorName: 'green'
	},
	provisioning: {
		bg: 'var(--sc-blue-bg)',
		text: 'var(--sc-blue-text)',
		border: 'var(--sc-blue-border)',
		label: 'Provisioning',
		colorName: 'blue'
	},
	scheduled: {
		bg: 'var(--sc-gold-bg)',
		text: 'var(--sc-gold-text)',
		border: 'var(--sc-gold-border)',
		label: 'Scheduled',
		colorName: 'gold'
	},
	stopped: {
		bg: 'var(--sc-muted-bg)',
		text: 'var(--sc-muted-text)',
		border: 'var(--sc-muted-border)',
		label: 'Stopped',
		colorName: 'grey'
	},
	degraded: {
		bg: 'var(--sc-orange-bg)',
		text: 'var(--sc-orange-text)',
		border: 'var(--sc-orange-border)',
		label: 'Degraded',
		colorName: 'orange'
	},
	failed: {
		bg: 'var(--sc-red-bg)',
		text: 'var(--sc-red-text)',
		border: 'var(--sc-red-border)',
		label: 'Failed',
		colorName: 'red'
	},
	completed: {
		bg: 'var(--sc-grey-bg)',
		text: 'var(--sc-grey-text)',
		border: 'var(--sc-grey-border)',
		label: 'Completed',
		colorName: 'grey'
	},
	terminating: {
		bg: 'var(--sc-purple-bg)',
		text: 'var(--sc-purple-text)',
		border: 'var(--sc-purple-border)',
		label: 'Terminating',
		colorName: 'purple'
	},
	unknown: {
		bg: 'var(--sc-grey-bg)',
		text: 'var(--sc-grey-text)',
		border: 'var(--sc-grey-border)',
		label: 'Unknown',
		colorName: 'grey'
	}
};

export function workshopStatusStyle(status: WorkshopStatus): WorkshopStatusStyle {
	return WORKSHOP_STATUS_MAP[status] ?? WORKSHOP_STATUS_MAP.unknown;
}

export function workshopStatusColor(status: WorkshopStatus): string {
	return workshopStatusStyle(status).colorName;
}

export function workshopStatusLabel(status: WorkshopStatus): string {
	return workshopStatusStyle(status).label;
}

export function workshopStatusBg(status: WorkshopStatus): string {
	return workshopStatusStyle(status).bg;
}

export function workshopStatusTextColor(status: WorkshopStatus): string {
	return workshopStatusStyle(status).text;
}

export function workshopStatusBorder(status: WorkshopStatus): string {
	return workshopStatusStyle(status).border;
}

/**
 * Compute workshop summary counts from a concrete list of items, mirroring
 * the backend's `build_summary()`. Used so the summary cards on /workshops
 * reflect client-only filters (environment, size range, multi-asset-only)
 * that never reach the server, rather than the server's own summary (which
 * only accounts for server-side filters and goes stale once a client-only
 * filter narrows what's actually displayed).
 */
export function buildWorkshopSummary(items: WorkshopDashboardItem[]): WorkshopSummary {
	const summary: WorkshopSummary = {
		total: items.length,
		scheduled: 0,
		provisioning: 0,
		running: 0,
		stopped: 0,
		degraded: 0,
		failed: 0,
		completed: 0,
		terminating: 0
	};
	for (const item of items) {
		switch (item.status) {
			case 'scheduled':
				summary.scheduled++;
				break;
			case 'provisioning':
				summary.provisioning++;
				break;
			case 'running':
				summary.running++;
				break;
			case 'stopped':
				summary.stopped++;
				break;
			case 'degraded':
				summary.degraded++;
				break;
			case 'failed':
				summary.failed++;
				break;
			case 'completed':
				summary.completed++;
				break;
			case 'terminating':
				summary.terminating++;
				break;
		}
	}
	return summary;
}

export const VALID_PROVISION_TYPES = ['all', 'self_service', 'demo_team'] as const;
export type ProvisionTypeFilter = (typeof VALID_PROVISION_TYPES)[number];

export const VALID_TIME_WINDOWS = ['all', 'today', '24h', 'week'] as const;
export type TimeWindowFilter = (typeof VALID_TIME_WINDOWS)[number];

export const ENVIRONMENT_VALUES = ['prod', 'dev', 'test', 'event'] as const;
export type EnvironmentType = (typeof ENVIRONMENT_VALUES)[number];

const ENVIRONMENT_LABELS: Record<EnvironmentType, string> = {
	prod: 'Prod',
	dev: 'Dev',
	test: 'Test',
	event: 'Event'
};

export function environmentLabel(env: EnvironmentType): string {
	return ENVIRONMENT_LABELS[env];
}

function matchEnvironmentSegment(
	segment: string,
	allowRandomSuffix: boolean
): EnvironmentType | null {
	for (const env of ENVIRONMENT_VALUES) {
		if (segment === env || (allowRandomSuffix && segment.startsWith(`${env}-`))) {
			return env;
		}
	}
	return null;
}

/**
 * Derive a workshop's environment (prod/dev/test/event).
 *
 * Sources, in priority order:
 * 1. `catalog_item`'s last dot-segment, e.g. "rh1-2027.lb2081a-pqc.event" ->
 *    "event". This is the most reliable signal: the Kubernetes object `name`
 *    is truncated to 63 chars, which can cut the stage mid-word
 *    ("...crypto.eve-5n4o1"), so it can't be trusted on its own.
 * 2. `name`'s last dot-segment, `{env}-{random}`, e.g.
 *    "openshift-cnv.ocp-virt-roadshow-2026.dev-z66th" -> "dev".
 * 3. `namespace` prefix `event-`: SelfPacedLabs have neither a stage suffix
 *    in the catalog item nor dots in the name, but live in `event-*` namespaces.
 */
export function extractEnvironment(
	item: Pick<WorkshopDashboardItem, 'name' | 'catalog_item' | 'namespace'>
): EnvironmentType | null {
	const catalogSegment = (item.catalog_item ?? '').split('.').pop() ?? '';
	const fromCatalog = matchEnvironmentSegment(catalogSegment, false);
	if (fromCatalog) return fromCatalog;

	const nameSegment = (item.name ?? '').split('.').pop() ?? '';
	const fromName = matchEnvironmentSegment(nameSegment, true);
	if (fromName) return fromName;

	if ((item.namespace ?? '').startsWith('event-')) return 'event';
	return null;
}

/** Every selectable workshop status, in the order chips are rendered. */
export const ALL_WORKSHOP_STATUSES: WorkshopStatus[] = [
	'scheduled',
	'provisioning',
	'running',
	'stopped',
	'degraded',
	'failed',
	'completed',
	'terminating'
];

/**
 * Statuses selected on a fresh visit (no filters in the URL).
 *
 * `terminating` is omitted for the same reason `stopped` and `completed`
 * are: the default view is about workshops needing attention, not ones
 * already finished or gone. It's an ordinary chip in every other respect —
 * click it to see them, and an empty selection ("Clear filters") shows
 * every status including this one.
 *
 * `readonly` on purpose: this array is a module-level singleton that gets
 * handed to `$state()` in the workshops page. Svelte deep-proxies `$state`
 * arrays, so an in-place `push`/`splice` on the selection would mutate this
 * default for every later fresh visit in the same session. Callers copy it
 * (`[...DEFAULT_WORKSHOP_STATUSES]`); the type stops that being optional.
 */
export const DEFAULT_WORKSHOP_STATUSES: readonly WorkshopStatus[] = [
	'scheduled',
	'provisioning',
	'failed',
	'degraded'
];

/**
 * Discrete, ordered step values for the workshop size range filter.
 * Spaced denser at the low end (where most workshops fall: 1-15 users)
 * and coarser at the high end, giving a "log-scale-like" feel without
 * needing exponential math. The top step is treated as uncapped ("300+")
 * since very few workshops exceed it.
 */
export const WORKSHOP_SIZE_STEPS = [
	1, 2, 3, 4, 5, 10, 15, 20, 25, 30, 50, 75, 100, 150, 200, 300
] as const;
export const WORKSHOP_SIZE_MIN: number = WORKSHOP_SIZE_STEPS[0];
export const WORKSHOP_SIZE_MAX: number = WORKSHOP_SIZE_STEPS[WORKSHOP_SIZE_STEPS.length - 1];
