"""Codex P2a 代码 r3 后半段（r3b）：M1 保全清单逐级不跟随链接、M2 首次追加前落盘起始偏移、M3 accept 用生成记录的
同一对字节核意图、M4 回退补底稿可续跑、MEDIUM 预览只清本次建出的临时件、B1 写入期间换目录。全部只写 tmp 测试根。"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "tests"))
import live_publish as lp  # noqa: E402
import publish  # noqa: E402
from live_fx import HEALTH, MAIN, World  # noqa: E402


@pytest.fixture
def w(tmp_path, monkeypatch):
    w = World(tmp_path / "w")
    for p in (MAIN, HEALTH):
        assert lp.baseline_page(p, allow_absent=False, consent="t", wait_s=5, env=w.env).rc == 0
    monkeypatch.setenv("PUBLISH_SH_TEST_ROOT", str(w.tr))
    return w


def res(w, **kw):
    a = dict(run_arg=None, mismatch=False, action="accept", backup_id=None, ticket_id=None, consent="ok", wait_s=3)
    a.update(kw)
    env = a.pop("env", {})
    return lp.resolve_page(MAIN, env={**w.env, **env}, **a)


def _resolve_sub(w, env_extra: dict, **kw) -> subprocess.Popen:
    code = ("import sys, json; sys.path.insert(0, %r); import live_publish as lp; "
            "kw = json.loads(sys.argv[1]); sys.exit(lp.resolve_page(%r, **kw).rc)") % (str(REPO), MAIN)
    a = dict(run_arg=None, mismatch=True, action="accept", backup_id=None, ticket_id=None, consent="ok", wait_s=3)
    a.update(kw)
    return subprocess.Popen([sys.executable, "-c", code, json.dumps(a)], env={**w.env, **env_extra})


def _pending(w) -> list[dict]:
    d = w.sd(MAIN) / "resolve"
    return [json.loads(p.read_text()) for p in sorted(d.glob("R*.json"))]


# ---------------------------------------------------------------- M2 首次追加前落盘起始偏移

def test_m2_unattributed_short_tail_after_acted_is_not_cut(w):
    """处置停在 acted（预期记录已定、还没追加），之后出现一段来源不明、却恰是预期行前缀的残行（例如只有 `{`）→
    续跑不得截掉它：意图里没有本次的追加起点，证明不了它属于本 RID。"""
    w.put_c(MAIN, b"<html>drift</html>")
    p = _resolve_sub(w, {"GMIA_LIVE_TEST_KILL_AT": "resolve_after_act"})
    assert p.wait(60) == -signal.SIGKILL
    assert _pending(w)[0]["phase"] == "acted"
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write(b"{")
    assert res(w, mismatch=True).rc == 6
    assert (w.sd(MAIN) / "records.jsonl").read_bytes().endswith(b"\n{")


def test_m2_append_point_is_persisted_before_first_append(w):
    w.put_c(MAIN, b"<html>drift</html>")
    size0 = (w.sd(MAIN) / "records.jsonl").stat().st_size
    p = _resolve_sub(w, {"GMIA_LIVE_TEST_KILL_AT": "record_append"})
    assert p.wait(60) == -signal.SIGKILL
    log = _pending(w)[0]
    assert log["append_offset"] == size0
    assert log["append_prefix_sha256"] == w.L.fs.sha256_bytes((w.sd(MAIN) / "records.jsonl").read_bytes())
    assert log["append_line_sha256"] == w.L.fs.sha256_bytes(w.L.fs.dumps_line(log["record"]))
    assert res(w, mismatch=True).rc == 0
    assert sum(1 for r in w.records(MAIN) if r.get("resolve_id") == log["rid"]) == 1


def test_m2_own_short_write_then_foreign_bytes_not_cut(w):
    """本次只写出半行后，又有人在它后面追加了字节：偏移之后的内容不再是预期行的前缀 → 不截，保留现场。"""
    w.put_c(MAIN, b"<html>drift</html>")
    assert res(w, mismatch=True, env={"GMIA_LIVE_TEST_FAULT": "record_short:5"}).rc == 7
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write(b"\n{\"other\": 1}\n")
    before = (w.sd(MAIN) / "records.jsonl").read_bytes()
    assert res(w, mismatch=True).rc == 6
    assert (w.sd(MAIN) / "records.jsonl").read_bytes() == before


def test_m2_fsync_failure_after_cut_is_6_then_converges(w):
    """截尾之后 fsync 失败 → 6（日志保留）；同参数重跑收敛成恰好一行本 RID 记录。"""
    w.put_c(MAIN, b"<html>drift</html>")
    assert res(w, mismatch=True, env={"GMIA_LIVE_TEST_FAULT": "record_short:5"}).rc == 7
    assert res(w, mismatch=True, env={"GMIA_LIVE_TEST_FAULT": "records_cut_fsync:5"}).rc == 6
    assert _pending(w) and _pending(w)[0]["phase"] == "acted"
    assert res(w, mismatch=True).rc == 0
    rid = [r for r in w.records(MAIN) if r.get("resolve_id")]
    assert len(rid) == 1
    assert (w.sd(MAIN) / "records.jsonl").read_bytes().endswith(b"\n")


def test_m2_step2_cut_fsync_failure_is_6_then_converges(w):
    """第 2 步截残行后 fsync 失败也是 6，续跑不重复截、不丢数据。"""
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write(b'{"half":')
    assert res(w, mismatch=True, env={"GMIA_LIVE_TEST_FAULT": "records_cut_fsync:5"}).rc == 6
    assert res(w, mismatch=True).rc == 0
    assert len([r for r in w.records(MAIN) if r.get("resolve_id")]) == 1


# ---------------------------------------------------------------- M3 accept：首次也用生成记录的同一对字节核意图

def test_m3_first_run_accept_c_changed_between_intent_and_record_is_6(w):
    w.put_c(MAIN, b"<html>drift</html>")
    p = _resolve_sub(w, {"GMIA_LIVE_TEST_PAUSE_AT": "resolve_after_truncate:4"})
    t0 = time.time()
    while not _pending(w) and time.time() - t0 < 30:
        time.sleep(0.05)
    assert _pending(w), "意图没写出来"
    w.put_c(MAIN, b"<html>changed after intent</html>")       # 意图之后、动作之前 C 又变了
    rc = p.wait(60)
    assert rc == 6
    assert not any(r.get("resolve_id") for r in w.records(MAIN))
    assert _pending(w)[0]["phase"] == "truncated"


# ---------------------------------------------------------------- MEDIUM 预览：只清本次建出的临时件

def test_medium_preview_existing_temp_name_is_not_deleted(w):
    d = w.tr / "preview" / "a"
    out = d / MAIN
    assert publish.publish_live(out, "<html>ORIG</html>", env=w.env).rc == 0
    tmp = d / f".{MAIN}.tmp{os.getpid()}"
    tmp.write_bytes(b"EXISTING STAGED")
    with pytest.raises(FileExistsError):
        publish.publish_html(out, "<html>NEW</html>")
    assert tmp.read_bytes() == b"EXISTING STAGED"
    assert out.read_text() == "<html>ORIG</html>"


def test_medium_preview_existing_gz_temp_name_is_not_deleted(w):
    d = w.tr / "preview" / "a"
    out = d / MAIN
    assert publish.publish_live(out, "<html>ORIG</html>", env=w.env).rc == 0
    gz_tmp = d / f".{MAIN}.gz.tmp{os.getpid()}"
    gz_tmp.write_bytes(b"EXISTING GZ STAGED")
    with pytest.raises(FileExistsError):
        publish.publish_html(out, "<html>NEW</html>")
    assert gz_tmp.read_bytes() == b"EXISTING GZ STAGED"
    assert not (d / f".{MAIN}.tmp{os.getpid()}").exists()          # 本次建出的那个照样清掉
    assert out.read_text() == "<html>ORIG</html>"


# ---------------------------------------------------------------- B1 写入期间把预览目录换成指向 C 的链接

def test_b1_dir_swapped_to_c_link_mid_write_leaves_c_gz_and_lock_untouched(w, monkeypatch):
    d = w.tr / "preview" / "a"
    out = d / MAIN
    assert publish.publish_live(out, "<html>first</html>", env=w.env).rc == 0
    lock = Path(w.roots.gmia_lock)
    fd = w.L.fs.open_lock(lock, create=True)                    # 别的进程持着 GMIA 锁
    assert w.L.fs.flock_wait(fd, 1)
    snap = lambda: ({n: (w.c / n).read_bytes() for n in (MAIN, MAIN + ".gz", HEALTH, HEALTH + ".gz")},  # noqa: E731
                    os.stat(lock).st_ino, lock.read_bytes(), sorted(os.listdir(w.c)))
    before = snap()
    real_gzip = publish.gzip

    class Swap:
        def __getattr__(self, k):
            return getattr(real_gzip, k)

        @staticmethod
        def open(*a, **k):
            os.rename(d, d.with_name("a.moved"))
            os.symlink(w.c, d)
            return real_gzip.open(*a, **k)
    monkeypatch.setattr(publish, "gzip", Swap())
    try:
        publish.publish_html(out, "<html>second</html>")
    finally:
        os.close(fd)
    assert snap()[:2] == before[:2] and snap()[3] == before[3]
    assert lock.read_bytes() == before[2]
    moved = d.with_name("a.moved")
    assert (moved / MAIN).read_text() == "<html>second</html>"       # 写进了持着句柄的那个目录
    assert not [n for n in os.listdir(moved) if n.startswith(".")]


# ---------------------------------------------------------------- M1、M4：回退票下补底稿（真票代码）

@pytest.fixture
def rb(tmp_path):
    """回退票 preserved：MAIN 有原票底稿，HEALTH 一页都没做（原交接中断在第 6 步一半）。"""
    import test_p2a_handover_drill as td
    dr = td.Drill(tmp_path)
    tid = td._to_partial_baseline(dr)
    t_r = dr.make_tr()
    r = td._open_rollback(dr, tid, t_r)
    dr.tk.drain(dr.w.roots, r, wait_s=5)
    dr.tk.supersede(dr.w.roots, r)
    dr.tk.preserve(dr.w.roots, r)
    dr.rid = r
    return dr


def _hb(dr, **env) -> int:
    p = subprocess.run([sys.executable, str(REPO / "scripts" / "publish_health.py"), "--baseline-live"],
                       env={**dr.w.env, **env}, capture_output=True, text=True, timeout=120, cwd=dr.w.tr)
    dr.last_out = p.stdout + p.stderr
    return p.returncode


def test_m1_preserved_dir_link_is_not_followed(rb):
    """保全目录 handover/rollback-<UTC> 换成指向同内容副本的链接：清单字节虽相同，也必须拒绝（逐级不跟随）。"""
    sd = rb.w.sd(HEALTH)
    [real] = list((sd / "handover").glob("rollback-*"))
    copy = sd.parent / "elsewhere-copy"
    shutil.copytree(real, copy, symlinks=True)
    shutil.rmtree(real)
    os.symlink(copy, real)
    assert _hb(rb) == 2
    assert rb.w.records(HEALTH) == []


def test_m1_state_root_link_above_preserved_dir_is_not_followed(rb, tmp_path):
    """可信根之下更高一级（状态根 gmia-state）换成链接：同样拒绝。"""
    gs = Path(rb.w.roots.gmia_state)
    moved = tmp_path / "gs-moved"
    os.rename(gs, moved)
    os.symlink(moved, gs)
    assert _hb(rb) == 2


@pytest.mark.parametrize("how", ["kill_after_bytes", "record_short"])
def test_m4_rollback_baseline_interrupted_after_bytes_is_resumable(rb, how):
    """补底稿把底稿字节落盘之后、记录追加之前中断（或记录短写）→ 同票重跑续上：恰好一行底稿记录，处置可以关闭。"""
    if how == "kill_after_bytes":
        assert _hb(rb, GMIA_LIVE_TEST_KILL_AT="record_append") == -signal.SIGKILL
    else:
        assert _hb(rb, GMIA_LIVE_TEST_FAULT="record_short:5") == 7
    sd = rb.w.sd(HEALTH)
    assert [p.name for p in (sd / "handover").iterdir() if not p.name.startswith("rollback-")]   # 底稿目录已落盘
    assert _hb(rb) == 0, rb.last_out
    recs = rb.w.records(HEALTH)
    assert len(recs) == 1 and recs[0]["result"] == "baseline" and recs[0]["note"] == f"ticket {rb.rid}"
    assert not (sd / "baseline-intent.json").exists()
    assert _hb(rb) == 2                                          # 已有记录：不能再补
    rb.tk.close_disposal(rb.w.roots, rb.rid, wait_s=5)


def test_m4_resume_refused_when_c_changed_since_intent(rb):
    assert _hb(rb, GMIA_LIVE_TEST_KILL_AT="record_append") == -signal.SIGKILL
    rb.w.put_c(HEALTH, b"<html>changed after baseline intent</html>\n")
    assert _hb(rb) in (2, 6)
    assert rb.w.records(HEALTH) == []


def test_m4_resume_refused_under_other_authority(rb):
    """意图绑定票：票已不在（处置关闭后），续跑一律拒。"""
    assert _hb(rb, GMIA_LIVE_TEST_KILL_AT="record_append") == -signal.SIGKILL
    intent = json.loads((rb.w.sd(HEALTH) / "baseline-intent.json").read_text())
    assert intent["tickets"] == [rb.rid] and intent["page"] == HEALTH
    intent["tickets"] = ["rollback-20990101T000000Z-ffffff"]
    (rb.w.sd(HEALTH) / "baseline-intent.json").write_text(json.dumps(intent))
    assert _hb(rb) == 2
    assert rb.w.records(HEALTH) == []
