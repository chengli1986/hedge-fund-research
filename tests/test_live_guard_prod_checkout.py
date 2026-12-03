"""Codex r1 M8：在（合成的）生产检出里跑 pytest——与月度 profile-refresh、每晚 nightly 同样的命令——时，测试写检出的
跟踪文件与 .git 必须被拦；只放开 pytest 自己的 __pycache__、.pytest_cache。另核目录 fd 形式的写也被拦。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests"))
import live_guard  # noqa: E402

INNER = '''from pathlib import Path
import os
R = Path(__file__).resolve().parents[1]

def test_write_tracked_file():
    (R / "publish.py").write_text("changed by a test")

def test_write_git_dir():
    (R / ".git" / "config").write_text("x")

def test_write_pycache_is_allowed():
    d = R / "tests" / "__pycache__"
    d.mkdir(exist_ok=True)
    (d / "x.pyc").write_bytes(b"x")

def test_dir_fd_rename_into_checkout():
    (R / "tests" / "__pycache__").mkdir(exist_ok=True)
    src = R / "tests" / "__pycache__" / "y"
    src.write_bytes(b"y")
    fd = os.open(R, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.rename("tests/__pycache__/y", "planted.py", src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        os.close(fd)
'''


@pytest.fixture
def checkout(tmp_path):
    repo = tmp_path / "prod-checkout"
    (repo / "tests").mkdir(parents=True)
    shutil.copy(REPO / "tests" / "conftest.py", repo / "tests" / "conftest.py")
    shutil.copy(REPO / "tests" / "live_guard.py", repo / "tests" / "live_guard.py")
    (repo / "live_publish.py").write_text("# marks a real checkout: the guard is mandatory\n")
    (repo / "publish.py").write_text("ORIGINAL\n")
    (repo / "tests" / "test_inner.py").write_text(INNER)
    (repo / "tests" / "test_live_dummy.py").write_text(
        "from pathlib import Path\n"
        "def test_would_write():\n"
        "    (Path(__file__).resolve().parents[1] / 'publish.py').write_text('live test wrote')\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo


def _run(repo: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "PUBLISH_SH_TEST_ROOT"))}
    env["GMIA_LIVE_GUARD_PROD_CHECKOUT"] = str(repo)
    return subprocess.run([sys.executable, "-m", "pytest", "tests/", "-q", "-p", "no:cacheprovider", "-rA"],
                          cwd=repo, env=env, capture_output=True, text=True, timeout=300)


def test_tracked_files_and_git_dir_are_protected_in_production_checkout(checkout):
    r = _run(checkout)
    out = r.stdout + r.stderr
    assert "FAILED tests/test_inner.py::test_write_tracked_file" in out, out[-3000:]
    assert "FAILED tests/test_inner.py::test_write_git_dir" in out, out[-3000:]
    assert "FAILED tests/test_inner.py::test_dir_fd_rename_into_checkout" in out, out[-3000:]
    assert "PASSED tests/test_inner.py::test_write_pycache_is_allowed" in out, out[-3000:]
    assert "SKIPPED" in out and "test_live_dummy.py" in out and "生产检出里不跑实时页写入类用例" in out, out[-3000:]
    assert (checkout / "publish.py").read_text() == "ORIGINAL\n"
    assert not (checkout / "planted.py").exists()


def test_real_checkout_without_guard_file_fails_loudly(checkout):
    os.unlink(checkout / "tests" / "live_guard.py")
    r = _run(checkout)
    assert r.returncode != 0
    assert "live_guard" in r.stdout + r.stderr


def test_guard_resolves_dir_fd_paths(tmp_path):
    """本进程：目录 fd＋相对名指向受保护目录时也被拦（目录 fd 解析到受保护路径）。"""
    target = live_guard.HOME / ".local" / "state"
    if not target.is_dir():
        pytest.skip("本机没有 ~/.local/state")
    # 父目录故意不存在：守卫若失效，mkdir 也只会 FileNotFoundError，生产上不会多出东西
    # （12-03 第一次红跑用的是存在的父目录，真在 ~/.local/state 建出了空目录，已 rmdir 并改成这样）
    fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(live_guard.ProductionWriteBlocked):
            os.mkdir("gmia-guard-selftest-nodir/sub", dir_fd=fd)
    finally:
        os.close(fd)
    assert not (target / "gmia-guard-selftest-nodir").exists()
