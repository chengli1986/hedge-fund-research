"""Mac Mini handoff, EC2 side (docs/mini-migration/TASKBOOK.md §4.4-4.11, §6.2).

Every test builds its own handoff root, store and content dir under tmp_path;
nothing here touches ~/gmia-handoff, data/ or content/ of the checkout.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import fetch_articles as fa  # noqa: E402
import handoff_common as hc  # noqa: E402
import handoff_export as hx  # noqa: E402
import handoff_import as hi  # noqa: E402
import handoff_reports as hr  # noqa: E402
import jsonl_store  # noqa: E402

BJT = timezone(timedelta(hours=8))
SRC = {"id": "src-a", "name": "Source A", "short_name": "SrcA", "method": "requests",
       "url": "https://a.example.com/insights", "expected_hostname": "a.example.com"}


def _receiver():
    import importlib.util
    spec = importlib.util.spec_from_file_location("gmia_handoff_receive",
                                                  REPO / "scripts" / "gmia-handoff-receive.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ------------------------------------------------------------------ fixtures

@pytest.fixture
def env(tmp_path):
    base = tmp_path / "repo"
    (base / "config").mkdir(parents=True)
    (base / "data").mkdir()
    (base / "content").mkdir()
    (base / "logs").mkdir()
    (base / "config" / "sources.json").write_text(json.dumps({"sources": [SRC]}))
    root = tmp_path / "handoff"
    return base, root


def row(aid, **kw):
    r = {"id": aid, "source_id": "src-a", "source_name": "SrcA", "title": f"Title {aid}",
         "url": f"https://a.example.com/{aid}", "date": "2026-12-01", "date_raw": "Dec 1, 2026",
         "fetched_at": "2026-12-01T03:50:00+08:00", "summarized": False}
    r.update(kw)
    return r


def write_store(base, rows):
    jsonl_store.rewrite_rows(base / "data" / "articles.jsonl", rows)


def read_store(base):
    rows, damaged = jsonl_store.read_rows(base / "data" / "articles.jsonl")
    assert damaged == 0
    return {r["id"]: r for r in rows}


# A fixed switch time, so the nights the tests count never depend on the day
# the suite runs (T11 r3-4): live from the 12-21 import night on.
LIVE_SINCE = "2026-12-20T12:00:00+08:00"


def go_live(root):
    hc.set_mode(root, "live")
    path = root / "state" / "enable.json"
    enable = json.loads(path.read_text())
    enable["changed_at"] = LIVE_SINCE
    path.write_text(json.dumps(enable))


def issue(root, base, day="20261221"):
    now = datetime.strptime(day, "%Y%m%d").replace(hour=3, minute=20, tzinfo=BJT)
    return hx.export(root, base_dir=base, now=now)


def make_batch(root, sid, results, kind="main", nn=1, contents=None, stage_status=None,
               epoch=None, purpose=None, tamper=None, where=None):
    """A batch directory exactly as the Mini would upload it."""
    bid = f"B-{sid}-{kind}-{nn:02d}"
    d = (where or root / "inbox" / "incoming") / bid
    d.mkdir(parents=True)
    files = {}
    lines = [json.dumps(r, ensure_ascii=False) for r in results]
    (d / "results.jsonl").write_text("".join(line + "\n" for line in lines))
    files["results.jsonl"] = {"sha256": hc.sha256_file(d / "results.jsonl"), "lines": len(lines)}
    for name, text in (contents or {}).items():
        p = d / "content" / name
        p.parent.mkdir(exist_ok=True)
        p.write_text(text)
        files[f"content/{name}"] = {"sha256": hc.sha256_file(p)}
    snap = hc.read_issued(root).get(sid, {})
    manifest = {"format": 1, "batch_id": bid, "kind": kind, "snapshot_id": sid,
                "epoch": snap.get("epoch") if epoch is None else epoch,
                "purpose": snap.get("purpose") if purpose is None else purpose,
                "mini_code_sha": "abc", "started_at": "x", "finished_at": "y",
                "stage_status": stage_status or {"stage0": 0, "stage1": 0, "stage1b": 0, "stage2": 0},
                "files": files}
    mbytes = json.dumps(manifest).encode()
    (d / "manifest.json").write_bytes(mbytes)
    (d / "DONE").write_text(hc.sha256_bytes(mbytes) + "\n")
    if tamper:
        tamper(d)
    return bid


def content_update(aid, text, base=None, status="ok"):
    after = {"content_status": status, "content_path": f"content/{aid}.txt"}
    return {"op": "update", "id": aid, "base": {"content_status": "failed"} if base is None else base,
            "after": after, "content": {"file": f"content/{aid}.txt",
                                        "sha256": hc.sha256_bytes(text.encode())}}


def failed_update(aid, base=None, attempts=1):
    return {"op": "update", "id": aid, "base": {"content_status": "failed"} if base is None else base,
            "after": {"content_status": "failed", "content_attempts": attempts,
                      "content_failure": {"label": "fetch_error"},
                      "content_retry_after": "2026-12-22T03:50:00+08:00"}}


def new_result(aid, url=None, title=None, date="2026-12-20", text=None):
    url = url or f"https://a.example.com/{aid}"
    r = row(aid, url=url, title=title or f"Title {aid}", date=date, date_raw=date,
            fetched_at="2026-12-21T03:50:00+08:00")
    res = {"op": "new", "id": aid, "listing": {"url": url, "title": r["title"], "date": date,
                                               "date_raw": date}, "row": r}
    if text is not None:
        r.update({"content_status": "ok", "content_path": f"content/{aid}.txt"})
        res["content"] = {"file": f"content/{aid}.txt", "sha256": hc.sha256_bytes(text.encode())}
    return res


def run(root, base, today="20261221"):
    return hi.run_import(root, base_dir=base, today=today)


# ------------------------------------------------------------------ T5 export

def test_export_does_nothing_while_off(env):
    base, root = env
    assert issue(root, base) is None
    assert not (root / "outbox").exists()


def test_export_writes_a_verified_snapshot(env):
    base, root = env
    write_store(base, [row("a" * 16, content_status="failed")])
    (base / "content" / ("b" * 16 + ".txt")).write_text("body")
    hc.set_mode(root, "shadow")
    sid = issue(root, base)
    assert sid == "S20261221-01"
    d = root / "outbox" / "snapshots" / sid
    manifest = json.loads((d / "manifest.json").read_text())
    assert (d / "READY").read_text().strip() == hc.sha256_file(d / "manifest.json")
    for name, meta in manifest["files"].items():
        assert hc.sha256_file(d / name) == meta["sha256"]
    assert manifest["purpose"] == "shadow" and manifest["epoch"] == 1
    assert json.loads((d / "content-manifest.json").read_text()) == {
        "b" * 16 + ".txt": hc.sha256_bytes(b"body")}
    assert (d / "articles.jsonl").read_bytes() == (base / "data" / "articles.jsonl").read_bytes()
    assert issue(root, base) == "S20261221-02"
    assert hx.latest_ready(root).name == "S20261221-02"


def test_export_carries_candidates_and_ab_history_byte_for_byte(env):
    # The Mini probes candidates and judges the A/B gate against EC2's own
    # files, never a GitHub or Mini-local copy (MINI-WEBDEV questions 2 and 4).
    base, root = env
    write_store(base, [])
    (base / "config").mkdir(exist_ok=True)
    (base / "config" / "fund_candidates.json").write_text('{"candidates": []}\n')
    (base / "data" / "ab-gate.jsonl").write_text('{"at": "x", "disagreed": []}\n')
    hc.set_mode(root, "shadow")
    d = root / "outbox" / "snapshots" / issue(root, base)
    manifest = json.loads((d / "manifest.json").read_text())
    for name, src in (("fund_candidates.json", "config/fund_candidates.json"),
                      ("ab-gate.jsonl", "data/ab-gate.jsonl")):
        assert (d / name).read_bytes() == (base / src).read_bytes()
        assert manifest["files"][name]["sha256"] == hc.sha256_file(base / src)


def test_export_without_candidates_history_or_pause_still_works(env):
    base, root = env
    write_store(base, [])
    hc.set_mode(root, "shadow")
    d = root / "outbox" / "snapshots" / issue(root, base)
    assert not (d / "fund_candidates.json").exists() and not (d / "msci-form-pause.json").exists()
    assert (d / "ab-gate.jsonl").read_bytes() == b""       # always there, empty if EC2 has none


def test_export_carries_an_msci_form_pause_set_on_ec2(env):
    base, root = env
    write_store(base, [])
    (base / "data" / "msci-form-pause.json").write_text('{"until": "2026-12-23T03:50:00+08:00"}')
    hc.set_mode(root, "shadow")
    d = root / "outbox" / "snapshots" / issue(root, base)
    assert (d / "msci-form-pause.json").read_bytes() == (base / "data" / "msci-form-pause.json").read_bytes()


def test_export_keeps_only_the_newest_snapshots(env):
    base, root = env
    hc.set_mode(root, "shadow")
    for _ in range(9):
        issue(root, base)
    names = sorted(p.name for p in (root / "outbox" / "snapshots").iterdir())
    assert len(names) == hx.KEEP_SNAPSHOTS and names[-1] == "S20261221-09"


# ------------------------------------------------------------------ T4 import

def _live_with_store(env, rows):
    base, root = env
    write_store(base, rows)
    go_live(root)
    sid = issue(root, base)
    return base, root, sid


def test_import_applies_content_and_is_idempotent(env):
    aid = "1" * 16
    base, root, sid = _live_with_store(env, [row(aid, content_status="failed", summary_en="keep")])
    make_batch(root, sid, [content_update(aid, "full text")], contents={f"{aid}.txt": "full text"})
    rc, rep = run(root, base)
    assert rc == 0 and rep.imported and rep.updated_groups == 1
    stored = read_store(base)[aid]
    assert stored["content_status"] == "ok" and stored["summary_en"] == "keep"
    assert (base / "content" / f"{aid}.txt").read_text() == "full text"
    first = (base / "data" / "articles.jsonl").read_bytes()
    ack = json.loads((root / "outbox" / "acks" / f"B-{sid}-main-01.json").read_text())
    assert ack["status"] == "imported"

    # the Mini did not get the ack and sends the same batch again
    shutil.copytree(root / "archive" / f"B-{sid}-main-01", root / "inbox" / "incoming" / f"B-{sid}-main-01")
    rc, rep = run(root, base)
    assert rep.duplicate == [f"B-{sid}-main-01"] and not rep.imported
    assert (base / "data" / "articles.jsonl").read_bytes() == first


def test_a_batch_applied_twice_changes_nothing(env):
    """Crash after the rows were written but before the batch was recorded."""
    aid = "2" * 16
    base, root, sid = _live_with_store(env, [row(aid, content_status="failed")])
    bid = make_batch(root, sid, [content_update(aid, "t")], contents={f"{aid}.txt": "t"})
    batch = hi.load_batch(root / "inbox" / "incoming" / bid)
    store = base / "data" / "articles.jsonl"
    hi.apply_batches([batch], store, base / "content", root, base, hi.Report())
    once = store.read_bytes()
    rep = hi.Report()
    hi.apply_batches([batch], store, base / "content", root, base, rep)
    assert store.read_bytes() == once and rep.updated_groups == 0 and not rep.conflicts


def test_summary_and_tag_fields_can_never_be_sent(env):
    aid = "3" * 16
    base, root, sid = _live_with_store(env, [row(aid, summary_en="EC2 summary")])
    bad = {"op": "update", "id": aid, "base": {}, "after": {"summary_en": ""}}
    make_batch(root, sid, [bad])
    rc, rep = run(root, base)
    assert rc == hi.EXIT_REJECTED and rep.rejected
    assert read_store(base)[aid]["summary_en"] == "EC2 summary"


@pytest.mark.parametrize("tamper", [
    lambda d: (d / "DONE").unlink(),
    lambda d: (d / "DONE").write_text("0" * 64),
    lambda d: (d / "results.jsonl").write_text("{}\n"),
    lambda d: (d / "extra.txt").write_text("x"),
    lambda d: os.symlink("/etc/passwd", d / "content" / "link"),
])
def test_a_damaged_batch_is_kept_not_imported_and_alerts(env, tamper):
    aid = "4" * 16
    base, root, sid = _live_with_store(env, [row(aid, content_status="failed")])
    before = (base / "data" / "articles.jsonl").read_bytes()
    bid = make_batch(root, sid, [content_update(aid, "t")], contents={f"{aid}.txt": "t"},
                     tamper=tamper)
    rc, rep = run(root, base)
    assert rc == hi.EXIT_REJECTED and rep.rejected[0][0] == bid
    assert (base / "data" / "articles.jsonl").read_bytes() == before
    assert (root / "quarantine" / "rejected" / bid).is_dir()
    assert json.loads((root / "outbox" / "acks" / f"{bid}.json").read_text())["status"] == "rejected"


def test_a_content_path_without_its_file_is_rejected(env):
    aid = "5" * 16
    base, root, sid = _live_with_store(env, [row(aid, content_status="failed")])
    res = content_update(aid, "t")
    del res["content"]
    make_batch(root, sid, [res])
    rc, _ = run(root, base)
    assert rc == hi.EXIT_REJECTED


def test_ec2_write_after_the_snapshot_wins(env):
    """Stage 3 set content_status failed after the snapshot; a late batch from
    before that must not overwrite EC2's verdict with an old failure record."""
    aid = "6" * 16
    base, root, sid = _live_with_store(env, [row(aid)])           # pending at snapshot
    rows = read_store(base)
    rows[aid]["content_status"] = "failed"                         # EC2 stage 3 after snapshot
    rows[aid]["content_path"] = f"content/{aid}.txt"
    write_store(base, list(rows.values()))
    make_batch(root, sid, [failed_update(aid, base={})])
    rc, rep = run(root, base)
    assert rc == 0 and rep.conflicts and "kept EC2" in rep.conflicts[0]
    assert read_store(base)[aid]["content_path"] == f"content/{aid}.txt"


def test_a_late_full_text_beats_a_newer_failure(env):
    """r4-01: night 1's batch (ok) arrives after night 2's (failed) was imported."""
    aid = "7" * 16
    base, root = env
    write_store(base, [row(aid)])
    go_live(root)
    s1 = issue(root, base, day="20261221")
    s2 = issue(root, base, day="20261222")
    make_batch(root, s2, [failed_update(aid, base={})])
    assert run(root, base, today="20261222")[0] == 0
    assert read_store(base)[aid]["content_status"] == "failed"
    make_batch(root, s1, [content_update(aid, "night one", base={})],
               contents={f"{aid}.txt": "night one"})
    rc, rep = run(root, base, today="20261223")
    stored = read_store(base)[aid]
    assert stored["content_status"] == "ok" and "content_failure" not in stored
    assert (base / "content" / f"{aid}.txt").read_text() == "night one"


def test_in_one_run_the_best_result_wins(env):
    aid = "8" * 16
    base, root = env
    write_store(base, [row(aid)])
    go_live(root)
    s1 = issue(root, base, day="20261221")
    s2 = issue(root, base, day="20261221")
    make_batch(root, s1, [content_update(aid, "teaser", base={}, status="metadata_only")],
               contents={f"{aid}.txt": "teaser"})
    make_batch(root, s2, [failed_update(aid, base={})])
    run(root, base)
    assert read_store(base)[aid]["content_status"] == "metadata_only"


def test_a_new_article_is_appended_with_its_content(env):
    base, root, sid = _live_with_store(env, [])
    aid = fa.article_id("src-a", "https://a.example.com/new-piece")
    make_batch(root, sid, [new_result(aid, url="https://a.example.com/new-piece", text="body")],
               contents={f"{aid}.txt": "body"})
    rc, rep = run(root, base)
    stored = read_store(base)[aid]
    assert rc == 0 and rep.new_rows == 1 and stored["summarized"] is False
    assert stored["content_status"] == "ok" and stored["source_name"] == "SrcA"


def test_a_new_id_that_stage_one_would_dedupe_is_not_stored(env):
    """r4-02: the same article under a renamed slug, already stored on EC2."""
    old = row("9" * 16, title="Market Outlook", date="2026-12-20")
    base, root, sid = _live_with_store(env, [old])
    aid = fa.article_id("src-a", "https://a.example.com/renamed")
    make_batch(root, sid, [new_result(aid, url="https://a.example.com/renamed",
                                      title="Market Outlook", date="2026-12-20")])
    rc, rep = run(root, base)
    assert rep.new_rows == 0 and aid not in read_store(base)
    assert "same title and date" in rep.skipped_new[0][1]


def test_two_batches_with_the_same_piece_store_it_once(env):
    base, root = env
    write_store(base, [])
    go_live(root)
    s1 = issue(root, base)
    s2 = issue(root, base)
    a1 = fa.article_id("src-a", "https://a.example.com/x1")
    a2 = fa.article_id("src-a", "https://a.example.com/x2")
    make_batch(root, s1, [new_result(a1, url="https://a.example.com/x1", title="Same")])
    make_batch(root, s2, [new_result(a2, url="https://a.example.com/x2", title="Same")])
    run(root, base)
    assert list(read_store(base)) == [a1]


def test_an_orphan_file_is_moved_aside_and_replaced(env):
    """r4-03: content/<id>.txt left by an earlier run, no row points at it."""
    base, root, sid = _live_with_store(env, [])
    aid = fa.article_id("src-a", "https://a.example.com/orphan")
    (base / "content" / f"{aid}.txt").write_text("stale orphan")
    make_batch(root, sid, [new_result(aid, url="https://a.example.com/orphan", text="fresh")],
               contents={f"{aid}.txt": "fresh"})
    rc, rep = run(root, base)
    assert (base / "content" / f"{aid}.txt").read_text() == "fresh"
    assert rep.content_quarantined == 1
    assert any(p.read_text() == "stale orphan" for p in (root / "quarantine" / "content").rglob("*")
               if p.is_file())


def test_a_good_stored_body_is_never_overwritten(env):
    aid = "a1" * 8
    base, root, sid = _live_with_store(env, [row(aid, content_status="ok",
                                                 content_path=f"content/{aid}.txt")])
    (base / "content" / f"{aid}.txt").write_text("EC2 body")
    rows = read_store(base)
    write_store(base, list(rows.values()))
    # a result claiming the snapshot had it pending (base {}), so ledger/base do not match
    res = content_update(aid, "other", base={"content_status": "ok",
                                             "content_path": f"content/{aid}.txt"},
                         status="metadata_only")
    make_batch(root, sid, [res], contents={f"{aid}.txt": "other"})
    rc, rep = run(root, base)
    assert (base / "content" / f"{aid}.txt").read_text() == "EC2 body"
    assert read_store(base)[aid]["content_status"] == "ok"
    assert rep.conflicts


def test_a_teaser_an_earlier_import_wrote_is_upgraded_to_full_text(env):
    aid = "e5" * 8
    base, root = env
    write_store(base, [row(aid)])
    go_live(root)
    s1 = issue(root, base, day="20261221")
    make_batch(root, s1, [content_update(aid, "teaser", base={}, status="metadata_only")],
               contents={f"{aid}.txt": "teaser"})
    run(root, base, today="20261221")
    s2 = issue(root, base, day="20261222")
    snap = {"content_status": "metadata_only", "content_path": f"content/{aid}.txt"}
    make_batch(root, s2, [content_update(aid, "full", base=snap)], contents={f"{aid}.txt": "full"})
    run(root, base, today="20261222")
    assert read_store(base)[aid]["content_status"] == "ok"
    assert (base / "content" / f"{aid}.txt").read_text() == "full"


def test_a_failed_row_gets_its_new_body(env):
    aid = "b2" * 8
    base, root, sid = _live_with_store(env, [row(aid, content_status="failed",
                                                 content_path=f"content/{aid}.txt")])
    (base / "content" / f"{aid}.txt").write_text("unreadable")
    res = content_update(aid, "good", base={"content_status": "failed",
                                            "content_path": f"content/{aid}.txt"})
    make_batch(root, sid, [res], contents={f"{aid}.txt": "good"})
    run(root, base)
    assert (base / "content" / f"{aid}.txt").read_text() == "good"
    assert read_store(base)[aid]["content_status"] == "ok"


def test_batches_of_a_closed_epoch_or_shadow_are_never_imported(env):
    aid = "c3" * 8
    base, root, sid = _live_with_store(env, [row(aid, content_status="failed")])
    hc.set_mode(root, "off")                    # fallback closes the epoch
    hc.set_mode(root, "live")                   # re-enabled: a new epoch
    bid = make_batch(root, sid, [content_update(aid, "t")], contents={f"{aid}.txt": "t"})
    rc, rep = run(root, base)
    assert rep.disabled == [bid] and read_store(base)[aid]["content_status"] == "failed"
    assert json.loads((root / "outbox" / "acks" / f"{bid}.json").read_text())["status"] == "disabled"
    assert (root / "quarantine" / "stale" / bid).is_dir()


def test_shadow_batches_go_to_the_shadow_folder(env):
    base, root = env
    write_store(base, [])
    hc.set_mode(root, "shadow")
    sid = issue(root, base)
    bid = make_batch(root, sid, [])
    rc, rep = run(root, base)
    # The shadow-period cron job: filed and answered, exit 0 (T11 r1-14).
    assert rc == hi.EXIT_OK and rep.disabled == [bid]
    assert (root / "shadow" / bid).is_dir()
    assert json.loads(next((root / "outbox" / "acks").iterdir()).read_text())["status"] == "disabled"
    hc.set_mode(root, "off")
    assert run(root, base)[0] == hi.EXIT_NOT_LIVE


def test_a_batch_for_a_snapshot_ec2_never_issued_is_rejected(env):
    base, root, sid = _live_with_store(env, [])
    bid = make_batch(root, "S20261220-07", [], epoch=1, purpose="live")
    rc, rep = run(root, base)
    # Rejected and alerted; tonight's own main batch is still missing (3).
    assert rc == hi.EXIT_MISSING and "not issued" in rep.rejected[0][1]


def test_no_batch_tonight_alerts_and_two_nights_escalate(env, capsys):
    base, root = env
    write_store(base, [])
    go_live(root)
    issue(root, base, day="20261221")
    assert run(root, base, today="20261221")[0] == hi.EXIT_MISSING
    issue(root, base, day="20261222")
    assert run(root, base, today="20261222")[0] == hi.EXIT_MISSING
    assert "ESCALATION: 2 nights" in capsys.readouterr().out


def test_late_batches_are_imported_even_when_tonight_is_missing(env):
    aid = "d4" * 8
    base, root = env
    write_store(base, [row(aid, content_status="failed")])
    go_live(root)
    s1 = issue(root, base, day="20261221")
    issue(root, base, day="20261222")
    make_batch(root, s1, [content_update(aid, "late")], contents={f"{aid}.txt": "late"})
    rc, rep = run(root, base, today="20261222")
    assert rc == hi.EXIT_MISSING and rep.imported
    assert read_store(base)[aid]["content_status"] == "ok"


A1 = "a1a1a1a1a1a1a1a1"


def test_tonights_failed_main_batch_is_held_but_a_late_recovery_is_imported(env):
    # §4.3 / T11 r1-01: tonight's main batch whose stage 1 failed is not
    # imported, a late batch from an earlier snapshot still is, and a rerun
    # the same day answers the same (no silent rc 0 on the second run).
    base, root = env
    write_store(base, [row(A1, content_status="failed")])
    go_live(root)
    old = issue(root, base, day="20261219")
    sid = issue(root, base, day="20261220")
    make_batch(root, old, [content_update(A1, "teaser", status="metadata_only")],
               kind="recovery", contents={A1 + ".txt": "teaser"})
    make_batch(root, sid, [], stage_status={"stage0": 0, "stage1": 1, "stage2": 0})
    rc, rep = run(root, base, today="20261220")
    assert rc == hi.EXIT_MINI_FAILED
    assert any("recovery" in b for b in rep.imported)
    assert not any("main" in b for b in rep.imported)
    assert read_store(base)[A1]["content_status"] == "metadata_only"
    assert run(root, base, today="20261220")[0] == hi.EXIT_MINI_FAILED


def test_a_rejected_late_batch_does_not_hold_back_a_good_night(env):
    base, root = env
    write_store(base, [])
    go_live(root)
    old = issue(root, base, day="20261219")
    sid = issue(root, base, day="20261220")
    bid = make_batch(root, old, [], kind="recovery")
    (root / "inbox" / "incoming" / bid / "DONE").write_text("tampered")
    make_batch(root, sid, [])
    rc, rep = run(root, base, today="20261220")
    assert rc == hi.EXIT_LATE_REJECTED and rep.rejected


@pytest.mark.parametrize("damage", [
    lambda m: m.__setitem__("files", ["results.jsonl"]),
    lambda m: m["files"].__setitem__("results.jsonl", "abc"),
    lambda m: m.__setitem__("stage_status", ["x"]),
])
def test_wrong_json_shapes_reject_the_batch_instead_of_crashing(env, damage):
    base, root, sid = _live_with_store(env, [])
    bid = make_batch(root, sid, [])
    d = root / "inbox" / "incoming" / bid
    m = json.loads((d / "manifest.json").read_text())
    damage(m)
    mb = json.dumps(m).encode()
    (d / "manifest.json").write_bytes(mb)
    (d / "DONE").write_text(hc.sha256_bytes(mb))
    rc, rep = run(root, base)
    assert rep.rejected and rep.rejected[0][0] == bid


def test_a_result_line_that_is_not_an_object_rejects_the_batch(env):
    base, root, sid = _live_with_store(env, [])
    bid = make_batch(root, sid, [])
    d = root / "inbox" / "incoming" / bid
    (d / "results.jsonl").write_text("[1, 2]\n")
    m = json.loads((d / "manifest.json").read_text())
    m["files"]["results.jsonl"] = {"sha256": hc.sha256_file(d / "results.jsonl"), "lines": 1}
    mb = json.dumps(m).encode()
    (d / "manifest.json").write_bytes(mb)
    (d / "DONE").write_text(hc.sha256_bytes(mb))
    assert run(root, base)[1].rejected


def test_an_ok_result_without_its_body_is_rejected(env):
    base, root, sid = _live_with_store(env, [row(A1, content_status="failed")])
    make_batch(root, sid, [{"op": "update", "id": A1, "base": {"content_status": "failed"},
                            "after": {"content_status": "ok"}}])
    rc, rep = run(root, base)
    assert rep.rejected and "without its content file" in rep.rejected[0][1]
    assert read_store(base)[A1]["content_status"] == "failed"


def test_a_failed_refetch_keeps_the_old_path_without_a_file(env):
    # Stage 3 marks a row failed and leaves its content_path; the Mini's
    # failed retry sends that path back with no file (T11 r1-07).
    base, root, sid = _live_with_store(env, [row(A1, content_status="failed",
                                                  content_path=f"content/{A1}.txt")])
    make_batch(root, sid, [{"op": "update", "id": A1,
                            "base": {"content_status": "failed", "content_path": f"content/{A1}.txt"},
                            "after": {"content_status": "failed", "content_path": f"content/{A1}.txt",
                                      "content_attempts": 2}}])
    rc, rep = run(root, base)
    assert rc == hi.EXIT_OK and not rep.rejected
    assert read_store(base)[A1]["content_attempts"] == 2


def test_set_mode_waits_for_a_running_import(env):
    base, root = env
    go_live(root)
    with hc.exclusive_lock(root / "state" / "import.lock"):
        old = hc.IMPORT_WAIT_SECONDS
        hc.IMPORT_WAIT_SECONDS = 0.2
        try:
            with pytest.raises(TimeoutError):
                hc.set_mode(root, "off")
        finally:
            hc.IMPORT_WAIT_SECONDS = old
    assert hc.load_enable(root)["mode"] == "live"


def test_a_night_with_no_record_still_counts_toward_escalation(env, capsys):
    base, root = env
    write_store(base, [])
    go_live(root)
    issue(root, base, day="20261221")
    run(root, base, today="20261221")
    issue(root, base, day="20261223")
    run(root, base, today="20261223")             # 22nd: the import never ran
    assert "ESCALATION: 3 nights" in capsys.readouterr().out


def test_side_state_from_an_older_snapshot_does_not_overwrite_newer(env):
    base, root = env
    write_store(base, [])
    go_live(root)
    s1 = issue(root, base)
    s2 = issue(root, base)

    def side(value):
        def t(d):
            (d / "side").mkdir()
            (d / "side" / "inspection_state.json").write_text(json.dumps({"v": value}))
            m = json.loads((d / "manifest.json").read_text())
            m["files"]["side/inspection_state.json"] = {
                "sha256": hc.sha256_file(d / "side" / "inspection_state.json")}
            mb = json.dumps(m).encode()
            (d / "manifest.json").write_bytes(mb)
            (d / "DONE").write_text(hc.sha256_bytes(mb))
        return t

    make_batch(root, s2, [], tamper=side("new"))
    run(root, base)
    make_batch(root, s1, [], tamper=side("old"))
    run(root, base)
    assert json.loads((base / "config" / "inspection_state.json").read_text()) == {"v": "new"}


# ------------------------------------------------------------------ T6 receiver

def _tar(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name)
            if kind == "sym":
                info.type = tarfile.SYMTYPE
                info.linkname = data
                tar.addfile(info)
            elif kind == "d":
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    buf.seek(0)
    return buf


def _call(rx, cmd, stdin=b"", root=None, content=None):
    out = io.BytesIO()
    stdin = stdin if hasattr(stdin, "read") else io.BytesIO(stdin)
    rc = rx.dispatch(cmd, stdin, out, root=root, content_dir=content)
    return rc, out.getvalue()


def test_receiver_takes_a_clean_batch(tmp_path):
    rx = _receiver()
    bid = "B-S20261221-01-main-01"
    up = _tar([("manifest.json", b"{}", "f"), ("DONE", b"x", "f"), ("content/a.txt", b"t", "f")])
    rc, out = _call(rx, f"batch-put {bid}", up, root=tmp_path)
    assert rc == 0 and out.decode().startswith("OK")
    assert (tmp_path / "inbox" / "incoming" / bid / "content" / "a.txt").read_bytes() == b"t"


@pytest.mark.parametrize("entries", [
    [("../evil", b"x", "f")],
    [("/etc/evil", b"x", "f")],
    [("ok/../../evil", b"x", "f")],
    [("DONE", b"x", "f"), ("manifest.json", b"{}", "f"), ("l", "/etc/passwd", "sym")],
    [("manifest.json", b"{}", "f")],                       # no DONE
    [("DONE", b"x", "f"), ("DONE", b"y", "f"), ("manifest.json", b"{}", "f")],
])
def test_receiver_refuses_unsafe_uploads(tmp_path, entries):
    rx = _receiver()
    bid = "B-S20261221-01-main-01"
    rc, out = _call(rx, f"batch-put {bid}", _tar(entries), root=tmp_path)
    assert rc == 1 and b"REFUSED" in out
    assert not (tmp_path / "inbox" / "incoming" / bid).exists()
    assert not (tmp_path.parent / "evil").exists()
    assert not list((tmp_path / "inbox" / "incoming").glob(".partial-*"))


@pytest.mark.parametrize("cmd", ["", "rm -rf /", "batch-put ../x", "snapshot-get S1",
                                 "batch-put B-S20261221-01-main-01 extra", "report-put evil 20261221T000000Z",
                                 "snapshot-latest; id"])
def test_receiver_refuses_anything_else(tmp_path, cmd):
    rc, out = _call(_receiver(), cmd, root=tmp_path)
    assert rc == 1 and b"REFUSED" in out


def test_receiver_answers_an_already_imported_batch_with_its_ack(tmp_path):
    rx = _receiver()
    bid = "B-S20261221-01-main-01"
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "batches.json").write_text(json.dumps({bid: {"status": "imported"}}))
    rc, out = _call(rx, f"batch-put {bid}", _tar([("DONE", b"x", "f")]), root=tmp_path)
    assert rc == 0 and out.decode().strip() == "ACK imported"


def test_receiver_serves_snapshots_and_content(env):
    base, root = env
    (base / "content" / ("e" * 16 + ".txt")).write_text("body")
    write_store(base, [])
    hc.set_mode(root, "shadow")
    sid = issue(root, base)
    rx = _receiver()
    rc, out = _call(rx, "snapshot-latest", root=root)
    assert out.decode().strip() == sid
    rc, out = _call(rx, f"snapshot-get {sid}", root=root)
    names = tarfile.open(fileobj=io.BytesIO(out)).getnames()
    assert {"READY", "manifest.json", "articles.jsonl"} <= set(names)
    rc, out = _call(rx, "content-get", json.dumps(["e" * 16 + ".txt"]).encode(), root=root,
                    content=base / "content")
    t = tarfile.open(fileobj=io.BytesIO(out))
    assert t.extractfile("e" * 16 + ".txt").read() == b"body"
    rc, out = _call(rx, "content-get", json.dumps(["../../etc/passwd"]).encode(), root=root,
                    content=base / "content")
    assert rc == 1


def _receipt(task, run_id, **kw):
    r = {"task": task, "run_id": run_id, "started_at": "2026-12-21T04:30:00+08:00",
         "finished_at": "2026-12-21T04:40:00+08:00", "exit_code": 0,
         "timed_out": False, "mini_code_sha": "abc", "purpose": "live", "epoch": 1}
    r.update(kw)
    return json.dumps(r).encode()


def test_receiver_report_needs_a_receipt(tmp_path):
    rx = _receiver()
    rid = "20261221T000000Z"
    rc, out = _call(rx, f"report-put gmia-ab-gate {rid}",
                    _tar([("ab-gate.jsonl", b"{}\n", "f")]), root=tmp_path)
    assert rc == 1
    rc, out = _call(rx, f"report-put gmia-ab-gate {rid}",
                    _tar([("receipt.json", _receipt("gmia-ab-gate", rid), "f"),
                          ("ab-gate.jsonl", b"{}\n", "f")]), root=tmp_path)
    assert rc == 0


@pytest.mark.parametrize("task,files,why", [
    # a successful run without the file EC2 needs (T11 r1-18)
    ("gmia-fetcher-health", [], "site-probe.json"),
    ("gmia-ab-gate", [], "ab-gate.jsonl"),
    ("gmia-content-audit", [], "content-audit"),
    ("gmia-fetcher-health", [("site-probe.json", b"[1]", "f")], "per_source"),
])
def test_receiver_refuses_a_successful_report_missing_its_file(tmp_path, task, files, why):
    rx = _receiver()
    rid = "20261221T000000Z"
    rc, out = _call(rx, f"report-put {task} {rid}",
                    _tar([("receipt.json", _receipt(task, rid), "f")] + files), root=tmp_path)
    assert rc == 1 and why in out.decode()


def test_receiver_takes_an_accept_run_with_baselines_only(tmp_path):
    rx = _receiver()
    rid = "20261221T000000Z"
    rc, out = _call(rx, f"report-put gmia-content-audit {rid}",
                    _tar([("receipt.json", _receipt("gmia-content-audit", rid), "f"),
                          ("baseline/src-a.txt", b"x\n", "f")]), root=tmp_path)
    assert rc == 0


def test_receiver_counts_directories_against_the_budget(tmp_path):
    rx = _receiver()
    members = [(f"d{i}", b"", "d") for i in range(rx.MAX_REPORT_FILES + 5)]
    rc, out = _call(rx, "report-put gmia-ab-gate 20261221T000000Z", _tar(members), root=tmp_path)
    assert rc == 1 and "too large" in out.decode()


def test_the_receiver_uses_the_standard_library_only():
    import ast
    tree = ast.parse((REPO / "scripts" / "gmia-handoff-receive.py").read_text())
    mods = {n.names[0].name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)}
    mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert mods <= {"__future__", "io", "json", "os", "re", "shutil", "sys", "tarfile", "pathlib",
                    "hashlib", "datetime"}


# ------------------------------------------------------------------ §4.8b known_block scope

def test_known_block_scoped_to_ec2_does_not_apply_on_the_mini():
    srcs = [{"id": "p", "known_block": "Decided 2026-12-20: x", "known_block_listing": True,
             "known_block_env": ["ec2"]},
            {"id": "q", "known_block": "Decided 2026-10-16: y"}]
    mini = {s["id"]: s for s in hc.effective_sources(srcs, "mini")}
    ec2 = {s["id"]: s for s in hc.effective_sources(srcs, "ec2")}
    assert "known_block" not in mini["p"] and "known_block_listing" not in mini["p"]
    assert ec2["p"]["known_block"] and mini["q"]["known_block"]


def test_run_env_follows_the_handoff_mode(tmp_path, monkeypatch):
    monkeypatch.delenv("GMIA_RUN_ENV", raising=False)
    assert hc.run_env(tmp_path) == "ec2"
    hc.set_mode(tmp_path, "live")
    assert hc.run_env(tmp_path) == "mini"
    monkeypatch.setenv("GMIA_RUN_ENV", "ec2")
    assert hc.run_env(tmp_path) == "ec2"


# ------------------------------------------------------------------ T10 monitoring

def test_liveness_expects_the_right_jobs_per_mode():
    import gmia_liveness_audit as la
    assert la.expected_jobs("off") == la.EXPECTED_JOBS
    live = la.expected_jobs("live")
    assert "gmia-nightly-test" not in live and "gmia-handoff-export" in live
    assert "gmia-fetcher-health" in live and "gmia-daily" in live


def test_liveness_flags_a_moved_job_left_in_the_crontab():
    import gmia_liveness_audit as la
    crontab = "\n".join(f"* * * * * ~/cron-wrapper.sh --name {j} -- x"
                        for j in list(la.expected_jobs("live")) + ["gmia-ab-gate"])
    out = la.check_jobs_ran(datetime.now(timezone.utc), rows=[], crontab=crontab, mode="live")
    assert any(v["stage"] == "ran:gmia-ab-gate" and v["status"] == la.BAIL for v in out)


def test_liveness_judges_mini_receipts():
    import gmia_liveness_audit as la
    now = datetime(2026, 12, 21, 21, 2, tzinfo=timezone.utc)
    fresh = (now - timedelta(hours=2)).isoformat()
    receipts = {"gmia-fetch": [{"run_id": "r1", "exit_code": 0, "finished_at": fresh}],
                "gmia-nightly-test": [{"run_id": "r2", "exit_code": 1, "finished_at": fresh}],
                "gmia-fetcher-health": [{"run_id": "r3", "exit_code": 0, "timed_out": True,
                                         "finished_at": fresh}],
                "gmia-content-audit": [{"run_id": "r4", "exit_code": 0,
                                        "finished_at": (now - timedelta(days=3)).isoformat()}]}
    v = {x["stage"]: x["status"] for x in la.receipt_problems(receipts, now)}
    assert v == {"mini:gmia-fetch": la.OK, "mini:gmia-nightly-test": la.BAIL,
                 "mini:gmia-fetcher-health": la.BAIL, "mini:gmia-content-audit": la.OK,
                 "mini:gmia-ab-gate": la.STALE}
    assert la.missing_nights({"20261220": "imported", "20261221": "missing",
                              "20261222": "missing"}) == 2


def _health():
    import importlib.util
    spec = importlib.util.spec_from_file_location("gfh_handoff", REPO / "scripts" / "gmia-fetcher-health.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


LIVE_OK = {"exit_code": 0, "purpose": "live", "epoch": 1}


def _report(root, task, run_id, receipt, files):
    d = root / "inbox" / "reports" / task / run_id
    d.mkdir(parents=True)
    (d / "receipt.json").write_text(json.dumps(receipt))
    for name, data in files.items():
        (d / name).parent.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(data)
    return d


def test_fetcher_health_reads_the_minis_probe(tmp_path):
    gfh = _health()
    now = datetime(2026, 12, 21, 21, 0, tzinfo=timezone.utc)
    with pytest.raises(gfh.MiniProbeMissing):
        gfh.load_mini_probe(["a"], root=tmp_path, now=now)
    go_live(tmp_path)
    probe = {"per_source": {"a": {"status": "OK", "reason": "", "articles_count": 3,
                                  "content_chars": 9, "most_recent_date": None, "elapsed_ms": 1}},
             "per_candidate": {}, "runtime_s": 12.5}
    _report(tmp_path, "gmia-fetcher-health", "20261221T204500Z",
            {"exit_code": 0, "finished_at": (now - timedelta(minutes=10)).isoformat(),
             "purpose": "live", "epoch": 1},
            {"site-probe.json": json.dumps(probe)})
    per, cand, rt, run_id = gfh.load_mini_probe(["a", "b"], root=tmp_path, now=now)
    assert per["a"]["status"] == "OK" and per["b"]["status"] == "FAIL" and rt == 12.5
    with pytest.raises(gfh.MiniProbeMissing):
        gfh.load_mini_probe(["a"], root=tmp_path, now=now + timedelta(hours=7))


def test_reports_append_ab_rows_and_mail_audit_alerts(env):
    base, root = env
    go_live(root)
    _report(root, "gmia-ab-gate", "20261221T232000Z", LIVE_OK,
            {"ab-gate.jsonl": json.dumps({"at": "x", "disagreed": []}) + "\n"})
    results = [{"source_id": "src-a", "id": "1" * 16, "title": "t", "url": "u",
                "findings": ["now_failing"], "label": "fetch_error", "detail": "d"}]
    _report(root, "gmia-content-audit", "20261220T220500Z", LIVE_OK,
            {"content-audit-20261221-0605.json": json.dumps(
                {"at": "x", "sources_audited": 1, "alerts": 1, "skipped_gone": 0,
                 "results": results})})
    (base / "scripts").mkdir()
    shutil.copy(REPO / "scripts" / "content_audit.py", base / "scripts" / "content_audit.py")
    sent = []
    assert hr.run(root, base_dir=base, send=lambda ca, body, subj: sent.append(subj) or True) == 0
    assert len(jsonl_store.read_rows(base / "data" / "ab-gate.jsonl")[0]) == 1
    assert sent and "1 篇需要处理" in sent[0]
    assert (base / "logs" / "content-audit" / "content-audit-20261221-0605.json").exists()
    assert hr.run(root, base_dir=base, send=lambda *a: sent.append("again") or True) == 0
    assert sent.count("again") == 0


def test_a_failed_audit_mail_is_retried(env):
    base, root = env
    results = [{"source_id": "src-a", "findings": ["now_failing"], "label": "x", "detail": "d"}]
    go_live(root)
    _report(root, "gmia-content-audit", "20261220T220500Z", LIVE_OK,
            {"content-audit-20261221-0605.json": json.dumps({"results": results})})
    (base / "scripts").mkdir()
    shutil.copy(REPO / "scripts" / "content_audit.py", base / "scripts" / "content_audit.py")
    assert hr.run(root, base_dir=base, send=lambda *a: False) == 1
    sent = []
    assert hr.run(root, base_dir=base, send=lambda ca, b, s: sent.append(s) or True) == 0
    assert sent


def test_shadow_reports_are_never_installed_or_mailed(env):
    base, root = env
    go_live(root)
    shadow = dict(LIVE_OK, purpose="shadow", epoch=0)
    _report(root, "gmia-content-audit", "20261220T220500Z", shadow,
            {"baseline/src-a.txt": "old\n"})
    assert hr.run(root, base_dir=base, send=lambda *a: True) == 0
    assert not (base / "logs" / "content-audit" / "baseline" / "src-a.txt").exists()


def test_an_accept_run_installs_its_baseline(env):
    base, root = env
    go_live(root)
    _report(root, "gmia-content-audit", "20261220T220500Z", LIVE_OK,
            {"baseline/src-a.txt": "new\n"})
    assert hr.run(root, base_dir=base, send=lambda *a: True) == 0
    assert (base / "logs" / "content-audit" / "baseline" / "src-a.txt").read_text() == "new\n"


def test_live_audit_ignores_moved_jobs_ec2_history():
    import gmia_liveness_audit as la
    now = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
    rows = [{"job": "gmia-ab-gate", "ts": (now - timedelta(days=1)).isoformat(), "exit": 1}]
    off = la.check_ops(now, rows, mode="off")
    live = la.check_ops(now, rows, mode="live")
    assert not [v for v in live if "gmia-ab-gate" in v["stage"]]
    assert "gmia-handoff-reports" in la.expected_jobs("live")
    assert "gmia-handoff-reports" not in la.expected_jobs("shadow")
    assert [v for v in off if "gmia-ab-gate" in v["stage"]], off


def test_a_weekly_task_not_due_since_the_switch_is_not_stale():
    import gmia_liveness_audit as la
    now = datetime(2026, 12, 20, 21, 2, tzinfo=timezone.utc)     # Mon 12-21 05:02 BJT
    since = now - timedelta(hours=2)
    v = {x["stage"]: x["status"] for x in la.receipt_problems({}, now, since=since)}
    assert v["mini:gmia-content-audit"] == la.OK
    # Switched Sat noon BJT: Sunday's 06:05 audit is due and missing (T11 r2-11).
    since = datetime(2026, 12, 19, 4, 0, tzinfo=timezone.utc)
    v = {x["stage"]: x["status"] for x in la.receipt_problems({}, now, since=since)}
    assert v["mini:gmia-content-audit"] == la.STALE
    assert v["mini:gmia-ab-gate"] == la.OK                         # due Mon 07:20
    v = {x["stage"]: x["status"] for x in la.receipt_problems({}, now)}
    assert v["mini:gmia-content-audit"] == la.STALE


def test_pipeline_from_mini_imports_then_gates_stage_three():
    text = (REPO / "run_pipeline.sh").read_text()
    branch = text[text.index('python3 handoff_import.py'):]
    assert branch.index("import_rc=$?") < branch.index("python3 analyze_articles.py")
    assert 'if [[ $import_rc -eq 0 || $import_rc -eq 7 ]]; then' in branch
    # stages 1-2 never run in the --from-mini branch
    assert "fetch_articles.py" not in branch.split("fi\n\n")[0]

# ------------------------------------------------------------------ T11 recheck 1/2

def test_a_second_broken_main_batch_alerts_on_a_good_night(env):
    base, root = env
    write_store(base, [])
    go_live(root)
    sid = issue(root, base, day="20261220")
    make_batch(root, sid, [])
    bid2 = make_batch(root, sid, [], nn=2)
    (root / "inbox" / "incoming" / bid2 / "DONE").write_text("tampered")
    rc, rep = run(root, base, today="20261220")
    assert rc == hi.EXIT_LATE_REJECTED and rep.rejected[0][0] == bid2


def test_a_listing_with_a_non_text_title_is_rejected_not_raised(env):
    base, root, sid = _live_with_store(env, [])
    res = new_result("c" * 16)
    res["listing"]["title"] = ["x"]
    bid = make_batch(root, sid, [res])
    rc, rep = run(root, base)
    assert rep.rejected and rep.rejected[0][0] == bid


@pytest.mark.parametrize("st", [{}, {"stage1": 0}, {"stage1": "0", "stage2": 0},
                                {"stage1": True, "stage2": 0}])
def test_a_batch_must_state_integer_stage_codes(env, st):
    base, root, sid = _live_with_store(env, [])
    bid = make_batch(root, sid, [])
    d = root / "inbox" / "incoming" / bid
    m = json.loads((d / "manifest.json").read_text())
    m["stage_status"] = st
    mb = json.dumps(m).encode()
    (d / "manifest.json").write_bytes(mb)
    (d / "DONE").write_text(hc.sha256_bytes(mb))
    assert run(root, base)[1].rejected


def test_a_torn_issue_record_does_not_stop_export_or_import(env):
    base, root = env
    write_store(base, [])
    go_live(root)
    s1 = issue(root, base)
    with (root / "state" / "snapshots.jsonl").open("a") as f:
        f.write('{"snapshot_id": "S2026')                     # disk filled mid-line
    s2 = issue(root, base)
    assert s2 == "S20261221-02" and set(hc.read_issued(root)) == {s1, s2}
    make_batch(root, s2, [])
    assert run(root, base)[0] == hi.EXIT_OK


def test_set_mode_waits_for_a_running_report_handler(env):
    base, root = env
    go_live(root)
    with hc.exclusive_lock(root / "state" / "reports.lock"):
        old = hc.IMPORT_WAIT_SECONDS
        hc.IMPORT_WAIT_SECONDS = 0.2
        try:
            with pytest.raises(TimeoutError):
                hc.set_mode(root, "off")
        finally:
            hc.IMPORT_WAIT_SECONDS = old
    assert hc.load_enable(root)["mode"] == "live"


def test_receiver_counts_implicit_parent_directories(tmp_path):
    rx = _receiver()
    members = [(f"d{i}/f", b"", "f") for i in range(rx.MAX_REPORT_FILES // 2 + 5)]
    rc, out = _call(rx, "report-put gmia-ab-gate 20261221T000000Z", _tar(members), root=tmp_path)
    assert rc == 1 and "too large" in out.decode()


def test_receiver_caps_the_raw_input(tmp_path):
    rx = _receiver()
    rc, out = _call(rx, "report-put gmia-ab-gate 20261221T000000Z",
                    b"\0" * (rx.MAX_REPORT_BYTES + 1024 * (rx.MAX_REPORT_FILES + 9)), root=tmp_path)
    assert rc == 1


@pytest.mark.parametrize("bad,files", [
    ({"exit_code": "0"}, [("ab-gate.jsonl", b"{}\n", "f")]),
    ({"timed_out": 0}, [("ab-gate.jsonl", b"{}\n", "f")]),
    ({"finished_at": "2026-12-21 04:40"}, [("ab-gate.jsonl", b"{}\n", "f")]),
    ({}, [("ab-gate.jsonl", b"", "d")]),                         # a directory is not the file
])
def test_receiver_checks_receipt_types_and_real_files(tmp_path, bad, files):
    rx = _receiver()
    rid = "20261221T000000Z"
    rc, _ = _call(rx, f"report-put gmia-ab-gate {rid}",
                  _tar([("receipt.json", _receipt("gmia-ab-gate", rid, **bad), "f")] + files),
                  root=tmp_path)
    assert rc == 1


def test_a_probe_with_wrong_types_is_no_probe(tmp_path):
    gfh = _health()
    now = datetime(2026, 12, 21, 21, 0, tzinfo=timezone.utc)
    go_live(tmp_path)
    _report(tmp_path, "gmia-fetcher-health", "20261221T204500Z",
            {"exit_code": 0, "finished_at": (now - timedelta(minutes=10)).isoformat(),
             "purpose": "live", "epoch": 1},
            {"site-probe.json": json.dumps({"per_source": {}, "runtime_s": {"x": 1}})})
    with pytest.raises(gfh.MiniProbeMissing):
        gfh.load_mini_probe(["a"], root=tmp_path, now=now)


def test_first_live_nights_count_even_with_no_record():
    import gmia_liveness_audit as la
    # Live from 12-20 (before 04:25): the 20th never ran, the 21st had no batch.
    assert la.missing_nights({"20261221": "missing"}, "20261221", "20261220") == 2
    assert la.missing_nights({}, "20261221", "20261220") == 2
    assert la.missing_nights({"20261219": "missing"}, "20261219", "20261220") == 0
    enable = {"mode": "live", "changed_at": "2026-12-20T05:00:00+08:00"}
    assert hc.live_start_day(enable) == "20261221"


# ---------------------------------------------------------- gmia-candidate-assist (DISCOVERY-FALLBACK §4.1④)

def test_candidate_assist_is_a_report_task_on_both_sides():
    rx = _receiver()
    assert "gmia-candidate-assist" in hc.REPORT_TASKS
    assert "gmia-candidate-assist" in rx.REPORT_TASKS
    assert "gmia-candidate-assist" in hr.TASKS and "gmia-candidate-assist" in hr.HANDLERS


def test_receiver_takes_and_checks_a_candidate_assist_report(tmp_path):
    rx = _receiver()
    rid = "20261231T211000Z"
    rc, out = _call(rx, f"report-put gmia-candidate-assist {rid}",
                    _tar([("receipt.json", _receipt("gmia-candidate-assist", rid), "f")]),
                    root=tmp_path)
    assert rc == 1 and "assist.json" in out.decode()
    rc, out = _call(rx, f"report-put gmia-candidate-assist {rid}",
                    _tar([("receipt.json", _receipt("gmia-candidate-assist", rid), "f"),
                          ("assist.json", b'{"schema": 1, "requests": []}', "f"),
                          ("files/acme/p0.html", b"<html></html>", "f")]), root=tmp_path)
    assert rc == 0, out


def test_candidate_assist_runs_are_filed_once(env):
    base, root = env
    go_live(root)
    rid = "20261230T211000Z"
    _report(root, "gmia-candidate-assist", rid, LIVE_OK,
            {"assist.json": json.dumps({"schema": 1, "requests": []}),
             "files/acme/p0.html": "<html>x</html>"})
    assert hr.run(root, base_dir=base, send=lambda *a: True) == 0
    dest = base / "data" / "candidate-assist" / rid
    assert json.loads((dest / "assist.json").read_text())["schema"] == 1
    assert (dest / "files" / "acme" / "p0.html").read_text() == "<html>x</html>"
    (dest / "assist.json").write_text("{}")             # already filed: never copied again
    assert hr.run(root, base_dir=base, send=lambda *a: True) == 0
    assert (dest / "assist.json").read_text() == "{}"


def test_shadow_candidate_assist_runs_are_not_filed(env):
    base, root = env
    go_live(root)
    _report(root, "gmia-candidate-assist", "20261230T211000Z",
            dict(LIVE_OK, purpose="shadow", epoch=0), {"assist.json": "{}"})
    assert hr.run(root, base_dir=base, send=lambda *a: True) == 0
    assert not (base / "data" / "candidate-assist").exists()
