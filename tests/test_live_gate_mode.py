"""P2a T1：模式、根、预览判定（G-15）、测试守卫的自测。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import live_gate  # noqa: E402
import live_guard  # noqa: E402
from live_fx import HEALTH, MAIN, World  # noqa: E402


def _test_mode(tr: Path) -> live_gate.Mode:
    return live_gate.mode_from_env({"PUBLISH_SH_TEST_ROOT": str(tr)})


# ---------------------------------------------------------------- 模式

def test_pytest_without_test_root_refuses(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(live_gate.RefuseError, match="pytest"):
        live_gate.mode_from_env({"PATH": "/usr/bin"})


def test_euid_not_1000_refuses(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 999)
    with pytest.raises(live_gate.RefuseError, match="euid"):
        live_gate.mode_from_env({"PATH": "/usr/bin"})


@pytest.mark.parametrize("var", ["GMIA_LIVE_TEST_KILL_AT", "GMIA_LIVE_TEST_FAULT", "GMIA_LIVE_TEST_LIVESTATE_DIR",
                                 "LIVEPAGES_ROOT"])
def test_test_or_override_vars_in_production_refuse(var, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(live_gate.RefuseError, match=var):
        live_gate.mode_from_env({var: "x"})


def test_test_root_must_be_absolute():
    with pytest.raises(live_gate.RefuseError):
        live_gate.mode_from_env({"PUBLISH_SH_TEST_ROOT": "rel/x"})


@pytest.mark.skipif(os.geteuid() != 1000, reason="生产模式判定要 euid 1000（CI runner 不是）")
def test_production_mode_ignores_old_env_overrides_with_warn(tmp_path):
    """G-15「生产模式下忽略环境变量」：子进程（不在 pytest 下）只判定模式、不做任何 I/O。"""
    env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp"),
           "HEDGE_FUND_RESEARCH_SITE_ROOT": str(tmp_path), "HEDGE_FUND_RESEARCH_OUTPUT": str(tmp_path / "x.html"),
           "GMIA_PUBLISH_STATE_ROOT": str(tmp_path)}
    code = ("import sys; sys.path.insert(0, %r); import live_gate; m = live_gate.mode_from_env(); "
            "print('TEST' if m.test else 'PROD', len(m.warn), live_gate.deploy_root(m))") % str(REPO)
    r = subprocess.run([sys.executable, "-I", "-c", code], env=env, capture_output=True, text=True, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["PROD", "3", "/var/www/overview"]
    for k in ("HEDGE_FUND_RESEARCH_SITE_ROOT", "HEDGE_FUND_RESEARCH_OUTPUT", "GMIA_PUBLISH_STATE_ROOT"):
        assert f"WARN: 生产模式忽略环境变量 {k}" in r.stderr


def test_conftest_puts_session_in_test_mode():
    m = live_gate.mode_from_env()
    assert m.test
    tr = os.path.realpath(os.environ["PUBLISH_SH_TEST_ROOT"])
    for prod in ("/var/www", "/home/ubuntu/docs-site", "/home/ubuntu/.local/state"):
        assert not tr.startswith(prod) and not prod.startswith(tr)


def test_deploy_root_equals_livestate_roots(tmp_path):
    w = World(tmp_path, registry="legacy")
    m = live_gate.mode_from_env(w.env)
    assert live_gate.deploy_root(m) == Path(w.roots.deploy) == w.tr / "live" / "C"
    assert Path(w.roots.gmia_state) == w.tr / "live" / "gmia-state"
    assert Path(w.roots.registry_repo) == w.tr / "live" / "A"


# ---------------------------------------------------------------- 预览判定（G-15）

def test_preview_when_all_four_paths_outside(tmp_path):
    w = World(tmp_path, registry="legacy")
    out = tmp_path / "preview" / MAIN
    out.parent.mkdir()
    assert live_gate.is_live_target(_test_mode(w.tr), MAIN, out) is False


def test_fixed_target_in_c_is_live(tmp_path):
    w = World(tmp_path, registry="legacy")
    assert live_gate.is_live_target(_test_mode(w.tr), MAIN, w.c / MAIN) is True
    assert live_gate.is_live_target(_test_mode(w.tr), HEALTH, w.c / HEALTH) is True


def test_wrong_page_in_c_refuses(tmp_path):
    w = World(tmp_path, registry="legacy")
    m = _test_mode(w.tr)
    with pytest.raises(live_gate.RefuseError):
        live_gate.is_live_target(m, MAIN, w.c / HEALTH)      # 日报入口不能写健康页
    with pytest.raises(live_gate.RefuseError):
        live_gate.is_live_target(m, MAIN, w.c / "other.html")
    with pytest.raises(live_gate.RefuseError):
        live_gate.is_live_target(m, MAIN, w.c / "sub" / MAIN)


def test_both_links_to_outside_root_refuse(tmp_path):
    """请求路径在 C 下、两件都是指向根外的链接 → 生产校验 → 2。"""
    w = World(tmp_path, registry="legacy")
    out = tmp_path / "elsewhere"
    out.mkdir()
    for n in (MAIN, MAIN + ".gz"):
        (w.c / n).unlink()
        (out / n).write_text("x")
        os.symlink(out / n, w.c / n)
    with pytest.raises(live_gate.RefuseError, match="链接"):
        live_gate.is_live_target(_test_mode(w.tr), MAIN, w.c / MAIN)


def test_outside_path_linking_into_root_refuses(tmp_path):
    """请求路径在根外、解析后进 C → 生产校验（请求路径不是固定目标）→ 2。"""
    w = World(tmp_path, registry="legacy")
    d = tmp_path / "out"
    d.mkdir()
    os.symlink(w.c / MAIN, d / MAIN)
    with pytest.raises(live_gate.RefuseError):
        live_gate.is_live_target(_test_mode(w.tr), MAIN, d / MAIN)


def test_only_gz_crosses_into_root_refuses(tmp_path):
    w = World(tmp_path, registry="legacy")
    d = tmp_path / "out"
    d.mkdir()
    os.symlink(w.c / (MAIN + ".gz"), d / (MAIN + ".gz"))
    with pytest.raises(live_gate.RefuseError):
        live_gate.is_live_target(_test_mode(w.tr), MAIN, d / MAIN)


def test_gz_is_link_refuses(tmp_path):
    w = World(tmp_path, registry="legacy")
    (w.c / (MAIN + ".gz")).unlink()
    (tmp_path / "g").write_bytes(b"x")
    os.symlink(tmp_path / "g", w.c / (MAIN + ".gz"))
    with pytest.raises(live_gate.RefuseError, match="链接"):
        live_gate.is_live_target(_test_mode(w.tr), MAIN, w.c / MAIN)


def test_c_root_symlink_refuses(tmp_path):
    w = World(tmp_path, registry="legacy")
    real = tmp_path / "realC"
    os.rename(w.c, real)
    os.symlink(real, w.c)
    with pytest.raises(live_gate.RefuseError):
        live_gate.is_live_target(_test_mode(w.tr), MAIN, w.c / MAIN)


def test_test_mode_never_targets_real_production_root(tmp_path):
    m = _test_mode(tmp_path / "tr")
    with pytest.raises(live_gate.RefuseError, match="生产根"):
        live_gate.is_live_target(m, MAIN, Path("/var/www/overview") / MAIN)


def test_link_from_preview_dir_to_real_production_refuses(tmp_path):
    m = _test_mode(tmp_path / "tr")
    os.symlink("/var/www/overview/" + MAIN, tmp_path / MAIN)
    with pytest.raises(live_gate.RefuseError, match="生产根"):
        live_gate.is_live_target(m, MAIN, tmp_path / MAIN)


# ---------------------------------------------------------------- 测试守卫自测

@pytest.mark.parametrize("target", [
    "/home/ubuntu/.local/state/gmia-audit-selftest-nodir/x",
    "/var/www/overview/gmia-audit-selftest-nodir/x",
    "/home/ubuntu/docs-site/gmia-audit-selftest-nodir/x",
    "/home/ubuntu/.local/lib/livepub/gmia-audit-selftest-nodir/x",
])
def test_audit_hook_blocks_production_writes(target):
    """父目录故意不存在：守卫若失效，open 也只会 FileNotFoundError，生产上不会多出文件。"""
    with pytest.raises(live_guard.ProductionWriteBlocked):
        open(target, "w")
    with pytest.raises(live_guard.ProductionWriteBlocked):
        os.open(target, os.O_WRONLY | os.O_CREAT, 0o600)
    with pytest.raises(live_guard.ProductionWriteBlocked):
        os.mkdir(target)
    with pytest.raises(live_guard.ProductionWriteBlocked):
        os.replace("/nonexistent-gmia-selftest", target)


def test_audit_hook_allows_reads_and_tmp_writes(tmp_path):
    p = tmp_path / "ok"
    p.write_text("x")
    assert p.read_text() == "x"
    if os.path.exists("/var/www/overview"):
        os.listdir("/var/www/overview")             # 读不拦


def test_audit_hook_blocks_production_checkout_when_running_elsewhere():
    if os.path.realpath(REPO) == "/home/ubuntu/hedge-fund-research":
        pytest.skip("在生产检出里跑：生产检出由原有指纹守卫管")
    with pytest.raises(live_guard.ProductionWriteBlocked):
        open("/home/ubuntu/hedge-fund-research/gmia-audit-selftest-nodir/x", "w")
