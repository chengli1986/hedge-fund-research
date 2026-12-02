"""Codex P2a 代码审核 r1 的修前红、修后绿用例（B1、M1–M4、M7、M9、D1、D4）。全部只写 tmp 测试根。"""
from __future__ import annotations

import gzip
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))
import live_publish as lp  # noqa: E402
import publish  # noqa: E402
from live_fx import HEALTH, MAIN, World  # noqa: E402

OLD = b"<html>main old</html>\n"


@pytest.fixture
def w(tmp_path):
    w = World(tmp_path / "w")
    for p in (MAIN, HEALTH):
        assert lp.baseline_page(p, allow_absent=False, consent="t", wait_s=5, env=w.env).rc == 0
    return w


def pub(w, body=b"<html>NEW</html>", page=MAIN, **env):
    return lp.publish_page(page, body, wait_s=3, source_sha=None, note=None, env={**w.env, **env})


def res(w, page=MAIN, **kw):
    a = dict(run_arg=None, mismatch=False, action="accept", backup_id=None, ticket_id=None, consent="ok", wait_s=3)
    a.update(kw)
    return lp.resolve_page(page, env=w.env, **a)


def bl(w, page=MAIN, consent="ok", **env):
    return lp.baseline_page(page, allow_absent=False, consent=consent, wait_s=3, env={**w.env, **env})


# ---------------------------------------------------------------- B1 预览不能写 C、A、状态目录

def test_b1_symlink_plus_dotdot_preview_cannot_reach_c(w, tmp_path):
    """父路径含符号链接再接 ..：abspath 折叠后在根外，实际解析却落在 C。"""
    (w.c / "sub").mkdir()
    out = tmp_path / "out"
    out.mkdir()
    os.symlink(w.c / "sub", out / "lnk")
    raw = str(out / "lnk") + "/../" + MAIN
    assert os.path.realpath(raw) == str(w.c / MAIN)
    r = publish.publish_live(raw, "<html>via dotdot</html>", env=w.env)
    assert r.rc == 2
    assert w.c_bytes(MAIN)[0] == OLD


def test_b1_publish_html_refuses_c_directly(w, monkeypatch):
    monkeypatch.setenv("PUBLISH_SH_TEST_ROOT", str(w.tr))
    with pytest.raises(Exception):
        publish.publish_html(w.c / MAIN, "<html>raw</html>")
    assert w.c_bytes(MAIN)[0] == OLD


@pytest.mark.parametrize("where", ["A", "gmia_state", "live_state"])
def test_b1_preview_into_a_or_state_refuses(w, where, monkeypatch):
    monkeypatch.setenv("PUBLISH_SH_TEST_ROOT", str(w.tr))
    d = {"A": Path(w.roots.registry_repo) / "pages", "gmia_state": Path(w.roots.gmia_state),
         "live_state": Path(w.roots.live_state)}[where]
    d.mkdir(parents=True, exist_ok=True)
    before = sorted(p.name for p in d.iterdir())
    r = publish.publish_live(d / "x.html", "<html>x</html>", env=w.env)
    assert r.rc == 2
    assert sorted(p.name for p in d.iterdir()) == before
    with pytest.raises(Exception):
        publish.publish_html(d / "y.html", "<html>y</html>")
    assert sorted(p.name for p in d.iterdir()) == before


def test_b1_dotdot_trick_with_ticket_and_busy_lock_still_refused(w, tmp_path):
    import fcntl
    w.write_ticket("open")
    fd = os.open(w.roots.gmia_lock, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        (w.c / "sub").mkdir()
        os.symlink(w.c / "sub", tmp_path / "lnk")
        r = publish.publish_live(str(tmp_path / "lnk") + "/../" + MAIN, "<html>z</html>", env=w.env)
        assert r.rc == 2
    finally:
        os.close(fd)
    assert w.c_bytes(MAIN)[0] == OLD


# ---------------------------------------------------------------- M7 漏写主开关

@pytest.mark.parametrize("argv", [["--action", "accept"], ["--mismatch"], ["--ticket", "x"], ["--allow-absent"],
                                  ["--consent", "x"], ["--run", "20261203T000000Z-1-aaaaaa"], ["--backup", "b"]])
def test_m7_stray_admin_args_refuse_before_generation(w, monkeypatch, argv):
    monkeypatch.setenv("PUBLISH_SH_TEST_ROOT", str(w.tr))
    monkeypatch.setattr(publish, "load_articles", lambda: (_ for _ in ()).throw(AssertionError("generated")))
    assert publish.main(argv) == 2
    assert w.c_bytes(MAIN)[0] == OLD and w.records(MAIN)[-1]["result"] == "baseline"
    import publish_health
    monkeypatch.setattr(publish_health, "load_inputs", lambda now: (_ for _ in ()).throw(AssertionError("gen")))
    assert publish_health.main(argv) == 2


def test_m7_admin_with_output_refuses(w, monkeypatch, tmp_path):
    monkeypatch.setenv("PUBLISH_SH_TEST_ROOT", str(w.tr))
    assert publish.main(["--baseline-live", "--consent", "x", "--output", str(tmp_path / "o.html")]) == 2


# ---------------------------------------------------------------- M1 底稿不能绕过处置

def test_m1_baseline_refuses_when_c_drifted_from_last_record(w):
    w.put_c(MAIN, b"<html>drift</html>")
    assert bl(w).rc == 6
    assert w.records(MAIN)[-1]["result"] == "baseline" and len(w.records(MAIN)) == 1
    assert pub(w).rc == 6


def test_m1_baseline_under_rollback_ticket_refuses_page_with_records(w):
    w.put_c(MAIN, b"<html>drift</html>")
    w.write_ticket("preserved", kind="rollback", approved_resolves=[])
    assert bl(w, consent=None).rc in (2, 6)
    assert w.records(MAIN)[-1]["html_sha256"] != __import__("hashlib").sha256(b"<html>drift</html>").hexdigest()


def test_m1_baseline_after_disposal_closed_refuses(tmp_path):
    w = World(tmp_path / "w")
    w.write_ticket("preserved", kind="rollback", approved_resolves=[], disposal_closed=True)
    assert bl(w, consent=None).rc == 2


def test_m1_baseline_refuses_when_existing_state_lost_records(w):
    os.unlink(w.sd(MAIN) / "records.jsonl")
    assert bl(w).rc == 2
    assert not (w.sd(MAIN) / "records.jsonl").exists()


def _preserve_like(w, page):
    """仿 tickets.preserve：handover/rollback-<UTC>/ 里放 C 两件＋SHA256SUMS，返回票里 preserved 的项。"""
    import hashlib
    sd = w.sd(page)
    d = sd / "handover" / "rollback-20261203T030000Z"
    os.makedirs(d / "C", mode=0o700)
    for x in (sd, sd / "handover", d, d / "C"):
        os.chmod(x, 0o700)
    lines = []
    for name in (page, page + ".gz"):
        b = (w.c / name).read_bytes()
        (d / "C" / name).write_bytes(b)
        lines.append(f"{hashlib.sha256(b).hexdigest()}  C/{name}\n")
    data = "".join(sorted(lines)).encode()
    (d / "SHA256SUMS").write_bytes(data)
    return {"dir": str(d), "sha256sums": hashlib.sha256(data).hexdigest()}


def test_m1_rollback_baseline_only_for_page_without_records_and_c_equal_preserved(tmp_path):
    w = World(tmp_path / "w")                                   # 两页都没做底稿
    pres = {MAIN: _preserve_like(w, MAIN), HEALTH: _preserve_like(w, HEALTH)}
    w.write_ticket("preserved", kind="rollback", approved_resolves=[], preserved=pres)
    w.put_c(HEALTH, b"<html>changed after preserve</html>")
    assert bl(w, HEALTH, consent=None).rc == 2                  # C ≠ 保全
    assert bl(w, MAIN, consent=None).rc == 0                    # 缺底稿且 C＝保全 → 允许


# ---------------------------------------------------------------- M2 残行

def test_m2_orphan_tail_with_c_unchanged_is_resolvable(w):
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write(b'{"v":1,"half')
    assert pub(w).rc == 6
    r = res(w, mismatch=True, action="accept")
    assert r.rc == 0, r
    assert pub(w).rc == 0


def test_m2_corrupt_last_line_with_newline_is_resolvable(w):
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write(b'{"v":1,"broken"\n')
    assert pub(w).rc == 6
    assert res(w, mismatch=True, action="accept").rc == 0
    assert pub(w).rc == 0
    raw = (w.sd(MAIN) / "records.jsonl").read_bytes()
    assert b'"broken"' not in raw


def test_m2_tail_changed_after_intent_is_not_truncated(w):
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write(b'{"v":1,"half')
    code = ("import sys, json; sys.path.insert(0, %r); import live_publish as lp; "
            "lp.resolve_page(%r, run_arg=None, mismatch=True, action='accept', backup_id=None, ticket_id=None, "
            "consent='ok', wait_s=3)") % (str(REPO), MAIN)
    p = subprocess.run([sys.executable, "-c", code], env={**w.env, "GMIA_LIVE_TEST_KILL_AT": "resolve_after_intent"})
    assert p.returncode == -signal.SIGKILL
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write(b'MORE')                                       # 意图之后尾部又变了
    assert res(w, mismatch=True, action="accept").rc == 6
    assert (w.sd(MAIN) / "records.jsonl").read_bytes().endswith(b'{"v":1,"halfMORE')


# ---------------------------------------------------------------- M3 续跑 RID 绑定

def test_m3_foreign_rid_in_pending_log_is_not_trusted(w):
    rp = w.sd(MAIN) / "resolve" / "R20261203T000000Z-1-aaaaaa.json"
    rp.write_text(json.dumps({"rid": "../../runs/evil", "page": MAIN, "phase": "intent", "action": "accept",
                              "backup": "-", "mode": "mismatch", "run_id": None}))
    w.put_c(MAIN, b"<html>drift</html>")
    r = res(w, mismatch=True, action="accept")
    assert r.rc == 6
    assert not (w.sd(MAIN) / "runs" / "evil.json").exists()
    assert not list((w.sd(MAIN)).rglob("*evil*"))


def test_m3_pending_log_for_other_page_is_not_trusted(w):
    rid = "R20261203T000000Z-1-aaaaaa"
    (w.sd(MAIN) / "resolve" / f"{rid}.json").write_text(json.dumps(
        {"rid": rid, "page": HEALTH, "phase": "intent", "action": "accept", "backup": "-", "mode": "mismatch",
         "run_id": None}))
    w.put_c(MAIN, b"<html>drift</html>")
    assert res(w, mismatch=True, action="accept").rc == 6


# ---------------------------------------------------------------- M4 resolve 动作后异常不能退 5

def test_m4_unexpected_error_after_restore_is_6(w, monkeypatch):
    r = pub(w, GMIA_LIVE_TEST_FAULT="readback:5")
    assert r.rc == 6
    real = lp.make_record

    def boom(*a, **k):
        if k.get("resolve_id"):
            raise ValueError("after restore")
        return real(*a, **k)
    monkeypatch.setattr(lp, "make_record", boom)
    out = res(w, run_arg=r.run_id, action="restore", backup_id=r.run_id)
    assert out.rc == 6


def test_m4_registry_read_failure_after_restore_is_not_5(w, monkeypatch):
    r = pub(w, GMIA_LIVE_TEST_FAULT="readback:5")
    calls = {"n": 0}
    real = w.L.ls.live_registry

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] >= 3:
            raise w.L.ls.RegistryError("登记此刻读不出")
        return real(*a, **k)
    monkeypatch.setattr(w.L.ls, "live_registry", flaky)
    out = res(w, run_arg=r.run_id, action="restore", backup_id=r.run_id)
    assert out.rc != 5


# ---------------------------------------------------------------- M9 STOP 与自动结案

def test_m9_dangling_stop_symlink_blocks(w):
    os.symlink("/nonexistent-gmia-stop-target", w.sd(MAIN) / "STOP")
    assert w.judge(MAIN).verdict in ("pending", "unverified")      # 读端也当作有问题
    assert pub(w).rc == 6
    assert w.c_bytes(MAIN)[0] == OLD


def test_m9_record_ok_with_null_digests_and_empty_c_is_not_auto_closed(w):
    rid = "20261203T000000Z-1-aaaaaa"
    reg = w.t
    (w.sd(MAIN) / "runs" / f"{rid}.json").write_text(json.dumps(
        {"v": 1, "run_id": rid, "page": MAIN, "phase": "record_ok", "registry_commit": reg,
         "new": {"html": None, "gz": None}}))
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write((json.dumps({"v": 1, "run_id": rid, "page": MAIN, "result": "done", "html_sha256": None,
                             "gz_sha256": None, "registry_commit": reg}) + "\n").encode())
    w.put_c(MAIN, None, None)
    assert pub(w).rc == 6
    assert json.loads((w.sd(MAIN) / "runs" / f"{rid}.json").read_text())["phase"] == "record_ok"


# ---------------------------------------------------------------- D1 健康页生成失败

def test_d1_health_generation_failure_is_not_1(w, monkeypatch):
    import publish_health
    monkeypatch.setenv("PUBLISH_SH_TEST_ROOT", str(w.tr))
    monkeypatch.setattr(publish_health, "load_inputs", lambda now: (_ for _ in ()).throw(AttributeError("bad")))
    rc = publish_health.main([])
    assert rc not in (0, 1)
    assert w.records(HEALTH)[-1]["result"] == "baseline"


# ---------------------------------------------------------------- D4 解压有界、临时件清理

def test_d4_gz_bomb_does_not_decompress_whole(tmp_path, monkeypatch):
    w = World(tmp_path / "fresh")                                # 没有底稿：直接走到成对检查
    bomb = gzip.compress(b"\0" * (64 << 20), mtime=0)
    w.put_c(MAIN, b"<html>small</html>", bomb)
    called = []
    real = gzip.decompress
    monkeypatch.setattr(gzip, "decompress", lambda b, *a, **k: called.append(len(b)) or real(b, *a, **k))
    assert bl(w).rc == 6
    assert not called


def test_d4_body_temp_left_by_kill_after_gz_is_cleaned_by_resolve(w):
    code = ("import sys; sys.path.insert(0, %r); import live_publish as lp; "
            "lp.publish_page(%r, b'<html>K</html>', wait_s=3, source_sha=None, note=None)") % (str(REPO), MAIN)
    p = subprocess.run([sys.executable, "-c", code], env={**w.env, "GMIA_LIVE_TEST_KILL_AT": "after_gz_replace"})
    assert p.returncode == -signal.SIGKILL
    assert [n for n in os.listdir(w.c) if n.startswith(".")]
    rid = [n[:-5] for n in os.listdir(w.sd(MAIN) / "runs") if n.endswith(".json")
           and json.loads((w.sd(MAIN) / "runs" / n).read_text())["phase"] != "done"][0]
    assert res(w, run_arg=rid, action="restore", backup_id=rid).rc == 0
    assert not [n for n in os.listdir(w.c) if n.startswith(".")]
