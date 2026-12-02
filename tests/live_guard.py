"""测试不写生产路径的进程内守卫（P2a 任务书实现选择第 13 条）。

conftest 在会话开始时装一个 sys.addaudithook：open（写方式）、os.rename/replace/remove/mkdir/rmdir/symlink/link/
chmod/chown/truncate/utime、shutil.* 的目标解析后落在下列生产路径下就抛 ProductionWriteBlocked。
本进程内拦截，不受生产定时任务并发写的干扰；子进程靠 PUBLISH_SH_TEST_ROOT 继承进测试模式（GMIA 新代码
在测试模式只写测试根）。

~/hedge-fund-research（生产检出）只在本次测试不是从它里面跑时才拦：每晚 gmia-nightly-test、每月
profile-refresh 就在生产检出里跑 pytest，那时 pytest 自己要写 .pytest_cache、__pycache__，检出里的数据目录
由 conftest 原有的指纹守卫（_no_production_writes）管。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

HOME = Path("/home/ubuntu")
REPO = Path(__file__).resolve().parents[1]


class ProductionWriteBlocked(RuntimeError):
    pass


def blocked_roots() -> list[str]:
    roots = [Path("/var/www/overview"), HOME / "docs-site", HOME / ".local" / "state",
             HOME / ".local" / "lib" / "livepub"]
    prod_checkout = HOME / "hedge-fund-research"
    if os.path.realpath(REPO) != os.path.realpath(prod_checkout):
        roots.append(prod_checkout)
    out = []
    for r in roots:
        out.append(str(r))
        rp = os.path.realpath(r)
        if rp != str(r):
            out.append(rp)
    return out


_BLOCKED: list[str] = []
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_PATH_EVENTS = {
    "os.rename": (0, 1), "os.replace": (0, 1), "os.remove": (0,), "os.mkdir": (0,), "os.rmdir": (0,),
    "os.symlink": (1,), "os.link": (1,), "os.chmod": (0,), "os.chown": (0,), "os.truncate": (0,),
    "os.utime": (0,), "shutil.rmtree": (0,), "shutil.copyfile": (0, 1), "shutil.copytree": (0, 1),
    "shutil.move": (0, 1), "shutil.make_archive": (0,), "shutil.chown": (0,),
}


def _hit(p) -> str | None:
    if isinstance(p, int) or p is None:
        return None
    try:
        s = os.fsdecode(p)
    except Exception:  # noqa: BLE001
        return None
    a = os.path.abspath(s)
    cands = {a}
    try:
        cands.add(os.path.realpath(a))
    except Exception:  # noqa: BLE001
        pass
    for c in cands:
        for r in _BLOCKED:
            if c == r or c.startswith(r.rstrip("/") + "/"):
                return c
    return None


def _hook(event: str, args: tuple) -> None:
    if event == "open":
        try:
            path, mode, flags = args[0], args[1], args[2]
        except Exception:  # noqa: BLE001
            return
        writing = False
        if isinstance(mode, str) and any(ch in mode for ch in "wax+"):
            writing = True
        if isinstance(flags, int) and flags & _WRITE_FLAGS:
            writing = True
        if writing:
            h = _hit(path)
            if h:
                raise ProductionWriteBlocked(f"测试试图写生产路径（open）：{h}")
        return
    idx = _PATH_EVENTS.get(event)
    if idx is None:
        return
    for i in idx:
        if i < len(args):
            h = _hit(args[i])
            if h:
                raise ProductionWriteBlocked(f"测试试图写生产路径（{event}）：{h}")


_INSTALLED = False


def install() -> None:
    global _INSTALLED
    if _INSTALLED:
        return
    _BLOCKED[:] = blocked_roots()
    sys.addaudithook(_hook)
    _INSTALLED = True


# ---- 会话首尾指纹（这些路径生产上没有定时写入者）。不对 /var/www/overview 做（nightly 与 gmia-daily 相邻会误报）
FINGERPRINT_PATHS = (HOME / ".local" / "lib" / "livepub", HOME / "docs-site" / "metadata" / "live-pages.json",
                     HOME / ".local" / "state" / "live-pages" / "handover-tickets")


def fingerprint() -> dict[str, tuple]:
    out: dict[str, tuple] = {}
    for top in FINGERPRINT_PATHS:
        try:
            st = os.lstat(top)
        except OSError:
            out[str(top)] = ("absent",)
            continue
        out[str(top)] = (st.st_ino, st.st_mtime_ns, st.st_size)
        if top.is_dir() and not top.is_symlink():
            for dp, dns, fns in os.walk(top):
                for n in dns + fns:
                    p = os.path.join(dp, n)
                    try:
                        s = os.lstat(p)
                        out[p] = (s.st_ino, s.st_mtime_ns, s.st_size)
                    except OSError:
                        out[p] = ("gone",)
    return out
