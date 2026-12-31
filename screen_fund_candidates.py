#!/usr/bin/env python3
"""
Candidate Fund Screening — Rule-based page quality checks.

Reads candidates with status="discovered", fetches their research_url,
and applies rule-based checks for public accessibility, login/paywall
detection, and article index detection.

Usage:
  python3 screen_fund_candidates.py
  python3 screen_fund_candidates.py --dry-run
  python3 screen_fund_candidates.py --fund pimco
  python3 screen_fund_candidates.py --fund pimco --dry-run
"""

import argparse
import json
import logging
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from status_util import (clear_block, is_block, page_title, record_block, set_status,
                         waiting_on_mini)

BJT = timezone(timedelta(hours=8))
BASE_DIR = Path(__file__).resolve().parent
CANDIDATES_FILE = BASE_DIR / "config" / "fund_candidates.json"
LOG_FILE = BASE_DIR / "logs" / "screen_fund_candidates.log"

TIMEOUT = 30

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

LOGIN_MARKERS = [
    "log in", "sign in", "register", "subscribe to read",
    "create an account", "forgot password", "sign up",
]

# Date pattern: YYYY-MM-DD or Month DD, YYYY or DD Month YYYY etc.
DATE_PATTERN = re.compile(
    r"\b(?:\d{4}[-/]\d{1,2}[-/]\d{1,2})"
    r"|(?:(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\s+\d{1,2},?\s+\d{4})"
    r"|(?:\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\s+\d{4})\b",
    re.IGNORECASE,
)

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
# Defunct-source (cross-domain redirect) detection
# ---------------------------------------------------------------------------

def _registrable_domain(host: str) -> str:
    """Best-effort registrable domain (last two labels, www stripped).

    Adequate for the .com fund sites we track; a two-part ccTLD (.co.uk) would
    over-truncate, but a cross-brand redirect still differs at this level."""
    host = (host or "").lower().strip().lstrip(".")
    if host.startswith("www."):
        host = host[4:]
    labels = [l for l in host.split(".") if l]
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


def detect_defunct_redirect(original_url: str, final_url: str, history) -> Optional[str]:
    """Return a reason string if a candidate's research_url PERMANENTLY redirects
    to a DIFFERENT registrable domain — the signature of a source that has been
    absorbed or shut down (e.g. angelogordon.com 301→tpg.com after the TPG
    acquisition, 2026-07 discovery let it in as a dead seed). Same-domain
    canonicalisation (www / https / trailing-slash) and temporary (302/307)
    redirects are deliberately NOT flagged, to avoid tripping on login/geo hops."""
    orig = _registrable_domain(urlparse(original_url).hostname or "")
    final = _registrable_domain(urlparse(final_url).hostname or "")
    if not orig or not final or orig == final:
        return None
    permanent = any(getattr(r, "status_code", None) in (301, 308) for r in (history or []))
    if not permanent:
        return None
    return (f"defunct: {orig} permanently redirects to {final} "
            "(source absorbed/shut down)")


# ---------------------------------------------------------------------------
# Core screening logic
# ---------------------------------------------------------------------------

def screen_page(url: str, status_code: int, html: str) -> dict:
    """Screen a candidate research page using rule-based checks.

    Checks:
    1. Public accessibility (HTTP 200 required)
    2. Login/paywall detection (password inputs + login text markers)
    3. Article index detection (multiple article-like items needed)

    Args:
        url: The URL being screened.
        status_code: HTTP status code from fetching the URL.
        html: Raw HTML content of the page.

    Returns:
        Dict with keys: passed (bool), reason (str), signals (dict).
    """
    signals: dict = {
        "status_code": status_code,
        "has_password_input": False,
        "login_marker_count": 0,
        "article_tags": 0,
        "time_tags": 0,
        "date_patterns": 0,
        "h2_tags": 0,
        "article_signals": 0,
    }

    # Check 1: Public accessibility
    if status_code != 200:
        return {
            "passed": False,
            "reason": f"Not publicly accessible (HTTP {status_code})",
            "signals": signals,
        }

    soup = BeautifulSoup(html, "html.parser")

    # Check 2: Login/paywall detection
    password_inputs = soup.find_all("input", attrs={"type": "password"})
    signals["has_password_input"] = len(password_inputs) > 0

    page_text = soup.get_text(separator=" ", strip=True).lower()
    login_marker_count = sum(1 for marker in LOGIN_MARKERS if marker in page_text)
    signals["login_marker_count"] = login_marker_count

    if signals["has_password_input"] or login_marker_count >= 2:
        return {
            "passed": False,
            "reason": "Login/paywall detected",
            "signals": signals,
        }

    # Check 3: Article index detection
    article_tags = len(soup.find_all("article"))
    time_tags = len(soup.find_all("time"))
    date_patterns = len(DATE_PATTERN.findall(page_text))
    h2_tags = len(soup.find_all("h2"))

    signals["article_tags"] = article_tags
    signals["time_tags"] = time_tags
    signals["date_patterns"] = date_patterns
    signals["h2_tags"] = h2_tags

    # Article signals: count of distinct signal types that suggest an index page
    article_signals = sum([
        article_tags >= 2,
        time_tags >= 2,
        date_patterns >= 2,
    ])
    signals["article_signals"] = article_signals

    if article_signals >= 2 or h2_tags >= 3:
        return {
            "passed": True,
            "reason": "Research index detected",
            "signals": signals,
        }

    return {
        "passed": False,
        "reason": "Insufficient article index signals",
        "signals": signals,
    }


# ---------------------------------------------------------------------------
# Data I/O (reuse pattern from discover_fund_sites)
# ---------------------------------------------------------------------------

def load_candidates() -> list[dict]:
    """Load candidate state from fund_candidates.json."""
    return json.loads(CANDIDATES_FILE.read_text(encoding="utf-8"))


def save_candidates(candidates: list[dict]) -> None:
    """Atomically write candidates to fund_candidates.json."""
    import tempfile
    import os

    tmp_fd, tmp_path = tempfile.mkstemp(
        dir=CANDIDATES_FILE.parent,
        prefix=".fund_candidates_tmp_",
        suffix=".json",
    )
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            json.dump(candidates, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp_path, CANDIDATES_FILE)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


# ---------------------------------------------------------------------------
# Screening logic
# ---------------------------------------------------------------------------

def screen_fetched(url: str, status_code: int, html: str, final_url: str, history) -> dict:
    """Judge one fetched research page: the decision both EC2's own fetch and
    a page the Mini brought back go through (DISCOVERY-FALLBACK §4.2).

    `history` holds one item per redirect hop with a `status_code`. A refusal
    (403, 429, a block or challenge page) is reported as `blocked` before any
    other judgement, the cross-domain redirect check included."""
    title = page_title(html)
    if is_block(status_code, title):
        return {"passed": False, "error": None, "defunct": None,
                "blocked": {"http_status": status_code, "title": title, "url": url}}
    result = screen_page(url, status_code, html)
    result["error"] = None
    # A permanent off-domain redirect means the source was absorbed/shut down.
    result["defunct"] = detect_defunct_redirect(url, final_url, history)
    return result


def screen_from_mini(page: dict, html: str) -> dict:
    """screen_fetched() on a page the Mini fetched (CANDIDATE_ASSIST_CONTRACT §2)."""
    from types import SimpleNamespace
    hops = [SimpleNamespace(status_code=h.get("status")) for h in page.get("redirects") or []]
    return screen_fetched(page["url"], page["http_status"], html,
                          page.get("final_url") or page["url"], hops)


def screen_one(candidate: dict) -> dict:
    """Fetch and screen a single candidate's research URL.

    Args:
        candidate: A candidate dict with at least research_url set.

    Returns:
        Dict with screening results from screen_page, plus fetch metadata.
    """
    url = candidate.get("research_url")
    fund_id = candidate["id"]

    if not url:
        return {
            "id": fund_id,
            "passed": False,
            "reason": "No research URL available",
            "signals": {},
            "error": "missing_research_url",
        }

    log.info("Screening %s (%s) ...", candidate["name"], url)

    try:
        with httpx.Client(headers=HEADERS, timeout=TIMEOUT, follow_redirects=True) as client:
            resp = client.get(url)
            status_code = resp.status_code
            html = resp.text
    except Exception as e:
        log.warning("Failed to fetch %s: %s", url, e)
        return {
            "id": fund_id,
            "passed": False,
            "reason": f"Fetch error: {e}",
            "signals": {},
            "error": str(e),
        }

    result = screen_fetched(url, status_code, html, str(resp.url), resp.history)
    result["id"] = fund_id
    return result


def apply_screen(c: dict, result: dict, now: str, *, via: str | None = None) -> bool:
    """Write one screening result into candidate `c`; True if `c` changed.

    via=None is EC2's own fetch: a refusal opens a Mini request and the step
    holds (status unchanged, nothing judged); an answer clears that block.
    via="mini" is a page the Mini fetched: judged the same way, marked in
    screening_signals, and the block stays (EC2 itself is still refused).
    """
    blocked = result.get("blocked")
    if blocked:
        url = blocked["url"]
        if record_block(c, "screen", blocked["http_status"], blocked["title"], url,
                        kind="page", urls=[url], now=now):
            log.warning("%s: screening refused (HTTP %s); waiting for the Mini",
                        c["id"], blocked["http_status"])
            return True
        # Trial or Mini already tried 3 nights: the original rule (not accessible).
        result = {"passed": False, "reason": f"Refused (HTTP {blocked['http_status']})",
                  "signals": {"status_code": blocked["http_status"]}, "error": None,
                  "defunct": None}

    status = (result.get("signals") or {}).get("status_code")
    if (via is None and not blocked and waiting_on_mini(c, "screen")
            and (result.get("error") or not (isinstance(status, int) and 200 <= status < 300))):
        log.warning("%s: screening got no answer (%s) while the Mini's is due; unchanged",
                    c["id"], result.get("error") or f"HTTP {status}")
        return False

    if result.get("error"):
        log.warning("Screening failed for %s: %s", c["id"], result["error"])
        # Record failure so it's visible; auto-retried next run
        set_status(c, "screen_failed")
        c["last_screened_at"] = now
        c["screening_reason"] = result.get("reason", result["error"])
        return True

    if via is None and not blocked:
        clear_block(c, "screen")

    if result.get("defunct"):
        log.warning("Defunct source %s: %s", c["id"], result["defunct"])
        set_status(c, "rejected")
        c["last_screened_at"] = now
        c["is_publicly_accessible"] = False
        c["screening_reason"] = "Rejected — " + result["defunct"]
        return True

    set_status(c, "screened")
    c["is_publicly_accessible"] = result["passed"]
    c["has_article_index"] = result["passed"]
    c["last_screened_at"] = now
    signals = dict(result["signals"])
    if via:
        signals["via"] = via
    c["screening_signals"] = signals
    c["screening_reason"] = result["reason"]
    return True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Candidate Fund Screening — Rule-based page quality checks"
    )
    parser.add_argument("--fund", help="Screen one fund ID only")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print results without updating fund_candidates.json",
    )
    parser.add_argument(
        "--reprocess", action="store_true",
        help="Re-screen already-screened or previously-failed funds",
    )
    args = parser.parse_args()

    candidates = load_candidates()
    updated_count = 0

    allowed_statuses = (
        {"discovered", "screened", "screen_failed"} if args.reprocess
        else {"discovered", "screen_failed"}
    )

    for c in candidates:
        # Filter: only screen candidates with allowed status
        if c["status"] not in allowed_statuses:
            if args.fund and c["id"] == args.fund:
                log.warning("Fund %s has status '%s', not in %s",
                            c["id"], c["status"], allowed_statuses)
            continue

        # Filter by fund ID if specified
        if args.fund and c["id"] != args.fund:
            continue

        result = screen_one(c)
        print(json.dumps(result, indent=2, ensure_ascii=False))

        now = datetime.now(BJT).isoformat()

        if not args.dry_run:
            if apply_screen(c, result, now):
                updated_count += 1
        elif result.get("blocked"):
            log.info("[DRY RUN] Would record a block for %s (HTTP %s)",
                     c["id"], result["blocked"]["http_status"])
        elif result.get("defunct"):
            log.info("[DRY RUN] Would REJECT %s (defunct): %s", c["id"], result["defunct"])
        elif not result.get("error"):
            log.info("[DRY RUN] Would update %s: passed=%s, reason=%s",
                     c["id"], result["passed"], result["reason"])

    if not args.dry_run and updated_count > 0:
        save_candidates(candidates)
        log.info("Saved %d screened candidates", updated_count)


if __name__ == "__main__":
    main()
