"""Unit tests for fetch_content.py — validation helpers and atomic writes."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from fetch_content import (
    _validate_pdf_response,
    _normalize_html,
    drain_extraction_paths,
    _check_min_content_length,
    _atomic_write,
    load_articles,
    save_articles,
    CONTENT_FETCHERS,
    _fetch_content_bridgewater,
    _extract_bridgewater_text,
    _fetch_content_principal_am,
    mark_content_failure,
    is_content_pending,
    MAX_CONTENT_ATTEMPTS,
)


# ---------------------------------------------------------------------------
# _validate_pdf_response
# ---------------------------------------------------------------------------

class TestValidatePdfResponse:
    def test_accepts_valid_pdf(self):
        assert _validate_pdf_response(200, "application/pdf", 5000) is True

    def test_rejects_html_content_type(self):
        assert _validate_pdf_response(200, "text/html", 5000) is False

    def test_rejects_too_small(self):
        assert _validate_pdf_response(200, "application/pdf", 1024) is False
        assert _validate_pdf_response(200, "application/pdf", 500) is False

    def test_rejects_non_200(self):
        assert _validate_pdf_response(404, "application/pdf", 5000) is False
        assert _validate_pdf_response(500, "application/pdf", 5000) is False

    def test_accepts_other_2xx(self):
        assert _validate_pdf_response(201, "application/pdf", 5000) is True

    def test_rejects_none_content_type(self):
        assert _validate_pdf_response(200, None, 5000) is False


# _validate_json_response and its five tests were removed 2026-09-30 (audit
# A4): the function had no caller anywhere, and stage 2 parses no JSON --
# `.json()` appears zero times in fetch_content.py, because the JSON APIs
# (jpmam, mfs) are stage 1's. A tested function reads as a maintained one,
# so the tests were the reason nobody noticed.


# ---------------------------------------------------------------------------
# _normalize_html
# ---------------------------------------------------------------------------

class TestNormalizeHtml:
    def test_strips_nav_footer(self):
        html = """
        <html>
        <nav>Navigation menu</nav>
        <header>Site header</header>
        <article>
            <p>Important article content here.</p>
        </article>
        <footer>Footer links</footer>
        </html>
        """
        text = _normalize_html(html, "article p")
        assert "Important article content" in text
        assert "Navigation menu" not in text
        assert "Footer links" not in text
        assert "Site header" not in text

    def test_preserves_article_body(self):
        html = """
        <div class="article-content">
            <p>First paragraph of the article.</p>
            <p>Second paragraph of the article.</p>
        </div>
        """
        text = _normalize_html(html, ".article-content p")
        assert "First paragraph" in text
        assert "Second paragraph" in text

    def test_fallback_selectors(self):
        html = """
        <main>
            <p>Content in main element.</p>
        </main>
        """
        # Primary selector won't match, should fall back to "main"
        text = _normalize_html(html, ".nonexistent-class p")
        assert "Content in main" in text

    def test_strips_script_and_style(self):
        html = """
        <article>
            <script>var x = 1;</script>
            <style>.foo { color: red; }</style>
            <p>Real content.</p>
        </article>
        """
        text = _normalize_html(html, "article p")
        assert "Real content" in text
        assert "var x" not in text
        assert "color: red" not in text


class TestExtractionPathIsRecorded:
    """_normalize_html used to fall back from a dead selector to <main>, or to
    the whole page, and return the result exactly as if the selector had
    matched. Four sources (aqr, man-group, msci-research, acadian-asset) were
    on the <main> fallback and three (troweprice, verdad-capital,
    research-affiliates) on the whole page when probed live on 2026-09-13;
    their stored "bodies" included cookie banners, language pickers and, for
    acadian, nothing but a list of other articles' titles. The length check
    (>100 chars) cannot tell, because navigation alone clears it. So the path
    taken is recorded for whoever can report it."""

    def setup_method(self):
        drain_extraction_paths()

    def test_a_matching_selector_is_recorded_as_primary(self):
        _normalize_html("<article><p>Body.</p></article>", "article p")
        assert drain_extraction_paths() == ["primary"]

    def test_a_dead_selector_that_lands_on_main_is_recorded_as_fallback(self):
        _normalize_html("<main><p>Body.</p></main>", ".gone p")
        assert drain_extraction_paths() == ["fallback:main"]

    def test_nothing_matching_is_recorded_as_whole_page(self):
        _normalize_html("<div><p>Body.</p></div>", ".gone p")
        assert drain_extraction_paths() == ["whole-page"]

    def test_whole_page_yields_no_text(self):
        """With no body container at all, the whole page is navigation,
        footer and banners. Returning it let it clear MIN_CONTENT_LENGTH and
        be saved as ok -- troweprice, verdad-capital and research-affiliates
        stored exactly that. Returning "" makes the fetcher's length check
        refuse it: the article is retried and eventually permafails instead of
        being summarised, and the health probe FAILs the same night."""
        html = "<div><nav>Menu</nav><p>" + "Cookie preferences and site links. " * 20 + "</p></div>"
        assert _normalize_html(html, ".gone p") == ""
        assert drain_extraction_paths() == ["whole-page"]

    def test_a_fetcher_on_the_whole_page_returns_none(self, tmp_path, monkeypatch):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        html = "<html><body><div><p>" + "Confirm My Choices cookie list. " * 20 + "</p></div></body></html>"
        resp = MagicMock(status_code=200, text=html); resp.raise_for_status = lambda: None
        monkeypatch.setattr(fc.requests, "get", lambda *a, **k: resp)
        assert fc._fetch_content_man({"id": "man-x", "url": "https://www.man.com/x"}) is None
        assert list(tmp_path.iterdir()) == []

    def test_drain_empties_the_record(self):
        _normalize_html("<article><p>Body.</p></article>", "article p")
        drain_extraction_paths()
        assert drain_extraction_paths() == []

    def test_every_call_is_recorded_in_order(self):
        _normalize_html("<article><p>A.</p></article>", "article p")
        _normalize_html("<main><p>B.</p></main>", ".gone p")
        assert drain_extraction_paths() == ["primary", "fallback:main"]


# ---------------------------------------------------------------------------
# _check_min_content_length
# ---------------------------------------------------------------------------

class TestCheckMinContentLength:
    def test_rejects_short_text(self):
        assert _check_min_content_length("short") is False
        assert _check_min_content_length("a" * 100) is False

    def test_accepts_long_text(self):
        assert _check_min_content_length("a" * 101) is True
        assert _check_min_content_length("a" * 500) is True

    def test_rejects_empty(self):
        assert _check_min_content_length("") is False


# ---------------------------------------------------------------------------
# _atomic_write
# ---------------------------------------------------------------------------

class TestAtomicWrite:
    def test_creates_file(self, tmp_path):
        target = tmp_path / "output.txt"
        _atomic_write(target, b"hello world")
        assert target.exists()
        assert target.read_bytes() == b"hello world"

    def test_no_tmp_left_behind(self, tmp_path):
        target = tmp_path / "output.txt"
        _atomic_write(target, b"data")
        # No .tmp file should remain
        tmp_files = list(tmp_path.glob("*.tmp"))
        assert len(tmp_files) == 0

    def test_creates_parent_dirs(self, tmp_path):
        target = tmp_path / "subdir" / "deep" / "output.txt"
        _atomic_write(target, b"nested")
        assert target.exists()
        assert target.read_bytes() == b"nested"

    def test_overwrites_existing(self, tmp_path):
        target = tmp_path / "output.txt"
        target.write_bytes(b"old")
        _atomic_write(target, b"new")
        assert target.read_bytes() == b"new"


# ---------------------------------------------------------------------------
# Content status on failure
# ---------------------------------------------------------------------------

class TestContentStatusOnFailure:
    def test_content_status_set_to_failed_when_fetcher_returns_none(self, tmp_path):
        """When a fetcher returns None, the article's content_status should be 'failed'."""
        article = {
            "id": "test123",
            "source_id": "gmo",
            "source_name": "GMO",
            "title": "Test Article",
            "url": "https://www.gmo.com/test",
            "summarized": False,
        }

        # Simulate the main loop logic: fetcher returns None -> status = failed
        result = None  # simulating fetcher failure
        if result is not None:
            content_path, status = result
            article["content_path"] = str(content_path)
            article["content_status"] = status
        else:
            article["content_status"] = "failed"

        assert article["content_status"] == "failed"
        assert "content_path" not in article


class TestContentDeadLetterCap:
    """Removed 2026-09-30 (audit D5). The two tests here called
    mark_content_failure with no labelled failure -- a branch no production
    caller ever took, because _record_content_failure labels every failure
    first -- and asserted a retirement at MAX_CONTENT_ATTEMPTS that
    production therefore could not reach. Retirement is per label now:
    tests/test_retry_policy.py and TestF4TheAttemptCapIsPerLabel in
    tests/test_audit_stage2.py cover the rules that do run."""

    def test_permafail_and_terminal_statuses_drop_out_of_pending(self):
        src = next(iter(CONTENT_FETCHERS))  # a source that HAS a fetcher
        base = {"source_id": src, "summarized": False}
        # permafail / ok / metadata_only are terminal -> not pending
        for terminal in ("permafail", "ok", "metadata_only"):
            assert not is_content_pending({**base, "content_status": terminal})
        # a plain failure (below cap) is still pending -> gets retried
        assert is_content_pending({**base, "content_status": "failed"})
        # summarized or no-fetcher-source are not pending
        assert not is_content_pending({**base, "summarized": True})
        assert not is_content_pending({"source_id": "no-such-source", "summarized": False})

    def test_source_filter_limits_pending(self):
        src = next(iter(CONTENT_FETCHERS))
        a = {"source_id": src, "summarized": False}
        assert is_content_pending(a, source_filter=src)
        assert not is_content_pending(a, source_filter="other-source")


# ---------------------------------------------------------------------------
# CONTENT_FETCHERS registry
# ---------------------------------------------------------------------------

class TestContentFetchers:
    def test_bridgewater_included(self):
        assert "bridgewater" in CONTENT_FETCHERS

    def _load_source_ids(self):
        config_path = Path(__file__).resolve().parent.parent / "config" / "sources.json"
        config = json.loads(config_path.read_text())
        return {s["id"] for s in config["sources"]}

    def test_all_production_sources_have_content_fetcher(self):
        """Every source in config/sources.json must have a CONTENT_FETCHERS handler.

        Catches the class of bug where a new production source is added to
        sources.json but fetch_content.py's dispatcher is not updated,
        silently dropping all articles from that source at the content stage.
        """
        missing = sorted(self._load_source_ids() - set(CONTENT_FETCHERS))
        assert not missing, (
            f"Sources in sources.json without CONTENT_FETCHERS handler: {missing}. "
            f"Add a _fetch_content_<id> function and register it in CONTENT_FETCHERS."
        )

    def _load_trial_ids(self) -> set[str]:
        """IDs of candidates in active trial or visitable (pre-production) state.

        These are allowed to have CONTENT_FETCHERS handlers without being in
        sources.json — the handler is written ahead of trial so the health
        check and quality sampler can exercise it before promotion.
        """
        candidates_path = Path(__file__).resolve().parent.parent / "config" / "fund_candidates.json"
        candidates = json.loads(candidates_path.read_text())
        trial_statuses = {"visitable", "active_trial"}
        trial_ids: set[str] = {c["id"] for c in candidates if c.get("status") in trial_statuses}

        trial_state_path = Path(__file__).resolve().parent.parent / "config" / "trial-state.json"
        trial_state = json.loads(trial_state_path.read_text())
        for t in trial_state.get("active_trials", []):
            trial_ids.add(t["id"])

        return trial_ids

    def test_no_orphan_content_fetchers(self):
        """Every CONTENT_FETCHERS key must correspond to a source in sources.json.

        Catches stale handlers left after a source is removed from production.
        Trial-phase sources (visitable / active_trial) are exempt — their handlers
        are registered ahead of promotion so the health check can exercise them.
        """
        allowed = self._load_source_ids() | self._load_trial_ids()
        orphans = sorted(set(CONTENT_FETCHERS) - allowed)
        assert not orphans, (
            f"CONTENT_FETCHERS keys not in sources.json: {orphans}. "
            f"Remove stale handlers or re-add source to config."
        )

    def test_all_production_sources_have_fetch_articles_handler(self):
        """Every source in config/sources.json must have a FETCHERS handler.

        Parallel contract to CONTENT_FETCHERS — catches the same class of bug
        one pipeline stage earlier (fetch_articles vs fetch_content).
        """
        from fetch_articles import listing_fetcher
        config_path = Path(__file__).resolve().parent.parent / "config" / "sources.json"
        sources = json.loads(config_path.read_text())["sources"]
        # Asked of the nightly's own dispatch, so a template-first source (no
        # fetch_<id>, listing_template_active) counts as handled (2026-10-13).
        missing = sorted(s["id"] for s in sources if listing_fetcher(s) is None)
        assert not missing, (
            f"Sources in sources.json without a listing fetcher: {missing}. "
            f"Add a fetch_<id> to FETCHERS, or a listing_template with listing_template_active."
        )


# ---------------------------------------------------------------------------
# Bridgewater extraction
# ---------------------------------------------------------------------------

class TestBridgewaterExtraction:
    def test_extracts_article_body_and_ignores_gate_text(self, tmp_path, monkeypatch):
        html = """
        <html>
          <body>
            <nav>Navigation</nav>
            <header>Header</header>
            <div class="disclaimer">Disclaimer: Bridgewater Associates material.</div>
            <article class="article-body">
              <p>Bridgewater argues that markets are changing structurally.</p>
              <p>Portfolio resilience matters more as dispersion rises.</p>
              <p>Investors need better diversification and risk control.</p>
            </article>
            <footer>Footer</footer>
          </body>
        </html>
        """

        extracted = _extract_bridgewater_text(html)
        assert extracted is not None
        assert "markets are changing structurally" in extracted
        assert "Disclaimer" not in extracted
        assert "Navigation" not in extracted

        content_dir = tmp_path / "content"
        monkeypatch.setattr("fetch_content.CONTENT_DIR", content_dir)
        monkeypatch.setattr("fetch_content.BASE_DIR", tmp_path)

        mock_resp = MagicMock()
        mock_resp.text = html
        mock_resp.raise_for_status = MagicMock()

        article = {
            "id": "bw123",
            "url": "https://www.bridgewater.com/research-and-insights/test",
        }

        with patch("fetch_content.requests.get", return_value=mock_resp):
            result = _fetch_content_bridgewater(article)

        assert result is not None
        content_path, status = result
        assert status == "ok"
        assert content_path == content_dir / "bw123.txt"
        assert content_path.read_text(encoding="utf-8").startswith("Bridgewater argues")

    def test_rejects_gated_page_even_if_it_is_long(self, tmp_path, monkeypatch):
        html = """
        <html>
          <body>
            <div class="article-body">
              <p>Subscribe to read this article.</p>
              <p>Register to continue and accept all cookies.</p>
              <p>This content is available to Bridgewater clients only.</p>
              <p>Cookie preferences, privacy policy, and terms of use apply.</p>
            </div>
          </body>
        </html>
        """

        content_dir = tmp_path / "content"
        monkeypatch.setattr("fetch_content.CONTENT_DIR", content_dir)
        monkeypatch.setattr("fetch_content.BASE_DIR", tmp_path)

        mock_resp = MagicMock()
        mock_resp.text = html
        mock_resp.raise_for_status = MagicMock()

        article = {
            "id": "bw999",
            "url": "https://www.bridgewater.com/research-and-insights/gated",
        }

        with patch("fetch_content.requests.get", return_value=mock_resp):
            result = _fetch_content_bridgewater(article)

        assert result is None


class TestPrincipalAMFetcher:
    def test_fetch_content_principal_am_saves_body(self, tmp_path, monkeypatch):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        html = "<html><body><main><p>%s</p></main></body></html>" % ("Principal CRE analysis. " * 30)
        resp = MagicMock(status_code=200, text=html); resp.raise_for_status = lambda: None
        monkeypatch.setattr(fc.requests, "get", lambda *a, **k: resp)
        out = fc._fetch_content_principal_am({"id": "principal-am-001", "url": "https://principalam.com/x"})
        assert out is not None
        path, status = out
        assert status == "ok" and path.exists()
        assert "Principal CRE analysis." in path.read_text()

    def test_fetch_content_principal_am_none_on_http_error(self, tmp_path, monkeypatch):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        def boom(*a, **k): raise fc.requests.RequestException("500")
        monkeypatch.setattr(fc.requests, "get", boom)
        assert fc._fetch_content_principal_am({"id": "principal-am-002", "url": "https://x"}) is None

    def test_principal_am_registered(self):
        from fetch_content import CONTENT_FETCHERS
        assert "principal-am" in CONTENT_FETCHERS


class TestWellingtonFetcher:
    def test_uses_load_not_networkidle(self):
        # Wellington AEM pages have long-running analytics that never reach networkidle;
        # the fetcher must use wait_until="load" to avoid 30s timeouts.
        import inspect
        import fetch_content
        src = inspect.getsource(fetch_content._fetch_content_wellington)
        assert 'wait_until="load"' in src, (
            "_fetch_content_wellington must use wait_until='load', not 'networkidle'; "
            "Wellington pages have persistent analytics that never idle out."
        )
        assert 'wait_until="networkidle"' not in src


class TestPimcoContentFetcher:
    def test_uses_domcontentloaded_not_networkidle(self):
        # PIMCO's Coveo search engine keeps firing analytics/tracking beacons,
        # so the page never reaches networkidle (same root cause as the
        # fetch_articles.fetch_pimco listing fetcher fix, 2026-07-19); the
        # content-page fetcher has the identical bug and must use
        # wait_until="domcontentloaded" too.
        import inspect
        import fetch_content
        src = inspect.getsource(fetch_content._fetch_content_pimco)
        assert 'wait_until="domcontentloaded"' in src, (
            "_fetch_content_pimco must use wait_until='domcontentloaded', not "
            "'networkidle'; PIMCO pages have persistent Coveo analytics beacons "
            "that never idle out (2026-07-21 health-check failure: all 3 probed "
            "articles timed out at 30s)."
        )
        assert 'wait_until="networkidle"' not in src


class TestCambridgeContentFetcher:
    def test_uses_domcontentloaded_not_networkidle(self):
        # 2026-09-20, the first real weekly audit: one Playwright timeout at
        # networkidle (30s) reported the source as "now failing". Run by hand
        # minutes later it succeeded 3/3 in ~6.5s, so the wait, not the site,
        # was the problem -- cambridgeassociates.com keeps beacons open and
        # never idles out.
        #
        # Measured before changing it, on four stored articles, old vs new:
        #   3,379 / 4,957 / 11,115 / 8,300 chars, byte-identical both ways,
        #   extraction path "primary" both ways, and 4.0s instead of 5.5-9.3s.
        #
        # NOT wait_for_selector("main p, article p"): two of those four pages
        # never satisfy it (the paragraphs are not "visible" to Playwright) and
        # that version timed out on both -- it would have broken two articles
        # that work today. A plain settle after domcontentloaded is what was
        # verified.
        # Read the CODE, not the source text: the docstring below explains why
        # networkidle and wait_for_selector are wrong, and a test that greps the
        # whole function would trip over its own explanation (and would pass on
        # a function that only mentions the right call in a comment).
        import ast
        import inspect
        import textwrap
        import fetch_content
        tree = ast.parse(textwrap.dedent(inspect.getsource(fetch_content._fetch_content_cambridge)))
        body = tree.body[0].body
        if (isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            body = body[1:]                       # drop the docstring
        src = "\n".join(ast.unparse(node) for node in body)
        assert "wait_until='domcontentloaded'" in src, (
            "_fetch_content_cambridge must use wait_until='domcontentloaded': "
            "networkidle timed out in the 2026-09-20 audit while the page was "
            "long since rendered.")
        assert "networkidle" not in src
        assert "wait_for_selector" not in src, (
            "waiting for a content selector breaks 2 of 4 stored cambridge "
            "articles (measured 2026-09-20)")


class TestTrowepriceContentFetcher:
    def test_uses_domcontentloaded_not_networkidle(self):
        # Same root cause as the fetch_articles.fetch_troweprice listing fix
        # (2026-09-03): every troweprice.com page load fires ~75 CSP-violation
        # report beacons to api.public.troweprice.com and some never settle, so
        # networkidle is a coin flip.  The article page already hit this on
        # 2026-08-30 (attempt 1 timed out at 30s, attempt 2 recovered).
        import inspect
        import fetch_content
        src = inspect.getsource(fetch_content._fetch_content_troweprice)
        assert 'wait_until="domcontentloaded"' in src, (
            "_fetch_content_troweprice must use wait_until='domcontentloaded', "
            "not 'networkidle'; troweprice.com pages have hanging CSP-violation "
            "report beacons that never idle out."
        )
        assert 'wait_until="networkidle"' not in src


class TestCohenSteersPlaywrightFetcher:
    def test_fetch_content_cohen_steers_saves_body(self, tmp_path, monkeypatch):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        html = "<html><body><article><p>%s</p></article></body></html>" % ("Cohen REIT insight. " * 30)
        monkeypatch.setattr("fetch_articles._get_playwright_page", lambda url, **kw: html)
        out = fc._fetch_content_cohen_steers({"id": "cohen-steers-001", "url": "https://cohenandsteers.com/x"})
        assert out is not None
        path, status = out
        assert status == "ok" and path.exists()
        assert "Cohen REIT insight." in path.read_text()

    def test_fetch_content_cohen_steers_none_on_browser_error(self, tmp_path, monkeypatch):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        def boom(url, **kw): raise RuntimeError("browser crash")
        monkeypatch.setattr("fetch_articles._get_playwright_page", boom)
        assert fc._fetch_content_cohen_steers({"id": "cohen-steers-002", "url": "https://x"}) is None

    def test_cohen_steers_registered(self):
        from fetch_content import CONTENT_FETCHERS
        assert "cohen-steers" in CONTENT_FETCHERS


class TestMetLifeIMFetcher:
    """MetLife IM article bodies are SSR inside div.read-more-section.richtext.

    The same page also carries a long `terms-of-use-legalText` block (~11k chars
    of boilerplate on every article) — extracting it would swamp the summariser
    with identical legal text, so it must be stripped before the body is read.

    2026-08-03: the site moved to www.metlife.com/investments/en-us/ behind a
    disclaimer cookie gate, and the body container narrowed — a bare
    `div.richtext` also matches the page's empty search widget ("Sorry, we
    couldn't find any results matching"), which would otherwise lead the text.
    """

    BODY = "MIM sees a recovery scenario as inflation impulses persist. " * 12

    LEGAL = "This material is intended solely for informational purposes. " * 20
    # Some articles append the same block INSIDE the body container, marked only
    # by a leading "Disclosure" — 9.3k of 30.5k chars on the 2026-07-20 Global
    # Risks piece, i.e. a third of what the summariser would have read.
    INLINE_DISCLOSURE = (
        "DisclosureThis material is intended solely for Institutional Investors. " * 15
    )
    # The site-search widget renders empty on every article page, inside its own
    # div.richtext. It sorts before the body in document order.
    SEARCH_WIDGET = "Sorry, we couldn't find any results matching your search."

    URL = ("https://www.metlife.com/investments/en-us/insights/"
           "macro-strategy/summer-heat/")

    def _html(self) -> str:
        return (
            "<html><body>"
            "<nav><p>Insights</p></nav>"
            f'<div class="richtext body-b1"><p>{self.SEARCH_WIDGET}</p></div>'
            f'<div class="d-none read-more-section richtext body-b1">'
            f"<p>{self.BODY}</p><p>{self.INLINE_DISCLOSURE}</p></div>"
            f'<div class="terms-of-use-legalText font-body-2"><p>{self.LEGAL}</p></div>'
            "</body></html>"
        )

    def test_saves_body_without_legal_boilerplate_or_search_widget(self, tmp_path, monkeypatch):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        resp = MagicMock(status_code=200, text=self._html())
        resp.raise_for_status = lambda: None
        monkeypatch.setattr(fc.requests, "get", lambda *a, **k: resp)

        out = fc._fetch_content_metlife_im({"id": "metlife-im-001", "url": self.URL})

        assert out is not None
        path, status = out
        assert status == "ok" and path.exists()
        text = path.read_text()
        assert "MIM sees a recovery scenario" in text
        assert "informational purposes" not in text
        assert "Institutional Investors" not in text
        assert "couldn't find any results" not in text

    def test_sends_disclaimer_cookies(self, tmp_path, monkeypatch):
        """Regression guard for the 2026-08-03 outage — without both cookies
        the article URL 302s to the disclaimer interstitial."""
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        capture: dict = {}
        resp = MagicMock(status_code=200, text=self._html())
        resp.raise_for_status = lambda: None

        def _get(url, **kwargs):
            capture.update(kwargs)
            return resp

        monkeypatch.setattr(fc.requests, "get", _get)
        fc._fetch_content_metlife_im({"id": "metlife-im-004", "url": self.URL})

        assert capture["cookies"] == {"culture": "en-us",
                                      "disclaimer": "en-us/Institution"}

    def test_none_on_http_error(self, tmp_path, monkeypatch):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)

        def boom(*a, **k):
            raise fc.requests.RequestException("500")

        monkeypatch.setattr(fc.requests, "get", boom)
        assert fc._fetch_content_metlife_im({
            "id": "metlife-im-002",
            "url": self.URL,
        }) is None

    def test_none_when_body_too_short(self, tmp_path, monkeypatch):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        html = ('<html><body><div class="d-none read-more-section richtext">'
                "<p>Too short.</p></div></body></html>")
        resp = MagicMock(status_code=200, text=html)
        resp.raise_for_status = lambda: None
        monkeypatch.setattr(fc.requests, "get", lambda *a, **k: resp)

        assert fc._fetch_content_metlife_im({
            "id": "metlife-im-003",
            "url": self.URL,
        }) is None

    def test_none_for_pdf_teaser_pages(self, tmp_path, monkeypatch):
        """The monthly Pension Funding Status pages have no read-more section —
        only a ~300-char blurb in <main> above a link to the real PDF. That is
        over MIN_CONTENT_LENGTH, so falling back to `main p` would store a
        teaser as if it were the research. It must return None instead.
        """
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        blurb = "U.S. corporate pension funded status declined in June 2026. " * 6
        assert len(blurb) > fc.MIN_CONTENT_LENGTH
        html = f"<html><body><main><p>{blurb}</p></main></body></html>"
        resp = MagicMock(status_code=200, text=html)
        resp.raise_for_status = lambda: None
        monkeypatch.setattr(fc.requests, "get", lambda *a, **k: resp)

        assert fc._fetch_content_metlife_im({
            "id": "metlife-im-005",
            "url": ("https://www.metlife.com/investments/en-us/insights/"
                    "outlooks-and-market-updates/june-2026-pension-funding-status/"),
        }) is None

    def test_metlife_im_registered(self):
        from fetch_content import CONTENT_FETCHERS
        assert "metlife-im" in CONTENT_FETCHERS


class TestVerdadFetcher:
    """Verdad articles now land on mailchi.mp — table-based email HTML.

    Those pages carry no <p> tags at all, so the old "article p" selector fell
    through _normalize_html's fallbacks to whole-page get_text() and dragged in
    the Mailchimp chrome (language picker, "Past Issues", unsubscribe footer).
    The body lives in <td class="mcnTextContent">.
    """

    BODY = "High yield spreads have compressed structurally. " * 12
    CHROME = "Translate English العربية Afrikaans Subscribe Past Issues RSS"

    def _page(self) -> str:
        return (
            "<html><body>"
            f"<div id='awesomewrap'><a>{self.CHROME}</a></div>"
            "<table><tr>"
            f"<td class='mcnTextContent'>{self.BODY}</td>"
            "</tr></table>"
            "</body></html>"
        )

    def test_extracts_email_body(self, tmp_path, monkeypatch):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        resp = MagicMock(status_code=200, text=self._page()); resp.raise_for_status = lambda: None
        monkeypatch.setattr(fc.requests, "get", lambda *a, **k: resp)

        out = fc._fetch_content_verdad({
            "id": "verdad-capital-001",
            "url": "https://mailchi.mp/verdadcap/the-maturation-of-high-yield",
        })

        assert out is not None
        path, status = out
        assert status == "ok" and path.exists()
        text = path.read_text()
        assert "High yield spreads have compressed structurally." in text
        # Regression guard: Mailchimp chrome must stay out of the body.
        assert "Past Issues" not in text
        assert "Afrikaans" not in text

    def test_none_on_http_error(self, tmp_path, monkeypatch):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        def boom(*a, **k): raise fc.requests.RequestException("500")
        monkeypatch.setattr(fc.requests, "get", boom)
        assert fc._fetch_content_verdad({"id": "verdad-capital-002", "url": "https://x"}) is None

    def test_none_when_body_too_short(self, tmp_path, monkeypatch):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        html = "<html><body><td class='mcnTextContent'>Too short.</td></body></html>"
        resp = MagicMock(status_code=200, text=html); resp.raise_for_status = lambda: None
        monkeypatch.setattr(fc.requests, "get", lambda *a, **k: resp)
        assert fc._fetch_content_verdad({"id": "verdad-capital-003", "url": "https://x"}) is None

    def test_verdad_registered(self):
        from fetch_content import CONTENT_FETCHERS
        assert "verdad-capital" in CONTENT_FETCHERS


class TestInlineTagsDoNotFuseWords:
    """Text either side of an inline tag must not be glued together.

    `el.get_text(strip=True)` drops inline markup with no separator, so every
    bolded number, linked phrase and italicised term in the corpus reached the
    LLM fused to its neighbour: `by75bpinSeptember`, and in production
    `theirConcentration`, `bookExpert`, `loseThough`. `_normalize_html` backs
    about 35 of the 42 sources, so this is the whole corpus.

    _extract_bridgewater_text and _fetch_content_matthews_asia already pass a
    separator; this brings the shared helper in line.

    Adding a separator alone trades one artefact for another -- it yields
    "September ." and "the report , page 3" -- so the spacing before closing
    punctuation is collapsed too, which is why that is asserted here rather
    than left to look like a cosmetic detail.
    """

    def test_a_bolded_number_keeps_its_spaces(self):
        html = ("<article><p>The Fed raised rates by <strong>75bp</strong> "
                "in <em>September</em>.</p></article>")
        assert _normalize_html(html, "article p") == (
            "The Fed raised rates by 75bp in September.")

    def test_a_link_does_not_swallow_the_preceding_word(self):
        html = '<article><p>See <a href="#">the report</a>, page 3.</p></article>'
        assert _normalize_html(html, "article p") == "See the report, page 3."

    def test_paragraphs_stay_on_separate_lines(self):
        # The newline between elements is the only paragraph signal the LLM
        # gets; collapsing whitespace must not eat it.
        html = "<article><p>First para.</p><p>Second para.</p></article>"
        assert _normalize_html(html, "article p") == "First para.\nSecond para."

    def test_plain_text_is_unchanged(self):
        html = "<article><p>No inline markup at all.</p></article>"
        assert _normalize_html(html, "article p") == "No inline markup at all."

    def test_runs_of_whitespace_collapse(self):
        html = "<article><p>Spaced   out\n\ttext.</p></article>"
        assert _normalize_html(html, "article p") == "Spaced out text."


# ---------------------------------------------------------------------------
# Content selectors against each source's current layout (2026-09-13)
# ---------------------------------------------------------------------------
#
# A live probe found seven fetchers whose selector matched nothing, so
# _normalize_html fell back to <main> or the whole page and the result was
# saved as "ok". Each fixture below reproduces the class names of the live
# page, with the body AND the decoy the fallback used to pick up, and each
# test asserts the primary selector matched -- the text check alone passes
# on a fallback, which is how these went unnoticed.

def _run_fetcher(fetcher, html, tmp_path, monkeypatch):
    import fetch_content as fc
    monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
    resp = MagicMock(status_code=200, text=html, content=html.encode())
    resp.raise_for_status = lambda: None
    monkeypatch.setattr(fc.requests, "get", lambda *a, **k: resp)
    fc.drain_extraction_paths()
    out = fetcher({"id": "fixture-001", "url": "https://example.com/a"})
    paths = fc.drain_extraction_paths()
    assert out is not None, "fetcher returned None"
    path, status = out
    return path.read_text(), status, paths


class TestAcadianLayouts:
    """Acadian serves two layouts. Long pieces use div.long-form__main; the
    monthly Quick Takes use div.short-form__main, which the fetcher did not
    know. Quick Takes fell back to <main>, which on the older markup was a
    list of other Quick Takes (9 of 15 stored bodies are ~480 chars of those
    titles) and on the current markup carries a 5,000-char disclaimer."""

    BODY = "Korean chipmakers forecasts have risen three times faster than prices. " * 5

    def test_quick_take_short_form_body_is_extracted(self, tmp_path, monkeypatch):
        import fetch_content as fc
        html = f"""<html><body><main>
          <div class="short-form__two-col-container">
            <div class="short-form__main short-form__main-two-col">
              <div class="short-form__main-col-l"><p>{self.BODY}</p></div>
              <div class="short-form__main-col-r"><p>Chart: forward FCF estimates.</p></div>
            </div>
          </div>
          <div class="disclaimer__container"><p>Past performance is not indicative.</p></div>
        </main></body></html>"""
        text, status, paths = _run_fetcher(fc._fetch_content_acadian_asset, html, tmp_path, monkeypatch)
        assert paths == ["primary"]
        assert "three times faster" in text and "forward FCF" in text
        assert "Past performance" not in text

    def test_long_form_body_still_extracted(self, tmp_path, monkeypatch):
        import fetch_content as fc
        html = f"""<html><body><main>
          <div class="long-form__main"><p>{self.BODY}</p></div>
          <div class="disclaimer__container"><p>Past performance is not indicative.</p></div>
        </main></body></html>"""
        text, status, paths = _run_fetcher(fc._fetch_content_acadian_asset, html, tmp_path, monkeypatch)
        assert paths == ["primary"]
        assert "three times faster" in text and "Past performance" not in text


class TestResearchAffiliatesNextPayload:
    """After the Syzygy rebrand the article page is a Next.js App Router
    shell: the static HTML holds navigation, a "Loading..." placeholder and
    the footer, and the body arrives as an HTML string inside
    self.__next_f.push([1, "..."]) script payloads. div.rendered-html no
    longer exists, so every article since fell to the whole page -- 9 of 19
    stored bodies are navigation and author blocks."""

    @staticmethod
    def _page(fragment: str) -> str:
        push = "self.__next_f.push(" + json.dumps([1, fragment]) + ")"
        return (
            "<html><body><nav>STRATEGIES INSIGHTS AAI TOOL</nav>"
            "<div>Loading...</div><footer>Newport Beach, CA</footer>"
            f"<script>{push}</script></body></html>"
        )

    BODY = "Valuations embed expectations that the price asks and answers implicitly. " * 4

    def test_body_is_read_from_the_next_payload(self, tmp_path, monkeypatch):
        import fetch_content as fc
        html = self._page(
            f'<div><p class="ckeditor-paragraph show-when-logged-out show-when-logged-in">{self.BODY}</p>'
            '<p class="ckeditor-paragraph show-when-logged-in">1. A footnote on syzygies.</p></div>')
        text, status, paths = _run_fetcher(fc._fetch_content_researchaffiliates, html, tmp_path, monkeypatch)
        assert paths == ["primary"]
        assert "price asks and answers" in text and "footnote on syzygies" in text
        assert "STRATEGIES" not in text and "Loading" not in text and "Newport" not in text

    def test_a_logged_out_only_lede_is_kept(self, tmp_path, monkeypatch):
        """Article 1122 marks its lede show-when-logged-out only, and the
        logged-in paragraphs do not repeat it. Filtering on visibility, which
        looks like de-duplication, drops the opening of the article."""
        import fetch_content as fc
        html = self._page(
            '<p class="ckeditor-paragraph show-when-logged-out">LEDE artificial intelligence is powerful.</p>'
            f'<p class="ckeditor-paragraph show-when-logged-in">{self.BODY}</p>')
        text, _, paths = _run_fetcher(fc._fetch_content_researchaffiliates, html, tmp_path, monkeypatch)
        assert paths == ["primary"]
        assert "LEDE" in text and "price asks and answers" in text

    def test_payload_split_across_several_pushes_is_joined(self, tmp_path, monkeypatch):
        import fetch_content as fc
        frag = (f'<p class="ckeditor-paragraph show-when-logged-in">{self.BODY}</p>'
                '<p class="ckeditor-paragraph show-when-logged-in">SECOND-CHUNK-ONLY closing line.</p>')
        half = len(frag) // 2
        pushes = "".join(
            "<script>self.__next_f.push(" + json.dumps([1, part]) + ")</script>"
            for part in (frag[:half], frag[half:]))
        html = f"<html><body><nav>STRATEGIES</nav>{pushes}</body></html>"
        text, _, paths = _run_fetcher(fc._fetch_content_researchaffiliates, html, tmp_path, monkeypatch)
        assert paths == ["primary"]
        assert "price asks and answers implicitly." in text
        assert "SECOND-CHUNK-ONLY" in text

    def test_no_payload_is_not_saved_as_ok(self, tmp_path, monkeypatch):
        """If the payload format moves again, the shell must not be saved."""
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        html = "<html><body><nav>STRATEGIES INSIGHTS</nav><div>" + "Loading... " * 40 + "</div></body></html>"
        resp = MagicMock(status_code=200, text=html); resp.raise_for_status = lambda: None
        monkeypatch.setattr(fc.requests, "get", lambda *a, **k: resp)
        assert fc._fetch_content_researchaffiliates({"id": "ra-x", "url": "https://x"}) is None


class TestVerdadMailchimpTemplate:
    """Verdad's Mailchimp template now renders the whole issue inside
    #templateFooter, next to the preferences and disclaimer blocks. The
    fetcher decomposed #templateFooter as boilerplate, which deleted the
    body, so .mcnTextContent matched nothing and the page fell back to the
    whole document: the archive bar's language picker plus one sentence (the
    three most recent stored bodies, ~500 chars)."""

    BODY = "From 1926 to 2007, small caps earned a 2% per year premium over large caps. " * 4

    def _page(self):
        return f"""<html><body>
          <div id="awesomebar">Campaign URL Translate English Afrikaans Deutsch</div>
          <table id="bodyTable"><tr><td id="bodyCell">
            <table id="templatePreheader"><tr><td class="mcnTextContent">View this email in your browser</td></tr></table>
            <table id="templateHeader"></table>
            <table id="templateBody"></table>
            <table id="templateFooter">
              <tr><td class="mcnTextContent">Small Caps in 2026: The Lottery and the Leftovers</td></tr>
              <tr><td class="mcnTextContent">{self.BODY}</td></tr>
              <tr><td class="mcnTextContent">Want to change how you receive these emails? You can update your preferences or unsubscribe.</td></tr>
              <tr><td class="mcnTextContent">Disclaimers: This does not constitute an offer.</td></tr>
            </table>
          </td></tr></table></body></html>"""

    def test_body_inside_template_footer_is_extracted(self, tmp_path, monkeypatch):
        import fetch_content as fc
        text, status, paths = _run_fetcher(fc._fetch_content_verdad, self._page(), tmp_path, monkeypatch)
        assert paths == ["primary"]
        assert "Lottery and the Leftovers" in text and "2% per year premium" in text

    def test_mailchimp_boilerplate_is_dropped(self, tmp_path, monkeypatch):
        import fetch_content as fc
        text, _, _ = _run_fetcher(fc._fetch_content_verdad, self._page(), tmp_path, monkeypatch)
        for junk in ("View this email", "Want to change", "unsubscribe", "Disclaimers", "Afrikaans"):
            assert junk not in text, junk


def _fake_playwright(monkeypatch, html, status=None):
    """Make `from playwright.sync_api import sync_playwright` render `html`.

    With `status`, goto returns a response carrying that HTTP status."""
    import playwright.sync_api as pw

    class _Page:
        def goto(self, *a, **k):
            return None if status is None else type("R", (), {"status": status})()
        def wait_for_timeout(self, *a, **k): pass
        def wait_for_selector(self, *a, **k): pass
        def content(self): return html

    class _Ctx:
        def new_page(self): return _Page()

    class _Browser:
        def new_context(self, **k): return _Ctx()
        def new_page(self, **k): return _Page()
        def close(self): pass

    class _PW:
        chromium = type("C", (), {"launch": staticmethod(lambda **k: _Browser())})()
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(pw, "sync_playwright", lambda: _PW())


class TestTrowepriceLayouts:
    """No selector in the troweprice list has matched for as long as the
    corpus goes back: the AEM page has no <main>/<article> and the body is
    in div.article-lhs. All 58 stored bodies are whole-page text, ending in
    the OneTrust cookie-preferences panel. Podcast episodes use a second
    layout, div.grid-layout-container (overview + transcript)."""

    BODY = "Solid earnings growth and AI-driven investment continue to support equities. " * 4

    def _run(self, html, tmp_path, monkeypatch):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        _fake_playwright(monkeypatch, html)
        fc.drain_extraction_paths()
        out = fc._fetch_content_troweprice({"id": "trp-001", "url": "https://www.troweprice.com/x"})
        paths = fc.drain_extraction_paths()
        assert out is not None
        return out[0].read_text(), paths

    def test_article_body_is_article_lhs(self, tmp_path, monkeypatch):
        html = f"""<html><body>
          <div class="responsivegrid article-lhs"><div class="cmp-contentfragment__elements">
            <div class="b-flow-space"><p>{self.BODY}</p></div></div></div>
          <div class="responsivegrid article-rhs"><p>Related: Why we have become more positive</p></div>
          <div class="responsivegrid article-bottom"><p>Additional Disclosures glossary.</p></div>
          <div id="onetrust-pc-sdk"><p>Confirm My Choices cookie list</p></div>
        </body></html>"""
        text, paths = self._run(html, tmp_path, monkeypatch)
        assert paths == ["primary"]
        assert "AI-driven investment" in text
        for junk in ("Confirm My Choices", "Related:", "Additional Disclosures"):
            assert junk not in text, junk

    def test_podcast_transcript_layout(self, tmp_path, monkeypatch):
        html = f"""<html><body>
          <div class="grid-layout-container"><p>Overview of this episode.</p>
            <div class="b-flow-space"><p>{self.BODY}</p></div></div>
          <div id="onetrust-pc-sdk"><p>Confirm My Choices cookie list</p></div>
        </body></html>"""
        text, paths = self._run(html, tmp_path, monkeypatch)
        assert paths == ["primary"]
        assert "Overview of this episode" in text and "AI-driven investment" in text
        assert "Confirm My Choices" not in text


class TestTrowepriceSoftNotFound:
    def test_page_not_found_is_not_saved(self, tmp_path, monkeypatch):
        """A withdrawn article serves a soft 404 ("T. Rowe Price Page Not
        Found") whose site-picker text sits in div.grid-layout-container --
        the podcast container -- so the selector matches and 688 chars of
        "For access to all of the T. Rowe Price websites" would be saved as
        ok. Seen live 2026-09-13 on from-saving-to-spending-retirement-spending-plan."""
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        html = ("<html><head><title>T. Rowe Price Page Not Found</title></head><body>"
                '<div class="grid-layout-container"><p>'
                + "For access to all of the T. Rowe Price websites, please use the following. " * 5
                + "</p></div></body></html>")
        _fake_playwright(monkeypatch, html)
        assert fc._fetch_content_troweprice({"id": "trp-404", "url": "https://www.troweprice.com/x"}) is None


class TestWellingtonGonePage:
    """2026-10-25 weekly audit: "Personalized Cancer Vaccines" (stored 14,483
    chars) now answers HTTP 404 with Wellington's "Page Not Found" page. Its
    footer sits in .cmp-text, so the fetcher saved 403 chars of copyright and
    newsletter text as ok: the audit called it body_shrunk and offered
    --accept, which would have replaced the article with the footer."""

    FOOTER = ('<html><head><title>Page Not Found | Wellington Management</title></head><body>'
              '<div class="cmp-text"><p>' + "© Copyright 2026 Wellington Management Company LLP. " * 4
              + '</p></div><div class="cmp-text"><p>Get similar insights delivered straight to your inbox.</p></div>'
              '</body></html>')
    BODY = ('<html><body><div class="cmp-text"><p>'
            + "Therapeutic cancer vaccines help the immune system attack existing cancer cells. " * 4
            + '</p></div></body></html>')

    def _fetch(self, html, status, tmp_path, monkeypatch):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        _fake_playwright(monkeypatch, html, status=status)
        art = {"id": "wel-1", "url": "https://www.wellington.com/en/insights/gone"}
        return fc.fetch_with_evidence(art, fc._fetch_content_wellington)

    def test_a_404_is_page_gone_and_nothing_is_saved(self, tmp_path, monkeypatch):
        import failure_labels
        for status in (404, 410):
            outcome, evidence = self._fetch(self.FOOTER, status, tmp_path, monkeypatch)
            assert outcome is None
            assert not (tmp_path / "wel-1.txt").exists()
            assert failure_labels.classify_content_failure(evidence)[0] == "page_gone"

    def test_a_live_article_is_still_saved(self, tmp_path, monkeypatch):
        outcome, _ = self._fetch(self.BODY, 200, tmp_path, monkeypatch)
        assert outcome is not None
        assert "Therapeutic cancer vaccines" in (tmp_path / "wel-1.txt").read_text()


class TestManGroupLayout:
    """man.com is Drupal, but none of .field--body p / .article-body p /
    .node__content p exist; all 51 stored bodies are the <main> fallback,
    opening with the breadcrumb and closing with the Important information
    accordion. The body is div.digital-article (div.paragraph-body also
    matches, but nine times, including the header and the disclaimer)."""

    BODY = "Technology giants are flooding the bond market to pay for data centres. " * 4

    def test_body_is_digital_article(self, tmp_path, monkeypatch):
        import fetch_content as fc
        html = f"""<html><body><main>
          <div class="paragraph-body"><p>Home &gt; Insights</p><p>ARTICLE | 4 MIN | VIEWS FROM THE FLOOR</p></div>
          <div class="col-12 col-lg-8"><div class="paragraph-body">
            <div class="digital-article"><p>{self.BODY}</p></div></div></div>
          <div class="accordion"><div class="paragraph-body"><p>Important information This is communicated by Man.</p></div></div>
          <div class="section container"><p>Related insights Podcast 46 min</p></div>
        </main></body></html>"""
        text, status, paths = _run_fetcher(fc._fetch_content_man, html, tmp_path, monkeypatch)
        assert paths == ["primary"]
        assert "flooding the bond market" in text
        for junk in ("Home > Insights", "VIEWS FROM THE FLOOR", "Important information", "Related insights"):
            assert junk not in text, junk


class TestAqrLayout:
    """None of .article-content p / .article__body p / .research-detail p
    exist on aqr.com; stored bodies are the <main> fallback, opening with the
    unrendered ${ numberSection } ${ text } template and carrying the
    ~4,400-char disclaimer section. The body is div.article-page-body;
    div.article-page__body, one level up, also holds Related Thinking."""

    BODY = "Tax-aware long-short strategies balance pre-tax returns with tax benefits. " * 3

    def test_body_is_article_page_body(self, tmp_path, monkeypatch):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        html = f"""<html><body><main>
          <div class="article-nav"><div class="article-nav__left">${{ numberSection }} ${{ text }}</div></div>
          <div class="article-page__body">
            <div class="article-page-body"><div class="richtext"><p>{self.BODY}</p></div></div>
            <section class="article-page__related__insight"><p>Related Thinking Liquidity without Liquidation</p></section>
          </div>
          <section class="article-page__disclaimer"><div class="richtext"><p>This material is intended for informational purposes only.</p></div></section>
        </main></body></html>"""
        _fake_playwright(monkeypatch, html)
        fc.drain_extraction_paths()
        out = fc._fetch_content_aqr({"id": "aqr-001", "url": "https://www.aqr.com/x"})
        paths = fc.drain_extraction_paths()
        assert out is not None
        text = out[0].read_text()
        assert paths == ["primary"]
        assert "pre-tax returns" in text
        for junk in ("numberSection", "Related Thinking", "informational purposes"):
            assert junk not in text, junk


class TestMsciLayout:
    """MSCI article pages have no <article> and no semantic body class --
    only Tailwind utilities (ms-flex ms-flex-col ms-gap-4 also wraps the
    sidebar product cards). "main article p" matched nothing and every body
    was the <main> fallback, which on inspection is the right content: title,
    byline, preview/body, and the legal footer. Naming <main> explicitly
    keeps that content and keeps the fallback WARN meaningful -- left as a
    fallback, it would fire for msci every run and teach its reader to
    ignore it."""

    def test_main_is_the_primary_selector(self, tmp_path, monkeypatch):
        import fetch_content as fc
        body = "How a factor index is built shapes what it delivers. " * 4
        html = f"""<html><body><header>MSCI menu</header><main>
          <section class="section"><div class="ms-flex ms-flex-col ms-gap-4"><p>Preview</p><p>{body}</p></div></section>
        </main><footer>Footer links</footer></body></html>"""
        import msci_gate
        monkeypatch.setattr(msci_gate, "fetch_article_page",
                            lambda u, **k: msci_gate.ArticlePage(html=html, final_url=u, status=200))
        text, status, paths = _run_fetcher(fc._fetch_content_msci, html, tmp_path, monkeypatch)
        assert paths == ["primary"]
        assert "factor index is built" in text
        assert "MSCI menu" not in text and "Footer links" not in text


class TestBaillieGiffordTranscript:
    """2026-10-28 two Vinted interview pages (ic-article, video) were saved as
    the 280-char "Watch ... here" line plus the author bio and declined by the
    summariser. The page carries the whole interview (26K chars, 92 paragraphs)
    in <section aria-label="Transcript">, but as HTML-escaped text, so
    `main p` matched none of it."""
    ESCAPED = ("&lt;p&gt;&lt;strong&gt;Robert Natzler (RN):&lt;/strong&gt; Vinted is an online "
               "second-hand marketplace based in Lithuania. " + "It took off after 2017. " * 10
               + "&lt;/p&gt;&lt;p&gt;&amp;nbsp;&lt;/p&gt;&lt;p&gt;&lt;strong&gt;MD:&lt;/strong&gt; "
               "We have a strong cost orientation.&lt;/p&gt;")

    def _page(self, transcript: str) -> str:
        return ("<html><body><main>"
                "<p>Watch short highlights from our conversation with Vinted CFO here.</p>"
                f'<section class="Transcript_seoOnly__mQuLB" aria-label="Transcript"><div>{transcript}</div></section>'
                "<p>Robert joined Baillie Gifford in 2015 and is an investment manager.</p>"
                "</main></body></html>")

    def _run(self, tmp_path, monkeypatch, html):
        import fetch_content as fc
        monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
        resp = MagicMock(status_code=200, text=html); resp.raise_for_status = lambda: None
        monkeypatch.setattr(fc.requests, "get", lambda *a, **k: resp)
        out = fc._fetch_content_baillie_gifford({"id": "bg-v", "url": "https://www.bailliegifford.com/x"})
        return out and out[0].read_text()

    def test_the_escaped_transcript_is_saved_as_paragraphs(self, tmp_path, monkeypatch):
        text = self._run(tmp_path, monkeypatch, self._page(self.ESCAPED))
        lines = text.splitlines()
        assert "Robert Natzler (RN): Vinted is an online second-hand marketplace" in text
        assert "MD: We have a strong cost orientation." in lines
        assert "<p>" not in text and "&lt;" not in text
        assert lines[0].startswith("Watch short highlights")

    def test_a_page_without_a_transcript_is_unchanged(self, tmp_path, monkeypatch):
        html = ("<html><body><main><p>" + "Charting the trends beyond AI. " * 10 + "</p></main></body></html>")
        text = self._run(tmp_path, monkeypatch, html)
        assert text == ("Charting the trends beyond AI. " * 10).strip()

    def test_a_transcript_in_real_paragraphs_is_not_saved_twice(self, tmp_path, monkeypatch):
        real = "<p>RN: " + "Vinted is a marketplace. " * 10 + "</p>"
        text = self._run(tmp_path, monkeypatch, self._page(real))
        assert text.count("RN: Vinted is a marketplace.") == 1


class TestJpmamLayouts:
    """J.P. Morgan AM serves two article templates side by side (checked live
    2026-12-22). Older pages wrap the body in `.jpm-am-editorial-rich-text-field`;
    newer ones (URL slug ends in a random suffix, e.g. ...-bsef74pql5/) use
    `.tf-jpm-am-editorial-rich-text-field`, carry no <article> or <main>, and
    so the whole-page fallback returned 0 chars -- two new articles saved
    nothing on 2026-12-22 03:50 BJT. Both templates must hit the primary
    selector.
    """

    BODY = "Consumer spending represents 68% of GDP, a figure that has remained steady. " * 6
    DECOY = "Not FDIC insured. No bank guarantee. May lose value."

    def _page(self, cls: str) -> str:
        return (
            "<html><body>"
            f"<div class='disclaimer'><p>{self.DECOY}</p></div>"
            f"<div class='{cls}'><div class='cmp-text'>"
            f"<p>{self.BODY}</p><p>So what? For the stock market these days.</p>"
            "</div></div>"
            "</body></html>"
        )

    def test_new_tf_template_hits_primary(self, tmp_path, monkeypatch):
        import fetch_content as fc
        html = self._page("tf-jpm-am-editorial-rich-text-field tf-section tf-track-datalayer")
        text, status, paths = _run_fetcher(fc._fetch_content_jpmam, html, tmp_path, monkeypatch)
        assert status == "ok" and paths == ["primary"]
        assert "Consumer spending represents 68% of GDP" in text
        assert "So what?" in text
        assert self.DECOY not in text

    def test_old_template_still_hits_primary(self, tmp_path, monkeypatch):
        import fetch_content as fc
        html = self._page("jpm-am-editorial-rich-text-field section")
        text, status, paths = _run_fetcher(fc._fetch_content_jpmam, html, tmp_path, monkeypatch)
        assert status == "ok" and paths == ["primary"]
        assert "Consumer spending represents 68% of GDP" in text
        assert self.DECOY not in text
