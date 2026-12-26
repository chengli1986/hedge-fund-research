#!/usr/bin/env python3
"""
Hedge Fund Research Fetcher — scrapes research articles from top hedge fund websites.

Sources:
  - Man Group (SSR)
  - Bridgewater (SSR)
  - AQR (Playwright)
  - GMO (Playwright)
  - Oaktree Capital (Playwright)
  - ARK Invest (RSS)

Usage:
  python3 fetch_articles.py                  # fetch all sources
  python3 fetch_articles.py --source man-group  # fetch one source
  python3 fetch_articles.py --dry-run        # show what would be fetched
"""

import argparse
import html
import json
import hashlib
import logging
import os
import re
import unicodedata
import sys
import time
from datetime import datetime, timezone, timedelta, date as date_cls
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, quote, unquote, urlsplit, urlunsplit, urljoin, urlparse

import gmia_compliance  # installs the request guard under GMIA_COMPLIANT=1 (§4.2)
import jsonl_store
import listing_templates
import playwright_nav

import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

import requests
from bs4 import BeautifulSoup

BJT = timezone(timedelta(hours=8))
BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config" / "sources.json"
ENTRYPOINTS_FILE = BASE_DIR / "config" / "entrypoints.json"
INSPECTION_STATE_FILE = BASE_DIR / "config" / "inspection_state.json"
DATA_FILE = BASE_DIR / "data" / "articles.jsonl"
LOG_FILE = BASE_DIR / "logs" / "fetch.log"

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

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


# A later issue at a URL already stored for an earlier one is recognised by a
# forward date jump of at least this many days.
#
# What IS measured (2026-09-16, every source's live listing against the store,
# 26 rows where the same title at the same URL carried a different date):
#   1-4 days    0 rows      <- nothing at all near this threshold
#   16-22 days  3 rows      the uncertain band: one sitemap lastmod that moved
#                           (goehring, audit B6), one annual chart deck re-dated
#                           (janus-henderson), two monthly updates that look
#                           like real issues (loomis-sayles)
#   27-30 days  20 rows     all month-granular dates being re-normalised; the
#                           same-month rule below holds these
#   91-147 days 5 rows      real issues of series that had stalled for months
# and the shortest real gap between consecutive stored issues is 7 days (mfs
# week-in-review), the rest 28-126.
#
# What is NOT measured: the lower bound. No drift of 1-4 days has ever been
# observed, so 3 or 10 would give the same result on today's 42 sources. The
# number is a guess with a safety margin, not a measurement -- do not cite it
# as one. The real discriminator between "a new issue" and "the same document
# re-dated" is the BODY, and stage 3 applies it: duplicate_owner (over
# published_index) is checked BEFORE any model call, so a wrongly ingested
# issue costs a fetch, is labelled duplicate_body and is never published. Date
# proposes; content decides.
ISSUE_MIN_GAP_DAYS = 5

# A listing whose newest item is more than this many days older than the newest
# article already stored for that source has stopped showing what it showed
# before. Measured 2026-09-21 over all 42 sources: 41 matched exactly, one was
# 3 days newer. The acadian incident was 92 days.
BACKWARDS_GRACE_DAYS = 45
LISTING_HEAD_MIN_DATES = 3


# A date that names only a month ("FEB 2026", "2026-02"). parse_date resolves
# those to the month's LAST day, but rows stored before that convention hold the
# FIRST -- so the same research-affiliates article reads as a 27-day forward
# jump. Within one month, a month-granular date is a re-normalisation, never a
# new issue.
_MONTH_ONLY_RE = re.compile(r"^(?:[A-Za-z]{3,9}\.?\s+\d{4}|\d{4}-\d{2}|\d{4}年\d{1,2}月)$")


def _is_month_granular(row: dict) -> bool:
    raw = (row.get("date_raw") or "").strip()
    if raw:
        return bool(_MONTH_ONLY_RE.match(raw))
    # No raw string to read (older rows): a stored 1st or month-end is far more
    # likely a normalised month than a real publication day.
    parsed = row.get("date") or ""
    try:
        d = date_cls.fromisoformat(parsed)
    except (TypeError, ValueError):
        return False
    return d.day == 1 or (d + timedelta(days=1)).day == 1


def _date_gap_days(stored_date: str, new_date: str) -> int:
    """Days from stored_date to new_date; negative if it moved backwards.

    An unparseable date returns 0 (treated as no gap): guessing an issue out of
    a date we cannot read is how a duplicate gets minted.
    """
    try:
        return (date_cls.fromisoformat(new_date) - date_cls.fromisoformat(stored_date)).days
    except (TypeError, ValueError):
        return 0


def article_id(source_id: str, url: str, issue_date: str | None = None) -> str:
    """Generate a stable article ID from source + URL.

    issue_date is set only for a later issue published at a URL already stored
    for an earlier one (see fetch_source); every other id is unchanged.
    """
    key = f"{source_id}:{url}" if issue_date is None else f"{source_id}:{url}#{issue_date}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def load_existing_ids() -> set[str]:
    """Load existing article IDs to avoid duplicates.

    Reads through jsonl_store so a damaged line is reported rather than
    skipped in silence (audit B8): an id that never reaches this set is an
    article stage 1 will fetch and store all over again.
    """
    rows, _ = jsonl_store.read_rows(DATA_FILE, require="id")
    return {r["id"] for r in rows}


def _title_key(title: str) -> str:
    text = unicodedata.normalize("NFKC", title or "").lower()
    return re.sub(r"[^\w]+", " ", text).strip()


# Listing fields that content fetchers read. fetch_source stored a fixed set of
# keys until 2026-09-15, so these never reached articles.jsonl and the
# fallbacks built on them (gsam's API summary for SPA pages, ARK's RSS
# summary) could not fire. tests/test_listing_fields_and_pdf_urls.py fails if
# fetch_content reads a field that is neither stored nor listed here.
LISTING_FIELDS_KEPT = ("summary", "category", "gsam_summary")


def title_date_keys(rows, title_only_sources=frozenset()) -> dict[tuple[str, str, str], str]:
    """(source_id, normalised title, date) -> stored article id.

    article_id hashes the URL, and sites rename slugs after publishing, so the
    URL is not a stable identity. On 2026-09-14 twelve (source, title, date)
    groups were stored twice -- metlife, mfs, brookfield and rothschild slug
    renames, man-group "%20" -> "-", an ares case variant, apollo's
    two-section listing, cohen-steers' "-fp" edition, a matthews transcript
    page. Undated rows are left out: several sources publish no dates and a
    bare title repeats across years.

    Sources in title_only_sources (sources.json "dedupe_on_title") match on
    title alone, stored under the date slot "*": Cohen & Steers republishes a
    piece per audience on later dates ("-fp", "-inst", "-global").

    A row whose month-only date scripts/refine_dates.py replaced is also keyed
    under the listing's date (date_listed): that is what the listing shows.
    """
    keys: dict[tuple[str, str, str], str] = {}
    for r in rows:
        title = _title_key(r.get("title", ""))
        dates = {r.get("date"), r.get("date_listed")}
        if r.get("source_id") in title_only_sources:
            dates = {"*"}
        for date in dates:
            if title and date:
                keys.setdefault((r.get("source_id", ""), title, date), r.get("id", ""))
    return keys


def load_existing_rows() -> list[dict]:
    rows, _ = jsonl_store.read_rows(DATA_FILE)
    return rows


def load_entrypoints() -> dict:
    """Load entrypoints config. Returns empty structure if file missing."""
    if ENTRYPOINTS_FILE.exists():
        try:
            return json.loads(ENTRYPOINTS_FILE.read_text())
        except (json.JSONDecodeError, KeyError):
            log.warning("Failed to parse %s, using empty entrypoints", ENTRYPOINTS_FILE)
    return {"version": 1, "sources": {}}


def get_source_url(source: dict, entrypoints: dict) -> str:
    """Get the best URL for a source: active entrypoint > sources.json fallback."""
    source_id = source["id"]
    ep_source = entrypoints.get("sources", {}).get(source_id, {})
    for ep in ep_source.get("entrypoints", []):
        if ep.get("active", False):
            return ep["url"]
    return source["url"]


# What THIS process measured, per source. The file on disk is the record kept
# between runs; this is the record of the run in progress. main() reads it
# rather than the file, because a --dry-run deliberately does not write the
# file (so the file holds the last REAL run) and because a failed write is
# swallowed on purpose -- in both cases reading the file back means reporting
# numbers this run did not produce (audit B10).
_run_metrics: dict[str, dict] = {}


def run_metrics() -> dict[str, dict]:
    """Per-source metrics measured by this process."""
    return _run_metrics


def _preserve_unreadable_state() -> None:
    """Copy an unreadable inspection_state.json aside before it is replaced.

    Never raises: this runs inside instrumentation that must not be able to
    kill the pipeline it measures.
    """
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup = INSPECTION_STATE_FILE.with_name(f"{INSPECTION_STATE_FILE.name}.corrupt-{stamp}")
        backup.write_bytes(INSPECTION_STATE_FILE.read_bytes())
        log.error("STATE FILE UNREADABLE: %s could not be parsed; kept a copy at %s. Every "
                  "source's consecutive_zero_count restarts from this run -- silence alerts "
                  "are delayed until the streaks rebuild.", INSPECTION_STATE_FILE, backup.name)
    except OSError as exc:
        log.error("STATE FILE UNREADABLE: %s could not be parsed, and the copy failed too (%s)",
                  INSPECTION_STATE_FILE, exc)


def record_quality_metrics(source_id: str, total_found: int, new_count: int,
                           gated_count: int, mismatch_count: int,
                           dry_run: bool = False, refusal: str | None = None) -> None:
    """Record fetch quality metrics to inspection_state.json.  Never raises.

    A dry run records nothing: --dry-run is how a source is inspected, and
    inspecting must not move last_inspected_at or the consecutive_zero_count
    the fetcher-health email reads to decide a source has gone silent.

    Same rule analyze_articles._append_usage_log states for the token log:
    instrumentation must not be able to kill the pipeline it measures.  This one
    is now called from fetch_source's two FAILURE paths as well as its success
    path, and fetch_source runs inside a bare `for source in sources:` loop with
    no try/except -- so an OSError here would end the whole run, and because
    save_articles(all_new) comes after that loop, every article already fetched
    that night would be discarded rather than saved.

    The write goes through a temp file + os.replace, like save_articles and
    fetch_content._atomic_write.  A plain write_text truncates in place, and a
    kill mid-write leaves a partial file that the read below turns into
    `state = {}` -- silently resetting consecutive_zero_count for every source.

    That reset is audit finding B4: this function used to answer an unreadable
    file by starting an empty dict and writing its own source back as the WHOLE
    file, so one bad read deleted 41 other sources' zero streaks and pushed
    their alerts back by as many nights.  It cannot refuse to write instead --
    the fleet would record nothing until a human noticed -- so it keeps a
    timestamped copy of the bad file (evidence, and the counters can be read
    back out of it by hand), says so at ERROR, and carries on.  The daily
    health check reports the copies, because a log line is not a destination.
    """
    state: dict = {}
    if INSPECTION_STATE_FILE.exists():
        unreadable = False
        try:
            state = json.loads(INSPECTION_STATE_FILE.read_text())
        except OSError as e:
            log.warning("  quality metrics read failed (%s): %s", INSPECTION_STATE_FILE, e)
            return
        except json.JSONDecodeError:
            state, unreadable = {}, True
        if not isinstance(state, dict):
            state, unreadable = {}, True
        # A valid but empty {} (a reset) is not damage: no ERROR, no copy.
        if unreadable and not dry_run:
            # A dry run inspects; it must not write even the evidence copy.
            _preserve_unreadable_state()

    prev = state.get(source_id, {})
    consecutive_zero = prev.get("consecutive_zero_count", 0)
    if total_found == 0:
        consecutive_zero += 1
    else:
        consecutive_zero = 0

    gated_ratio = gated_count / max(total_found, 1)

    record = {
        # BJT, like every other file this pipeline writes (articles.jsonl,
        # gmia-fetcher-health.json, template-census.jsonl, ab-gate.jsonl).
        # This one stamped UTC -- the machine's clock -- and two readers
        # printed it verbatim next to a label saying BJT, showing a 03:45
        # fetch as 19:45. Every stamp is offset-aware, so the switch changes
        # no comparison; it changes what a human reads.
        "last_inspected_at": datetime.now(BJT).isoformat(),
        # Why the count is zero, when it is zero because WE refused the batch:
        # without it a refusal is indistinguishable from the site being down.
        **({"last_refusal": refusal} if refusal else {}),
        "consecutive_zero_count": consecutive_zero,
        "last_article_count": total_found,
        "last_gated_ratio": round(gated_ratio, 2),
        "last_mismatch_count": mismatch_count,
    }
    _run_metrics[source_id] = record
    if dry_run:
        # Measured, not recorded: --dry-run is how a source is inspected, and
        # inspecting must not move last_inspected_at or the zero streak.
        log.debug("  dry run: not recording quality metrics for %s", source_id)
        return
    state[source_id] = record

    tmp_path = INSPECTION_STATE_FILE.with_suffix(INSPECTION_STATE_FILE.suffix + ".tmp")
    try:
        tmp_path.write_text(json.dumps(state, indent=2, ensure_ascii=False))
        os.replace(str(tmp_path), str(INSPECTION_STATE_FILE))
    except Exception as e:
        log.warning("  quality metrics write failed (%s): %s", INSPECTION_STATE_FILE, e)
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def check_anomalies(metrics: dict) -> list[str]:
    """Check metrics for anomaly conditions. Returns list of alert messages."""
    alerts: list[str] = []
    if metrics.get("consecutive_zero_count", 0) >= 2:
        alerts.append("Consecutive zero articles detected — entrypoint may be broken")
    if metrics.get("last_gated_ratio", 0) > 0.5:
        alerts.append("More than half the listing is locked — the entrypoint may point to members-only content")
    # "last_valid_body_ratio < 0.3" used to be a third alert. It was
    # 1 - gated_ratio, so it fired only when the gated alert already had, and
    # its text ("content extraction failing") described something this record
    # does not measure -- extraction happens in stage 2. Removed 2026-09-16
    # with the field; a duplicate signal with a wrong explanation sends a
    # human looking in the wrong place.
    if metrics.get("last_mismatch_count", 0) > 3:
        alerts.append("High source mismatch count (>3) — entrypoint may have drifted")
    return alerts


# Leading abbreviated month followed by a period, e.g. "Aug. 14, 2026" or
# "Sept. 2026". Anchored so a period elsewhere in the string is left alone.
_AP_MONTH_RE = re.compile(
    r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)\.\s+",
    re.IGNORECASE,
)


def parse_date(date_str: str) -> Optional[str]:
    """Try to parse various date formats into ISO format.

    Month-only formats (e.g. "May 2026") resolve to the last day of that month
    so staleness checks don't penalise sources ~30 days early (KKR / Cambridge
    Associates publish month-granularity dates with no specific day).
    """
    import calendar as _cal
    date_str = date_str.strip()

    # AP house style writes abbreviated months with a trailing period
    # ("Aug. 14, 2026") and spells September with four letters ("Sept."), and
    # strptime's %b accepts neither — MSCI switched to this style in 2026-08
    # and every date on the source silently became None. Normalise to the
    # three-letter form the format table below already understands.
    date_str = _AP_MONTH_RE.sub(lambda m: m.group(1)[:3] + " ", date_str)

    # ISO 8601 with a time component (e.g. "2026-07-09T23:00:00Z") — parse the
    # date part directly rather than falling through to the ambiguous
    # %m/%d/%Y vs %d/%m/%Y ordering below (Rothschild & Co redesign, 2026-08).
    if "T" in date_str:
        try:
            return datetime.strptime(date_str.split("T", 1)[0], "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            pass

    _MONTH_ONLY_FMTS = {"%B %Y", "%b %Y"}
    for fmt in [
        "%B %d, %Y",      # March 18, 2026
        "%b %d, %Y",      # Mar 18, 2026
        "%B %d %Y",       # March 18 2026 (no comma)
        "%b %d %Y",       # Mar 18 2026 / "Nov. 30 2026" (Aspect Capital, 2026-12)
        "%d %B %Y",       # 18 March 2026
        "%d %b %Y",       # 18 Mar 2026
        "%Y-%m-%d",        # 2026-03-18
        "%m/%d/%Y",        # 03/18/2026
        "%B %Y",           # March 2026
        "%b %Y",           # Mar 2026 / Apr 2026
        "%d/%m/%Y",        # 18/03/2026
    ]:
        try:
            dt = datetime.strptime(date_str, fmt)
            if fmt in _MONTH_ONLY_FMTS:
                last_day = _cal.monthrange(dt.year, dt.month)[1]
                dt = dt.replace(day=last_day)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _validate_hostname(url: str, expected_hostname: str) -> bool:
    """Check that a URL's hostname ends with the expected domain."""
    from urllib.parse import urlparse
    hostname = urlparse(url).hostname or ""
    return hostname == expected_hostname or hostname.endswith("." + expected_hostname)


# ---------------------------------------------------------------------------
# SSR Fetchers (requests + BeautifulSoup)
# ---------------------------------------------------------------------------

def fetch_cambridge_associates(source: dict) -> list[dict]:
    """Fetch articles from Cambridge Associates (SSR).

    Structure: article.c-list-article containing:
      h2/h3 > a.c-link (title + full href),
      p.c-type--body-sm ("March 2026" format → %B %Y)
    """
    resp = requests.get(source["url"], headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    expected_host = source["expected_hostname"]

    articles = []
    for card in soup.select("article.c-list-article"):
        link_el = card.select_one("h2 a, h3 a")
        if not link_el:
            continue
        href = link_el.get("href", "")
        if not href or not _validate_hostname(href, expected_host):
            continue
        title = link_el.get_text(strip=True)
        if not title:
            continue

        date_el = card.select_one("p.c-type--body-sm")
        date_raw = date_el.get_text(strip=True) if date_el else ""
        parsed_date = parse_date(date_raw) if date_raw else None

        articles.append({
            "title": title,
            "url": href,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]

_MAN_GROUP_DATE_RE = re.compile(r"^[A-Z][a-z]{2,8} \d{4}$")  # "Jul 2026" / "July 2026"


# From 2026-09-15 man.com/insights shows a "Confirm your region / country /
# Select your role" form and no article cards until it is submitted. The choice
# lives in the server-side session (not a static cookie like METLIFE_COOKIES),
# so the form is posted in a requests.Session and the listing read in it.
# Same declaration as metlife's -- Americas / United States / Institutional
# Investor -- approved by the owner on 2026-09-15. Article pages still serve
# their body without it.
_MAN_GROUP_ATTESTATION_FORM = "form#mangroup-digital-attestation-form"
MAN_GROUP_ATTESTATION = {"regions": "AM", "country_AM": "237", "country_mobile_AM": "237",
                         "selected_country": "237", "investor_type": "2", "op": "Accept"}


def _man_group_attested_listing(url: str) -> BeautifulSoup:
    session = requests.Session()
    session.headers.update(HEADERS)
    page = session.get(url, timeout=30)
    page.raise_for_status()
    form = BeautifulSoup(page.text, "html.parser").select_one(_MAN_GROUP_ATTESTATION_FORM)
    if form is None or not gmia_compliance.attestation_allowed("man-group"):
        return BeautifulSoup(page.text, "html.parser")
    fields: dict[str, str] = {}
    for el in form.select("input[name], select[name]"):
        if el.name == "select":
            chosen = el.select_one("option[selected]")
            fields[el["name"]] = chosen.get("value", "") if chosen else ""
        elif el.get("type") not in ("radio", "checkbox") or el.has_attr("checked"):
            fields[el["name"]] = el.get("value", "")
    fields.update(MAN_GROUP_ATTESTATION)
    posted = session.post(urljoin(url, form.get("action") or url), data=fields, timeout=30)
    posted.raise_for_status()
    listing = session.get(url, timeout=30)
    listing.raise_for_status()
    soup = BeautifulSoup(listing.text, "html.parser")
    if soup.select_one(_MAN_GROUP_ATTESTATION_FORM) and not soup.select('div.card a[href*="/insights/"]'):
        log.warning("  man-group: listing still gated after submitting the role attestation")
    return soup


def fetch_man_group(source: dict) -> list[dict]:
    """Fetch articles from Man Group (SSR).

    Site redesigned ~2026-07 (old div.teaser__wrap layout is gone).
    HTML structure: div.card > a[href*="/insights/"] contains:
      - top chip div.text-blue with content type ("Article" / "Podcast")
      - banner div.bg-primary with spans: optional series name
        ("Views From the Floor" etc.) + month-granularity date ("Jul 2026")
      - h5 with the title, sibling span.fs-6 with the summary
    Dates have no day component; parse_date resolves them to month-end.
    Featured carousel entries (div.render-component tabs) carry no date and
    duplicate the card list, so only div.card entries are parsed.
    """
    resp = requests.get(source["url"], headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    if soup.select_one(_MAN_GROUP_ATTESTATION_FORM) and not soup.select('div.card a[href*="/insights/"]'):
        soup = _man_group_attested_listing(source["url"])

    articles = []
    seen_urls: set[str] = set()
    for card in soup.select("div.card"):
        link = card.select_one('a[href*="/insights/"]')
        if not link:
            continue
        url = urljoin(source["url"], link.get("href", ""))
        if url in seen_urls:
            continue
        seen_urls.add(url)

        title_el = card.select_one("h5")
        title_text = title_el.get_text(strip=True) if title_el else ""
        if not title_text or len(title_text) < 5:
            continue

        date_str = ""
        series = ""
        band = card.select_one("div.bg-primary")
        if band:
            for span in band.select("span"):
                text = span.get_text(strip=True)
                if _MAN_GROUP_DATE_RE.match(text):
                    date_str = text
                elif text and not series:
                    series = text

        chip_el = card.select_one("div.text-blue")
        category = chip_el.get_text(strip=True) if chip_el else ""

        summary_el = card.select_one(".card-body span")
        summary = summary_el.get_text(strip=True) if summary_el else ""

        articles.append({
            "title": title_text,
            "series": series,
            "category": category,
            "summary": summary,
            "url": url,
            "date": parse_date(date_str) if date_str else None,
            "date_raw": date_str,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_bridgewater(source: dict) -> list[dict]:
    """Fetch articles from Bridgewater Associates (SSR).

    HTML structure: a.Link[href*=research-and-insights] with
      - aria-label for title
      - sibling div.PromoC-date for date
    """
    resp = requests.get(source["url"], headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    articles = []
    seen_urls: set[str] = set()

    for link in soup.select("a.Link[href*='/research-and-insights/']"):
        href = link.get("href", "")
        if not href or href.rstrip("/") == source["url"].rstrip("/"):
            continue
        url = urljoin(source["url"], href)
        if url in seen_urls:
            continue
        seen_urls.add(url)

        title = link.get("aria-label", "") or link.get_text(strip=True)
        if not title or len(title) < 5:
            continue
        skip = ("research and insights", "read more", "learn more", "research & insights")
        if title.lower().strip() in skip:
            continue

        # Date is in a sibling div.PromoC-date within the PromoC card.
        # SectionLead hero links have no date (evergreen featured piece) — skip them.
        if link.find_parent(class_="SectionLead"):
            continue

        date_str = ""
        parent = link.parent
        if parent:
            date_el = parent.select_one(".PromoC-date")
            if not date_el and parent.parent:
                date_el = parent.parent.select_one(".PromoC-date")
            if date_el:
                date_str = date_el.get_text(strip=True)

        articles.append({
            "title": title.strip(),
            "url": url,
            "date": parse_date(date_str) if date_str else None,
            "date_raw": date_str,
        })

    return articles[:source.get("max_articles", 10)]


# ---------------------------------------------------------------------------
# Playwright Fetchers (for CSR / JS-rendered sites)
# ---------------------------------------------------------------------------

def _site_base(url: str) -> str:
    """``scheme://host`` of ``url`` — the base every relative href resolves against.

    Always derive the base from the URL the fetcher was handed (``source["url"]``
    for listing fetchers, ``article["url"]`` for content fetchers) rather than
    writing the host in the code.  When Research Affiliates became Syzygy Asset
    Management (2026-08-21), ``config/sources.json`` was pointed at the new host
    and the fetcher still returned **0 articles with no error**: every href was
    rebuilt on the hardcoded old host and then dropped by ``_validate_hostname``.
    A rename is supposed to cost one config edit.

    ``tests/test_no_hardcoded_hosts.py`` fails the build if a fetcher goes back
    to a literal.
    """
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _get_playwright_page(
    url: str,
    wait_selector: Optional[str] = None,
    wait_ms: int = 5000,
    wait_until: str = "networkidle",
    timeout: int = 30000,
    init_script: Optional[str] = None,
    scroll_steps: int = 0,
):
    """Launch Playwright, navigate, wait for content, return page HTML.

    Sites with always-on analytics beacons (BlackRock, Capital Group) never
    reach `networkidle` — pass `wait_until="domcontentloaded"` for those.
    Use `init_script` to pre-seed localStorage/cookies before page JS runs
    (e.g. Osano consent state to unblock dynamically-loaded content).
    `scroll_steps` wheels the page down up to that many times (1000px, 1s
    apart) before the selector wait, stopping as soon as `wait_selector`
    matches, for listings that render their cards only once scrolled.
    troweprice, measured 2026-11-16: 0 tiles unscrolled; wheeling straight
    after domcontentloaded at 500ms steps also 0 (the page script is not
    listening yet); 1s steps found them after 4 steps in 4 runs of 4.
    Off by default.
    """
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = gmia_compliance.launch(p)
        context = gmia_compliance.new_context(
            browser,
            user_agent=HEADERS["User-Agent"],
            viewport={"width": 1440, "height": 900},
        )
        if init_script:
            gmia_compliance.add_init_script(context, init_script)
        page = context.new_page()
        # A never-settling site is slow, not broken: see playwright_nav.
        playwright_nav.goto_with_fallback(page, url, wait_until=wait_until, timeout=timeout)
        for _ in range(scroll_steps):
            page.mouse.wheel(0, 1000)
            page.wait_for_timeout(1000)
            if wait_selector and page.query_selector(wait_selector):
                break
        if wait_selector:
            try:
                page.wait_for_selector(wait_selector, timeout=10000)
            except Exception:
                pass
        page.wait_for_timeout(wait_ms)
        html = page.content()
        browser.close()
    return html


# AQR's Sitecore is fully SSR with the right headers; no consent cookie needed.
# Previously required an Osano consent token, but an expired/invalid token now causes
# Sitecore to return data-totalpages=0 (empty list). Omitting the cookie works correctly.
#
# WAF block pattern: Citrix NetScaler WAF (IP reputation) returns the page skeleton with
# data-totalpages=0 AND empty featured-article content (&nbsp; placeholder).  This is an
# IP-level block (e.g. datacenter IPs) and a 60s retry won't help — skip retry in that case.


def _aqr_is_waf_blocked(html: str) -> bool:
    """Return True when Citrix NetScaler WAF blocks article content for this IP."""
    return 'data-totalpages="0"' in html and 'insights-featured-article-v2__content' in html and '<p>&nbsp;</p>' in html


def fetch_aqr(source: dict) -> list[dict]:
    """Fetch articles from AQR (requests — SSR).

    Structure:
      Featured: a.insights-featured-article-v2 + p.article-date
      List: div.search-list-v2__item > a.h2 + p.article__date
    Citrix NetScaler rate-limits burst requests — retry once after 60s on empty response.
    If WAF IP-block is detected (empty skeleton), skip retry and return [] immediately.
    """
    _AQR_HEADERS = {
        # Chrome/124 is required — AQR's Sitecore returns totalpages=0 with Chrome/131+
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Referer": f'{_site_base(source["url"])}/',
    }
    _AQR_COOKIES = {"shell#lang": "en"}

    resp = requests.get(source["url"], headers=_AQR_HEADERS, cookies=_AQR_COOKIES, timeout=30)
    resp.raise_for_status()

    if 'data-totalpages="0"' in resp.text or 'data-totalpages="' not in resp.text:
        if _aqr_is_waf_blocked(resp.text):
            log.warning("AQR: Citrix WAF IP-block detected (empty skeleton) — skipping retry")
            return []
        log.warning("AQR: empty response (totalpages=0), retrying after 60s")
        time.sleep(60)
        resp = requests.get(source["url"], headers=_AQR_HEADERS, cookies=_AQR_COOKIES, timeout=30)
        resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    articles = []

    # Featured article
    featured_link = soup.select_one("a.insights-featured-article-v2")
    if featured_link:
        title = featured_link.get_text(strip=True)
        href = featured_link.get("href", "")
        date_el = soup.select_one("p.article-date")
        date_str = date_el.get_text(strip=True) if date_el else ""
        topic_el = featured_link.find_parent().find_previous_sibling("span") if featured_link.find_parent() else None
        category = topic_el.get_text(strip=True) if topic_el else ""
        summary_el = soup.select_one("p.text--small-v2")
        summary = summary_el.get_text(strip=True) if summary_el else ""
        if title and href:
            articles.append({
                "title": title,
                "category": category,
                "summary": summary,
                "url": urljoin(_site_base(source["url"]), href),
                "date": parse_date(date_str) if date_str else None,
                "date_raw": date_str,
            })

    # List articles
    for item in soup.select("div.search-list-v2__item"):
        link = item.select_one("a.h2")
        if not link:
            continue
        title = link.get_text(strip=True)
        href = link.get("href", "")
        if not title or not href:
            continue

        date_el = item.select_one("p.article__date")
        date_str = date_el.get_text(strip=True) if date_el else ""

        topic_el = item.select_one("p.eyebrow")
        category = topic_el.get_text(strip=True) if topic_el else ""

        summary_el = item.select_one("p.article__summary")
        summary = summary_el.get_text(strip=True) if summary_el else ""

        articles.append({
            "title": title,
            "category": category,
            "summary": summary,
            "url": urljoin(_site_base(source["url"]), href),
            "date": parse_date(date_str) if date_str else None,
            "date_raw": date_str,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_gmo(source: dict) -> list[dict]:
    """Fetch articles from GMO via their JSON API (no Playwright needed).

    API: /api/articles/getArticlesResearchLibrary?uid=...&isGmo=...&currentPage=1
    Requires cookie: GMO_region=NorthAmerica
    Token params extracted from page HTML data-endpoint attribute.
    """
    # First get the page to extract API tokens from data-endpoint
    resp = requests.get(source["url"], headers=HEADERS,
                        cookies={"GMO_region": "NorthAmerica"}, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    # Extract API endpoint from data-endpoint attribute on section.article-grid
    grid = soup.select_one("section.article-grid[data-endpoint]")
    if not grid:
        log.warning("GMO: could not find article-grid data-endpoint")
        return []
    api_url = _site_base(source["url"]) + grid["data-endpoint"] + "&currentPage=1"

    # Fetch the JSON API. Referer is required — without it the EPiServer
    # backend returns a 500 "Something Went Wrong" page (started 2026-04-16).
    api_resp = requests.get(api_url, headers={**HEADERS, "Referer": source["url"]},
                            cookies={"GMO_region": "NorthAmerica"}, timeout=30)
    api_resp.raise_for_status()
    data = api_resp.json()

    articles = []
    for item in data.get("listing", []):
        title = item.get("Title", "").strip()
        if not title:
            continue
        url_path = item.get("URL", "")
        url = urljoin(_site_base(source["url"]), url_path) if url_path else ""
        date_raw = item.get("Date", "")
        date_data = item.get("dateData", "")  # MM-DD-YYYY format

        parsed_date = None
        if date_data:
            try:
                parsed_date = datetime.strptime(date_data, "%m-%d-%Y").strftime("%Y-%m-%d")
            except ValueError:
                parsed_date = parse_date(date_raw) if date_raw else None
        elif date_raw:
            parsed_date = parse_date(date_raw)

        articles.append({
            "title": title,
            "category": item.get("Type", ""),
            "author": item.get("Author", "").removeprefix("By ").strip(),
            "summary": item.get("Teaser", "").strip(),
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
            "gated": item.get("Lock", False),
        })

    return articles[:source.get("max_articles", 10)]


def fetch_oaktree(source: dict) -> list[dict]:
    """Fetch articles from Oaktree Capital (Playwright — CSR).

    Structure: div.insight-item > a containing:
      span.insights-type (category), time.date (date),
      span.title-link (title), span.read-more (badge)
    """
    html = _get_playwright_page(source["url"], wait_selector="div.insight-item")
    soup = BeautifulSoup(html, "html.parser")

    articles = []
    expected_host = source["expected_hostname"]
    for item in soup.select("div.insight-item"):
        link = item.select_one("a[href]")
        if not link:
            continue

        title_el = item.select_one("span.title-link")
        if not title_el:
            continue
        title = title_el.get_text(strip=True)
        if not title:
            continue

        href = link.get("href", "")
        # External links use data-link attribute
        if href == "#":
            href = link.get("data-link", "")
        if not href:
            continue
        url = urljoin(_site_base(source["url"]), href)
        if not _validate_hostname(url, expected_host):
            log.warning("Oaktree: skipping external URL %s", url)
            continue

        date_el = item.select_one("time.date")
        date_str = ""
        parsed_date = None
        if date_el:
            # Prefer datetime attribute (ISO format)
            dt_attr = date_el.get("datetime", "")
            if dt_attr:
                try:
                    parsed_date = datetime.fromisoformat(dt_attr.replace("Z", "+00:00")).strftime("%Y-%m-%d")
                except ValueError:
                    pass
            date_str = date_el.get_text(strip=True)
            if not parsed_date:
                parsed_date = parse_date(date_str)

        category_el = item.select_one("span.insights-type")
        category = category_el.get_text(strip=True) if category_el else ""

        badge_el = item.select_one("span.read-more")
        content_type = badge_el.get_text(strip=True) if badge_el else ""

        # Skip "Archived Memos" hub page
        if title.lower() in ("archived memos", "insights"):
            continue

        articles.append({
            "title": title,
            "category": category,
            "content_type": content_type,  # Read/Listen/Watch
            "url": url,
            "date": parsed_date,
            "date_raw": date_str,
        })

    # Deduplicate audio+text versions (keep text "Read" version)
    seen_titles: dict[str, int] = {}
    for i, a in enumerate(articles):
        base_title = a["title"].replace(" (Audio)", "")
        if base_title in seen_titles:
            existing_idx = seen_titles[base_title]
            if articles[existing_idx].get("content_type") != "Read" and a.get("content_type") == "Read":
                seen_titles[base_title] = i
        else:
            seen_titles[base_title] = i

    unique = [articles[i] for i in sorted(seen_titles.values())]
    return unique[:source.get("max_articles", 10)]


def fetch_wellington(source: dict) -> list[dict]:
    """Fetch articles from Wellington Management (Playwright — CSR/AEM).

    Structure: section.insight.article containing:
      a.insight__title (title + href), a.insight__link (href fallback),
      date[datetime] (ISO date attr), div.insight__contentType > span (category)
    """
    base_url = _site_base(source["url"])
    html = _get_playwright_page(source["url"], wait_selector="section.insight.article")
    soup = BeautifulSoup(html, "html.parser")
    expected_host = source["expected_hostname"]

    articles = []
    # The listing repeats the same card (measured 2026-09-25: 10 cards, 6
    # distinct URLs), so without this the copies eat the max_articles budget
    # and the articles further down the page are never ingested.
    seen_urls: set[str] = set()
    for item in soup.select("section.insight.article"):
        title_el = item.select_one("a.insight__title")
        if not title_el:
            continue
        title = title_el.get_text(strip=True)
        if not title:
            continue

        link_el = item.select_one("a.insight__link") or title_el
        href = link_el.get("href", "") or title_el.get("href", "")
        if not href:
            continue
        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host):
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)

        date_el = item.select_one("date[datetime]")
        parsed_date = None
        date_raw = ""
        if date_el:
            dt_attr = date_el.get("datetime", "")
            if dt_attr:
                try:
                    parsed_date = datetime.fromisoformat(dt_attr).strftime("%Y-%m-%d")
                except ValueError:
                    parsed_date = parse_date(dt_attr)
            date_raw = date_el.get_text(strip=True)

        category_el = item.select_one("div.insight__contentType span")
        category = category_el.get_text(strip=True) if category_el else ""

        articles.append({
            "title": title,
            "category": category,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


_DATE_WORDS: frozenset[str] = frozenset([
    "jan", "feb", "mar", "apr", "may", "jun",
    "jul", "aug", "sep", "oct", "nov", "dec",
    "january", "february", "march", "april", "june", "july",
    "august", "september", "october", "november", "december",
    # "may" omitted — identical to its abbreviation, already present above
])


def _is_date_eyebrow(text: str) -> bool:
    """Return True if an eyebrow label looks like a date rather than a category.

    Note: short month names that double as common words ("may", "mar") may
    produce false positives for unusual category labels.
    """
    lower = text.lower()
    return (
        any(re.search(r"\b" + w + r"\b", lower) for w in _DATE_WORDS)
        or bool(re.match(r"\d", text.strip()))
    )


def fetch_troweprice(source: dict) -> list[dict]:
    """Fetch articles from T. Rowe Price (Playwright — CSR/AEM).

    Structure: div.b-grid-item--12-col cards containing:
      h2.beacon-article-tile__title > a (link + title),
      span.beacon-article-tile__eyebrow ("Date · Category" combined)

    wait_until="domcontentloaded" (not the default "networkidle"): every page
    load fires ~75 CSP-violation reports to api.public.troweprice.com and a few
    of them never settle, so networkidle is reached only about half the time
    (measured 2026-09-03: 3 of 6 loads never idled within 35s, while the cards
    were already in the DOM after ~3s).  Under networkidle both health-probe
    attempts timed out on 2026-09-03 and the source was reported FAIL.  The
    wait_selector below is what actually guarantees readiness.
    """
    base_url = _site_base(source["url"])
    # The tiles are lazy-loaded since ~2026-11-14: unscrolled the page holds
    # none (0 articles two days running), so scroll before reading it.
    html = _get_playwright_page(
        source["url"],
        wait_until="domcontentloaded",
        wait_selector="h2.beacon-article-tile__title a",
        scroll_steps=10,
    )
    soup = BeautifulSoup(html, "html.parser")
    expected_host = source["expected_hostname"]

    articles = []
    for item in soup.select("div.b-grid-item--12-col"):
        link_el = item.select_one("h2.beacon-article-tile__title a")
        if not link_el:
            continue
        href = link_el.get("href", "")
        if not href:
            continue
        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host):
            continue

        # get_text(" ") + collapse, not get_text(strip=True): the listing
        # renders non-breaking spaces inside titles ("The Long View:\xa0Wael
        # Sawan") and wraps parts of headlines in inline tags, which strip=True
        # would weld together (the c149894 defect).
        title = re.sub(r"\s+", " ", link_el.get_text(" ")).strip()
        if not title:
            continue

        eyebrow_el = item.select_one("span.beacon-article-tile__eyebrow")
        date_raw = ""
        category = ""
        if eyebrow_el:
            eyebrow_text = eyebrow_el.get_text(strip=True)
            parts = [p.strip() for p in eyebrow_text.split("·", 1)]
            date_raw = parts[0] if parts else ""
            category = parts[1] if len(parts) > 1 else ""
        parsed_date = parse_date(date_raw) if date_raw else None

        articles.append({
            "title": title,
            "category": category,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_researchaffiliates(source: dict) -> list[dict]:
    """Fetch articles from Syzygy Asset Management, formerly Research Affiliates.

    2026-08 rename: researchaffiliates.com now 302s every listing path
    (/insights, /insights/publications, /publications, /research) to its own
    homepage via a CloudFront Function, while *article* URLs 302 to
    ``www.syzygyassetmanagement.com/insights/publications/articles/<slug>``.
    The new site carries the same Next.js markup and the full archive, so only
    the host changed. The source id stays ``research-affiliates`` (stable key);
    the base URL is derived from ``source["url"]`` instead of being hardcoded,
    so a future host move needs a config edit only.

    Site was rewritten to Next.js + Tailwind utility classes (~Apr 2026), so the
    legacy ``a.listing__item`` / ``.item__date`` / ``.item__title`` selectors no
    longer match. Articles are now bare ``<a href="/insights/publications/articles/...">``
    with:
      - ``<img alt="...">`` carrying the title (next/image standard alt)
      - anchor inner text containing the date as ``MMM YYYY`` (e.g. ``APR 2026``)

    The same anchor appears multiple times on the listing page (related-articles
    rails, etc.), so we dedup by URL and trim to ``max_articles`` afterwards.

    wait_until="networkidle" (not "domcontentloaded"): the anchor elements appear
    early but Next.js hydrates the date text asynchronously — reading too soon
    yields empty anchor text and date=None, which causes the health probe to WARN.
    """
    html = _get_playwright_page(
        source["url"],
        wait_until="networkidle",
        wait_selector='a[href*="/insights/publications/articles/"]',
        timeout=30000,
    )
    soup = BeautifulSoup(html, "html.parser")
    expected_host = source["expected_hostname"]
    parsed_base = urlparse(source["url"])
    base_url = f"{parsed_base.scheme}://{parsed_base.netloc}"

    seen_urls: set[str] = set()
    articles = []
    for item in soup.select('a[href*="/insights/publications/articles/"]'):
        href = item.get("href", "")
        if not href:
            continue
        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host):
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)

        # 2026-11 markup: card images became lazy placeholders with no <img alt>, and
        # the title sits in a ckeditor-szg-h* heading div (h3-5 on the listing). Only
        # the featured card kept an alt, so from 2026-11-04 one article was found a
        # run and on 2026-12-03 none. The alt and the old flex-col layout stay as
        # fallbacks.
        heading = item.select_one('[class*="ckeditor-szg-h"]')
        title = heading.get_text(" ", strip=True) if heading else ""
        if not title:
            img = item.find("img", alt=True)
            title = (img.get("alt") or "").strip() if img else ""
        if not title:
            text_block = item.select_one("div.flex.flex-col")
            if text_block:
                inner_divs = text_block.find_all("div", recursive=False)
                if len(inner_divs) >= 2:
                    title = inner_divs[1].get_text(strip=True)
        if not title:
            continue

        anchor_text = item.get_text(" ", strip=True)
        match = re.search(r"\b([A-Z]{3})\s+(\d{4})\b", anchor_text)
        date_raw = f"{match.group(1)} {match.group(2)}" if match else ""
        # "APR 2026" → "Apr 2026" so parse_date's "%b %Y" format matches
        parsed_date = parse_date(date_raw.title()) if date_raw else None

        articles.append({
            "title": title,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_pimco(source: dict) -> list[dict]:
    """Fetch articles from PIMCO (Playwright — Coveo search engine).

    Structure: div.coveo-list-layout.CoveoResult cards containing:
      a.CoveoResultLink (title + href),
      div.result-date   ("4/16/2026" format, parsed as %m/%d/%Y)

    Page never reaches networkidle (Coveo's analytics/tracking beacons keep
    firing), so wait_until='domcontentloaded' is required — same fix as
    BlackRock. Verified 2026-07-19: networkidle times out at the full 30s;
    domcontentloaded loads in ~1.3s with the target selector present.
    """
    html = _get_playwright_page(
        source["url"],
        wait_selector="div.coveo-list-layout.CoveoResult",
        wait_until="domcontentloaded",
    )
    soup = BeautifulSoup(html, "html.parser")
    expected_host = source["expected_hostname"]

    articles = []
    for card in soup.select("div.coveo-list-layout.CoveoResult"):
        link_el = card.select_one("a.CoveoResultLink")
        if not link_el:
            continue
        href = link_el.get("href", "")
        if not href or not _validate_hostname(href, expected_host):
            continue

        title = link_el.get_text(strip=True)
        if not title:
            continue

        date_el = card.select_one(".result-date")
        date_raw = date_el.get_text(strip=True) if date_el else ""
        parsed_date = parse_date(date_raw) if date_raw else None

        articles.append({
            "title": title,
            "url": href,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_blackstone(source: dict) -> list[dict]:
    """Fetch articles from Blackstone (Playwright — CSR).

    Structure: article.bx-article-card containing:
      h4.bx-article-title > a (title + href),
      time[datetime] or p.bx-article-post_date (date "April 16, 2026")
    """
    base_url = _site_base(source["url"])
    html = _get_playwright_page(source["url"], wait_selector="article.bx-article-card")
    soup = BeautifulSoup(html, "html.parser")
    expected_host = source["expected_hostname"]

    articles = []
    for card in soup.select("article.bx-article-card"):
        link_el = card.select_one("h4.bx-article-title a") or card.select_one("a")
        if not link_el:
            continue
        href = link_el.get("href", "")
        if not href:
            continue
        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host):
            continue

        title = link_el.get_text(strip=True)
        if not title:
            continue

        time_el = card.select_one("time[datetime]")
        date_raw = ""
        parsed_date = None
        if time_el:
            dt_attr = time_el.get("datetime", "")
            date_raw = time_el.get_text(strip=True) or dt_attr
            parsed_date = parse_date(dt_attr) or parse_date(date_raw)
        else:
            date_el = card.select_one("p.bx-article-post_date")
            if date_el:
                date_raw = date_el.get_text(strip=True)
                parsed_date = parse_date(date_raw)

        articles.append({
            "title": title,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def _jsonld_published_date(soup: BeautifulSoup) -> Optional[str]:
    """Extract datePublished from a parsed page's JSON-LD blocks."""
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or "")
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and item.get("datePublished"):
                        return parse_date(item["datePublished"][:10])
            elif isinstance(data, dict) and data.get("datePublished"):
                return parse_date(data["datePublished"][:10])
        except (json.JSONDecodeError, ValueError):
            continue
    return None


def _fetch_article_date_jsonld(url: str) -> Optional[str]:
    """Fetch a single article page and extract datePublished from JSON-LD script."""
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        resp.raise_for_status()
        return _jsonld_published_date(BeautifulSoup(resp.text, "html.parser"))
    except Exception as e:
        # The caller cannot tell "no date on the page" from "page not fetched".
        log.warning("  JSON-LD date fetch failed for %s: %s", url, e)
    return None


def fetch_gsam(source: dict) -> list[dict]:
    """Fetch articles from Goldman Sachs Asset Management via internal search API.

    API: /services/search-engine/en-us/advisors/search/insights
    Returns insights[].hits[].{title, pagePath, publishDate (ISO), authors}
    No auth required. Avoids Playwright timeout caused by background analytics
    scripts preventing networkidle.
    """
    base_url = _site_base(source["url"])
    api_url = (
        f"{base_url}/services/search-engine/en-us/advisors/search/insights"
        f"?q=&hitsPerPage={source.get('max_articles', 10)}&sortBy=created&sort=desc"
    )
    expected_host = source["expected_hostname"]

    api_headers = {**HEADERS, "Accept": "application/json",
                   "Referer": source["url"]}
    resp = requests.get(api_url, headers=api_headers, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    articles = []
    for hit in data.get("insights", {}).get("hits", []):
        title = (hit.get("title") or hit.get("summaryTitle") or "").strip()
        if not title:
            continue
        page_path = hit.get("pagePath") or hit.get("slug") or ""
        if not page_path:
            continue
        url = urljoin(base_url, page_path)
        if not _validate_hostname(url, expected_host):
            continue

        date_raw = hit.get("publishDate", "")
        parsed_date = None
        if date_raw:
            try:
                parsed_date = datetime.fromisoformat(
                    date_raw.replace("Z", "+00:00")
                ).strftime("%Y-%m-%d")
            except (ValueError, TypeError):
                parsed_date = parse_date(date_raw[:10])

        articles.append({
            "title": title,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
            "gsam_summary": (
                (hit.get("summaryDescription") or "") + "\n" +
                (hit.get("summaryTeaserText") or "")
            ).strip(),
        })

    return articles[:source.get("max_articles", 10)]


def fetch_amundi(source: dict) -> list[dict]:
    """Fetch articles from Amundi Research Center via RSS feed (no Playwright needed).

    RSS at /rss.xml — 10 items, RFC 2822 pubDate, full article URLs.
    Lazy-loading on the HTML page means RSS is simpler and more reliable.
    """
    rss_url = source["rss_url"]
    expected_host = source["expected_hostname"]

    resp = requests.get(rss_url, headers=HEADERS, timeout=30)
    resp.raise_for_status()

    root = ET.fromstring(resp.text.lstrip("\ufeff"))
    articles = []
    for item in root.findall(".//item"):
        title_el = item.find("title")
        link_el = item.find("link")
        pub_el = item.find("pubDate")

        title = (title_el.text or "").strip() if title_el is not None else ""
        link = (link_el.text or "").strip() if link_el is not None else ""
        if not title or not link:
            continue
        if not _validate_hostname(link, expected_host):
            continue

        date_raw = (pub_el.text or "").strip() if pub_el is not None else ""
        parsed_date = None
        if date_raw:
            # Try ISO format first (Amundi uses "2026-04-17T10:07:00+02:00")
            try:
                parsed_date = datetime.fromisoformat(date_raw).strftime("%Y-%m-%d")
            except (ValueError, TypeError):
                try:
                    parsed_date = parsedate_to_datetime(date_raw).strftime("%Y-%m-%d")
                except (ValueError, TypeError):
                    parsed_date = parse_date(date_raw)

        articles.append({
            "title": title,
            "url": link,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_brookfield(source: dict) -> list[dict]:
    """Fetch articles from Brookfield Insights (SSR — Drupal).

    The /views-news/insights index renders ~7 cards server-side. Each card
    is an <a class="secondary-card"> with aria-label as the clean title;
    a sibling div with class 'uppercase' holds the 'MMM YYYY' date marker.
    """
    resp = requests.get(source["url"], headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    expected_host = source["expected_hostname"]
    base_url = _site_base(source["url"])

    articles: list[dict] = []
    seen_urls: set[str] = set()
    leaf_path_re = re.compile(
        rf"^(?:{re.escape(base_url)})?(/views-news/insights/[^?#/]+)/?$"
    )
    date_re = re.compile(
        r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+20\d{2}\b"
    )

    for a in soup.select("a.secondary-card[href]"):
        m = leaf_path_re.match(a["href"])
        if not m:
            continue
        url = base_url + m.group(1)
        if url in seen_urls:
            continue
        seen_urls.add(url)
        if not _validate_hostname(url, expected_host):
            continue

        title = html.unescape((a.get("aria-label") or "").strip())
        if not title:
            h2 = a.find(["h2", "h3"])
            title = h2.get_text(strip=True) if h2 else ""
        if not title:
            continue

        date_match = date_re.search(a.get_text(" ", strip=True))
        if not date_match:
            continue
        date_raw = date_match.group(0)

        articles.append({
            "title": title,
            "url": url,
            "date": parse_date(date_raw),
            "date_raw": date_raw,
        })

    articles.sort(key=lambda x: x.get("date") or "", reverse=True)
    return articles[:source.get("max_articles", 10)]


def fetch_verdad(source: dict) -> list[dict]:
    """Fetch Verdad Weekly Research from its Mailchimp campaign archive feed.

    Verdad stopped mirroring the weekly to its Squarespace site after
    2026-05-04 ("Japan's Big Equity Bet") — the site's /archive and
    /weekly-research have been frozen since, while the newsletter itself never
    missed a Monday. The Mailchimp archive is the live pipeline, so we read it
    instead of the website (see 2026-08-15 audit).

    Feed at /feed?u=<user>&id=<list> — 10 items, RFC 2822 pubDate, article
    links on mailchi.mp. Items carry the full body in content:encoded, but we
    only take metadata here; fetch_content downloads the page.
    """
    rss_url = source["rss_url"]
    expected_host = source["expected_hostname"]

    resp = requests.get(rss_url, headers=HEADERS, timeout=30)
    resp.raise_for_status()

    root = ET.fromstring(resp.text.lstrip("\ufeff"))
    articles: list[dict] = []
    seen_urls: set[str] = set()

    for item in root.findall(".//item"):
        title_el = item.find("title")
        link_el = item.find("link")
        pub_el = item.find("pubDate")

        title = html.unescape((title_el.text or "").strip()) if title_el is not None else ""
        url = (link_el.text or "").strip() if link_el is not None else ""
        if not title or not url:
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)
        if not _validate_hostname(url, expected_host):
            continue

        date_raw = (pub_el.text or "").strip() if pub_el is not None else ""
        parsed_date = None
        if date_raw:
            try:
                parsed_date = parsedate_to_datetime(date_raw).strftime("%Y-%m-%d")
            except (ValueError, TypeError):
                parsed_date = parse_date(date_raw)

        articles.append({
            "title": title,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_jpmam(source: dict) -> list[dict]:
    """Fetch articles from J.P. Morgan Asset Management via AEM JSON API.

    API: /_jcr_content/root/responsivegrid/jpm_am_editorial_lan.model.json
    Returns pages[].{title, url (relative), displayDate ("MM/DD/YYYY")}
    """
    base_url = _site_base(source["url"])
    api_url = (
        f"{base_url}/content/jpm-am-aem/americas/us/en/adv/insights"
        "/market-insights/market-updates/on-the-minds-of-investors"
        "/_jcr_content/root/responsivegrid/jpm_am_editorial_lan.model.json"
    )
    expected_host = source["expected_hostname"]

    resp = requests.get(api_url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    articles = []
    for page in data.get("pages", []):
        title = page.get("title", "").strip()
        if not title:
            continue
        rel_url = page.get("url", "")
        if not rel_url:
            continue
        url = urljoin(base_url, rel_url) if rel_url.startswith("/") else rel_url
        if not _validate_hostname(url, expected_host):
            continue

        date_raw = page.get("displayDate", "")
        parsed_date = parse_date(date_raw) if date_raw else None

        articles.append({
            "title": title,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_pgim(source: dict) -> list[dict]:
    """Fetch articles from PGIM Insights asset-class pages (SSR — plain requests).

    The main insights index is JS-rendered; asset-class sub-pages are SSR and
    publicly accessible without attestation. Each page uses AEM .cmp-list__item
    with data-cmp-data-layer JSON (same structure as newsroom but actual research).
    We scrape 4 asset-class pages and merge/deduplicate by URL.
    """
    base_url = _site_base(source["url"])
    asset_class_paths = [
        "/us/en/institutional/insights/asset-class/fixed-income",
        "/us/en/institutional/insights/asset-class/alternatives",
        "/us/en/institutional/insights/asset-class/equity",
        "/us/en/institutional/insights/asset-class/multi-asset",
    ]
    expected_host = source["expected_hostname"]
    seen_urls: set[str] = set()
    articles = []

    for path in asset_class_paths:
        try:
            resp = requests.get(base_url + path, headers=HEADERS, timeout=30)
            resp.raise_for_status()
        except Exception:
            continue
        soup = BeautifulSoup(resp.text, "html.parser")
        for item in soup.select(".cmp-list__item[data-cmp-data-layer]"):
            raw_data = item.get("data-cmp-data-layer", "")
            try:
                data_layer = json.loads(raw_data)
            except json.JSONDecodeError:
                continue
            key = next(iter(data_layer), None)
            if not key:
                continue
            meta = data_layer[key]

            date_raw = meta.get("publishDate", "")
            if not date_raw:
                continue  # skip nav/category items without dates

            title = meta.get("itemTitle", "").strip()
            if not title:
                continue
            rel_url = meta.get("xdm:linkURL", "")
            if not rel_url or "/insights/" not in rel_url:
                continue
            # Skip non-text content: weekly-view (paywalled teaser), podcasts,
            # webcasts, press releases, and newsroom items all yield <500 chars
            # of readable text and poison content quality sampling.
            if re.search(r"/weekly-view/|/podcasts/|/webcasts/|/press-releases/|/newsroom/", rel_url):
                continue
            url = urljoin(base_url, rel_url)
            if not _validate_hostname(url, expected_host):
                continue
            if url in seen_urls:
                continue
            seen_urls.add(url)

            articles.append({
                "title": title,
                "url": url,
                "date": parse_date(date_raw),
                "date_raw": date_raw,
            })

    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:source.get("max_articles", 10)]


def fetch_aberdeen(source: dict) -> list[dict]:
    """Fetch articles from Aberdeen Investments (Playwright — Next.js CSR).

    Structure: <a> card containing:
      h5[class*='ArticleCard_article-card__title'] (title),
      time.ms-auto ("Apr 15, 2026" → %b %d, %Y)
    Locate card by finding parent <a> of each time.ms-auto element.
    """
    base_url = _site_base(source["url"])
    html = _get_playwright_page(source["url"], wait_selector="time.ms-auto")
    soup = BeautifulSoup(html, "html.parser")
    expected_host = source["expected_hostname"]

    articles = []
    seen_urls: set[str] = set()
    for time_el in soup.select("time.ms-auto"):
        card_link = time_el.find_parent("a")
        if not card_link:
            continue
        href = card_link.get("href", "")
        if not href:
            continue
        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host) or url in seen_urls:
            continue
        seen_urls.add(url)

        title_el = card_link.select_one("h5")
        title = title_el.get_text(strip=True) if title_el else ""
        if not title:
            continue

        date_raw = time_el.get_text(strip=True)
        parsed_date = parse_date(date_raw) if date_raw else None

        articles.append({
            "title": title,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


# ---------------------------------------------------------------------------
# RSS Fetchers
# ---------------------------------------------------------------------------

def _strip_html_tags(text: str) -> str:
    """Remove HTML tags from a string."""
    return re.sub(r"<[^>]+>", "", text).strip()


def fetch_ark_invest(source: dict) -> list[dict]:
    """Fetch research articles from ARK Invest RSS feed.

    RSS 2.0 XML at /feed (999 items). Filters to the same categories as the
    listing template in sources.json (production runs the template; the weekly
    A/B gate compares this fetcher against it, so the two lists must match --
    tests/test_ark_category_parity.py). Six were added on 2026-10-30.
    pubDate is RFC 2822 format parsed via email.utils.parsedate_to_datetime.
    """
    WANTED_CATEGORIES = {"analyst research", "market commentary", "white papers", "market insights",
                         "newsletters", "crypto reports", "bitcoin brainstorm", "valuation models",
                         "the brainstorm", "for your innovation"}

    resp = requests.get(source["url"], headers=HEADERS, timeout=30)
    resp.raise_for_status()

    # Handle BOM
    text = resp.text.lstrip("\ufeff")
    root = ET.fromstring(text)
    articles = []

    for item in root.iter("item"):
        categories = [cat.text.strip() for cat in item.findall("category") if cat.text]
        if not any(c.lower() in WANTED_CATEGORIES for c in categories):
            continue

        title_el = item.find("title")
        link_el = item.find("link")
        pub_date_el = item.find("pubDate")
        desc_el = item.find("description")

        # The feed double-escapes: "ARK&apos;s" arrives after XML parsing still
        # as an entity, and was stored and shown that way.
        # Collapse whitespace like the template: the feed carries &nbsp; in some
        # titles, kept as \xa0 the A/B gate saw as a different title (2026-11-09).
        title = (re.sub(r"\s+", " ", html.unescape(title_el.text)).strip()
                 if title_el is not None and title_el.text else "")
        link = link_el.text.strip() if link_el is not None and link_el.text else ""
        if not title or not link:
            continue

        parsed_date = None
        date_raw = ""
        if pub_date_el is not None and pub_date_el.text:
            date_raw = pub_date_el.text.strip()
            try:
                dt = parsedate_to_datetime(date_raw)
                parsed_date = dt.strftime("%Y-%m-%d")
            except (ValueError, TypeError):
                parsed_date = parse_date(date_raw)

        summary = ""
        if desc_el is not None and desc_el.text:
            # unescape like the title above: the feed double-escapes, so
            # "&apos;" and "&quot;" reached the store raw and publish escapes
            # again -- a reader saw the entity. Found by the A/B against the
            # rss_feed template, 2026-09-26.
            summary = html.unescape(_strip_html_tags(desc_el.text))

        category = ", ".join(categories) if categories else ""

        articles.append({
            "title": title,
            "url": link,
            "date": parsed_date,
            "date_raw": date_raw,
            "category": category,
            "summary": summary,
        })

    # Sort by date descending (newest first) before truncating
    articles.sort(key=lambda a: a.get("date") or "0000-00-00", reverse=True)
    return articles[:source.get("max_articles", 10)]


def fetch_kkr(source: dict) -> list[dict]:
    """Fetch articles from KKR (Playwright — CSR/AEM).

    Link lives inside each card's `data-cmp-data-layer` JSON under
    `xdm:linkURL`; AEM internal paths `/content/kkr/sites/global/en/...`
    are normalized to the public `/...` URL. The page duplicates the first
    4 cards in a 'related insights' rail, so URLs are deduped.
    """
    import json as _json
    base_url = _site_base(source["url"])
    html = _get_playwright_page(source["url"], wait_selector=".article-teaser")
    soup = BeautifulSoup(html, "html.parser")
    expected_host = source["expected_hostname"]

    seen: set[str] = set()
    articles: list[dict] = []
    for item in soup.select(".article-teaser"):
        title_el = item.select_one(".article-teaser__title")
        title = title_el.get_text(strip=True) if title_el else ""
        if not title:
            continue

        href = ""
        dl_raw = item.get("data-cmp-data-layer", "")
        if dl_raw:
            try:
                data = _json.loads(dl_raw)
                for _, v in data.items():
                    if isinstance(v, dict):
                        link = v.get("xdm:linkURL") or v.get("linkURL")
                        if link:
                            href = link
                            break
            except (ValueError, TypeError):
                pass
        if not href:
            a = item.select_one("a[href]")
            if a:
                href = a.get("href", "")
        if not href:
            continue

        if href.startswith("/content/kkr/sites/global/en/"):
            href = "/" + href[len("/content/kkr/sites/global/en/"):]

        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host) or url in seen:
            continue
        seen.add(url)

        date_raw = ""
        date_el = item.select_one(".article-teaser__date")
        if date_el:
            time_el = date_el.find("time")
            if time_el:
                date_raw = (time_el.get("datetime") or time_el.get_text(strip=True)).strip()
            else:
                date_raw = date_el.get_text(strip=True)

        cat_el = item.select_one(".article-teaser__category")
        category = cat_el.get_text(strip=True) if cat_el else ""

        articles.append({
            "title": title,
            "category": category,
            "url": url,
            "date": parse_date(date_raw) if date_raw else None,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_msci_research(source: dict) -> list[dict]:
    """Fetch articles from MSCI Research & Insights (Playwright — Next.js CSR).

    Card: div[data-test="search-result-item"]:
      <p> "Category | Month DD, YYYY", <a><h3>Title</h3></a>, trailing text = summary.

    wait_until="domcontentloaded" (not the default "networkidle"): msci.com does
    reach networkidle, but only after a very consistent ~19s (9 loads measured
    2026-09-03 spanned 18.7-19.5s), while the cards are in the DOM at ~8-9s.
    Plus the helper's 5s settle that left a healthy run at ~25s against a 30s
    goto timeout — the thinnest margin of any source, one site slowdown away
    from the failure troweprice actually hit.  Five live runs on
    domcontentloaded returned byte-identical (url, date) pairs in ~14s.
    """
    base_url = _site_base(source["url"])
    html = _get_playwright_page(
        source["url"],
        wait_until="domcontentloaded",
        wait_selector='div[data-test="search-result-item"]',
        wait_ms=5000,
    )
    soup = BeautifulSoup(html, "html.parser")
    expected_host = source["expected_hostname"]
    articles = []

    for item in soup.select('div[data-test="search-result-item"]'):
        link = item.select_one('a[href*="/research-and-insights/"]')
        h3 = item.select_one("h3")
        if not link or not h3:
            continue
        title = h3.get_text(strip=True)
        href = link.get("href", "")
        if not title or not href:
            continue
        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host):
            continue

        meta_el = item.select_one("p")
        meta_str = meta_el.get_text(strip=True) if meta_el else ""
        category, date_str = "", ""
        if "|" in meta_str:
            parts = [p.strip() for p in meta_str.split("|", 1)]
            category, date_str = parts[0], parts[1]
        else:
            date_str = meta_str

        summary = ""
        for child in item.find_all(string=True, recursive=True):
            parent = child.parent
            if parent and parent.name in ("p", "a", "h3"):
                continue
            txt = child.strip()
            if txt:
                summary = txt
                break

        articles.append({
            "title": title,
            "category": category,
            "summary": summary,
            "url": url,
            "date": parse_date(date_str) if date_str else None,
            "date_raw": date_str,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_schroders(source: dict) -> list[dict]:
    """Fetch articles from Schroders (Playwright with sitemap.xml fallback).

    Akamai Bot Manager increasingly blocks the EC2 IP from rendering the
    insights index — the JS challenge leaves an empty body, so the Playwright
    selector returns 0 cards. The sitemap is unprotected and exposes
    `<lastmod>`, so when the listing path yields nothing we fall back to it
    and synthesize titles from the URL slug.
    """
    base_url = _site_base(source["url"])
    expected_host = source["expected_hostname"]
    articles: list[dict] = []
    seen_urls: set[str] = set()

    try:
        page_html = _get_playwright_page(
            source["url"],
            wait_selector="a[data-tracker-tag='insight-container']",
            wait_ms=3000,
            wait_until="domcontentloaded",
        )
    except Exception as e:
        log.debug("Schroders Playwright failed, using sitemap fallback: %s", e)
        page_html = ""

    soup = BeautifulSoup(page_html, "html.parser")
    for card in soup.select("a[data-tracker-tag='insight-container']"):
        href = card.get("href", "")
        if not href:
            continue
        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host) or url in seen_urls:
            continue
        seen_urls.add(url)

        title_el = card.select_one("span[data-tracker-tag='card-heading']")
        title = title_el.get_text(strip=True) if title_el else ""
        if not title or len(title) < 5:
            continue

        category_el = card.select_one("span[class*='ArtemisTagLabel']")
        category = category_el.get_text(strip=True) if category_el else ""

        date_el = card.select_one("span[class*='CardFooter__FooterLabel']")
        date_raw = date_el.get_text(strip=True) if date_el else ""
        parsed_date: Optional[str] = None
        if date_raw:
            try:
                parsed_date = datetime.strptime(date_raw, "%m-%d-%Y").strftime("%Y-%m-%d")
            except ValueError:
                parsed_date = parse_date(date_raw)

        articles.append({
            "title": title,
            "category": category,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    if not articles:
        sitemap_url = f"{base_url}/en/global/individual/sitemap.xml"
        try:
            resp = requests.get(sitemap_url, headers=HEADERS, timeout=20)
            resp.raise_for_status()
        except Exception as e:
            log.warning("Schroders sitemap fallback failed: %s", e)
            return []

        rx = re.compile(
            rf"<url>\s*<loc>({re.escape(base_url)}/en/global/individual/insights/[^<]+)</loc>"
            r"\s*<lastmod>([^<]+)</lastmod>"
        )
        rows = sorted(rx.findall(resp.text), key=lambda x: x[1], reverse=True)
        for url, lastmod in rows:
            if not _validate_hostname(url, expected_host) or url in seen_urls:
                continue
            seen_urls.add(url)
            slug = url.rstrip("/").rsplit("/", 1)[-1]
            title = " ".join(w.capitalize() for w in slug.split("-") if w)
            if not title or len(title) < 5:
                continue
            date_raw = lastmod[:10]
            articles.append({
                "title": title,
                "category": "",
                "url": url,
                "date": parse_date(date_raw),
                "date_raw": date_raw,
            })

    return articles[:source.get("max_articles", 10)]


def fetch_blackrock_institute(source: dict) -> list[dict]:
    """Fetch articles from BlackRock Investment Institute (Playwright — CSR).

    Source URL must be .../archives (the /weekly-commentary permalink is a
    single-article page). Page never reaches networkidle due to persistent
    tracking beacons, so wait_until='domcontentloaded' is required. Article
    URLs are PDFs; filter to weekly commentary via filename pattern.
    """
    base_url = _site_base(source["url"])
    html = _get_playwright_page(
        source["url"],
        wait_selector="div.gls-related-literature div.item",
        wait_until="domcontentloaded",
        timeout=40000,
        wait_ms=3000,
    )
    soup = BeautifulSoup(html, "html.parser")
    expected_host = source["expected_hostname"]

    articles = []
    seen_urls: set[str] = set()

    for item in soup.select("div.gls-related-literature div.item"):
        link = item.select_one("h2.title a")
        if not link:
            continue
        href = link.get("href", "")
        if not href:
            continue
        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host):
            continue

        url_lower = url.lower()
        if "weekly-investment-commentary" not in url_lower and \
           "market-commentary-weekly" not in url_lower:
            continue

        title = (link.get("title") or "").strip() or link.get_text(strip=True)
        if not title or len(title) < 5 or url in seen_urls:
            continue
        seen_urls.add(url)

        date_el = item.select_one("div.attribution")
        date_raw = date_el.get_text(strip=True) if date_el else ""
        parsed_date = parse_date(date_raw) if date_raw else None

        summary_el = item.select_one("div.description")
        summary = summary_el.get_text(strip=True) if summary_el else ""

        articles.append({
            "title": title,
            "summary": summary,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_morganstanley_im(source: dict) -> list[dict]:
    """Fetch articles from Morgan Stanley Investment Management (SSR).

    Akamai gates most /im/ pages, but the full index at
    /im/en-us/institutional-investor/insights/all-insights.html renders
    server-side when a Referer pointing at the insights landing is sent.
    Playwright is actually blocked here (Akamai flags headless Chromium) —
    plain requests with proper headers is the correct path.
    """
    base_url = _site_base(source["url"])
    headers = {
        **HEADERS,
        "Referer": source["url"],
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin",
    }
    resp = requests.get(source["url"], headers=headers, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    expected_host = source["expected_hostname"]

    articles = []
    for tile in soup.select("div.insights-index-main-tile"):
        a = tile.select_one("a.featured_insights_anchor")
        if not a:
            continue
        href = a.get("href", "")
        if not href:
            continue
        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host):
            continue

        title_el = tile.select_one(".featured_insights_title")
        title = title_el.get_text(strip=True) if title_el else ""
        if not title:
            continue

        cat_el = tile.select_one(".featured_insights_insightHintText")
        category = cat_el.get_text(strip=True) if cat_el else ""

        date_el = tile.select_one(".featured_insights_createdDate")
        date_raw = date_el.get_text(" ", strip=True) if date_el else ""
        parsed_date = parse_date(date_raw) if date_raw else None

        articles.append({
            "title": title,
            "category": category,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_capital_group(source: dict) -> list[dict]:
    """Fetch articles from Capital Group's 'Capital Ideas' advisor insights hub.

    Source URL must be /advisor/insights.html (old /individual/... 404s).
    Same networkidle issue as BlackRock (DataDog / mPulse / Evidon beacons).
    Hub does not expose publish dates — date=None is intentional.
    """
    base_url = _site_base(source["url"])
    expected_host = source["expected_hostname"]

    html = _get_playwright_page(
        source["url"],
        wait_selector=(
            'a[href*="/advisor/insights/articles/"], '
            'a[href*="/advisor/practicelab/articles/"]'
        ),
        wait_until="domcontentloaded",
        wait_ms=3000,
    )
    soup = BeautifulSoup(html, "html.parser")

    NOISE = re.compile(
        r"\b(arrow_forward|mail_outline|expand_more|GET\s+INSIGHTS|LEARN\s+MORE|READ\s+MORE|PRO)\b",
        re.IGNORECASE,
    )

    def _clean(txt: str) -> str:
        txt = NOISE.sub("", txt or "").strip()
        return re.sub(r"\s+", " ", txt)

    articles: list[dict] = []
    seen: set[str] = set()

    for a in soup.select(
        'a[href*="/advisor/insights/articles/"], '
        'a[href*="/advisor/practicelab/articles/"]'
    ):
        href_raw = (a.get("href") or "").strip()
        if not href_raw or not href_raw.endswith(".html"):
            continue

        url = urljoin(base_url, href_raw)
        if not _validate_hostname(url, expected_host) or url in seen:
            continue
        seen.add(url)

        title = _clean(a.get_text(" ", strip=True))

        if len(title) < 10:
            parent = a
            for _ in range(10):
                parent = parent.parent
                if parent is None:
                    break
                candidate = (
                    parent.find(["h1", "h2", "h3", "h4"])
                    or parent.find("p", class_=lambda c: c and "gds-base__headline" in c)
                )
                if candidate:
                    h_txt = _clean(candidate.get_text(" ", strip=True))
                    if h_txt and len(h_txt) >= 10:
                        title = h_txt
                        break

        if len(title) < 5:
            continue

        articles.append({
            "title": title,
            "url": url,
            "date": None,
            "date_raw": "",
        })

    return articles[:source.get("max_articles", 10)]


def fetch_alliancebernstein(source: dict) -> list[dict]:
    """Fetch articles from AllianceBernstein (Playwright — CSR).

    The public `/insights.html` landing only surfaces 2 featured cards; the
    actual archive lives behind the search-results endpoint, so we navigate
    there directly. Cards are `div.abde-insights-card-generic`; dates appear
    inline as `Mon DD YYYY` (e.g. "May 07 2026") — not parseable by
    `parse_date`, so they're matched with a regex and parsed via strptime.
    """
    base_url = _site_base(source["url"])
    listing_url = (
        f"{base_url}/us/en-us/investments/insights-landing/"
        "search-results.html?category=investment-insights"
    )
    page_html = _get_playwright_page(
        listing_url,
        wait_selector="div.abde-insights-card-generic",
        wait_ms=5000,
    )
    soup = BeautifulSoup(page_html, "html.parser")
    expected_host = source["expected_hostname"]

    articles: list[dict] = []
    seen_urls: set[str] = set()
    date_re = re.compile(r"\b([A-Z][a-z]+ +\d{1,2} +\d{4})\b")

    for card in soup.select("div.abde-insights-card-generic"):
        link = card.select_one("a[href*='/investments/insights/'][href$='.html']")
        if not link:
            continue
        url = urljoin(base_url, link.get("href", ""))
        if not _validate_hostname(url, expected_host) or url in seen_urls:
            continue
        seen_urls.add(url)

        title_el = card.select_one("div.abde-h4, .abde-h3, h3, h4")
        title = title_el.get_text(strip=True) if title_el else (link.get("aria-label") or "")
        if not title or len(title) < 5:
            continue

        m = date_re.search(card.get_text(separator=" ", strip=True))
        date_raw = m.group(1) if m else ""
        parsed_date: Optional[str] = None
        if date_raw:
            for fmt in ("%b %d %Y", "%B %d %Y"):
                try:
                    parsed_date = datetime.strptime(date_raw, fmt).strftime("%Y-%m-%d")
                    break
                except ValueError:
                    continue
            if not parsed_date:
                parsed_date = parse_date(date_raw)

        articles.append({
            "title": title,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_de_shaw(source: dict) -> list[dict]:
    """Fetch articles from D. E. Shaw Library (Playwright — Next.js SPA).

    Title + canonical URL are recovered from each card's mailto share link
    (body param formatted as "TITLE - URL"); the site exposes only the
    year, so date is normalized to YYYY-01-01.
    """
    base_url = _site_base(source["url"])
    html = _get_playwright_page(
        source["url"],
        wait_selector="article.library-item",
        wait_ms=5000,
    )
    soup = BeautifulSoup(html, "html.parser")
    expected_host = source["expected_hostname"]

    articles = []
    for card in soup.select("article.library-item"):
        year_el = card.find("span", class_=lambda c: c and "LibraryItem_year" in c)
        year = year_el.get_text(strip=True) if year_el else ""

        mailto = card.find("a", href=lambda h: h and h.startswith("mailto:"))
        title = ""
        url_target = ""
        if mailto:
            # The body may be percent-encoded (encodeURIComponent); decode
            # first or "%20-%20" never matches the separator.
            m = re.search(r"body=(.+?)\s*-\s*(https?://\S+)", unquote(mailto.get("href", "")))
            if m:
                title = m.group(1).strip()
                url_target = m.group(2).strip()

        if not (title and url_target):
            continue
        if not _validate_hostname(url_target, expected_host):
            continue

        date_str = None
        if year and year.isdigit() and len(year) == 4:
            date_str = f"{year}-01-01"

        articles.append({
            "title": title,
            "url": url_target,
            "date": date_str,
            "date_raw": year or "",
        })

    return articles[:source.get("max_articles", 10)]


# MetLife IM serves every /investments/ page behind a country+role disclaimer
# interstitial that is enforced server-side on these two cookies. Clicking
# "Accept" as a US institutional investor sets exactly this pair; both are
# required (sending only `disclaimer` still redirects). Verified 2026-08-03.
METLIFE_COOKIES = {"culture": "en-us", "disclaimer": "en-us/Institution"}
_METLIFE_LISTING_ENDPOINT = (
    "https://www.metlife.com/bin/MLApp/globalMarketingPlatform/"
    "fetchContentColumnGridContentListing"
)
_METLIFE_INSIGHTS_ROOT = "/content/metlife/mim/investments/en-us/homepage/insights"
_METLIFE_CONTENT_PREFIX = "/content/metlife/mim/investments/en-us/homepage/"
_METLIFE_PUBLIC_PREFIX = "https://www.metlife.com/investments/en-us/"
# Since 2026-11-21 the servlet returns the public path itself
# ("/investments/en-us/insights/...") instead of the repository path; every
# entry failed the prefix check and the source fetched 0 for three nights.
# Both forms map to the same public URL, so ids of stored rows are unchanged.
_METLIFE_PUBLIC_PATH_PREFIX = "/investments/en-us/"
_METLIFE_HOST = "https://www.metlife.com"
# Whatever form the path takes, only an insight page is an article: the
# servlet is asked for the insights tree, but nothing else checks that, and a
# disclaimer page or a PDF with a title would take one of the max_articles slots.
_METLIFE_INSIGHTS_PATH_PREFIX = "/investments/en-us/insights/"


def fetch_metlife_im(source: dict) -> list[dict]:
    """Fetch articles from MetLife Investment Management Insights (AEM listing JSON).

    Replaced the `pinebridge` source on 2026-07-27. MetLife IM completed its
    acquisition of PineBridge on 2025-12-30; pinebridge.com published nothing
    after 2026-06-09 (its own RSS rebuilds daily but stays empty, and press
    releases stopped in April) because the research moved here — bylines still
    read "the Leveraged Finance Team at PineBridge Investments, a MetLife
    Investment Management company".

    Rewritten 2026-08-03: MIM retired the `investments.metlife.com` subdomain
    and folded the site into `www.metlife.com/investments/en-us/`. Every old
    path now 301s to the new host and then 302s to a country/role disclaimer
    interstitial, so the previous sitemap+JSON-LD approach returned 0 articles
    for three consecutive runs. Two things changed:

    1. The disclaimer gate is cookie-checked server-side. Accepting it in a
       real browser sets exactly `culture` + `disclaimer` (both required —
       either one alone still redirects), and replaying that static pair on
       plain `requests` is enough. No Playwright needed.
    2. The new sitemap's <lastmod> is a migration crawl stamp (38 of 46
       insight URLs share 2026-07-29), and article pages lost their JSON-LD,
       so neither can supply a publication date any more. The CSR listing is
       backed by an AEM servlet that returns title + day-precise
       `publishedDate` + repository path as JSON, already sorted newest-first,
       which is strictly better than what the sitemap ever gave us.

    Paths came back as AEM repository paths under `/content/metlife/mim/...`
    (the public URL is the same tail under `/investments/en-us/`); since
    2026-11-21 they come back as that public path already. Both are accepted.
    """
    expected_host = source["expected_hostname"]
    max_articles = source.get("max_articles", 10)

    params = {
        "allowedPaths": _METLIFE_INSIGHTS_ROOT,
        "enableArticles": "true",
        "enableVideo": "false",
        "enablePDF": "false",
        "enableImageContent": "false",
        "startArticleNum": "0",
        # Ask for a healthy margin over max_articles: entries without a usable
        # title/date/path are dropped below.
        "endArticleNum": str(max(max_articles * 3, 30)),
        "articleDataConfig": "taxonomy",
        "publishedDateFormat": "MMM dd, yyyy",
        "sortby": "date",
        "dateSort": "desc",
    }
    resp = requests.get(_METLIFE_LISTING_ENDPOINT, params=params, headers=HEADERS,
                        cookies=METLIFE_COOKIES, timeout=30)
    resp.raise_for_status()
    entries = resp.json().get("articles", [])

    articles: list[dict] = []
    for entry in entries:
        path = (entry.get("path") or "").strip()
        # The servlet returns HTML-escaped headlines ("Relative Value &amp;
        # Tactical Asset Allocation", "Fixed Income Outlook:&nbsp; Stay").
        title = " ".join(html.unescape(entry.get("headlineTitle") or "").split())
        date_raw = (entry.get("publishedDate") or "").strip()
        if not title:
            continue
        if path.startswith(_METLIFE_CONTENT_PREFIX):
            url = _METLIFE_PUBLIC_PREFIX + path[len(_METLIFE_CONTENT_PREFIX):]
        elif path.startswith(_METLIFE_PUBLIC_PATH_PREFIX):
            url = _METLIFE_HOST + path
        else:
            continue
        url_path = urlparse(url).path
        if (not url.startswith(_METLIFE_HOST + "/")
                or not url_path.startswith(_METLIFE_INSIGHTS_PATH_PREFIX)
                or url_path.lower().endswith(".pdf")):
            continue
        if not _validate_hostname(url, expected_host):
            continue

        articles.append({
            "title": title,
            "url": url,
            "date": parse_date(date_raw),
            "date_raw": date_raw,
        })
        if len(articles) >= max_articles:
            break

    return articles[:max_articles]


# Top-level /us/news-and-insights/<slug> pages are read only from this
# publication date on: the section also holds the back catalogue, and Ares
# re-edits old pieces (lastmod moves, the page's own date does not).
ARES_TOP_LEVEL_SINCE = "2026-06-01"
# share-print-tag values that are not articles: video/interview stubs.
ARES_SKIPPED_TAGS = {"media"}
ARES_TOP_LEVEL_SCAN = 30


def fetch_ares_management(source: dict) -> list[dict]:
    """Fetch articles from Ares Management insights (sitemap + page scrape).

    The /perspectives listing is gated by an interactive country+role attestation
    modal that's impractical to bypass programmatically. We parse sitemap.xml
    (publicly accessible) for article URLs sorted by lastmod desc, then fetch
    each article HTML to extract real title and the publish date from
    <span class="share-print-date">.

    Two URL shapes. /us/news-and-insights/perspectives/<slug> as before, and,
    since Ares stopped publishing under /perspectives/ after 2026-08-27, the
    top level /us/news-and-insights/<slug>. Top-level pages need a page date
    on or after ARES_TOP_LEVEL_SINCE and a share-print-tag other than Media;
    hubs without a date (In the Gaps, whose PDFs are marked confidential) are
    skipped rather than dated by lastmod.
    """
    base_url = _site_base(source["url"])
    sitemap_url = f"{base_url}/sitemap.xml"
    expected_host = source["expected_hostname"]
    max_articles = source.get("max_articles", 10)

    resp = requests.get(sitemap_url, headers=HEADERS, timeout=20)
    resp.raise_for_status()

    # /us/ is optional: Ares dropped the locale prefix from the sitemap around
    # 2026-11-04 (old /us/ URLs still answer 200, no redirect).
    pattern = re.compile(
        rf"<loc>({re.escape(base_url)}(?:/us)?/news-and-insights/(perspectives/)?[^/<]+)</loc>"
        r"\s*<lastmod>([^<]+)</lastmod>",
        re.IGNORECASE,
    )
    perspectives: list[tuple[str, str]] = []
    top_level: list[tuple[str, str]] = []
    for url, section, lastmod in pattern.findall(resp.text):
        (perspectives if section else top_level).append((url, lastmod))
    perspectives.sort(key=lambda x: x[1], reverse=True)
    # A page published on or after the floor was last modified on or after it.
    top_level = [e for e in top_level if e[1][:10] >= ARES_TOP_LEVEL_SINCE]
    top_level.sort(key=lambda x: x[1], reverse=True)

    def _read(url: str, lastmod: str, is_top_level: bool) -> Optional[dict]:
        if not _validate_hostname(url, expected_host):
            return None
        art_resp = requests.get(url, headers=HEADERS, timeout=15)
        if art_resp.status_code != 200:
            return None
        art_soup = BeautifulSoup(art_resp.text, "html.parser")
        h1 = art_soup.find("h1")
        title = h1.get_text(strip=True) if h1 else ""
        if not title:
            og = art_soup.find("meta", property="og:title")
            if og:
                title = (og.get("content") or "").strip()
        if not title:
            return None

        date_el = art_soup.select_one("span.share-print-date")
        date_raw = date_el.get_text(strip=True) if date_el else ""
        parsed_date = parse_date(date_raw) if date_raw else None
        if is_top_level:
            tag_el = art_soup.select_one(".share-print-tag")
            tag = tag_el.get_text(strip=True).lower() if tag_el else ""
            if tag in ARES_SKIPPED_TAGS:
                return None
            if not parsed_date or parsed_date < ARES_TOP_LEVEL_SINCE:
                return None
        if not parsed_date:
            parsed_date = parse_date(lastmod[:10])
            if not date_raw:
                date_raw = lastmod[:10]
        return {"title": title, "url": url, "date": parsed_date, "date_raw": date_raw}

    articles: list[dict] = []
    for entries, scan, is_top_level in ((perspectives, max_articles * 2, False),
                                        (top_level, ARES_TOP_LEVEL_SCAN, True)):
        found = 0
        for url, lastmod in entries[:scan]:
            try:
                art = _read(url, lastmod, is_top_level)
            except Exception:
                continue
            if art:
                articles.append(art)
                found += 1
                if found >= max_articles:
                    break

    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:max_articles]


ROBECO_CARD_SELECTOR = "div.card[data-testid='grid-list-item']"
ROBECO_SKIP_TYPES = {"podcast", "video", "webinar"}
_ROBECO_PATH_RE = re.compile(r"/insights/\d{4}/\d{2}/[^/?#\s]+")
_ROBECO_PAYLOAD_RE = re.compile(
    r"<script[^>]*\bid=[\"']__NUXT_DATA__[\"'][^>]*>(.*?)</script>", re.S)


def _robeco_payload_dates(html: str) -> dict[str, str]:
    """Map each article path ("/insights/YYYY/MM/<slug>") to its payload date.

    The card's <time> text is redrawn in the browser's local timezone after
    hydration (the front end reads the date-only "2026-12-24" as UTC midnight),
    so on a host west of UTC every card shows the day before (Mac Mini,
    2026-12-25). The Nuxt payload keeps the date as published. It is a flat
    devalue array: an item is a dict of indexes with "date" -> "YYYY-MM-DD" and
    "link" -> {"url": "/insights/..."}. Anything unexpected gives an empty or
    partial map and the caller keeps the card text; so does a path listed
    under two different dates.
    """
    m = _ROBECO_PAYLOAD_RE.search(html)
    if not m:
        return {}
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return {}
    if not isinstance(data, list):
        return {}

    def at(i: object) -> object:
        if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(data):
            return data[i]
        return None

    dates: dict[str, str] = {}
    conflicting: set[str] = set()
    for item in data:
        if not isinstance(item, dict) or "date" not in item or "link" not in item:
            continue
        date, link = at(item["date"]), at(item["link"])
        url = at(link.get("url")) if isinstance(link, dict) else None
        if not (isinstance(date, str) and isinstance(url, str)):
            continue
        path = _ROBECO_PATH_RE.search(url)
        if path and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            key = path.group(0)
            if dates.setdefault(key, date) != date:
                conflicting.add(key)
    # One URL under two dates: we cannot tell which is the publication date,
    # so that card keeps its own text rather than a possibly older date.
    for key in conflicting:
        del dates[key]
    return dates


def fetch_robeco(source: dict) -> list[dict]:
    """Fetch articles from Robeco Insights (Playwright — Nuxt.js SPA).

    Cards (since the 2026-11-18 redesign): div.card[data-testid='grid-list-item']
    containing h4.card-title > a[href*='/insights/YYYY/MM/<slug>'] (URL + title)
    and time[data-testid='app-date'] in DD-MM-YYYY format (European). The old
    div.clickable-wrapper.card markup is gone. The page is not in date order (a
    highlight card, a curated list with months-old items, a second list repeating
    the newest), so every card is read, deduped by URL, and the newest kept.
    Cards labelled Podcast / Video / Webinar are skipped.
    """
    base_url = _site_base(source["url"])
    html = _get_playwright_page(
        source["url"],
        wait_selector=ROBECO_CARD_SELECTOR,
        wait_ms=4000,
    )
    soup = BeautifulSoup(html, "html.parser")
    expected_host = source["expected_hostname"]
    payload_dates = _robeco_payload_dates(html)

    article_url_pattern = re.compile(r"/insights/\d{4}/\d{2}/")
    date_pattern = re.compile(r"^(\d{2})-(\d{2})-(\d{4})$")

    by_url: dict[str, dict] = {}

    for card in soup.select(ROBECO_CARD_SELECTOR):
        link = None
        for a in card.select("a[href*='/insights/']"):
            href = a.get("href") or ""
            if article_url_pattern.search(href):
                link = a
                break
        if link is None:
            continue

        href = link.get("href", "")
        url_target = urljoin(base_url, href)
        if not _validate_hostname(url_target, expected_host):
            continue
        # Skip podcast and video pages — their pages hold a few hundred chars of
        # show notes, not an article. Since the redesign most podcasts use an
        # ordinary /insights/YYYY/MM/<slug> path, so the card's type label
        # ("20-11-2026 · Podcast" in div.meta) is the real test; the path check
        # stays as a fallback.
        meta = card.select_one("div.meta")
        labels = {t.strip(" ·").lower() for t in meta.stripped_strings} if meta else set()
        if labels & ROBECO_SKIP_TYPES or re.search(r"/podcast|/video|/webinar", href, re.IGNORECASE):
            log.debug("Robeco: skipping non-article card %s", url_target)
            continue

        title = ""
        for h_sel in ("h2", "h3", "h4"):
            h = card.select_one(h_sel)
            if h:
                title = h.get_text(strip=True)
                if title:
                    break
        if not title:
            title = link.get_text(strip=True).split("\n")[0].strip()
        if not title:
            continue

        time_el = card.find("time")
        date_raw = ""
        parsed_date: Optional[str] = None
        if time_el:
            date_raw = time_el.get_text(strip=True)
            m = date_pattern.match(date_raw)
            if m:
                dd, mm, yyyy = m.groups()
                try:
                    parsed_date = datetime(int(yyyy), int(mm), int(dd)).strftime("%Y-%m-%d")
                except ValueError:
                    parsed_date = None
            if not parsed_date:
                parsed_date = parse_date(date_raw)
        # The payload date wins over the card text (timezone-shifted, see
        # _robeco_payload_dates); date_raw keeps what the card showed.
        path = _ROBECO_PATH_RE.search(urlparse(url_target).path)
        if path and path.group(0) in payload_dates:
            parsed_date = payload_dates[path.group(0)]

        # The same URL appears in more than one list; keep the first card that has
        # a date (an undated first copy must not hide a dated later one).
        if url_target in by_url and (by_url[url_target]["date"] or not parsed_date):
            continue
        by_url[url_target] = {
            "title": title,
            "url": url_target,
            "date": parsed_date,
            "date_raw": date_raw,
        }

    articles = list(by_url.values())
    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:source.get("max_articles", 10)]


def fetch_matthews_asia(source: dict) -> list[dict]:
    """Fetch articles from Matthews Asia (requests — SSR).

    Structure: a.item[href] insight cards containing:
      div.text > p.category (type),
      h4.title (title),
      small.date ("03/27/2026" → %m/%d/%Y)
    Filter/topic nav links share no h4.title, so requiring it skips them.
    """
    base_url = _site_base(source["url"])
    resp = requests.get(source["url"], headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    expected_host = source["expected_hostname"]

    seen_urls: set[str] = set()
    articles = []
    for item in soup.select("a.item[href]"):
        title_el = item.select_one("h4.title")
        if not title_el:
            continue
        title = title_el.get_text(strip=True)
        if not title:
            continue
        # Some cards split the title: h4 "China Innovation:" and the rest in the
        # next <p>. Two different pieces were both stored as "China Innovation:".
        # A complete title's next <p> is the description, so only a trailing
        # colon pulls it in.
        if title.endswith(":"):
            rest = title_el.find_next_sibling("p")
            if rest and rest.get_text(strip=True):
                title = f"{title} {rest.get_text(' ', strip=True)}"
        href = item.get("href", "")
        if not href:
            continue
        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host):
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)

        date_el = item.select_one("small.date")
        date_raw = date_el.get_text(strip=True) if date_el else ""
        parsed_date = parse_date(date_raw) if date_raw else None

        articles.append({
            "title": title,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_acadian_asset(source: dict) -> list[dict]:
    """Fetch articles from Acadian Asset Management (Playwright — CSR).

    The SSR HTML only carries 2 featured items; the full insight list is
    client-rendered. Structure: article.news-insights-card containing:
      h3 > a.news-insights-card__title (title + href),
      span.news-insights-card__theme-date ("May 2026" → %B %Y)
    """
    base_url = _site_base(source["url"])
    # domcontentloaded, not the helper's default networkidle: measured
    # 2026-09-07, this page reached networkidle at ~29s against the 30s goto
    # timeout, leaving the card wait ~1s -- which is how the 09-06 pipeline run
    # fetched 0 articles.  A controlled comparison failed 5 of 6 cold loads on
    # the old URL too, so the site is intermittently slow rather than anything
    # ?sortby=date-desc caused.  The two signals are not equally reliable: on a
    # healthy day (09-09) the cards appeared 0.5-1.2s after domcontentloaded on
    # every load, while networkidle ranged 1.3-2.1s that day and 29s two days
    # before.  Waiting for the whole page to go quiet buys no extra data.
    html = _get_playwright_page(source["url"],
                                wait_selector="article.news-insights-card",
                                wait_until="domcontentloaded")
    soup = BeautifulSoup(html, "html.parser")
    expected_host = source["expected_hostname"]

    seen_urls: set[str] = set()
    articles = []
    for card in soup.select("article.news-insights-card"):
        link_el = card.select_one("a.news-insights-card__title")
        if not link_el:
            continue
        href = link_el.get("href", "")
        if not href:
            continue
        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host):
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)

        title = link_el.get_text(strip=True)
        if not title:
            continue

        date_el = card.select_one("span.news-insights-card__theme-date")
        date_raw = date_el.get_text(strip=True) if date_el else ""
        parsed_date = parse_date(date_raw) if date_raw else None

        articles.append({
            "title": title,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


# The index intermittently renders card hrefs as AEM repository paths
# (/content/lam/us/en_us/....html) instead of the public /us/en_us/... form.
# Both serve the same page, but article_id hashes the URL, so each such night
# re-stored the visible batch as new articles: 10 rows on 2026-08-06 and 5 on
# 2026-08-26, all duplicates of rows already present.
#
# Query and fragment are dropped first: with "?utm=..." the .html suffix used
# to survive, a third spelling and a third id. No stored lazard URL has either.
_LAZARD_AEM_PATH = re.compile(r"^/content/lam(/.*?)(?:\.html)?$")


def _canonical_lazard_url(url: str) -> str:
    parts = urlsplit(url)
    path = _LAZARD_AEM_PATH.sub(r"\1", parts.path)
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def fetch_lazard_am(source: dict) -> list[dict]:
    """Fetch articles from Lazard Asset Management (SSR — AEM insights cards).

    Structure: a.cmp-insights-card__link (aria-label = title, href) wrapping
      div.cmp-insights-card__container with data-date="Apr 07 2025" attribute.
    The index page is server-rendered, so a plain requests.get works — no
    Playwright needed. data-date ("Apr 07 2025", no comma) is normalised to
    "Apr 07, 2025" so parse_date's "%b %d, %Y" format matches.
    """
    base_url = _site_base(source["url"])
    expected_host = source["expected_hostname"]
    resp = requests.get(source["url"], headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    seen_urls: set[str] = set()
    articles = []
    for link_el in soup.select("a.cmp-insights-card__link"):
        href = link_el.get("href", "")
        if not href:
            continue
        url = _canonical_lazard_url(urljoin(base_url, href))
        if not _validate_hostname(url, expected_host):
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)

        container = link_el.select_one(".cmp-insights-card__container")
        title = (link_el.get("aria-label") or "").strip()
        if not title:
            title_el = link_el.select_one(".cmp-insights-card__title")
            title = title_el.get_text(strip=True) if title_el else ""
        if not title:
            continue

        date_raw = container.get("data-date", "").strip() if container else ""
        # "Apr 07 2025" -> "Apr 07, 2025" so parse_date's "%b %d, %Y" matches
        normalized = re.sub(r"^([A-Za-z]+ \d{1,2}) (\d{4})$", r"\1, \2", date_raw)
        parsed_date = parse_date(normalized) if date_raw else None

        articles.append({
            "title": title,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    # Page order is not chronological (featured/pinned cards appear first).
    # Sort by date descending so max_articles always yields the most recent ones.
    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:source.get("max_articles", 10)]


def fetch_rothschild_co_am(source: dict) -> list[dict]:
    """Fetch articles from Rothschild & Co Asset Management (SSR — insights listing).

    Structure (site redesign observed 2026-08, replacing the old
    li.filterFormListingItem markup): li.listing-item.article-listing-item
    (variants: plain and ".listing-item--compact") containing:
      h3.roths-article-card-title > a.roths-article-card-title-link (title + absolute href),
      time[datetime="2026-07-15T22:00:00Z"] inside .roths-article-card-details (ISO date attr).
    The insights *index* is server-rendered and accessible from EC2; only the
    individual article pages return 403, which doesn't affect listing scrape.
    """
    base_url = _site_base(source["url"])
    expected_host = source["expected_hostname"]
    resp = requests.get(source["url"], headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    seen_urls: set[str] = set()
    articles = []
    for card in soup.select("li.listing-item.article-listing-item"):
        link_el = card.select_one("h3.roths-article-card-title a[href]") or card.select_one("a[href]")
        if not link_el:
            continue
        href = link_el.get("href", "")
        if not href:
            continue
        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host):
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)

        title = link_el.get_text(strip=True)
        if not title:
            continue

        time_el = card.select_one("time[datetime]")
        date_raw = ""
        parsed_date = None
        if time_el:
            dt_attr = time_el.get("datetime", "")
            date_raw = time_el.get_text(strip=True) or dt_attr
            parsed_date = parse_date(dt_attr) or parse_date(date_raw)

        articles.append({
            "title": title,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_cohen_steers(source: dict) -> list[dict]:
    """Fetch articles from Cohen & Steers (Playwright — Cloudflare-gated WordPress).

    The /insights/ listing sits behind a Cloudflare JS challenge (requests → 403
    "Just a moment..."); a real Chromium session clears it. Listing cards
    (div.card.card-bottom-line > h4.card-title > a) expose title + URL but carry
    NO publish date, and the WP REST `insights` collection is deliberately empty
    (X-WP-Total=0). Real dates live in each article's Yoast JSON-LD
    ("datePublished"), fetched in-page via Promise.all so the Cloudflare clearance
    cookie is reused (avoids re-challenging each article request).
    Listing order pins a promo video first, so sort by date desc before slicing.
    """
    from playwright.sync_api import sync_playwright

    expected_host = source["expected_hostname"]
    max_articles = source.get("max_articles", 10)

    with sync_playwright() as p:
        browser = gmia_compliance.launch(p)
        ctx = gmia_compliance.new_context(
            browser,
            user_agent=HEADERS["User-Agent"],
            viewport={"width": 1440, "height": 900},
        )
        page = ctx.new_page()
        page.goto(source["url"], wait_until="domcontentloaded", timeout=45000)
        try:
            page.wait_for_selector("div.card.card-bottom-line", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(3000)
        html = page.content()

        soup = BeautifulSoup(html, "html.parser")
        seen: set[str] = set()
        cards = []
        for card in soup.select("div.card.card-bottom-line"):
            a = card.select_one("h4.card-title a[href]")
            if not a:
                continue
            href = urljoin(_site_base(source["url"]), a.get("href", ""))
            if not _validate_hostname(href, expected_host):
                continue
            # only real article slugs: /insights/<slug>/  (skip filter/nav links)
            if not re.search(r"/insights/[^/]+/?$", href):
                continue
            if href in seen:
                continue
            seen.add(href)
            title = a.get_text(strip=True)
            if title:
                cards.append({"title": title, "url": href})

        # Publish dates aren't on the listing — pull each article's Yoast JSON-LD
        # datePublished via in-page fetch (reuses Cloudflare clearance cookie).
        urls = [c["url"] for c in cards]
        date_map = {}
        if urls:
            try:
                date_map = page.evaluate(
                    '''async (urls) => {
                        const out = {};
                        await Promise.all(urls.map(async (u) => {
                            try {
                                const r = await fetch(u);
                                const t = await r.text();
                                const m = t.match(/"datePublished":"([^"]+)"/);
                                out[u] = m ? m[1] : null;
                            } catch (e) { out[u] = null; }
                        }));
                        return out;
                    }''',
                    urls,
                )
            except Exception as e:
                # Undated cards still get stored; say why they have no date.
                log.warning("Cohen & Steers: per-article date lookup failed, "
                            "storing undated: %s", e)
                date_map = {}
        browser.close()

    articles = []
    for c in cards:
        iso = date_map.get(c["url"])
        parsed_date = parse_date(iso[:10]) if iso else None
        articles.append({
            "title": c["title"],
            "url": c["url"],
            "date": parsed_date,
            "date_raw": iso or "",
        })

    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:max_articles]


def fetch_principal_am(source: dict) -> list[dict]:
    """Fetch articles from Principal Asset Management (Playwright + Coveo API).

    The /us/insights feed is a Coveo-powered SPA: the main article grid never
    renders in headless DOM (only a 3-item "Trending" sidebar does), so scraping
    yields nothing — hence the candidate sat `inaccessible` ("SPA routing blocks
    direct article fetch"). Instead we scavenge the page's live Coveo search
    bearer token (emitted by the search box's `querySuggest` request), then POST
    the same `/rest/search/v2` endpoint the site uses, filtered to `@level1==Insights`
    and sorted by date desc — the real ~399-doc insights index. The token is grabbed
    fresh each run (no hardcoded secret). Uses `publishdate` (true publish date),
    falling back to Coveo's `date`; keeps only real /us/insights/<cat>/<slug> articles.
    """
    from playwright.sync_api import sync_playwright

    expected_host = source["expected_hostname"]
    max_articles = source.get("max_articles", 10)
    org = "principalfinancialgroupqpnzn1vj"
    token = {"v": None}

    def _grab_token(req):
        if token["v"] is None and "coveo.com" in req.url and "querySuggest" in req.url:
            token["v"] = req.headers.get("authorization")

    raw_results = []
    with sync_playwright() as p:
        browser = gmia_compliance.launch(p)
        ctx = gmia_compliance.new_context(
            browser,
            user_agent=HEADERS["User-Agent"],
            viewport={"width": 1440, "height": 900},
        )
        page = ctx.new_page()
        page.on("request", _grab_token)
        page.goto(source["url"], wait_until="domcontentloaded", timeout=45000)
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        # poll up to ~12s for the search box to emit its bearer token
        for _ in range(12):
            if token["v"]:
                break
            page.wait_for_timeout(1000)

        # Every way of finding nothing raises with its reason (code review
        # 2026-10-10): these three exits used to return [] silently, so the
        # zero showed up in the health email with no cause. fetch_source
        # logs the message and still records the zero metric.
        if not token["v"]:
            browser.close()
            raise RuntimeError("Principal AM: no Coveo search token seen in ~12s "
                               "(search box never fired querySuggest)")
        endpoint = f"https://{org}.org.coveo.com/rest/search/v2?organizationId={org}"
        body = {
            "q": "",
            "numberOfResults": 25,
            "sortCriteria": "date descending",
            "searchHub": "web-search",
            "locale": "en-US",
            "aq": "@level1==Insights",
            # The site identity the Coveo index is keyed on: derived from
            # the configured URL so a domain move stays a config edit
            # (audit B6, 2026-09-16 -- the hardcoded-host guard could not
            # see a bare hostname literal until that day).
            "context": {"region": "8", "hostname": urlsplit(source["url"]).netloc},
        }
        try:
            res = page.evaluate(
                '''async ({endpoint, auth, body}) => {
                    const r = await fetch(endpoint, {
                        method: 'POST',
                        headers: {'Authorization': auth, 'Content-Type': 'application/json', 'Accept': 'application/json'},
                        body: JSON.stringify(body),
                    });
                    return {status: r.status, text: r.ok ? await r.text() : null};
                }''',
                {"endpoint": endpoint, "auth": token["v"], "body": body},
            )
        except Exception as e:
            browser.close()
            raise RuntimeError(f"Principal AM: Coveo search call failed: {e}") from e
        browser.close()
        if not res or res.get("text") is None:
            raise RuntimeError(f"Principal AM: Coveo search returned HTTP "
                               f"{(res or {}).get('status')}")
        try:
            raw_results = json.loads(res["text"]).get("results", [])
        except (json.JSONDecodeError, AttributeError) as e:
            raise RuntimeError(f"Principal AM: Coveo answer is not search JSON: "
                               f"{res['text'][:120]!r}") from e

    articles = []
    seen: set[str] = set()
    for it in raw_results:
        url = it.get("clickUri") or ""
        if not _validate_hostname(url, expected_host):
            continue
        # real articles only: /us/insights/<category>/<slug> (skip hubs like /us/insights/events)
        if not re.search(r"/us/insights/[^/]+/[^/?#]+", url):
            continue
        if url in seen:
            continue
        seen.add(url)
        title = (it.get("title") or "").strip()
        if not title:
            continue
        raw = it.get("raw", {})
        epoch = raw.get("publishdate") or raw.get("date")
        parsed_date, date_raw = None, ""
        if isinstance(epoch, (int, float)):
            dt = datetime.fromtimestamp(epoch / 1000, tz=timezone.utc)
            parsed_date = dt.strftime("%Y-%m-%d")
            date_raw = dt.isoformat()
        articles.append({
            "title": title,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:max_articles]


def _partners_group_pdf_url(base: str, href: str) -> str | None:
    """The PDF behind a ``/pdf-viewer.aspx?src=<path>.pdf`` card, or None."""
    parts = urlsplit(href)
    if not parts.path.lower().endswith("/pdf-viewer.aspx"):
        return None
    src = (parse_qs(parts.query).get("src") or [""])[0]
    if not src.lower().endswith(".pdf"):
        return None
    return urljoin(base, quote(src, safe="/~:%"))


def fetch_partners_group(source: dict) -> list[dict]:
    """Fetch articles from Partners Group Perspectives (SSR).

    Card: div.per-card containing
            span.tag-lg-text  ("16.07.2026" — DD.MM.YYYY, plus hidden topic tags),
            h2.per-card__title (title),
            div.per-card__cta-wrapper > a (href).

    Two kinds of cards share the same markup: article pages under
    ``/news-and-views/perspective/<slug>`` and PDF downloads pointing at
    ``/pdf-viewer.aspx?...&src=<file>.pdf``. Both are kept; a PDF card is
    stored as the direct file URL (``_partners_group_pdf_url``) so
    fetch_content reads it as a PDF. Until 2026-10-17 PDF cards were dropped
    as "no extractable body" -- about half the listing (quarterly Chartbooks,
    credit commentary), incl. the 2026-10-06 Chartbook, which extracts 25k
    chars. Cards linking to section indexes (``/news-and-views/videos``) are
    still dropped.

    ``strptime("%d.%m.%Y")`` rather than ``parse_date()``: the dotted format
    isn't in parse_date's list, and normalising to slashes would let the
    ``%m/%d/%Y`` entry (tried first) mis-read "08.06.2026" as Aug 6.

    The listing paginates via ``?page=N`` and each page carries a couple of
    PDF-only cards, so we walk up to 3 pages to reach max_articles.
    """
    expected_host = source["expected_hostname"]
    base = _site_base(source["url"])
    max_articles = source.get("max_articles", 10)

    seen_urls: set[str] = set()
    articles = []
    for page in (1, 2, 3):
        page_url = source["url"] if page == 1 else f"{source['url']}?page={page}"
        resp = requests.get(page_url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        for card in soup.select("div.per-card"):
            link = card.select_one("div.per-card__cta-wrapper a[href]")
            if not link:
                continue
            href = link.get("href", "")
            if "/news-and-views/perspective/" in href:
                url = urljoin(base, href)
            else:
                url = _partners_group_pdf_url(base, href)
                if not url:
                    continue
            if not _validate_hostname(url, expected_host):
                continue
            if url in seen_urls:
                continue

            title_el = card.select_one("h2.per-card__title")
            title = title_el.get_text(strip=True) if title_el else ""
            if not title:
                continue
            seen_urls.add(url)

            date_el = card.select_one("span.tag-lg-text")
            date_raw = ""
            parsed_date = None
            if date_el:
                match = re.search(
                    r"\b(\d{2}\.\d{2}\.\d{4})\b", date_el.get_text(" ", strip=True)
                )
                if match:
                    date_raw = match.group(1)
                    try:
                        parsed_date = datetime.strptime(
                            date_raw, "%d.%m.%Y"
                        ).strftime("%Y-%m-%d")
                    except ValueError:
                        parsed_date = None

            articles.append({
                "title": title,
                "url": url,
                "date": parsed_date,
                "date_raw": date_raw,
            })

        if len(articles) >= max_articles:
            break

    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:max_articles]


def fetch_resonanz_capital(source: dict) -> list[dict]:
    """Fetch articles from Resonanz Capital Insights via RSS (HubSpot blog).

    The HTML listing (article.__blogArticle cards) carries titles and links but
    no publication date — only a "5 min read" marker — so we drive off the
    HubSpot feed at /insights/rss.xml instead, which has RFC 2822 pubDate.
    """
    rss_url = source["rss_url"]
    expected_host = source["expected_hostname"]

    resp = requests.get(rss_url, headers=HEADERS, timeout=30)
    resp.raise_for_status()

    root = ET.fromstring(resp.text.lstrip("﻿"))
    articles = []
    for item in root.findall(".//item"):
        title_el = item.find("title")
        link_el = item.find("link")
        pub_el = item.find("pubDate")

        title = (title_el.text or "").strip() if title_el is not None else ""
        link = (link_el.text or "").strip() if link_el is not None else ""
        if not title or not link:
            continue
        if not _validate_hostname(link, expected_host):
            continue

        date_raw = (pub_el.text or "").strip() if pub_el is not None else ""
        parsed_date = None
        if date_raw:
            try:
                parsed_date = parsedate_to_datetime(date_raw).strftime("%Y-%m-%d")
            except (ValueError, TypeError):
                parsed_date = parse_date(date_raw)

        articles.append({
            "title": title,
            "url": link,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:source.get("max_articles", 10)]


def fetch_blue_owl_capital(source: dict) -> list[dict]:
    """Fetch articles from Blue Owl Capital (requests — SSR).

    Structure: a.article-listing__card (wraps the whole card) containing:
      h3.article-listing__copy (title), time[datetime] (ISO date).
    A couple of cards link to docs.blueowl.com PDF viewers (no extractable
    body text) — only /insights/ paths on the main host are kept.
    """
    base_url = _site_base(source["url"])
    resp = requests.get(source["url"], headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    expected_host = source["expected_hostname"]

    articles = []
    seen = set()
    for card in soup.select("a.article-listing__card"):
        href = card.get("href", "")
        if not href:
            continue
        # Some cards link /index%2Ephp/insights/<slug> (the CMS front controller,
        # stripped by the template since bc43520); same page as /insights/<slug>.
        url = listing_templates._strip_front_controller(urljoin(base_url, href))
        if not _validate_hostname(url, expected_host):
            continue
        if not urlparse(url).path.startswith("/insights/"):
            continue
        if url in seen:
            continue

        title_el = card.select_one("h3.article-listing__copy") or card.select_one("h3")
        if not title_el:
            continue
        title = title_el.get_text(" ", strip=True)
        if not title:
            continue

        time_el = card.select_one("time")
        date_raw = ""
        parsed_date = None
        if time_el:
            dt_attr = time_el.get("datetime", "")
            date_raw = time_el.get_text(strip=True) or dt_attr
            parsed_date = parse_date(dt_attr) or parse_date(date_raw)

        seen.add(url)
        articles.append({
            "title": title,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:source.get("max_articles", 10)]


def fetch_loomis_sayles(source: dict) -> list[dict]:
    """Fetch articles from Loomis Sayles Insights via the WordPress RSS feed.

    The /insights/ listing renders its archive grid client-side (the SSR HTML
    only carries a few hero cards with "Read Article" anchor text and no
    machine-readable dates), and the WP REST API returns 403 for anonymous
    users. The site's WordPress feed at /feed/ carries the same posts with
    clean titles and RFC 2822 pubDate, so we drive off that instead.
    """
    rss_url = source["rss_url"]
    expected_host = source["expected_hostname"]

    resp = requests.get(rss_url, headers=HEADERS, timeout=30)
    resp.raise_for_status()

    root = ET.fromstring(resp.text.lstrip("﻿"))
    articles = []
    seen = set()
    for item in root.findall(".//item"):
        title_el = item.find("title")
        link_el = item.find("link")
        pub_el = item.find("pubDate")

        title = (title_el.text or "").strip() if title_el is not None else ""
        link = (link_el.text or "").strip() if link_el is not None else ""
        if not title or not link:
            continue
        if not _validate_hostname(link, expected_host):
            continue
        if not urlparse(link).path.startswith("/insights/"):
            continue
        if link in seen:
            continue

        date_raw = (pub_el.text or "").strip() if pub_el is not None else ""
        parsed_date = None
        if date_raw:
            try:
                parsed_date = parsedate_to_datetime(date_raw).strftime("%Y-%m-%d")
            except (ValueError, TypeError):
                parsed_date = parse_date(date_raw)

        seen.add(link)
        articles.append({
            "title": title,
            "url": link,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:source.get("max_articles", 10)]


def fetch_baillie_gifford(source: dict) -> list[dict]:
    """Fetch articles from Baillie Gifford (SSR — Next.js server-rendered listing).

    The US institutional-investor insights index server-renders the *entire*
    back catalogue (~440 cards) in one response, so no pagination/Playwright is
    needed. Each card is a bare ``<a class="text CardSmall_card__…">`` with:
      - ``title``/``aria-label`` attribute carrying the headline (also in ``h3``)
      - a metabar whose FIRST ``metaItem`` span is the date (``"August 2026"``);
        the remaining metaItems are the content type and read time.

    CSS-module class hashes (``CardSmall_card__XJ9yU``) change on every site
    rebuild, so selection keys off the stable ``/ic-article/`` URL segment and
    matches the metabar with substring class selectors. Dates are month
    granularity, and the listing is newest-first, so the stable sort keeps the
    page's intra-month ordering.
    """
    resp = requests.get(source["url"], headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    expected_host = source["expected_hostname"]

    seen_urls: set[str] = set()
    articles = []
    for card in soup.find_all("a", href=True):
        href = card["href"]
        if "/ic-article/" not in href:
            continue
        url = urljoin(_site_base(source["url"]), href)
        if not _validate_hostname(url, expected_host):
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)

        title = (card.get("title") or "").strip()
        if not title:
            heading = card.find(["h2", "h3", "h4"])
            title = heading.get_text(strip=True) if heading else ""
        if not title:
            continue

        date_raw = ""
        meta = card.select_one('[class*="metabar"] [class*="metaItem"]')
        if meta:
            date_raw = meta.get_text(strip=True)
        parsed_date = parse_date(date_raw) if date_raw else None

        articles.append({
            "title": title,
            "url": url,
            "date": parsed_date,
            "date_raw": date_raw,
        })

    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:source.get("max_articles", 10)]


_MFS_SEARCH_PATH = "/MFSServices/services/search/v1/queryresults"


def _first_or_self(value) -> str:
    """A Solr field may come back as a list (multivalued) or a plain string;
    indexing a string would keep only its first character."""
    if isinstance(value, list):
        return value[0] if value else ""
    return value or ""


def fetch_mfs_investment_management(source: dict) -> list[dict]:
    """Fetch MFS Investment Management insights via its Solr search API.

    The public listing pages are AEM-rendered and only expose a handful of
    hand-curated "related insights" tiles per topic (fixed-income.html carries
    7, equity.html carries 1), while the /insights.html hub renders its full
    index client-side. That hub calls a Solr-backed endpoint,
    ``/MFSServices/services/search/v1/queryresults``, which returns the whole
    archive as JSON with clean absolute URLs and ``publisheddate`` strings — so
    we query it directly with requests instead of driving Playwright.

    ``data_type`` is pinned to ``insights``: the hub's own filter also admits
    ``video`` and ``podcast``, but those docs point at ``/content/dam/...mp4``
    assets that have no fetchable article text.

    ``title`` occasionally arrives wrapped in markup (``<p>Market Pulse</p>``)
    because the CMS field is rich text, so titles are run through BeautifulSoup
    to recover plain text.
    """
    parsed_base = urlparse(source["url"])
    base_url = f"{parsed_base.scheme}://{parsed_base.netloc}"
    expected_host = source["expected_hostname"]
    max_articles = source.get("max_articles", 10)

    params = {
        "q": "*",
        "wt": "json",
        "rows": str(max(max_articles * 3, 30)),
        "sort": "sorteddate desc",
        "roleCode": "iprof,usiprof",
        "fq": (
            "locale:(en or en_us) AND region:us AND is_insight:true "
            "AND data_type:(insights)"
        ),
    }
    resp = requests.get(base_url + _MFS_SEARCH_PATH, params=params,
                        headers=HEADERS, timeout=20)
    resp.raise_for_status()
    docs = resp.json().get("response", {}).get("docs", [])

    seen_urls: set[str] = set()
    articles = []
    for doc in docs:
        url = (doc.get("url") or "").strip()
        if not url or not _validate_hostname(url, expected_host):
            continue
        if url in seen_urls:
            continue
        raw_title = (doc.get("title") or "").strip()
        # Entities, not only markup: one headline arrives as "Who Owns the
        # Outcome?&nbsp;AI ..." with no tag in it, and storing that verbatim
        # put the six characters on the page (publish html-escapes titles).
        title = re.sub(r"\s+", " ", (
            BeautifulSoup(raw_title, "html.parser").get_text(" ")
            if "<" in raw_title else html.unescape(raw_title)
        )).strip()
        if not title:
            continue
        seen_urls.add(url)
        date_raw = (doc.get("publisheddate") or "").strip()
        articles.append({
            "title": title,
            "category": _first_or_self(doc.get("series")),
            "url": url,
            "date": parse_date(date_raw) if date_raw else None,
            "date_raw": date_raw,
        })

    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:max_articles]


def fetch_northleaf_capital(source: dict) -> list[dict]:
    """Fetch insights from Northleaf Capital Group.

    Plain SSR Drupal listing (``/insights``), no JS needed.  Each row is a
    ``div.m-listing-item--news__content-header`` holding the date and the
    title link; article URLs live under ``/news/<slug>``.  The site's main
    nav also renders a promo card (``div.m-menu-main__card-content``) that
    links to a ``/news/`` slug — scoping the loop to the listing-item class
    keeps that pinned nav item out of the results.

    Titles are split across the anchor and a trailing
    ``span.a-heading__last-word`` (plus an inline SVG), so the text comes back
    with heavy internal whitespace; it is collapsed with a ``\\s+`` re.sub.
    """
    base_url = _site_base(source["url"])
    expected_host = source["expected_hostname"]
    resp = requests.get(source["url"], headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    articles = []
    seen = set()
    for item in soup.select("div.m-listing-item--news__content-header"):
        link_el = item.select_one("div.m-listing-item--news__title a[href]")
        if not link_el:
            continue
        url = urljoin(base_url, link_el["href"])
        if not _validate_hostname(url, expected_host) or url in seen:
            continue

        title = re.sub(r"\s+", " ", link_el.get_text(" ", strip=True)).strip()
        if not title:
            continue

        date_el = item.select_one("div.m-listing-item--news__date")
        date_raw = ""
        if date_el:
            date_raw = re.sub(r"\s+", " ", date_el.get_text(" ", strip=True)).strip()

        seen.add(url)
        articles.append({
            "title": title,
            "url": url,
            "date": parse_date(date_raw) if date_raw else None,
            "date_raw": date_raw,
        })

    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:source.get("max_articles", 10)]


def fetch_hamilton_lane(source: dict) -> list[dict]:
    """Fetch insights from Hamilton Lane via its article-data JSON API.

    The ``/en-us/insight`` page is a JS-rendered tile hub; its server HTML has
    no dated index.  The tiles come from ``/api/<locale>/articledata/insight``
    (plain GET, no auth), which returns ``{"Content": [...]}`` where each item
    is either a single ``TileType="Article"`` tile or a ``"Chaptered"`` series
    hub (Weekly Research Briefing, annual market overviews) whose individual
    pieces sit under ``ChapteredArticles``.  Series hubs are flattened into
    their children; the hub tile itself is not an article.

    Video / Podcast tiles carry no body text and "Report/Premium Content"
    tiles are form-gated downloads, so those types are skipped.
    ``PublishDate`` is ISO 8601 (``2026-09-16T00:00:00``).
    """
    base_url = _site_base(source["url"])
    expected_host = source.get("expected_hostname") or urlparse(source["url"]).hostname
    # /en-us/insight -> /api/en-us/articledata/insight
    path = urlparse(source["url"]).path.strip("/").split("/")
    locale = path[0] if path and path[0] else "en-us"
    api_url = f"{base_url}/api/{locale}/articledata/insight"
    resp = requests.get(api_url, headers={**HEADERS, "Accept": "application/json"}, timeout=20)
    resp.raise_for_status()
    items = resp.json().get("Content") or []

    tiles = []
    for item in items:
        if item.get("TileType") == "Chaptered":
            tiles.extend(item.get("ChapteredArticles") or [])
        else:
            tiles.append(item)

    skip_types = {"Video", "Podcast", "Report/Premium Content"}
    articles = []
    seen = set()
    for tile in tiles:
        if tile.get("TileType") != "Article":
            continue
        if (tile.get("Data") or {}).get("Type") in skip_types:
            continue
        href = tile.get("Url") or ""
        title = re.sub(r"\s+", " ", tile.get("Headline") or "").strip()
        if not href or not title:
            continue
        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host) or url in seen:
            continue

        date_raw = (tile.get("PublishDate") or "").strip()
        seen.add(url)
        articles.append({
            "title": title,
            "url": url,
            "date": parse_date(date_raw) if date_raw else None,
            "date_raw": date_raw,
        })

    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:source.get("max_articles", 10)]


_EAGLE_QUARTER_END = {"1": "03-31", "2": "06-30", "3": "09-30", "4": "12-31"}


def fetch_eagle_capital(source: dict) -> list[dict]:
    """Fetch Eagle Capital Management quarterly letters (SSR, Webflow).

    ``/archive-letters`` lists every letter as ``a.fk-letters-card`` with a
    ``p.fk-letters-card-period`` label ("Q3 2026") and an ``h3`` title.  Only
    the newest two cards link to the on-site ``/letter/<slug>`` page; older
    cards link straight to the PDF on the Webflow CDN
    (``cdn.prod.website-files.com/.../<hash>_q1-2026-investor-letter.pdf``),
    which is off-host.  Every letter also has an on-site page
    (``/letter/q1-2026-investor-letter``, listed in sitemap.xml), so a PDF
    card is mapped to that page via the slug in the file name, and kept only
    when the sitemap lists it.  Listing dates are quarter labels only; the
    letter page itself states the quarter-end date ("September 30, 2026"),
    so the date is the quarter end and ``date_raw`` keeps the label.
    """
    base_url = _site_base(source["url"])
    expected_host = source.get("expected_hostname") or urlparse(source["url"]).hostname
    resp = requests.get(f"{base_url}/archive-letters", headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    letter_paths: set[str] = set()
    try:
        sm = requests.get(f"{base_url}/sitemap.xml", headers=HEADERS, timeout=20)
        sm.raise_for_status()
        letter_paths = {urlparse(u).path.rstrip("/") for u in
                        re.findall(r"<loc>([^<]+/letter/[^<]+)</loc>", sm.text)}
    except requests.RequestException as exc:
        log.warning("eagle-capital: sitemap unavailable (%s); PDF cards skipped", exc)

    articles = []
    seen = set()
    for card in soup.select("a.fk-letters-card"):
        href = card.get("href") or ""
        title_el = card.select_one("h3")
        title = re.sub(r"\s+", " ", title_el.get_text(" ", strip=True) if title_el else "").strip()
        if not href or not title:
            continue
        url = urljoin(base_url, href)
        if not _validate_hostname(url, expected_host):
            # PDF on the CDN -> the letter's own page, if the sitemap has it
            m = re.search(r"_([a-z0-9-]+?)(?:-letter-\d{8})?\.pdf$", urlparse(url).path)
            path = f"/letter/{m.group(1)}" if m else ""
            if not path or path not in letter_paths:
                continue
            url = urljoin(base_url, path)
        if url in seen:
            continue

        period_el = card.select_one(".fk-letters-card-period")
        date_raw = re.sub(r"\s+", " ", period_el.get_text(" ", strip=True) if period_el else "").strip()
        q = re.search(r"\bQ([1-4])\s+(\d{4})\b", date_raw)
        date = f"{q.group(2)}-{_EAGLE_QUARTER_END[q.group(1)]}" if q else (
            parse_date(date_raw) if date_raw else None)
        seen.add(url)
        articles.append({"title": title, "url": url, "date": date, "date_raw": date_raw})

    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:source.get("max_articles", 10)]


_VANECK_FEED_PATH = "/us/en/blogs/rss/"
_VANECK_NS = {"rss": "http://purl.org/rss/1.0/", "dc": "http://purl.org/dc/elements/1.1/"}


def fetch_vaneck(source: dict) -> list[dict]:
    """Fetch VanEck blog posts from its RSS 1.0 (RDF) feed.

    The /us/en/insights/ and /us/en/blogs/ listings (``div.grid-card``) carry
    no dates, so the dated source is ``/us/en/blogs/rss/``: RSS 1.0 with
    namespaced ``<item>`` elements (the ``rss_feed`` template only reads RSS
    2.0 and returns 0 rows) and ``dc:date`` as ``MM/DD/YYYY HH:MM:SS``.  The
    feed is ~15 MB (1,000 items with full ``content:encoded``), newest first.
    Some titles end in a stray ``>`` ("... by Region>"), which is stripped.
    """
    feed_url = source.get("rss_url") or _site_base(source["url"]) + _VANECK_FEED_PATH
    expected_host = source.get("expected_hostname") or urlparse(source["url"]).hostname
    resp = requests.get(feed_url, headers=HEADERS, timeout=60)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)

    articles = []
    seen = set()
    for item in root.findall("rss:item", _VANECK_NS):
        title = html.unescape(item.findtext("rss:title", "", _VANECK_NS) or "")
        title = re.sub(r"\s+", " ", title).strip().rstrip(">").strip()
        url = (item.findtext("rss:link", "", _VANECK_NS) or "").strip()
        if not title or not url or url in seen:
            continue
        if not _validate_hostname(url, expected_host):
            continue
        if "/blogs/" not in urlparse(url).path:
            continue
        date_raw = (item.findtext("dc:date", "", _VANECK_NS) or "").strip()
        date = parse_date(date_raw.split(" ", 1)[0]) if date_raw else None
        seen.add(url)
        articles.append({"title": title, "url": url, "date": date, "date_raw": date_raw})

    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:source.get("max_articles", 10)]


# FETCHER_SYNTHESIS_INSERTION_POINT — auto-generated fetchers inserted above this line


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

def fetch_apollo_global_management(source: dict) -> list[dict]:
    """Fetch articles from Apollo Global Management Insights (SSR — AEM card list).

    The three newest insights sit in a featured "bento" block above the list
    (div.cmp-insight-cardlist-with-images__bento-item: __bento-item-title,
    __bento-item-eyebrow, __bento-item-release-date, __bento-item-description).
    The site added it between 2026-07-14 and 2026-08-15; reading the list
    alone saw each article 2-3 weeks late (2026-10-21).

    List card: div.cmp-insight-cardlist-with-images__details containing
            a.text-link-blck-bold (title + url),
            a.cmp-insight-cardlist-with-images__tag (category),
            span.cmp-insight-cardlist-with-images__author-date (date),
            div.cmp-insight-cardlist-with-images__description (summary).

    Plain requests works (no Akamai/Cloudflare gate observed).
    """
    base_url = _site_base(source["url"])
    url = source["url"]
    expected_host = source["expected_hostname"]

    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    articles: list[dict] = []
    seen_urls: set[str] = set()

    p = "cmp-insight-cardlist-with-images__"
    for card in soup.select(f"div.{p}bento-item, div.{p}details"):
        title_link = card.select_one(f"a.{p}bento-item-title, a.text-link-blck-bold")
        if not title_link:
            continue
        href = title_link.get("href", "")
        if not href:
            continue
        article_url = urljoin(base_url, href)
        if not _validate_hostname(article_url, expected_host) or article_url in seen_urls:
            continue
        seen_urls.add(article_url)

        title = title_link.get_text(strip=True)
        if not title or len(title) < 5:
            continue

        tag_el = card.select_one(f"a.{p}bento-item-eyebrow, a.{p}tag")
        category = tag_el.get_text(strip=True) if tag_el else ""

        date_el = card.select_one(f".{p}bento-item-release-date, .{p}author-date")
        date_raw = date_el.get_text(strip=True) if date_el else ""

        desc_el = card.select_one(f".{p}bento-item-description, .{p}description")
        summary = desc_el.get_text(strip=True) if desc_el else ""

        articles.append({
            "title": title,
            "url": article_url,
            "category": category,
            "summary": summary,
            "date": parse_date(date_raw) if date_raw else None,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_natixis_im(source: dict) -> list[dict]:
    """Fetch articles from Natixis Investment Managers Tactical Take (SSR).

    Card: <a href="/en-us/insights/macro-views/...">
            <div class="ntx-insight-card__title">title</div>
            <div class="ntx-insight-card__description">summary</div>
            <ntx-card-info date="MMMM DD, YYYY" format="..." consumeTime="..."></ntx-card-info>
          </a>

    The site is fully SSR (no Akamai/Cloudflare gate), plain requests works.
    """
    base_url = _site_base(source["url"])
    url = source["url"]
    expected_host = source["expected_hostname"]

    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    articles: list[dict] = []
    seen_urls: set[str] = set()

    for a in soup.find_all("a", href=re.compile(r"/insights/macro-views/")):
        href = a.get("href", "")
        if not href:
            continue
        # Require a deep path (year + slug), not the section landing page
        if href.count("/") < 5:
            continue
        article_url = urljoin(base_url, href)
        if not _validate_hostname(article_url, expected_host) or article_url in seen_urls:
            continue
        seen_urls.add(article_url)

        title_el = a.find("div", class_=re.compile(r"title|heading", re.I))
        title = title_el.get_text(strip=True) if title_el else ""
        if not title or len(title) < 5:
            continue

        desc_el = a.find("div", class_=re.compile(r"description", re.I))
        summary = desc_el.get_text(strip=True) if desc_el else ""

        info_el = a.find("ntx-card-info")
        date_raw = info_el.get("date", "") if info_el else ""

        articles.append({
            "title": title,
            "url": article_url,
            "summary": summary,
            "date": parse_date(date_raw) if date_raw else None,
            "date_raw": date_raw,
        })

    return articles[:source.get("max_articles", 10)]


def fetch_janus_henderson(source: dict) -> list[dict]:
    """Fetch articles from Janus Henderson Investors (SSR — WordPress).

    Index: https://www.janushenderson.com/en-us/investor/insights/
    Cards render server-side; h2/h3 elements inside each card hold the title,
    and a sibling/parent <a href="/en-us/investor/article/SLUG/"> holds the URL.
    Dates are absent from the index — each article page exposes them in a
    class*='date' container as "Month DD, YYYY".
    """
    BASE = _site_base(source["url"])
    expected_host = source["expected_hostname"]
    max_articles = source.get("max_articles", 10)

    resp = requests.get(source["url"], headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    seen_urls: set[str] = set()
    candidates: list[tuple[str, str]] = []

    for h in soup.find_all(["h2", "h3"]):
        title = html.unescape(h.get_text(strip=True))
        if not title or len(title) < 8:
            continue
        link: Optional[str] = None
        for ancestor in (h.parent, h.parent.parent if h.parent else None):
            if ancestor is None:
                continue
            for a in ancestor.find_all("a", href=True):
                href = a["href"]
                if "/en-us/investor/article/" in href:
                    link = href if href.startswith("http") else BASE + href
                    break
            if link:
                break
        if not link or link in seen_urls:
            continue
        if not _validate_hostname(link, expected_host):
            continue
        seen_urls.add(link)
        candidates.append((title, link))

    articles: list[dict] = []
    session = requests.Session()
    session.headers.update(HEADERS)
    for title, url in candidates[:max_articles]:
        date_raw = ""
        date_parsed: Optional[str] = None
        try:
            art = session.get(url, timeout=15)
            art.raise_for_status()
            art_soup = BeautifulSoup(art.text, "html.parser")
            for el in art_soup.find_all(class_=re.compile(r"date", re.I)):
                m = re.search(
                    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?"
                    r"|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
                    r"\s+\d{1,2},?\s+\d{4}",
                    el.get_text(strip=True),
                )
                if m:
                    date_raw = m.group(0)
                    date_parsed = parse_date(date_raw)
                    break
        except Exception as e:
            log.debug("Janus Henderson: failed to fetch %s: %s", url, e)
        articles.append({
            "title": title,
            "url": url,
            "date": date_parsed,
            "date_raw": date_raw,
        })

    return articles


_LD_PUBLISHED_RE = re.compile(r'"datePublished"\s*:\s*"([^"]+)"')


def _ld_published_date(html_text: str) -> str:
    """The JSON-LD datePublished on an article page, or "" if there is none.

    Read with a regex rather than a JSON parse: the blocks are hand-written by
    CMS templates and a single trailing comma would throw away a date we can
    see plainly. dateModified is deliberately not read -- it is what put a
    re-render's timestamp in the publication date in the first place.
    """
    m = _LD_PUBLISHED_RE.search(html_text or "")
    return m.group(1) if m else ""


def fetch_goehring_rozencwajg(source: dict) -> list[dict]:
    """Fetch articles from Goehring & Rozencwajg energy/commodities research blog.

    Uses sitemap.xml for URLs + dates (lastmod), then fetches each article page
    for the title (og:title). Blog is SSR (HubSpot CMS); ~weekly publish cadence.
    """
    sitemap_url = f'{_site_base(source["url"])}/sitemap.xml'
    resp = requests.get(sitemap_url, headers=HEADERS, timeout=30)
    resp.raise_for_status()

    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    root = ET.fromstring(resp.text)

    entries: list[tuple[str, str]] = []
    for url_el in root.findall("s:url", ns):
        loc = url_el.findtext("s:loc", "", ns)
        lastmod = url_el.findtext("s:lastmod", "", ns)
        if "/blog/" in loc and loc.rstrip("/") != source["url"].rstrip("/") and lastmod:
            entries.append((lastmod, loc))

    entries.sort(reverse=True)
    max_articles = source.get("max_articles", 10)

    articles: list[dict] = []
    seen: set[str] = set()
    for date_raw, url in entries[:max_articles * 2]:
        if url in seen:
            continue
        seen.add(url)
        if not _validate_hostname(url, source["expected_hostname"]):
            continue
        try:
            r = requests.get(url, headers=HEADERS, timeout=20)
            r.raise_for_status()
            soup = BeautifulSoup(r.text, "html.parser")
            og = soup.find("meta", property="og:title")
            title = og.get("content", "").strip() if og else ""
            if not title:
                t = soup.title
                title = t.get_text(strip=True) if t else ""
            for suffix in [" | Goehring & Rozencwajg", " - Goehring & Rozencwajg"]:
                if title.endswith(suffix):
                    title = title[: -len(suffix)]
            if not title:
                continue
            # The sitemap serves <lastmod>, a MODIFICATION time: "Why Haven't
            # the Tanks Run Dry" carries datePublished 2026-08-07 and
            # dateModified 2026-08-27, and the sitemap gives the latter, so a
            # re-render moved the article 20 days forward. The page is already
            # being fetched for its title and carries JSON-LD, so read the real
            # publication date from it and keep lastmod only as the fallback.
            published = _ld_published_date(r.text) or date_raw
            articles.append({"title": html.unescape(title), "url": url,
                             "date": parse_date(published) or published,
                             "date_raw": published})
        except Exception as e:
            log.warning("  G&R: skipping %s — %s", url, e)
            continue
        if len(articles) >= max_articles:
            break

    return articles


def fetch_franklin_templeton(source: dict) -> list[dict]:
    """Fetch articles from Franklin Templeton (Playwright — Angular JS-SPA).

    /articles is an Angular single-page app: `requests` returns a ~2KB shell with
    zero article links, so a headless Chromium render is required. There is no WAF
    (the page just hydrates client-side), and the app never reaches networkidle, so
    wait_until='domcontentloaded' is enough. The listing renders `div.card-article`
    cards carrying title (`h4.title--h4`), link (`a[href*="/articles/"]`) and publish
    date (`.card-article__date`, e.g. "JULY 20, 2026") — dates are on the listing, so
    no per-article fetch is needed. Hub/collection tiles (/articles/hubs/,
    /articles/collections/) are sub-brand landing pages, not posts, and carry no
    card-article date, so requiring all three fields drops them naturally.
    Verified live 2026-07-20: renders 8 dated posts.
    """
    base = _site_base(source["url"])
    max_articles = source.get("max_articles", 10)
    html = _get_playwright_page(
        source["url"], wait_selector="div.card-article",
        wait_until="domcontentloaded", timeout=45000,
    )
    soup = BeautifulSoup(html, "html.parser")
    articles: list[dict] = []
    seen: set[str] = set()
    for card in soup.select("div.card-article"):
        a = card.select_one('a[href*="/articles/"]')
        h = card.select_one("h4.title--h4") or card.select_one("h4")
        d = card.select_one(".card-article__date")
        if not (a and h and d):
            continue
        url = urljoin(base, a.get("href", ""))
        if url in seen:
            continue
        seen.add(url)
        date_raw = d.get_text(strip=True)
        articles.append({
            "title": h.get_text(strip=True),
            "url": url,
            "date": parse_date(date_raw) if date_raw else None,
            "date_raw": date_raw,
        })
    articles.sort(key=lambda a: a["date"] or "", reverse=True)
    return articles[:max_articles]


FETCHERS = {
    "cambridge-associates": fetch_cambridge_associates,
    "man-group": fetch_man_group,
    "bridgewater": fetch_bridgewater,
    "aqr": fetch_aqr,
    "gmo": fetch_gmo,
    "oaktree": fetch_oaktree,
    "ark-invest": fetch_ark_invest,
    "blackstone": fetch_blackstone,
    "brookfield": fetch_brookfield,
    "verdad-capital": fetch_verdad,
    "gsam": fetch_gsam,
    "amundi": fetch_amundi,
    "wellington": fetch_wellington,
    "troweprice": fetch_troweprice,
    "jpmam": fetch_jpmam,
    "pgim": fetch_pgim,
    "aberdeen": fetch_aberdeen,
    "research-affiliates": fetch_researchaffiliates,
    "pimco": fetch_pimco,
    "eagle-capital": fetch_eagle_capital,
    "hamilton-lane": fetch_hamilton_lane,
    "northleaf-capital": fetch_northleaf_capital,
    "mfs-investment-management": fetch_mfs_investment_management,
    "baillie-gifford": fetch_baillie_gifford,
    "partners-group": fetch_partners_group,
    "resonanz-capital": fetch_resonanz_capital,
    "cohen-steers": fetch_cohen_steers,
    "principal-am": fetch_principal_am,
    "lazard-am": fetch_lazard_am,
    "rothschild-co-am": fetch_rothschild_co_am,
    "matthews-asia": fetch_matthews_asia,
    "acadian-asset": fetch_acadian_asset,
    "de-shaw": fetch_de_shaw,
    "metlife-im": fetch_metlife_im,
    "kkr": fetch_kkr,
    "msci-research": fetch_msci_research,
    "schroders": fetch_schroders,
    "blackrock-institute": fetch_blackrock_institute,
    "morganstanley-im": fetch_morganstanley_im,
    "capital-group": fetch_capital_group,
    "natixis-im": fetch_natixis_im,
    "apollo-global-management": fetch_apollo_global_management,
    "ares-management": fetch_ares_management,
    "robeco": fetch_robeco,
    "alliancebernstein": fetch_alliancebernstein,
    "janus-henderson": fetch_janus_henderson,
    "goehring-rozencwajg": fetch_goehring_rozencwajg,
    "franklin-templeton": fetch_franklin_templeton,
    "blue-owl-capital": fetch_blue_owl_capital,
    "loomis-sayles": fetch_loomis_sayles,
    "vaneck": fetch_vaneck,
}


def listing_fetcher(source: dict):
    """The function that actually fetches this source's listing, or None.

    One tool per page type instead of one hand-written fetcher per source
    (listing_templates.py). The spec alone changes nothing: a source switches
    only after scripts/compare_fetchers.py shows the template returning the
    same titles, urls and dates from the live site. There is deliberately no
    fallback to the hand-written fetcher if the template raises -- a silent
    fallback is how a broken template would look healthy for months.

    Everything that runs a listing goes through here, the nightly run and the
    health probe both: the probe called FETCHERS[id] directly until
    2026-09-26, so for the 19 switched sources it was exercising code the
    nightly run no longer runs -- a broken template would have probed green.
    """
    if source.get("listing_template_active"):
        return listing_templates.fetch
    return FETCHERS.get(source["id"])


HOST_MISMATCH = "host_mismatch"


def classify_listing_article(source: dict, art: dict, existing_ids: set[str],
                             existing_keys: dict, stored_by_id: dict) -> tuple[str | None, str]:
    """Stage 1's per-article dedupe: (article id, "") to store it, (None, reason) to skip.

    Shared by fetch_source and by the Mini batch import (handoff_import.py,
    TASKBOOK §4.6 step 3), which re-runs it under the store lock against the
    latest rows: the URL id, the reused-URL issue rule and the title+date (or
    dedupe_on_title) key. An accepted article is added to existing_ids and
    existing_keys, so a second copy in the same listing or batch is skipped.
    HOST_MISMATCH is the reason for a URL off the source's expected host.
    """
    source_id = source["id"]
    expected_host = source["expected_hostname"]
    if expected_host and not _validate_hostname(art["url"], expected_host):
        log.warning("SOURCE_MISMATCH: %s article URL %s does not match expected host %s",
                   source_id, art["url"], expected_host)
        return None, HOST_MISMATCH
    aid = article_id(source_id, art["url"])
    if aid in existing_ids:
        # Some URLs are reused for every issue: Franklin's series cards link
        # the series page (/articles/series/from-the-market-desk) and its
        # monthly posts reuse a path (.../global-macro-insights). Hashing the
        # URL alone made every later issue look stored -- three were being
        # dropped on 2026-09-14.
        #
        # Until 2026-09-16 a new issue had to differ in BOTH title and date,
        # so a series with a stable headline ("Weekly Market Update", every
        # week) was dropped forever, silently, while the source still
        # reported "10 articles found, 0 new". A dropped issue is invisible
        # and permanent; a wrongly ingested one is visible and stage 3
        # already refuses to publish a body it has published before
        # (duplicate_body). So a date that moved FORWARD is a new issue
        # whatever the title says, a date that moved backwards is still read
        # as a correction, and every skip says why.
        stored = stored_by_id.get(aid)
        date = art.get("date")
        title_changed = bool(stored and _title_key(art.get("title", ""))
                             != _title_key(stored.get("title", "")))
        stored_date = (stored or {}).get("date")
        # scripts/refine_dates.py replaces a month-only listing date with the
        # real day and keeps the listing's in date_listed. The listing keeps
        # showing the month, so compare against what it showed: with the
        # refined day, an edited title read as a new issue at the same URL
        # (2026-10-09, Baillie Gifford "EM: enough is not enough" stored twice).
        listed_date = (stored or {}).get("date_listed") or stored_date
        skip_reason = ""
        if not stored:
            skip_reason = "already stored"
        elif not date:
            skip_reason = "listing row has no date, so there is no issue key to store it under"
        elif not stored_date:
            skip_reason = "the stored article has no date to compare against"
        elif date in (stored_date, listed_date):
            skip_reason = ("same date as the stored article — an edited title is still that article"
                           if title_changed else "same title and same date")
        elif (not title_changed and stored_date[:7] == date[:7]
                and (_is_month_granular(stored) or _is_month_granular(art))):
            skip_reason = (f"same month ({date[:7]}) and the date is month-granular "
                           f"({stored_date} -> {date}) — a re-normalised date, not a new issue")
        elif not title_changed and _date_gap_days(stored_date, date) < ISSUE_MIN_GAP_DAYS:
            skip_reason = (f"same title and the date moved {stored_date} -> {date}, under the "
                           f"{ISSUE_MIN_GAP_DAYS}-day issue gap — read as a correction")
        if skip_reason:
            log.info("  %s: skipped %r at %s -- %s", source_id, art.get("title", ""),
                     art["url"], skip_reason)
            return None, skip_reason
        aid = article_id(source_id, art["url"], issue_date=date)
        if aid in existing_ids:
            return None, "this issue is already stored"
    key = (source_id, _title_key(art.get("title", "")),
           "*" if source.get("dedupe_on_title") else art.get("date"))
    if key[1] and key[2] and key in existing_keys:
        log.info("  %s: skipped %r at %s -- same title and date as stored article %s",
                 source_id, art.get("title", ""), art["url"], existing_keys[key])
        return None, f"same title and date as stored article {existing_keys[key]}"
    if key[1] and key[2]:
        existing_keys[key] = aid
    # Add immediately: a fetcher can return the same URL twice in one
    # result list (wellington did), and the on-disk check alone lets every
    # occurrence through — this was the source of jsonl duplicate rows.
    existing_ids.add(aid)
    return aid, ""


def fetch_source(source: dict, existing_ids: set[str], dry_run: bool = False,
                 existing_keys: dict | None = None,
                 existing_rows: list[dict] | None = None) -> list[dict]:
    """Fetch articles for a single source, skip duplicates.

    existing_keys is title_date_keys() of the stored rows, and existing_rows
    the rows themselves; main() passes both. Without them only duplicates
    within this listing are caught by title, and a new issue at a reused URL
    is taken for the stored one.
    """
    existing_keys = {} if existing_keys is None else existing_keys
    stored_by_id = {r.get("id"): r for r in (existing_rows or [])}
    source_id = source["id"]
    fetcher = listing_fetcher(source)
    if not fetcher:
        log.warning("No fetcher for source: %s", source_id)
        return []

    log.info("Fetching %s (%s) ...", source["name"], source["method"])
    try:
        raw_articles = fetcher(source)
    except Exception as e:
        log.error("Failed to fetch %s: %s", source_id, e)
        # Record the zero before returning. This metric is what the fetcher
        # health email reads; without it a raised fetcher leaves
        # last_article_count showing yesterday's count, so the alert built to
        # catch a silent zero is blind to the loudest failure there is.
        record_quality_metrics(source_id, 0, 0, 0, 0, dry_run=dry_run)
        return []

    # A listing page that silently stops being newest-first hands us archive
    # articles that look brand new.  acadian-asset, 2026-09-02: the insight
    # listing defaults to "Sort By: Relevance" (not Date); for a year relevance
    # happened to surface the newest posts first, then it stopped, and nine
    # 2016-2023 pieces were ingested, summarised and published while August's
    # real posts fell off the page.  The staleness WARN saw only "newest is 98d
    # old" -- nothing saw "we just ingested a 2016 article".
    #
    # Sources whose listing URL pins a chronological sort declare date_sorted in
    # sources.json.  Break the contract and we refuse the WHOLE batch: a partial
    # accept is how archive pieces get in.  A refusal records a zero metric
    # (below), which the fetcher health email surfaces; it is NOT visible to
    # that script's own probe, which calls the fetcher directly and never runs
    # this guard.
    # `date` is the ISO YYYY-MM-DD produced by parse_date, so plain string
    # comparison orders it correctly; undated articles are skipped, not fatal.
    # The listing stopped showing what it used to show. 2026-09-06, acadian-asset:
    # its listing defaulted to "Sort By: Relevance" and returned ten 2016-2023
    # pieces; nine were ingested, summarised and published while August's real
    # posts fell off the page. The date_sorted monotonicity check missed it (a
    # page of archive pieces can be internally descending, and the log shows it
    # refusing one run that night and passing the next).
    #
    # What gives it away needs no opt-in: the newest item the listing showed
    # (2026-05-31) was 92 days older than the newest article already stored for
    # that source (2026-08-31). Measured across all 42 sources on 2026-09-21,
    # 41 listings' newest item matched our stored newest EXACTLY and one was 3
    # days newer, so any backwards movement is abnormal; the grace window is
    # wide enough that only something like the incident reaches it.
    listing_dates = sorted((a.get("date") for a in raw_articles if a.get("date")), reverse=True)
    # Compared with what the listing SHOWED for each stored row: a row dated
    # later from its article page (stage 2, de-shaw's year-only "2026" ->
    # 2026-10-08) keeps the listing's value in date_listed. Against `date`, the
    # next listing looked 280 days backwards and every later batch was refused
    # (pre-merge review, 2026-10-10). Only ever more lenient than `date`:
    # refine_dates rows keep the listing's month end (or, for older rows, a
    # first-of-month) there, which a listing showing the same month matches.
    stored_head = max((r.get("date_listed") or r.get("date") or "" for r in (existing_rows or [])
                       if r.get("source_id") == source_id), default="")
    if len(listing_dates) >= LISTING_HEAD_MIN_DATES and stored_head:
        gap = _date_gap_days(listing_dates[0], stored_head)
        if gap > BACKWARDS_GRACE_DAYS:
            log.error("LISTING_WENT_BACKWARDS: %s newest listed article is %s, %d days older than "
                      "the newest stored (%s) -- refusing all %d articles (listing sort order or "
                      "content changed?)", source_id, listing_dates[0], gap, stored_head,
                      len(raw_articles))
            record_quality_metrics(source_id, 0, 0, 0, 0, dry_run=dry_run,
                                   refusal="listing_head_moved_back")
            return []

    if source.get("date_sorted"):
        dates = [a["date"] for a in raw_articles if a.get("date")]
        if any(dates[i] < dates[i + 1] for i in range(len(dates) - 1)):
            log.error(
                "DATE_ORDER_BROKEN: %s declares date_sorted but returned %s -- "
                "refusing all %d articles (listing sort order changed?)",
                source_id, dates, len(raw_articles),
            )
            # Same reason as the except path above: the comment that used to
            # sit here claimed a refusal "shows up as 0 articles", but the
            # return skipped the metric entirely and the health probe calls the
            # fetcher directly, bypassing this guard. Recording it is what
            # makes the refusal visible to anyone at all.
            record_quality_metrics(source_id, 0, 0, 0, 0, dry_run=dry_run)
            return []

    # Required, not source.get(..., ""): an empty default silently DISABLES the
    # host check (`if expected_host and ...` below), so a source that lost the
    # field would keep ingesting articles from any host and look healthy.
    # test_config_consistency.test_every_source_declares_expected_hostname keeps
    # the field present for every source, so reading it directly is safe and a
    # missing one fails loudly instead of failing open. classify_listing_article
    # reads it that way for every article.

    new_articles = []
    mismatch_count = 0
    gated_count = 0
    now = datetime.now(BJT).isoformat()
    for art in raw_articles:
        aid, reason = classify_listing_article(source, art, existing_ids, existing_keys, stored_by_id)
        if reason == HOST_MISMATCH:
            mismatch_count += 1
            continue
        if art.get("gated"):
            gated_count += 1
        if aid is None:
            continue
        new_articles.append({
            "id": aid,
            "source_id": source_id,
            "source_name": source["short_name"],
            "title": art["title"],
            "url": art["url"],
            "date": art.get("date"),
            "date_raw": art.get("date_raw", ""),
            "fetched_at": now,
            "summarized": False,
            **{k: art[k] for k in LISTING_FIELDS_KEPT if art.get(k)},
        })

    # Count what survived the host check, not what the fetcher handed over: a
    # source whose entrypoint drifted to another domain returns a full page of
    # articles that are then all dropped here, and recording the raw count made
    # that read as a healthy fetch while nothing was ingested.
    accepted_count = len(raw_articles) - mismatch_count
    log.info(
        "  %s: %d articles found, %d new",
        source_id,
        accepted_count,
        len(new_articles),
    )

    # Record quality metrics for inspection
    record_quality_metrics(source_id, accepted_count, len(new_articles),
                           gated_count, mismatch_count, dry_run=dry_run)

    if dry_run:
        for a in new_articles:
            log.info("    [NEW] %s — %s", a["date"] or "no date", a["title"])
    return new_articles


def save_articles(articles: list[dict]) -> None:
    """Append new articles to the JSONL data file (see jsonl_store)."""
    jsonl_store.append_rows(DATA_FILE, articles)


def main() -> None:
    parser = argparse.ArgumentParser(description="Hedge Fund Research Fetcher")
    parser.add_argument("--source", help="Fetch only this source ID")
    parser.add_argument("--dry-run", action="store_true", help="Show results without saving")
    parser.add_argument("--list", action="store_true", help="List configured sources")
    args = parser.parse_args()

    config = json.loads(CONFIG_FILE.read_text())
    sources = config["sources"]

    if args.list:
        for s in sources:
            print(f"  {s['id']:20s} {s['method']:12s} {s['name']}")
        return

    existing_ids = load_existing_ids()
    existing_rows = load_existing_rows()
    existing_keys = title_date_keys(
        existing_rows,
        title_only_sources={s["id"] for s in sources if s.get("dedupe_on_title")},
    )
    entrypoints = load_entrypoints()
    all_new: list[dict] = []
    # How many articles each source actually returned this run. Read back from
    # the metrics record_quality_metrics just wrote, which is the only place
    # the accepted count survives fetch_source.
    found_by_source: dict[str, int] = {}

    # Sources whose processing raised. fetch_source catches what the FETCHER
    # raises (a timeout, a 500 -- the site, not us) and returns []; what lands
    # here is malformed data reaching the parse loop or a bug in our own code,
    # so it fails the run and cron alerts the same night.
    broken_sources: list[str] = []

    for i, source in enumerate(sources):
        if args.source and source["id"] != args.source:
            continue
        source_id = source["id"]
        try:
            # Use entrypoint URL if available, fallback to sources.json
            source = dict(source)  # copy to avoid mutating config
            source["url"] = get_source_url(source, entrypoints)

            new = fetch_source(source, existing_ids, dry_run=args.dry_run, existing_keys=existing_keys,
                               existing_rows=existing_rows)
            # Saved per source, not accumulated to the end: a crash or the cron
            # wrapper's timeout kill at source 40 used to discard the 39 that
            # had already worked.
            if new and not args.dry_run:
                save_articles(new)
                log.info("  %s: saved %d new article(s)", source_id, len(new))
            all_new.extend(new)
            existing_ids.update(a["id"] for a in new)

            # Anomalies from what THIS run measured, not from the file: a
            # --dry-run does not write the file, and a failed write is
            # swallowed, so reading it back reports another run's numbers
            # (audit B10).
            source_metrics = run_metrics().get(source_id, {})
            found_by_source[source_id] = source_metrics.get("last_article_count", 0)
            for alert in check_anomalies(source_metrics):
                log.warning("ANOMALY [%s]: %s", source_id, alert)
        except Exception as exc:
            # One source's shape drift must not cost the other 41 their night.
            log.error("SOURCE_BROKEN: %s raised %s: %s -- skipping it, the run continues",
                      source_id, type(exc).__name__, str(exc)[:200])
            broken_sources.append(source_id)
            # Record the zero so the fetcher-health email sees the silence too;
            # without it the source keeps yesterday's count and looks healthy.
            record_quality_metrics(source_id, 0, 0, 0, 0, dry_run=args.dry_run)
            found_by_source[source_id] = 0

        # Rate-limit between sources
        if i < len(sources) - 1:      # `source` is a modified copy by now
            time.sleep(2)

    if all_new and args.dry_run:
        log.info("Dry run: %d new articles found, not saved", len(all_new))
    elif all_new:
        log.info("Saved %d new articles to %s", len(all_new), DATA_FILE)
    else:
        log.info("No new articles found.")

    # Summary
    print(f"\n{'='*60}")
    print(f"Hedge Fund Research Fetch — {datetime.now(BJT).strftime('%Y-%m-%d %H:%M BJT')}")
    print(f"{'='*60}")
    total_found = len(all_new)
    print(f"New articles: {total_found}")
    for a in all_new:
        print(f"  [{a['source_name']:12s}] {a['date'] or 'n/a':10s}  {a['title'][:70]}")
    print()

    # A fleet-wide outage must not exit 0. Until 2026-09-10 every per-source
    # failure was swallowed inside fetch_source, so 42 sources going down
    # produced "No new articles found.", exit 0, and run_pipeline.sh printing
    # "Pipeline complete — all stages OK" with nobody emailed; the only thing
    # that noticed was a different cron job 45 minutes later.
    #
    # The floor is FOUND, not NEW. "0 new" is the normal case -- on 2026-09-06
    # all 40 sources logged ", 0 new" because nothing had been published since
    # the previous run -- so failing on that would alert most nights. No source
    # returning any article at all is what an outage looks like and what a
    # quiet night never does.
    #
    # Skipped for --source (a debug path; one silent source is the fetcher
    # health email's job) and when no metrics were collected, since then we
    # cannot tell an outage from a first run.
    if broken_sources:
        log.error("BROKEN SOURCES: %d source(s) raised while being processed: %s",
                  len(broken_sources), ", ".join(broken_sources))
        return 1

    if not args.source and found_by_source and not any(found_by_source.values()):
        log.error("TOTAL FETCH OUTAGE: all %d sources returned 0 articles",
                  len(found_by_source))
        return 1
    return 0


if __name__ == "__main__":
    # sys.exit, not a bare call: main()'s return value was discarded, so the
    # process exited 0 no matter what it found.
    sys.exit(main() or 0)
