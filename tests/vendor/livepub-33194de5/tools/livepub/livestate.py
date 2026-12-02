#!/usr/bin/env python3
"""4 张实时页的只读状态模块（live-pages 设计 V0.7 §2.1、§2.2、§3.2、§3.3；P1a）。

文档站各工具（publish_lib、check_live_pages、a-status、drift-watch、freshness、计数注入）
都经这里读登记、锁路径、交接票和页面状态，不各写一份。本模块**只读**：不建文件、不建目录、
不写锁文件；对 A 只发 GitRO 白名单里的只读 git 子命令。

登记分两层（§17 R7-M1）：
  registry_at_commit()  按一个固定提交解析登记，含 absent 的历史语义；不看工作区。
                        生产读取、H→T 有效值比较、P1a 撤回前检查三处共用。
  live_registry()       读 A 的实际 HEAD，再要求工作区与 HEAD 里的登记逐字节相同。

GitRO 来自 tools/a-status/a_status/gitro.py。P1b 安装 livepub 时须把它按同样的相对位置一起导出。
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import pwd
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Literal, Mapping

sys.dont_write_bytecode = True   # 只读入口不在检出里留 __pycache__（Codex P1a r1 MEDIUM-05）
_ASTAT = Path(__file__).resolve().parents[1] / "a-status"
if str(_ASTAT) not in sys.path:
    sys.path.insert(0, str(_ASTAT))
from a_status.gitro import GitRO  # noqa: E402

__all__ = [
    "LIVE_PAGES", "GMIA_PAGES", "REGISTRY_REL", "TERMINAL_STAGES", "RegistryError", "TicketReadError",
    "LiveRoots", "roots_from_env", "PageEntry", "Registry", "parse_registry", "registry_at_commit",
    "live_registry", "effective_changed_pages", "lock_for", "state_dir_for", "read_tickets",
    "nonterminal_tickets_for", "gate_check", "a_frozen_problems", "PageStatus", "sample_page",
    "git_blob_sha1", "GitRO", "FrozenResult", "a_frozen_check", "TICKET_FIELDS", "read_regular_or_none",
]

LIVE_PAGES: tuple[str, ...] = (
    "hedge-fund-research.html",
    "hedge-fund-research-health.html",
    "tdrpm.html",
    "hirpm.html",
)
GMIA_PAGES = frozenset({"hedge-fund-research.html", "hedge-fund-research-health.html"})
REGISTRY_REL = "metadata/live-pages.json"
SITE_PATHS_REL = "metadata/site-paths.json"
TERMINAL_STAGES = frozenset({"released", "aborted", "superseded"})
TICKET_KINDS = frozenset({"handover", "p3", "rollback"})
TICKET_DIR = "handover-tickets"
PROD_USER = "ubuntu"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
OK_RECORD_RESULTS = frozenset({"done", "baseline", "absent", "accepted", "restored"})
TICKET_STALE = timedelta(hours=24)
BJT = timezone(timedelta(hours=8))

# 合法组合（§3.1）：(write_mode, state) → frozen_blob 是否必须为 40 位 blob
_COMBOS = {
    ("legacy", "not_handed_over"): False,
    ("direct_c", "handed_over_kept"): True,
    ("direct_c", "removed"): False,
}
_ENTRY_KEYS = frozenset({"owner", "write_mode", "state", "frozen_blob"})


class RegistryError(Exception):
    """登记、票或路径读不出或不合法。调用方一律映射为「拒绝，C 没动」（exit 2）。"""


class TicketReadError(RegistryError):
    pass


# ---------------------------------------------------------------- 路径

def _prod_home() -> Path:
    return Path(pwd.getpwnam(PROD_USER).pw_dir)


def _prod_roots_list() -> list[Path]:
    h = _prod_home()
    return [Path("/var/www"), h / "docs-site", h / ".local" / "state"]


def _overlap(a: Path, b: Path) -> bool:
    ra, rb = os.path.realpath(a), os.path.realpath(b)
    return ra == rb or ra.startswith(rb.rstrip("/") + "/") or rb.startswith(ra.rstrip("/") + "/")


def _within_path(child: Path, parent: Path) -> bool:
    c, p = os.path.realpath(child), os.path.realpath(parent)
    return c == p or c.startswith(p.rstrip("/") + "/")


def _under_pytest() -> bool:
    return "PYTEST_CURRENT_TEST" in os.environ or "PYTEST_VERSION" in os.environ


@dataclass(frozen=True)
class LiveRoots:
    registry_repo: Path
    live_state: Path
    gmia_state: Path
    gmia_lock: Path
    test: bool
    root: Path | None = None
    # P1b：写端（livepub、交接票）还要知道站点锁与 C 根。读端不用这两项。
    site_lock: Path | None = None
    deploy: Path | None = None
    outer: Path | None = None      # 测试根：site_lock 可在 root 的上一级（publish_lib 的 PUBLISH_SH_TEST_ROOT/state）

    @classmethod
    def production(cls, _allow_pytest: bool = False) -> "LiveRoots":
        """生产根。pytest 下一律拒绝（测试绝不读生产 A 与生产状态目录；只有核对常量的用例显式放行）。"""
        if _under_pytest() and not _allow_pytest:
            raise RegistryError("pytest 下不读生产登记与状态目录（请用 LiveRoots.for_test）")
        h = _prod_home()
        gmia = h / ".local" / "state" / "gmia-publish"
        return cls(registry_repo=h / "docs-site", live_state=h / ".local" / "state" / "live-pages",
                   gmia_state=gmia, gmia_lock=gmia / "lock", test=False,
                   site_lock=h / ".local" / "state" / "docs-publish" / "site.lock",
                   deploy=Path("/var/www/overview"))

    @classmethod
    def for_test(cls, root: Path, site_lock: Path | None = None, outer: Path | None = None) -> "LiveRoots":
        root = Path(root)
        for prod in _prod_roots_list():
            if _overlap(root, prod) or (outer is not None and _overlap(Path(outer), prod)):
                raise RegistryError(f"测试根 {root} 与生产路径 {prod} 重叠")
        gmia = root / "gmia-state"
        r = cls(registry_repo=root / "A", live_state=root / "live-state", gmia_state=gmia,
                gmia_lock=gmia / "lock", test=True, root=root,
                site_lock=Path(site_lock) if site_lock else root / "site-state" / "site.lock",
                deploy=root / "C", outer=Path(outer) if outer else None)
        r.verify()
        return r

    def verify(self) -> None:
        """测试根：每条路径（含已存在部分的符号链接）解析后都必须在测试根内、且不与生产路径重叠。
        构造时与每次读取前各查一次（链接可能在构造之后才出现）。生产根不查。"""
        if not self.test:
            return
        if self.root is None:
            raise RegistryError("测试根缺 root")
        base = os.path.realpath(self.outer if self.outer is not None else self.root)
        if self.outer is not None and not _within_path(Path(self.root), Path(self.outer)):
            raise RegistryError(f"测试根 {self.root} 不在外层根 {self.outer} 内")
        for name in ("registry_repo", "live_state", "gmia_state", "gmia_lock", "site_lock", "deploy"):
            v = getattr(self, name)
            if v is None:
                continue
            rp = os.path.realpath(v)
            if not (rp == base or rp.startswith(base.rstrip("/") + "/")):
                raise RegistryError(f"测试根下的 {name} 解析到根外：{rp}")
            for prod in _prod_roots_list():
                if _overlap(Path(rp), prod):
                    raise RegistryError(f"测试根下的 {name} 解析后与生产路径 {prod} 重叠")

    def verify_path(self, p: Path) -> None:
        """测试根：从根往下逐级 lstat 实际要读的路径，任何一级是符号链接都拒绝（Codex P1a r2 R2-02）。"""
        if not self.test:
            return
        root = Path(self.outer if self.outer is not None else self.root)
        try:
            rel = Path(p).relative_to(root)
        except ValueError:
            raise RegistryError(f"测试根下要读的 {p} 不在根 {root} 内") from None
        cur = root
        for part in rel.parts:
            cur = cur / part
            try:
                st = os.lstat(cur)
            except (FileNotFoundError, NotADirectoryError):
                return
            except OSError as e:
                raise RegistryError(f"测试根下的路径读不出：{cur}（{e}）") from e
            import stat as _stat
            if _stat.S_ISLNK(st.st_mode):
                raise RegistryError(f"测试根下的路径经过符号链接：{cur}")


def roots_from_env(env: Mapping[str, str]) -> LiveRoots:
    """设置了 PUBLISH_SH_TEST_ROOT（publish_lib 的测试模式）→ 测试根下的 live/；否则生产。
    不存在任何覆盖变量：出现 LIVEPAGES_* 一律拒绝（可能是遗留或被继承的环境）。"""
    bad = sorted(k for k in env if k.startswith("LIVEPAGES_"))
    if bad:
        raise RegistryError(f"不接受覆盖变量 {bad}（实时页登记只读 A，测试请用 PUBLISH_SH_TEST_ROOT）")
    tr = env.get("PUBLISH_SH_TEST_ROOT")
    if tr:
        return LiveRoots.for_test(Path(tr) / "live", site_lock=Path(tr) / "state" / "site.lock", outer=Path(tr))
    return LiveRoots.production()


def lock_for(page: str, roots: LiveRoots) -> Path:
    if page in GMIA_PAGES:
        return roots.gmia_lock
    if page in LIVE_PAGES:
        return roots.live_state / "locks" / f"{page}.lock"
    raise RegistryError(f"{page!r} 不是实时页")


def state_dir_for(page: str, roots: LiveRoots) -> Path:
    if page in GMIA_PAGES:
        return roots.gmia_state / page
    if page in LIVE_PAGES:
        return roots.live_state / page
    raise RegistryError(f"{page!r} 不是实时页")


def _exists(p: Path) -> bool:
    """lstat：不存在（含父级不是目录）→ False；权限错误等其他读取失败 → 原样抛出（调用方记「未核实」）。
    不用 os.path.lexists：它把读取失败折成 False（Codex P1a r2 R2-05）。"""
    try:
        os.lstat(p)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def git_blob_sha1(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


# ---------------------------------------------------------------- 登记

@dataclass(frozen=True)
class PageEntry:
    owner: str
    write_mode: str
    state: str
    frozen_blob: str | None


@dataclass(frozen=True)
class Registry:
    commit: str
    source: Literal["file", "absent-legacy"]
    pages: Mapping[str, PageEntry]
    raw: bytes | None = field(default=None, compare=False, repr=False)

    def is_direct_c(self, page: str) -> bool:
        e = self.pages.get(page)
        return e is not None and e.write_mode == "direct_c"

    def effective(self) -> dict[str, tuple[str, str, str | None]]:
        return {p: (e.write_mode, e.state, e.frozen_blob) for p, e in self.pages.items()}


def _legacy_pages(owners: Mapping[str, str]) -> dict[str, PageEntry]:
    return {p: PageEntry(owner=owners[p], write_mode="legacy", state="not_handed_over", frozen_blob=None)
            for p in LIVE_PAGES}


def _no_dup(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise RegistryError(f"登记里键重复：{k}")
        out[k] = v
    return out


def parse_registry(data: bytes, owners: Mapping[str, str] | None = None) -> dict[str, PageEntry]:
    try:
        d = json.loads(data.decode("utf-8"), object_pairs_hook=_no_dup)
    except RegistryError:
        raise
    except Exception as e:  # noqa: BLE001 — 任何解析失败都按不合法
        raise RegistryError(f"{REGISTRY_REL} 不是合法 JSON：{type(e).__name__}: {e}") from e
    if not isinstance(d, dict) or set(d) != {"version", "pages"} or type(d.get("version")) is not int \
            or d.get("version") != 1:
        raise RegistryError(f"{REGISTRY_REL} 顶层必须恰好是 version=1 与 pages")
    pages = d["pages"]
    if not isinstance(pages, dict) or set(pages) != set(LIVE_PAGES):
        extra = sorted(set(pages) - set(LIVE_PAGES)) if isinstance(pages, dict) else []
        miss = sorted(set(LIVE_PAGES) - set(pages)) if isinstance(pages, dict) else list(LIVE_PAGES)
        raise RegistryError(f"{REGISTRY_REL} 的键必须恰好是 4 张实时页（多出 {extra}，缺 {miss}）")
    out: dict[str, PageEntry] = {}
    for p in LIVE_PAGES:
        e = pages[p]
        if not isinstance(e, dict) or set(e) != _ENTRY_KEYS:
            raise RegistryError(f"{p}: 字段必须恰好是 {sorted(_ENTRY_KEYS)}")
        wm, st, blob, owner = e["write_mode"], e["state"], e["frozen_blob"], e["owner"]
        need_blob = _COMBOS.get((wm, st)) if isinstance(wm, str) and isinstance(st, str) else None
        if need_blob is None:
            raise RegistryError(f"{p}: 组合 {wm}/{st} 不合法")
        if need_blob:
            if not isinstance(blob, str) or not SHA_RE.fullmatch(blob):
                raise RegistryError(f"{p}: handed_over_kept 必须带 40 位小写 frozen_blob")
        elif blob is not None:
            raise RegistryError(f"{p}: {st} 的 frozen_blob 必须为 null")
        if not isinstance(owner, str) or not owner:
            raise RegistryError(f"{p}: owner 必须是非空字符串")
        if owners is not None and owners.get(p) != owner:
            raise RegistryError(f"{p}: owner {owner!r} 与 site-paths.json 的 {owners.get(p)!r} 不一致")
        out[p] = PageEntry(owner=owner, write_mode=wm, state=st, frozen_blob=blob)
    return out


def _read_blob(git: GitRO, sha: str, what: str) -> bytes:
    r = git.run("cat-file", "blob", sha)
    if not r.ok:
        raise RegistryError(f"读不出 {what}（blob {sha}，rc={r.rc}{'，超时' if r.timed_out else ''}）")
    return r.out


def _owners_at(git: GitRO, commit: str) -> dict[str, str]:
    st, sha, _mode = git.tree_entry_mode(commit, SITE_PATHS_REL)
    if st != "ok":
        raise RegistryError(f"提交 {commit[:12]} 里读不出 {SITE_PATHS_REL}（{st}）")
    try:
        pages = json.loads(_read_blob(git, sha, SITE_PATHS_REL).decode("utf-8"))["pages"]
        return {p: pages[p] for p in LIVE_PAGES}
    except RegistryError:
        raise
    except Exception as e:  # noqa: BLE001
        raise RegistryError(f"提交 {commit[:12]} 的 {SITE_PATHS_REL} 缺实时页主人：{e}") from e


def _absent_history_check(git: GitRO, commit: str) -> None:
    gd = git.git_dir()
    if gd is None:
        raise RegistryError("读不出 A 的 git 目录")
    try:
        shallow = _exists(gd / "shallow")
    except OSError as e:
        raise RegistryError(f"读不出 A 是否浅克隆：{e}") from e
    if shallow:
        raise RegistryError("A 是浅克隆，无法确认登记历史")
    r = git.run("rev-list", "--full-history", commit, "--", REGISTRY_REL)
    if not r.ok:
        raise RegistryError(f"git rev-list 查登记历史失败（rc={r.rc}{'，超时' if r.timed_out else ''}），不用部分输出")
    for line in r.text().splitlines():
        c = line.strip()
        if not SHA_RE.fullmatch(c):
            raise RegistryError(f"rev-list 输出不是提交号：{c!r}")
        st, sha, _mode = git.tree_entry_mode(c, REGISTRY_REL)
        if st == "absent":
            continue
        if st != "ok":
            raise RegistryError(f"历史提交 {c[:12]} 的登记读不出（{st}）")
        try:
            pages = parse_registry(_read_blob(git, sha, f"{c[:12]}:{REGISTRY_REL}"), _owners_at(git, c))
        except RegistryError as e:
            raise RegistryError(f"历史提交 {c[:12]} 的登记不合法：{e}") from e
        hit = sorted(p for p, e in pages.items() if e.write_mode == "direct_c")
        if hit:
            raise RegistryError(f"HEAD 里没有登记，但历史提交 {c[:12]} 里 {hit} 已是 direct_c（登记被误删？）")


def registry_at_commit(git: GitRO, commit: str) -> Registry:
    """第一层：按固定提交解析登记。absent 且历史从未出现 direct_c → 4 页 legacy。不看工作区。"""
    if not SHA_RE.fullmatch(commit or ""):
        raise RegistryError(f"提交号不合法：{commit!r}")
    st, sha, _mode = git.tree_entry_mode(commit, REGISTRY_REL)
    if st == "ok":
        raw = _read_blob(git, sha, REGISTRY_REL)
        return Registry(commit=commit, source="file", pages=parse_registry(raw, _owners_at(git, commit)), raw=raw)
    if st == "absent":
        owners = _owners_at(git, commit)
        _absent_history_check(git, commit)
        return Registry(commit=commit, source="absent-legacy", pages=_legacy_pages(owners))
    raise RegistryError(f"提交 {commit[:12]} 的登记读不出（{st}），不能降级成 legacy")


def _verify_test_git(roots: LiveRoots, git: GitRO) -> None:
    """测试根：git 目录、公共目录（worktree 的 commondir）都在根内，且没有 alternates 引用根外对象库。"""
    base = os.path.realpath(roots.root).rstrip("/") + "/"
    gd = git.git_dir()
    r = git.run("rev-parse", "--git-common-dir")
    common = r.text().strip() if r.ok else ""
    if gd is None or not common:
        raise RegistryError("测试根下读不出 A 的 git 目录")
    common_p = Path(common) if os.path.isabs(common) else (roots.registry_repo / common)
    for what, d in (("git 目录", gd), ("git 公共目录", common_p)):
        if not os.path.realpath(d).startswith(base):
            raise RegistryError(f"测试根下 A 的{what}不在根内：{d}")
    objs = Path(os.path.realpath(common_p)) / "objects"
    try:
        import stat as _stat
        if _stat.S_ISLNK(os.lstat(objs).st_mode) or not os.path.realpath(objs).startswith(base):
            raise RegistryError(f"测试根下 A 的对象目录是链接或在根外：{objs}")
    except OSError as e:
        raise RegistryError(f"测试根下读不出 A 的对象目录：{e}") from e
    try:
        alt = _exists(Path(os.path.realpath(common_p)) / "objects" / "info" / "alternates")
    except OSError as e:
        raise RegistryError(f"测试根下读不出 A 的 alternates：{e}") from e
    if alt:
        raise RegistryError("测试根下 A 使用 alternates 引用别处的对象库")


def live_registry(roots: LiveRoots, git_factory: Callable[[Path], GitRO] = GitRO) -> Registry:
    """第二层：A 的实际 HEAD＋工作区比较。HEAD 有登记 → 工作区必须逐字节相同；HEAD 没有 → 工作区也不能有。"""
    roots.verify()
    wt = roots.registry_repo / REGISTRY_REL
    roots.verify_path(wt)
    roots.verify_path(roots.registry_repo / ".git")
    git = git_factory(roots.registry_repo)
    if roots.test:
        _verify_test_git(roots, git)
    c = git.rev_verify("HEAD^{commit}")
    if c is None:
        raise RegistryError(f"读不出 {roots.registry_repo} 的 HEAD")
    reg = registry_at_commit(git, c)
    if reg.source == "file":
        try:
            data = _read_regular(wt, 1 << 20)     # O_NOFOLLOW|O_NONBLOCK：链接、FIFO 都拒（Codex P1a r4 R4-02）
        except RegistryError:
            raise
        except OSError as e:
            raise RegistryError(f"读不出工作区的 {REGISTRY_REL}：{e}") from e
        if data != reg.raw:
            raise RegistryError(
                f"工作区的 {REGISTRY_REL}（sha256 {hashlib.sha256(data).hexdigest()[:12]}）与 HEAD {c[:12]} 里的版本"
                f"（sha256 {hashlib.sha256(reg.raw or b'').hexdigest()[:12]}）不同；登记只能随落地提交改变")
    else:
        try:
            present = _exists(wt)
        except OSError as e:
            raise RegistryError(f"工作区的 {REGISTRY_REL} 读不出：{e}") from e
        if present:
            raise RegistryError(f"工作区里有 {REGISTRY_REL}，HEAD {c[:12]} 里却没有")
    return reg


def effective_changed_pages(git: GitRO, h: str, t: str) -> set[str]:
    rh, rt = registry_at_commit(git, h).effective(), registry_at_commit(git, t).effective()
    return {p for p in LIVE_PAGES if rh[p] != rt[p]}


# ---------------------------------------------------------------- 交接票（只读）

def _parse_utc(s) -> datetime:
    if not isinstance(s, str):
        raise ValueError("not a string")
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("no tz")
    return t


# 票的固定字段（设计 §2.2；P1a 只读，完整写入方在 P1b）。v1 必须全部存在且类型对，校验通过后才解释终态。
TICKET_FIELDS = ("v", "tid", "kind", "pages", "h", "t", "deploy_sha", "ops", "stage", "stage_since")


def _validate_ticket(d, name: str) -> dict:
    if not isinstance(d, dict):
        raise TicketReadError(f"票 {name} 不是对象")
    miss = [k for k in TICKET_FIELDS if k not in d]
    if miss:
        raise TicketReadError(f"票 {name} 缺固定字段 {miss}")
    try:
        ok = (type(d["v"]) is int and d["v"] == 1 and isinstance(d["tid"], str) and d["tid"]
              and d["kind"] in TICKET_KINDS and isinstance(d["stage"], str) and d["stage"]
              and isinstance(d["pages"], list) and d["pages"] and len(set(d["pages"])) == len(d["pages"])
              and all(isinstance(p, str) and p in LIVE_PAGES for p in d["pages"])
              and isinstance(d["h"], str) and SHA_RE.fullmatch(d["h"]) and isinstance(d["t"], str) and SHA_RE.fullmatch(d["t"])
              and (d["deploy_sha"] is None or (isinstance(d["deploy_sha"], str) and SHA_RE.fullmatch(d["deploy_sha"])))
              and isinstance(d["ops"], list))
        _parse_utc(d["stage_since"])
    except Exception as e:  # noqa: BLE001
        raise TicketReadError(f"票 {name} 字段不合法：{e}") from e
    if not ok:
        raise TicketReadError(f"票 {name} 字段不合法（v/tid/kind/pages/h/t/deploy_sha/ops/stage/stage_since）")
    if name != f"{d['tid']}.json":
        raise TicketReadError(f"票文件名 {name} 与 tid {d['tid']!r} 不符")
    return d


def _no_dup_ticket(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise TicketReadError(f"票里键重复：{k}")
        out[k] = v
    return out


def read_tickets(roots: LiveRoots) -> list[dict]:
    """票目录不存在 → []（引导期）。存在但读不出、有坏票 → TicketReadError（拒发，§17 MEDIUM）。"""
    try:
        roots.verify()
        d = roots.live_state / TICKET_DIR
        roots.verify_path(d)
    except TicketReadError:
        raise
    except RegistryError as e:
        raise TicketReadError(str(e)) from e
    try:
        st = os.lstat(d)
    except FileNotFoundError:
        return []
    except OSError as e:
        raise TicketReadError(f"票目录 {d} 读不出：{e}") from e
    import stat as _stat
    if not _stat.S_ISDIR(st.st_mode):
        raise TicketReadError(f"票目录 {d} 不是目录")
    try:
        names = sorted(os.listdir(d))
    except OSError as e:
        raise TicketReadError(f"票目录 {d} 读不出：{e}") from e
    out = []
    for n in names:
        if n.startswith(".") or n.endswith(".lock"):
            continue
        if not n.endswith(".json"):
            raise TicketReadError(f"票目录里有不认识的文件 {n}")
        p = d / n
        try:
            if p.is_symlink():
                raise TicketReadError(f"票 {n} 是符号链接")
            obj = json.loads(_read_regular(p, 1 << 20).decode("utf-8"), object_pairs_hook=_no_dup_ticket)
        except TicketReadError:
            raise
        except Exception as e:  # noqa: BLE001
            raise TicketReadError(f"票 {n} 读不出：{type(e).__name__}: {e}") from e
        out.append(_validate_ticket(obj, n))
    return out


def nonterminal_tickets_for(pages: Iterable[str], roots: LiveRoots) -> list[dict]:
    want = set(pages)
    return [t for t in read_tickets(roots) if t["stage"] not in TERMINAL_STAGES and want & set(t["pages"])]


def gate_check(pages: Iterable[str], reg: Registry, roots: LiveRoots) -> None:
    """C 写入闸门的「登记＋票」两项（持锁证明由调用方先做）。只看目标里的实时页。"""
    live = sorted(set(pages) & set(LIVE_PAGES))
    if not live:
        return
    direct = [p for p in live if reg.is_direct_c(p)]
    if direct:
        raise RegistryError(f"{direct} 已交接（direct_c，登记提交 {reg.commit[:12]}），只由主人直写 C，"
                            f"publish.sh 不再写")
    tickets = nonterminal_tickets_for(live, roots)
    if tickets:
        desc = "、".join(f"{t['tid']}（{t['kind']}，{t['stage']}）" for t in tickets)
        raise RegistryError(f"{live} 有非终态交接票 {desc}，交接期间一律停发")


# ---------------------------------------------------------------- A 专用冻结检查

def _index_entries(git: GitRO, rel: str) -> list[tuple[str, str, str]] | None:
    r = git.run("ls-files", "-s", "-z", "--", rel)
    if not r.ok:
        return None
    out = []
    for rec in r.out.split(b"\0"):
        if not rec:
            continue
        meta, _, name = rec.partition(b"\t")
        parts = meta.split()
        if len(parts) != 3 or name.decode("utf-8", "replace") != rel:
            return None
        out.append((parts[0].decode(), parts[1].decode(), parts[2].decode()))
    return out


@dataclass(frozen=True)
class FrozenResult:
    problems: tuple[str, ...]     # 确认不符（冻结副本被改、removed 页又出现）
    unverified: tuple[str, ...]   # 读不出（git 失败、工作区读错）：不能当作通过，也不是确认不符


def a_frozen_problems(roots: LiveRoots, reg: Registry, git_factory: Callable[[Path], GitRO] = GitRO) -> list[str]:
    """兼容入口：确认不符＋未核实合并成一张表（check_live_pages 两者都按不通过处理，未核实另退 2）。"""
    r = a_frozen_check(roots, reg, git_factory)
    return list(r.problems) + list(r.unverified)


def a_frozen_check(roots: LiveRoots, reg: Registry, git_factory: Callable[[Path], GitRO] = GitRO) -> FrozenResult:
    """kept：A 的工作区、index、HEAD 三处都等于 frozen_blob；removed：三处都不存在（未跟踪也算出现）。"""
    roots.verify()
    git = git_factory(roots.registry_repo)
    out: list[str] = []
    unv: list[str] = []
    for page, e in reg.pages.items():
        if e.write_mode != "direct_c":
            continue
        rel = "pages/" + page
        wt = roots.registry_repo / rel
        idx = _index_entries(git, rel)
        head_st, head_sha, _mode = git.tree_entry_mode(reg.commit, rel)
        if e.state == "handed_over_kept":
            want = e.frozen_blob
            try:
                roots.verify_path(wt)
                if wt.is_symlink() or not wt.is_file():
                    out.append(f"{rel}: 冻结副本在工作区缺失或不是普通文件")
                elif git_blob_sha1(wt.read_bytes()) != want:
                    out.append(f"{rel}: 冻结副本被改（工作区 ≠ frozen_blob {want[:12]}）")
            except (OSError, RegistryError) as ex:
                unv.append(f"{rel}: 工作区读不出：{ex}")
            if idx is None:
                unv.append(f"{rel}: index 读不出")
            elif [(s, b) for _m, b, s in idx] != [("0", want)]:
                out.append(f"{rel}: 冻结副本被改（index ≠ frozen_blob {want[:12]}）")
            if head_st in ("missing", "error"):
                unv.append(f"{rel}: HEAD {reg.commit[:12]} 里读不出（{head_st}）")
            elif head_st != "ok" or head_sha != want:
                out.append(f"{rel}: 冻结副本被改（HEAD {reg.commit[:12]} 里是 {head_st}/{head_sha[:12]}）")
        else:   # removed
            try:
                roots.verify_path(wt)
                if _exists(wt):
                    out.append(f"{rel}: 已 removed，工作区却又出现（含未跟踪文件）")
            except (OSError, RegistryError) as ex:
                unv.append(f"{rel}: 工作区读不出：{ex}")
            if idx is None:
                unv.append(f"{rel}: index 读不出")
            elif idx:
                out.append(f"{rel}: 已 removed，index 里却还有")
            if head_st in ("missing", "error"):
                unv.append(f"{rel}: HEAD {reg.commit[:12]} 里读不出（{head_st}）")
            elif head_st != "absent":
                out.append(f"{rel}: 已 removed，HEAD {reg.commit[:12]} 里却是 {head_st}")
    return FrozenResult(tuple(out), tuple(unv))


# ---------------------------------------------------------------- 页面采样（§3.3 共同规则）

@dataclass(frozen=True)
class PageStatus:
    page: str
    verdict: str   # in_flight/handover/pending/bad_record/legacy_records/expected_empty/ok/mismatch/unverified
    detail: str
    alert: bool
    holder: str = ""   # 仅 in_flight：alive／dead（holder 记录或 /proc/locks 里加锁的 pid 都已不在）／unknown（读不出）
    holder_run: str = ""   # 仅 in_flight 且读到有效 holder 记录：持锁方的运行 ID（P1b T7；否则空）

    @property
    def holder_dead(self) -> bool:
        return self.holder == "dead"


_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _lock_holders(lock: Path) -> list[int] | None:
    """/proc/locks 里持 lock（按设备号＋inode）的 FLOCK 的 pid；读不出 → None。"""
    try:
        st = os.stat(lock)
        text = Path("/proc/locks").read_text()
    except OSError:
        return None
    pids = []
    for line in text.splitlines():
        tok = line.split()
        if len(tok) < 6 or tok[1] != "FLOCK" or tok[2] == "->":
            continue
        try:
            maj, mnr, ino = tok[5].split(":")
            if (int(maj, 16), int(mnr, 16), int(ino)) == (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino):
                pids.append(int(tok[4]))
        except ValueError:
            continue
    return pids


def _holder_state(lock: Path) -> str:
    """内核锁证据（P1b 写端接入业务 holder 记录之前的唯一来源，局限见设计记录）：
    alive＝/proc/locks 里至少一个加锁 pid 仍在；dead＝有记录且都已不在；unknown＝读不出或查不到记录。"""
    pids = _lock_holders(lock)
    if not pids:
        return "unknown"
    return "alive" if any(os.path.exists(f"/proc/{pid}") for pid in pids) else "dead"


def _pid_start(pid: int) -> str | None:
    """/proc/<pid>/stat 第 22 列（与 fsutil.pid_start 同义；这里内联以保持本模块只读、少依赖）。"""
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
        return raw[raw.rindex(b")") + 2:].split()[19].decode("ascii")
    except (OSError, ValueError, IndexError):
        return None


_RUN_ID_RE = re.compile(r"^[0-9A-Za-z._:-]{1,128}$")


def _holder_record(page: str, roots: LiveRoots) -> tuple[str, str] | None:
    """livepub 页的业务 holder 记录 <live_state>/locks/<页>.holder（livepub.write_holder 写）。
    有效 → (alive/dead, run_id)；缺失、非普通文件、超长、JSON 坏、字段不合法 → None（调用方回落内核证据）。只读，不建任何东西。"""
    if page not in LIVE_PAGES or page in GMIA_PAGES:   # GMIA 页的 holder 记录留到后续 PR，仍用内核证据
        return None
    try:
        raw = _read_regular(lock_for(page, roots).parent / f"{page}.holder", 64 * 1024)
        obj = json.loads(raw.decode("utf-8"))
        pid, run = obj["pid"], obj["run_id"]
        start = obj.get("pid_start")
        if (isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0
                or not isinstance(run, str) or not _RUN_ID_RE.match(run)
                or not (start is None or isinstance(start, str))):
            return None
    except Exception:  # noqa: BLE001 — 任何读不出都回落内核证据
        return None
    # 交叉核对内核证据：holder 里的 pid 必须是 /proc/locks 里这把锁的持有者之一，否则是上一次运行留下的旧记录
    # （例如此刻持锁的是 resolve、排空屏障或 prune）→ 回落内核证据（P1b 主会话核 T7 时补）
    pids = _lock_holders(lock_for(page, roots))
    if pids is None or pid not in pids:
        return None
    cur = _pid_start(pid)
    alive = cur is not None and (start is None or cur == start)
    return ("alive" if alive else "dead"), run


def _open_regular(p: Path):
    """只读打开普通文件：O_NOFOLLOW＋O_NONBLOCK（FIFO 不会阻塞），fstat 确认是普通文件后才交给调用方。"""
    import stat as _stat
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not _stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{p} 不是普通文件")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


READ_LIMIT = 256 * 1024 * 1024


def _read_regular(p: Path, limit: int = READ_LIMIT) -> bytes:
    """一次读完普通文件（O_NOFOLLOW|O_NONBLOCK，fstat 为普通文件，超过 limit 拒绝）。FIFO、设备、链接 → OSError。"""
    with _open_regular(p) as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise OSError(f"{p} 超过 {limit} 字节")
    return data


def read_regular_or_none(p: Path, limit: int = 1 << 20) -> bytes | None:
    """检出里的登记等小文件：不存在 → None（引导期）；FIFO、链接、设备、超长、读错 → OSError（调用方走失败路径）。"""
    if not _exists(p):
        return None
    return _read_regular(p, limit)


def _sha256_path(p: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with _open_regular(p) as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _gunzip_sha(p: Path) -> str | None:
    import gzip
    try:
        h = hashlib.sha256()
        with _open_regular(p) as raw, gzip.GzipFile(fileobj=raw, mode="rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:  # noqa: BLE001
        return None


LOG_READ_LIMIT = 16 << 20       # runs/、resolve/ 日志的读取上限（r3 R3-9：发布、续跑、采样、关闭扫描同一个）


def log_entry_kind(name: str) -> str:
    """runs/、resolve/ 下文件的唯一分类（r3 R3-9；livepub.nonterminal_logs、tickets.unfinished_rids、采样都用它）：
    intent_tmp＝点开头且以 .tmp 结尾（意图日志 rename 前被打断，未结案）；ignored＝其余点文件（含隐藏 .json、
    阶段更新与 .exit 的原子写临时件 .<名>.tmp.<pid>）；log＝<ID>.json；other＝其他（.exit 等）。"""
    if name.startswith("."):
        return "intent_tmp" if name.endswith(".tmp") else "ignored"
    return "log" if name.endswith(".json") else "other"


def _no_dup_pairs(pairs: list) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"重复键 {k!r}")
        out[k] = v
    return out


def read_log_obj(p: Path) -> object:
    """读一份运行/处置日志：普通文件、≤LOG_READ_LIMIT、ASCII JSON、无重复键（与 fsutil.loads 同一口径）。"""
    return json.loads(_read_regular(p, LOG_READ_LIMIT).decode("ascii"), object_pairs_hook=_no_dup_pairs)


def nonterminal_log_names(d: Path, done: frozenset[str], roots: LiveRoots | None = None, *,
                          unreadable: str = "raise") -> list[str]:
    """d 下未结案的日志名：intent_tmp 一律算；log 不是对象或 phase 不在 done → 算；其余忽略。目录不存在 → []。
    log 读不出（FIFO、超长、坏 JSON……）：unreadable="raise" → 抛（采样据此判 unverified，关闭扫描据此拒）；
    "include" → 算未结案（livepub 发布／续跑：交给 resolve）。分类与读取上限各处相同（r3 R3-9），只有读不出时的
    去向按调用方原有语义。"""
    if unreadable not in ("raise", "include"):
        raise ValueError(unreadable)
    if roots is not None:
        roots.verify_path(d)
    if not _exists(d):
        return []
    out = []
    for n in sorted(os.listdir(d)):
        kind = log_entry_kind(n)
        if kind == "intent_tmp":
            out.append(n)
            continue
        if kind != "log":
            continue
        if roots is not None:
            roots.verify_path(d / n)
        try:
            obj = read_log_obj(d / n)
        except Exception:  # noqa: BLE001
            if unreadable == "raise":
                raise
            out.append(n)
            continue
        ph = phase_of(obj)
        if ph is None or ph not in done:                    # r4 R4-7／r5 R5-5：phase 不是字符串（数组等）＝未结案，不抛
            out.append(n)
    return out


def phase_of(obj: object) -> str | None:
    """运行／处置日志的阶段（r5 R5-5：扫描与处置入口共用）：对象里 phase 是字符串才返回，否则 None（＝未结案）。"""
    ph = obj.get("phase") if isinstance(obj, dict) else None
    return ph if isinstance(ph, str) else None


def record_line_problem(obj: object, page: str) -> str | None:
    """一行记录是否「合格」（r4 R4-9：采样与 clear-orphans 共用）：对象；v 为 int 且＝1；page＝本页；result 为合格结果；
    非 absent 须 html_sha256、gz_sha256 都是 64 位小写十六进制；absent 两者须为 null。返回问题说明，None＝合格。"""
    if not isinstance(obj, dict):
        return "最近记录不是 JSON 对象"
    v = obj.get("v")
    if type(v) is not int or v != 1 or obj.get("page") != page:
        return "最近记录版本或页名不对"
    result = obj.get("result")
    if not isinstance(result, str) or result not in OK_RECORD_RESULTS:
        return f"最近记录 result={result!r} 不是合格结果"
    h, g = obj.get("html_sha256"), obj.get("gz_sha256")
    if result == "absent":
        if h is not None or g is not None:
            return "最近记录是 absent 却带原件或 .gz 摘要"
        return None
    if not (isinstance(h, str) and _HEX64.fullmatch(h) and isinstance(g, str) and _HEX64.fullmatch(g)):
        return "最近记录缺原件或 .gz 摘要（或格式不对）"
    return None


def _nonterminal_files(roots: LiveRoots, d: Path, done: frozenset[str]) -> list[str]:
    return nonterminal_log_names(d, done, roots)


def _judge_locked(page: str, roots: LiveRoots, deploy: Path, now: datetime, handed_over: bool,
                  ignore_tickets: bool = False) -> PageStatus:
    if roots.test and any(_overlap(Path(deploy), prod) for prod in _prod_roots_list()):
        return PageStatus(page, "unverified", f"测试根下不读生产 C（{deploy}）", True)
    try:
        tickets = [] if ignore_tickets else nonterminal_tickets_for([page], roots)
    except TicketReadError as e:
        return PageStatus(page, "unverified", f"交接票读不出：{e}", True)
    if tickets:
        t = tickets[0]
        age = now - _parse_utc(t["stage_since"])
        stale = age > TICKET_STALE
        return PageStatus(page, "handover",
                          f"交接中：票 {t['tid']}（{t['kind']}）停在 {t['stage']} 已 {age // timedelta(hours=1)} 小时",
                          stale)
    sd = state_dir_for(page, roots)
    roots.verify_path(sd)
    if not _exists(sd):
        if handed_over:
            return PageStatus(page, "bad_record", "已交接却没有状态目录（底稿缺失或状态目录被删）", True)
        return PageStatus(page, "legacy_records", "没有新格式状态目录（未交接，按旧方式比对）", False)
    roots.verify_path(sd / "STOP")
    if _exists(sd / "STOP"):
        return PageStatus(page, "pending", "有 STOP，待处置", True)
    runs = _nonterminal_files(roots, sd / "runs", frozenset({"done", "resolved"}))
    if runs:
        return PageStatus(page, "pending", f"有未结案运行日志 {runs}", True)
    res = _nonterminal_files(roots, sd / "resolve", frozenset({"done"}))
    if res:
        return PageStatus(page, "pending", f"有未完成处置 {res}", True)
    rec = sd / "records.jsonl"
    roots.verify_path(rec)
    if not _exists(rec):
        return PageStatus(page, "bad_record", "缺记录 records.jsonl", True)
    data = _read_regular(rec)
    if not data or not data.endswith(b"\n"):
        return PageStatus(page, "bad_record", "记录为空或尾部有残行", True)
    try:
        # 末行＝最后一个换行前的那一行（不 rstrip：末尾空行就是一行解析不了的记录，与 read_records 同判）
        last = json.loads(data[:-1].rsplit(b"\n", 1)[-1].decode("ascii"),
                          object_pairs_hook=_no_dup_pairs)       # r5 R5-10：与 fsutil.loads 同一严格口径（拒重复键）
    except Exception as e:  # noqa: BLE001
        return PageStatus(page, "bad_record", f"最后一行记录解析不了：{e}", True)
    why = record_line_problem(last, page)                 # r4 R4-9：与 clear-orphans 同一校验
    if why:
        return PageStatus(page, "bad_record", why, True)
    result = last["result"]
    body, gz = deploy / page, deploy / (page + ".gz")
    if result == "absent":
        if not _exists(body) and not _exists(gz):
            return PageStatus(page, "expected_empty", "最近记录是 absent，C 上没有文件（预期空）", False)
        return PageStatus(page, "mismatch", "最近记录是 absent，C 上却有文件", True)
    want_h, want_g = last["html_sha256"], last["gz_sha256"]
    missing = [n for n, f in ((page, body), (page + ".gz", gz)) if not _exists(f)]
    if missing:
        return PageStatus(page, "mismatch", f"C 上缺 {missing}（最近记录 {result}）", True)
    try:
        body_b, gz_b = _read_regular(body), _read_regular(gz)
    except OSError:
        return PageStatus(page, "unverified", "C 上的文件读不出或不是普通文件", True)
    hs, gs = hashlib.sha256(body_b).hexdigest(), hashlib.sha256(gz_b).hexdigest()
    us = None
    if hs == want_h and gs == want_g:          # 两份摘要都符合记录，才解压同一份字节快照
        import gzip
        try:
            us = hashlib.sha256(gzip.decompress(gz_b)).hexdigest()
        except Exception:  # noqa: BLE001
            us = None
    if hs != want_h or gs != want_g or us != hs:
        return PageStatus(page, "mismatch",
                          f"C 与最近记录不符（运行 {last.get('run_id') or last.get('resolve_id')}）", True)
    detail = f"C 与最近记录一致（运行 {last.get('run_id') or last.get('resolve_id')}）"
    yday = (now.astimezone(BJT) - timedelta(days=1)).strftime("%Y-%m-%d")
    ts = last.get("ts_bjt")
    if isinstance(ts, str) and ts[:10] >= yday and not (sd / "archive" / f"{yday}.html.gz").exists():
        detail += f"；提示：缺 {yday} 的归档"
    return PageStatus(page, "ok", detail, False)


def judge_page_held(page: str, roots: LiveRoots, deploy: Path, now: datetime, handed_over: bool = False,
                    ignore_tickets: bool = False) -> PageStatus:
    """调用方已持本页页锁（独占）时的判定入口（r4 R4-5：close-disposal 在持全部页锁时用；不再拿锁，
    判定与 sample_page 锁内部分相同）。读不出 → unverified。"""
    try:
        roots.verify()
        return _judge_locked(page, roots, deploy, now, handed_over, ignore_tickets)
    except Exception as e:  # noqa: BLE001 — 读不出一律「未核实」
        return PageStatus(page, "unverified", f"读不出：{type(e).__name__}: {e}", True)


def sample_page(page: str, roots: LiveRoots, deploy: Path, now: datetime, handed_over: bool = False,
                ignore_tickets: bool = False) -> PageStatus:
    """非阻塞试拿 lock_for(页)（只读打开，不建文件）。拿不到 → 在途；拿到 → 锁内读完再判定；读不出 → 未核实。
    handed_over：调用方按登记告知本页已交接（kept/removed）——此时没有状态目录本身就是告警。"""
    lock = lock_for(page, roots)
    fd = None
    try:
        roots.verify()
        roots.verify_path(lock)
        try:
            fd = os.open(lock, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            fd = None   # 没有锁文件＝没人持锁（写入方会先建锁再写）
        if fd is not None:
            import stat as _stat
            if not _stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(f"{lock} 不是普通文件")
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError as e:
                if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                    rec = _holder_record(page, roots)
                    h, run = rec if rec is not None else (_holder_state(lock), "")
                    note = {"dead": "；持锁进程已不在", "unknown": "；持锁进程未核实"}.get(h, "")
                    return PageStatus(page, "in_flight", f"{lock.name} 被占用（写入在途{note}）", False, h, run)
                raise
        st = _judge_locked(page, roots, deploy, now, handed_over, ignore_tickets)
        if fd is None and _exists(lock):
            return PageStatus(page, "in_flight", "采样期间锁文件出现（写入方刚开始）", False, "unknown")
        return st
    except Exception as e:  # noqa: BLE001 — 读不出一律「未核实」
        return PageStatus(page, "unverified", f"读不出：{type(e).__name__}: {e}", True)
    finally:
        if fd is not None:
            os.close(fd)
