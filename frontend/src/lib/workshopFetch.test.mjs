// Tests for workshopFetch.ts (when the /workshops list is refetched and when a
// previous result is reused).
//
// Run with `npm run test:unit`.

import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { createWorkshopFetcher } from './workshopFetch.ts';
import { defaultFilters } from './workshopFilters.ts';

const filters = (over = {}) => ({ ...defaultFilters(['c1']), ...over });

function setup(reuseMs = 1000) {
	let t = 0;
	const calls = [];
	let fail = false;
	const list = (params) => {
		calls.push(params);
		return fail ? Promise.reject(new Error('boom')) : Promise.resolve({ n: calls.length });
	};
	const fetcher = createWorkshopFetcher(list, () => t, reuseMs);
	return {
		fetcher,
		calls,
		advance: (ms) => (t += ms),
		failNext: (v = true) => (fail = v)
	};
}

describe('request', () => {
	test('maps the server filters to the API params', () => {
		const { fetcher, calls } = setup();
		fetcher.fetch(
			filters({
				selectedClusters: ['a'],
				selectedStatuses: ['failed'],
				whiteGlove: true,
				provisionType: 'demo_team',
				hasFailures: true,
				search: 'x',
				timeWindow: 'all'
			})
		);
		const { from_time, to_time, ...rest } = calls[0];
		assert.deepEqual(rest, {
			cluster: ['a'],
			status: ['failed'],
			white_glove: 'true',
			provision_type: 'demo_team',
			has_failures: true,
			search: 'x',
			limit: 500
		});
		assert.equal(from_time, undefined);
		assert.equal(to_time, undefined);
	});

	test('omits empty filters', () => {
		const { fetcher, calls } = setup();
		fetcher.fetch(filters({ selectedClusters: [], selectedStatuses: [], timeWindow: 'all' }));
		assert.deepEqual(calls[0], {
			cluster: undefined,
			status: undefined,
			white_glove: undefined,
			provision_type: undefined,
			has_failures: undefined,
			search: undefined,
			limit: 500
		});
	});

	test('a relative time window becomes an absolute range', () => {
		const { fetcher, calls } = setup();
		fetcher.fetch(filters({ timeWindow: '24h' }));
		assert.ok(calls[0].from_time);
		assert.ok(calls[0].to_time);
	});
});

describe('reuse', () => {
	test('the same filters within the window reuse the result, even with a moving time range', async () => {
		const { fetcher, calls, advance } = setup();
		const a = await fetcher.fetch(filters({ timeWindow: '24h' }));
		advance(500);
		const b = await fetcher.fetch(filters({ timeWindow: '24h' }));
		assert.equal(calls.length, 1);
		assert.equal(a, b);
	});

	test('concurrent calls share one in-flight request', async () => {
		const { fetcher, calls } = setup();
		const [a, b] = await Promise.all([fetcher.fetch(filters()), fetcher.fetch(filters())]);
		assert.equal(calls.length, 1);
		assert.equal(a, b);
	});

	test('refetches once the window has passed', async () => {
		const { fetcher, calls, advance } = setup(1000);
		await fetcher.fetch(filters());
		advance(1000);
		await fetcher.fetch(filters());
		assert.equal(calls.length, 2);
	});

	test('a changed server filter refetches', async () => {
		const { fetcher, calls } = setup();
		await fetcher.fetch(filters());
		await fetcher.fetch(filters({ hasFailures: true }));
		await fetcher.fetch(filters({ selectedClusters: ['other'] }));
		await fetcher.fetch(filters({ timeWindow: 'week' }));
		assert.equal(calls.length, 4);
	});

	test('invalidate forces a refetch', async () => {
		const { fetcher, calls } = setup();
		await fetcher.fetch(filters());
		fetcher.invalidate();
		await fetcher.fetch(filters());
		assert.equal(calls.length, 2);
	});

	test('a failed request is not reused', async () => {
		const { fetcher, calls, failNext } = setup();
		failNext();
		await assert.rejects(fetcher.fetch(filters()), /boom/);
		failNext(false);
		await fetcher.fetch(filters());
		assert.equal(calls.length, 2);
	});
});
