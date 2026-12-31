#!/usr/bin/env python3
"""Plain GETs to a few sites, fetched by a default-config Chromium (TASKBOOK §4.12, T18).

On the Mini (GMIA_COMPLIANT=1 and GMIA_HEADFUL=1) the request guard in
gmia_compliance sends a GET to a LISTED site here instead of over plain
requests. Compliance mode drops the hard-coded Chrome user agent, so requests
announces itself as `python-requests/2.x`, and these sites' bot protection
refuses exactly that name -- from EC2 and the Mini alike (12-22). Rothschild
serves a Cloudflare challenge that only a browser with a window passes.

Each fetch is its own child process: it opens a default Chromium (a window
under GMIA_HEADFUL=1), navigates once, waits for a challenge to clear on its
own, and writes the main document's status, headers, final URL and raw bytes
to a temporary directory. The parent wraps them in a real requests.Response,
so the parsers do not change. The parent never starts Playwright itself (no
nesting with a Playwright source or across Stage 1b's threads), and on a
timeout it kills the child's whole process tree -- Chromium included, which
Playwright starts in a process group of its own.

probe() runs the same child for the Mini's candidate assist and hands back
block pages and the redirect chain instead of raising (DISCOVERY-FALLBACK.md
§4.1③).

The user's floor holds: no user agent, viewport, headers, init script,
cookies or stored session are set; a challenge is only waited for, never
clicked or solved; one navigation per call, no reload, no retry.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# The sites whose plain requests are refused (12-22 measurement, TASKBOOK §4.12).
# A host matches itself and its subdomains. Changing this list needs the user.
BROWSER_HOSTS = (
    "rothschildandco.com",
    "arielinvestments.com",
    "cambridgeassociates.com",
    "doubleline.com",
    "madisoninvestments.com",
    "partners-cap.com",
    "partnersgroup.com",
    # 12-27: refused to plain requests (MetLife from BJT 12-26, ARK article pages
    # throughout); a default windowed Chromium got 200 (user-approved probe).
    "metlife.com",
    "ark-invest.com",
)

FETCH_TIMEOUT_S = 60          # whole fetch: browser start, navigation, challenge, body
CHALLENGE_WAIT_S = 20         # how long a challenge page may take to clear itself
_CHALLENGE_TITLES = ("just a moment", "checking your browser", "please wait")
# Pages that refuse rather than wait: not waited for, but never handed on as content.
_BLOCK_TITLES = _CHALLENGE_TITLES + ("access denied", "attention required")


def listed(url: str) -> bool:
    from urllib.parse import urlsplit
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == h or host.endswith("." + h) for h in BROWSER_HOSTS)


# ------------------------------------------------------------------ parent side

def build_response(meta: dict, body: bytes, request_url: str):
    """A real requests.Response from what the child saw."""
    import requests
    from requests.structures import CaseInsensitiveDict
    from requests.utils import get_encoding_from_headers

    r = requests.Response()
    r.status_code = int(meta["status"])
    r.headers = CaseInsensitiveDict()
    for name, value in meta.get("headers", []):
        r.headers[name] = value if name not in r.headers else f"{r.headers[name]}, {value}"
    r._content = body
    r._content_consumed = True
    r.url = meta.get("url") or request_url
    r.reason = meta.get("reason") or ""
    r.encoding = get_encoding_from_headers(r.headers)
    r.request = requests.Request("GET", request_url).prepare()
    return r


def _descendants(root: int) -> list[int]:
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True,
                             timeout=10).stdout
    except Exception:
        return []
    children: dict[int, list[int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, todo = [], [root]
    while todo:
        for c in children.get(todo.pop(), []):
            found.append(c)
            todo.append(c)
    return found


def kill_tree(pid: int) -> None:
    """Kill `pid`, everything under it, and each of their process groups."""
    victims = [pid] + _descendants(pid)     # read the tree before anyone is reparented
    own = os.getpgrp()
    groups = set()
    for v in victims:
        try:
            groups.add(os.getpgid(v))
        except (ProcessLookupError, PermissionError):
            pass
    for g in groups - {own}:
        try:
            os.killpg(g, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    for v in victims:
        try:
            os.kill(v, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def fetch(url: str, timeout: float = FETCH_TIMEOUT_S, *, _child_cmd: list[str] | None = None):
    """GET `url` through a default Chromium in a child process; a requests.Response.

    Raises requests.exceptions.Timeout past `timeout` seconds (the child's
    whole process tree is killed) and requests.exceptions.ConnectionError
    when the child fails.
    """
    import requests

    meta, body = _run_child(url, timeout, _child_cmd)
    if meta.get("block") and int(meta["status"]) < 400:
        # An uncleared challenge or a denial page answered 200: a failed
        # fetch, not an empty listing for the parser (T18-02).
        raise requests.exceptions.ConnectionError(
            f"browser fetch of {url}: block page {meta['block']!r} (HTTP {meta['status']})")
    return build_response(meta, body, url)


def probe(url: str, timeout: float = FETCH_TIMEOUT_S, *,
          _child_cmd: list[str] | None = None) -> dict:
    """What one navigation to `url` got, for the Mini's candidate assist
    (DISCOVERY-FALLBACK.md §4.1③): the main document's raw bytes, status,
    final URL, Content-Type, <title> and redirect chain (oldest first).

    The same child and floor as fetch(), but a block page comes back with
    `block_title` set instead of raising. Timeouts and child failures raise
    as in fetch().
    """
    import status_util

    meta, body = _run_child(url, timeout, _child_cmd)
    r = build_response(meta, body, url)
    return {"http_status": r.status_code, "final_url": r.url,
            "content_type": r.headers.get("Content-Type"), "title": status_util.page_title(body),
            "block_title": meta.get("block") or "", "redirects": meta.get("redirects") or [],
            "body": body}


def _run_child(url: str, timeout: float, child_cmd: list[str] | None) -> tuple[dict, bytes]:
    """(meta, body) of one navigation in a child process. A test's stand-in
    child (`child_cmd`) gets the output directory as its last argument."""
    import requests

    with tempfile.TemporaryDirectory(prefix="gmia-browser-") as d:
        cmd = [*child_cmd, d] if child_cmd else [
            sys.executable, str(Path(__file__).resolve()), "--child", url, d,
            str(max(5.0, timeout - 5.0)), str(CHALLENGE_WAIT_S)]
        errp = Path(d) / "stderr.txt"
        with open(errp, "wb") as err:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=err, start_new_session=True,
                                 cwd=str(Path(__file__).resolve().parent))
            try:
                rc = p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                kill_tree(p.pid)
                p.wait()
                raise requests.exceptions.Timeout(f"browser fetch of {url} took over {timeout:.0f}s")
        meta_p, body_p = Path(d) / "meta.json", Path(d) / "body.bin"
        if rc != 0 or not meta_p.exists() or not body_p.exists():
            tail = errp.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-3:]
            raise requests.exceptions.ConnectionError(
                f"browser fetch of {url} failed (exit {rc}): {' | '.join(tail)[:300]}")
        return json.loads(meta_p.read_text(encoding="utf-8")), body_p.read_bytes()


# ------------------------------------------------------------------ child side

def _pair(responses: list, download_url: str):
    """The main-frame response that delivered the downloaded file, or None.

    Chromium reports the file's own response after any redirect hops; the
    file is never given a 302's (or invented) status and headers."""
    for resp in reversed(responses):
        if resp.url == download_url:
            return resp
    return None


def _final_document(responses: list, rounds: int = 3):
    """(response, body) of the last main document, read until no newer one
    arrived during the read (a challenge may clear mid-read, T18-04)."""
    resp = responses[-1]
    body = resp.body()
    for _ in range(rounds):
        if responses[-1] is resp:
            break
        resp = responses[-1]
        body = resp.body()
    return resp, body


def _block_title(body: bytes) -> str:
    """The title of `body` when it is a challenge or denial page, else ""."""
    import html
    import re
    m = re.search(rb"<title[^>]*>(.*?)</title", body[:65536], re.I | re.S)
    if not m:
        return ""
    title = html.unescape(m.group(1).decode("utf-8", "replace")).strip()
    return title if any(t in title.lower() for t in _BLOCK_TITLES) else ""


def _redirects(resp) -> list[dict]:
    """The redirect hops that led to `resp`, oldest first: [{"status", "url"}]."""
    hops = []
    req = resp.request.redirected_from
    while req is not None:
        try:
            hop = req.response()
            status = hop.status if hop is not None else None
        except Exception:
            status = None
        hops.append({"status": status, "url": req.url})
        req = req.redirected_from
    return hops[::-1]


def _is_challenge(page) -> bool:
    try:
        title = (page.title() or "").strip().lower()
    except Exception:
        return True     # mid-navigation: the page is still changing
    return any(t in title for t in _CHALLENGE_TITLES)


def _child(url: str, out_dir: str, budget_s: float, challenge_wait_s: float) -> int:
    """One navigation in a default Chromium; write the main document out."""
    from playwright.sync_api import sync_playwright

    import gmia_compliance

    t0 = time.monotonic()
    deadline = t0 + budget_s
    responses: list = []
    downloads: list = []
    with sync_playwright() as p:
        browser = gmia_compliance.launch(p)
        page = browser.new_page()

        def on_response(resp):
            try:
                if resp.request.is_navigation_request() and resp.frame == page.main_frame:
                    responses.append(resp)
            except Exception:
                pass

        page.on("response", on_response)
        page.on("download", downloads.append)
        try:
            page.goto(url, wait_until="domcontentloaded",
                      timeout=max(1000, int((deadline - time.monotonic()) * 1000)))
        except Exception:
            # A download ends the navigation with an error; that is the file.
            if not downloads and not responses:
                raise
        wait_until = min(deadline, t0 + challenge_wait_s)
        while not downloads and _is_challenge(page) and time.monotonic() < wait_until:
            page.wait_for_timeout(500)

        if downloads:
            resp = _pair(responses, downloads[-1].url)
            if resp is None:
                raise RuntimeError(f"download from {downloads[-1].url} has no response of its own")
            body = Path(downloads[-1].path()).read_bytes()
        elif responses:
            resp, body = _final_document(responses)
        else:
            raise RuntimeError(f"no main document for {url}")
        meta = {"status": resp.status, "reason": resp.status_text, "url": resp.url,
                "headers": [[h["name"], h["value"]] for h in resp.headers_array()],
                "redirects": _redirects(resp)}
        blocked = "" if downloads else _block_title(body)
        if blocked:
            meta["block"] = blocked
        (Path(out_dir) / "body.bin").write_bytes(body)
        (Path(out_dir) / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        browser.close()
    return 0


if __name__ == "__main__" and len(sys.argv) == 6 and sys.argv[1] == "--child":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(_child(sys.argv[2], sys.argv[3], float(sys.argv[4]), float(sys.argv[5])))
