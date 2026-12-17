"""Offline regression cases for the December 2026 publication failure."""

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import fetch_visa_bulletin as vb
from scripts import visa_bulletin_pdf as pdf


class Page:
    """The two pdfplumber page methods used by the chart reader."""

    def __init__(self, text, *tables):
        self.text = "December 2026\n" + text
        self.tables = tables

    def extract_text(self):
        return self.text

    def extract_tables(self):
        return self.tables


def december_pages():
    """Use the actual page boundaries with distinct sentinel values around the splits."""
    areas = ["All Chargeability\nAreas Except Those Listed", "CHINA-\nmainland born",
             "INDIA", "MEXICO", "PHILIPPINES"]
    family = ["F1", "F2A", "F2B", "F3", "F4"]
    employment = [
        "1st", "2nd", "3rd", "Other Workers", "4th", "Certain\nReligious\nWorkers",
        "5th Unreserved", "5th Set Aside:\nRural (20%)",
        "5th Set Aside:\nHigh\nUnemployment", "5th Set Aside:\nInfrastructure",
    ]

    def chart(title, labels, status):
        return [[title] + areas] + [[label] + [status] * 5 for label in labels]

    fa = chart("Family-\nSponsored", family, "22JAN21")
    fb = chart("Family-\nSponsored", family, "01FEB21")
    ea = chart("Employment-\nBased", employment, "15DEC22")
    eb = chart("Employment-\nBased", employment, "01JAN25")
    fa[2][4] = "22MAY26"
    ea[2][3] = "01NOV13"
    ea[-1][1] = "U"
    eb[-1][1] = "C"
    return [
        Page("Visa Bulletin\nImmigrant Numbers for December 2026", [["masthead"]]),
        Page("A. Final Action Dates for Family-Sponsored Preference Class", fa),
        Page("B. Dates for Filing Family-Sponsored Visa Applications", fb),
        Page("A. Final Action Dates for Employment-Based Preference Cases", ea[:-1]),
        Page("B. Dates for Filing of Employment-Based Visa Applications", ea[-1:], eb[:6]),
        Page("", eb[6:]),
        Page("Department of State Publication 9514"),
    ]


class BulletinPDFTests(unittest.TestCase):
    asset = "https://assets.aila.org/files/01234567-89ab-cdef-0123-456789abcdef/26113001.pdf?123"
    heading = "<h1 class=''>Visa Bulletin for December 2026</h1>"

    def test_only_download_a_single_matching_aila_document(self):
        html = f'{self.heading}<a href="{self.asset}">Download this Document</a>'
        with patch.object(pdf, "_get", side_effect=[html.encode(), b"%PDF-1.7"]) as get:
            self.assertEqual(pdf.download("December 2026"), (b"%PDF-1.7", self.asset))
            self.assertEqual(get.call_args_list[0].args[0],
                             "https://www.aila.org/library/visa-bulletin-for-december-2026")
            self.assertEqual(get.call_args_list[1].args[0], self.asset)
        for bad in (html.replace("December", "January"),
                    html.replace("assets.aila.org", "assets.aila.org.example.com"),
                    html.replace("https:", "http:"),
                    html + html.replace("26113001", "26113002")):
            with patch.object(pdf, "_get", return_value=bad.encode()) as get:
                with self.assertRaises(ValueError):
                    pdf.download("December 2026")
                self.assertEqual(get.call_count, 1)
        with patch.object(pdf, "_get", side_effect=[html.encode(), b"<html>blocked"]):
            with self.assertRaisesRegex(ValueError, "not a PDF"):
                pdf.download("December 2026")

    def test_both_continuations_keep_the_correct_table_and_column(self):
        charts = pdf.extract_charts(december_pages(), "December 2026")
        rows = vb._parse_charts(charts, "2026-12")
        self.assertIsNone(vb._coverage_failure(rows, "2026-12"))
        cells = vb._semantic_map(rows)
        self.assertEqual(len(cells), 150)
        self.assertEqual(cells["finalAction", "F2A", "mexico"], "2026-05-22")
        self.assertEqual(cells["finalAction", "EB2", "india"], "2013-11-01")
        self.assertEqual(cells["finalAction", "EB5I", "worldwide"], "U")
        self.assertEqual(cells["datesForFiling", "EB5I", "worldwide"], "C")
        self.assertEqual(cells["datesForFiling", "SR", "philippines"], "2025-01-01")

    def test_wrong_month_missing_continuation_or_wrong_heading_is_rejected(self):
        pages = december_pages()
        with self.assertRaisesRegex(ValueError, "wrong bulletin"):
            pdf.extract_charts(pages, "November 2026")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            pdf.extract_charts(pages[:5] + pages[6:], "December 2026")
        pages[4].text = pages[3].text
        with self.assertRaisesRegex(ValueError, "heading"):
            pdf.extract_charts(pages, "December 2026")

    def test_invalid_date_or_duplicate_category_rejects_entire_month(self):
        for column, invalid in [(2, "31FEB26"), (0, "F2B")]:
            pages = december_pages()
            pages[1].tables[0][1][column] = invalid
            charts = pdf.extract_charts(pages, "December 2026")
            with patch.object(pdf, "download", return_value=(b"pdf", "source")), \
                    patch.object(pdf, "parse", return_value=charts), \
                    redirect_stderr(io.StringIO()):
                self.assertEqual(vb.fetch_missing_pdf(2026, 12), [])

    def test_blocked_december_is_recovered_before_probing_january(self):
        attempts = []

        def blocked(request, timeout):
            attempts.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 403, "blocked", {}, io.BytesIO())

        def download(label):
            if label == "December 2026":
                return b"pdf", self.asset
            raise urllib.error.HTTPError("library", 404, "missing", {}, io.BytesIO())

        baseline = [dict(row, bulletinMonth="2026-11") for row in vb._parse_charts(
            pdf.extract_charts(december_pages(), "December 2026"), "2026-12")]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "bulletins.json"
            output.write_text(json.dumps(baseline))
            argv = ["fetch", "--start", "2026-11", "--end", "2027-01", "--incremental",
                    "--out", str(output), "--cache-dir", directory, "--delay", "0"]
            with patch.object(sys, "argv", argv), patch.object(vb, "datetime") as clock, \
                    patch.dict(os.environ, {"SCRAPERAPI_KEY": "test-secret",
                                            "SCRAPERAPI_MAX_REQUESTS": "4"}), \
                    patch.object(vb.urllib.request, "urlopen", side_effect=blocked), \
                    patch.object(pdf, "download", side_effect=download) as fetch, \
                    patch.object(pdf, "parse", return_value=pdf.extract_charts(
                        december_pages(), "December 2026")), \
                    redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()):
                clock.now.return_value = datetime(2026, 12, 17, tzinfo=timezone.utc)
                self.assertEqual(vb.main(), 0)
                self.assertIn("december-2026", attempts[0])
                self.assertEqual([c.args[0] for c in fetch.call_args_list],
                                 ["December 2026", "January 2027"])
                self.assertEqual(sum("api.scraperapi.com" in url for url in attempts), 1)
                self.assertNotIn("test-secret", errors.getvalue())
                self.assertIn("150 cells from State PDF via AILA", errors.getvalue())
                rows = json.loads(output.read_text())
                self.assertEqual(rows[:150], baseline)
                self.assertEqual(len(rows), 300)
                self.assertEqual({r["bulletinMonth"] for r in rows[150:]}, {"2026-12"})

                # No HTML cache for the PDF. The next run should only request January.
                previous = output.read_bytes()
                attempts.clear()
                fetch.reset_mock()
                self.assertEqual(vb.main(), 0)
                fetch.assert_called_once_with("January 2027")
                self.assertTrue(all("january-2027" in url for url in attempts))
                self.assertEqual(output.read_bytes(), previous)
