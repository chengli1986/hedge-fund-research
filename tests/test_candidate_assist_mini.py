"""Mini 05:10 BJT task gmia-candidate-assist: open the pages EC2 was refused
(DISCOVERY-FALLBACK.md §4.0, §4.1③; CANDIDATE_ASSIST_CONTRACT.md §2).

No website is opened: gmia_browser_fetch.probe is replaced by a fake that
answers from a table, and a fake monotonic clock advances with each call.
"""
from __future__ import annotations

import importlib.util
import json
import socket
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import gmia_browser_fetch  # noqa: E402
from discover_entrypoints import extract_nav_links  # noqa: E402

_spec = importlib.util.spec_from_file_location("candidate_assist", ROOT / "scripts" / "candidate_assist.py")
ca = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ca)

BJT = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 31, 5, 10, tzinfo=BJT)
T0 = "2026-12-30T09:05:00+08:00"
PAGE = b"<html><head><title>Insights</title></head><body><p>x</p></body></html>"


def cand(cid, stage="screen", kind="page", urls=None, at=T0, **extra):
    return {"id": cid, "name": cid, "status": "discovered", **extra,
            "mini_request": {"id": f"{cid}:{stage}:{at}", "kind": kind, "stage": stage,
                             "urls": [f"https://www.{cid}.com/insights"] if urls is None else urls,
                             "requested_at": at, "attempts": 0, "counted_days": []}}


class FakeBrowser:
    """gmia_browser_fetch.probe from a table: url -> fields or an exception."""

    def __init__(self):
        self.pages: dict = {}
        self.calls: list[str] = []
        self.t = 0.0
        self.step = 2.0

    def clock(self) -> float:
        return self.t

    def probe(self, url, timeout=gmia_browser_fetch.FETCH_TIMEOUT_S, **kw):
        self.calls.append(url)
        self.t += self.step
        v = self.pages.get(url, {})
        if isinstance(v, Exception):
            raise v
        out = {"http_status": 200, "final_url": url, "content_type": "text/html; charset=utf-8",
               "title": "Insights", "block_title": "", "redirects": [], "body": PAGE}
        out.update(v)
        return out


@pytest.fixture
def night(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    monkeypatch.setenv("GMIA_RUN_ENV", "mini")
    monkeypatch.setenv("GMIA_HEADFUL", "1")
    monkeypatch.setenv("GMIA_SNAPSHOT_ID", "S20261231-01")
    fake = FakeBrowser()
    monkeypatch.setattr(gmia_browser_fetch, "probe", fake.probe)
    out = tmp_path / "out"

    def run(candidates):
        (tmp_path / "config" / "fund_candidates.json").write_text(json.dumps(candidates))
        rc = ca.main(["--out", str(out)], clock=fake.clock, now=lambda: NOW)
        assert rc == 0
        return json.loads((out / "assist.json").read_text())

    fake.run, fake.out = run, out
    return fake


def by_id(assist):
    return {r["candidate_id"]: r for r in assist["requests"]}


# ------------------------------------------------------------------ environment and staleness

@pytest.mark.parametrize("unset", ["GMIA_RUN_ENV", "GMIA_HEADFUL"])
def test_refuses_outside_the_mini_and_writes_nothing(night, monkeypatch, unset):
    monkeypatch.delenv(unset)
    (Path("config") / "fund_candidates.json").write_text(json.dumps([cand("acme")]))
    assert ca.main(["--out", str(night.out)], clock=night.clock, now=lambda: NOW) == 2
    assert not night.out.exists() and night.calls == []


@pytest.mark.parametrize("sid", ["S20261230-01", "", "bogus"])
def test_a_snapshot_that_is_not_todays_opens_nothing(night, monkeypatch, sid):
    monkeypatch.setenv("GMIA_SNAPSHOT_ID", sid)
    a = night.run([cand("acme")])
    assert a["stale"] is True and a["requests"] == [] and a["navigations"] == 0
    assert night.calls == []
    assert a["assist_date"] == "2026-12-31"


def test_the_receipt_header(night):
    a = night.run([cand("acme")])
    assert a["schema"] == 1 and a["snapshot_id"] == "S20261231-01"
    assert a["assist_date"] == "2026-12-31" and a["stale"] is False
    assert a["navigations"] == 1 and a["max_navigations"] == 30 and a["budget_s"] == 1500
    assert a["stopped"] is None and a["started_at"] and a["finished_at"]


# ------------------------------------------------------------------ order and caps

def test_trial_then_backfill_then_oldest_request_first(night):
    a = night.run([
        cand("late", stage="screen", at="2026-12-25T09:05:00+08:00"),
        cand("early", stage="discover", at="2026-12-20T09:05:00+08:00"),
        cand("back", stage="backfill", kind="article_texts", at="2026-12-29T09:05:00+08:00"),
        cand("tri", stage="trial", at="2026-12-30T09:05:00+08:00"),
        cand("snap", stage="synthesis", kind="snapshot"),          # not this period's kind
        {"id": "plain", "name": "plain", "status": "seed"},
    ])
    assert [r["candidate_id"] for r in a["requests"]] == ["tri", "back", "early", "late"]
    assert night.calls[0] == "https://www.tri.com/insights"
    assert night.calls[1] == "https://www.back.com/insights"
    assert night.calls[-2:] == ["https://www.early.com/insights", "https://www.late.com/insights"]


def test_at_most_30_navigations_and_the_rest_not_run(night):
    a = night.run([cand(f"f{i:02d}", at=f"2026-12-30T09:{i:02d}:00+08:00") for i in range(35)])
    assert len(night.calls) == 30 and a["navigations"] == 30 and a["stopped"] == "navigations"
    outcomes = [r["outcome"] for r in a["requests"]]
    assert outcomes == ["answered"] * 30 + ["not_run"] * 5


def test_a_request_starts_only_if_its_worst_case_fits_the_navigations(night):
    """29 single pages leave 1 navigation: an entrypoint (up to 6) is not started."""
    cs = [cand(f"f{i:02d}", at=f"2026-12-30T09:{i:02d}:00+08:00") for i in range(29)]
    cs.append(cand("ep", stage="entrypoint", at="2026-12-30T10:00:00+08:00"))
    a = night.run(cs)
    assert by_id(a)["ep"]["outcome"] == "not_run" and a["stopped"] == "navigations"
    assert len(night.calls) == 29


def test_the_budget_stops_the_night_before_a_request_could_overrun_it(night):
    night.step = 400.0
    a = night.run([cand(f"f{i}", at=f"2026-12-30T09:0{i}:00+08:00") for i in range(6)])
    # each request needs one probe's worth (60 s) left: 0, 400, 800, 1200 start; 1600 does not
    assert len(night.calls) == 4 and a["stopped"] == "budget"
    assert [r["outcome"] for r in a["requests"]] == ["answered"] * 4 + ["not_run"] * 2


def test_an_entrypoint_needs_room_for_all_six_probes(night):
    night.step = 1200.0
    a = night.run([cand("one", at="2026-12-30T09:00:00+08:00"),
                   cand("ep", stage="entrypoint", at="2026-12-30T09:01:00+08:00")])
    assert by_id(a)["ep"]["outcome"] == "not_run" and a["stopped"] == "budget"
    assert night.calls == ["https://www.one.com/insights"]


def test_a_body_over_1_mib_is_not_sent_and_not_cut(night):
    night.pages["https://www.big.com/insights"] = {"body": b"x" * (ca.MAX_FILE_BYTES + 1)}
    night.pages["https://www.edge.com/insights"] = {"body": b"y" * ca.MAX_FILE_BYTES}
    a = night.run([cand("big"), cand("edge")])
    big, edge = by_id(a)["big"], by_id(a)["edge"]
    assert big["outcome"] == "too_large"
    p = big["pages"][0]
    assert p["too_large"] is True and p["body_file"] is None and p["bytes"] == ca.MAX_FILE_BYTES + 1
    assert not (night.out / "files" / "big").exists()
    assert edge["outcome"] == "answered" and edge["pages"][0]["too_large"] is False
    assert (night.out / edge["pages"][0]["body_file"]).stat().st_size == ca.MAX_FILE_BYTES


def test_the_total_attachment_bytes_stop_the_night(night, monkeypatch):
    monkeypatch.setattr(ca, "MAX_FILE_BYTES", 100)
    monkeypatch.setattr(ca, "MAX_TOTAL_BYTES", 250)
    for c in ("a", "b", "c", "d"):
        night.pages[f"https://www.{c}.com/insights"] = {"body": b"z" * 90}
    a = night.run([cand(c, at=f"2026-12-30T09:0{i}:00+08:00") for i, c in enumerate("abcd")])
    # 0+100 and 90+100 fit; 180+100 would not
    assert [r["outcome"] for r in a["requests"]] == ["answered", "answered", "not_run", "not_run"]
    assert a["stopped"] == "attachments" and len(night.calls) == 2


def test_the_file_count_stops_the_night(night, monkeypatch):
    monkeypatch.setattr(ca, "MAX_FILES", 3)            # assist.json + 2
    a = night.run([cand(c, at=f"2026-12-30T09:0{i}:00+08:00") for i, c in enumerate("abc")])
    assert [r["outcome"] for r in a["requests"]] == ["answered", "answered", "not_run"]
    assert a["stopped"] == "attachments"
    files = [p for p in (night.out / "files").rglob("*") if p.is_file()]
    assert len(files) == 2


# ------------------------------------------------------------------ outcomes and the page record

@pytest.mark.parametrize("answer,outcome", [
    ({"http_status": 403, "title": "Forbidden"}, "blocked"),
    ({"http_status": 429, "title": "Too Many Requests"}, "blocked"),
    ({"http_status": 200, "title": "Just a moment...", "block_title": "Just a moment..."}, "blocked"),
    ({"http_status": 200, "title": "Access Denied", "block_title": "Access Denied"}, "blocked"),
    ({"http_status": 503, "title": "Service Unavailable"}, "error"),
    (requests.exceptions.Timeout("took over 60s"), "error"),
    (requests.exceptions.ConnectionError("browser fetch failed (exit 1)"), "error"),
    ({"http_status": 404, "title": "Not found"}, "answered"),
    ({"http_status": 200}, "answered"),
])
def test_outcomes_follow_the_contract(night, answer, outcome):
    night.pages["https://www.acme.com/insights"] = answer
    r = night.run([cand("acme")])["requests"][0]
    assert r["outcome"] == outcome
    assert r["request_id"] == f"acme:screen:{T0}" and r["candidate_id"] == "acme"
    assert r["kind"] == "page" and r["stage"] == "screen"
    p = r["pages"][0]
    assert p["url"] == "https://www.acme.com/insights" and p["role"] == "main"
    if isinstance(answer, Exception):
        assert p["http_status"] is None and p["body_file"] is None and str(answer) in p["error"]
    else:
        assert p["http_status"] == answer["http_status"] and p["error"] is None


def test_the_page_record_carries_the_raw_bytes_and_the_redirects(night):
    raw = "<html><head><title>Caf\xe9</title></head></html>".encode("latin-1")
    night.pages["https://www.acme.com/insights"] = {
        "final_url": "https://www.acme.com/en/insights", "content_type": "text/html; charset=iso-8859-1",
        "title": "Café", "redirects": [{"status": 301, "url": "https://www.acme.com/insights"}],
        "body": raw}
    r = night.run([cand("acme")])["requests"][0]
    p = r["pages"][0]
    assert p == {"url": "https://www.acme.com/insights", "role": "main",
                 "final_url": "https://www.acme.com/en/insights", "http_status": 200,
                 "content_type": "text/html; charset=iso-8859-1", "title": "Café", "block_title": "",
                 "redirects": [{"status": 301, "url": "https://www.acme.com/insights"}],
                 "body_file": "files/acme/p0.html", "bytes": len(raw), "too_large": False,
                 "error": None}
    assert (night.out / "files" / "acme" / "p0.html").read_bytes() == raw


def test_each_url_is_opened_once_a_night(night):
    shared = "https://www.shared.com/insights"
    a = night.run([cand("one", urls=[shared], at="2026-12-30T09:00:00+08:00"),
                   cand("two", urls=[shared], at="2026-12-30T09:01:00+08:00")])
    assert night.calls == [shared]
    one, two = by_id(a)["one"], by_id(a)["two"]
    assert one["outcome"] == two["outcome"] == "answered"
    assert two["pages"][0]["body_file"] == one["pages"][0]["body_file"]
    assert a["navigations"] == 1


@pytest.mark.parametrize("urls", [[], ["ftp://www.acme.com/insights"], ["not a url"]])
def test_a_malformed_request_is_an_error_without_a_navigation(night, urls):
    a = night.run([cand("acme", urls=urls), cand("ok", at="2026-12-31T00:00:00+08:00")])
    assert by_id(a)["acme"]["outcome"] == "error" and by_id(a)["ok"]["outcome"] == "answered"
    assert night.calls == ["https://www.ok.com/insights"]


def test_an_unsafe_candidate_id_never_becomes_a_path(night):
    c = cand("acme")
    c["id"] = "../../etc"
    a = night.run([c])
    assert a["requests"][0]["outcome"] == "error" and night.calls == []


# ------------------------------------------------------------------ entrypoint

RESEARCH = "https://www.acme.com/insights"
NAV_HTML = ("<html><head><title>Insights</title></head><body><nav>"
            '<a href="/insights/">Insights</a>'
            '<a href="https://twitter.com/acme">X</a>'
            '<a href="https://acme.com/bare">Bare host</a>'
            + "".join(f'<a href="/insights/topic-{i}">Topic {i}</a>' for i in range(8))
            + '<a href="https://research.acme.com/a">Sub</a>'
            "</nav></body></html>")


def test_entrypoint_probes_at_most_5_nav_pages_with_the_validators_domain_rule(night):
    night.pages[RESEARCH] = {"body": NAV_HTML.encode()}
    a = night.run([cand("acme", stage="entrypoint", urls=[RESEARCH], official_domain="acme.com")])
    expected = [link["url"] for link in extract_nav_links(NAV_HTML, RESEARCH, ["acme.com"])
                if link["url"].rstrip("/") != RESEARCH.rstrip("/")][:5]
    assert "https://acme.com/bare" in expected and len(expected) == 5
    assert night.calls == [RESEARCH] + expected
    r = a["requests"][0]
    assert [p["url"] for p in r["pages"]] == [RESEARCH] + expected
    assert [p["role"] for p in r["pages"]] == ["main"] + ["nav"] * 5
    assert [p["body_file"] for p in r["pages"]] == [f"files/acme/p{i}.html" for i in range(6)]
    assert r["outcome"] == "answered"


def test_entrypoint_without_an_official_domain_keeps_to_the_research_host(night):
    night.pages[RESEARCH] = {"body": NAV_HTML.encode()}
    night.run([cand("acme", stage="entrypoint", urls=[RESEARCH])])
    assert "https://acme.com/bare" not in night.calls
    assert night.calls[1:] == [f"https://www.acme.com/insights/topic-{i}" for i in range(5)]


def test_a_blocked_research_page_opens_no_nav_pages(night):
    night.pages[RESEARCH] = {"http_status": 403, "title": "Forbidden", "body": NAV_HTML.encode()}
    r = night.run([cand("acme", stage="entrypoint", urls=[RESEARCH], official_domain="acme.com")])
    assert r["requests"][0]["outcome"] == "blocked" and night.calls == [RESEARCH]


def test_a_blocked_nav_page_does_not_change_the_outcome(night):
    night.pages[RESEARCH] = {"body": NAV_HTML.encode()}
    night.pages["https://www.acme.com/insights/topic-0"] = {"http_status": 403, "title": "Forbidden"}
    r = night.run([cand("acme", stage="entrypoint", urls=[RESEARCH], official_domain="acme.com")])
    r = r["requests"][0]
    nav = {p["url"]: p for p in r["pages"]}["https://www.acme.com/insights/topic-0"]
    assert r["outcome"] == "answered" and nav["http_status"] == 403 and nav["role"] == "nav"


# ------------------------------------------------------------------ article_texts

ARTICLE_BODY = "Markets moved a great deal this quarter. " * 20
INDEX_HTML = (
    "<html><head><title>Insights</title></head><body>"
    '<header><ul class="menu">'
    + "".join(f'<li><a href="/{p}">{p}</a></li>' for p in ("about", "careers", "contact", "team", "funds"))
    + "</ul><p>Updated <span>December 30, 2026</span></p></header>"
    '<ul class="cards">'
    '<li class="card"><a href="/insights/one"><img src="1.png"></a>'
    '<h3><a href="/insights/one">Outlook one</a></h3><span class="date">Dec 20, 2026</span></li>'
    '<li class="card"><div><h3><a href="/insights/two#top">Outlook two</a></h3></div>'
    '<div class="meta"><span>2026-12-10</span></div></li>'
    '<li class="card"><a href="https://www.acme.com/insights/three">Outlook three, 5 Dec 2026</a></li>'
    '<li class="card"><a href="https://other.example.com/x">Elsewhere</a><span>Dec 1, 2026</span></li>'
    '<li class="card"><a href="/insights/">Back to Insights</a><span>Dec 2, 2026</span></li>'
    "</ul></body></html>")
ARTICLE_HTML = f"<html><body><nav>menu</nav><article>{ARTICLE_BODY}</article></body></html>"


def test_article_texts_sends_dated_same_site_links_and_two_texts(night):
    night.pages[RESEARCH] = {"body": INDEX_HTML.encode()}
    for slug in ("one", "two", "three"):
        night.pages[f"https://www.acme.com/insights/{slug}"] = {"body": ARTICLE_HTML.encode()}
    a = night.run([cand("acme", stage="backfill", kind="article_texts", urls=[RESEARCH],
                        official_domain="acme.com")])
    r = a["requests"][0]
    assert r["outcome"] == "answered" and r["kind"] == "article_texts"
    assert r["index"]["url"] == RESEARCH and r["index"]["body_file"] == "files/acme/p0.html"
    assert [(link["url"], link["title"], link["date"]) for link in r["links"]] == [
        ("https://www.acme.com/insights/one", "Outlook one", "Dec 20, 2026"),
        ("https://www.acme.com/insights/two", "Outlook two", "2026-12-10"),
        ("https://www.acme.com/insights/three", "Outlook three, 5 Dec 2026", "5 Dec 2026"),
    ]
    assert night.calls == [RESEARCH, "https://www.acme.com/insights/one",
                           "https://www.acme.com/insights/two"]
    arts = r["articles"]
    assert [x["url"] for x in arts] == ["https://www.acme.com/insights/one",
                                        "https://www.acme.com/insights/two"]
    first = arts[0]
    assert first["title"] == "Outlook one" and first["date"] == "Dec 20, 2026"
    assert first["http_status"] == 200 and first["block_title"] == "" and first["error"] is None
    assert first["text_file"] == "files/acme/a0.txt" and first["too_large"] is False
    text = (night.out / first["text_file"]).read_text(encoding="utf-8")
    assert text == ARTICLE_BODY.strip()[:3000] and first["chars"] == len(text)
    assert arts[1]["text_file"] == "files/acme/a1.txt"


def test_a_blocked_article_is_recorded_without_text(night):
    night.pages[RESEARCH] = {"body": INDEX_HTML.encode()}
    night.pages["https://www.acme.com/insights/one"] = {"http_status": 403, "title": "Forbidden"}
    r = night.run([cand("acme", stage="backfill", kind="article_texts", urls=[RESEARCH])])
    first = r["requests"][0]["articles"][0]
    assert first["http_status"] == 403 and first["text_file"] is None and first["chars"] == 0
    assert r["requests"][0]["outcome"] == "answered"         # judged by the index


def test_a_blocked_index_opens_no_articles(night):
    night.pages[RESEARCH] = {"http_status": 429, "title": "Too Many Requests", "body": INDEX_HTML.encode()}
    r = night.run([cand("acme", stage="backfill", kind="article_texts", urls=[RESEARCH])])["requests"][0]
    assert r["outcome"] == "blocked" and r["links"] == [] and r["articles"] == []
    assert night.calls == [RESEARCH]


# ------------------------------------------------------------------ the only way out

def test_nothing_but_probe_touches_the_network(night, monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("network use outside gmia_browser_fetch.probe")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(requests.Session, "send", refuse)
    monkeypatch.setattr(gmia_browser_fetch, "fetch", refuse)
    night.pages[RESEARCH] = {"body": INDEX_HTML.encode()}
    a = night.run([cand("acme", stage="backfill", kind="article_texts", urls=[RESEARCH]),
                   cand("beta", stage="entrypoint", at="2026-12-31T00:00:00+08:00"),
                   cand("gamma", stage="discover", at="2026-12-31T00:01:00+08:00")])
    assert [r["outcome"] for r in a["requests"]] == ["answered"] * 3
    assert len(night.calls) == 5


# ------------------------------------------------------------------ fixes after the hand-back (12-31)

def test_listing_pages_of_the_measured_size_are_sent():
    """Step 0 (12-31): Morgan Stanley IM and Eaton Vance research pages are
    1.51 and 1.56 MB; the per-file cap must take them whole."""
    assert ca.MAX_FILE_BYTES >= 2 * 1024 * 1024
    assert ca.MAX_TOTAL_BYTES <= 28 * 1024 * 1024          # receiver: 32 MiB per report


def test_six_backfills_of_listing_size_fit_one_night(night):
    big = b"x" * (2 * 1024 * 1024)
    ids = [f"b{i}" for i in range(6)]
    for c in ids:
        night.pages[f"https://www.{c}.com/insights"] = {"body": big}
    a = night.run([cand(c, stage="backfill", kind="article_texts", at=f"2026-12-30T09:0{i}:00+08:00")
                   for i, c in enumerate(ids)])
    assert [r["outcome"] for r in a["requests"]] == ["answered"] * 6 and a["stopped"] is None


def test_a_refused_nav_page_ends_that_sites_probing(night):
    night.pages[RESEARCH] = {"body": NAV_HTML.encode()}
    night.pages["https://www.acme.com/insights/topic-0"] = {"http_status": 429,
                                                            "title": "Too Many Requests"}
    r = night.run([cand("acme", stage="entrypoint", urls=[RESEARCH], official_domain="acme.com")])
    assert night.calls[-1] == "https://www.acme.com/insights/topic-0"     # nothing after it
    assert len(night.calls) < 1 + ca.MAX_NAV_PAGES
    assert r["requests"][0]["outcome"] == "answered"


def test_a_refused_article_ends_that_sites_probing(night):
    night.pages[RESEARCH] = {"body": INDEX_HTML.encode()}
    night.pages["https://www.acme.com/insights/one"] = {"http_status": 429, "title": "Too Many Requests"}
    r = night.run([cand("acme", stage="backfill", kind="article_texts", urls=[RESEARCH],
                        official_domain="acme.com")])
    assert night.calls == [RESEARCH, "https://www.acme.com/insights/one"]
    assert len(r["requests"][0]["articles"]) == 1


def test_a_request_already_answered_is_not_opened_again(night):
    c = cand("acme", stage="agent", kind="article_texts", urls=[RESEARCH])
    c["mini_request"]["result"] = {"run_id": "20261230T211000Z", "dir": "data/candidate-assist/x"}
    a = night.run([c])
    assert a["requests"] == [] and night.calls == []


def test_an_entrypoint_after_a_night_of_backfills_waits_for_the_next_night(night):
    """Known limit (DISCOVERY-FALLBACK §7): an entrypoint reserves 6 x 4 MiB;
    after ~5 MiB of backfills it does not fit and moves to the next night."""
    for i in range(6):
        night.pages[f"https://www.b{i}.com/insights"] = {"body": b"x" * (900 * 1024)}
    a = night.run([cand(f"b{i}", stage="backfill", kind="article_texts",
                        at=f"2026-12-30T09:0{i}:00+08:00") for i in range(6)]
                  + [cand("ep", stage="entrypoint", at="2026-12-29T09:00:00+08:00")])
    assert by_id(a)["ep"]["outcome"] == "not_run" and a["stopped"] == "attachments"
    assert all(by_id(a)[f"b{i}"]["outcome"] == "answered" for i in range(6))
