# CloudPriceFinder

> Free, open-source cloud instance cost comparison across AWS, Azure, GCP, OCI, OVH, Scaleway, Vast.ai, and Vultr.
> No ads, no upselling, no tracking.

**Live site:** https://cloudpricefinder.com

---

## What is this?

CloudPriceFinder lets you compare compute instance specifications and costs across multiple cloud providers in one view. It shows on-demand pricing and 1-year / 3-year reserved/committed pricing so you can see the full cost picture before committing.

Data is collected from official public provider APIs and served as a fully static site on Cloudflare Pages.

## Providers

| Provider     | On-demand | 1-yr     | 3-yr     | Notes                                                    |
| ------------ | --------- | -------- | -------- | -------------------------------------------------------- |
| **AWS**      | Yes       | Yes (RI) | Yes (RI) | Savings Plans also included                              |
| **Azure**    | Yes       | Yes      | Yes      | Reservation pricing                                      |
| **GCP**      | Yes       | Yes      | Yes      | Committed Use Discounts                                  |
| **OCI**      | Yes       | —        | —        | Commitment pricing via Universal Credits (not per-shape) |
| **OVH**      | Yes       | —        | —        | Includes bare-metal GPU instances                        |
| **Scaleway** | Yes       | —        | —        | Includes ARM (Ampere) instances                          |
| **Vast.ai**  | Yes       | —        | —        | GPU marketplace; consumer and professional cards         |
| **NodeRings** | Yes      | —        | —        | VPS marketplace (independent sellers); NodeRings VPS price index CSV |
| **Vultr**    | Yes       | —        | —        | Cloud compute, high-frequency, optimized, and GPU tiers  |

## Quick Start (local development)

### Prerequisites

- Node.js 20+
- Python 3.11+
- Git

### Setup

```bash
git clone https://github.com/eSKylezZ/cloudpricefinder.com.git
cd cloudpricefinder.com

# Install Node.js dependencies
npm install

# Install Python dependencies
pip install -r requirements.txt

# Build the site (uses existing data/index.json if present)
npm run build
npm run preview
```

To regenerate the pricing data locally you need provider API credentials. See [Environment Variables](#environment-variables) below.

### Development server

```bash
npm run dev      # hot-reload at http://localhost:4321
```

## Commands

| Command              | Description                               |
| -------------------- | ----------------------------------------- |
| `npm run dev`        | Start development server                  |
| `npm run build`      | Build static site (copies data/ to dist/) |
| `npm run fetch-data` | Run data collection pipeline              |
| `npm run preview`    | Preview production build                  |
| `npm run type-check` | TypeScript type checking                  |
| `npm run lint`       | ESLint                                    |
| `npm run format`     | Prettier                                  |
| `npm test`           | Vitest unit tests                         |

## Architecture

```
cloudpricefinder/
├── scripts/                    # Python data collection
│   ├── fetch_aws.py            # AWS Pricing API (streaming JSON)
│   ├── fetch_azure.py          # Azure Retail Prices API
│   ├── fetch_gcp.py            # GCP Cloud Billing Catalog API
│   ├── fetch_oci.py            # Oracle Cloud cetools API
│   ├── fetch_ovh.py            # OVH Public Cloud API
│   ├── fetch_scaleway.py       # Scaleway Instance API
│   ├── fetch_vast.py           # Vast.ai marketplace API (GPU)
│   ├── fetch_noderings.py      # NodeRings marketplace VPS (public price index CSV)
│   ├── fetch_vultr.py          # Vultr Plans API
│   ├── aggregate.py            # Three-tier output builder
│   ├── orchestrator.py         # Master coordinator
│   └── utils/                  # Validator, normalizer, currency converter
├── src/                        # Astro frontend
│   ├── layouts/BaseLayout.astro
│   ├── pages/
│   │   ├── index.astro              # Main comparison table
│   │   ├── compare.astro            # Side-by-side compare view + print/PDF export
│   │   ├── compare/[pair].astro     # Pre-rendered compare pages (e.g. /compare/aws-vs-azure/)
│   │   ├── providers/[provider].astro # Per-provider landing pages
│   │   ├── gpu-instances.astro      # GPU instance listing
│   │   ├── arm-instances.astro      # ARM instance listing
│   │   └── about.astro
│   ├── components/
│   │   ├── ComparisonTable.astro  # Table with multi-select compare bar + CSV export
│   │   ├── FilterPanel.astro      # Filters including searchable region filter
│   │   ├── PresetBar.astro        # Quick-select filter preset pills
│   │   └── ServiceCategoryBar.astro
│   ├── lib/data-loader.ts      # Lazy-load helpers
│   └── types/                  # TypeScript interfaces
├── data/                       # Generated output, committed (raw provider files are gitignored)
│   ├── index.json              # Provider + family index (< 100 KB)
│   ├── families/{provider}/    # Per-family instance lists
│   ├── instances/{provider}/   # Per-instance detail files
│   └── equivalents.json        # Cross-provider family matches
├── .github/workflows/
│   ├── build.yml               # PR lint/type-check/tests/build
│   └── data-refresh.yml        # Nightly price refresh → auto-merged PR
└── public/                     # Static assets copied to dist/
    └── robots.txt
```

### Data pipeline

1. **Fetch** — `scripts/orchestrator.py` runs each `scripts/fetch_{provider}.py` in parallel and writes `data/providers/{provider}.json` (gitignored).
2. **Aggregate** — `scripts/aggregate.py` (run automatically by the orchestrator) produces the three-tier output:
   - `data/index.json` — lightweight index (provider list, family list, instance counts, per-provider `lastUpdated`)
   - `data/families/{provider}/{family}.json` — all instances in a family
   - `data/instances/{provider}/{id}.json` — single-instance detail with regional pricing

   If a provider has no fresh data (fetch failed, no credentials), its previously published data is reused rather than dropped, and it shows as stale.
3. **Check** — `scripts/check_data.py` compares the new index with the published one and fails if a provider vanished or shrank by more than 30%, and lists providers whose fetch failed as stale.
4. **Build** — `npm run build` runs Astro's static build and copies `data/` to `dist/data/`.
5. **Deploy** — Cloudflare Pages builds and serves `main` from the edge.

### Automated data refresh

`.github/workflows/data-refresh.yml` runs nightly at 04:00 UTC (or on demand from the Actions tab, optionally for specific providers). It fetches, aggregates, runs the data-quality gate, tests and a full site build, then opens a PR from `automation/pricing-data` and squash-merges it when everything passes. If a check fails, the PR stays open with the report and the run fails, so GitHub emails you.

AWS only publishes new EC2 prices about once a month, so the job checks AWS's version first and skips the ~11 GB download when nothing has changed; most nights the whole run takes a few minutes.

One-time setup: **Settings → Actions → General → Workflow permissions** — tick *Allow GitHub Actions to create and approve pull requests*.

Every source is a public price list, a public API that needs no account, or a public pricing page — except Google Cloud, whose only machine-readable price source (the Cloud Billing Catalog API) needs a key. Add it as the repository secret `GCP_API_KEY` (**Settings → Secrets and variables → Actions**): an API key restricted to the Cloud Billing API, in a project with no billing account linked, so it can only read public prices. Without it GCP keeps its last published prices and is flagged as stale. Locally, put `GCP_API_KEY=...` in `.env` (git-ignored).

To refresh locally instead: `npm run fetch-data` then `python scripts/check_data.py --baseline <(git show HEAD:data/index.json)`.

### Frontend lazy-loading

The site only loads `data/index.json` on initial page load (~a few KB). Family files are fetched on demand when you apply filters. Instance detail files are fetched when you expand a row. This keeps the initial payload well under 200 KB.

## Environment Variables

None are required. Optional, local only: `GCP_API_KEY` (Cloud Billing API) refreshes GCP prices; `AWS_FETCH_WORKERS` / `AWS_FORCE_FETCH` tune the AWS fetch.

## Contributing

Pull requests are welcome. The easiest contributions are:

- Fixing data issues (wrong instance specs, missing regions)
- Improving the UI (filtering, sorting, accessibility)
- Adding missing instance families to existing provider fetchers

For large changes, open an issue first to discuss the approach.

Want to add a provider? Read the [provider rules](CONTRIBUTING.md#adding-a-provider) first.

## License

MIT — see [LICENSE](LICENSE) for details.

---

Made by [Kyle Blenkinsop](https://kyleblenkinsop.co.uk)
