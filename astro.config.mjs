import { readdir, readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig } from 'astro/config';
import sitemap from '@astrojs/sitemap';
import tailwindcss from '@tailwindcss/vite';

const SITE_URL = 'https://cloudpricefinder.com';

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
    plugins: [tailwindcss()],
  },
});
