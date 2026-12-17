"""MSCI article pages through a stock browser (2026-12-17).

A plain requests.get of an MSCI article page returns Akamai's "Challenge
Validation" page; a default Playwright Chromium passes it unaided. Decided
with the user: the browser passes the challenge in its DEFAULT configuration
or the page is a known block -- no disguise (user agent, viewport, init
scripts, stored state) and no other way of fetching. Task book v4 sections 4-5.
"""
import itertools

import pytest

import failure_labels
import fetch_content as fc
import msci_gate

URL = "https://www.msci.com/research-and-insights/blog-post/some-article"
CHALLENGE = ("<html><head><title>Challenge Validation</title></head><body>"
             "<script>var cp_clge_done=0</script></body></html>")
BODY = "How a factor index is built shapes what it delivers. " * 6
ARTICLE = f"<html><body><header>menu</header><main><p>{BODY}</p></main></body></html>"


class FakeFrame:
    pass


class FakeRequest:
    resource_type = "document"


class FakeResponse:
    def __init__(self, status, url, frame):
        self.status, self.url, self.frame, self.request = status, url, frame, FakeRequest()


class FakePage:
    """Serves a script of contents, one per page.content() call (last one repeats)."""

    def __init__(self, script, status=200, final_url=URL, goto_error=None, log=None):
        self.script, self.status, self.url, self.goto_error = list(script), status, final_url, goto_error
        self.main_frame = FakeFrame()
        self.handlers, self.log = {}, log if log is not None else []
        self.goto_calls = []

    def on(self, event, cb):
        self.handlers[event] = cb

    def goto(self, url, **kw):
        self.goto_calls.append((url, kw))
        if self.goto_error:
            raise self.goto_error
        self.handlers["response"](FakeResponse(self.status, self.url, self.main_frame))

    def content(self):
        return self.script.pop(0) if len(self.script) > 1 else self.script[0]

    def __getattr__(self, name):          # anything else is a disguise attempt
        raise AssertionError(f"page.{name} is not part of a stock fetch")


class FakeContext:
    def __init__(self, page, calls):
        self._page, self.calls = page, calls

    def new_page(self, *a, **k):
        self.calls.append(("new_page", a, k))
        return self._page

    def __getattr__(self, name):
        raise AssertionError(f"context.{name} is not part of a stock fetch")


class FakeBrowser:
    def __init__(self, page, calls):
        self.page, self.calls, self.closed = page, calls, False

    def new_context(self, *a, **k):
        self.calls.append(("new_context", a, k))
        return FakeContext(self.page, self.calls)

    def close(self):
        self.closed = True

    def __getattr__(self, name):
        raise AssertionError(f"browser.{name} is not part of a stock fetch")


class FakePlaywright:
    def __init__(self, page, calls, launch_error=None):
        self.page, self.calls, self.launch_error = page, calls, launch_error
        self.browsers = []
        outer = self

        class Chromium:
            def launch(self, *a, **k):
                calls.append(("launch", a, k))
                if outer.launch_error:
                    raise outer.launch_error
                b = FakeBrowser(outer.page, calls)
                outer.browsers.append(b)
                return b

            def __getattr__(self, name):
                raise AssertionError(f"chromium.{name} is not part of a stock fetch")
        self.chromium = Chromium()


@pytest.fixture
def browser(monkeypatch):
    """Install a fake sync_playwright; returns a function to configure it."""
    import playwright.sync_api as sa
    state = {}

    def install(script, **kw):
        launch_error = kw.pop("launch_error", None)
        calls = []
        page = FakePage(script, **kw)
        pw = FakePlaywright(page, calls, launch_error)

        class CM:
            def __enter__(self_):
                return pw

            def __exit__(self_, *a):
                return False
        monkeypatch.setattr(sa, "sync_playwright", lambda: CM())
        state.update(page=page, calls=calls, pw=pw)
        return state

    clock = itertools.count()
    monkeypatch.setattr(msci_gate.time, "sleep", lambda s: None)
    # each monotonic() call advances 0.5 s, so waits end without real time passing
    monkeypatch.setattr(msci_gate.time, "monotonic", lambda: next(clock) * 0.5)
    monkeypatch.setattr(msci_gate, "_last_article_fetch", 0.0)
    return install


def _fetch(**kw):
    return msci_gate.fetch_article_page(URL, **kw)


def test_the_article_is_read_after_the_challenge_clears_and_leaves_no_failure(browser):
    st = browser([CHALLENGE, CHALLENGE, ARTICLE])
    res = _fetch()
    assert res.failure is None and "factor index" in res.html
    assert st["pw"].browsers[0].closed
    fc._failure_hints.clear()


def test_the_page_is_a_stock_browser_with_no_disguise_and_one_navigation(browser):
    """Floor test (review round 1, item 3): nothing is passed to launch, the
    context or the page -- no user agent, viewport, init script, storage state,
    headers or routes -- and the single navigation does not wait for networkidle."""
    st = browser([ARTICLE])
    _fetch()
    assert st["calls"] == [("launch", (), {}), ("new_context", (), {}), ("new_page", (), {})]
    assert len(st["page"].goto_calls) == 1
    assert "networkidle" not in str(st["page"].goto_calls[0][1])


def test_a_challenge_that_never_clears_is_blocked_with_the_marker_as_evidence(browser):
    st = browser([CHALLENGE])
    res = _fetch(total_timeout_s=5)
    assert res.html is None
    assert res.failure[0] == "blocked_by_bot_protection" and "Akamai" in res.failure[1]
    assert "Challenge Validation" in res.failure[1]           # which marker matched
    assert len(st["page"].goto_calls) == 1                    # no second navigation after the timeout


def test_a_challenge_next_to_a_main_is_still_refused(browser):
    browser([CHALLENGE + ARTICLE.replace("<html>", "")])
    res = _fetch(total_timeout_s=5)
    assert res.html is None and res.failure[0] == "blocked_by_bot_protection"


def test_launch_failure_and_navigation_timeout_are_fetch_errors_not_blocks(browser):
    browser([ARTICLE], launch_error=RuntimeError("no chromium"))
    assert _fetch().failure[0] == "fetch_error"
    browser([ARTICLE], goto_error=TimeoutError("Timeout 30000ms exceeded"))
    res = _fetch()
    assert res.failure[0] == "fetch_error" and "navigation" in res.failure[1]


def test_a_404_or_410_keeps_page_gone_and_a_5xx_is_a_fetch_error(browser):
    for status, label in ((404, "page_gone"), (410, "page_gone"), (503, "fetch_error")):
        browser([ARTICLE], status=status)
        assert _fetch().failure[0] == label


def test_a_redirect_to_the_section_page_is_refused_and_classified_as_the_existing_rules_do(browser):
    section = "https://www.msci.com/research-and-insights/blog-post"
    browser([ARTICLE], final_url=section)
    res = _fetch()
    assert res.html is None
    assert res.failure == ("page_gone", f"redirected to {section}")
    # the same evidence through the shared classifier gives the same label
    ev = {"responses": [{"status": 200, "url": URL, "final_url": section,
                         "content_type": "text/html", "challenge": False}]}
    assert failure_labels.classify_content_failure(ev)[0] == "page_gone"


def test_another_article_or_a_sibling_listing_is_refused_not_stored(browser):
    other = "https://www.msci.com/research-and-insights/blog-post/another-article"
    browser([ARTICLE], final_url=other)
    res = _fetch()
    assert res.html is None and res.failure[0] == "fetch_error" and other in res.failure[1]


def test_trailing_slash_and_case_do_not_make_a_different_article(browser):
    browser([ARTICLE], final_url=URL.upper().replace("HTTPS", "https") + "/")
    assert _fetch().failure is None


def test_a_page_without_main_and_without_challenge_is_handed_on_for_selector_miss(browser):
    browser(["<html><body><p>nothing here</p></body></html>"])
    res = _fetch()
    assert res.failure is None and "nothing here" in res.html


def test_articles_are_spaced_by_at_least_three_seconds(browser, monkeypatch):
    sleeps = []
    browser([ARTICLE])
    monkeypatch.setattr(msci_gate.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(msci_gate.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(msci_gate, "_last_article_fetch", 99.0)    # the previous article ended 1 s ago
    _fetch()
    assert sleeps[0] == pytest.approx(2.0)
    assert msci_gate.ARTICLE_MIN_GAP_S >= 3.0 and msci_gate.ARTICLE_TOTAL_TIMEOUT_S <= 30.0


# --- through the fetcher and the failure classifier ---------------------------

def _through_fetcher(monkeypatch, tmp_path, page):
    monkeypatch.setattr(fc, "CONTENT_DIR", tmp_path)
    monkeypatch.setattr(msci_gate, "fetch_article_page", lambda u, **k: page)
    return fc.fetch_with_evidence({"id": "msci-x", "url": URL}, fc._fetch_content_msci)


@pytest.mark.parametrize("failure,label", [
    (("blocked_by_bot_protection", "Akamai challenge page still shown after waiting"), "blocked_by_bot_protection"),
    (("fetch_error", "navigation failed: TimeoutError"), "fetch_error"),
    (("page_gone", f"HTTP 404 at {URL}"), "page_gone"),
    (("page_gone", "redirected to https://www.msci.com/research-and-insights/"), "page_gone"),
])
def test_every_refusal_reaches_the_classifier_with_its_label_and_stores_nothing(monkeypatch, tmp_path, failure, label):
    out, evidence = _through_fetcher(monkeypatch, tmp_path, msci_gate.ArticlePage(failure=failure))
    assert out is None and not list(tmp_path.iterdir())
    got, detail = failure_labels.classify_content_failure(evidence)
    assert got == label and detail == failure[1]
    assert got != "unknown"


def test_a_good_page_is_stored_and_leaves_no_hint(monkeypatch, tmp_path):
    out, evidence = _through_fetcher(monkeypatch, tmp_path,
                                     msci_gate.ArticlePage(html=ARTICLE, final_url=URL, status=200))
    assert out and out[1] == "ok" and "factor index" in out[0].read_text()
    assert evidence["hints"] == []


# --- other sources must not notice ---------------------------------------------

def test_a_change_in_the_msci_page_code_moves_only_the_msci_version(monkeypatch):
    msci = {"source_id": "msci-research", "url": URL}
    others = [a for a in ({"source_id": sid, "url": "https://example.com/a"}
                          for sid in fc.CONTENT_FETCHERS if sid != "msci-research")]
    before_m = fc.code_version_for(msci)
    before_o = [fc.code_version_for(a) for a in others]
    real = fc.inspect.getsource
    monkeypatch.setattr(fc.inspect, "getsource",
                        lambda o: real(o) + "# changed" if o is msci_gate else real(o))
    assert fc.code_version_for(msci) != before_m
    assert [fc.code_version_for(a) for a in others] == before_o
    assert fc._fetch_content_msci.code_deps == ("msci_gate",)


def test_other_4xx_and_a_challenge_with_a_5xx_are_not_stored(browser):
    for status, label in ((400, "fetch_error"), (403, "blocked_by_bot_protection"), (429, "blocked_by_bot_protection")):
        browser([ARTICLE.replace("<main>", "<main>" + "<a href='/x'>l</a>" * 2)], status=status)
        res = _fetch()
        assert res.html is None and res.failure[0] == label, status
    browser([CHALLENGE], status=503)
    res = _fetch(total_timeout_s=3)
    assert "HTTP 503" in res.failure[1]
    assert res.failure[0] == "blocked_by_bot_protection"


def test_a_404_seen_before_the_load_event_timed_out_stays_page_gone(browser):
    class Slow(FakePage):
        def goto(self, url, **kw):
            self.goto_calls.append((url, kw))
            self.handlers["response"](FakeResponse(404, self.url, self.main_frame))
            raise TimeoutError("Timeout exceeded")
    st = browser([ARTICLE])
    st["pw"].page = st["page"] = Slow([ARTICLE])
    res = _fetch()
    assert res.html is None and res.failure == ("page_gone", f"HTTP 404 at {URL}")


def test_the_budget_covers_launch_and_the_wait_not_just_the_polling(browser, monkeypatch):
    """30 s in all: the navigation gets only what is left, and a page that
    clears after the deadline is not accepted."""
    st = browser([CHALLENGE] * 25 + [ARTICLE])     # clears only after the 30 s are gone
    t = {"now": 0.0}
    monkeypatch.setattr(msci_gate.time, "monotonic", lambda: t["now"])
    monkeypatch.setattr(msci_gate.time, "sleep", lambda s: t.update(now=t["now"] + s))
    orig = st["pw"].chromium.launch
    def slow_launch(*a, **k):
        t["now"] += 20.0                      # a slow browser start eats the budget
        return orig(*a, **k)
    st["pw"].chromium.launch = slow_launch
    res = _fetch(total_timeout_s=30)
    assert st["page"].goto_calls[0][1]["timeout"] <= 10000
    assert t["now"] <= 30.5                  # never past the budget by more than one poll
    assert res.html is None and res.failure[0] == "blocked_by_bot_protection"


def test_a_site_refusal_page_with_its_own_navigation_is_access_denied_as_the_existing_rules_say(browser):
    nav = "<a href='/x'>l</a>" * 25
    browser([f"<html><body>{nav}<main><p>{BODY}</p></main></body></html>"], status=403)
    res = _fetch()
    assert res.html is None and res.failure[0] == "access_denied"


def test_no_navigation_is_started_when_the_launch_used_the_whole_budget(browser, monkeypatch):
    st = browser([ARTICLE])
    t = {"now": 0.0}
    monkeypatch.setattr(msci_gate.time, "monotonic", lambda: t["now"])
    orig = st["pw"].chromium.launch
    def slow_launch(*a, **k):
        t["now"] += 31.0
        return orig(*a, **k)
    st["pw"].chromium.launch = slow_launch
    res = _fetch(total_timeout_s=30)
    assert st["page"].goto_calls == [] and res.failure[0] == "fetch_error"


def test_a_page_read_back_after_the_deadline_is_not_accepted(browser, monkeypatch):
    st = browser([ARTICLE])
    t = {"now": 0.0}
    monkeypatch.setattr(msci_gate.time, "monotonic", lambda: t["now"])
    page = st["page"]
    orig = page.content
    def late_content():
        t["now"] += 31.0
        return orig()
    page.content = late_content
    res = _fetch(total_timeout_s=30)
    assert res.html is None and res.failure is not None


def test_the_url_of_a_page_that_changed_while_read_never_pairs_with_the_old_html(browser):
    """The first read returns another article's html while the url flips to the
    requested one underneath it; that pair is discarded and the page read again."""
    other = "https://www.msci.com/research-and-insights/blog-post/another-article"

    class Flipping(FakePage):
        reads = 0

        def content(self):
            Flipping.reads += 1
            if Flipping.reads == 1:
                html = ARTICLE.replace(BODY, "OTHER ARTICLE " * 10)
                self.url = URL            # the navigation landed while we were reading
                return html
            return ARTICLE
    st = browser([ARTICLE])
    page = Flipping([ARTICLE], final_url=other)
    st["pw"].page = st["page"] = page
    res = _fetch()
    assert Flipping.reads >= 2
    assert res.failure is None and "OTHER ARTICLE" not in res.html and "factor index" in res.html


def test_a_404_is_kept_when_the_html_arrives_after_the_deadline(browser, monkeypatch):
    st = browser([ARTICLE], status=404)
    t = {"now": 0.0}
    monkeypatch.setattr(msci_gate.time, "monotonic", lambda: t["now"])
    page, orig = st["page"], st["page"].content
    page.content = lambda: (t.update(now=t["now"] + 31.0), orig())[1]
    res = _fetch(total_timeout_s=30)
    assert res.html is None and res.failure == ("page_gone", f"HTTP 404 at {URL}")


def test_a_late_read_never_pairs_new_status_with_old_html(browser, monkeypatch):
    """403 refusal page read in time, then the site answers 200, but that html
    only comes back after the deadline: the refusal page is judged by its own 403."""
    nav = "<a href='/x'>l</a>" * 25
    refusal = f"<html><body>{nav}<article><p>{BODY}</p></article></body></html>"
    st = browser([refusal, ARTICLE], status=403)
    t = {"now": 0.0}
    monkeypatch.setattr(msci_gate.time, "monotonic", lambda: t["now"])
    page = st["page"]
    reads = {"n": 0}
    def content():
        reads["n"] += 1
        if reads["n"] == 1:
            return refusal                       # in time, no <main>: keeps polling
        page.handlers["response"](FakeResponse(200, URL, page.main_frame))
        t["now"] += 31.0                         # the second html arrives too late
        return ARTICLE
    page.content = content
    res = _fetch(total_timeout_s=30)
    assert res.html is None and res.failure[0] == "access_denied"


def test_a_gone_answer_that_follows_a_readable_page_still_wins(browser, monkeypatch):
    """A 200 page without <main> is read in time, then the site answers 404/410 and the
    html behind it only returns after the deadline: the old body must not be stored."""
    article_only = f"<html><body><article><p>{BODY}</p></article></body></html>"
    for gone in (404, 410):
        st = browser([article_only])
        t = {"now": 0.0}
        monkeypatch.setattr(msci_gate.time, "monotonic", lambda: t["now"])
        page = st["page"]
        reads = {"n": 0}
        def content():
            reads["n"] += 1
            if reads["n"] == 1:
                return article_only
            page.handlers["response"](FakeResponse(gone, URL, page.main_frame))
            t["now"] += 31.0
            return article_only
        page.content = content
        res = _fetch(total_timeout_s=30)
        assert res.html is None and res.failure == ("page_gone", f"HTTP {gone} at {URL}")
