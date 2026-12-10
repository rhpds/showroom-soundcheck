<script lang="ts">
	import StatusBadge from './StatusBadge.svelte';
	import GroupSection from './GroupSection.svelte';
	import type { GroupRunPublic, SessionListItem, TargetPublic } from '$lib/types';
	import { WORKSHOP_SESSION_PREFIX } from '$lib/utils';

	let {
		runs,
		runSessions,
		targetsBySession,
		onPreview
	}: {
		runs: GroupRunPublic[];
		runSessions: Record<string, SessionListItem[]>;
		targetsBySession: Record<string, TargetPublic[]>;
		onPreview: (sessionId: string) => void;
	} = $props();

	let expandedRuns = $state.raw<Set<string>>(new Set());

	function toggleRun(runId: string) {
		const next = new Set(expandedRuns);
		if (next.has(runId)) next.delete(runId);
		else next.add(runId);
		expandedRuns = next;
	}

	// Sessions for a workshop_guid source are always named "Workshop: <guid>" at
	// creation time (see tasks/orchestration.py and $lib/utils's sourceSessionName),
	// before metadata resolution knows whether the GUID is a Workshop or a
	// SelfPacedLab -- that name is also the key GroupSourceList uses to match a
	// session back to its source, so it can't change. Once resolved, resource_kind
	// carries the real kind; swap the displayed prefix to match, consistent with
	// the label the session detail page shows.
	function sessionDisplayName(cs: SessionListItem): string {
		const base = cs.name || cs.display_label;
		if (cs.resource_kind === 'SelfPacedLab' && base.startsWith(WORKSHOP_SESSION_PREFIX)) {
			return `SelfPacedLab: ${base.slice(WORKSHOP_SESSION_PREFIX.length)}`;
		}
		return base;
	}
</script>

<GroupSection>
	{#snippet header()}
		<h2 class="pf-v6-c-title pf-m-lg">Run History</h2>
	{/snippet}
	{#if runs.length === 0}
		<p class="group-empty">No checks run yet.</p>
	{:else}
		<div class="run-list">
			{#each runs as run (run.run_id)}
				{@const sessions = runSessions[run.run_id] || []}
				<div class="run-list__item" class:run-list__item--expanded={expandedRuns.has(run.run_id)}>
					<button class="run-list__toggle" onclick={() => toggleRun(run.run_id)}>
						<div class="run-list__toggle-left">
							<StatusBadge status={run.status} size="sm" />
							<span>{sessions.length} session{sessions.length !== 1 ? 's' : ''}</span>
							<span class="run-list__date">{new Date(run.created_at).toLocaleString()}</span>
						</div>
						<span class="run-list__chevron">
							{#if expandedRuns.has(run.run_id)}
								<svg viewBox="0 0 16 16" width="12" height="12" fill="currentColor">
									<path d="M3 6l5 5 5-5H3Z" />
								</svg>
							{:else}
								<svg viewBox="0 0 16 16" width="12" height="12" fill="currentColor">
									<path d="M6 3l5 5-5 5V3Z" />
								</svg>
							{/if}
						</span>
					</button>
					{#if expandedRuns.has(run.run_id)}
						<div class="run-list__sessions">
							{#each sessions as cs (cs.session_id)}
								{@const sessionTargets = targetsBySession[cs.session_id] || []}
								{@const healthy = sessionTargets.filter((t) => t.status === 'healthy').length}
								<button class="run-list__session" onclick={() => onPreview(cs.session_id)}>
									<span class="run-list__session-left">
										<StatusBadge status={cs.status} size="sm" />
										<span>{sessionDisplayName(cs)}</span>
									</span>
									<span class="run-list__session-stat">
										{healthy}/{sessionTargets.length} healthy
									</span>
								</button>
							{/each}
						</div>
					{/if}
				</div>
			{/each}
		</div>
	{/if}
</GroupSection>

<style>
	.run-list {
		display: flex;
		flex-direction: column;
		gap: 8px;
	}

	.run-list__item {
		border: 1px solid var(--pf-t--global--border--color--default, #d2d2d2);
		border-radius: var(--pf-t--global--border--radius--small, 3px);
		overflow: hidden;
	}

	.run-list__item--expanded {
		border-color: var(--pf-t--global--color--brand--default, #0066cc);
	}

	.run-list__toggle {
		display: flex;
		align-items: center;
		justify-content: space-between;
		width: 100%;
		padding: 12px 16px;
		background: none;
		border: none;
		cursor: pointer;
		text-align: left;
		font: inherit;
		transition: background-color 0.1s ease;
	}

	.run-list__toggle:hover {
		background: var(--pf-t--global--background--color--secondary--default, #f0f0f0);
	}

	.run-list__toggle-left {
		display: flex;
		align-items: center;
		gap: 8px;
	}

	.run-list__date {
		font-size: var(--pf-t--global--font--size--sm, 0.875rem);
		color: var(--pf-t--global--text--color--subtle, #6a6e73);
	}

	.run-list__chevron {
		color: var(--pf-t--global--text--color--subtle, #6a6e73);
	}

	.run-list__sessions {
		padding: 0 16px 12px;
		display: flex;
		flex-direction: column;
		gap: 4px;
	}

	.run-list__session {
		display: flex;
		align-items: center;
		justify-content: space-between;
		width: 100%;
		padding: 8px 12px;
		border: none;
		background: none;
		font: inherit;
		text-align: left;
		border-radius: var(--pf-t--global--border--radius--small, 3px);
		cursor: pointer;
		transition: background-color 0.1s ease;
	}

	.run-list__session:hover {
		background: var(--pf-t--global--background--color--secondary--default, #f0f0f0);
	}

	.run-list__session:focus-visible {
		outline: 2px solid var(--pf-t--global--color--brand--default, #0066cc);
		outline-offset: -2px;
	}

	.run-list__session-left {
		display: flex;
		align-items: center;
		gap: 8px;
	}

	.run-list__session-stat {
		font-size: var(--pf-t--global--font--size--sm, 0.875rem);
		color: var(--pf-t--global--text--color--subtle, #6a6e73);
	}
</style>
