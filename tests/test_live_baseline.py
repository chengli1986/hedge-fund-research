"""P2a T4：--baseline-live（G-14、L-24、L-28 对应）与两个入口的管理参数。"""
from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import live_publish as lp  # noqa: E402
from live_fx import HEALTH, MAIN, World  # noqa: E402


def bl(w: World, page: str = MAIN, consent: str | None = "ok", allow_absent: bool = False, **env):
    return lp.baseline_page(page, allow_absent=allow_absent, consent=consent, wait_s=5, env={**w.env, **env})


def test_baseline_under_ticket_without_consent(tmp_path):
    w = World(tmp_path)
    tid = w.write_ticket("registry_landed")
    r = bl(w, consent=None)
    assert r.rc == 0 and r.info["result"] == "baseline"
    rec = w.records(MAIN)[-1]
    assert rec["note"] == f"ticket {tid}" and rec["result"] == "baseline"
    assert set(rec) == lp.RECORD_KEYS | {"note", "baseline_dir"}
    assert rec["source_repo"] is None and rec["source_sha"] is None and rec["backup_dir"] is None
    hd = Path(rec["baseline_dir"])
    assert hd.parent == w.sd(MAIN) / "handover" and hd.name == rec["run_id"]
    body, gz = w.c_bytes(MAIN)
    assert (hd / "C" / MAIN).read_bytes() == body and (hd / "C" / (MAIN + ".gz")).read_bytes() == gz
    sums = (hd / "SHA256SUMS").read_text().splitlines()
    assert sums[0].endswith(f"  C/{MAIN}") and sums[1].endswith(f"  C/{MAIN}.gz")
    assert w.c_bytes(MAIN) == (body, gz)                         # baseline 不写 C


def test_baseline_without_ticket_needs_consent(tmp_path):
    w = World(tmp_path)
    assert bl(w, consent=None).rc == 2
    assert bl(w, consent=" ").rc == 2
    r = bl(w, consent="用户 12-04 当面同意")
    assert r.rc == 0
    assert w.records(MAIN)[-1]["note"] == "consent: 用户 12-04 当面同意"
    (w.sd(MAIN) / "records.jsonl").read_bytes().decode("ascii")      # 非 ASCII 被转义


def test_baseline_refuses_on_legacy_registry(tmp_path):
    w = World(tmp_path, registry="legacy")
    assert bl(w).rc == 2
    assert not Path(w.roots.gmia_state).joinpath(MAIN).exists()


@pytest.mark.parametrize("setup", ["stop", "run", "resolve"])
def test_baseline_refuses_with_pending_state(tmp_path, setup):
    w = World(tmp_path)
    assert bl(w).rc == 0
    sd = w.sd(MAIN)
    if setup == "stop":
        (sd / "STOP").write_text("x")
    elif setup == "run":
        (sd / "runs" / "20261203T000000Z-1-aaaaaa.json").write_text(json.dumps({"phase": "intent"}))
    else:
        (sd / "resolve" / "R20261203T000000Z-1-aaaaaa.json").write_text(json.dumps({"phase": "acted"}))
    assert bl(w).rc == 6


@pytest.mark.parametrize("c", ["gz_mismatch", "only_body", "only_gz", "gz_corrupt"])
def test_baseline_refuses_unpaired_c(tmp_path, c):
    w = World(tmp_path)
    if c == "gz_mismatch":
        w.put_c(MAIN, b"a", gzip.compress(b"b", mtime=0))
    elif c == "only_body":
        w.put_c(MAIN, b"a", None)
    elif c == "only_gz":
        w.put_c(MAIN, None, gzip.compress(b"a", mtime=0))
    else:
        w.put_c(MAIN, b"a", b"not gzip")
    assert bl(w).rc == 6


def test_baseline_absent_needs_allow_absent(tmp_path):
    w = World(tmp_path, c_body={MAIN: None})
    assert bl(w).rc == 6
    r = bl(w, allow_absent=True)
    assert r.rc == 0 and r.info["result"] == "absent"
    rec = w.records(MAIN)[-1]
    assert rec["result"] == "absent" and rec["html_sha256"] is None and rec["gz_sha256"] is None
    assert (Path(rec["baseline_dir"]) / "SHA256SUMS").read_text() == f"absent  C/{MAIN}\nabsent  C/{MAIN}.gz\n"
    assert w.judge(MAIN).verdict == "expected_empty"


def test_state_dir_created_top_down_with_parent_fsync(tmp_path, monkeypatch):
    """L-28：首次建状态目录从上往下逐级建，每建一级 fsync 它的父目录，0700。"""
    w = World(tmp_path)
    events = []
    real_mkdir, real_fsync = os.mkdir, w.L.fs.fsync_dir
    monkeypatch.setattr(os, "mkdir", lambda p, *a, **k: (events.append(("mkdir", str(p))), real_mkdir(p, *a, **k))[1])
    monkeypatch.setattr(w.L.fs, "fsync_dir", lambda d: (events.append(("fsync", str(d))), real_fsync(d))[1])
    assert bl(w).rc == 0
    gs, sd = str(w.roots.gmia_state), str(w.sd(MAIN))
    made = [p for e, p in events if e == "mkdir"]
    assert made[:2] == [gs, sd]
    for i, (e, p) in enumerate(events):
        if e == "mkdir" and p.startswith(gs) and "/handover/" not in p:
            assert events[i + 1] == ("fsync", os.path.dirname(p)), (p, events[i + 1])
    for p in (gs, sd) + tuple(f"{sd}/{s}" for s in ("runs", "backup", "handover", "archive", "resolve")):
        assert os.stat(p).st_mode & 0o777 == 0o700


def test_second_baseline_after_publish_ok(tmp_path):
    w = World(tmp_path)
    assert bl(w).rc == 0
    assert lp.publish_page(MAIN, b"x", wait_s=5, source_sha=None, note=None, env=w.env).rc == 0
    assert bl(w).rc == 0
    assert w.records(MAIN)[-1]["html_sha256"] == w.records(MAIN)[-2]["html_sha256"]


# ---------------------------------------------------------------- 入口参数（publish.py、publish_health.py）

def _cli(w: World, script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(REPO / script), *args], env=w.env, capture_output=True,
                          text=True, cwd=tmp_cwd(w), timeout=120)


def tmp_cwd(w: World) -> str:
    return str(w.tr)


def test_publish_py_baseline_live_cli(tmp_path):
    w = World(tmp_path)
    r = _cli(w, "publish.py", "--baseline-live", "--consent", "cli test")
    assert r.returncode == 0, r.stderr
    assert "GMIA-LIVE" in r.stdout
    assert w.records(MAIN)[-1]["result"] == "baseline"
    assert not w.records(HEALTH)


def test_publish_health_baseline_live_cli(tmp_path):
    w = World(tmp_path)
    w.write_ticket("registry_landed")
    r = _cli(w, "scripts/publish_health.py", "--baseline-live")
    assert r.returncode == 0, r.stderr
    assert w.records(HEALTH)[-1]["result"] == "baseline"
    assert not w.records(MAIN)


def test_cli_admin_flags_are_exclusive_and_page_is_fixed(tmp_path):
    w = World(tmp_path)
    assert _cli(w, "publish.py", "--baseline-live", "--resolve-live").returncode == 2
    assert _cli(w, "publish.py", "--baseline-live", "--page", HEALTH).returncode == 2
    assert _cli(w, "scripts/publish_health.py", "--baseline-live", "--out", str(tmp_path)).returncode == 2
    assert _cli(w, "publish.py", "--baseline-live", "--mismatch", "--consent", "x").returncode == 2
    assert _cli(w, "publish.py", "--clear-orphans-live", "--allow-absent", "--consent", "x").returncode == 2


def test_cli_resolve_and_clear_orphans(tmp_path):
    w = World(tmp_path)
    assert _cli(w, "publish.py", "--baseline-live", "--consent", "x").returncode == 0
    w.put_c(MAIN, b"<html>drift</html>")
    r = _cli(w, "publish.py", "--resolve-live", "--mismatch", "--action", "accept", "--consent", "x")
    assert r.returncode == 0, r.stderr
    assert w.records(MAIN)[-1]["result"] == "accepted"
    r = _cli(w, "publish.py", "--clear-orphans-live", "--consent", "x")
    assert r.returncode == 0, r.stderr
    r = _cli(w, "scripts/publish_health.py", "--resolve-live", "--mismatch", "--action", "accept",
             "--consent", "x")
    assert r.returncode == 2                                   # 健康页没有状态目录（未做底稿）
