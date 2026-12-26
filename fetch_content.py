#!/usr/bin/env python3
"""
Hedge Fund Research — Stage 2: Content Fetcher

Downloads full article content (PDF or HTML body text) for LLM analysis.

Sources:
  - GMO: PDF download via requests (cookie: GMO_region=NorthAmerica)
  - Oaktree: PDF download via Playwright (openPDF() JS extraction)
  - AQR: HTML article body via Playwright
  - Man Group: HTML article body via requests (SSR)
  - Bridgewater: Skipped (gated content)

Usage:
  python3 fetch_content.py                     # fetch all pending content
  python3 fetch_content.py --source gmo        # fetch one source only
  python3 fetch_content.py --dry-run           # show what would be fetched
"""

import argparse
import contextlib
import hashlib
import importlib
import inspect
import json
from urllib.parse import urljoin, urlsplit
import logging
import os
import sys
import re
import tempfile
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Iterator, Optional

import requests
import gmia_compliance  # installs the request guard under GMIA_COMPLIANT=1 (§4.2)
import jsonl_store
import playwright_nav
from bs4 import BeautifulSoup

BJT = timezone(timedelta(hours=8))
BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config" / "sources.json"
DATA_FILE = BASE_DIR / "data" / "articles.jsonl"
CONTENT_DIR = BASE_DIR / "content"
LOG_FILE = BASE_DIR / "logs" / "fetch_content.log"

MIN_CONTENT_LENGTH = 100

# Content-fetch dead-letter cap: an article that fails content fetch this many
# times is retired to the terminal "permafail" status and stops being retried
# every day. Without this, the ~20 permanently-gated articles (WAF/JS bodies that
# never resolve — AQR/MSCI/Bridgewater/…) are retried forever, wasting work and
# pinning the daily "failed" count to a constant floor that drowns out any real
# new failure. Per-article, NOT per-source: a source that recovers still fetches
# its new articles normally.
MAX_CONTENT_ATTEMPTS = 5
# Lifetime ceiling whatever the labels: each label's max_attempts counts
# consecutive failures under that label (audit F4), so an article whose
# failures alternate between labels needs this to be retired at all.
ATTEMPT_CEILING = 12
# content_status values that mean "done, never pending again".
TERMINAL_CONTENT_STATUSES = {"ok", "metadata_only", "permafail"}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Mirrors fetch_articles.METLIFE_COOKIES (kept local for the same reason HEADERS
# is duplicated — fetch_content does not import fetch_articles). MetLife IM
# enforces a country+role disclaimer interstitial server-side on this cookie
# pair; without it every /investments/ URL 302s to the disclaimer page.
METLIFE_COOKIES = {"culture": "en-us", "disclaimer": "en-us/Institution"}
# Shortest new-template body taken as an article: PDF-led pages' leads measured
# 267-579 chars, the first new-template article 2,578 (2026-11-07).
METLIFE_TEMPLATE_BODY_MIN = 1000


def _url_key(url: str) -> tuple[str, str]:
    """Host and path without a trailing slash: tells a redirect from the same page."""
    parts = urlsplit(url)
    return parts.netloc.lower(), parts.path.rstrip("/")

LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ],
)
log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

def _validate_pdf_response(status_code: int, content_type: str, content_length: int) -> bool:
    """Check that a response looks like a valid PDF: 2xx + application/pdf + >1024 bytes."""
    if not (200 <= status_code < 300):
        return False
    if "application/pdf" not in (content_type or "").lower():
        return False
    if content_length <= 1024:
        return False
    return True


# Every labelled content-fetch failure, one JSON line each (see failure_labels).
CONTENT_FAILURE_LOG = BASE_DIR / "logs" / "content-failures.jsonl"

# Explicit failure causes a fetcher knows better than the evidence shows
# (a soft 404, a PDF that is not the article). Drained per article.
_failure_hints: list[tuple[str, str]] = []


def note_failure_hint(label: str, detail: str) -> None:
    _failure_hints.append((label, detail))


# The publication date an article page states, for rows whose listing gave
# none (Capital Group: no date at all; de-shaw: a year only). Noted by the
# extractors that read such pages, drained per article by fetch_with_evidence,
# applied by fill_date_from_page (stage-4 audit, items 7/15). Capital Group's
# date is only in the rendered page -- a plain download is a 7KB shell -- so
# it is read here, where the page is rendered anyway.
_page_dates: list[str] = []

# Date fields only, never body text. Capital Group writes the day first
# ("04-06-2026 12:00"; "30-09-2026" proves the order).
_PAGE_DATE_DMY = [
    re.compile(r'<meta\b[^>]*\bname="article-date"[^>]*\bcontent="(\d{1,2})-(\d{1,2})-(20\d\d)', re.I),
    re.compile(r'<meta\b[^>]*\bcontent="(\d{1,2})-(\d{1,2})-(20\d\d)[^"]*"[^>]*\bname="article-date"', re.I),
]
_PAGE_DATE_YMD = [
    re.compile(r'<meta\b[^>]*\bproperty="article:published_time"[^>]*\bcontent="(20\d\d)-(\d\d)-(\d\d)', re.I),
    re.compile(r'<meta\b[^>]*\bcontent="(20\d\d)-(\d\d)-(\d\d)[^"]*"[^>]*\bproperty="article:published_time"', re.I),
]
# A page date this long after we first saw the row is not when it was
# published (same bound as scripts/refine_dates.py).
PAGE_DATE_MAX_DAYS_AFTER_SEEN = 7


def page_date(html: str) -> Optional[str]:
    """YYYY-MM-DD from the page's date metadata, or None."""
    found = [(y, m, d) for pat in _PAGE_DATE_DMY for d, m, y in pat.findall(html or "")]
    found += [(y, m, d) for pat in _PAGE_DATE_YMD for y, m, d in pat.findall(html or "")]
    for y, m, d in found:
        try:
            return datetime(int(y), int(m), int(d)).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def note_page_date(html: str) -> None:
    day = page_date(html)
    if day:
        _page_dates.append(day)


def fill_date_from_page(article: dict, day: Optional[str], today: str) -> bool:
    """Give an undated or year-only row the page's date; True if it changed.

    date_raw stays as the listing showed it and the old date moves to
    date_listed: fetch_articles compares the next listing against both, so the
    same piece is not read as a new issue (refine_dates.py does the same).
    """
    if not day or article.get("date_basis"):
        return False
    date = (article.get("date") or "").strip()
    raw = (article.get("date_raw") or "").strip()
    if date:
        if not (re.fullmatch(r"20\d\d", raw) and date == f"{raw}-01-01" and day[:4] == raw):
            return False
    latest = today
    try:
        seen = datetime.fromisoformat(article.get("fetched_at") or "")
        cap = (seen.astimezone(BJT) if seen.tzinfo else seen) + timedelta(days=PAGE_DATE_MAX_DAYS_AFTER_SEEN)
        latest = min(latest, cap.strftime("%Y-%m-%d"))
    except ValueError:
        pass
    if day > latest:
        return False
    article["date_listed"] = article.get("date")
    article["date"] = day
    article["date_basis"] = "page"
    return True


# Which path each _normalize_html call took, in call order: "primary",
# "fallback:<selector>" or "whole-page". A dead selector used to be invisible:
# the fallback returned navigation, cookie banners or a list of other
# articles' titles, which clears MIN_CONTENT_LENGTH and was saved as "ok".
# scripts/gmia-fetcher-health.py drains this around each probe attempt.
_extraction_paths: list[str] = []


def drain_extraction_paths() -> list[str]:
    """Return the paths recorded since the last drain, and clear them."""
    paths = list(_extraction_paths)
    _extraction_paths.clear()
    return paths


def _note_selector_result(matched: bool) -> None:
    """Record whether the article selector found anything (audit A3).

    The six extractors that parse HTML themselves never recorded this, so
    the classifier could not reach selector_miss for them -- the label that
    says a site has been redesigned. The store holds zero such rows, not
    because no site was redesigned but because these six could not say so.
    Same vocabulary as _normalize_html so the health email reads alike;
    they have no fallback ladder, so a miss is "miss", not "fallback:<sel>".
    """
    _extraction_paths.append("primary" if matched else "miss")


def _note_if_challenge(html: str) -> bool:
    """Note a bot-protection page once, wherever the HTML came from.

    Idempotent because the same HTML is examined twice on the browser path:
    _page_html sees it as it leaves the browser, and _normalize_html sees it
    again when the seven browser-driven extractors that parse through the
    shared path hand it over. Two hints would carry the same label and two
    recorded paths would say the extraction went wrong twice.
    """
    import failure_labels

    if not failure_labels.looks_like_challenge(html[:50000]):
        return False
    if not any(label == "blocked_by_bot_protection" for label, _ in _failure_hints):
        log.warning("  extraction: the page is a bot-protection challenge, not an article")
        _extraction_paths.append("challenge")
        note_failure_hint("blocked_by_bot_protection",
                          "challenge page served instead of the article")
    return True


def _page_html(page) -> str:
    """The HTML a browser rendered, checked before anyone parses it.

    The single door for Playwright-delivered HTML (audit A2). oaktree used
    to have no check at all: fetch_with_evidence records requests calls, so
    a browser fetch leaves no response behind, and oaktree parses the page
    itself instead of going through _normalize_html -- a Cloudflare page
    there came out labelled as a PDF problem. tests/test_page_html_choke
    _point.py fails if an extractor calls page.content() directly again.
    """
    html = page.content()
    _note_if_challenge(html)
    return html


def _normalize_html(html: str, selector: str) -> str:
    """Extract article text from HTML using CSS selectors, stripping boilerplate.

    Args:
        html: Raw HTML string.
        selector: CSS selector(s) for article content paragraphs.

    Returns:
        Cleaned text string. Falls back to broad selectors if primary yields nothing.
    """
    import failure_labels

    # The page itself is evidence, whatever delivered it. A fetcher that got
    # this HTML from Playwright leaves no response record for
    # fetch_with_evidence, so a Cloudflare interstitial used to fall through
    # every selector and be labelled selector_miss ("site redesigned") --
    # retried daily and retired in three nights, when the right label,
    # blocked_by_bot_protection, waits a week and retries four times.
    if _note_if_challenge(html):
        return ""

    soup = BeautifulSoup(html, "html.parser")

    # Remove boilerplate elements
    for tag in soup.select("nav, footer, header, script, style, .cookie, .modal, .pagination"):
        tag.decompose()

    # Try primary selector
    elements = soup.select(selector)
    path = "primary"
    if not elements:
        # Fallback selectors
        path = "whole-page"
        for fallback in ["article", "main", ".content", ".article-body"]:
            elements = soup.select(fallback)
            if elements:
                path = f"fallback:{fallback}"
                break
        log.warning("  extraction: selector %r matched nothing, used %s", selector, path)
    _extraction_paths.append(path)

    # get_text(" ", ...), not get_text(...): without a separator BeautifulSoup
    # concatenates the strings either side of an inline tag, so every bolded
    # number, linked phrase and italicised term in the corpus reached the LLM
    # fused to its neighbour -- "by75bpinSeptember", and in production
    # "theirConcentration", "bookExpert", "loseThough". This helper backs ~35
    # of the 42 sources. _extract_bridgewater_text and
    # _fetch_content_matthews_asia already passed a separator.
    #
    # The separator alone trades one artefact for another ("September .",
    # "the report , page 3"), so runs of whitespace collapse and the space
    # before closing punctuation goes with them. Element joins stay "\n":
    # that newline is the only paragraph boundary the LLM gets.
    if elements:
        text = "\n".join(_collapse_inline_spacing(el.get_text(" ", strip=True))
                          for el in elements)
    else:
        # No body container at all: what is left is navigation, footer and
        # banners, and it clears MIN_CONTENT_LENGTH. Returning it saved exactly
        # that as "ok" for troweprice, verdad-capital and research-affiliates
        # until 2026-09-13. "" lets the caller's length check refuse it.
        text = ""

    return text


# Closing punctuation only: an opening bracket or quote legitimately hugs the
# word that follows it, and separating those would be the same bug mirrored.
_SPACE_BEFORE_PUNCT = re.compile(r"\s+([.,;:!?%)\]}])")


def _paragraph_text(el) -> str:
    """One element's text with inline tags separated, as _normalize_html does.

    For fetchers that loop over paragraphs themselves. gsam, robeco, de-shaw
    and metlife-im called el.get_text(strip=True), so c149894's word-fusing
    fix never reached them ("by75bpinSeptember" in 9/9 de-shaw bodies).
    """
    return _collapse_inline_spacing(el.get_text(" ", strip=True))


def _collapse_inline_spacing(text: str) -> str:
    return _SPACE_BEFORE_PUNCT.sub(r"\1", re.sub(r"\s+", " ", text)).strip()


def _normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _bridgewater_gate_kind(text: str) -> str:
    """"gate" when the site is asking us to identify ourselves, else "".

    Audit A1 + A6. This used to also refuse a body containing "disclaimer",
    "privacy policy", "terms of use" or cookie-banner wording. That cost a
    real article on 2026-09-27: a 31,148-character note was dropped whole
    because it reads "In terms of use cases, investors can also...". The
    phrases are ordinary research prose -- 104 of the 1,548 stored bodies
    (7%) contain one, median length 11,594 characters -- and Bridgewater's
    own 19 stored articles contain none, so the rule had no win to weigh
    against that loss. Cookie banners and legal blocks are already removed
    by container, before this text exists (see the decompose list below),
    and the costs are not symmetric: letting a thin page through costs one
    model call, which stage 3 declines as disclaimer_only, while refusing a
    real one loses it.
    """
    lowered = _normalize_whitespace(text).lower()
    # A wall: the site is telling us to identify ourselves. Only these
    # justify access_denied.
    gate_markers = (
        "subscribe to read",
        "sign up to read",
        "register to continue",
        "register to read",
        "log in to continue",
        "log in to read",
    )
    return "gate" if any(marker in lowered for marker in gate_markers) else ""


def _looks_like_bridgewater_gate(text: str) -> bool:
    """True only for a gate, since 2026-09-27."""
    return bool(_bridgewater_gate_kind(text))


def _extract_bridgewater_text(html: str) -> Optional[str]:
    """Extract Bridgewater article text from article-like containers only."""
    soup = BeautifulSoup(html, "html.parser")

    for tag in soup.select(
        "nav, footer, header, script, style, .cookie, .modal, .pagination, "
        ".disclaimer, .subscribe, form, "
        # Post-2026-04 redesign emits non-article content as sibling
        # RichTextBody divs (legal disclaimer / cookie banner / browser
        # compatibility notice). Strip them so the .RichTextBody selector
        # below cleanly captures only the article body, and so the
        # gate-detection heuristic does not false-trigger on footer text.
        ".Disclaimer-text, .CookieBanner-text, .BrowserCompatibility-text"
    ):
        tag.decompose()

    selectors = [
        # Current Bridgewater site (post-2026-04 redesign): article body lives
        # in <div class="RichTextBody"> with sibling RichTextExpandable-* wrappers.
        # The plain ".RichTextBody" selector matches both p-nested and
        # raw-text variants observed across 6 sampled articles (3.9-24.5K chars);
        # the "p" variant misses articles where paragraphs aren't <p>-wrapped.
        ".RichTextBody",
        ".RichTextBody p",
        ".RichTextExpandable-shortDescription",
        ".RichTextExpandable",
        # Legacy selectors retained as fallback in case site rolls back.
        "article",
        "article p",
        "main article",
        "main article p",
        ".article-body",
        ".article-body p",
        ".rich-text",
        ".rich-text p",
        ".content-body",
        ".content-body p",
        ".body-content",
        ".body-content p",
        ".content",
        ".content p",
    ]

    # Whether any selector in the ladder matched at all: a body that was
    # found but rejected (too short, or a gate) is not a selector problem,
    # and labelling it selector_miss would point at the wrong repair.
    matched_any = False
    for selector in selectors:
        elements = soup.select(selector)
        if not elements:
            continue
        matched_any = True
        # Each element is normalised on its own; normalising the joined text
        # again would turn the "\n" paragraph boundaries back into spaces.
        text = "\n".join(_normalize_whitespace(el.get_text(" ", strip=True)) for el in elements)
        if len(text) < MIN_CONTENT_LENGTH:
            continue
        kind = _bridgewater_gate_kind(text)
        if kind == "gate":
            # The extractor is the only thing that can see this: the page is
            # a 200 with no challenge and no media player, so the evidence
            # layer has nothing to go on and the failure used to be filed as
            # body_too_short -- retried daily and re-queued on every code
            # change, for a page that wants a login.
            note_failure_hint("access_denied",
                              "registration/login wall in the article body")
        if kind:
            continue
        _note_selector_result(True)
        return text

    _note_selector_result(matched_any)
    return None


def _check_min_content_length(text: str, min_length: int = MIN_CONTENT_LENGTH) -> bool:
    """Check that extracted text meets minimum length threshold."""
    return len(text) > min_length


# Per-source minimum content thresholds. Overrides the global MIN_CONTENT_LENGTH
# for funds whose typical article body is meaningfully longer than 100 chars
# and where short pieces are non-research (video/podcast preview blurbs).
APOLLO_MIN_CONTENT = 1500  # Filter "In this episode..." video/podcast preview cards
MATTHEWS_MIN_CONTENT = 500  # Filter video/teaser pages whose only text is the ~300-char header lead



@contextlib.contextmanager
def isolated_content_dir(prefix: str = "gmia-") -> Iterator[Path]:
    """Send every extractor's writes to a fresh temporary directory for the
    duration of the block, and put CONTENT_DIR back afterwards -- also when the
    block raises.

    Writing the body is a side effect of calling an extractor: all of them do
    `CONTENT_DIR / f"{article['id']}.txt"` and `_atomic_write` it, reading the
    module global at call time. Only the nightly run should write there.
    Anything else that calls an extractor -- the health probe, the weekly
    content audit, compare_extractors -- has to redirect it, and until
    2026-10-01 each did so with its own copy of "save the global, patch it,
    restore it in a finally" (audit C3).

    That matters more than the orphan files it was found through. The probe
    fetches under made-up ids, so a missing redirect leaves stray files; the
    audit and compare_extractors fetch under the article's REAL id, so a
    missing redirect overwrites the stored body with tonight's re-fetch and
    nothing reports it.

    Not thread-safe, like the global it patches. Nesting is fine: each level
    restores what it found.
    """
    global CONTENT_DIR
    original = CONTENT_DIR
    with tempfile.TemporaryDirectory(prefix=prefix) as tmp:
        CONTENT_DIR = Path(tmp)
        try:
            yield CONTENT_DIR
        finally:
            CONTENT_DIR = original


def _atomic_write(path: Path, data: bytes) -> None:
    """Write data to path atomically via a temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp_path.write_bytes(data)
        os.replace(str(tmp_path), str(path))
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


# ---------------------------------------------------------------------------
# Per-source content fetchers
# ---------------------------------------------------------------------------

def _gmo_pdf_url(html: str, page_url: str) -> Optional[str]:
    """The article's PDF on a GMO page, or None.

    Until 2026-09-14 the fetcher took the first .pdf href on the page, which on
    a video page is the site-wide "Important Health Care Coverage" 1095-C form
    in nav.menu -- stored and summarised as the article. Links inside nav,
    header and footer are site-wide and never the article. The share bar's
    download button is the article's own PDF; 9 of 36 pages (7-year forecasts,
    EMD valuation updates) have no button and link the PDF in the text, so the
    first remaining link is the fallback.
    """
    soup = BeautifulSoup(html, "html.parser")
    for chrome in soup.select("nav, header, footer"):
        chrome.decompose()
    button = soup.select_one('.share-links a.downloadDocumentTracking[href*=".pdf"]')
    link = button or soup.select_one('a[href*=".pdf"]')
    return urljoin(page_url, link["href"]) if link else None


def _fetch_content_gmo(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch GMO article content: download PDF, extract text with pdfplumber."""
    import pdfplumber

    url = article["url"]
    log.info("  GMO: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS,
                            cookies={"GMO_region": "NorthAmerica"}, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  GMO: failed to fetch article page: %s", e)
        return None

    pdf_url = _gmo_pdf_url(resp.text, url)
    if not pdf_url:
        log.warning("  GMO: no article PDF on page %s", url)
        if "_inthenews" in url.rstrip("/").rsplit("/", 1)[-1]:
            # Press/podcast mentions (2026-09-23: Jeremy Grantham on The Diary
            # of a CEO): a bio and a paragraph about the appearance, never a
            # paper. Without this the labeller has nothing to go on and files
            # the page as body_too_short, which keeps retrying it.
            note_failure_hint("media_without_text",
                              "in-the-news mention page, no article PDF")
        return None

    log.info("  GMO: downloading PDF %s", pdf_url)
    try:
        pdf_resp = requests.get(pdf_url, headers=HEADERS,
                                cookies={"GMO_region": "NorthAmerica"}, timeout=60)
    except Exception as e:
        log.error("  GMO: failed to download PDF: %s", e)
        return None

    if not _validate_pdf_response(pdf_resp.status_code,
                                   pdf_resp.headers.get("Content-Type", ""),
                                   len(pdf_resp.content)):
        log.warning("  GMO: invalid PDF response (status=%d, type=%s, size=%d)",
                     pdf_resp.status_code,
                     pdf_resp.headers.get("Content-Type", ""),
                     len(pdf_resp.content))
        return None

    # Extract text with pdfplumber
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=True) as tmp:
            tmp.write(pdf_resp.content)
            tmp.flush()
            with pdfplumber.open(tmp.name) as pdf:
                text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    except Exception as e:
        log.error("  GMO: pdfplumber extraction failed: %s", e)
        return None

    if not _check_min_content_length(text):
        log.warning("  GMO: extracted text too short (%d chars)", len(text))
        return None

    # Save content
    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  GMO: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


_OAKTREE_OPENPDF = re.compile(r"openPDF\(['\"][^'\"]+['\"],\s*['\"]([^'\"]+\.pdf[^'\"]*)['\"]")
_OAKTREE_TRANSLATION = re.compile(r"_(jpn|krn|sc|tc)\.", re.IGNORECASE)


def _oaktree_pdf_url(html: str, page_url: str) -> Optional[str]:
    """The article's PDF on an Oaktree page: the English openPDF(...) target.

    The fetcher used to find this and then, in an `else` branch, overwrite it
    with the first .pdf href on the page. Memos link earlier memos in their
    text, so "Cockroaches in the Coal Mine" and "What's Going on in Private
    Credit?" were stored as "What Does the Market Know?", and "AI Hurtles
    Ahead" as "Something of Value"; a video page with no openPDF got the Form
    CRS. A live survey on 2026-09-14 found every one of the 15 PDF-bearing
    pages lists its PDF through openPDF, so there is no href fallback: no
    openPDF means no article PDF.
    """
    targets = _OAKTREE_OPENPDF.findall(html)
    if not targets:
        return None
    english = [t for t in targets if not _OAKTREE_TRANSLATION.search(t)]
    return urljoin(page_url, (english or targets)[0])


def _fetch_content_oaktree(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Oaktree article content: Playwright page -> find PDF URL -> download -> extract."""
    import pdfplumber
    from playwright.sync_api import sync_playwright

    url = article["url"]
    log.info("  Oaktree: fetching article page %s", url)

    try:
        with sync_playwright() as p:
            browser = gmia_compliance.launch(p)
            context = gmia_compliance.new_context(
                browser,
                user_agent=HEADERS["User-Agent"],
                viewport={"width": 1440, "height": 900},
            )
            page = context.new_page()
            playwright_nav.goto_with_fallback(page, url, wait_until="networkidle", timeout=30000)
            page.wait_for_timeout(3000)
            html = _page_html(page)
            browser.close()
    except Exception as e:
        log.error("  Oaktree: Playwright fetch failed: %s", e)
        return None

    pdf_url = _oaktree_pdf_url(html, url)
    if not pdf_url:
        log.warning("  Oaktree: no openPDF link on page %s", url)
        return None

    log.info("  Oaktree: downloading PDF %s", pdf_url)
    try:
        pdf_resp = requests.get(pdf_url, headers=HEADERS, timeout=60)
    except Exception as e:
        log.error("  Oaktree: failed to download PDF: %s", e)
        return None

    if not _validate_pdf_response(pdf_resp.status_code,
                                   pdf_resp.headers.get("Content-Type", ""),
                                   len(pdf_resp.content)):
        log.warning("  Oaktree: invalid PDF response (status=%d, type=%s, size=%d)",
                     pdf_resp.status_code,
                     pdf_resp.headers.get("Content-Type", ""),
                     len(pdf_resp.content))
        return None

    # Extract text with pdfplumber
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=True) as tmp:
            tmp.write(pdf_resp.content)
            tmp.flush()
            with pdfplumber.open(tmp.name) as pdf:
                text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    except Exception as e:
        log.error("  Oaktree: pdfplumber extraction failed: %s", e)
        return None

    if not _check_min_content_length(text):
        log.warning("  Oaktree: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Oaktree: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_aqr(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch AQR article content: Playwright -> extract HTML article body."""
    from playwright.sync_api import sync_playwright

    url = article["url"]
    log.info("  AQR: fetching article page %s", url)

    try:
        with sync_playwright() as p:
            browser = gmia_compliance.launch(p)
            context = gmia_compliance.new_context(
                browser,
                user_agent=HEADERS["User-Agent"],
                viewport={"width": 1440, "height": 900},
            )
            page = context.new_page()
            playwright_nav.goto_with_fallback(page, url, wait_until="networkidle", timeout=30000)
            page.wait_for_timeout(3000)
            html = _page_html(page)
            browser.close()
    except Exception as e:
        log.error("  AQR: Playwright fetch failed: %s", e)
        return None

    # div.article-page-body. The earlier list (.article-content p,
    # .article__body p, .research-detail p) matched nothing; stored bodies were
    # the <main> fallback with the unrendered "${ numberSection } ${ text }"
    # nav and the disclaimer section. div.article-page__body is one level too
    # high -- it also holds Related Thinking.
    text = _normalize_html(html, "div.article-page-body")

    if not _check_min_content_length(text):
        log.warning("  AQR: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  AQR: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_man(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Man Group article content: requests (SSR) -> extract HTML article body."""
    url = article["url"]
    log.info("  Man: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Man: failed to fetch article page: %s", e)
        return None

    # div.digital-article is the body. The earlier list (.field--body p,
    # .article-body p, .node__content p) matched nothing, and all 51 stored
    # bodies were the <main> fallback: breadcrumb first, disclaimer last.
    # div.paragraph-body is not a substitute -- it also wraps the header and
    # the Important information accordion.
    text = _normalize_html(resp.text, "div.digital-article")

    if not _check_min_content_length(text):
        log.warning("  Man: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Man: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

def _fetch_content_ark(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch ARK Invest article content from ark-invest.com.

    Cloudflare blocks most ARK article pages from this server. Until
    2026-10-01 a blocked page fell back to a "metadata_only" body built from
    the feed's title, category and one-line summary. Stage 3 declined every
    one of them -- 29 of 29: a title and a publisher blurb are not an article
    -- so the fallback produced no summary, only a stored body nobody read and
    the occasional model call that ended in a refusal. Removed by decision
    (audit E3, option A): a blocked page is now an ordinary content failure,
    labelled from the evidence (a 403 or a challenge page reads as
    blocked_by_bot_protection), and the article still appears on the page as
    title + link, exactly as before.
    """
    url = article["url"]
    log.info("  ARK: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except requests.exceptions.HTTPError as e:
        if e.response is not None and e.response.status_code == 403:
            log.warning("  ARK: blocked (HTTP 403) at %s", url)
            return None
        log.warning("  ARK: HTTP error fetching article: %s", e)
        return None
    except Exception as e:
        log.warning("  ARK: failed to fetch article page: %s", e)
        return None

    # Video pages carry their description in .single__content .wysiwyg; none of
    # the other selectors matched it, so the ten reachable "In The Know" pages
    # were stored as a bare title until 2026-09-14. The trailing "For more
    # updates, follow us on X ..." line is dropped. (Articles, white papers and
    # "Stock Stories" videos are Cloudflare-challenged from this server; a
    # challenge page matches nothing and is recorded as a failure.)
    text = _normalize_html(
        resp.text,
        ".single__content .wysiwyg p, article p, .post-content p, .entry-content p, .wp-block-paragraph",
    )
    text = "\n".join(line for line in text.split("\n")
                     if not line.lower().startswith("for more updates, follow us"))

    if not _check_min_content_length(text):
        log.warning("  ARK: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  ARK: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_bridgewater(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Bridgewater article content: requests (SSR) -> extract HTML article body.

    Most articles are publicly accessible despite the disclaimer on some pages.
    If a page returns a gate/registration form, the min content length check will reject it.
    """
    url = article["url"]
    log.info("  Bridgewater: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Bridgewater: failed to fetch article page: %s", e)
        return None

    text = _extract_bridgewater_text(resp.text)
    if text is None:
        log.warning("  Bridgewater: no article body found or page looks gated")
        return None

    if not _check_min_content_length(text):
        log.warning("  Bridgewater: extracted text too short (%d chars) — may be gated", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Bridgewater: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_cambridge(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Cambridge Associates article content: Playwright -> <main> paragraphs.

    wait_until="domcontentloaded", not networkidle: the site keeps beacons
    open and never idles out, so the 2026-09-20 weekly audit reported it as
    "now failing" on a 30s timeout while the page had long since rendered (it
    then succeeded 3/3 by hand, ~6.5s each). Measured across four stored
    articles, old wait vs new: byte-identical text (3,379 / 4,957 / 11,115 /
    8,300 chars), extraction path "primary" both ways, 4.0s instead of 5.5-9.3s.

    Deliberately NOT wait_for_selector("main p, article p"): two of those four
    pages never satisfy it -- Playwright does not consider their paragraphs
    visible -- and that version timed out on both, which would have broken two
    articles that work today.
    """
    from playwright.sync_api import sync_playwright

    url = article["url"]
    log.info("  Cambridge: fetching article page %s", url)

    try:
        with sync_playwright() as p:
            browser = gmia_compliance.launch(p)
            context = gmia_compliance.new_context(
                browser,
                user_agent=HEADERS["User-Agent"],
                viewport={"width": 1440, "height": 900},
            )
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)
            html = _page_html(page)
            browser.close()
    except Exception as e:
        log.error("  Cambridge: Playwright fetch failed: %s", e)
        return None

    text = _normalize_html(html, "main p, article p")

    if not _check_min_content_length(text):
        log.warning("  Cambridge: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Cambridge: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_wellington(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Wellington Management article content via Playwright (AEM site)."""
    from playwright.sync_api import sync_playwright

    url = article["url"]
    log.info("  Wellington: fetching article page %s", url)

    try:
        with sync_playwright() as p:
            browser = gmia_compliance.launch(p)
            context = gmia_compliance.new_context(
                browser,
                user_agent=HEADERS["User-Agent"],
                viewport={"width": 1440, "height": 900},
            )
            page = context.new_page()
            # AEM pages often have long-running analytics requests that never reach
            # networkidle; SSR content is fully present at load event
            resp = page.goto(url, wait_until="load", timeout=30000)
            page.wait_for_timeout(2000)
            html = _page_html(page)
            browser.close()
    except Exception as e:
        log.error("  Wellington: Playwright fetch failed: %s", e)
        return None

    if resp is not None and resp.status in (404, 410):
        # A withdrawn article: the "Page Not Found" page keeps its footer in
        # .cmp-text, so the selector below would save ~400 chars of copyright
        # text as ok (cancer-vaccines piece, 2026-10-25 audit).
        log.warning("  Wellington: HTTP %d (withdrawn article?)", resp.status)
        note_failure_hint("page_gone", f"HTTP {resp.status} at {url}")
        return None

    # AEM .cmp-text components hold the real article body
    text = _normalize_html(html, ".cmp-text p, [itemprop='articleBody'] p, .rich-text p")

    if not _check_min_content_length(text):
        log.warning("  Wellington: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Wellington: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_amundi(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Amundi Research Center article content via requests (public SSR site)."""
    url = article["url"]
    log.info("  Amundi: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Amundi: fetch failed: %s", e)
        return None

    text = _normalize_html(
        resp.text,
        ".article__body p, .article-body p, .content-body p, main p, article p",
    )

    if not _check_min_content_length(text):
        log.warning("  Amundi: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Amundi: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_troweprice(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch T. Rowe Price article content via Playwright (CSR site).

    wait_until="domcontentloaded": troweprice.com fires ~75 CSP-violation
    reports per load and some never settle, so networkidle is a coin flip
    (same root cause as the fetch_articles.fetch_troweprice fix, 2026-09-03).
    Observed here on 2026-08-30: attempt 1 timed out at 30s, attempt 2 recovered.
    """
    from playwright.sync_api import sync_playwright

    url = article["url"]
    log.info("  T.Rowe Price: fetching article page %s", url)

    html = ""
    for attempt in range(1, 3):
        try:
            with sync_playwright() as p:
                browser = gmia_compliance.launch(p)
                context = gmia_compliance.new_context(
                    browser,
                    user_agent=HEADERS["User-Agent"],
                    viewport={"width": 1440, "height": 900},
                )
                page = context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2000)
                html = _page_html(page)
                browser.close()
            break
        except Exception as e:
            log.warning("  T.Rowe Price: Playwright attempt %d failed: %s", attempt, e)
            if attempt == 2:
                log.error("  T.Rowe Price: all attempts failed, giving up")
                return None
            time.sleep(5)

    title = BeautifulSoup(html, "html.parser").title
    if title and "Page Not Found" in title.get_text(" ", strip=True):
        # Soft 404 for a withdrawn article. Its site-picker text is inside
        # div.grid-layout-container, so the selector below would match it.
        log.warning("  T.Rowe Price: page not found (withdrawn article?)")
        note_failure_hint("page_gone", "soft 404: 'T. Rowe Price Page Not Found'")
        return None

    text = _normalize_html(
        html,
        # Articles: div.article-lhs. Podcasts: div.grid-layout-container. The
        # list before 2026-09-13 (.beacon-article-body p, .article-content p,
        # [itemprop='articleBody'] p, main p) matched nothing on this AEM
        # page, which has no <main>; all 58 stored bodies were the whole page,
        # ending in the OneTrust cookie-preferences panel.
        ".article-lhs, .grid-layout-container",
    )

    if not _check_min_content_length(text):
        log.warning("  T.Rowe Price: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  T.Rowe Price: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_pimco(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch PIMCO article content via Playwright (CSR — Coveo-backed site).

    Coveo's analytics/tracking beacons keep firing, so the page never reaches
    networkidle (same root cause as the fetch_pimco listing fetcher fix,
    2026-07-19); wait_until="domcontentloaded" is required here too.
    """
    from playwright.sync_api import sync_playwright

    url = article["url"]
    log.info("  PIMCO: fetching article page %s", url)

    try:
        with sync_playwright() as p:
            browser = gmia_compliance.launch(p)
            context = gmia_compliance.new_context(
                browser,
                user_agent=HEADERS["User-Agent"],
                viewport={"width": 1440, "height": 900},
            )
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)
            html = _page_html(page)
            browser.close()
    except Exception as e:
        log.error("  PIMCO: Playwright fetch failed: %s", e)
        return None

    text = _normalize_html(html, "article p")

    if not _check_min_content_length(text):
        log.warning("  PIMCO: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  PIMCO: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_aberdeen(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Aberdeen Investments article content via Playwright (Next.js CSR)."""
    from playwright.sync_api import sync_playwright

    url = article["url"]
    log.info("  Aberdeen: fetching article page %s", url)

    try:
        with sync_playwright() as p:
            browser = gmia_compliance.launch(p)
            context = gmia_compliance.new_context(
                browser,
                user_agent=HEADERS["User-Agent"],
                viewport={"width": 1440, "height": 900},
            )
            page = context.new_page()
            playwright_nav.goto_with_fallback(page, url, wait_until="networkidle", timeout=30000)
            page.wait_for_timeout(2000)
            html = _page_html(page)
            browser.close()
    except Exception as e:
        log.error("  Aberdeen: Playwright fetch failed: %s", e)
        return None

    # RichText component holds article body. Exclude RichText_spacing-tight
    # variant which renders the legal disclosure footer, not article content.
    text = _normalize_html(
        html,
        "div[class*='RichText_sc-rich-text']:not([class*='spacing-tight']) p, "
        "div[class*='RichText_sc-rich-text']:not([class*='spacing-tight']) li",
    )

    if not _check_min_content_length(text):
        log.warning("  Aberdeen: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Aberdeen: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_pgim(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch PGIM article content via requests (SSR — AEM .cmp-text components)."""
    url = article["url"]
    log.info("  PGIM: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  PGIM: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, ".cmp-text p")

    if not _check_min_content_length(text):
        log.warning("  PGIM: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  PGIM: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_brookfield(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Brookfield Insights article content via requests (SSR — Drupal)."""
    url = article["url"]
    log.info("  Brookfield: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Brookfield: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, "article p")

    if not _check_min_content_length(text):
        log.warning("  Brookfield: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Brookfield: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


# Mailchimp blocks that share #templateFooter with the issue body.
_VERDAD_BOILERPLATE_PREFIXES = ("Want to change how you receive these emails", "Disclaimers:")


def _fetch_content_verdad(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Verdad Weekly Research content from its Mailchimp campaign page.

    Verdad froze its Squarespace archive after 2026-05-04 and now publishes
    only via the newsletter, so articles land on mailchi.mp. Those pages are
    table-based email HTML with no <p> tags — the body lives in
    <td class="mcnTextContent"> blocks.

    The template now renders the whole issue inside #templateFooter, beside
    the preferences and disclaimer blocks. Until 2026-09-13 #templateFooter
    was decomposed wholesale, which deleted the body; .mcnTextContent then
    matched nothing and the whole page was saved (archive-bar language picker
    plus one sentence). Only the preheader/header regions are dropped now, and
    the footer's boilerplate is removed block by block.
    """
    url = article["url"]
    log.info("  Verdad: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Verdad: fetch failed: %s", e)
        return None

    _soup = BeautifulSoup(resp.text, "html.parser")
    for _boilerplate in _soup.select("#templatePreheader, #templateHeader"):
        _boilerplate.decompose()
    for _block in _soup.select(".mcnTextContent"):
        if _block.get_text(" ", strip=True).startswith(_VERDAD_BOILERPLATE_PREFIXES):
            _block.decompose()
    text = _normalize_html(str(_soup), ".mcnTextContent")

    if not _check_min_content_length(text):
        log.warning("  Verdad: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Verdad: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_jpmam(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch J.P. Morgan AM article content via requests (SSR — AEM editorial-rich-text)."""
    url = article["url"]
    log.info("  JPMAM: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  JPMAM: fetch failed: %s", e)
        return None

    # Two templates live side by side (2026-12-22): older pages use
    # .jpm-am-editorial-rich-text-field, newer ones prefix it with "tf-" and
    # have no <article>/<main>, so a miss there saved 0 chars.
    text = _normalize_html(
        resp.text,
        ".jpm-am-editorial-rich-text-field p, .tf-jpm-am-editorial-rich-text-field p",
    )

    if not _check_min_content_length(text):
        log.warning("  JPMAM: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  JPMAM: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


# The disclaimer block Apollo appends to every insight page.
_APOLLO_BOILERPLATE_PREFIXES = ("The information herein is provided for educational purposes only",)


def _fetch_content_apollo(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Apollo Global Management article content via requests (SSR — AEM .cmp-text)."""
    url = article["url"]
    log.info("  Apollo: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Apollo: fetch failed: %s", e)
        return None

    # Drop the standard disclaimer block BEFORE extracting. It is ~4,200 chars
    # and on some pages it holds the only <p> tags, so ".cmp-text p" returned
    # the disclaimer, passed the length check, and was stored as the article
    # ("The Financing Gap in Sports", 2026-08-11 -- declined as
    # disclaimer_only). A length check cannot catch that; removing the block
    # can. Same move as verdad's Mailchimp footer.
    soup = BeautifulSoup(resp.text, "html.parser")
    for block in soup.select(".cmp-text"):
        if block.get_text(" ", strip=True).startswith(_APOLLO_BOILERPLATE_PREFIXES):
            block.decompose()
    cleaned = str(soup)

    text = _normalize_html(cleaned, ".cmp-text p")

    if not _check_min_content_length(text, APOLLO_MIN_CONTENT):
        # Written as a lead heading plus a "Key Takeaways" list: no <p> at all
        # once the disclaimer is gone, so read the blocks themselves.
        blocks = _normalize_html(cleaned, ".cmp-text")
        if len(blocks) > len(text):
            text = blocks

    if not _check_min_content_length(text, APOLLO_MIN_CONTENT):
        # Whitepapers and reports are a short excerpt plus a download button,
        # a custom element (<acl-apollo-button iconType="download" href=".pdf">)
        # rather than an <a>. Episode pages carry none and stay skipped.
        button = soup.select_one('acl-apollo-button[icontype="download"][href*=".pdf"]')
        pdf_text = _linked_article_pdf(button, url, article.get("title", ""), "Apollo")
        if pdf_text:
            text = pdf_text

    if not _check_min_content_length(text, APOLLO_MIN_CONTENT):
        log.warning("  Apollo: extracted text too short (%d chars, min %d filters video/podcast previews)",
                    len(text), APOLLO_MIN_CONTENT)
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Apollo: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_natixis(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Natixis Investment Managers article content via requests (SSR)."""
    url = article["url"]
    log.info("  Natixis IM: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Natixis IM: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, "main p")

    if not _check_min_content_length(text):
        log.warning("  Natixis IM: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Natixis IM: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_kkr(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch KKR Insights article content via requests (SSR — AEM .cmp-text).

    Listing page is Next.js CSR (fetch_articles uses Playwright), but
    article body is SSR-rendered in initial HTML under AEM standard
    `.cmp-text p` containers — same pattern as Apollo / JPMAM.
    """
    url = article["url"]
    log.info("  KKR: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  KKR: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, ".cmp-text p")

    if not _check_min_content_length(text):
        log.warning("  KKR: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  KKR: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_msci(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch MSCI Research & Insights article content (stock browser; requests gets the Akamai challenge).

    MSCI's article pages are SSR-rendered (despite the listing page being
    Next.js CSR — listing requires Playwright but article body is in initial
    HTML).

    There is no <article> and no semantic body class, only Tailwind utilities
    (div.ms-flex.ms-flex-col.ms-gap-4 also wraps sidebar product cards). The
    earlier "main article p" matched nothing, so every body was the <main>
    fallback -- which is the right content (title, byline, body, legal
    footer). <main> is named explicitly (2026-09-13) so the fallback WARN in
    gmia-fetcher-health does not fire for this source on every run.

    Gated research papers (2026-10-24): a /paper/ page whose button opens
    the "Unlock for free" form (formHandlerType "gated-pdf") shows only a
    preview, a form link and a disclaimer; the analysis step declined two
    such pages (10-07, 10-24). The page names the PDF it unlocks (pdfDamPath
    /content/dam/web/msci-com/.../paper/<slug>/<file>.pdf), and the form's
    "View PDF" link is the same path under /downloads/. For some papers that
    path answers without a session; for others it 307s back to the page until
    the visitor has unlocked research papers, and then msci_gate fills the
    form in a browser (or reuses a saved unlock). Decided 10-24 with the user,
    after filling the form once in their name: direct PDF first, the form as
    the fallback. Only a PDF in this page's own /paper/<slug>/ folder is used
    (the sidebar can promote other papers), and its lock type is read from the
    same button object (live: pdfDamPath, eventId, assetName, formHandlerType).
    If neither route gives a usable PDF nothing is stored and the paper is
    retried: the preview stored as "ok" was never fetched again and the
    analysis step declined it (review M2, 2026-10-24). The preview is kept
    only when the page names no single PDF of its own.
    """
    import msci_gate

    url = article["url"]
    log.info("  MSCI: fetching article page %s", url)

    # A plain requests.get gets Akamai's challenge page (2026-12-17); a stock
    # browser passes it. The whole page comes back so the gated-paper markers
    # below are still read from the full HTML.
    page = msci_gate.fetch_article_page(url)
    if page.failure:
        note_failure_hint(*page.failure)
        log.warning("  MSCI: article page not usable (%s): %s", page.failure[0], page.failure[1])
        return None
    page_html = page.html

    text = _normalize_html(page_html, "main")

    slug = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    gated = re.findall(r'pdfDamPath\\?"\s*:\s*\\?"(/content/dam/[^"\\]+\.pdf)\\?"[^{}]*?'
                       r'formHandlerType\\?"\s*:\s*\\?"gated-pdf', page_html)
    if "/paper/" in url and gated:
        own = sorted({p for p in gated if f"/paper/{slug}/" in p})
        if len(own) == 1:
            pdf_url = urljoin(url, own[0].replace("/content/dam/", "/downloads/", 1))
            body, path = None, "gated_pdf"
            try:
                pdf = requests.get(pdf_url, headers=HEADERS, timeout=60)
                if _validate_pdf_response(pdf.status_code, pdf.headers.get("Content-Type", ""),
                                          len(pdf.content)):
                    body = pdf.content
                else:
                    # requests follows the 307 back to the page, so the final 200 alone misleads
                    chain = " -> ".join(str(r.status_code) for r in [*pdf.history, pdf])
                    log.info("  MSCI: gated paper PDF not served directly (HTTP %s, %s); trying the form",
                             chain, pdf.headers.get("Content-Type", ""))
            except Exception as e:
                log.warning("  MSCI: gated paper PDF failed %s: %s", pdf_url, e)
            if body is None:
                body, path = msci_gate.fetch_gated_pdf(url, pdf_url), "gated_pdf_form"
            if body is None:
                log.warning("  MSCI: gated paper PDF download failed (direct and form) %s; nothing stored",
                            pdf_url)
                return None
            try:
                pdf_text = re.sub(r"[ \t]+", " ", _pdf_text(body)).strip()
            except Exception as e:
                log.warning("  MSCI: gated paper PDF extraction failed %s: %s", pdf_url, e)
                return None
            if not _check_min_content_length(pdf_text):
                log.warning("  MSCI: gated paper PDF text too short (%d chars) %s", len(pdf_text), pdf_url)
                return None
            log.info("  MSCI: gated paper, body read from %s", pdf_url)
            _extraction_paths.append(path)
            text = f"{article.get('title', '')}\n\n{pdf_text}".strip()
        else:
            log.warning("  MSCI: gated paper but %d PDFs in /paper/%s/; preview kept", len(own), slug)

    if not _check_min_content_length(text):
        log.warning("  MSCI: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  MSCI: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


_fetch_content_msci.code_deps = ("msci_gate",)   # see code_version_for


def _fetch_content_janus_henderson(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Janus Henderson article content via requests (SSR — WordPress).

    Article body is SSR-rendered in initial HTML; `main p` captures the full
    body paragraphs, stripping navigation and boilerplate sidebars.
    """
    url = article["url"]
    log.info("  Janus Henderson: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Janus Henderson: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, "main p")

    if not _check_min_content_length(text):
        log.warning("  Janus Henderson: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Janus Henderson: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


_NEXT_PUSH_PREFIX = "self.__next_f.push("


def _next_flight_payload(html: str) -> str:
    """Concatenate the string chunks of a Next.js App Router flight payload.

    Each chunk is a ``<script>self.__next_f.push([1, "..."])</script>``; the
    argument is a JSON array, so it is decoded with json rather than a regex
    over an escaped string literal. Chunks split mid-tag, so they are joined
    before any HTML parsing. Returns "" when the page has no payload.
    """
    chunks = []
    for script in BeautifulSoup(html, "html.parser").find_all("script"):
        code = (script.string or "").strip()
        if not (code.startswith(_NEXT_PUSH_PREFIX) and code.endswith(")")):
            continue
        try:
            arr = json.loads(code[len(_NEXT_PUSH_PREFIX):-1])
        except ValueError:
            continue
        if isinstance(arr, list) and len(arr) > 1 and isinstance(arr[1], str):
            chunks.append(arr[1])
    return "".join(chunks)


def _fetch_content_researchaffiliates(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Syzygy Asset Management (ex-Research Affiliates) content via requests.

    2026-08 rename: article bodies moved to syzygyassetmanagement.com.
    Requests follows the 302 from the old host.

    The article page is now a Next.js App Router shell: the static HTML holds
    navigation, a "Loading..." placeholder and the footer, and the body is an
    HTML string inside ``self.__next_f.push([1, "..."])`` script payloads.
    ``div.rendered-html``, the selector used until 2026-09-13, no longer
    exists, so every article fell back to the whole page and the shell was
    saved as "ok" (9 of 19 stored bodies are navigation and author blocks).

    Paragraphs are ``p.ckeditor-paragraph`` with show-when-logged-in /
    show-when-logged-out classes. All of them are kept: in article 1122 the
    lede is marked logged-out only and the logged-in paragraphs do not repeat
    it (checked live 2026-09-13), so filtering on visibility drops the lede.
    """
    url = article["url"]
    log.info("  Research Affiliates: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Research Affiliates: fetch failed: %s", e)
        return None

    text = _normalize_html(
        _next_flight_payload(resp.text),
        "p.ckeditor-paragraph",
    )

    if not _check_min_content_length(text):
        log.warning("  Research Affiliates: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Research Affiliates: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_gsam(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Goldman Sachs Asset Management article content via requests (SSR).

    GSAM migrated to a SPA — the article body is no longer SSR'd. The page
    HTML only contains footer disclaimers inside <main>. Fallback: use the
    summaryDescription + summaryTeaserText fields passed through from the
    search API in fetch_articles.fetch_gsam (stored as article['gsam_summary']).
    """
    url = article["url"]
    log.info("  GSAM: fetching article page %s", url)

    text = ""
    page = None
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        page = resp.text
    except requests.RequestException as e:
        log.error("  GSAM: fetch failed: %s", e)
    if page is not None:
        # Separate from the request: an extraction bug must not read in the
        # log as a network failure (both fall back to the API summary).
        try:
            soup = BeautifulSoup(page, "html.parser")
            for tag in soup.select("nav, footer, header, script, style, aside, "
                                   ".footer-disclosure-text"):
                tag.decompose()
            paragraphs = soup.select("main p")
            _note_selector_result(bool(paragraphs))
            text = "\n".join(t for t in map(_paragraph_text, paragraphs) if t)
        except Exception as e:
            log.error("  GSAM: extraction failed (%s): %s", type(e).__name__, e)

    if not _check_min_content_length(text):
        summary = article.get("gsam_summary", "")
        if _check_min_content_length(summary):
            log.info("  GSAM: HTML body empty (SPA), using API summary (%d chars)", len(summary))
            content_path = CONTENT_DIR / f"{article['id']}.txt"
            _atomic_write(content_path, summary.encode("utf-8"))
            # The search API's description, not the article: limited, like ARK's RSS summary.
            return (content_path, "metadata_only")
        else:
            log.warning("  GSAM: extracted text too short (%d chars, summary %d chars)",
                        len(text), len(summary))
            note_failure_hint("body_rendered_client_side",
                              f"no body in the HTML ({len(text)} chars) and no API summary to stand in")
            return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  GSAM: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_robeco(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Robeco Insights article content via requests (SSR).

    Listing page is Nuxt.js SPA (fetch_articles uses Playwright), but article
    body is SSR-rendered in the initial HTML; `main p` captures the article
    body after stripping nav/footer/aside boilerplate.
    """
    url = article["url"]
    log.info("  Robeco: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Robeco: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup.select("nav, footer, header, script, style, aside"):
        tag.decompose()

    paragraphs = soup.select("main p")
    _note_selector_result(bool(paragraphs))
    text = "\n".join(t for t in map(_paragraph_text, paragraphs) if t)

    if not _check_min_content_length(text):
        log.warning("  Robeco: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Robeco: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_de_shaw(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch D. E. Shaw Library article content via requests (SSR — Next.js).

    Listing page is Next.js CSR (fetch_articles uses Playwright), but article
    body is SSR-rendered in the initial HTML. Paragraphs live inside
    `div[class*='Blogs_']` (CSS-modules hashed prefix) containers; the trailing
    legal disclosure block uses `p.Blogs_MILegal__*` and must be excluded —
    otherwise ~12% of the saved text is copyright/jurisdiction boilerplate.
    """
    url = article["url"]
    log.info("  D. E. Shaw: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  D. E. Shaw: fetch failed: %s", e)
        return None

    note_page_date(resp.text)
    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup.select("nav, footer, header, script, style, aside"):
        tag.decompose()

    paragraphs = soup.select("div[class*='Blogs_'] p:not([class*='MILegal'])")
    _note_selector_result(bool(paragraphs))
    text = "\n".join(t for t in map(_paragraph_text, paragraphs) if t)

    if not _check_min_content_length(text):
        log.warning("  D. E. Shaw: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  D. E. Shaw: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_metlife_im(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch MetLife Investment Management article content via requests (SSR).

    Replaced `_fetch_content_pinebridge` on 2026-07-27 when the source moved to
    MetLife IM (see fetch_articles.fetch_metlife_im). Every article also
    carries a ~11k-char `terms-of-use-legalText` block plus a
    `terms-of-use-staticText` block — identical boilerplate on all pages, so
    they are stripped before extraction to keep the summariser from drowning
    in disclaimer text.

    Updated 2026-08-03 for the move to www.metlife.com/investments/en-us/:
    pages are now behind the disclaimer cookie gate (see METLIFE_COOKIES), and
    the body container narrowed to `div.read-more-section.richtext` — the bare
    `div.richtext` selector also matches the page's empty search widget, whose
    "Sorry, we couldn't find any results matching" placeholder would otherwise
    lead the extracted text.

    Deliberately no `main p` fallback: the pages that lack a read-more section
    are PDF-teaser stubs (e.g. the monthly Pension Funding Status), where
    `main p` yields a 260-400 char blurb — over MIN_CONTENT_LENGTH, so it would
    be stored and summarised as if it were the research itself. The real
    content is the linked PDF, which is read since 2026-09-15: the PDF behind a
    "Download ..." button in <main> (ten quarterly reviews, pension funding
    statuses and a chartbook had been permafail), if its opening matches the
    title. No such PDF still returns None.

    2026-11-07: new articles also come on a second template with no read-more
    section; their body is `main div.richtext` (tests/test_metlife_new_template.py).
    It is read only on a page without a Download button, at
    METLIFE_TEMPLATE_BODY_MIN chars or more, and when the request was not
    redirected (the home page's cards would pass the length).
    """
    url = article["url"]
    log.info("  MetLife IM: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, cookies=METLIFE_COOKIES, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  MetLife IM: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup.select("nav, footer, header, script, style, aside, "
                            "div[class*='terms-of-use'], div[class*='disclaimer']"):
        tag.decompose()

    def _join(paragraphs) -> str:
        kept = []
        for p in paragraphs:
            para = _paragraph_text(p)
            if not para:
                continue
            # Same disclaimer, sometimes inlined in the body under a "Disclosure"
            # heading run together with the text (9.3k of 30.5k chars on the
            # 2026-07-20 Global Risks piece).
            if para.lower().startswith("disclosure"):
                continue
            kept.append(para)
        return "\n".join(kept)

    paragraphs = soup.select("div.read-more-section.richtext p")
    # New template (first seen 2026-11-07): no read-more section, the body is
    # the richtext block in <main>. The search widget is also a richtext.
    template_body = [] if paragraphs else [
        p for p in soup.select("main div.richtext p")
        if not p.find_parent(class_=re.compile("navigation-search"))]
    _note_selector_result(bool(paragraphs or template_body))
    text = _join(paragraphs)

    if not _check_min_content_length(text):
        button = next((a for a in soup.select('main a[href*=".pdf"]')
                       if a.get_text(" ", strip=True).lower().startswith("download")), None)
        if button is None:
            # A PDF-led page's richtext is a lead (267-579 chars measured), so
            # the template body counts only without a Download button, only at
            # article length, and only on the page asked for: dead pinebridge
            # URLs redirect to the home page, whose card blurbs measured 1,024.
            body = _join(template_body)
            text = body if (len(body) >= METLIFE_TEMPLATE_BODY_MIN
                            and _url_key(resp.url) == _url_key(url)) else ""
        else:
            text = _linked_article_pdf(button, url, article.get("title", ""),
                                       "MetLife IM", cookies=METLIFE_COOKIES)

    if not _check_min_content_length(text):
        log.warning("  MetLife IM: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  MetLife IM: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_ares(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Ares Management Perspectives article content via requests (SSR — AEM .cmp-text).

    Same AEM-standard `.cmp-text p` pattern as Apollo / KKR / JPMAM — body
    paragraphs are SSR-rendered in initial HTML. The /perspectives listing
    itself is gated by a country+role attestation modal (fetch_articles
    bypasses via sitemap.xml), but individual article pages serve their
    body unconditionally.
    """
    url = article["url"]
    log.info("  Ares: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Ares: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, ".cmp-text p")

    if not _check_min_content_length(text):
        log.warning("  Ares: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Ares: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


_MATTHEWS_DISCLAIMER = "The views and information discussed in this report"


def _pdf_text(content: bytes) -> str:
    """Text of a PDF's pages, joined by newlines."""
    import io
    import pdfplumber
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        return "\n".join(page.extract_text() or "" for page in pdf.pages)


PDF_TITLE_MIN_OVERLAP = 0.75


def _pdf_matches_title(pdf_head: str, title: str) -> bool:
    """Whether a PDF's opening is recognisably the article with this title.

    Word overlap, not an exact match: PDFs reorder and respell their titles
    ("Equity Market Review Q2 2026" for "Q2 2026 Equity Market Review",
    "Chart Book" for "Chartbook"), and metlife's own page title reads
    "Pending Funding Status" over a PDF headed "Pension Funding Status". The
    ten metlife PDFs measured 0.80-1.00 on 2026-09-15.
    """
    title_words = set(re.findall(r"[a-z0-9]{2,}", (title or "").lower()))
    if not title_words:
        return False
    head_words = set(re.findall(r"[a-z0-9]{2,}", (pdf_head or "").lower()))
    return len(title_words & head_words) / len(title_words) >= PDF_TITLE_MIN_OVERLAP


def _linked_article_pdf(link, page_url: str, title: str, label: str, cookies=None) -> str:
    """Text of the PDF behind `link` if it is this article; "" otherwise.

    The caller chooses which link is the article's own (matthews: the first
    PDF in <main>; metlife: a "Download ..." button). The first 2,000 chars
    must pass _pdf_matches_title, so a factsheet or brochure never stands in.
    """
    if link is None or not title:
        return ""
    pdf_url = urljoin(page_url, link["href"])
    try:
        resp = requests.get(pdf_url, headers=HEADERS, cookies=cookies, timeout=60)
    except Exception as e:
        log.warning("  %s: PDF download failed %s: %s", label, pdf_url, e)
        return ""
    if not _validate_pdf_response(resp.status_code, resp.headers.get("Content-Type", ""),
                                  len(resp.content)):
        return ""
    try:
        text = _pdf_text(resp.content)
    except Exception as e:
        log.warning("  %s: PDF extraction failed %s: %s", label, pdf_url, e)
        return ""
    if not _pdf_matches_title(text[:2000], title):
        log.warning("  %s: linked PDF %s does not open with the article title; not used", label, pdf_url)
        note_failure_hint("pdf_not_usable", f"linked PDF does not match the title: {pdf_url}")
        return ""
    log.info("  %s: article body read from linked PDF %s", label, pdf_url)
    _extraction_paths.append("linked_pdf")
    return text


def _fetch_content_matthews_asia(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Matthews Asia Insights article content via requests (SSR).

    Article bodies are SSR-rendered inside <main>, but the template varies:
    long-form pieces use div.article_body-content, transcript pages use a
    section.module_spacing block. Plain "main p" therefore captures the body
    across templates — but also two boilerplate blocks that live in <main>:
      - the fixed ~1.3K-char legal disclaimer (a section.module_spacing whose
        text begins "The views and information discussed in this report"), and
      - "related insights" card teasers in a.item.
    Both are stripped here. The disclaimer strip is text-scoped (only the
    module_spacing section that holds it) so the transcript template's own
    module_spacing body survives. Video/teaser pages carry only the ~300-char
    header lead; they fall below MATTHEWS_MIN_CONTENT and are skipped (same
    intent as the Apollo podcast-preview filter).
    """
    url = article["url"]
    log.info("  Matthews Asia: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Matthews Asia: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup.select("nav, footer, header, script, style, a.item"):
        tag.decompose()
    for sec in soup.select("section.module_spacing"):
        if _MATTHEWS_DISCLAIMER in sec.get_text(" ", strip=True):
            sec.decompose()

    paragraphs = soup.select("main p")
    _note_selector_result(bool(paragraphs))
    text = "\n".join(
        p.get_text(" ", strip=True) for p in paragraphs if p.get_text(" ", strip=True)
    )

    if not _check_min_content_length(text, MATTHEWS_MIN_CONTENT):
        # A Perspective can be a lead plus a "Read Now" PDF ("China Innovation:
        # Completing Global Innovation...", 11 pages). Video pages link none.
        text = _linked_article_pdf(soup.select_one('main a[href*=".pdf"]'), url,
                                   article.get("title", ""), "Matthews Asia") or text

    if not _check_min_content_length(text, MATTHEWS_MIN_CONTENT):
        log.warning("  Matthews Asia: extracted text too short (%d chars, min %d "
                    "filters video/teaser pages)", len(text), MATTHEWS_MIN_CONTENT)
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Matthews Asia: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_capital_group(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Capital Group ('Capital Ideas') article content via Playwright.

    Article pages are CSR (the requests-only HTML is a ~7KB shell — same
    DataDog/mPulse/Evidon beacon stack as the listing). Body renders after
    domcontentloaded; AEM standard `.cmp-text p` containers hold the article
    text (same selector family as Apollo/KKR/JPMAM, but those serve SSR while
    Capital Group needs a browser to hydrate).
    """
    from playwright.sync_api import sync_playwright

    url = article["url"]
    log.info("  Capital Group: fetching article page %s", url)

    try:
        with sync_playwright() as p:
            browser = gmia_compliance.launch(p)
            context = gmia_compliance.new_context(
                browser,
                user_agent=HEADERS["User-Agent"],
                viewport={"width": 1440, "height": 900},
            )
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(4000)
            html = _page_html(page)
            browser.close()
    except Exception as e:
        log.error("  Capital Group: Playwright fetch failed: %s", e)
        return None

    note_page_date(html)
    text = _normalize_html(html, ".cmp-text p")

    if not _check_min_content_length(text):
        log.warning("  Capital Group: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Capital Group: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_acadian_asset(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Acadian Asset Management article content via requests (SSR).

    The insights listing is client-rendered (fetch_articles uses Playwright),
    but the article body itself is SSR in the initial HTML — same split as
    KKR / MSCI. Body lives in a single `div.long-form__main` (rich-text)
    container. Selecting `main p` would double-count text because html.parser
    nests the article's paragraphs inside one malformed outer <p>; selecting
    the container once yields the deduplicated body.

    The monthly Quick Takes use a second layout, `div.short-form__main` (text
    column + chart column). Until 2026-09-13 only the long-form container was
    listed, so every Quick Take fell back to <main>: a list of other Quick
    Take titles on the older markup (9 of 15 stored bodies, ~480 chars) and a
    ~5,000-char disclaimer on the current one.
    """
    url = article["url"]
    log.info("  Acadian: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Acadian: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, "div.long-form__main, div.short-form__main")

    if not _check_min_content_length(text):
        log.warning("  Acadian: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Acadian: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_lazard_am(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Lazard Asset Management article content via requests (SSR — AEM .cmp-text).

    Individual article pages are server-rendered using the same AEM .cmp-text
    pattern as Ares / Apollo. A plain requests.get suffices; no Playwright needed.

    List items are body text. "Behind the Headlines" is a weekly list of
    bullets in .cmp-text <ul><li>; with only ".cmp-text p" every issue was
    stored as the series intro plus the disclaimer, and stage 3 declined 26 of
    them (2026-09-13). Research pieces also gain their bulleted passages. No
    .cmp-text li on the site contains a <p> (all 53 stored URLs checked), so
    selecting both does not double any text.
    """
    url = article["url"]
    log.info("  Lazard: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Lazard: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, ".cmp-text p, .cmp-text li")

    if not _check_min_content_length(text):
        log.warning("  Lazard: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Lazard: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_rothschild_co_am(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Rothschild & Co Asset Management article content via requests (SSR).

    Although the candidate notes flagged EC2-403 on article pages, plain
    requests.get now returns HTTP 200 for the insight bodies. The article body
    lives in <article> with <p> paragraphs (verified 1.9K–50K chars across the
    sampled insights). _normalize_html falls back to article/main/.content if
    the primary "article p" selector yields nothing.
    """
    url = article["url"]
    log.info("  Rothschild: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Rothschild: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, "article p")

    if not _check_min_content_length(text):
        log.warning("  Rothschild: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Rothschild: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_goehring_rozencwajg(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Goehring & Rozencwajg article content via requests (SSR — HubSpot CMS).

    Article body renders server-side inside <main p>; confirmed ~47k chars typical.
    """
    url = article["url"]
    log.info("  G&R: fetching article page %s", url)

    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  G&R: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, "main p")

    if not _check_min_content_length(text):
        log.warning("  G&R: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  G&R: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_principal_am(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Principal Asset Management article content via requests (SSR article pages).

    The listing page is a Coveo-driven SPA, but individual article pages are plain
    server-rendered HTML (httpx 200), so no browser is needed for the body.
    """
    url = article["url"]
    log.info("  Principal AM: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Principal AM: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, ".article-body, main article, main p, article p")
    if not _check_min_content_length(text):
        log.warning("  Principal AM: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Principal AM: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_cohen_steers(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Cohen & Steers article content via Playwright (Cloudflare-gated bodies).

    Article pages sit behind the same CF challenge as the listing, so httpx 403s;
    a real browser renders the body. Reuses fetch_articles._get_playwright_page.
    """
    url = article["url"]
    log.info("  Cohen & Steers: fetching article page %s", url)
    try:
        from fetch_articles import _get_playwright_page
        html = _get_playwright_page(url, wait_until="domcontentloaded", wait_ms=3000)
    except Exception as e:
        log.error("  Cohen & Steers: fetch failed: %s", e)
        return None
    if not html:
        return None

    text = _normalize_html(html, ".article-body, article p, main p")
    if not _check_min_content_length(text):
        log.warning("  Cohen & Steers: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Cohen & Steers: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_franklin_templeton(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Franklin Templeton article content via Playwright (Angular JS-SPA).

    Like the listing, article pages are client-rendered: `requests` returns the same
    ~2.7KB Angular shell (HTTP 200, zero paragraphs), so a headless browser is
    required for the body. There is no WAF and the app never reaches networkidle, so
    wait_until='domcontentloaded' plus a short settle is enough. The body renders
    into `main` (no `<article>` element exists on these pages), hence the `main p`
    selector. Verified live 2026-07-28: 11.8K chars from a research post.

    A "Download complete PDF" button means the article is that PDF (2026-10-24,
    decided with the user): the Animoca tokenization series renders only a
    series introduction and the disclosure, and all three parts were declined.
    Ordinary posts with the button get the complete report (US Treasuries: 63K
    chars vs 13.7K on the page). _linked_article_pdf keeps the page unless the
    PDF opens with the title; "Download this article" links point at other
    parts of a series and are not used.
    """
    url = article["url"]
    log.info("  Franklin Templeton: fetching article page %s", url)
    try:
        from fetch_articles import _get_playwright_page
        html = _get_playwright_page(url, wait_until="domcontentloaded", wait_ms=4000)
    except Exception as e:
        log.error("  Franklin Templeton: fetch failed: %s", e)
        return None
    if not html:
        return None

    # Key points live in <li> ("Quick Thoughts" posts are an intro <p> plus
    # takeaway bullets); "main p" alone stored four articles as intro +
    # disclosures. A list item holding a nested <p> or <li> is skipped -- its
    # children are selected themselves and would otherwise appear twice.
    text = _normalize_html(html, "main p, main li:not(:has(p)):not(:has(li))")
    button = next((a for a in BeautifulSoup(html, "html.parser").select('main a[href*=".pdf"]')
                   if a.get_text(" ", strip=True).lower().startswith("download complete pdf")), None)
    if button is not None:
        pdf_text = _linked_article_pdf(button, url, article.get("title", ""), "Franklin Templeton")
        if _check_min_content_length(pdf_text):
            text = pdf_text
    if not _check_min_content_length(text):
        log.warning("  Franklin Templeton: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Franklin Templeton: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_partners_group(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Partners Group Perspectives article content via requests (SSR).

    Article pages are plain server-rendered HTML (same as the listing), so no
    browser is needed. There is no `<article>` element; the body lives in
    `div.rte` blocks. `.rte p` rather than `main p` matters: `main` also carries
    the boilerplate legal/risk disclaimer that trails every piece (~5K chars of
    "principal loss is possible; leverage risk; ..."), which would dilute the LLM
    summaries. A comma-joined fallback would not help — `_normalize_html` unions
    both selectors and would pull the disclaimer back in — so we rely on its
    generic article/main fallback if a page ever skips the rich-text component.
    Verified live 2026-08-01: 13.7K chars from the 2026 Mid-Year Outlook.
    """
    url = article["url"]
    log.info("  Partners Group: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Partners Group: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, ".rte p")
    if not _check_min_content_length(text):
        log.warning("  Partners Group: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Partners Group: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_blue_owl_capital(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Blue Owl Capital Insights article content via requests (SSR).

    Insight pages are plain server-rendered HTML. The body lives in
    `.insights-content-wysiwyg` paragraph blocks; `.article__content p` /
    `article p` would also match, but those wrappers additionally carry the
    boilerplate legal disclaimer that trails every piece (~6K chars of "not a
    recommendation or solicitation ... Copyright(c) Blue Owl Capital Inc.")
    plus the "July 14, 2026|1min read" byline row, which would dilute the LLM
    summaries. `_normalize_html`'s generic article/main fallback covers any
    page that skips the wysiwyg component.
    Verified live 2026-08-06: 10.1K chars from the continuation-vehicles piece.

    "Executive Perspectives" video pages (2026-09-23 Anaplan piece) put their
    substance -- three "key takeaways" paragraphs -- in a separate
    `paragraph--type--insights-executive-summary` component, and their
    third-party disclaimer sits in a wysiwyg block, so the wysiwyg selector
    alone stored 846 chars of intro + disclaimer and stage 3 refused it. The
    selector therefore takes both components, in document order. Verified live
    2026-09-25: Anaplan 846 -> 2860 chars with all three takeaways; the
    long-form mid-year-focus piece keeps every line and gains its five
    takeaway bullets; a page without the component is byte-identical.
    """
    url = article["url"]
    log.info("  Blue Owl: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Blue Owl: fetch failed: %s", e)
        return None

    text = _normalize_html(
        resp.text, ".paragraph--type--insights-executive-summary p, .insights-content-wysiwyg p")
    if not _check_min_content_length(text):
        log.warning("  Blue Owl: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Blue Owl: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_loomis_sayles(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Loomis Sayles Insights article content via requests (SSR WordPress).

    Insight pages are server-rendered WordPress; the body is the standard
    `div.entry-content`. `main p` also works but additionally picks up the
    trailing "Subscribe to our 'In Short' research notes" CTA row, so we scope
    to the post container. The compliance disclaimer and the numeric tracking
    code that end every piece do live inside `.entry-content`, but they run a
    few hundred chars at most against multi-thousand-char bodies, so they are
    not worth a second pass. `_normalize_html`'s generic article/main fallback
    covers any page that skips the WordPress theme wrapper.
    Verified live 2026-08-08: 3.3K-8.1K chars across 4 recent insights.
    """
    url = article["url"]
    log.info("  Loomis Sayles: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Loomis Sayles: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, ".entry-content p")
    if not _check_min_content_length(text):
        log.warning("  Loomis Sayles: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Loomis Sayles: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_resonanz_capital(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Resonanz Capital Insights article content via requests (SSR HubSpot).

    Insight pages are server-rendered HubSpot blog posts; the body lives in the
    `#hs_cos_wrapper_post_body` rich-text span. `main p` also works but adds the
    listing summary line and the "5 min read |Jul 23, 2026" meta row above the
    body, so we scope to the post-body wrapper. `_normalize_html`'s generic
    article/main fallback covers any page that skips the HubSpot wrapper.
    Verified live 2026-08-09: 4.6K-6.8K chars across 4 recent insights.
    """
    url = article["url"]
    log.info("  Resonanz: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Resonanz: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, "#hs_cos_wrapper_post_body p")
    if not _check_min_content_length(text):
        log.warning("  Resonanz: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Resonanz: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _baillie_gifford_transcript(html: str) -> str:
    """The interview text of a video ic-article, or "".

    2026-10-28 two Vinted interview pages were saved as the "Watch ... here"
    line plus the author bio (280 chars) and declined by the summariser. The
    whole interview (26K chars) is on the page in <section aria-label=
    "Transcript"> -- as HTML-escaped text, so `main p` matches none of it. The
    aria-label, not the CSS-module class, is the stable handle. A transcript in
    real <p> tags is already in `main p` and is left alone.
    """
    soup = BeautifulSoup(html, "html.parser")
    section = soup.select_one('section[aria-label="Transcript"]')
    if section is None or section.find("p") is not None:
        return ""
    inner = BeautifulSoup("".join(section.strings), "html.parser")  # escaped HTML, not prose
    paras = (_paragraph_text(p) for p in inner.find_all("p"))
    return "\n".join(t for t in paras if t)


def _fetch_content_baillie_gifford(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Baillie Gifford insights article content via requests (SSR — Next.js).

    ic-article pages are server-rendered; the body paragraphs live under `main`
    inside CSS-module-hashed wrappers (`ArticleBody_body__XXXXX`), so any
    class-based selector would break on the next site rebuild — `main p` is the
    only stable handle. It picks up the standard "your capital is at risk"
    lead-in and the FinSA/regulatory disclaimer tail alongside the body, which
    is acceptable noise relative to the 5-10K chars of actual commentary.
    Verified live 2026-08-13: 9.3K chars on the Q3 "Charting the trends beyond
    AI" piece.
    """
    url = article["url"]
    log.info("  Baillie Gifford: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Baillie Gifford: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, "main p")
    transcript = _baillie_gifford_transcript(resp.text)
    if transcript:
        text = f"{text}\n{transcript}" if text else transcript
    if not _check_min_content_length(text):
        log.warning("  Baillie Gifford: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Baillie Gifford: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_mfs(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch MFS Investment Management insight content via requests (SSR — AEM).

    The listing comes from MFS's Solr search API (see fetch_articles), but the
    article pages themselves are plain AEM server-rendered HTML: the body lives
    in `rich-text` containers under `article`, so `article p` is enough and
    matches what `main p` would return on every page checked. Verified live
    2026-09-06: 7.5K chars on "Municipals: The Hidden Costs of a Passive
    Approach", 9.4K on Week in Review, 11.6K on the target-date-funds piece.

    2026-11-07: some pages are hubs whose report is a PDF ("Portfolio
    Perspectives // Q4 2026": 515 chars of intro + authors + contents, the
    report behind a "Read Now" button). Below hub_body_max the page's own
    "Read Now" / "Download" PDF link in <article> is read, if its opening
    matches the title; otherwise the page text is stored as before
    (tests/test_mfs_linked_pdf.py). Everything for this lives inside this
    function: module-level code is part of the shared code version, and
    changing it would requeue every source's permafails.
    """
    # `article p` on the 28 distinct live MFS pages (2026-11-07): article pages
    # 2,940-16,447 chars (shortest: ETF Pulse 2,940, US Midterm Elections
    # 3,003); Straight Talk webcast teasers 376-719 (953 stored for one in
    # August), none with a PDF; the Portfolio Perspectives hub 515. 1,500 sits
    # between the two groups, so no full article page triggers a PDF download.
    hub_body_max = 1500
    url = article["url"]
    log.info("  MFS: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  MFS: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, "article p")
    if len(text) < hub_body_max:
        # The hub's own report button ("Read Now", "Download ..."), not "Print"
        # and not a PDF outside <article> (factsheets, footer documents).
        soup = BeautifulSoup(resp.text, "html.parser")
        link = next((a for a in soup.select('article a[href*=".pdf"]')
                     if a.get_text(" ", strip=True).lower() == "read now"
                     or a.get_text(" ", strip=True).lower().startswith("download")), None)
        pdf_text = _linked_article_pdf(link, url, article.get("title", ""), "MFS")
        if pdf_text:
            text = pdf_text
    if not _check_min_content_length(text):
        log.warning("  MFS: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  MFS: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_northleaf_capital(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Northleaf Capital Partners insight content via requests (SSR — Drupal).

    Same plain SSR Drupal site the listing fetcher uses. There is no `<article>`
    wrapper — the body paragraphs sit in Drupal field containers directly under
    `<main>`, so `main p` is the selector (`article p` returns 0 on every page
    checked). `_normalize_html` already strips nav/footer/header/script/aside.

    The page tail repeats a short "about Northleaf" platform blurb twice (a
    template quirk: the same paragraph renders in both the inline CTA and the
    closing band). It is ~2 sentences on a 7-10K body, so it is left in rather
    than special-cased.

    Verified live 2026-09-08: 9.7K chars on "Private Credit Market Update:
    Q2-2026", 7.0K on "Private Equity Market Update: Q2-2026", 724 on the
    shorter "Keynote Interview" write-up — all clear MIN_CONTENT_LENGTH.
    """
    url = article["url"]
    log.info("  Northleaf: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Northleaf: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, "main p")
    if not _check_min_content_length(text):
        log.warning("  Northleaf: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Northleaf: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_hamilton_lane(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Hamilton Lane insight content via requests (SSR).

    The listing comes from the `/api/<locale>/articledata/insight` JSON API
    (see fetch_articles), but the article pages themselves are server-rendered
    HTML. There is no `<article>` wrapper, so `main p` is the selector; plain
    `p` would also pick up the "related insights" tile blurbs and the
    investor-portal login prompt that sit outside `<main>`. The body ends with
    the firm's standard disclaimer paragraph, which is left in.

    Verified live 2026-10-11: 15.4K chars on "Mexico Industrial Real Estate",
    15.6K / 18.6K on two Weekly Research Briefings, 1.6K on the short
    "Out of the Sandbox" briefing (a podcast pointer) — all clear
    MIN_CONTENT_LENGTH.
    """
    url = article["url"]
    log.info("  Hamilton Lane: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Hamilton Lane: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, "main p")
    if not _check_min_content_length(text):
        log.warning("  Hamilton Lane: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Hamilton Lane: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


FULCRUM_MIN_CONTENT = 500  # Filter video/podcast pages whose only text is a ~100-200-char intro


def _fetch_content_fulcrum(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Fulcrum Asset Management insight content via requests (SSR WordPress).

    The listing is the WordPress RSS feed (`/feed/?post_type=insights`, a
    listing template). Article pages are server-rendered; the body sits in
    `div.article-content`, which also nests the firm's ~2K-char
    `div.article-disclaimer` -- that is removed first so it neither pads a
    short page past the threshold nor reaches the summary. Most of the feed is
    "Deeper Dive" / "On the Horizon" Vimeo videos whose page holds only a
    one- or two-sentence intro (93-206 chars measured 2026-10-24), hence
    FULCRUM_MIN_CONTENT, as matthews-asia does. Written investment insights
    measured 12K chars.
    """
    url = article["url"]
    log.info("  Fulcrum: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Fulcrum: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup.select("div.article-disclaimer"):
        tag.decompose()
    text = _normalize_html(str(soup), "div.article-content p")
    if not _check_min_content_length(text, FULCRUM_MIN_CONTENT):
        log.warning("  Fulcrum: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Fulcrum: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_rbc_bluebay(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch RBC BlueBay insight content via requests (SSR).

    The listing is the site's `/en/api/insights/` JSON (a listing template);
    article pages are server-rendered. There is no `<article>`/`<main>` body:
    the text is in `div.bb-rich-text` (headings, paragraphs and key-takeaway
    bullets), and podcast pages put the transcript in `div.accordion-body`.
    The ~4.5K-char `bb-disclaimer` and the cookie/terms blocks sit outside
    both. Many insights render only an intro and takeaways on the page and
    link the full piece as a PDF under /globalassets/documents/ ("Read our
    full piece here" / "Download PDF"); that PDF is read when it opens with
    the title and is longer than the page text (China batteries 2026-10-24:
    944 chars on the page).
    """
    url = article["url"]
    log.info("  RBC BlueBay: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  RBC BlueBay: fetch failed: %s", e)
        return None

    text = _normalize_html(
        resp.text,
        "div.bb-rich-text h2, div.bb-rich-text h3, div.bb-rich-text p, "
        "div.bb-rich-text li:not(:has(p)):not(:has(li)), div.accordion-body p")
    link = BeautifulSoup(resp.text, "html.parser").select_one(
        'a[href*="/globalassets/documents/"][href$=".pdf"]')
    if link is not None:
        pdf_text = _linked_article_pdf(link, url, article.get("title", ""), "RBC BlueBay")
        if len(pdf_text) > len(text):
            text = pdf_text
    if not _check_min_content_length(text):
        log.warning("  RBC BlueBay: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  RBC BlueBay: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


BNP_PARIBAS_AM_MIN_CONTENT = 500  # Refuse a teaser/video page whose only text is a short intro


def _fetch_content_bnp_paribas_am(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch BNP Paribas Asset Management insight content via requests (SSR WordPress).

    The listing is the en-au financial-advisors WordPress RSS feed (a listing
    template). Article pages are server-rendered; the body sits in
    `article` (`div.entry-content`, plus `div.bnp-basic-content` on the
    "Talking Heads" pages). The ~4.6K-char regulatory `div.disclaimer-text`
    lives outside `article`, and is removed anyway in case a layout moves it in.
    """
    url = article["url"]
    log.info("  BNP Paribas AM: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  BNP Paribas AM: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup.select("div.disclaimer-text, div.disclaimer-content, div.post-meta"):
        tag.decompose()
    text = _normalize_html(str(soup), "article p, article li")
    if not _check_min_content_length(text, BNP_PARIBAS_AM_MIN_CONTENT):
        log.warning("  BNP Paribas AM: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  BNP Paribas AM: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


CFM_MIN_CONTENT = 500  # Refuse podcast/video announcement pages (~140-char blurb + link)


def _fetch_content_cfm(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Capital Fund Management insight content via requests (SSR WordPress).

    The listing is cfm.com's WordPress RSS feed (a listing template). Article
    pages have no `article`/`main` wrapper: the body is a run of
    `div.text-content` blocks (paragraphs, chart captions, footnotes). The last
    block is a regulatory disclaimer ("Disclaimer: ..." / "Disclaimer Any ..."),
    dropped before extraction. Podcast announcements are a one-line blurb and
    are refused by CFM_MIN_CONTENT (listed title-only, user 2026-11-01).
    """
    url = article["url"]
    log.info("  CFM: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  CFM: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    for block in soup.select("div.text-content"):
        if block.get_text(" ", strip=True).startswith("Disclaimer"):
            block.decompose()
    text = _normalize_html(str(soup), "div.text-content p, div.text-content li")
    if not _check_min_content_length(text, CFM_MIN_CONTENT):
        log.warning("  CFM: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  CFM: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


MADISON_MIN_CONTENT = 500  # Refuse teaser/video-only pages


def _fetch_content_madison_investments(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Madison Investments insight content via requests (SSR WordPress).

    The listing is madisoninvestments.com's WordPress RSS feed (a listing
    template). The body is the Gutenberg `div.entry-content`; the
    "The Issue at Hand" podcast pages carry a full transcript there, kept as
    text. The embedded subscribe modal (style/script/overlay) is dropped
    before extraction.
    """
    url = article["url"]
    log.info("  Madison: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Madison: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup.select("script, style, div.subscribe-modal-overlay"):
        tag.decompose()
    text = _normalize_html(str(soup), "div.entry-content p, div.entry-content li")
    if not _check_min_content_length(text, MADISON_MIN_CONTENT):
        log.warning("  Madison: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Madison: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


MUZINICH_MIN_CONTENT = 500  # Refuse teaser pages
MUZINICH_TAIL_HEADINGS = {"references", "important information", "index descriptions"}
MUZINICH_FEEDBACK_PREFIX = "If you have any feedback on this article"


def _fetch_content_muzinich(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Muzinich & Co opinion content via requests (SSR).

    The listing is muzinich.com/opinions (a card_list template). The page has
    two `div.content` blocks: one in the banner (title only) and the body in
    `div.col-md-8 > div.content`. The body ends in chart sources, references,
    index descriptions and a ~5K-char "Important information" block, mostly
    `p.disclaimer-14` / `p.disclaimer-12` but not always (some pages leave the
    legal paragraphs unclassed, some start "References" unclassed). Figure
    sources mid-article are disclaimer-classed too, so those classes are
    dropped one by one, and everything from a tail heading ("References",
    "Important information", "Index descriptions") on; also the date line,
    the "If you have any feedback..." preamble and "--------" rules. Podcast pages ("/opinions/podcast-...")
    are an audio player plus a ~600-char blurb and are refused, so they are
    listed title-only (user 2026-11-01).
    """
    url = article["url"]
    if urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1].startswith("podcast"):
        log.info("  Muzinich: podcast page, title only: %s", url)
        # Refused without a request, so the evidence is empty and the page
        # was labelled unknown (2026-11-08, first ingest).
        note_failure_hint("media_without_text", "podcast page, audio player and blurb only")
        return None
    log.info("  Muzinich: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Muzinich: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    body = "div.col-md-8 > div.content"
    container = soup.select_one(body)
    if container is not None:
        tail = False
        for child in container.find_all(recursive=False):
            classes = set(child.get("class") or [])
            words = child.get_text(" ", strip=True)
            if words.lower() in MUZINICH_TAIL_HEADINGS:
                tail = True  # references / index notes / legal text to the end
            if (
                tail
                or classes & {"disclaimer-14", "disclaimer-12", "small", "category-date"}
                or words.startswith(MUZINICH_FEEDBACK_PREFIX)
                or (words and set(words) <= {"-"})
            ):
                child.decompose()
    text = _normalize_html(
        str(soup), f"{body} p, {body} li, {body} h2, {body} h3, {body} h4"
    )
    if not _check_min_content_length(text, MUZINICH_MIN_CONTENT):
        log.warning("  Muzinich: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Muzinich: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


FAIRTREE_MIN_CONTENT = 500


def _fetch_content_fairtree(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Fairtree resource-hub content via requests (SSR).

    The listing is fairtree.com/resource-hub/ (a card_list template). Written
    articles, insights and fund commentaries carry their body in one
    `div.right-content`; the rest of `<main>` is share buttons, twelve
    "Read more" cards of other pieces and the disclaimer, so only that block
    is read. Video/podcast pages (Macro Pulse, Equity Explorer) have no
    `div.right-content` and are refused, so they are listed title-only
    (user 2026-11-01: text first, podcasts title only).
    """
    url = article["url"]
    log.info("  Fairtree: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Fairtree: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    body = "div.right-content"
    if soup.select_one(body) is None:
        log.info("  Fairtree: no article body (video/podcast page), title only: %s", url)
        note_failure_hint("media_without_text", "no div.right-content, video/podcast page")
        return None
    # Pull quotes are <blockquote><p>, so the p selector already reads them.
    text = _normalize_html(
        str(soup), f"{body} p, {body} li, {body} h2, {body} h3, {body} h4"
    )
    if not _check_min_content_length(text, FAIRTREE_MIN_CONTENT):
        log.warning("  Fairtree: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Fairtree: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


ARIEL_MIN_CONTENT = 500
# Phrase that only the fund-disclosure block at the foot of every article carries
# (its last sentence names the distributor).
_ARIEL_DISCLAIMER_MARK = "Ariel Distributors"


def _fetch_content_ariel_investments(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Ariel Investments article content via requests (SSR).

    The listing is arielinvestments.com/news-insights-listing/?tags=31 (a
    card_list template). The body sits in `div.ar-content-block-copy` blocks;
    the last one on every page is the ~2.7k-char fund disclosure (risk text,
    holdings list, "Distributed by Ariel Distributors LLC"), structurally the
    same as the body blocks, so it is dropped by that sentence; on pages that
    append it to the body block instead (Iran Conflict), it follows an `<hr>`
    and everything from the rule on is cut first. The Patient
    Investor quarterly letters carry a ~1.2k-char "What's Inside" summary on
    the page (the full letter is a PDF), which is what is stored.
    """
    url = article["url"]
    log.info("  Ariel: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Ariel: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    body = "div.ar-content-block-copy"
    blocks = soup.select(body)
    if not blocks:
        log.warning("  Ariel: no %s on page: %s", body, url)
        return None
    for block in blocks:
        # Some pages put the disclosure in the body block itself, after an <hr>.
        rule = block.find("hr", recursive=False)
        if rule is not None:
            for sib in list(rule.find_next_siblings()):
                sib.decompose()
            rule.decompose()
        if _ARIEL_DISCLAIMER_MARK in block.get_text(" ", strip=True):
            block.decompose()
    if soup.select_one(body) is None:
        log.warning("  Ariel: only the disclosure block on page: %s", url)
        return None
    text = _normalize_html(
        str(soup), f"{body} p, {body} li, {body} h2, {body} h3, {body} h4"
    )
    if not _check_min_content_length(text, ARIEL_MIN_CONTENT):
        log.warning("  Ariel: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Ariel: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_fiera_capital(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Fiera Capital insight content via requests (SSR WordPress).

    The listing is the /en/insights/ card grid (a listing template). An
    insight page carries only a lead (203-1,443 chars measured 2026-11-19);
    the piece itself is the PDF behind its "Download PDF" button
    (a.btn.download, /wp-content/uploads/insights/<n>/*.pdf: 17,628 and
    30,503 chars, both opening with the title). The PDF is read when it
    opens with the title and is longer than the page text.

    The site rate-limits hard: about the sixth request inside a minute gets
    429 with Retry-After 60, and asking on gets Retry-After 3600 (measured
    2026-11-19). The stage-2 label for a 429 is blocked_by_bot_protection,
    retried only after 7 days, so the pace is kept here instead: at least
    20s between this extractor's requests, and one wait-and-retry on a 429
    that asks for 2 minutes or less. Nothing outside this function changes.
    """
    min_gap, longest_wait = 20.0, 120

    def _pace() -> None:
        last = getattr(_fetch_content_fiera_capital, "_last_request", 0.0)
        wait = last + min_gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _fetch_content_fiera_capital._last_request = time.monotonic()

    url = article["url"]
    log.info("  Fiera Capital: fetching article page %s", url)
    try:
        _pace()
        resp = requests.get(url, headers=HEADERS, timeout=30)
        retry_after = resp.headers.get("Retry-After", "")
        if resp.status_code == 429 and retry_after.isdigit() and int(retry_after) <= longest_wait:
            log.warning("  Fiera Capital: 429, waiting %ss as asked", retry_after)
            time.sleep(int(retry_after) + 1)
            _pace()
            resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Fiera Capital: fetch failed: %s", e)
        return None

    text = _normalize_html(resp.text, "main p, main li")
    soup = BeautifulSoup(resp.text, "html.parser")
    link = soup.select_one("a.btn.download[href$='.pdf']") or soup.select_one('main a[href$=".pdf"]')
    if link is not None:
        _pace()
        pdf_text = _linked_article_pdf(link, url, article.get("title", ""), "Fiera Capital")
        if len(pdf_text) > len(text):
            text = pdf_text
    if not _check_min_content_length(text, 500):
        log.warning("  Fiera Capital: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Fiera Capital: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_doubleline(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch DoubleLine Capital insight content via requests (SSR WordPress).

    The listing is doubleline.com/markets-insights/ (a card_list template).
    The body sits in `div.insight-body section.post-content` (3,375 chars of
    paragraphs on "An Economy That Keeps Beating Expectations", measured
    2026-11-21); the page's other <p> blocks are the site search box and the
    header. The "Weekly Market Update" pages carry only a ~250-char lead
    there, so they fall under the 500-char floor and stay title-only; the
    "DLine Minutes" podcast and TV-clip pages carry a 1.2-1.4k-char written
    recap of the discussion, which is stored.
    """
    url = article["url"]
    log.info("  DoubleLine: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  DoubleLine: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    body = soup.select_one("div.insight-body section.post-content") or soup.select_one(
        "section.post-content"
    )
    if body is None:
        log.warning("  DoubleLine: no section.post-content on page: %s", url)
        return None
    for tag in body.select("script, style, aside, nav"):
        tag.decompose()
    text = _normalize_html(str(body), "p, li, h2, h3, h4")
    if not _check_min_content_length(text, 500):
        log.warning("  DoubleLine: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  DoubleLine: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


# First paragraph of the contact block / disclosure that ends every Crescat letter.
_CRESCAT_TAIL_MARKS = (
    "For more information, including how to invest",
    "Important Disclosures",
)


def _fetch_content_crescat_capital(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Crescat Capital research letters via requests (SSR WordPress).

    The listing is the research-letter category RSS feed (an rss_feed
    template). The letter is `article .entry-content` (17-23k chars,
    measured 2026-11-21); every letter ends with the same contact block
    ("For more information, including how to invest, please contact:"),
    then "Important Disclosures", performance notes and benchmark
    definitions (~4.5k chars). Everything from the first of those
    paragraphs on is cut.
    """
    url = article["url"]
    log.info("  Crescat: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Crescat: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    body = soup.select_one("article .entry-content") or soup.select_one(".entry-content")
    if body is None:
        log.warning("  Crescat: no .entry-content on page: %s", url)
        return None
    for tag in body.select("script, style, aside, nav"):
        tag.decompose()
    children = body.find_all(recursive=False)
    for i, child in enumerate(children):
        if child.get_text(" ", strip=True).startswith(_CRESCAT_TAIL_MARKS):
            for rest in children[i:]:
                rest.decompose()
            break
    text = _normalize_html(str(body), "p, li, h2, h3, h4")
    if not _check_min_content_length(text, 500):
        log.warning("  Crescat: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Crescat: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_polen_capital(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Polen Capital insight content via requests (SSR HubSpot CMS).

    The listing is polencapital.com/insights (a card_list template). Each
    page type has its own HubSpot rich-text module whose id ends in
    ``_body`` (``hs_cos_wrapper_iap_body`` for insight articles,
    ``qc_body`` for quarterly commentaries, ``wr_body`` for webinars);
    the disclosures, sidebar, FAQ and related-links modules are separate
    ``_disclosures``/``_sidebar``/... spans and are not read (measured
    2026-11-24: "From Compute to Capacity" body 2.8k chars, 3Q Focus
    Growth commentary 16.5k). Webinar pages hold only a ~120-char
    subscribe box there, so they fall under the 500-char floor and stay
    title-only.
    """
    url = article["url"]
    log.info("  Polen: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Polen: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    body = soup.select_one('span.hs_cos_wrapper_type_rich_text[id^="hs_cos_wrapper_"][id$="_body"]')
    if body is None:
        log.warning("  Polen: no *_body rich-text module on page: %s", url)
        return None
    for tag in body.select("script, style, aside, nav, form, button"):
        tag.decompose()
    text = _normalize_html(str(body), "p, li, h2, h3, h4")
    if not _check_min_content_length(text, 500):
        log.warning("  Polen: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Polen: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_oakmark(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Oakmark commentary content via requests (SSR WordPress).

    The listing is the commentary category RSS feed (an rss_feed template).
    Each commentary page carries the full text in ``article.the-content``;
    the fund disclaimer is a separate ``div.disclaimer`` outside it
    (measured 2026-11-27: U.S. equity market commentary 3Q26 ~8.1k chars,
    Oakmark Fund 3Q26 ~3.4k).
    """
    url = article["url"]
    log.info("  Oakmark: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Oakmark: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    body = soup.select_one("article.the-content")
    if body is None:
        log.warning("  Oakmark: no article.the-content on page: %s", url)
        return None
    for tag in body.select("script, style, aside, nav, form, button, .disclaimer"):
        tag.decompose()
    text = _normalize_html(str(body), "p, li, h2, h3, h4")
    if not _check_min_content_length(text, 500):
        log.warning("  Oakmark: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Oakmark: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_eagle_capital(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch an Eagle Capital quarterly letter via requests (SSR Webflow).

    ``fetch_eagle_capital`` always yields the on-site ``/letter/<slug>``
    page; the letter text is in ``div.fk-investor-body`` and the legal
    disclosure in a separate ``div.fk-disclosure-body`` that is not read
    (measured 2026-11-27: Q3 2026 "What Won't Change" ~17k chars).
    """
    url = article["url"]
    log.info("  Eagle Capital: fetching letter page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Eagle Capital: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    body = soup.select_one("div.fk-investor-body")
    if body is None:
        log.warning("  Eagle Capital: no div.fk-investor-body on page: %s", url)
        return None
    for tag in body.select("script, style, aside, nav, form, button"):
        tag.decompose()
    text = _normalize_html(str(body), "p, li, h2, h3, h4")
    if not _check_min_content_length(text, 500):
        log.warning("  Eagle Capital: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Eagle Capital: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_partners_capital(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Partners Capital insight content via requests (SSR WordPress).

    The listing is partners-cap.com/insights/ (a card_list template). The
    page is built with Beaver Builder; the body is the post-content module
    (`.fl-module-fl-post-content .fl-module-content`): "Inflections" notes
    carry 7.6-10.9k chars there (measured 2026-11-30). Reports ("The
    Liquidity Event", "Insights 2026 | View on ...", the Sustainable
    Investing Report) carry a 0.9-1.6k-char lead plus a /wp-content/uploads/
    PDF; when the page text is under 2,000 chars that PDF is read and kept
    if it opens with the title and is longer than the page text.
    """
    url = article["url"]
    log.info("  Partners Capital: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Partners Capital: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    body = soup.select_one(".fl-module-fl-post-content .fl-module-content")
    text = ""
    if body is not None:
        for tag in body.select("script, style, aside, nav, form, button"):
            tag.decompose()
        text = _normalize_html(str(body), "p, li, h2, h3, h4")
    else:
        log.warning("  Partners Capital: no post-content module on page: %s", url)
    if len(text) < 2000:
        link = soup.select_one('a[href*="/wp-content/uploads/"][href$=".pdf"]')
        pdf_text = _linked_article_pdf(link, url, article.get("title", ""), "Partners Capital")
        if len(pdf_text) > len(text):
            text = pdf_text
    if not _check_min_content_length(text, 500):
        log.warning("  Partners Capital: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Partners Capital: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_gcm_grosvenor(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch GCM Grosvenor insight content via requests (SSR WordPress/Elementor).

    The listing is the site RSS feed filtered to "Investment Perspectives"
    (an rss_feed template). The article body is the Elementor post-content
    widget (`.elementor-widget-theme-post-content`); the risk disclosure and
    footnotes sit in separate text-editor widgets outside it (measured
    2026-12-03: Continuation Vehicles ~11.2k chars, Emerging Managers ~8.7k,
    "In Conversation" ~5.8k). Video pieces carry only a ~400-char blurb there
    and are refused (title-only). The site answered one 429 during testing,
    so a failed fetch is simply retried the next night.
    """
    url = article["url"]
    log.info("  GCM Grosvenor: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  GCM Grosvenor: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    body = soup.select_one(".elementor-widget-theme-post-content")
    if body is None:
        log.warning("  GCM Grosvenor: no post-content widget on page: %s", url)
        return None
    for tag in body.select("script, style, aside, nav, form, button"):
        tag.decompose()
    text = _normalize_html(str(body), "p, li, h2, h3, h4")
    if not _check_min_content_length(text, 500):
        log.warning("  GCM Grosvenor: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  GCM Grosvenor: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_sculptor_capital(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Sculptor insight content via requests (SSR Bootstrap pages).

    The listing is /news/insights (a card_list template). Written pieces
    ("In Our View" / "What We See" / Q&A) keep each paragraph in
    `div.text-lg` blocks; short video pages put their blurb in `div.content`.
    Both sit beside long legal blocks (`.disclaimer`, `.disclaimer-text`,
    several thousand chars) that are dropped first (measured 2026-12-04:
    Convertible Arbitrage 2025 ~10k body chars, Merger Arbitrage 2024 ~9k;
    the 2026-10-13 strategy videos carry ~450 chars and are refused,
    title-only).
    """
    url = article["url"]
    log.info("  Sculptor: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Sculptor: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    main = soup.select_one("main")
    if main is None:
        log.warning("  Sculptor: no <main> on page: %s", url)
        return None
    for tag in main.select("script, style, aside, nav, form, button, "
                           ".disclaimer, .disclaimer-text"):
        tag.decompose()
    text = _normalize_html(
        str(main),
        "div.text-lg p, div.text-lg li, div.content p, div.content li, "
        "div.quote-content p, h2, h3",
    )
    if not _check_min_content_length(text, 500):
        log.warning("  Sculptor: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Sculptor: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_calamos_investments(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Calamos Investments commentary via requests (SSR).

    The listing is calamos.com/insights (a card_list template). Blog posts
    (/blogs/voices/...) carry the body in ``div.wysiwyg-content``; the fund
    disclosures sit inside it as ``div.disclosures`` (~7k chars of legal text,
    measured 2026-12-12) and are dropped. The quarterly team outlooks read
    4.4-5.2k chars. PDF entries on the listing go through the shared
    PDF-URL path, not this function.
    """
    url = article["url"]
    log.info("  Calamos: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Calamos: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    body = soup.select_one("div.wysiwyg-content")
    if body is None:
        log.warning("  Calamos: no div.wysiwyg-content on page: %s", url)
        return None
    for tag in body.select("div.disclosures, script, style, aside, nav, form, button"):
        tag.decompose()
    text = _normalize_html(str(body), "p, li, h1, h2, h3, h4")
    if not _check_min_content_length(text, 500):
        log.warning("  Calamos: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Calamos: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


# Off-site "the real piece is elsewhere" links on Aspect teaser pages: press
# features ("The full article can be viewed here" -> hedgenordic.com,
# bluetoad.com) and podcast episodes (Apple / Spotify / Youtube buttons).
_ASPECT_TEASER_LINK = re.compile(
    r"\bfull (?:article|paper)\b|\bread more\b|\bapple\b|\bspotify\b|\byoutube\b|\blisten\b", re.I)


def _fetch_content_aspect_capital(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch Aspect Capital insight content via requests (SSR).

    The listing is aspectcapital.com/insight/ (a card_list template). Every
    insight page carries only a 450-1,400-char lead in ``div.rich-text``
    (measured 2026-12-18 on all 10 listed pages). Insight papers put the full
    piece behind ``#downloadForm`` as a free /documents/<n>/...pdf (no form
    to fill: the link answers 200 application/pdf); that PDF is the body,
    checked against the page title by ``_linked_article_pdf``. Pages without
    a PDF are either Aspect's own write-up (kept when >= 500 chars) or a
    teaser for a piece hosted elsewhere (press feature, podcast) — refused,
    so they stay title-only.
    """
    url = article["url"]
    log.info("  Aspect: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Aspect: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    h1 = soup.select_one("h1")
    title = (h1.get_text(" ", strip=True) if h1 else "") or article.get("title", "")

    pdf_link = soup.select_one('#downloadForm a[href*="/documents/"]')
    if pdf_link is not None:
        text = _linked_article_pdf(pdf_link, url, title, "Aspect")
        if not _check_min_content_length(text, 500):
            log.warning("  Aspect: insight PDF unusable (%d chars): %s", len(text), url)
            return None
    else:
        blocks = []
        for block in soup.select("div.rich-text, div.col-md-9"):
            if block.find_parent("div", class_="rich-text") or block.find_parent("div", class_="col-md-9"):
                continue  # nested inside a block already taken
            lead = block.get_text(" ", strip=True)
            if lead.startswith(("Note:", "Insight Paper Disclosures")):
                continue  # legal boilerplate
            blocks.append(block)
        site = (urlsplit(url).hostname or "").removeprefix("www.")
        for block in blocks:
            for a in block.select("a[href]"):
                host = urlsplit(urljoin(url, a["href"])).hostname or ""
                own = host == site or host.endswith("." + site)
                if not own and _ASPECT_TEASER_LINK.search(
                        a.get_text(" ", strip=True)):
                    log.info("  Aspect: teaser for an off-site piece (%s), title-only: %s", host, url)
                    return None
        text = "\n\n".join(_normalize_html(str(b), "p, li, h2, h3, h4") for b in blocks).strip()
        if not _check_min_content_length(text, 500):
            log.warning("  Aspect: extracted text too short (%d chars)", len(text))
            return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Aspect: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_tcw(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch TCW insight body via Playwright.

    The listing (tcw.com/insights, Article facet) is a Playwright card_list
    template. Article pages are server-rendered, but the site sits behind a
    bot wall: after ~25 plain requests in a few minutes it answered 200 with
    a "Pardon Our Interruption" page while the browser still got through
    (2026-12-25), so the body is read in a browser too. The body sits in
    one or more ``div.prose`` blocks (``section.article-rte`` lead plus
    ``div.rich-text.prose`` sections); html.parser nests them inconsistently,
    so only outermost ``div.prose`` blocks are kept to avoid doubling text.
    The ~1.4k-char legal disclaimer (``section.footnote`` /
    ``section.disclaimers-list``) is dropped (measured 2026-12-25).
    """
    from playwright.sync_api import sync_playwright

    url = article["url"]
    log.info("  TCW: fetching article page %s", url)
    try:
        with sync_playwright() as p:
            browser = gmia_compliance.launch(p)
            context = gmia_compliance.new_context(
                browser,
                user_agent=HEADERS["User-Agent"],
                viewport={"width": 1440, "height": 900},
            )
            page = context.new_page()
            playwright_nav.goto_with_fallback(page, url, wait_until="domcontentloaded", timeout=30000)
            try:
                page.wait_for_selector("div.prose", timeout=15000)
            except Exception:
                pass  # judged below: no div.prose -> too short
            html = _page_html(page)
            browser.close()
    except Exception as e:
        log.error("  TCW: Playwright fetch failed: %s", e)
        return None
    # _page_html already checked the shared Cloudflare patterns; TCW's wall
    # is Imperva-style ("Pardon Our Interruption"), which they do not cover.
    if "Pardon Our Interruption" in html[:5000]:
        log.warning("  TCW: bot-protection page instead of the article: %s", url)
        note_failure_hint("blocked_by_bot_protection",
                          "TCW served 'Pardon Our Interruption' instead of the article")
        return None

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select(
        "section.footnote, section.disclaimers-list, script, style, nav, "
        "footer, header, aside, form, button"
    ):
        tag.decompose()
    blocks = [
        d for d in soup.select("div.prose")
        if d.find_parent("div", class_="prose") is None
    ]
    parts = [_normalize_html(str(d), "p, li, h2, h3, h4") for d in blocks]
    text = "\n\n".join(p for p in parts if p)
    if not _check_min_content_length(text, 500):
        log.warning("  TCW: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  TCW: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


def _fetch_content_quantica_capital(article: dict) -> Optional[tuple[Path, str]]:
    """Fetch a Quantica Capital Quarterly Insights piece via requests (SSR).

    The listing (quantica-capital.com/en/publications) is a card_list
    template. Each /en/publication/qi-<YYYYQn> page carries a 2.6-4.3k-char
    abstract in ``article.prose`` plus a "Download PDF" link to
    /publications/pdf/<YYYYQn>_QuanticaQuarterlyInsights.pdf (40-60k chars,
    opens with the title; measured 2026-12-26 on 2026Q4, 2025Q1, 2024Q3).
    The PDF is the body when it matches the title (``_linked_article_pdf``);
    otherwise the page abstract is kept when >= 500 chars. The page has no
    charset in its headers (requests guesses ISO-8859-1), so it is parsed
    from bytes to keep the UTF-8 dashes intact.
    """
    url = article["url"]
    log.info("  Quantica: fetching article page %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error("  Quantica: fetch failed: %s", e)
        return None

    soup = BeautifulSoup(resp.content, "html.parser", from_encoding="utf-8")
    title_tag = soup.select_one("title")
    title = article.get("title") or (title_tag.get_text(" ", strip=True) if title_tag else "")

    text = ""
    pdf_link = soup.select_one('a[href*="/publications/pdf/"][href$=".pdf"]')
    if pdf_link is not None:
        text = _linked_article_pdf(pdf_link, url, title, "Quantica")
    if not text:
        body = soup.select_one("article")
        _note_selector_result(body is not None)
        text = _normalize_html(str(body), "p, li, h2, h3, h4") if body is not None else ""
    if not _check_min_content_length(text, 500):
        log.warning("  Quantica: extracted text too short (%d chars)", len(text))
        return None

    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  Quantica: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


CONTENT_FETCHERS = {
    "gmo": _fetch_content_gmo,
    "oaktree": _fetch_content_oaktree,
    "aqr": _fetch_content_aqr,
    "man-group": _fetch_content_man,
    "ark-invest": _fetch_content_ark,
    "bridgewater": _fetch_content_bridgewater,
    "cambridge-associates": _fetch_content_cambridge,
    "wellington": _fetch_content_wellington,
    "amundi": _fetch_content_amundi,
    "troweprice": _fetch_content_troweprice,
    "pimco": _fetch_content_pimco,
    "aberdeen": _fetch_content_aberdeen,
    "brookfield": _fetch_content_brookfield,
    "jpmam": _fetch_content_jpmam,
    "verdad-capital": _fetch_content_verdad,
    "msci-research": _fetch_content_msci,
    "natixis-im": _fetch_content_natixis,
    "apollo-global-management": _fetch_content_apollo,
    "kkr": _fetch_content_kkr,
    "janus-henderson": _fetch_content_janus_henderson,
    "research-affiliates": _fetch_content_researchaffiliates,
    "gsam": _fetch_content_gsam,
    "robeco": _fetch_content_robeco,
    "de-shaw": _fetch_content_de_shaw,
    "metlife-im": _fetch_content_metlife_im,
    "ares-management": _fetch_content_ares,
    "matthews-asia": _fetch_content_matthews_asia,
    "capital-group": _fetch_content_capital_group,
    "acadian-asset": _fetch_content_acadian_asset,
    "lazard-am": _fetch_content_lazard_am,
    "rothschild-co-am": _fetch_content_rothschild_co_am,
    "goehring-rozencwajg": _fetch_content_goehring_rozencwajg,
    "principal-am": _fetch_content_principal_am,
    "cohen-steers": _fetch_content_cohen_steers,
    "franklin-templeton": _fetch_content_franklin_templeton,
    "partners-group": _fetch_content_partners_group,
    "blue-owl-capital": _fetch_content_blue_owl_capital,
    "loomis-sayles": _fetch_content_loomis_sayles,
    "resonanz-capital": _fetch_content_resonanz_capital,
    "baillie-gifford": _fetch_content_baillie_gifford,
    "mfs-investment-management": _fetch_content_mfs,
    "northleaf-capital": _fetch_content_northleaf_capital,
    "hamilton-lane": _fetch_content_hamilton_lane,
    "fulcrum-asset-management": _fetch_content_fulcrum,
    "rbc-bluebay": _fetch_content_rbc_bluebay,
    "bnp-paribas-am": _fetch_content_bnp_paribas_am,
    "capital-fund-management": _fetch_content_cfm,
    "madison-investments": _fetch_content_madison_investments,
    "muzinich": _fetch_content_muzinich,
    "fairtree": _fetch_content_fairtree,
    "ariel-investments": _fetch_content_ariel_investments,
    "fiera-capital": _fetch_content_fiera_capital,
    "doubleline": _fetch_content_doubleline,
    "crescat-capital": _fetch_content_crescat_capital,
    "polen-capital": _fetch_content_polen_capital,
    "oakmark": _fetch_content_oakmark,
    "eagle-capital": _fetch_content_eagle_capital,
    "partners-capital": _fetch_content_partners_capital,
    "gcm-grosvenor": _fetch_content_gcm_grosvenor,
    "sculptor-capital": _fetch_content_sculptor_capital,
    "calamos-investments": _fetch_content_calamos_investments,
    "aspect-capital": _fetch_content_aspect_capital,
    "tcw": _fetch_content_tcw,
    "quantica-capital": _fetch_content_quantica_capital,
}


def _is_pdf_url(url: str) -> bool:
    return urlsplit(url or "").path.lower().endswith(".pdf")


def _fetch_content_pdf_url(article: dict) -> Optional[tuple[Path, str]]:
    """An article whose URL is itself a PDF (de-shaw's "Divergent Interests",
    oaktree's press release). Source fetchers parsed these as HTML (0 chars)
    or opened them in a browser ("Download is starting")."""
    url = article["url"]
    log.info("  PDF article: downloading %s", url)
    try:
        resp = requests.get(url, headers=HEADERS, timeout=60)
    except Exception as e:
        log.error("  PDF article: download failed: %s", e)
        return None
    if not _validate_pdf_response(resp.status_code, resp.headers.get("Content-Type", ""),
                                  len(resp.content)):
        log.warning("  PDF article: invalid PDF response (status=%d)", resp.status_code)
        if resp.status_code in (404, 410):
            note_failure_hint("page_gone", f"HTTP {resp.status_code} at {url}")
        else:
            note_failure_hint("pdf_not_usable", f"invalid PDF response, HTTP {resp.status_code}")
        return None
    try:
        text = _pdf_text(resp.content)
    except Exception as e:
        log.error("  PDF article: extraction failed: %s", e)
        return None
    if not _check_min_content_length(text):
        log.warning("  PDF article: extracted text too short (%d chars)", len(text))
        return None
    content_path = CONTENT_DIR / f"{article['id']}.txt"
    _atomic_write(content_path, text.encode("utf-8"))
    log.info("  PDF article: saved %d chars to %s", len(text), content_path.name)
    return (content_path, "ok")


class _MessageCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage().strip())


def fetch_with_evidence(article: dict, fetcher) -> tuple[Optional[tuple[Path, str]], dict]:
    """Run one fetcher and collect what is needed to label a failure.

    Wraps the fetcher rather than changing forty of them: requests made
    through requests.Session.request are recorded (status, final URL after
    redirects, challenge and media-player markers), warnings the fetcher logs
    are captured, and the extraction paths and hints it produced are drained.
    Playwright fetches leave no response record; their evidence is the log
    messages and extraction path.
    """
    import failure_labels

    drain_extraction_paths()
    _failure_hints.clear()
    _page_dates.clear()
    responses: list[dict] = []
    original_request = requests.sessions.Session.request

    def recording_request(self, method, url, *args, **kwargs):
        resp = original_request(self, method, url, *args, **kwargs)
        try:
            ctype = resp.headers.get("Content-Type", "")
            body = resp.text if "html" in ctype or not ctype else ""
            responses.append({"status": resp.status_code, "url": url, "final_url": resp.url,
                              "content_type": ctype,
                              "challenge": failure_labels.looks_like_challenge(body[:50000]),
                              "links": failure_labels.count_links(body),
                              "media_player": failure_labels.has_media_player(body)})
        except Exception:
            pass
        return resp

    capture = _MessageCapture()
    log.addHandler(capture)
    requests.sessions.Session.request = recording_request
    exception = None
    try:
        result = fetcher(article)
    except Exception as e:
        result, exception = None, f"{type(e).__name__}: {e}"
    finally:
        requests.sessions.Session.request = original_request
        log.removeHandler(capture)
    evidence = {"exception": exception, "messages": capture.messages, "responses": responses,
                "extraction_paths": drain_extraction_paths(), "hints": list(_failure_hints),
                "page_date": _page_dates[0] if _page_dates else None}
    _failure_hints.clear()
    _page_dates.clear()
    return result, evidence


def _record_content_failure(article: dict, evidence: dict) -> dict:
    """Label the failure, apply the retry policy, and log it to CONTENT_FAILURE_LOG."""
    import failure_labels

    label, detail = failure_labels.classify_content_failure(evidence)
    mark_content_failure(article, failure={"label": label, "detail": detail})
    failure = article["content_failure"]
    try:
        CONTENT_FAILURE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with CONTENT_FAILURE_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"id": article.get("id"), "source_id": article.get("source_id"),
                                "url": article.get("url"), "status": article.get("content_status"),
                                **failure}, ensure_ascii=False) + "\n")
    except OSError as e:
        log.warning("  could not append to %s: %s", CONTENT_FAILURE_LOG, e)
    return failure


def _stale_issue(article: dict, text: str, articles: list[dict]) -> Optional[dict]:
    """The earlier issue at this article's URL whose text it repeats, or None.

    A reused URL carries a series (gsam's "Corporate Pension Monthly", loomis
    monthlies, troweprice's weekly): stage 1 makes a new row per issue. On
    2026-10-02 gsam's listing showed the new issue days before the page did,
    so the new row was stored with the September text, stage 3 hid it as a
    duplicate, and the real issue was never fetched. Holding such a body back
    lets the next night's fetch get the updated page. "Repeats" is
    text_identity.same_document -- the definition stage 3's duplicate check
    uses -- so nothing passes here that stage 3 would hide anyway. After
    PAGE_UPDATE_WAIT_NIGHTS the wait is over and the body is stored as before.
    """
    import failure_labels
    import text_identity

    failure = article.get("content_failure") or {}
    if (failure.get("label") == "page_not_updated"
            and int(failure.get("streak", 0)) >= failure_labels.PAGE_UPDATE_WAIT_NIGHTS):
        return None
    for other in articles:
        if (other.get("id") == article.get("id") or other.get("url") != article.get("url")
                or other.get("source_id") != article.get("source_id")
                or other.get("content_status") not in ("ok", "metadata_only")):
            continue
        try:
            other_text = (CONTENT_DIR / f"{other['id']}.txt").read_text(encoding="utf-8")
        except OSError:
            continue
        if text_identity.same_document(text, other_text, article.get("title", ""), other.get("title", "")):
            return other
    return None


def content_fetcher_for(article: dict):
    """The content fetcher for an article: a PDF URL is read as a PDF whatever
    its source; otherwise the source's own fetcher."""
    if _is_pdf_url(article.get("url", "")):
        return _fetch_content_pdf_url
    return CONTENT_FETCHERS[article["source_id"]]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

# Lines the last load could not read, carried over verbatim by the next save
# so a torn line is evidence on disk, not a deletion (audit F5).
_damaged_lines: list[bytes] = []


def load_articles() -> list[dict]:
    """Load all articles from the JSONL data file (see jsonl_store)."""
    _damaged_lines.clear()
    rows, _ = jsonl_store.read_rows(DATA_FILE, keep_damaged=_damaged_lines)
    return rows


def save_articles(articles: list[dict]) -> None:
    """Rewrite all articles to the JSONL data file atomically (see jsonl_store)."""
    jsonl_store.rewrite_rows(DATA_FILE, articles, preserve=_damaged_lines)


# Identity of the code an article's fetch depends on. A permafail with a
# code-dependent label records the version it failed under and is retried
# once when it changes (aqr's two articles extracted fine after e906481 but
# stayed permafail).
#
# Per source, not per file: the version was the hash of this whole file, and
# with a commit most days "retried once per change" was "retried nightly" --
# the same 7 gsam articles were re-fetched and re-retired four nights running
# (09-16..09-19, ledger attempt 6 -> 9), each night reported as 7 failures.
# Now it is the shared machinery (this file minus every per-source fetcher)
# plus the article's own fetcher, so editing another source's fetcher does
# not requeue this one; editing a shared helper still requeues all.

def _shared_code_hash() -> str:
    src = Path(__file__).read_text(encoding="utf-8")
    for fn in set(CONTENT_FETCHERS.values()) | {_fetch_content_pdf_url}:
        try:
            src = src.replace(inspect.getsource(fn), "")
        except (OSError, TypeError):
            pass
    return hashlib.sha256(src.encode("utf-8")).hexdigest()


_SHARED_CODE_HASH = _shared_code_hash()
CODE_VERSION = _SHARED_CODE_HASH[:12]   # the shared machinery alone; compare with code_version_for


def code_version_for(article: dict) -> str:
    """The version an article's fetch depends on: shared code + its fetcher."""
    if _is_pdf_url(article.get("url", "")) or article.get("source_id") in CONTENT_FETCHERS:
        fetcher = content_fetcher_for(article)
    else:
        return CODE_VERSION
    try:
        own = inspect.getsource(fetcher)
    except (OSError, TypeError):
        own = repr(fetcher)
    # A module a fetcher delegates to counts as part of it (msci -> msci_gate, 2026-10-24)
    # Guarded: is_content_pending runs this for every article before any
    # fetch, so a dep that will not load must not stop every source's night.
    for name in getattr(fetcher, "code_deps", ()):
        try:
            own += inspect.getsource(importlib.import_module(name))
        except Exception as e:
            own += f"<{name} unavailable: {type(e).__name__}>"
    return hashlib.sha256((_SHARED_CODE_HASH + own).encode("utf-8")).hexdigest()[:12]


def is_content_pending(article: dict, source_filter: Optional[str] = None,
                       now: Optional[datetime] = None) -> bool:
    """True if an article still needs a content fetch this run.

    Excludes already-summarized articles, ok / metadata_only, sources with no
    registered content fetcher, failures whose content_retry_after is still
    ahead, and permafail -- except a permafail whose label is code-dependent
    (failure_labels.RETRY_POLICY) and whose recorded code_version is not this
    file's, which is retried once."""
    import failure_labels

    if (article.get("summarized") or article.get("source_id") not in CONTENT_FETCHERS
            or (source_filter and article.get("source_id") != source_filter)):
        return False
    status = article.get("content_status")
    if status == "permafail":
        failure = article.get("content_failure") or {}
        policy = failure_labels.RETRY_POLICY.get(failure.get("label"), {})
        return bool(policy.get("code_dependent")) and failure.get("code_version") != code_version_for(article)
    if status in TERMINAL_CONTENT_STATUSES:
        return False
    retry_after = article.get("content_retry_after")
    if retry_after:
        try:
            due = datetime.fromisoformat(retry_after)
            # Due on its date in BJT, not at its second: "wait one day" means
            # the next night's run. The stamp is the moment this article
            # failed, and the next stage 2 starts anywhere in a ~40 s window
            # (03:49:21-03:50:00 BJT), so comparing to the second skipped it
            # for an extra day whenever that run checked a few seconds early:
            # 11 of 68 one-day retries in the ledger came a day late. A stamp
            # without a zone keeps its old outcome -- comparing it raised and
            # the row counted as due; none is stored (checked 2026-10-02).
            if due.tzinfo is not None and (
                    due.astimezone(BJT).date() > (now or datetime.now(BJT)).astimezone(BJT).date()):
                return False
        except (TypeError, ValueError):
            pass
    return True


def mark_content_failure(article: dict, failure: dict,
                         max_attempts: int = MAX_CONTENT_ATTEMPTS,
                         now: Optional[datetime] = None) -> str:
    """Record one content-fetch failure and return the new content_status.

    failure_labels.RETRY_POLICY for the failure's label decides the wait
    before the next attempt (content_retry_after), the attempt cap, and an
    early retirement after consecutive same-label failures; the failure is
    stored as content_failure with a same-label streak and this file's
    CODE_VERSION.

    `failure` is required. It used to default to None, which selected an
    older rule -- retire at max_attempts, counting every attempt whatever
    went wrong. No production caller ever took that branch, because
    _record_content_failure labels every failure before recording it, but
    two tests did, and asserted a retirement production could not reach
    (audit D5). max_attempts survives as the cap for a label with no entry
    in RETRY_POLICY; test_every_content_label_has_a_retry_policy keeps that
    from happening quietly."""
    import failure_labels

    now = now or datetime.now(BJT)
    # A permafail that is being re-tried because its code changed gets that
    # one retry: failing again under the new code retires it again at once.
    was_permafail = article.get("content_status") == "permafail"
    attempts = int(article.get("content_attempts", 0)) + 1
    article["content_attempts"] = attempts
    label = failure.get("label")
    policy = failure_labels.RETRY_POLICY.get(label, {"backoff_days": [1], "max_attempts": max_attempts})
    previous = article.get("content_failure") or {}
    streak = int(previous.get("streak", 0)) + 1 if previous.get("label") == label else 1
    article["content_failure"] = {**failure, "at": now.isoformat(timespec="seconds"),
                                  "attempt": attempts, "streak": streak,
                                  "code_version": code_version_for(article)}
    # The label's cap counts failures under that label, like its
    # retire_streak: compared with the lifetime count, fetch_error x3 and
    # then one 403 retired the article after a single block, under a
    # label nothing ever requeues (audit F4).
    #
    # ATTEMPT_CEILING is not redundant with those two, though audit D6 said
    # it was and proposed deleting it. streak resets whenever the label
    # changes, so an article that alternates labels -- fetch_error, block,
    # fetch_error -- holds streak at 1 forever and neither cap ever fires.
    # The ceiling is the only thing that retires it. 2 of the 10 articles
    # with a failure history have changed label at least once.
    retire = (was_permafail
              or streak >= policy["max_attempts"]
              or streak >= policy.get("retire_streak", float("inf"))
              or attempts >= ATTEMPT_CEILING)
    if not retire:
        backoff = policy["backoff_days"]
        wait = backoff[min(streak, len(backoff)) - 1]
        article["content_retry_after"] = (now + timedelta(days=wait)).isoformat(timespec="seconds")
    if retire:
        article["content_status"] = "permafail"
        # setdefault: a permafail re-tried after a code change and retired
        # again is the same retirement; success is what clears the stamp.
        article.setdefault("content_permafailed_at", now.isoformat())
        article.pop("content_retry_after", None)
    else:
        article["content_status"] = "failed"
    return article["content_status"]


# Stage 2 fails the run when the articles attempted for the FIRST time tonight
# come from at least this many different sources and nothing at all was
# fetched. An outage is a shared cause across independent sites (DNS, a CDN
# blocking us, a bug in our own extraction); one site being down is the
# fetcher-health email's business.
#
# Not a count of pending articles. The first version was "5 or more pending and
# none fetched", and replayed over all 186 stage-2 runs in
# logs/fetch_content.log (2026-03-31 .. 2026-09-17) it would have alarmed 14
# times, every one false: 13 were the May-July retry backlog (5-32 known-bad
# retries from AQR, Apollo, D. E. Shaw, PineBridge, Robeco..., and not one
# first attempt that night) and 1 was ten new ARK white papers behind
# Cloudflare. Failures cluster by source and retries inflate the pending count.
# This rule, replayed over the same 186 runs: zero alarms. Assuming every first
# attempt failed on each of the 171 cron nights, it would have fired on 120
# (70%); the rest had no new article, or new articles from one source only.
CONTENT_OUTAGE_MIN_SOURCES = 2


def main() -> int:
    parser = argparse.ArgumentParser(description="Hedge Fund Research — Content Fetcher")
    parser.add_argument("--source", help="Fetch content for this source ID only")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be fetched")
    args = parser.parse_args()

    CONTENT_DIR.mkdir(parents=True, exist_ok=True)

    articles = load_articles()
    # Skip articles already fetched, classified terminal, or retired to permafail.
    pending = [a for a in articles if is_content_pending(a, args.source)]
    # Read before the loop: a failure sets content_attempts, so afterwards
    # every pending article would look like a retry.
    first_attempt_sources = {a.get("source_id") for a in pending if not a.get("content_attempts")}
    # Permafails re-tried because their fetcher's code changed: counted apart,
    # or "N failed" reads as N new failures every night the file is edited.
    code_change_retries = sum(1 for a in pending if a.get("content_status") == "permafail")

    log.info("Found %d articles pending content fetch (of %d total)", len(pending), len(articles))

    if args.dry_run:
        for a in pending:
            log.info("  [PENDING] %s — %s — %s", a["source_id"], a.get("date", "n/a"), a["title"])
        return

    success_count = 0
    fail_count = 0
    permafail_count = 0  # articles retired to permafail THIS run
    dated_count = 0      # undated / year-only rows the article page dated

    for a in pending:
        result, evidence = fetch_with_evidence(a, content_fetcher_for(a))
        if evidence["exception"]:
            log.error("Unexpected error fetching %s (%s): %s", a["id"], a["title"], evidence["exception"])

        if result is not None:
            try:
                fetched_text = result[0].read_text(encoding="utf-8")
            except OSError:
                fetched_text = None
            stale = _stale_issue(a, fetched_text, articles) if fetched_text is not None else None
            if stale is not None:
                result[0].unlink(missing_ok=True)
                evidence = {**evidence, "hints": [(
                    "page_not_updated",
                    f"same text as the earlier issue {stale.get('id')} ({stale.get('date')}) at this URL; "
                    f"the page has not been updated yet")]}
                result = None

        if result is not None:
            content_path, status = result
            a["content_path"] = str(content_path.relative_to(BASE_DIR))
            a["content_status"] = status
            a.pop("content_attempts", None)  # clear the failure counter on success
            a.pop("content_failure", None)
            a.pop("content_retry_after", None)
            a.pop("content_permafailed_at", None)
            if fill_date_from_page(a, evidence.get("page_date"), datetime.now(BJT).strftime("%Y-%m-%d")):
                dated_count += 1
                log.info("  Dated from the article page: %s -> %s (%s)", a["id"], a["date"], a["title"])
            success_count += 1
        else:
            failure = _record_content_failure(a, evidence)
            status = a["content_status"]
            log.warning("  Content failure [%s] %s: %s", failure["label"], a["id"], failure["detail"])
            fail_count += 1
            if status == "permafail":
                permafail_count += 1
                log.warning("  Retired to permafail after %d attempts: %s (%s)",
                            a.get("content_attempts"), a["id"], a["title"])

    # Save all articles back (full rewrite)
    save_articles(articles)
    log.info("Content fetch complete: %d ok, %d failed (%d newly retired to permafail, "
             "%d re-tried after a code change)",
             success_count, fail_count, permafail_count, code_change_retries)

    # Summary
    print(f"\n{'='*60}")
    print(f"Content Fetch — {datetime.now(BJT).strftime('%Y-%m-%d %H:%M BJT')}")
    print(f"{'='*60}")
    print(f"Pending: {len(pending)} | Success: {success_count} | Failed: {fail_count}"
          f" | Retired(permafail): {permafail_count}"
          f" | re-tried after a code change: {code_change_retries}"
          f" | dated from the page: {dated_count}")
    print()

    # Stage 1 and stage 3 both fail the run when nothing at all worked; stage 2
    # used to have no exit code at all, so the pipeline reported "all stages OK"
    # after a night that fetched nothing (audit A1).
    if success_count == 0 and len(first_attempt_sources) >= CONTENT_OUTAGE_MIN_SOURCES:
        log.error("TOTAL CONTENT OUTAGE: new articles from %d sources (%s) and not one "
                  "article fetched", len(first_attempt_sources),
                  ", ".join(sorted(s for s in first_attempt_sources if s)))
        return 1
    return 0


if __name__ == "__main__":
    # sys.exit, not a bare call: main()'s return value was discarded, so the
    # process exited 0 however the run went.
    sys.exit(main() or 0)
