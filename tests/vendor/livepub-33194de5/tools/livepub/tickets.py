#!/usr/bin/env python3
"""交接票：存储、阶段机、排空屏障、快进操作（live-pages 设计 V0.7 §2.2、§7、§17；P1b T1/T2）。

票文件 `<live_state>/handover-tickets/<TID>.json`。P1a 已上线的读端（livestate._validate_ticket）只认
10 个固定字段且要求 v=1；本模块写出的每一张票都必须仍能被它读（tests/livepub/test_tickets_compat.py）。

改票一律在票目录锁 `.lock` 内：读回现票 → 核前置条件 → 写新票（原子写＋读回）→ 放锁。

阶段（任务书「我定的实现选择」第 3 条；R7-B4 给 handover 加了 deploying）：
  handover: open → drained → deploying → deployed → registry_landed → baselined → verified → released
  p3:       open → drained → registry_landed → verified → released
  rollback: open → drained → preserved → disposed → registry_restored → code_restored → verified → released
终态：released / aborted（只从 open、drained，且从没登记过操作）/ superseded（被回退票接替）。
回退票的起点（r1 M-03）：--supersedes <非终态原票>（接替，原票改 superseded），或 --follows <已放行原票>
（原票已 released、首发失败超窗：不走接替，原票保留终态历史）。两者二选一。

每次推进都先重核「此刻仍须成立的条件」（R7-M2），再核目标阶段的推进条件。代码能核的由 Probes 读现场；
代码核不了的（用户确认、§3.4 证据）用 --evidence 带时刻记进票，工具只核「有没有记」。

快进操作（R7-B1）：check 写持久的 planned 占位并建操作锁 op-<TID>-<n>.lock；switch_a（或 ff-run）拿住这把锁、
git 子进程继承；op-begin/op-end 要持锁证明；op-settle 自己非阻塞拿到这把锁才结案；op-end 与 op-settle
共用同一套读回（A 的 HEAD、登记在工作区与 index 三处都等于 H → not_applied，都等于 T → done，否则保持）。
"""
from __future__ import annotations

import os
import re
import stat as _stat
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Iterator, Mapping

sys.dont_write_bytecode = True
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import fsutil  # noqa: E402
import livestate  # noqa: E402
from livestate import GitRO, LiveRoots, REGISTRY_REL  # noqa: E402

TICKET_DIR = livestate.TICKET_DIR
STAGES: dict[str, tuple[str, ...]] = {
    "handover": ("open", "drained", "deploying", "deployed", "registry_landed", "baselined", "verified", "released"),
    "p3": ("open", "drained", "registry_landed", "verified", "released"),
    "rollback": ("open", "drained", "preserved", "disposed", "registry_restored", "code_restored", "verified",
                 "released"),
}
TERMINAL = livestate.TERMINAL_STAGES
OP_STAGE = {"handover": "deployed", "p3": "drained", "rollback": "disposed"}
OP_KINDS = frozenset({"start", "resume", "l2"})
OP_STATES = frozenset({"planned", "running", "done", "not_applied"})
ACTIVE_OPS = frozenset({"planned", "running"})
TARGET_STATE = {"handover": ("direct_c", "handed_over_kept"), "p3": ("direct_c", "removed"),
                "rollback": ("legacy", "not_handed_over")}
RELEASE_WINDOW = timedelta(minutes=10)
BARRIER_WAIT_S = 300.0
TICKET_LOCK_WAIT_S = 30.0
OP_LOCK_VAR = "OP_LOCK_FD"
TID_RE = re.compile(r"^(handover|p3|rollback)-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}$")
SHA_RE = livestate.SHA_RE
HEX64 = re.compile(r"^[0-9a-f]{64}$")
REQ_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,127}$")
# 必须带 --evidence 的推进（代码核不了的人工确认）
EVIDENCE_REQUIRED = {("handover", "verified"), ("p3", "verified"), ("rollback", "verified")}


class TicketError(Exception):
    """改票被拒（CLI 映射为 2；票与现场都没动）。"""


# ================================================================ 路径与锁

def ticket_dir(roots: LiveRoots) -> Path:
    return roots.live_state / TICKET_DIR


def ticket_path(roots: LiveRoots, tid: str) -> Path:
    if not TID_RE.fullmatch(tid or ""):
        raise TicketError(f"票号格式不对：{tid!r}")
    return ticket_dir(roots) / f"{tid}.json"


def op_lock_path(roots: LiveRoots, tid: str, n: int) -> Path:
    ticket_path(roots, tid)
    return ticket_dir(roots) / f"op-{tid}-{int(n)}.lock"


def _ensure_dirs(roots: LiveRoots) -> None:
    roots.verify()
    top = roots.live_state.parent
    if not top.is_dir():
        raise TicketError(f"{top} 不存在（状态根应已存在）")
    fsutil.ensure_dir_chain(top, ticket_dir(roots))


@contextmanager
def ticket_lock(roots: LiveRoots, wait_s: float = TICKET_LOCK_WAIT_S) -> Iterator[int]:
    _ensure_dirs(roots)
    fd = fsutil.open_lock(ticket_dir(roots) / ".lock")
    try:
        if not fsutil.flock_wait(fd, wait_s):
            raise TicketError(f"票目录锁 {wait_s:.0f} 秒内拿不到（另一个会话正在改票）")
        yield fd
    finally:
        os.close(fd)


def _read(roots: LiveRoots, tid: str) -> dict:
    p = ticket_path(roots, tid)
    try:
        data = fsutil.read_regular(p, 1 << 20)
        obj = fsutil.loads(data)
    except FileNotFoundError:
        raise TicketError(f"票 {tid} 不存在") from None
    except Exception as e:  # noqa: BLE001
        raise TicketError(f"票 {tid} 读不出：{e}") from e
    try:
        livestate._validate_ticket(obj, p.name)
    except livestate.TicketReadError as e:
        raise TicketError(str(e)) from e
    return obj


def _write(roots: LiveRoots, t: dict) -> None:
    p = ticket_path(roots, t["tid"])
    livestate._validate_ticket(t, p.name)        # 写之前就按 P1a 读端校验一次
    fsutil.atomic_write_json(p, t)
    back = _read(roots, t["tid"])
    if back != t:
        raise TicketError(f"票 {t['tid']} 读回与写入不符")


def all_tickets(roots: LiveRoots) -> list[dict]:
    try:
        return livestate.read_tickets(roots)
    except livestate.TicketReadError as e:
        raise TicketError(str(e)) from e


def _hist(t: dict, what: str, now: datetime, **extra) -> None:
    t["history"].append({"at": fsutil.iso(now), "what": what, **extra})


def _set_stage(t: dict, stage: str, now: datetime) -> None:
    t["stage"] = stage
    t["stage_since"] = fsutil.iso(now)
    t["stage_at"][stage] = fsutil.iso(now)
    _hist(t, f"stage→{stage}", now)


# ================================================================ 现场读取（可在测试里替换）

class Probes:
    """读现场。生产读真实 crontab、/proc、git；测试根下 crontab 读 <root>/crontab.txt。"""

    def __init__(self, roots: LiveRoots):
        self.roots = roots

    def crontab_sha256(self) -> str:
        if self.roots.test:
            p = Path(self.roots.root) / "crontab.txt"
            b = fsutil.read_or_none(p) or b""
            return fsutil.sha256_bytes(b)
        try:
            r = subprocess.run(["crontab", "-l"], capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise TicketError(f"crontab -l 读不出：{e}") from e
        if r.returncode == 0:
            return fsutil.sha256_bytes(r.stdout)
        if b"no crontab" in r.stderr:
            return fsutil.sha256_bytes(b"")
        raise TicketError(f"crontab -l 退出 {r.returncode}")

    def quiesce_hits(self, patterns: Iterable[str]) -> list[str]:
        pats = [p for p in patterns if p]
        if not pats:
            return []
        mine = fsutil.ancestors()
        hits = []
        for pid, argv, _cwd, _comm in fsutil.iter_procs():
            if pid in mine:
                continue
            line = " ".join(argv)
            for p in pats:
                if p in line:
                    hits.append(f"{pid}:{line[:160]}")
                    break
        return hits

    def git_in_a(self) -> list[str]:
        a = os.path.realpath(self.roots.registry_repo)
        out = []
        for pid, argv, cwd, comm in fsutil.iter_procs():
            if comm != "git" and not (argv and os.path.basename(argv[0]) == "git"):
                continue
            in_a = cwd is not None and (cwd == a or cwd.startswith(a + "/"))
            for i, x in enumerate(argv[:-1]):
                if x == "-C" and os.path.realpath(argv[i + 1]) == a:
                    in_a = True
            if in_a:
                out.append(f"{pid}:{' '.join(argv)[:160]}")
        return out

    def a_git(self) -> GitRO:
        self.roots.verify()
        return GitRO(Path(self.roots.registry_repo))

    def a_head(self) -> str | None:
        return self.a_git().rev_verify("HEAD")

    def a_branch(self) -> str | None:
        return self.a_git().symbolic_head()

    def a_registry(self) -> livestate.Registry:
        return livestate.live_registry(self.roots)

    def a_op_markers(self) -> list[str]:
        gd = Path(self.roots.registry_repo) / ".git"
        return [n for n in ("index.lock", "HEAD.lock", "MERGE_HEAD", "rebase-merge", "rebase-apply",
                            "CHERRY_PICK_HEAD", "refs/heads/main.lock") if os.path.lexists(gd / n)]

    def b_tip(self) -> str | None:
        """读 B 前先核 A 的 origin 地址绑定（r4 R4-4：与写端 switch_a 同一规则、同一网络环境）；不成立 → None（读不出）。"""
        g = self.a_git()
        if g.origin_bound_problem() is not None:
            return None
        r, _why = g.ls_remote_main()
        return r

    def deploy_state(self, repo: str) -> tuple[str | None, bool]:
        rp = Path(repo)
        if self.roots.test:
            self.roots.verify_path(rp)
        g = GitRO(rp)
        head = g.rev_verify("HEAD")
        r = g.run("status", "--porcelain", "-z")
        return head, (r.ok and r.out == b"")

    def c_hashes(self, page: str) -> tuple[str | None, str | None]:
        d = Path(self.roots.deploy)
        return fsutil.sha256_file(d / page), fsutil.sha256_file(d / (page + ".gz"))

    def page_status(self, page: str, now: datetime, held: bool = False) -> livestate.PageStatus:
        """held：调用方已持本页页锁（close-disposal），用不拿锁的判定入口，判定口径与采样相同（r4 R4-5）。"""
        if held:
            return livestate.judge_page_held(page, self.roots, Path(self.roots.deploy), now,
                                             handed_over=True, ignore_tickets=True)
        return livestate.sample_page(page, self.roots, Path(self.roots.deploy), now,
                                     handed_over=True, ignore_tickets=True)

    def last_record(self, page: str) -> dict | None:
        p = livestate.state_dir_for(page, self.roots) / "records.jsonl"
        b = fsutil.read_or_none(p, 64 << 20)
        if not b:
            return None
        if not b.endswith(b"\n"):
            raise TicketError(f"{page} 记录尾部有残行")
        return fsutil.loads(b.rstrip(b"\n").rsplit(b"\n", 1)[-1])

    def lock_paths(self, pages: Iterable[str]) -> list[Path]:
        """排空屏障的锁序：站点锁 → livepub 页锁（按页名）→ GMIA 锁。"""
        pages = sorted(set(pages))
        out = [Path(self.roots.site_lock)]
        out += [livestate.lock_for(p, self.roots) for p in pages if p not in livestate.GMIA_PAGES]
        if set(pages) & livestate.GMIA_PAGES:
            out.append(self.roots.gmia_lock)
        return out


# ================================================================ 条件

def _evidence_since(t: dict, stage_from: str) -> list[dict]:
    since = t["stage_at"].get(stage_from)
    return [e for e in t["evidence"] if since is None or e["at"] >= since]


def _cond_cron(t: dict, pr: Probes, which: str) -> list[str]:
    want = t[f"cron_{which}_sha256"]
    if want is None:
        return []
    got = pr.crontab_sha256()
    return [] if got == want else [f"crontab sha256 {got[:12]} ≠ 票里的 {which} 版 {want[:12]}"]


def _cond_quiet(t: dict, pr: Probes) -> list[str]:
    hits = pr.quiesce_hits(t["quiesce_patterns"])
    return [f"仍有停旧清单里的进程：{hits[:3]}"] if hits else []


def _cond_deploy(t: dict, pr: Probes, sha_field: str) -> list[str]:
    repo, want = t["deploy_repo"], t[sha_field]
    if repo is None:
        if t.get("kind") == "handover":            # r3 R3-7：handover 票必有部署检出；null 不能省掉部署核对
            return ["handover 票缺 deploy_repo（票内容异常）：报告用户"]
        return []
    if not (isinstance(repo, str) and os.path.isabs(repo)):
        return [f"票里的 deploy_repo 不合法（{repo!r}）"]
    head, clean = pr.deploy_state(repo)
    out = []
    if head != want:
        out.append(f"{repo} HEAD {str(head)[:12]} ≠ 票里的 {sha_field} {str(want)[:12]}")
    if not clean:
        out.append(f"{repo} 工作区不干净（或读不出）")
    return out


def _cond_registry(t: dict, pr: Probes, state: tuple[str, str]) -> list[str]:
    """A 的 HEAD＝T（rollback 为 h_restore 的 T），且票里各页的有效登记等于目标状态；kept 的 frozen＝T 中的 blob。"""
    try:
        reg = pr.a_registry()
    except livestate.RegistryError as e:
        return [f"A 的登记读不出：{e}"]
    out = []
    if reg.commit != t["t"]:
        out.append(f"A HEAD {reg.commit[:12]} ≠ 票里的 T {t['t'][:12]}")
    for p in t["pages"]:
        e = reg.pages[p]
        if (e.write_mode, e.state) != state:
            out.append(f"{p} 登记是 {e.write_mode}/{e.state}，应为 {state[0]}/{state[1]}")
        elif state[1] == "handed_over_kept":
            st, blob, _m = pr.a_git().tree_entry_mode(t["t"], f"pages/{p}")
            if st != "ok" or e.frozen_blob != blob:
                out.append(f"{p} frozen_blob {e.frozen_blob} ≠ T 中的 pages/{p}（{st} {blob}）")
    return out


def _cond_registry_legacy_now(t: dict, pr: Probes) -> list[str]:
    """回退票 registry_restored 起：各页登记不是 direct_c；本票实际执行过恢复快进（有 done 操作）时，
    还要求 A HEAD 上本票各页的有效登记＝本票 T 的有效登记（r1 M-04）。"""
    try:
        reg = pr.a_registry()
    except livestate.RegistryError as e:
        return [f"A 的登记读不出：{e}"]
    out = [f"{p} 登记不是 legacy" for p in t["pages"] if reg.is_direct_c(p)]
    if any(o["state"] == "done" for o in t["ops"]):
        try:
            want = livestate.registry_at_commit(pr.a_git(), t["t"]).effective()
        except livestate.RegistryError as e:
            return out + [f"T {t['t'][:12]} 的登记读不出：{e}"]
        got = reg.effective()
        out += [f"{p} 的有效登记 {got[p]} ≠ 本票 T 的 {want[p]}" for p in t["pages"] if got[p] != want[p]]
    return out


def _cond_no_active_ops(t: dict) -> list[str]:
    act = [o["n"] for o in t["ops"] if o["state"] in ACTIVE_OPS]
    return [f"还有未结束的快进操作 {act}"] if act else []


def _cond_last_op_done(t: dict) -> list[str]:
    if not t["ops"] or t["ops"][-1]["state"] != "done":
        return ["快进操作还不是 done"]
    return []


def _cond_baselines(t: dict, pr: Probes) -> list[str]:
    out = []
    for p in t["pages"]:
        b = t["baselines"].get(p)
        if not b:
            out.append(f"{p} 没有底稿")
            continue
        h, g = pr.c_hashes(p)
        if (h, g) != (b["html_sha256"], b["gz_sha256"]):
            out.append(f"{p} C 当前哈希 ≠ 底稿")
    return out


def _sampled_pages(t: dict, pr: Probes, skip_legacy: bool) -> tuple[list[str], list[str]]:
    """(要采样的页, 问题)。skip_legacy（回退票）：A 的登记里仍是 legacy 的页跳过（r1 M-03 ①）。"""
    pages = list(t["pages"])
    if skip_legacy:
        try:
            reg = pr.a_registry()
        except livestate.RegistryError as e:
            return [], [f"A 的登记读不出：{e}"]
        pages = [p for p in pages if reg.is_direct_c(p)]
    return pages, []


def _cond_pages_consistent(t: dict, pr: Probes, now: datetime, skip_legacy: bool = False,
                           held: bool = False) -> list[str]:
    """各页采样 ok／expected_empty。skip_legacy（回退票）：A 的登记里仍是 legacy 的页跳过——从未交接或已改回，
    由旧入口管，不要求新格式记录（r1 M-03 ①）。held：调用方已持全部页锁（close-disposal，r4 R4-5）。"""
    pages, out = _sampled_pages(t, pr, skip_legacy)
    if out:
        return out
    for p in pages:
        st = pr.page_status(p, now, held=held)
        if st.verdict not in ("ok", "expected_empty"):
            out.append(f"{p}：{st.verdict}（{st.detail}）")
    return out


def _cond_preserved(t: dict) -> list[str]:
    return [f"{p} 没有保全记录" for p in t["pages"] if p not in t["preserved"]]


def _needs_evidence(t: dict, to: str) -> list[str]:
    if (t["kind"], to) in EVIDENCE_REQUIRED:
        prev = STAGES[t["kind"]][STAGES[t["kind"]].index(to) - 1]
        if not _evidence_since(t, prev):
            return [f"推进到 {to} 须带 --evidence（§3.4 证据／旧代码 dry-run 等人工确认）"]
    return []


def _origin_tid(t: dict) -> str | None:
    """回退票的原票：接替的（supersedes）或跟随的已放行票（follows）。"""
    return t.get("supersedes") or t.get("follows")


def _original_landed(roots: LiveRoots, t: dict) -> bool:
    src = _origin_tid(t)
    if not src:
        return False
    o = _read(roots, src)
    return "registry_landed" in o["stage_at"]


def holding_conditions(roots: LiveRoots, t: dict, pr: Probes, now: datetime) -> list[str]:
    """票停在当前阶段时「此刻仍须成立的条件」（R7-M2）。被后续步骤替代的旧条件不再要求。"""
    k, s = t["kind"], t["stage"]
    i = STAGES[k].index(s)
    at = lambda name: i >= STAGES[k].index(name)  # noqa: E731
    out: list[str] = []
    if k == "handover":
        if not at("verified"):
            out += _cond_cron(t, pr, "stopped")
        else:
            out += _cond_cron(t, pr, "restore")
        if not at("deploying"):
            out += _cond_quiet(t, pr)
        if at("deployed"):
            out += _cond_deploy(t, pr, "deploy_sha")
        if at("registry_landed"):
            out += _cond_registry(t, pr, TARGET_STATE[k])
        if at("baselined"):
            out += _cond_baselines(t, pr)
        if at("verified"):
            out += _cond_no_active_ops(t)
    elif k == "p3":
        if at("registry_landed"):
            out += _cond_registry(t, pr, TARGET_STATE[k])
        if at("verified"):
            out += _cond_no_active_ops(t) + _cond_pages_consistent(t, pr, now)
    else:  # rollback：旧定时行一直保持注释，直到放行前最后一步（R7-B4）
        out += _cond_cron(t, pr, "stopped")
        if at("preserved"):
            out += _cond_preserved(t)
        if at("disposed"):
            out += _cond_pages_consistent(t, pr, now, skip_legacy=True)
        if at("registry_restored"):
            out += _cond_registry_legacy_now(t, pr)
        if at("code_restored"):
            out += _cond_deploy(t, pr, "old_sha")
        if at("verified"):
            out += _cond_no_active_ops(t)
    return out


def entry_conditions(roots: LiveRoots, t: dict, to: str, pr: Probes, now: datetime) -> list[str]:
    """推进到 to 之前要满足的条件（在 holding_conditions 之外另核）。"""
    k = t["kind"]
    out: list[str] = _needs_evidence(t, to)
    if k == "handover":
        if to == "drained":
            out += ["排空屏障只能由 drain 推进"]
        elif to == "deploying":
            out += _cond_quiet(t, pr) + _cond_cron(t, pr, "stopped")       # 部署前紧邻重核（R7-B3）
        elif to == "deployed":
            out += _cond_deploy(t, pr, "deploy_sha")
        elif to == "registry_landed":
            out += _cond_last_op_done(t) + _cond_registry(t, pr, TARGET_STATE[k])
        elif to == "baselined":
            out += _cond_baselines(t, pr)
        elif to == "verified":
            out += _cond_cron(t, pr, "restore") + _cond_no_active_ops(t)
    elif k == "p3":
        if to == "drained":
            out += ["排空屏障只能由 drain 推进"]
        elif to == "registry_landed":
            out += _cond_last_op_done(t) + _cond_registry(t, pr, TARGET_STATE[k])
        elif to == "verified":
            out += _cond_no_active_ops(t) + _cond_pages_consistent(t, pr, now)
    else:
        if to == "drained":
            out += ["排空屏障只能由 drain 推进"]
        elif to == "preserved":
            out += ["保全只能由 preserve 推进"]
        elif to == "disposed":
            if not t["disposal_closed"]:
                out.append("还没写「处置关闭」（先 close-disposal）")
            if not t["barrier"].get("disposal_drained"):
                out.append("处置关闭没有排空回执（barrier.disposal_drained）：重跑 close-disposal")
            for p in t["pages"]:
                left = unfinished_rids(roots, p)
                if left:
                    out.append(f"{p} 还有未完成的处置 {left}")
            out += _cond_pages_consistent(t, pr, now, skip_legacy=True)
        elif to == "registry_restored":
            if _original_landed(roots, t) or t["ops"]:
                out += _cond_last_op_done(t)
            out += _cond_registry_legacy_now(t, pr)
        elif to == "code_restored":
            out += _cond_deploy(t, pr, "old_sha")
        elif to == "verified":
            out += _cond_no_active_ops(t)
    return out


# ================================================================ 建票、推进、撤票、接替

def _deploy_repo_path(x) -> str:
    """部署检出路径：须是非空绝对路径、已存在的真目录；返回 realpath。不合格 → TicketError（r2 N6）。"""
    if not (isinstance(x, str) and x and os.path.isabs(x)):
        raise TicketError(f"deploy_repo 须是绝对路径：{x!r}")
    rp = os.path.realpath(x)
    if not os.path.isdir(rp):
        raise TicketError(f"deploy_repo 不是已存在的目录：{x!r}")
    return rp


def _new_tid(kind: str, now: datetime) -> str:
    return f"{kind}-{now.strftime('%Y%m%dT%H%M%SZ')}-{os.urandom(3).hex()}"


def _sha_or_none(x, name: str) -> None:
    if x is not None and not (isinstance(x, str) and SHA_RE.fullmatch(x)):
        raise TicketError(f"{name} 须为 40 位 SHA 或空")


def _hex64_or_none(x, name: str) -> None:
    if x is not None and not (isinstance(x, str) and HEX64.fullmatch(x)):
        raise TicketError(f"{name} 须为 64 位 sha256 或空")


def open_ticket(roots: LiveRoots, *, kind: str, pages: Iterable[str], h: str, t: str,
                deploy_sha: str | None = None, deploy_repo: str | None = None, old_sha: str | None = None,
                approved_ops: Iterable[str] = ("start", "resume"),
                cron_stopped_sha256: str | None = None, cron_restore_sha256: str | None = None,
                quiesce_patterns: Iterable[str] = (), approved_resolves: Iterable[Mapping] = (),
                supersedes: str | None = None, evidence: Iterable[str] = (),
                no_cron: str | None = None, follows: str | None = None,
                probes: Probes | None = None, now: datetime | None = None) -> dict:
    """建票。必填条件按票种（r1 M-04）：
    handover：deploy_repo＋deploy_sha；cron 两摘要要么都给，要么 no_cron＝「理由」（理由进 evidence）。
    rollback：supersedes 与 follows 二选一（r1 M-03）；deploy_repo 与 cron 两摘要须与原票相同；原票有 deploy_repo
    时 old_sha 必填，原票没有（p3）时两者都须为空。"""
    now = now or fsutil.utc_now()
    pr = probes or Probes(roots)
    pages = sorted(set(pages))
    if kind not in STAGES:
        raise TicketError(f"票种类不对：{kind!r}")
    if not pages or not set(pages) <= set(livestate.LIVE_PAGES):
        raise TicketError(f"页面集合须是 4 张实时页的非空子集：{pages}")
    for v, n in ((h, "H"), (t, "T")):
        if not (isinstance(v, str) and SHA_RE.fullmatch(v)):
            raise TicketError(f"{n} 须为 40 位 SHA")
    _sha_or_none(deploy_sha, "deploy_sha")
    _sha_or_none(old_sha, "old_sha")
    _hex64_or_none(cron_stopped_sha256, "cron_stopped_sha256")
    _hex64_or_none(cron_restore_sha256, "cron_restore_sha256")
    if (cron_stopped_sha256 is None) != (cron_restore_sha256 is None):
        raise TicketError("cron_stopped_sha256 与 cron_restore_sha256 须同时给出或同时为空")
    if no_cron is not None:
        if not no_cron.strip():
            raise TicketError("--no-cron 须写理由")
        if cron_stopped_sha256 is not None:
            raise TicketError("给了 cron 两摘要就不能再 --no-cron")
    if kind == "handover":
        if deploy_repo is None:
            raise TicketError("handover 票须给 deploy_repo（部署检出）")
        if deploy_sha is None:
            raise TicketError("handover 票须给 deploy_sha（部署 SHA）")
        if cron_stopped_sha256 is None and no_cron is None:
            raise TicketError("handover 票须给 cron 两摘要，或显式 --no-cron <理由>")
    ops_ok = list(dict.fromkeys(approved_ops))
    if not ops_ok or not set(ops_ok) <= OP_KINDS:
        raise TicketError(f"获批操作清单不对：{ops_ok}")
    if deploy_repo is not None:
        if kind == "p3":
            raise TicketError("p3 票不部署代码（deploy_repo 须为空）")
        deploy_repo = _deploy_repo_path(deploy_repo)       # r2 N6：绝对路径、已存在的目录，存 realpath
        if roots.test:
            roots.verify_path(Path(deploy_repo))
    resolves = [dict(r) for r in approved_resolves]
    for r in resolves:
        if kind != "rollback":
            raise TicketError("只有回退票能带获批处置")
        if set(r) != {"page", "action", "backup"} or r["page"] not in pages \
                or r["action"] not in ("restore", "accept", "accept-absent"):
            raise TicketError(f"获批处置格式不对：{r}")
    if kind == "rollback":
        if bool(supersedes) == bool(follows):
            raise TicketError("回退票须且只能写一个起点：--supersedes <非终态原票> 或 --follows <已放行原票>（二选一）")
    elif supersedes or follows:
        raise TicketError("只有回退票能接替或跟随别的票")
    ev = [str(e) for e in evidence if str(e).strip()]
    with ticket_lock(roots):
        existing = all_tickets(roots)
        clash = [x for x in existing if x["stage"] not in TERMINAL and set(x["pages"]) & set(pages)]
        if kind == "rollback":
            src = supersedes or follows
            orig = [x for x in existing if x["tid"] == src]
            if not orig:
                raise TicketError(f"原票 {src} 不存在")
            o = orig[0]
            if supersedes:
                if o["stage"] in TERMINAL:
                    raise TicketError(f"要接替的票 {supersedes} 已是终态 {o['stage']}（已放行的用 --follows）")
                if o["stage"] == "open" or (o["stage"] == "drained" and not o["ops"]):
                    raise TicketError(f"原票还在 {o['stage']}、没动过任何东西：应 abort，不开回退票")
            elif o["stage"] != "released":
                raise TicketError(f"--follows 只能跟随已放行（released）的票；{follows} 是 {o['stage']}")
            if sorted(o["pages"]) != pages:
                raise TicketError("回退票的页面集合须与原票相同")
            if o["kind"] == "rollback":
                raise TicketError("不接替、不跟随回退票（回退票只能走完）")
            if [x for x in clash if x["tid"] != supersedes]:
                raise TicketError(f"这些页已有别的非终态票：{[x['tid'] for x in clash]}")
            # 继承原票已适用的条件（r1 M-04）
            if o.get("deploy_repo") is not None:
                if not (isinstance(o["deploy_repo"], str) and os.path.isabs(o["deploy_repo"])):
                    raise TicketError(f"原票的 deploy_repo 不合法（{o['deploy_repo']!r}）：不开回退票，报告用户")
                if deploy_repo is None or os.path.realpath(deploy_repo) != os.path.realpath(o["deploy_repo"]):
                    raise TicketError(f"回退票的 deploy_repo 须与原票相同（{o['deploy_repo']}）")
                if old_sha is None:
                    raise TicketError("回退票须给 old_sha（回退到的旧代码 SHA）")
            elif o["kind"] == "handover":
                raise TicketError("原票是 handover 却没有 deploy_repo（票内容异常）：不开回退票，报告用户")
            elif deploy_repo is not None or old_sha is not None:
                raise TicketError("原票没有部署检出：回退票的 deploy_repo、old_sha 须为空")
            if (cron_stopped_sha256, cron_restore_sha256) != (o.get("cron_stopped_sha256"),
                                                              o.get("cron_restore_sha256")):
                raise TicketError("回退票的 cron 两摘要须与原票相同")
        elif clash:
            raise TicketError(f"这些页已有非终态票：{[x['tid'] for x in clash]}（一页同一时刻只能有一张）")
        # 建票时的停旧读回（证据带时刻写进票，§7 第 1 步）
        problems = []
        if cron_stopped_sha256 is not None:
            got = pr.crontab_sha256()
            if got != cron_stopped_sha256:
                problems.append(f"crontab sha256 {got[:12]} ≠ 停旧版 {cron_stopped_sha256[:12]}")
        hits = pr.quiesce_hits(quiesce_patterns)
        if hits:
            problems.append(f"仍有停旧清单里的进程：{hits[:3]}")
        if problems:
            raise TicketError("建票前的停旧读回不过：" + "；".join(problems))
        tid = _new_tid(kind, now)
        tk = {
            "v": 1, "tid": tid, "kind": kind, "pages": pages, "h": h, "t": t, "deploy_sha": deploy_sha,
            "ops": [], "stage": "open", "stage_since": fsutil.iso(now),
            "created_utc": fsutil.iso(now), "deploy_repo": deploy_repo, "old_sha": old_sha,
            "approved_ops": ops_ok, "cron_stopped_sha256": cron_stopped_sha256,
            "cron_restore_sha256": cron_restore_sha256, "quiesce_patterns": list(quiesce_patterns),
            "approved_resolves": resolves, "supersedes": supersedes, "superseded_by": None,
            "follows": follows, "barrier": {}, "baselines": {}, "preserved": {}, "disposal_closed": False,
            "evidence": [{"at": fsutil.iso(now), "for": "open", "text": e} for e in ev]
            + ([{"at": fsutil.iso(now), "for": "no_cron", "text": no_cron}] if no_cron is not None else []),
            "history": [], "stage_at": {"open": fsutil.iso(now)},
        }
        _hist(tk, "open", now, pid=os.getpid())
        _write(roots, tk)
        return tk


def _check_mutable(t: dict) -> None:
    if t["stage"] in TERMINAL:
        raise TicketError(f"票 {t['tid']} 已是终态 {t['stage']}")


def add_evidence(roots: LiveRoots, tid: str, text: str, now: datetime | None = None) -> dict:
    now = now or fsutil.utc_now()
    if not text.strip():
        raise TicketError("证据不能为空")
    with ticket_lock(roots):
        t = _read(roots, tid)
        _check_mutable(t)
        t["evidence"].append({"at": fsutil.iso(now), "for": t["stage"], "text": text})
        _hist(t, "evidence", now)
        _write(roots, t)
        return t


def drain(roots: LiveRoots, tid: str, *, wait_s: float = BARRIER_WAIT_S, probes: Probes | None = None,
          now_fn: Callable[[], datetime] = fsutil.utc_now) -> dict:
    """排空屏障：票已落盘（open）→ 站点锁 → 页锁 → GMIA 锁各拿一次再放，时刻进票，推进到 drained。
    任何一把在 wait_s 内拿不到 → 票留在 open（照样停发），抛 TicketError。屏障不持票目录锁。"""
    pr = probes or Probes(roots)
    t = _read(roots, tid)
    _check_mutable(t)
    if t["stage"] != "open":
        raise TicketError(f"票在 {t['stage']}，只有 open 能排空")
    times: dict[str, str] = {}
    for lk in pr.lock_paths(t["pages"]):
        roots.verify_path(lk)
        fsutil.ensure_dir_chain(_existing_top(lk.parent), lk.parent)
        fd = fsutil.open_lock(lk)
        try:
            if not fsutil.flock_wait(fd, wait_s):
                raise TicketError(f"排空屏障：{lk} {wait_s:.0f} 秒内拿不到；票留在 open（照样停发），"
                                  f"请用户定重试屏障还是 abort")
            times[str(lk)] = fsutil.iso(now_fn())
        finally:
            os.close(fd)
    with ticket_lock(roots):
        t2 = _read(roots, tid)
        if t2["stage"] != "open":
            raise TicketError(f"屏障期间票被改到 {t2['stage']}，本次屏障作废")
        now = now_fn()
        problems = holding_conditions(roots, t2, pr, now)
        if problems:
            raise TicketError("排空后重核不过：" + "；".join(problems))
        t2["barrier"] = times
        _set_stage(t2, "drained", now)
        _write(roots, t2)
        return t2


def _existing_top(d: Path) -> Path:
    cur = Path(d)
    while not cur.exists():
        cur = cur.parent
    return cur


def advance(roots: LiveRoots, tid: str, to: str, *, evidence: Iterable[str] = (),
            probes: Probes | None = None, now: datetime | None = None) -> dict:
    """推进一步（只能到下一个阶段）。released 由 release() 做；drained 由 drain() 做。"""
    now = now or fsutil.utc_now()
    pr = probes or Probes(roots)
    with ticket_lock(roots):
        t = _read(roots, tid)
        _check_mutable(t)
        seq = STAGES[t["kind"]]
        if to not in seq:
            raise TicketError(f"{t['kind']} 票没有阶段 {to!r}")
        if to == "released":
            raise TicketError("放行用 release")
        i = seq.index(t["stage"])
        if seq.index(to) != i + 1:
            raise TicketError(f"只能从 {t['stage']} 推进到 {seq[i + 1]}，不能到 {to}")
        if any(o["state"] in ACTIVE_OPS for o in t["ops"]):
            raise TicketError("还有未结束的快进操作（running/planned）：先 op-end 或 op-settle")
        if to == "baselined":
            t["baselines"] = _baselines_from_records(t, pr)
        for e in evidence:
            if str(e).strip():
                t["evidence"].append({"at": fsutil.iso(now), "for": to, "text": str(e)})
        # 按「到了 to 之后此刻应成立的条件」重核（已被本步替代的旧条件不再要求，例如 verified 恢复了 crontab），
        # 再加 to 自己的推进条件（R7-M2）
        problems = holding_conditions(roots, dict(t, stage=to), pr, now) + entry_conditions(roots, t, to, pr, now)
        problems = list(dict.fromkeys(problems))
        if problems:
            raise TicketError(f"推进到 {to} 不过：" + "；".join(problems))
        _set_stage(t, to, now)
        _write(roots, t)
        return t


def release(roots: LiveRoots, tid: str, *, probes: Probes | None = None, now: datetime | None = None) -> dict:
    """唯一放行点：在票锁内把 verified 的条件全部重做一遍；距 verified 超过 10 分钟 → 拒绝（用 reverify 整组重做）。
    时刻在拿到票锁之后取（r1 M-05）。回退票：放行前最后一步恢复 crontab，所以这里要求 crontab＝恢复版，其余照 verified。"""
    pr = probes or Probes(roots)
    with ticket_lock(roots):
        now = now or fsutil.utc_now()
        t = _read(roots, tid)
        _check_mutable(t)
        if t["stage"] != "verified":
            raise TicketError(f"只有 verified 能放行（现在 {t['stage']}）")
        since = fsutil.parse_iso(t["stage_at"]["verified"])
        if now - since > RELEASE_WINDOW:
            raise TicketError(f"距 verified 已 {int((now - since).total_seconds()) // 60} 分钟（> 10），"
                              f"须整组重做 verified 的核对（ticket reverify --evidence …）")
        if t["kind"] == "rollback":      # 旧定时行在放行前最后一步才恢复：cron 改核恢复版，其余照 verified
            problems = [x for x in holding_conditions(roots, t, pr, now) if not x.startswith("crontab")]
            problems += _cond_cron(t, pr, "restore")
        else:
            problems = holding_conditions(roots, t, pr, now)
        if problems:
            raise TicketError("放行重核不过：" + "；".join(problems))
        _set_stage(t, "released", now)
        _write(roots, t)
        return t


def reverify(roots: LiveRoots, tid: str, *, evidence: Iterable[str], probes: Probes | None = None,
             now: datetime | None = None) -> dict:
    """verified 过了 10 分钟窗口（r1 M-05）：在票锁内重做推进到 verified 的全部现场核对，并要求本次新证据；
    通过后刷新 stage_at.verified（及 stage_since）。只在 verified 阶段可用。"""
    pr = probes or Probes(roots)
    ev = [str(e) for e in evidence if str(e).strip()]
    if not ev:
        raise TicketError("reverify 须带本次的 --evidence（重做 §3.4 核对的结果）")
    with ticket_lock(roots):
        now = now or fsutil.utc_now()
        t = _read(roots, tid)
        _check_mutable(t)
        if t["stage"] != "verified":
            raise TicketError(f"只有 verified 能重新验证（现在 {t['stage']}）")
        for e in ev:
            t["evidence"].append({"at": fsutil.iso(now), "for": "verified", "text": e})
        prev = dict(t, stage=STAGES[t["kind"]][STAGES[t["kind"]].index("verified") - 1])
        problems = holding_conditions(roots, t, pr, now) + entry_conditions(roots, prev, "verified", pr, now)
        problems = list(dict.fromkeys(problems))
        if problems:
            raise TicketError("重新验证不过：" + "；".join(problems))
        t["stage_since"] = fsutil.iso(now)
        t["stage_at"]["verified"] = fsutil.iso(now)
        _hist(t, "reverified", now)
        _write(roots, t)
        return t


def abort(roots: LiveRoots, tid: str, *, evidence: str, probes: Probes | None = None,
          now: datetime | None = None) -> dict:
    """撤票：只从 open/drained，且票上从没登记过任何操作（含 planned 占位）。crontab 须已恢复。"""
    now = now or fsutil.utc_now()
    pr = probes or Probes(roots)
    if not evidence.strip():
        raise TicketError("撤票须带 --evidence（例如 crontab 已恢复并读回）")
    with ticket_lock(roots):
        t = _read(roots, tid)
        _check_mutable(t)
        if t["stage"] not in ("open", "drained"):
            raise TicketError(f"票在 {t['stage']}：从 deploying 起不能撤票，只能开回退票接替")
        if t["ops"]:
            raise TicketError("票上登记过快进操作，不能撤票")
        if t["kind"] == "rollback" and t["supersedes"]:
            o = _read(roots, t["supersedes"])
            if o["superseded_by"] == t["tid"]:       # r1 B-01：原票已被本票接替 → 本票是最后一张停发票，只能走完
                raise TicketError(f"原票 {o['tid']} 已被本票接替：回退票不能撤，只能走完回退流程")
        problems = _cond_cron(t, pr, "restore")
        if problems:
            raise TicketError("撤票前 crontab 须已恢复：" + "；".join(problems))
        t["evidence"].append({"at": fsutil.iso(now), "for": "aborted", "text": evidence})
        _set_stage(t, "aborted", now)
        _write(roots, t)
        return t


def supersede(roots: LiveRoots, rollback_tid: str, now: datetime | None = None) -> dict:
    """回退票已持久且已 drained 之后，才把原票改为 superseded（R7-M3）。在两次落盘之间中断：两张票都非终态，
    两边都停发；重跑本命令补完。"""
    now = now or fsutil.utc_now()
    with ticket_lock(roots):
        rb = _read(roots, rollback_tid)
        if rb["kind"] != "rollback":
            raise TicketError("只有回退票能接替")
        if rb.get("follows"):
            raise TicketError(f"本票 follows 已放行的 {rb['follows']}：不走 supersede（原票保留终态历史）")
        _check_mutable(rb)
        if STAGES["rollback"].index(rb["stage"]) < STAGES["rollback"].index("drained"):
            raise TicketError("回退票还没 drained，不能接替")
        o = _read(roots, rb["supersedes"])
        if o["stage"] == "superseded" and o["superseded_by"] == rb["tid"]:
            return o
        _check_mutable(o)
        if any(x["state"] in ACTIVE_OPS for x in o["ops"]):
            raise TicketError(f"原票 {o['tid']} 还有未结束的快进操作，先 op-settle")
        o["superseded_by"] = rb["tid"]
        _set_stage(o, "superseded", now)
        _write(roots, o)
        return o


def unfinished_rids(roots: LiveRoots, page: str) -> list[str]:
    """本页 resolve/ 下没结案的处置。与 livestate 采样、livepub.nonterminal_logs 同一分类（r2 N1）：phase≠done 的
    <RID>.json 与意图临时件 .<名>.tmp 算未完成；阶段更新等原子写留下的 .<名>.tmp.<pid> 不算。读不出 → 也算（列出原因）。"""
    d = livestate.state_dir_for(page, roots) / "resolve"
    try:
        return livestate.nonterminal_log_names(d, frozenset({"done"}), roots)
    except Exception as e:  # noqa: BLE001
        return [f"{d} 读不出（{type(e).__name__}: {e}）"]


def unfinished_runs(roots: LiveRoots, page: str) -> list[str]:
    """本页 runs/ 下没结案的运行（含孤立意图件 .<ID>.tmp）；与采样同一分类（r3 R3-4/R3-9）。读不出 → 也算。"""
    d = livestate.state_dir_for(page, roots) / "runs"
    try:
        return livestate.nonterminal_log_names(d, frozenset({"done", "resolved"}), roots)
    except Exception as e:  # noqa: BLE001
        return [f"{d} 读不出（{type(e).__name__}: {e}）"]


def close_disposal(roots: LiveRoots, tid: str, *, wait_s: float = BARRIER_WAIT_S,
                   now_fn: Callable[[], datetime] = fsutil.utc_now) -> dict:
    """回退票 preserved 阶段：写「处置关闭」，之后的 resolve 一律 2（R7-B2；r1 B-02）。不可撤回。
    按锁序（页名序，GMIA 锁最后）同时拿住全部相关页锁（每把 ≤wait_s）；resolve 全程持页锁，所以此刻没有在途处置。
    锁内核各页 resolve/ 没有未完成 RID（有 → 拒绝，先续跑完），再在票锁内同时写 disposal_closed 与
    barrier.disposal_drained，最后放页锁。拿不到锁或有未完成 RID → 票不动。"""
    t = _read(roots, tid)
    _check_mutable(t)
    if t["kind"] != "rollback" or t["stage"] != "preserved":
        raise TicketError("只有 preserved 阶段的回退票能写处置关闭")
    if t.get("disposal_closed") and t["barrier"].get("disposal_drained"):
        return t
    pr = Probes(roots)
    fds: list[int] = []
    try:
        for lk in pr.lock_paths(t["pages"])[1:]:
            roots.verify_path(lk)
            fsutil.ensure_dir_chain(_existing_top(lk.parent), lk.parent)
            fd = fsutil.open_lock(lk)
            fds.append(fd)
            if not fsutil.flock_wait(fd, wait_s):
                raise TicketError(f"处置关闭：{lk} {wait_s:.0f} 秒内拿不到（有在途处置或发布）；票没动，稍后重试")
        pend = {p: unfinished_rids(roots, p) for p in t["pages"]}
        pend = {p: v for p, v in pend.items() if v}
        if pend:
            raise TicketError(f"还有未完成的处置 {pend}：先用同样参数续跑完，再关闭处置")
        # r4 R4-5：与 advance --to disposed 同一页集合、同一判定（已持页锁，用不拿锁的入口）；legacy 页不采样、
        # 也不看它的 runs/（disposed 不看）。关了就没有处置入口，所以 disposed 过不了的现场一律不准关。
        pages, bad = _sampled_pages(t, pr, skip_legacy=True)
        if bad:
            raise TicketError(f"处置关闭：{bad}；票没动")
        runs = {p: unfinished_runs(roots, p) for p in pages}
        runs = {p: v for p, v in runs.items() if v}
        if runs:                                    # r3 R3-4
            raise TicketError(f"还有未结案的运行或孤立意图件 {runs}：先 livepub clear-orphans（C＝最近记录）"
                              f"或 resolve，再关闭处置")
        bad = _cond_pages_consistent(t, pr, now_fn(), skip_legacy=True, held=True)
        if bad:
            raise TicketError(f"处置关闭：现场与 disposed 的条件不符 {bad}（C 偏离记录先按获批清单 resolve）；票没动")
        with ticket_lock(roots):
            t2 = _read(roots, tid)
            _check_mutable(t2)
            if t2["kind"] != "rollback" or t2["stage"] != "preserved":
                raise TicketError(f"等锁期间票被改到 {t2['stage']}")
            now = now_fn()
            t2["disposal_closed"] = True
            t2["barrier"]["disposal_drained"] = fsutil.iso(now)
            _hist(t2, "disposal_closed", now)
            _write(roots, t2)
            return t2
    finally:
        for fd in fds:
            os.close(fd)


def _baselines_from_records(t: dict, pr: Probes) -> dict:
    """推进到 baselined：各页最近一条记录须是 registry_landed 之后的 baseline（livepub baseline 或 GMIA
    --baseline-live 写的），摘要取自记录；C 是否等于它由 _cond_baselines 另核。写端不必回调票。"""
    since = t["stage_at"]["registry_landed"]
    out = {}
    for p in t["pages"]:
        rec = pr.last_record(p)
        if not isinstance(rec, dict):        # r6：末行可以是任意合法 JSON；不是对象就不是 baseline
            raise TicketError(f"{p} 最近一条记录不是 {since} 之后的 baseline（不是 JSON 对象）")
        try:
            fresh = fsutil.parse_iso(rec["ts_utc"]) >= fsutil.parse_iso(since)
        except Exception:  # noqa: BLE001
            fresh = False
        if not rec or rec.get("result") not in ("baseline", "absent") or not fresh:
            raise TicketError(f"{p} 最近一条记录不是 {since} 之后的 baseline")
        out[p] = {"html_sha256": rec.get("html_sha256"), "gz_sha256": rec.get("gz_sha256"),
                  "run_id": rec.get("run_id")}
    return out


def _put_verified(dest: Path, rel: str, data: bytes, made: set[Path]) -> str:
    """把 data 写到 dest/rel（逐级建目录、文件 fsync），重读核摘要；返回 sha256。新建的目录记进 made 以便最后 fsync。"""
    f = dest / rel
    fsutil.ensure_dir_chain(dest, f.parent)
    fsutil.write_new_file(f, data)
    h = fsutil.sha256_bytes(data)
    if fsutil.sha256_bytes(fsutil.read_regular(f, len(data) + 1)) != h:
        raise OSError(f"{f} 重读不符")
    cur = f.parent
    while True:
        made.add(cur)
        if cur == dest:
            break
        cur = cur.parent
    return h


def _state_files(sd: Path, sub: str) -> list[tuple[str, Path]]:
    """sd/sub 下全部普通文件（相对 sd/sub 的路径）；遇到链接或特殊文件 → OSError（不跟随、不猜）。"""
    top = sd / sub
    try:
        st = os.lstat(top)
    except FileNotFoundError:
        return []                                  # 可选子树真不存在：按空（r2 N7）
    if _stat.S_ISLNK(st.st_mode) or not _stat.S_ISDIR(st.st_mode):
        raise OSError(f"{top} 是链接或不是目录")

    def _raise(e: OSError) -> None:
        raise e
    out = []
    for dp, dns, fns in os.walk(top, followlinks=False, onerror=_raise):
        for n in sorted(dns):
            if os.path.islink(os.path.join(dp, n)):
                raise OSError(f"{os.path.join(dp, n)} 是链接")
        for n in sorted(fns):
            fp = Path(dp) / n
            if not _stat.S_ISREG(os.lstat(fp).st_mode):
                raise OSError(f"{fp} 不是普通文件")
            out.append((str(fp.relative_to(top)), fp))
    return sorted(out)


def preserve(roots: LiveRoots, tid: str, now: datetime | None = None) -> dict:
    """回退票：持各页锁，把 C 两件与状态目录（records.jsonl、STOP、runs/resolve/backup/archive 子树）复制到 C 外
    <状态目录>/handover/rollback-<UTC>/；文件放在与清单同名的相对路径（C/<页>、state/<…>），逐文件 fsync 并重读核对，
    SHA256SUMS 列全部文件（缺失的 C 件写 absent），写完 fsync 各级目录、再整份复核，然后才把清单摘要写进票、推进到
    preserved（r1 M-12）。前置：原票已被本票接替，或本票 follows 一张仍是 released 的票（r1 M-03）。"""
    now = now or fsutil.utc_now()
    t = _read(roots, tid)
    if t["kind"] != "rollback" or t["stage"] != "drained":
        raise TicketError("只有 drained 的回退票能保全")
    if t.get("follows"):
        o = _read(roots, t["follows"])
        if o["stage"] != "released":
            raise TicketError(f"跟随的原票 {t['follows']} 不是 released（{o['stage']}）")
    else:
        o = _read(roots, t["supersedes"])
        if o["stage"] != "superseded" or o["superseded_by"] != t["tid"]:
            raise TicketError(f"原票 {t['supersedes']} 还没被本票接替（先 supersede）")
    pr = Probes(roots)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    result: dict[str, dict] = {}
    for p in t["pages"]:
        lk = livestate.lock_for(p, roots)
        fd = fsutil.open_lock(lk)
        try:
            if not fsutil.flock_wait(fd, BARRIER_WAIT_S):
                raise TicketError(f"保全 {p}：{lk} 拿不到")
            sd = livestate.state_dir_for(p, roots)
            fsutil.ensure_dir_chain(_existing_top(sd), sd)
            dest = sd / "handover" / f"rollback-{stamp}"
            fsutil.ensure_dir_chain(sd, dest)
            made: set[Path] = {dest}
            sums: dict[str, str] = {}
            try:
                for name in (p, p + ".gz"):
                    b = fsutil.read_or_none(Path(roots.deploy) / name, 1 << 34)
                    sums[f"C/{name}"] = "absent" if b is None else _put_verified(dest, f"C/{name}", b, made)
                for f in ("records.jsonl", "STOP"):
                    b = fsutil.read_or_none(sd / f, 1 << 34)
                    if b is not None:
                        sums[f"state/{f}"] = _put_verified(dest, f"state/{f}", b, made)
                for sub in ("runs", "resolve", "backup", "archive"):
                    for rel, src in _state_files(sd, sub):
                        sums[f"state/{sub}/{rel}"] = _put_verified(dest, f"state/{sub}/{rel}",
                                                                    fsutil.read_regular(src, 1 << 34), made)
                data = "".join(f"{h}  {n}\n" for n, h in sorted(sums.items())).encode()
                fsutil.write_new_file(dest / "SHA256SUMS", data)
                for d in sorted(made, key=lambda x: len(x.parts), reverse=True):
                    fsutil.fsync_dir(d)
                fsutil.fsync_dir(dest.parent)
                # 整份复核：清单读回一致，列出的每个文件摘要一致，目录里没有清单外的文件
                if fsutil.read_regular(dest / "SHA256SUMS", len(data) + 1) != data:
                    raise OSError("SHA256SUMS 重读不符")
                on_disk = {str(x.relative_to(dest)) for x in dest.rglob("*") if x.is_file()} - {"SHA256SUMS"}
                if on_disk != {n for n, h in sums.items() if h != "absent"}:
                    raise OSError("保全目录里的文件与清单不一致")
                for n, h in sums.items():
                    if h != "absent" and fsutil.sha256_file(dest / n) != h:
                        raise OSError(f"{n} 复核摘要不符")
            except OSError as e:
                raise TicketError(f"保全 {p} 失败（{e}）；票留在 drained，保全目录 {dest} 保留待查") from e
            result[p] = {"dir": str(dest), "sha256sums": fsutil.sha256_bytes(data)}
        finally:
            os.close(fd)
    with ticket_lock(roots):
        t2 = _read(roots, tid)
        if t2["stage"] != "drained":
            raise TicketError(f"保全期间票被改到 {t2['stage']}")
        t2["preserved"] = result
        problems = holding_conditions(roots, dict(t2, stage="drained"), pr, now)
        if problems:
            raise TicketError("保全后重核不过：" + "；".join(problems))
        _set_stage(t2, "preserved", now)
        _write(roots, t2)
        return t2


def status(roots: LiveRoots, tid: str | None = None) -> list[dict]:
    ts = all_tickets(roots)
    return [x for x in ts if tid is None or x["tid"] == tid]


# ================================================================ 快进操作

@dataclass(frozen=True)
class Readback:
    verdict: str          # done / not_applied / running
    detail: str


def needs_ticket(git: GitRO, h: str, t: str) -> set[str]:
    """H→T 有效登记有变化的页（只改格式不算）。读不出或不合法 → TicketError（停）。"""
    try:
        return livestate.effective_changed_pages(git, h, t)
    except livestate.RegistryError as e:
        raise TicketError(f"H→T 登记比较读不出：{e}") from e


def _registry_version(git: GitRO, commit: str) -> str | None:
    st, blob, _m = git.tree_entry_mode(commit, REGISTRY_REL)
    if st == "ok":
        return blob
    if st == "absent":
        return None
    raise TicketError(f"{commit[:12]} 的登记树项读不出（{st}）")


def readback(roots: LiveRoots, h: str, t: str, pr: Probes | None = None) -> Readback:
    """op-end 与 op-settle 共用（R7-B1）：HEAD、登记在工作区与 index 三处都等于 H 的版本 → not_applied；
    都等于 T 的版本 → done；有 index.lock/HEAD.lock、或其他任何组合 → running。"""
    pr = pr or Probes(roots)
    git = pr.a_git()
    marks = pr.a_op_markers()
    if marks:
        return Readback("running", f"A 有操作标记 {marks}")
    head = pr.a_head()
    hv, tv = _registry_version(git, h), _registry_version(git, t)
    wt_b = livestate.read_regular_or_none(Path(roots.registry_repo) / REGISTRY_REL)
    wt = None if wt_b is None else livestate.git_blob_sha1(wt_b)
    r = git.run("ls-files", "-s", "-z", "--", REGISTRY_REL)
    if not r.ok:
        return Readback("running", "index 读不出")
    ents = [e for e in r.out.split(b"\0") if e]
    if len(ents) > 1:
        return Readback("running", "index 里登记有多个 stage（冲突）")
    idx = None
    if ents:
        meta = ents[0].split(b"\t", 1)[0].split()
        if len(meta) != 3 or meta[2] != b"0":
            return Readback("running", "index 里登记不是 stage 0")
        idx = meta[1].decode("ascii")
    seen = f"HEAD={str(head)[:12]} 工作区={str(wt)[:12]} index={str(idx)[:12]}"
    if head == h and wt == hv and idx == hv:
        return Readback("not_applied", seen)
    if head == t and wt == tv and idx == tv:
        return Readback("done", seen)
    return Readback("running", f"三处不一致或不是 H/T：{seen}")


def _op(t: dict, n: int) -> dict:
    for o in t["ops"]:
        if o["n"] == n:
            return o
    raise TicketError(f"票 {t['tid']} 没有操作 {n}")


def _check_op_preconditions(roots: LiveRoots, t: dict, op: str, h: str, tt: str, pr: Probes) -> None:
    _check_mutable(t)
    if t["stage"] != OP_STAGE[t["kind"]]:
        raise TicketError(f"{t['kind']} 票只在 {OP_STAGE[t['kind']]} 允许快进（现在 {t['stage']}）")
    if op not in t["approved_ops"]:
        raise TicketError(f"操作 {op} 不在获批清单 {t['approved_ops']} 里")
    if (h, tt) != (t["h"], t["t"]):
        raise TicketError(f"H/T 与票不符：给的 {h[:12]}/{tt[:12]}，票里 {t['h'][:12]}/{t['t'][:12]}")
    changed = needs_ticket(pr.a_git(), h, tt)
    if changed != set(t["pages"]):
        raise TicketError(f"H→T 有效登记有变化的页 {sorted(changed)} ≠ 票的页面集合 {t['pages']}")


def op_check(roots: LiveRoots, tid: str, *, op: str, h: str, t: str, r: str, req: str | None = None,
             probes: Probes | None = None, now: datetime | None = None) -> int:
    """推 B 之前：核对后写持久的 planned 占位并建操作锁文件，返回 n。占位挡住撤票与接替（R7-B1）。
    req＝发起方的稳定请求标识（switch_a 的记录目录名）：最后一个操作是同一 req、同种、同 H/T 的 planned
    → 返回原 n（check 成功后、发起方保存 n 之前中断，重跑找回原操作；r1 M-02）。"""
    now = now or fsutil.utc_now()
    pr = probes or Probes(roots)
    if op not in OP_KINDS:
        raise TicketError(f"操作种类不对：{op!r}")
    if not (isinstance(r, str) and SHA_RE.fullmatch(r)):
        raise TicketError("R 须为 40 位 SHA")
    if req is not None and not REQ_RE.fullmatch(req):
        raise TicketError(f"请求标识格式不对：{req!r}")
    with ticket_lock(roots):
        tk = _read(roots, tid)
        _check_op_preconditions(roots, tk, op, h, t, pr)
        last = tk["ops"][-1] if tk["ops"] else None
        if (last is not None and req is not None and last["state"] == "planned" and last.get("req") == req
                and (last["op"], last["h"], last["t"]) == (op, h, t)):
            return last["n"]
        if last is None:
            if op == "resume":
                raise TicketError("第一个操作不能是 resume")
        elif last["state"] in ACTIVE_OPS:
            raise TicketError(f"操作 {last['n']} 还是 {last['state']}：续做用同一个 n，或先 op-settle")
        elif last["state"] == "done":
            raise TicketError("快进已 done，不再登记新操作")
        elif op == "start":
            raise TicketError("start 只能是第一个操作；之后用 resume 或 l2")
        n = (last["n"] + 1) if last else 1
        lk = op_lock_path(roots, tid, n)
        try:
            os.unlink(lk)            # 只可能是上次 check 在写票之前中断留下的（票里还没有这个 n）
        except FileNotFoundError:
            pass
        fsutil.write_new_file(lk, b"")
        fsutil.fsync_dir(lk.parent)
        st = os.stat(lk)
        tk["ops"].append({"n": n, "op": op, "state": "planned", "h": h, "t": t, "r": r, "req": req,
                          "planned_at": fsutil.iso(now), "lock_dev": st.st_dev, "lock_ino": st.st_ino,
                          "pid": None, "pid_start": None, "began_at": None, "ended_at": None, "detail": ""})
        _hist(tk, f"op{n} planned ({op})", now)
        _write(roots, tk)
        return n


def _verify_op_lock_fd(roots: LiveRoots, tk: dict, n: int, env: Mapping[str, str]) -> int:
    o = _op(tk, n)
    lk = op_lock_path(roots, tk["tid"], n)
    try:
        fd = fsutil.lock_proof_from_env(env, OP_LOCK_VAR, lk)
    except fsutil.LockProofError as e:
        raise TicketError(str(e)) from e
    st = os.fstat(fd)
    # 设备号＋inode：只要还有进程持着旧锁（打开着），旧 inode 就不会被释放复用，所以这项比对在要紧的场景下可靠
    if (st.st_dev, st.st_ino) != (o["lock_dev"], o["lock_ino"]):
        raise TicketError("操作锁文件与 check 时建的不是同一个（被删后重建？）")
    return fd


def op_begin(roots: LiveRoots, tid: str, n: int, *, env: Mapping[str, str], holder_pid: int,
             probes: Probes | None = None, now: datetime | None = None) -> dict:
    """实际快进前一刻：持锁证明＋在票锁内重做 check，并核 A 的 HEAD＝H、在 main、无操作标记 → running。"""
    now = now or fsutil.utc_now()
    pr = probes or Probes(roots)
    with ticket_lock(roots):
        tk = _read(roots, tid)
        _verify_op_lock_fd(roots, tk, n, env)
        o = _op(tk, n)
        if o["state"] != "planned":
            raise TicketError(f"操作 {n} 是 {o['state']}，只有 planned 能 begin")
        if any(x["state"] == "running" for x in tk["ops"]):
            raise TicketError("已有 running 操作")
        _check_op_preconditions(roots, tk, o["op"], o["h"], o["t"], pr)
        head, br, marks = pr.a_head(), pr.a_branch(), pr.a_op_markers()
        if head != o["h"]:
            raise TicketError(f"A 的 HEAD {str(head)[:12]} ≠ H {o['h'][:12]}，不快进")
        if br != "refs/heads/main" or marks:
            raise TicketError(f"A 不在 main 或有操作标记（{br}，{marks}）")
        o.update(state="running", pid=holder_pid, pid_start=fsutil.pid_start(holder_pid),
                 began_at=fsutil.iso(now))
        if o["pid_start"] is None:
            raise TicketError(f"持锁进程 {holder_pid} 读不到启动时刻")
        _hist(tk, f"op{n} running", now, pid=holder_pid)
        _write(roots, tk)
        return tk


def _settle_state(roots: LiveRoots, tk: dict, o: dict, rb: Readback, now: datetime) -> str:
    if rb.verdict in ("done", "not_applied"):
        o.update(state=rb.verdict, ended_at=fsutil.iso(now), detail=rb.detail)
        _hist(tk, f"op{o['n']} {rb.verdict}", now)
    else:
        o["detail"] = rb.detail
    _write(roots, tk)
    return o["state"]


def op_end(roots: LiveRoots, tid: str, n: int, *, env: Mapping[str, str], probes: Probes | None = None,
           now: datetime | None = None) -> str:
    now = now or fsutil.utc_now()
    pr = probes or Probes(roots)
    with ticket_lock(roots):
        tk = _read(roots, tid)
        _verify_op_lock_fd(roots, tk, n, env)
        o = _op(tk, n)
        if o["state"] != "running":
            raise TicketError(f"操作 {n} 是 {o['state']}，只有 running 能 end")
        return _settle_state(roots, tk, o, readback(roots, o["h"], o["t"], pr), now)


def op_settle(roots: LiveRoots, tid: str, n: int, *, probes: Probes | None = None,
              now: datetime | None = None) -> tuple[str, str]:
    """结果不明时结案。自己先非阻塞拿到操作锁（证明 switch_a、ff-run 及其 git 子进程都已退出），再核：
    running：记下的 pid（连同启动时刻）已不在；/proc 里没有 cwd 在 A 下的 git；然后走共同读回。
    planned（推 B 前后中断）：B＝记下的 R 且 A＝H → not_applied；B＝T → 保持 planned（resume 续做）。"""
    now = now or fsutil.utc_now()
    pr = probes or Probes(roots)
    with ticket_lock(roots):
        tk = _read(roots, tid)
        o = _op(tk, n)
        if o["state"] not in ACTIVE_OPS:
            return o["state"], "已结案"
        lk = op_lock_path(roots, tid, n)
        try:
            fd = fsutil.open_lock(lk, create=False)
        except FileNotFoundError:
            return o["state"], "操作锁文件不见了，不能证明持有者已退出：保持，报告用户"
        try:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) != (o["lock_dev"], o["lock_ino"]):
                return o["state"], "操作锁文件被换过：保持，报告用户"
            if not fsutil.flock_wait(fd, 0):
                return o["state"], "操作锁仍被持有（switch_a、ff-run 或 git 子进程还在）：保持"
            if o["state"] == "running":
                if o["pid"] and fsutil.pid_alive(o["pid"], o["pid_start"]):
                    return o["state"], f"持锁进程 {o['pid']} 还在：保持"
                g = pr.git_in_a()
                if g:
                    return o["state"], f"A 下还有 git 进程 {g[:2]}：保持"
                state = _settle_state(roots, tk, o, readback(roots, o["h"], o["t"], pr), now)
                return state, o["detail"]
            if o["op"] == "l2":
                # L-2：B 本来就是 T（网页已合并），占位能否解除只看 A：锁已拿到（无持有者）后走共同读回
                rb = readback(roots, o["h"], o["t"], pr)
                if rb.verdict in ("done", "not_applied"):
                    o.update(state=rb.verdict, ended_at=fsutil.iso(now), detail=f"l2 planned settled: {rb.detail}")
                    _hist(tk, f"op{n} {rb.verdict} (l2 planned settled)", now)
                    _write(roots, tk)
                return o["state"], rb.detail
            b = pr.b_tip()
            head = pr.a_head()
            if b == o["r"] and head == o["h"] and not pr.a_op_markers():
                o.update(state="not_applied", ended_at=fsutil.iso(now), detail=f"B 仍是 R {b[:12]}，A＝H")
                _hist(tk, f"op{n} not_applied (planned settled)", now)
                _write(roots, tk)
                return "not_applied", o["detail"]
            if b == o["t"]:
                return "planned", "B 已是 T：保持 planned，用 switch_a resume 续做（同一个 n）"
            return "planned", f"B={str(b)[:12]} A={str(head)[:12]}：条件不全，保持，报告用户"
        finally:
            os.close(fd)


def _git_write_env() -> dict:
    """ff-run 的 merge 只给最小环境（r2 N2）：调用方环境里的 GIT_DIR／GIT_WORK_TREE／GIT_CONFIG_* 等不得改变写入目标。"""
    env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG") if k in os.environ}
    env.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    return env


def _check_git_target(roots: LiveRoots, env: Mapping[str, str]) -> None:
    """写前核实：git 实际认定的工作树与 git 目录就是票端绑定的 A（r2 N2）。"""
    a = os.path.realpath(roots.registry_repo)
    r = subprocess.run(["git", "-C", a, "rev-parse", "--show-toplevel", "--absolute-git-dir"],
                       capture_output=True, text=True, env=dict(env), timeout=30)
    got = r.stdout.split("\n")[:2] if r.returncode == 0 else []
    if got != [a, os.path.join(a, ".git")]:
        raise TicketError(f"git 实际目标 {got} 不是 A {a}：不快进")


def ff_run(roots: LiveRoots, tid: str, n: int, *, wait_s: float = 10.0, probes: Probes | None = None) -> tuple[str, int]:
    """L-2 手工快进的包装：拿操作锁 → op-begin → 固定命令 git merge --ff-only（继承锁）→ op-end。
    返回 (操作状态, git 退出码)。不接受任意命令。"""
    pr = probes or Probes(roots)
    tk = _read(roots, tid)
    o = _op(tk, n)
    if o["op"] != "l2":
        raise TicketError("ff-run 只用于 l2 操作")
    lk = op_lock_path(roots, tid, n)
    try:
        fd = fsutil.open_lock(lk, create=False)
    except OSError as e:
        raise TicketError(f"操作锁文件打不开（{e}）：先 ticket op-settle 核对") from e
    try:
        if not fsutil.flock_wait(fd, wait_s):
            raise TicketError("操作锁拿不到")
        genv = _git_write_env()
        _check_git_target(roots, genv)          # 在 op-begin 之前：核不过就不留 running
        env = {OP_LOCK_VAR: str(fd)}
        op_begin(roots, tid, n, env=env, holder_pid=os.getpid(), probes=pr)
        argv = ["git", "-C", str(roots.registry_repo), "merge", "--ff-only", "--no-overwrite-ignore", o["t"]]
        try:
            p = subprocess.run(argv, pass_fds=(fd,), close_fds=True, timeout=120, env=genv)
            rc = p.returncode
        except subprocess.TimeoutExpired:
            rc = -1
        state = op_end(roots, tid, n, env=env, probes=pr)
        return state, rc
    finally:
        os.close(fd)
