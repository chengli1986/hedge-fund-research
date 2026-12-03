"""Codex P2a 代码 r1：D2（月度草稿移动失败不能报回滚成功）、D5（日报诊断不执行非法 pin）。"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

import test_wrapper_profile_refresh as twr

REPO = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- D2

def test_d2_draft_move_failure_stops_republish_and_keeps_backup(tmp_path):
    repo, env = twr._sandbox(tmp_path, tests_pass=True)
    twr._counted(tmp_path, env, [4, 0])
    (repo / "pending_profiles" / "rolled_back").write_text("not a directory")   # mkdir/mv 必失败
    r = twr._run(repo, env)
    assert r.returncode == 1
    assert twr._calls(tmp_path) == 1, "草稿没移走就不能当作回滚成功去重发"
    assert twr._backup(repo), "BACKUP_DIR 必须保留"
    flagged = twr._summary(repo)["flagged"]
    assert "rolled back" not in flagged.split("RESTORE FAILED")[0] or "RESTORE FAILED" in flagged
    assert "applied/kkr.refresh.json" in flagged or "草稿" in flagged


def test_d2_existing_rolled_back_draft_is_not_overwritten(tmp_path):
    repo, env = twr._sandbox(tmp_path, tests_pass=True)
    twr._counted(tmp_path, env, [4, 0])
    old = repo / "pending_profiles" / "rolled_back"
    old.mkdir(parents=True)
    (old / "kkr.refresh.json").write_text("HISTORY\n")
    r = twr._run(repo, env)
    assert r.returncode == 1
    assert (old / "kkr.refresh.json").read_text() == "HISTORY\n"
    assert len(list(old.glob("kkr.refresh*.json"))) == 2


# ---------------------------------------------------------------- D5

def _daily(tmp_path, pin_text: str) -> tuple[str, Path]:
    home = tmp_path / "home"
    repo = home / "hedge-fund-research"
    (repo / "scripts").mkdir(parents=True)
    (repo / "config").mkdir()
    (repo / "config" / ".last_validated").touch()
    for n in ("fetch_articles.py", "fetch_content.py", "analyze_articles.py"):
        (repo / n).write_text("import sys; sys.exit(0)\n")
    (repo / "publish.py").write_text("import sys; sys.exit(6)\n")
    for n in ("tag_articles.py", "refine_dates.py", "check_dashboard_html.py"):
        (repo / "scripts" / n).write_text("import sys; sys.exit(0)\n")
    (repo / "livepub.pin").write_text(pin_text)
    p = subprocess.run(["bash", str(REPO / "run_pipeline.sh")], capture_output=True, text=True,
                       env=dict(os.environ, HOME=str(home)), timeout=60)
    return p.stdout + p.stderr, repo


def test_d5_diagnostic_does_not_run_a_pin_outside_the_release_layout(tmp_path):
    evil = tmp_path / "evil.py"
    marker = tmp_path / "evil-ran"
    evil.write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    out, _ = _daily(tmp_path, str(evil) + "\n")
    assert not marker.exists(), out
    assert "诊断不可用" in out and "Stage4:pending" in out


def test_d5_diagnostic_never_executes_pin_content_even_in_release_layout(tmp_path):
    """r2 D5：版式相符但不在安装根的替身也不执行——诊断只走 live_gate.diagnose() 的可信加载。"""
    rel = tmp_path / "lib" / "releases" / ("a" * 40) / "tools" / "livepub"
    rel.mkdir(parents=True)
    marker = tmp_path / "diag-ran"
    (rel / "livepub.py").write_text(f"import sys; open({str(marker)!r}, 'w').write(' '.join(sys.argv[1:]))\n")
    out, _ = _daily(tmp_path, str(rel / "livepub.py") + "\n")
    assert not marker.exists(), out
    assert "诊断不可用" in out


# ---------------------------------------------------------------- D5（Codex r3）：真实加载入口

def _daily_real_gate(tmp_path, pin_text: str | None, *, test_mode: bool) -> tuple[str, Path]:
    """同 _daily，但检出里放**真的** live_gate.py（不是缺件导致的导入失败），诊断走它的 load()。
    生产模式：去掉 pytest 与测试变量，让 mode_from_env 真进入生产分支，在 pin 校验处被拒（不读任何生产文件以外的东西）。"""
    import shutil
    home = tmp_path / "home"
    repo = home / "hedge-fund-research"
    _daily_layout(repo)
    shutil.copy(REPO / "live_gate.py", repo / "live_gate.py")
    if pin_text is not None:
        (repo / "livepub.pin").write_text(pin_text)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PYTEST_", "PUBLISH_SH_TEST_ROOT", "GMIA_LIVE_TEST_", "LIVEPAGES_"))}
    env["HOME"] = str(home)
    if test_mode:
        env["PUBLISH_SH_TEST_ROOT"] = str(tmp_path / "tr")
        env["GMIA_LIVE_TEST_LIVESTATE_DIR"] = str(REPO / "tests" / "vendor" / "livepub-33194de5" / "tools" / "livepub")
    p = subprocess.run(["bash", str(REPO / "run_pipeline.sh")], capture_output=True, text=True, env=env, timeout=120)
    return p.stdout + p.stderr, repo


def _daily_layout(repo: Path) -> None:
    (repo / "scripts").mkdir(parents=True)
    (repo / "config").mkdir()
    (repo / "config" / ".last_validated").touch()
    for n in ("fetch_articles.py", "fetch_content.py", "analyze_articles.py"):
        (repo / n).write_text("import sys; sys.exit(0)\n")
    (repo / "publish.py").write_text("import sys; sys.exit(6)\n")
    for n in ("tag_articles.py", "refine_dates.py", "check_dashboard_html.py"):
        (repo / "scripts" / n).write_text("import sys; sys.exit(0)\n")


@pytest.mark.skipif(os.geteuid() != 1000, reason="生产模式要求 euid=1000（CI runner 不是）")
def test_d5_r3_external_pin_refused_by_real_loader(tmp_path):
    rel = tmp_path / "lib" / "releases" / ("a" * 40) / "tools" / "livepub"
    rel.mkdir(parents=True)
    marker = tmp_path / "diag-ran"
    (rel / "livepub.py").write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    out, _ = _daily_real_gate(tmp_path, str(rel / "livepub.py") + "\n", test_mode=False)
    assert not marker.exists(), out
    assert "诊断不可用（RefuseError: livepub.pin 不在" in out and "releases/ 下" in out, out
    assert "import" not in out.split("诊断不可用", 1)[1].split("\n", 1)[0], out    # 不是导入失败


def test_d5_r3_test_mode_diagnose_prints_status_json_via_real_loader(tmp_path):
    out, _ = _daily_real_gate(tmp_path, None, test_mode=True)
    assert "Stage4:pending" in out, out
    assert "诊断不可用" not in out, out
    start = out.index("{")
    obj, _end = __import__("json").JSONDecoder().raw_decode(out[start:])
    assert isinstance(obj, dict) and "pages" in obj, out                   # 固定版本 status --json 的输出
    assert "诊断完成（status rc=" in out, out
