"""P2a T4：--resolve-live、--clear-orphans-live 与自动结案（G-14、L-21、L-22、L-33、L-35、L-36 的 resolve 部分）。"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import live_publish as lp  # noqa: E402
from live_fx import HEALTH, MAIN, World  # noqa: E402

CHILD = ("import sys, json; sys.path.insert(0, %r); import live_publish as lp; "
         "kw = json.loads(sys.argv[2]); r = getattr(lp, sys.argv[1])(**kw); sys.exit(r.rc)") % str(REPO)


def child(w: World, fn: str, kw: dict, **env) -> int:
    p = subprocess.run([sys.executable, "-c", CHILD, fn, json.dumps(kw)], env={**w.env, **env},
                       capture_output=True, timeout=120)
    return p.returncode


def pub(w: World, body: bytes = b"<html>NEW</html>", page: str = MAIN, **env) -> lp.LiveResult:
    return lp.publish_page(page, body, wait_s=5, source_sha=None, note=None, env={**w.env, **env})


def res(w: World, *, run: str | None = None, mismatch: bool = False, action: str = "accept",
        backup: str | None = None, ticket: str | None = None, consent: str | None = "ok", page: str = MAIN,
        **env) -> lp.LiveResult:
    return lp.resolve_page(page, run_arg=run, mismatch=mismatch, action=action, backup_id=backup,
                           ticket_id=ticket, consent=consent, wait_s=5, env={**w.env, **env})


def kw_res(run=None, mismatch=False, action="accept", backup=None, ticket=None, consent="ok", page=MAIN) -> dict:
    return {"page": page, "run_arg": run, "mismatch": mismatch, "action": action, "backup_id": backup,
            "ticket_id": ticket, "consent": consent, "wait_s": 5}


@pytest.fixture
def w(tmp_path):
    w = World(tmp_path)
    for p in (MAIN, HEALTH):
        assert lp.baseline_page(p, allow_absent=False, consent="t", wait_s=5, env=w.env).rc == 0
    return w


def runs_log(w: World, rid: str) -> dict:
    return json.loads((w.sd(MAIN) / "runs" / f"{rid}.json").read_text())


def ident(w: World, backup: str) -> str:
    import hashlib
    return f"{backup}:{hashlib.sha256((w.sd(MAIN) / 'backup' / backup / 'SHA256SUMS').read_bytes()).hexdigest()}"


# ---------------------------------------------------------------- 两种入口

def test_resolve_run_restore_after_readback_failure(w):
    old = w.c_bytes(MAIN)
    r = pub(w, GMIA_LIVE_TEST_FAULT="readback:5")
    assert r.rc == 6
    # 同次恢复已把 C 恢复成旧版；处置：恢复到本次备份（＝旧版）
    out = res(w, run=r.run_id, action="restore", backup=r.run_id)
    assert out.rc == 0
    assert w.c_bytes(MAIN) == old
    assert not (w.sd(MAIN) / "STOP").exists()
    assert runs_log(w, r.run_id)["phase"] == "resolved"
    rec = w.records(MAIN)[-1]
    assert rec["result"] == "restored" and rec["resolve_id"] == out.run_id and rec["run_id"] == r.run_id
    assert rec["backup_dir"] == r.run_id and set(rec) == lp.RECORD_KEYS
    assert json.loads((w.sd(MAIN) / "resolve" / f"{out.run_id}.json").read_text())["phase"] == "done"
    assert w.judge(MAIN).verdict == "ok"
    assert pub(w).rc == 0


def test_resolve_run_accept_after_kill_with_new_pair(w):
    code = ("import sys; sys.path.insert(0, %r); import live_publish as lp; "
            "lp.publish_page(%r, b'<html>K</html>', wait_s=5, source_sha=None, note=None)") % (str(REPO), MAIN)
    p = subprocess.run([sys.executable, "-c", code], env={**w.env, "GMIA_LIVE_TEST_KILL_AT": "after_html_replace"})
    assert p.returncode == -signal.SIGKILL
    rid = [n[:-5] for n in os.listdir(w.sd(MAIN) / "runs") if n.endswith(".json")
           and runs_log(w, n[:-5])["phase"] != "done"][0]
    assert pub(w).rc == 6
    assert res(w, run=rid, action="accept").rc == 0
    assert w.records(MAIN)[-1]["result"] == "accepted"
    assert w.c_bytes(MAIN)[0] == b"<html>K</html>"
    assert pub(w).rc == 0


def test_resolve_mismatch_accept_and_accept_absent(w):
    w.put_c(MAIN, b"<html>written by old code</html>")
    assert pub(w).rc == 6
    assert res(w, mismatch=True, action="accept").rc == 0
    assert w.judge(MAIN).verdict == "ok"
    w.put_c(MAIN, None, None)
    assert pub(w).rc == 6
    assert res(w, mismatch=True, action="accept").rc == 2                  # accept 要求成对
    assert res(w, mismatch=True, action="accept-absent").rc == 0
    assert w.records(MAIN)[-1]["result"] == "absent"
    assert w.judge(MAIN).verdict == "expected_empty"


def test_resolve_mismatch_when_c_matches_refuses(w):
    assert res(w, mismatch=True, action="accept").rc == 2


def test_resolve_needs_consent_or_ticket(w):
    w.put_c(MAIN, b"drift")
    assert res(w, mismatch=True, consent=None).rc == 2
    assert res(w, mismatch=True, consent="  ").rc == 2


@pytest.mark.parametrize("kw", [dict(run=None, mismatch=False), dict(run="x", mismatch=False),
                                dict(mismatch=True, action="restore"), dict(mismatch=True, action="nuke"),
                                dict(mismatch=True, action="accept", backup="b")])
def test_resolve_argument_errors_refuse(w, kw):
    assert res(w, **kw).rc == 2


def test_resolve_tail_partial_line_saved_truncated_one_record(w):
    """L-21：残行 → 发布 6；resolve 先把残行副本存进处置日志，再截断，只补一行记录。"""
    r = pub(w, b"<html>P</html>", GMIA_LIVE_TEST_FAULT="record_append:5")
    assert r.rc == 7
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write(b'{"v":1,"half')
    assert pub(w).rc == 6
    out = res(w, run=r.run_id, action="accept")
    assert out.rc == 0
    rlog = json.loads((w.sd(MAIN) / "resolve" / f"{out.run_id}.json").read_text())
    assert bytes.fromhex(rlog["tail_copy_hex"]) == b'{"v":1,"half'
    raw = (w.sd(MAIN) / "records.jsonl").read_bytes()
    assert raw.endswith(b"\n") and b"half" not in raw
    assert sum(1 for x in w.records(MAIN) if x.get("resolve_id") == out.run_id) == 1
    assert pub(w).rc == 0


# ---------------------------------------------------------------- L-22、L-33、L-35：每一步被杀再重跑

@pytest.mark.parametrize("point", ["resolve_after_intent", "resolve_after_truncate", "resolve_after_act",
                                   "resolve_after_record", "resolve_after_stop"])
def test_resolve_killed_at_each_step_converges(w, point):
    r = pub(w, GMIA_LIVE_TEST_FAULT="readback:5")
    assert r.rc == 6
    assert child(w, "resolve_page", kw_res(run=r.run_id, action="restore", backup=r.run_id),
                 GMIA_LIVE_TEST_KILL_AT=point) == -signal.SIGKILL
    assert pub(w).rc == 6                                   # 未完成的 RID 挡住普通发布（L-33）
    assert res(w, run=r.run_id, action="accept").rc == 2    # 续跑必须同样的动作与备份
    out = res(w, run=r.run_id, action="restore", backup=r.run_id)
    assert out.rc == 0
    rids = [x["resolve_id"] for x in w.records(MAIN) if x.get("resolve_id")]
    assert len(rids) == 1 and rids[0] == out.run_id         # 不重复记录行
    assert w.judge(MAIN).verdict == "ok"
    assert pub(w).rc == 0


def test_resolve_rerun_with_record_line_tampered_stops(w):
    r = pub(w, GMIA_LIVE_TEST_FAULT="readback:5")
    assert child(w, "resolve_page", kw_res(run=r.run_id, action="restore", backup=r.run_id),
                 GMIA_LIVE_TEST_KILL_AT="resolve_after_record") == -signal.SIGKILL
    p = w.sd(MAIN) / "records.jsonl"
    lines = p.read_bytes().splitlines(keepends=True)
    rec = json.loads(lines[-1])
    rec["bytes"] = 1
    lines[-1] = (json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n").encode()
    p.write_bytes(b"".join(lines))
    assert res(w, run=r.run_id, action="restore", backup=r.run_id).rc == 6


def test_resolved_run_cannot_be_resolved_again(w):
    r = pub(w, GMIA_LIVE_TEST_FAULT="readback:5")
    assert res(w, run=r.run_id, action="restore", backup=r.run_id).rc == 0
    assert res(w, run=r.run_id, action="restore", backup=r.run_id).rc == 2


# ---------------------------------------------------------------- 票下的处置（L-36 resolve 部分）

def _rollback_ticket(w: World, r, **extra) -> str:
    approved = [{"page": MAIN, "action": "restore", "backup": ident(w, r.run_id)}]
    return w.write_ticket("preserved", kind="rollback", approved_resolves=approved, **extra)


def test_resolve_under_drained_ticket_refuses(w):
    r = pub(w, GMIA_LIVE_TEST_FAULT="readback:5")
    tid = w.write_ticket("drained")
    assert res(w, run=r.run_id, action="restore", backup=r.run_id).rc == 2
    assert res(w, run=r.run_id, action="restore", backup=r.run_id, ticket=tid).rc == 2


def test_resolve_under_preserved_rollback_with_approval(w):
    r = pub(w, GMIA_LIVE_TEST_FAULT="readback:5")
    tid = _rollback_ticket(w, r)
    assert res(w, run=r.run_id, action="restore", backup=r.run_id, consent=None).rc == 2   # 没带 --ticket
    assert res(w, run=r.run_id, action="accept", ticket=tid, consent=None).rc == 2         # 不在获批清单
    assert res(w, run=r.run_id, action="restore", backup=r.run_id, ticket=tid, consent=None).rc == 0


def test_resolve_after_disposal_closed_refuses(w):
    r = pub(w, GMIA_LIVE_TEST_FAULT="readback:5")
    tid = _rollback_ticket(w, r, disposal_closed=True)
    assert res(w, run=r.run_id, action="restore", backup=r.run_id, ticket=tid, consent=None).rc == 2


def test_ticket_named_but_page_not_covered_refuses(w):
    r = pub(w, GMIA_LIVE_TEST_FAULT="readback:5")
    assert res(w, run=r.run_id, action="restore", backup=r.run_id, ticket="rollback-x").rc == 2


# ---------------------------------------------------------------- clear-orphans

def _orphan(w: World) -> None:
    code = ("import sys; sys.path.insert(0, %r); import live_publish as lp; "
            "lp.publish_page(%r, b'<html>O</html>', wait_s=5, source_sha=None, note=None)") % (str(REPO), MAIN)
    p = subprocess.run([sys.executable, "-c", code], env={**w.env, "GMIA_LIVE_TEST_KILL_AT": "before_intent_rename"})
    assert p.returncode == -signal.SIGKILL
    assert [n for n in os.listdir(w.sd(MAIN) / "runs") if n.startswith(".") and n.endswith(".tmp")]


def co(w: World, ticket=None, consent="ok") -> lp.LiveResult:
    return lp.clear_orphans_page(MAIN, ticket_id=ticket, consent=consent, wait_s=5, env=w.env)


def test_clear_orphans_removes_intent_tmp_and_c_temps(w):
    _orphan(w)
    assert w.judge(MAIN).verdict == "pending"
    assert co(w, consent=None).rc == 2
    r = co(w)
    assert r.rc == 0 and r.info["cleared"]
    assert not [n for n in os.listdir(w.c) if n.startswith(".")]
    assert w.judge(MAIN).verdict == "ok"


def test_clear_orphans_refuses_when_c_changed_or_stop(w):
    _orphan(w)
    w.put_c(MAIN, b"changed")
    assert co(w).rc == 2
    (w.sd(MAIN) / "STOP").write_text("x")
    assert co(w).rc == 2


def test_clear_orphans_under_preserved_rollback(w):
    _orphan(w)
    tid = w.write_ticket("preserved", kind="rollback", approved_resolves=[])
    assert co(w, ticket=tid, consent=None).rc == 0
    tid2 = w.write_ticket("drained", kind="rollback", pages=(HEALTH,))
    assert lp.clear_orphans_page(HEALTH, ticket_id=tid2, consent=None, wait_s=5, env=w.env).rc == 2


def test_close_disposal_style_scan_sees_clean_state_after_clear(w):
    import importlib
    tickets = importlib.import_module("tickets")
    _orphan(w)
    assert tickets.unfinished_runs(w.roots, MAIN)
    assert co(w).rc == 0
    assert tickets.unfinished_runs(w.roots, MAIN) == []
