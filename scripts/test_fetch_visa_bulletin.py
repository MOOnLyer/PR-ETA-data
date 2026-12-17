#!/usr/bin/env python3
"""Network-routing regression tests for fetch_visa_bulletin.py."""

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import fetch_visa_bulletin as bulletin


class FakeResponse:
    def __init__(self, body, status=200):
        self.body = body.encode("utf-8")
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.body


def http_error(request, code):
    return urllib.error.HTTPError(
        request.full_url, code, f"HTTP {code}", {}, io.BytesIO(b"error"))


def valid_bulletin_html(year, month, areas=None):
    """A complete page fixture that satisfies the downloader's integrity checks."""
    name = bulletin.MONTH_NAMES[month - 1].title()
    areas = areas or [
        "All Chargeability Areas Except Those Listed",
        "CHINA-mainland born",
        "INDIA",
        "MEXICO",
        "PHILIPPINES",
    ]

    def table(identity, section, labels):
        area_headers = "".join(f"<td>{area}</td>" for area in areas)
        values = "".join("<td>C</td>" for _area in areas)
        rows = "".join(
            f"<tr><td>{label}</td>{values}</tr>" for label in labels)
        return (
            f"<table id=\"{identity}\">"
            f"<tr><td>{section}</td>{area_headers}</tr>"
            f"{rows}</table>"
        )

    family_labels = ["F1", "F2A", "F2B", "F3", "F4"]
    employment_labels = ["1st", "2nd", "3rd", "Other Workers", "4th",
                         "Certain Religious Workers", "5th Unreserved"]
    if (year, month) >= (2022, 5):
        employment_labels.extend(["5th Set Aside: Rural", "5th Set Aside: High Unemployment",
                                  "5th Set Aside: Infrastructure"])
    parts = [
        f"<html><head><title>Visa Bulletin For {name} {year}</title></head><body>",
        "<p>final action date</p>",
        table("family-final", "Family-Sponsored", family_labels),
        "<p>final action date</p>",
        table("employment-final", "Employment-Based", employment_labels),
    ]
    if (year, month) >= (2015, 10):
        parts.extend([
            "<p>dates for filing</p>",
            table("family-filing", "Family-Sponsored", family_labels),
            "<p>dates for filing</p>",
            table("employment-filing", "Employment-Based", employment_labels),
        ])
    parts.append("</body></html>")
    return "".join(parts)


class FetchPageTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        for mock in (patch.object(bulletin, "_scraperapi_usage", return_value=0),
                     patch.object(bulletin.scraperapi_budget, "reserve", return_value=True),
                     patch.object(bulletin.time, "sleep")):
            mock.start()
            self.addCleanup(mock.stop)

    def _record(self, request, timeout):
        self.calls.append((request, timeout))
        return urllib.parse.urlsplit(request.full_url)

    def _fetch(self, year, month, cache_dir=None, retries=3, scraperapi=None):
        with redirect_stderr(io.StringIO()):
            return bulletin.fetch_page(
                year, month, cache_dir, retries=retries, scraperapi=scraperapi)

    def test_primary_403_uses_official_fallback_without_retrying(self):
        expected = valid_bulletin_html(2026, 8)

        def open_url(request, timeout):
            parsed = self._record(request, timeout)
            if parsed.hostname == "travel.state.gov":
                raise http_error(request, 403)
            if parsed.hostname == "childabduction.state.gov":
                return FakeResponse(expected)
            self.fail(f"unexpected host: {parsed.hostname}")

        with patch.object(bulletin.urllib.request, "urlopen", side_effect=open_url):
            body = self._fetch(2026, 8)

        self.assertEqual(body, expected)
        self.assertEqual(
            [urllib.parse.urlsplit(call[0].full_url).hostname for call in self.calls],
            ["travel.state.gov", "childabduction.state.gov"])

    def test_primary_404_advances_slug_without_paid_fallback(self):
        expected = valid_bulletin_html(2012, 10)

        def open_url(request, timeout):
            parsed = self._record(request, timeout)
            if "visa-bulletin-for-" in parsed.path:
                raise http_error(request, 404)
            if parsed.hostname == "travel.state.gov":
                return FakeResponse(expected)
            self.fail(f"unexpected request: {request.full_url}")

        with patch.dict(os.environ, {"SCRAPERAPI_KEY": "top-secret"}):
            with patch.object(bulletin.urllib.request, "urlopen", side_effect=open_url):
                body = self._fetch(2012, 10)

        self.assertEqual(body, expected)
        self.assertEqual(
            [urllib.parse.urlsplit(call[0].full_url).hostname for call in self.calls],
            ["travel.state.gov", "travel.state.gov"])

    def test_scraperapi_is_last_resort_and_key_is_only_in_header(self):
        api_key = "top-secret"
        expected = valid_bulletin_html(2026, 8)

        def open_url(request, timeout):
            parsed = self._record(request, timeout)
            if parsed.hostname in {"travel.state.gov", "childabduction.state.gov"}:
                raise http_error(request, 403)
            if parsed.hostname == "api.scraperapi.com":
                return FakeResponse(expected)
            self.fail(f"unexpected host: {parsed.hostname}")

        with patch.dict(os.environ, {"SCRAPERAPI_KEY": api_key}):
            with patch.object(bulletin.urllib.request, "urlopen", side_effect=open_url):
                body = self._fetch(2026, 8)

        self.assertEqual(body, expected)
        self.assertEqual(
            [urllib.parse.urlsplit(call[0].full_url).hostname for call in self.calls],
            ["travel.state.gov", "childabduction.state.gov",
             "travel.state.gov", "childabduction.state.gov", "api.scraperapi.com"])
        proxy_request, proxy_timeout = self.calls[-1]
        proxy_query = urllib.parse.parse_qs(
            urllib.parse.urlsplit(proxy_request.full_url).query)
        proxy_headers = {key.lower(): value for key, value in proxy_request.header_items()}
        self.assertEqual(proxy_query["url"], [bulletin.bulletin_urls(2026, 8)[0]])
        self.assertNotIn("api_key", proxy_query)
        self.assertNotIn(api_key, proxy_request.full_url)
        self.assertEqual(proxy_headers["x-sapi-api_key"], api_key)
        self.assertNotIn(api_key, proxy_request.headers.values())  # not forwarded on redirect
        self.assertNotIn("x-sapi-premium", proxy_headers)
        self.assertEqual(proxy_headers["x-sapi-max_cost"], "10")
        self.assertEqual(proxy_timeout, 75)

    def test_scraperapi_refuses_non_state_targets(self):
        with self.assertRaisesRegex(ValueError, "refusing to proxy non-State URL"):
            bulletin._download_via_scraperapi(
                "https://example.com/private", "top-secret")

    def test_pdf_then_standard_then_premium_on_invalid_standard_html(self):
        order = []
        expected = valid_bulletin_html(2026, 12)

        def open_url(request, timeout):
            parsed = self._record(request, timeout)
            if parsed.hostname in bulletin.OFFICIAL_HOSTS:
                order.append(parsed.hostname)
                raise http_error(request, 403)
            headers = dict((k.lower(), v) for k, v in request.header_items())
            order.append(headers["x-sapi-max_cost"])
            self.assertNotIn("x-sapi-render", headers)
            if headers.get("x-sapi-premium") == "true":
                return FakeResponse(expected)
            return FakeResponse(valid_bulletin_html(2026, 11))

        def missing_pdf(year, month):
            order.append("AILA")
            return []

        proxy = bulletin.ScraperAPIFallback("test")
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(bulletin, "fetch_missing_pdf", side_effect=missing_pdf), \
                patch.object(bulletin.urllib.request, "urlopen", side_effect=open_url), \
                redirect_stderr(io.StringIO()):
            result = bulletin.fetch_page_result(
                2026, 12, Path(directory), scraperapi=proxy, missing_month=True)
            self.assertEqual((Path(directory) / "2026-12.html").read_text(), expected)
        self.assertEqual(order, ["travel.state.gov", "childabduction.state.gov"] * 2
                         + ["AILA", "10", "20"])
        self.assertEqual(result.body, expected)
        self.assertEqual(proxy.reserved, 30)
        self.assertEqual(proxy.remaining, 2)

    def test_premium_not_used_for_a_known_missing_page_or_account_error(self):
        for status in (400, 401, 403, 404, 429):
            proxy = bulletin.ScraperAPIFallback("test")
            error = bulletin.DownloadResult(None, status, f"HTTP {status}")
            with self.subTest(status=status), patch.object(
                    bulletin, "_download_via_scraperapi", return_value=error) as download:
                url = bulletin.bulletin_urls(2026, 12)[0]
                self.assertIsNone(bulletin._fetch_proxied_page(url, proxy, "2026-12", None))
                download.assert_called_once_with(url, "test", premium=False)

    def test_proxy_is_not_used_when_official_fallback_says_404(self):
        def open_url(request, timeout):
            parsed = self._record(request, timeout)
            if parsed.hostname == "travel.state.gov":
                raise http_error(request, 403)
            if parsed.hostname == "childabduction.state.gov":
                raise http_error(request, 404)
            self.fail(f"paid fallback should not be called: {request.full_url}")

        with patch.dict(os.environ, {"SCRAPERAPI_KEY": "top-secret"}):
            with patch.object(bulletin.urllib.request, "urlopen", side_effect=open_url):
                body = self._fetch(2026, 9)

        self.assertIsNone(body)
        self.assertEqual(len(self.calls), 4)  # two slugs, one request per official host

    def test_missing_scraperapi_key_fails_gracefully_after_official_routes(self):
        def open_url(request, timeout):
            parsed = self._record(request, timeout)
            if parsed.hostname in {"travel.state.gov", "childabduction.state.gov"}:
                raise http_error(request, 403)
            self.fail(f"unconfigured paid fallback was called: {request.full_url}")

        with patch.dict(os.environ, {"SCRAPERAPI_KEY": ""}):
            with patch.object(bulletin.urllib.request, "urlopen", side_effect=open_url):
                body = self._fetch(2026, 8)

        self.assertIsNone(body)
        self.assertEqual(len(self.calls), 4)  # two slugs, one request per official host

    def test_non_403_outage_does_not_activate_paid_fallback(self):
        def open_url(request, timeout):
            parsed = self._record(request, timeout)
            if parsed.hostname in {"travel.state.gov", "childabduction.state.gov"}:
                raise urllib.error.URLError("temporary outage")
            self.fail(f"paid fallback should require a bot-block signal: {request.full_url}")

        with patch.dict(os.environ, {"SCRAPERAPI_KEY": "top-secret"}):
            with patch.object(bulletin.urllib.request, "urlopen", side_effect=open_url):
                body = self._fetch(2026, 8, retries=1)

        self.assertIsNone(body)
        self.assertEqual(len(self.calls), 4)

    def test_paid_fallback_has_a_shared_per_run_request_limit(self):
        fallback = bulletin.ScraperAPIFallback("top-secret", max_requests=1)

        def open_url(request, timeout):
            parsed = self._record(request, timeout)
            if parsed.hostname in {"travel.state.gov", "childabduction.state.gov"}:
                raise http_error(request, 403)
            if parsed.hostname == "api.scraperapi.com":
                raise http_error(request, 500)
            self.fail(f"unexpected host: {parsed.hostname}")

        with patch.object(bulletin.urllib.request, "urlopen", side_effect=open_url):
            body = self._fetch(2026, 8, retries=1, scraperapi=fallback)

        self.assertIsNone(body)
        self.assertEqual(fallback.remaining, 0)
        self.assertEqual(sum(
            urllib.parse.urlsplit(request.full_url).hostname == "api.scraperapi.com"
            for request, _timeout in self.calls), 1)

    def test_wrong_month_page_is_rejected_before_caching(self):
        wrong = valid_bulletin_html(2026, 7)
        expected = valid_bulletin_html(2026, 8)

        def open_url(request, timeout):
            parsed = self._record(request, timeout)
            if parsed.hostname == "travel.state.gov":
                return FakeResponse(wrong)
            if parsed.hostname == "childabduction.state.gov":
                return FakeResponse(expected)
            self.fail(f"unexpected host: {parsed.hostname}")

        with tempfile.TemporaryDirectory() as directory:
            cache_dir = Path(directory)
            with patch.object(bulletin.urllib.request, "urlopen", side_effect=open_url):
                body = self._fetch(2026, 8, cache_dir)
            cached = (cache_dir / "2026-08.html").read_text()

        self.assertEqual(body, expected)
        self.assertEqual(cached, expected)
        self.assertNotEqual(cached, wrong)

    def test_partial_page_is_rejected_before_caching(self):
        partial = (
            "<html><head><title>Visa Bulletin For August 2026</title></head><body>"
            + bulletin.SELF_TEST_HTML
            + "</body></html>"
        )
        expected = valid_bulletin_html(2026, 8)

        def open_url(request, timeout):
            parsed = self._record(request, timeout)
            if parsed.hostname == "travel.state.gov":
                return FakeResponse(partial)
            if parsed.hostname == "childabduction.state.gov":
                return FakeResponse(expected)
            self.fail(f"unexpected host: {parsed.hostname}")

        with tempfile.TemporaryDirectory() as directory:
            cache_dir = Path(directory)
            with patch.object(bulletin.urllib.request, "urlopen", side_effect=open_url):
                body = self._fetch(2026, 8, cache_dir)
            cached = (cache_dir / "2026-08.html").read_text()

        self.assertEqual(body, expected)
        self.assertEqual(cached, expected)
        self.assertNotEqual(cached, partial)

    def test_legacy_title_wording_is_accepted_from_cache(self):
        variants = ["Visa Bulletin October 2009", "October 2009 Visa Bulletin"]
        for index, title in enumerate(variants):
            with self.subTest(title=title):
                page = valid_bulletin_html(2009, 10).replace(
                    "Visa Bulletin For October 2009", title)
                with tempfile.TemporaryDirectory() as directory:
                    cache_dir = Path(directory)
                    (cache_dir / "2009-10.html").write_text(page)
                    with patch.object(
                            bulletin.urllib.request, "urlopen",
                            side_effect=AssertionError("valid cache should avoid network")):
                        body = self._fetch(2009, 10, cache_dir)
                self.assertEqual(body, page, f"variant {index}")

    def test_free_alternate_slug_succeeds_before_any_paid_attempt(self):
        challenge = "<html><title>Attention Required! | Cloudflare</title></html>"
        expected = valid_bulletin_html(2012, 10)

        def open_url(request, timeout):
            parsed = self._record(request, timeout)
            target_url = urllib.parse.parse_qs(parsed.query).get(
                "url", [request.full_url])[0]
            target_path = urllib.parse.urlsplit(target_url).path
            if "visa-bulletin-for-" in target_path:
                if parsed.hostname in {"travel.state.gov", "childabduction.state.gov"}:
                    raise http_error(request, 403)
                if parsed.hostname == "api.scraperapi.com":
                    return FakeResponse(challenge)
            if parsed.hostname == "travel.state.gov":
                raise http_error(request, 403)
            if parsed.hostname == "childabduction.state.gov":
                return FakeResponse(expected)
            self.fail(f"unexpected request: {request.full_url}")

        with tempfile.TemporaryDirectory() as directory:
            cache_dir = Path(directory)
            with patch.dict(os.environ, {"SCRAPERAPI_KEY": "top-secret"}):
                with patch.object(
                        bulletin.urllib.request, "urlopen", side_effect=open_url):
                    body = self._fetch(2012, 10, cache_dir)
            cached = (cache_dir / "2012-10.html").read_text()

        self.assertEqual(body, expected)
        self.assertEqual(cached, expected)
        self.assertNotIn(challenge, cached)
        self.assertFalse(any("api.scraperapi.com" in req.full_url for req, _ in self.calls))

    def test_proxy_failure_never_logs_or_urls_the_api_key(self):
        api_key = "never-log-this"

        def open_url(request, timeout):
            parsed = self._record(request, timeout)
            if parsed.hostname in {"travel.state.gov", "childabduction.state.gov"}:
                raise http_error(request, 403)
            if parsed.hostname == "api.scraperapi.com":
                raise http_error(request, 403)
            self.fail(f"unexpected host: {parsed.hostname}")

        stderr = io.StringIO()
        with patch.dict(os.environ, {"SCRAPERAPI_KEY": api_key}):
            with patch.object(bulletin.urllib.request, "urlopen", side_effect=open_url):
                with redirect_stderr(stderr):
                    body = bulletin.fetch_page(2026, 8, None, retries=3)

        self.assertIsNone(body)
        self.assertNotIn(api_key, stderr.getvalue())
        self.assertTrue(all(api_key not in request.full_url
                            for request, _timeout in self.calls))
        self.assertEqual(sum(
            urllib.parse.urlsplit(request.full_url).hostname == "api.scraperapi.com"
            for request, _timeout in self.calls), 1)

    def test_proxy_403_only_logs_recognized_reasons_not_response_text(self):
        for message, expected in [
            ("This request exceeds your max_cost.", "request exceeds max_cost"),
            ("You have exhausted the API Credits.", "credits exhausted"),
            ("unrecognized upstream error", "reason unknown"),
        ]:
            with self.subTest(reason=expected):
                response = io.BytesIO(f"{message} echoed-secret".encode())
                error = urllib.error.HTTPError(
                    bulletin.SCRAPERAPI_ENDPOINT, 403, "Forbidden", {}, response)
                with patch.object(bulletin.urllib.request, "urlopen", side_effect=error), \
                        redirect_stderr(io.StringIO()) as stderr:
                    result = bulletin._download_via_scraperapi(
                        bulletin.bulletin_urls(2026, 12)[0], "echoed-secret")
                self.assertEqual(result.status, 403)
                self.assertIn(expected, stderr.getvalue())
                self.assertNotIn("echoed-secret", stderr.getvalue())
                self.assertTrue(response.closed)

    def test_main_prioritizes_newest_fetch_but_writes_chronologically(self):
        fetched = []

        def fetch_page(year, month, _cache_dir, **_kwargs):
            fetched.append((year, month))
            return bulletin.PageFetchResult(valid_bulletin_html(year, month), "refreshed", "test")

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "bulletins.json"
            argv = [
                "fetch_visa_bulletin.py",
                "--start", "2026-07",
                "--end", "2026-08",
                "--out", str(output),
                "--delay", "0",
            ]
            with patch.object(sys, "argv", argv):
                with patch.object(bulletin, "fetch_page_result", side_effect=fetch_page):
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        result = bulletin.main()
            rows = json.loads(output.read_text())

        written_months = list(dict.fromkeys(row["bulletinMonth"] for row in rows))
        self.assertEqual(result, 0)
        self.assertEqual(fetched, [(2026, 8), (2026, 7)])
        self.assertEqual(written_months, ["2026-07", "2026-08"])


class CreditBudgetTests(unittest.TestCase):
    url = bulletin.bulletin_urls(2026, 12)[0]

    def setUp(self):
        reservation = patch.object(bulletin.scraperapi_budget, "reserve", return_value=True)
        self.reserve = reservation.start()
        self.addCleanup(reservation.stop)
        pause = patch.object(bulletin.time, "sleep")
        self.pause = pause.start()
        self.addCleanup(pause.stop)
        download = patch.object(
            bulletin, "_download_via_scraperapi",
            return_value=bulletin.DownloadResult(None, 500, "HTTP 500"))
        self.download = download.start()
        self.addCleanup(download.stop)

    def test_account_uses_only_fixed_https_connection_and_never_logs_key(self):
        with patch.object(bulletin.http.client, "HTTPSConnection") as connect, \
                redirect_stderr(io.StringIO()) as err:
            connection = connect.return_value
            response = connection.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"usedCredits": 889.5, "requestCount": 45}'
            self.assertEqual(bulletin._scraperapi_usage("test-secret&"), 890)
            connect.assert_called_once_with("api.scraperapi.com", timeout=15)
            connection.request.assert_called_once_with("GET", "/account?api_key=test-secret%26")
            connection.close.assert_called_once()
            self.assertNotIn("test-secret", err.getvalue())
            self.download.assert_not_called()

    def test_missing_or_invalid_usage_disables_paid_requests_without_logging_secrets(self):
        for body in (b'{}', b'null', b'test-secret', b'{"requestCount":-1}',
                     b'{"requestCount": false}', b'{"requestCount": 1.1}'):
            with self.subTest(body=body), patch.object(
                    bulletin.http.client, "HTTPSConnection") as get, redirect_stderr(io.StringIO()) as err:
                response = get.return_value.getresponse.return_value.__enter__.return_value
                response.status = 200
                response.read.return_value = body
                proxy = bulletin.ScraperAPIFallback("test-secret")
                self.assertIsNone(proxy.fetch(self.url))
                self.assertIsNone(proxy.fetch(self.url, premium=True))
                self.assertNotIn("test-secret", err.getvalue())
                self.assertEqual(get.call_count, 1)
                self.download.assert_not_called()

    def test_account_redirect_and_auth_failure_never_trigger_another_request(self):
        for status in (301, 302, 401, 503):
            with self.subTest(status=status), patch.object(
                    bulletin.http.client, "HTTPSConnection") as connect, \
                    redirect_stderr(io.StringIO()) as err:
                connection = connect.return_value
                connection.getresponse.return_value.__enter__.return_value.status = status
                proxy = bulletin.ScraperAPIFallback("test-secret")
                self.assertFalse(proxy.check_budget())
                self.assertIsNone(proxy.fetch(self.url))
                self.assertIn(f"HTTP {status}", err.getvalue())
                self.assertNotIn("test-secret", err.getvalue())
                self.assertEqual(connection.request.call_count, 1)
                connection.close.assert_called_once()
                self.download.assert_not_called()

    def test_reserves_each_tier_before_spending_even_if_provider_counter_lags(self):
        for used, attempts, reserved in [(870, 2, 30), (871, 1, 10), (890, 1, 10),
                                         (891, 0, 0), (900, 0, 0), (1000, 0, 0)]:
            with self.subTest(used=used), patch.object(
                    bulletin, "_scraperapi_usage", return_value=used), redirect_stderr(io.StringIO()):
                self.download.reset_mock()
                proxy = bulletin.ScraperAPIFallback("test")
                bulletin._fetch_proxied_page(self.url, proxy, "2026-12", None)
                self.assertEqual(self.download.call_count, attempts)
                self.assertEqual(proxy.remaining, 4 - attempts)
                self.assertEqual(proxy.reserved, reserved)

    def test_new_run_uses_provider_cycle_even_if_local_cache_is_empty(self):
        with patch.object(bulletin, "_scraperapi_usage", side_effect=[890, 900, 0]), \
                redirect_stderr(io.StringIO()):
            for allowed in [True, False, True]:
                proxy = bulletin.ScraperAPIFallback("test")
                self.assertEqual(proxy.fetch(self.url) is not None, allowed)
            self.assertEqual(self.download.call_count, 2)
            self.assertEqual(self.pause.call_count, 3)

    def test_no_network_scrape_if_reservation_cannot_be_persisted(self):
        for failure in (False, OSError("test-secret")):
            self.reserve.side_effect = [failure]
            with patch.object(bulletin, "_scraperapi_usage", return_value=0), \
                    redirect_stderr(io.StringIO()) as err:
                proxy = bulletin.ScraperAPIFallback("test-secret")
                self.assertIsNone(proxy.fetch(self.url))
                self.assertNotIn("test-secret", err.getvalue())
                self.assertEqual(proxy.remaining, 4)
                self.assertEqual(proxy.reserved, 0)
                self.download.assert_not_called()

    def test_does_not_count_provider_catch_up_twice(self):
        with patch.object(bulletin, "_scraperapi_usage", side_effect=[870, 880]):
            proxy = bulletin.ScraperAPIFallback("test")
            proxy.fetch(self.url)
            proxy.fetch(self.url, premium=True)
            self.assertEqual(proxy.usage, 900)
            self.assertEqual(proxy.attempts, 2)
            self.assertEqual([c.args[0] for c in self.reserve.call_args_list], [10, 20])


class RevalidationTests(unittest.TestCase):
    def test_modern_page_missing_one_category_is_rejected(self):
        incomplete = valid_bulletin_html(2026, 8).replace(
            "<tr><td>5th Unreserved</td>",
            "<tr><td>Unrecognized category</td>",
            1,
        )

        self.assertIn(
            "incomplete finalAction",
            bulletin._validation_failure(incomplete, "2026-08"),
        )

        # The source's sole known historical exception remains intentionally accepted.
        historical_exception = valid_bulletin_html(2003, 3).replace(
            "<tr><td>5th Unreserved</td>",
            "<tr><td>Unrecognized category</td>",
            1,
        )
        self.assertIsNone(
            bulletin._validation_failure(historical_exception, "2003-03"))

    def test_modern_page_missing_country_columns_is_rejected(self):
        worldwide_only = valid_bulletin_html(
            2026, 8, areas=["All Chargeability Areas Except Those Listed"])

        failure = bulletin._validation_failure(worldwide_only, "2026-08")

        self.assertIn("incomplete modern bulletin schema", failure)
        self.assertIn("120 missing cells", failure)

    def test_complete_schema_depends_on_publication_month(self):
        for year, month, count in [(2022, 4, 120), (2022, 5, 150), (2026, 12, 150)]:
            month_key = f"{year}-{month:02d}"
            page = valid_bulletin_html(year, month)
            self.assertIsNone(bulletin._validation_failure(page, month_key))
            self.assertEqual(len(bulletin.parse_bulletin(page, month_key)), count)
            for label in ("Other Workers", "Certain Religious Workers", "5th Set Aside: Rural"):
                if label in page:
                    partial = page.replace(label, "unknown", 1)
                    self.assertIn("incomplete finalAction", bulletin._validation_failure(
                        partial, month_key))

    def test_forced_refresh_failure_returns_stale_page_without_modifying_cache(self):
        old = valid_bulletin_html(2026, 8)

        def blocked(request, timeout):
            del timeout
            raise http_error(request, 403)

        with tempfile.TemporaryDirectory() as directory:
            cache_dir = Path(directory)
            cache_file = cache_dir / "2026-08.html"
            cache_file.write_text(old)
            with patch.object(bulletin.urllib.request, "urlopen", side_effect=blocked):
                with redirect_stderr(io.StringIO()):
                    result = bulletin.fetch_page_result(
                        2026, 8, cache_dir, retries=1, force_refresh=True,
                        allow_scraperapi=False)

            self.assertEqual(result.disposition, "stale")
            self.assertEqual(result.body, old)
            self.assertEqual(cache_file.read_text(), old)

    def test_forced_refresh_atomically_replaces_cache_after_validation(self):
        old = valid_bulletin_html(2026, 8)
        new = old.replace(
            "<tr><td>2nd</td><td>C</td>",
            "<tr><td>2nd</td><td>01JAN23</td>",
            1,
        )

        with tempfile.TemporaryDirectory() as directory:
            cache_dir = Path(directory)
            cache_file = cache_dir / "2026-08.html"
            cache_file.write_text(old)
            with patch.object(
                    bulletin.urllib.request, "urlopen",
                    return_value=FakeResponse(new)):
                result = bulletin.fetch_page_result(
                    2026, 8, cache_dir, retries=1, force_refresh=True,
                    allow_scraperapi=False)

            self.assertEqual(result.disposition, "refreshed")
            self.assertEqual(result.body, new)
            self.assertEqual(cache_file.read_text(), new)
            self.assertFalse(list(cache_dir.glob("*.tmp")))

    def test_weekly_plan_includes_hot_months_and_rotates_warm_attempts(self):
        months = [
            f"{year:04d}-{month:02d}"
            for year in (2024, 2025, 2026)
            for month in range(1, 13)
        ][-24:]
        state = {"months": {}}

        first = bulletin.select_revalidation_months(months, state, "weekly")
        self.assertEqual(first.hot, ["2026-12", "2026-11"])
        self.assertEqual(first.warm, ["2025-01", "2025-02"])

        attempted_at = "2026-07-28T00:00:00Z"
        for month_key in first.warm:
            state["months"][month_key] = {"lastAttemptAt": attempted_at}
        second = bulletin.select_revalidation_months(months, state, "weekly")
        self.assertEqual(second.warm, ["2025-03", "2025-04"])

    def test_published_months_include_cached_upcoming_but_not_unpublished_end(self):
        rows = [
            {"bulletinMonth": "2026-06"},
            {"bulletinMonth": "2026-07"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            cache_dir = Path(directory)
            (cache_dir / "2026-08.html").write_text(valid_bulletin_html(2026, 8))
            (cache_dir / "not-a-month.html").write_text("ignored")
            months = bulletin.published_month_keys(
                rows, cache_dir, (2026, 6), (2026, 9))

        self.assertEqual(months, ["2026-06", "2026-07", "2026-08"])

    def test_all_plan_revalidates_every_published_month(self):
        months = ["2026-05", "2026-06", "2026-07", "2026-08"]
        plan = bulletin.select_revalidation_months(months, {"months": {}}, "all")
        self.assertEqual(plan.hot, ["2026-08", "2026-07"])
        self.assertEqual(plan.warm, ["2026-06", "2026-05"])

    def test_warm_refresh_never_uses_scraperapi(self):
        calls = []

        def blocked(request, timeout):
            del timeout
            calls.append(request)
            raise http_error(request, 403)

        with patch.dict(os.environ, {"SCRAPERAPI_KEY": "top-secret"}):
            with patch.object(bulletin.urllib.request, "urlopen", side_effect=blocked):
                with redirect_stderr(io.StringIO()):
                    result = bulletin.fetch_page_result(
                        2026, 6, None, retries=1, force_refresh=True,
                        allow_scraperapi=False)

        self.assertEqual(result.disposition, "unavailable")
        self.assertTrue(calls)
        self.assertFalse(any(
            urllib.parse.urlsplit(request.full_url).hostname == "api.scraperapi.com"
            for request in calls
        ))

    def test_semantic_diff_ignores_order_and_provenance_but_detects_status(self):
        old = [
            {"bulletinMonth": "2026-08", "table": "finalAction", "category": "EB1",
             "area": "india", "status": "2022-01-01", "provenance": "official"},
            {"bulletinMonth": "2026-08", "table": "datesForFiling", "category": "EB2",
             "area": "china", "status": "2023-01-01", "provenance": "official"},
        ]
        reordered = [
            {**old[1], "provenance": "another-official-copy"},
            {**old[0], "provenance": "another-official-copy"},
        ]
        changed = [
            reordered[0],
            {**reordered[1], "status": "2022-02-01"},
        ]

        self.assertEqual(bulletin.semantic_changes(old, reordered), [])
        self.assertEqual(
            bulletin.semantic_changes(old, changed),
            [("changed", ("finalAction", "EB1", "india"),
              "2022-01-01", "2022-02-01")],
        )

    def test_archive_index_monitor_detects_new_and_relabeled_links(self):
        raw = """
        <a href="/content/travel/en/legal/visa-law0/visa-bulletin.html">Index</a>
        <a href="/content/travel/en/legal/visa-law0/visa-bulletin/2026/visa-bulletin-for-august-2026.html">Visa Bulletin For August 2026</a>
        <a href="https://childabduction.state.gov/content/travel/en/legal/visa-law0/visa-bulletin/2007/july-2007-visa-bulletin.html">July 2007 Update</a>
        <a href="/unrelated.html">Unrelated</a>
        """
        links = bulletin.extract_archive_links(raw)
        state = {"version": 1, "months": {}}
        first_time = datetime(2026, 7, 28, tzinfo=timezone.utc)
        additions, missing, initialized = bulletin.update_archive_index_state(
            state, links, first_time)

        self.assertTrue(initialized)
        self.assertEqual(additions, [])
        self.assertEqual(missing, [])
        self.assertEqual(len(links), 2)
        self.assertTrue(bulletin.archive_link_requires_attention(links[0]))

        revised = [
            {
                **item,
                "label": (
                    "July 2007 Revised Update"
                    if "july-2007" in item["path"]
                    else item["label"]
                ),
            }
            for item in links
        ] + [
            {
                "path": ("/content/travel/en/legal/visa-law0/visa-bulletin/2026/"
                         "visa-bulletin-for-september-2026.html"),
                "label": "Visa Bulletin For September 2026",
            },
        ]
        additions, missing, initialized = bulletin.update_archive_index_state(
            state, revised, first_time)
        self.assertFalse(initialized)
        self.assertEqual(missing, [])
        self.assertEqual(
            [(item["label"], item["path"]) for item in additions],
            [
                (
                    "July 2007 Revised Update",
                    "/content/travel/en/legal/visa-law0/visa-bulletin/2007/"
                    "july-2007-visa-bulletin.html",
                ),
                (
                    "Visa Bulletin For September 2026",
                    "/content/travel/en/legal/visa-law0/visa-bulletin/2026/"
                    "visa-bulletin-for-september-2026.html",
                ),
            ],
        )

        additions, missing, initialized = bulletin.update_archive_index_state(
            state, revised[:1], first_time)
        self.assertFalse(initialized)
        self.assertEqual(additions, [])
        self.assertEqual(len(missing), 2)
        self.assertEqual(state["archiveIndex"]["lastStatus"], "partial")
        self.assertEqual(len(state["archiveIndex"]["links"]), 3)

    def test_existing_month_cache_hole_never_uses_paid_fallback(self):
        baseline = bulletin.parse_bulletin(
            valid_bulletin_html(2026, 6), "2026-06")
        calls = []

        def blocked(request, timeout):
            del timeout
            calls.append(request)
            raise http_error(request, 403)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "bulletins.json"
            output.write_text(json.dumps(baseline))
            argv = [
                "fetch_visa_bulletin.py",
                "--start", "2026-06",
                "--end", "2026-06",
                "--out", str(output),
                "--cache-dir", str(root / "cache"),
                "--delay", "0",
            ]
            with patch.object(sys, "argv", argv):
                with patch.dict(os.environ, {"SCRAPERAPI_KEY": "top-secret"}):
                    with patch.object(
                            bulletin.urllib.request, "urlopen", side_effect=blocked):
                        with redirect_stdout(io.StringIO()), redirect_stderr(
                                io.StringIO()):
                            result = bulletin.main()
            rows = json.loads(output.read_text())

        self.assertEqual(result, 0)
        self.assertEqual(rows, baseline)
        self.assertTrue(calls)
        self.assertFalse(any(
            urllib.parse.urlsplit(request.full_url).hostname == "api.scraperapi.com"
            for request in calls
        ))

    def test_ordinary_cache_recovery_rejects_narrower_schema(self):
        month_key = "2014-08"
        full_page = valid_bulletin_html(2014, 8)
        narrower_page = valid_bulletin_html(
            2014, 8, areas=["All Chargeability Areas Except Those Listed"])
        baseline = bulletin.parse_bulletin(full_page, month_key)
        self.assertIsNone(
            bulletin._validation_failure(narrower_page, month_key))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache_dir = root / "cache"
            output = root / "bulletins.json"
            output.write_text(json.dumps(baseline))
            argv = [
                "fetch_visa_bulletin.py",
                "--start", month_key,
                "--end", month_key,
                "--out", str(output),
                "--cache-dir", str(cache_dir),
                "--delay", "0",
            ]
            stdout = io.StringIO()
            with patch.object(sys, "argv", argv):
                with patch.object(
                        bulletin.urllib.request, "urlopen",
                        return_value=FakeResponse(narrower_page)):
                    with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                        result = bulletin.main()
            rows = json.loads(output.read_text())
            cache_file = cache_dir / f"{month_key}.html"

            self.assertEqual(result, 0)
            self.assertEqual(rows, baseline)
            self.assertFalse(cache_file.exists())
            self.assertIn(
                "::warning title=Visa Bulletin cache recovery deferred::",
                stdout.getvalue(),
            )

    def test_ordinary_cache_recovery_defers_semantic_correction(self):
        month_key = "2026-08"
        baseline_page = valid_bulletin_html(2026, 8)
        corrected_page = baseline_page.replace(
            "<tr><td>2nd</td><td>C</td>",
            "<tr><td>2nd</td><td>01JAN23</td>",
            1,
        )
        baseline = bulletin.parse_bulletin(baseline_page, month_key)
        self.assertIsNone(
            bulletin._validation_failure(corrected_page, month_key))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache_dir = root / "cache"
            output = root / "bulletins.json"
            output.write_text(json.dumps(baseline))
            argv = [
                "fetch_visa_bulletin.py",
                "--start", month_key,
                "--end", month_key,
                "--out", str(output),
                "--cache-dir", str(cache_dir),
                "--delay", "0",
            ]
            stdout = io.StringIO()
            with patch.object(sys, "argv", argv):
                with patch.object(
                        bulletin.urllib.request, "urlopen",
                        return_value=FakeResponse(corrected_page)):
                    with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                        result = bulletin.main()
            rows = json.loads(output.read_text())

            self.assertEqual(result, 0)
            self.assertEqual(rows, baseline)
            self.assertFalse((cache_dir / f"{month_key}.html").exists())
            self.assertIn(
                "::warning title=Visa Bulletin correction pending::",
                stdout.getvalue(),
            )

    def test_main_preserves_row_order_when_semantics_are_unchanged(self):
        month_key = "2026-08"
        baseline = bulletin.parse_bulletin(
            valid_bulletin_html(2026, 8), month_key)
        reordered = list(reversed(baseline))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache_dir = root / "cache"
            output = root / "bulletins.json"
            output.write_text(json.dumps(baseline))
            weekly_argv = [
                "fetch_visa_bulletin.py",
                "--start", month_key,
                "--end", month_key,
                "--out", str(output),
                "--cache-dir", str(cache_dir),
                "--delay", "0",
                "--revalidate", "weekly",
            ]
            with patch.object(sys, "argv", weekly_argv):
                with patch.object(
                        bulletin, "fetch_archive_links",
                        return_value=([], "test-index")):
                    with patch.object(
                            bulletin, "fetch_page_result",
                            return_value=bulletin.PageFetchResult(
                                "fresh-reordered-html", "refreshed", "test")):
                        with patch.object(
                                bulletin, "parse_bulletin",
                                return_value=reordered):
                            with redirect_stdout(io.StringIO()), redirect_stderr(
                                    io.StringIO()):
                                self.assertEqual(bulletin.main(), 0)
            self.assertEqual(json.loads(output.read_text()), baseline)

            ordinary_argv = [
                "fetch_visa_bulletin.py",
                "--start", month_key,
                "--end", month_key,
                "--out", str(output),
                "--cache-dir", str(cache_dir),
                "--delay", "0",
            ]
            with patch.object(sys, "argv", ordinary_argv):
                with patch.object(
                        bulletin, "fetch_page_result",
                        return_value=bulletin.PageFetchResult(
                            "cached-reordered-html", "cache_hit", "test-cache")):
                    with patch.object(
                            bulletin, "parse_bulletin",
                            return_value=reordered):
                        with redirect_stdout(io.StringIO()), redirect_stderr(
                                io.StringIO()):
                            self.assertEqual(bulletin.main(), 0)
            self.assertEqual(json.loads(output.read_text()), baseline)

    def test_cached_baseline_guards_schema_when_json_month_is_missing(self):
        month_key = "2014-08"
        old_page = valid_bulletin_html(2014, 8)
        narrower_candidate = valid_bulletin_html(
            2014, 8, areas=["All Chargeability Areas Except Those Listed"])
        self.assertIsNone(bulletin._validation_failure(old_page, month_key))
        self.assertIsNone(
            bulletin._validation_failure(narrower_candidate, month_key))
        old_entries = bulletin.parse_bulletin(old_page, month_key)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache_dir = root / "cache"
            cache_dir.mkdir()
            cache_file = cache_dir / f"{month_key}.html"
            cache_file.write_text(old_page)
            output = root / "bulletins.json"
            output.write_text("[]")
            argv = [
                "fetch_visa_bulletin.py",
                "--start", month_key,
                "--end", month_key,
                "--out", str(output),
                "--cache-dir", str(cache_dir),
                "--delay", "0",
                "--revalidate", "weekly",
            ]
            with patch.object(sys, "argv", argv):
                with patch.object(
                        bulletin, "fetch_archive_links",
                        return_value=([], "test-index")):
                    with patch.object(
                            bulletin, "fetch_page_result",
                            return_value=bulletin.PageFetchResult(
                                narrower_candidate, "refreshed", "test")):
                        with redirect_stdout(io.StringIO()), redirect_stderr(
                                io.StringIO()):
                            result = bulletin.main()
            rows = json.loads(output.read_text())
            state = json.loads(
                (cache_dir / ".revalidation-state.json").read_text())
            cached_page = cache_file.read_text()

        self.assertEqual(result, 0)
        self.assertEqual(rows, old_entries)
        self.assertEqual(cached_page, old_page)
        self.assertEqual(
            state["months"][month_key]["lastStatus"], "schema_mismatch")

    def test_main_preserves_baseline_rows_when_a_page_is_unavailable(self):
        july = bulletin.parse_bulletin(valid_bulletin_html(2026, 7), "2026-07")
        august = bulletin.parse_bulletin(valid_bulletin_html(2026, 8), "2026-08")

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "bulletins.json"
            output.write_text(json.dumps(july + august))
            argv = [
                "fetch_visa_bulletin.py",
                "--start", "2026-07",
                "--end", "2026-08",
                "--out", str(output),
                "--delay", "0",
            ]
            with patch.object(sys, "argv", argv):
                with patch.object(
                        bulletin, "fetch_page_result",
                        return_value=bulletin.PageFetchResult(
                            None, "unavailable", None)):
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        result = bulletin.main()
            rows = json.loads(output.read_text())

        self.assertEqual(result, 0)
        self.assertEqual(rows, july + august)

    def test_weekly_main_applies_semantic_change_and_records_stale_attempts(self):
        pages = {
            (2026, month): valid_bulletin_html(2026, month)
            for month in range(5, 9)
        }
        corrected_august = pages[(2026, 8)].replace(
            "<tr><td>2nd</td><td>C</td>",
            "<tr><td>2nd</td><td>01JAN23</td>",
            1,
        )
        baseline = [
            entry
            for (year, month), page in pages.items()
            for entry in bulletin.parse_bulletin(page, f"{year:04d}-{month:02d}")
        ]

        def force_refresh(year, month, _cache_dir, **_kwargs):
            if (year, month) == (2026, 8):
                return bulletin.PageFetchResult(
                    corrected_august, "refreshed", "test")
            return bulletin.PageFetchResult(
                pages[(year, month)], "stale", "test-cache")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache_dir = root / "cache"
            cache_dir.mkdir()
            for (year, month), page in pages.items():
                (cache_dir / f"{year:04d}-{month:02d}.html").write_text(page)
            output = root / "bulletins.json"
            output.write_text(json.dumps(baseline))
            report = root / "summary.md"
            argv = [
                "fetch_visa_bulletin.py",
                "--start", "2026-05",
                "--end", "2026-08",
                "--out", str(output),
                "--cache-dir", str(cache_dir),
                "--delay", "0",
                "--revalidate", "weekly",
                "--revalidation-report", str(report),
            ]
            archive_update = {
                "path": (
                    "/content/travel/en/legal/visa-law0/visa-bulletin/2007/"
                    "july-2007-visa-bulletin.html"
                ),
                "label": "July 2007 Update",
            }
            stdout = io.StringIO()
            with patch.object(sys, "argv", argv):
                with patch.object(bulletin, "fetch_archive_links",
                                  return_value=([archive_update], "test-index")):
                    with patch.object(
                            bulletin, "fetch_page_result", side_effect=force_refresh):
                        with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                            result = bulletin.main()

            rows = json.loads(output.read_text())
            state = json.loads(
                (cache_dir / ".revalidation-state.json").read_text())
            report_text = report.read_text()

        august_eb2 = next(
            row for row in rows
            if row["bulletinMonth"] == "2026-08"
            and row["table"] == "finalAction"
            and row["category"] == "EB2"
            and row["area"] == "worldwide"
        )
        self.assertEqual(result, 0)
        self.assertEqual(len(rows), len(baseline))
        self.assertEqual(august_eb2["status"], "2023-01-01")
        self.assertEqual(state["months"]["2026-08"]["lastStatus"], "refreshed")
        self.assertIn("lastCheckedAt", state["months"]["2026-08"])
        self.assertEqual(state["months"]["2026-06"]["lastStatus"], "stale")
        self.assertNotIn("lastCheckedAt", state["months"]["2026-06"])
        self.assertIn("accepted 1 semantic correction", report_text)
        self.assertIn("July 2007 Update", report_text)
        self.assertIn(
            "::warning title=Visa Bulletin archive update::",
            stdout.getvalue(),
        )

    def test_revalidation_rejects_cell_schema_change_and_keeps_old_cache(self):
        july_page = valid_bulletin_html(2026, 7)
        august_page = valid_bulletin_html(2026, 8)
        incomplete_august = august_page.replace(
            "<tr><td>5th Unreserved</td>",
            "<tr><td>Unrecognized category</td>",
            1,
        )
        baseline = (
            bulletin.parse_bulletin(july_page, "2026-07")
            + bulletin.parse_bulletin(august_page, "2026-08")
        )

        def force_refresh(year, month, _cache_dir, **_kwargs):
            if month == 8:
                return bulletin.PageFetchResult(
                    incomplete_august, "refreshed", "test")
            return bulletin.PageFetchResult(july_page, "stale", "test-cache")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache_dir = root / "cache"
            cache_dir.mkdir()
            august_cache = cache_dir / "2026-08.html"
            august_cache.write_text(august_page)
            (cache_dir / "2026-07.html").write_text(july_page)
            output = root / "bulletins.json"
            output.write_text(json.dumps(baseline))
            argv = [
                "fetch_visa_bulletin.py",
                "--start", "2026-07",
                "--end", "2026-08",
                "--out", str(output),
                "--cache-dir", str(cache_dir),
                "--delay", "0",
                "--revalidate", "weekly",
            ]
            with patch.object(sys, "argv", argv):
                with patch.object(bulletin, "fetch_archive_links",
                                  return_value=([], "test-index")):
                    with patch.object(
                            bulletin, "fetch_page_result", side_effect=force_refresh):
                        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                            result = bulletin.main()
            rows = json.loads(output.read_text())
            state = json.loads(
                (cache_dir / ".revalidation-state.json").read_text())
            cached_august = august_cache.read_text()

        self.assertEqual(result, 0)
        self.assertEqual(rows, baseline)
        self.assertEqual(cached_august, august_page)
        self.assertEqual(
            state["months"]["2026-08"]["lastStatus"], "schema_mismatch")
        self.assertNotIn("lastCheckedAt", state["months"]["2026-08"])

    def test_four_call_outage_keeps_all_24_revalidation_months(self):
        months = list(bulletin.month_range((2024, 9), (2026, 8)))
        pages = {
            (year, month): valid_bulletin_html(year, month)
            for year, month in months
        }
        baseline = [
            entry
            for year, month in months
            for entry in bulletin.parse_bulletin(
                pages[(year, month)], f"{year:04d}-{month:02d}")
        ]
        calls = []

        def blocked_officials(request, timeout):
            del timeout
            calls.append(request)
            parsed = urllib.parse.urlsplit(request.full_url)
            if parsed.hostname in {
                    "travel.state.gov", "childabduction.state.gov"}:
                raise http_error(request, 403)
            if parsed.hostname == "api.scraperapi.com":
                target = urllib.parse.parse_qs(parsed.query)["url"][0]
                target_path = urllib.parse.urlsplit(target).path
                for (year, month), page in pages.items():
                    slug = f"{bulletin.MONTH_NAMES[month - 1]}-{year}"
                    if slug in target_path:
                        return FakeResponse(page)
                raise http_error(request, 404)  # unpublished September 2026
            self.fail(f"unexpected host: {parsed.hostname}")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache_dir = root / "cache"
            cache_dir.mkdir()
            for (year, month), page in pages.items():
                (cache_dir / f"{year:04d}-{month:02d}.html").write_text(page)
            output = root / "bulletins.json"
            output.write_text(json.dumps(baseline))
            argv = [
                "fetch_visa_bulletin.py",
                "--start", "2024-09",
                "--end", "2026-09",
                "--out", str(output),
                "--cache-dir", str(cache_dir),
                "--delay", "0",
                "--revalidate", "weekly",
            ]
            with patch.object(sys, "argv", argv), patch.object(
                    bulletin.scraperapi_budget, "reserve", return_value=True), patch.object(
                    bulletin, "_scraperapi_usage", return_value=0), patch.object(
                    bulletin.time, "sleep"), patch.object(
                    bulletin, "fetch_missing_pdf", return_value=[]) as pdf_fallback:
                with patch.dict(os.environ, {
                    "SCRAPERAPI_KEY": "top-secret",
                    "SCRAPERAPI_MAX_REQUESTS": "4",
                }):
                    with patch.object(
                            bulletin, "fetch_archive_links",
                            return_value=([], "test-index")):
                        with patch.object(
                                bulletin.urllib.request, "urlopen",
                                side_effect=blocked_officials):
                            with redirect_stdout(io.StringIO()), redirect_stderr(
                                    io.StringIO()):
                                result = bulletin.main()
            rows = json.loads(output.read_text())
            cached_pages = list(cache_dir.glob("????-??.html"))

        proxy_calls = [
            request for request in calls
            if urllib.parse.urlsplit(request.full_url).hostname == "api.scraperapi.com"
        ]
        self.assertEqual(result, 0)
        self.assertEqual(rows, baseline)
        self.assertEqual(len(cached_pages), 24)
        self.assertEqual(len(proxy_calls), 4)
        pdf_fallback.assert_called_once_with(2026, 9)

    def test_revalidation_state_records_failed_attempt_without_claiming_success(self):
        state = {"version": 1, "months": {}}
        now = datetime(2026, 7, 28, tzinfo=timezone.utc)

        bulletin.record_revalidation_attempt(
            state, "2026-06", now, disposition="stale", semantic_hash=None)

        month_state = state["months"]["2026-06"]
        self.assertEqual(month_state["lastAttemptAt"], "2026-07-28T00:00:00Z")
        self.assertNotIn("lastCheckedAt", month_state)
        self.assertEqual(month_state["lastStatus"], "stale")


if __name__ == "__main__":
    unittest.main()
