#!/usr/bin/env python3
"""Compliance mode for every GMIA fetch (docs/mini-migration/TASKBOOK.md §4.2, §4.10).

The user's floor (12-20): a browser may only get through on its own, in its
default configuration. No made-up user agent, viewport, request headers or
language; no init script, stealth plugin, injected cookies or reused session;
no solving a challenge or captcha; no proxy, VPN or change of IP.

Two switches, both read from the environment:

  GMIA_COMPLIANT=1  strip the identity parameters this code base used to send:
                    browser user agent / viewport / storage_state / init
                    scripts, and on plain requests the User-Agent,
                    Accept-Language, browser Accept and Sec-* headers. Kept:
                    the functional Referer and the region cookie the user
                    approved (§8-1). Set on the Mac Mini, and on every EC2 GMIA
                    entry restored by a rollback (HANDOFF_CONTRACT §7).
  GMIA_HEADFUL=1    launch Chromium with a window (headless=False). Only the
                    Mini has a desktop; EC2 rolls back headless.

With neither switch set every helper here hands its arguments through
unchanged, so EC2's current behaviour is untouched until it opts in.
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger(__name__)

# Plain-request headers that describe who is asking rather than what is asked
# for. "Accept" is dropped only when it is the browser-style text/html list; a
# JSON API's Accept is content negotiation and stays.
_IDENTITY_HEADERS = frozenset({"user-agent", "accept-language", "upgrade-insecure-requests",
                               "accept-encoding", "dnt"})

# Cookies the user approved on 12-20 (§8-1: the region cookie GMO's API needs).
APPROVED_COOKIES = frozenset({"GMO_region"})
# Hosts a hand-set Referer may still be sent to (§8-1 named GMO's API only).
# AQR, GSAM and Morgan Stanley IM also set one; they await the user's decision
# and go without it meanwhile (review r1-02).
APPROVED_REFERER_HOSTS = ("gmo.com",)

# Investor-type attestations the code can answer on the user's behalf
# (MetLife's `disclaimer` cookie, Man Group's role form, AQR's language
# cookie). Not named in the 12-20 decision. 2026-12-25 the user approved Man
# Group's (Americas / United States / Institutional Investor, the 2026-09-15
# declaration EC2 already sends); the others stay off in compliance mode until
# the user decides, and the affected sources fail visibly.
APPROVED_ATTESTATIONS: frozenset[str] = frozenset({"man-group"})

# new_context() keyword arguments that may pass in compliance mode: none of
# them changes how the browser presents itself.
_NEUTRAL_CONTEXT_KWARGS = frozenset({"accept_downloads"})


def compliant() -> bool:
    return os.environ.get("GMIA_COMPLIANT") == "1"


def headful() -> bool:
    return os.environ.get("GMIA_HEADFUL") == "1"


# ------------------------------------------------------------------ requests

def _referer_approved(url: str | None) -> bool:
    from urllib.parse import urlsplit
    host = (urlsplit(url or "").hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in APPROVED_REFERER_HOSTS)


def _identity_header(name: str, value, url: str | None = None) -> bool:
    n = name.lower()
    if n in _IDENTITY_HEADERS or n.startswith("sec-"):
        return True
    if n == "referer":
        return not _referer_approved(url)
    return n == "accept" and "json" not in str(value).lower()


def headers(h, url: str | None = None):
    """`h` without identity headers in compliance mode; `h` itself otherwise.
    A Referer stays only on a request to an approved host (`url`)."""
    if not compliant() or not h:
        return h
    return {k: v for k, v in h.items() if not _identity_header(k, v, url)}


def cookies(c):
    """Only the approved cookies in compliance mode; `c` itself otherwise."""
    if not compliant() or not c or not isinstance(c, dict):
        return c
    return {k: v for k, v in c.items() if k in APPROVED_COOKIES}


def attestation_approved(name: str) -> bool:
    """attestation_allowed() without the log line (the nightly test asks it)."""
    return not compliant() or name in APPROVED_ATTESTATIONS


def attestation_allowed(name: str) -> bool:
    """May the code answer `name`'s investor attestation for the user?"""
    if not compliant() or name in APPROVED_ATTESTATIONS:
        return True
    log.warning("  %s: investor attestation not sent (compliance mode; awaiting the user's "
                "decision)", name)
    return False


def _install_request_guard() -> None:
    """Strip identity headers and unapproved code-supplied cookies from every requests call.

    One choke point (requests.Session.request, which requests.get/post use too)
    instead of editing some forty call sites: a header dict added later cannot
    slip past it. Session-level headers are reset to requests' own defaults.
    """
    import requests
    from requests.utils import default_headers

    orig = requests.Session.request
    if getattr(orig, "_gmia_guard", False):
        return
    defaults = default_headers()

    def request(self, method, url, *args, **kwargs):
        if headful() and not args and str(method).upper() == "GET":
            # T18 (§4.12): a listed site refuses python-requests; a default
            # Chromium in a child process fetches it instead.
            import gmia_browser_fetch
            if gmia_browser_fetch.listed(url.decode("utf-8") if isinstance(url, bytes) else str(url)):
                # Only now build the URL: params may be a one-shot iterator (T18-03).
                full = requests.Request("GET", url, params=kwargs.get("params")).prepare().url
                log.info("  browser fetch (T18): %s", full)
                return gmia_browser_fetch.fetch(full)
        for k in list(self.headers):
            if _identity_header(k, self.headers[k], url):
                if k in defaults:
                    self.headers[k] = defaults[k]
                else:
                    del self.headers[k]
        if kwargs.get("headers"):
            kwargs["headers"] = headers(kwargs["headers"], url)
        if kwargs.get("cookies"):
            kwargs["cookies"] = cookies(kwargs["cookies"])
        # Cookies a site set itself on an earlier response stay: a default
        # client sends them back, so they are not injected.
        return orig(self, method, url, *args, **kwargs)

    request._gmia_guard = True
    requests.Session.request = request

    # A redirect is re-sent inside requests with the first request's headers:
    # the approved Referer must not follow it to another host (review r2-01).
    orig_rebuild = requests.Session.rebuild_auth

    def rebuild_auth(self, prepared_request, response):
        orig_rebuild(self, prepared_request, response)
        if "Referer" in prepared_request.headers and not _referer_approved(prepared_request.url):
            del prepared_request.headers["Referer"]

    requests.Session.rebuild_auth = rebuild_auth


# ------------------------------------------------------------------ Playwright

def launch(p, headless: bool | None = True):
    """p.chromium.launch(headless=...) -- with a window under GMIA_HEADFUL=1.

    headless=None calls launch() with no argument at all, as the MSCI article
    page always has (its test pins the stock call)."""
    if headful():
        return p.chromium.launch(headless=False)
    if headless is None:
        return p.chromium.launch()
    return p.chromium.launch(headless=headless)


def new_context(browser, **kwargs):
    """browser.new_context(**kwargs); identity arguments dropped in compliance mode."""
    if compliant():
        dropped = sorted(set(kwargs) - _NEUTRAL_CONTEXT_KWARGS)
        if dropped:
            log.debug("  compliance mode: new_context without %s", ", ".join(dropped))
        kwargs = {k: v for k, v in kwargs.items() if k in _NEUTRAL_CONTEXT_KWARGS}
    return browser.new_context(**kwargs)


def add_init_script(context, script) -> bool:
    """context.add_init_script(script); skipped (False) in compliance mode."""
    if compliant():
        log.warning("  compliance mode: init script not added; the page loads as it comes")
        return False
    context.add_init_script(script)
    return True


def use_saved_session() -> bool:
    """May a stored browser session (storage_state) be loaded or saved?"""
    return not compliant()


if compliant():
    _install_request_guard()
