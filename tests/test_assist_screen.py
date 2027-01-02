"""Screening holds on a block and judges Mini pages like its own (DISCOVERY-FALLBACK §4.2)."""
import copy
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import screen_fund_candidates as sfc  # noqa: E402

NOW = "2026-12-31T09:05:00+08:00"
URL = "https://www.acme.com/insights"
GOOD = ("<html><head><title>Insights | Acme</title></head><body>"
        + "".join(f"<article><h2>Note {i}</h2><time>2026-12-{10 + i}</time>"
                  f"<p>December {10 + i}, 2026</p></article>" for i in range(8))
        + "</body></html>")


def cand(**kw):
    c = {"id": "acme", "name": "Acme", "status": "discovered", "research_url": URL}
    c.update(kw)
    return c


def fetched(status, html, final_url=URL, history=()):
    return sfc.screen_fetched(URL, status, html, final_url, list(history))


def test_403_holds_without_writing_a_result():
    c = cand()
    assert sfc.apply_screen(c, fetched(403, "<title>Forbidden</title>"), NOW) is True
    assert c["status"] == "discovered"
    assert "is_publicly_accessible" not in c and "screening_signals" not in c
    assert c["access_block"]["stage"] == "screen" and c["access_block"]["http_status"] == 403
    assert c["mini_request"]["kind"] == "page" and c["mini_request"]["urls"] == [URL]


def test_429_and_200_block_page_hold_too():
    for status, html in ((429, ""), (200, "<title>Just a moment...</title>")):
        c = cand()
        sfc.apply_screen(c, fetched(status, html), NOW)
        assert c["status"] == "discovered" and "mini_request" in c


def test_block_is_recorded_before_the_defunct_branch():
    c = cand()
    res = fetched(403, "", final_url="https://other.com/", history=[SimpleNamespace(status_code=301)])
    sfc.apply_screen(c, res, NOW)
    assert c["status"] == "discovered" and "mini_request" in c


def test_5xx_and_timeouts_keep_the_original_rules():
    c = cand()
    sfc.apply_screen(c, fetched(503, "oops"), NOW)
    assert c["status"] == "screened" and c["is_publicly_accessible"] is False
    assert "mini_request" not in c
    c = cand()
    sfc.apply_screen(c, {"id": "acme", "passed": False, "reason": "Fetch error: timed out",
                         "signals": {}, "error": "timed out"}, NOW)
    assert c["status"] == "screen_failed" and "mini_request" not in c


def test_own_success_clears_the_block():
    c = cand()
    sfc.apply_screen(c, fetched(403, ""), NOW)
    sfc.apply_screen(c, fetched(200, GOOD), NOW)
    assert c["status"] == "screened" and c["is_publicly_accessible"] is True
    assert "access_block" not in c and "mini_request" not in c


def test_exhausted_step_falls_back_to_the_original_rule():
    c = cand(access_block={"stage": "screen", "http_status": 403, "block_title": None,
                           "url": URL, "at": NOW, "mini_exhausted": True})
    sfc.apply_screen(c, fetched(403, ""), NOW)
    assert c["status"] == "screened" and c["is_publicly_accessible"] is False
    assert c["access_block"]["mini_exhausted"] is True and "mini_request" not in c


def _strip(c):
    c = copy.deepcopy(c)
    c.pop("access_block", None)
    c.pop("mini_request", None)
    c.pop("status_since", None)          # stamped with the wall clock
    c.get("screening_signals", {}).pop("via", None)
    return c


def test_mini_pages_are_judged_like_ec2_pages():
    cases = [
        (200, GOOD, URL, []),
        (200, "<html><body><input type='password'> sign in to continue</body></html>", URL, []),
        (404, "<title>Not found</title>", URL, []),
        (200, GOOD, "https://www.tpg.com/", [301]),
        (200, GOOD, "https://www.acme.com/en/insights", [301]),
    ]
    for status, html, final, hops in cases:
        ec2, mini = cand(), cand()
        sfc.apply_screen(ec2, sfc.screen_fetched(
            URL, status, html, final, [SimpleNamespace(status_code=s) for s in hops]), NOW)
        page = {"url": URL, "final_url": final, "http_status": status,
                "redirects": [{"status": s, "url": URL} for s in hops]}
        sfc.apply_screen(mini, sfc.screen_from_mini(page, html), NOW, via="mini")
        assert _strip(ec2) == _strip(mini), (status, final)
    assert mini["status"] == "rejected" or mini.get("screening_signals", {}).get("via") == "mini"


def test_mini_result_keeps_the_block_and_marks_via():
    c = cand()
    sfc.apply_screen(c, fetched(403, ""), NOW)
    page = {"url": URL, "final_url": URL, "http_status": 200, "redirects": []}
    sfc.apply_screen(c, sfc.screen_from_mini(page, GOOD), NOW, via="mini")
    assert c["status"] == "screened" and c["screening_signals"]["via"] == "mini"
    assert c["access_block"]["stage"] == "screen"      # EC2 itself is still refused


PENDING = {"id": "acme:screen:t", "kind": "page", "stage": "screen", "urls": [URL],
           "requested_at": NOW, "attempts": 1, "counted_days": ["2026-12-31"]}
OPEN_BLOCK = {"stage": "screen", "http_status": 403, "block_title": None, "url": URL, "at": NOW}


def test_while_a_request_waits_a_5xx_or_timeout_changes_nothing():
    """Review 1/3 #1: only EC2's own 2xx answer ends the wait."""
    for res in (fetched(503, "oops"),
                {"id": "acme", "passed": False, "reason": "Fetch error: timed out",
                 "signals": {}, "error": "timed out"}):
        c = cand(access_block=dict(OPEN_BLOCK), mini_request=copy.deepcopy(PENDING))
        before = copy.deepcopy(c)
        assert sfc.apply_screen(c, res, NOW) is False
        assert c == before
