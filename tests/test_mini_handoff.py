"""T7-T9: the Mac Mini end of the handoff (mini_handoff.py), run offline.

EC2 is played by the real code: handoff_export for snapshots, the receiver's
dispatch() as the SSH forced command (called in-process), handoff_import for
the batches. The Mini's stages are stand-ins in a throw-away git repository,
so what is tested is the plumbing around them: snapshot and mirror checks,
the working copy, deadlines, batch contents, recovery, receipts, acks.
"""
from __future__ import annotations

import io
import json
from datetime import datetime, timezone
import contextlib
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import handoff_common as hc  # noqa: E402
import handoff_import as hi  # noqa: E402
import mini_handoff as mh  # noqa: E402
from test_handoff import _receiver, go_live, issue, read_store, row, write_store  # noqa: E402,F401
from test_handoff import env  # noqa: E402,F401  (fixture)

recv = _receiver()

import fetch_articles as fa  # noqa: E402

A, B = "a" * 16, "b" * 16
NEW_URL = "https://a.example.com/new"
N = fa.article_id("src-a", NEW_URL)      # the id stage 1 (and EC2's re-check) gives it


class PowerCut(BaseException):
    """The Mini losing power: nothing after it runs."""


class LocalChannel:
    """The forced command, without SSH: same verbs, same answers."""

    def __init__(self, ec2_root: Path, ec2_base: Path):
        self.root, self.base = ec2_root, ec2_base
        self.calls: list[str] = []

    def call(self, command, data=b"", timeout=0):
        self.calls.append(command)
        out = io.BytesIO()
        rc = recv.dispatch(command, io.BytesIO(data), out, root=self.root,
                           content_dir=self.base / "content")
        return rc, out.getvalue()


STUBS = {
    "validate_entrypoints.py": """
        import json
        print(json.dumps({"src-a": [{"status": "ok"}]}))
    """,
    "fetch_articles.py": """
        import json, os, sys
        plan = json.load(open(os.environ["STUB_PLAN"]))
        json.dump({k: os.environ.get(k) for k in ("GMIA_COMPLIANT", "GMIA_HEADFUL", "GMIA_RUN_ENV")},
                  open(os.environ["STUB_PLAN"] + ".env", "w"))
        p = "data/articles.jsonl"
        rows = [json.loads(l) for l in open(p) if l.strip()] + plan.get("new", [])
        open(p, "w").write("".join(json.dumps(r) + "\\n" for r in rows))
        sys.exit(plan.get("stage1_rc", 0))
    """,
    "scripts/refine_dates.py": """
        import os
        open("logs/refine-dates.jsonl", "a").write('{"id": "x", "refined": true}\\n')
    """,
    "fetch_content.py": """
        import json, os, subprocess, sys, time
        plan = json.load(open(os.environ["STUB_PLAN"]))
        p = "data/articles.jsonl"
        rows = [json.loads(l) for l in open(p) if l.strip()]
        for r in rows:
            if r["id"] in plan.get("ok", []):
                r.update(content_status="ok", content_path=f"content/{r['id']}.txt")
                r.pop("content_attempts", None)
                if r["id"] not in plan.get("no_file", []):
                    open(f"content/{r['id']}.txt", "w").write(f"body of {r['id']}")
            if r["id"] in plan.get("fail", []):
                r.update(content_status="failed", content_attempts=r.get("content_attempts", 0) + 1)
                open("logs/content-failures.jsonl", "a").write(json.dumps({"id": r["id"]}) + "\\n")
        if plan.get("orphan"):    # a browser left behind, reparented once the stage exits
            child = subprocess.Popen([sys.executable, "-c", "import time, sys; time.sleep(120)",
                                      "--user-data-dir=" + os.environ["TMPDIR"] + "profile"],
                                     start_new_session=True)
            open(os.environ["STUB_PLAN"] + ".child", "w").write(str(child.pid))
        if plan.get("hang"):      # killed before the one rewrite at the end, as fetch_content would be
            # its own process group, as the Chromium Playwright starts is (review r1-06)
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                                     start_new_session=True)
            open(os.environ["STUB_PLAN"] + ".child", "w").write(str(child.pid))
            time.sleep(120)
        open(p, "w").write("".join(json.dumps(r) + "\\n" for r in rows))
        sys.exit(plan.get("stage2_rc", 0))
    """,
    "scripts/gmia-fetcher-health.py": """
        import json, sys
        out = sys.argv[sys.argv.index("--site-only") + 1]
        assert "--include-validated" in sys.argv
        json.dump({"at": "x", "runtime_s": 1.5, "per_source": {"src-a": {"ok": True}},
                   "per_candidate": {}}, open(out + "/site-probe.json", "w"))
    """,
    "scripts/compare_fetchers.py": """
        import json
        open("data/ab-gate.jsonl", "a").write(json.dumps({"agree": True}) + "\\n")
    """,
    "scripts/content_audit.py": """
        import json, os, sys
        out = sys.argv[sys.argv.index("--report-dir") + 1]
        if "--accept" in sys.argv and os.environ.get("STUB_ACCEPT_FAILS"):
            sys.exit(1)
        if "--accept" in sys.argv:
            b = "logs/content-audit/baseline"
            os.makedirs(b, exist_ok=True)
            for aid in sys.argv[sys.argv.index("--accept") + 1:]:
                open(f"{b}/{aid}.txt", "w").write("accepted")
        else:
            json.dump({"findings": []}, open(out + "/content-audit-20261221.json", "w"))
    """,
    "scripts/candidate_assist.py": """
        import json, os, sys
        out = sys.argv[sys.argv.index("--out") + 1]
        os.makedirs(out + "/files/acme", exist_ok=True)
        open(out + "/files/acme/p0.html", "wb").write(b"<html>raw</html>")
        json.dump({"schema": 1, "snapshot_id": os.environ.get("GMIA_SNAPSHOT_ID"),
                   "candidates": json.load(open("config/fund_candidates.json"))},
                  open(out + "/assist.json", "w"))
    """,
    "tests/test_nightly_stub.py": """
        def test_ok():
            assert True
    """,
}


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})


@pytest.fixture
def mini(env, tmp_path, monkeypatch):
    """(ec2 base, ec2 root, mini root, channel, plan path) with EC2 live and one snapshot."""
    base, root = env
    write_store(base, [row(A, content_status="failed", content_attempts=1, summary="keep"),
                       row(B, content_status="ok", content_path=f"content/{B}.txt")])
    (base / "content" / f"{B}.txt").write_text("old body of b")
    go_live(root)
    mroot = tmp_path / "mini"
    repo = mroot / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    for rel, body in STUBS.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(textwrap.dedent(body))
    (repo / "config").mkdir()
    (repo / "config" / "sources.json").write_text('{"sources": "the repository copy"}')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "stubs")
    plan = tmp_path / "plan.json"
    plan.write_text("{}")
    monkeypatch.setenv("STUB_PLAN", str(plan))
    monkeypatch.setenv("GMIA_CODE_REF", "HEAD")
    monkeypatch.setenv("GMIA_COMPLIANT", "1")
    monkeypatch.delenv("GMIA_HEADFUL", raising=False)
    monkeypatch.setenv("GMIA_MSCI_DIR", str(tmp_path / "msci"))
    return base, root, mroot, LocalChannel(root, base), plan


def _plan(plan: Path, **kw):
    plan.write_text(json.dumps(kw))


def _new_row():
    return row(N, url=NEW_URL, title="A new piece", date="2026-12-20",
               date_raw="Dec 20, 2026", fetched_at="2026-12-21T03:50:00+08:00")


def add_to_snapshot(root, sid, name, data: bytes):
    """A file EC2's export will carry (ec2-health 12-20: fund_candidates.json, ab-gate.jsonl)."""
    d = root / "outbox" / "snapshots" / sid
    d.chmod(0o755)
    m = json.loads((d / "manifest.json").read_text())
    if (d / name).exists():
        (d / name).chmod(0o644)
        (d / name).unlink()
    if data is None:                       # an older export without this file
        m["files"].pop(name, None)
    else:
        (d / name).write_bytes(data)
        m["files"][name] = {"sha256": hc.sha256_bytes(data), "bytes": len(data)}
    for f in ("manifest.json", "READY"):
        (d / f).chmod(0o644)
    mbytes = (json.dumps(m, sort_keys=True, indent=1) + "\n").encode()
    (d / "manifest.json").write_bytes(mbytes)
    (d / "READY").write_text(hc.sha256_bytes(mbytes) + "\n")


def _receipt(root, task):
    d = root / "inbox" / "reports" / task
    runs = sorted(d.iterdir())
    assert runs, f"no {task} report on EC2"
    return json.loads((runs[-1] / "receipt.json").read_text()), runs[-1]


# ------------------------------------------------------------------ fetch: the whole night

def test_a_night_end_to_end(mini):
    base, root, mroot, ch, plan = mini
    sid = issue(root, base)
    _plan(plan, new=[_new_row()], ok=[A, N], fail=[])
    assert mh.cmd_fetch(mroot, ch) == mh.RC_OK

    # the stages ran in compliance mode, on EC2's sources.json, from the snapshot
    seen = json.loads(Path(str(plan) + ".env").read_text())
    assert seen == {"GMIA_COMPLIANT": "1", "GMIA_HEADFUL": "1", "GMIA_RUN_ENV": "mini"}
    run = mroot / "runs" / sid
    assert json.loads((run / "code" / "config" / "sources.json").read_text())["sources"][0]["id"] == "src-a"
    assert json.loads((run / "run.json").read_text())["status"] == "built"

    # the batch reached EC2 and imports cleanly
    bid = f"B-{sid}-main-01"
    batch = hi.load_batch(root / "inbox" / "incoming" / bid)
    by_id = {r["id"]: r for r in batch.results}
    assert set(by_id) == {A, N}
    assert by_id[A]["op"] == "update" and by_id[A]["content"]["file"] == f"content/{A}.txt"
    assert by_id[N]["op"] == "new" and by_id[N]["listing"]["url"] == "https://a.example.com/new"
    rc, rep = hi.run_import(root, base_dir=base, today=sid[1:9])
    assert rc == 0, rep.__dict__
    stored = read_store(base)
    assert stored[A]["content_status"] == "ok" and stored[A]["summary"] == "keep"
    assert (base / "content" / f"{A}.txt").read_text() == f"body of {A}"
    assert N in stored and (base / "content" / f"{N}.txt").is_file()

    rec, _ = _receipt(root, "gmia-fetch")
    assert rec["exit_code"] == 0 and rec["timed_out"] is False
    assert rec["purpose"] == "live" and isinstance(rec["epoch"], int) and rec["mini_code_sha"]

    # the ack lets the Mini drop its copy
    assert (mroot / "outbox" / bid).is_dir()
    assert mh.push_all(ch, mroot)
    assert not (mroot / "outbox" / bid).exists()


def test_a_success_without_its_file_keeps_ec2s_content(mini):
    base, root, mroot, ch, plan = mini
    sid = issue(root, base)
    _plan(plan, ok=[A], no_file=[A], fail=[B])
    mh.cmd_fetch(mroot, ch)
    batch = hi.load_batch(root / "inbox" / "incoming" / f"B-{sid}-main-01")
    by_id = {r["id"]: r for r in batch.results}
    assert A not in by_id                         # nothing left to send for A
    # a failure carries no file and keeps the old content_path (§4 r2-03)
    assert "content" not in by_id[B] and by_id[B]["after"]["content_path"] == f"content/{B}.txt"
    assert (root / "inbox" / "incoming" / f"B-{sid}-main-01" / "side" / "content-failures.jsonl").is_file()


def test_a_failed_stage1_skips_the_rest_and_ec2_disables_the_batch(mini):
    base, root, mroot, ch, plan = mini
    sid = issue(root, base)
    _plan(plan, stage1_rc=1, ok=[A])
    assert mh.cmd_fetch(mroot, ch) == mh.RC_STAGE
    batch = hi.load_batch(root / "inbox" / "incoming" / f"B-{sid}-main-01")
    assert batch.manifest["stage_status"]["stage1"] == 1
    assert batch.manifest["stage_status"]["stage2"] == mh.SKIPPED
    hi.run_import(root, base_dir=base, today=sid[1:9])
    ack = json.loads((root / "outbox" / "acks" / f"B-{sid}-main-01.json").read_text())
    assert ack["status"] == "disabled"
    assert _receipt(root, "gmia-fetch")[0]["exit_code"] == mh.RC_STAGE


def test_the_deadline_kills_the_stage_and_its_browser(mini):
    base, root, mroot, ch, plan = mini
    issue(root, base)
    _plan(plan, ok=[A], hang=True)
    t0 = time.time()
    assert mh.cmd_fetch(mroot, ch, budget_min=0.1) == mh.RC_STAGE
    assert time.time() - t0 < 60
    child = int(Path(str(plan) + ".child").read_text())
    time.sleep(0.5)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)                         # the grandchild went with the group
    rec, _ = _receipt(root, "gmia-fetch")
    assert rec["timed_out"] is True and rec["exit_code"] != 0
    sid = next(iter((mroot / "runs").iterdir())).name
    batch = hi.load_batch(root / "inbox" / "incoming" / f"B-{sid}-main-01")
    assert batch.manifest["stage_status"]["stage2"] == mh.TIMED_OUT
    # stage 2 wrote A's file but died before saving the store: A is not sent
    assert A not in {r["id"] for r in batch.results}
    assert not any(n.startswith("content/") for n in batch.manifest["files"])


def test_a_failed_night_goes_in_as_recovery_on_the_next_run_only(mini):
    base, root, mroot, ch, plan = mini
    sid1 = issue(root, base, day="20261221")
    _plan(plan, new=[_new_row()], ok=[A], stage2_rc=1)
    assert mh.cmd_fetch(mroot, ch) == mh.RC_STAGE
    incoming = root / "inbox" / "incoming"
    assert not (incoming / f"B-{sid1}-recovery-01").exists()    # not the same night
    hi.run_import(root, base_dir=base, today="20261221")         # main: disabled
    sid2 = issue(root, base, day="20261222")
    _plan(plan)
    mh.cmd_fetch(mroot, ch)
    rec = hi.load_batch(incoming / f"B-{sid1}-recovery-01")
    assert {r["id"] for r in rec.results} == {A, N}
    assert (incoming / f"B-{sid2}-main-01").is_dir()


def test_an_interrupted_run_is_sealed_as_recovery_next_night(mini, monkeypatch):
    base, root, mroot, ch, plan = mini
    sid1 = issue(root, base, day="20261221")
    _plan(plan, ok=[A])
    real = mh.seal_run

    def power_cut(r, run, kind):
        if kind == "main":
            raise PowerCut                         # the run dies after stage 2 saved
        return real(r, run, kind)
    monkeypatch.setattr(mh, "seal_run", power_cut)
    with pytest.raises(PowerCut):
        mh.cmd_fetch(mroot, ch)
    assert json.loads((mroot / "runs" / sid1 / "run.json").read_text())["status"] == "running"

    monkeypatch.setattr(mh, "seal_run", real)       # power is back
    sid2 = issue(root, base, day="20261222")
    _plan(plan)
    mh.cmd_fetch(mroot, ch)
    rec = hi.load_batch(root / "inbox" / "incoming" / f"B-{sid1}-recovery-01")
    assert [r["id"] for r in rec.results] == [A]
    assert rec.manifest["kind"] == "recovery" and rec.manifest["stage_status"]["stage2"] == 0
    assert json.loads((mroot / "runs" / sid1 / "run.json").read_text())["status"] == "sealed"
    assert (root / "inbox" / "incoming" / f"B-{sid2}-main-01").is_dir()


def test_one_snapshot_is_fetched_once(mini):
    base, root, mroot, ch, plan = mini
    issue(root, base)
    assert mh.cmd_fetch(mroot, ch) == mh.RC_OK
    assert mh.cmd_fetch(mroot, ch) == mh.RC_NO_SNAPSHOT


def test_no_fetch_without_the_compliance_switch(mini, monkeypatch):
    base, root, mroot, ch, plan = mini
    issue(root, base)
    monkeypatch.delenv("GMIA_COMPLIANT")
    assert mh.cmd_fetch(mroot, ch) == mh.RC_CONFIG
    assert not (mroot / "runs").exists() or not any((mroot / "runs").iterdir())
    assert not Path(str(plan) + ".env").exists()
    assert _receipt(root, "gmia-fetch")[0]["exit_code"] == mh.RC_CONFIG


def test_a_damaged_snapshot_is_never_used(mini):
    base, root, mroot, ch, plan = mini
    sid = issue(root, base)
    p = root / "outbox" / "snapshots" / sid / "sources.json"
    p.chmod(0o644)
    p.write_text('{"sources": []}')
    assert mh.cmd_fetch(mroot, ch) == mh.RC_NO_SNAPSHOT
    assert not (mroot / "snapshots" / sid).exists()
    assert not (mroot / "runs").exists() or not any((mroot / "runs").iterdir())


def test_the_mirror_follows_ec2s_content_manifest(mini):
    base, root, mroot, ch, plan = mini
    sid = issue(root, base)
    mirror = mroot / "content-mirror"
    mirror.mkdir(parents=True)
    (mirror / f"{B}.txt").write_text("stale")            # wrong sha: fetched again
    (mirror / ("d" * 16 + ".txt")).write_text("gone on EC2")   # not listed: removed
    _, snap, _ = mh.fetch_snapshot(ch, mroot)
    assert mh.sync_mirror(ch, mroot, snap) == 0
    assert sorted(p.name for p in mirror.iterdir()) == [f"{B}.txt"]
    assert (mirror / f"{B}.txt").read_text() == "old body of b"


# ------------------------------------------------------------------ T9 tasks

def test_health_sends_the_site_probe(mini):
    base, root, mroot, ch, plan = mini
    sid = issue(root, base)
    add_to_snapshot(root, sid, "fund_candidates.json", b'{"candidates": []}')
    assert mh.cmd_health(mroot, ch) == mh.RC_OK
    rec, d = _receipt(root, "gmia-fetcher-health")
    assert rec["exit_code"] == 0
    assert json.loads((d / "site-probe.json").read_text())["per_source"]["src-a"]["ok"] is True
    assert not any((mroot / "tasks" / "gmia-fetcher-health").iterdir())   # scratch removed


def test_health_without_ec2s_candidates_stops(mini):
    base, root, mroot, ch, plan = mini
    issue(root, base)                              # no fund_candidates.json in it
    assert mh.cmd_health(mroot, ch) == mh.RC_CONFIG
    assert _receipt(root, "gmia-fetcher-health")[0]["exit_code"] == mh.RC_CONFIG


def test_ab_gate_reads_ec2s_history_and_sends_only_its_own_lines(mini):
    base, root, mroot, ch, plan = mini
    sid = issue(root, base)
    add_to_snapshot(root, sid, "ab-gate.jsonl", b'{"site_down": ["src-a"]}\n{"site_down": []}\n')
    assert mh.cmd_ab_gate(mroot, ch) == mh.RC_OK
    _, d = _receipt(root, "gmia-ab-gate")
    assert (d / "ab-gate.jsonl").read_text().splitlines() == ['{"agree": true}']
    assert not (mroot / "state" / "ab-gate.jsonl").exists()      # no history of its own


def test_ab_gate_with_an_empty_history_runs(mini):
    """EC2 exports an empty ab-gate.jsonl when it has none yet (PR #8)."""
    base, root, mroot, ch, plan = mini
    issue(root, base)
    assert mh.cmd_ab_gate(mroot, ch) == mh.RC_OK


def test_ab_gate_from_an_export_without_the_file_stops(mini):
    base, root, mroot, ch, plan = mini
    sid = issue(root, base)
    add_to_snapshot(root, sid, "ab-gate.jsonl", None)
    assert mh.cmd_ab_gate(mroot, ch) == mh.RC_CONFIG


def test_content_audit_report_and_accept(mini):
    base, root, mroot, ch, plan = mini
    issue(root, base)
    assert mh.cmd_content_audit(mroot, ch) == mh.RC_OK
    assert mh.cmd_content_audit(mroot, ch, accept=[A]) == mh.RC_OK
    runs = sorted((root / "inbox" / "reports" / "gmia-content-audit").iterdir())
    assert (runs[0] / "content-audit-20261221.json").is_file()
    assert (runs[1] / "baseline" / f"{A}.txt").read_text() == "accepted"


def test_nightly_test_runs_pytest_in_a_scratch_copy(mini):
    base, root, mroot, ch, plan = mini
    issue(root, base)
    rc = mh.cmd_nightly_test(mroot, ch)
    rec, _ = _receipt(root, "gmia-nightly-test")
    assert rec["exit_code"] == rc
    assert rc in (mh.RC_OK, 5)     # pytest exits 5 when the stub repo has no nightly test


def test_candidate_assist_sends_assist_json_and_its_files(mini):
    """05:10 BJT: DISCOVERY-FALLBACK §4.1③, CANDIDATE_ASSIST_CONTRACT §2."""
    base, root, mroot, ch, plan = mini
    sid = issue(root, base)
    add_to_snapshot(root, sid, "fund_candidates.json", b'[{"id": "acme"}]')
    assert mh.cmd_candidate_assist(mroot, ch) == mh.RC_OK
    rec, d = _receipt(root, "gmia-candidate-assist")
    assert rec["exit_code"] == 0
    a = json.loads((d / "assist.json").read_text())
    assert a["snapshot_id"] == sid                   # the task is told which snapshot it runs on
    assert a["candidates"] == [{"id": "acme"}]       # EC2's copy, never the repository's
    assert (d / "files" / "acme" / "p0.html").read_bytes() == b"<html>raw</html>"
    assert not any((mroot / "tasks" / "gmia-candidate-assist").iterdir())


class NoSnapshotChannel(LocalChannel):
    """EC2 answers everything but the snapshot listing."""

    def call(self, command, data=b"", timeout=0):
        if command == "snapshot-latest":
            self.calls.append(command)
            return 255, b""
        return super().call(command, data, timeout)


def test_candidate_assist_on_the_local_fallback_snapshot_is_told_its_old_id(mini):
    """run_task falls back to the newest local snapshot; the task must see
    that snapshot's id to know it is stale (§4.1③)."""
    base, root, mroot, ch, plan = mini
    old = issue(root, base, day="20261221")
    add_to_snapshot(root, old, "fund_candidates.json", b"[]")
    assert mh.cmd_candidate_assist(mroot, ch) == mh.RC_OK
    issue(root, base, day="20261222")                # never reaches the Mini
    assert mh.cmd_candidate_assist(mroot, NoSnapshotChannel(root, base)) == mh.RC_OK
    _, d = _receipt(root, "gmia-candidate-assist")
    assert json.loads((d / "assist.json").read_text())["snapshot_id"] == old


def test_candidate_assist_without_ec2s_candidates_stops(mini):
    base, root, mroot, ch, plan = mini
    issue(root, base)
    assert mh.cmd_candidate_assist(mroot, ch) == mh.RC_CONFIG
    assert _receipt(root, "gmia-candidate-assist")[0]["exit_code"] == mh.RC_CONFIG


def test_candidate_assist_is_a_command_with_its_own_time_limit(monkeypatch, tmp_path):
    assert mh.TASK_TIMEOUT_S["gmia-candidate-assist"] == 1800
    assert "candidate-assist" in mh.COMMANDS
    seen = []
    monkeypatch.setattr(mh, "cmd_candidate_assist", lambda root, ch: seen.append(ch) or mh.RC_OK)
    monkeypatch.setenv("GMIA_MINI_ROOT", str(tmp_path / "m"))
    monkeypatch.setenv("GMIA_EC2", "u@h")
    monkeypatch.setenv("GMIA_SSH_KEY", str(tmp_path / "key"))
    assert mh.main(["candidate-assist"]) == mh.RC_OK and len(seen) == 1


def test_a_task_that_succeeds_without_its_output_reports_failure(mini):
    base, root, mroot, ch, plan = mini
    issue(root, base)
    rc = mh.run_task(mroot, ch, "gmia-fetcher-health", lambda code, out: ["-c", "pass"],
                     lambda code, out: None)
    assert rc == mh.RC_NO_OUTPUT
    assert _receipt(root, "gmia-fetcher-health")[0]["exit_code"] == mh.RC_NO_OUTPUT


# ------------------------------------------------------------------ launchd templates (T8)

# TASKBOOK §4.3, in BJT: (weekday Mon=0 or None for daily, hour, minute)
BJT_SLOTS = {"com.gmia.nightly-test": (None, 3, 30), "com.gmia.fetch": (None, 3, 45),
             "com.gmia.fetcher-health": (None, 4, 30), "com.gmia.content-audit": (6, 6, 5),
             "com.gmia.ab-gate": (0, 7, 20),
             "com.gmia.candidate-assist": (None, 5, 10)}     # DISCOVERY-FALLBACK §4.1③


@pytest.mark.parametrize("label", sorted(BJT_SLOTS))
def test_launchd_times_are_the_taskbooks_in_vancouver_time(label):
    import plistlib
    from datetime import datetime as dt
    from zoneinfo import ZoneInfo
    pl = plistlib.loads((REPO / "mini" / "launchd" / f"{label}.plist.in").read_bytes())
    when = pl["StartCalendarInterval"]
    # a Vancouver week after the 2026-11-01 switch to UTC-7 all year: 2026-12-20 is a Sunday
    day = 20 + (when["Weekday"] if "Weekday" in when else 1)
    local = dt(2026, 12, day, when["Hour"], when["Minute"], tzinfo=ZoneInfo("America/Vancouver"))
    bjt = local.astimezone(ZoneInfo("Asia/Shanghai"))
    wd, h, m = BJT_SLOTS[label]
    assert (bjt.hour, bjt.minute) == (h, m)
    if wd is not None:
        assert bjt.weekday() == wd
    env = pl["EnvironmentVariables"]
    assert env["GMIA_COMPLIANT"] == "1" and env["GMIA_HEADFUL"] == "1" and env["GMIA_RUN_ENV"] == "mini"
    assert pl["LimitLoadToSessionType"] == "Aqua"


# ------------------------------------------------------------------ re-sending

class DownChannel(LocalChannel):
    """EC2 unreachable: ssh exits 255 with no answer."""

    def call(self, command, data=b"", timeout=0):
        self.calls.append(command)
        return 255, b""


def test_a_batch_is_re_sent_until_ec2_decides_it(mini, monkeypatch):
    """No give-up: unreachable nights and 'waiting' answers alike (contract §4, r1-09)."""
    base, root, mroot, ch, plan = mini
    sid = issue(root, base)
    mh.cmd_fetch(mroot, ch)
    bid = f"B-{sid}-main-01"
    down = DownChannel(root, base)
    for _ in range(10):
        assert mh.push_all(down, mroot) is False
    days = iter(f"202612{d:02d}" for d in range(21, 40))
    monkeypatch.setattr(hc, "business_date", lambda now=None: next(days))
    for _ in range(10):                          # EC2 answers "OK, waiting" and never imports
        mh.push_all(ch, mroot)
    assert (mroot / "outbox" / bid).is_dir()
    hi.run_import(root, base_dir=base, today=sid[1:9])
    mh.push_all(ch, mroot)
    assert not (mroot / "outbox" / bid).exists()


def test_tonights_batch_goes_before_the_backlog(mini):
    base, root, mroot, ch, plan = mini
    sid1 = issue(root, base, day="20261221")
    mh.cmd_fetch(mroot, ch)
    sid2 = issue(root, base, day="20261222")
    mh.cmd_fetch(mroot, ch)
    puts = [c for c in ch.calls if c.startswith("batch-put")]
    assert puts[-2:] == [f"batch-put B-{sid2}-main-01", f"batch-put B-{sid1}-main-01"]


def test_a_torn_ledger_line_does_not_sink_the_batch(mini):
    base, root, mroot, ch, plan = mini
    sid = issue(root, base)
    _plan(plan, fail=[A])
    real = mh.side_files

    def torn(code, validated):
        with open(code / "logs" / "content-failures.jsonl", "a") as f:
            f.write('{"id": "half')                 # the power went mid-append
        return real(code, validated)
    import unittest.mock
    with unittest.mock.patch.object(mh, "side_files", torn):
        mh.cmd_fetch(mroot, ch)
    batch = hi.load_batch(root / "inbox" / "incoming" / f"B-{sid}-main-01")
    lines = (batch.path / "side" / "content-failures.jsonl").read_text().splitlines()
    assert lines == [json.dumps({"id": A})]


def test_a_browser_left_behind_by_a_finished_stage_is_killed(mini):
    """Reparented away from the stage's tree, found by the stage's TMPDIR (r2-02)."""
    base, root, mroot, ch, plan = mini
    issue(root, base)
    _plan(plan, ok=[A], orphan=True)
    mh.cmd_fetch(mroot, ch)
    pid = int(Path(str(plan) + ".child").read_text())
    for _ in range(50):
        if not mh._alive(pid):
            break
        time.sleep(0.1)
    with contextlib.suppress(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)
    assert not mh._alive(pid) or _zombie(pid)


def _zombie(pid):
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
    return out.strip().startswith("Z") or not out.strip()


def test_ec2s_msci_pause_is_inherited(mini, tmp_path):
    base, root, mroot, ch, plan = mini
    sid = issue(root, base)
    later = {"since": "2026-12-20T00:00:00+00:00", "until": "2099-01-01T00:00:00+00:00",
             "reason": "EC2's form failed"}
    add_to_snapshot(root, sid, "msci-form-pause.json", json.dumps(later).encode())
    mh.cmd_fetch(mroot, ch)
    local = tmp_path / "msci" / "msci-form-pause.json"
    assert json.loads(local.read_text())["until"] == later["until"]


def test_an_unreadable_ec2_msci_pause_is_a_pause(mini, tmp_path):
    base, root, mroot, ch, plan = mini
    sid = issue(root, base)
    add_to_snapshot(root, sid, "msci-form-pause.json", b"{torn")
    mh.cmd_fetch(mroot, ch)
    local = json.loads((tmp_path / "msci" / "msci-form-pause.json").read_text())
    assert datetime.fromisoformat(local["until"]) > datetime.now(timezone.utc)


def test_an_explicit_no_form_survives_a_live_snapshot(monkeypatch, tmp_path):
    monkeypatch.setenv("GMIA_MSCI_FORM", "0")
    assert mh.stage_env(tmp_path, "live")["GMIA_MSCI_FORM"] == "0"
    monkeypatch.delenv("GMIA_MSCI_FORM")
    assert mh.stage_env(tmp_path, "live")["GMIA_MSCI_FORM"] == "1"
    assert mh.stage_env(tmp_path, "shadow")["GMIA_MSCI_FORM"] == "0"


class SlowChannel:
    """Every batch-put takes 200 s of a fake clock and is refused."""

    def __init__(self, clock):
        self.clock, self.puts = clock, []

    def call(self, command, data=b"", timeout=0):
        if command.startswith("batch-put"):
            self.puts.append((command.split()[1], timeout))
            self.clock[0] += min(200, timeout)          # a stalled upload ends at its timeout
            return 1, b"REFUSED busy\n"
        return 0, b""


def test_the_backlog_takes_turns_within_its_budget(tmp_path, monkeypatch):
    """No old batch starves (r2-03); no push overruns the budget (r2-04)."""
    clock = [1000.0]
    monkeypatch.setattr(mh.time, "monotonic", lambda: clock[0])
    ticks = iter(range(10**6))
    monkeypatch.setattr(mh.time, "time", lambda: 1e9 + next(ticks))
    root = tmp_path / "mini"
    names = [f"B-S2026122{d}-01-main-01" for d in (1, 2, 3, 4)]
    for n in names:
        (root / "outbox" / n).mkdir(parents=True)
    ch = SlowChannel(clock)
    tried = set()
    for _ in range(3):
        ch.puts.clear()
        mh.push_batches(ch, root)
        assert ch.puts[0][0] == names[-1]                    # tonight's first
        backlog_from = clock[0] - sum(min(200, t) for _, t in ch.puts[1:])
        assert clock[0] - backlog_from <= mh.BACKLOG_BUDGET_S
        tried.update(n for n, _ in ch.puts[1:])
    assert tried == set(names[:-1])


def test_a_failed_accept_sends_no_old_baseline(mini, monkeypatch):
    """review r2-06"""
    base, root, mroot, ch, plan = mini
    sid = issue(root, base)
    (root / "outbox" / "snapshots" / sid).chmod(0o755)
    (root / "outbox" / "snapshots" / sid / "audit-baseline").mkdir(exist_ok=True)
    add_to_snapshot(root, sid, f"audit-baseline/{B}.txt", b"old baseline")
    monkeypatch.setenv("STUB_ACCEPT_FAILS", "1")
    mh.cmd_content_audit(mroot, ch, accept=[B])
    rec, d = _receipt(root, "gmia-content-audit")
    assert rec["exit_code"] != mh.RC_OK
    assert not (d / "baseline" / f"{B}.txt").exists()


def test_an_expired_ec2_pause_never_overwrites_a_claim(tmp_path):
    """review r3-01"""
    snap, msci = tmp_path / "snap", tmp_path / "msci"
    snap.mkdir(); msci.mkdir()
    (snap / "msci-form-pause.json").write_text(json.dumps({"until": "2020-01-01T00:00:00+00:00"}))
    claim = json.dumps({"until": "2099-01-01T00:00:00+00:00", "reason": "form submission in progress"})
    (msci / "msci-form-pause.json").write_text(claim)
    env = {"GMIA_MSCI_DIR": str(msci), "GMIA_MSCI_FORM": "1"}
    mh.inherit_msci_pause(snap, env)
    assert (msci / "msci-form-pause.json").read_text() == claim
    (msci / "msci-form-pause.json").unlink()      # read as absent, then claimed by another task:
    mh.inherit_msci_pause(snap, env)              # an expired marker is never written at all
    assert not (msci / "msci-form-pause.json").exists()


def test_a_pause_that_cannot_be_applied_means_no_form_not_no_run(tmp_path):
    """review r3-02: a naive time, an unwritable directory"""
    snap = tmp_path / "snap"
    snap.mkdir()
    (snap / "msci-form-pause.json").write_text(json.dumps({"until": "2099-01-01T00:00:00"}))
    msci = tmp_path / "msci"
    msci.mkdir()
    (msci / "msci-form-pause.json").write_text(json.dumps({"until": "2098-01-01T00:00:00+00:00"}))
    env = {"GMIA_MSCI_DIR": str(msci), "GMIA_MSCI_FORM": "1"}
    mh.inherit_msci_pause(snap, env)                       # naive vs aware: no TypeError
    assert "2099" in (msci / "msci-form-pause.json").read_text()
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        env = {"GMIA_MSCI_DIR": str(ro / "msci"), "GMIA_MSCI_FORM": "1"}
        mh.inherit_msci_pause(snap, env)
        assert env["GMIA_MSCI_FORM"] == "0"
    finally:
        ro.chmod(0o700)


def test_tonights_batch_and_receipts_go_before_a_bounded_backlog(tmp_path, monkeypatch):
    """review r3-03: one shared budget for every older batch, receipts first"""
    clock = [1000.0]
    monkeypatch.setattr(mh.time, "monotonic", lambda: clock[0])
    root = tmp_path / "mini"
    names = [f"B-S2026122{d}-01-main-01" for d in (1, 2, 3, 4)]
    for n in names:
        (root / "outbox" / n).mkdir(parents=True)
    ch = SlowChannel(clock)
    calls = []
    real = ch.call
    ch.call = lambda c, data=b"", timeout=0: (calls.append(c), real(c, data, timeout))[1]
    monkeypatch.setattr(mh, "push_reports", lambda ch_, root_: calls.append("reports") or True)
    mh.push_all(ch, root, first=root / "outbox" / names[-1])
    puts = [c for c in calls if c.startswith("batch-put") or c == "reports"]
    assert puts[0] == f"batch-put {names[-1]}" and puts[1] == "reports"
    backlog = [t for n, t in ch.puts[1:]]
    assert sum(min(200, t) for t in backlog) <= mh.BACKLOG_BUDGET_S


def test_accept_takes_article_ids_only(mini, tmp_path):
    """review r3-04"""
    base, root, mroot, ch, plan = mini
    issue(root, base)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    assert mh.cmd_content_audit(mroot, ch, accept=[str(tmp_path / "victim")]) == mh.RC_CONFIG
    assert mh.cmd_content_audit(mroot, ch, accept=["../../victim"]) == mh.RC_CONFIG
    assert victim.read_text() == "keep"


class NoReportChannel(LocalChannel):
    """EC2 answers everything but the receipt upload fails (ssh dropped)."""

    def call(self, command, data=b"", timeout=0):
        if command.startswith("report-put"):
            self.calls.append(command)
            return 255, b""
        return super().call(command, data, timeout)


def test_a_receipt_that_does_not_reach_ec2_makes_the_job_exit_non_zero(mini):
    """The jobs board reads launchd's exit code only (MBP-JOBS 12-20)."""
    base, root, mroot, ch, plan = mini
    issue(root, base)
    add_to_snapshot(root, sorted((root / "outbox" / "snapshots").iterdir())[-1].name,
                    "fund_candidates.json", b'{"candidates": []}')
    rc = mh.cmd_health(mroot, NoReportChannel(root, base))
    assert rc == mh.RC_PUSH != 0


def test_no_other_log_carries_a_job_labels_last_part(mini):
    """The jobs board counts every file in the launchd log folder whose name
    contains the label's last part as that job's run (MBP-JOBS 12-20)."""
    base, root, mroot, ch, plan = mini
    issue(root, base)
    add_to_snapshot(root, sorted((root / "outbox" / "snapshots").iterdir())[-1].name,
                    "fund_candidates.json", b'{"candidates": []}')
    mh.cmd_health(mroot, ch)
    mh.cmd_nightly_test(mroot, ch)
    import re
    labels, logs = {}, {}
    for t in sorted((Path(mh.__file__).parent / "mini" / "launchd").glob("*.plist.in")):
        text = t.read_text()
        label = re.search(r"<key>Label</key>\s*<string>com\.gmia\.([^<]+)</string>", text).group(1)
        labels[label] = Path(re.search(r"<key>StandardOutPath</key>\s*<string>([^<]+)</string>",
                                       text).group(1)).name
    names = set(logs) | set(labels.values()) | {p.name for p in (mroot / "logs").iterdir() if p.is_file()}
    for label, own in labels.items():
        theirs = [n for n in names if label in n and n != own
                  and not (label == "fetch" and n.startswith("gmia-fetch-"))]
        assert not theirs, (label, theirs)


# ------------------------------------------------- reason line (user 12-21)

def test_the_reason_comes_from_the_lines_that_say_what_failed(tmp_path):
    """The jobs board shows `reason: ...` under a red job (jobs-board PR #21)."""
    log = tmp_path / "ab.log"
    log.write_text("=== compare (2026-12-21T07:20:07+08:00)\n"
                   "  · fulcrum no hand-written counterpart\n"
                   "  … cambridge-associates: error, re-running once\n"
                   "  ✓ ark-invest hand-written 10 / template 10\n"
                   "  ✗ cambridge-associates HTTPError: 403 Client Error: Forbidden for url: "
                   "https://www.cambridgeassociates.com/insights/?a=1\n"
                   "  ✓ wellington hand-written 10 / template 10\n", encoding="utf-8")
    assert mh.reason_from_log(log).startswith("✗ cambridge-associates HTTPError: 403")
    tests = tmp_path / "t.log"
    tests.write_text("x.F.\nE       AssertionError: boom\n"
                     "FAILED tests/test_x.py::test_y - AssertionError: boom\n"
                     "1 failed, 8 passed in 3.1s\n", encoding="utf-8")
    assert mh.reason_from_log(tests) == ("FAILED tests/test_x.py::test_y - AssertionError: boom; "
                                         "1 failed, 8 passed in 3.1s")
    stamped = tmp_path / "f.log"
    stamped.write_text("2026-12-20 12:45:35,174 [ERROR] Failed to fetch x: 403\n", encoding="utf-8")
    assert mh.reason_from_log(stamped) == "Failed to fetch x: 403"
    assert mh.reason_from_log(tmp_path / "missing.log") == ""


def test_the_reason_line_is_short_and_has_no_query_strings():
    mh._REASONS.clear()
    mh.note_reason("✗ x 403 for url: https://a.example/p?token=abc def")
    assert mh.reason_line(1) == "✗ x 403 for url: a.example def"
    mh.note_reason("y" * 300)
    assert len(mh.reason_line(1)) <= mh.REASON_MAX
    mh._REASONS.clear()
    assert mh.reason_line(4) == "exit 4, no cause recorded"


def test_a_failed_fetch_names_the_stage(mini):
    base, root, mroot, ch, plan = mini
    issue(root, base, day="20261221")
    _plan(plan, new=[_new_row()], ok=[A], stage2_rc=1)
    mh._REASONS.clear()
    assert mh.cmd_fetch(mroot, ch) == mh.RC_STAGE
    assert mh.reason_line(mh.RC_STAGE).startswith("stage2 exit 1")


def test_main_writes_the_reason_after_the_exit(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("GMIA_MINI_ROOT", str(tmp_path / "m"))
    monkeypatch.delenv("GMIA_EC2", raising=False)
    monkeypatch.delenv("GMIA_SSH_KEY", raising=False)
    assert mh.main(["push"]) == mh.RC_CONFIG
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert last.endswith("reason: GMIA_EC2 and GMIA_SSH_KEY must be set")
