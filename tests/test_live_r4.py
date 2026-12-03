"""Codex P2a 代码 r4：截尾在同一 fd 上、零字节边界不截（MAJOR 2）、底稿意图的接替与换入前中断、普通底稿历史被清空
（MAJOR 3）、P0 快照读不全即失败（MAJOR 6）。全部只写 tmp 测试根。"""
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
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "tests"))
import live_publish as lp  # noqa: E402
from live_fx import HEALTH, MAIN, World  # noqa: E402
from test_live_r3b import _hb, _pending, _resolve_sub, res, rb, w  # noqa: E402,F401


# ---------------------------------------------------------------- MAJOR 2：零字节已写的边界

def test_r4_offset_persisted_zero_bytes_written_then_same_prefix_tail_is_kept(w):
    """起点已落盘、一个字节都还没写就被杀；之后记录末尾出现恰是预期行前缀的残行 → 证明不了是本次写的：退 6、不截。"""
    w.put_c(MAIN, b"<html>drift</html>")
    p = _resolve_sub(w, {"GMIA_LIVE_TEST_KILL_AT": "record_append"})
    assert p.wait(60) == -signal.SIGKILL
    log = _pending(w)[0]
    assert "append_offset" in log
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write(b"{")
    assert res(w, mismatch=True).rc == 6
    assert (w.sd(MAIN) / "records.jsonl").read_bytes().endswith(b"\n{")


def test_r4_own_short_write_is_undone_in_process_on_the_same_fd(w):
    """本进程的短写当场在同一 fd 上截回起点并 fsync（证明属于自己）；续跑看到的是干净起点 → 追加。"""
    w.put_c(MAIN, b"<html>drift</html>")
    size0 = (w.sd(MAIN) / "records.jsonl").stat().st_size
    assert res(w, mismatch=True, env={"GMIA_LIVE_TEST_FAULT": "record_short:5"}).rc == 7
    assert (w.sd(MAIN) / "records.jsonl").stat().st_size == size0
    assert res(w, mismatch=True).rc == 0
    assert len([r for r in w.records(MAIN) if r.get("resolve_id")]) == 1


def test_r4_records_link_is_never_truncated(w, tmp_path):
    """截尾前先在已校验的普通文件 fd 上核：records.jsonl 换成链接 → 不截链接目标。"""
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write(b'{"half":')
    other = tmp_path / "other.jsonl"
    other.write_bytes((w.sd(MAIN) / "records.jsonl").read_bytes())
    os.unlink(w.sd(MAIN) / "records.jsonl")
    os.symlink(other, w.sd(MAIN) / "records.jsonl")
    before = other.read_bytes()
    assert res(w, mismatch=True).rc in (2, 5, 6)                # 修前也已被前面的 O_NOFOLLOW 读拦住（作回归保留）
    assert other.read_bytes() == before


# ---------------------------------------------------------------- MAJOR 3：底稿意图

def test_r4_baseline_temp_intent_left_before_rename_is_not_history(rb):
    """回退票自己首次写意图：临时件写完、换入之前中断 → 残留的 .baseline-intent.json.tmp.<pid> 不算历史，重跑照常补底稿。"""
    sd = rb.w.sd(HEALTH)
    (sd / f".{lp.BASELINE_INTENT}.tmp.4242").write_text("{\"partial\": ")
    os.chmod(sd / f".{lp.BASELINE_INTENT}.tmp.4242", 0o600)
    assert _hb(rb) == 0, rb.last_out
    assert len(rb.w.records(HEALTH)) == 1


def test_r4_forward_baseline_interrupted_then_rollback_takes_over_intent(tmp_path):
    """正向（交接票下）底稿落了意图、字节也写了、记录还没写就中断 → 按清单开回退票接替、保全 → 回退票下同一页
    补底稿接管这份意图（C＝意图摘要、原票被本票 supersede）→ 恰好一行底稿记录（note＝回退票），处置可以关闭。"""
    import test_p2a_handover_drill as td
    dr = td.Drill(tmp_path)
    tid = dr.to_deployed()
    dr.land(tid, dr.h, dr.t)
    dr.tk.advance(dr.w.roots, tid, "registry_landed")
    assert dr.admin("publish.py", "--baseline-live") == 0
    assert _hb(dr, GMIA_LIVE_TEST_KILL_AT="record_append") == -signal.SIGKILL      # 健康页正向底稿中断
    intent = json.loads((dr.w.sd(HEALTH) / lp.BASELINE_INTENT).read_text())
    assert intent["tickets"] == [tid]
    t_r = dr.make_tr()
    r = td._open_rollback(dr, tid, t_r)
    dr.tk.drain(dr.w.roots, r, wait_s=5)
    dr.tk.supersede(dr.w.roots, r)
    dr.tk.preserve(dr.w.roots, r)
    assert _hb(dr) == 0, dr.last_out
    recs = dr.w.records(HEALTH)
    assert len(recs) == 1 and recs[0]["note"] == f"ticket {r}" and recs[0]["run_id"] == intent["run_id"]
    assert not (dr.w.sd(HEALTH) / lp.BASELINE_INTENT).exists()
    dr.tk.close_disposal(dr.w.roots, r, wait_s=5)


def test_r4_plain_baseline_refused_when_history_present_but_records_wiped(w):
    """普通底稿（当次同意、无票）：底稿目录等历史都在、records.jsonl 被清空 → 拒绝重建证据（2）。"""
    (w.sd(MAIN) / "records.jsonl").write_bytes(b"")
    assert lp.baseline_page(MAIN, allow_absent=False, consent="t", wait_s=3, env=w.env).rc == 2
    assert (w.sd(MAIN) / "records.jsonl").read_bytes() == b""


# ---------------------------------------------------------------- MAJOR 6：P0 快照读不全即失败

def _with_origin(w, tmp):
    bare = tmp / "a-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    w.a.git("remote", "add", "origin", str(bare))
    w.a.git("push", "-q", "origin", "HEAD:refs/heads/main")
    rc, out = _snapshot(w)
    assert rc == 0, out                                          # 对照：篡改之前快照成功


def _snapshot(w) -> tuple[int, str]:
    p = subprocess.run([sys.executable, str(REPO / "scripts" / "p2a_handover_checks.py"), "snapshot"], env=w.env,
                       capture_output=True, text=True, timeout=120, cwd=w.tr)
    return p.returncode, p.stdout + p.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root 读得了 000 目录")
def test_r4_snapshot_fails_on_unreadable_subdir(w, tmp_path):
    _with_origin(w, tmp_path)
    d = Path(w.roots.registry_repo) / "locked"
    d.mkdir()
    (d / "x").write_text("x")
    os.chmod(d, 0)
    try:
        rc, out = _snapshot(w)
    finally:
        os.chmod(d, 0o755)
    assert rc != 0, out


def test_r4_snapshot_fails_when_c_page_is_a_link(w, tmp_path):
    """C 的页面换成指向同字节文件的链接：按普通文件采样 → 快照失败（不再跟随链接给出相同摘要）。"""
    _with_origin(w, tmp_path)
    same = tmp_path / "same.html"
    same.write_bytes((w.c / MAIN).read_bytes())
    os.unlink(w.c / MAIN)
    os.symlink(same, w.c / MAIN)
    rc, out = _snapshot(w)
    assert rc != 0, out
