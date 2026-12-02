"""P2a T2：固定版本加载、pin、自检、登记与交接票闸门（G-7、G-8、L-30 对应）。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import live_gate  # noqa: E402
from live_fx import HEALTH, MAIN, World, blob_sha1, entry, registry_bytes  # noqa: E402

PIN_SHA = "33194de587e41ad57cdd89de93c30980df421937"
RECEIPT = Path("/home/ubuntu/.local/lib/livepub/receipts") / f"{PIN_SHA}.json"
VENDOR = REPO / "tests" / "vendor" / "livepub-33194de5"


# ---------------------------------------------------------------- pin 与固定版本

def test_pin_file_points_at_the_installed_release_path():
    path, sha = live_gate.parse_pin((REPO / "livepub.pin").read_text())
    assert sha == PIN_SHA
    assert str(path) == f"/home/ubuntu/.local/lib/livepub/releases/{PIN_SHA}/tools/livepub/livepub.py"


@pytest.mark.parametrize("text", [
    "", "relative/releases/%s/tools/livepub/livepub.py" % PIN_SHA,
    "/x/releases/%s/tools/livepub/other.py" % PIN_SHA,
    "/x/releases/%s/tools/livepub/livepub.py" % PIN_SHA[:39],
    "/x/releases/%s/tools/livepub/livepub.py" % PIN_SHA.upper(),
    "/x/releases/%s/tools/livepub/livepub.py\n/y" % PIN_SHA,
    "/x/../releases/%s/tools/livepub/livepub.py" % PIN_SHA,
])
def test_bad_pin_format_refuses(text):
    with pytest.raises(live_gate.RefuseError):
        live_gate.parse_pin(text)


def test_vendored_livestate_matches_receipt():
    """测试用副本与本机已安装的固定版本逐文件 sha256 相同（CI 没有安装回执 → 跳过）。"""
    if not RECEIPT.exists():
        pytest.skip("no installed livepub receipt on this machine")
    files = json.loads(RECEIPT.read_text())["files"]
    got = {}
    for p in VENDOR.rglob("*"):
        if p.is_file() and "__pycache__" not in p.parts:
            got[str(p.relative_to(VENDOR))] = hashlib.sha256(p.read_bytes()).hexdigest()
    assert got == files


def test_installed_pinned_release_passes_its_self_check():
    """生产路径的只读核对（子进程、-I）：pin 指向的发布目录过它自己的 self_check。没装 → 跳过。"""
    path, _ = live_gate.parse_pin((REPO / "livepub.pin").read_text())
    if not path.exists():
        pytest.skip("livepub release not installed on this machine")
    code = ("import sys, importlib.util; sys.dont_write_bytecode=True; "
            "s=importlib.util.spec_from_file_location('livepub', %r); m=importlib.util.module_from_spec(s); "
            "sys.modules['livepub']=m; s.loader.exec_module(m); "
            "from pathlib import Path; p=Path(%r); m.self_check(p.parents[2], p.parents[4]/'receipts'); print('OK')"
            ) % (str(path), str(path))
    env = {"PATH": os.environ["PATH"], "HOME": "/home/ubuntu"}
    r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, env=env)
    assert r.stdout.strip() == "OK", r.stderr


def _fake_release(tmp: Path) -> Path:
    rel = tmp / "lib" / "releases" / PIN_SHA
    shutil.copytree(VENDOR / "tools", rel / "tools", ignore=shutil.ignore_patterns("__pycache__"))
    files = {str(p.relative_to(rel)): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in rel.rglob("*") if p.is_file()}
    (tmp / "lib" / "receipts").mkdir(parents=True)
    (tmp / "lib" / "receipts" / f"{PIN_SHA}.json").write_text(json.dumps({"sha": PIN_SHA, "files": files}))
    return rel


def _ro(d: Path, on: bool) -> None:
    for p in sorted(d.rglob("*"), key=lambda x: -len(x.parts)) + [d]:
        mode = p.stat().st_mode
        p.chmod(mode & ~0o222 if on else mode | 0o200)


@pytest.fixture
def L(tmp_path):
    return World(tmp_path, registry="kept").L


def test_self_check_passes_on_a_good_read_only_release(tmp_path, L):
    rel = _fake_release(tmp_path)
    _ro(rel, True)
    try:
        live_gate.check_pinned_release(rel / "tools" / "livepub" / "livepub.py", L.lp)
    finally:
        _ro(rel, False)


@pytest.mark.parametrize("break_it", ["writable", "extra", "digest"])
def test_self_check_failure_refuses(tmp_path, L, break_it):
    rel = _fake_release(tmp_path)
    if break_it == "extra":
        (rel / "tools" / "livepub" / "extra.py").write_text("x = 1\n")
    if break_it == "digest":
        (rel / "tools" / "livepub" / "archive.py").write_text("changed\n")
    if break_it != "writable":
        _ro(rel, True)
    try:
        with pytest.raises(live_gate.RefuseError, match="自检"):
            live_gate.check_pinned_release(rel / "tools" / "livepub" / "livepub.py", L.lp)
    finally:
        _ro(rel, False)


def test_gmia_module_names_do_not_clash_with_release_modules():
    names = {p.stem for p in REPO.glob("*.py")} | {p.stem for p in (REPO / "scripts").glob("*.py")}
    names |= {p.name for p in REPO.iterdir() if p.is_dir() and (p / "__init__.py").exists()}
    assert not names & set(live_gate.RELEASE_MODULES)
    # 发布目录里实际的模块名都在清单里
    rel = {p.stem for p in (VENDOR / "tools" / "livepub").glob("*.py")} - {"__init__"} | {"a_status"}
    assert rel <= set(live_gate.RELEASE_MODULES)


def test_test_mode_loads_vendored_modules_from_one_directory(L):
    d = os.path.realpath(live_gate.VENDORED_LIVEPUB_DIR)
    for m in (L.ls, L.fs, L.arch, L.lp):
        assert os.path.dirname(os.path.realpath(m.__file__)) == d
    assert L.release == "test"


# ---------------------------------------------------------------- 登记（G-7）

def test_kept_and_removed_pass(tmp_path):
    w = World(tmp_path, registry="kept")
    assert live_gate.gate(w.L, MAIN).is_direct_c(MAIN)
    w.set_registry("removed")
    assert live_gate.gate(w.L, HEALTH).pages[HEALTH].state == "removed"


def test_legacy_refuses(tmp_path):
    w = World(tmp_path, registry="legacy")
    with pytest.raises(live_gate.RefuseError, match="legacy"):
        live_gate.gate(w.L, MAIN)


def test_only_one_page_handed_over(tmp_path):
    w = World(tmp_path, registry="legacy")
    w.set_registry("kept", pages=(MAIN,))
    live_gate.gate(w.L, MAIN)
    with pytest.raises(live_gate.RefuseError):
        live_gate.gate(w.L, HEALTH)


def test_registry_error_refuses(tmp_path):
    w = World(tmp_path, registry="kept")
    w.a.commit({"metadata/live-pages.json": b"{not json"}, "broken")
    with pytest.raises(live_gate.RefuseError, match="登记"):
        live_gate.gate(w.L, MAIN)


def test_worktree_differs_from_head_refuses(tmp_path):
    w = World(tmp_path, registry="kept")
    p = w.a.path / "metadata" / "live-pages.json"
    p.write_bytes(p.read_bytes() + b" ")
    with pytest.raises(live_gate.RefuseError, match="登记"):
        live_gate.gate(w.L, MAIN)


def test_absent_registry_with_direct_c_in_history_refuses(tmp_path):
    w = World(tmp_path, registry="kept")
    w.a.commit({"metadata/live-pages.json": None}, "registry deleted")
    with pytest.raises(live_gate.RefuseError, match="direct_c"):
        live_gate.gate(w.L, MAIN)


def test_absent_registry_never_direct_c_is_legacy_and_refuses(tmp_path):
    w = World(tmp_path, registry="legacy")
    w.a.commit({"metadata/live-pages.json": None}, "registry deleted")
    with pytest.raises(live_gate.RefuseError, match="legacy"):
        live_gate.gate(w.L, MAIN)


def test_missing_object_refuses(tmp_path):
    w = World(tmp_path, registry="kept")
    blob = w.a.git("rev-parse", "HEAD:metadata/live-pages.json")
    obj = w.a.path / ".git" / "objects" / blob[:2] / blob[2:]
    obj.chmod(0o644)
    obj.unlink()
    with pytest.raises(live_gate.RefuseError):
        live_gate.gate(w.L, MAIN)


def test_wrong_owner_in_registry_refuses(tmp_path):
    w = World(tmp_path, registry="legacy")
    bad = entry(MAIN, "kept", blob_sha1(w.files["pages/" + MAIN]))
    bad["owner"] = "someone-else"
    w.a.commit({"metadata/live-pages.json": registry_bytes({MAIN: bad})}, "bad owner")
    with pytest.raises(live_gate.RefuseError):
        live_gate.gate(w.L, MAIN)


# ---------------------------------------------------------------- 交接票（L-30 对应）

@pytest.mark.parametrize("stage", ["open", "drained", "deploying", "deployed", "registry_landed", "baselined",
                                   "verified"])
def test_nonterminal_ticket_refuses(tmp_path, stage):
    w = World(tmp_path)
    w.write_ticket(stage)
    with pytest.raises(live_gate.RefuseError, match="交接票"):
        live_gate.gate(w.L, MAIN)


@pytest.mark.parametrize("stage", ["released", "aborted", "superseded"])
def test_terminal_ticket_passes(tmp_path, stage):
    w = World(tmp_path)
    w.write_ticket(stage)
    live_gate.gate(w.L, MAIN)


def test_ticket_for_other_page_does_not_block(tmp_path):
    w = World(tmp_path)
    w.write_ticket("open", pages=("tdrpm.html",))
    live_gate.gate(w.L, MAIN)


def test_bad_ticket_file_refuses(tmp_path):
    w = World(tmp_path)
    d = Path(w.roots.live_state) / "handover-tickets"
    d.mkdir(parents=True)
    (d / "handover-x.json").write_text("{bad")
    with pytest.raises(live_gate.RefuseError, match="交接票读不出"):
        live_gate.gate(w.L, MAIN)


def test_unknown_file_in_ticket_dir_refuses(tmp_path):
    w = World(tmp_path)
    d = Path(w.roots.live_state) / "handover-tickets"
    d.mkdir(parents=True)
    (d / "notes.txt").write_text("x")
    with pytest.raises(live_gate.RefuseError):
        live_gate.gate(w.L, MAIN)


def test_baseline_allowed_under_ticket(tmp_path):
    w = World(tmp_path)
    w.write_ticket("registry_landed")
    live_gate.gate(w.L, MAIN, for_baseline=True)


def test_allow_ticket_only_that_ticket(tmp_path):
    w = World(tmp_path)
    tid = w.write_ticket("preserved", kind="rollback")
    live_gate.gate(w.L, MAIN, allow_ticket=tid)
    with pytest.raises(live_gate.RefuseError):
        live_gate.gate(w.L, MAIN, allow_ticket="rollback-other")


# ---------------------------------------------------------------- G-8：对 A 只有只读 git

def _snap_a(a: Path) -> dict:
    out = {}
    for p in [a / ".git" / "index", a / ".git" / "HEAD", a / ".git" / "refs" / "heads" / "main"] + \
            [p for p in a.rglob("*") if ".git" not in p.parts]:
        try:
            st = os.lstat(p)
            out[str(p)] = (st.st_ino, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            out[str(p)] = None
    return out


def test_gate_runs_only_read_only_git_on_a(tmp_path, monkeypatch):
    w1 = World(tmp_path / "w1")
    w1.write_ticket("released")
    w2 = World(tmp_path / "w2")                     # absent＋历史有 direct_c：走 rev-list 历史查询
    w2.a.commit({"metadata/live-pages.json": None}, "deleted")
    shim = tmp_path / "shim"
    shim.mkdir()
    log = tmp_path / "git-calls.jsonl"
    real = shutil.which("git")
    (shim / "git").write_text(
        "#!/usr/bin/env python3\nimport json, os, sys\n"
        f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        f"os.execv({real!r}, [{real!r}] + sys.argv[1:])\n")
    (shim / "git").chmod(0o755)
    before = (_snap_a(w1.a.path), _snap_a(w2.a.path))
    monkeypatch.setenv("PATH", f"{shim}:{os.environ['PATH']}")
    live_gate.gate(w1.L, MAIN)
    with pytest.raises(live_gate.RefuseError, match="direct_c"):
        live_gate.gate(w2.L, MAIN)
    calls = [json.loads(x) for x in log.read_text().splitlines()]
    assert calls, "shim 没收到调用：GitRO 没走 PATH 里的 git？"
    subs = set()
    for argv in calls:
        assert "--no-optional-locks" in argv, argv
        j = 0
        while j < len(argv):
            if argv[j] in ("-c", "-C"):
                j += 2
            elif argv[j].startswith("--"):
                j += 1
            else:
                break
        subs.add(argv[j])
    assert subs <= {"rev-parse", "ls-tree", "cat-file", "rev-list"}, subs
    assert "rev-list" in subs
    assert (_snap_a(w1.a.path), _snap_a(w2.a.path)) == before
