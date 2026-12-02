import { createReadStream, existsSync, statSync } from 'node:fs';
import { readdir, readFile, writeFile } from 'node:fs/promises';
import { join, normalize, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig } from 'astro/config';
import sitemap from '@astrojs/sitemap';
import tailwindcss from '@tailwindcss/vite';
import { buildListing } from './scripts/build-listing.mjs';

const SITE_URL = 'https://cloudpricefinder.com';
const DATA_DIR = resolve(fileURLToPath(new URL('.', import.meta.url)), 'data');

// Dev only: serve /data/* from the repo's data/ directory (the build copies it
// into dist/ instead) and generate /data/listing.json on demand.
function devDataServer() {
  let listingCache = { mtime: 0, body: '' };
  return {
    name: 'dev-data-server',
    apply: 'serve',
    configureServer(server) {
      server.middlewares.use('/data', (req, res, next) => {
        const urlPath = decodeURIComponent((req.url ?? '/').split('?')[0]);
        if (urlPath === '/listing.json') {
          const mtime = statSync(join(DATA_DIR, 'index.json')).mtimeMs;
          if (mtime !== listingCache.mtime) {
            listingCache = { mtime, body: JSON.stringify(buildListing(DATA_DIR)) };
          }
          res.setHeader('Content-Type', 'application/json');
          res.end(listingCache.body);
          return;
        }
        const file = normalize(join(DATA_DIR, urlPath));
        if (!file.startsWith(DATA_DIR + sep) || !existsSync(file) || !statSync(file).isFile()) return next();
        res.setHeader('Content-Type', 'application/json');
        createReadStream(file).pipe(res);
      });
    },
  };
}

// Cloudflare Rocket Loader rewrites <script type="module"> tags, causing a
// credentials mode mismatch with Astro's <link rel="modulepreload" crossorigin>
// and wasting every preload. data-cfasync="false" opts the script out of
// Rocket Loader processing entirely.
//
// This runs on the built HTML: Astro pages don't go through Vite's
// transformIndexHtml hook, so a Vite plugin never sees them.
function cfRocketLoaderBypass() {
  return {
    name: 'cf-rocket-loader-bypass',
    hooks: {
      'astro:build:done': async ({ dir }) => {
        const root = fileURLToPath(dir);
        const entries = await readdir(root, { recursive: true });
        for (const rel of entries) {
          if (!rel.endsWith('.html')) continue;
          const file = join(root, rel);
          const html = await readFile(file, 'utf-8');
          const out = html.replace(/<script type="module"(?! data-cfasync)/g, '<script type="module" data-cfasync="false"');
          if (out !== html) await writeFile(file, out);
        }
      },
    },
  };
}

export default defineConfig({
  site: SITE_URL,
  integrations: [sitemap(), cfRocketLoaderBypass()],
  output: 'static',
  // Astro 7 changed the default to 'jsx', which strips whitespace between
  // inline elements; keep the v6 behaviour the templates were written for.
  compressHTML: true,
  build: {
    inlineStylesheets: 'auto',
  },
  vite: {
    plugins: [tailwindcss(), devDataServer()],
  },
});
