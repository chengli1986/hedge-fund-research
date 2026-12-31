#!/usr/bin/env python3
"""Mini 05:10 BJT, task gmia-candidate-assist: open the pages EC2 was refused.

DISCOVERY-FALLBACK.md §4.0 and §4.1③; wire format CANDIDATE_ASSIST_CONTRACT.md §2.
Reads every candidate's `mini_request` of kind page or article_texts from
config/fund_candidates.json (the copy run_task laid in from EC2's snapshot),
opens each URL through gmia_browser_fetch.probe -- a default windowed
Chromium, one navigation, no retry, nothing else touches the network -- and
writes OUT/assist.json plus the raw bodies and article texts under OUT/files/.
The candidate file is only read.

    python3 scripts/candidate_assist.py --out DIR

Runs only with GMIA_RUN_ENV=mini and GMIA_HEADFUL=1 (else exit 2, nothing
written). A snapshot that is not today's (Beijing date of GMIA_SNAPSHOT_ID)
opens nothing: the receipt says stale and carries no requests, so a request
EC2 has since withdrawn is not visited again. A request starts only if its
worst case -- every navigation it may make, one probe timeout and one
full-size file each -- still fits the night's caps; otherwise the night stops
there and that request and the rest are not_run (first again next night).
"""
from __future__ import annotations

import argparse
import functools
import importlib.util
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlsplit

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

import gmia_browser_fetch  # noqa: E402
import status_util as su  # noqa: E402

SCHEMA = 1
MAX_NAVIGATIONS = 30
BUDGET_S = 1500
# Step 0 (12-31) measured research pages of 1.51 and 1.56 MB (Morgan Stanley IM,
# Eaton Vance): a page is sent whole or not at all, so the cap sits well above
# them. The total stays under the receiver's 32 MiB per report.
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 28 * 1024 * 1024
MAX_TEXT_BYTES = 3000 * 4       # _extract_body_from_soup keeps 3000 characters
MAX_FILES = 100                 # assist.json included
MAX_NAV_PAGES = 5
MAX_ARTICLES = 2
MAX_LINKS = 50
MAX_ITEM_HREFS = 2              # an element linking to more places is a menu or a list, not one item
KINDS = ("page", "article_texts")
STAGE_RANK = {"trial": 0, "backfill": 1}        # then the rest, oldest request first
SAFE_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
SNAPSHOT_RE = re.compile(r"\AS(\d{4})(\d{2})(\d{2})-\d{2}\Z")


# ------------------------------------------------------------------ helpers

def _http(url: object) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


def _link(base: str, href: str) -> str | None:
    """`href` resolved against `base`, without its fragment; None unless http(s)."""
    href = (href or "").strip()
    # A backslash or quote never appears raw in a real link (Fairtree, trial manager 2026-11-01).
    if not href or href.startswith("#") or any(ch in href for ch in '\\"'):
        return None
    try:
        url = urldefrag(urljoin(base, href))[0]
    except ValueError:
        return None
    return url if _http(url) else None


def _allowed_domains(candidate: dict, url: str) -> list[str]:
    """The rule discover_candidate_entrypoints.validate_candidate uses."""
    domain = candidate.get("official_domain")
    return [domain] if domain else [urlsplit(url).hostname or ""]


def _html_2xx(page: dict) -> bool:
    status = page["http_status"]
    return (outcome(page) == "answered" and 200 <= status < 300
            and "html" in (page["content_type"] or "text/html").lower())


def worst_case(req: dict) -> int:
    """Navigations -- and so files -- a request may take at most."""
    if req.get("kind") == "article_texts":
        return 1 + MAX_ARTICLES
    return 1 + MAX_NAV_PAGES if req.get("stage") == "entrypoint" else 1


def worst_bytes(req: dict) -> int:
    """Attachment bytes a request may write at most: whole pages, short texts."""
    if req.get("kind") == "article_texts":
        return MAX_FILE_BYTES + MAX_ARTICLES * MAX_TEXT_BYTES
    return worst_case(req) * MAX_FILE_BYTES


def outcome(page: dict) -> str:
    """CANDIDATE_ASSIST_CONTRACT §2, judged on the main document."""
    status = page["http_status"]
    if su.is_block(status, page["block_title"] or page["title"]):
        return "blocked"
    if status is None or status >= 500:
        return "error"
    if page["too_large"]:
        return "too_large"
    return "answered"


@functools.lru_cache(maxsize=1)
def _trial_manager():
    spec = importlib.util.spec_from_file_location("gmia_trial_manager", BASE_DIR / "gmia-trial-manager.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def article_text(body: bytes, content_type: str | None) -> str | None:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(su.decode_html(body, content_type), "html.parser")
    return _trial_manager()._extract_body_from_soup(soup)


# ------------------------------------------------------------------ dated links

def _holds_many_links(node, base: str) -> bool:
    seen: set[str] = set()
    for x in node.descendants:
        if getattr(x, "name", None) == "a" and x.get("href"):
            url = _link(base, x["href"])
            if url:
                seen.add(url.rstrip("/"))
                if len(seen) > MAX_ITEM_HREFS:
                    return True
    return False


def _date_near(a, base: str, pattern: re.Pattern) -> str:
    """The date in the link's own text, else in the nearest enclosing element
    that is still one item: climbing stops at an element that links to more
    than MAX_ITEM_HREFS places (a menu, or the list itself), so a menu link
    never takes a date from the cards around it."""
    node = a
    while node is not None and node.name not in ("body", "html", "[document]"):
        if node is not a and _holds_many_links(node, base):
            return ""
        m = pattern.search(node.get_text(" ", strip=True))
        if m:
            return " ".join(m.group(0).split())
        node = node.parent
    return ""


def dated_links(html: str, base: str, allowed: list[str], skip: set[str]) -> list[dict]:
    """Same-site links on an index page that carry a date, in page order, deduplicated."""
    from bs4 import BeautifulSoup
    from entrypoint_scorer import score_domain
    from screen_fund_candidates import DATE_PATTERN

    found: dict[str, dict] = {}
    for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        url = _link(base, a["href"])
        if url is None or url.rstrip("/") in skip or score_domain(url, allowed) == 0.0:
            continue
        e = found.setdefault(url.rstrip("/"), {"url": url, "title": "", "date": ""})
        e["title"] = e["title"] or (a.get("aria-label") or a.get_text(" ", strip=True))[:200]
        e["date"] = e["date"] or _date_near(a, base, DATE_PATTERN)
    return [e for e in found.values() if e["date"]][:MAX_LINKS]


# ------------------------------------------------------------------ the night

class Night:
    """Counters, caps and the one-probe-per-URL table of one run."""

    def __init__(self, out: Path, clock):
        self.out, self.clock, self.t0 = out, clock, clock()
        self.navigations, self.files, self.bytes = 0, 1, 0      # assist.json is a file too
        self.seen: dict[str, dict] = {}

    def room(self, req: dict) -> str | None:
        """The cap this request's worst case would break, or None."""
        n = worst_case(req)
        if self.navigations + n > MAX_NAVIGATIONS:
            return "navigations"
        if self.clock() - self.t0 + n * gmia_browser_fetch.FETCH_TIMEOUT_S > BUDGET_S:
            return "budget"
        if self.files + n > MAX_FILES or self.bytes + worst_bytes(req) > MAX_TOTAL_BYTES:
            return "attachments"
        return None

    def visit(self, url: str) -> dict:
        """The night's one probe of `url`: {"res": probe()'s dict or None, "error"}."""
        key = urldefrag(url)[0]
        if key not in self.seen:
            self.navigations += 1
            try:
                self.seen[key] = {"res": gmia_browser_fetch.probe(url), "error": None}
            except Exception as exc:
                self.seen[key] = {"res": None, "error": f"{type(exc).__name__}: {exc}"[:300]}
        return self.seen[key]

    def write(self, rel: str, data: bytes) -> str | None:
        """Write an attachment as is; None when it is over MAX_FILE_BYTES (not cut)."""
        if len(data) > MAX_FILE_BYTES:
            return None
        p = self.out / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        self.files += 1
        self.bytes += len(data)
        return rel

    def page(self, url: str, role: str, cid: str, n: int) -> tuple[dict, dict]:
        """(PAGE record, visit) for `url`; the body is written once a night."""
        v = self.visit(url)
        res = v["res"] or {}
        body = res.get("body")
        if body is not None and "file" not in v:
            v["file"] = self.write(f"files/{cid}/p{n}.html", body)
        rec = {"url": url, "role": role, "final_url": res.get("final_url"),
               "http_status": res.get("http_status"), "content_type": res.get("content_type"),
               "title": res.get("title") or "", "block_title": res.get("block_title") or "",
               "redirects": res.get("redirects") or [], "body_file": v.get("file"),
               "bytes": len(body) if body is not None else 0,
               "too_large": body is not None and len(body) > MAX_FILE_BYTES, "error": v["error"]}
        return rec, v

    def article(self, link: dict, cid: str, n: int) -> dict:
        v = self.visit(link["url"])
        res = v["res"] or {}
        status = res.get("http_status")
        rec = {"url": link["url"], "title": link["title"], "date": link["date"],
               "http_status": status, "block_title": res.get("block_title") or "",
               "text_file": None, "chars": 0, "too_large": False, "error": v["error"]}
        if status is None or not 200 <= status < 300 \
                or su.is_block(status, rec["block_title"] or res.get("title") or ""):
            return rec
        ctype = res.get("content_type")
        if "html" not in (ctype or "text/html").lower():
            rec["error"] = f"not HTML ({ctype})"
            return rec
        text = article_text(res["body"], ctype)
        if text:
            rec["chars"] = len(text)
            rec["text_file"] = self.write(f"files/{cid}/a{n}.txt", text.encode("utf-8"))
            rec["too_large"] = rec["text_file"] is None
        return rec


def run_page(night: Night, c: dict, req: dict) -> dict:
    url, cid = req["urls"][0], c["id"]
    main, v = night.page(url, "main", cid, 0)
    pages = [main]
    if req.get("stage") == "entrypoint" and _html_2xx(main):
        from discover_entrypoints import extract_nav_links
        html = su.decode_html(v["res"]["body"], main["content_type"])
        links = [link["url"] for link in extract_nav_links(html, url, _allowed_domains(c, url))
                 if link["url"].rstrip("/") != url.rstrip("/") and _http(link["url"])]
        for n, link in enumerate(links[:MAX_NAV_PAGES], 1):
            pages.append(night.page(link, "nav", cid, n)[0])
            if outcome(pages[-1]) == "blocked":
                break                   # the site refuses: no more requests to it tonight
    return {"outcome": outcome(main), "pages": pages}


def run_article_texts(night: Night, c: dict, req: dict) -> dict:
    url, cid = req["urls"][0], c["id"]
    index, v = night.page(url, "main", cid, 0)
    links: list[dict] = []
    articles: list[dict] = []
    if _html_2xx(index):
        base = index["final_url"] or url
        html = su.decode_html(v["res"]["body"], index["content_type"])
        links = dated_links(html, base, _allowed_domains(c, url), {url.rstrip("/"), base.rstrip("/")})
        for n, link in enumerate(links[:MAX_ARTICLES]):
            articles.append(night.article(link, cid, n))
            res = night.seen[urldefrag(link["url"])[0]]["res"] or {}
            if su.is_block(res.get("http_status"), res.get("block_title") or res.get("title") or ""):
                break                   # the site refuses: no more requests to it tonight
    return {"outcome": outcome(index), "index": index, "links": links, "articles": articles}


def pending(candidates: list) -> list[tuple[dict, dict]]:
    """(candidate, mini_request) of this period's kinds, in the night's order."""
    out = [(c, r) for c in candidates if isinstance(c, dict)
           for r in [su.pending_request(c)]
           # A request with a result waits for EC2's agent: never opened again.
           if r and r.get("kind") in KINDS and not r.get("result")]
    out.sort(key=lambda cr: (STAGE_RANK.get(cr[1].get("stage"), 2), str(cr[1].get("requested_at") or "")))
    return out


def run_night(candidates: list, out: Path, clock) -> dict:
    night = Night(out, clock)
    stopped = None
    results = []
    for c, req in pending(candidates):
        kind = req["kind"]
        entry = {"candidate_id": c.get("id"), "request_id": req.get("id"), "kind": kind,
                 "stage": req.get("stage"), "outcome": "not_run"}
        entry.update({"pages": []} if kind == "page" else {"index": None, "links": [], "articles": []})
        results.append(entry)
        stopped = stopped or night.room(req)
        if stopped:
            continue
        urls = req.get("urls")
        if not SAFE_ID.match(str(c.get("id"))) or not isinstance(urls, list) or not urls \
                or not _http(urls[0]):
            entry.update(outcome="error", error="malformed request (candidate id or urls)")
        else:
            try:
                entry.update((run_page if kind == "page" else run_article_texts)(night, c, req))
            except Exception as exc:  # noqa: BLE001 -- one bad page must not end the night
                entry.update(outcome="error", error=f"{type(exc).__name__}: {exc}"[:300])
        print(f"{entry['candidate_id']} ({entry['stage']}, {kind}): {entry['outcome']}", flush=True)
    return {"navigations": night.navigations, "stopped": stopped, "requests": results}


def load_candidates(path: Path = Path("config") / "fund_candidates.json") -> list:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("candidates", []) if isinstance(data, dict) else data


def main(argv: list[str] | None = None, *, clock=time.monotonic, now=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", required=True, type=Path, help="writes OUT/assist.json and OUT/files/")
    args = ap.parse_args(argv)
    if os.environ.get("GMIA_RUN_ENV") != "mini" or os.environ.get("GMIA_HEADFUL") != "1":
        print("refusing: candidate assist runs only on the Mini (GMIA_RUN_ENV=mini, GMIA_HEADFUL=1)",
              file=sys.stderr)
        return 2
    now = now or (lambda: datetime.now(su.BJT))
    started = now().astimezone(su.BJT)
    today = started.date().isoformat()
    sid = os.environ.get("GMIA_SNAPSHOT_ID") or ""
    m = SNAPSHOT_RE.match(sid)
    stale = not m or "-".join(m.groups()) != today
    args.out.mkdir(parents=True, exist_ok=True)
    if stale:
        print(f"snapshot {sid or '(none)'} is not today's ({today}): nothing opened", flush=True)
        night = {"navigations": 0, "stopped": None, "requests": []}
    else:
        night = run_night(load_candidates(), args.out, clock)
    su.write_json_atomic(args.out / "assist.json", {
        "schema": SCHEMA, "snapshot_id": sid or None, "assist_date": today, "stale": stale,
        "started_at": started.isoformat(timespec="seconds"),
        "finished_at": now().astimezone(su.BJT).isoformat(timespec="seconds"),
        "navigations": night["navigations"], "max_navigations": MAX_NAVIGATIONS,
        "budget_s": BUDGET_S, "stopped": night["stopped"], "requests": night["requests"]})
    print(f"{len(night['requests'])} request(s), {night['navigations']} navigation(s), "
          f"stopped: {night['stopped']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
