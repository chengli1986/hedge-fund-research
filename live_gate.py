#!/usr/bin/env python3
"""GMIA 实时页写入的模式、根、预览判定与闸门（live-pages P2a；设计 V0.7 §2.1、§2.2、§6.1）。

GMIA 两页（hedge-fund-research.html、hedge-fund-research-health.html）由 GMIA 自己的代码按设计 §2 契约直写 C；
登记、交接票、锁路径、状态目录这些「读端」从 livepub 已安装的固定版本 import（仓根 `livepub.pin` 写完整路径），
与文档站巡查、交接票命令读的是同一份代码。本模块只读：不建文件、不建目录。

模式（任务书实现选择第 3 条）：
  测试模式＝环境里有 PUBLISH_SH_TEST_ROOT。根一律由 livestate.roots_from_env 推出（A＝<根>/live/A、
           C＝<根>/live/C、GMIA 状态＝<根>/live/gmia-state、票＝<根>/live/live-state/handover-tickets），
           与 livepub 测试模式相同。livestate 从 GMIA_LIVE_TEST_LIVESTATE_DIR（默认仓内 tests/vendor 副本）import。
  生产模式＝没有 PUBLISH_SH_TEST_ROOT：euid 必须是 1000、不在 pytest 下；GMIA_LIVE_TEST_*、LIVEPAGES_* 出现 → 2；
           HEDGE_FUND_RESEARCH_SITE_ROOT、HEDGE_FUND_RESEARCH_OUTPUT、GMIA_PUBLISH_STATE_ROOT 忽略并打 WARN。
退出码只按设计 §2.6：RefuseError 2、PrecheckError 4、NotWrittenError 5、PendingError 6、RecordError 7。
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

BASE_DIR = Path(__file__).resolve().parent
PROD_SITE_ROOT = Path("/var/www/overview")
PIN_FILE = BASE_DIR / "livepub.pin"
VENDORED_LIVEPUB_DIR = BASE_DIR / "tests" / "vendor" / "livepub-e8306cdd" / "tools" / "livepub"
PROD_UID = 1000
OWNER = "hedge-fund-research"
MAIN_PAGE = "hedge-fund-research.html"
HEALTH_PAGE = "hedge-fund-research-health.html"
GMIA_PAGES = (MAIN_PAGE, HEALTH_PAGE)
# 生产模式下忽略（并打 WARN）的旧覆盖变量：设计 G-15「生产模式下忽略环境变量」、§6.1「只在测试模式下生效」
IGNORED_IN_PROD = ("HEDGE_FUND_RESEARCH_SITE_ROOT", "HEDGE_FUND_RESEARCH_OUTPUT", "GMIA_PUBLISH_STATE_ROOT")
# 发布目录里会进 sys.modules 的模块名；GMIA 自己的顶层模块不能与它们重名（测试钉住）
RELEASE_MODULES = ("livepub", "archive", "fsutil", "livestate", "status_prune", "tickets", "install", "classify", "a_status")
_PIN_RE = re.compile(r"^/.+/releases/([0-9a-f]{40})/tools/livepub/livepub\.py$")


class LiveError(Exception):
    code = 1


class RefuseError(LiveError):
    code = 2


class PrecheckError(LiveError):
    code = 4


class NotWrittenError(LiveError):
    code = 5


class PendingError(LiveError):
    code = 6


class RecordError(LiveError):
    code = 7


# ================================================================ 模式

@dataclass
class Mode:
    test: bool
    env: dict
    test_root: Path | None = None
    warn: list = field(default_factory=list)


def _under_pytest(env: Mapping[str, str]) -> bool:
    return "PYTEST_CURRENT_TEST" in env or "PYTEST_VERSION" in env or "pytest" in sys.modules


def mode_from_env(env: Mapping[str, str] | None = None) -> Mode:
    """判定测试/生产模式并做生产模式的身份检查。不合格 → RefuseError（2）。"""
    env = dict(os.environ if env is None else env)
    tr = env.get("PUBLISH_SH_TEST_ROOT", "")
    if tr:
        root = Path(tr)
        if not root.is_absolute():
            raise RefuseError(f"PUBLISH_SH_TEST_ROOT 必须是绝对路径：{tr!r}")
        return Mode(test=True, env=env, test_root=root)
    bad = sorted(k for k in env if k.startswith("GMIA_LIVE_TEST_") or k.startswith("LIVEPAGES_"))
    if bad:
        raise RefuseError(f"生产模式不接受测试/覆盖变量 {bad}")
    if os.geteuid() != PROD_UID:
        raise RefuseError(f"生产模式要求 euid={PROD_UID}（现在 {os.geteuid()}）")
    if _under_pytest(env):
        raise RefuseError("pytest 下没有 PUBLISH_SH_TEST_ROOT：拒绝进入生产模式")
    m = Mode(test=False, env=env)
    for k in IGNORED_IN_PROD:
        if k in env:
            m.warn.append(f"生产模式忽略环境变量 {k}（只在测试模式生效）")
    for w in m.warn:
        print(f"WARN: {w}", file=sys.stderr)
    return m


def deploy_root(mode: Mode) -> Path:
    """C 根：生产＝/var/www/overview；测试＝<PUBLISH_SH_TEST_ROOT>/live/C（＝livestate.roots_from_env(env).deploy，测试钉住）。"""
    if mode.test:
        return Path(mode.test_root) / "live" / "C"
    return PROD_SITE_ROOT


def _under(p: str, root: Path) -> bool:
    for r in {str(root), os.path.realpath(root)}:
        r = r.rstrip("/")
        if p == r or p.startswith(r + "/"):
            return True
    return False


PROD_HOME = Path("/home/ubuntu")


PREVIEW_ROOT_PROD = PROD_HOME / "tmp" / "gmia-preview"


def preview_root(env: Mapping[str, str] | None = None) -> Path:
    """预览只能写到这一个目录树下（Codex P2a 代码 r2 B1：白名单代替黑名单）。生产＝~/tmp/gmia-preview；
    测试模式（PUBLISH_SH_TEST_ROOT）＝<根>/preview。路径每一级都不得是链接（publish_html 逐级 O_NOFOLLOW 打开）。"""
    env = os.environ if env is None else env
    tr = env.get("PUBLISH_SH_TEST_ROOT", "")
    if tr and os.path.isabs(tr):
        return Path(tr) / "preview"
    return PREVIEW_ROOT_PROD


def preview_parts(body_path: Path | str, env: Mapping[str, str] | None = None) -> tuple[Path, tuple[str, ...]]:
    """(预览根, 相对预览根的各级名字)。请求路径（词法 abspath）与解析路径都必须在预览根下，且相对部分不含 . 或 ..；
    否则 RefuseError。"""
    root = preview_root(env)
    raw = os.fspath(body_path)
    a = os.path.abspath(raw)
    r = os.path.realpath(raw)
    for p in (a, r, a + ".gz", os.path.realpath(raw + ".gz")):
        if not _under(p, root) or p.rstrip("/") == str(root).rstrip("/"):
            raise RefuseError(f"预览只能写到 {root} 下（请求 {a}，解析为 {r}）")
    rel = Path(a).relative_to(root).parts
    if not rel or any(x in ("", ".", "..") for x in rel):
        raise RefuseError(f"预览路径不合格：{raw!r}")
    return root, rel


def target_paths(body_path: Path | str) -> list[str]:
    """正文与 .gz 的请求路径（abspath，词法）与实际解析路径（对原始输入 realpath，与写入端完全相同的算法）。"""
    raw = os.fspath(body_path)
    gz_raw = raw + ".gz"
    return [os.path.abspath(raw), os.path.realpath(raw), os.path.abspath(gz_raw), os.path.realpath(gz_raw)]


def is_live_target(mode: Mode, page: str, body_path: Path | str) -> bool:
    """预览与生产的判定（设计 §6.1「预览判定」、G-15）。取正文与 .gz 的请求路径和 realpath 共 4 个：
    任一落在 C 根（生产模式＝/var/www/overview；测试模式＝<根>/live/C）下 → 生产：必须恰好是本入口那张实时页的
    固定目标，C 根、目标都不是链接，否则 RefuseError（2）。4 个都在外 → 预览（返回 False）。
    测试模式下任一路径落在真生产根下 → 2（测试绝不写生产）。"""
    if page not in GMIA_PAGES:
        raise RefuseError(f"{page!r} 不是 GMIA 实时页")
    paths = target_paths(body_path)
    body_req = paths[0]
    if mode.test and any(_under(p, PROD_SITE_ROOT) for p in paths):
        raise RefuseError(f"测试模式下目标落在生产根 {PROD_SITE_ROOT}：拒绝（{body_req}）")
    dep = deploy_root(mode)
    if not any(_under(p, dep) for p in paths):
        preview_parts(body_path, mode.env)          # 预览：只许预览根下（白名单），其余一律 2
        return False
    want = str(dep / page)
    if os.path.realpath(dep) != str(dep) or os.path.islink(dep):
        raise RefuseError(f"C 根 {dep} 经过符号链接")
    for p in (want, want + ".gz"):
        if os.path.islink(p):
            raise RefuseError(f"目标 {p} 是链接")
        if os.path.realpath(p) != p:
            raise RefuseError(f"目标 {p} 解析后不在原处（{os.path.realpath(p)}）")
    if body_req != want or paths[1] != want:
        raise RefuseError(f"生产根下只能写本入口的固定目标 {want}（请求 {body_req}，解析为 {paths[1]}）")
    return True


# ================================================================ 加载固定版本（读端）

@dataclass
class Loaded:
    """一次运行用到的固定版本模块与根。ls＝livestate，fs＝fsutil，arch＝archive（都来自同一发布目录）。"""
    ls: types.ModuleType
    fs: types.ModuleType
    arch: types.ModuleType
    lp: types.ModuleType
    release: str
    roots: object
    mode: Mode


_LOADED: dict[str, types.ModuleType] = {}


def parse_pin(text: str) -> tuple[Path, str]:
    """pin 文件内容 → (livepub.py 路径, 发布 SHA)。格式同 switch_a：以 / 开头、以 /tools/livepub/livepub.py 结尾、
    含 /releases/<40hex>/。不合格 → RefuseError。"""
    line = text.strip()
    if "\n" in line or not line:
        raise RefuseError("livepub.pin 必须恰好一行")
    m = _PIN_RE.fullmatch(line)
    if not m or "/../" in line or "/./" in line:
        raise RefuseError(f"livepub.pin 格式不对：{line!r}")
    return Path(line), m.group(1)


def _import_livepub(livepub_py: Path) -> types.ModuleType:
    """按路径 import livepub.py（它把同目录放进 sys.path 并 import archive/fsutil/livestate/…）。之后逐个核对这些模块
    确实来自同一目录（防同名模块已被别处先 import）。同一进程只认一个发布目录。"""
    livepub_py = Path(livepub_py)
    key = os.path.realpath(livepub_py)
    if key in _LOADED:
        return _LOADED[key]
    if _LOADED:
        raise RefuseError(f"同一进程已加载另一份 livepub（{sorted(_LOADED)}），拒绝混用")
    here = os.path.dirname(key)
    try:
        spec = importlib.util.spec_from_file_location("livepub", key)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["livepub"] = mod
        spec.loader.exec_module(mod)
    except Exception as e:  # noqa: BLE001 — 缺件、语法坏、import 失败一律 2
        sys.modules.pop("livepub", None)
        raise RefuseError(f"livepub 固定版本 import 失败：{type(e).__name__}: {e}") from e
    for name in ("archive", "fsutil", "livestate", "status_prune", "tickets"):
        m = sys.modules.get(name)
        f = getattr(m, "__file__", None)
        if not f or os.path.dirname(os.path.realpath(f)) != here:
            raise RefuseError(f"模块 {name} 不是来自 {here}（{f}）：拒绝")
    _LOADED[key] = mod
    return mod


def check_pinned_release(livepub_py: Path, lp: types.ModuleType) -> None:
    """生产自检（设计 §2.1）：用固定版本自己的 self_check 核发布目录与回执。release_dir＝pin 的上三级，
    回执目录＝release_dir 的上两级下的 receipts/。不过 → RefuseError。"""
    release_dir = Path(livepub_py).parents[2]
    receipts = release_dir.parent.parent / "receipts"
    try:
        lp.self_check(release_dir, receipts)
    except Exception as e:  # noqa: BLE001 — livepub 的 RefuseError 或任何读不出
        raise RefuseError(f"livepub 固定版本自检不过：{e}") from e


def load(mode: Mode) -> Loaded:
    """读端加载。生产：pin → 格式校验 → import → self_check；测试：GMIA_LIVE_TEST_LIVESTATE_DIR（默认仓内副本）。
    之后只用 livestate 的只读函数与 fsutil/archive 的通用文件原语，不调用 livepub 的任何发布写函数。"""
    if mode.test:
        d = Path(mode.env.get("GMIA_LIVE_TEST_LIVESTATE_DIR") or VENDORED_LIVEPUB_DIR)
        lp = _import_livepub(d / "livepub.py")
        release = "test"
    else:
        try:
            text = PIN_FILE.read_text(encoding="ascii")
        except Exception as e:  # noqa: BLE001
            raise RefuseError(f"livepub.pin 读不出：{e}") from e
        path, release = parse_pin(text)
        try:
            import pwd
            home = Path(pwd.getpwnam("ubuntu").pw_dir)
        except Exception as e:  # noqa: BLE001
            raise RefuseError(f"读不出生产账户家目录：{e}") from e
        if not str(path).startswith(str(home / ".local" / "lib" / "livepub" / "releases") + "/"):
            raise RefuseError(f"livepub.pin 不在 {home}/.local/lib/livepub/releases/ 下：{path}")
        lp = _import_livepub(path)
        check_pinned_release(path, lp)
    ls = sys.modules["livestate"]
    try:
        roots = ls.roots_from_env(mode.env)
    except Exception as e:  # noqa: BLE001 — RegistryError（含 LIVEPAGES_*、测试根与生产重叠）
        raise RefuseError(f"根不合法：{e}") from e
    if Path(roots.deploy) != deploy_root(mode):
        raise RefuseError(f"C 根不一致：livestate {roots.deploy} ≠ GMIA {deploy_root(mode)}")
    return Loaded(ls=ls, fs=sys.modules["fsutil"], arch=sys.modules["archive"], lp=lp, release=release,
                  roots=roots, mode=mode)


# ================================================================ C 写入闸门（设计 §2.2；调用方已持 GMIA 锁）

def gate(L: Loaded, page: str, *, allow_ticket: str | None = None, for_baseline: bool = False):
    """在 GMIA 锁内：读 A 的登记（须 direct_c、handed_over_kept 或 removed、owner＝hedge-fund-research），查覆盖本页
    的非终态交接票。登记 legacy/missing/error、工作区≠HEAD、absent 且历史出现过 direct_c、票读不出 → 2，不降级。
    例外①for_baseline：在票下允许（交接时取底稿）；例外②allow_ticket：只放行恰好这一张票，具体是否获批由
    调用方（resolve / clear-orphans）再按票的种类、阶段、获批清单核。返回登记（livestate.Registry）。"""
    ls = L.ls
    if page not in GMIA_PAGES:
        raise RefuseError(f"{page!r} 不是 GMIA 实时页")
    try:
        reg = ls.live_registry(L.roots)
    except Exception as e:  # noqa: BLE001 — RegistryError 及任何读不出
        raise RefuseError(f"登记读不出或不合法：{e}") from e
    e = reg.pages.get(page)
    if e is None or not reg.is_direct_c(page) or e.state not in ("handed_over_kept", "removed"):
        desc = "缺" if e is None else f"{e.write_mode}/{e.state}"
        raise RefuseError(f"{page} 登记是 {desc}：GMIA 新代码只写已交接（direct_c）的页")
    if e.owner != OWNER:
        raise RefuseError(f"{page} 登记 owner {e.owner!r} ≠ {OWNER!r}")
    tks = nonterminal_tickets(L, page)
    if tks and not (for_baseline or (allow_ticket and [t["tid"] for t in tks] == [allow_ticket])):
        raise RefuseError(f"{page} 有非终态交接票 {[t['tid'] for t in tks]}（交接期间停发）")
    return reg


def nonterminal_tickets(L: Loaded, page: str) -> list:
    """覆盖本页的非终态票；票目录读不出、有坏票 → 2（不降级）。不拿票锁（票是 rename 原子写）。"""
    try:
        return L.ls.nonterminal_tickets_for([page], L.roots)
    except Exception as e:  # noqa: BLE001
        raise RefuseError(f"交接票读不出：{e}") from e


def diagnose() -> int:
    """日报 pending 分支的只读诊断（Codex r2 D5）：与发布端同一条可信加载路径（生产：pin 版式、安装根、固定版本
    自检；测试：vendored），然后调固定版本的 `status --json`（纯只读、不拿锁）。不直接执行 pin 的内容。
    任何一步不成立 → 打「诊断不可用」并返回 2；status 跑完（不论它报告的现场是否 ok）→ 打「诊断完成（status rc=N）」并
    返回 0——status 的非 0 是诊断内容，不是诊断不可用（Codex r3 D5 补证据时发现 run_pipeline 把它误报成「诊断不可用」）。
    调用方只记录，不改原判。"""
    try:
        L = load(mode_from_env())
    except Exception as e:  # noqa: BLE001
        print(f"诊断不可用（{type(e).__name__}: {e}）")
        return 2
    try:
        rc = int(L.lp.main(["status", "--json"]))
    except SystemExit as e:
        rc = int(e.code or 0) if isinstance(e.code, int) or e.code is None else 1
    except Exception as e:  # noqa: BLE001
        print(f"诊断不可用（status 出错：{type(e).__name__}: {e}）")
        return 2
    print(f"诊断完成（status rc={rc}）")
    return 0
