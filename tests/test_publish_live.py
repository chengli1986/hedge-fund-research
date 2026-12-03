"""publish.publish_live（live-pages P2a，设计 V0.7 §2.4、§2.6、§6.1）。

旧版（site-publish 第 3 期）的锁、备份、记录都是「尽力而为、照发」；P2a 起写线上必须过 GMIA 锁、闸门与 15 步，
任何一步不成立都按 §2.6 的码退出，不再照发。本文件逐条反转旧断言（旧用例名在各条 docstring 里注明），
其余发布语义由 tests/test_live_publish*.py 覆盖。全部只写 tmp 测试根。
"""
from __future__ import annotations

import collections
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import live_publish as lp  # noqa: E402
import publish  # noqa: E402
from live_fx import HEALTH, MAIN, World  # noqa: E402

SRC = ("a" * 40, None)


@pytest.fixture
def w(tmp_path):
    w = World(tmp_path)
    for p in (MAIN, HEALTH):
        assert lp.baseline_page(p, allow_absent=False, consent="t", wait_s=5, env=w.env).rc == 0
    return w


def live(w: World, html: str = "<html>NEW</html>", **env):
    return publish.publish_live(w.c / MAIN, html, source=SRC, env={**w.env, **env}, wait_s=1)


class _Hung(BaseException):
    pass


@pytest.fixture
def bounded():
    import signal

    def _raise(signum, frame):
        raise _Hung("调用挂住超过上限")
    old = signal.signal(signal.SIGALRM, _raise)
    signal.alarm(10)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, old)


def test_old_env_driven_state_root_is_gone():
    """旧 test_state_root_is_redirected_in_tests：状态根不再由 GMIA_PUBLISH_STATE_ROOT 决定，常量不再存在。"""
    assert not hasattr(publish, "GMIA_STATE_ROOT") and not hasattr(publish, "_default_state_root")
    assert publish.SITE_ROOT == Path("/var/www/overview")
    assert os.environ.get("PUBLISH_SH_TEST_ROOT")


def test_preview_path_goes_straight_to_publish_html(w, tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(publish, "publish_html", lambda p, h: called.append(p) or p)
    out = w.tr / "preview" / MAIN
    r = publish.publish_live(out, "<html>x</html>", env=w.env)
    assert r.rc == 0 and r.preview and called == [out]
    assert not list((w.sd(MAIN) / "runs").glob("*.json"))


def test_preview_failure_propagates(w, monkeypatch):
    monkeypatch.setenv("PUBLISH_SH_TEST_ROOT", str(w.tr))
    (w.tr / "preview").mkdir(exist_ok=True)
    out = w.tr / "preview" / "no-such-dir-is-a-file"
    out.write_text("x")
    with pytest.raises(OSError):
        publish.publish_live(out / MAIN, "<html>x</html>", env=w.env)


def test_live_publish_writes_c_and_record(w):
    r = live(w)
    assert r.rc == 0 and not r.preview
    assert (w.c / MAIN).read_text() == "<html>NEW</html>"
    assert w.records(MAIN)[-1]["result"] == "done"


def test_lock_busy_returns_5(bounded, w):
    """旧 test_lock_busy_still_publishes_and_warns、test_no_wait_on_busy_lock：锁忙不再照发；等满 wait_s 后 5。"""
    import fcntl
    fd = os.open(w.roots.gmia_lock, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        t0 = time.monotonic()
        r = live(w)
        assert r.rc == 5 and time.monotonic() - t0 >= 0.9
    finally:
        os.close(fd)
    assert (w.c / MAIN).read_bytes() == b"<html>main old</html>\n"


def test_unusable_state_dir_returns_2(w):
    """旧 test_unwritable_state_root_still_publishes：状态目录不合格 → 2，C 不动。"""
    os.chmod(w.sd(MAIN), 0o755)
    assert live(w).rc == 2
    os.chmod(w.sd(MAIN), 0o700)
    assert (w.c / MAIN).read_bytes() == b"<html>main old</html>\n"


def test_backup_failure_returns_5(w):
    """旧 test_backup_failure_does_not_block：备份失败 → 5。"""
    assert live(w, GMIA_LIVE_TEST_FAULT="backup:28").rc == 5
    assert (w.c / MAIN).read_bytes() == b"<html>main old</html>\n"


def test_disk_low_returns_5(w, monkeypatch):
    """旧 test_backup_skipped_when_disk_low、test_inode_shortage_skips_backup：空间或 inode 不足 → 5。"""
    VFS = collections.namedtuple("VFS", "f_bavail f_frsize f_favail")
    monkeypatch.setattr(lp.os, "statvfs", lambda p: VFS(1, 4096, 10 ** 7))
    assert live(w).rc == 5
    monkeypatch.setattr(lp.os, "statvfs", lambda p: VFS(10 ** 9, 4096, 5))
    assert live(w).rc == 5


def test_symlinked_output_into_site_root_refuses(w, tmp_path):
    """旧 test_symlinked_output_into_site_root_is_live：请求路径在根外、解析进 C → 2（不是固定目标）。"""
    alias = tmp_path / "alias"
    os.symlink(w.c, alias)
    r = publish.publish_live(alias / MAIN, "<html>A</html>", env=w.env)
    assert r.rc == 2


def test_gz_pointing_elsewhere_refuses(w, tmp_path):
    """旧 test_gz_pointing_elsewhere_falls_back_to_plain_publish：.gz 是链接 → 2，不再退回裸写。"""
    (w.c / (MAIN + ".gz")).unlink()
    (tmp_path / "g").write_bytes(b"x")
    os.symlink(tmp_path / "g", w.c / (MAIN + ".gz"))
    assert live(w).rc == 2
    assert (tmp_path / "g").read_bytes() == b"x"


def test_lock_fifo_returns_5_without_hanging(bounded, w):
    """旧 test_lock_fifo_does_not_hang：锁文件是 FIFO → 打不开 → 5，不卡。"""
    os.unlink(w.roots.gmia_lock)
    os.mkfifo(w.roots.gmia_lock)
    assert live(w).rc == 5


def test_records_fifo_refuses_without_hanging(bounded, w):
    """旧 test_records_fifo_does_not_hang：records.jsonl 是 FIFO → 读不出 → 2，不卡。"""
    rec = w.sd(MAIN) / "records.jsonl"
    rec.unlink()
    os.mkfifo(rec)
    assert live(w).rc == 2


def test_keyboard_interrupt_releases_lock(w, monkeypatch):
    """旧 test_keyboard_interrupt_during_backup_releases_lock：中断照常上传，锁已释放，下一次立刻拿到。"""
    def stop(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(lp, "make_backup", stop)
    with pytest.raises(KeyboardInterrupt):
        live(w)
    monkeypatch.undo()
    t0 = time.monotonic()
    assert live(w).rc == 0 and time.monotonic() - t0 < 1


def test_records_are_one_ascii_line_each(w):
    """旧 test_record_is_one_full_line_each、test_records_are_pure_ascii…：每次一行纯 ASCII JSON。"""
    for i in range(3):
        assert live(w, f"<html>页面 {i}</html>").rc == 0
    raw = (w.sd(MAIN) / "records.jsonl").read_bytes()
    raw.decode("ascii")
    lines = raw.splitlines()
    assert len(lines) == 4 and all(json.loads(x)["page"] == MAIN for x in lines)


def test_record_after_partial_line_is_6(w):
    """旧 test_record_after_partial_line_is_still_parseable：残行不再被「补换行」掩过去 → 6（交给 resolve）。"""
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write(b'{"partial')
    assert live(w).rc == 6


def test_health_page_target_through_publish_live(w):
    r = publish.publish_live(w.c / HEALTH, "<html>H</html>", page=HEALTH, wait_s=lp.WAIT_HEALTH, source=SRC,
                             env=w.env)
    assert r.rc == 0
    assert w.records(HEALTH)[-1]["result"] == "done"


def test_main_entry_page_cannot_write_health_target(w):
    assert publish.publish_live(w.c / HEALTH, "<html>H</html>", source=SRC, env=w.env).rc == 2


def test_import_does_not_touch_pwd_or_state(tmp_path):
    """旧 test_missing_ubuntu_account_does_not_break_import：import publish 不再解析账户、不建状态目录。"""
    code = ("import sys, pwd; pwd.getpwnam = lambda n: (_ for _ in ()).throw(KeyError(n)); "
            "sys.path.insert(0, %r); import publish; print('ok')") % str(REPO)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=tmp_path)
    assert r.stdout.strip() == "ok", r.stderr
