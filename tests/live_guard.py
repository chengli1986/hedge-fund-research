"""测试不写生产路径的进程内守卫（P2a 任务书实现选择第 13 条）。

conftest 在会话开始时装一个 sys.addaudithook：open（写方式）、os.rename/replace/remove/mkdir/rmdir/symlink/link/
chmod/chown/truncate/utime、shutil.* 的目标解析后落在下列生产路径下就抛 ProductionWriteBlocked。
本进程内拦截，不受生产定时任务并发写的干扰；子进程靠 PUBLISH_SH_TEST_ROOT 继承进测试模式（GMIA 新代码
在测试模式只写测试根）。

~/hedge-fund-research（生产检出）一律受保护（含跟踪文件与 .git）。每晚 gmia-nightly-test、每月 profile-refresh
就在生产检出里跑 pytest，所以只放开路径里含 __pycache__ 或 .pytest_cache 的写（pytest 与 import 自己的缓存）。
GMIA_LIVE_GUARD_PROD_CHECKOUT 可再加一个「生产检出」（只增不减，供自测用合成检出复现月度命令）。
目录 fd 形式的写（os.rename(..., src_dir_fd=…) 等）按 /proc/self/fd 解析后再判。open 事件不带 dir_fd，
相对路径按 cwd 解析——这是审计钩子的已知局限，子进程与 dir_fd 的 open 靠测试模式（PUBLISH_SH_TEST_ROOT）约束。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

HOME = Path("/home/ubuntu")
REPO = Path(__file__).resolve().parents[1]


class ProductionWriteBlocked(RuntimeError):
    pass


def checkout_roots() -> list[Path]:
    out = [HOME / "hedge-fund-research"]
    extra = os.environ.get("GMIA_LIVE_GUARD_PROD_CHECKOUT", "")
    if extra and os.path.isabs(extra):
        out.append(Path(extra))
    return out


def _both(paths) -> list[str]:
    out = []
    for r in paths:
        out.append(str(r))
        rp = os.path.realpath(r)
        if rp != str(r):
            out.append(rp)
    return out


def blocked_roots() -> list[str]:
    return _both([Path("/var/www/overview"), HOME / "docs-site", HOME / ".local" / "state",
                  HOME / ".local" / "lib" / "livepub"])


_CACHE_PARTS = {"__pycache__", ".pytest_cache"}
_DATA_DIRS = {"logs", "data", "content", "pending_profiles"}
_CHECKOUTS: list[str] = []


_BLOCKED: list[str] = []
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
# 事件 → [(路径参数下标, 对应 dir_fd 参数下标或 None)]（参数顺序见 CPython 审计事件表）
_PATH_EVENTS = {
    "os.rename": [(0, 2), (1, 3)], "os.replace": [(0, 2), (1, 3)], "os.remove": [(0, 1)],
    "os.mkdir": [(0, 2)], "os.rmdir": [(0, 1)], "os.symlink": [(1, 2)], "os.link": [(1, 3)],
    "os.chmod": [(0, 2)], "os.chown": [(0, 3)], "os.truncate": [(0, None)], "os.utime": [(0, 3)],
    "shutil.rmtree": [(0, None)], "shutil.copyfile": [(1, None)], "shutil.copytree": [(1, None)],
    "shutil.move": [(0, None), (1, None)], "shutil.make_archive": [(0, None)], "shutil.chown": [(0, None)],
}


_NO_FOLLOW_EVENTS = {"os.remove", "os.rmdir", "os.rename", "os.replace", "os.link", "os.symlink", "os.mkdir",
                     "shutil.rmtree", "shutil.move"}


def _hit(p, dir_fd=None, follow: bool = True) -> str | None:
    if isinstance(p, int) or p is None:
        return None
    try:
        s = os.fsdecode(p)
    except Exception:  # noqa: BLE001
        return None
    if isinstance(dir_fd, int) and dir_fd >= 0 and not os.path.isabs(s):
        try:
            s = os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), s)
        except OSError:
            return f"<dir_fd {dir_fd}>/{s}"          # 解析不了：按受保护处理（宁拦）
    a = os.path.abspath(s)
    cands = {a}
    try:
        if follow:
            cands.add(os.path.realpath(s))      # 对原始输入取 realpath（先 abspath 会折叠 .. 重现链接＋.. 的误判）
        else:                                   # 删、改名、建链接作用于目录项本身：只解析父目录，不跟随最后一级
            cands.add(os.path.join(os.path.realpath(os.path.dirname(s) or "."), os.path.basename(s)))
    except Exception:  # noqa: BLE001
        pass
    for c in cands:
        for r in _BLOCKED:
            if c == r or c.startswith(r.rstrip("/") + "/"):
                return c
        for r in _CHECKOUTS:
            if c == r or c.startswith(r.rstrip("/") + "/"):
                rel = c[len(r.rstrip("/")) + 1:].split("/")
                # 放开：pytest/import 缓存；以及检出里被 .gitignore、由 conftest 指纹守卫（_no_production_writes）
                # 管的运行数据目录（logs/ data/ content/ pending_profiles/：写了会在会话末尾被判失败）
                cache = rel[0] == ".pytest_cache" or "__pycache__" in rel[-2:]
                if not (cache or (rel and rel[0] in _DATA_DIRS)):
                    return c
    return None


_DIR_FD_TEMP = __import__("re").compile(r"^\.[^/]+\.(?:tmp|old)[0-9]+$")


def _is_dir_fd_temp_name(path) -> bool:
    """publish_html 的预览暂存件 `.<名>.tmp<pid>`／`.<名>.old<pid>` 经目录 fd 以相对名打开（Codex r2 B1 的 dir_fd 写法）。
    open 事件不带 dir_fd，按 cwd 解析会把它误判成写生产检出根（Codex r3 M8 补证据时在合成生产检出里跑月度命令发现：
    test_dashboard_prepublish 被拦，月度 profile-refresh 的 pytest 会因此失败）。只放开这一种「单级、隐藏、以
    .tmp/.old＋数字结尾」的相对名：它不可能是跟踪文件；预览目录本身由 publish_html 逐级 O_NOFOLLOW 打开并限制在预览根下。"""
    try:
        s = os.fsdecode(path)
    except Exception:  # noqa: BLE001
        return False
    return not os.path.isabs(s) and "/" not in s and bool(_DIR_FD_TEMP.fullmatch(s))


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
        if writing and _is_dir_fd_temp_name(path):
            return
        if writing:
            h = _hit(path)
            if h:
                raise ProductionWriteBlocked(f"测试试图写生产路径（open）：{h}")
        return
    idx = _PATH_EVENTS.get(event)
    if idx is None:
        return
    for i, j in idx:
        if i < len(args):
            h = _hit(args[i], args[j] if j is not None and j < len(args) else None,
                     follow=event not in _NO_FOLLOW_EVENTS)
            if h:
                raise ProductionWriteBlocked(f"测试试图写生产路径（{event}）：{h}")


_INSTALLED = False


def install() -> None:
    global _INSTALLED
    if _INSTALLED:
        return
    _BLOCKED[:] = blocked_roots()
    _CHECKOUTS[:] = _both(checkout_roots())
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
