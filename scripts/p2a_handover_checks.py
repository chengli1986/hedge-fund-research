#!/usr/bin/env python3
"""P2a 交接/回退清单里两处「代码不拦、靠人核」的步骤，做成只读可执行核对（Codex P2a 代码 r1 M6、B3）。

  abort-precheck  撤 handover 票（open/drained）之前：GMIA 部署没有生效——本地检出 HEAD＝P0 且干净、GMIA 远端
                  main＝P0；A 的 HEAD 与 B（A 的 origin main）都＝票的 H；票没登记过任何快进操作。任一不成立或读不出
                  → 退出 1（不明即维持停旧，按回退票走），全部成立 → 0。固定版本的 abort 只核阶段、操作与 crontab，不核这些。
  check-tr        接替（supersede）之前核回退提交 T_r（从 Kd 读；绑定回退票；树项须普通文件、C 原件须普通文件）（docs-site 手册 handover-ticket-runbook.md §5.2「接替前先核 T_r」）：
                  ① T_r 里各页登记是 legacy/not_handed_over/null；② T_r 的唯一父提交＝H；kept 页树项变了，或者没变时
                     H 树项是普通文件、blob＝H 登记的 frozen_blob 且 C 的字节恰好等于它（等字节例外）；
                  ③ C 上 <页> 的 sha256＝T_r:pages/<页> 的 sha256（C 上缺 → 停）。不成立 → 1。
  snapshot        （Codex r3 B4）A 与 C 的独立快照：HEAD、分支、index（`git ls-files -s`）、工作树里每个文件的 sha256
                  （不经 git、含未跟踪与忽略的文件、链接记目标）、status、B，以及 C 两页四件 sha256。--out 写 JSON。
  snapshot-compare BEFORE AFTER：逐键比，全同 → 0，否则列出不同的键 → 1。
  restore-and-release （Codex r1/r3 M5）恢复 crontab → 读回 → 固定版本 `ticket release` → 读回票，一条命令做完；
                  release 没成功（报错、读不出、读回不是 released）→ 立即装回停旧版并读回，提示先重扫再 reverify。
                  crontab 一律经 docs-site 的 cron_swap.py（锁内核当前摘要再装、读回；见 CRON_SWAP_REL）。
  restop          （M5）新会话第一步：票读不出或非终态、而 crontab 是恢复版 → 立即装回停旧版并读回。

只读（snapshot、check-tr、abort-precheck）：git 命令一律 --no-optional-locks；不改票、不写 A、不写 C。
restore-and-release、restop 只经 cron_swap.py 改 crontab、只经固定版本 CLI 改票。
测试模式（PUBLISH_SH_TEST_ROOT）下 C、票目录、crontab（TR/live/crontab.txt）都取测试根。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import live_gate  # noqa: E402

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
# docs-site 闸门分支 fix/live-pages-gate-stopped-window（ffef5daf）定名的 crontab 安装工具，相对 A 的路径。
# 唯一调用点：_cron_swap()。退出码：0 装入并读回；2 拒绝（表未改）；3 锁忙（表未改）；4 状态不确定。
CRON_SWAP_REL = "tools/site-deploy/cron_swap.py"
TERMINAL = ("released", "aborted", "superseded")
REG = "metadata/live-pages.json"


def git(repo: Path | str, *args: str) -> tuple[int, bytes]:
    try:
        r = subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *args], capture_output=True, timeout=60)
    except Exception as e:  # noqa: BLE001
        return 99, str(e).encode()
    return r.returncode, r.stdout


def head(repo) -> str | None:
    rc, out = git(repo, "rev-parse", "HEAD")
    s = out.decode().strip()
    return s if rc == 0 and SHA_RE.fullmatch(s) else None


def remote_main(repo) -> str | None:
    rc, out = git(repo, "ls-remote", "origin", "refs/heads/main")
    parts = out.decode().split()
    return parts[0] if rc == 0 and parts and SHA_RE.fullmatch(parts[0]) else None


def _loaded():
    return live_gate.load(live_gate.mode_from_env())


def _ticket(L, tid: str) -> dict:
    """用固定读端读票（字段校验、拒重复键、拒坏票目录）；找不到 → LiveError。"""
    try:
        tks = L.ls.read_tickets(L.roots)
    except Exception as e:  # noqa: BLE001
        raise live_gate.RefuseError(f"票目录读不出：{e}") from e
    hit = [t for t in tks if t["tid"] == tid]
    if len(hit) != 1:
        raise live_gate.RefuseError(f"找不到票 {tid}")
    return hit[0]


def _same(a: str, b: str | None) -> bool:
    return bool(b) and os.path.realpath(a) == os.path.realpath(b)


def abort_precheck(g: str, p0: str, a: str, h: str, tid: str) -> list[str]:
    bad = []
    hg = head(g)
    if hg != p0:
        bad.append(f"GMIA 检出 HEAD {hg} ≠ P0 {p0}（部署已生效或读不出）")
    rc, out = git(g, "status", "--porcelain")
    if rc != 0 or out.strip():
        bad.append("GMIA 检出不干净或读不出")
    rg = remote_main(g)
    if rg != p0:
        bad.append(f"GMIA 远端 main {rg} ≠ P0（可能已推未拉，或读不出）")
    ha, ra = head(a), remote_main(a)
    if ha != h:
        bad.append(f"A HEAD {ha} ≠ 票的 H {h}")
    if ra != h:
        bad.append(f"B（A 的 origin main）{ra} ≠ 票的 H {h}")
    try:
        L = _loaded()
        t = _ticket(L, tid)
        if t.get("kind") != "handover":
            bad.append(f"票 {tid} 不是交接票")
        if not _same(g, t.get("deploy_repo")):
            bad.append(f"--g {g} 不是票里的 deploy_repo {t.get('deploy_repo')}")
        if not _same(a, str(L.roots.registry_repo)):
            bad.append(f"--a {a} 不是实际的 A {L.roots.registry_repo}")
        if t.get("stage") not in ("open", "drained"):
            bad.append(f"票在 {t.get('stage')}：只有 open/drained 能撤")
        if t.get("ops"):
            bad.append(f"票上登记过快进操作 {[o.get('n') for o in t['ops']]}：不能撤")
        if t.get("h") != h:
            bad.append("命令行 H 与票里的 H 不同")
    except Exception as e:  # noqa: BLE001
        bad.append(f"票读不出：{type(e).__name__}: {e}")
    return bad


def _blob(a: str, spec: str) -> bytes | None:
    rc, out = git(a, "cat-file", "blob", spec)
    return out if rc == 0 else None


def _tree_entry(a: str, commit: str, rel: str) -> tuple[str, str] | None:
    rc, out = git(a, "ls-tree", commit, "--", rel)
    parts = out.decode().split()
    return (parts[0], parts[2]) if rc == 0 and len(parts) >= 4 else None


def check_tr(kd: str, h: str, t: str, tid: str, pages: list[str]) -> list[str]:
    """候选 T_r 从 Kd 读（它还没进 A）；绑定回退票的 H、T、页面集合（固定读端读票）；页面树项须普通文件（100644/100755），
    C 原件须是普通文件。"""
    bad = []
    L = _loaded()
    try:
        tk = _ticket(L, tid)
        if tk.get("kind") != "rollback" or tk.get("h") != h or tk.get("t") != t or sorted(tk["pages"]) != sorted(pages):
            bad.append(f"票 {tid} 不是 H={h[:12]}、T={t[:12]}、页面 {sorted(pages)} 的回退票"
                       f"（票：{tk.get('kind')} H={str(tk.get('h'))[:12]} T={str(tk.get('t'))[:12]} {tk.get('pages')}）")
    except live_gate.LiveError as e:
        bad.append(str(e))
    rc, out = git(kd, "rev-list", "--parents", "-n", "1", t)
    if rc != 0 or out.decode().split() != [t, h]:
        bad.append(f"T_r 的父提交不是恰好 H（rev-list --parents：{out.decode().strip()}）")
    reg_t, reg_h = _blob(kd, f"{t}:{REG}"), _blob(kd, f"{h}:{REG}")
    try:
        pt = json.loads(reg_t)["pages"]
        ph = json.loads(reg_h)["pages"]
    except Exception as e:  # noqa: BLE001
        return bad + [f"登记读不出：{e}"]
    c_dir = Path(L.roots.deploy)
    for page in pages:
        e = pt.get(page, {})
        if (e.get("write_mode"), e.get("state"), e.get("frozen_blob")) != ("legacy", "not_handed_over", None):
            bad.append(f"{page}：T_r 里登记不是 legacy/not_handed_over/null（{e}）")
        te_h, te_t = _tree_entry(kd, h, f"pages/{page}"), _tree_entry(kd, t, f"pages/{page}")
        if te_t is None or te_t[0] not in ("100644", "100755"):
            bad.append(f"{page}：T_r 里 pages/{page} 不是普通文件树项（须 100644/100755，现在 {te_t}）")
        eh = ph.get(page, {})
        if eh.get("state") == "handed_over_kept" and (te_h is None or te_h[0] not in ("100644", "100755")):
            bad.append(f"{page}：H 里 pages/{page} 不是普通文件树项（{te_h}）")
        cp = c_dir / page
        try:
            st = os.lstat(cp)
        except FileNotFoundError:
            bad.append(f"{page}：C 上没有这一页（原票落过登记）→ 停，报告用户")
            continue
        import stat as _st
        if not _st.S_ISREG(st.st_mode):
            bad.append(f"{page}：C 上的原件不是普通文件（链接等）")
            continue
        cb = cp.read_bytes()
        tb = _blob(kd, f"{t}:pages/{page}")
        if tb is None or hashlib.sha256(tb).hexdigest() != hashlib.sha256(cb).hexdigest():
            bad.append(f"{page}：T_r:pages/{page} 与 C 此刻的字节不同（只改登记、A 正文≠C 原件？）")
        if eh.get("state") == "handed_over_kept" and te_h == te_t:
            if not (te_h and te_h[1] == eh.get("frozen_blob")):
                bad.append(f"{page}：页面树项没变，但 H 里的树项不是登记的冻结 blob（不适用等字节例外）")
        if eh.get("state") == "removed" and (te_h is not None or te_t is None):
            bad.append(f"{page}：removed 页须「H 树里没有 → T_r 树里有」")
    return bad


# ---------------------------------------------------------------- B4 快照

def _worktree_digest(a: Path) -> tuple[str, int]:
    """不经 git：A 工作树里（不含 .git）每个条目的类型与内容摘要，排序后整体 sha256。链接不跟随（记目标）。"""
    import stat as _st
    rows = []
    def fail(e: OSError) -> None:              # Codex r4 MAJOR 6：读不出的目录不能在前后两次都被悄悄略过
        raise e
    for dp, dns, fns in os.walk(a, followlinks=False, onerror=fail):
        rel_dir = os.path.relpath(dp, a)
        if rel_dir == ".git" or rel_dir.startswith(".git" + os.sep):
            dns[:] = []
            continue
        dns[:] = sorted(d for d in dns if not (rel_dir == "." and d == ".git"))
        for n in sorted(fns) + [d for d in dns if os.path.islink(os.path.join(dp, d))]:
            p = os.path.join(dp, n)
            rel = os.path.normpath(os.path.join(rel_dir, n))
            st = os.lstat(p)
            if _st.S_ISLNK(st.st_mode):
                rows.append(f"L {os.readlink(p)} {rel}")
            elif _st.S_ISREG(st.st_mode):
                h = hashlib.sha256()
                with open(p, "rb", opener=lambda q, f: os.open(q, f | os.O_NOFOLLOW)) as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
                rows.append(f"F {oct(st.st_mode & 0o777)} {h.hexdigest()} {rel}")
            else:
                rows.append(f"O {oct(st.st_mode)} {rel}")
    return hashlib.sha256("\n".join(rows).encode()).hexdigest(), len(rows)


def snapshot() -> dict:
    L = _loaded()
    a = Path(L.roots.registry_repo)
    c = Path(L.roots.deploy)
    rc_i, idx = git(a, "ls-files", "-s", "-z")
    rc_s, st = git(a, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored")
    rc_b, br = git(a, "symbolic-ref", "-q", "HEAD")
    wt, n = _worktree_digest(a)
    out = {"a": str(a), "head": head(a), "branch": br.decode().strip() if rc_b == 0 else None,
           "index_sha256": hashlib.sha256(idx).hexdigest() if rc_i == 0 else None,
           "index_entries": idx.count(b"\0") if rc_i == 0 else None,
           "worktree_sha256": wt, "worktree_entries": n,
           "status_sha256": hashlib.sha256(st).hexdigest() if rc_s == 0 else None,
           "origin_main": remote_main(a), "c": {}}
    miss = sorted(k for k, v in out.items() if v is None)      # Codex r5 MAJOR 6 余：必填项读不出＝快照失败（不写 null）
    if miss:
        raise OSError(f"A 的必填快照项读不出：{', '.join(miss)}（rc ls-files={rc_i} status={rc_s} symbolic-ref={rc_b}）")
    import stat as _st
    for page in live_gate.GMIA_PAGES:          # r4 MAJOR 6：按普通文件或明确缺失采样；链接等 → 失败（不跟随）
        for name in (page, page + ".gz"):
            try:
                st = os.lstat(c / name)
            except FileNotFoundError:
                out["c"][name] = "absent"
                continue
            if not _st.S_ISREG(st.st_mode):
                raise OSError(f"C/{name} 不是普通文件（链接等）")
            fd = os.open(c / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as fh:
                if not _st.S_ISREG(os.fstat(fh.fileno()).st_mode):
                    raise OSError(f"C/{name} 不是普通文件")
                out["c"][name] = hashlib.sha256(fh.read()).hexdigest()
    return out


def snapshot_compare(before: str, after: str) -> list[str]:
    b, a = (json.loads(Path(x).read_text()) for x in (before, after))
    bad = [f"{k}：{b.get(k)} → {a.get(k)}" for k in sorted(set(b) | set(a)) if b.get(k) != a.get(k)]
    if any(v is None for v in list(b.values()) + list(a.values())):
        bad.append("快照里有读不出的项（None）：不能作为「前后相同」的证据")
    return bad


# ---------------------------------------------------------------- M5 恢复 crontab 与放行

def _crontab_now(L) -> bytes:
    if L.mode.test:
        try:
            return (Path(L.roots.root) / "crontab.txt").read_bytes()
        except FileNotFoundError:
            return b""
    r = subprocess.run(["crontab", "-l"], capture_output=True, timeout=30)
    if r.returncode == 0:
        return r.stdout
    if b"no crontab" in r.stderr:
        return b""
    raise OSError(f"crontab -l exit {r.returncode}")


BUSY = "<cron-swap lock busy>"
PROD_CRON_LOCK_DIR = "/home/ubuntu/.local/state/docs-publish"


def _locked_cron_sha(L, wait: float) -> str | None:
    """Codex r5 MAJOR 4 余：在 cron_swap 的同一把锁（cron-swap.lock）下读 crontab 摘要。cron_swap 的安装子进程继承锁 fd，
    在途时锁一直被占：等到 wait 秒仍拿不到 → BUSY（结果不确定）。锁目录/锁文件打不开 → None（读不出）。"""
    import fcntl
    import time
    d = str(Path(L.roots.root).parent / "state") if L.mode.test else PROD_CRON_LOCK_DIR
    try:
        if L.mode.test:
            os.makedirs(d, mode=0o700, exist_ok=True)
        dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            fd = os.open("cron-swap.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
        finally:
            os.close(dfd)
    except OSError as e:
        print(f"  cron-swap 锁打不开（{e}）")
        return None
    try:
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return BUSY
                time.sleep(0.1)
        try:
            return hashlib.sha256(_crontab_now(L)).hexdigest()
        except Exception:  # noqa: BLE001
            return None
    finally:
        os.close(fd)


def _cron_swap(swap: str, f: str, cur: str, new: str, *, retries: int, wait: float, env=None) -> int:
    """经 cron_swap.py 安装；锁忙（3）按 retries 重试，其余退出码原样返回。"""
    for _ in range(max(1, retries)):
        r = subprocess.run([sys.executable, "-I", swap, "install", "--file", f, "--expect-current-sha256", cur,
                            "--expect-new-sha256", new, "--wait", str(wait)], capture_output=True, text=True,
                           timeout=wait + 120, env=env)
        print(f"  cron_swap rc={r.returncode}: {(r.stdout + r.stderr).strip()[:300]}")
        if r.returncode != 3:
            return r.returncode
    return 3


def _file_sha(p: str) -> str | None:
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return None


def _restop(L, swap: str, stopped_file: str, want_stop: str, want_restore: str, retries: int, wait: float) -> int:
    """crontab 是恢复版 → 装回停旧版并读回。返回 1＝已是停旧版（含刚装回）；2＝装不回或表是别的版本（人工）；
    4＝cron-swap 锁一直被占（安装子进程可能在途），结果不确定。读表一律在 cron_swap 的同一把锁下（r5 MAJOR 4 余）。"""
    cur = _locked_cron_sha(L, wait)
    if cur == BUSY:
        print(f"STOP: cron-swap 锁 {wait:.0f} 秒内拿不到（可能有安装子进程在途）：结果不确定，稍后重跑本命令，"
              "不要据此判定已停旧")
        return 4
    if cur is None:
        print("STOP: crontab 读不出：人工立即核对并停旧")
        return 2
    if cur == want_stop:
        print("crontab 已是停旧版（读回一致）")
        return 1
    if cur != want_restore:
        print(f"STOP: crontab 既不是停旧版也不是恢复版（{cur[:12]}）：不整表覆盖，人工处理")
        return 2
    rc = _cron_swap(swap, stopped_file, want_restore, want_stop, retries=retries, wait=wait)
    back = _locked_cron_sha(L, wait)
    if back == BUSY:
        print(f"STOP: 重新停旧后读回时 cron-swap 锁拿不到（cron_swap rc={rc}）：结果不确定，稍后重跑 restop")
        return 4
    if rc == 0 and back == want_stop:
        print("已重新装回停旧版 crontab 并读回")
        return 1
    print(f"STOP: 重新停旧没成功（cron_swap rc={rc}，读回 {str(back)[:12]}）：人工立即处理")
    return 2


def _swap_path(args) -> str:
    return args.cron_swap or str(Path(_loaded().roots.registry_repo) / CRON_SWAP_REL)


MARGIN_MIN = 60          # 恢复旧定时行时离下一个旧 GMIA 任务至少这么多分钟（清单窗口要求）


def _cron_field(f: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in f.split(","):
        step = 1
        if "/" in part:
            part, st = part.split("/", 1)
            step = int(st)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            a, b = (int(x) for x in part.split("-", 1))
        else:
            a = b = int(part)
        if not (lo <= a <= b <= hi) or step < 1:
            raise ValueError(f"cron 字段越界：{f}")
        out.update(range(a, b + 1, step))
    return out


def next_old_start(restore: bytes, now):
    """恢复版 crontab 里未注释、含 `--name gmia-` 的行，下一次启动的最早时刻（UTC，本机 cron＝UTC）。只解析分、时；
    日/月/星期不是 * 时按「每天」算（只会更早、更严）。没有这样的行或解析不了 → None（调用方拒绝恢复）。"""
    from datetime import timedelta
    best = None
    try:
        lines = [x for x in restore.decode("utf-8").splitlines() if x.strip() and not x.lstrip().startswith("#")
                 and "--name gmia-" in x]
        for ln in lines:
            f = ln.split()
            if f[0].startswith("@"):
                return None
            mins, hrs = _cron_field(f[0], 0, 59), _cron_field(f[1], 0, 23)
            t = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
            for _ in range(48 * 60):
                if t.minute in mins and t.hour in hrs:
                    best = t if best is None or t < best else best
                    break
                t += timedelta(minutes=1)
    except (ValueError, IndexError, UnicodeDecodeError):
        return None
    return best


def _now(L):
    from datetime import datetime, timezone
    v = L.mode.env.get("P2A_CHECKS_TEST_NOW") if L.mode.test else None   # 只在测试模式生效
    return datetime.fromisoformat(v.replace("Z", "+00:00")) if v else datetime.now(timezone.utc)


def _margin_ok(L, restore_file: str) -> bool:
    now = _now(L)
    try:
        with open(restore_file, "rb", opener=lambda q, f: os.open(q, f | os.O_NOFOLLOW)) as fh:
            nxt = next_old_start(fh.read(), now)
    except OSError as e:
        print(f"STOP: 恢复版 crontab 读不出（{e}）")
        return False
    if nxt is None:
        print("STOP: 恢复版 crontab 里找不到可解析的 GMIA 定时行，算不出余量：不恢复")
        return False
    left = (nxt - now).total_seconds() / 60
    print(f"  余量：现在 {now:%Y-%m-%dT%H:%MZ}，下一个旧 GMIA 任务 {nxt:%Y-%m-%dT%H:%MZ}，还有 {left:.0f} 分钟")
    if left < MARGIN_MIN:
        print(f"STOP: 离下一个旧 GMIA 任务不足 {MARGIN_MIN} 分钟：不恢复 crontab、不放行（crontab 未动）；那次任务过后再来")
        return False
    return True


def _cron_sha(L, wait: float = 60.0) -> str | None:
    """restore-and-release 的读表也在 cron-swap 锁下；锁一直被占 → BUSY（与任何摘要都不等，走「不确定」分支）。"""
    return _locked_cron_sha(L, wait)


def _stage(L, tid: str) -> str | None:
    try:
        return _ticket(L, tid).get("stage")
    except Exception:  # noqa: BLE001
        return None


def _newer_tickets(L, t: dict) -> list[str] | None:
    """Codex r5 新 MAJOR：比 t 更新（created_utc 不早于 t）的其他票。任何一张的 created_utc 读不出 → None（拿不准）。"""
    from datetime import datetime
    def ts(x):
        return datetime.strptime(x["created_utc"], "%Y-%m-%dT%H:%M:%S.%fZ")
    try:
        mine = ts(t)
        return [x["tid"] for x in L.ls.read_tickets(L.roots) if x["tid"] != t["tid"] and ts(x) >= mine]
    except Exception:  # noqa: BLE001
        return None


def _restore_released(L, args, swap: str, ws: str, wr: str, reinstall: str) -> int:
    """Codex r6 MAJOR：已放行票「只恢复表」这一整段（重判最新票 → 读表 → 余量 → 安装 → 读回）与建票互斥。
    锁序与建票端一致：先拿 livepub 的票目录锁（tickets.ticket_lock，同一锁文件、同样 flock），持锁期间 cron_swap 与读表
    各自短暂拿 cron-swap.lock（我们自己不长期持 cron 锁，免得挡住 cron_swap 子进程）。票目录锁 --wait 秒内拿不到 → 退 4。"""
    tk = sys.modules.get("tickets")
    if tk is None or not hasattr(tk, "ticket_lock"):
        print("STOP: 固定版本里找不到 tickets.ticket_lock（crontab 未动）")
        return 1
    print("入口检查通过；等票目录锁（与建票互斥）", flush=True)
    try:
        cm = tk.ticket_lock(L.roots, wait_s=args.wait)
        cm.__enter__()
    except Exception as e:  # noqa: BLE001
        print(f"STOP: 票目录锁拿不到（{e}）：结果不确定，crontab 未动；稍后重跑本命令")
        return 4
    try:
        try:
            t = _ticket(L, args.tid)
        except live_gate.LiveError as e:
            print(f"STOP: 持锁重读票失败：{e}（crontab 未动）")
            return 1
        newer = _newer_tickets(L, t)
        if newer is None or newer or t.get("stage") != "released":
            print(f"STOP: 持票目录锁重核：有比 {args.tid} 更新的票（{', '.join(sorted(newer or [])) or '读不出'}）"
                  f"或票不再是 released（{t.get('stage')}）：只允许对最新那张票恢复（crontab 未动）")
            return 1
        cur = _cron_sha(L, args.wait)
        if cur == BUSY:
            print("STOP: cron-swap 锁拿不到（可能有安装子进程在途）：结果不确定，稍后重跑本命令")
            return 4
        if cur == wr:
            print("票已 released、crontab 已是恢复版：已完成，不动")
            return 0
        if cur != ws:
            print(f"STOP: 票已 released，crontab 却既不是停旧版也不是恢复版（{str(cur)[:12]}）：人工处理")
            return 2
        print("票已 released、crontab 仍是停旧版：只恢复 crontab")
        if not _margin_ok(L, args.restore_file):
            return 1
        rc = _cron_swap(swap, args.restore_file, ws, wr, retries=args.busy_retries, wait=args.wait)
        back = _cron_sha(L, args.wait)
        if back == BUSY:
            print(f"STOP: 恢复后读回时 cron-swap 锁拿不到（cron_swap rc={rc}）：结果不确定，稍后重跑本命令")
            return 4
        if rc == 0 and back == wr:
            print("已恢复 crontab 并读回：完成")
            return 0
        print(f"STOP: 恢复没成功（cron_swap rc={rc}，读回 {str(back)[:12]}）。票已终态，停旧版是安全状态；"
              f"人工读回后重跑本命令，或：{reinstall}")
        return 4 if rc == 4 else 1
    finally:
        cm.__exit__(None, None, None)


def restore_and_release(args) -> int:
    """Codex r3/r4 M5。放行结果以「持久票读回＋crontab 读回」联合判定：
      票 released 且表＝恢复版 → 0（CLI 报错也算成，只警告）；票 released 而表不是恢复版 → 不重新停旧，退 2 给出命令；
      票仍 verified 或读不出 → 立即装回停旧版（安全方向）并读回，退 1，给出下一步。
    票已 released、表是停旧版（上次读不出票时停回去的）→ 重核余量后只恢复表。cron_swap 退 4 → 读回表与票再分支。
    恢复前按当下时刻重核离下一个旧 GMIA 任务的余量，不足 60 分钟不恢复。"""
    L = _loaded()
    swap = _swap_path(args)
    try:
        t = _ticket(L, args.tid)
    except live_gate.LiveError as e:
        print(f"STOP: {e}（crontab 未动）")
        return 1
    ws, wr = t.get("cron_stopped_sha256"), t.get("cron_restore_sha256")
    if not (HEX64.match(str(ws)) and HEX64.match(str(wr))):
        print("STOP: 票里没有停旧/恢复两个 crontab 摘要（crontab 未动）")
        return 1
    newer = _newer_tickets(L, t)
    if newer is None:
        print("STOP: 票目录里有票的 created_utc 读不出，认不出哪张是最新的票（crontab 未动）")
        return 1
    if newer:
        print(f"STOP: 票目录里有比 {args.tid} 更新的票（{', '.join(sorted(newer))}）：只允许对最新那张票恢复，"
              "旧票不能恢复新票的停旧窗口（crontab 未动）")
        return 1
    if _file_sha(args.restore_file) != wr or _file_sha(args.stopped_file) != ws:
        print("STOP: --restore-file / --stopped-file 的 sha256 与票里记的不符（crontab 未动）")
        return 1
    if not os.path.isfile(swap):
        print(f"STOP: 找不到 {swap}（crontab 未动）")
        return 1
    reinstall = (f"python3 {swap} install --file {args.restore_file} --expect-current-sha256 {ws} "
                 f"--expect-new-sha256 {wr}")
    if t.get("stage") == "released":
        return _restore_released(L, args, swap, ws, wr, reinstall)
    if t.get("stage") != "verified":
        print(f"STOP: 票在 {t.get('stage')}，只有 verified 能放行（crontab 未动）")
        return 1
    if not _margin_ok(L, args.restore_file):
        return 1
    print(f"1. 恢复 crontab（经 {swap}）")
    rc = _cron_swap(swap, args.restore_file, ws, wr, retries=args.busy_retries, wait=args.wait)
    if rc in (2, 3):
        print(f"STOP: cron_swap {'拒绝' if rc == 2 else '锁忙'}，crontab 未改（仍是停旧版），没有放行")
        return 1
    if rc != 0:
        cur, stg = _cron_sha(L, args.wait), _stage(L, args.tid)
        print(f"cron_swap 退 {rc}（安装结果不明）：读回 crontab {str(cur)[:12]}，票 {stg}")
        if cur == BUSY:
            print("STOP: cron-swap 锁拿不到（安装子进程可能还在途）：结果不确定；稍后先跑 restop，再按它的结果处理")
            return 4
        if cur == ws:
            print("STOP: 表仍是停旧版（没装进去），没有放行；查明原因后重跑本命令")
            return 1
        if cur == wr and stg not in TERMINAL:
            print("表已是恢复版而票非终态：立即装回停旧版")
            r = _restop(L, swap, args.stopped_file, ws, wr, args.busy_retries, args.wait)
            print("下一步：重扫进程/cwd/锁 → `ticket reverify --tid <R> --evidence …` → 重跑本命令" if r == 1 else
                  "STOP: 装回停旧版也没成功：人工立即 `crontab -l | sha256sum` 读回并停旧")
            return r if r in (1, 4) else 2
        print("STOP: 表的状态读不出或是别的版本：人工 `crontab -l | sha256sum` 读回；是恢复版 → 先跑 restop；"
              "是停旧版 → 重跑本命令")
        return 2
    back = _cron_sha(L, args.wait)
    if back == BUSY:
        print("STOP: 恢复安装后读回时 cron-swap 锁拿不到：结果不确定，没有放行；稍后先跑 restop，再按它的结果处理")
        return 4
    rc_rel, why = None, ""
    if back == wr:
        print("2. 读回＝恢复版；3. 固定版本 ticket release")
        try:
            rc_rel = int(L.lp.main(["ticket", "release", "--tid", args.tid, "--a", str(L.roots.registry_repo)]))
        except SystemExit as e:
            rc_rel = int(e.code or 1) if isinstance(e.code, int) or e.code is None else 1
        except Exception as e:  # noqa: BLE001
            rc_rel, why = 1, f"{type(e).__name__}: {e}"
        if L.mode.test and L.mode.env.get("P2A_CHECKS_TEST_RELEASE_RC"):   # 测试：模拟「已落盘、CLI 却报错」
            rc_rel = int(L.mode.env["P2A_CHECKS_TEST_RELEASE_RC"])
    else:
        why = f"恢复后独立读回 {str(back)[:12]} ≠ 恢复版"
    stg, cur = _stage(L, args.tid), _cron_sha(L, args.wait)     # 4. 联合读回：持久票＋crontab
    if cur == BUSY:
        print(f"STOP: 联合读回时 cron-swap 锁拿不到（票 {stg}）：结果不确定；稍后先跑 restop，再按它的结果处理")
        return 4
    if stg == "released":
        if cur == wr:
            if rc_rel != 0:
                print(f"WARN: release CLI 退 {rc_rel}，但读回票已 released、crontab＝恢复版：按完成处理")
            print("4. 读回票＝released、crontab＝恢复版：完成")
            return 0
        print(f"STOP: 票已 released（不再重新停旧），crontab 读回却是 {str(cur)[:12]}：人工读回；是停旧版就重跑本命令"
              f"（只恢复表），或：{reinstall}")
        return 2
    print(f"release 没成功（{why or f'release rc={rc_rel}'}；读回票 {stg}）：立即装回停旧版 crontab")
    r = _restop(L, swap, args.stopped_file, ws, wr, args.busy_retries, args.wait)
    if r == 4:
        return 4
    if r == 1:
        if stg is None:
            print("STOP: 已重新停旧。票读不出：查明后若票其实已 released，重跑本命令（只恢复表）；仍是 verified → "
                  "重扫进程/cwd/锁 → reverify → 重跑")
        else:
            print("STOP: 已重新停旧。下一步：照第 1 步第 5 项实际重扫进程、cwd、锁（结果写进 evidence）→ "
                  "`ticket reverify --tid <R> --evidence …` → 再跑本命令")
        return 1
    return 2


def restop(args) -> int:
    """新会话第一步（M5）：票读不出或非终态 → 保证 crontab 是停旧版（恢复版就装回）。票终态 → 0，不动。"""
    try:
        L = _loaded()
    except live_gate.LiveError as e:
        print(f"STOP: 加载不了固定版本（{e}）：人工核 crontab")
        return 2
    swap = _swap_path(args)
    if not (HEX64.match(args.cron_stopped_sha256) and HEX64.match(args.cron_restore_sha256)):
        print("STOP: 两个 crontab 摘要须是 64 位十六进制")
        return 2
    try:
        t = _ticket(L, args.tid)
        if t.get("stage") in TERMINAL:
            print(f"票已终态（{t['stage']}）：不需要重新停旧")
            return 0
        if (t.get("cron_stopped_sha256"), t.get("cron_restore_sha256")) != (args.cron_stopped_sha256,
                                                                             args.cron_restore_sha256):
            print("STOP: 命令行的两个 crontab 摘要与票里记的不符")
            return 2
        print(f"票在 {t.get('stage')}（非终态）")
    except live_gate.LiveError as e:
        print(f"票读不出（{e}）：按非终态处理")
    if _file_sha(args.stopped_file) != args.cron_stopped_sha256:
        print("STOP: --stopped-file 的 sha256 不是停旧版")
        return 2
    return _restop(L, swap, args.stopped_file, args.cron_stopped_sha256, args.cron_restore_sha256,
                   args.busy_retries, args.wait)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    x = sub.add_parser("abort-precheck")
    x.add_argument("--g", required=True)
    x.add_argument("--p0", required=True)
    x.add_argument("--a", required=True)
    x.add_argument("--h", required=True)
    x.add_argument("--tid", required=True)
    y = sub.add_parser("check-tr")
    y.add_argument("--kd", required=True, help="候选 T_r 所在的文档站取证克隆（T_r 还没进 A）")
    y.add_argument("--tid", required=True, help="回退票 TID（核 H、T、页面集合）")
    y.add_argument("--h", required=True)
    y.add_argument("--t", required=True)
    y.add_argument("--pages", required=True)
    z = sub.add_parser("snapshot")
    z.add_argument("--out")
    zc = sub.add_parser("snapshot-compare")
    zc.add_argument("before")
    zc.add_argument("after")
    for name in ("restore-and-release", "restop"):
        q = sub.add_parser(name)
        q.add_argument("--tid", required=True)
        q.add_argument("--stopped-file", required=True)
        q.add_argument("--cron-swap", default=None, help=f"默认 <A>/{CRON_SWAP_REL}")
        q.add_argument("--busy-retries", type=int, default=3)
        q.add_argument("--wait", type=float, default=60.0)
        if name == "restore-and-release":
            q.add_argument("--restore-file", required=True)
        else:
            q.add_argument("--cron-stopped-sha256", required=True)
            q.add_argument("--cron-restore-sha256", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "snapshot":
        try:
            snap = snapshot()
        except (live_gate.LiveError, OSError) as e:
            print(f"STOP: 快照读不全：{type(e).__name__}: {e}")
            return 1
        text = json.dumps(snap, ensure_ascii=False, sort_keys=True, indent=1)
        if args.out:
            Path(args.out).write_text(text + "\n")
        print(text)
        return 1 if any(v is None for v in snap.values()) else 0
    if args.cmd == "snapshot-compare":
        bad = snapshot_compare(args.before, args.after)
        for b in bad:
            print(f"STOP: {b}")
        if not bad:
            print("OK")
        return 1 if bad else 0
    if args.cmd == "restore-and-release":
        return restore_and_release(args)
    if args.cmd == "restop":
        return restop(args)
    try:
        if args.cmd == "abort-precheck":
            bad = abort_precheck(args.g, args.p0, args.a, args.h, args.tid)
        else:
            bad = check_tr(args.kd, args.h, args.t, args.tid, args.pages.split(","))
    except live_gate.LiveError as e:
        bad = [f"读不出：{e}"]
    for b in bad:
        print(f"STOP: {b}")
    if bad:
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
