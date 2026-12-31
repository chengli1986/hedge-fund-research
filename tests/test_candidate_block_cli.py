"""The discovery agent's refused-site tool (DISCOVERY-FALLBACK §4.2, agent row)."""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_spec = importlib.util.spec_from_file_location("cbc", ROOT / "scripts" / "candidate_block.py")
cbc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cbc)

URL = "https://www.acme.com/insights"


def base(tmp_path, cand, trial=()):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "fund_candidates.json").write_text(json.dumps([cand]))
    (tmp_path / "config" / "trial-state.json").write_text(
        json.dumps({"active_trials": [{"id": t} for t in trial]}))
    return tmp_path


def cands(b):
    return json.loads((b / "config" / "fund_candidates.json").read_text())


def test_record_opens_an_article_texts_request_and_keeps_the_status(tmp_path):
    b = base(tmp_path, {"id": "acme", "status": "visitable"})
    assert cbc.main(["record", "--id", "acme", "--http-status", "403", "--url", URL], base=b) == 0
    c = cands(b)[0]
    assert c["status"] == "visitable"
    assert c["mini_request"]["kind"] == "article_texts" and c["mini_request"]["stage"] == "agent"


def test_record_refuses_what_is_not_a_block(tmp_path):
    b = base(tmp_path, {"id": "acme", "status": "visitable"})
    assert cbc.main(["record", "--id", "acme", "--http-status", "404", "--url", URL], base=b) == 2
    assert "mini_request" not in cands(b)[0]


def test_record_in_a_trial_only_records(tmp_path):
    b = base(tmp_path, {"id": "acme", "status": "visitable"}, trial=["acme"])
    cbc.main(["record", "--id", "acme", "--http-status", "429", "--url", URL], base=b)
    c = cands(b)[0]
    assert c["access_block"]["http_status"] == 429 and "mini_request" not in c


def test_show_lists_the_minis_files_and_close_needs_the_right_id(tmp_path, capsys):
    rid = "acme:agent:t"
    run = "data/candidate-assist/20261230T211000Z"
    b = base(tmp_path, {"id": "acme", "status": "visitable", "mini_request": {
        "id": rid, "kind": "article_texts", "stage": "agent", "urls": [URL],
        "requested_at": "t", "attempts": 0, "counted_days": [],
        "result": {"run_id": "20261230T211000Z", "dir": run}}})
    d = b / run
    d.mkdir(parents=True)
    (d / "assist.json").write_text(json.dumps({"requests": [{
        "request_id": rid, "index": {"body_file": "files/acme/p0.html"},
        "links": [{"url": "u", "title": "t", "date": "2026-12-20"}],
        "articles": [{"url": "u", "title": "t", "date": "2026-12-20",
                      "text_file": "files/acme/a0.txt"}]}]}))
    (d / "files" / "acme").mkdir(parents=True)
    (d / "files" / "acme" / "a0.txt").write_text("text")
    assert cbc.main(["show", "--id", "acme"], base=b) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mini_text"]["articles"][0]["text"] == f"{run}/files/acme/a0.txt"
    assert cbc.main(["close", "--id", "acme", "--request", "other"], base=b) == 2
    assert "mini_request" in cands(b)[0]
    assert cbc.main(["close", "--id", "acme", "--request", rid], base=b) == 0
    assert "mini_request" not in cands(b)[0]


def test_a_refused_article_asks_for_the_research_page():
    """Review 1/3 #2: article_texts always opens the research page."""
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        b = base(Path(d), {"id": "acme", "status": "visitable", "research_url": URL})
        art = URL + "/some-article"
        assert cbc.main(["record", "--id", "acme", "--http-status", "403", "--url", art], base=b) == 0
        c = cands(b)[0]
        assert c["mini_request"]["urls"] == [URL] and c["access_block"]["url"] == art


def test_show_lists_only_files_that_exist(tmp_path, capsys):
    rid = "acme:agent:t"
    run = "data/candidate-assist/20261230T211000Z"
    b = base(tmp_path, {"id": "acme", "status": "visitable", "mini_request": {
        "id": rid, "kind": "article_texts", "stage": "agent", "urls": [URL],
        "requested_at": "t", "attempts": 0, "counted_days": [],
        "result": {"run_id": "20261230T211000Z", "dir": run}}})
    d = b / run
    d.mkdir(parents=True)
    (d / "assist.json").write_text(json.dumps({"requests": [{
        "request_id": rid, "index": {"body_file": "files/acme/p0.html"}, "links": [],
        "articles": [{"url": "u", "text_file": "files/acme/a0.txt"}]}]}))
    cbc.main(["show", "--id", "acme"], base=b)
    out = json.loads(capsys.readouterr().out)
    assert out["mini_text"]["index_html"] is None and out["mini_text"]["articles"][0]["text"] is None
