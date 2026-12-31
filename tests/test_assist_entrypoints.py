"""Entrypoint scoring holds on a refused research page and scores Mini pages
like its own (DISCOVERY-FALLBACK §4.2)."""
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import discover_candidate_entrypoints as dce  # noqa: E402
from entrypoint_scorer import load_weights  # noqa: E402

NOW = "2026-12-31T09:05:00+08:00"
RESEARCH = "https://www.acme.com/insights"
WEIGHTS = load_weights(str(dce.WEIGHTS_FILE))


def page(links: list[str], filler: int = 6000) -> str:
    items = "".join(f'<li><a href="{u}">Market outlook {i}</a> <time>2026-12-{10 + i}</time></li>'
                    for i, u in enumerate(links))
    return (f"<html><head><title>Insights | Acme</title></head><body><nav>{items}</nav>"
            f"<main>{'<article><h2>Outlook</h2><p>December 2026</p></article>' * 6}"
            f"<p>{'x' * filler}</p></main></body></html>")


NAV = [f"https://www.acme.com/insights/topic-{i}" for i in range(3)]
PAGES = {RESEARCH: page(NAV), **{u: page([], 3000) for u in NAV}}


def cand(**kw):
    c = {"id": "acme", "name": "Acme", "status": "screened", "research_url": RESEARCH,
         "official_domain": "www.acme.com", "is_publicly_accessible": True}
    c.update(kw)
    return c


def ec2_fetch(monkeypatch, pages: dict, main_status: int = 200, main_title: str = ""):
    def status(url):
        html = pages.get(url)
        if main_status != 200:
            return main_status, None, main_title
        return (200, html, dce.page_title(html or "")) if html is not None else (None, None, "")
    monkeypatch.setattr(dce, "fetch_page_status", status)
    monkeypatch.setattr(dce, "fetch_page", lambda url: pages.get(url))


def run(c, *, fetch=None, via=None, on_block=None):
    ep = {"sources": {}}
    res = dce.validate_candidate(c, WEIGHTS, fetch=fetch, on_block=on_block)
    dce.apply_validation(c, res, ep, NOW, via=via)
    return res, ep


def hold(c):
    return lambda b: dce.record_block(c, "entrypoint", b["http_status"], b["title"], b["url"],
                                      kind="page", urls=[b["url"]], now=NOW)


def test_refused_research_page_holds(monkeypatch):
    ec2_fetch(monkeypatch, PAGES, main_status=403)
    c = cand()
    res, ep = run(c, on_block=hold(c))
    assert res["error"] == "blocked"
    assert c["status"] == "screened" and "fit_score" not in c and ep["sources"] == {}
    assert c["access_block"]["stage"] == "entrypoint"
    assert c["mini_request"]["urls"] == [RESEARCH]


def test_without_a_hold_the_original_rule_applies(monkeypatch):
    ec2_fetch(monkeypatch, PAGES, main_status=429)
    c = cand()
    res, _ = run(c, on_block=lambda b: False)
    assert res.get("error") != "blocked" and "mini_request" not in c


def test_timeouts_are_not_blocks(monkeypatch):
    monkeypatch.setattr(dce, "fetch_page_status", lambda url: (None, None, ""))
    monkeypatch.setattr(dce, "fetch_page", lambda url: None)
    c = cand()
    res, _ = run(c, on_block=hold(c))
    assert res.get("error") != "blocked" and "mini_request" not in c
    assert c["status"] == "screened"


def test_own_answer_clears_the_block(monkeypatch):
    ec2_fetch(monkeypatch, PAGES)
    c = cand(access_block={"stage": "entrypoint", "http_status": 403, "block_title": None,
                           "url": RESEARCH, "at": NOW},
             mini_request={"id": "x", "kind": "page", "stage": "entrypoint", "urls": [RESEARCH],
                           "requested_at": NOW, "attempts": 1, "counted_days": []})
    run(c, on_block=hold(c))
    assert c["status"] == "visitable"
    assert "access_block" not in c and "mini_request" not in c


def _strip(c):
    c = copy.deepcopy(c)
    for k in ("access_block", "mini_request", "status_since", "last_validated_at",
              "validation_via", "notes"):
        c.pop(k, None)
    return c


def test_mini_pages_score_like_ec2(monkeypatch):
    shell = {RESEARCH: "<html><body><div id=app></div></body></html>"}
    no_nav = {RESEARCH: page([])}
    for pages in (PAGES, shell, no_nav):
        ec2_fetch(monkeypatch, pages)
        e = cand(homepage_url="")
        _, ep_e = run(e)
        m = cand(homepage_url="")
        _, ep_m = run(m, fetch=pages.get, via="mini")
        assert _strip(e) == _strip(m)
        for d in (ep_e, ep_m):
            for v in d["sources"].values():
                v.pop("last_discovered_at", None)
                v.pop("discovered_by", None)
        assert ep_e == ep_m
    assert m["validation_via"] == "mini"


def test_mini_result_keeps_the_block(monkeypatch):
    ec2_fetch(monkeypatch, PAGES)
    c = cand(access_block={"stage": "entrypoint", "http_status": 403, "block_title": None,
                           "url": RESEARCH, "at": NOW})
    run(c, fetch=PAGES.get, via="mini")
    assert c["status"] == "visitable" and c["access_block"]["stage"] == "entrypoint"


def test_while_a_request_waits_a_5xx_or_timeout_changes_nothing(monkeypatch):
    """Review 1/3 #1: a 503 research page must not let the homepage crawl
    move the candidate on while the Mini's answer is still due."""
    for status in (503, None):
        monkeypatch.setattr(dce, "fetch_page_status", lambda url, s=status: (s, None, ""))
        monkeypatch.setattr(dce, "fetch_page", lambda url: PAGES.get(url))
        c = cand(homepage_url="https://www.acme.com/",
                 access_block={"stage": "entrypoint", "http_status": 403, "block_title": None,
                               "url": RESEARCH, "at": NOW},
                 mini_request={"id": "x", "kind": "page", "stage": "entrypoint",
                               "urls": [RESEARCH], "requested_at": NOW, "attempts": 1,
                               "counted_days": []})
        before = copy.deepcopy(c)
        ep = {"sources": {}}
        res = dce.validate_candidate(c, WEIGHTS, on_block=hold(c))
        assert dce.apply_validation(c, res, ep, NOW) is False
        assert c == before and ep == {"sources": {}}
