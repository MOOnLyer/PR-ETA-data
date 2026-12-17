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
  travel.state.gov URL, a State Department sibling host and, for bot blocks, optionally
  ScraperAPI using the Actions secret `SCRAPERAPI_KEY`. It prioritizes missing current
  and past months over probing next month.
  If those HTML routes fail for a **missing** modern bulletin (May 2022 onward), it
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

ScraperAPI is the last HTML route: it activates only after an actual `403`/bot
block, an official-host `404` suppresses it, and JavaScript rendering is disabled. Each
request is capped at 10 credits and each refresh at four proxy requests; the API key is
sent in a request header rather than embedded in a URL. Rolling historical revalidation
never uses paid requests; only genuinely new pages and the two newest published months
may share that bounded fallback.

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
