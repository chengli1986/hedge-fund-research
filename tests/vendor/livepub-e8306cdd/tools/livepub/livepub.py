#!/usr/bin/env python3
"""livepub：tdrpm.html、hirpm.html 的唯一写入工具（live-pages 设计 V0.7 §2；P1b）。

用法（只从已安装的固定版本运行：~/.local/lib/livepub/releases/<SHA>/tools/livepub/livepub.py）
  publish  --page P --src FILE --source-repo OWNER --source-sha SHA [--wait 120]
  baseline --page P [--allow-absent] [--consent TEXT]     有覆盖本页的非终态交接票时不需要 --consent
  status   [--json]                                   纯只读，不拿锁、不删
  resolve  --page P (--run ID | --mismatch) --action restore|accept|accept-absent [--backup ID] [--ticket TID]
  prune    [--all] [--dry-run --print-bytes]
  ticket   open|drain|advance|release|reverify|abort|supersede|close-disposal|preserve|evidence|status|
           needs|check|op-begin|op-end|op-settle|ff-run --a <A 路径> …   （--a 必填，须＝本次根的 A）

退出码（设计 §2.6，调用方只按它分支）：
  0 成功（含 stderr 有 WARN「已发布，日志待结案」）  2 参数/身份/登记/自检/状态目录/交接票/持锁证明（C 没动）
  5 拿锁、空间、备份、临时件失败，或第 9 步分界前（C 没动，授权内可重试一次）
  6 第 4、5 步拒绝，第 9 步分界后，第 10～12 步任何失败（C 不确定，已停发）  7 第 14 步失败（C 是新版，缺持久记录）
最后一行 stdout：LIVEPUB {"rc":…, "run_id":…, …}
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import signal
import stat as _stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Mapping

sys.dont_write_bytecode = True
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

try:        # r1 M-15：安装副本缺件、语法坏 → 在进入 main/自检之前就按 2 退出（不是 Python 的 1）
    import archive  # noqa: E402
    import classify  # noqa: E402
    import fsutil  # noqa: E402
    import livestate  # noqa: E402
    import status_prune  # noqa: E402
    import tickets  # noqa: E402
    from livestate import LiveRoots  # noqa: E402
except Exception as _imp_err:  # noqa: BLE001
    if __name__ != "__main__":
        raise
    print(f"REFUSE: 安装副本不完整（{type(_imp_err).__name__}: {_imp_err}）", file=sys.stderr)
    print("LIVEPUB " + json.dumps({"rc": 2, "run_id": None, "warn": []}, ensure_ascii=True, sort_keys=True))
    sys.exit(2)

BJT = timezone(timedelta(hours=8))
PROD_UID = 1000
MAX_SRC = 64 << 20
GIB = 1 << 30
MIN_INODES = 10000
KEEP_BACKUPS = 3
LIVEPUB_PAGES = frozenset(p for p in livestate.LIVE_PAGES if p not in livestate.GMIA_PAGES)
OK_RESULTS = livestate.OK_RECORD_RESULTS
LIVE_MODE = 0o644            # 线上 C 两件的权限：显式设、读回核（nginx 是另一个 UID；r1 D-04）
RUN_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{6}$")   # new_run_id 的格式（r1 M-11）
DONE_PHASES = frozenset({"done", "resolved"})


class LivepubError(Exception):
    code = 1


class RefuseError(LivepubError):
    code = 2


class PrecheckError(LivepubError):
    code = 4


class NotWrittenError(LivepubError):
    code = 5


class PendingError(LivepubError):
    code = 6


class RecordError(LivepubError):
    code = 7


# ================================================================ 环境、自检

class Ctx:
    """一次运行的上下文：根、是否测试、发布版本、注入点。"""

    def __init__(self, env: Mapping[str, str]):
        self.env = dict(env)
        self.test = bool(env.get("PUBLISH_SH_TEST_ROOT"))
        bad = sorted(k for k in env if k.startswith("LIVEPUB_"))
        if not self.test and bad:
            raise RefuseError(f"生产模式不接受覆盖变量 {bad}")
        try:
            self.roots = livestate.roots_from_env(env)
        except livestate.RegistryError as e:
            raise RefuseError(str(e)) from e
        self.kill_at = env.get("LIVEPUB_TEST_KILL_AT", "") if self.test else ""
        # LIVEPUB_TEST_PAUSE_AT=<名字>:<秒>：在注入点持锁停一会儿，测并发窗口（r1 D-05；只在测试模式）
        pa = env.get("LIVEPUB_TEST_PAUSE_AT", "") if self.test else ""
        self.pause_at, _, secs = pa.partition(":")
        try:
            self.pause_s = min(float(secs), 30.0) if self.pause_at else 0.0
        except ValueError:
            self.pause_s = 0.0
        self.release = "test" if self.test else _release_sha()

    def point(self, name: str) -> None:
        """测试注入点：LIVEPUB_TEST_KILL_AT=<名字> 时在这里 SIGKILL 自己；LIVEPUB_TEST_PAUSE_AT=<名字>:<秒>
        时在这里停（最多 30 秒）。都只在测试模式。"""
        if self.pause_at and self.pause_at == name and self.pause_s > 0:
            import time
            time.sleep(self.pause_s)
        if self.kill_at and self.kill_at == name:
            os.kill(os.getpid(), signal.SIGKILL)


def _release_sha() -> str:
    d = _HERE.parent.parent          # releases/<SHA>/tools/livepub → releases/<SHA>
    return d.name


def self_check(release_dir: Path, receipts_dir: Path) -> None:
    """设计 §2.1 自检：所在目录是 releases/<SHA>/、不在 git 工作区内；文件集合与 sha256 等于回执；
    MANIFEST 与回执一致；目录不可写。只防误改误装，不防同一 uid 的恶意改写。"""
    release_dir = Path(release_dir)
    sha = release_dir.name
    if release_dir.parent.name != "releases" or not livestate.SHA_RE.fullmatch(sha):
        raise RefuseError(f"自检：不是从 releases/<SHA>/ 运行（{release_dir}）")
    cur = release_dir
    while cur != cur.parent:
        if (cur / ".git").exists():
            raise RefuseError(f"自检：发布目录在 git 工作区 {cur} 内")
        cur = cur.parent
    try:
        rec = fsutil.loads(fsutil.read_regular(Path(receipts_dir) / f"{sha}.json"))
    except Exception as e:  # noqa: BLE001
        raise RefuseError(f"自检：回执读不出：{e}") from e
    if not isinstance(rec, dict) or not isinstance(rec.get("files"), dict):
        raise RefuseError("自检：回执格式不对")
    want: dict[str, str] = rec["files"]
    if rec.get("sha") != sha or not want:
        raise RefuseError("自检：回执与发布目录不符")
    got: dict[str, str] = {}
    for dp, dns, fns in os.walk(release_dir):
        for n in dns:
            if os.access(os.path.join(dp, n), os.W_OK):
                raise RefuseError(f"自检：目录可写 {os.path.join(dp, n)}")
        for n in fns:
            p = Path(dp) / n
            if p.is_symlink() or not p.is_file():
                raise RefuseError(f"自检：{p} 不是普通文件")
            if os.access(p, os.W_OK):
                raise RefuseError(f"自检：文件可写 {p}")
            got[str(p.relative_to(release_dir))] = fsutil.sha256_file(p)
    if os.access(release_dir, os.W_OK):
        raise RefuseError("自检：发布目录可写")
    if got != want:
        extra, miss = sorted(set(got) - set(want)), sorted(set(want) - set(got))
        diff = sorted(k for k in set(got) & set(want) if got[k] != want[k])
        raise RefuseError(f"自检：文件集合或摘要与回执不符（多 {extra[:3]} 少 {miss[:3]} 不等 {diff[:3]}）")
    man_rel = "tools/livepub/MANIFEST.sha256"
    lines = {}
    try:
        for ln in fsutil.read_regular(release_dir / man_rel).decode("ascii").splitlines():
            if ln.strip():
                h, _, rel = ln.partition("  ")
                if not rel or rel in lines:
                    raise ValueError(f"MANIFEST 行不合格式或重复：{ln[:80]!r}")
                lines[rel] = h
    except Exception as e:  # noqa: BLE001 — r1 M-15：MANIFEST 读不出、解不了一律 2
        raise RefuseError(f"自检：MANIFEST 读不出（{type(e).__name__}: {e}）") from e
    # 条目集合须等于回执里除 MANIFEST 自身外的全部文件，且摘要逐条相等（r1 M-15）
    if not lines or set(lines) != set(want) - {man_rel} or any(want[k] != v for k, v in lines.items()):
        raise RefuseError("自检：MANIFEST 与回执不一致")


def _production_checks(ctx: Ctx) -> None:
    if ctx.test:
        return
    if os.geteuid() != PROD_UID:
        raise RefuseError(f"生产模式要求 euid={PROD_UID}")
    if livestate._under_pytest():
        raise RefuseError("pytest 下不跑生产模式")
    home = Path(livestate._prod_home())
    self_check(_HERE.parent.parent, home / ".local" / "lib" / "livepub" / "receipts")


# ================================================================ 状态目录

def new_run_id(now: datetime) -> str:
    """<UTC 秒>Z-<pid>-<6 位随机>：同一进程同一秒内多次运行也不撞（运行 ID 的时刻部分供首页、归档换算）。"""
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}-{os.urandom(3).hex()}"


def sd_of(ctx: Ctx, page: str) -> Path:
    return livestate.state_dir_for(page, ctx.roots)


def ensure_state_dir(ctx: Ctx, page: str) -> Path:
    """首次创建：从状态根往下逐级建，每级 fsync 父目录，0700（§2.3、L-28）。之后只核对。"""
    sd = sd_of(ctx, page)
    top = ctx.roots.live_state.parent
    fsutil.ensure_dir_chain(top, sd)
    for sub in ("runs", "backup", "handover", "archive", "resolve"):
        fsutil.ensure_dir_chain(sd, sd / sub)
    _verify_state_dir(ctx, sd)
    if fsutil.read_or_none(sd / "records.jsonl") is None:
        fd = os.open(sd / "records.jsonl", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        os.fsync(fd)
        os.close(fd)
        fsutil.fsync_dir(sd)
    return sd


def _verify_state_dir(ctx: Ctx, sd: Path) -> None:
    try:
        ctx.roots.verify_path(sd)
        for p in [sd] + [sd / s for s in ("runs", "backup", "handover", "archive", "resolve")]:
            st = os.lstat(p)
            if not _stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or (st.st_mode & 0o077):
                raise RefuseError(f"状态目录不合格（不是 0700 的本用户目录）：{p}")
    except FileNotFoundError as e:
        raise RefuseError(f"状态目录不完整：{e.filename}（先 baseline）") from e
    except OSError as e:
        raise RefuseError(f"状态目录读不出：{e}") from e


def read_records(sd: Path) -> list[dict]:
    """records.jsonl 全部行；不以换行结尾、某行解析不了 → PendingError（6）。"""
    b = fsutil.read_regular(sd / "records.jsonl", 256 << 20)
    if b and not b.endswith(b"\n"):
        raise PendingError("records.jsonl 尾部有残行（交给 resolve）")
    out = []
    for i, ln in enumerate(b.split(b"\n")[:-1] if b else []):
        try:
            out.append(fsutil.loads(ln))
        except Exception as e:  # noqa: BLE001
            raise PendingError(f"records.jsonl 第 {i + 1} 行解析不了：{e}") from e
    return out


def _field(r: object, k: str) -> object:
    """记录行的字段（r6 发现 1）：行可以是任意合法 JSON（数组、字符串、数字、null）；不是对象 → None。"""
    return r.get(k) if isinstance(r, dict) else None


def _is_ok_record(r: object) -> bool:
    res = _field(r, "result")
    return isinstance(res, str) and res in OK_RESULTS


def read_log(p: Path) -> dict:
    return fsutil.loads(fsutil.read_regular(p, livestate.LOG_READ_LIMIT))     # r3 R3-9：与分类同一上限


def write_log(sd: Path, log: dict) -> None:
    fsutil.atomic_write_json(sd / "runs" / f"{log['run_id']}.json", log)


def set_phase(sd: Path, log: dict, phase: str) -> None:
    log = dict(log, phase=phase, phase_at=fsutil.iso(fsutil.utc_now()))
    write_log(sd, log)


def nonterminal_logs(sd: Path, sub: str = "runs", done: frozenset = DONE_PHASES) -> list[Path]:
    """非终态日志：phase 不在 done（或读不出）的 <ID>.json，以及意图日志的临时件 .<ID>.tmp（r1 M-09）。
    分类与读取上限用 livestate.nonterminal_log_names（r3 R3-9：与采样、关闭扫描同一口径）；其他点文件（含隐藏
    .json、阶段更新与 .exit 的原子写临时件）不算，status 里列出（status_prune._ignored_temps）。"""
    return [sd / sub / n for n in livestate.nonterminal_log_names(sd / sub, frozenset(done), unreadable="include")]


def c_pair(ctx: Ctx, page: str) -> tuple[bytes | None, bytes | None]:
    d = Path(ctx.roots.deploy)
    return fsutil.read_or_none(d / page, MAX_SRC * 4), fsutil.read_or_none(d / (page + ".gz"), MAX_SRC * 4)


def pair_matches(body: bytes | None, gz: bytes | None, html_sha: str | None, gz_sha: str | None) -> bool:
    if html_sha is None and gz_sha is None:
        return body is None and gz is None
    if body is None or gz is None:
        return False
    if fsutil.sha256_bytes(body) != html_sha or fsutil.sha256_bytes(gz) != gz_sha:
        return False
    try:
        return gzip.decompress(gz) == body
    except Exception:  # noqa: BLE001
        return False


def try_stop(sd: Path, why: str) -> bool:
    try:
        fsutil.atomic_write(sd / "STOP", (why + "\n").encode("utf-8"))
        return True
    except OSError:
        return False


def write_exit(sd: Path | None, run_id: str | None, rc: int) -> None:
    """L-P1a-1：每次运行结束原子写 runs/<RUN>.exit；写不成只打 WARN，不改退出码。"""
    if sd is None or run_id is None:
        return
    try:
        fsutil.atomic_write(sd / "runs" / f"{run_id}.exit",
                            fsutil.dumps({"run_id": run_id, "rc": rc, "ts_utc": fsutil.iso(fsutil.utc_now())}))
    except OSError as e:
        print(f"WARN: 退出证据 {run_id}.exit 没写成：{e}", file=sys.stderr)


def write_holder(ctx: Ctx, page: str, run_id: str, cmd: str) -> None:
    """L-P1a-2：拿到页锁后写 holder 记录（运行 ID、pid＋启动时刻）。写不成 → 5（C 没动）。"""
    lk = livestate.lock_for(page, ctx.roots)
    try:
        fsutil.atomic_write_json(lk.parent / f"{page}.holder",
                                 {"run_id": run_id, "pid": os.getpid(), "pid_start": fsutil.pid_start(os.getpid()),
                                  "started_utc": fsutil.iso(fsutil.utc_now()), "cmd": cmd})
    except OSError as e:
        raise NotWrittenError(f"holder 记录写不成：{e}") from e


def orphan_intents(sd: Path) -> list[tuple[str, Path]]:
    """孤立的意图临时件：runs/.<运行ID>.tmp 且没有 runs/<运行ID>.json（意图日志 rename 前被打断）。"""
    out = []
    for n in sorted(os.listdir(sd / "runs")):
        if n.startswith(".") and n.endswith(".tmp"):
            oid = n[1:-len(".tmp")]
            if RUN_RE.fullmatch(oid) and not os.path.lexists(sd / "runs" / f"{oid}.json"):
                out.append((oid, sd / "runs" / n))
    return out


def clear_orphan_intents(ctx: Ctx, sd: Path, page: str, run: "Run", why: str) -> list[str]:
    """（持页锁，调用方已确认 C 与最新记录一致）删孤立意图件，连同该运行 ID 应有的 C 侧换入临时件（只按
    _tmp_names 算出的名字删，不信日志里写的路径）；fsync 目录，WARN 进 run.warn。返回删掉的意图件名（r2 N4）。"""
    gone = []
    for oid, f in orphan_intents(sd):
        for t in _tmp_names(ctx, page, oid):
            try:
                os.unlink(t)
            except FileNotFoundError:
                pass
        os.unlink(f)
        gone.append(f.name)
    if gone:
        fsutil.fsync_dir(Path(ctx.roots.deploy))
        fsutil.fsync_dir(sd / "runs")
        msg = f"已结案孤立的意图临时件 {gone}（rename 前被打断；{why}）"
        print(f"WARN: {msg}", file=sys.stderr)
        run.warn.append(msg)
    return gone


def early_state_dir(ctx: Ctx, run: "Run", page: str) -> None:
    """拿锁之前就按页定下 run.sd（只在状态目录与 runs/ 已存在、且路径核对通过时），这样锁超时、闸门拒绝等
    早退也能写 runs/<ID>.exit（r1 M-14）。不建任何目录。"""
    try:
        sd = sd_of(ctx, page)
        ctx.roots.verify_path(sd)
        ctx.roots.verify_path(sd / "runs")
        if not os.path.islink(sd) and not os.path.islink(sd / "runs") and (sd / "runs").is_dir():
            run.sd = sd
    except Exception:  # noqa: BLE001
        pass


def take_page_lock(ctx: Ctx, page: str, wait_s: float) -> int:
    lk = livestate.lock_for(page, ctx.roots)
    try:
        ctx.roots.verify_path(lk)
        fsutil.ensure_dir_chain(ctx.roots.live_state.parent, lk.parent)
        fd = fsutil.open_lock(lk)
    except (OSError, livestate.RegistryError) as e:
        raise NotWrittenError(f"页锁打不开：{e}") from e
    if not fsutil.flock_wait(fd, wait_s):
        os.close(fd)
        raise NotWrittenError(f"等页锁 {wait_s:.0f} 秒仍未拿到（另一个写入在进行）")
    return fd


# ================================================================ C 写入闸门（§2.2，publish 第 3、4 步）

def gate(ctx: Ctx, page: str, *, allow_ticket: str | None = None, for_baseline: bool = False) -> livestate.Registry:
    """在页锁内：读 A 的登记（须 direct_c、kept/removed、owner 一致），查覆盖本页的非终态票。
    allow_ticket：resolve 在回退票 preserved 阶段的获批处置；for_baseline：baseline 在票下允许。"""
    try:
        reg = livestate.live_registry(ctx.roots)
    except livestate.RegistryError as e:
        raise RefuseError(f"登记读不出：{e}") from e
    e = reg.pages[page]
    if not reg.is_direct_c(page):
        raise RefuseError(f"{page} 登记是 {e.write_mode}/{e.state}，livepub 只写 direct_c 页")
    try:
        tks = livestate.nonterminal_tickets_for([page], ctx.roots)
    except livestate.TicketReadError as ex:
        raise RefuseError(f"交接票读不出：{ex}") from ex
    if tks and not (for_baseline or (allow_ticket and [t["tid"] for t in tks] == [allow_ticket])):
        raise RefuseError(f"{page} 有非终态交接票 {[t['tid'] for t in tks]}（交接期间停发）")
    return reg


def _gate_baseline(ctx: Ctx, page: str) -> livestate.Registry:
    """baseline：交接时登记还是 direct_c/kept（registry_landed 之后）；与 publish 同一套登记检查。"""
    return gate(ctx, page, for_baseline=True)


# ================================================================ 第 4 步：自动结案

def _is_hex64(x: object) -> bool:
    return isinstance(x, str) and livestate._HEX64.fullmatch(x) is not None


def _is_sha40(x: object) -> bool:
    return isinstance(x, str) and livestate.SHA_RE.fullmatch(x) is not None


def try_auto_close(ctx: Ctx, sd: Path, page: str, p: Path) -> bool:
    """只在第 4 步，只做结案、不写 C。先完整校验、后写 done：条件全部成立才把日志标为 done（§2.5）。
    任何一项不过（字段缺失、类型或格式不对、记录不是末条……）都返回 False（交给 resolve），不抛异常、不写 done
    （Codex p2b-tb r4 BLOCKER／r5 BLOCKER 1）。"""
    try:
        log = read_log(p)
    except Exception:  # noqa: BLE001
        return False
    if not isinstance(log, dict):
        return False
    if type(log.get("v")) is not int or log["v"] != 1 or log.get("page") != page:    # 日志自身绑定本页（cr-r1 BLOCKER）
        return False
    rid = log.get("run_id")
    if not (isinstance(rid, str) and RUN_RE.fullmatch(rid)) or log.get("phase") != "record_ok" \
            or p.name != f"{rid}.json":
        return False
    new = log.get("new")
    if not (isinstance(new, dict) and _is_hex64(new.get("html")) and _is_hex64(new.get("gz"))):
        return False
    if not _is_sha40(log.get("registry_commit")):
        return False
    if (sd / "STOP").exists() or nonterminal_logs(sd, "resolve", frozenset({"done"})):
        return False
    try:
        recs = read_records(sd)
    except PendingError:
        return False
    mine = [i for i, r in enumerate(recs) if _field(r, "run_id") == rid]
    if len(mine) != 1 or mine[0] != len(recs) - 1:       # 本 RID 的记录须唯一且是末条
        return False
    r = recs[-1]
    if livestate.record_line_problem(r, page) is not None:   # 对象；v 为 int 且＝1；page＝本页；摘要格式（与第 4 步末行同判）
        return False
    if (r.get("result"), r.get("html_sha256"), r.get("gz_sha256")) != ("done", new["html"], new["gz"]):
        return False
    if not (_is_sha40(r.get("registry_commit")) and r.get("registry_commit") == log["registry_commit"]):
        return False
    try:                       # C 读回失败（EIO 等）→ 交给 resolve（6），不是「状态目录读不出」（cr-r1 MAJOR 1）
        body, gz = c_pair(ctx, page)
    except OSError:            # 只收 OSError；其他意外异常照旧 UNEXPECTED／5（cr-r2）
        return False
    if not pair_matches(body, gz, new["html"], new["gz"]):
        return False
    try:                       # 写 done 前先序列化一次：深嵌套 → RecursionError 只在这里额外收（cr-r1 MAJOR 1／cr-r2）
        fsutil.dumps(dict(log, phase="done", phase_at=fsutil.iso(fsutil.utc_now())))
    except RecursionError:
        return False
    try:                       # 结案前重新 fsync 记录文件与 runs/（L-34）
        fd = os.open(sd / "records.jsonl", os.O_RDONLY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        fsutil.fsync_dir(sd / "runs")
        set_phase(sd, log, "done")
    except OSError:
        return False
    return True


# ================================================================ publish

def _space_ok(path: Path, need: int) -> bool:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize >= need and st.f_favail >= MIN_INODES


def _copy_to_new(src_bytes: bytes, dest: Path) -> None:
    fsutil.write_new_file(dest, src_bytes)
    if fsutil.read_regular(dest, len(src_bytes) + 1) != src_bytes:
        raise OSError(f"{dest} 重读不符")


def make_backup(sd: Path, run_id: str, page: str, body: bytes | None, gz: bytes | None) -> Path:
    bdir = sd / "backup" / run_id
    try:
        os.mkdir(bdir, 0o700)
        sums = []
        for name, b in ((page, body), (page + ".gz", gz)):
            if b is None:
                sums.append(f"absent  {name}")
            else:
                _copy_to_new(b, bdir / name)
                sums.append(f"{fsutil.sha256_bytes(b)}  {name}")
        data = ("\n".join(sums) + "\n").encode("ascii")
        fsutil.write_new_file(bdir / "SHA256SUMS", data)
        fsutil.fsync_dir(bdir)
        fsutil.fsync_dir(sd / "backup")
        if fsutil.read_regular(bdir / "SHA256SUMS") != data:
            raise OSError("SHA256SUMS 重读不符")
        return bdir
    except OSError as e:
        _rmtree_quiet(bdir)
        raise NotWrittenError(f"备份失败：{e}") from e


def read_backup(bdir: Path, page: str) -> tuple[bytes | None, bytes | None, str]:
    """(原件, .gz, SHA256SUMS 的 sha256)；与 SHA256SUMS 不符 → OSError。"""
    sums_b = fsutil.read_regular(bdir / "SHA256SUMS")
    want = {}
    for ln in sums_b.decode("ascii").splitlines():
        h, _, n = ln.partition("  ")
        want[n] = h
    out = []
    for name in (page, page + ".gz"):
        if want.get(name) == "absent":
            out.append(None)
            continue
        b = fsutil.read_regular(bdir / name, MAX_SRC * 4)
        if fsutil.sha256_bytes(b) != want.get(name):
            raise OSError(f"备份 {bdir.name}/{name} 与 SHA256SUMS 不符")
        out.append(b)
    return out[0], out[1], fsutil.sha256_bytes(sums_b)


def _rmtree_quiet(p: Path) -> None:
    import shutil
    shutil.rmtree(p, ignore_errors=True)


def _tmp_names(ctx: Ctx, page: str, run_id: str) -> tuple[Path, Path]:
    d = Path(ctx.roots.deploy)
    return d / f".{page}.livepub-{run_id}.tmp", d / f".{page}.gz.livepub-{run_id}.tmp"


def c_modes_ok(ctx: Ctx, page: str) -> bool:
    """C 上存在的那几件权限都是 LIVE_MODE（r1 D-04）；读不出 → False。"""
    d = Path(ctx.roots.deploy)
    for name in (page, page + ".gz"):
        try:
            st = os.lstat(d / name)
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if st.st_mode & 0o777 != LIVE_MODE:
            return False
    return True


def write_c_temps(ctx: Ctx, page: str, run_id: str, body: bytes, gz: bytes) -> tuple[Path, Path]:
    tb, tg = _tmp_names(ctx, page, run_id)
    try:
        for p, b in ((tb, body), (tg, gz)):
            fsutil.write_new_file(p, b, LIVE_MODE, exact_mode=True)
        fsutil.fsync_dir(Path(ctx.roots.deploy))
        for p, b in ((tb, body), (tg, gz)):
            if fsutil.read_regular(p, len(b) + 1) != b:
                raise OSError(f"{p} 重读不符")
        return tb, tg
    except OSError as e:
        for p in (tb, tg):
            try:
                os.unlink(p)
            except OSError:
                pass
        raise NotWrittenError(f"写临时件失败：{e}") from e


def restore_same_run(ctx: Ctx, page: str, run_id: str, body: bytes | None, gz: bytes | None) -> bool:
    """同次恢复：用本次备份字节重建临时件 → 依次替换 .gz、原件（旧的是 absent 就删除）→ fsync → 读回旧版。"""
    d = Path(ctx.roots.deploy)
    try:
        for name, b in ((page + ".gz", gz), (page, body)):
            tgt = d / name
            if b is None:
                try:
                    os.unlink(tgt)
                except FileNotFoundError:
                    pass
            else:
                tmp = d / f".{name}.livepub-{run_id}.restore"
                try:
                    os.unlink(tmp)
                except FileNotFoundError:
                    pass
                fsutil.write_new_file(tmp, b, LIVE_MODE, exact_mode=True)
                os.replace(tmp, tgt)
            fsutil.fsync_dir(d)
        nb, ng = c_pair(ctx, page)
        return nb == body and ng == gz and c_modes_ok(ctx, page)
    except Exception:  # noqa: BLE001 — 恢复里任何异常都只是「恢复失败」，由调用方写 STOP
        return False


def cleanup_backups(sd: Path, keep: int = KEEP_BACKUPS) -> None:
    ds = sorted(p for p in (sd / "backup").iterdir() if p.is_dir())
    for p in ds[:-keep] if keep else ds:
        _rmtree_quiet(p)


def _append_record(sd: Path, rec: dict) -> None:
    """追加一行，fsync，重读末尾确认这一行可解析且字段一致；任何一步失败抛 OSError。"""
    line = fsutil.dumps_line(rec)
    fd = os.open(sd / "records.jsonl", os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        view = memoryview(line)
        while view:
            k = os.write(fd, view)
            view = view[k:]
        os.fsync(fd)
    finally:
        os.close(fd)
    b = fsutil.read_regular(sd / "records.jsonl", 256 << 20)
    if not b.endswith(line) or fsutil.loads(b.rstrip(b"\n").rsplit(b"\n", 1)[-1]) != rec:
        raise OSError("记录重读不符")


def make_record(ctx: Ctx, *, run_id: str | None, resolve_id: str | None, page: str, owner: str, reg_commit: str,
                source_repo: str | None, source_sha: str | None, body: bytes | None, gz: bytes | None,
                backup_dir: str | None, result: str, archive_res: dict | None, now: datetime) -> dict:
    return {"v": 1, "run_id": run_id, "resolve_id": resolve_id, "ts_utc": fsutil.iso(now),
            "ts_bjt": now.astimezone(BJT).strftime("%Y-%m-%dT%H:%M:%S+08:00"), "page": page, "owner": owner,
            "tool_release": ctx.release, "registry_commit": reg_commit, "source_repo": source_repo,
            "source_sha": source_sha, "input_digest": None if body is None else fsutil.sha256_bytes(body),
            "html_sha256": None if body is None else fsutil.sha256_bytes(body),
            "gz_sha256": None if gz is None else fsutil.sha256_bytes(gz),
            "bytes": None if body is None else len(body), "backup_dir": backup_dir, "result": result,
            "archive": archive_res}


def _check_page_arg(page: str) -> None:
    if page not in LIVEPUB_PAGES:
        raise RefuseError(f"{page!r} 不是 livepub 管的页（只有 {sorted(LIVEPUB_PAGES)}；GMIA 两页用 GMIA 自己的入口）")


def _check_target(ctx: Ctx, page: str) -> None:
    d = Path(ctx.roots.deploy)
    try:
        if d.is_symlink() or not d.is_dir():
            raise RefuseError(f"C 根 {d} 不是目录或是链接")
        for p in (d / page, d / (page + ".gz")):
            if p.is_symlink():
                raise RefuseError(f"目标 {p} 是链接")
            if p.exists() and not p.is_file():
                raise RefuseError(f"目标 {p} 不是普通文件")
    except OSError as e:
        raise RefuseError(f"目标读不出：{e}") from e


def _read_src(ctx: Ctx, src: str) -> bytes:
    p = Path(src)
    rp = os.path.realpath(p)
    for root in (ctx.roots.registry_repo, ctx.roots.deploy):
        r = os.path.realpath(root)
        if rp == r or rp.startswith(r.rstrip("/") + "/"):
            raise RefuseError(f"--src 不能在 A 或 C 下：{rp}")
    try:
        st = os.lstat(p)
    except OSError as e:
        raise RefuseError(f"--src 读不出：{e}") from e
    if not _stat.S_ISREG(st.st_mode):
        raise RefuseError("--src 须是普通文件（不是链接）")
    if st.st_size > MAX_SRC:
        raise RefuseError(f"--src 超过 {MAX_SRC} 字节")
    try:
        return fsutil.read_regular(p, MAX_SRC)
    except OSError as e:
        raise RefuseError(f"--src 读不出：{e}") from e


class Run:
    """一次 publish 的可变状态（给 main 写 .exit 与 LIVEPUB 行用）。"""

    def __init__(self) -> None:
        self.run_id: str | None = None
        self.sd: Path | None = None
        self.info: dict = {}
        self.warn: list[str] = []
        self.after_intent = False


def publish(ctx: Ctx, run: Run, *, page: str, src: str, source_repo: str, source_sha: str, wait_s: float) -> int:
    # 1 身份与参数
    _production_checks(ctx)
    _check_page_arg(page)
    if not livestate.SHA_RE.fullmatch(source_sha or ""):
        raise RefuseError("--source-sha 须为 40 位 SHA")
    _check_target(ctx, page)
    body = _read_src(ctx, src)
    gz = gzip.compress(body, compresslevel=9, mtime=0)
    now = fsutil.utc_now()
    run.run_id = rid = new_run_id(now)
    early_state_dir(ctx, run, page)
    # 2 拿页锁
    fd = take_page_lock(ctx, page, wait_s)
    try:
        write_holder(ctx, page, rid, "publish")
        # 3、4：C 写入闸门＋状态（同一次持锁内，与第 10～12 步一起）
        reg = gate(ctx, page)
        owner = reg.pages[page].owner
        if source_repo != owner:
            raise RefuseError(f"--source-repo {source_repo!r} ≠ 登记里的 owner {owner!r}")
        sd = sd_of(ctx, page)
        _verify_state_dir(ctx, sd)
        run.sd = sd
        if (sd / "runs" / f"{rid}.json").exists():
            raise NotWrittenError(f"运行 ID {rid} 已存在")
        try:
            if (sd / "STOP").exists():
                raise PendingError("有 STOP（交给 resolve）")
            orphans: list[Path] = []
            for p in nonterminal_logs(sd):
                if p.name.startswith("."):
                    oid = p.name[1:-len(".tmp")]
                    if RUN_RE.fullmatch(oid) and not os.path.lexists(sd / "runs" / f"{oid}.json"):
                        orphans.append(p)      # 意图日志 rename 前被打断：C 一定没动，第 5 步前核 C 后结案
                        continue
                    raise PendingError(f"临时件 {p.name} 无法判定（交给 resolve）")
                if not try_auto_close(ctx, sd, page, p):
                    raise PendingError(f"有非终态运行日志 {p.name}（交给 resolve）")
            res = nonterminal_logs(sd, "resolve", frozenset({"done"}))
            if res:
                raise PendingError(f"有未完成的处置 {[p.name for p in res]}")
            recs = read_records(sd)
        except OSError as e:
            raise RefuseError(f"状态目录读不出：{e}") from e
        if not recs:
            raise RefuseError("本页还没有任何合格记录：先 baseline（L-25）")
        why = livestate.record_line_problem(recs[-1], page)
        if why:                       # r5 R5-3／r6：末行不合格（任意 JSON 类型；与采样、clear-orphans 同一校验）
            try_stop(sd, f"{rid}: {why}")      # → 不据它删孤立件、不写 C
            raise PendingError(f"{why}（已尽量写 STOP，交给 resolve --mismatch）")
        last = recs[-1]
        # 5 C 现状
        old_b, old_g = c_pair(ctx, page)
        want = (None, None) if last["result"] == "absent" else (last.get("html_sha256"), last.get("gz_sha256"))
        if orphans and pair_matches(old_b, old_g, *want):
            # r1 M-09：孤立的意图临时件（没有 <ID>.json）且 C＝最近记录 → rename 没发生，页锁内删掉，继续
            try:
                clear_orphan_intents(ctx, sd, page, run, "C＝最近记录")
            except OSError as e:
                raise NotWrittenError(f"孤立的意图临时件删不掉：{e}") from e
        if not pair_matches(old_b, old_g, *want):
            try_stop(sd, f"{rid}: C 与最近记录（{last.get('run_id') or last.get('resolve_id')}）不符")
            raise PendingError("C 与最近记录不符（已尽量写 STOP，交给 resolve --mismatch）")
        # 6 空间
        need = 2 * GIB + 4 * len(body)
        if not (_space_ok(Path(ctx.roots.deploy), need) and _space_ok(sd, need)):
            raise NotWrittenError(f"空间或 inode 不足（要 {need} 字节、{MIN_INODES} inode）")
        # 7 成对备份；8 临时件
        bdir = make_backup(sd, rid, page, old_b, old_g)
        tb, tg = write_c_temps(ctx, page, rid, body, gz)
        # 9 意图日志
        log = {"v": 1, "run_id": rid, "page": page, "phase": "intent", "phase_at": fsutil.iso(now),
               "started_utc": fsutil.iso(now), "registry_commit": reg.commit, "source_repo": source_repo,
               "source_sha": source_sha, "tool_release": ctx.release, "backup_dir": str(bdir),
               "old": {"html": want[0], "gz": want[1]},
               "new": {"html": fsutil.sha256_bytes(body), "gz": fsutil.sha256_bytes(gz)},
               "tmp": [str(tb), str(tg)]}
        tmp_log = sd / "runs" / f".{rid}.tmp"
        final_log = sd / "runs" / f"{rid}.json"
        try:
            fsutil.write_new_file(tmp_log, fsutil.dumps(log))
        except OSError as e:
            for p in (tmp_log, tb, tg):
                try:
                    os.unlink(p)
                except OSError:
                    pass
            raise NotWrittenError(f"意图日志没写成：{e}") from e
        ctx.point("before_intent_rename")
        run.after_intent = True          # rename 调用之前就进入「不确定」；只有两项证明都成立才降回 5（r1 M-07）
        try:
            os.replace(tmp_log, final_log)
            fsutil.fsync_dir(sd / "runs")
            if read_log(final_log) != log:
                raise OSError("意图日志重读不符")
        except Exception as e:  # noqa: BLE001
            try:
                os.lstat(final_log)
                exists = True
            except FileNotFoundError:
                exists = False
            except OSError:
                exists = True
            try:
                nb, ng = c_pair(ctx, page)
                c_same = pair_matches(nb, ng, *want)
            except Exception:  # noqa: BLE001
                c_same = False
            if not exists and c_same:
                for p in (tb, tg, tmp_log):
                    try:
                        os.unlink(p)
                    except OSError:
                        pass
                run.after_intent = False
                raise NotWrittenError(f"意图日志 rename 失败，已确认未生效、C 没动：{e}") from e
            raise PendingError(f"意图日志状态不明（{e}），保留现场") from e
        ctx.point("after_intent")
        # 10、11 换入（先 .gz 后原件）；12 读回
        d = Path(ctx.roots.deploy)
        failed = None
        try:            # 换入、fsync、读回、比对在同一个恢复分支里：任何异常都走同次恢复＋STOP（r1 M-08）
            os.replace(tg, d / (page + ".gz"))
            fsutil.fsync_dir(d)
            ctx.point("after_gz_replace")
            _best_effort_phase(sd, log, "gz_replaced")
            os.replace(tb, d / page)
            fsutil.fsync_dir(d)
            ctx.point("after_html_replace")
            _best_effort_phase(sd, log, "html_replaced")
            nb, ng = c_pair(ctx, page)
            if not pair_matches(nb, ng, log["new"]["html"], log["new"]["gz"]):
                raise OSError("读回不符")
            if not c_modes_ok(ctx, page):
                raise OSError(f"读回权限不是 {LIVE_MODE:o}")
        except Exception as e:  # noqa: BLE001
            failed = e
        if failed is not None:
            ok = restore_same_run(ctx, page, rid, old_b, old_g)
            _best_effort_phase(sd, log, "restored_same_run" if ok else "restore_failed")
            try_stop(sd, f"{rid}: 换入或读回失败（{failed}），同次恢复{'成功' if ok else '失败'}")
            raise PendingError(f"换入或读回失败，同次恢复{'成功' if ok else '失败'}（日志保持非终态，交给 resolve）")
        # 13 归档（结果记下，不影响退出码）
        try:
            arch = archive.archive_page(sd, run_id=rid, resolve_id=None, ts_utc=now, gz_bytes=gz)
            arch["prune"] = archive.prune_page(sd, today_bjt=fsutil.utc_now().astimezone(BJT).strftime("%Y-%m-%d"))
        except Exception as e:  # noqa: BLE001
            arch = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        # 14 记录
        rec = make_record(ctx, run_id=rid, resolve_id=None, page=page, owner=owner, reg_commit=reg.commit,
                          source_repo=source_repo, source_sha=source_sha, body=body, gz=gz,
                          backup_dir=str(bdir), result="done", archive_res=arch, now=now)
        ctx.point("before_record")
        try:
            _append_record(sd, rec)
        except Exception as e:  # noqa: BLE001
            _best_effort_phase(sd, log, "record_failed")
            raise RecordError(f"页面已发布，记录没写成：{e}") from e
        ctx.point("after_record")
        try:
            set_phase(sd, log, "record_ok")
        except Exception as e:  # noqa: BLE001
            _best_effort_phase(sd, log, "record_failed")
            raise RecordError(f"记录已写，record_ok 没写成：{e}") from e
        ctx.point("before_done")
        run.info = {"html_sha256": rec["html_sha256"], "gz_sha256": rec["gz_sha256"]}
        # 15 终态与清理
        try:
            set_phase(sd, dict(log, phase="record_ok"), "done")
        except Exception as e:  # noqa: BLE001
            msg = f"已发布，日志待结案（{e}）；下次运行第 4 步自动结案"
            print(f"WARN: {msg}", file=sys.stderr)
            run.warn.append(msg)
            return 0
        try:
            cleanup_backups(sd)
        except OSError as e:
            run.warn.append(f"清理旧备份失败：{e}")
        return 0
    finally:
        os.close(fd)


def save_baseline_bytes(sd: Path, rid: str, page: str, body: bytes | None, gz: bytes | None) -> str:
    """底稿字节存进 <sd>/handover/<运行ID>/（设计 §5.2；r1 M-12）：C/<页>、C/<页>.gz（缺失的写 absent），
    SHA256SUMS 用同样的相对路径；逐文件 fsync、重读核对，目录 fsync，清单读回。返回目录名。失败 → NotWrittenError。"""
    hd = sd / "handover" / rid
    try:
        fsutil.ensure_dir_chain(sd, hd / "C")
        lines = []
        for name, b in ((page, body), (page + ".gz", gz)):
            if b is None:
                lines.append(f"absent  C/{name}")
                continue
            fsutil.write_new_file(hd / "C" / name, b)
            if fsutil.read_regular(hd / "C" / name, len(b) + 1) != b:
                raise OSError(f"C/{name} 重读不符")
            lines.append(f"{fsutil.sha256_bytes(b)}  C/{name}")
        data = ("\n".join(lines) + "\n").encode("ascii")
        fsutil.write_new_file(hd / "SHA256SUMS", data)
        for d in (hd / "C", hd, hd.parent):
            fsutil.fsync_dir(d)
        if fsutil.read_regular(hd / "SHA256SUMS", len(data) + 1) != data:
            raise OSError("SHA256SUMS 重读不符")
    except OSError as e:
        raise NotWrittenError(f"底稿字节没存成（{hd}）：{e}") from e
    return rid


def baseline(ctx: Ctx, run: Run, *, page: str, allow_absent: bool, consent: str | None) -> int:
    """取底稿：把 C 当前成对的状态记成一行 baseline（或 absent）记录。不写 C。
    在覆盖本页的非终态交接票下允许；没有票时须当次同意（--consent 只记录，不校验）。
    遇到 STOP、非终态运行日志、处置中的日志 → 6；C 不成对 → 6（交给 resolve --mismatch）。"""
    _production_checks(ctx)
    _check_page_arg(page)
    _check_target(ctx, page)
    now = fsutil.utc_now()
    run.run_id = rid = new_run_id(now)
    early_state_dir(ctx, run, page)
    fd = take_page_lock(ctx, page, 30.0)
    try:
        write_holder(ctx, page, rid, "baseline")
        reg = _gate_baseline(ctx, page)
        try:
            tks = livestate.nonterminal_tickets_for([page], ctx.roots)
        except livestate.TicketReadError as e:
            raise RefuseError(f"交接票读不出：{e}") from e
        if not tks and not (consent or "").strip():
            raise RefuseError("没有交接票时 baseline 须当次同意（--consent <说明>）")
        try:
            sd = ensure_state_dir(ctx, page)
        except OSError as e:
            raise RefuseError(f"状态目录建不了：{e}") from e
        run.sd = sd
        if (sd / "STOP").exists():
            raise PendingError("有 STOP，baseline 拒绝")
        bad = nonterminal_logs(sd) + nonterminal_logs(sd, "resolve", frozenset({"done"}))
        if bad:
            raise PendingError(f"有非终态日志 {[x.name for x in bad]}，baseline 拒绝")
        read_records(sd)
        body, gz = c_pair(ctx, page)
        if body is None and gz is None:
            if not allow_absent:
                raise PendingError("C 上两个文件都不存在：确认是预期空再加 --allow-absent")
            result = "absent"
        else:
            try:
                ok = body is not None and gz is not None and gzip.decompress(gz) == body
            except Exception:  # noqa: BLE001
                ok = False
            if not ok:
                raise PendingError("C 上两个文件不成对（交给 resolve --mismatch）")
            result = "baseline"
        rec = make_record(ctx, run_id=rid, resolve_id=None, page=page, owner=reg.pages[page].owner,
                          reg_commit=reg.commit, source_repo=None, source_sha=None, body=body, gz=gz,
                          backup_dir=None, result=result, archive_res=None, now=now)
        rec["note"] = ("ticket " + ",".join(t["tid"] for t in tks)) if tks else f"consent: {consent}"
        rec["baseline_dir"] = save_baseline_bytes(sd, rid, page, body, gz)
        try:
            _append_record(sd, rec)
        except Exception as e:  # noqa: BLE001
            raise RecordError(f"底稿记录没写成：{e}") from e
        run.info = {"html_sha256": rec["html_sha256"], "gz_sha256": rec["gz_sha256"], "result": result}
        return 0
    finally:
        os.close(fd)


# ================================================================ resolve（§2.5）

def _backup_identity(sd: Path, backup_id: str | None) -> str:
    """「--backup 身份」＝备份 ID＋其 SHA256SUMS 的 sha256；没有备份写「-」。"""
    if not backup_id:
        return "-"
    if "/" in backup_id or backup_id.startswith("."):
        raise RefuseError(f"--backup 不合法：{backup_id!r}")
    try:
        return f"{backup_id}:{fsutil.sha256_bytes(fsutil.read_regular(sd / 'backup' / backup_id / 'SHA256SUMS'))}"
    except OSError as e:
        raise RefuseError(f"备份 {backup_id} 读不出：{e}") from e


def _resolve_ticket_check(ctx: Ctx, page: str, tid: str | None, action: str, ident: str) -> None:
    """覆盖本页的非终态票存在时一律 2；唯一例外：回退票在 preserved 阶段、还没写处置关闭（R7-B2），
    且获批处置清单里列了这一次（页、动作、备份身份），命令行带 --ticket。"""
    try:
        tks = livestate.nonterminal_tickets_for([page], ctx.roots)
    except livestate.TicketReadError as e:
        raise RefuseError(f"交接票读不出：{e}") from e
    if not tks:
        if tid:
            raise RefuseError(f"--ticket {tid} 不覆盖本页或已是终态")
        return
    if not tid or [t["tid"] for t in tks] != [tid]:
        raise RefuseError(f"{page} 有非终态交接票 {[t['tid'] for t in tks]}：resolve 一律拒绝（回退票获批处置须带 --ticket）")
    t = tks[0]
    if t["kind"] != "rollback" or t["stage"] != "preserved":
        raise RefuseError(f"票 {tid} 是 {t['kind']}/{t['stage']}：只有回退票 preserved 阶段允许获批处置")
    if t.get("disposal_closed"):
        raise RefuseError(f"票 {tid} 已写处置关闭，之后的 resolve 一律拒绝")
    want = {"page": page, "action": action, "backup": ident}
    if want not in t.get("approved_resolves", []):
        raise RefuseError(f"这次处置 {want} 不在票 {tid} 的获批清单里")


def _unfinished_resolves(sd: Path) -> list[Path]:
    return [p for p in nonterminal_logs(sd, "resolve", frozenset({"done"}))]


def _records_tail(sd: Path) -> tuple[bytes, int]:
    b = fsutil.read_regular(sd / "records.jsonl", 256 << 20)
    cut = b.rfind(b"\n") + 1
    return b[cut:], cut


def _write_c_from(ctx: Ctx, page: str, rid: str, body: bytes | None, gz: bytes | None) -> None:
    if not restore_same_run(ctx, page, rid, body, gz):
        raise PendingError("恢复写入或读回失败（处置日志保留，重跑续上）")


def resolve(ctx: Ctx, run: Run, *, page: str, run_arg: str | None, mismatch: bool, action: str,
            backup_id: str | None, ticket_id: str | None, consent: str | None) -> int:
    _production_checks(ctx)
    _check_page_arg(page)
    _check_target(ctx, page)
    if bool(run_arg) == bool(mismatch):
        raise RefuseError("--run 与 --mismatch 二选一")
    if run_arg and not RUN_RE.fullmatch(run_arg):
        raise RefuseError(f"--run 格式不对：{run_arg!r}")
    if action not in ("restore", "accept", "accept-absent"):
        raise RefuseError(f"--action 不对：{action!r}")
    if (action == "restore") != bool(backup_id):
        raise RefuseError("restore 必须带 --backup；accept/accept-absent 不带")
    if not ticket_id and not (consent or "").strip():
        raise RefuseError("resolve 须当次同意（--consent <说明>）或回退票获批（--ticket）")
    now = fsutil.utc_now()
    early_state_dir(ctx, run, page)
    fd = take_page_lock(ctx, page, 30.0)
    try:
        sd = sd_of(ctx, page)
        _verify_state_dir(ctx, sd)
        run.sd = sd
        # r1 D-01：RID 在拿锁后、写 holder 前确定——有未完成的处置就用它的 RID（续跑），否则新建；holder 写实际 RID
        pend0 = _unfinished_resolves(sd)
        rid = "R" + new_run_id(now)
        if len(pend0) == 1:
            try:
                got = read_log(pend0[0]).get("rid")
                if isinstance(got, str) and got:
                    rid = got
            except Exception:  # noqa: BLE001
                pass
        run.run_id = rid
        write_holder(ctx, page, rid, "resolve")
        ident = _backup_identity(sd, backup_id)
        gate(ctx, page, allow_ticket=ticket_id)                 # 登记 direct_c；票只认 --ticket 那一张
        _resolve_ticket_check(ctx, page, ticket_id, action, ident)
        pend = _unfinished_resolves(sd)
        if len(pend) > 1:
            raise PendingError(f"有多个未完成的处置 {[x.name for x in pend]}：人工处理")
        if pend:                                                # 必须续跑这个 RID
            log = read_log(pend[0])
            if (log.get("action"), log.get("backup"), log.get("mode"), log.get("run_id")) != \
                    (action, ident, "mismatch" if mismatch else "run", run_arg):
                raise RefuseError(f"有未完成的处置 {log.get('rid')}：须用同样的动作、目标、备份续跑")
            if log["rid"] != rid:
                raise PendingError(f"未完成处置的 RID {log['rid']} 与持锁时认定的 {rid} 不符：停")
            if run_arg:                                         # r3 R3-8：续跑先核原日志绑定，在任何动作之前
                try:
                    _bound_run_log(ctx, sd, page, run_arg)
                except RefuseError as e:
                    raise PendingError(f"处置 {rid}：原运行日志不再可用（{e}）：停，保留现场") from e
        else:
            old_b, old_g = c_pair(ctx, page)
            tail, _cut = _records_tail(sd)
            evidence: dict = {"c_now": {"html": None if old_b is None else fsutil.sha256_bytes(old_b),
                                        "gz": None if old_g is None else fsutil.sha256_bytes(old_g)}}
            if mismatch:
                recs_all = _parse_complete_lines(sd)
                bad_last = livestate.record_line_problem(recs_all[-1], page) if recs_all else None
                recs_ok = [r for r in recs_all if _is_ok_record(r)]       # r6：任意 JSON 类型的行都不抛
                last = recs_ok[-1] if recs_ok else None
                want = (None, None) if (last is None or last["result"] == "absent") else \
                    (last.get("html_sha256"), last.get("gz_sha256"))
                # r5 R5-3：末行不合格本身就是「不符」——可处置（追加新合格行，坏行保留作证据），不看 C 是否碰巧对上
                if bad_last is None and last is not None and pair_matches(old_b, old_g, *want):
                    raise RefuseError("现场重做第 5 步比对：C 与最近记录一致，没有不符可处置")
                evidence["last_record"] = None if last is None else (last.get("run_id") or last.get("resolve_id"))
                if bad_last:
                    evidence["bad_last_record"] = bad_last
            else:
                orig = _bound_run_log(ctx, sd, page, run_arg)
                if livestate.phase_of(orig) in DONE_PHASES:     # r5 R5-5：phase 非字符串＝未结案，不抛
                    raise RefuseError(f"运行 {run_arg} 已结案（{orig.get('phase')}）")
            _check_action_pre(ctx, sd, page, action, backup_id)
            log = {"v": 1, "rid": rid, "page": page, "mode": "mismatch" if mismatch else "run",
                   "run_id": run_arg, "action": action, "backup": ident, "ticket": ticket_id,
                   "consent": consent, "evidence": evidence, "tail_copy_hex": tail.hex(),
                   "phase": "intent", "phase_at": fsutil.iso(now), "started_utc": fsutil.iso(now)}
            # 1 持久化处置意图
            try:
                fsutil.atomic_write_json(sd / "resolve" / f"{rid}.json", log)
            except OSError as e:
                raise NotWrittenError(f"处置意图没写成：{e}") from e
        run.run_id = rid
        ctx.point("resolve_after_intent")
        rpath = sd / "resolve" / f"{rid}.json"

        def phase(ph: str, **extra) -> None:
            nonlocal log
            log = dict(log, phase=ph, phase_at=fsutil.iso(fsutil.utc_now()), **extra)
            fsutil.atomic_write_json(rpath, log)
        try:
            # 2 截掉记录尾部残行
            tail, cut = _records_tail(sd)
            if tail:
                os.truncate(sd / "records.jsonl", cut)
                fdr = os.open(sd / "records.jsonl", os.O_RDONLY | os.O_CLOEXEC)
                try:
                    os.fsync(fdr)
                finally:
                    os.close(fdr)
            ctx.point("resolve_after_truncate")
            # 3 过闸门（同一次持锁内再核一次），然后执行动作
            gate(ctx, page, allow_ticket=ticket_id)
            _resolve_ticket_check(ctx, page, ticket_id, action, ident)
            if log["phase"] in ("intent", "truncated"):
                phase("truncated")
                if action == "restore":
                    b, g = _read_backup_paired(sd, backup_id, page, PendingError)
                    _write_c_from(ctx, page, rid, b, g)
                _check_action_post(ctx, page, action)
                ab, ag = c_pair(ctx, page)
                # r1 M-10：动作之后 C 的确认结果持久化；续跑只认这份字节
                # r2 N5：预期记录（含时刻、登记提交、工具版本）也在这里定下并持久化，续跑对照它，不按当时环境重算
                res0 = {"restore": "restored", "accept": "accepted", "accept-absent": "absent"}[action]
                if action == "restore" and ab is None and ag is None:
                    res0 = "absent"
                reg0 = livestate.live_registry(ctx.roots)
                rec0 = make_record(ctx, run_id=run_arg, resolve_id=rid, page=page, owner=reg0.pages[page].owner,
                                   reg_commit=reg0.commit, source_repo=None, source_sha=None, body=ab, gz=ag,
                                   backup_dir=backup_id, result=res0, archive_res=None, now=fsutil.utc_now())
                phase("acted", expected={"html": None if ab is None else fsutil.sha256_bytes(ab),
                                         "gz": None if ag is None else fsutil.sha256_bytes(ag)}, record=rec0)
            ctx.point("resolve_after_act")
            # 4 追加一行记录（以 RID 去重）
            body, gz = c_pair(ctx, page)
            exp = log.get("expected")
            if not isinstance(exp, dict) or not pair_matches(body, gz, exp.get("html"), exp.get("gz")):
                raise PendingError(f"处置 {rid}：C 不等于动作后确认的结果 {exp}（或不成对）：停，保留现场")
            want_rec = log.get("record")
            if not isinstance(want_rec, dict) or want_rec.get("resolve_id") != rid or want_rec.get("page") != page:
                raise PendingError(f"处置 {rid} 的日志里没有可用的预期记录：停，保留现场")
            bad = _record_mismatch(want_rec, run_arg=run_arg, backup_id=backup_id, action=action, exp=exp, body=body,
                                   page=page, rid=rid)
            if bad:                                             # r3 R3-6：追加或比对前核预期记录＝已确认字节
                raise PendingError(f"处置 {rid} 的预期记录与已确认的结果不符（{bad}）：停，保留现场")
            result = want_rec.get("result")
            existing = [r for r in _parse_complete_lines(sd) if _field(r, "resolve_id") == rid]
            if existing:
                r = existing[-1]
                # r1 M-10／r2 N5：整行＝acted 时持久化的预期记录。r5 R5-4：先过与待追加行相同的合格／类型校验，再按保留
                # JSON 类型的规范化文本比整行（dict 相等会把 true 当 1、1.0 当 1）
                if len(existing) != 1 or livestate.record_line_problem(r, page) \
                        or _record_mismatch(r, run_arg=run_arg, backup_id=backup_id, action=action, exp=exp, body=body,
                                            page=page, rid=rid) \
                        or _canon(r) != _canon(want_rec):
                    raise PendingError(f"同一 RID {rid} 的记录行与现场对不上：停，保留现场")
                fdr = os.open(sd / "records.jsonl", os.O_RDONLY | os.O_CLOEXEC)
                try:
                    os.fsync(fdr)
                finally:
                    os.close(fdr)
            else:
                rec = want_rec
                try:
                    _append_record(sd, rec)
                except Exception as e:  # noqa: BLE001
                    raise RecordError(f"处置记录没写成：{e}") from e
            phase("recorded")
            ctx.point("resolve_after_record")
            # r2 N4：C 此刻＝刚追加的记录 → 孤立意图件（rename 前被打断的运行）在这里一并结案
            clear_orphan_intents(ctx, sd, page, run, "处置后 C＝本次记录")
            # 5 补写归档：时刻用原运行的 started_utc（--run）或本 RID 的 started_utc（--mismatch），不用处置时钟
            arch = None
            if gz is not None:
                try:
                    if run_arg:
                        ts = fsutil.parse_iso(_bound_run_log(ctx, sd, page, run_arg)["started_utc"])
                    else:
                        ts = fsutil.parse_iso(log["started_utc"])
                    arch = archive.archive_page(sd, run_id=run_arg, resolve_id=rid, ts_utc=ts,
                                                gz_bytes=gz, is_resolve=True)
                except Exception as e:  # noqa: BLE001
                    arch = {"ok": False, "action": "skipped", "warn": [f"补写归档失败：{type(e).__name__}: {e}"]}
                run.warn += [f"补写归档：{x}" for x in arch.get("warn", [])]
            # r5 R5-5：原运行日志的处置结果在清 STOP 之前定下（绑定校验＋阶段判定都在这里；读不出 → 停、STOP 不动）
            mark_resolved = None
            if run_arg:
                try:
                    o = _bound_run_log(ctx, sd, page, run_arg)       # r2 N9：续跑也用同一绑定校验
                except RefuseError as e:
                    raise PendingError(f"处置 {rid}：原运行日志不再可用（{e}）：停，保留现场") from e
                if livestate.phase_of(o) not in DONE_PHASES:
                    mark_resolved = o
            # 6 删除 STOP
            try:
                os.unlink(sd / "STOP")
            except FileNotFoundError:
                pass
            fsutil.fsync_dir(sd)
            ctx.point("resolve_after_stop")
            # 7 原运行日志标 resolved（清 STOP 前已判定），处置日志标 done
            if mark_resolved is not None:
                set_phase(sd, mark_resolved, "resolved")
            phase("done", archive=arch)
        except LivepubError:
            raise
        except OSError as e:
            raise PendingError(f"处置中途失败（{e}）：处置日志保留，重跑续上") from e
        run.info = {"resolve_id": rid, "result": result}
        return 0
    finally:
        os.close(fd)


RECORD_KEYS = frozenset({"v", "run_id", "resolve_id", "ts_utc", "ts_bjt", "page", "owner", "tool_release",
                         "registry_commit", "source_repo", "source_sha", "input_digest", "html_sha256", "gz_sha256",
                         "bytes", "backup_dir", "result", "archive"})       # make_record 的键集合（测试钉住两边一致）


def _record_mismatch(rec: dict, *, run_arg: str | None, backup_id: str | None, action: str, exp: dict,
                     body: bytes | None, page: str | None = None, rid: str | None = None) -> list[str]:
    """（r3 R3-6、r4 R4-8）acted 时持久化的预期记录须与本次处置的参数、动作后确认的 C 字节一致；返回不符的字段。
    键集合须＝make_record 的（缺键、多键都算不符；absent 时摘要、bytes、input_digest 须是显式 null）；
    v 为 int 且＝1；page、resolve_id 精确；input_digest＝原件摘要（与 make_record 同源）。
    时刻、registry_commit、tool_release、owner 保留历史值，不核值。"""
    if not isinstance(rec, dict):
        return ["record"]
    bad = []
    keys = set(rec)
    if keys != RECORD_KEYS:
        bad += [f"缺键 {k}" for k in sorted(RECORD_KEYS - keys)] + [f"多键 {k}" for k in sorted(keys - RECORD_KEYS)]
    if type(rec.get("v")) is not int or rec.get("v") != 1:
        bad.append("v")
    absent = exp.get("html") is None and exp.get("gz") is None
    want_result = "absent" if absent else {"restore": "restored", "accept": "accepted"}.get(action)
    checks = {"run_id": run_arg, "backup_dir": backup_id, "result": want_result,
              "html_sha256": exp.get("html"), "gz_sha256": exp.get("gz"),
              "input_digest": None if body is None else fsutil.sha256_bytes(body),
              "bytes": None if body is None else len(body)}
    if page is not None:
        checks["page"] = page
    if rid is not None:
        checks["resolve_id"] = rid
    bad += [k for k, v in checks.items()
            if k not in rec or rec.get(k) != v or type(rec.get(k)) is not type(v)]
    return bad


def _canon(obj: object) -> str:
    """保留 JSON 类型的规范化文本（r5 R5-4）：true≠1、1.0≠1、键序无关。"""
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def _parse_complete_lines(sd: Path) -> list[dict]:
    """只解析以换行结尾的完整行（残行由第 2 步截掉）。"""
    b = fsutil.read_regular(sd / "records.jsonl", 256 << 20)
    b = b[: b.rfind(b"\n") + 1]
    out = []
    for ln in b.split(b"\n")[:-1] if b else []:
        try:
            out.append(fsutil.loads(ln))
        except Exception as e:  # noqa: BLE001
            raise PendingError(f"记录中间有解析不了的行：{e}") from e
    return out


def _bound_run_log(ctx: Ctx, sd: Path, page: str, run_arg: str) -> dict:
    """--run 的运行日志必须是本页 runs/ 下的 <ID>.json，且日志内 page＝本页、run_id＝参数（r1 M-11）；否则 2。"""
    rp = sd / "runs" / f"{run_arg}.json"
    try:
        ctx.roots.verify_path(rp)
        orig = read_log(rp)
    except Exception as e:  # noqa: BLE001
        raise RefuseError(f"运行日志 {run_arg} 读不出：{e}") from e
    if not isinstance(orig, dict):
        raise RefuseError(f"运行日志 {rp.name} 不是 JSON 对象")
    if orig.get("page") != page or orig.get("run_id") != run_arg:
        raise RefuseError(f"运行日志 {rp.name} 不属于本页本次运行（page={orig.get('page')!r}，"
                          f"run_id={orig.get('run_id')!r}）")
    return orig


def _read_backup_paired(sd: Path, backup_id: str, page: str, err: type) -> tuple[bytes | None, bytes | None]:
    """读备份并核成对：两件要么都 absent，要么 gunzip(.gz)＝原件（r1 M-10）。不符 → err。"""
    try:
        b, g, _sums = read_backup(sd / "backup" / backup_id, page)
    except OSError as e:
        raise err(f"备份 {backup_id} 不可用：{e}") from e
    if b is None and g is None:
        return b, g
    try:
        ok = b is not None and g is not None and gzip.decompress(g) == b
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        raise err(f"备份 {backup_id} 两件不成对（只有一件，或解压后与原件不符）")
    return b, g


def _check_action_pre(ctx: Ctx, sd: Path, page: str, action: str, backup_id: str | None) -> None:
    """新建 RID 之前先核动作的前置条件，免得留下永远走不完的处置日志。"""
    body, gz = c_pair(ctx, page)
    if action == "restore":
        _read_backup_paired(sd, backup_id, page, RefuseError)
    elif action == "accept":
        if not pair_matches(body, gz, None if body is None else fsutil.sha256_bytes(body),
                            None if gz is None else fsutil.sha256_bytes(gz)) or body is None:
            raise RefuseError("accept 要求 C 上两个文件成对一致")
    elif body is not None or gz is not None:
        raise RefuseError("accept-absent 要求 C 上两个文件都不存在")


def _check_action_post(ctx: Ctx, page: str, action: str) -> None:
    body, gz = c_pair(ctx, page)
    if action == "accept" and (body is None or gz is None or gzip.decompress(gz) != body):
        raise PendingError("accept：C 已不成对")
    if action == "accept-absent" and (body is not None or gz is not None):
        raise PendingError("accept-absent：C 上又出现了文件")


def _best_effort_phase(sd: Path, log: dict, phase: str) -> None:
    try:
        set_phase(sd, log, phase)
    except Exception:  # noqa: BLE001
        pass


def clear_orphans(ctx: Ctx, run: Run, *, page: str, ticket_id: str | None, consent: str | None) -> int:
    """（r3 R3-4）结案孤立意图件：runs/.<ID>.tmp 且没有 <ID>.json（意图日志 rename 前被打断，C 一定没动）。
    持页锁；须当次同意（--consent），或回退票 preserved 且未写处置关闭（--ticket）。没有 STOP、没有别的未结案
    运行或处置，且 C 成对＝最近合格记录，才删（连同 C 侧换入临时件）；C 已变 → 2（走 resolve --mismatch）。
    不写记录、不写 .exit（没有要对记录的运行）。"""
    _production_checks(ctx)
    _check_page_arg(page)
    _check_target(ctx, page)
    if not ticket_id and not (consent or "").strip():
        raise RefuseError("clear-orphans 须当次同意（--consent <说明>）或回退票（--ticket）")
    fd = take_page_lock(ctx, page, 30.0)
    try:
        sd = sd_of(ctx, page)
        _verify_state_dir(ctx, sd)
        write_holder(ctx, page, "O" + new_run_id(fsutil.utc_now()), "clear-orphans")
        gate(ctx, page, allow_ticket=ticket_id)
        if ticket_id:
            t = [x for x in livestate.nonterminal_tickets_for([page], ctx.roots) if x["tid"] == ticket_id]
            if not t or t[0]["kind"] != "rollback" or t[0]["stage"] != "preserved" or t[0].get("disposal_closed"):
                raise RefuseError(f"票 {ticket_id} 不是本页 preserved 阶段、未写处置关闭的回退票")
        if (sd / "STOP").exists():
            raise RefuseError("有 STOP：C 与记录不符的现场交给 resolve")
        orph = orphan_intents(sd)
        names = {f.name for _oid, f in orph}
        other = [x.name for x in nonterminal_logs(sd) if x.name not in names]
        res = nonterminal_logs(sd, "resolve", frozenset({"done"}))
        if other or res:
            raise RefuseError(f"还有别的未结案运行 {other} 或处置 {[x.name for x in res]}：交给 resolve")
        try:
            recs = read_records(sd)
        except PendingError as e:
            raise RefuseError(f"记录不完整（{e}）：交给 resolve") from e
        if not recs:
            raise RefuseError("本页还没有任何记录")
        last = recs[-1]                     # r4 R4-9：与采样同一行（最后一行）、同一合格校验
        why = livestate.record_line_problem(last, page)
        if why:
            raise RefuseError(f"{why}：不能据它判定孤立件，交给 resolve")
        want = (None, None) if last["result"] == "absent" else (last["html_sha256"], last["gz_sha256"])
        old_b, old_g = c_pair(ctx, page)
        if not pair_matches(old_b, old_g, *want):
            raise RefuseError("C 与最近记录不符：不是单纯的孤立意图件，走 resolve --mismatch")
        try:
            gone = clear_orphan_intents(ctx, sd, page, run, "clear-orphans：C＝最近记录")
        except OSError as e:
            raise NotWrittenError(f"孤立的意图临时件删不掉：{e}") from e
        run.info = {"cleared": gone}
        return 0
    finally:
        os.close(fd)


# ================================================================ CLI

def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="livepub", add_help=True)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("publish")
    p.add_argument("--page", required=True)
    p.add_argument("--src", required=True)
    p.add_argument("--source-repo", required=True)
    p.add_argument("--source-sha", required=True)
    p.add_argument("--wait", type=float, default=120.0)
    b = sub.add_parser("baseline")
    b.add_argument("--page", required=True)
    b.add_argument("--allow-absent", action="store_true")
    b.add_argument("--consent")
    r = sub.add_parser("resolve")
    r.add_argument("--page", required=True)
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--run")
    g.add_argument("--mismatch", action="store_true")
    r.add_argument("--action", required=True)
    r.add_argument("--backup")
    r.add_argument("--ticket")
    r.add_argument("--consent")
    co = sub.add_parser("clear-orphans")
    co.add_argument("--page", required=True)
    co.add_argument("--ticket")
    co.add_argument("--consent")
    pr = sub.add_parser("prune")
    pr.add_argument("--all", action="store_true")
    pr.add_argument("--dry-run", action="store_true")
    pr.add_argument("--print-bytes", action="store_true")
    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true")
    tk = sub.add_parser("ticket")
    tk.add_argument("op", choices=["open", "drain", "advance", "release", "reverify", "abort", "supersede",
                                   "close-disposal",
                                   "preserve", "evidence", "status", "needs", "check", "op-begin", "op-end",
                                   "op-settle", "ff-run"])
    tk.add_argument("--a", dest="a_path",
                    help="A 的路径（必填）：须与本次根的登记仓 realpath 相同（r1 B-03：查票与实际 Git 目标同一个 A）")
    tk.add_argument("--req", help="check：发起方的稳定请求标识（switch_a 记录目录名），用于中断后找回原 n")
    tk.add_argument("--tid")
    tk.add_argument("--kind")
    tk.add_argument("--pages")
    tk.add_argument("--H", dest="h")
    tk.add_argument("--T", dest="t")
    tk.add_argument("--R", dest="r")
    tk.add_argument("--op", dest="opkind")
    tk.add_argument("--n", type=int)
    tk.add_argument("--to")
    tk.add_argument("--deploy-sha")
    tk.add_argument("--deploy-repo")
    tk.add_argument("--old-sha")
    tk.add_argument("--approved-ops", default="start,resume")
    tk.add_argument("--cron-stopped-sha256")
    tk.add_argument("--cron-restore-sha256")
    tk.add_argument("--quiesce", action="append", default=[])
    tk.add_argument("--approved-resolve", action="append", default=[],
                    help="页:动作:备份身份（备份身份＝<备份ID>:<SHA256SUMS 的 sha256> 或 -）")
    tk.add_argument("--supersedes")
    tk.add_argument("--follows", help="回退票：跟随一张已放行（released）的原票（与 --supersedes 二选一）")
    tk.add_argument("--no-cron", dest="no_cron", help="handover 票不给 cron 两摘要时必须写的理由（进 evidence）")
    tk.add_argument("--evidence", action="append", default=[])
    tk.add_argument("--explain", action="store_true",
                    help="needs：输出分类对象 {pages,class,h,t,x,p}（P3 设计增补 V0.5 §3），默认仍是页面数组")
    tk.add_argument("--wait", type=float, default=tickets.BARRIER_WAIT_S)
    return ap


def ticket_cmd(ctx: Ctx, a: argparse.Namespace, env: Mapping[str, str]) -> int:
    """交接票命令。改票、快进操作在生产里同样先过自检。结果以一行 JSON 打到 stdout。"""
    _production_checks(ctx)
    R = ctx.roots
    op = a.op

    def need(*names: str) -> None:
        miss = [n for n in names if getattr(a, n) in (None, "")]
        if miss:
            raise RefuseError(f"ticket {op} 缺参数 {miss}")
    need("a_path")
    if a.explain and op != "needs":
        raise RefuseError("--explain 只用于 ticket needs")
    if os.path.realpath(a.a_path) != os.path.realpath(R.registry_repo):
        raise RefuseError(f"--a {a.a_path} 与本次根的 A {R.registry_repo} 不是同一个目录（测试根遗留？）：拒绝")
    try:
        if op == "open":
            need("kind", "pages", "h", "t")
            if a.kind == "p3":
                raise RefuseError("P3 不用票（设计增补 2026-12-10）：新建 p3 票已拒；历史 p3 票只读兼容")
            res = []
            for x in a.approved_resolve:
                page, action, ident = x.split(":", 2)
                res.append({"page": page, "action": action, "backup": ident})
            out = tickets.open_ticket(R, kind=a.kind, pages=a.pages.split(","), h=a.h, t=a.t,
                                      deploy_sha=a.deploy_sha, deploy_repo=a.deploy_repo, old_sha=a.old_sha,
                                      approved_ops=a.approved_ops.split(","),
                                      cron_stopped_sha256=a.cron_stopped_sha256,
                                      cron_restore_sha256=a.cron_restore_sha256, quiesce_patterns=a.quiesce,
                                      approved_resolves=res, supersedes=a.supersedes, evidence=a.evidence,
                                      no_cron=a.no_cron, follows=a.follows)
        elif op == "drain":
            need("tid")
            out = tickets.drain(R, a.tid, wait_s=a.wait)
        elif op == "advance":
            need("tid", "to")
            out = tickets.advance(R, a.tid, a.to, evidence=a.evidence)
        elif op == "release":
            need("tid")
            out = tickets.release(R, a.tid)
        elif op == "reverify":
            need("tid")
            out = tickets.reverify(R, a.tid, evidence=a.evidence)
        elif op == "abort":
            need("tid")
            out = tickets.abort(R, a.tid, evidence="；".join(a.evidence))
        elif op == "supersede":
            need("tid")
            out = tickets.supersede(R, a.tid)
        elif op == "close-disposal":
            need("tid")
            out = tickets.close_disposal(R, a.tid, wait_s=a.wait)
        elif op == "preserve":
            need("tid")
            out = tickets.preserve(R, a.tid)
        elif op == "evidence":
            need("tid")
            out = tickets.add_evidence(R, a.tid, "；".join(a.evidence))
        elif op == "status":
            out = [dict(t, op_lock_dir=str(tickets.ticket_dir(R))) for t in tickets.status(R, a.tid)]
        elif op == "needs":
            need("h", "t")
            try:
                res = classify.classify_registry_change(tickets.Probes(R).a_git(), a.h, a.t)
            except classify.ClassifyError as e:
                raise RefuseError(f"H→T 登记变化分类停：{e}") from e
            out = res.explain() if a.explain else list(res.pages)
        elif op == "check":
            need("tid", "opkind", "h", "t", "r")
            out = {"n": tickets.op_check(R, a.tid, op=a.opkind, h=a.h, t=a.t, r=a.r, req=a.req)}
        elif op == "op-begin":
            need("tid", "n")
            tickets.op_begin(R, a.tid, a.n, env=env, holder_pid=os.getppid())
            out = {"state": "running"}
        elif op == "op-end":
            need("tid", "n")
            state = tickets.op_end(R, a.tid, a.n, env=env)
            print(json.dumps({"state": state}))
            return 0 if state in ("done", "not_applied") else 6
        elif op == "op-settle":
            need("tid", "n")
            state, why = tickets.op_settle(R, a.tid, a.n)
            print(json.dumps({"state": state, "why": why}, ensure_ascii=False))
            return 0 if state in ("done", "not_applied") else 6
        else:  # ff-run
            need("tid", "n")
            state, grc = tickets.ff_run(R, a.tid, a.n)
            print(json.dumps({"state": state, "git_rc": grc}))
            return 0 if state == "done" else 6
    except tickets.TicketError as e:
        raise RefuseError(str(e)) from e
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))
    return 0


def main(argv: list[str], env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    run = Run()
    rc = 6
    try:
        ctx = Ctx(env)
        ap = _parser()
        try:
            a = ap.parse_args(argv)
        except SystemExit as e:
            raise RefuseError("参数不对") from e
        if a.cmd == "publish":
            rc = publish(ctx, run, page=a.page, src=a.src, source_repo=a.source_repo,
                         source_sha=a.source_sha, wait_s=a.wait)
        elif a.cmd == "resolve":
            rc = resolve(ctx, run, page=a.page, run_arg=a.run, mismatch=a.mismatch, action=a.action,
                         backup_id=a.backup, ticket_id=a.ticket, consent=a.consent)
        elif a.cmd == "clear-orphans":
            rc = clear_orphans(ctx, run, page=a.page, ticket_id=a.ticket, consent=a.consent)
        elif a.cmd == "prune":
            _production_checks(ctx)
            rc = status_prune.cmd_prune(ctx.roots, all_pages=a.all, dry_run=a.dry_run, print_bytes=a.print_bytes)
        elif a.cmd == "status":
            _production_checks(ctx)
            rc = status_prune.cmd_status(ctx.roots, as_json=a.json)
        elif a.cmd == "ticket":
            rc = ticket_cmd(ctx, a, env)
        elif a.cmd == "baseline":
            rc = baseline(ctx, run, page=a.page, allow_absent=a.allow_absent, consent=a.consent)
        else:
            raise RefuseError(f"未知命令 {a.cmd}")
    except LivepubError as e:
        rc = e.code
        print(f"{type(e).__name__.replace('Error', '').upper()}: {e}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001 — 未捕获：第 9 步分界前 5，分界后 6
        rc = 6 if run.after_intent else 5
        print(f"UNEXPECTED: {type(e).__name__}: {e}", file=sys.stderr)
    write_exit(run.sd, run.run_id, rc)
    print("LIVEPUB " + json.dumps({"rc": rc, "run_id": run.run_id, "warn": run.warn, **run.info},
                                  ensure_ascii=True, sort_keys=True))
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
