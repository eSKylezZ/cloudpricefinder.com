## What does this change, and why?



## How did you test it?



## Checklist

- [ ] `npm run type-check`, `npm run lint`, `npm test`, `npm run test:py` and `npm run build` pass
- [ ] No API keys, secrets or referral links

<!-- Not adding a provider? Delete everything below this line. -->

## New provider

Please read the [provider rules](https://github.com/eSKylezZ/cloudpricefinder.com/blob/main/CONTRIBUTING.md#adding-a-provider) first. Pull requests that don't meet them will be closed.

**Are you connected to this provider?** (owner, employee, contractor, affiliate, or no connection)


**Links**

- When it started selling the service:
- Independent customer reviews:
- Company register entry:
- Terms of service:
- Public pricing source:

**Confirm**

- [ ] It has been trading for at least 12 months
- [ ] The pricing source needs no account, API key or token, and its terms allow this use
- [ ] Sold-out and coming-soon plans are left out
- [ ] If the source gives its own check date, that is what's published
- [ ] The fetcher raises an error instead of returning partial data
- [ ] Every region is in `scripts/data/region_locations.json`
- [ ] Tests use saved sample data and never call the network
