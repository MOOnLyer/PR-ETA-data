# PR ETA — public data mirror

The refreshed datasets behind the **PR ETA** app (permanent-residence timelines for the
U.S. and Japan). The app's source lives in a private repo; this repo is public so the
app's in-app updater can read fresh data from stable URLs:

| File | Contents |
|---|---|
| [`us_visa_bulletin.json`](us_visa_bulletin.json) | Every monthly U.S. Visa Bulletin cell, 2001-12→present (Final Action + Dates for Filing, all categories × chargeability areas) |
| [`japan_monthly_stats.json`](japan_monthly_stats.json) | Japan 永住 monthly flow by immigration bureau — received / decided / pending + 許可/不許可 approval split, 2007-01→present |
| [`japan_processing_periods.json`](japan_processing_periods.json) | ISA published average 永住 processing period (national, monthly, 2025-02→present) |

Raw URL pattern the app reads:
`https://raw.githubusercontent.com/MOOnLyer/PR-ETA-data/main/<file>.json`

## How it stays fresh

[`.github/workflows/refresh.yml`](.github/workflows/refresh.yml) runs daily and scrapes
the public government sources, committing any changes with the built-in token:

- **U.S. Visa Bulletin** — `scripts/fetch_visa_bulletin.py` tries the canonical
  travel.state.gov URL and a State Department sibling host for both URL spellings.
  Before spending credits on a **missing** modern bulletin (May 2022 onward), it
  looks for the State Department PDF in the [American Immigration Lawyers Association
  library](https://www.aila.org/library/visa-bulletin-for-december-2026). The downloader
  verifies the document month and publication ID, joins charts split across pages and
  requires all 150 cells (15 categories × 5 areas × 2 charts). The log identifies the
  source PDF. The mirror cannot revise an existing month.

  Monday's run non-destructively checks the newest two published bulletins plus two
  least-recently-attempted months from the trailing 24, so that window is covered about
  quarterly. A validated old page and its JSON rows remain in place until a complete
  replacement arrives; semantic cell changes and new or relabeled archive-index links are
  reported in the Actions summary. Separately posted links marked as updates, revisions,
  corrections, or supplements also create a workflow warning for manual review, because
  a mid-month advisory may not fit the dataset's one-snapshot-per-month model.
- **Japan flow** — `scripts/fetch_moj_monthly.py` reads the MOJ monthly Excel releases
  (pre-2012 legacy `.xls` needs `xlrd`).
- **ISA processing periods** — `scripts/fetch_isa_periods.py` extracts the 永住者 row from
  the ISA's monthly PDFs (needs `pdfplumber`).

The government sites occasionally flake mid-run, so before committing the workflow runs
[`scripts/check_dataset_regression.py`](scripts/check_dataset_regression.py): any dataset
that unexpectedly lost records is restored from HEAD, so a source or parser failure can
never publish a shrink. Every script has an offline `--self-test`.

### ScraperAPI budget

After the free routes, only blocked State URLs are eligible for ScraperAPI. Each URL
gets Standard first (maximum 10 credits), then Premium (maximum 20) if Standard cannot
retrieve a valid page. Rendering is off. A 404 skips further paid attempts for that URL.
The two newest published months can use the same budget for official-source audits.
Rolling history and cache recovery are free only. Next month is checked for free every
day but is eligible for paid recovery only from the 20th UTC.

The fetcher limits paid attempts to four per run and **900 credits in any rolling
31 days** (plus a three-minute margin for in-flight requests). This covers a full
monthly cycle without assuming a renewal date. Before each paid attempt on `main`
it checks [account usage](https://docs.scraperapi.com/account-management/credit-usage)
and pushes a timestamp and maximum tier cost to [the reservation ledger](.github/scraperapi-budget.json).
The ledger counts **credits**, even when the provider reports only a request count.
It is independent of the HTML cache and conservatively includes failed attempts.
An unreadable account, missing or corrupt ledger, or failed push disables paid recovery
without blocking the free routes. Do not reset the ledger when clearing the page cache.

The workflow serializes runs. Only `main` can spend credits on Actions. Local runs use
an independent ignored ledger under `.cache/`; neither this workflow nor its 100-credit
reserve can control other clients sharing the key. Set the optional Actions secret
`SCRAPERAPI_KEY` to enable the fallback. Manual runs also verify account access without
making a scrape or logging the key.

From the Actions tab, `full_refresh=true` checks every known bulletin without deleting
the existing cache first. Revalidation compares parsed `(table, category, area) → status`
cells rather than raw HTML, so unrelated State Department template changes do not create
false dataset revisions.

### Check a bulletin locally

Use a virtual environment and a **separate output file** for a single month. The fetcher
writes only the requested range. For example, to reproduce the December recovery
without spending proxy credits:

```sh
python3 -m pip install pdfplumber==0.11.9
SCRAPERAPI_MAX_REQUESTS=0 python3 scripts/fetch_visa_bulletin.py \
  --start 2026-12 --end 2026-12 --out december-check.json
```

Expect 150 entries for `2026-12`. The daily workflow uses the full historical range and
`--incremental`: when HTML is absent, it retains published JSON between audits instead
of downloading the entire archive. PDFs are parsed in memory, not saved as cached HTML.
The freshness gate requires the current month even if a later month is present, and also
requires next month starting on the 20th (UTC).

The data is public government information; estimates derived from it in the app are
statistical projections, **not legal advice**.
