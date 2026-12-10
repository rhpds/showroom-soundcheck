import { createServer, request as httpRequest } from 'node:http';
import { readFile, stat } from 'node:fs/promises';
import { join, extname } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = fileURLToPath(new URL('.', import.meta.url));
// STATIC_DIR is only overridden by the tests (server.test.mjs); in the image
// the build output sits next to this file.
const STATIC_DIR = process.env.STATIC_DIR || join(__dirname, 'build');
const PORT = parseInt(process.env.PORT || '5173', 10);
const BACKEND_URL = new URL(process.env.BACKEND_URL || 'http://localhost:8000');

const MIME_TYPES = {
	'.html': 'text/html; charset=utf-8',
	'.js': 'application/javascript',
	'.css': 'text/css',
	'.json': 'application/json',
	'.png': 'image/png',
	'.jpg': 'image/jpeg',
	'.svg': 'image/svg+xml',
	'.ico': 'image/x-icon',
	'.woff': 'font/woff',
	'.woff2': 'font/woff2',
	'.ttf': 'font/ttf',
	'.webp': 'image/webp',
	'.webmanifest': 'application/manifest+json'
};

// Extensions adapter-static's `precompress: true` writes `.br` / `.gz`
// siblings for (see SvelteKit's builder.compress). Anything else, notably
// woff2 and images, is already compressed and is served as-is.
const PRECOMPRESSED_EXTENSIONS = new Set([
	'.html',
	'.js',
	'.mjs',
	'.json',
	'.css',
	'.svg',
	'.xml',
	'.wasm',
	'.txt',
	'.md',
	'.mdx'
]);

// In preference order. Brotli is smaller; gzip is the fallback.
const ENCODINGS = [
	{ token: 'br', suffix: '.br' },
	{ token: 'gzip', suffix: '.gz' }
];

const CACHE_IMMUTABLE = 'public, max-age=31536000, immutable';
const CACHE_REVALIDATE = 'no-cache';
// Files that are not fingerprinted but change rarely. A day keeps the
// render-blocking stylesheet off the critical path on repeat visits, and
// stale-while-revalidate picks up a new version in the background.
const CACHE_SEMI_STATIC = 'public, max-age=86400, stale-while-revalidate=604800';

/**
 * Cache policy for a request path.
 *
 * Only an allowlist gets a long lifetime. Everything else, including
 * index.html, the SPA fallback and `/_app/version.json` (which SvelteKit
 * polls to detect a new deploy), is revalidated via ETag on each use.
 */
function cacheControlFor(pathname) {
	if (pathname.startsWith('/_app/immutable/')) return CACHE_IMMUTABLE;
	if (
		pathname === '/patternfly.min.css' ||
		pathname === '/favicon.svg' ||
		pathname.startsWith('/assets/')
	) {
		return CACHE_SEMI_STATIC;
	}
	return CACHE_REVALIDATE;
}

/** Encodings the client accepts, honouring `;q=0`. `*` is not expanded. */
function acceptedEncodings(header) {
	const accepted = new Set();
	for (const part of String(header || '').split(',')) {
		const [token, ...params] = part.trim().split(';');
		const q = params.map((p) => p.trim()).find((p) => p.startsWith('q='));
		if (q && !(parseFloat(q.slice(2)) > 0)) continue;
		if (token) accepted.add(token.trim().toLowerCase());
	}
	return accepted;
}

/** Weak ETag from size and mtime of the file actually being served. */
function etagFor(fileStat) {
	return `W/"${fileStat.size.toString(16)}-${Math.floor(fileStat.mtimeMs).toString(16)}"`;
}

function etagMatches(ifNoneMatch, etag) {
	if (!ifNoneMatch) return false;
	if (ifNoneMatch.trim() === '*') return true;
	const strip = (v) => v.trim().replace(/^W\//, '');
	return ifNoneMatch.split(',').some((candidate) => strip(candidate) === strip(etag));
}

async function statFile(filePath) {
	try {
		const s = await stat(filePath);
		return s.isFile() ? s : null;
	} catch {
		return null;
	}
}

/**
 * Serve a static file with cache headers, ETag/304 and, where a precompressed
 * sibling exists and the client accepts it, `Content-Encoding`.
 * Returns false if the file does not exist.
 */
async function serveFile(req, res, filePath, pathname) {
	const fileStat = await statFile(filePath);
	if (!fileStat) return false;

	const ext = extname(filePath);
	const headers = {
		'Content-Type': MIME_TYPES[ext] || 'application/octet-stream',
		'Cache-Control': cacheControlFor(pathname)
	};

	let servedPath = filePath;
	let servedStat = fileStat;
	if (PRECOMPRESSED_EXTENSIONS.has(ext)) {
		// Always set, even for an identity response, so a shared cache doesn't
		// hand a compressed body to a client that didn't ask for one.
		headers.Vary = 'Accept-Encoding';
		const accepted = acceptedEncodings(req.headers['accept-encoding']);
		for (const { token, suffix } of ENCODINGS) {
			if (!accepted.has(token)) continue;
			const siblingStat = await statFile(filePath + suffix);
			if (!siblingStat) continue;
			servedPath = filePath + suffix;
			servedStat = siblingStat;
			headers['Content-Encoding'] = token;
			break;
		}
	}

	const etag = etagFor(servedStat);
	headers.ETag = etag;

	if (etagMatches(req.headers['if-none-match'], etag)) {
		res.writeHead(304, headers);
		res.end();
		return true;
	}

	try {
		const data = await readFile(servedPath);
		headers['Content-Length'] = data.length;
		res.writeHead(200, headers);
		res.end(data);
		return true;
	} catch {
		return false;
	}
}

function proxyToBackend(req, res) {
	const opts = {
		hostname: BACKEND_URL.hostname,
		port: BACKEND_URL.port || 80,
		path: req.url,
		method: req.method,
		headers: { ...req.headers, host: BACKEND_URL.host }
	};

	const proxy = httpRequest(opts, (upstream) => {
		res.writeHead(upstream.statusCode, upstream.headers);
		// Send the headers now rather than with the first body chunk, so an
		// EventSource sees the stream open even if the first event is delayed.
		res.flushHeaders();
		upstream.pipe(res);

		// An upstream that dies mid-response would otherwise leave the browser
		// connection open forever (pipe() only ends on a clean 'end').
		upstream.on('error', () => res.destroy());
		upstream.on('close', () => {
			if (!upstream.complete) res.destroy();
		});
	});

	proxy.on('error', () => {
		if (!res.headersSent) {
			res.writeHead(502, { 'Content-Type': 'text/plain' });
			res.end('Bad Gateway');
		} else {
			res.destroy();
		}
	});

	// The browser went away (EventSource.close(), navigation, tab closed) before
	// the response finished: tear down the upstream request too. Without this the
	// backend never learns the client is gone, and a /stream endpoint keeps its
	// SSE slot, Redis subscription and loop alive until its own timeout.
	res.on('close', () => {
		if (!res.writableFinished) proxy.destroy();
	});

	req.pipe(proxy);
}

const server = createServer(async (req, res) => {
	const pathname = new URL(req.url, `http://localhost:${PORT}`).pathname;

	if (
		pathname.startsWith('/api/') ||
		pathname === '/docs' ||
		pathname === '/redoc' ||
		pathname === '/openapi.json'
	) {
		return proxyToBackend(req, res);
	}

	const filePath = join(STATIC_DIR, pathname === '/' ? 'index.html' : pathname);
	if (await serveFile(req, res, filePath, pathname)) return;

	// A missing build asset must be a 404, not the SPA shell: after a deploy a
	// stale tab asks for a chunk that no longer exists, and index.html served as
	// JavaScript fails with a misleading syntax error.
	if (pathname.startsWith('/_app/')) {
		res.writeHead(404, { 'Content-Type': 'text/plain', 'Cache-Control': 'no-store' });
		res.end('Not Found');
		return;
	}

	// SPA fallback
	if (!(await serveFile(req, res, join(STATIC_DIR, 'index.html'), '/index.html'))) {
		res.writeHead(404, { 'Content-Type': 'text/plain' });
		res.end('Not Found');
	}
});

server.listen(PORT, '0.0.0.0', () => {
	console.log(`Frontend listening on :${PORT}`);
});
