"""MSCI gated research papers: the form-fill fallback (2026-10-24).

fetch_content._fetch_content_msci first reads a gated paper's PDF straight
from /downloads/. For some papers that path answers 307 back to the article
page unless the visitor has unlocked research papers; for those this module
gets the PDF the way a reader does:

1. With the saved browser state of an earlier unlock (cookie
   "research-papers", which the form button itself declares), request the
   PDF directly. On 10-24 one form submission unlocked other papers too.
2. Otherwise open the page in a headless browser, follow "Unlock for free",
   fill the form with the details in FORM_CONFIG, submit, take the "View PDF"
   link of the success page, download it in the same browser context and
   save the state for step 1 next time.

Decided with the user on 10-24 after a manual submission in their name. The
details live in a gitignored local file (FORM_CONFIG), never in the repo;
without it the fallback is skipped. MSCI's Akamai check runs in the browser,
so plain requests cannot submit the form.

Every failure (no config, no form, a captcha frame, a validation message, no
View PDF link, a link to another paper, a non-PDF) returns None with a
warning; the caller then stores nothing and the paper is retried. Form
submissions are spaced at least MIN_SUBMIT_INTERVAL seconds apart within a
process, and a failed form attempt pauses the form for FORM_PAUSE_HOURS
across processes (a marker next to the saved state): stage 2, the nightly
health probe and the weekly audit would otherwise resubmit in the reader's
name every night while MSCI refuses it (review M1, 2026-10-24). The saved
unlock is still tried during a pause; it submits nothing.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urljoin, urlsplit

import gmia_compliance

log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
FORM_CONFIG = BASE_DIR / "config" / "msci_form.local.json"
SESSION_STATE = BASE_DIR / "data" / "msci-session-state.json"
# The Mac Mini runs each night from a fresh directory, so the reader's details,
# the pause marker and the form lock live in one fixed place outside it
# (TASKBOOK §8-3: ~/gmia-env/msci, readable by the user only).
MSCI_DIR_ENV = "GMIA_MSCI_DIR"
# One lock for the three entries that may fill the form -- stage 2, the health
# probe, the content audit -- held from the pause check to the pause update
# (TASKBOOK §4.8a). A process that cannot get it within this time skips the form.
FORM_LOCK_NAME = "msci-form.lock"
FORM_LOCK_WAIT_S = 120.0
# "0": this machine must not submit the form (the Mini during the shadow trial,
# while EC2 still runs production; only one machine submits, §4.8a).
FORM_ALLOWED_ENV = "GMIA_MSCI_FORM"
FORM_FIELDS = ("firstName", "lastName", "email", "Location", "State", "company", "Segment", "Interest")
MIN_SUBMIT_INTERVAL = 30.0
FORM_PAUSE_NAME = "msci-form-pause.json"   # next to the saved state
FORM_PAUSE_HOURS = 72
# Playwright's default is 30 s per step; the health check has 600 s in all and
# uses ~300 (review M3). Measured 10-24, a whole successful fill took ~26 s.
FORM_STEP_TIMEOUT_MS = 15000
PAGE_LOAD_TIMEOUT_MS = 30000
SUCCESS_TEXT = "Access your content below"
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/130.0 Safari/537.36")

_last_submit = 0.0


def _default_paths() -> tuple[Path, Path]:
    """(form config, saved state) -- under $GMIA_MSCI_DIR when that is set."""
    d = os.environ.get(MSCI_DIR_ENV)
    if d:
        return Path(d) / FORM_CONFIG.name, Path(d) / SESSION_STATE.name
    return FORM_CONFIG, SESSION_STATE


def load_form_config(path: Optional[Path] = None) -> Optional[dict]:
    """The reader's details, or None when the local file is missing or incomplete."""
    path = path or _default_paths()[0]
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        log.warning("  MSCI gate: %s not found; form fallback skipped", path.name)
        return None
    except Exception as e:
        log.warning("  MSCI gate: cannot read %s: %s; form fallback skipped", path.name, e)
        return None
    missing = [f for f in FORM_FIELDS if not str(cfg.get(f) or "").strip()]
    if missing:
        log.warning("  MSCI gate: %s lacks %s; form fallback skipped", path.name, ", ".join(missing))
        return None
    return cfg


def _is_pdf(resp) -> bool:
    return (resp.status == 200 and "application/pdf" in (resp.headers.get("content-type") or "")
            and len(resp.body()) > 1024)


def _same_pdf(link: str, pdf_url: str) -> bool:
    # unquote: pdfDamPath keeps raw spaces ("Too Hot to Work - FINAL.pdf"), an href has %20
    return unquote(urlsplit(link).path).rstrip("/") == unquote(urlsplit(pdf_url).path).rstrip("/")


def _usable_state(state_path: Path) -> Optional[Path]:
    """The saved unlock, if there is one Playwright can load."""
    try:
        if isinstance(json.loads(state_path.read_text(encoding="utf-8")), dict):
            return state_path
    except FileNotFoundError:
        return None
    except Exception:
        pass
    log.warning("  MSCI gate: saved state %s is unreadable; ignored", state_path.name)
    return None


def _paused_until(marker: Path) -> Optional[str]:
    """When the form pause ends, while one is in force.

    In compliance mode (the Mini, an EC2 rollback) a marker that cannot be
    read counts as a pause: it may hold another process's pause, and the form
    is not filled when the state cannot be confirmed (TASKBOOK §4.8a). Without
    the switch EC2 keeps its old reading: ignored, with a warning."""
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        if datetime.fromisoformat(data["until"]) > datetime.now(timezone.utc):
            return f"{data['until']} ({data.get('reason', '')})"
    except FileNotFoundError:
        pass
    except Exception as e:
        if not gmia_compliance.compliant():
            log.warning("  MSCI gate: pause marker %s unreadable (%s); ignored", marker.name, e)
            return None
        log.warning("  MSCI gate: pause marker %s unreadable (%s); form not filled", marker.name, e)
        return f"unknown (unreadable marker: {type(e).__name__})"
    return None


def _pause_form(marker: Path, reason: str) -> bool:
    now = datetime.now(timezone.utc)
    data = {"since": now.isoformat(timespec="seconds"),
            "until": (now + timedelta(hours=FORM_PAUSE_HOURS)).isoformat(timespec="seconds"),
            "reason": reason[:300]}
    try:
        import handoff_common
        handoff_common.write_atomic(marker, json.dumps(data).encode("utf-8"))   # fsynced (r1-05)
        log.warning("  MSCI gate: form paused until %s", data["until"])
        return True
    except Exception as e:
        log.warning("  MSCI gate: cannot write pause marker %s: %s", marker, e)
        return False


def _with_saved_unlock(p, state: Path, pdf_url: str) -> Optional[bytes]:
    """The PDF requested with the saved unlock, or None; never raises (review M2)."""
    try:
        req = p.request.new_context(storage_state=str(state), user_agent=USER_AGENT)
        try:
            resp = req.get(pdf_url, max_redirects=0, timeout=60000)
            if _is_pdf(resp):
                log.info("  MSCI gate: PDF read with the saved unlock")
                return resp.body()
        finally:
            req.dispose()
    except Exception as e:
        log.warning("  MSCI gate: saved unlock request failed: %s", e)
    return None


def _wait_for_submit_slot() -> None:
    global _last_submit
    wait = _last_submit + MIN_SUBMIT_INTERVAL - time.monotonic()
    if _last_submit and wait > 0:
        log.info("  MSCI gate: waiting %.0fs before the next form submission", wait)
        time.sleep(wait)
    _last_submit = time.monotonic()


def _pick(page, label: str, option: str, typed: Optional[str] = None) -> None:
    box = page.get_by_label(label, exact=False).first
    box.click(force=True)
    page.wait_for_timeout(800)
    if typed:
        box.fill(typed)
        page.wait_for_timeout(800)
    opts = page.locator("[role=option]")
    exact = [i for i, t in enumerate(opts.all_inner_texts()) if t.strip() == option]
    if not exact:
        raise RuntimeError(f"no {label} option {option!r}")
    opts.nth(exact[0]).click()
    page.wait_for_timeout(1200)


def _fill_and_submit(page, cfg: dict) -> Optional[str]:
    """Fill the open form and submit; the View PDF link, or None."""
    try:
        page.locator("#onetrust-accept-btn-handler").click(timeout=5000)
    except Exception:
        pass
    for name in ("firstName", "lastName", "email", "company"):
        page.locator(f"input[name={name}]").fill(str(cfg[name]))
    _pick(page, "Location", cfg["Location"], typed=cfg["Location"])
    _pick(page, "State", cfg["State"])
    _pick(page, "Segment", cfg["Segment"])
    _pick(page, "Interest", cfg["Interest"])
    page.locator("input[name=privacy]").check(force=True)
    if any("captcha" in f.url.lower() for f in page.frames):
        log.warning("  MSCI gate: captcha on the form; not submitted")
        return None
    _wait_for_submit_slot()
    page.locator("form button[type=submit]:has-text('Submit')").click()
    try:
        page.get_by_text(SUCCESS_TEXT).first.wait_for(timeout=30000)
    except Exception:
        body = page.evaluate("() => document.body.innerText")
        reason = next((ln for ln in body.splitlines()
                       if "required" in ln or "not supported" in ln or "invalid" in ln.lower()), "")
        log.warning("  MSCI gate: form not accepted%s", f" ({reason.strip()})" if reason else "")
        return None
    link = page.locator("a:has-text('View PDF')").first
    return link.get_attribute("href") if link.count() else None


def _open_form_and_submit(page, page_url: str, cfg: dict) -> Optional[str]:
    """From the article page to the submitted form; the View PDF link, or None."""
    page.goto(page_url, wait_until="domcontentloaded", timeout=PAGE_LOAD_TIMEOUT_MS)
    page.wait_for_timeout(4000)
    unlock = page.locator("a:has-text('Unlock for free')").first
    href = unlock.get_attribute("href") if unlock.count() else None
    if not href:
        log.warning("  MSCI gate: no Unlock link on %s", page_url)
        return None
    page.goto(urljoin(page_url, href), wait_until="domcontentloaded", timeout=PAGE_LOAD_TIMEOUT_MS)
    page.wait_for_timeout(8000)
    return _fill_and_submit(page, cfg)


def _unlock_with_form(p, page_url: str, pdf_url: str, cfg: dict, state: Optional[Path],
                      state_path: Path) -> tuple[Optional[bytes], str]:
    """(the PDF, "") after filling the form, or (None, why)."""
    browser = gmia_compliance.launch(p)
    try:
        ctx = gmia_compliance.new_context(browser, user_agent=USER_AGENT, accept_downloads=True,
                                          storage_state=str(state) if state else None)
        ctx.set_default_timeout(FORM_STEP_TIMEOUT_MS)
        link = _open_form_and_submit(ctx.new_page(), page_url, cfg)
        if not link:
            return None, "no View PDF link after the form"
        if not _same_pdf(urljoin(page_url, link), pdf_url):
            return None, f"View PDF {link} is not {pdf_url}"
        resp = ctx.request.get(urljoin(page_url, link), timeout=60000)
        if not _is_pdf(resp):
            return None, f"View PDF answered {resp.status} {resp.headers.get('content-type')}"
        body = resp.body()
        # The form has been submitted and the PDF is in hand: a failed save
        # costs only the next unlock, so it must not cost this PDF (review 10-25).
        # Compliance mode keeps no session between runs (§4.2).
        if not gmia_compliance.use_saved_session():
            return body, ""
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            ctx.storage_state(path=str(state_path))
            log.info("  MSCI gate: PDF read after the form; unlock saved")
        except Exception as e:
            log.warning("  MSCI gate: PDF read after the form; unlock not saved (%s: %s)",
                        type(e).__name__, e)
        return body, ""
    finally:
        browser.close()


def fetch_gated_pdf(page_url: str, pdf_url: str, *, config_path: Optional[Path] = None,
                    state_path: Optional[Path] = None) -> Optional[bytes]:
    """The PDF behind an MSCI gated paper via a reader's unlock, or None."""
    cfg = load_form_config(config_path)
    if cfg is None:
        return None
    state_path = state_path or _default_paths()[1]
    marker = state_path.parent / FORM_PAUSE_NAME
    if not gmia_compliance.compliant():
        return _fetch_gated_pdf_as_before(page_url, pdf_url, cfg, state_path, marker)
    return _fetch_gated_pdf_compliant(page_url, pdf_url, cfg, state_path, marker)


def _fetch_gated_pdf_as_before(page_url, pdf_url, cfg, state_path, marker) -> Optional[bytes]:
    """Switch off: exactly the flow EC2 has run since 10-24 (saved unlock, then
    the form; no lock, no claim)."""
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            state = _usable_state(state_path)
            if state:
                body = _with_saved_unlock(p, state, pdf_url)
                if body is not None:
                    return body
            paused = _paused_until(marker)
            if paused:
                log.warning("  MSCI gate: form paused until %s; not filled", paused)
                return None
            body, why = _unlock_with_form(p, page_url, pdf_url, cfg, state, state_path)
    except Exception as e:
        body, why = None, f"fallback failed: {type(e).__name__}: {e}"
    if body is None:
        log.warning("  MSCI gate: %s (%s)", why, page_url)
        _pause_form(marker, why)
        return None
    marker.unlink(missing_ok=True)
    return body


def _fetch_gated_pdf_compliant(page_url, pdf_url, cfg, state_path, marker) -> Optional[bytes]:
    """Compliance mode (the Mini, an EC2 rollback): no stored session; one lock
    across stage 2, the health probe and the content audit from the pause
    check to the pause update; the pause claimed (durably) before submitting;
    state that cannot be read or written means no form (TASKBOOK §4.8a)."""
    import handoff_common
    if os.environ.get(FORM_ALLOWED_ENV) == "0":
        # Shadow trial: EC2 still runs production and is the one that submits.
        log.warning("  MSCI gate: this machine does not submit the form now (%s=0); not filled",
                    FORM_ALLOWED_ENV)
        return None
    try:
        lock = handoff_common.exclusive_lock(state_path.parent / FORM_LOCK_NAME,
                                             timeout=FORM_LOCK_WAIT_S)
        lock.__enter__()
    except (TimeoutError, OSError) as e:
        log.warning("  MSCI gate: form lock not had (%s); not filled", e)
        return None
    try:
        paused = _paused_until(marker)
        if paused:
            log.warning("  MSCI gate: form paused until %s; not filled", paused)
            return None
        # Claim before submitting: a process killed mid-form leaves a pause,
        # never a gap another process could fill.
        if not _pause_form(marker, "form submission in progress"):
            return None
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                body, why = _unlock_with_form(p, page_url, pdf_url, cfg, None, state_path)
        except Exception as e:
            body, why = None, f"fallback failed: {type(e).__name__}: {e}"
        if body is None:
            log.warning("  MSCI gate: %s (%s)", why, page_url)
            _pause_form(marker, why)
            return None
        marker.unlink(missing_ok=True)
        return body
    finally:
        lock.__exit__(None, None, None)


# --- article pages behind the Akamai challenge (2026-12-17) -----------------
# A plain requests.get of an article page returns Akamai's "Challenge
# Validation" page (HTTP 200, ~1.9 KB, needs JavaScript). A stock Playwright
# Chromium passes it on its own. Decided with the user 12-17: the browser must
# pass the challenge in its DEFAULT configuration -- no user agent, viewport,
# init script, stored state or any other disguise, and no switching to another
# way of fetching when it does not pass. If that ever stops working the source
# is a known block and is not worked around (tests/test_msci_article_page.py
# pins the default configuration). Kept here, not in fetch_content.py, so that
# it counts toward the MSCI code version only (msci_gate is in code_deps).
ARTICLE_TOTAL_TIMEOUT_S = 30.0       # the whole page: navigation plus waiting out the challenge
ARTICLE_MIN_GAP_S = 3.0              # between two articles
_SETTLE_S = 3.0                      # no challenge and no <main>: wait this long, then hand the page on
_AKAMAI_CHALLENGE = re.compile(r"<title>\s*Challenge Validation|cp_clge_done", re.IGNORECASE)

_last_article_fetch = 0.0


@dataclass
class ArticlePage:
    html: Optional[str] = None
    final_url: str = ""
    status: Optional[int] = None
    failure: Optional[tuple] = None      # (label, detail) when nothing may be stored
    gone: Optional[int] = None           # a 404/410 the site answered, even if no html was read after it


def looks_like_akamai_challenge(html: str) -> bool:
    return bool(_AKAMAI_CHALLENGE.search(html or ""))


def _same_article_path(requested: str, final: str) -> bool:
    def norm(u: str) -> str:
        return urlsplit(u).path.rstrip("/").lower()
    return norm(requested) == norm(final)


def _challenge_marker(html: str) -> str:
    m = _AKAMAI_CHALLENGE.search(html or "")
    return "title Challenge Validation" if m and "title" in m.group(0).lower() else "cp_clge_done"


def _judge(url: str, html: str, final_url: str, status: Optional[int]) -> Optional[tuple]:
    """(label, detail) when this page must not be stored, else None."""
    import failure_labels

    if looks_like_akamai_challenge(html):
        return ("blocked_by_bot_protection",
                f"Akamai challenge ({_challenge_marker(html)}) still shown after waiting"
                + (f", HTTP {status}" if status else ""))
    if status is not None and status >= 400:
        # the same evidence the requests path would have recorded, judged by the existing rules
        label, detail = failure_labels.classify_content_failure({"responses": [{
            "status": status, "url": url, "final_url": final_url, "content_type": "text/html",
            "challenge": False, "links": failure_labels.count_links(html),
            "media_player": False}]})
        return (label, detail) if label != "unknown" else ("fetch_error", f"HTTP {status} at {url}")
    if final_url and not _same_article_path(url, final_url):
        if failure_labels._redirected_away(url, final_url):
            return "page_gone", f"redirected to {final_url}"
        return "fetch_error", f"final URL {final_url} is not the requested article"
    return None


def _wait_between_articles() -> None:
    global _last_article_fetch
    gap = ARTICLE_MIN_GAP_S - (time.monotonic() - _last_article_fetch)
    if _last_article_fetch and gap > 0:
        time.sleep(gap)


def fetch_article_page(url: str, *, total_timeout_s: float = ARTICLE_TOTAL_TIMEOUT_S) -> ArticlePage:
    """The whole HTML of an MSCI article page, read after the challenge cleared.

    One navigation, one browser opened and closed for this page, a stock
    Chromium, no networkidle. A page that is not this article (challenge shown
    to the end, other URL, 404/410, 5xx) carries a failure and no HTML to store.
    """
    global _last_article_fetch
    _wait_between_articles()
    started = time.monotonic()           # the 30 s covers launch, navigation and waiting out the challenge
    deadline = started + total_timeout_s
    out = ArticlePage()
    docs: list = []
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = gmia_compliance.launch(p, headless=None)
            try:
                page = browser.new_context().new_page()
                page.on("response", lambda r: docs.append((r.status, r.url))
                        if r.request.resource_type == "document" and r.frame == page.main_frame else None)
                left = deadline - time.monotonic()
                if left <= 0:                  # a slow start used the whole budget
                    out.failure = ("fetch_error", "time budget used up before navigation")
                    return out
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=max(1, int(left * 1000)))
                except Exception as e:
                    seen = docs[-1][0] if docs else None
                    if seen in (404, 410):      # the site answered before the load event gave up
                        out.failure = ("page_gone", f"HTTP {seen} at {url}")
                    else:
                        out.failure = ("fetch_error",
                                       f"navigation failed: {type(e).__name__}: {str(e)[:200]}")
                    return out
                html, final_url, status, clear_since = "", "", None, None
                while time.monotonic() < deadline:
                    try:
                        before = page.url
                        got = page.content()
                        after = page.url
                    except Exception:      # the challenge reloads the page under us
                        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
                        continue
                    if time.monotonic() > deadline:      # read too late to count
                        break
                    if before != after:    # the page changed while it was read: read again
                        continue
                    html, final_url = got, after
                    status = docs[-1][0] if docs else None     # the answer this html belongs to
                    if looks_like_akamai_challenge(html):
                        clear_since = None
                    elif "<main" in html.lower():
                        break
                    else:
                        clear_since = clear_since or time.monotonic()
                        if time.monotonic() - clear_since >= _SETTLE_S:
                            break
                    time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
                out.html, out.final_url = html, final_url
                out.status = status
                out.gone = docs[-1][0] if docs and docs[-1][0] in (404, 410) else None
            finally:
                browser.close()
    except Exception as e:
        out.html = None
        out.failure = ("fetch_error", f"browser failed: {type(e).__name__}: {str(e)[:200]}")
        return out
    finally:
        _last_article_fetch = time.monotonic()
    if out.gone:                         # the site's last word on this page was "gone": keep that label
        out.html = None
        out.failure = ("page_gone", f"HTTP {out.gone} at {url}")
        return out
    if not out.html:
        out.html = None
        out.failure = ("fetch_error", "no page content read")
        return out
    out.failure = _judge(url, out.html, out.final_url, out.status)
    if out.failure:
        out.html = None
    return out
