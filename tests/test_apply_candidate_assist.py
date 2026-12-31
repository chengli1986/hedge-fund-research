"""09:03 step: hand the Mini's results back to the step that was refused
(DISCOVERY-FALLBACK §4.1②④, §4.2; CANDIDATE_ASSIST_CONTRACT §3)."""
import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location("aca", ROOT / "scripts" / "apply_candidate_assist.py")
aca = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(aca)

BJT = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 31, 9, 3, tzinfo=BJT)
T0 = "2026-12-30T09:05:00+08:00"
HOME = "https://www.acme.com/"
RESEARCH = "https://www.acme.com/insights"
GOOD = ("<html><head><title>Insights | Acme</title></head><body>"
        + "".join(f"<article><h2>Note {i}</h2><time>2026-12-{10 + i}</time>"
                  f"<p>December {10 + i}, 2026</p></article>" for i in range(8))
        + "</body></html>")


def request(stage, kind="page", urls=(RESEARCH,), attempts=0, counted=()):
    return {"id": f"acme:{stage}:{T0}", "kind": kind, "stage": stage, "urls": list(urls),
            "requested_at": T0, "attempts": attempts, "counted_days": list(counted)}


def block(stage):
    return {"stage": stage, "http_status": 403, "block_title": None, "url": RESEARCH, "at": T0}


def setup(tmp_path, cand, runs):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "fund_candidates.json").write_text(json.dumps([cand]))
    d = tmp_path / "data" / "candidate-assist"
    for run_id, assist, files in runs:
        r = d / run_id
        r.mkdir(parents=True)
        (r / "assist.json").write_text(json.dumps(assist))
        for rel, body in files.items():
            (r / rel).parent.mkdir(parents=True, exist_ok=True)
            (r / rel).write_text(body)
    return tmp_path


def assist(date, results, stale=False):
    return {"schema": 1, "snapshot_id": f"S{date.replace('-', '')}-01", "assist_date": date,
            "stale": stale, "requests": results}


def page_result(stage, outcome="answered", status=200, files=("files/acme/p0.html",),
                urls=(RESEARCH,), kind="page", rid=None):
    pages = [{"url": u, "role": "main" if i == 0 else "nav", "final_url": u, "http_status": status,
              "content_type": "text/html; charset=utf-8", "title": "", "block_title": "",
              "redirects": [], "body_file": f, "bytes": 1, "too_large": False, "error": None}
             for i, (u, f) in enumerate(zip(urls, files))]
    return {"candidate_id": "acme", "request_id": rid or f"acme:{stage}:{T0}", "kind": kind,
            "stage": stage, "outcome": outcome, "pages": pages}


def cands(base):
    return json.loads((base / "config" / "fund_candidates.json").read_text())


def test_screen_answer_is_judged_and_closes_the_request(tmp_path):
    c = {"id": "acme", "name": "Acme", "status": "discovered", "research_url": RESEARCH,
         "access_block": block("screen"), "mini_request": request("screen")}
    base = setup(tmp_path, c, [("20261230T211000Z", assist("2026-12-31", [page_result("screen")]),
                                {"files/acme/p0.html": GOOD})])
    summary = aca.run(base, now=NOW)
    c = cands(base)[0]
    assert c["status"] == "screened" and c["is_publicly_accessible"] is True
    assert c["screening_signals"]["via"] == "mini"
    assert "mini_request" not in c and c["access_block"]["stage"] == "screen"
    assert c["access_block"]["mini_result"]["run_id"] == "20261230T211000Z"
    assert summary["applied"][0]["candidate_id"] == "acme"


def test_discover_answer_writes_the_research_url(tmp_path):
    html = '<html><body><a href="/insights">Insights</a></body></html>'
    c = {"id": "acme", "name": "Acme", "status": "seed", "homepage_url": HOME,
         "access_block": block("discover"), "mini_request": request("discover", urls=(HOME,))}
    base = setup(tmp_path, c, [("20261230T211000Z", assist("2026-12-31", [
        page_result("discover", urls=(HOME,))]), {"files/acme/p0.html": html})])
    aca.run(base, now=NOW)
    c = cands(base)[0]
    assert c["status"] == "discovered" and c["research_url"].endswith("/insights")
    assert c["discovery_via"] == "mini" and "mini_request" not in c


def test_non_2xx_answer_at_discovery_closes_without_a_result(tmp_path):
    c = {"id": "acme", "name": "Acme", "status": "seed", "homepage_url": HOME,
         "access_block": block("discover"), "mini_request": request("discover", urls=(HOME,))}
    base = setup(tmp_path, c, [("20261230T211000Z", assist("2026-12-31", [
        page_result("discover", status=404, urls=(HOME,))]), {"files/acme/p0.html": "nf"})])
    aca.run(base, now=NOW)
    c = cands(base)[0]
    assert c["status"] == "seed" and "research_url" not in c and "mini_request" not in c


def test_entrypoint_answer_scores_the_minis_pages(tmp_path):
    nav = [f"https://www.acme.com/insights/topic-{i}" for i in range(2)]
    links = "".join(f'<li><a href="{u}">Market outlook {i}</a></li>' for i, u in enumerate(nav))
    main = (f"<html><head><title>Insights</title></head><body><nav>{links}</nav>"
            f"<main>{'<article><h2>Outlook</h2><p>December 2026</p></article>' * 6}"
            f"<p>{'x' * 6000}</p></main></body></html>")
    c = {"id": "acme", "name": "Acme", "status": "screened", "research_url": RESEARCH,
         "official_domain": "www.acme.com", "is_publicly_accessible": True,
         "access_block": block("entrypoint"), "mini_request": request("entrypoint")}
    files = {"files/acme/p0.html": main, "files/acme/p1.html": GOOD, "files/acme/p2.html": GOOD}
    base = setup(tmp_path, c, [("20261230T211000Z", assist("2026-12-31", [
        page_result("entrypoint", urls=(RESEARCH, *nav),
                    files=("files/acme/p0.html", "files/acme/p1.html", "files/acme/p2.html"))]),
        files)])
    aca.run(base, now=NOW)
    c = cands(base)[0]
    assert c["status"] in ("visitable", "inaccessible") and c["validation_via"] == "mini"
    assert "mini_request" not in c and c["access_block"]["stage"] == "entrypoint"


def test_article_texts_wait_for_the_agent(tmp_path):
    c = {"id": "acme", "name": "Acme", "status": "visitable", "research_url": RESEARCH,
         "access_block": block("agent"), "mini_request": request("agent", kind="article_texts")}
    res = {"candidate_id": "acme", "request_id": f"acme:agent:{T0}", "kind": "article_texts",
           "stage": "agent", "outcome": "answered",
           "index": {"url": RESEARCH, "http_status": 200, "body_file": "files/acme/p0.html"},
           "links": [], "articles": [{"url": RESEARCH + "/a", "text_file": "files/acme/a0.txt"}]}
    base = setup(tmp_path, c, [("20261230T211000Z", assist("2026-12-31", [res]),
                                {"files/acme/p0.html": GOOD, "files/acme/a0.txt": "text"})])
    aca.run(base, now=NOW)
    c = cands(base)[0]
    r = c["mini_request"]
    assert r["result"]["run_id"] == "20261230T211000Z"
    assert r["result"]["dir"] == "data/candidate-assist/20261230T211000Z"
    assert c["status"] == "visitable"


def test_backfill_answer_closes_and_keeps_the_status(tmp_path):
    c = {"id": "acme", "name": "Acme", "status": "rejected", "research_url": RESEARCH,
         "access_block": block("backfill"),
         "mini_request": request("backfill", kind="article_texts")}
    res = {"candidate_id": "acme", "request_id": f"acme:backfill:{T0}", "kind": "article_texts",
           "stage": "backfill", "outcome": "answered",
           "index": {"url": RESEARCH, "http_status": 200, "body_file": "files/acme/p0.html"},
           "links": [{"url": "u", "title": "t", "date": "2026-12-20"}], "articles": []}
    base = setup(tmp_path, c, [("20261230T211000Z", assist("2026-12-31", [res]),
                                {"files/acme/p0.html": GOOD})])
    summary = aca.run(base, now=NOW)
    c = cands(base)[0]
    assert c["status"] == "rejected" and "mini_request" not in c
    assert c["access_block"]["mini_result"]["outcome"] == "answered"
    assert summary["applied"][0]["stage"] == "backfill"


def test_a_result_for_another_request_is_only_logged(tmp_path):
    c = {"id": "acme", "name": "Acme", "status": "discovered", "research_url": RESEARCH,
         "access_block": block("screen"), "mini_request": request("screen")}
    base = setup(tmp_path, c, [("20261230T211000Z", assist("2026-12-31", [
        page_result("screen", rid="acme:screen:older")]), {"files/acme/p0.html": GOOD})])
    summary = aca.run(base, now=NOW)
    c = cands(base)[0]
    assert c["status"] == "discovered" and c["mini_request"]["attempts"] == 0
    assert summary["late"] == ["acme:screen:older"]


def test_nights_are_counted_once_per_beijing_day_and_end_after_three(tmp_path):
    c = {"id": "acme", "name": "Acme", "status": "discovered", "research_url": RESEARCH,
         "access_block": block("screen"), "mini_request": request("screen", attempts=1,
                                                                    counted=["2026-12-29"])}
    blocked = page_result("screen", outcome="blocked", status=403)
    base = setup(tmp_path, c, [
        ("20261229T211000Z", assist("2026-12-30", [blocked]), {}),
        ("20261229T231000Z", assist("2026-12-30", [blocked]), {}),     # same Beijing day
    ])
    aca.run(base, now=NOW)
    c = cands(base)[0]
    assert c["mini_request"]["attempts"] == 2
    d = base / "data" / "candidate-assist" / "20261230T211000Z"
    d.mkdir(parents=True)
    (d / "assist.json").write_text(json.dumps(assist("2026-12-31", [blocked])))
    aca.run(base, now=NOW)
    c = cands(base)[0]
    assert "mini_request" not in c
    assert c["access_block"]["mini_exhausted"] is True
    assert "EC2 和 Mini 都被拦" in c["notes"]
    assert c["status"] == "discovered"      # the next EC2 screening applies the original rule


def test_stale_and_not_run_nights_count_nothing(tmp_path):
    c = {"id": "acme", "name": "Acme", "status": "discovered", "research_url": RESEARCH,
         "access_block": block("screen"), "mini_request": request("screen")}
    not_run = {**page_result("screen", outcome="not_run"), "pages": []}
    base = setup(tmp_path, c, [
        ("20261229T211000Z", assist("2026-12-30", [], stale=True), {}),
        ("20261230T211000Z", assist("2026-12-31", [not_run]), {}),
    ])
    aca.run(base, now=NOW)
    c = cands(base)[0]
    assert c["mini_request"]["attempts"] == 0
    state = json.loads((base / "data" / "candidate-assist" / "state.json").read_text())
    assert state["nights"] == {"2026-12-30": "stale", "2026-12-31": "ok"}


def test_runs_are_used_once(tmp_path):
    c = {"id": "acme", "name": "Acme", "status": "discovered", "research_url": RESEARCH,
         "access_block": block("screen"), "mini_request": request("screen")}
    blocked = page_result("screen", outcome="blocked", status=403)
    base = setup(tmp_path, c, [("20261230T211000Z", assist("2026-12-31", [blocked]), {})])
    aca.run(base, now=NOW)
    aca.run(base, now=NOW + timedelta(days=1))
    assert cands(base)[0]["mini_request"]["attempts"] == 1


def test_overdue_when_three_nights_bring_no_usable_receipt():
    from datetime import date
    open_req = [{"id": "acme", "mini_request": request("screen")}]     # requested 12-30
    today = date(2027, 1, 2)                 # nights 12-31, 01-01, 01-02 since the request
    assert aca.assist_overdue({"nights": {}}, today, open_req) is True
    assert aca.assist_overdue({"nights": {"2026-12-31": "stale", "2027-01-02": "stale"}},
                              today, open_req) is True
    assert aca.assist_overdue({"nights": {"2027-01-01": "ok"}}, today, open_req) is False
    assert aca.assist_overdue({"nights": {}}, today, [{"id": "x"}]) is False
    # A request only one night old is not overdue yet.
    assert aca.assist_overdue({"nights": {}}, date(2026, 12, 31), open_req) is False


def test_a_page_that_cannot_be_used_counts_as_a_failed_night(tmp_path, monkeypatch):
    c = {"id": "acme", "name": "Acme", "status": "discovered", "research_url": RESEARCH,
         "access_block": block("screen"), "mini_request": request("screen")}
    base = setup(tmp_path, c, [("20261230T211000Z", assist("2026-12-31", [page_result("screen")]),
                                {"files/acme/p0.html": GOOD})])

    def boom(*a, **k):
        raise ValueError("bad page")
    monkeypatch.setattr(aca.sfc, "screen_from_mini", boom)
    summary = aca.run(base, now=NOW)
    c = cands(base)[0]
    assert c["mini_request"]["attempts"] == 1 and c["status"] == "discovered"
    assert summary["counted"][0]["outcome"] == "error"


def test_no_run_ever_filed_still_turns_overdue(tmp_path):
    c = {"id": "acme", "name": "Acme", "status": "discovered", "research_url": RESEARCH,
         "access_block": block("screen"), "mini_request": request("screen")}
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "fund_candidates.json").write_text(json.dumps([c]))
    summary = aca.run(tmp_path, now=datetime(2027, 1, 2, 9, 3, tzinfo=BJT))
    assert summary["overdue"] is True and summary["runs"] == []
    assert cands(tmp_path)[0]["mini_request"]["attempts"] == 0


def test_an_answer_that_does_not_move_the_step_is_not_asked_again(tmp_path, monkeypatch):
    """Stage 0 uses the Mini's entrypoint pages, no entrypoint scores; Stage 3
    of the same run is refused again: the original rule (stay screened, retry
    on EC2) runs and no new Mini request opens."""
    links = "".join(f'<li><a href="/careers/job-{i}">Job opening {i}</a></li>' for i in range(6))
    shell = (f"<html><head><title>Careers</title></head><body><nav><ul>{links}</ul></nav>"
             f"<p>{'filler text ' * 600}</p></body></html>")
    c = {"id": "acme", "name": "Acme", "status": "screened", "research_url": RESEARCH,
         "official_domain": "www.acme.com", "is_publicly_accessible": True,
         "access_block": block("entrypoint"), "mini_request": request("entrypoint")}
    base = setup(tmp_path, c, [("20261230T211000Z", assist("2026-12-31", [
        page_result("entrypoint")]), {"files/acme/p0.html": shell})])
    monkeypatch.setattr(aca.dce, "score_candidate_page",                # every page below 0.5
                        lambda url, *a, **k: {"url": url, "final_score": 0.2})
    aca.run(base, now=NOW)
    c = cands(base)[0]
    assert c["status"] == "screened" and not c.get("fit_score")       # the step did not move on
    assert "mini_request" not in c and c["access_block"]["mini_result"]["outcome"] == "answered"
    monkeypatch.setattr(aca.dce, "fetch_page_status", lambda url: (403, None, "Forbidden"))
    monkeypatch.setattr(aca.dce, "fetch_page", lambda url: None)
    on_block = lambda b: aca.dce.record_block(c, "entrypoint", b["http_status"], b["title"],  # noqa: E731
                                              b["url"], kind="page", urls=[b["url"]])
    result = aca.dce.validate_candidate(c, {}, on_block=on_block)
    assert result.get("error") != "blocked" and "mini_request" not in c
    assert aca.dce.apply_validation(c, result, {"sources": {}}, "now") is True
    assert c["status"] == "screened"


def test_index_answered_but_every_sampled_article_refused_counts_a_night(tmp_path):
    """Review 1/3 #3: no readable article text is not a result to score from."""
    c = {"id": "acme", "name": "Acme", "status": "visitable", "research_url": RESEARCH,
         "access_block": block("agent"), "mini_request": request("agent", kind="article_texts")}
    res = {"candidate_id": "acme", "request_id": f"acme:agent:{T0}", "kind": "article_texts",
           "stage": "agent", "outcome": "answered",
           "index": {"url": RESEARCH, "http_status": 200, "body_file": "files/acme/p0.html"},
           "links": [{"url": RESEARCH + "/a", "title": "t", "date": "2026-12-20"}],
           "articles": [{"url": RESEARCH + "/a", "http_status": 403, "block_title": "",
                         "text_file": None, "chars": 0}]}
    base = setup(tmp_path, c, [("20261230T211000Z", assist("2026-12-31", [res]),
                                {"files/acme/p0.html": GOOD})])
    summary = aca.run(base, now=NOW)
    r = cands(base)[0]["mini_request"]
    assert "result" not in r and r["attempts"] == 1
    assert summary["counted"][0]["outcome"] == "blocked"
