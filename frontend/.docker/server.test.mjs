// Tests for server.js (the static server and /api reverse proxy).
//
// Run with: `npm run test:server` (from frontend/). Uses only node:test, so it
// needs no install step. server.js starts listening on import, so it is run as
// a child process, pointed at a fixture build directory and a fake backend.

import { after, before, describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createServer, request as httpRequest } from 'node:http';
import { mkdtemp, mkdir, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { brotliCompressSync, brotliDecompressSync, gunzipSync, gzipSync } from 'node:zlib';

const SERVER_JS = fileURLToPath(new URL('./server.js', import.meta.url));

const INDEX_HTML = '<!doctype html><title>shell</title>';
const CHUNK_JS = 'export const chunk = "x".repeat(2000);';
const CSS = '.pf{color:red}'.repeat(500);
const FONT = Buffer.from('not really a woff2');

function sleep(ms) {
	return new Promise((resolve) => setTimeout(resolve, ms));
}

async function until(predicate, timeoutMs = 3000) {
	const deadline = Date.now() + timeoutMs;
	while (Date.now() < deadline) {
		if (predicate()) return true;
		await sleep(25);
	}
	return predicate();
}

function listenOnFreePort(server) {
	return new Promise((resolve) => {
		server.listen(0, '127.0.0.1', () => resolve(server.address().port));
	});
}

/** Minimal client that returns status, headers and the raw (undecoded) body. */
function get(port, path, headers = {}, method = 'GET') {
	return new Promise((resolve, reject) => {
		const req = httpRequest({ host: '127.0.0.1', port, path, method, headers }, (res) => {
			const chunks = [];
			res.on('data', (c) => chunks.push(c));
			res.on('end', () =>
				resolve({ status: res.statusCode, headers: res.headers, body: Buffer.concat(chunks) })
			);
			res.on('error', reject);
		});
		req.on('error', reject);
		req.end();
	});
}

// ---------------------------------------------------------------------------
// Fake backend: SSE endpoints that count how many connections are still open.
// ---------------------------------------------------------------------------

let backend;
let backendPort;
let backendOpen = 0;
const backendSockets = new Set();
let lastBackendHeaders = {};

function startBackend() {
	backend = createServer((req, res) => {
		lastBackendHeaders = req.headers;

		if (req.url === '/api/sse') {
			backendOpen++;
			res.on('close', () => backendOpen--);
			res.writeHead(200, { 'Content-Type': 'text/event-stream' });
			res.write('data: first\n\n');
			const iv = setInterval(() => res.write(': ping\n\n'), 50);
			res.on('close', () => clearInterval(iv));
			return;
		}

		if (req.url === '/api/sse-slow') {
			// One event now, the next one only after a long gap.
			res.writeHead(200, { 'Content-Type': 'text/event-stream' });
			res.write('data: early\n\n');
			const t = setTimeout(() => res.end('data: late\n\n'), 1500);
			res.on('close', () => clearTimeout(t));
			return;
		}

		if (req.url === '/api/die-midstream') {
			res.writeHead(200, { 'Content-Type': 'text/event-stream' });
			res.write('data: hello\n\n');
			setTimeout(() => req.socket.destroy(), 100);
			return;
		}

		if (req.url === '/api/gzipped') {
			const body = gzipSync('{"ok":true}');
			res.writeHead(200, {
				'Content-Type': 'application/json',
				'Content-Encoding': 'gzip',
				'Content-Length': body.length
			});
			res.end(body);
			return;
		}

		res.writeHead(200, { 'Content-Type': 'application/json' });
		res.end('{"ok":true}');
	});
	backend.on('connection', (s) => {
		backendSockets.add(s);
		s.on('close', () => backendSockets.delete(s));
	});
	return listenOnFreePort(backend).then((p) => (backendPort = p));
}

// ---------------------------------------------------------------------------
// The server under test
// ---------------------------------------------------------------------------

let proc;
let port;
let staticDir;

async function writeFixture(dir) {
	await mkdir(join(dir, '_app', 'immutable', 'chunks'), { recursive: true });
	await mkdir(join(dir, 'assets'), { recursive: true });

	await writeFile(join(dir, 'index.html'), INDEX_HTML);
	await writeFile(join(dir, 'index.html.br'), brotliCompressSync(INDEX_HTML));
	await writeFile(join(dir, 'index.html.gz'), gzipSync(INDEX_HTML));

	await writeFile(join(dir, '_app', 'version.json'), '{"version":"1"}');

	const chunk = join(dir, '_app', 'immutable', 'chunks', 'abc123.js');
	await writeFile(chunk, CHUNK_JS);
	await writeFile(chunk + '.br', brotliCompressSync(CHUNK_JS));
	await writeFile(chunk + '.gz', gzipSync(CHUNK_JS));

	// gzip sibling only: exercises the fallback when there is no .br.
	await writeFile(join(dir, 'patternfly.min.css'), CSS);
	await writeFile(join(dir, 'patternfly.min.css.gz'), gzipSync(CSS));

	await writeFile(join(dir, 'favicon.svg'), '<svg/>');
	await writeFile(join(dir, 'assets', 'font.woff2'), FONT);
}

async function startServer() {
	staticDir = await mkdtemp(join(tmpdir(), 'soundcheck-static-'));
	await writeFixture(staticDir);

	// Reserve a free port, release it, and hand it to the child.
	const probe = createServer();
	port = await listenOnFreePort(probe);
	await new Promise((resolve) => probe.close(resolve));

	proc = spawn(process.execPath, [SERVER_JS], {
		env: {
			...process.env,
			PORT: String(port),
			STATIC_DIR: staticDir,
			BACKEND_URL: `http://127.0.0.1:${backendPort}`
		},
		stdio: ['ignore', 'pipe', 'inherit']
	});

	await new Promise((resolve, reject) => {
		proc.once('error', reject);
		proc.once('exit', (code) => reject(new Error(`server.js exited early with ${code}`)));
		proc.stdout.on('data', (d) => {
			if (String(d).includes('listening')) resolve();
		});
	});
	proc.removeAllListeners('exit');
}

before(async () => {
	await startBackend();
	await startServer();
});

after(async () => {
	proc?.kill();
	for (const s of backendSockets) s.destroy();
	await new Promise((resolve) => backend.close(resolve));
	if (staticDir) await rm(staticDir, { recursive: true, force: true });
});

// ---------------------------------------------------------------------------
// Proxy
// ---------------------------------------------------------------------------

describe('proxy: SSE connection leak', () => {
	test('closing the browser connection closes the upstream stream', async () => {
		const clients = [];
		for (let i = 0; i < 5; i++) {
			await new Promise((resolve, reject) => {
				const req = httpRequest({ host: '127.0.0.1', port, path: '/api/sse' }, (res) => {
					res.resume();
					resolve();
				});
				req.on('error', (e) => {
					// Destroying our own request below surfaces as ECONNRESET.
					if (e.code !== 'ECONNRESET') reject(e);
				});
				req.end();
				clients.push(req);
			});
		}
		assert.equal(await until(() => backendOpen === 5), true, `expected 5 open, got ${backendOpen}`);

		for (const c of clients) c.destroy();

		// Before the fix this stayed at 5 until the backend's own timeout.
		assert.equal(
			await until(() => backendOpen === 0),
			true,
			`backend still has ${backendOpen} open stream(s) after the clients disconnected`
		);
	});

	test('an upstream that dies mid-stream closes the browser connection', async () => {
		const outcome = await new Promise((resolve) => {
			const req = httpRequest({ host: '127.0.0.1', port, path: '/api/die-midstream' }, (res) => {
				res.resume();
				res.on('end', () => resolve('end'));
				res.on('close', () => resolve('close'));
				res.on('error', () => resolve('error'));
			});
			req.on('error', () => resolve('error'));
			req.end();
			setTimeout(() => resolve('hung'), 3000);
		});
		assert.notEqual(outcome, 'hung', 'browser connection was left open');
	});
});

describe('proxy: pass-through', () => {
	test('delivers the first SSE event without waiting for the stream to finish', async () => {
		const started = Date.now();
		const { res, firstChunkAt } = await new Promise((resolve, reject) => {
			const req = httpRequest({ host: '127.0.0.1', port, path: '/api/sse-slow' }, (res) => {
				res.once('data', () => {
					resolve({ res, firstChunkAt: Date.now() - started });
					res.destroy();
				});
			});
			req.on('error', reject);
			req.end();
		});
		assert.equal(res.headers['content-type'], 'text/event-stream');
		assert.equal(res.headers['content-encoding'], undefined);
		assert.ok(firstChunkAt < 1000, `first chunk took ${firstChunkAt} ms (buffered?)`);
	});

	test('forwards Accept-Encoding and does not alter the backend Content-Encoding', async () => {
		const r = await get(port, '/api/gzipped', { 'Accept-Encoding': 'gzip' });
		assert.equal(lastBackendHeaders['accept-encoding'], 'gzip');
		assert.equal(r.headers['content-encoding'], 'gzip');
		assert.equal(gunzipSync(r.body).toString(), '{"ok":true}');
	});

	test('does not apply cache headers to API responses', async () => {
		const r = await get(port, '/api/ping');
		assert.equal(r.status, 200);
		assert.equal(r.headers['cache-control'], undefined);
	});

	test('returns 502 when the backend is unreachable', async () => {
		// A second instance pointed at a closed port.
		const probe = createServer();
		const deadPort = await listenOnFreePort(probe);
		await new Promise((resolve) => probe.close(resolve));
		const p2 = createServer();
		const port2 = await listenOnFreePort(p2);
		await new Promise((resolve) => p2.close(resolve));

		const child = spawn(process.execPath, [SERVER_JS], {
			env: {
				...process.env,
				PORT: String(port2),
				STATIC_DIR: staticDir,
				BACKEND_URL: `http://127.0.0.1:${deadPort}`
			},
			stdio: ['ignore', 'pipe', 'inherit']
		});
		try {
			await new Promise((resolve) =>
				child.stdout.on('data', (d) => String(d).includes('listening') && resolve())
			);
			const r = await get(port2, '/api/ping');
			assert.equal(r.status, 502);
		} finally {
			child.kill();
		}
	});
});

// ---------------------------------------------------------------------------
// Static files
// ---------------------------------------------------------------------------

describe('static: Cache-Control', () => {
	test('fingerprinted build assets are immutable for a year', async () => {
		const r = await get(port, '/_app/immutable/chunks/abc123.js');
		assert.equal(r.status, 200);
		assert.equal(r.headers['cache-control'], 'public, max-age=31536000, immutable');
	});

	test('index.html, the root and the SPA fallback are revalidated', async () => {
		for (const path of ['/', '/index.html', '/sessions', '/session/some-id']) {
			const r = await get(port, path);
			assert.equal(r.status, 200, path);
			assert.equal(r.headers['cache-control'], 'no-cache', path);
			assert.equal(r.body.toString(), INDEX_HTML, path);
		}
	});

	test('/_app/version.json is never cached long (SvelteKit polls it for new deploys)', async () => {
		const r = await get(port, '/_app/version.json');
		assert.equal(r.headers['cache-control'], 'no-cache');
	});

	test('unfingerprinted stylesheet, favicon and fonts get a bounded lifetime', async () => {
		for (const path of ['/patternfly.min.css', '/favicon.svg', '/assets/font.woff2']) {
			const r = await get(port, path);
			assert.equal(r.status, 200, path);
			assert.equal(
				r.headers['cache-control'],
				'public, max-age=86400, stale-while-revalidate=604800',
				path
			);
		}
	});
});

describe('static: ETag and 304', () => {
	test('a matching If-None-Match gets an empty 304 that repeats the caching headers', async () => {
		const first = await get(port, '/patternfly.min.css');
		const etag = first.headers.etag;
		assert.match(etag, /^W\/"/);

		const second = await get(port, '/patternfly.min.css', { 'If-None-Match': etag });
		assert.equal(second.status, 304);
		assert.equal(second.body.length, 0);
		assert.equal(second.headers.etag, etag);
		assert.equal(second.headers['cache-control'], first.headers['cache-control']);
	});

	test('a stale validator gets the full body', async () => {
		const r = await get(port, '/patternfly.min.css', { 'If-None-Match': 'W/"nope"' });
		assert.equal(r.status, 200);
		assert.ok(r.body.length > 0);
	});

	test('the SPA shell can be revalidated too', async () => {
		const first = await get(port, '/sessions');
		const second = await get(port, '/sessions', { 'If-None-Match': first.headers.etag });
		assert.equal(second.status, 304);
	});
});

describe('static: compression', () => {
	test('serves brotli when the client accepts it and a .br sibling exists', async () => {
		const r = await get(port, '/_app/immutable/chunks/abc123.js', {
			'Accept-Encoding': 'gzip, deflate, br'
		});
		assert.equal(r.headers['content-encoding'], 'br');
		assert.equal(r.headers.vary, 'Accept-Encoding');
		assert.equal(Number(r.headers['content-length']), r.body.length);
		assert.equal(brotliDecompressSync(r.body).toString(), CHUNK_JS);
		assert.equal(r.headers['content-type'], 'application/javascript');
	});

	test('falls back to gzip when only a .gz sibling exists', async () => {
		const r = await get(port, '/patternfly.min.css', { 'Accept-Encoding': 'gzip, br' });
		assert.equal(r.headers['content-encoding'], 'gzip');
		assert.equal(gunzipSync(r.body).toString(), CSS);
	});

	test('serves gzip to a client that does not accept brotli', async () => {
		const r = await get(port, '/_app/immutable/chunks/abc123.js', { 'Accept-Encoding': 'gzip' });
		assert.equal(r.headers['content-encoding'], 'gzip');
		assert.equal(gunzipSync(r.body).toString(), CHUNK_JS);
	});

	test('serves the plain file without Accept-Encoding, but still sets Vary', async () => {
		const r = await get(port, '/_app/immutable/chunks/abc123.js');
		assert.equal(r.headers['content-encoding'], undefined);
		assert.equal(r.headers.vary, 'Accept-Encoding');
		assert.equal(r.body.toString(), CHUNK_JS);
	});

	test('honours q=0 as a refusal', async () => {
		const r = await get(port, '/_app/immutable/chunks/abc123.js', {
			'Accept-Encoding': 'br;q=0, gzip'
		});
		assert.equal(r.headers['content-encoding'], 'gzip');
	});

	test('compressed and plain variants have different ETags', async () => {
		const plain = await get(port, '/_app/immutable/chunks/abc123.js');
		const br = await get(port, '/_app/immutable/chunks/abc123.js', { 'Accept-Encoding': 'br' });
		assert.notEqual(plain.headers.etag, br.headers.etag);
		// ... so a validator from one never produces a 304 for the other.
		const cross = await get(port, '/_app/immutable/chunks/abc123.js', {
			'Accept-Encoding': 'br',
			'If-None-Match': plain.headers.etag
		});
		assert.equal(cross.status, 200);
	});

	test('does not look for compressed siblings of already-compressed files', async () => {
		const r = await get(port, '/assets/font.woff2', { 'Accept-Encoding': 'gzip, br' });
		assert.equal(r.headers['content-encoding'], undefined);
		assert.equal(r.headers.vary, undefined);
		assert.deepEqual(r.body, FONT);
	});
});

describe('static: missing files', () => {
	test('a missing build asset is a 404, not the SPA shell', async () => {
		for (const path of ['/_app/immutable/chunks/gone.js', '/_app/immutable/entry/start.js']) {
			const r = await get(port, path);
			assert.equal(r.status, 404, path);
			assert.equal(r.headers['cache-control'], 'no-store', path);
			assert.notEqual(r.body.toString(), INDEX_HTML, path);
		}
	});

	test('an unknown route still falls back to the SPA shell', async () => {
		const r = await get(port, '/definitely/not/a/file');
		assert.equal(r.status, 200);
		assert.equal(r.body.toString(), INDEX_HTML);
	});
});
