"""P2a T3：L-18 对应——在每个注入点 SIGKILL 发布子进程，下一次运行的结论逐一断言；G-13 的 SIGTERM 三阶段。"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import live_publish as lp  # noqa: E402
from live_fx import HEALTH, MAIN, World  # noqa: E402

CHILD = ("import sys; sys.path.insert(0, %r); import live_publish as lp; "
         "r = lp.publish_page(sys.argv[1], sys.argv[2].encode(), wait_s=float(sys.argv[3]), "
         "source_sha=None, note=None); sys.exit(r.rc)") % str(REPO)


def child(w: World, page: str, body: str, wait: float = 5, **env) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", CHILD, page, body, str(wait)], env={**w.env, **env},
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def pub(w: World, body: bytes = b"<html>next</html>", page: str = MAIN) -> lp.LiveResult:
    return lp.publish_page(page, body, wait_s=5, source_sha=None, note=None, env=w.env)


@pytest.fixture
def w(tmp_path):
    w = World(tmp_path)
    for p in (MAIN, HEALTH):
        assert lp.baseline_page(p, allow_absent=False, consent="t", wait_s=5, env=w.env).rc == 0
    return w


# 点 → 下一次运行的退出码，以及此刻 C 是旧版/新版/不成对
CASES = [
    ("lock_wait", 0, "old"),
    ("after_lock", 0, "old"),
    ("before_intent_rename", 0, "old"),      # 孤立意图件：C＝最近记录 → 下次在锁内结案后照发
    ("after_intent", 6, "old"),
    ("after_gz_replace", 6, "mixed"),
    ("after_html_replace", 6, "new"),
    ("before_record", 6, "new"),
    ("after_record", 6, "new"),
    ("before_done", 0, "new"),               # record_ok 已持久 → 下次第 4 步自动结案
]


@pytest.mark.parametrize("point,next_rc,c_state", CASES)
def test_sigkill_at_each_point_then_next_run(w, point, next_rc, c_state):
    old = w.c_bytes(MAIN)
    p = child(w, MAIN, "<html>killed run</html>", GMIA_LIVE_TEST_KILL_AT=point)
    assert p.wait(timeout=60) == -signal.SIGKILL
    b, g = w.c_bytes(MAIN)
    if c_state == "old":
        assert (b, g) == old
    elif c_state == "new":
        assert b == b"<html>killed run</html>"
    else:
        assert b == old[0] and g != old[1]
    r = pub(w)
    assert r.rc == next_rc, (point, r)
    if next_rc == 0:
        assert w.judge(MAIN).verdict == "ok"
        assert w.L.ls.nonterminal_log_names(w.sd(MAIN) / "runs", frozenset({"done", "resolved"})) == []
        assert not [n for n in os.listdir(w.c) if n.startswith(".")]
    else:
        assert w.judge(MAIN).verdict == "pending"
        assert w.c_bytes(MAIN)[0] == b
        assert pub(w).rc == 6                         # 一直停发，直到 resolve


def test_two_writers_one_waits_c_always_paired(w):
    """L-23 对应：两个写入方并发 → 一个等锁成功或 5，C 始终成对。"""
    a = child(w, MAIN, "<html>A</html>", wait=10, GMIA_LIVE_TEST_PAUSE_AT="after_lock:1")
    time.sleep(0.2)
    b = child(w, MAIN, "<html>B</html>", wait=10)
    ra, rb = a.wait(timeout=60), b.wait(timeout=60)
    assert {ra, rb} <= {0, 5} and 0 in {ra, rb}
    body, gz = w.c_bytes(MAIN)
    import gzip
    assert gzip.decompress(gz) == body
    assert w.judge(MAIN).verdict == "ok"


# ---------------------------------------------------------------- G-13：健康页 20 秒等锁、三阶段 SIGTERM

def test_health_lock_wait_is_20s_budget(w):
    assert lp.WAIT_HEALTH == 20.0 and lp.WAIT_PUBLISH == 120.0


@pytest.mark.parametrize("point,next_rc", [("lock_wait", 0), ("readback", 6), ("before_record", 6),
                                           ("record_append", 6)])
def test_sigterm_in_three_phases(w, point, next_rc):
    old = w.c_bytes(HEALTH)
    p = child(w, HEALTH, "<html>health new</html>", wait=lp.WAIT_HEALTH, GMIA_LIVE_TEST_PAUSE_AT=f"{point}:20")
    time.sleep(1.0)
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=30) == -signal.SIGTERM
    body, gz = w.c_bytes(HEALTH)
    import gzip
    assert gzip.decompress(gz) == body                       # 三个阶段被杀时 C 都成对
    if point == "lock_wait":
        assert (body, gz) == old
    else:
        assert body == b"<html>health new</html>"
    assert pub(w, page=HEALTH).rc == next_rc
