"""Recover State's modern Visa Bulletin charts from the public AILA document library."""

import io
import re
import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow the document library to an unverified host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _get(url, limit):
    with urllib.request.build_opener(_NoRedirect).open(url, timeout=30) as response:
        body = response.read(limit + 1)
        if response.status != 200 or len(body) > limit:
            raise ValueError("unexpected or oversized library response")
        return body


def download(month_label):
    """Discover the PDF for e.g. 'December 2026' without guessing its document ID."""
    slug = month_label.lower().replace(" ", "-")
    page_url = f"https://www.aila.org/library/visa-bulletin-for-{slug}"
    html = _get(page_url, 1024 * 1024).decode("utf-8")
    heading = re.search(r"<h1\b[^>]*>(.*?)</h1>", html, re.I | re.S)
    if not heading or heading[1].strip() != f"Visa Bulletin for {month_label}":
        raise ValueError("wrong AILA document title")
    links = set(re.findall(
        r"""<a\b[^>]*\shref=["'](https://assets\.aila\.org/files/"""
        r"""[0-9a-fA-F-]{36}/[0-9]+\.pdf(?:\?[0-9]+)?)["']""", html))
    if len(links) != 1:
        raise ValueError("expected one AILA bulletin PDF link")
    pdf_url = links.pop()
    data = _get(pdf_url, 8 * 1024 * 1024)
    if not data.startswith(b"%PDF-"):
        raise ValueError("not a PDF")
    return data, pdf_url


# The modern bulletin prints the two family charts followed by the two employment
# charts. Check the headings as well as the headers: an unlabeled chart must never
# be guessed to be Final Action just because it came first.
_CHARTS = (
    ("finalAction", "A. Final Action Dates for Family-Sponsored", "familysponsored", 5),
    ("datesForFiling", "B. Dates for Filing Family-Sponsored", "familysponsored", 5),
    ("finalAction", "A. Final Action Dates for Employment-Based", "employmentbased", 10),
    ("datesForFiling", "B. Dates for Filing of Employment-Based", "employmentbased", 10),
)


def extract_charts(pages, month_label):
    """Join split preference tables, preserving the header and the published order."""
    charts = []
    cover = pages[0].extract_text().splitlines()
    if ("Visa Bulletin" not in cover or f"Immigrant Numbers for {month_label}" not in cover
            or "Department of State Publication 9514" not in pages[-1].extract_text()):
        raise ValueError("wrong bulletin month or missing State publication identifier")

    for page in pages:
        for rows in page.extract_tables():
            if not rows or len(rows[0]) != 6:
                continue  # page decorations, diversity visa tables, etc.
            text = page.extract_text()
            if month_label not in text.splitlines():
                raise ValueError("wrong month on chart page")
            if any(len(row) != 6 or not all(row) for row in rows):
                raise ValueError("incomplete PDF chart row")
            header = re.sub(r"[\s-]+", "", rows[0][0]).lower()
            if header in {"familysponsored", "employmentbased"}:
                if len(charts) >= len(_CHARTS):
                    raise ValueError("unexpected extra PDF chart")
                table, heading, section, _ = _CHARTS[len(charts)]
                if header != section or heading not in " ".join(text.split()):
                    raise ValueError("unexpected PDF chart heading or order")
                charts.append((table, list(rows)))
            elif charts:
                # E.g. December 2026 p. 5 starts with the final EB-5 row of chart
                # A, *then* introduces chart B. Page-level classification loses A.
                charts[-1][1].extend(rows)
            else:
                raise ValueError("PDF continuation without a chart header")

    if len(charts) != len(_CHARTS) or any(
            len(rows) != expected + 1
            for (_, rows), (_, _, _, expected) in zip(charts, _CHARTS)):
        raise ValueError("incomplete or ambiguous PDF preference charts")
    return charts


def parse(data, month_label):
    import pdfplumber  # Optional for HTML-only and cached runs.

    with pdfplumber.open(io.BytesIO(data)) as document:
        if not 1 <= len(document.pages) <= 20:
            raise ValueError("unexpected PDF page count")
        return extract_charts(document.pages, month_label)
