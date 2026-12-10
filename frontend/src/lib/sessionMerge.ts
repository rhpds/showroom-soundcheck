import type { CheckResultPublic, SessionDetail, TargetPublic } from './types';

/**
 * Upsert `incoming` into `existing` by `id`, keeping the order of `existing`
 * (new items are appended). Items not mentioned in `incoming` are kept as-is.
 * Returns `existing` itself when there is nothing to merge.
 */
export function mergeById<T extends { id: number }>(existing: T[], incoming: T[]): T[] {
	if (incoming.length === 0) return existing;
	const byId = new Map<number, T>();
	for (const item of incoming) byId.set(item.id, item);
	const merged = existing.map((item) => {
		const replacement = byId.get(item.id);
		if (replacement) byId.delete(item.id);
		return replacement ?? item;
	});
	for (const item of byId.values()) merged.push(item);
	return merged;
}

/** Shape of an SSE `session_update` / `session_complete` payload. */
export interface SessionUpdatePayload {
	status: string;
	partial?: boolean;
	session?: SessionDetail['session'] | null;
	targets: TargetPublic[];
	results: CheckResultPublic[];
}

/**
 * Apply a stream event to the loaded session.
 *
 * A `partial` event (delta mode) carries only the targets that changed and all
 * of those targets' results, so they are upserted and nothing is removed. Any
 * other event carries the complete set and replaces it, which is also what a
 * backend that doesn't know about delta mode always sends.
 */
export function applySessionUpdate(
	current: SessionDetail,
	update: SessionUpdatePayload
): SessionDetail {
	const session = update.session ?? {
		...current.session,
		status: update.status as SessionDetail['session']['status']
	};
	if (!update.partial) {
		return { session, targets: update.targets, results: update.results };
	}
	return {
		session,
		targets: mergeById(current.targets, update.targets),
		results: mergeById(current.results, update.results)
	};
}
