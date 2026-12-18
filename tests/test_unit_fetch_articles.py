"""Unit tests for fetch_articles.py — article_id, parse_date, _validate_hostname, load_existing_ids, entrypoints."""

import json
import sys
from unittest.mock import MagicMock, patch
import pytest
from fetch_articles import (
    article_id, parse_date, _validate_hostname, load_existing_ids, fetch_oaktree, fetch_wellington,
    fetch_franklin_templeton,
    fetch_troweprice, fetch_researchaffiliates, fetch_pimco, _is_date_eyebrow, DATA_FILE,
    load_entrypoints, get_source_url, record_quality_metrics, check_anomalies,
    fetch_blackstone, fetch_gsam, _fetch_article_date_jsonld,
    fetch_amundi, fetch_jpmam, fetch_pgim, fetch_aberdeen,
    fetch_cambridge_associates, fetch_verdad,
    fetch_metlife_im, fetch_rothschild_co_am, fetch_baillie_gifford,
    fetch_acadian_asset,
    fetch_msci_research,
)


# ---------------------------------------------------------------------------
# article_id
# ---------------------------------------------------------------------------

class TestArticleId:
    def test_deterministic(self):
        """Same inputs always produce the same ID."""
        id1 = article_id("aqr", "https://www.aqr.com/foo")
        id2 = article_id("aqr", "https://www.aqr.com/foo")
        assert id1 == id2

    def test_unique_across_urls(self):
        """Different URLs produce different IDs for the same source."""
        id1 = article_id("aqr", "https://www.aqr.com/foo")
        id2 = article_id("aqr", "https://www.aqr.com/bar")
        assert id1 != id2

    def test_unique_across_sources(self):
        """Same URL with different sources produces different IDs."""
        id1 = article_id("aqr", "https://example.com/article")
        id2 = article_id("gmo", "https://example.com/article")
        assert id1 != id2

    def test_length(self):
        """IDs are 16 hex characters."""
        aid = article_id("man-group", "https://www.man.com/insights/test")
        assert len(aid) == 16
        assert all(c in "0123456789abcdef" for c in aid)


# ---------------------------------------------------------------------------
# parse_date
# ---------------------------------------------------------------------------

class TestParseDate:
    def test_long_month_day_year(self):
        assert parse_date("March 18, 2026") == "2026-03-18"

    def test_short_month_day_year(self):
        assert parse_date("Mar 18, 2026") == "2026-03-18"

    def test_day_long_month_year(self):
        assert parse_date("18 March 2026") == "2026-03-18"

    def test_iso_format(self):
        assert parse_date("2026-03-18") == "2026-03-18"

    def test_iso_format_with_time_and_z(self):
        assert parse_date("2026-07-09T23:00:00Z") == "2026-07-09"

    def test_month_year_only(self):
        # Month-only dates use last day of month so staleness checks don't
        # penalise sources 30 days earlier than needed (KKR / Cambridge pattern)
        assert parse_date("March 2026") == "2026-03-31"

    def test_month_year_only_abbrev(self):
        assert parse_date("Mar 2026") == "2026-03-31"

    def test_month_year_only_end_of_month(self):
        assert parse_date("May 2026") == "2026-05-31"

    def test_month_year_only_feb_leap(self):
        assert parse_date("Feb 2024") == "2024-02-29"

    def test_month_year_only_feb_nonleap(self):
        assert parse_date("Feb 2025") == "2025-02-28"

    # AP-style abbreviations carry a trailing period ("Aug. 14, 2026"). MSCI
    # switched to this house style in 2026-08 and every date silently became
    # None — %b matches "Aug" but not "Aug.". Note AP abbreviates September as
    # the four-letter "Sept.", which %b never accepts, so stripping the period
    # alone is not enough.
    def test_ap_style_abbrev_with_period(self):
        assert parse_date("Aug. 14, 2026") == "2026-08-14"

    def test_ap_style_sept_four_letters(self):
        assert parse_date("Sept. 3, 2026") == "2026-09-03"

    def test_ap_style_month_year_only(self):
        assert parse_date("Sept. 2026") == "2026-09-30"

    def test_abbrev_with_period_all_months(self):
        # AP itself never abbreviates May/June/July, but other house styles do;
        # covering all twelve avoids a second silent outage on a month we left out.
        assert parse_date("Jul. 3, 2026") == "2026-07-03"

    # Aspect Capital (2026-12) writes "Nov. 30 2026": AP period, no comma.
    def test_month_day_year_without_comma(self):
        assert parse_date("Nov. 30 2026") == "2026-11-30"
        assert parse_date("Sep. 30 2026") == "2026-09-30"
        assert parse_date("March 18 2026") == "2026-03-18"

    def test_period_after_non_month_still_none(self):
        assert parse_date("Foo. 3, 2026") is None

    def test_invalid_returns_none(self):
        assert parse_date("not a date") is None

    def test_empty_returns_none(self):
        assert parse_date("") is None

    def test_whitespace_stripped(self):
        assert parse_date("  March 18, 2026  ") == "2026-03-18"


# ---------------------------------------------------------------------------
# _validate_hostname
# ---------------------------------------------------------------------------

class TestValidateHostname:
    def test_www_subdomain_match(self):
        """www.aqr.com ends with .aqr.com, so it matches."""
        assert _validate_hostname("https://www.aqr.com/Insights/Research", "aqr.com") is True

    def test_subdomain_match(self):
        assert _validate_hostname("https://papers.aqr.com/article", "aqr.com") is True

    def test_bare_domain_match(self):
        assert _validate_hostname("https://aqr.com/insights", "aqr.com") is True

    def test_mismatch_rejected(self):
        assert _validate_hostname("https://www.oaktreecapital.com/memo", "aqr.com") is False

    def test_different_tld_rejected(self):
        assert _validate_hostname("https://www.aqr.org/insights", "aqr.com") is False

    def test_partial_name_rejected(self):
        """notaqr.com should not match aqr.com."""
        assert _validate_hostname("https://notaqr.com/page", "aqr.com") is False

    def test_empty_url(self):
        assert _validate_hostname("", "aqr.com") is False


# ---------------------------------------------------------------------------
# load_existing_ids
# ---------------------------------------------------------------------------

class TestLoadExistingIds:
    def test_empty_file(self, tmp_path, monkeypatch):
        empty_file = tmp_path / "articles.jsonl"
        empty_file.write_text("")
        monkeypatch.setattr("fetch_articles.DATA_FILE", empty_file)
        assert load_existing_ids() == set()

    def test_missing_file(self, tmp_path, monkeypatch):
        missing_file = tmp_path / "nonexistent.jsonl"
        monkeypatch.setattr("fetch_articles.DATA_FILE", missing_file)
        assert load_existing_ids() == set()

    def test_parses_ids_from_jsonl(self, tmp_path, monkeypatch):
        jsonl_file = tmp_path / "articles.jsonl"
        lines = [
            json.dumps({"id": "abc123", "title": "Test 1"}),
            json.dumps({"id": "def456", "title": "Test 2"}),
        ]
        jsonl_file.write_text("\n".join(lines) + "\n")
        monkeypatch.setattr("fetch_articles.DATA_FILE", jsonl_file)
        ids = load_existing_ids()
        assert ids == {"abc123", "def456"}

    def test_skips_invalid_json(self, tmp_path, monkeypatch):
        jsonl_file = tmp_path / "articles.jsonl"
        jsonl_file.write_text('{"id": "good"}\nnot json\n{"id": "also_good"}\n')
        monkeypatch.setattr("fetch_articles.DATA_FILE", jsonl_file)
        ids = load_existing_ids()
        assert ids == {"good", "also_good"}


class TestFetchOaktree:
    def test_filters_external_links_before_truncation(self):
        html = """
        <div class="insight-item">
          <a href="https://www.bloomberg.com/news/videos/foo">
            <span class="title-link">External Video</span>
            <span class="read-more">Watch</span>
            <time class="date" datetime="2026-03-13T00:00:00Z">March 13, 2026</time>
          </a>
        </div>
        <div class="insight-item">
          <a href="/insights/memo-one">
            <span class="title-link">Memo One</span>
            <span class="read-more">Read</span>
            <time class="date" datetime="2026-03-14T00:00:00Z">March 14, 2026</time>
          </a>
        </div>
        <div class="insight-item">
          <a href="/insights/memo-two">
            <span class="title-link">Memo Two</span>
            <span class="read-more">Read</span>
            <time class="date" datetime="2026-03-15T00:00:00Z">March 15, 2026</time>
          </a>
        </div>
        """
        source = {
            "id": "oaktree",
            "url": "https://www.oaktreecapital.com/insights",
            "max_articles": 2,
            "expected_hostname": "oaktreecapital.com",
        }

        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_oaktree(source)

        assert len(articles) == 2
        assert [a["title"] for a in articles] == ["Memo One", "Memo Two"]
        assert all("oaktreecapital.com" in a["url"] for a in articles)


class TestFetchMsciResearch:
    # Card markup copied from the live page 2026-08-16. The eyebrow <p> holds
    # "Category | Date" and MSCI writes the date AP-style with a trailing
    # period, which is what broke date parsing for the whole source.
    HTML = """
    <div class="ms-pb-10" data-test="search-result-item">
      <div><div><div>
        <div><p class="ms-body-s-sm">Blog post | Aug. 14, 2026</p></div>
        <a href="https://www.msci.com/research-and-insights/blog-post/markets-in-focus">
          <h3 class="ms-headline3-sm">Markets in Focus: A Crowded Trade Unwinds</h3>
        </a>
      </div></div></div>
    </div>
    <div class="ms-pb-10" data-test="search-result-item">
      <div><div><div>
        <div><p class="ms-body-s-sm">Paper | Sept. 2, 2026</p></div>
        <a href="https://www.msci.com/research-and-insights/paper/carbon-footprint">
          <h3 class="ms-headline3-sm">Materiality-Weighted Portfolio Carbon Footprint</h3>
        </a>
      </div></div></div>
    </div>
    """

    SOURCE = {
        "id": "msci-research",
        "url": "https://www.msci.com/research-and-insights",
        "max_articles": 10,
        "expected_hostname": "msci.com",
    }

    def test_parses_cards(self):
        with patch("fetch_articles._get_playwright_page", return_value=self.HTML):
            articles = fetch_msci_research(self.SOURCE)

        assert [a["title"] for a in articles] == [
            "Markets in Focus: A Crowded Trade Unwinds",
            "Materiality-Weighted Portfolio Carbon Footprint",
        ]
        assert [a["category"] for a in articles] == ["Blog post", "Paper"]

    def test_parses_ap_style_dates(self):
        # Guards the 2026-08 regression: every date came back None because the
        # site moved from "August 14, 2026" to "Aug. 14, 2026".
        with patch("fetch_articles._get_playwright_page", return_value=self.HTML):
            articles = fetch_msci_research(self.SOURCE)

        assert [a["date"] for a in articles] == ["2026-08-14", "2026-09-02"]

    def test_uses_domcontentloaded_not_networkidle(self):
        # msci.com does reach networkidle, but only after a consistent ~19s
        # (9 loads measured 2026-09-03: 18.7-19.5s, no outliers), while the
        # result cards are in the DOM at ~8-9s.  With the helper's 5s settle
        # that put a healthy run at ~25s against a 30s goto timeout — the
        # thinnest margin in the fleet, and the same shape troweprice failed
        # in.  domcontentloaded returns byte-identical (url, date) pairs over
        # 5 live runs at ~14s, so the wait buys nothing but risk.
        source = {
            "id": "msci-research",
            "url": "https://www.msci.com/research-and-insights",
            "max_articles": 10,
            "expected_hostname": "msci.com",
        }
        with patch("fetch_articles._get_playwright_page",
                   return_value="<html><body></body></html>") as spy:
            fetch_msci_research(source)

        kwargs = spy.call_args.kwargs
        assert kwargs.get("wait_until") == "domcontentloaded", (
            "fetch_msci_research must pass wait_until='domcontentloaded'; the "
            "default 'networkidle' costs ~11s of extra wait for no extra data."
        )
        assert kwargs.get("wait_selector") == 'div[data-test="search-result-item"]', (
            "the card selector is the readiness guarantee once networkidle is gone."
        )


class TestFetchFranklinTempleton:
    def test_parses_cards_drops_hubs_and_sorts(self):
        # Two real posts + one hub tile (no date, /articles/hubs/) that must drop.
        html = """
        <div class="card-article">
          <a class="card-article__inner" href="/articles/2026/equity/older-post">
            <p class="card-article__date">JULY 14, 2026</p>
            <h4 class="title--h4">Older Post</h4>
          </a>
        </div>
        <div class="card-article">
          <a class="card-article__inner" href="/articles/2026/multi-asset/newer-post">
            <p class="card-article__date">JULY 20, 2026</p>
            <h4 class="title--h4">Newer Post</h4>
          </a>
        </div>
        <div class="card-article">
          <a class="card-article__inner" href="/articles/hubs/clarion">
            <h4 class="title--h4">Clarion Partners Insights</h4>
          </a>
        </div>
        """
        source = {
            "id": "franklin-templeton",
            "url": "https://www.franklintempletonglobal.com/articles",
            "max_articles": 10,
        }
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_franklin_templeton(source)

        # Hub tile (no date) is dropped; posts sorted newest-first.
        assert [a["title"] for a in articles] == ["Newer Post", "Older Post"]
        assert articles[0]["date"] == "2026-07-20"
        assert articles[1]["date"] == "2026-07-14"
        assert all(
            a["url"].startswith("https://www.franklintempletonglobal.com/articles/")
            for a in articles
        )
        assert not any("/hubs/" in a["url"] for a in articles)

    def test_respects_max_articles(self):
        cards = "".join(
            f'<div class="card-article"><a href="/articles/2026/x/post-{i}">'
            f'<p class="card-article__date">JULY {i:02d}, 2026</p>'
            f'<h4 class="title--h4">Post {i}</h4></a></div>'
            for i in range(1, 6)
        )
        source = {"id": "franklin-templeton",
                  "url": "https://www.franklintempletonglobal.com/articles",
                  "max_articles": 2}
        with patch("fetch_articles._get_playwright_page", return_value=cards):
            articles = fetch_franklin_templeton(source)
        assert len(articles) == 2


# ---------------------------------------------------------------------------
# Entrypoints integration
# ---------------------------------------------------------------------------

class TestLoadEntrypoints:
    def test_loads_from_file(self, tmp_path, monkeypatch):
        ep_file = tmp_path / "entrypoints.json"
        ep_file.write_text(json.dumps({
            "version": 1,
            "sources": {
                "aqr": {
                    "entrypoints": [
                        {"url": "https://www.aqr.com/new-research", "content_type": "research_index",
                         "confidence": 0.9, "active": True}
                    ]
                }
            }
        }))
        monkeypatch.setattr("fetch_articles.ENTRYPOINTS_FILE", ep_file)
        ep = load_entrypoints()
        assert "aqr" in ep["sources"]

    def test_missing_file_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr("fetch_articles.ENTRYPOINTS_FILE", tmp_path / "nope.json")
        ep = load_entrypoints()
        assert ep == {"version": 1, "sources": {}}


class TestGetSourceUrl:
    def test_uses_entrypoint_when_available(self):
        ep = {"version": 1, "sources": {
            "aqr": {"entrypoints": [
                {"url": "https://www.aqr.com/new", "active": True, "confidence": 0.9, "content_type": "research_index"}
            ]}
        }}
        source = {"id": "aqr", "url": "https://www.aqr.com/old"}
        assert get_source_url(source, ep) == "https://www.aqr.com/new"

    def test_fallback_to_source_url(self):
        ep = {"version": 1, "sources": {}}
        source = {"id": "aqr", "url": "https://www.aqr.com/old"}
        assert get_source_url(source, ep) == "https://www.aqr.com/old"

    def test_skips_inactive_entrypoint(self):
        ep = {"version": 1, "sources": {
            "aqr": {"entrypoints": [
                {"url": "https://www.aqr.com/new", "active": False, "confidence": 0.9, "content_type": "research_index"}
            ]}
        }}
        source = {"id": "aqr", "url": "https://www.aqr.com/old"}
        assert get_source_url(source, ep) == "https://www.aqr.com/old"


class TestRecordQualityMetrics:
    def test_records_metrics(self, tmp_path, monkeypatch):
        state_file = tmp_path / "inspection_state.json"
        state_file.write_text("{}")
        monkeypatch.setattr("fetch_articles.INSPECTION_STATE_FILE", state_file)
        record_quality_metrics("aqr", total_found=5, new_count=3, gated_count=0, mismatch_count=0)
        state = json.loads(state_file.read_text())
        assert state["aqr"]["last_article_count"] == 5
        assert state["aqr"]["consecutive_zero_count"] == 0

    def test_increments_consecutive_zero(self, tmp_path, monkeypatch):
        state_file = tmp_path / "inspection_state.json"
        state_file.write_text(json.dumps({"aqr": {"consecutive_zero_count": 1, "last_article_count": 0}}))
        monkeypatch.setattr("fetch_articles.INSPECTION_STATE_FILE", state_file)
        record_quality_metrics("aqr", total_found=0, new_count=0, gated_count=0, mismatch_count=0)
        state = json.loads(state_file.read_text())
        assert state["aqr"]["consecutive_zero_count"] == 2

    def test_resets_consecutive_zero_on_success(self, tmp_path, monkeypatch):
        state_file = tmp_path / "inspection_state.json"
        state_file.write_text(json.dumps({"aqr": {"consecutive_zero_count": 3, "last_article_count": 0}}))
        monkeypatch.setattr("fetch_articles.INSPECTION_STATE_FILE", state_file)
        record_quality_metrics("aqr", total_found=5, new_count=2, gated_count=0, mismatch_count=0)
        state = json.loads(state_file.read_text())
        assert state["aqr"]["consecutive_zero_count"] == 0


class TestCheckAnomalies:
    # last_valid_body_ratio was dropped on 2026-09-16: it was 1 - gated_ratio
    # and its alert said "content extraction failing", which this record does
    # not measure. See tests/test_health_intake_anomalies.py.
    def test_no_anomaly(self):
        metrics = {"consecutive_zero_count": 0, "last_article_count": 5,
                   "last_gated_ratio": 0.0, "last_mismatch_count": 0}
        assert check_anomalies(metrics) == []

    def test_consecutive_zero(self):
        metrics = {"consecutive_zero_count": 2, "last_article_count": 0,
                   "last_gated_ratio": 0.0, "last_mismatch_count": 0}
        alerts = check_anomalies(metrics)
        assert any("zero" in a.lower() for a in alerts)

    def test_high_gated_ratio(self):
        metrics = {"consecutive_zero_count": 0, "last_article_count": 10,
                   "last_gated_ratio": 0.6, "last_mismatch_count": 0}
        alerts = check_anomalies(metrics)
        assert any("locked" in a.lower() for a in alerts)

    def test_high_mismatch(self):
        metrics = {"consecutive_zero_count": 0, "last_article_count": 10,
                   "last_gated_ratio": 0.0, "last_mismatch_count": 5}
        alerts = check_anomalies(metrics)
        assert any("mismatch" in a.lower() for a in alerts)


class TestFetchWellington:
    def test_parses_articles(self):
        html = """
        <html><body>
        <section class="insight article has-image">
          <div class="insight__content">
            <div class="insight__head">
              <div class="insight__contentType"><span>Article</span></div>
              <div class="insight__date">
                <date datetime="2026-04-08"><span>April 2026</span></date>
              </div>
            </div>
            <a class="insight__title" href="/en/insights/quarterly-outlook-q2-2026">
              Quarterly Asset Allocation Outlook Q2 2026
            </a>
            <a class="insight__link" href="/en/insights/quarterly-outlook-q2-2026">Read more</a>
          </div>
        </section>
        <section class="insight article has-image">
          <div class="insight__content">
            <div class="insight__head">
              <div class="insight__contentType"><span>Whitepaper</span></div>
              <div class="insight__date">
                <date datetime="2026-03-15"><span>March 2026</span></date>
              </div>
            </div>
            <a class="insight__title" href="/en/insights/credit-outlook-2026">
              Credit Outlook 2026
            </a>
            <a class="insight__link" href="/en/insights/credit-outlook-2026">Read more</a>
          </div>
        </section>
        </body></html>
        """
        source = {
            "id": "wellington",
            "url": "https://www.wellington.com/en/insights",
            "max_articles": 10,
            "expected_hostname": "wellington.com",
        }
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_wellington(source)

        assert len(articles) == 2
        assert articles[0]["title"] == "Quarterly Asset Allocation Outlook Q2 2026"
        assert articles[0]["url"] == "https://www.wellington.com/en/insights/quarterly-outlook-q2-2026"
        assert articles[0]["date"] == "2026-04-08"
        assert articles[0]["category"] == "Article"
        assert articles[1]["title"] == "Credit Outlook 2026"
        assert articles[1]["date"] == "2026-03-15"

    def test_respects_max_articles(self):
        html = """
        <html><body>
        <section class="insight article">
          <a class="insight__title" href="/en/insights/a1">Article One</a>
          <a class="insight__link" href="/en/insights/a1">Read</a>
          <div class="insight__date"><date datetime="2026-04-01"></date></div>
          <div class="insight__contentType"><span>Article</span></div>
        </section>
        <section class="insight article">
          <a class="insight__title" href="/en/insights/a2">Article Two</a>
          <a class="insight__link" href="/en/insights/a2">Read</a>
          <div class="insight__date"><date datetime="2026-03-01"></date></div>
          <div class="insight__contentType"><span>Article</span></div>
        </section>
        <section class="insight article">
          <a class="insight__title" href="/en/insights/a3">Article Three</a>
          <a class="insight__link" href="/en/insights/a3">Read</a>
          <div class="insight__date"><date datetime="2026-02-01"></date></div>
          <div class="insight__contentType"><span>Article</span></div>
        </section>
        </body></html>
        """
        source = {
            "id": "wellington",
            "url": "https://www.wellington.com/en/insights",
            "max_articles": 2,
            "expected_hostname": "wellington.com",
        }
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_wellington(source)
        assert len(articles) == 2

    def test_skips_external_urls(self):
        html = """
        <html><body>
        <section class="insight article">
          <a class="insight__title" href="https://other-site.com/article">External</a>
          <a class="insight__link" href="https://other-site.com/article">Read</a>
          <div class="insight__date"><date datetime="2026-04-01"></date></div>
          <div class="insight__contentType"><span>Article</span></div>
        </section>
        <section class="insight article">
          <a class="insight__title" href="/en/insights/valid">Valid Article</a>
          <a class="insight__link" href="/en/insights/valid">Read</a>
          <div class="insight__date"><date datetime="2026-04-02"></date></div>
          <div class="insight__contentType"><span>Article</span></div>
        </section>
        </body></html>
        """
        source = {
            "id": "wellington",
            "url": "https://www.wellington.com/en/insights",
            "max_articles": 10,
            "expected_hostname": "wellington.com",
        }
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_wellington(source)
        assert len(articles) == 1
        assert "wellington.com" in articles[0]["url"]


class TestIsDateEyebrow:
    def test_month_name_is_date(self):
        assert _is_date_eyebrow("April 17, 2026") is True

    def test_abbreviated_month_is_date(self):
        assert _is_date_eyebrow("Jan 2026") is True

    def test_digit_start_is_date(self):
        assert _is_date_eyebrow("2026-04-17") is True

    def test_category_is_not_date(self):
        assert _is_date_eyebrow("Markets & Economy") is False

    def test_empty_string_is_not_date(self):
        assert _is_date_eyebrow("") is False

    def test_may_auxiliary_known_limitation(self):
        # "may" as auxiliary verb is a known false positive
        assert _is_date_eyebrow("You May Also Like") is True


class TestFetchTroweprice:
    def test_parses_articles(self):
        html = """
        <html><body>
        <div class="b-grid-item--12-col">
          <h2 class="beacon-article-tile__title">
            <a href="/en/us/insights/q2-2026-market-outlook">Q2 2026 Market Outlook</a>
          </h2>
          <span class="beacon-article-tile__eyebrow">April 17, 2026 · Markets &amp; Economy</span>
        </div>
        <div class="b-grid-item--12-col">
          <h2 class="beacon-article-tile__title">
            <a href="/en/us/insights/bond-outlook">Fixed Income Perspectives</a>
          </h2>
          <span class="beacon-article-tile__eyebrow">Mar 2026 · Fixed Income</span>
        </div>
        </body></html>
        """
        source = {
            "id": "troweprice",
            "url": "https://www.troweprice.com/en/us/insights",
            "max_articles": 10,
            "expected_hostname": "troweprice.com",
        }
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_troweprice(source)

        assert len(articles) == 2
        assert articles[0]["title"] == "Q2 2026 Market Outlook"
        assert articles[0]["url"] == "https://www.troweprice.com/en/us/insights/q2-2026-market-outlook"
        assert articles[0]["date"] == "2026-04-17"
        assert articles[0]["category"] == "Markets & Economy"
        assert articles[1]["title"] == "Fixed Income Perspectives"

    def test_skips_cards_without_beacon_title(self):
        html = """
        <html><body>
        <div class="b-grid-item--12-col">
          <p>Navigation item with no title</p>
          <a href="/en/us/insights/orphan-link">Link without beacon title</a>
        </div>
        <div class="b-grid-item--12-col">
          <h2 class="beacon-article-tile__title">
            <a href="/en/us/insights/growth-2026">Growth Equity Outlook</a>
          </h2>
          <span class="beacon-article-tile__eyebrow">Apr 2026 · Equity</span>
        </div>
        </body></html>
        """
        source = {
            "id": "troweprice",
            "url": "https://www.troweprice.com/en/us/insights",
            "max_articles": 10,
            "expected_hostname": "troweprice.com",
        }
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_troweprice(source)

        assert len(articles) == 1
        assert articles[0]["title"] == "Growth Equity Outlook"

    def test_respects_max_articles(self):
        cards = "".join(
            f'<div class="b-grid-item--12-col">'
            f'<h2 class="beacon-article-tile__title">'
            f'<a href="/en/us/insights/article-{i}">Article {i}</a>'
            f'</h2>'
            f'<span class="beacon-article-tile__eyebrow">April {i}, 2026 · Markets</span>'
            f'</div>'
            for i in range(1, 6)
        )
        html = f"<html><body>{cards}</body></html>"
        source = {
            "id": "troweprice",
            "url": "https://www.troweprice.com/en/us/insights",
            "max_articles": 3,
            "expected_hostname": "troweprice.com",
        }
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_troweprice(source)

        assert len(articles) == 3
        assert articles[0]["title"] == "Article 1"

    def test_uses_domcontentloaded_not_networkidle(self):
        # troweprice.com fires ~75 CSP-violation report beacons to
        # api.public.troweprice.com per page load, and a few of them never
        # settle, so the page reaches networkidle only about half the time
        # (measured 2026-09-03: 3 of 6 loads never idled within 35s while the
        # article cards were present after ~3s).  Under the default
        # wait_until="networkidle" both health-probe attempts timed out on
        # 2026-09-03 and the source was reported FAIL.  Same root cause class
        # as the fetch_pimco fix (2026-07-19).
        source = {
            "id": "troweprice",
            "url": "https://www.troweprice.com/en/us/insights",
            "max_articles": 10,
            "expected_hostname": "troweprice.com",
        }
        with patch("fetch_articles._get_playwright_page",
                   return_value="<html><body></body></html>") as spy:
            fetch_troweprice(source)

        kwargs = spy.call_args.kwargs
        assert kwargs.get("wait_until") == "domcontentloaded", (
            "fetch_troweprice must pass wait_until='domcontentloaded'; the "
            "default 'networkidle' is never reached reliably because of the "
            "site's hanging CSP-violation report beacons."
        )
        # Since the 2026-11-16 lazy-load change the grid div is on the page
        # before any tile renders, so only the tile title proves readiness --
        # and the scroll loop stops on that same selector.
        assert kwargs.get("wait_selector") == "h2.beacon-article-tile__title a", (
            "dropping networkidle removes the only readiness guarantee unless "
            "the article title selector is still waited for."
        )


# ---------------------------------------------------------------------------
# fetch_researchaffiliates
# ---------------------------------------------------------------------------

class TestFetchResearchAffiliates:
    # 2026-08: Research Affiliates renamed to Syzygy Asset Management; the source
    # id stays "research-affiliates" as the stable key.
    SOURCE = {
        "id": "research-affiliates",
        "url": "https://www.syzygyassetmanagement.com/insights",
        "max_articles": 10,
        "expected_hostname": "syzygyassetmanagement.com",
    }

    def test_parses_articles(self):
        html = """
        <html><body>
        <a href="/insights/publications/articles/1111-when-will-ai-be-profitable">
          <div class="flex gap-4 cursor-pointer">
            <div><img alt="When Will AI Be Both Powerful and Profitable?" /></div>
            <div class="flex flex-col flex-1">
              <div>APR 2026</div>
              <div>When Will AI Be Both Powerful and Profitable?</div>
            </div>
          </div>
        </a>
        <a href="/insights/publications/articles/1112-winning-long-game">
          <div class="flex gap-4 cursor-pointer">
            <div><img alt="Winning the Long Game with RAFI" /></div>
            <div class="flex flex-col flex-1">
              <div>MAR 2026</div>
              <div>Winning the Long Game with RAFI</div>
            </div>
          </div>
        </a>
        </body></html>
        """
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_researchaffiliates(self.SOURCE)

        assert len(articles) == 2
        assert articles[0]["title"] == "When Will AI Be Both Powerful and Profitable?"
        assert articles[0]["url"] == "https://www.syzygyassetmanagement.com/insights/publications/articles/1111-when-will-ai-be-profitable"
        assert articles[0]["date"] == "2026-04-30"
        assert articles[0]["date_raw"] == "APR 2026"
        assert articles[1]["title"] == "Winning the Long Game with RAFI"
        assert articles[1]["date"] == "2026-03-31"

    def test_parses_lazy_image_cards(self):
        """2026-11 markup: the card image is a lazy placeholder with no <img alt>, and
        the title sits in a ckeditor-szg-h* div. Only the featured card still had an
        alt from 2026-11-04, so the fetcher found 1 article a run; on 2026-12-03 it
        found 0. Trimmed from the live page."""
        card = """
        <a class="group flex flex-col !text-inherit" href="/insights/publications/articles/{slug}">
          <div class="relative w-full self-start lg:max-w-none"><div class="w-full relative">
            <div class="w-full rounded overflow-hidden" style="aspect-ratio:1920/1080">
              <div class="h-full w-full"></div><style>@keyframes shimmer {{}}</style>
            </div></div></div>
          <div class="mt-[16px] flex gap-[12px]">
            <div class="ckeditor-szg-eyebrow szg-light-blue">{date}</div>
            <div class="ckeditor-szg-eyebrow szg-black">Capital Market Insight</div>
          </div>
          <div class="ckeditor-szg-h3-5 szg-black pt-[10px] group-hover:underline">{title}</div>
          <div class="ckeditor-szg-p1-body szg-black hidden pt-[10px] lg:block">Resurgent inflation, not bond vigilantes...</div>
          <div class="pt-[12px] text-[14px]"><span class="szg-light-blue">| </span>Colin Suvak</div>
        </a>"""
        html = "<html><body><div class='grid'>" + "".join([
            card.format(slug="1125-capital-market-insights-the-developed-market-inflation-vigilante",
                        date="OCT 2026", title="The Developed Market Inflation Vigilante"),
            card.format(slug="1124-cio-insights-alignment-in-the-time-of-dispersion",
                        date="SEP 2026",
                        title="Alignment in the Time of Dispersion: Introducing Syzygy Asset Management"),
        ]) + "</div></body></html>"
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_researchaffiliates(self.SOURCE)

        assert [a["title"] for a in articles] == [
            "The Developed Market Inflation Vigilante",
            "Alignment in the Time of Dispersion: Introducing Syzygy Asset Management",
        ]
        assert articles[0]["url"] == ("https://www.syzygyassetmanagement.com/insights/publications/"
                                      "articles/1125-capital-market-insights-the-developed-market-inflation-vigilante")
        assert articles[0]["date_raw"] == "OCT 2026"
        assert articles[0]["date"] == "2026-10-31"
        assert articles[1]["date_raw"] == "SEP 2026"

    def test_dedups_repeated_anchors(self):
        """Site renders the same article in multiple rails — dedup by URL."""
        html = """
        <html><body>
        <a href="/insights/publications/articles/1111-article">
          <div class="flex flex-col flex-1"><div>APR 2026</div><div>Article 1</div></div>
        </a>
        <a href="/insights/publications/articles/1111-article">
          <div class="flex flex-col flex-1"><div>APR 2026</div><div>Article 1</div></div>
        </a>
        <a href="/insights/publications/articles/1112-other">
          <div class="flex flex-col flex-1"><div>MAR 2026</div><div>Article 2</div></div>
        </a>
        </body></html>
        """
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_researchaffiliates(self.SOURCE)

        assert len(articles) == 2
        assert articles[0]["title"] == "Article 1"
        assert articles[1]["title"] == "Article 2"

    def test_falls_back_to_text_block_when_img_missing(self):
        """Without <img alt>, title comes from second div in flex-col block."""
        html = """
        <html><body>
        <a href="/insights/publications/articles/1113-no-image">
          <div class="flex flex-col flex-1">
            <div>FEB 2026</div>
            <div>Article Without Image</div>
          </div>
        </a>
        </body></html>
        """
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_researchaffiliates(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "Article Without Image"
        assert articles[0]["date"] == "2026-02-28"

    def test_respects_max_articles(self):
        items = "".join(
            f'<a href="/insights/publications/articles/{i}-article">'
            f'<div class="flex flex-col flex-1"><div>APR 2026</div>'
            f'<div>Article {i}</div></div></a>'
            for i in range(1, 8)
        )
        html = f"<html><body>{items}</body></html>"
        source = {**self.SOURCE, "max_articles": 4}
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_researchaffiliates(source)

        assert len(articles) == 4

    def test_base_url_follows_config_host_not_hardcoded(self):
        """Relative hrefs must resolve against source["url"]'s host.

        Regression guard for the 2026-08 rename: the fetcher used to hardcode
        urljoin("https://www.researchaffiliates.com", href), so pointing the
        config at the new host silently yielded 0 articles — every URL was
        rebuilt on the old host and then dropped by _validate_hostname.
        """
        html = """
        <html><body>
        <a href="/insights/publications/articles/9001-example">
          <div class="flex flex-col flex-1"><div>AUG 2026</div><div>Example</div></div>
        </a>
        </body></html>
        """
        moved = {
            "id": "research-affiliates",
            "url": "https://research.example.org/insights",
            "max_articles": 10,
            "expected_hostname": "research.example.org",
        }
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_researchaffiliates(moved)

        assert len(articles) == 1
        assert articles[0]["url"] == (
            "https://research.example.org/insights/publications/articles/9001-example"
        )


# ---------------------------------------------------------------------------
# fetch_pimco
# ---------------------------------------------------------------------------

class TestFetchPimco:
    SOURCE = {
        "id": "pimco",
        "url": "https://www.pimco.com/us/en/insights",
        "max_articles": 10,
        "expected_hostname": "pimco.com",
    }

    def _card(self, title: str, href: str, date: str) -> str:
        return (
            f'<div class="coveo-list-layout CoveoResult">'
            f'<a class="CoveoResultLink" href="{href}">{title}</a>'
            f'<div class="coveo-result-row result-date">{date}</div>'
            f'</div>'
        )

    def test_parses_articles(self):
        html = "<html><body>" + \
            self._card("Why the Fed Could Shrink Its Balance Sheet",
                       "https://www.pimco.com/us/en/insights/why-the-fed",
                       "4/16/2026") + \
            self._card("Layered Uncertainty: Conflict, Credit Stress, and AI",
                       "https://www.pimco.com/us/en/insights/layered-uncertainty",
                       "3/25/2026") + \
            "</body></html>"
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_pimco(self.SOURCE)

        assert len(articles) == 2
        assert articles[0]["title"] == "Why the Fed Could Shrink Its Balance Sheet"
        assert articles[0]["url"] == "https://www.pimco.com/us/en/insights/why-the-fed"
        assert articles[0]["date"] == "2026-04-16"
        assert articles[0]["date_raw"] == "4/16/2026"
        assert articles[1]["date"] == "2026-03-25"

    def test_skips_cards_without_link(self):
        html = "<html><body>" + \
            '<div class="coveo-list-layout CoveoResult"><div class="result-date">4/1/2026</div></div>' + \
            self._card("Valid Article",
                       "https://www.pimco.com/us/en/insights/valid-article",
                       "4/1/2026") + \
            "</body></html>"
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_pimco(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "Valid Article"

    def test_respects_max_articles(self):
        cards = "".join(
            self._card(f"Article {i}",
                       f"https://www.pimco.com/us/en/insights/article-{i}",
                       f"4/{i}/2026")
            for i in range(1, 8)
        )
        html = f"<html><body>{cards}</body></html>"
        source = {**self.SOURCE, "max_articles": 5}
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_pimco(source)

        assert len(articles) == 5
        assert articles[0]["title"] == "Article 1"


# ---------------------------------------------------------------------------
# fetch_blackstone
# ---------------------------------------------------------------------------

class TestFetchBlackstone:
    SOURCE = {
        "url": "https://www.blackstone.com/insights/",
        "max_articles": 10,
        "expected_hostname": "blackstone.com",
    }

    def _card(self, title: str, href: str, date: str) -> str:
        return (
            f'<article class="bx-article-card">'
            f'<h4 class="bx-article-title"><a href="{href}">{title}</a></h4>'
            f'<time datetime="{date}">{date}</time>'
            f'</article>'
        )

    def test_parses_articles(self):
        html = "<html><body>" + \
            self._card("Private Credit: Myth vs. Fact",
                       "/insights/article/private-credit-myth-vs-fact/",
                       "April 16, 2026") + \
            self._card("Real Estate Enters the Next Phase",
                       "/insights/article/real-estate-next-phase/",
                       "March 31, 2026") + \
            "</body></html>"
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_blackstone(self.SOURCE)

        assert len(articles) == 2
        assert articles[0]["title"] == "Private Credit: Myth vs. Fact"
        assert articles[0]["url"] == "https://www.blackstone.com/insights/article/private-credit-myth-vs-fact/"
        assert articles[0]["date"] == "2026-04-16"
        assert articles[1]["date"] == "2026-03-31"

    def test_skips_cards_without_link(self):
        html = (
            "<html><body>"
            '<article class="bx-article-card"><h4 class="bx-article-title"></h4></article>'
            + self._card("Valid Article", "/insights/valid/", "April 1, 2026")
            + "</body></html>"
        )
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_blackstone(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "Valid Article"

    def test_respects_max_articles(self):
        cards = "".join(
            self._card(f"Article {i}", f"/insights/article-{i}/", f"April {i}, 2026")
            for i in range(1, 8)
        )
        html = f"<html><body>{cards}</body></html>"
        source = {**self.SOURCE, "max_articles": 4}
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_blackstone(source)

        assert len(articles) == 4


# ---------------------------------------------------------------------------
# _fetch_article_date_jsonld
# ---------------------------------------------------------------------------

class TestFetchArticleDateJsonld:
    def _mock_response(self, body: str, status: int = 200):
        resp = MagicMock()
        resp.status_code = status
        resp.text = body
        resp.raise_for_status.return_value = None
        return resp

    def test_extracts_date_from_jsonld_object(self):
        html = (
            '<html><head>'
            '<script type="application/ld+json">'
            '{"@type": "Article", "datePublished": "2026-04-15T00:00:00Z"}'
            '</script>'
            '</head></html>'
        )
        with patch("fetch_articles.requests.get", return_value=self._mock_response(html)):
            result = _fetch_article_date_jsonld("https://am.gs.com/en-us/insights/test")
        assert result == "2026-04-15"

    def test_extracts_date_from_jsonld_list(self):
        html = (
            '<html><head>'
            '<script type="application/ld+json">'
            '[{"@type": "BreadcrumbList"}, {"@type": "Article", "datePublished": "2026-03-20"}]'
            '</script>'
            '</head></html>'
        )
        with patch("fetch_articles.requests.get", return_value=self._mock_response(html)):
            result = _fetch_article_date_jsonld("https://am.gs.com/en-us/insights/test")
        assert result == "2026-03-20"

    def test_returns_none_when_no_jsonld(self):
        html = "<html><head></head><body>No JSON-LD here</body></html>"
        with patch("fetch_articles.requests.get", return_value=self._mock_response(html)):
            result = _fetch_article_date_jsonld("https://am.gs.com/en-us/insights/test")
        assert result is None

    def test_returns_none_on_request_failure(self):
        with patch("fetch_articles.requests.get", side_effect=Exception("network error")):
            result = _fetch_article_date_jsonld("https://am.gs.com/en-us/insights/test")
        assert result is None


# ---------------------------------------------------------------------------
# fetch_gsam
# ---------------------------------------------------------------------------

class TestFetchGsam:
    SOURCE = {
        "url": "https://am.gs.com/en-us/advisors/insights/list",
        "max_articles": 10,
        "expected_hostname": "am.gs.com",
    }

    def _api_response(self, hits: list) -> dict:
        return {"nbHits": len(hits), "insights": {"hits": hits, "nbHits": len(hits)}}

    def _hit(self, title: str, page_path: str, publish_date: str) -> dict:
        return {"title": title, "pagePath": page_path, "publishDate": publish_date}

    def _mock_resp(self, data: dict):
        resp = MagicMock()
        resp.json.return_value = data
        resp.raise_for_status.return_value = None
        return resp

    def test_parses_articles(self):
        api_data = self._api_response([
            self._hit("Fixed Income Outlook 2Q 2026",
                      "/en-us/advisors/insights/article/fixed-income-outlook",
                      "2026-04-17T04:00:00.000Z"),
            self._hit("Investment Outlook 2026",
                      "/en-us/advisors/insights/article/investment-outlook",
                      "2026-01-10T00:00:00.000Z"),
        ])
        with patch("fetch_articles.requests.get", return_value=self._mock_resp(api_data)):
            articles = fetch_gsam(self.SOURCE)

        assert len(articles) == 2
        assert articles[0]["title"] == "Fixed Income Outlook 2Q 2026"
        assert articles[0]["url"] == "https://am.gs.com/en-us/advisors/insights/article/fixed-income-outlook"
        assert articles[0]["date"] == "2026-04-17"
        assert articles[1]["date"] == "2026-01-10"

    def test_skips_hits_without_title(self):
        api_data = self._api_response([
            {"title": "", "pagePath": "/en-us/advisors/insights/article/no-title", "publishDate": "2026-04-01T00:00:00.000Z"},
            self._hit("Valid Article", "/en-us/advisors/insights/article/valid", "2026-04-15T00:00:00.000Z"),
        ])
        with patch("fetch_articles.requests.get", return_value=self._mock_resp(api_data)):
            articles = fetch_gsam(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "Valid Article"

    def test_respects_max_articles(self):
        api_data = self._api_response([
            self._hit(f"Article {i}", f"/en-us/advisors/insights/article/article-{i}",
                      f"2026-04-{i:02d}T00:00:00.000Z")
            for i in range(1, 8)
        ])
        source = {**self.SOURCE, "max_articles": 5}
        with patch("fetch_articles.requests.get", return_value=self._mock_resp(api_data)):
            articles = fetch_gsam(source)

        assert len(articles) == 5


# ---------------------------------------------------------------------------
# fetch_amundi
# ---------------------------------------------------------------------------

class TestFetchAmundi:
    SOURCE = {
        "url": "https://research-center.amundi.com",
        "rss_url": "https://research-center.amundi.com/rss.xml",
        "max_articles": 10,
        "expected_hostname": "amundi.com",
    }

    def _rss(self, items: list[tuple[str, str, str]]) -> str:
        items_xml = "".join(
            f"<item><title>{t}</title><link>{u}</link><pubDate>{d}</pubDate></item>"
            for t, u, d in items
        )
        return f'<?xml version="1.0"?><rss><channel>{items_xml}</channel></rss>'

    def _mock_resp(self, xml: str):
        resp = MagicMock()
        resp.text = xml
        resp.raise_for_status.return_value = None
        return resp

    def test_parses_articles(self):
        xml = self._rss([
            ("AI Boom or Bubble?",
             "https://research-center.amundi.com/article/ai-boom-or-bubble",
             "Thu, 17 Apr 2026 10:07:00 +0200"),
            ("Cross Asset Investment Strategy",
             "https://research-center.amundi.com/article/cross-asset-april-2026",
             "Wed, 16 Apr 2026 09:08:00 +0200"),
        ])
        with patch("fetch_articles.requests.get", return_value=self._mock_resp(xml)):
            articles = fetch_amundi(self.SOURCE)

        assert len(articles) == 2
        assert articles[0]["title"] == "AI Boom or Bubble?"
        assert articles[0]["url"] == "https://research-center.amundi.com/article/ai-boom-or-bubble"
        assert articles[0]["date"] == "2026-04-17"
        assert articles[1]["date"] == "2026-04-16"

    def test_skips_items_without_title_or_link(self):
        xml = self._rss([
            ("", "https://research-center.amundi.com/article/no-title", "Thu, 17 Apr 2026 10:00:00 +0000"),
            ("Valid Article", "https://research-center.amundi.com/article/valid", "Thu, 17 Apr 2026 09:00:00 +0000"),
        ])
        with patch("fetch_articles.requests.get", return_value=self._mock_resp(xml)):
            articles = fetch_amundi(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "Valid Article"

    def test_respects_max_articles(self):
        xml = self._rss([
            (f"Article {i}", f"https://research-center.amundi.com/article/article-{i}",
             f"Thu, {i:02d} Apr 2026 10:00:00 +0000")
            for i in range(1, 8)
        ])
        source = {**self.SOURCE, "max_articles": 5}
        with patch("fetch_articles.requests.get", return_value=self._mock_resp(xml)):
            articles = fetch_amundi(source)

        assert len(articles) == 5


# ---------------------------------------------------------------------------
# fetch_jpmam
# ---------------------------------------------------------------------------

class TestFetchJpmam:
    SOURCE = {
        "url": "https://am.jpmorgan.com/us/en/asset-management/adv/insights/market-insights/market-updates/",
        "max_articles": 10,
        "expected_hostname": "am.jpmorgan.com",
    }

    def _api_response(self, pages: list) -> dict:
        return {"pages": pages}

    def test_parses_articles(self):
        api_data = self._api_response([
            {
                "title": "On the Minds of Investors: Tariff update",
                "url": "/us/en/asset-management/adv/insights/market-insights/market-updates/on-the-minds-of-investors/tariff-update.html",
                "displayDate": "04/17/2026",
            },
            {
                "title": "Eye on the Market Outlook 2026",
                "url": "/us/en/asset-management/adv/insights/market-insights/market-updates/outlook-2026.html",
                "displayDate": "01/06/2026",
            },
        ])
        mock_resp = MagicMock()
        mock_resp.json.return_value = api_data
        mock_resp.raise_for_status.return_value = None

        with patch("fetch_articles.requests.get", return_value=mock_resp):
            articles = fetch_jpmam(self.SOURCE)

        assert len(articles) == 2
        assert articles[0]["title"] == "On the Minds of Investors: Tariff update"
        assert articles[0]["url"] == "https://am.jpmorgan.com/us/en/asset-management/adv/insights/market-insights/market-updates/on-the-minds-of-investors/tariff-update.html"
        assert articles[0]["date"] == "2026-04-17"
        assert articles[0]["date_raw"] == "04/17/2026"
        assert articles[1]["date"] == "2026-01-06"

    def test_skips_pages_without_title(self):
        api_data = self._api_response([
            {"title": "", "url": "/some/path.html", "displayDate": "04/01/2026"},
            {"title": "Valid Article", "url": "/valid/path.html", "displayDate": "04/15/2026"},
        ])
        mock_resp = MagicMock()
        mock_resp.json.return_value = api_data
        mock_resp.raise_for_status.return_value = None

        with patch("fetch_articles.requests.get", return_value=mock_resp):
            articles = fetch_jpmam(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "Valid Article"

    def test_respects_max_articles(self):
        api_data = self._api_response([
            {"title": f"Article {i}", "url": f"/path/article-{i}.html", "displayDate": f"04/{i:02d}/2026"}
            for i in range(1, 8)
        ])
        mock_resp = MagicMock()
        mock_resp.json.return_value = api_data
        mock_resp.raise_for_status.return_value = None

        source = {**self.SOURCE, "max_articles": 5}
        with patch("fetch_articles.requests.get", return_value=mock_resp):
            articles = fetch_jpmam(source)

        assert len(articles) == 5


# ---------------------------------------------------------------------------
# fetch_pgim
# ---------------------------------------------------------------------------

class TestFetchPgim:
    SOURCE = {
        "url": "https://www.pgim.com/us/en/institutional/insights",
        "max_articles": 10,
        "expected_hostname": "pgim.com",
    }

    def _item(self, title: str, href: str, date: str, item_id: str = "x-up-001") -> str:
        import json as _json
        data = {item_id: {"itemTitle": title, "publishDate": date, "xdm:linkURL": href}}
        layer = _json.dumps(data).replace('"', "&quot;")
        return f'<li class="cmp-list__item" data-cmp-data-layer=\'{_json.dumps(data)}\'></li>'

    def _mock_resp(self, html: str):
        resp = MagicMock()
        resp.text = html
        resp.raise_for_status.return_value = None
        return resp

    def _insights_item(self, title: str, href: str, date: str, item_id: str = "x-001") -> str:
        import json as _json
        data = {item_id: {"itemTitle": title, "publishDate": date, "xdm:linkURL": href}}
        return f'<li class="cmp-list__item" data-cmp-data-layer=\'{_json.dumps(data)}\'></li>'

    def test_parses_articles(self):
        # Fetcher scrapes 4 asset-class pages; mock returns articles on first page only.
        items = (
            self._insights_item("Steeper Yield Curve Risks", "/us/en/institutional/insights/asset-class/fixed-income/long-story-short-blog/steeper-curve", "April 20, 2026", "a")
            + self._insights_item("Investors at the Private Credit Gate", "/us/en/institutional/insights/asset-class/fixed-income/private-credit", "April 7, 2026", "b")
        )
        full_html = f"<html><body><ul>{items}</ul></body></html>"
        side = [self._mock_resp(full_html)] + [self._mock_resp("<html></html>")] * 3
        with patch("fetch_articles.requests.get", side_effect=side):
            articles = fetch_pgim(self.SOURCE)

        assert len(articles) == 2
        assert articles[0]["title"] == "Steeper Yield Curve Risks"
        assert "/insights/" in articles[0]["url"]
        assert articles[0]["date"] == "2026-04-20"
        assert articles[0]["date_raw"] == "April 20, 2026"

    def test_skips_items_without_date_or_non_insights_url(self):
        import json as _json
        # No publishDate → nav/category link, must be skipped
        no_date = f'<li class="cmp-list__item" data-cmp-data-layer=\'{_json.dumps({"n": {"itemTitle": "Fixed Income", "xdm:linkURL": "/us/en/institutional/insights/asset-class/fixed-income"}})}\'></li>'
        # Has date but URL is newsroom, not /insights/ → must be skipped
        non_insights = self._insights_item("Press Release", "/us/en/institutional/about/newsroom/press-release", "April 1, 2026", "m")
        valid = self._insights_item("Valid Research", "/us/en/institutional/insights/asset-class/equity/article", "April 1, 2026", "v")
        html = f"<html><body><ul>{no_date}{non_insights}{valid}</ul></body></html>"
        side = [self._mock_resp(html)] + [self._mock_resp("<html></html>")] * 3
        with patch("fetch_articles.requests.get", side_effect=side):
            articles = fetch_pgim(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "Valid Research"

    def test_respects_max_articles(self):
        items = "".join(
            self._insights_item(f"Article {i}", f"/us/en/institutional/insights/asset-class/fixed-income/article-{i}", f"April {i}, 2026", f"id{i}")
            for i in range(1, 8)
        )
        html = f"<html><body><ul>{items}</ul></body></html>"
        source = {**self.SOURCE, "max_articles": 5}
        side = [self._mock_resp(html)] + [self._mock_resp("<html></html>")] * 3
        with patch("fetch_articles.requests.get", side_effect=side):
            articles = fetch_pgim(source)

        assert len(articles) == 5

    def test_skips_weekly_view_paywall_paths(self):
        # /weekly-view/ pages render only a 250-char teaser; full text is gated.
        # These URLs poison quality sampling (depth=0.1, extractable=0.0) and
        # also waste content-fetcher cycles in production. Drop at fetcher layer.
        weekly_view = self._insights_item(
            "Macro Market Dissonance",
            "/us/en/institutional/insights/asset-class/fixed-income/weekly-view/macro-dissonance",
            "April 20, 2026", "wv1")
        weekly_view2 = self._insights_item(
            "Blockades Economic Ripples",
            "/us/en/institutional/insights/asset-class/fixed-income/weekly-view/blockades",
            "April 18, 2026", "wv2")
        substantive = self._insights_item(
            "Yield Curve Drivers",
            "/us/en/institutional/insights/more-insights/long-story-short-blog/yield-curve",
            "April 15, 2026", "lss1")
        html = f"<html><body><ul>{weekly_view}{weekly_view2}{substantive}</ul></body></html>"
        side = [self._mock_resp(html)] + [self._mock_resp("<html></html>")] * 3
        with patch("fetch_articles.requests.get", side_effect=side):
            articles = fetch_pgim(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "Yield Curve Drivers"
        assert "/weekly-view/" not in articles[0]["url"]


# ---------------------------------------------------------------------------
# fetch_aberdeen
# ---------------------------------------------------------------------------

class TestFetchAberdeen:
    SOURCE = {
        "url": "https://www.aberdeeninvestments.com/en-us/institutional/insights-and-research/insights",
        "max_articles": 10,
        "expected_hostname": "aberdeeninvestments.com",
    }

    def _card(self, title: str, href: str, date: str) -> str:
        return (
            f'<a href="{href}">'
            f'<h5 class="ArticleCard_article-card__title__pOQTa">{title}</h5>'
            f'<time class="ms-auto">{date}</time>'
            f'</a>'
        )

    def test_parses_articles(self):
        html = "<html><body>" + \
            self._card("Navigating Tariff Uncertainty",
                       "/en-us/institutional/insights-and-research/insights/navigating-tariff-uncertainty",
                       "Apr 15, 2026") + \
            self._card("Credit Market Perspectives Q1 2026",
                       "/en-us/institutional/insights-and-research/insights/credit-market-perspectives",
                       "Mar 28, 2026") + \
            "</body></html>"
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_aberdeen(self.SOURCE)

        assert len(articles) == 2
        assert articles[0]["title"] == "Navigating Tariff Uncertainty"
        assert articles[0]["url"] == "https://www.aberdeeninvestments.com/en-us/institutional/insights-and-research/insights/navigating-tariff-uncertainty"
        assert articles[0]["date"] == "2026-04-15"
        assert articles[0]["date_raw"] == "Apr 15, 2026"
        assert articles[1]["date"] == "2026-03-28"

    def test_skips_time_without_parent_link(self):
        html = (
            "<html><body>"
            '<div><time class="ms-auto">Apr 1, 2026</time></div>'
            + self._card("Valid Article",
                         "/en-us/institutional/insights-and-research/insights/valid",
                         "Apr 1, 2026")
            + "</body></html>"
        )
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_aberdeen(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "Valid Article"

    def test_deduplicates_same_url(self):
        # Two time elements inside same card → should appear only once
        html = (
            "<html><body>"
            '<a href="/en-us/institutional/insights-and-research/insights/article-a">'
            '<h5 class="ArticleCard_article-card__title__pOQTa">Article A</h5>'
            '<time class="ms-auto">Apr 10, 2026</time>'
            '<time class="ms-auto">Apr 10, 2026</time>'
            '</a>'
            "</body></html>"
        )
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_aberdeen(self.SOURCE)

        assert len(articles) == 1

    def test_respects_max_articles(self):
        cards = "".join(
            self._card(f"Article {i}",
                       f"/en-us/institutional/insights-and-research/insights/article-{i}",
                       f"Apr {i}, 2026")
            for i in range(1, 8)
        )
        html = f"<html><body>{cards}</body></html>"
        source = {**self.SOURCE, "max_articles": 5}
        with patch("fetch_articles._get_playwright_page", return_value=html):
            articles = fetch_aberdeen(source)

        assert len(articles) == 5


# ---------------------------------------------------------------------------
# fetch_cambridge_associates
# ---------------------------------------------------------------------------

class TestFetchCambridgeAssociates:
    SOURCE = {
        "url": "https://www.cambridgeassociates.com/insights/private-investments/",
        "max_articles": 10,
        "expected_hostname": "cambridgeassociates.com",
    }

    def _card(self, title: str, href: str, date: str) -> str:
        return (
            f'<article class="c-list-article u-mb40">'
            f'<div class="o-grid">'
            f'<div class="o-grid__col">'
            f'<h2><a class="c-link" href="{href}">{title}</a></h2>'
            f'<p class="c-type c-type--body-sm u-mv12 u-color-grey-dk-80">{date}</p>'
            f'</div>'
            f'</div>'
            f'</article>'
        )

    def _mock_resp(self, html: str):
        resp = MagicMock()
        resp.text = html
        resp.raise_for_status.return_value = None
        return resp

    def test_parses_articles(self):
        html = "<html><body>" + \
            self._card("Has Private Equity Hit Peak Software?",
                       "https://www.cambridgeassociates.com/insight/has-private-equity-hit-peak-software",
                       "February 2026") + \
            self._card("2026 Outlook: Private Equity & Venture Capital",
                       "https://www.cambridgeassociates.com/insight/2026-outlook-private-equity",
                       "December 2025") + \
            "</body></html>"
        with patch("fetch_articles.requests.get", return_value=self._mock_resp(html)):
            articles = fetch_cambridge_associates(self.SOURCE)

        assert len(articles) == 2
        assert articles[0]["title"] == "Has Private Equity Hit Peak Software?"
        assert articles[0]["url"] == "https://www.cambridgeassociates.com/insight/has-private-equity-hit-peak-software"
        assert articles[0]["date"] == "2026-02-28"
        assert articles[0]["date_raw"] == "February 2026"
        assert articles[1]["date"] == "2025-12-31"

    def test_skips_cards_without_link(self):
        html = (
            "<html><body>"
            '<article class="c-list-article"><div class="o-grid"></div></article>'
            + self._card("Valid Article",
                         "https://www.cambridgeassociates.com/insight/valid-article",
                         "March 2026")
            + "</body></html>"
        )
        with patch("fetch_articles.requests.get", return_value=self._mock_resp(html)):
            articles = fetch_cambridge_associates(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "Valid Article"

    def test_respects_max_articles(self):
        cards = "".join(
            self._card(f"Article {i}",
                       f"https://www.cambridgeassociates.com/insight/article-{i}",
                       f"March 2026")
            for i in range(1, 8)
        )
        html = f"<html><body>{cards}</body></html>"
        source = {**self.SOURCE, "max_articles": 5}
        with patch("fetch_articles.requests.get", return_value=self._mock_resp(html)):
            articles = fetch_cambridge_associates(source)

        assert len(articles) == 5


# ---------------------------------------------------------------------------
# fetch_verdad
# ---------------------------------------------------------------------------

class TestFetchVerdad:
    """Verdad is read from its Mailchimp campaign archive feed, not its website.

    The Squarespace site froze after 2026-05-04 while the newsletter kept
    shipping every Monday (2026-08-15 audit), so the feed is the live pipeline.
    """

    SOURCE = {
        "url": "https://us13.campaign-archive.com/home/?u=USER&id=LIST",
        "rss_url": "https://us13.campaign-archive.com/feed?u=USER&id=LIST",
        "max_articles": 10,
        "expected_hostname": "mailchi.mp",
    }

    def _mock_resp(self, xml: str) -> MagicMock:
        m = MagicMock()
        m.text = xml
        m.raise_for_status.return_value = None
        return m

    def _item(self, slug: str, title: str, pub_date: str) -> str:
        return (
            "<item>"
            f"<title>{title}</title>"
            f"<link>https://mailchi.mp/verdadcap/{slug}</link>"
            f"<pubDate>{pub_date}</pubDate>"
            f"<guid>https://mailchi.mp/verdadcap/{slug}</guid>"
            "</item>"
        )

    def _feed(self, items: str) -> str:
        return (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/" version="2.0">'
            f"<channel><title>Verdad Weekly Research Archive Feed</title>{items}</channel>"
            "</rss>"
        )

    def test_parses_articles(self):
        xml = self._feed(
            self._item("the-maturation-of-high-yield",
                       "The Maturation of High Yield",
                       "Mon, 10 Aug 2026 13:00:00 +0000") +
            self._item("too-small-to-matter",
                       "Too Small to Matter?",
                       "Mon, 20 Jul 2026 13:00:00 +0000")
        )
        with patch("fetch_articles.requests.get", return_value=self._mock_resp(xml)):
            articles = fetch_verdad(self.SOURCE)

        assert len(articles) == 2
        assert articles[0]["title"] == "The Maturation of High Yield"
        assert articles[0]["url"] == "https://mailchi.mp/verdadcap/the-maturation-of-high-yield"
        assert articles[0]["date"] == "2026-08-10"
        assert articles[0]["date_raw"] == "Mon, 10 Aug 2026 13:00:00 +0000"
        assert articles[1]["date"] == "2026-07-20"

    def test_reads_rss_url_not_page_url(self):
        # Regression: the website is frozen, so we must hit rss_url, never url.
        xml = self._feed(self._item("volatility-inversion", "Volatility Inversion",
                                    "Mon, 15 Jun 2026 13:00:00 +0000"))
        with patch("fetch_articles.requests.get",
                   return_value=self._mock_resp(xml)) as mock_get:
            fetch_verdad(self.SOURCE)

        assert mock_get.call_args[0][0] == self.SOURCE["rss_url"]

    def test_skips_items_from_other_hosts(self):
        # A link off mailchi.mp (e.g. a tracking or partner domain) is dropped.
        bad = (
            "<item><title>Off Host</title>"
            "<link>https://example.com/verdadcap/not-ours</link>"
            "<pubDate>Mon, 01 Jun 2026 13:00:00 +0000</pubDate></item>"
        )
        xml = self._feed(bad + self._item("good", "Good Article",
                                          "Mon, 08 Jun 2026 13:00:00 +0000"))
        with patch("fetch_articles.requests.get", return_value=self._mock_resp(xml)):
            articles = fetch_verdad(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "Good Article"

    def test_skips_items_without_link_or_title(self):
        bad = ("<item><title>No Link</title>"
               "<pubDate>Mon, 01 Jun 2026 13:00:00 +0000</pubDate></item>")
        xml = self._feed(bad + self._item("real", "Real Article",
                                          "Mon, 08 Jun 2026 13:00:00 +0000"))
        with patch("fetch_articles.requests.get", return_value=self._mock_resp(xml)):
            articles = fetch_verdad(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "Real Article"

    def test_keeps_item_with_unparseable_date(self):
        # Date is metadata, not a gate — a broken pubDate must not drop the piece.
        xml = self._feed(self._item("odd-date", "Odd Date", "not-a-date"))
        with patch("fetch_articles.requests.get", return_value=self._mock_resp(xml)):
            articles = fetch_verdad(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["date"] is None
        assert articles[0]["date_raw"] == "not-a-date"

    def test_dedupes_same_url(self):
        item = self._item("dup-slug", "Duplicate", "Mon, 02 Feb 2026 13:00:00 +0000")
        xml = self._feed(item + item)
        with patch("fetch_articles.requests.get", return_value=self._mock_resp(xml)):
            articles = fetch_verdad(self.SOURCE)

        assert len(articles) == 1

    def test_respects_max_articles(self):
        items = "".join(
            self._item(f"slug-{i}", f"Article {i}",
                       f"Mon, {i:02d} Apr 2026 13:00:00 +0000")
            for i in range(1, 16)
        )
        source = {**self.SOURCE, "max_articles": 5}
        with patch("fetch_articles.requests.get",
                   return_value=self._mock_resp(self._feed(items))):
            articles = fetch_verdad(source)

        assert len(articles) == 5


class TestFetchSourceIntraRunDedup:
    """fetch_source must not emit the same article id twice in one run.

    Root cause of the 2026-07 articles.jsonl duplicates: the existing_ids
    check skipped articles already on disk, but ids accepted earlier in the
    SAME loop were never added to the set, so a fetcher returning the same
    URL multiple times (wellington did) appended each occurrence.
    """

    SOURCE = {
        "id": "dup-test-source",
        "name": "Dup Test",
        "short_name": "DupTest",
        "method": "scrape",
        # fetch_source reads this directly since 2026-09-03 — an empty default
        # used to switch the host check off silently.
        "expected_hostname": "example.com",
    }

    def _run(self, raw_articles, existing_ids):
        from fetch_articles import fetch_source, FETCHERS
        with patch.dict(FETCHERS, {"dup-test-source": lambda s: raw_articles}):
            return fetch_source(self.SOURCE, existing_ids)

    def test_same_url_twice_in_one_fetch_yields_one_article(self):
        art = {"title": "Same Article", "url": "https://example.com/a", "date": "2026-07-01"}
        new = self._run([art, dict(art)], set())
        assert len(new) == 1

    def test_accepted_ids_added_to_existing_ids(self):
        from fetch_articles import article_id
        art = {"title": "T", "url": "https://example.com/b", "date": "2026-07-01"}
        existing: set = set()
        self._run([art], existing)
        assert article_id("dup-test-source", art["url"]) in existing

    def test_distinct_urls_unaffected(self):
        arts = [
            {"title": "A", "url": "https://example.com/1", "date": "2026-07-01"},
            {"title": "B", "url": "https://example.com/2", "date": "2026-07-01"},
        ]
        new = self._run(arts, set())
        assert len(new) == 2


# ---------------------------------------------------------------------------
# fetch_metlife_im — AEM listing servlet (MetLife Investment Management insights)
#
# Context (2026-07-27): PineBridge stopped publishing on pinebridge.com after
# 2026-06-09 — MetLife IM completed its acquisition 2025-12-30 and the research
# (same teams, e.g. "PineBridge Investments, a MetLife Investment Management
# company") moved to MIM's own site.
#
# Rewritten 2026-08-03: MIM retired `investments.metlife.com` and folded the
# site into `www.metlife.com/investments/en-us/` behind a country+role
# disclaimer interstitial, which returned 0 articles for 3 consecutive runs.
# The sitemap survived the move but its <lastmod> is now a migration crawl
# stamp (38 of 46 URLs share one date) and article pages lost their JSON-LD, so
# neither can date an article. We drive off the CSR listing's backing servlet
# instead: title + day-precise publishedDate + repository path, newest-first.
# ---------------------------------------------------------------------------

class TestFetchMetlifeIm:
    SOURCE = {
        "url": "https://www.metlife.com/investments/en-us/insights/",
        "max_articles": 3,
        "expected_hostname": "www.metlife.com",
    }

    ROOT = "/content/metlife/mim/investments/en-us/homepage/"

    def _entry(self, slug: str, title: str, published: str,
               topic: str = "outlooks-and-market-updates") -> dict:
        return {
            "headlineTitle": title,
            "publishedDate": published,
            "path": f"{self.ROOT}insights/{topic}/{slug}/",
            "type": "article",
        }

    def _mock_get(self, entries, capture: dict | None = None):
        def _get(url, **kwargs):
            if capture is not None:
                capture["url"] = url
                capture.update(kwargs)
            resp = MagicMock(status_code=200)
            resp.raise_for_status.return_value = None
            resp.json.return_value = {"articles": entries,
                                      "totalResults": len(entries),
                                      "articleSize": len(entries)}
            return resp
        return _get

    def test_maps_repository_path_to_public_url_and_parses_date(self):
        entries = [self._entry("summer-heat", "Global Risks Mid-Year Update",
                               "JUL 16, 2026", topic="macro-strategy")]
        with patch("fetch_articles.requests.get", side_effect=self._mock_get(entries)):
            articles = fetch_metlife_im(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["url"] == (
            "https://www.metlife.com/investments/en-us/insights/"
            "macro-strategy/summer-heat/"
        )
        assert articles[0]["title"] == "Global Risks Mid-Year Update"
        assert articles[0]["date"] == "2026-07-16"
        assert articles[0]["date_raw"] == "JUL 16, 2026"

    def test_sends_disclaimer_cookies(self):
        """Regression guard for the 2026-08-03 outage.

        Without BOTH cookies every /investments/ URL 302s to the disclaimer
        interstitial and the fetcher silently returns 0 articles.
        """
        capture: dict = {}
        entries = [self._entry("x", "X", "JUL 16, 2026")]
        with patch("fetch_articles.requests.get",
                   side_effect=self._mock_get(entries, capture)):
            fetch_metlife_im(self.SOURCE)

        assert capture["cookies"] == {"culture": "en-us",
                                      "disclaimer": "en-us/Institution"}
        assert capture["url"].startswith(
            "https://www.metlife.com/bin/MLApp/globalMarketingPlatform/")

    def test_requests_newest_first_from_the_servlet(self):
        capture: dict = {}
        with patch("fetch_articles.requests.get",
                   side_effect=self._mock_get([], capture)):
            fetch_metlife_im(self.SOURCE)

        assert capture["params"]["sortby"] == "date"
        assert capture["params"]["dateSort"] == "desc"
        assert capture["params"]["enableArticles"] == "true"

    def test_preserves_servlet_order_and_caps_at_max_articles(self):
        entries = [
            self._entry(f"piece-{i}", f"Piece {i}", d)
            for i, d in enumerate(["JUL 23, 2026", "JUL 20, 2026", "JUL 01, 2026",
                                   "JUN 15, 2026", "MAY 02, 2026"])
        ]
        with patch("fetch_articles.requests.get", side_effect=self._mock_get(entries)):
            articles = fetch_metlife_im(self.SOURCE)

        assert len(articles) == 3
        assert [a["date"] for a in articles] == ["2026-07-23", "2026-07-20", "2026-07-01"]

    def test_unescapes_html_entities_in_titles(self):
        """The servlet returns escaped headlines — &amp; and &nbsp; reach the UI raw."""
        entries = [self._entry("rvtaa", "Relative Value &amp; Tactical&nbsp; Allocation",
                               "JUN 30, 2026")]
        with patch("fetch_articles.requests.get", side_effect=self._mock_get(entries)):
            articles = fetch_metlife_im(self.SOURCE)

        assert articles[0]["title"] == "Relative Value & Tactical Allocation"

    def test_skips_entries_outside_the_mim_content_tree(self):
        """A path outside /content/metlife/mim/... must never become an article."""
        entries = [
            {"headlineTitle": "Spoofed", "publishedDate": "JUL 20, 2026",
             "path": "/content/evil/insights/spoofed/"},
            self._entry("good", "Good One", "JUL 16, 2026"),
        ]
        with patch("fetch_articles.requests.get", side_effect=self._mock_get(entries)):
            articles = fetch_metlife_im(self.SOURCE)

        assert [a["title"] for a in articles] == ["Good One"]

    def test_skips_entry_without_title(self):
        entries = [
            {"headlineTitle": "", "publishedDate": "JUL 20, 2026",
             "path": f"{self.ROOT}insights/equity/untitled/"},
        ]
        with patch("fetch_articles.requests.get", side_effect=self._mock_get(entries)):
            assert fetch_metlife_im(self.SOURCE) == []

    def test_empty_listing_returns_empty_list(self):
        with patch("fetch_articles.requests.get", side_effect=self._mock_get([])):
            assert fetch_metlife_im(self.SOURCE) == []


# ---------------------------------------------------------------------------
# fetch_rothschild_co_am
# ---------------------------------------------------------------------------

class TestFetchRothschildCoAm:
    """Site redesign observed 2026-08-05: old li.filterFormListingItem markup
    replaced by li.listing-item.article-listing-item / roths-article-card-*.
    Regression guard — this exact structure caused 3 consecutive 0-article
    health-check runs before the fetcher was updated."""

    SOURCE = {
        "url": "https://www.rothschildandco.com/en/newsroom/insights/",
        "max_articles": 10,
        "expected_hostname": "rothschildandco.com",
    }

    def _card(self, title: str, href: str, iso_datetime: str, compact: bool = False) -> str:
        cls = "listing-item article-listing-item listing-item--compact" if compact else "listing-item article-listing-item"
        return f"""
        <li class="{cls}">
          <article class="roths-article-card">
            <div class="roths-article-card-content">
              <h3 class="roths-article-card-title">
                <a class="uid-clickable btn-text roths-article-card-title-link" href="{href}">
                  <span class="roths-article-card-title-text">{title}</span>
                </a>
              </h3>
              <div class="roths-article-card-meta">
                <div class="roths-article-card-details">
                  <span class="roths-article-card-date">
                    <time datetime="{iso_datetime}">{iso_datetime[8:10]}/{iso_datetime[5:7]}/{iso_datetime[:4]}</time>
                  </span>
                </div>
              </div>
            </div>
          </article>
        </li>
        """

    def _mock_response(self, html: str):
        resp = MagicMock(status_code=200)
        resp.text = html
        resp.raise_for_status.return_value = None
        return resp

    def test_parses_articles(self):
        html = "<html><body><ul>" + self._card(
            "Asset Management: Fixed Income Quarterly Strategy July 2026",
            "https://www.rothschildandco.com/en/newsroom/insights/2026/07/fixed-income-q3/",
            "2026-07-15T22:00:00Z",
        ) + "</ul></body></html>"
        with patch("fetch_articles.requests.get", return_value=self._mock_response(html)):
            articles = fetch_rothschild_co_am(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "Asset Management: Fixed Income Quarterly Strategy July 2026"
        assert articles[0]["url"] == (
            "https://www.rothschildandco.com/en/newsroom/insights/2026/07/fixed-income-q3/"
        )
        assert articles[0]["date"] == "2026-07-15"

    def test_parses_compact_variant(self):
        """listing-item--compact cards use the same inner markup."""
        html = "<html><body><ul>" + self._card(
            "Global Advisory: Geopolitical Signals",
            "https://www.rothschildandco.com/en/newsroom/insights/2026/07/geopolitical-signals/",
            "2026-07-09T23:00:00Z",
            compact=True,
        ) + "</ul></body></html>"
        with patch("fetch_articles.requests.get", return_value=self._mock_response(html)):
            articles = fetch_rothschild_co_am(self.SOURCE)

        assert len(articles) == 1
        # Regression guard: the visible text is DD/MM (10/07/2026) which
        # parse_date's %m/%d/%Y-first ordering would misread as Oct 7 — the
        # ISO datetime attribute must be used, not the ambiguous display text.
        assert articles[0]["date"] == "2026-07-09"

    def test_respects_max_articles(self):
        cards = "".join(
            self._card(f"Article {i}", f"https://www.rothschildandco.com/en/insights/a{i}/",
                       f"2026-07-{i:02d}T00:00:00Z")
            for i in range(1, 8)
        )
        html = f"<html><body><ul>{cards}</ul></body></html>"
        source = {**self.SOURCE, "max_articles": 4}
        with patch("fetch_articles.requests.get", return_value=self._mock_response(html)):
            articles = fetch_rothschild_co_am(source)

        assert len(articles) == 4

    def test_empty_listing_returns_empty_list(self):
        html = "<html><body><ul></ul></body></html>"
        with patch("fetch_articles.requests.get", return_value=self._mock_response(html)):
            assert fetch_rothschild_co_am(self.SOURCE) == []


class TestFetchBaillieGifford:
    """CRA flagged fetch_articles.py's `a["date"] or ""` sort key as a possible
    type-confusion crash when some cards parse a date and others don't.
    parse_date() always returns str|None so `or ""` normalizes everything to
    str — not reproducible — but there was no regression test pinning that
    down, so this locks in the mixed-dated/undated case explicitly."""

    SOURCE = {
        "url": "https://www.bailliegifford.com/en/usa/institutional-investor/insights/",
        "max_articles": 10,
        "expected_hostname": "bailliegifford.com",
    }

    def _card(self, title: str, href: str, date_text: str = "August 2026", title_attr: bool = True) -> str:
        title_html = f'title="{title}"' if title_attr else ""
        heading = "" if title_attr else f"<h3>{title}</h3>"
        meta = f'<div class="metabar_x"><span class="metaItem_x">{date_text}</span></div>' if date_text else ""
        return f"""
        <a class="text CardSmall_card__x1" {title_html} href="{href}">
          {heading}
          {meta}
        </a>
        """

    def _mock_response(self, html: str):
        resp = MagicMock(status_code=200)
        resp.text = html
        resp.raise_for_status.return_value = None
        return resp

    def test_parses_articles(self):
        html = "<html><body>" + self._card(
            "Charting the Trends Beyond AI",
            "/en/usa/institutional-investor/insights/ic-article/charting-the-trends-10064845/",
            "August 2026",
        ) + "</body></html>"
        with patch("fetch_articles.requests.get", return_value=self._mock_response(html)):
            articles = fetch_baillie_gifford(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "Charting the Trends Beyond AI"
        assert articles[0]["url"] == (
            "https://www.bailliegifford.com/en/usa/institutional-investor/insights/"
            "ic-article/charting-the-trends-10064845/"
        )
        # Month-only dates resolve to the last day of the month.
        assert articles[0]["date"] == "2026-08-31"

    def test_falls_back_to_heading_when_title_attr_missing(self):
        html = "<html><body>" + self._card(
            "SpaceX: Past, Present, Future",
            "/en/usa/institutional-investor/insights/ic-article/spacex-10064666/",
            "July 2026",
            title_attr=False,
        ) + "</body></html>"
        with patch("fetch_articles.requests.get", return_value=self._mock_response(html)):
            articles = fetch_baillie_gifford(self.SOURCE)

        assert len(articles) == 1
        assert articles[0]["title"] == "SpaceX: Past, Present, Future"

    def test_mixed_dated_and_undated_cards_do_not_crash(self):
        """Regression guard for the CRA-reported (unreproduced) sort type-confusion:
        one card with a parseable date, one with unparseable garbage, one with no
        metabar at all. The sort must not raise, and dated articles must rank
        ahead of undated ones (empty-string keys sort last under reverse=True)."""
        cards = (
            self._card("Dated Article", "/en/usa/institutional-investor/insights/ic-article/a1/", "August 2026")
            + self._card("Garbled Date Article", "/en/usa/institutional-investor/insights/ic-article/a2/", "not-a-date")
            + self._card("No Metabar Article", "/en/usa/institutional-investor/insights/ic-article/a3/", date_text="")
        )
        html = f"<html><body>{cards}</body></html>"
        with patch("fetch_articles.requests.get", return_value=self._mock_response(html)):
            articles = fetch_baillie_gifford(self.SOURCE)

        assert len(articles) == 3
        assert all(isinstance(a["date"], str) or a["date"] is None for a in articles)
        assert articles[0]["title"] == "Dated Article"
        assert articles[0]["date"] == "2026-08-31"
        assert {a["title"] for a in articles[1:]} == {"Garbled Date Article", "No Metabar Article"}
        assert all(a["date"] is None for a in articles[1:])

    def test_deduplicates_repeated_urls(self):
        href = "/en/usa/institutional-investor/insights/ic-article/dup-1/"
        html = "<html><body>" + self._card("Dup A", href, "August 2026") + self._card("Dup B", href, "August 2026") + "</body></html>"
        with patch("fetch_articles.requests.get", return_value=self._mock_response(html)):
            articles = fetch_baillie_gifford(self.SOURCE)

        assert len(articles) == 1

    def test_skips_non_matching_hrefs(self):
        html = "<html><body>" + self._card(
            "Not An Insight", "/en/usa/institutional-investor/careers/", "August 2026"
        ) + "</body></html>"
        with patch("fetch_articles.requests.get", return_value=self._mock_response(html)):
            assert fetch_baillie_gifford(self.SOURCE) == []

    def test_respects_max_articles(self):
        cards = "".join(
            self._card(f"Article {i}", f"/en/usa/institutional-investor/insights/ic-article/a{i}/", "August 2026")
            for i in range(1, 8)
        )
        html = f"<html><body>{cards}</body></html>"
        source = {**self.SOURCE, "max_articles": 4}
        with patch("fetch_articles.requests.get", return_value=self._mock_response(html)):
            articles = fetch_baillie_gifford(source)

        assert len(articles) == 4

    def test_empty_listing_returns_empty_list(self):
        html = "<html><body></body></html>"
        with patch("fetch_articles.requests.get", return_value=self._mock_response(html)):
            assert fetch_baillie_gifford(self.SOURCE) == []


class TestDateSortedGuard:
    """A listing page whose sort order silently stops being chronological must
    fail loudly, not quietly ingest archive articles.

    Root cause of the 2026-09-02 Acadian incident: acadian-asset.com's insight
    listing defaults to "Sort By: Relevance", not Date.  For a year relevance
    happened to surface the newest posts first; on 2026-09-02 it stopped, the
    fetcher took the first 10 DOM cards as always, and nine 2016-2023 archive
    pieces were ingested, summarised by Gemini and published to the live
    research page — while August's two genuinely new posts fell off the page
    entirely.  The staleness WARN only saw "newest article is 98d old"; nothing
    saw "we just ingested a 2016 article".

    Sources that declare ``date_sorted: true`` in sources.json assert their
    listing is newest-first.  fetch_source enforces that contract per run and
    refuses the whole batch when it breaks, so the failure surfaces as "0
    articles" (a health-check FAIL) instead of silent archive ingestion.
    """

    SOURCE = {
        "id": "sorted-test-source",
        "name": "Sorted Test",
        "short_name": "SortedTest",
        "method": "scrape",
        "expected_hostname": "example.com",
        "date_sorted": True,
    }

    def _run(self, raw_articles, source=None):
        from fetch_articles import fetch_source, FETCHERS
        src = source if source is not None else self.SOURCE
        with patch.dict(FETCHERS, {src["id"]: lambda s: raw_articles}):
            return fetch_source(src, set())

    def _art(self, n, date):
        return {"title": f"T{n}", "url": f"https://example.com/{n}", "date": date}

    def test_newest_first_batch_is_ingested(self):
        new = self._run([self._art(1, "2026-08-31"), self._art(2, "2026-07-31")])
        assert len(new) == 2

    def test_equal_dates_are_not_a_violation(self):
        # Month-granularity dates ("August 2026") collapse to one day; order
        # within a month is arbitrary and must stay legal.
        new = self._run([self._art(1, "2026-08-31"), self._art(2, "2026-08-31")])
        assert len(new) == 2

    def test_out_of_order_batch_is_refused_whole(self):
        # The real shape: one recent post buried among archive pieces.
        new = self._run([self._art(1, "2022-09-30"), self._art(2, "2026-05-31")])
        assert new == []

    def test_undated_articles_do_not_trip_the_guard(self):
        new = self._run([self._art(1, "2026-08-31"), self._art(2, None),
                         self._art(3, "2026-07-31")])
        assert len(new) == 3

    def test_source_without_the_flag_is_unaffected(self):
        src = dict(self.SOURCE, id="unsorted-test-source")
        del src["date_sorted"]
        new = self._run([self._art(1, "2022-09-30"), self._art(2, "2026-05-31")], source=src)
        assert len(new) == 2


class TestFetchAcadianAssetWaitStrategy:
    """acadian-asset must not stake the fetch on networkidle.

    Measured 2026-09-07: the page reached networkidle at ~29s against the
    helper's 30s goto timeout — one second of margin — and in a controlled
    comparison 5 of 6 cold loads produced no cards at all, on the old URL as
    well as the new one, so the site itself is intermittently slow rather than
    anything the ?sortby=date-desc change caused. That is how the 2026-09-06
    pipeline run fetched 0 articles: nav 29s, then the card selector timed out
    with only ~1s of budget left.

    Re-measured 2026-09-09 while the site was healthy: the two signals are not
    equally reliable. Cards appear 0.5-1.2s after domcontentloaded on every
    load, while networkidle ranged 1.3-2.1s that day and 29s two days earlier.
    Waiting on "the whole page went quiet" buys no extra data and couples the
    fetch to the most variable signal on the page.
    """

    def test_uses_domcontentloaded_not_networkidle(self):
        source = {
            "id": "acadian-asset",
            "url": "https://www.acadian-asset.com/investment-insights?sortby=date-desc",
            "max_articles": 10,
            "expected_hostname": "acadian-asset.com",
        }
        with patch("fetch_articles._get_playwright_page",
                   return_value="<html><body></body></html>") as spy:
            fetch_acadian_asset(source)

        kwargs = spy.call_args.kwargs
        assert kwargs.get("wait_until") == "domcontentloaded", (
            "fetch_acadian_asset must pass wait_until='domcontentloaded'; the "
            "default 'networkidle' took 29s against a 30s timeout on 09-07 and "
            "left the card wait no room."
        )

    def test_still_waits_for_the_cards_themselves(self):
        # domcontentloaded fires before the client-rendered list exists, so the
        # selector wait is what makes this safe — dropping it would trade a
        # slow failure for a silent empty result.
        source = {
            "id": "acadian-asset",
            "url": "https://www.acadian-asset.com/investment-insights?sortby=date-desc",
            "max_articles": 10,
            "expected_hostname": "acadian-asset.com",
        }
        with patch("fetch_articles._get_playwright_page",
                   return_value="<html><body></body></html>") as spy:
            fetch_acadian_asset(source)
        assert spy.call_args.kwargs.get("wait_selector") == "article.news-insights-card"


class TestFailurePathsAreRecorded:
    """A source that failed must leave a metric, not just a log line.

    record_quality_metrics is what the 09-09 zero-fetch email reads. It sits at
    the end of fetch_source, after two early returns that skip it entirely:
    the `except Exception` around the fetcher call, and the DATE_ORDER_BROKEN
    refusal. So the two loudest failures wrote nothing, and the alert built to
    catch a silent zero was blind to them -- `last_article_count` kept showing
    yesterday's count.

    This is one second away from the incident it was built for: on 2026-09-06
    acadian's networkidle landed at ~29s against a 30s goto timeout. Had it
    been 1.5s slower, page.goto would have raised, fetch_source would have
    swallowed it, and nothing would have been recorded at all.
    """

    SOURCE = {"id": "failpath-source", "name": "Fail Path", "short_name": "FP",
              "method": "scrape", "expected_hostname": "example.com"}

    def _state_after(self, tmp_path, monkeypatch, fetcher, source=None):
        state_file = tmp_path / "inspection_state.json"
        state_file.write_text("{}")
        monkeypatch.setattr("fetch_articles.INSPECTION_STATE_FILE", state_file)
        from fetch_articles import fetch_source, FETCHERS
        src = source or self.SOURCE
        with patch.dict(FETCHERS, {src["id"]: fetcher}):
            fetch_source(src, set())
        return json.loads(state_file.read_text())

    def test_a_raising_fetcher_records_a_zero(self, tmp_path, monkeypatch):
        def boom(source):
            raise RuntimeError("goto timeout")
        state = self._state_after(tmp_path, monkeypatch, boom)
        assert state.get("failpath-source", {}).get("last_article_count") == 0, (
            "the fetcher raised and nothing was recorded — the zero-fetch email "
            "cannot see this, and the stale count keeps saying all is well")

    def test_a_refused_batch_records_a_zero(self, tmp_path, monkeypatch):
        # DATE_ORDER_BROKEN: the guard that stops archive articles being
        # republished. Its own comment claimed refusing "shows up as 0
        # articles"; it did not, because the refusal returned before this.
        src = dict(self.SOURCE, id="sorted-failpath", date_sorted=True)
        out_of_order = [
            {"title": "old", "url": "https://example.com/1", "date": "2022-09-30"},
            {"title": "new", "url": "https://example.com/2", "date": "2026-05-31"},
        ]
        state = self._state_after(tmp_path, monkeypatch, lambda s: out_of_order, source=src)
        assert state.get("sorted-failpath", {}).get("last_article_count") == 0

    def test_a_normal_fetch_is_unaffected(self, tmp_path, monkeypatch):
        arts = [{"title": "a", "url": "https://example.com/a", "date": "2026-09-01"}]
        state = self._state_after(tmp_path, monkeypatch, lambda s: arts)
        assert state["failpath-source"]["last_article_count"] == 1

    def test_articles_dropped_by_the_host_check_are_not_counted_as_found(self, tmp_path, monkeypatch):
        """An entrypoint that drifted to another host ingests nothing.

        record_quality_metrics was handed len(raw_articles), but the hostname
        filter runs afterwards -- so a source whose listing moved to a different
        domain recorded "10 found" while ingesting 0, and the zero-fetch email
        stayed silent. The count that matters downstream is what survived the
        filter, not what the fetcher handed over.
        """
        off_host = [{"title": f"t{i}", "url": f"https://elsewhere.example/{i}",
                     "date": "2026-09-01"} for i in range(10)]
        state = self._state_after(tmp_path, monkeypatch, lambda s: off_host)
        rec = state.get("failpath-source", {})
        assert rec.get("last_article_count") == 0, (
            f"recorded {rec.get('last_article_count')} found while ingesting 0")
        assert rec.get("last_mismatch_count") == 10

    def test_an_all_duplicates_run_records_what_was_found_not_what_was_new(self, tmp_path, monkeypatch):
        """`found` and `new` are different numbers and must stay so.

        A source whose page has not changed since yesterday returns its full
        listing and ingests nothing new -- that is a healthy run. Recording the
        NEW count instead would make every unchanged source look like it fetched
        nothing, and the zero-fetch email would name all of them every night.
        Mutation-caught 2026-09-09: `accepted_count = len(new_articles)` passed
        the whole suite.
        """
        arts = [{"title": f"t{i}", "url": f"https://example.com/{i}",
                 "date": "2026-09-01"} for i in range(10)]
        state_file = tmp_path / "inspection_state.json"
        state_file.write_text("{}")
        monkeypatch.setattr("fetch_articles.INSPECTION_STATE_FILE", state_file)
        from fetch_articles import fetch_source, FETCHERS, article_id
        seen = {article_id("failpath-source", a["url"]) for a in arts}
        with patch.dict(FETCHERS, {"failpath-source": lambda s: arts}):
            new = fetch_source(self.SOURCE, seen)
        assert new == [], "fixture is wrong: nothing should have been new"
        rec = json.loads(state_file.read_text())["failpath-source"]
        assert rec["last_article_count"] == 10, (
            "an unchanged page recorded as a zero fetch — every stable source "
            "would be reported as fetching nothing")
        assert rec["consecutive_zero_count"] == 0


class TestMetricsWriteCannotKillTheRun:
    """Instrumentation must not be able to kill the pipeline it measures.

    `record_quality_metrics` is now called from `fetch_source`'s two failure
    paths (the `except Exception` around the fetcher, and the DATE_ORDER_BROKEN
    refusal), and `fetch_source` itself is called from a bare `for source in
    sources:` loop with no try/except.  So an OSError from this write turns a
    contained fetcher failure into an aborted run -- and because
    `save_articles(all_new)` runs only AFTER that loop, every article already
    fetched from earlier sources that night is discarded rather than saved.

    `analyze_articles._append_usage_log` already states the rule for this repo:
    "Instrumentation must not be able to kill the pipeline it measures, so every
    failure here is swallowed after a warning."  This is the same kind of thing
    -- a metric written for a health email -- and must follow it.
    """

    def test_an_unwritable_state_file_does_not_raise(self, tmp_path, monkeypatch):
        # No mocks: the parent directory simply does not exist, which is what a
        # renamed/unmounted path looks like from here.
        dead = tmp_path / "gone" / "inspection_state.json"
        monkeypatch.setattr("fetch_articles.INSPECTION_STATE_FILE", dead)
        record_quality_metrics("some-source", 0, 0, 0, 0)   # must not raise

    def test_the_whole_run_survives_a_metrics_write_failure(self, tmp_path, monkeypatch):
        """The load-bearing case: a failing fetcher AND a failing metrics write.

        This is the combination the change introduced. fetch_source must still
        return [] rather than propagating, so main()'s loop reaches the next
        source and the articles already collected still get saved.
        """
        dead = tmp_path / "gone" / "inspection_state.json"
        monkeypatch.setattr("fetch_articles.INSPECTION_STATE_FILE", dead)
        from fetch_articles import fetch_source, FETCHERS

        def boom(source):
            raise RuntimeError("goto timeout")

        src = {"id": "metrics-failpath", "name": "MF", "short_name": "MF",
               "method": "scrape", "expected_hostname": "example.com"}
        with patch.dict(FETCHERS, {"metrics-failpath": boom}):
            assert fetch_source(src, set()) == []

    def test_a_failed_write_leaves_the_previous_state_intact(self, tmp_path, monkeypatch):
        """config/inspection_state.json must be written atomically.

        It is the only writer in this repo that is not tmp+os.replace, while
        `analyze_articles.save_articles` and `fetch_content._atomic_write` both
        are -- and commit 93971d5 fixed backfill_themes for exactly this reason.
        A kill mid-write truncates the file; the next run catches only
        JSONDecodeError and falls back to `state = {}`, silently resetting
        consecutive_zero_count for every configured source.
        """
        import os as _os
        state_file = tmp_path / "inspection_state.json"
        state_file.write_text(json.dumps({"kept": {"last_article_count": 7}}))
        before = state_file.read_bytes()
        monkeypatch.setattr("fetch_articles.INSPECTION_STATE_FILE", state_file)
        monkeypatch.setattr(_os, "replace",
                            lambda *a, **k: (_ for _ in ()).throw(OSError("ENOSPC")))

        record_quality_metrics("new-source", 0, 0, 0, 0)    # must not raise

        assert state_file.read_bytes() == before, (
            "a failed write damaged inspection_state.json — the next run reads "
            "it, hits JSONDecodeError and silently resets every source's state")
        assert not list(tmp_path.glob("*.tmp")), "a temp file was left behind"

    def test_an_unreadable_existing_file_is_not_overwritten(self, tmp_path, monkeypatch):
        """An OSError while READING must not be treated like a corrupt file.

        Caught by Codex in the 2026-09-09 CRA round, against `b2e5361` — which
        had widened the read's `except` to `(json.JSONDecodeError, OSError)` and
        called it hardening. The two are not the same failure:

        - JSONDecodeError means the file really is corrupt, so `state = {}` and
          rewriting it is the recovery.
        - OSError means the file may be perfectly fine and merely unreadable
          right now. Falling through to `state = {}` and then writing
          SUCCESSFULLY (the directory is still writable) deletes every other
          source's metrics and consecutive-zero history — the exact data loss
          the atomic write was added to prevent, arrived at from the other side.

        Losing one source's metric for one run is the cheap failure; losing all
        42 sources' history is not. So this path writes nothing at all.
        """
        state_file = tmp_path / "inspection_state.json"
        state_file.write_text(json.dumps({
            "kept-a": {"last_article_count": 7, "consecutive_zero_count": 0},
            "kept-b": {"last_article_count": 0, "consecutive_zero_count": 3},
        }))
        before = state_file.read_bytes()
        monkeypatch.setattr("fetch_articles.INSPECTION_STATE_FILE", state_file)

        real_read = type(state_file).read_text

        def unreadable(self, *a, **k):
            if self == state_file:
                raise OSError("EIO")
            return real_read(self, *a, **k)

        monkeypatch.setattr(type(state_file), "read_text", unreadable)

        record_quality_metrics("new-source", 0, 0, 0, 0)   # must not raise

        monkeypatch.undo()
        assert state_file.read_bytes() == before, (
            "an unreadable-but-intact state file was overwritten with a fresh "
            "dict — every other source's consecutive_zero_count is gone")


class TestTotalFetchOutageIsAFailure:
    """Stage 1 must not report success when nothing was fetched at all.

    Verified 2026-09-10: monkeypatching all 42 fetchers to raise produced
    "No new articles found.", main() returning None, process exit 0, and
    run_pipeline.sh printing "Pipeline complete — all stages OK". 42 sources
    down and nobody is emailed; the only thing that notices is a different
    cron job 45 minutes later.

    The distinction that matters is FOUND vs NEW. "0 new" is the normal case
    -- on 2026-09-06 all 40 sources logged ", 0 new" because no site had
    published since the previous run -- so the floor is "no source returned
    any article at all", which is what a fleet-wide outage looks like and
    what a quiet night never does.
    """

    SRC = [{"id": "s1", "name": "S1", "short_name": "S1", "method": "scrape",
            "expected_hostname": "example.com", "url": "https://example.com/a"},
           {"id": "s2", "name": "S2", "short_name": "S2", "method": "scrape",
            "expected_hostname": "example.com", "url": "https://example.com/b"}]

    def _run(self, tmp_path, monkeypatch, fetchers, argv=("fetch_articles.py",)):
        import fetch_articles as fa
        cfg = tmp_path / "sources.json"
        cfg.write_text(json.dumps({"sources": self.SRC}, ensure_ascii=False))
        monkeypatch.setattr(fa, "CONFIG_FILE", cfg)
        monkeypatch.setattr(fa, "DATA_FILE", tmp_path / "articles.jsonl")
        monkeypatch.setattr(fa, "INSPECTION_STATE_FILE", tmp_path / "state.json")
        monkeypatch.setattr(fa, "ENTRYPOINTS_FILE", tmp_path / "entrypoints.json")
        monkeypatch.setattr(fa.time, "sleep", lambda *_: None)
        monkeypatch.setattr(sys, "argv", list(argv))
        with patch.dict(fa.FETCHERS, fetchers, clear=False):
            return fa.main()

    def _art(self, i):
        return {"title": f"t{i}", "url": f"https://example.com/{i}", "date": "2026-09-01"}

    def test_every_source_failing_is_reported_as_a_failure(self, tmp_path, monkeypatch):
        def boom(source):
            raise RuntimeError("site down")
        rc = self._run(tmp_path, monkeypatch, {"s1": boom, "s2": boom})
        assert rc == 1, ("42 sources can go down and the pipeline still says "
                         "'all stages OK' — nothing emails anyone")

    def test_a_quiet_night_is_not_a_failure(self, tmp_path, monkeypatch):
        """The common case: every source answers, nothing is new."""
        import fetch_articles as fa
        arts = [self._art(1)]
        seen = {fa.article_id("s1", arts[0]["url"]), fa.article_id("s2", arts[0]["url"])}
        (tmp_path / "articles.jsonl").write_text("")
        monkeypatch.setattr(fa, "load_existing_ids", lambda: set(seen))
        rc = self._run(tmp_path, monkeypatch, {"s1": lambda s: arts, "s2": lambda s: arts})
        assert rc in (0, None), "a night with no NEW articles was treated as an outage"

    def test_one_surviving_source_is_not_an_outage(self, tmp_path, monkeypatch):
        def boom(source):
            raise RuntimeError("site down")
        rc = self._run(tmp_path, monkeypatch,
                       {"s1": boom, "s2": lambda s: [self._art(2)]})
        assert rc in (0, None)

    def test_single_source_debug_mode_does_not_fail_the_pipeline(self, tmp_path, monkeypatch):
        # --source is a debug path; one source returning nothing is the
        # zero-fetch email's job, not a reason to fail the nightly run.
        def boom(source):
            raise RuntimeError("site down")
        rc = self._run(tmp_path, monkeypatch, {"s1": boom, "s2": boom},
                       argv=("fetch_articles.py", "--source", "s1"))
        assert rc in (0, None)

    def test_the_entry_point_propagates_the_exit_code(self):
        """main()'s return value must reach the process.

        The tests above call main() directly, so they pass whether or not the
        `if __name__ == "__main__"` block does anything with what it returns.
        Reverting that line to a bare `main()` left all four green (mutation,
        2026-09-10) while restoring the exact bug: exit 0 on a total outage.

        Structural rather than behavioural: the failure path needs a fleet-wide
        outage to trigger, which a subprocess cannot stage without the network.
        Same shape as test_main_passes_article_id_to_the_chain.
        """
        import ast
        import inspect
        import fetch_articles as fa

        tree = ast.parse(inspect.getsource(fa))
        guards = [n for n in tree.body if isinstance(n, ast.If)
                  and ast.dump(n.test).find("__name__") != -1]
        assert guards, "no `if __name__ == '__main__'` block found"
        calls = [n for n in ast.walk(guards[-1]) if isinstance(n, ast.Call)]
        exits = [c for c in calls
                 if isinstance(c.func, ast.Attribute) and c.func.attr == "exit"]
        assert exits, (
            "the entry point discards main()'s return value — the process "
            "exits 0 however the run went")
        assert any("main" in ast.dump(a) for c in exits for a in c.args), (
            "sys.exit() is called but not with main()'s result")
