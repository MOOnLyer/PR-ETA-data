#!/usr/bin/env python3
"""Fetches and parses the real U.S. Department of State Visa Bulletin.

Downloads the monthly bulletin HTML pages, parses the Final Action Dates and Dates for
Filing tables (both employment- and family-sponsored), and emits the canonical JSON that
PRETACore's VisaBulletinParser ingests — with provenance "official".

Source: https://travel.state.gov/.../visa-bulletin/{fiscalYear}/visa-bulletin-for-{month}-{year}.html
The bulletin tables are static HTML, so JavaScript rendering is not required.
Try both State hosts and, for missing modern months, State's PDF in the AILA library.
Only then consider ScraperAPI Standard and Premium for blocked State pages.

Usage:
    # Fetch a range and write the canonical dataset:
    python3 scripts/fetch_visa_bulletin.py --start 2016-01 --end 2025-12 \
        --out PRETA/Resources/SeedData/us_visa_bulletin.json

    # Weekly stale-safe audit (newest two published + two rolling recent months):
    python3 scripts/fetch_visa_bulletin.py --start 2001-12 --end 2026-08 \
        --cache-dir .cache/vb --out us_visa_bulletin.json --revalidate weekly

    # Parse a local page (offline / testing):
    python3 scripts/fetch_visa_bulletin.py --parse-file page.html --month 2024-06

    # Run the built-in parser self-test (no network):
    python3 scripts/fetch_visa_bulletin.py --self-test

Only the PDF fallback requires pdfplumber.
"""

import argparse
import hashlib
import html as htmllib
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple
from datetime import date, datetime, timezone
from pathlib import Path

if __package__:
    from . import scraperapi_budget, visa_bulletin_pdf
    from .check_bulletin_freshness import expected_month
else:
    import scraperapi_budget
    import visa_bulletin_pdf
    from check_bulletin_freshness import expected_month

USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"
PRIMARY_HOST = "travel.state.gov"
OFFICIAL_FALLBACK_HOST = "childabduction.state.gov"
OFFICIAL_HOSTS = {PRIMARY_HOST, OFFICIAL_FALLBACK_HOST}
BULLETIN_INDEX_PATH = "/content/travel/en/legal/visa-law0/visa-bulletin.html"
SCRAPERAPI_ENDPOINT = "https://api.scraperapi.com/"
SCRAPERAPI_TIMEOUT = 75
SCRAPERAPI_STANDARD_COST = 10
SCRAPERAPI_PREMIUM_COST = 20
SCRAPERAPI_MONTHLY_CAP = scraperapi_budget.MONTHLY_CAP
SCRAPERAPI_DEFAULT_MAX_REQUESTS = 4
MONTH_NAMES = ["january", "february", "march", "april", "may", "june", "july",
               "august", "september", "october", "november", "december"]
DownloadResult = namedtuple("DownloadResult", "body status failure")
PageFetchResult = namedtuple("PageFetchResult", "body disposition source entries", defaults=[None])
RevalidationPlan = namedtuple("RevalidationPlan", "hot warm")

# Row-label prefix (normalized: lowercased, spaces/hyphens removed) -> USCategory raw value.
CATEGORY_MAP = {
    "1st": "EB1", "2nd": "EB2", "3rd": "EB3", "4th": "EB4",
    "f1": "F1", "f2a": "F2A", "f2b": "F2B", "f3": "F3", "f4": "F4",
}
# Sub-category rows nested inside a preference: the EB-3 "Other Workers" line, the EB-4
# "Certain Religious Workers" line, and the post-2022 EB-5 set-aside carve-outs. Each
# publishes its own cutoff, often years away from its parent's, so they are tracked as
# first-class categories rather than folded into the parent (which would silently
# corrupt it) or dropped (which would leave real applicants unmodeled).
SUBCATEGORY_MAP = {
    # Covers "Other Workers", the lone 2009-09 "Other Worker" typo, and "Other Workers*".
    "otherworker": "EW",
    "certainreligiousworkers": "SR",
}
# EB-5 reserved carve-outs (EB-5 Reform and Integrity Act of 2022). The bulletin spells
# these a dozen ways across eras and tables — "5th Set Aside: Rural (20%)",
# "5th Set Aside: (Rural - 20%)", "5th Set Aside: Rural (20%, including NR, RR)",
# "5th Set Aside: (Rural: NR, RR - 20%)" — so the reserve is identified by searching the
# label for its name instead of matching any one spelling.
EB5_SET_ASIDES = (("rural", "EB5R"),
                  ("highunemployment", "EB5H"),
                  ("infrastructure", "EB5I"))
# The base preferences predate the two-chart format and the EB-5 set-asides.
EXPECTED_CATEGORIES = {
    "F1", "F2A", "F2B", "F3", "F4",
    "EB1", "EB2", "EB3", "EB4", "EB5",
}
EXPECTED_AREAS = {"worldwide", "china", "india", "mexico", "philippines"}


def resolve_category(label, section):
    """Map a normalized row label to a USCategory raw value, or None to skip.

    Resolution is scoped to the table's `section` ("family" or "employment") because the
    ordinal labels are reused: pre-2015 family tables label their rows "1st/2A/2B/3rd/4th"
    — the same ordinals employment uses — so "1st" means F1 in a family table but EB1 in
    an employment table. Modern family tables already use "F1/F2A/…", handled here too.

    EB-5's label has changed repeatedly ("5th", "5th Targeted Employment Areas/Regional
    Centers", "5th Non-Regional Center"/"5th Regional Center", "5th Unreserved"). The
    set-aside carve-outs are matched first, so any remaining "5th…" row is the general
    unreserved EB-5 line, whatever its era's wording; per-key dedup keeps the first.
    """
    if section == "employment":
        for prefix, category in SUBCATEGORY_MAP.items():
            if label.startswith(prefix):
                return category
        if label.startswith("5thsetaside"):
            for needle, category in EB5_SET_ASIDES:
                if needle in label:
                    return category
            # An unrecognized future carve-out: skip it rather than let it fall through
            # to the "5th" branch and overwrite the unreserved EB-5 line.
            return None
        if label.startswith("5th"):
            return "EB5"
        for prefix, category in (("1st", "EB1"), ("2nd", "EB2"),
                                 ("3rd", "EB3"), ("4th", "EB4")):
            if label.startswith(prefix):
                return category
        return None

    # family — check the more specific 2A/2B before the bare ordinals.
    for prefix, category in (("f2a", "F2A"), ("2a", "F2A"),
                             ("f2b", "F2B"), ("2b", "F2B"),
                             ("f1", "F1"), ("1st", "F1"),
                             ("f3", "F3"), ("3rd", "F3"),
                             ("f4", "F4"), ("4th", "F4")):
        if label.startswith(prefix):
            return category
    return None

# Full-name column-header substrings (normalized) -> ChargeabilityArea. The worldwide
# needle is the tolerant "allcharg" because the source text varies ("All Chargeability
# Areas", typos like "All Chargability Area"); it still excludes the Diversity Visa table's
# "All DV Chargeability Areas" (which normalizes to "alldvcharg…", not "allcharg…").
AREA_MAP = {
    "china": "china",
    "india": "india",
    "mexico": "mexico",
    "philippines": "philippines",
}
# Some 2005-2006 bulletins abbreviate the chargeability columns to two letters. These are
# matched EXACTLY (not as substrings) so "ch" doesn't collide with "chargeability".
AREA_ABBREVIATIONS = {"ch": "china", "in": "india", "me": "mexico", "ph": "philippines"}


def resolve_area(cell):
    """Map a chargeability column header to an area, or None. Worldwide is checked first;
    then exact two-letter abbreviations; then full-name substrings."""
    norm = normalize(cell)
    if "allcharg" in norm:
        return "worldwide"
    if norm in AREA_ABBREVIATIONS:
        return AREA_ABBREVIATIONS[norm]
    for needle, area in AREA_MAP.items():
        if needle in norm:
            return area
    return None


def normalize(text):
    return re.sub(r"[\s\-]+", "", text).lower()


def strip_tags(fragment):
    text = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", htmllib.unescape(text)).strip()


def parse_cutoff_date(token):
    """`08JUL15` -> `2015-07-08`; `C` / `U` pass through. Returns None if unparseable."""
    token = token.strip().upper()
    if token in ("C", "U"):
        return token
    # Day is 1-2 digits: some historical cells carry source typos like "2OCT91".
    m = re.fullmatch(r"(\d{1,2})([A-Z]{3})(\d{2})", token)
    if not m:
        return None
    day, mon_abbr, yy = m.group(1), m.group(2).title(), int(m.group(3))
    try:
        month = MONTH_NAMES.index({
            "Jan": "january", "Feb": "february", "Mar": "march", "Apr": "april",
            "May": "may", "Jun": "june", "Jul": "july", "Aug": "august",
            "Sep": "september", "Oct": "october", "Nov": "november", "Dec": "december",
        }[mon_abbr]) + 1
    except KeyError:
        return None
    # Two-digit year: cutoffs range ~1988..present. Years <= 40 are 2000s, else 1900s.
    year = 2000 + yy if yy <= 40 else 1900 + yy
    try:
        return date(year, month, int(day)).isoformat()
    except ValueError:
        return None


def fiscal_year_dir(year, month):
    """State Dept organizes bulletins by federal fiscal year (Oct starts the next FY)."""
    return year + 1 if month >= 10 else year


def bulletin_urls(year, month, host=PRIMARY_HOST):
    """Candidate URLs for one bulletin. The State Dept. slug is inconsistent: most months
    are 'visa-bulletin-for-{month}-{year}', but some (e.g. October 2012) drop the 'for-'."""
    fy = fiscal_year_dir(year, month)
    name = MONTH_NAMES[month - 1]
    base = (f"https://{host}/content/travel/en/legal/visa-law0/visa-bulletin/"
            f"{fy}")
    return [
        f"{base}/visa-bulletin-for-{name}-{year}.html",
        f"{base}/visa-bulletin-{name}-{year}.html",
    ]


def _iter_tables(raw):
    for table in re.findall(r"<table[^>]*>.*?</table>", raw, flags=re.S | re.I):
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", table, flags=re.S | re.I)
        parsed = [
            [strip_tags(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row,
                                               flags=re.S | re.I)]
            for row in rows
        ]
        yield table, parsed


def _table_type(raw, table_html):
    """Classify a preference table as Final Action (Table A) or Dates for Filing (Table B)
    from the descriptive text preceding it. Pre-Oct-2015 bulletins predate the "final
    action" wording (they say "cut-off date") and have no Dates-for-Filing tables, so an
    unlabeled preference table defaults to Final Action."""
    index = raw.find(table_html)
    preceding = strip_tags(raw[max(0, index - 900):index]).lower()
    # Take the classification nearest the table.
    filing = preceding.rfind("for filing")
    final = preceding.rfind("final action")
    return "datesForFiling" if filing > final else "finalAction"


def _detect_section(rows):
    """A preference table's section, from any row labelling it family- or
    employment-sponsored. Handles the labels' history: modern tables carry "Family-
    Sponsored"/"Employment- based" in the header cell; 2005-2008 use "Family"/
    "Employment-based"; pre-2005 put the label in a sub-row above the category rows."""
    for row in rows:
        if not row:
            continue
        first = normalize(row[0])
        if first == "family" or first.startswith("familysponsored"):
            return "family"
        if first.startswith("employment"):
            return "employment"
    return None


def _area_header(rows):
    """Locate the row that names the chargeability columns and map column index -> area.
    The columns vary by era (China/India only appear once oversubscribed), so this is
    driven entirely by the header text, not a fixed layout."""
    for index, row in enumerate(rows):
        if any("allcharg" in normalize(cell) for cell in row):
            col_area = {}
            for col_index, cell in enumerate(row):
                if col_index == 0:
                    continue  # column 0 is the category-label column
                area = resolve_area(cell)
                if area is not None:
                    col_area[col_index] = area
            if col_area:
                return index, col_area
    return None, None


def parse_bulletin(raw, month_key):
    """Parse the HTML charts across the bulletin's format history (2001 -> present)."""
    tables = ((_table_type(raw, table_html), rows) for table_html, rows in _iter_tables(raw))
    return _parse_charts(tables, month_key)


def _parse_charts(tables, month_key):
    """Map labeled HTML or PDF charts to the same canonical cells."""
    entries = []
    seen = set()
    for table, rows in tables:
        if not rows:
            continue
        header_index, col_area = _area_header(rows)
        if col_area is None:
            continue  # not a preference table (e.g. the Diversity Visa table)
        section = _detect_section(rows)
        if section is None:
            continue
        for row in rows[header_index:]:
            if not row:
                continue
            category = resolve_category(normalize(row[0]), section)
            if category is None:
                continue
            for col_index, area in col_area.items():
                if col_index >= len(row):
                    continue
                status = parse_cutoff_date(row[col_index])
                if status is None:
                    continue
                key = (table, category, area)
                if key in seen:
                    continue
                seen.add(key)
                entries.append({
                    "bulletinMonth": month_key,
                    "table": table,
                    "category": category,
                    "area": area,
                    "status": status,
                    "provenance": "official",
                })
    return entries


def _validation_failure(raw, month_key):
    """Why a downloaded page is unsafe to label/cache as `month_key`, or None.

    A nonempty parse alone is insufficient: parse_bulletin stamps the caller-supplied
    month onto every row, so a redirect to an older bulletin would otherwise silently
    relabel valid-but-wrong data. Historical pages require complete worldwide category
    coverage (with one documented March 2003 exception); modern pages require all
    120 or 150 cells, rejecting truncated HTTP 200 responses before publication or caching.
    """
    year, month = (int(part) for part in month_key.split("-"))
    title_match = re.search(r"<title[^>]*>(.*?)</title>", raw, flags=re.S | re.I)
    if title_match is None:
        return "missing HTML title"
    title = re.sub(r"\s+", " ", strip_tags(title_match.group(1))).strip().lower()
    title_tokens = set(re.findall(r"[a-z0-9]+", title))
    expected_tokens = {"visa", "bulletin", MONTH_NAMES[month - 1], str(year)}
    if not expected_tokens.issubset(title_tokens):
        return f"page title {title!r} does not identify {month_key}"

    return _coverage_failure(parse_bulletin(raw, month_key), month_key)


def _coverage_failure(entries, month_key):
    required_tables = ["finalAction"]
    required_categories = EXPECTED_CATEGORIES
    if month_key >= "2015-10":
        required_tables.append("datesForFiling")
        required_categories = required_categories | {"EW", "SR"}
    if month_key >= "2022-05":
        required_categories = required_categories | {category for _, category in EB5_SET_ASIDES}
    for table in required_tables:
        categories = {
            entry["category"] for entry in entries
            if entry["table"] == table and entry["area"] == "worldwide"
        }
        # March 2003 contains one malformed source row; it is the sole known historical
        # exception. Never replace a modern page with a partial set of categories.
        missing_categories = required_categories - categories
        if len(missing_categories) > (1 if month_key == "2003-03" else 0):
            missing = ", ".join(sorted(missing_categories))
            return f"incomplete {table} worldwide categories (missing: {missing})"

    if month_key >= "2015-10":
        actual_keys = {
            (entry["table"], entry["category"], entry["area"])
            for entry in entries
        }
        expected_keys = {
            (table, category, area)
            for table in required_tables
            for category in required_categories
            for area in EXPECTED_AREAS
        }
        missing_keys = expected_keys - actual_keys
        if missing_keys:
            examples = ", ".join(
                "/".join(key) for key in sorted(missing_keys)[:3])
            return (
                f"incomplete modern bulletin schema "
                f"({len(missing_keys)} missing cells; examples: {examples})"
            )
    return None


def _scraperapi_refusal(error):
    """Only return fixed diagnostics. Provider errors can echo sensitive request data."""
    try:
        body = error.read(2048).lower()
    except (OSError, http.client.HTTPException):
        return "reason unknown"
    if b"exceeds your max_cost" in body:
        return "request exceeds max_cost"
    if b"exhausted" in body and b"credits" in body:
        return "credits exhausted"
    return "reason unknown"


def _request(request, display_url, retries=3, timeout=30):
    """Run one HTTP route and retain its final status for fallback decisions."""
    failure = "unknown"
    status = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = response.status
                if response.status != 200:
                    failure = f"HTTP {response.status}"
                    if response.status in (403, 404) or attempt == retries - 1:
                        break
                    time.sleep(2 * (attempt + 1))
                    continue
                body = response.read().decode("utf-8", errors="replace")
                return DownloadResult(body, 200, None)
        except urllib.error.HTTPError as error:
            status = error.code
            failure = f"HTTP {error.code}"
            if status == 403 and request.host == "api.scraperapi.com":
                failure += f" ({_scraperapi_refusal(error)})"
            error.close()
            # A Cloudflare block is deterministic for this egress identity; retrying it
            # only delays the useful route. A 404 is definitive for this candidate slug.
            if error.code in (403, 404) or attempt == retries - 1:
                break
            time.sleep(2 * (attempt + 1))
        except Exception as error:  # noqa: BLE001 - network best effort
            failure = type(error).__name__
            if attempt == retries - 1:
                break
            time.sleep(2 * (attempt + 1))
    print(f"  ! {failure} {display_url}", file=sys.stderr)
    return DownloadResult(None, status, failure)


def _download_result(url, retries=3):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return _request(request, url, retries=retries)


def _download(url, retries=3):
    """Backward-compatible body-only wrapper for one candidate URL."""
    return _download_result(url, retries=retries).body


def _tier_cost(premium):
    return SCRAPERAPI_PREMIUM_COST if premium else SCRAPERAPI_STANDARD_COST


def _download_via_scraperapi(url, api_key, *, premium=False):
    """Fetch one validated State URL through ScraperAPI without putting its key in a URL."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in OFFICIAL_HOSTS:
        raise ValueError(f"refusing to proxy non-State URL: {url}")

    proxy_url = SCRAPERAPI_ENDPOINT + "?" + urllib.parse.urlencode({"url": url})
    request = urllib.request.Request(proxy_url)
    if premium:
        request.add_header("x-sapi-premium", "true")
    request.add_header("x-sapi-max_cost", str(_tier_cost(premium)))
    request.add_unredirected_header("x-sapi-api_key", api_key)
    tier = "Premium" if premium else "Standard"
    print(f"  ↪ ScraperAPI {tier} (max {_tier_cost(premium)} credits) for {url}",
          file=sys.stderr)
    return _request(
        request,
        f"ScraperAPI {tier} for {url}",
        retries=1,  # ScraperAPI performs its own retries for up to about 70 seconds.
        timeout=SCRAPERAPI_TIMEOUT,
    )


def _looks_like_bot_block(result):
    if result.body is None:
        return False
    lowered = result.body.lower()
    return (
        "attention required! | cloudflare" in lowered
        or "cf-chl-" in lowered
        or ("captcha" in lowered and not parse_bulletin(result.body, "0000-00"))
    )


def _scraperapi_usage(api_key):
    """Read current-cycle usage without exposing the key or account details."""
    # Unlike the scrape endpoint, /account rejects x-sapi-api_key. Use the
    # documented query parameter only on a fixed HTTPS connection. No redirects,
    # URL logging, subprocess arguments or exception details containing the query.
    connection = http.client.HTTPSConnection("api.scraperapi.com", timeout=15)
    try:
        connection.request("GET", "/account?" + urllib.parse.urlencode({"api_key": api_key}))
        with connection.getresponse() as response:
            if response.status != 200:
                raise urllib.error.HTTPError(
                    SCRAPERAPI_ENDPOINT + "account", response.status, "account check", {}, None)
            data = json.loads(response.read(65537))
    finally:
        connection.close()
    if "usedCredits" in data:
        used = data["usedCredits"]
        if type(used) not in (int, float) or not math.isfinite(used) or used < 0:
            raise ValueError("invalid ScraperAPI credit usage")
        print("  ScraperAPI budget check: usedCredits available", file=sys.stderr)
        return math.ceil(used)
    count = data["requestCount"]
    if type(count) is not int or count < 0:
        raise ValueError("invalid ScraperAPI usage")
    # Some accounts expose only requestCount. Never rely on its units alone:
    # the durable ledger also enforces the cap in actual tier credits.
    return count


class ScraperAPIFallback:
    """A shared, run-bounded paid fallback with a credential-failure circuit breaker."""

    def __init__(self, api_key, max_requests=SCRAPERAPI_DEFAULT_MAX_REQUESTS):
        self.api_key = api_key.strip()
        self.remaining = max(0, max_requests)
        self.usage = None
        self.reserved = 0
        self.attempts = 0
        self.started = time.monotonic()
        self._limit_logged = False

    @classmethod
    def from_environment(cls):
        raw_limit = os.environ.get(
            "SCRAPERAPI_MAX_REQUESTS", str(SCRAPERAPI_DEFAULT_MAX_REQUESTS))
        try:
            max_requests = int(raw_limit)
        except ValueError:
            print(f"  ! invalid SCRAPERAPI_MAX_REQUESTS={raw_limit!r}; using "
                  f"{SCRAPERAPI_DEFAULT_MAX_REQUESTS}", file=sys.stderr)
            max_requests = SCRAPERAPI_DEFAULT_MAX_REQUESTS
        return cls(os.environ.get("SCRAPERAPI_KEY", ""), max_requests)

    def check_budget(self):
        """Check the provider's billing cycle, never a calendar month or cache file."""
        if not self.api_key or not self.remaining:
            return False
        try:
            used = _scraperapi_usage(self.api_key)
        except Exception as error:  # Never print account data, URLs or request headers.
            reason = (f"HTTP {error.code}" if isinstance(error, urllib.error.HTTPError)
                      else type(error).__name__)
            if isinstance(error, urllib.error.HTTPError):
                error.close()
            print(f"  ! ScraperAPI usage unavailable ({reason}); paid routes disabled",
                  file=sys.stderr)
            self.api_key = ""
            return False
        # The provider's counter can lag by 15 seconds. Keep all our reservations
        # until this run ends, but don't count them twice when the counter catches up.
        self.usage = max(used, self.usage or 0)
        return True

    def fetch(self, url, *, premium=False):
        if not self.api_key:
            return None
        if self.remaining == 0:
            if not self._limit_logged:
                print("  ! ScraperAPI per-run request limit reached; paid fallback "
                      "disabled for remaining pages", file=sys.stderr)
                self._limit_logged = True
            return None

        if self.attempts == 0:
            # Actions serializes refresh jobs. Let the preceding job's last charge
            # become visible even if that job was interrupted or immediately rerun.
            delay = 16 - (time.monotonic() - self.started)
            if delay > 0:
                time.sleep(delay)
        if not self.check_budget():
            return None
        cost = _tier_cost(premium)
        if self.usage + cost > SCRAPERAPI_MONTHLY_CAP:
            print("  ! ScraperAPI monthly cap would be exceeded; skipping request",
                  file=sys.stderr)
            return None
        try:
            if not scraperapi_budget.reserve(cost, publish=os.getenv("GITHUB_ACTIONS") == "true"):
                print("  ! ScraperAPI 31-day credit budget reached", file=sys.stderr)
                return None
        except Exception as error:
            print(f"  ! Cannot reserve ScraperAPI credits ({type(error).__name__}); "
                  "paid routes disabled", file=sys.stderr)
            self.api_key = ""
            return None
        self.usage += cost
        self.reserved += cost
        self.attempts += 1
        self.remaining -= 1
        result = _download_via_scraperapi(url, self.api_key, premium=premium)
        if result.status in (401, 403, 429) and "exceeds max_cost" not in (result.failure or ""):
            self.api_key = ""
        return result


def write_cache_page_atomic(cache_file, body):
    """Replace one cached page atomically, so an interrupted write preserves the old copy."""
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = cache_file.with_name(f".{cache_file.name}.tmp")
    temporary.write_text(body, encoding="utf-8")
    temporary.replace(cache_file)


def _validated_body(result, source_url, month_key, cache_file):
    """Accept and optionally cache only HTML that actually contains Visa Bulletin data."""
    if result.body is None:
        return None
    failure = _validation_failure(result.body, month_key)
    if failure is not None:
        print(f"  ! invalid Visa Bulletin HTTP 200 from {source_url}: {failure}",
              file=sys.stderr)
        return None
    if cache_file:
        write_cache_page_atomic(cache_file, result.body)
    return result.body


def fetch_page_result(
        year, month, cache_dir, retries=3, scraperapi=None, force_refresh=False,
        allow_scraperapi=True, cache_fresh=True, missing_month=False):
    """Fetch one bulletin and describe whether it came from cache, network, or stale data.

    A forced refresh retains a validated cached page until a validated replacement has
    arrived. If every network route fails, the old page is returned with disposition
    ``stale`` and is never modified. Callers doing additional semantic validation can set
    ``cache_fresh=False`` and commit the candidate themselves afterward.
    """
    cache_file = cache_dir / f"{year:04d}-{month:02d}.html" if cache_dir else None
    month_key = f"{year:04d}-{month:02d}"
    cached = None
    if cache_file and cache_file.exists():
        cached = cache_file.read_text(encoding="utf-8", errors="replace")
        failure = _validation_failure(cached, month_key)
        if failure is None:
            if not force_refresh:
                return PageFetchResult(cached, "cache_hit", str(cache_file))
        else:
            cached = None
            print(f"  ! ignoring invalid cached bulletin {cache_file}: {failure}",
                  file=sys.stderr)

    primary_urls = bulletin_urls(year, month, PRIMARY_HOST)
    official_fallback_urls = bulletin_urls(year, month, OFFICIAL_FALLBACK_HOST)
    cache_target = cache_file if cache_fresh else None
    blocked_urls = []

    for primary_url, official_fallback_url in zip(primary_urls, official_fallback_urls):
        primary = _download_result(primary_url, retries=retries)
        bot_blocked = primary.status == 403 or _looks_like_bot_block(primary)
        body = _validated_body(primary, primary_url, month_key, cache_target)
        if body is not None:
            return PageFetchResult(body, "refreshed", primary_url)
        if primary.status == 404:
            continue  # The canonical host reached the origin: try the alternate slug.

        official_fallback = _download_result(
            official_fallback_url, retries=retries)
        bot_blocked = (
            bot_blocked
            or official_fallback.status == 403
            or _looks_like_bot_block(official_fallback)
        )
        body = _validated_body(
            official_fallback, official_fallback_url, month_key, cache_target)
        if body is not None:
            print(f"  ↪ official-host fallback for {primary_url}", file=sys.stderr)
            return PageFetchResult(body, "refreshed", official_fallback_url)
        if official_fallback.status == 404:
            # Both hostnames serve the same State AEM content. This is an authoritative
            # "not published under this slug", so do not buy the same 404 from a proxy.
            continue

        if bot_blocked:
            blocked_urls.append(primary_url)

    # Exhaust both direct slugs, then try the free PDF exactly once. A mirror
    # must not overwrite an existing published month or its real HTML cache.
    if missing_month and not force_refresh and month_key >= "2022-05":
        entries = fetch_missing_pdf(year, month)
        if entries:
            return PageFetchResult(None, "refreshed", "aila", entries)

    if allow_scraperapi and blocked_urls:
        scraperapi = scraperapi or ScraperAPIFallback.from_environment()
        for url in blocked_urls:
            body = _fetch_proxied_page(url, scraperapi, month_key, cache_target)
            if body is not None:
                return PageFetchResult(body, "refreshed", "scraperapi")

    if cached is not None:
        print(f"  ↪ retaining validated stale cache for {month_key}", file=sys.stderr)
        return PageFetchResult(cached, "stale", str(cache_file))
    return PageFetchResult(None, "unavailable", None)


def _fetch_proxied_page(url, scraperapi, month_key, cache_target):
    """Try Standard first. Don't pay Premium for a known missing page or account error."""
    for premium in (False, True):
        result = scraperapi.fetch(url, premium=premium)
        if result is None:
            break
        body = _validated_body(result, url, month_key, cache_target)
        if body is not None:
            return body
        if result.status not in (None, 200, 403) and result.status < 500:
            break
    return None


def fetch_page(
        year, month, cache_dir, retries=3, scraperapi=None,
        allow_scraperapi=True):
    """Backward-compatible HTML-only helper. PDF recovery returns rows, not HTML."""
    return fetch_page_result(
        year, month, cache_dir, retries=retries, scraperapi=scraperapi,
        allow_scraperapi=allow_scraperapi).body


def fetch_missing_pdf(year, month):
    """Recover a missing bulletin, never replace an existing month with a mirror."""
    month_key = _month_key((year, month))
    label = f"{MONTH_NAMES[month - 1].title()} {year}"
    try:
        data, source = visa_bulletin_pdf.download(label)
        charts = visa_bulletin_pdf.parse(data, label)
        entries = _parse_charts(charts, month_key)
        failure = _coverage_failure(entries, month_key)
        if failure:
            raise ValueError(failure)
    except urllib.error.HTTPError as error:
        error.close()
        print(f"  ! AILA PDF for {month_key}: HTTP {error.code}", file=sys.stderr)
        return []
    except ImportError:
        print(f"  ! AILA PDF for {month_key} requires pdfplumber", file=sys.stderr)
        return []
    except Exception as error:  # A malformed PDF must not break the rest of the refresh.
        reason = str(error) if isinstance(error, ValueError) else type(error).__name__
        print(f"  ! AILA PDF for {month_key}: {reason}", file=sys.stderr)
        return []
    print(f"  ↪ {month_key}: {len(entries)} cells from State PDF via AILA: {source}",
          file=sys.stderr)
    return entries


def extract_archive_links(raw):
    """Normalized monthly/update page links from the State Visa Bulletin archive index."""
    links = {}
    anchor_pattern = re.compile(
        r"<a\b[^>]*\bhref\s*=\s*(['\"])(.*?)\1[^>]*>(.*?)</a>",
        flags=re.S | re.I,
    )
    for match in anchor_pattern.finditer(raw):
        href = htmllib.unescape(match.group(2).strip())
        path = urllib.parse.urlsplit(
            urllib.parse.urljoin(f"https://{PRIMARY_HOST}", href)
        ).path
        if "/visa-bulletin/" not in path or not path.endswith(".html"):
            continue
        label = strip_tags(match.group(3))
        if label:
            links[path] = label
    return [
        {"path": path, "label": links[path]}
        for path in sorted(links)
    ]


def fetch_archive_links(retries=3):
    """Read the archive index from official hosts; paid proxy is intentionally unused."""
    for host in (PRIMARY_HOST, OFFICIAL_FALLBACK_HOST):
        url = f"https://{host}{BULLETIN_INDEX_PATH}"
        result = _download_result(url, retries=retries)
        if result.body is None:
            continue
        links = extract_archive_links(result.body)
        # A challenge/error page can be HTTP 200. Requiring several bulletin links keeps
        # such pages from replacing a healthy index baseline.
        if len(links) >= 12:
            return links, url
        print(f"  ! invalid Visa Bulletin archive index from {url}: "
              f"only {len(links)} bulletin links", file=sys.stderr)
    return None, None


def archive_link_requires_attention(item):
    """Whether an archive entry appears to announce a correction or special update."""
    return bool(re.search(
        r"revis|update|correct|supplement",
        f"{item.get('path', '')} {item.get('label', '')}",
        flags=re.I,
    ))


def _github_command_escape(value):
    """Escape untrusted text embedded in a GitHub Actions workflow command."""
    return str(value).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _emit_archive_warning(item):
    label = item["label"]
    url = f"https://{PRIMARY_HOST}{item['path']}"
    message = _github_command_escape(f"{label}: {url}")
    print(f"::warning title=Visa Bulletin archive update::{message}")


def update_archive_index_state(state, links, now):
    """Merge an archive baseline and return additions, missing links, and initialization.

    State's archive index is cumulative. A truncated-but-plausible HTTP response must not
    erase hundreds of previously observed links and make them all look new next week.
    """
    timestamp = _utc_timestamp(now)
    previous = state.get("archiveIndex", {})
    if not isinstance(previous, dict):
        previous = {}
    old_links = {
        item.get("path"): item.get("label")
        for item in previous.get("links", [])
        if isinstance(item, dict) and item.get("path")
    }
    new_links = {item["path"]: item["label"] for item in links}
    initialized = not old_links
    additions = [] if initialized else [
        {"path": path, "label": label}
        for path, label in sorted(new_links.items())
        if old_links.get(path) != label
    ]
    missing = [
        {"path": path, "label": label}
        for path, label in sorted(old_links.items())
        if path not in new_links
    ]
    merged_links = dict(old_links)
    merged_links.update(new_links)
    state["archiveIndex"] = {
        "lastAttemptAt": timestamp,
        "lastCheckedAt": timestamp,
        "lastStatus": "partial" if missing else "refreshed",
        "latestLinkCount": len(new_links),
        "links": [
            {"path": path, "label": label}
            for path, label in sorted(merged_links.items())
        ],
    }
    return additions, missing, initialized


def month_range(start, end):
    (sy, sm), (ey, em) = start, end
    y, m = sy, sm
    while (y, m) <= (ey, em):
        yield y, m
        m += 1
        if m == 13:
            y, m = y + 1, 1


def parse_month_arg(value):
    year, month = value.split("-")
    return int(year), int(month)


def _month_key(value):
    year, month = value
    return f"{year:04d}-{month:02d}"


def _month_tuple(value):
    match = re.fullmatch(r"(\d{4})-(\d{2})", value or "")
    if match is None:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    if not 1 <= month <= 12:
        return None
    return year, month


def published_month_keys(rows, cache_dir, start, end):
    """Known published months from the baseline dataset and validated cached pages."""
    months = set()
    for row in rows:
        parsed = _month_tuple(row.get("bulletinMonth")) if isinstance(row, dict) else None
        if parsed is not None and start <= parsed <= end:
            months.add(_month_key(parsed))

    if cache_dir and cache_dir.exists():
        for cache_file in cache_dir.glob("????-??.html"):
            parsed = _month_tuple(cache_file.stem)
            if parsed is None or not start <= parsed <= end:
                continue
            raw = cache_file.read_text(encoding="utf-8", errors="replace")
            if _validation_failure(raw, cache_file.stem) is None:
                months.add(cache_file.stem)
    return sorted(months)


def select_revalidation_months(months, state, mode, window=24, hot_count=2,
                               warm_count=2):
    """Choose high-risk and rolling audit months from actual published bulletins.

    Weekly mode always checks the newest ``hot_count`` months. It also checks the
    least-recently-attempted ``warm_count`` months in the remainder of the newest
    ``window``. Attempts, not only successes, advance rotation so one persistently
    blocked page cannot starve every other month.
    """
    known = sorted(set(months))
    if mode == "none" or not known:
        return RevalidationPlan([], [])
    if mode not in {"weekly", "all"}:
        raise ValueError(f"unknown revalidation mode: {mode}")

    hot = list(reversed(known[-hot_count:]))
    if mode == "all":
        hot_set = set(hot)
        return RevalidationPlan(hot, [
            month for month in reversed(known) if month not in hot_set
        ])

    recent = known[-window:]
    hot = list(reversed(recent[-hot_count:]))
    hot_set = set(hot)
    month_state = state.get("months", {}) if isinstance(state, dict) else {}

    def attempt_order(month):
        details = month_state.get(month, {})
        attempted = details.get("lastAttemptAt", "") if isinstance(details, dict) else ""
        return attempted, month

    warm_pool = [month for month in recent if month not in hot_set]
    warm = sorted(warm_pool, key=attempt_order)[:warm_count]
    return RevalidationPlan(hot, warm)


def _semantic_map(entries):
    return {
        (entry["table"], entry["category"], entry["area"]): entry["status"]
        for entry in entries
    }


def semantic_changes(old_entries, new_entries):
    """Cell-level changes, ignoring HTML, row order, month, and provenance metadata."""
    old = _semantic_map(old_entries)
    new = _semantic_map(new_entries)
    changes = []
    for key in sorted(set(old) | set(new)):
        before, after = old.get(key), new.get(key)
        if before == after:
            continue
        kind = "added" if key not in old else "removed" if key not in new else "changed"
        changes.append((kind, key, before, after))
    return changes


def semantic_hash(entries):
    stable = [
        [*key, status]
        for key, status in sorted(_semantic_map(entries).items())
    ]
    return hashlib.sha256(
        json.dumps(stable, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _utc_timestamp(now):
    return (
        now.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def record_revalidation_attempt(
        state, month_key, now, disposition, semantic_hash=None):
    state.setdefault("version", 1)
    months = state.setdefault("months", {})
    details = months.setdefault(month_key, {})
    timestamp = _utc_timestamp(now)
    details["lastAttemptAt"] = timestamp
    details["lastStatus"] = disposition
    if disposition == "refreshed":
        details["lastCheckedAt"] = timestamp
        if semantic_hash is not None:
            details["semanticHash"] = semantic_hash


def _load_revalidation_state(path):
    empty = {"version": 1, "months": {}}
    if path is None or not path.exists():
        return empty
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        print(f"  ! ignoring unreadable revalidation state {path}: {error}",
              file=sys.stderr)
        return empty
    if not isinstance(state, dict) or not isinstance(state.get("months", {}), dict):
        print(f"  ! ignoring malformed revalidation state {path}", file=sys.stderr)
        return empty
    state.setdefault("version", 1)
    state.setdefault("months", {})
    return state


def _write_text_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _group_entries_by_month(rows, requested_months):
    requested = set(requested_months)
    grouped = {}
    for row in rows:
        parsed = _month_tuple(row.get("bulletinMonth")) if isinstance(row, dict) else None
        if parsed in requested:
            grouped.setdefault(parsed, []).append(row)
    return grouped


def _format_semantic_changes(month_key, changes):
    lines = []
    for kind, (table, category, area), before, after in changes:
        lines.append(
            f"{month_key} {kind} {table}/{category}/{area}: "
            f"{before if before is not None else '∅'} → "
            f"{after if after is not None else '∅'}"
        )
    return lines


# ------------------------------------------------------------------ self-test

SELF_TEST_HTML = """
<p>are authorized for issuance only for applicants whose priority date is earlier than the
final action date listed below.</p>
<table>
<tr><td>Employment- based</td><td>All Chargeability Areas Except Those Listed</td>
<td>CHINA- mainland born</td><td>INDIA</td><td>MEXICO</td><td>PHILIPPINES</td></tr>
<tr><td>1st</td><td>C</td><td>01SEP22</td><td>01MAR21</td><td>C</td><td>C</td></tr>
<tr><td>2nd</td><td>15JAN23</td><td>01FEB20</td><td>15APR12</td><td>15JAN23</td><td>15JAN23</td></tr>
<tr><td>Other Workers</td><td>08OCT20</td><td>01JAN17</td><td>22AUG12</td><td>08OCT20</td><td>01MAY20</td></tr>
<tr><td>5th Non-Regional Center (C5 and T5)</td><td>C</td><td>15DEC15</td><td>01DEC20</td><td>C</td><td>C</td></tr>
<tr><td>5th Regional Center (I5 and R5)</td><td>C</td><td>08JAN16</td><td>08JAN20</td><td>C</td><td>C</td></tr>
</table>
<p>may be used (in lieu of the chart in paragraph 5.A.) this month for filing applications.</p>
<table>
<tr><td>Employment- based</td><td>All Chargeability Areas Except Those Listed</td>
<td>CHINA- mainland born</td><td>INDIA</td><td>MEXICO</td><td>PHILIPPINES</td></tr>
<tr><td>2nd</td><td>01AUG23</td><td>01JUN20</td><td>01JAN13</td><td>01AUG23</td><td>01AUG23</td></tr>
</table>
"""

# Pre-Oct-2015 format: "cut-off date" wording, no Dates-for-Filing table, and the older
# single EB-5 label. Must still classify as Final Action and resolve EB-5.
SELF_TEST_HTML_LEGACY = """
<p>Numbers are available only for applicants whose priority date is earlier than the
cut-off date listed below.</p>
<table>
<tr><td>Family- Sponsored</td><td>All Chargeability Areas Except Those Listed</td>
<td>CHINA- mainland born</td><td>INDIA</td><td>MEXICO</td><td>PHILIPPINES</td></tr>
<tr><td>1st</td><td>01JAN06</td><td>01JAN06</td><td>01JAN06</td><td>15JUL93</td><td>01MAR97</td></tr>
<tr><td>2A</td><td>01MAY10</td><td>01MAY10</td><td>01MAY10</td><td>15APR10</td><td>01MAY10</td></tr>
<tr><td>2B</td><td>01OCT03</td><td>01OCT03</td><td>01OCT03</td><td>15JAN93</td><td>01JUN99</td></tr>
<tr><td>3rd</td><td>08JUL01</td><td>08JUL01</td><td>08JUL01</td><td>01MAY93</td><td>08JUL92</td></tr>
<tr><td>4th</td><td>01JAN01</td><td>01JAN01</td><td>15NOV00</td><td>15SEP96</td><td>01FEB89</td></tr>
</table>
<p>Numbers are available only for applicants whose priority date is earlier than the
cut-off date listed below.</p>
<table>
<tr><td>Employment- Based</td><td>All Chargeability Areas Except Those Listed</td>
<td>CHINA - mainland born</td><td>INDIA</td><td>MEXICO</td><td>PHILIPPINES</td></tr>
<tr><td>1st</td><td>C</td><td>C</td><td>C</td><td>C</td><td>C</td></tr>
<tr><td>3rd</td><td>01OCT08</td><td>01OCT08</td><td>22SEP03</td><td>01OCT08</td><td>01OCT08</td></tr>
<tr><td>Other Workers</td><td>01OCT08</td><td>22JUL03</td><td>22SEP03</td><td>01OCT08</td><td>01OCT08</td></tr>
<tr><td>5th Targeted Employment Areas/ Regional Centers and Pilot Programs</td>
<td>C</td><td>C</td><td>C</td><td>C</td><td>C</td></tr>
</table>
"""

# Pre-2004 format: empty table header cell, the section label ("Family"/"Employment- Based")
# sits in its own sub-row, and China is not yet a separate column.
SELF_TEST_HTML_PRE2004 = """
<p>applicants whose priority date is earlier than the cut-off date listed below.</p>
<table>
<tr><td></td><td>All Chargeability Areas Except Those Listed</td><td>INDIA</td>
<td>MEXICO</td><td>PHILIPPINES</td></tr>
<tr><td>Family</td><td></td><td></td><td></td><td></td></tr>
<tr><td>1st</td><td>15JAN99</td><td>15JAN99</td><td>01APR94</td><td>01MAY90</td></tr>
<tr><td>2A</td><td>01MAR97</td><td>01MAR97</td><td>01FEB97</td><td>01MAR97</td></tr>
<tr><td>4th</td><td>01JAN91</td><td>22NOV89</td><td>01JAN91</td><td>01FEB80</td></tr>
</table>
<table>
<tr><td></td><td>All Chargeability Areas Except Those Listed</td><td>INDIA</td>
<td>MEXICO</td><td>PHILIPPINES</td></tr>
<tr><td>Employment- Based</td><td></td><td></td><td></td><td></td></tr>
<tr><td>1st</td><td>C</td><td>C</td><td>C</td><td>C</td></tr>
<tr><td>3rd</td><td>01OCT01</td><td>01MAY00</td><td>01OCT01</td><td>01OCT01</td></tr>
</table>
"""


def self_test():
    entries = parse_bulletin(SELF_TEST_HTML, "2024-06")
    by_key = {(e["table"], e["category"], e["area"]): e["status"] for e in entries}
    checks = {
        ("finalAction", "EB1", "worldwide"): "C",
        ("finalAction", "EB1", "china"): "2022-09-01",
        ("finalAction", "EB2", "india"): "2012-04-15",
        ("finalAction", "EB5", "china"): "2015-12-15",
        ("finalAction", "EB5", "worldwide"): "C",
        ("datesForFiling", "EB2", "india"): "2013-01-01",
    }
    failures = []

    def expect(condition, message):
        if not condition:
            failures.append(message)

    for key, expected in checks.items():
        actual = by_key.get(key)
        if actual != expected:
            failures.append(f"{key}: expected {expected}, got {actual}")
    # "Other Workers" resolves to its own EW category and is never folded into EB3.
    # The fixture has no "3rd" row, so any EB3 entry would mean the sub-line leaked.
    if any(e["category"] == "EB3" for e in entries):
        failures.append("Other Workers leaked into EB3")
    if by_key.get(("finalAction", "EW", "india")) != "2012-08-22":
        failures.append(f"Other Workers -> EW india: {by_key.get(('finalAction','EW','india'))}")

    # Every row label the 2001-2026 archive actually contains, resolved. The set-asides
    # alone ship in twelve spellings across two eras and both tables.
    for raw, want in (
            ("Other Workers", "EW"), ("Other Worker", "EW"), ("Other Workers*", "EW"),
            ("Certain Religious Workers", "SR"),
            ("5th Set Aside: Rural (20%)", "EB5R"),
            ("5th Set Aside: (Rural - 20%)", "EB5R"),
            ("5th Set Aside: Rural (20%, including NR, RR)", "EB5R"),
            ("5th Set Aside: (Rural: NR, RR - 20%)", "EB5R"),
            ("5th Set Aside: High Unemployment (10%)", "EB5H"),
            ("5th Set Aside: (High Unemployment - 10%)", "EB5H"),
            ("5th Set Aside: High Unemployment (10%, including NH, RH)", "EB5H"),
            ("5th Set Aside: (High Unemployment: NH, RH - 10%)", "EB5H"),
            ("5th Set Aside: Infrastructure (2%)", "EB5I"),
            ("5th Set Aside: (Infrastructure - 2%)", "EB5I"),
            ("5th Set Aside: Infrastructure (2%, including RI)", "EB5I"),
            ("5th Set Aside: (Infrastructure: RI - 2%)", "EB5I"),
            ("5th", "EB5"), ("5th Unreserved", "EB5"),
            ("5th Non-Regional Center (C5 and T5)", "EB5"),
            ("5th Targeted Employment Areas/ Regional Centers and Pilot Programs", "EB5"),
            # An unknown future carve-out must be skipped, never mistaken for unreserved.
            ("5th Set Aside: Something New (5%)", None),
    ):
        got = resolve_category(normalize(raw), "employment")
        if got != want:
            failures.append(f"label {raw!r} -> {got}, want {want}")
    if parse_cutoff_date("22MAR05") != "2005-03-22":
        failures.append("date parse 22MAR05")
    if parse_cutoff_date("01DEC99") != "1999-12-01":
        failures.append("century rollover 01DEC99")
    if parse_cutoff_date("2OCT91") != "1991-10-02":
        failures.append("single-digit day typo 2OCT91")
    if fiscal_year_dir(2023, 10) != 2024 or fiscal_year_dir(2024, 6) != 2024:
        failures.append("fiscal year dir")

    # Chargeability columns: full names, two-letter abbreviations (2005-2006), and the
    # worldwide column must not collide with the "ch" in "Chargeability".
    expect(resolve_area("All Chargeability Areas Except Those Listed") == "worldwide",
           "worldwide column")
    expect(resolve_area("CHINA-mainland born") == "china", "full China column")
    expect(resolve_area("CH") == "china" and resolve_area("IN") == "india", "abbrev CH/IN")
    expect(resolve_area("ME") == "mexico" and resolve_area("PH") == "philippines", "abbrev ME/PH")
    expect(resolve_area("Employment- based") is None, "non-area header not matched")

    # Legacy (pre-2015) format: cut-off wording defaults to Final Action; EB-5 resolves.
    legacy = parse_bulletin(SELF_TEST_HTML_LEGACY, "2013-06")
    legacy_by_key = {(e["table"], e["category"], e["area"]): e["status"] for e in legacy}
    expect(legacy_by_key.get(("finalAction", "EB3", "india")) == "2003-09-22",
           "legacy EB3 india final action")
    expect(legacy_by_key.get(("finalAction", "EB1", "worldwide")) == "C",
           "legacy EB1 employment resolved")
    expect(legacy_by_key.get(("finalAction", "EB5", "worldwide")) == "C",
           "legacy EB5 (Targeted Employment Areas) resolved")
    expect(all(e["table"] == "finalAction" for e in legacy),
           "legacy tables default to Final Action")
    expect(not any(e["category"] == "EB3" and e["status"] == "2003-07-22" for e in legacy),
           "legacy Other Workers must not leak into EB3")
    expect(legacy_by_key.get(("finalAction", "EW", "china")) == "2003-07-22",
           "legacy Other Workers resolved to EW")
    # Section-scoped resolution: legacy family "1st/2A/2B/3rd/4th" must become F-categories,
    # and must not shadow the employment ordinals of the same name.
    expect(legacy_by_key.get(("finalAction", "F1", "india")) == "2006-01-01",
           "legacy family 1st -> F1")
    expect(legacy_by_key.get(("finalAction", "F2A", "mexico")) == "2010-04-15",
           "legacy family 2A -> F2A")
    expect(legacy_by_key.get(("finalAction", "F2B", "worldwide")) == "2003-10-01",
           "legacy family 2B -> F2B")
    expect(legacy_by_key.get(("finalAction", "F4", "philippines")) == "1989-02-01",
           "legacy family 4th -> F4")
    expect(legacy_by_key.get(("finalAction", "EB1", "china")) == "C",
           "employment 1st still EB1 despite family 1st present")

    # Pre-2004 format: empty header cell, section label in a sub-row, no China column.
    pre = parse_bulletin(SELF_TEST_HTML_PRE2004, "2002-06")
    pre_by_key = {(e["table"], e["category"], e["area"]): e["status"] for e in pre}
    expect(pre_by_key.get(("finalAction", "F1", "worldwide")) == "1999-01-15",
           "pre-2004 family 1st -> F1 (label in sub-row)")
    expect(pre_by_key.get(("finalAction", "EB3", "india")) == "2000-05-01",
           "pre-2004 employment 3rd -> EB3")
    expect(pre_by_key.get(("finalAction", "EB1", "worldwide")) == "C",
           "pre-2004 employment 1st -> EB1")
    expect(all(e["area"] != "china" for e in pre),
           "pre-2004 has no China column, so no china entries")
    expect(any(e["category"] == "F4" for e in pre), "pre-2004 family 4th -> F4")

    if failures:
        print("SELF-TEST FAILED:")
        for line in failures:
            print("  -", line)
        return 1
    print(f"SELF-TEST PASSED ({len(entries)} entries parsed from fixture)")
    return 0


# ------------------------------------------------------------------------ main

def main():
    parser = argparse.ArgumentParser(description="Fetch and parse the U.S. Visa Bulletin.")
    parser.add_argument("--start", type=parse_month_arg, help="YYYY-MM inclusive")
    parser.add_argument("--end", type=parse_month_arg, help="YYYY-MM inclusive")
    parser.add_argument("--out", type=Path, help="Output JSON path")
    parser.add_argument("--cache-dir", type=Path, help="Directory to cache raw HTML pages")
    parser.add_argument(
        "--incremental", action="store_true",
        help="Reuse published JSON when HTML is absent, except for selected audits")
    parser.add_argument("--parse-file", type=Path, help="Parse a local HTML file instead of fetching")
    parser.add_argument("--month", help="YYYY-MM for --parse-file")
    parser.add_argument("--delay", type=float, default=1.5, help="Seconds between fetches")
    parser.add_argument(
        "--revalidate", choices=("none", "weekly", "all"), default="none",
        help="Non-destructively refresh weekly hot/rolling months or all published months")
    parser.add_argument(
        "--revalidation-report", type=Path,
        help="Append a Markdown summary of semantic revalidation results")
    parser.add_argument(
        "--check-budget", action="store_true",
        help="Check ScraperAPI monthly usage without scraping or disclosing account data")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        return self_test()

    if args.check_budget:
        proxy = ScraperAPIFallback.from_environment()
        if not proxy.api_key or not proxy.remaining:
            print("ScraperAPI is not configured or is disabled; skipping budget check")
            return 0
        if not proxy.check_budget():
            return 1
        scraperapi_budget.active_reservations(
            scraperapi_budget.LEDGER.read_text(), int(time.time()))
        print(f"ScraperAPI account check OK; reservation ledger valid; "
              f"monthly cap {SCRAPERAPI_MONTHLY_CAP} credits")
        return 0

    if args.parse_file:
        raw = args.parse_file.read_text(encoding="utf-8", errors="replace")
        month_key = args.month or "0000-00"
        entries = parse_bulletin(raw, month_key)
        text = json.dumps(entries, indent=0)
        if args.out:
            args.out.write_text(text)
        print(f"{len(entries)} entries from {args.parse_file}")
        return 0

    if not (args.start and args.end and args.out):
        parser.error("provide --start, --end and --out (or --parse-file / --self-test)")

    cache_dir = args.cache_dir
    if cache_dir:
        cache_dir.mkdir(parents=True, exist_ok=True)

    months = list(month_range(args.start, args.end))
    baseline_rows = []
    if args.out.exists():
        baseline_rows = json.loads(args.out.read_text(encoding="utf-8"))
        if not isinstance(baseline_rows, list):
            raise ValueError(f"{args.out}: expected a JSON array")
    entries_by_month = _group_entries_by_month(baseline_rows, months)

    state_path = cache_dir / ".revalidation-state.json" if cache_dir else None
    if args.revalidate == "none":
        state = {"version": 1, "months": {}}
        plan = RevalidationPlan([], [])
    else:
        state = _load_revalidation_state(state_path)
        known_months = published_month_keys(
            baseline_rows, cache_dir, args.start, args.end)
        plan = select_revalidation_months(known_months, state, args.revalidate)
    hot_months, warm_months = set(plan.hot), set(plan.warm)
    revalidation_months = hot_months | warm_months
    revalidation_outcomes = []
    semantic_change_lines = []
    archive_change_lines = []
    now = datetime.now(timezone.utc)

    if args.revalidate != "none":
        print(
            f"Revalidation {args.revalidate}: hot={plan.hot or 'none'}, "
            f"warm={plan.warm or 'none'}"
        )
        archive_links, archive_source = fetch_archive_links()
        if archive_links is None:
            archive_state = state.setdefault("archiveIndex", {})
            archive_state["lastAttemptAt"] = _utc_timestamp(now)
            archive_state["lastStatus"] = "unavailable"
            revalidation_outcomes.append(
                "archive index unavailable; retained previous link baseline")
        else:
            additions, missing, initialized = update_archive_index_state(
                state, archive_links, now)
            if initialized:
                revalidation_outcomes.append(
                    f"archive index baseline initialized ({len(archive_links)} links)")
                noteworthy_links = [
                    item for item in archive_links
                    if archive_link_requires_attention(item)
                ]
            elif additions:
                revalidation_outcomes.append(
                    f"archive index added or relabeled {len(additions)} link(s)")
                noteworthy_links = additions
            else:
                revalidation_outcomes.append(
                    f"archive index unchanged ({len(archive_links)} links)")
                noteworthy_links = []
            if missing:
                detail = (
                    f"archive index response omitted {len(missing)} previously seen "
                    "link(s); retained the cumulative baseline"
                )
                revalidation_outcomes.append(detail)
                print(
                    "::warning title=Visa Bulletin archive index incomplete::"
                    + _github_command_escape(detail)
                )
            for item in noteworthy_links:
                requires_attention = archive_link_requires_attention(item)
                marker = " ⚠️ update/revision" if requires_attention else ""
                line = (
                    f"[{item['label']}](https://{PRIMARY_HOST}{item['path']})"
                    f"{marker}"
                )
                archive_change_lines.append(line)
                print(f"  ↪ archive link {line}")
                if requires_attention:
                    _emit_archive_warning(item)
            print(f"  ↪ archive index via {archive_source}", file=sys.stderr)

    scraperapi = ScraperAPIFallback.from_environment()
    available = 0
    # A speculative next-month request can trip the proxy circuit breaker. Give
    # overdue bulletins first use of the budget, then future months, then audits.
    def priority(period):
        if period in entries_by_month:
            return 2
        return 0 if period <= (now.year, now.month) else 1

    for year, month in sorted(reversed(months), key=priority):
        month_tuple = (year, month)
        month_key = _month_key(month_tuple)
        cache_file = cache_dir / f"{month_key}.html" if cache_dir else None
        cached = bool(cache_file and cache_file.exists())

        # A recovered PDF has JSON but no original HTML. Don't refetch that month
        # every day (or the entire archive after a cold Actions cache restore).
        if (args.incremental and month_tuple in entries_by_month and not cached
                and month_key not in revalidation_months):
            available += 1
            continue

        if month_key in revalidation_months:
            # The workflow deliberately saves cache/state before later datasets run. If
            # that run subsequently fails before committing JSON, the next audit can
            # have a valid cached baseline but no corresponding dataset rows. Restore
            # those rows before comparing a fresh candidate so the schema guard remains
            # effective and the cache-backed month is not omitted from output.
            if month_tuple not in entries_by_month and cached:
                cached_raw = cache_file.read_text(
                    encoding="utf-8", errors="replace")
                if _validation_failure(cached_raw, month_key) is None:
                    cached_entries = parse_bulletin(cached_raw, month_key)
                    if cached_entries:
                        entries_by_month[month_tuple] = cached_entries

            result = fetch_page_result(
                year, month, cache_dir, scraperapi=scraperapi,
                force_refresh=True,
                # Only the two newest published months may share the paid safety net.
                allow_scraperapi=month_key in hot_months,
                # The candidate is cached only after the semantic/schema check below.
                cache_fresh=False,
            )
            raw = result.body
            record_revalidation_attempt(
                state, month_key, now,
                "candidate" if result.disposition == "refreshed" else result.disposition,
                semantic_hash=None)

            if result.disposition == "refreshed":
                fresh_entries = parse_bulletin(raw, month_key)
                old_entries = entries_by_month.get(month_tuple, [])
                changes = semantic_changes(old_entries, fresh_entries)
                old_keys = set(_semantic_map(old_entries))
                fresh_keys = set(_semantic_map(fresh_entries))

                # A published month's cell schema should not silently change during an
                # unattended correction check. Status-only changes are safe to apply;
                # added/removed cells require a parser/source review.
                if old_entries and old_keys != fresh_keys:
                    record_revalidation_attempt(
                        state, month_key, now, "schema_mismatch", semantic_hash=None)
                    detail = (
                        f"{month_key}: rejected schema change "
                        f"({len(old_keys)} → {len(fresh_keys)} cells)"
                    )
                    print(f"  ! {detail}", file=sys.stderr)
                    revalidation_outcomes.append(detail)
                else:
                    if cache_file:
                        write_cache_page_atomic(cache_file, raw)
                    # Preserve the existing array order when the normalized cells are
                    # identical. The accepted HTML may have reordered tables/columns,
                    # and the next ordinary cache read must not create a JSON-only diff.
                    if changes or not old_entries:
                        entries_by_month[month_tuple] = fresh_entries
                    digest = semantic_hash(fresh_entries)
                    record_revalidation_attempt(
                        state, month_key, now, "refreshed", semantic_hash=digest)
                    if changes:
                        lines = _format_semantic_changes(month_key, changes)
                        semantic_change_lines.extend(lines)
                        print(f"  ↪ {month_key}: {len(changes)} semantic correction(s)")
                        for line in lines:
                            print(f"    {line}")
                        revalidation_outcomes.append(
                            f"{month_key}: accepted {len(changes)} semantic correction(s)")
                    else:
                        revalidation_outcomes.append(f"{month_key}: unchanged")
            else:
                # Stale HTML or baseline JSON remains authoritative for this run.
                if raw is not None and month_tuple not in entries_by_month:
                    stale_entries = parse_bulletin(raw, month_key)
                    if stale_entries:
                        entries_by_month[month_tuple] = stale_entries
                revalidation_outcomes.append(
                    f"{month_key}: retained previous data ({result.disposition})")
        else:
            old_entries = entries_by_month.get(month_tuple, [])
            if old_entries:
                # Existing JSON with a cache hole is recovery, not publication or
                # correction revalidation. Defer cache replacement until the candidate
                # matches both the baseline schema and semantic values. Status changes
                # are intentionally left for a selected, reported audit.
                result = fetch_page_result(
                    year, month, cache_dir, scraperapi=scraperapi,
                    allow_scraperapi=False, cache_fresh=False)
                raw = result.body
                if raw is not None:
                    entries = parse_bulletin(raw, month_key)
                    old_keys = set(_semantic_map(old_entries))
                    fresh_keys = set(_semantic_map(entries))
                    changes = semantic_changes(old_entries, entries)
                    if old_keys != fresh_keys:
                        detail = (
                            f"{month_key}: cache recovery rejected schema change "
                            f"({len(old_keys)} → {len(fresh_keys)} cells)"
                        )
                        print(f"  ! {detail}", file=sys.stderr)
                        print(
                            "::warning title=Visa Bulletin cache recovery deferred::"
                            + _github_command_escape(detail)
                        )
                    elif result.disposition == "refreshed" and changes:
                        detail = (
                            f"{month_key}: cache recovery found {len(changes)} "
                            "semantic change(s); deferred to scheduled revalidation"
                        )
                        print(f"  ! {detail}", file=sys.stderr)
                        print(
                            "::warning title=Visa Bulletin correction pending::"
                            + _github_command_escape(detail)
                        )
                    else:
                        if result.disposition == "refreshed" and cache_file:
                            write_cache_page_atomic(cache_file, raw)
                        # A valid cache can be ahead of JSON when a prior revalidation's
                        # cache save succeeded but a later workflow step failed.
                        if changes:
                            entries_by_month[month_tuple] = entries
            else:
                # With no prior rows, this is a genuinely new month. The downloader's
                # full modern-schema validation is the publication guard.
                result = fetch_page_result(
                    year, month, cache_dir, scraperapi=scraperapi,
                    missing_month=True, allow_scraperapi=month_key <= expected_month(now))
                entries = result.entries
                if result.body is not None:
                    entries = parse_bulletin(result.body, month_key)
                if entries:
                    entries_by_month[month_tuple] = entries

        if (month_key in revalidation_months or not cached) and args.delay:
            time.sleep(args.delay)

        entries = entries_by_month.get(month_tuple, [])
        if entries:
            available += 1
            print(f"  {year}-{month:02d}: {len(entries)} entries")
        else:
            print(f"  {year}-{month:02d}: unavailable; no previous rows",
                  file=sys.stderr)

    all_entries = [
        entry
        for year, month in months
        for entry in entries_by_month.get((year, month), [])
    ]
    _write_text_atomic(args.out, json.dumps(all_entries, indent=0))
    if state_path and args.revalidate != "none":
        _write_text_atomic(state_path, json.dumps(state, indent=2, sort_keys=True))

    if args.revalidation_report and args.revalidate != "none":
        report = [
            "",
            "## Visa Bulletin revalidation",
            "",
            f"- Mode: `{args.revalidate}`",
            f"- Hot months: {', '.join(plan.hot) if plan.hot else 'none'}",
            f"- Rolling/history months: {', '.join(plan.warm) if plan.warm else 'none'}",
            "",
        ]
        report.extend(f"- {outcome}" for outcome in revalidation_outcomes)
        if semantic_change_lines:
            report.extend(["", "### Cell changes", ""])
            report.extend(f"- {line}" for line in semantic_change_lines)
        if archive_change_lines:
            report.extend(["", "### Archive links requiring attention", ""])
            report.extend(f"- {line}" for line in archive_change_lines)
        args.revalidation_report.parent.mkdir(parents=True, exist_ok=True)
        with args.revalidation_report.open("a", encoding="utf-8") as summary:
            summary.write("\n".join(report) + "\n")

    print(f"ScraperAPI: {scraperapi.attempts} scrape attempts, "
          f"{scraperapi.reserved} credits reserved this run "
          f"(monthly cap {SCRAPERAPI_MONTHLY_CAP})")
    print(f"\nWrote {len(all_entries)} entries from {available}/{len(months)} months "
          f"to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
