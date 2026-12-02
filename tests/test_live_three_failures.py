"""P2a T8：三种失败情形 × 三个入口（日报 run_pipeline.sh、健康页 publish_health.py、月度 wrapper-profile-refresh.sh）
的沙箱集成验收（计划 §4.4／§5 P2a 门槛）。

用真引擎（live_publish，不 mock publish_live）在测试根上跑：
  未写 C        ：锁忙 5、预检 4（只 publish.py 入口）、登记 legacy 2
  C 待处置      ：读回不符 6（注入 readback 故障）、换完 .gz 后被 SIGKILL
  C 已写缺记录  ：记录写失败 7（注入 record_append 故障）
日报：真 run_pipeline.sh＋替身前三阶段，publish.py 替身调真 publish.main（只把取数据、生成、预检换成固定值）。
健康页：真 scripts/publish_health.py main。月度：真 wrapper-profile-refresh.sh＋现有 _sandbox；沙箱里的 publish.py 是
带 _FUND_PROFILES 的夹具文件，其 __main__ 调真引擎（月度要改这个文件，所以不能直接用 Kg 的 publish.py）。
"""
from __future__ import annotations

import fcntl
import gzip
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))
import live_publish as lp  # noqa: E402
from live_fx import HEALTH, MAIN, World  # noqa: E402

SCENARIOS = ["lock5", "precheck4", "legacy2", "readback6", "killgz", "record7"]


@pytest.fixture
def w(tmp_path):
    w = World(tmp_path / "root")
    for p in (MAIN, HEALTH):
        assert lp.baseline_page(p, allow_absent=False, consent="t", wait_s=5, env=w.env).rc == 0
    return w


@contextmanager
def scene(w: World, name: str, env: dict):
    """布置情形：改登记、持锁、注入故障。yield 时情形已生效。"""
    fd = None
    if name == "legacy2":
        w.set_registry("legacy")
    elif name == "lock5":
        fd = os.open(w.roots.gmia_lock, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        env["T8_WAIT"] = "0.5"
    elif name == "precheck4":
        env["T8_PRECHECK_FAIL"] = "1"
    elif name == "readback6":
        env["GMIA_LIVE_TEST_FAULT"] = "readback:5"
    elif name == "killgz":
        env["GMIA_LIVE_TEST_KILL_AT"] = "after_gz_replace"
    elif name == "record7":
        env["GMIA_LIVE_TEST_FAULT"] = "record_append:5"
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)


def c_state(w: World, page: str, old: tuple, new_body: bytes) -> str:
    b, g = w.c_bytes(page)
    if (b, g) == old:
        return "old"
    if b == new_body and g is not None and gzip.decompress(g) == new_body:
        return "new"
    return "mixed"


def evidence(w: World, page: str) -> dict:
    sd = w.sd(page)
    runs = w.L.ls.nonterminal_log_names(sd / "runs", frozenset({"done", "resolved"}))
    return {"stop": (sd / "STOP").exists(), "open_runs": bool(runs),
            "last": w.records(page)[-1]["result"], "verdict": w.judge(page).verdict}


# 每种情形：C 预期、状态目录证据（STOP、未结案运行、最近记录）
EXPECT = {
    "lock5": ("old", {"stop": False, "open_runs": False, "last": "baseline", "verdict": "ok"}),
    "precheck4": ("old", {"stop": False, "open_runs": False, "last": "baseline", "verdict": "ok"}),
    "legacy2": ("old", {"stop": False, "open_runs": False, "last": "baseline", "verdict": "ok"}),
    "readback6": ("old", {"stop": True, "open_runs": True, "last": "baseline", "verdict": "pending"}),
    "killgz": ("mixed", {"stop": False, "open_runs": True, "last": "baseline", "verdict": "pending"}),
    "record7": ("new", {"stop": False, "open_runs": True, "last": "baseline", "verdict": "pending"}),
}


# ---------------------------------------------------------------- 日报

DAILY_PUBLISH = '''import os, sys
sys.path.insert(0, {kg!r})
import live_publish
live_publish.WAIT_PUBLISH = float(os.environ.get("T8_WAIT", "5"))
import publish
publish.load_articles = lambda: []
publish.generate_html = lambda arts: "<html>daily new</html>"
publish._precheck = (lambda h, a: ["forced: precheck"]) if os.environ.get("T8_PRECHECK_FAIL") else (lambda h, a: [])
sys.exit(publish.main([]))
'''

DAILY_EXPECT = {   # 码、Stage 标记、是否跑 Stage 5、是否跑诊断
    "lock5": (5, "Stage4:not-written", False, False),
    "precheck4": (4, "Stage4:precheck", False, False),
    "legacy2": (2, "Stage4:not-written", False, False),
    "readback6": (6, "Stage4:pending", False, True),
    "killgz": (137, "Stage4:pending", False, True),
    "record7": (7, "Stage4:record", True, False),
}


def run_daily(tmp_path: Path, env: dict) -> tuple[int, str, bool, bool]:
    home = tmp_path / "home"
    repo = home / "hedge-fund-research"
    (repo / "scripts").mkdir(parents=True)
    (repo / "config").mkdir()
    (repo / "config" / ".last_validated").touch()
    for name in ("fetch_articles.py", "fetch_content.py", "analyze_articles.py"):
        (repo / name).write_text("import sys; sys.exit(0)\n")
    for name in ("tag_articles.py", "refine_dates.py"):
        (repo / "scripts" / name).write_text("import sys; sys.exit(0)\n")
    (repo / "publish.py").write_text(DAILY_PUBLISH.format(kg=str(REPO)))
    stage5 = tmp_path / "stage5-ran"
    diag = tmp_path / "diag-ran"
    (repo / "scripts" / "check_dashboard_html.py").write_text(f"open({str(stage5)!r}, 'w').write('x')\n")
    stub = tmp_path / "lib" / "releases" / ("b" * 40) / "tools" / "livepub" / "livepub.py"
    stub.parent.mkdir(parents=True)
    stub.write_text(f"import sys; open({str(diag)!r}, 'w').write(' '.join(sys.argv[1:]))\n")
    (repo / "livepub.pin").write_text(str(stub) + "\n")
    p = subprocess.run(["bash", str(REPO / "run_pipeline.sh")], capture_output=True, text=True,
                       env={**env, "HOME": str(home)}, timeout=120)
    return p.returncode, p.stdout + p.stderr, stage5.exists(), diag.exists()


@pytest.mark.parametrize("name", SCENARIOS)
def test_daily_entry(tmp_path, w, name):
    env = dict(w.env)
    old = w.c_bytes(MAIN)
    with scene(w, name, env):
        rc, out, stage5, diag = run_daily(tmp_path, env)
    code, mark, want5, want_diag = DAILY_EXPECT[name]
    assert rc == 1, out
    assert mark in out, out
    assert stage5 is want5 and diag is want_diag, out
    if code == 137:
        assert "Killed" in out or "Stage4:pending" in out
    c, ev = EXPECT[name]
    assert c_state(w, MAIN, old, b"<html>daily new</html>") == c
    if name == "legacy2":
        w.set_registry("kept")
    assert evidence(w, MAIN) == ev
    assert "Synced docs-site" not in out and "docs-site" not in out


# ---------------------------------------------------------------- 健康页

HEALTH_RUN = '''import os, sys
sys.path.insert(0, {kg!r}); sys.path.insert(0, {kg!r} + "/scripts")
import live_publish
live_publish.WAIT_HEALTH = float(os.environ.get("T8_WAIT", "5"))
import publish_health
publish_health.render_html = lambda health: "<html>health new</html>"
sys.exit(publish_health.main([]))
'''

HEALTH_EXPECT = {"lock5": 5, "legacy2": 2, "readback6": 6, "killgz": -9, "record7": 7}


@pytest.mark.parametrize("name", [s for s in SCENARIOS if s != "precheck4"])
def test_health_entry(tmp_path, w, name):
    env = dict(w.env)
    old = w.c_bytes(HEALTH)
    with scene(w, name, env):
        p = subprocess.run([sys.executable, "-c", HEALTH_RUN.format(kg=str(REPO))], capture_output=True,
                           text=True, env=env, timeout=120, cwd=tmp_path)
    assert p.returncode == HEALTH_EXPECT[name], p.stderr
    c, ev = EXPECT[name]
    assert c_state(w, HEALTH, old, b"<html>health new</html>") == c
    if name == "legacy2":
        w.set_registry("kept")
    assert evidence(w, HEALTH) == ev


def test_health_has_no_precheck_code():
    """健康页入口没有业务预检：4 不会出现（三种失败情形里「未写 C」用 5、2 覆盖）。"""
    src = (REPO / "scripts" / "publish_health.py").read_text()
    assert "PRECHECK" not in src and "_precheck" not in src


# ---------------------------------------------------------------- 月度

MONTHLY_MAIN = '''

if __name__ == "__main__":
    import os, sys
    sys.path.insert(0, {kg!r})
    import live_publish
    counter = os.environ.get("FAKE_PUBLISH_COUNTER")
    if counter:
        n = int(open(counter).read()) if os.path.exists(counter) else 0
        open(counter, "w").write(str(n + 1))
    if os.environ.get("T8_PRECHECK_FAIL") and any(v.get("aum") == "~$800B" for v in _FUND_PROFILES.values()):
        print("ERROR: forced precheck failure", file=sys.stderr)
        sys.exit(4)
    body = generate_html([]).encode()
    r = live_publish.publish_page({main!r}, body, wait_s=float(os.environ.get("T8_WAIT", "5")),
                                  source_sha=None, note=None)
    sys.exit(r.rc)
'''

MONTHLY_EXPECT = {   # 首发码、是否回滚重发、是否提交、BACKUP_DIR 是否保留、告警关键字
    "lock5": (False, False, True, "未写"),
    "precheck4": (True, False, False, "rolled back"),
    "legacy2": (False, False, True, "未写"),
    "readback6": (False, False, True, "待处置"),
    "killgz": (False, False, True, "待处置"),
    "record7": (False, True, True, "页面已发，记录失败"),
}


@pytest.mark.parametrize("name", SCENARIOS)
def test_monthly_entry(tmp_path, w, name):
    import test_wrapper_profile_refresh as twr
    repo, env = twr._sandbox(tmp_path / "m", tests_pass=True)
    src = (repo / "publish.py").read_text()
    src = src[:src.index('\nif __name__ == "__main__":')] + MONTHLY_MAIN.format(kg=str(REPO), main=MAIN)
    (repo / "publish.py").write_text(src)
    twr._git(repo, "commit", "-q", "-am", "engine-backed fixture")
    twr._git(repo, "push", "-q")
    env.update({k: v for k, v in w.env.items() if k in ("PUBLISH_SH_TEST_ROOT", "GMIA_LIVE_TEST_LIVESTATE_DIR")})
    env["FAKE_PUBLISH_COUNTER"] = str(tmp_path / "pubcount")
    head = twr._git(repo, "rev-parse", "HEAD").strip()
    old = w.c_bytes(MAIN)
    with scene(w, name, env):
        p = twr._run(repo, env)
    calls = int((tmp_path / "pubcount").read_text())
    rolled, committed, backup_kept, word = MONTHLY_EXPECT[name]
    assert p.returncode == 1, p.stdout + p.stderr
    assert calls == (2 if rolled else 1), p.stdout
    assert (twr._git(repo, "rev-parse", "HEAD").strip() != head) is committed
    assert bool(twr._backup(repo)) is backup_kept
    assert twr._applied_content(repo) is (not rolled)
    assert word in twr._summary(repo)["flagged"], twr._summary(repo)
    # C：预检 4 → 回滚后用旧配置重发成功（新版＝旧配置页）；其余同另两个入口
    if name == "precheck4":
        b, g = w.c_bytes(MAIN)
        assert b != old[0] and b"~$758B" in b and gzip.decompress(g) == b
        assert evidence(w, MAIN)["verdict"] == "ok" and w.records(MAIN)[-1]["result"] == "done"
        return
    c, ev = EXPECT[name]
    b, g = w.c_bytes(MAIN)
    if c == "old":
        assert (b, g) == old
    elif c == "new":
        assert b"~$800B" in b and gzip.decompress(g) == b
    else:
        assert b == old[0] and g != old[1]
    if name == "legacy2":
        w.set_registry("kept")
    assert evidence(w, MAIN) == ev
