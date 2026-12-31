#!/usr/bin/env python3
"""
Candidate Fund Entrypoint Discovery — Score research pages for new fund candidates.

Reads candidates with status="screened" from fund_candidates.json, fetches their
research_url, scores pages using entrypoint_scorer, checks nav links for additional
entrypoints, and writes top-scoring pages to config/candidate_entrypoints.json.

Never writes to the production entrypoints.json.

Usage:
  python3 discover_candidate_entrypoints.py
  python3 discover_candidate_entrypoints.py --dry-run
  python3 discover_candidate_entrypoints.py --fund pimco
  python3 discover_candidate_entrypoints.py --fund pimco --dry-run
"""

import argparse
import json
import logging
import os
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse

import httpx

from entrypoint_scorer import (
    load_weights,
    score_domain,
    score_path,
    score_structure,
    score_gate,
    score_final_with_weights,
)
from discover_entrypoints import extract_nav_links
from status_util import (clear_block, is_block, page_title, record_block, set_status,
                         waiting_on_mini)

BJT = timezone(timedelta(hours=8))
BASE_DIR = Path(__file__).resolve().parent
CANDIDATES_FILE = BASE_DIR / "config" / "fund_candidates.json"
CANDIDATE_EP_FILE = BASE_DIR / "config" / "candidate_entrypoints.json"
WEIGHTS_FILE = BASE_DIR / "config" / "scorer_weights.json"
LOG_FILE = BASE_DIR / "logs" / "discover_candidate_entrypoints.log"

MAX_ENTRYPOINTS = 3
SCORE_THRESHOLD = 0.5
TIMEOUT = 30
MAX_NAV_LINKS = 10

# When httpx returns a shell page (mostly chrome / no real content), the path-
# and structure-based score will assign a low fit_score, which in turn becomes
# a misleading "LOW quality" signal — the page isn't low-quality, we just can't
# see it. Detect this case and short-circuit to needs_playwright so
# fetcher-synthesis (Playwright-based) prioritises the candidate without the
# discovery-pass penalty propagating downstream.
#
# Threshold tuned from real-world incidents on 2026-05-07:
#   franklin-templeton: httpx 2367 chars shell, Playwright 672K w/ 23 articles
#   pinebridge:        httpx returns body but no article links (JS-only index)
SHELL_HTML_THRESHOLD = 5000  # chars
MIN_NAV_LINKS_FOR_REAL_INDEX = 1  # 0 nav links == nothing to crawl == JS-rendered

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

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
# Scoring helpers (pure, no I/O)
# ---------------------------------------------------------------------------

def score_candidate_page(
    url: str,
    html: str,
    allowed_domains: list[str],
    weights: dict | None = None,
) -> dict:
    """Score a single candidate page using entrypoint_scorer functions.

    Args:
        url: The page URL.
        html: Raw HTML content of the page.
        allowed_domains: Domains to score against.
        weights: Scorer weights dict. Uses defaults if None.

    Returns:
        Dict with url, component scores, and final_score.
    """
    if weights is None:
        weights = load_weights(str(WEIGHTS_FILE))

    d = score_domain(url, allowed_domains)
    p = score_path(url)
    s = score_structure(html)
    g = score_gate(html)
    final = score_final_with_weights(d, p, s, g, weights)

    return {
        "url": url,
        "domain_score": round(d, 4),
        "path_score": round(p, 4),
        "structure_score": round(s, 4),
        "gate_penalty": round(g, 4),
        "final_score": round(final, 4),
    }


def pick_top_entrypoints(scored_pages: list[dict]) -> list[dict]:
    """Select top entrypoints from scored pages.

    Filters by SCORE_THRESHOLD, sorts descending, keeps top MAX_ENTRYPOINTS.
    First entry gets active=True, rest get active=False.

    Args:
        scored_pages: List of dicts with at least 'url' and 'final_score'.

    Returns:
        List of entrypoint dicts with 'active' flag set.
    """
    above = [p for p in scored_pages if p["final_score"] >= SCORE_THRESHOLD]
    above.sort(key=lambda x: x["final_score"], reverse=True)
    top = above[:MAX_ENTRYPOINTS]

    result = []
    for i, page in enumerate(top):
        entry = {
            "url": page["url"],
            "final_score": page["final_score"],
            "domain_score": page.get("domain_score"),
            "path_score": page.get("path_score"),
            "structure_score": page.get("structure_score"),
            "gate_penalty": page.get("gate_penalty"),
            "active": i == 0,
        }
        result.append(entry)
    return result


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------

def fetch_page(url: str) -> str | None:
    """Fetch a URL and return HTML, or None on error."""
    try:
        with httpx.Client(headers=HEADERS, timeout=TIMEOUT, follow_redirects=True) as client:
            resp = client.get(url)
            resp.raise_for_status()
            return resp.text
    except Exception as e:
        log.warning("fetch_page(%s) failed: %s", url, e)
        return None


def fetch_page_status(url: str) -> tuple[int | None, str | None, str]:
    """(status, html, title) of the research page. html follows fetch_page()'s
    rule (only for a 2xx answer); status and title are kept so a refusal can
    be told apart from a timeout (DISCOVERY-FALLBACK §4.2). status is None
    when no answer came at all."""
    try:
        with httpx.Client(headers=HEADERS, timeout=TIMEOUT, follow_redirects=True) as client:
            resp = client.get(url)
    except Exception as e:
        log.warning("fetch_page_status(%s) failed: %s", url, e)
        return None, None, ""
    title = page_title(resp.text)
    return resp.status_code, (resp.text if resp.is_success else None), title


# ---------------------------------------------------------------------------
# Data I/O
# ---------------------------------------------------------------------------

def load_candidates() -> list[dict]:
    """Load candidate state from fund_candidates.json."""
    return json.loads(CANDIDATES_FILE.read_text(encoding="utf-8"))


def save_candidates(candidates: list[dict]) -> None:
    """Atomically write candidates to fund_candidates.json."""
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


def load_candidate_entrypoints() -> dict:
    """Load candidate entrypoints state."""
    if CANDIDATE_EP_FILE.exists():
        try:
            return json.loads(CANDIDATE_EP_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"version": 1, "sources": {}}


def save_candidate_entrypoints(data: dict) -> None:
    """Atomically write candidate entrypoints."""
    tmp_fd, tmp_path = tempfile.mkstemp(
        dir=CANDIDATE_EP_FILE.parent,
        prefix=".candidate_ep_tmp_",
        suffix=".json",
    )
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp_path, CANDIDATE_EP_FILE)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


# ---------------------------------------------------------------------------
# Main validation logic
# ---------------------------------------------------------------------------

def validate_candidate(candidate: dict, weights: dict, dry_run: bool = False, *,
                       fetch=None, on_block=None) -> dict:
    """Validate a single screened candidate by scoring its entrypoints.

    Steps:
    1. Fetch research_url and score it.
    2. Extract nav links from the research page, fetch up to MAX_NAV_LINKS.
    3. Score all fetched pages.
    4. Pick top entrypoints (>= threshold).
    5. Return results.

    Args:
        candidate: A candidate dict with research_url and official_domain.
        weights: Scorer weights dict.
        dry_run: If True, don't persist anything.

        fetch: Pages someone else fetched (the Mini): url -> html or None. When
            given, nothing is fetched here and refusals are not looked for.
        on_block: Called with {"http_status", "title", "url"} when EC2's own
            request for the research page is refused; returning True holds
            the step (the result is {"error": "blocked"}).

    Returns:
        Dict with entrypoints, fit_score, and metadata.
    """
    fund_id = candidate["id"]
    research_url = candidate.get("research_url")
    domain = candidate.get("official_domain")

    if not research_url:
        log.warning("Candidate %s has no research_url, skipping", fund_id)
        return {"id": fund_id, "entrypoints": [], "fit_score": 0.0, "error": "no_research_url"}

    allowed_domains = [domain] if domain else [urlparse(research_url).hostname or ""]

    log.info("Validating %s (%s) ...", candidate["name"], research_url)

    # Step 1: Fetch and score the main research page
    scored_pages: list[dict] = []
    if fetch is None:
        get = fetch_page
        status, main_html, title = fetch_page_status(research_url)
        if is_block(status, title):
            blocked = {"http_status": status, "title": title, "url": research_url}
            if on_block and on_block(blocked):
                log.warning("  %s: research page refused (HTTP %s); waiting for the Mini",
                            fund_id, status)
                return {"id": fund_id, "entrypoints": [], "fit_score": 0.0,
                        "error": "blocked", "blocked": blocked}
        elif main_html is None and waiting_on_mini(candidate, "entrypoint"):
            # Timeout / 5xx while the Mini's answer is due: change nothing
            # (no homepage crawl either); only a 2xx answer ends the wait.
            log.warning("  %s: research page gave no answer (HTTP %s) while the Mini's is due",
                        fund_id, status)
            return {"id": fund_id, "entrypoints": [], "fit_score": 0.0,
                    "error": "waiting_for_mini"}
    else:
        get = fetch
        main_html = get(research_url)
    main_answered = main_html is not None

    # Shell-HTML detection: httpx returned 200 OK but body is too small or has no
    # navigable links → page renders client-side. Skip scoring (which would emit
    # a LOW quality signal) and route directly to needs_playwright.
    if main_html and len(main_html) < SHELL_HTML_THRESHOLD:
        log.warning("  %s: httpx body %d chars (< %d threshold) — shell HTML, "
                    "needs_playwright", fund_id, len(main_html), SHELL_HTML_THRESHOLD)
        return {"id": fund_id, "entrypoints": [], "fit_score": 0.0,
                "needs_playwright": True, "error": "shell_html", "main_answered": True,
                "shell_size": len(main_html), "all_scored": []}

    if main_html:
        main_scored = score_candidate_page(research_url, main_html, allowed_domains, weights)
        scored_pages.append(main_scored)
        log.info("  Main page score: %.3f", main_scored["final_score"])

        # Step 2: Extract and score nav links
        nav_links = extract_nav_links(main_html, research_url, allowed_domains)
        log.info("  Found %d nav links, checking up to %d", len(nav_links), MAX_NAV_LINKS)

        # If httpx pulls a non-shell body but there are no article links to crawl,
        # it's likely a JS-rendered index. Same routing as shell HTML.
        if len(nav_links) < MIN_NAV_LINKS_FOR_REAL_INDEX:
            log.warning("  %s: httpx body %d chars but 0 nav links — JS-rendered "
                        "index, needs_playwright", fund_id, len(main_html))
            return {"id": fund_id, "entrypoints": [], "fit_score": 0.0,
                    "needs_playwright": True, "error": "no_nav_links", "main_answered": True,
                    "shell_size": len(main_html), "all_scored": scored_pages}

        for link in nav_links[:MAX_NAV_LINKS]:
            link_url = link["url"]
            # Skip if same as main research URL
            if link_url.rstrip("/") == research_url.rstrip("/"):
                continue
            link_html = get(link_url)
            if link_html:
                link_scored = score_candidate_page(link_url, link_html, allowed_domains, weights)
                scored_pages.append(link_scored)
    else:
        log.warning("  Could not fetch main research page for %s", fund_id)

    # Step 2b: Also crawl homepage nav links for negative examples (careers/about/etc.)
    homepage_url = candidate.get("homepage_url") or ""
    if homepage_url and homepage_url.rstrip("/") != research_url.rstrip("/"):
        home_html = get(homepage_url)
        if home_html:
            home_nav_links = extract_nav_links(home_html, homepage_url, allowed_domains)
            seen_urls = {p["url"].rstrip("/") for p in scored_pages}
            for link in home_nav_links[:MAX_NAV_LINKS]:
                link_url = link["url"]
                if link_url.rstrip("/") in seen_urls:
                    continue
                link_html = get(link_url)
                if link_html:
                    link_scored = score_candidate_page(link_url, link_html, allowed_domains, weights)
                    scored_pages.append(link_scored)
                    seen_urls.add(link_url.rstrip("/"))
            log.info("  Homepage crawl added %d extra pages for %s",
                     len(scored_pages) - len(seen_urls) + len(home_nav_links[:MAX_NAV_LINKS]),
                     fund_id)

    # Step 3: Pick top entrypoints
    top = pick_top_entrypoints(scored_pages)
    fit_score = top[0]["final_score"] if top else 0.0

    log.info("  %s: %d entrypoints above threshold (fit_score=%.3f)",
             fund_id, len(top), fit_score)

    return {
        "id": fund_id,
        "entrypoints": top,
        "fit_score": round(fit_score, 4),
        "all_scored": scored_pages,
        "error": None,
        "main_answered": main_answered,
    }


def apply_validation(c: dict, result: dict, ep_data: dict, now: str, *,
                     via: str | None = None) -> bool:
    """Write one validate_candidate() result into candidate `c` and `ep_data`;
    True if anything changed.

    via=None is EC2's own fetch: an answered research page clears an
    entrypoint block. via="mini" is the Mini's pages: written the same way,
    marked validation_via, and the block stays (EC2 itself is still refused).
    """
    if result.get("error") == "blocked":
        return True                       # the block record changed
    # A needs_playwright result also carries error="shell_html"/"no_nav_links"
    # (for the log); it is a routing outcome, handled below, not a failure.
    if result.get("error") and not result.get("needs_playwright"):
        log.warning("Skipping %s due to error: %s", c["id"], result["error"])
        return False
    if via is None and result.get("main_answered"):
        clear_block(c, "entrypoint")
    elif via:
        c["validation_via"] = via
    # Shell-HTML / JS-only page detected during scoring: route to fetcher-
    # synthesis without writing a misleading LOW-quality fit_score. The
    # candidate hasn't been "evaluated" — it just couldn't be evaluated by
    # httpx. Don't pollute its quality signal with that fact.
    if result.get("needs_playwright"):
        if c["status"] != "visitable":
            set_status(c, "inaccessible")
        c["needs_playwright"] = True
        c["last_validated_at"] = now
        # Note in candidate.notes for the human reading the queue
        c["notes"] = (c.get("notes") or "") + (
            f"\n[{now[:10]}] httpx shell ({result.get('shell_size', '?')} chars / "
            f"{result.get('error', '?')}); routed to fetcher-synthesis."
        )[-500:]  # cap notes growth
        return True

    # Only mark validated when at least one entrypoint was found.
    # If scored_pages came back empty (main page fetch failed), keep
    # status as "screened" so the fund is retried on the next run.
    if not result["entrypoints"]:
        log.warning("%s: no entrypoints found (fetch failed?), keeping status=%s",
                    c["id"], c["status"])
        return True

    # Update candidate state — distinguish accessible vs inaccessible
    # Never downgrade a manually-confirmed validated candidate
    if c["status"] != "visitable":
        set_status(c, "visitable" if c.get("is_publicly_accessible") else "inaccessible")
    c["fit_score"] = result["fit_score"]
    c["last_validated_at"] = now
    # Clear stale needs_playwright flag if a previous run set it
    c.pop("needs_playwright", None)

    # Write to candidate_entrypoints.json (NEVER production)
    if result["entrypoints"]:
        rejected = [
            {
                "url": p["url"],
                "final_score": p["final_score"],
                "domain_score": p.get("domain_score"),
                "path_score": p.get("path_score"),
                "structure_score": p.get("structure_score"),
                "gate_penalty": p.get("gate_penalty"),
                "label": "bad",
            }
            for p in result.get("all_scored", [])
            if p["final_score"] < SCORE_THRESHOLD
        ]
        ep_data["sources"][c["id"]] = {
            "last_discovered_at": now,
            "discovered_by": "discover_candidate_entrypoints",
            "entrypoints": [
                {
                    "url": ep["url"],
                    "final_score": ep["final_score"],
                    "domain_score": ep.get("domain_score"),
                    "path_score": ep.get("path_score"),
                    "structure_score": ep.get("structure_score"),
                    "gate_penalty": ep.get("gate_penalty"),
                    "active": ep["active"],
                }
                for ep in result["entrypoints"]
            ],
            "rejected_pages": rejected,
        }

    return True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Candidate Fund Entrypoint Discovery — Score research pages"
    )
    parser.add_argument("--fund", help="Validate one fund ID only")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print results without updating state files",
    )
    parser.add_argument(
        "--reprocess", action="store_true",
        help="Re-run validation for already-validated funds (refreshes component scores)",
    )
    args = parser.parse_args()

    weights = load_weights(str(WEIGHTS_FILE))
    candidates = load_candidates()
    ep_data = load_candidate_entrypoints()
    updated_count = 0

    allowed_statuses = {"screened", "inaccessible"} if args.reprocess else {"screened"}

    for c in candidates:
        # Filter: only process candidates with allowed status
        if c["status"] not in allowed_statuses:
            if args.fund and c["id"] == args.fund:
                log.warning("Fund %s has status '%s', not in %s", c["id"], c["status"], allowed_statuses)
            continue

        # Filter by fund ID if specified
        if args.fund and c["id"] != args.fund:
            continue

        on_block = None if args.dry_run else (
            lambda b, c=c: record_block(c, "entrypoint", b["http_status"], b["title"], b["url"],
                                        kind="page", urls=[b["url"]]))
        result = validate_candidate(c, weights, dry_run=args.dry_run, on_block=on_block)
        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))

        now = datetime.now(BJT).isoformat()

        if not args.dry_run:
            if apply_validation(c, result, ep_data, now):
                updated_count += 1
        else:
            log.info("[DRY RUN] Would validate %s: fit_score=%.3f, entrypoints=%d",
                     c["id"], result["fit_score"], len(result["entrypoints"]))

    if not args.dry_run and updated_count > 0:
        save_candidates(candidates)
        save_candidate_entrypoints(ep_data)
        log.info("Saved %d validated candidates", updated_count)


if __name__ == "__main__":
    main()
