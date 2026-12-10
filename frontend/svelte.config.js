import adapter from '@sveltejs/adapter-static';

/** @type {import('@sveltejs/kit').Config} */
const config = {
	kit: {
		adapter: adapter({
			fallback: 'index.html',
			// Writes .br/.gz next to each text asset; .docker/server.js serves them
			// by Accept-Encoding.
			precompress: true
		})
	}
};

export default config;
