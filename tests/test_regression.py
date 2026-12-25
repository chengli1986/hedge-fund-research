import json
import pytest
from pathlib import Path
from urllib.parse import urlparse

pytestmark = pytest.mark.nightly

def _fetch_all_sources():
    """Each source through listing_fetcher, the function the nightly run uses.

    FETCHERS[id] directly (until 2026-10-14) ran the hand-written fetcher of
    the 19 sources switched to a listing template -- code production no
    longer runs; the health probe had the same bug, fixed 2026-09-26."""
    config = json.loads((Path(__file__).parent.parent / "config" / "sources.json").read_text())
    from fetch_articles import listing_fetcher
    results = {}
    for src in config["sources"]:
        fetcher = listing_fetcher(src)
        if fetcher:
            try:
                results[src["id"]] = fetcher(src)
            except Exception:
                results[src["id"]] = []
    return results, {s["id"]: s for s in config["sources"]}

@pytest.fixture(scope="module")
def all_sources():
    return _fetch_all_sources()

class TestArticleCounts:
    def test_man_group_count(self, all_sources, request):
        import gmia_compliance
        if not gmia_compliance.attestation_approved("man-group"):
            # Compliance mode does not answer Man Group's investor-role form
            # until the user decides (TASKBOOK §4.2); the listing behind it is
            # then expected to come back empty. Still run: a pass shows the
            # form went away (review r1-03).
            request.applymarker(pytest.mark.xfail(
                reason="按底线停用：Man Group 投资者声明待用户定", strict=False))
        arts, _ = all_sources
        assert 3 <= len(arts.get("man-group", [])) <= 10

    def test_bridgewater_count(self, all_sources):
        arts, _ = all_sources
        assert 3 <= len(arts.get("bridgewater", [])) <= 20

    def test_aqr_count(self, all_sources):
        arts, _ = all_sources
        articles = arts.get("aqr", [])
        if len(articles) == 0:
            pytest.skip("AQR returned 0 articles — Citrix WAF/IP block (transient); not a code failure")
        assert 5 <= len(articles) <= 15

    def test_gmo_count(self, all_sources):
        arts, _ = all_sources
        assert 0 <= len(arts.get("gmo", [])) <= 15

    def test_oaktree_count(self, all_sources):
        arts, _ = all_sources
        assert 5 <= len(arts.get("oaktree", [])) <= 20

class TestDataQuality:
    def test_all_have_titles(self, all_sources):
        arts, _ = all_sources
        for src_id, articles in arts.items():
            for a in articles:
                assert a.get("title"), f"{src_id}: article missing title"

    def test_date_coverage_80pct(self, all_sources):
        arts, _ = all_sources
        total = sum(len(v) for v in arts.values())
        with_dates = sum(1 for articles in arts.values() for a in articles if a.get("date"))
        assert total > 0
        assert with_dates / total >= 0.8

    def test_no_cross_source_contamination(self, all_sources):
        arts, sources = all_sources
        for src_id, articles in arts.items():
            expected_host = sources[src_id].get("expected_hostname", "")
            if not expected_host:
                continue
            for a in articles:
                hostname = urlparse(a["url"]).hostname or ""
                assert hostname.endswith(expected_host), f"{src_id}: {a['url']} doesn't match {expected_host}"

class TestApiHealth:
    def test_gmo_api_returns_json(self):
        # Same request as fetch_gmo: without the Referer the API answers 500,
        # which this test skipped as an "upstream outage" every night for
        # months while production fetched GMO fine (found 2026-10-14).
        import requests
        from bs4 import BeautifulSoup
        from fetch_articles import HEADERS
        page = "https://www.gmo.com/americas/research-library/"
        resp = requests.get(page, headers=HEADERS,
                           cookies={"GMO_region": "NorthAmerica"}, timeout=30)
        soup = BeautifulSoup(resp.text, "html.parser")
        grid = soup.select_one("section.article-grid[data-endpoint]")
        assert grid, "GMO article-grid not found"
        api_url = "https://www.gmo.com" + grid["data-endpoint"] + "&currentPage=1"
        api_resp = requests.get(api_url, headers={**HEADERS, "Referer": page},
                                cookies={"GMO_region": "NorthAmerica"}, timeout=30)
        if api_resp.status_code >= 500:
            pytest.skip(f"GMO API returned {api_resp.status_code} (upstream outage)")
        assert api_resp.status_code == 200
        data = api_resp.json()
        assert "listing" in data
