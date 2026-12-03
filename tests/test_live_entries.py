"""P2a T5：两个入口（publish.py、publish_health.py）的码与 WARN（G-10、G-19），以及 docs-site 同步已删除。"""
from __future__ import annotations

import io
import re
import sys
import tokenize
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))
import live_publish as lp  # noqa: E402
import publish  # noqa: E402
import publish_health  # noqa: E402
from live_fx import HEALTH, MAIN, World  # noqa: E402


@pytest.fixture
def w(tmp_path, monkeypatch):
    w = World(tmp_path)
    for p in (MAIN, HEALTH):
        assert lp.baseline_page(p, allow_absent=False, consent="t", wait_s=5, env=w.env).rc == 0
    monkeypatch.setenv("PUBLISH_SH_TEST_ROOT", str(w.tr))
    monkeypatch.delenv("HEDGE_FUND_RESEARCH_OUTPUT", raising=False)
    monkeypatch.setattr(publish, "load_articles", lambda: [])
    monkeypatch.setattr(publish, "generate_html", lambda arts: "<html>generated</html>")
    monkeypatch.setattr(publish, "_precheck", lambda html, arts: [])
    return w


def _code_only(path: Path) -> str:
    """去掉注释与字符串后的源码（docstring、帮助文字里的历史说明不算代码路径）。"""
    out = []
    with open(path, "rb") as f:
        for tok in tokenize.tokenize(f.readline):
            if tok.type in (tokenize.COMMENT, tokenize.STRING, tokenize.ENCODING):
                continue
            out.append(tok.string)
    return " ".join(out)


# ---------------------------------------------------------------- publish.py

def test_main_default_target_in_test_mode_is_test_c(w):
    assert publish.main([]) == 0
    assert (w.c / MAIN).read_text() == "<html>generated</html>"
    rec = w.records(MAIN)[-1]
    assert rec["result"] == "done" and rec["source_repo"] == "hedge-fund-research"


def test_main_precheck_failure_is_4_before_lock(w, monkeypatch):
    monkeypatch.setattr(publish, "_precheck", lambda html, arts: ["x: y"])
    before = sorted(p.name for p in (w.sd(MAIN) / "runs").iterdir())
    assert publish.main([]) == publish.PRECHECK_FAILED == 4
    assert sorted(p.name for p in (w.sd(MAIN) / "runs").iterdir()) == before     # 没有运行，没拿锁
    assert (w.c / MAIN).read_bytes() == b"<html>main old</html>\n"


@pytest.mark.parametrize("setup,rc", [("legacy", 2), ("ticket", 2), ("stop", 6), ("lock", 5)])
def test_main_returns_engine_code(w, setup, rc):
    import fcntl
    import os
    fd = None
    if setup == "legacy":
        w.set_registry("legacy")
    elif setup == "ticket":
        w.write_ticket("open")
    elif setup == "stop":
        (w.sd(MAIN) / "STOP").write_text("x")
    else:
        fd = os.open(w.roots.gmia_lock, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        lp.WAIT_PUBLISH, saved = 0.3, lp.WAIT_PUBLISH
    try:
        assert publish.main([]) == rc
    finally:
        if fd is not None:
            os.close(fd)
            lp.WAIT_PUBLISH = saved
    assert (w.c / MAIN).read_bytes() == b"<html>main old</html>\n"


def test_main_record_failure_is_7(w, monkeypatch):
    monkeypatch.setenv("GMIA_LIVE_TEST_FAULT", "record_append:5")
    assert publish.main([]) == 7
    assert (w.c / MAIN).read_text() == "<html>generated</html>"


def test_main_zero_with_warn_prints_warn(w, monkeypatch, capsys):
    """G-19：0＋WARN 原样可见、退出 0。"""
    monkeypatch.setenv("GMIA_LIVE_TEST_FAULT", "done_phase:5")
    assert publish.main([]) == 0
    assert "WARN: 已发布，日志待结案" in capsys.readouterr().err


def test_main_honours_output_env_only_in_test_mode(w, monkeypatch, tmp_path):
    out = w.tr / "preview" / "pv" / MAIN
    out.parent.mkdir(parents=True)
    monkeypatch.setenv("HEDGE_FUND_RESEARCH_OUTPUT", str(out))
    assert publish.main([]) == 0
    assert out.read_text() == "<html>generated</html>"
    assert (w.c / MAIN).read_bytes() == b"<html>main old</html>\n"


def test_main_never_writes_docs_site(w, monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / "docs-site" / "pages").mkdir(parents=True)
    monkeypatch.setattr(publish.Path, "home", classmethod(lambda cls: home))
    assert publish.main([]) == 0
    assert not list((home / "docs-site" / "pages").iterdir())


@pytest.mark.parametrize("path", ["publish.py", "scripts/publish_health.py"])
def test_no_code_path_writes_or_pushes_docs_site(path):
    code = _code_only(REPO / path)
    assert "sync_docs_site" not in code and "DOCS_SYNC_FAILED" not in code and "DOCS_PAGE_RELPATH" not in code
    assert not re.search(r"docs-site|docs_site", code)
    src = (REPO / path).read_text()
    assert not re.search(r'["\']push["\']', src)


# ---------------------------------------------------------------- publish_health.py（G-10）

@pytest.mark.parametrize("pub_rc,stale,want", [
    (0, False, 0), (0, True, 1), (2, True, 2), (5, True, 5), (6, False, 6), (7, True, 7),
    (3, False, 6), (1, False, 6), (4, True, 6), (9, True, 6)])
def test_health_exit_priority(pub_rc, stale, want):
    assert publish_health.combined_exit(pub_rc, 1 if stale else 0) == want


def _health_inputs(monkeypatch, stale: bool):
    real = publish_health.build_health

    def fake_build(**kw):
        h = real(**kw)
        h["stale"] = [{"input": "probe", "age_hours": "99h"}] if stale else []
        return h
    monkeypatch.setattr(publish_health, "build_health", fake_build)


def test_health_main_publishes_through_engine(w, monkeypatch):
    _health_inputs(monkeypatch, stale=False)
    assert publish_health.main([]) == 0
    assert w.records(HEALTH)[-1]["result"] == "done"
    assert (w.c / HEALTH).read_bytes().startswith(b"<!")


def test_health_main_stale_is_1_but_page_published(w, monkeypatch):
    _health_inputs(monkeypatch, stale=True)
    assert publish_health.main([]) == 1
    assert w.records(HEALTH)[-1]["result"] == "done"


def test_health_main_publish_failure_outranks_stale(w, monkeypatch):
    _health_inputs(monkeypatch, stale=True)
    w.write_ticket("drained", pages=(HEALTH,))
    assert publish_health.main([]) == 2


def test_health_main_zero_with_warn_prints_it(w, monkeypatch, capsys):
    _health_inputs(monkeypatch, stale=False)
    monkeypatch.setenv("GMIA_LIVE_TEST_FAULT", "done_phase:5")
    assert publish_health.main([]) == 0
    assert "WARN: 已发布，日志待结案" in capsys.readouterr().err


def test_health_uses_20s_lock_wait(w, monkeypatch):
    seen = {}
    real = publish.publish_live

    def spy(*a, **k):
        seen.update(k)
        return real(*a, **k)
    monkeypatch.setattr(publish, "publish_live", spy)
    _health_inputs(monkeypatch, stale=False)
    assert publish_health.main([]) == 0
    assert seen["wait_s"] == 20.0 and seen["page"] == HEALTH


def test_health_preview_out_dir(w, monkeypatch, tmp_path):
    _health_inputs(monkeypatch, stale=False)
    out = w.tr / "preview" / "pv"
    out.mkdir(parents=True)
    assert publish_health.main(["--out", str(out)]) == 0
    assert (out / HEALTH).exists()
    assert w.records(HEALTH)[-1]["result"] == "baseline"
