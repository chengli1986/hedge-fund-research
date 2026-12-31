"""T18 (TASKBOOK §4.12): on the Mini, plain GETs to a fixed list of sites go
through a default-config Chromium in a child process.

Why: compliance mode drops the hard-coded Chrome UA, so `requests` says
`python-requests/2.x`, and six sites' bot protection 403s exactly that name
(EC2 and Mini alike, 12-22). Rothschild serves a Cloudflare challenge that only
a browser with a window gets through. The parsers stay as they are: the
browser's answer comes back as a real `requests.Response`.

Unit tests fake the child; the browser tests run the real child (headless,
GMIA_HEADFUL unset) against a local server in this process.
"""
from __future__ import annotations

import http.server
import inspect
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import gmia_browser_fetch as bf  # noqa: E402
import gmia_compliance as gc  # noqa: E402


# ------------------------------------------------------------------ the list

@pytest.mark.parametrize("url", [
    "https://www.rothschildandco.com/en/newsroom/insights/",
    "https://www.arielinvestments.com/news-insights-listing/?tags=31",
    "https://www.cambridgeassociates.com/insights/private-investments/",
    "https://doubleline.com/markets-insights/",
    "https://madisoninvestments.com/feed/",
    "https://partners-cap.com/insights/",
    "https://www.partnersgroup.com/en/news-and-views/perspective",
    "https://DoubleLine.com/x",
    # 12-27: plain requests refused, a default windowed Chromium let in (user-approved probe)
    "https://www.metlife.com/bin/MLApp/globalMarketingPlatform/fetchContentColumnGridContentListing",
    "https://www.metlife.com/investments/en-us/insights/",
    "https://www.ark-invest.com/articles/analyst-research/breaking-the-copper-wall",
    "https://metlife.com/",
    "https://ark-invest.com/",
])
def test_the_listed_sites_and_their_subdomains_are_listed(url):
    assert bf.listed(url)


@pytest.mark.parametrize("url", [
    "https://evil-doubleline.com/",
    "https://doubleline.com.example.org/",
    "https://www.pimco.com/us/en/insights",
    "https://notmetlife.com/",
    "https://ark-invest.com.example.org/",
    "https://franklintempletonprod.widen.net/content/x.pdf",
    "not a url",
    "",
])
def test_other_hosts_are_not_listed(url):
    assert not bf.listed(url)


# ------------------------------------------------------------------ building the Response

def test_the_browser_answer_becomes_a_real_requests_response():
    meta = {"status": 200, "url": "https://doubleline.com/final",
            "headers": [["content-type", "application/pdf"], ["x-a", "1"]]}
    r = bf.build_response(meta, b"%PDF-1.7 body", "https://doubleline.com/start")
    assert isinstance(r, requests.Response)
    assert r.status_code == 200 and r.ok
    assert r.content == b"%PDF-1.7 body"
    assert r.headers["Content-Type"] == "application/pdf"   # any case
    assert r.headers.get("content-type") == "application/pdf"
    assert r.url == "https://doubleline.com/final"
    assert r.request.url == "https://doubleline.com/start"


def test_a_403_raises_httperror_carrying_the_response():
    meta = {"status": 403, "url": "https://doubleline.com/", "headers": [["content-type", "text/html"]]}
    r = bf.build_response(meta, b"<title>403</title>", "https://doubleline.com/")
    with pytest.raises(requests.HTTPError) as e:
        r.raise_for_status()
    assert e.value.response is r and e.value.response.status_code == 403


def test_text_decoding_follows_requests_rules():
    u = "https://doubleline.com/"
    utf8 = bf.build_response({"status": 200, "url": u, "headers": [["content-type", "text/html; charset=utf-8"]]},
                             "café".encode("utf-8"), u)
    assert utf8.encoding == "utf-8" and utf8.text == "café"
    # requests: text/* with no charset is ISO-8859-1 -- same as before T18.
    bare = bf.build_response({"status": 200, "url": u, "headers": [["content-type", "text/html"]]}, b"x", u)
    assert bare.encoding == requests.utils.get_encoding_from_headers(bare.headers)


class _R:
    def __init__(self, status, url):
        self.status, self.url = status, url


def test_a_download_pairs_with_the_response_for_its_own_url():
    """T18-01: after a redirect the file is the last hop's, not the 302's."""
    hop, final = _R(302, "https://partnersgroup.com/r"), _R(200, "https://partnersgroup.com/a.pdf")
    assert bf._pair([hop, final], "https://partnersgroup.com/a.pdf") is final
    assert bf._pair([final, hop], "https://partnersgroup.com/a.pdf") is final


def test_a_download_with_no_response_of_its_own_is_not_given_made_up_headers():
    """T18-01: no 200 / Content-Type invented from the bytes; the fetch fails."""
    assert bf._pair([_R(302, "https://partnersgroup.com/r")], "https://partnersgroup.com/a.pdf") is None
    assert bf._pair([], "https://partnersgroup.com/a.pdf") is None


class _Doc:
    """A main-document response whose body() may see the page move on."""
    def __init__(self, url, body, on_read=None):
        self.url, self._body, self._on_read = url, body, on_read

    def body(self):
        if self._on_read:
            self._on_read()
        return self._body


def test_the_document_read_is_the_last_one_even_if_the_page_moves_on_while_reading():
    """T18-04: a 200 challenge clearing during the read must not hand on its body."""
    final = _Doc("https://rothschildandco.com/insights", b"<title>Insights</title>")
    docs = []
    docs.append(_Doc("https://rothschildandco.com/insights",
                     b"<title>Just a moment...</title>", on_read=lambda: docs.append(final)))
    resp, body = bf._final_document(docs)
    assert resp is final and body == b"<title>Insights</title>"


@pytest.mark.parametrize("body,blocked", [
    (b"<html><head><title>Just a moment...</title>", "Just a moment..."),
    (b"<HTML><TITLE> Access Denied </TITLE>", "Access Denied"),
    (b"<html><head><title>Insights | Rothschild</title>", ""),
    (b"%PDF-1.4 ...", ""),
])
def test_a_block_page_is_judged_by_the_document_handed_on(body, blocked):
    """T18-04: the verdict comes from the very bytes returned, not the page's later title."""
    assert bf._block_title(body) == blocked


# ------------------------------------------------------------------ the request guard

class _Fake:
    def __init__(self):
        self.urls = []

    def __call__(self, url, **k):
        self.urls.append(url)
        return bf.build_response({"status": 200, "url": url, "headers": [["content-type", "text/html"]]},
                                 b"<html>via browser</html>", url)


@pytest.fixture
def guarded(monkeypatch):
    """The request guard as the Mini has it (both switches on), plain sends refused."""
    monkeypatch.setenv("GMIA_COMPLIANT", "1")
    monkeypatch.setenv("GMIA_HEADFUL", "1")
    orig_request, orig_rebuild = requests.Session.request, requests.Session.rebuild_auth
    gc._install_request_guard()
    fake = _Fake()
    monkeypatch.setattr(bf, "fetch", fake)
    sent = []

    def no_send(self, prep, **k):
        sent.append(prep.url)
        raise RuntimeError("plain send")
    monkeypatch.setattr(requests.Session, "send", no_send)
    yield fake, sent
    requests.Session.request, requests.Session.rebuild_auth = orig_request, orig_rebuild


def test_a_get_to_a_listed_site_goes_through_the_browser(guarded):
    fake, sent = guarded
    r = requests.get("https://doubleline.com/markets-insights/", headers={"User-Agent": "x"}, timeout=30)
    assert r.text == "<html>via browser</html>"
    assert fake.urls == ["https://doubleline.com/markets-insights/"] and sent == []


def test_query_params_are_part_of_the_browser_url(guarded):
    fake, _ = guarded
    requests.get("https://www.arielinvestments.com/news-insights-listing/", params={"tags": "31"})
    assert fake.urls == ["https://www.arielinvestments.com/news-insights-listing/?tags=31"]


def test_a_session_get_to_a_listed_site_goes_through_the_browser(guarded):
    fake, sent = guarded
    requests.Session().get("https://madisoninvestments.com/feed/")
    assert fake.urls == ["https://madisoninvestments.com/feed/"] and sent == []


def test_a_one_shot_params_iterator_reaches_an_unlisted_site_intact(guarded):
    """T18-03: deciding the route must not consume the caller's params."""
    fake, sent = guarded
    with pytest.raises(RuntimeError, match="plain send"):
        requests.get("https://www.pimco.com/x", params=iter([("a", "1")]))
    assert sent == ["https://www.pimco.com/x?a=1"] and fake.urls == []


def test_a_bytes_url_is_routed_like_a_str_url(guarded):
    """T18-05: requests accepts a bytes URL; routing must too."""
    fake, sent = guarded
    requests.get(b"https://doubleline.com/markets-insights/")
    assert fake.urls == ["https://doubleline.com/markets-insights/"]
    with pytest.raises(RuntimeError, match="plain send"):
        requests.get(b"https://www.pimco.com/x")
    assert sent == ["https://www.pimco.com/x"]


def test_other_sites_and_other_methods_stay_plain_requests(guarded):
    fake, sent = guarded
    for call in (lambda: requests.get("https://www.pimco.com/x"),
                 lambda: requests.post("https://doubleline.com/api", data={"a": 1}),
                 lambda: requests.head("https://doubleline.com/")):
        with pytest.raises(RuntimeError, match="plain send"):
            call()
    assert fake.urls == []
    assert sent == ["https://www.pimco.com/x", "https://doubleline.com/api", "https://doubleline.com/"]


def test_without_a_window_the_list_is_not_used(guarded, monkeypatch):
    """EC2 after a rollback runs compliant but headless: no browser detour there."""
    fake, sent = guarded
    monkeypatch.delenv("GMIA_HEADFUL")
    with pytest.raises(RuntimeError, match="plain send"):
        requests.get("https://doubleline.com/markets-insights/")
    assert fake.urls == []


def test_with_neither_switch_nothing_changes():
    """EC2 today: the guard is not installed, so requests is untouched."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GMIA_")}
    out = subprocess.run(
        [sys.executable, "-c",
         "import requests, gmia_compliance, gmia_browser_fetch;"
         "print(getattr(requests.Session.request, '_gmia_guard', False))"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "False"


# ------------------------------------------------------------------ the floor

def test_the_child_browser_sets_no_identity():
    """§4.12 acceptance 5: no UA, viewport, headers, cookies, init script, stored session."""
    src = inspect.getsource(bf._child)
    for banned in ("user_agent", "viewport", "extra_http_headers", "set_extra_http_headers",
                   "add_cookies", "add_init_script", "storage_state", "locale", "timezone_id",
                   "proxy", "route(", ".click(", ".reload("):
        assert banned not in src, banned
    assert "gmia_compliance.launch(" in src     # a window under GMIA_HEADFUL=1


# ------------------------------------------------------------------ timeout and cleanup (fake child)

_SLOW_CHILD = r"""
import subprocess, sys, time, pathlib
# a stand-in for Chromium: its own process group, as Playwright starts it on macOS
g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
pathlib.Path(sys.argv[1]).write_text(str(g.pid))
time.sleep(120)
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie still answers kill 0; ps shows its state
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


def test_a_timeout_kills_the_child_and_the_browser_in_its_own_group(tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    t0 = time.monotonic()
    with pytest.raises(requests.exceptions.Timeout):
        bf.fetch("https://doubleline.com/", timeout=3,
                 _child_cmd=[sys.executable, "-c", _SLOW_CHILD, str(pidfile)])
    assert time.monotonic() - t0 < 15
    gpid = int(pidfile.read_text())
    for _ in range(50):
        if not _alive(gpid):
            break
        time.sleep(0.1)
    assert not _alive(gpid), "the browser stand-in outlived the timeout"


def test_a_child_that_fails_raises_a_connection_error(tmp_path):
    with pytest.raises(requests.exceptions.ConnectionError):
        bf.fetch("https://doubleline.com/", timeout=10,
                 _child_cmd=[sys.executable, "-c", "import sys; sys.exit(3)"])


# ------------------------------------------------------------------ probe() (Mini candidate assist, fake child)

# A stand-in child that writes what the real one would: meta.json and body.bin
# in the output directory, which a test's stand-in gets as its last argument.
_WRITING_CHILD = r"""
import pathlib, sys
d = pathlib.Path(sys.argv[-1])
(d / "body.bin").write_bytes(sys.argv[2].encode())
(d / "meta.json").write_text(sys.argv[1])
"""


def _writing_child(meta: dict, body: str) -> list[str]:
    import json
    return [sys.executable, "-c", _WRITING_CHILD, json.dumps(meta), body]


_BLOCK_META = {"status": 200, "url": "https://doubleline.com/x", "block": "Just a moment...",
               "headers": [["content-type", "text/html; charset=utf-8"]],
               "redirects": [{"status": 301, "url": "http://doubleline.com/x"}]}
_BLOCK_BODY = "<html><head><title>Just a moment...</title></head></html>"


def test_probe_returns_a_block_page_instead_of_raising():
    got = bf.probe("http://doubleline.com/x", timeout=20,
                   _child_cmd=_writing_child(_BLOCK_META, _BLOCK_BODY))
    assert got == {"http_status": 200, "final_url": "https://doubleline.com/x",
                   "content_type": "text/html; charset=utf-8", "title": "Just a moment...",
                   "block_title": "Just a moment...",
                   "redirects": [{"status": 301, "url": "http://doubleline.com/x"}],
                   "body": _BLOCK_BODY.encode()}


def test_probe_of_an_ordinary_page():
    meta = {"status": 404, "url": "https://doubleline.com/gone", "headers": []}
    got = bf.probe("https://doubleline.com/gone", timeout=20,
                   _child_cmd=_writing_child(meta, "<title>Not here &amp; gone</title>"))
    assert got["http_status"] == 404 and got["final_url"] == "https://doubleline.com/gone"
    assert got["title"] == "Not here & gone" and got["block_title"] == ""
    assert got["content_type"] is None and got["redirects"] == []


def test_fetch_still_refuses_the_same_block_page():
    with pytest.raises(requests.exceptions.ConnectionError, match="block page"):
        bf.fetch("http://doubleline.com/x", timeout=20,
                 _child_cmd=_writing_child(_BLOCK_META, _BLOCK_BODY))


def test_fetch_still_returns_a_response_for_a_page():
    meta = {"status": 200, "url": "https://doubleline.com/p", "headers": [["Content-Type", "text/html"]]}
    r = bf.fetch("https://doubleline.com/p", timeout=20, _child_cmd=_writing_child(meta, "<p>hi</p>"))
    assert isinstance(r, requests.Response) and r.status_code == 200 and r.content == b"<p>hi</p>"


def test_probe_times_out_and_fails_like_fetch(tmp_path):
    with pytest.raises(requests.exceptions.Timeout):
        bf.probe("https://doubleline.com/", timeout=2,
                 _child_cmd=[sys.executable, "-c", "import time; time.sleep(60)"])
    with pytest.raises(requests.exceptions.ConnectionError):
        bf.probe("https://doubleline.com/", timeout=10,
                 _child_cmd=[sys.executable, "-c", "import sys; sys.exit(3)"])


# ------------------------------------------------------------------ the real child against a local server

_PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
_RSS = b'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>T</title>' \
       b'<item><title>One</title><link>https://example.org/1</link></item></channel></rss>'


class _H(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *a):
        pass

    def _send(self, code, ctype, body, extra=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        _H.seen.append((self.path, dict(self.headers)))
        if self.path == "/page":
            self._send(200, "text/html; charset=utf-8", "<html><head><title>Hi</title></head><body>café</body></html>".encode())
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/page")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/feed":
            self._send(200, "application/rss+xml", _RSS)
        elif self.path == "/inline.pdf":
            self._send(200, "application/pdf", _PDF)
        elif self.path == "/attach.pdf":
            self._send(200, "application/pdf", _PDF, [("Content-Disposition", 'attachment; filename="a.pdf"')])
        elif self.path == "/challenge":
            # A stand-in for a challenge page: 403 first, then the page sends itself on.
            body = (b"<html><head><title>Just a moment...</title></head><body>"
                    b"<script>setTimeout(function(){location.replace('/page')}, 800)</script></body></html>")
            self._send(403, "text/html", body)
        elif self.path == "/redirect-attach":
            self.send_response(302)
            self.send_header("Location", "/attach.pdf")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/stuck200":
            self._send(200, "text/html", b"<html><head><title>Just a moment...</title></head><body></body></html>")
        elif self.path == "/denied200":
            self._send(200, "text/html", b"<html><head><title>Access Denied</title></head><body></body></html>")
        elif self.path == "/stuck":
            self._send(403, "text/html", b"<html><head><title>Just a moment...</title></head><body></body></html>")
        elif self.path == "/slow":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", "100000")
            self.end_headers()
            self.wfile.write(b"<html>")
            self.wfile.flush()
            time.sleep(30)
        else:
            self._send(404, "text/html", b"<title>404</title>")


@pytest.fixture(scope="module")
def server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture
def real_child(monkeypatch, chromium):
    """The real child, headless (no GMIA_HEADFUL in tests). `chromium` skips
    where no browser is installed (fails in CI)."""
    monkeypatch.delenv("GMIA_HEADFUL", raising=False)
    monkeypatch.setattr(bf, "CHALLENGE_WAIT_S", 8)


def test_a_page_comes_back_with_its_status_headers_bytes_and_final_url(server, real_child):
    r = bf.fetch(server + "/redirect", timeout=60)
    assert r.status_code == 200
    assert r.url == server + "/page"
    assert r.headers["Content-Type"].startswith("text/html")
    assert "café" in r.text
    ua = [h for p, h in _H.seen if p == "/redirect"][-1].get("User-Agent", "")
    assert "python-requests" not in ua and "Mozilla/5.0" in ua    # the browser's own name


def test_an_rss_feed_comes_back_as_the_raw_xml(server, real_child):
    r = bf.fetch(server + "/feed", timeout=60)
    assert r.status_code == 200 and r.content == _RSS


@pytest.mark.parametrize("path", ["/inline.pdf", "/attach.pdf"])
def test_a_pdf_comes_back_as_the_file_with_its_content_type(server, real_child, path):
    r = bf.fetch(server + path, timeout=60)
    assert r.status_code == 200
    assert r.content == _PDF
    assert r.headers["Content-Type"] == "application/pdf"


def test_a_pdf_download_after_a_redirect_carries_the_files_own_response(server, real_child):
    r = bf.fetch(server + "/redirect-attach", timeout=60)
    assert r.status_code == 200 and r.content == _PDF
    assert r.headers["Content-Type"] == "application/pdf"
    assert r.url == server + "/attach.pdf"


@pytest.mark.parametrize("path", ["/stuck200", "/denied200"])
def test_a_block_page_served_with_200_fails_instead_of_reaching_the_parser(server, real_child, path):
    """T18-02: an uncleared challenge or a denial page is a failed fetch, not an empty listing."""
    with pytest.raises(requests.exceptions.ConnectionError, match="(?i)block page.*HTTP 200"):
        bf.fetch(server + path, timeout=60)


def test_probe_reports_the_redirect_chain_oldest_first(server, real_child):
    got = bf.probe(server + "/redirect", timeout=60)
    assert got["http_status"] == 200 and got["final_url"] == server + "/page"
    assert got["redirects"] == [{"status": 302, "url": server + "/redirect"}]
    assert got["title"] == "Hi" and got["block_title"] == ""
    assert got["content_type"].startswith("text/html") and "café".encode() in got["body"]


def test_probe_hands_back_a_200_block_page(server, real_child):
    got = bf.probe(server + "/denied200", timeout=60)
    assert got["http_status"] == 200 and got["block_title"] == "Access Denied"
    assert got["redirects"] == []


def test_a_challenge_that_clears_itself_returns_the_final_page(server, real_child):
    r = bf.fetch(server + "/challenge", timeout=60)
    assert r.status_code == 200 and r.url == server + "/page" and "café" in r.text


def test_a_challenge_that_does_not_clear_comes_back_as_the_block(server, real_child):
    n = sum(1 for p, _ in _H.seen if p == "/stuck")
    r = bf.fetch(server + "/stuck", timeout=60)
    assert r.status_code == 403
    assert sum(1 for p, _ in _H.seen if p == "/stuck") == n + 1     # opened once, no reload


def _playwright_browsers() -> set[int]:
    """PIDs of browsers Playwright drives (it always passes --remote-debugging-pipe)."""
    out = subprocess.run(["ps", "-A", "-o", "pid=,command="], capture_output=True, text=True).stdout
    return {int(l.split(None, 1)[0]) for l in out.splitlines()
            if "--remote-debugging-pipe" in l and l.split(None, 1)[0].isdigit()}


def test_a_slow_body_times_out_and_the_next_fetch_still_works(server, real_child):
    before = _playwright_browsers()
    with pytest.raises(requests.exceptions.Timeout):
        bf.fetch(server + "/slow", timeout=6)
    left = set()
    for _ in range(30):
        left = {p for p in _playwright_browsers() - before if _alive(p)}
        if not left:
            break
        time.sleep(0.1)
    assert not left, f"this fetch's Chromium outlived the timeout: {left}"
    assert bf.fetch(server + "/page", timeout=60).status_code == 200


def test_threads_can_fetch_at_once(server, real_child):
    out = []
    ths = [threading.Thread(target=lambda: out.append(bf.fetch(server + "/page", timeout=90).status_code))
           for _ in range(3)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert out == [200, 200, 200]


def test_a_playwright_session_in_the_same_process_still_works_after_a_fetch(server, real_child):
    """The parent never starts Playwright, so a Playwright source right after
    (Wellington after Cambridge in Stage 1) is unaffected. Run in a fresh
    process: this test process already holds the `chromium` fixture's session."""
    code = (
        "import sys; sys.path.insert(0, '.');"
        "import gmia_browser_fetch as bf;"
        f"assert bf.fetch('{server}/page', timeout=60).status_code == 200;"
        "import gmia_compliance\n"
        "from playwright.sync_api import sync_playwright\n"
        "with sync_playwright() as p:\n"
        "    b = gmia_compliance.launch(p); pg = b.new_page()\n"
        f"    pg.goto('{server}/page'); print(pg.title()); b.close()\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "GMIA_HEADFUL"}
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-800:]
    assert out.stdout.strip() == "Hi"
