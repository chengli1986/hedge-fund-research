"""Homepage discovery holds on a block and reads Mini pages like its own (DISCOVERY-FALLBACK §4.2)."""
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import discover_fund_sites as dfs  # noqa: E402

HOME = "https://www.acme.com/"
HTML = ('<html><head><title>Acme</title>'
        '<link rel="alternate" type="application/rss+xml" href="/feed.xml"></head><body>'
        '<a href="/insights">Insights</a><a href="/research/outlook">Research</a>'
        '<a href="/careers">Careers</a></body></html>')


def seed(**kw):
    s = {"id": "acme", "name": "Acme", "status": "seed", "homepage_url": HOME}
    s.update(kw)
    return s


def test_blocked_homepage_holds_the_seed():
    cands = [seed()]
    res = {**dfs.discovery_from_html(cands[0], ""), "blocked": {
        "http_status": 403, "title": "Forbidden", "url": HOME}}
    assert dfs.apply_discovery(cands, cands[0], res) is True
    c = cands[0]
    assert c["status"] == "seed" and "research_url" not in c
    assert c["access_block"]["stage"] == "discover"
    assert c["mini_request"] == {**c["mini_request"], "kind": "page", "stage": "discover",
                                 "urls": [HOME]}


def test_fetch_error_keeps_the_original_skip():
    cands = [seed()]
    res = {"id": "acme", "homepage_url": HOME, "official_domain": "www.acme.com",
           "research_links": [], "rss_feeds": [], "error": "timed out"}
    assert dfs.apply_discovery(cands, cands[0], res) is False
    assert cands[0] == seed()


def test_discover_one_reports_a_block_page(monkeypatch):
    class Resp:
        status_code = 200
        text = "<html><title>Attention Required! | Cloudflare</title></html>"

        def raise_for_status(self):
            pass

    class Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            return Resp()
    monkeypatch.setattr(dfs.httpx, "Client", Client)
    res = dfs.discover_one(seed())
    assert res["blocked"]["http_status"] == 200 and res["error"]


def test_own_success_clears_the_block():
    cands = [seed()]
    blocked = {**dfs.discovery_from_html(cands[0], ""), "blocked": {
        "http_status": 429, "title": "", "url": HOME}}
    dfs.apply_discovery(cands, cands[0], blocked)
    dfs.apply_discovery(cands, cands[0], dfs.discovery_from_html(cands[0], HTML))
    c = cands[0]
    assert c["status"] == "discovered" and "access_block" not in c and "mini_request" not in c


def _strip(c):
    c = copy.deepcopy(c)
    for k in ("access_block", "mini_request", "status_since", "last_discovered_at", "discovery_via"):
        c.pop(k, None)
    return c


def test_mini_homepage_is_read_like_ec2():
    for html in (HTML, "<html><body>nothing here</body></html>"):
        ec2, mini = [seed()], [seed()]
        dfs.apply_discovery(ec2, ec2[0], dfs.discovery_from_html(ec2[0], html))
        dfs.apply_discovery(mini, mini[0], dfs.discovery_from_html(mini[0], html), via="mini")
        assert _strip(ec2[0]) == _strip(mini[0])
    full = [seed()]
    dfs.apply_discovery(full, full[0], dfs.discovery_from_html(full[0], HTML), via="mini")
    assert full[0]["rss_url"].endswith("/feed.xml") and full[0]["discovery_via"] == "mini"
    assert full[0]["status"] == "discovered"
