# Contributing

Pull requests are welcome. The easiest ones to review are:

- Fixes to wrong prices or specs, with a link to the provider's own page
- Missing instance families or regions for a provider we already list
- Improvements to filtering, sorting or accessibility

For anything large, or to suggest a new provider, please open an issue first.

## Adding a provider

People use this site to decide where to spend money, so a provider has to meet
all of these before it's listed.

**The provider**

1. **At least 12 months of trading**, counted from when it first sold the
   service, not from when the domain was registered.
2. **Independent customer reviews**, for example on Trustpilot, G2, Reddit or
   LowEndTalk. Directory listings and "launch" sites don't count.
3. **A named legal entity** that can be found in a public company register, with
   published terms and contact details.
4. **For marketplaces and resellers**, the site says who runs the servers.

**The pricing data**

5. **A public source that needs no account, API key or token**, and whose terms
   allow it to be used this way.
6. **Kept up to date.** If the source gives its own check date, that date is
   published as `lastUpdated`, not the date we downloaded it.
7. **Only plans people can buy.** Leave out sold-out and coming-soon plans.

**You**

8. **Say if you're connected to the provider**, for example as an owner,
   employee, contractor or affiliate. That won't rule it out, but not saying so
   will.

Referral and affiliate links aren't accepted. Meeting the rules doesn't
guarantee a listing, and a provider that stops meeting them can be removed.

### Code checklist

- The fetcher raises an error when a request fails or the page layout changes.
  It must never return partial data, because that would be published.
- It's registered in `scripts/orchestrator.py`, `scripts/aggregate.py`,
  `scripts/utils/data_validator.py` and `src/lib/providers.ts`.
- Every region is in `scripts/data/region_locations.json`. Use `null` for one
  that isn't a real place, such as `global`. Leaving them out can stop the nightly
  refresh for every provider.
- Tests use saved sample data and never call the network.

`CLAUDE.md` describes how the data pipeline fits together.

## Before you open a pull request

```bash
npm run type-check
npm run lint
npm test
npm run test:py
npm run build
```

Never commit API keys or other secrets.

## Security problems

Please don't open a public issue. Use the contact in
[security.txt](https://cloudpricefinder.com/.well-known/security.txt).
