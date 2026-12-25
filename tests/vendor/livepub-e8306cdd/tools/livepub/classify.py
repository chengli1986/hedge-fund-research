"""H→T 快进的登记变化分类（P3 设计增补 V0.5 §3；`ticket needs` 改用它）。

免票变化只有两种，都是「4 个实时页一起、同一方向」：
- P3：4 页都由 direct_c/handed_over_kept 变为 direct_c/removed，同时删掉 A 里的 4 个文件；
- 撤销 P3：恰好把一个已落地的 P3 提交原样反过来。
其他有效登记变化照旧带票；「像 P3」但不满足全部条件的一律停（ClassifyError，不是改为带票）。

只读，在 A 的对象库里做；任何读不出 → 停。树项一律指 `git ls-tree -r -t --full-tree -z` 的完整行
「mode type object」（含树条目）。父关系一律从原始提交对象头的 parent 行读（不用 rev-list --parents）。
所有 git 读取带 GIT_NO_REPLACE_OBJECTS=1；A 是浅克隆、有 info/grafts 或 refs/replace → 停。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import livestate
from livestate import LIVE_PAGES, REGISTRY_REL, SHA_RE, SITE_PATHS_REL, GitRO

__all__ = ["ClassifyError", "Classification", "classify_registry_change", "PROTECTED", "MAX_COMMITS"]

KEPT, REMOVED, LEGACY_STATE = "handed_over_kept", "removed", "not_handed_over"
PAGE_PATHS = {p: "pages/" + p for p in LIVE_PAGES}
PROTECTED: tuple[str, ...] = (REGISTRY_REL, SITE_PATHS_REL, *PAGE_PATHS.values())
PARENT_TREES = ("pages", "metadata")
REG_OK_PREFIX = "100644 blob "
PAGE_BLOB_MODES = ("100644", "100755")
MAX_COMMITS = 10000          # H..T、X..H 与第一父链回溯的上限；超过 → 停（不做部分判断）


class ClassifyError(Exception):
    """分类停：读不出、历史不可信、或「像 P3」但不满足全部条件。"""


@dataclass(frozen=True)
class Classification:
    pages: tuple[str, ...]
    cls: str                     # none | ticket | p3 | p3_revert
    h: str
    t: str
    x: str | None = None
    p: str | None = None

    def explain(self) -> dict:
        return {"pages": list(self.pages), "class": self.cls, "h": self.h, "t": self.t, "x": self.x, "p": self.p}


class NoReplaceGit(GitRO):
    """GitRO 加 GIT_NO_REPLACE_OBJECTS=1：对象读取不受 refs/replace 影响（增补 §3 第 0 条）。"""

    def _env(self, network: bool) -> dict[str, str]:
        env = super()._env(network)
        env["GIT_NO_REPLACE_OBJECTS"] = "1"
        return env


Quad = tuple[str, str, str, "str | None"]


class _Ctx:
    def __init__(self, git: GitRO):
        self.g = git if isinstance(git, NoReplaceGit) else NoReplaceGit(git.repo, timeout=git.timeout)
        self._parents: dict[str, list[str]] = {}
        self._prot: dict[str, dict[str, str]] = {}
        self._full: dict[str, dict[str, str]] = {}
        self._reg: dict[str, livestate.Registry] = {}
        self._anc: dict[tuple[str, str], bool] = {}

    # ---- 历史可信（第 0 条）
    def trust_checks(self) -> None:
        r = self.g.run("rev-parse", "--is-shallow-repository")
        if not r.ok or r.text().strip() not in ("true", "false"):
            raise ClassifyError("读不出 A 是否浅克隆")
        if r.text().strip() == "true":
            raise ClassifyError("A 是浅克隆：父链不可信")
        r = self.g.run("rev-parse", "--path-format=absolute", "--git-path", "info/grafts")
        gp = r.text().strip()
        if not r.ok or not gp:
            raise ClassifyError("读不出 A 的 info/grafts 路径")
        try:
            os.lstat(gp)            # 只有明确「不存在」才继续；权限等其他读不出一律停（lexists 会把 EACCES 当不存在）
        except FileNotFoundError:
            pass
        except OSError as e:
            raise ClassifyError(f"读不出 A 的 info/grafts：{e}") from e
        else:
            raise ClassifyError("A 有 info/grafts：父链可被改写")
        r = self.g.run("rev-parse", "--glob=refs/replace/*")
        if not r.ok:
            raise ClassifyError("读不出 A 的 refs/replace")
        if r.text().strip():
            raise ClassifyError("A 有 refs/replace：对象读取可被替换")

    # ---- 基础读取
    def commit_ok(self, c: str, what: str) -> None:
        if not SHA_RE.fullmatch(c or ""):
            raise ClassifyError(f"{what} 不是 40 位小写提交号：{c!r}")
        r = self.g.run("cat-file", "-t", c)
        if not r.ok or r.text().strip() != "commit":
            raise ClassifyError(f"{what} {c[:12]} 在 A 里读不出或不是提交")

    def parents(self, c: str) -> list[str]:
        if c not in self._parents:
            r = self.g.run("cat-file", "commit", c)
            if not r.ok:
                raise ClassifyError(f"提交 {c[:12]} 读不出")
            head = r.out.split(b"\n\n", 1)[0].decode("utf-8", "replace")
            ps = [ln[7:] for ln in head.split("\n") if ln.startswith("parent ")]
            if not all(SHA_RE.fullmatch(p) for p in ps):
                raise ClassifyError(f"提交 {c[:12]} 的 parent 行不合法")
            self._parents[c] = ps
        return self._parents[c]

    def _ls_tree(self, c: str, paths: tuple[str, ...] = ()) -> dict[str, str]:
        args = ["-r", "-t", "--full-tree", "-z", c]
        if paths:
            args += ["--", *paths]
        r = self.g.run("ls-tree", *args)
        if not r.ok:
            raise ClassifyError(f"提交 {c[:12]} 的树读不出")
        m: dict[str, str] = {}
        for rec in r.out.split(b"\0"):
            if not rec:
                continue
            meta, sep, path = rec.partition(b"\t")
            parts = meta.decode("ascii", "replace").split()
            if not sep or len(parts) != 3:
                raise ClassifyError(f"提交 {c[:12]} 的 ls-tree 输出不合法")
            m[path.decode("utf-8", "surrogateescape")] = " ".join(parts)
        return m

    def prot(self, c: str) -> dict[str, str]:
        """受保护项（REG、SP、4 个 pages/<页>，含其下级条目）的完整树项。"""
        if c not in self._prot:
            m = self._ls_tree(c, PROTECTED)
            self._prot[c] = {k: v for k, v in m.items()
                             if any(k == p or k.startswith(p + "/") for p in PROTECTED)}
            reg = self._prot[c].get(REGISTRY_REL)
            if reg is not None and not reg.startswith(REG_OK_PREFIX):
                raise ClassifyError(f"提交 {c[:12]} 的 {REGISTRY_REL} 树项不是 100644 blob（{reg}）")
        return self._prot[c]

    def full(self, c: str) -> dict[str, str]:
        if c not in self._full:
            self._full[c] = self._ls_tree(c)
        return self._full[c]

    def reg(self, c: str) -> livestate.Registry:
        if c not in self._reg:
            self.prot(c)        # 先核 REG 树项模式
            try:
                self._reg[c] = livestate.registry_at_commit(self.g, c)
            except livestate.RegistryError as e:
                raise ClassifyError(f"提交 {c[:12]} 的登记读不出或不合法：{e}") from e
        return self._reg[c]

    def quads(self, c: str) -> dict[str, Quad]:
        return {p: (e.owner, e.write_mode, e.state, e.frozen_blob) for p, e in self.reg(c).pages.items()}

    def is_anc(self, a: str, b: str) -> bool:
        k = (a, b)
        if k not in self._anc:
            v = True if a == b else self.g.is_ancestor(a, b)
            if v is None:
                raise ClassifyError(f"读不出 {a[:12]} 是否为 {b[:12]} 的祖先")
            self._anc[k] = v
        return self._anc[k]

    # ---- 区间与逐边
    def range_commits(self, base: str, tip: str) -> list[str]:
        """base..tip：沿原始父关系从 tip 回溯，不含 base 及其祖先。"""
        out: list[str] = []
        seen: set[str] = set()
        stack = [tip]
        while stack:
            c = stack.pop()
            if c in seen:
                continue
            seen.add(c)
            if self.is_anc(c, base):
                continue
            out.append(c)
            if len(out) > MAX_COMMITS:
                raise ClassifyError(f"{base[:12]}..{tip[:12]} 超过 {MAX_COMMITS} 个提交，停")
            stack.extend(self.parents(c))
        return out

    def edge_changes(self, c: str, q: str) -> tuple[set[str], set[str], bool]:
        """(登记四元组有变化的页, pages/<页> 树项有变化的页, REG/SP 树项是否有变化)。"""
        pc, pq = self.prot(c), self.prot(q)

        def diff_under(p: str) -> bool:
            keys = {k for k in set(pc) | set(pq) if k == p or k.startswith(p + "/")}
            return any(pc.get(k) != pq.get(k) for k in keys)

        meta_changed = diff_under(REGISTRY_REL) or diff_under(SITE_PATHS_REL)
        page_changed = {p for p, path in PAGE_PATHS.items() if diff_under(path)}
        reg_changed: set[str] = set()
        if meta_changed:
            qc, qq = self.quads(c), self.quads(q)
            reg_changed = {p for p in LIVE_PAGES if qc[p] != qq[p]}
        return reg_changed, page_changed, meta_changed

    def touches_protected(self, c: str) -> bool:
        return any(self.prot(c) != self.prot(q) for q in self.parents(c))

    # ---- 第 4 条：P3 形状
    def p3_shape(self, a: str, b: str, direction: str) -> None:
        """a→b 是 P3（direction=p3：a 有 4 页、b 无）或撤销形状（p3_revert：a 无、b 有）。"""
        ta, tb = self.full(a), self.full(b)
        pages = set(PAGE_PATHS.values())
        for path in set(ta) | set(tb):
            x, y = ta.get(path), tb.get(path)
            if x == y:
                continue
            if path in pages:
                if direction == "p3" and x is not None and y is None:
                    continue
                if direction == "p3_revert" and x is None and y is not None:
                    continue
            if path == REGISTRY_REL and x is not None and y is not None \
                    and x.startswith(REG_OK_PREFIX) and y.startswith(REG_OK_PREFIX):
                continue
            if path in PARENT_TREES and x is not None and y is not None \
                    and x.split()[:2] == y.split()[:2] == ["040000", "tree"]:
                continue
            raise ClassifyError(f"{a[:12]}→{b[:12]} 整树差异超出 P3 许可：{path}：{x} → {y}")
        for path in pages:
            if direction == "p3" and not (path in ta and path not in tb):
                raise ClassifyError(f"{path} 不是「{a[:12]} 有、{b[:12]} 无」")
            if direction == "p3_revert" and not (path not in ta and path in tb):
                raise ClassifyError(f"{path} 不是「{a[:12]} 无、{b[:12]} 有」")
        ra, rb = self.reg(a).pages, self.reg(b).pages
        src, dst = (KEPT, REMOVED) if direction == "p3" else (REMOVED, KEPT)
        for p in LIVE_PAGES:
            ea, eb = ra[p], rb[p]
            if not (ea.write_mode == eb.write_mode == "direct_c" and ea.state == src and eb.state == dst):
                raise ClassifyError(f"{p} 不是 direct_c 的 {src}→{dst}（{ea.write_mode}/{ea.state} → "
                                    f"{eb.write_mode}/{eb.state}）：P3 须 4 页同向")
            if ea.owner != eb.owner:
                raise ClassifyError(f"{p} 的 owner 变了")
        if direction == "p3":
            for p, path in PAGE_PATHS.items():
                mode, typ, obj = ta[path].split()
                if mode not in PAGE_BLOB_MODES or typ != "blob":
                    raise ClassifyError(f"{a[:12]}:{path} 不是普通文件（{ta[path]}）")
                if obj != ra[p].frozen_blob:
                    raise ClassifyError(f"{a[:12]}:{path} 的 blob {obj[:12]} ≠ 登记 frozen_blob")

    def find_x(self, h: str) -> tuple[str, str]:
        """撤销候选 X：H 的原始第一父链上，最近一个改过受保护项的提交。更早的候选都因这个提交落在其 X..H 里而落选，
        所以候选至多一个；它还须满足 P3 全部条件、且 X..H 所有提交逐父都没改过受保护项。"""
        c, n = h, 0
        while True:
            n += 1
            if n > MAX_COMMITS:
                raise ClassifyError(f"撤销：H 的第一父链回溯超过 {MAX_COMMITS} 个提交仍没找到候选 X，停")
            ps = self.parents(c)
            if not ps:
                raise ClassifyError("撤销：H 的第一父链上找不到候选 X（没有改过受保护项的提交）")
            if self.touches_protected(c):
                break
            c = ps[0]
        x = c
        if len(self.parents(x)) != 1:
            raise ClassifyError(f"撤销：第一父链上最近改过受保护项的提交 {x[:12]} 不是单父提交，找不到候选 X")
        p = self.parents(x)[0]
        try:
            self.p3_shape(p, x, "p3")
        except ClassifyError as e:
            raise ClassifyError(f"撤销：最近改过受保护项的提交 {x[:12]} 不是合法 P3（{e}），找不到候选 X") from e
        for c in self.range_commits(x, h):
            if self.touches_protected(c):
                raise ClassifyError(f"撤销：X={x[:12]} 之后的提交 {c[:12]} 改过受保护项，找不到候选 X")
        return x, p


def classify_registry_change(git: GitRO, h: str, t: str) -> Classification:
    """增补 V0.5 §3。返回分类；任何不满足 → ClassifyError（调用方按停处理）。"""
    cx = _Ctx(git)
    cx.trust_checks()
    cx.commit_ok(h, "H")
    cx.commit_ok(t, "T")
    # 第 1 条：端点登记
    qh, qt = cx.quads(h), cx.quads(t)
    for p in LIVE_PAGES:
        if qh[p][0] != qt[p][0]:
            raise ClassifyError(f"{p} 的 owner 由 {qh[p][0]!r} 变为 {qt[p][0]!r}：停")
    e_end = {p for p in LIVE_PAGES if qh[p] != qt[p]}
    if h == t:
        return Classification((), "none", h, t)
    if not cx.is_anc(h, t):
        raise ClassifyError(f"T {t[:12]} 不是 H {h[:12]} 的后代")
    # 第 2 条：逐提交逐父扫描
    commits = cx.range_commits(h, t)
    e_edge: set[str] = set()
    p3_commits: list[str] = []
    for c in commits:
        ps = cx.parents(c)
        is_p3 = False
        for q in ps:
            reg_changed, page_changed, meta_changed = cx.edge_changes(c, q)
            if page_changed:
                rq = cx.reg(q).pages
                bad = sorted(p for p in page_changed
                             if rq[p].state in (KEPT, REMOVED) and p not in reg_changed)
                if bad:
                    raise ClassifyError(f"提交 {c[:12]} 相对父 {q[:12]} 改了 {bad} 的页面，却没改这些页的登记：停")
            if len(ps) >= 2:
                if meta_changed:
                    raise ClassifyError(f"合并提交 {c[:12]} 相对父 {q[:12]} 改了 {REGISTRY_REL} 或 "
                                        f"{SITE_PATHS_REL}：登记改动必须是线性提交")
                if page_changed:
                    live: set[str] = set()
                    for z in dict.fromkeys([h, t, c, *ps]):
                        live |= {p for p, e in cx.reg(z).pages.items() if e.state != LEGACY_STATE}
                    hit = sorted(page_changed & live)
                    if hit:
                        raise ClassifyError(f"合并提交 {c[:12]} 相对父 {q[:12]} 改了已交接页 {hit}：停")
            if reg_changed:
                rc_, rq_ = cx.reg(c).pages, cx.reg(q).pages
                if any({rc_[p].state, rq_[p].state} == {KEPT, REMOVED} for p in reg_changed):
                    is_p3 = True
            e_edge |= reg_changed
        if is_p3:
            p3_commits.append(c)
    if not p3_commits:
        # 第 3 条
        if e_edge != e_end:
            raise ClassifyError(f"区间内有相互抵消的登记变化：各边变化页 {sorted(e_edge)} ≠ 端点变化页 {sorted(e_end)}")
        pages = tuple(sorted(e_end))
        return Classification(pages, "ticket" if pages else "none", h, t)
    # 第 4 条
    if commits != [t] or cx.parents(t) != [h]:
        raise ClassifyError("含 P3 类提交时 H..T 必须恰好一个提交＝T、其唯一父＝H（P3 与撤销不能同批、不能夹带别的提交）")
    states_h = {cx.reg(h).pages[p].state for p in LIVE_PAGES}
    if states_h == {KEPT}:
        cx.p3_shape(h, t, "p3")
        return Classification((), "p3", h, t)
    if states_h == {REMOVED}:
        cx.p3_shape(h, t, "p3_revert")
        x, p = cx.find_x(h)
        pp, pt = cx.prot(p), cx.prot(t)
        for page, path in PAGE_PATHS.items():
            if pt.get(path) != pp.get(path):
                raise ClassifyError(f"撤销：T 的 {path} 树项（{pt.get(path)}）≠ P {p[:12]} 的（{pp.get(path)}）")
        if pt.get(REGISTRY_REL) != pp.get(REGISTRY_REL):
            raise ClassifyError(f"撤销：T 的 {REGISTRY_REL} 与 P {p[:12]} 的不是同一个 blob")
        return Classification((), "p3_revert", h, t, x=x, p=p)
    raise ClassifyError(f"含 P3 类提交，但 H 的 4 页状态 {sorted(states_h)} 不是全 kept 或全 removed")


def _selftest_path() -> Path:      # pragma: no cover — 便于人工核对加载位置
    return Path(__file__).resolve()
