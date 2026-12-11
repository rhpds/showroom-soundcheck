// Tests for workshopFilters.ts (the /workshops filter <-> URL mapping and its
// localStorage persistence).
//
// Run with `npm run test:unit`. Imports the TypeScript source directly via
// Node's type stripping; see sessionMerge.test.mjs for the constraints that
// puts on the module (no `$app`/`$lib` imports, `.ts` extensions on relative
// imports).

import { afterEach, beforeEach, describe, test } from 'node:test';
import assert from 'node:assert/strict';
import {
	WORKSHOP_FILTERS_STORAGE_KEY,
	buildFilterQuery,
	clearSavedFilterQuery,
	defaultFilters,
	loadSavedFilterQuery,
	parseFilters,
	parseServerFilters,
	pruneUnknownClusters,
	saveFilterQuery
} from './workshopFilters.ts';

const parse = (query, defaults = ['c1']) => parseFilters(new URLSearchParams(query), defaults);

const everything = {
	selectedClusters: ['east', 'west'],
	selectedStatuses: ['failed', 'degraded'],
	whiteGlove: true,
	provisionType: 'demo_team',
	hasFailures: true,
	timeWindow: 'week',
	search: 'a b&c=d',
	multiAssetOnly: true,
	selectedEnvironments: ['dev', 'test'],
	minSize: 10,
	maxSize: 100
};

describe('parseFilters / buildFilterQuery', () => {
	test('round-trips every filter', () => {
		assert.deepEqual(parse(buildFilterQuery(everything)), everything);
	});

	test('round-trips the built-in defaults', () => {
		const defaults = defaultFilters(['c1', 'c2']);
		assert.deepEqual(parse(buildFilterQuery(defaults), ['ignored']), defaults);
	});

	test('round-trips "no filters at all", which is not the defaults', () => {
		const cleared = {
			selectedClusters: [],
			selectedStatuses: [],
			whiteGlove: false,
			provisionType: 'all',
			hasFailures: false,
			timeWindow: 'all',
			search: '',
			multiAssetOnly: false,
			selectedEnvironments: [],
			minSize: defaultFilters([]).minSize,
			maxSize: defaultFilters([]).maxSize
		};
		assert.deepEqual(parse(buildFilterQuery(cleared)), cleared);
	});

	test('a query is never empty, so "cleared" cannot be mistaken for a bare URL', () => {
		const query = buildFilterQuery(parse('time=all'));
		assert.notEqual(query, '');
		assert.equal(new URLSearchParams(query).get('time'), 'all');
	});

	test('a bare URL is the default view, with the server-provided clusters', () => {
		assert.deepEqual(parse('', ['x', 'y']), defaultFilters(['x', 'y']));
		assert.deepEqual(parse('', ['x']).selectedEnvironments, ['prod', 'event']);
		assert.equal(parse('', ['x']).timeWindow, '24h');
	});

	test('once any param is present, missing ones mean "no filter", not the default', () => {
		const f = parse('white_glove=true');
		assert.deepEqual(f.selectedClusters, []);
		assert.deepEqual(f.selectedStatuses, []);
		assert.deepEqual(f.selectedEnvironments, []);
		assert.equal(f.timeWindow, 'all');
	});

	test('invalid values are dropped or fall back', () => {
		const f = parse(
			'status=bogus&status=failed&environment=nope&provision_type=x&time=never&size_min=7&size_max=junk'
		);
		assert.deepEqual(f.selectedStatuses, ['failed']);
		assert.deepEqual(f.selectedEnvironments, []);
		assert.equal(f.provisionType, 'all');
		assert.equal(f.timeWindow, '24h');
		assert.equal(f.minSize, defaultFilters([]).minSize);
		assert.equal(f.maxSize, defaultFilters([]).maxSize);
	});

	test('a reversed size range is swapped', () => {
		const f = parse('size_min=100&size_max=10');
		assert.equal(f.minSize, 10);
		assert.equal(f.maxSize, 100);
	});
});

describe('parseServerFilters', () => {
	test('agrees with parseFilters on every server-applied filter', () => {
		const server = {
			selectedClusters: everything.selectedClusters,
			selectedStatuses: everything.selectedStatuses,
			whiteGlove: everything.whiteGlove,
			provisionType: everything.provisionType,
			hasFailures: everything.hasFailures,
			timeWindow: everything.timeWindow,
			search: everything.search
		};
		assert.deepEqual(parseServerFilters(new URLSearchParams(buildFilterQuery(everything))), server);
	});

	test('ignores the client-only params, so they cannot change a fetch', () => {
		const a = new URLSearchParams('time=24h&status=failed');
		const b = new URLSearchParams(
			'time=24h&status=failed&environment=prod&size_min=10&multi_asset=true'
		);
		assert.deepEqual(parseServerFilters(a), parseServerFilters(b));
	});
});

describe('pruneUnknownClusters', () => {
	test('drops clusters that are no longer configured and keeps everything else', () => {
		const out = pruneUnknownClusters('cluster=a&cluster=gone&status=failed&time=24h', ['a', 'b']);
		assert.deepEqual(new URLSearchParams(out).getAll('cluster'), ['a']);
		assert.equal(new URLSearchParams(out).get('status'), 'failed');
		assert.equal(new URLSearchParams(out).get('time'), '24h');
	});

	test('widens to "all clusters" when every saved cluster is gone', () => {
		const out = pruneUnknownClusters('cluster=gone&time=24h', ['a']);
		assert.deepEqual(new URLSearchParams(out).getAll('cluster'), []);
		assert.equal(new URLSearchParams(out).get('time'), '24h');
	});

	test('an empty known list means the list failed to load: keep every cluster', () => {
		const out = pruneUnknownClusters('cluster=a&time=24h', []);
		assert.deepEqual(new URLSearchParams(out).getAll('cluster'), ['a']);
	});

	test('always returns a normalized query, never the raw input', () => {
		assert.equal(pruneUnknownClusters('time=24h#frag', []), 'time=24h%23frag');
	});
});

describe('saved filter query', () => {
	let store;

	beforeEach(() => {
		store = new Map();
		Object.defineProperty(globalThis, 'localStorage', {
			configurable: true,
			value: {
				getItem: (k) => (store.has(k) ? store.get(k) : null),
				setItem: (k, v) => void store.set(k, v),
				removeItem: (k) => void store.delete(k)
			}
		});
	});

	afterEach(() => {
		delete globalThis.localStorage;
	});

	test('save then load round-trips, clear forgets it', () => {
		saveFilterQuery('status=failed&time=24h');
		assert.equal(loadSavedFilterQuery(), 'status=failed&time=24h');
		clearSavedFilterQuery();
		assert.equal(loadSavedFilterQuery(), null);
	});

	test('nothing saved is null', () => {
		assert.equal(loadSavedFilterQuery(), null);
	});

	test('a value without `time` is corrupt or foreign and ignored', () => {
		store.set(WORKSHOP_FILTERS_STORAGE_KEY, 'status=failed');
		assert.equal(loadSavedFilterQuery(), null);
		store.set(WORKSHOP_FILTERS_STORAGE_KEY, '');
		assert.equal(loadSavedFilterQuery(), null);
	});

	test('unavailable storage never throws', () => {
		const boom = () => {
			throw new Error('SecurityError');
		};
		Object.defineProperty(globalThis, 'localStorage', {
			configurable: true,
			value: { getItem: boom, setItem: boom, removeItem: boom }
		});
		assert.equal(loadSavedFilterQuery(), null);
		assert.doesNotThrow(() => saveFilterQuery('time=24h'));
		assert.doesNotThrow(() => clearSavedFilterQuery());
	});

	test('no localStorage at all (e.g. SSR) never throws', () => {
		delete globalThis.localStorage;
		assert.equal(loadSavedFilterQuery(), null);
		assert.doesNotThrow(() => saveFilterQuery('time=24h'));
	});
});
