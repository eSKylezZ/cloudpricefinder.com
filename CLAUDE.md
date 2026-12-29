# CLAUDE.md

Development guidance for Claude Code when working in this repository.

## Project Overview

CloudPriceFinder is a static cloud price comparison site for AWS, Azure, GCP, OCI, OVH, Scaleway, Vast.ai, and Vultr.
Architecture: Python data collection + Astro frontend + Cloudflare Pages hosting.

**Live site:** https://cloudpricefinder.com

## Architecture

### Data Collection (Python)

- `scripts/fetch_{provider}.py` — provider-specific fetchers
  - `fetch_aws.py` — AWS Pricing API (streaming `ijson`); on-demand + RI + Savings Plans; regions auto-discovered from EC2 region index; includes GovCloud plus the European Sovereign Cloud (EUR) and China (CNY) partitions from their own price-list hosts; regions processed in parallel (`AWS_FETCH_WORKERS`); Savings Plans downloaded only for `PRIMARY_PRICE_REGIONS`; skips all downloads when the published `sourceVersion` matches AWS's current (~monthly) publication (`AWS_FORCE_FETCH=1` overrides)
  - `fetch_azure.py` — Azure Retail Prices API; Consumption + Reservation rows; global API, no region filter needed
  - `fetch_gcp.py` — GCP Cloud Billing Catalog API; on-demand + CUD commitments; regions derived from SKU serviceRegions data
  - `fetch_oci.py` — Oracle cetools API; on-demand only (commitment pricing is account-level); 33 regions
  - `fetch_ovh.py` — OVH Public Cloud API; on-demand; includes bare-metal GPU instances
  - `fetch_scaleway.py` — Scaleway Instance API; on-demand; includes ARM (Ampere) instances
  - `fetch_vast.py` — Vast.ai marketplace API; GPU-only; consumer and professional GPU cards
  - `fetch_vultr.py` — Vultr Plans API; on-demand; cloud compute, high-frequency, optimized, GPU tiers
- `scripts/extras/` — product fetchers (storage, object storage, databases, AI) run by `scripts/extras/orchestrator.py` (`npm run fetch-extras`, and nightly in CI); `fetch_ai_vendors.py` parses the official Markdown pricing pages of Anthropic, OpenAI, Google Gemini API, xAI and DeepSeek (no vendor has a pricing API); AI vendors live in `AI_VENDORS` in `src/lib/providers.ts` (no compute landing pages)
- More providers are standalone `scripts/fetch_<id>.py` modules registered in `MODULE_FETCHERS` (orchestrator): keyless APIs — `fetch_linode.py`, `fetch_cherry.py` (EUR), `fetch_verda.py`, `fetch_ibm.py` (IBM Global Catalog), `fetch_hetzner_cloud.py` (Hetzner public Price API + page specs: cloud, dedicated AX/EX/SX/Dell/GEX GPU, Server Auction; native USD, prices exclude the optional primary IPv4), `fetch_noderings.py` (NodeRings marketplace plans from its public VPS price index CSV); public pricing pages (robots.txt/terms checked, strict validation) — `fetch_kamatera.py`, `fetch_contabo.py` (24-month rate as a commitment). Policy: no API keys or secrets in CI apart from the restricted `GCP_API_KEY` — don't add providers that need one (DigitalOcean/UpCloud were dropped for that; their terms forbid scraping). Registry providers without data get no pages/links (`ACTIVE_PROVIDERS` in `src/lib/seo-instances.ts`).
- Products of providers whose whole catalog is one source live in `scripts/extras/<id>_products.py` (`fetch_storage/fetch_object_storage/fetch_databases/fetch_ai`), dispatched via `scripts/extras/provider_products.py`: linode, ovh, scaleway, oci (AI + object), verda (AI), hetzner (AI, volumes, object). Register new ones in the extras orchestrator `CATEGORY_CONFIG` and `aggregate.PRODUCT_SOURCES`.
- Azure VM specs come from `scripts/data/azure_vm_specs.json`, generated from Microsoft's public size docs by `scripts/azure_specs_from_docs.py` — re-run by hand ~monthly and review the diff (not nightly).
- Spot: `scripts/fetch_aws_spot.py` (AWS public spot feed, a non-fatal `SIDE_FETCHERS` step), Azure spot rows in `fetch_azure.py`, Vast `min_bid`; aggregate adds `spotPriceUSD_hourly` and `data/regions-spot/`.
- `scripts/fetch_network.py` writes `data/network.json` (egress tiers + free allowances, Kubernetes control plane, load balancer, IPv4 per provider); per-provider failures keep the previous entry (stale).
- Google Cloud needs a restricted Cloud Billing API key (`GCP_API_KEY`): the repository secret in CI, `.env` locally. It's the only secret; if it's missing, GCP keeps its last published data and is flagged stale. Never log it — use `scripts/utils/http_client.redact()`.
- `scripts/orchestrator.py` — runs fetchers in parallel; `PROVIDER_CONFIG` controls which are enabled
- `scripts/aggregate.py` — consumes the newer of `data/providers/{p}.json` / `{p}.raw.json`, produces three-tier output; providers with no fresh data reuse their published `data/instances/{p}` (never dropped); records are sorted with a stable key so output is deterministic; `build_equivalents` stores a representative `instanceType` per family match
- `scripts/check_data.py` — data-quality gate: fails if a provider vanished or shrank > 30% vs the previous index; flags providers whose fetch failed this run (or older than 45 days) as stale
- `scripts/copy-data.mjs` — post-build step; copies `data/` (minus raw provider files and legacy `all_instances.json`/`summary.json`) plus `_headers`/`_redirects` into `dist/`
- `scripts/utils/` — `data_validator.py`, `data_normalizer.py`, `currency_converter.py`, `azure_retail.py` (shared, rate-limit-aware Azure Retail Prices client for everything except VM prices)
- Fetchers must raise when a page or request fails, never return what they have so far: a partial result gets published, a failure keeps the previous data

### Three-tier Data Output

```
data/
├── index.json              # < 128 KB (~15 KB gzipped) — provider list, family list, instance counts
├── families/{provider}/    # < 320 KB each — all instances in a family
├── instances/{provider}/   # < 20 KB each — single instance detail
├── regions/{provider}/{region}.json  # on-demand $/hr per "type|os|tenancy", only for providers that price by region
├── regions-spot/{provider}/{region}.json  # spot $/hr, same keys (AWS, Azure)
├── locations.json          # metro areas → each provider's regions there (from scripts/data/region_locations.json)
├── network.json            # egress / Kubernetes / load balancer / IPv4 fees per provider
├── products/{provider}/    # storage, object storage, databases, AI models
└── equivalents.json        # cross-provider family matches; each entry has instanceType (representative slug)
```

Region compare: when regions are selected (or a location is picked in the filter), the table
lazy-loads those region files and prices each row at the cheapest selected region
(`src/lib/region-prices.ts`). Providers with no region files charge the same everywhere.
When a provider adds regions, add them to `scripts/data/region_locations.json`
(the nightly report lists unmapped ones; the pytest check only warns, so new data never breaks PRs).

### Frontend (Astro 7 + TypeScript + Tailwind 4)

- `src/pages/index.astro` — main comparison table; bootstraps from index.json client-side
- `src/pages/compare.astro` — side-by-side compare; deep-link via `?items=aws:m7i.xlarge,...`; Print/PDF export via `window.print()`
- `src/pages/compare/[pair].astro` — static pre-rendered compare pages (e.g. `/compare/aws-vs-azure/`)
- `src/pages/providers/[provider].astro` — static per-provider landing pages
- `src/pages/gpu-instances.astro` — filtered view of GPU instances across all providers
- `src/pages/arm-instances.astro` — filtered view of ARM instances across all providers
- `src/pages/about.astro` — about + data-source attribution
- `src/lib/data-loader.ts` — `loadIndex()`, `loadFamily()`, `loadFamilies()`, `loadInstance()` with in-memory cache
- `src/lib/seo-instances.ts` — build-time loaders for the static SEO landing pages
- `src/lib/providers.ts` — provider registry (id, slug, label, display name, badge colour); single source of truth for every provider list in the frontend
- `src/lib/html.ts` — `escapeHtml()`; use it for every data- or URL-derived value interpolated into an `innerHTML` template
- `src/components/ComparisonTable.astro` — table with commitment toggle, row-expand, multi-select compare bar (max 4), CSV export
- `src/components/FilterPanel.astro` — driven by index.json; dispatches `filtersChanged` event; includes searchable region filter with All/None shortcuts
- `src/components/PresetBar.astro` — quick-select filter preset pills (arch, term, GPU-only, vCPU/memory ranges)
- `src/layouts/BaseLayout.astro` — nav, footer with disclaimer and creator link, OG tags

### CI/CD

- `.github/workflows/build.yml` — PR type-check + lint + Vitest + pytest + build (runs on all non-main branches and PRs targeting main)
- `.github/workflows/data-refresh.yml` — nightly (04:00 UTC) + manual: fetch → aggregate → `check_data.py` → tests + build → PR from `automation/pricing-data`, squash-merged automatically when all checks pass. Uses one optional secret (`GCP_API_KEY`); needs "Allow GitHub Actions to create and approve pull requests"
- Node version comes from `.node-version` (used by CI and Cloudflare Pages)

## Development Commands

```bash
npm run dev            # dev server at http://localhost:4321
npm run build          # Astro build + copy data/ to dist/
npm run type-check     # astro check (TypeScript)
npm run lint           # ESLint
npm run format         # Prettier
npm test               # Vitest (single run)
npm run test:py        # pytest scripts/tests
npm run fetch-data     # python scripts/orchestrator.py
```

## Conventions

- All prices in USD; original currency preserved in `originalPrice` field
- `data/providers/*.raw.json` and `data/providers/*.json` are gitignored (generated at runtime)
- `data/providers/_archive/` contains disabled secondary providers — kept for v3.1
- Never commit secrets; `GCP_API_KEY` goes in `.env` (gitignored) or GitHub Actions secrets
- The `local/` directory at repo root is gitignored — use it for developer scratch files
- New providers must meet the rules in `CONTRIBUTING.md` (12+ months trading, independent reviews, public keyless source, disclosed connections)

## Schema

See `scripts/schema/instance.schema.json` for the canonical JSON Schema.
TypeScript interfaces are in `src/types/cloud.ts`.

Key types:
- `CommitmentPrice` — `term`, `payment`, `product`, `priceUSD_hourly`, `effectiveHourlyUSD`, `savingsVsOnDemandPct`
- `CloudInstance` — all instance fields including `commitments[]`, `gpu`, `architecture`, `family`

## Out of scope

Providers that need API keys in CI (DigitalOcean, UpCloud, Vultr object storage), Alibaba/Tencent/Huawei
(no public price lists), historical price tracking.
See `PROJECT_TODO.md` for the full roadmap and backlog.
