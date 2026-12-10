// Tests for sessionMerge.ts (how live session stream events are applied).
//
// Run with `npm run test:unit`. Imports the TypeScript source directly, which
// Node can do by stripping types (the module only has erased `import type`s,
// so nothing needs resolving). Kept to pure functions: there is no component
// test setup in this repo.

import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { applySessionUpdate, mergeById } from './sessionMerge.ts';

const t = (id, status = 'running') => ({ id, status });
const r = (id, target_id) => ({ id, target_id, detail: null });
const session = (status = 'running') => ({ session_id: 's1', status, name: 'n' });

describe('mergeById', () => {
	test('replaces matching ids in place, keeps the rest and their order', () => {
		const merged = mergeById([t(1), t(2), t(3)], [t(2, 'healthy')]);
		assert.deepEqual(merged, [t(1), t(2, 'healthy'), t(3)]);
	});

	test('appends ids it has not seen', () => {
		assert.deepEqual(mergeById([t(1)], [t(5), t(4)]), [t(1), t(5), t(4)]);
	});

	test('never removes anything', () => {
		const existing = [t(1), t(2)];
		assert.equal(mergeById(existing, [t(2, 'x')]).length, 2);
	});

	test('returns the same array when there is nothing to merge', () => {
		const existing = [t(1)];
		assert.equal(mergeById(existing, []), existing);
	});

	test('does not mutate its inputs', () => {
		const existing = [t(1), t(2)];
		const incoming = [t(2, 'healthy'), t(3)];
		mergeById(existing, incoming);
		assert.deepEqual(existing, [t(1), t(2)]);
		assert.deepEqual(incoming, [t(2, 'healthy'), t(3)]);
	});

	test('a later duplicate in the same batch wins', () => {
		assert.deepEqual(mergeById([t(1)], [t(1, 'a'), t(1, 'b')]), [t(1, 'b')]);
	});
});

describe('applySessionUpdate', () => {
	const current = {
		session: session(),
		targets: [t(1), t(2), t(3)],
		results: [r(100, 1)]
	};

	test('a snapshot (partial false or absent) replaces everything', () => {
		for (const partial of [false, undefined]) {
			const next = applySessionUpdate(current, {
				status: 'running',
				partial,
				session: session('running'),
				targets: [t(9)],
				results: []
			});
			assert.deepEqual(next.targets, [t(9)]);
			assert.deepEqual(next.results, []);
		}
	});

	test('a partial update upserts targets and results and keeps the others', () => {
		const next = applySessionUpdate(current, {
			status: 'running',
			partial: true,
			targets: [t(2, 'healthy')],
			results: [r(200, 2)]
		});
		assert.deepEqual(next.targets, [t(1), t(2, 'healthy'), t(3)]);
		assert.deepEqual(next.results, [r(100, 1), r(200, 2)]);
	});

	test('a partial update with no session keeps the session and adopts the status', () => {
		const next = applySessionUpdate(current, {
			status: 'running',
			partial: true,
			targets: [],
			results: []
		});
		assert.equal(next.session.session_id, 's1');
		assert.equal(next.session.status, 'running');
	});

	test('a snapshot that carries the session replaces it', () => {
		const next = applySessionUpdate(current, {
			status: 'completed',
			partial: false,
			session: session('completed'),
			targets: [t(1, 'healthy')],
			results: []
		});
		assert.equal(next.session.status, 'completed');
	});

	test('a newer result for a target is added next to the old one (matched by result id)', () => {
		const next = applySessionUpdate(current, {
			status: 'running',
			partial: true,
			targets: [t(1)],
			results: [r(100, 1), r(101, 1)]
		});
		assert.deepEqual(next.results, [r(100, 1), r(101, 1)]);
	});

	test('does not mutate the current session', () => {
		const before = JSON.stringify(current);
		applySessionUpdate(current, { status: 'x', partial: true, targets: [t(2, 'y')], results: [] });
		assert.equal(JSON.stringify(current), before);
	});
});
