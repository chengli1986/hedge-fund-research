#!/usr/bin/env python3
"""GMIA 两张实时页直写 C 的写端（live-pages P2a；设计 V0.7 §2.3～§2.7、§5.1、§6.1）。

结构逐段对照 livepub（docs-site tools/livepub/livepub.py 33194de5 的 publish/baseline/resolve/clear_orphans），
语义相同；不同处只有 GMIA 专条：
  - 锁＝GMIA 锁 ~/.local/state/gmia-publish/lock（livestate.lock_for），日报/月度等 120 秒、健康页 20 秒；
    holder 记录写同目录 lock.holder。从不拿站点锁、livepub 页锁、票目录锁。
  - 状态目录 ~/.local/state/gmia-publish/<页>/，格式与 livepub 完全相同（runs/、resolve/、backup/、handover/、
    archive/、records.jsonl、STOP、runs/<ID>.exit），livestate 采样、交接票命令直接读它。
  - C 两件权限 0o664（与旧 publish_html 相同，生产实测 -rw-rw-r--）。
  - 记录的 owner＝source_repo＝"hedge-fund-research"；source_sha＝GMIA 检出 HEAD（取不到写 null）；done 记录可多一个
    note（只允许 "source dirty: <文件>"、"source sha unavailable"，P1c 补丁 1/4）。
  - 业务预检（4）在入口里、拿锁之前做；本模块不做。
读端（登记、票、路径、日志分类、记录合格校验）只用固定版本 livestate 的只读函数；文件原语（原子写、fsync、
逐级建目录、锁等待）与归档用同一固定版本的 fsutil/archive，以保证与读端字节级兼容（见 live_gate）。

退出码（设计 §2.6）：0 成功（含 WARN「已发布，日志待结案」）；2 参数/身份/登记/自检/状态目录/票；5 拿锁、空间、
备份、临时件失败或第 9 步分界前；6 第 4、5 步拒绝、第 9 步分界后、第 10～12 步失败；7 第 14 步失败。
未捕获异常：第 9 步分界前 5、后 6。
"""
from __future__ import annotations

import errno
import gzip
import json
import os
import re
import signal
import stat as _stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping

import live_gate
from live_gate import (GMIA_PAGES, HEALTH_PAGE, MAIN_PAGE, OWNER, LiveError, Loaded, NotWrittenError,  # noqa: F401
                       PendingError, RecordError, RefuseError)

BJT = timezone(timedelta(hours=8))
MAX_SRC = 64 << 20
GIB = 1 << 30
MIN_INODES = 10000
KEEP_BACKUPS = 3
LIVE_MODE = 0o664
WAIT_PUBLISH = 120.0     # 日报、月度（publish.py）
WAIT_HEALTH = 20.0       # 健康页（publish_health.py）
RUN_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{6}$")
RID_RE = re.compile(r"^R[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9a-f]{6}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DONE_PHASES = frozenset({"done", "resolved"})
OK_RESULTS = frozenset({"done", "baseline", "absent", "accepted", "restored"})
RECORD_KEYS = frozenset({"v", "run_id", "resolve_id", "ts_utc", "ts_bjt", "page", "owner", "tool_release",
                         "registry_commit", "source_repo", "source_sha", "input_digest", "html_sha256", "gz_sha256",
                         "bytes", "backup_dir", "result", "archive"})     # ＝livepub.RECORD_KEYS（测试钉住）
SOURCE_FILES = ("config/sources.json", "publish.py")    # note「source dirty:」只能列这几个（P1c 补丁 4）
NOTE_SHA_UNAVAILABLE = "source sha unavailable"


@dataclass
class LiveResult:
    rc: int
    run_id: str | None = None
    html_sha256: str | None = None
    gz_sha256: str | None = None
    warn: list = field(default_factory=list)
    preview: bool = False
    info: dict = field(default_factory=dict)


# ================================================================ 上下文与注入点

class Ctx:
    def __init__(self, L: Loaded):
        self.L = L
        self.ls, self.fs, self.arch = L.ls, L.fs, L.arch
        self.roots = L.roots
        self.release = L.release
        env = L.mode.env if L.mode.test else {}
        self.kill_at = set(filter(None, env.get("GMIA_LIVE_TEST_KILL_AT", "").split(",")))
        self.faults: dict[str, int] = {}
        for item in filter(None, env.get("GMIA_LIVE_TEST_FAULT", "").split(",")):
            name, _, num = item.partition(":")
            self.faults[name] = int(num) if num.isdigit() else errno.EIO
        pa = env.get("GMIA_LIVE_TEST_PAUSE_AT", "")
        self.pause_at, _, secs = pa.partition(":")
        try:
            self.pause_s = min(float(secs), 60.0) if self.pause_at else 0.0
        except ValueError:
            self.pause_s = 0.0

    def point(self, name: str) -> None:
        """测试注入点（只在测试模式）：GMIA_LIVE_TEST_PAUSE_AT=<点>:<秒> 停；GMIA_LIVE_TEST_KILL_AT=<点>[,…] 在这里
        SIGKILL 自己；GMIA_LIVE_TEST_FAULT=<点>:<errno>[,…] 在这里抛 OSError。生产模式下这些变量出现即 2。"""
        if self.pause_at == name and self.pause_s > 0:
            time.sleep(self.pause_s)
        if name in self.kill_at:
            os.kill(os.getpid(), signal.SIGKILL)
        if name in self.faults:
            raise OSError(self.faults[name], f"注入故障 {name}")


class Run:
    def __init__(self) -> None:
        self.run_id: str | None = None
        self.sd: Path | None = None
        self.info: dict = {}
        self.warn: list[str] = []
        self.after_intent = False


# ================================================================ 状态目录

def new_run_id(now: datetime) -> str:
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}-{os.urandom(3).hex()}"


def sd_of(ctx: Ctx, page: str) -> Path:
    return ctx.ls.state_dir_for(page, ctx.roots)


def ensure_state_dir(ctx: Ctx, page: str) -> Path:
    """首次创建：从 GMIA 状态根的上一级往下逐级建，每级 fsync 父目录，0700（§2.3、L-28）。之后只核对。"""
    sd = sd_of(ctx, page)
    top = Path(ctx.roots.gmia_state).parent
    try:
        ctx.roots.verify_path(sd)
    except Exception as e:  # noqa: BLE001
        raise RefuseError(f"状态目录路径不合格：{e}") from e
    ctx.fs.ensure_dir_chain(top, sd)
    for sub in ("runs", "backup", "handover", "archive", "resolve"):
        ctx.fs.ensure_dir_chain(sd, sd / sub)
    verify_state_dir(ctx, sd)
    if ctx.fs.read_or_none(sd / "records.jsonl") is None:
        fd = os.open(sd / "records.jsonl", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        os.fsync(fd)
        os.close(fd)
        ctx.fs.fsync_dir(sd)
    return sd


def verify_state_dir(ctx: Ctx, sd: Path) -> None:
    try:
        ctx.roots.verify_path(sd)
        for p in [sd] + [sd / s for s in ("runs", "backup", "handover", "archive", "resolve")]:
            st = os.lstat(p)
            if not _stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or (st.st_mode & 0o077):
                raise RefuseError(f"状态目录不合格（不是 0700 的本用户目录）：{p}")
    except FileNotFoundError as e:
        raise RefuseError(f"状态目录不完整：{e.filename}（先 --baseline-live）") from e
    except RefuseError:
        raise
    except Exception as e:  # noqa: BLE001 — OSError、RegistryError
        raise RefuseError(f"状态目录读不出：{e}") from e


def read_records(ctx: Ctx, sd: Path) -> list:
    b = ctx.fs.read_regular(sd / "records.jsonl", 256 << 20)
    if b and not b.endswith(b"\n"):
        raise PendingError("records.jsonl 尾部有残行（交给 --resolve-live）")
    out = []
    for i, ln in enumerate(b.split(b"\n")[:-1] if b else []):
        try:
            out.append(ctx.fs.loads(ln))
        except Exception as e:  # noqa: BLE001
            raise PendingError(f"records.jsonl 第 {i + 1} 行解析不了：{e}") from e
    return out


def _field(r: object, k: str) -> object:
    return r.get(k) if isinstance(r, dict) else None


def _is_ok_record(r: object) -> bool:
    res = _field(r, "result")
    return isinstance(res, str) and res in OK_RESULTS


def read_log(ctx: Ctx, p: Path) -> dict:
    return ctx.fs.loads(ctx.fs.read_regular(p, ctx.ls.LOG_READ_LIMIT))


def set_phase(ctx: Ctx, sd: Path, log: dict, phase: str) -> dict:
    log = dict(log, phase=phase, phase_at=ctx.fs.iso(ctx.fs.utc_now()))
    ctx.fs.atomic_write_json(sd / "runs" / f"{log['run_id']}.json", log)
    return log


def _best_effort_phase(ctx: Ctx, sd: Path, log: dict, phase: str) -> None:
    try:
        set_phase(ctx, sd, log, phase)
    except Exception:  # noqa: BLE001
        pass


def nonterminal_logs(ctx: Ctx, sd: Path, sub: str = "runs", done: frozenset = DONE_PHASES) -> list[Path]:
    return [sd / sub / n for n in ctx.ls.nonterminal_log_names(sd / sub, frozenset(done), unreadable="include")]


def c_pair(ctx: Ctx, page: str) -> tuple[bytes | None, bytes | None]:
    d = Path(ctx.roots.deploy)
    return ctx.fs.read_or_none(d / page, MAX_SRC * 4), ctx.fs.read_or_none(d / (page + ".gz"), MAX_SRC * 4)


def stop_exists(sd: Path) -> bool:
    """STOP 是否存在：不跟随链接（悬空链接也算存在，与 livestate 的 lstat 口径一致）；读不出 → 2（Codex r1 M9）。"""
    try:
        os.lstat(sd / "STOP")
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as e:
        raise RefuseError(f"STOP 读不出：{e}") from e


def gz_equals(gz: bytes | None, body: bytes | None) -> bool:
    """分块解压 .gz 与正文比较，解压长度一超过正文就停（Codex r1 D4：不整块解压，防解压炸弹）。"""
    if gz is None or body is None:
        return False
    import io
    pos = 0
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(gz), mode="rb") as g:
            while True:
                chunk = g.read(1 << 20)
                if not chunk:
                    break
                if pos + len(chunk) > len(body) or body[pos:pos + len(chunk)] != chunk:
                    return False
                pos += len(chunk)
    except Exception:  # noqa: BLE001
        return False
    return pos == len(body)


def pair_matches(ctx: Ctx, body: bytes | None, gz: bytes | None, html_sha: str | None, gz_sha: str | None) -> bool:
    if html_sha is None and gz_sha is None:
        return body is None and gz is None
    if body is None or gz is None:
        return False
    if ctx.fs.sha256_bytes(body) != html_sha or ctx.fs.sha256_bytes(gz) != gz_sha:
        return False
    return gz_equals(gz, body)


def try_stop(ctx: Ctx, sd: Path, why: str) -> bool:
    try:
        ctx.point("stop_write")
        ctx.fs.atomic_write(sd / "STOP", (why + "\n").encode("utf-8"))
        return True
    except OSError:
        return False


def write_exit(ctx: Ctx | None, sd: Path | None, run_id: str | None, rc: int) -> None:
    """每次运行结束原子写 runs/<RUN>.exit（L-P1a-1）；写不成只打 WARN，不改退出码。"""
    if ctx is None or sd is None or run_id is None:
        return
    try:
        ctx.fs.atomic_write(sd / "runs" / f"{run_id}.exit",
                            ctx.fs.dumps({"run_id": run_id, "rc": rc, "ts_utc": ctx.fs.iso(ctx.fs.utc_now())}))
    except OSError as e:
        print(f"WARN: 退出证据 {run_id}.exit 没写成：{e}", file=sys.stderr)


def holder_path(ctx: Ctx) -> Path:
    return Path(ctx.roots.gmia_lock).parent / "lock.holder"


def write_holder(ctx: Ctx, run_id: str, cmd: str) -> None:
    """拿到 GMIA 锁后写 holder 记录（格式同 livepub.write_holder）。写不成 → 5（C 没动）。"""
    try:
        ctx.fs.atomic_write_json(holder_path(ctx), {
            "run_id": run_id, "pid": os.getpid(), "pid_start": ctx.fs.pid_start(os.getpid()),
            "started_utc": ctx.fs.iso(ctx.fs.utc_now()), "cmd": cmd})
    except OSError as e:
        raise NotWrittenError(f"holder 记录写不成：{e}") from e


def _tmp_names(ctx: Ctx, page: str, run_id: str) -> tuple[Path, Path]:
    d = Path(ctx.roots.deploy)
    return d / f".{page}.gmia-{run_id}.tmp", d / f".{page}.gz.gmia-{run_id}.tmp"


def orphan_intents(sd: Path) -> list[tuple[str, Path]]:
    out = []
    for n in sorted(os.listdir(sd / "runs")):
        if n.startswith(".") and n.endswith(".tmp"):
            oid = n[1:-len(".tmp")]
            if RUN_RE.fullmatch(oid) and not os.path.lexists(sd / "runs" / f"{oid}.json"):
                out.append((oid, sd / "runs" / n))
    return out


def clear_orphan_intents(ctx: Ctx, sd: Path, page: str, run: Run, why: str) -> list[str]:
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
        ctx.fs.fsync_dir(Path(ctx.roots.deploy))
        ctx.fs.fsync_dir(sd / "runs")
        msg = f"已结案孤立的意图临时件 {gone}（rename 前被打断；{why}）"
        print(f"WARN: {msg}", file=sys.stderr)
        run.warn.append(msg)
    return gone


def early_state_dir(ctx: Ctx, run: Run, page: str) -> None:
    """拿锁之前就定下 run.sd（状态目录与 runs/ 已存在且路径核对通过时），让锁超时、闸门拒绝也能写 .exit。不建目录。"""
    try:
        sd = sd_of(ctx, page)
        ctx.roots.verify_path(sd)
        ctx.roots.verify_path(sd / "runs")
        if not os.path.islink(sd) and not os.path.islink(sd / "runs") and (sd / "runs").is_dir():
            run.sd = sd
    except Exception:  # noqa: BLE001
        pass


def take_lock(ctx: Ctx, wait_s: float) -> int:
    """GMIA 锁：LOCK_EX|LOCK_NB 轮询（fsutil.flock_wait），到点 → 5。不用阻塞 flock＋alarm。"""
    lk = Path(ctx.roots.gmia_lock)
    try:
        ctx.roots.verify_path(lk)
        ctx.fs.ensure_dir_chain(Path(ctx.roots.gmia_state).parent, lk.parent)
        fd = ctx.fs.open_lock(lk)
    except Exception as e:  # noqa: BLE001 — OSError、RegistryError
        raise NotWrittenError(f"GMIA 锁打不开：{e}") from e
    ctx.point("lock_wait")
    if not ctx.fs.flock_wait(fd, wait_s):
        os.close(fd)
        raise NotWrittenError(f"等 GMIA 锁 {wait_s:.0f} 秒仍未拿到（另一个 GMIA 写入在进行）")
    return fd


def _check_target(ctx: Ctx, page: str) -> None:
    if page not in GMIA_PAGES:
        raise RefuseError(f"{page!r} 不是 GMIA 实时页")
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


def c_modes_ok(ctx: Ctx, page: str) -> bool:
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


# ================================================================ 记录

def check_note(note: str | None) -> None:
    """note 只允许「source dirty: <文件清单>」「source sha unavailable」两种，以「; 」连接（P1c 补丁 4）。"""
    if note is None:
        return
    if not isinstance(note, str) or not note:
        raise ValueError(f"note 不合格：{note!r}")
    for part in note.split("; "):
        if part == NOTE_SHA_UNAVAILABLE:
            continue
        if part.startswith("source dirty: "):
            files = part[len("source dirty: "):].split(",")
            if files and files == sorted(files) and len(set(files)) == len(files) \
                    and all(f in SOURCE_FILES for f in files):
                continue
        raise ValueError(f"note 不合格：{note!r}")


def make_record(ctx: Ctx, *, run_id: str | None, resolve_id: str | None, page: str, reg_commit: str,
                source_sha: str | None, body: bytes | None, gz: bytes | None, backup_dir: str | None, result: str,
                archive_res: dict | None, now: datetime, with_source: bool, note: str | None = None) -> dict:
    rec = {"v": 1, "run_id": run_id, "resolve_id": resolve_id, "ts_utc": ctx.fs.iso(now),
           "ts_bjt": now.astimezone(BJT).strftime("%Y-%m-%dT%H:%M:%S+08:00"), "page": page, "owner": OWNER,
           "tool_release": ctx.release, "registry_commit": reg_commit,
           "source_repo": OWNER if with_source else None, "source_sha": source_sha if with_source else None,
           "input_digest": None if body is None else ctx.fs.sha256_bytes(body),
           "html_sha256": None if body is None else ctx.fs.sha256_bytes(body),
           "gz_sha256": None if gz is None else ctx.fs.sha256_bytes(gz),
           "bytes": None if body is None else len(body), "backup_dir": backup_dir, "result": result,
           "archive": archive_res}
    if note is not None:
        check_note(note)
        rec["note"] = note
    return rec


def append_record(ctx: Ctx, sd: Path, rec: dict) -> None:
    """追加一行，fsync，重读末尾确认这一行可解析且字段一致；任何一步失败抛 OSError。"""
    line = ctx.fs.dumps_line(rec)
    ctx.point("record_append")
    fd = os.open(sd / "records.jsonl", os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        view = memoryview(line)
        if "record_short" in ctx.faults:          # 测试：只写出半行再报错（模拟短写）
            os.write(fd, view[: len(line) // 2])
            raise OSError(ctx.faults["record_short"], "注入故障 record_short")
        while view:
            k = os.write(fd, view)
            view = view[k:]
        ctx.point("record_fsync")
        os.fsync(fd)
    finally:
        os.close(fd)
    b = ctx.fs.read_regular(sd / "records.jsonl", 256 << 20)
    if not b.endswith(line) or ctx.fs.loads(b.rstrip(b"\n").rsplit(b"\n", 1)[-1]) != rec:
        raise OSError("记录重读不符")


def _open_records_rw(sd: Path) -> tuple[int, bytes]:
    """以 O_RDWR|O_NOFOLLOW 打开 records.jsonl，fstat 须是普通文件，经同一 fd 读全文。返回 (fd, 全文)；调用方关 fd。"""
    fd = os.open(sd / "records.jsonl", os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not _stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "records.jsonl 不是普通文件")
        chunks, pos = [], 0
        while True:
            c = os.pread(fd, 1 << 20, pos)
            if not c:
                break
            chunks.append(c)
            pos += len(c)
            if pos > 256 << 20:
                raise OSError(errno.EFBIG, "records.jsonl 过大")
        return fd, b"".join(chunks)
    except BaseException:
        os.close(fd)
        raise


def cut_records(ctx: Ctx, sd: Path, off: int, prefix_sha: str, tail: bytes) -> None:
    """Codex r4 MAJOR 2：在同一个已校验的普通文件 fd 上核「前 off 字节的 sha256＝prefix_sha、其后恰是 tail」→ ftruncate →
    fsync（注入点 records_cut_fsync 在 fsync 之前）。核不过 → PendingError（不截）；IO 失败抛 OSError（调用方按 6）。"""
    fd, whole = _open_records_rw(sd)
    try:
        if ctx.fs.sha256_bytes(whole[:off]) != prefix_sha or whole[off:] != tail:
            raise PendingError("截尾前在同一 fd 上重核：记录文件与意图里保全的前缀/尾部不符：不截，保留现场")
        os.ftruncate(fd, off)
        ctx.point("records_cut_fsync")
        os.fsync(fd)
    finally:
        os.close(fd)


def append_resumable(ctx: Ctx, sd: Path, rec: dict, st: Mapping, save: Callable[[dict], None]) -> str:
    """可续跑的追加（Codex r3 M2/M4，r4 MAJOR 2）。全程在同一个已校验的普通文件 fd 上做。
    第一次：尾部须完好（否则来源不明 → 6），先经 save() 落盘「起始偏移、此前前缀 sha256、预期行 sha256」，再写。
    写的过程中本进程报错（短写等）→ 当场在同一 fd 上截回起点并 fsync（这段字节确属本进程），再报 7；截回失败 → 6。
    续跑（st 里已有起点）：前缀摘要、预期行摘要须一致；起点之后恰是预期行 → 已写成；为空 → 追加；
    **其他任何字节（含预期行的前缀）→ 6，不截**：起点落盘后进程可能一个字节都没写就死了，证明不了这段属于本次。
    返回 "appended" 或 "present"。"""
    line = ctx.fs.dumps_line(rec)
    fd, whole = _open_records_rw(sd)
    try:
        if "append_offset" not in st:
            if _tail_cut(ctx, whole) != len(whole):
                raise PendingError("记录尾部有来源不明的字节（本次还没开始追加，无法证明属于本次）：不截，保留现场")
            off = len(whole)
            save({"append_offset": off, "append_prefix_sha256": ctx.fs.sha256_bytes(whole),
                  "append_line_sha256": ctx.fs.sha256_bytes(line)})
        else:
            off = st.get("append_offset")
            if not isinstance(off, int) or isinstance(off, bool) or not 0 <= off <= len(whole) \
                    or ctx.fs.sha256_bytes(whole[:off]) != st.get("append_prefix_sha256"):
                raise PendingError("记录文件在本次追加起点之前的内容变了：停，保留现场")
            if st.get("append_line_sha256") != ctx.fs.sha256_bytes(line):
                raise PendingError("预期记录行与落盘的追加意图不符：停，保留现场")
            rest = whole[off:]
            if rest == line:
                os.fsync(fd)
                return "present"
            if rest:
                raise PendingError("记录文件在本次追加起点之后有字节，但不是完整的预期行（来源无法证明）：不截，保留现场")
        ctx.point("record_append")
        try:
            view = memoryview(line)
            pos = off
            if "record_short" in ctx.faults:          # 测试：只写出半行再报错（模拟短写）
                k = os.pwrite(fd, view[: len(line) // 2], pos)
                raise OSError(ctx.faults["record_short"], f"注入故障 record_short（已写 {k} 字节）")
            while view:
                k = os.pwrite(fd, view, pos)
                view, pos = view[k:], pos + k
            ctx.point("record_fsync")
            os.fsync(fd)
        except OSError as e:
            try:
                os.ftruncate(fd, off)                  # 本进程刚写的：同一 fd 截回起点
                ctx.point("records_cut_fsync")
                os.fsync(fd)
            except OSError as e2:
                raise PendingError(f"记录没写成，截回起点也失败（{e2}）：保留现场") from e
            raise RecordError(f"记录没写成（已截回起点）：{e}") from e
    finally:
        os.close(fd)
    try:
        b = ctx.fs.read_regular(sd / "records.jsonl", 256 << 20)
        if b[off:] != line or ctx.fs.loads(line) != rec:
            raise OSError("记录重读不符")
    except Exception as e:  # noqa: BLE001
        raise RecordError(f"记录写后重读不符：{e}") from e
    return "appended"


# ================================================================ 第 4 步：自动结案（§2.5）

def try_auto_close(ctx: Ctx, sd: Path, page: str, p: Path) -> bool:
    try:
        log = read_log(ctx, p)
    except Exception:  # noqa: BLE001
        return False
    if not isinstance(log, dict) or log.get("phase") != "record_ok" or p.name != f"{log.get('run_id')}.json":
        return False
    if stop_exists(sd) or nonterminal_logs(ctx, sd, "resolve", frozenset({"done"})):
        return False
    try:
        recs = read_records(ctx, sd)
    except PendingError:
        return False
    mine = [r for r in recs if _field(r, "run_id") == log["run_id"]]
    if len(mine) != 1:
        return False
    r = mine[0]
    new = log.get("new") if isinstance(log.get("new"), dict) else {}
    hx = re.compile(r"^[0-9a-f]{64}$")
    # Codex r1 M9：本页合格的 done 记录，两摘要都是合法非空值，登记提交是 40 位 SHA，C 读回成对等于新版
    if ctx.ls.record_line_problem(r, page) or log.get("page") != page \
            or not all(isinstance(v, str) and hx.fullmatch(v) for v in (new.get("html"), new.get("gz"))) \
            or not (isinstance(log.get("registry_commit"), str) and SHA_RE.fullmatch(log["registry_commit"])):
        return False
    if (r.get("result"), r.get("html_sha256"), r.get("gz_sha256"), r.get("registry_commit")) != \
            ("done", new.get("html"), new.get("gz"), log.get("registry_commit")):
        return False
    body, gz = c_pair(ctx, page)
    if body is None or gz is None or not pair_matches(ctx, body, gz, new.get("html"), new.get("gz")):
        return False
    try:                       # 结案前重新 fsync 记录文件与 runs/（L-34）
        ctx.point("autoclose_fsync")
        fd = os.open(sd / "records.jsonl", os.O_RDONLY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        ctx.fs.fsync_dir(sd / "runs")
        set_phase(ctx, sd, log, "done")
    except OSError:
        return False
    return True


# ================================================================ publish（§2.4 的 15 步）

def _space_ok(path: Path, need: int) -> bool:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize >= need and st.f_favail >= MIN_INODES


def _rmtree_quiet(p: Path) -> None:
    import shutil
    shutil.rmtree(p, ignore_errors=True)


def make_backup(ctx: Ctx, sd: Path, run_id: str, page: str, body: bytes | None, gz: bytes | None) -> Path:
    bdir = sd / "backup" / run_id
    try:
        ctx.point("backup")
        os.mkdir(bdir, 0o700)
        sums = []
        for name, b in ((page, body), (page + ".gz", gz)):
            if b is None:
                sums.append(f"absent  {name}")
            else:
                ctx.fs.write_new_file(bdir / name, b)
                if ctx.fs.read_regular(bdir / name, len(b) + 1) != b:
                    raise OSError(f"{bdir / name} 重读不符")
                sums.append(f"{ctx.fs.sha256_bytes(b)}  {name}")
        data = ("\n".join(sums) + "\n").encode("ascii")
        ctx.fs.write_new_file(bdir / "SHA256SUMS", data)
        ctx.point("backup_fsync")
        ctx.fs.fsync_dir(bdir)
        ctx.fs.fsync_dir(sd / "backup")
        if ctx.fs.read_regular(bdir / "SHA256SUMS") != data:
            raise OSError("SHA256SUMS 重读不符")
        return bdir
    except OSError as e:
        _rmtree_quiet(bdir)
        raise NotWrittenError(f"备份失败：{e}") from e


def read_backup(ctx: Ctx, bdir: Path, page: str) -> tuple[bytes | None, bytes | None, str]:
    sums_b = ctx.fs.read_regular(bdir / "SHA256SUMS")
    want = {}
    for ln in sums_b.decode("ascii").splitlines():
        h, _, n = ln.partition("  ")
        want[n] = h
    out = []
    for name in (page, page + ".gz"):
        if want.get(name) == "absent":
            out.append(None)
            continue
        b = ctx.fs.read_regular(bdir / name, MAX_SRC * 4)
        if ctx.fs.sha256_bytes(b) != want.get(name):
            raise OSError(f"备份 {bdir.name}/{name} 与 SHA256SUMS 不符")
        out.append(b)
    return out[0], out[1], ctx.fs.sha256_bytes(sums_b)


def write_c_temps(ctx: Ctx, page: str, run_id: str, body: bytes, gz: bytes) -> tuple[Path, Path]:
    tb, tg = _tmp_names(ctx, page, run_id)
    try:
        ctx.point("c_temps")
        for p, b in ((tb, body), (tg, gz)):
            ctx.fs.write_new_file(p, b, LIVE_MODE, exact_mode=True)
        ctx.fs.fsync_dir(Path(ctx.roots.deploy))
        for p, b in ((tb, body), (tg, gz)):
            if ctx.fs.read_regular(p, len(b) + 1) != b:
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
        ctx.point("restore")
        for name, b in ((page + ".gz", gz), (page, body)):
            tgt = d / name
            if b is None:
                try:
                    os.unlink(tgt)
                except FileNotFoundError:
                    pass
            else:
                tmp = d / f".{name}.gmia-{run_id}.restore"
                try:
                    os.unlink(tmp)
                except FileNotFoundError:
                    pass
                ctx.fs.write_new_file(tmp, b, LIVE_MODE, exact_mode=True)
                os.replace(tmp, tgt)
            ctx.fs.fsync_dir(d)
        nb, ng = c_pair(ctx, page)
        return nb == body and ng == gz and c_modes_ok(ctx, page)
    except Exception:  # noqa: BLE001 — 恢复里任何异常都只是「恢复失败」
        return False


def cleanup_backups(sd: Path, keep: int = KEEP_BACKUPS) -> None:
    ds = sorted(p for p in (sd / "backup").iterdir() if p.is_dir())
    for p in ds[:-keep] if keep else ds:
        _rmtree_quiet(p)


def publish(ctx: Ctx, run: Run, *, page: str, body: bytes, source_sha: str | None, note: str | None,
            wait_s: float) -> int:
    # 1 身份与参数（模式、自检已在 live_gate.mode_from_env/load 做完）
    _check_target(ctx, page)
    if not isinstance(body, (bytes, bytearray)) or len(body) > MAX_SRC:
        raise RefuseError(f"正文须为 ≤{MAX_SRC} 字节的 bytes")
    body = bytes(body)
    if source_sha is not None and not SHA_RE.fullmatch(source_sha):
        raise RefuseError("source_sha 须为 40 位小写 SHA 或 None")
    try:
        check_note(note)
    except ValueError as e:
        raise RefuseError(str(e)) from e
    gz = gzip.compress(body, compresslevel=9, mtime=0)
    now = ctx.fs.utc_now()
    run.run_id = rid = new_run_id(now)
    early_state_dir(ctx, run, page)
    # 2 拿 GMIA 锁
    fd = take_lock(ctx, wait_s)
    try:
        write_holder(ctx, rid, f"publish {page}")
        ctx.point("after_lock")
        # 3、4：C 写入闸门＋状态（同一次持锁内，与第 10～12 步一起）
        reg = live_gate.gate(ctx.L, page)
        sd = sd_of(ctx, page)
        verify_state_dir(ctx, sd)
        run.sd = sd
        if (sd / "runs" / f"{rid}.json").exists():
            raise NotWrittenError(f"运行 ID {rid} 已存在")
        try:
            if stop_exists(sd):
                raise PendingError("有 STOP（交给 --resolve-live）")
            orphans: list[Path] = []
            for p in nonterminal_logs(ctx, sd):
                if p.name.startswith("."):
                    oid = p.name[1:-len(".tmp")]
                    if RUN_RE.fullmatch(oid) and not os.path.lexists(sd / "runs" / f"{oid}.json"):
                        orphans.append(p)
                        continue
                    raise PendingError(f"临时件 {p.name} 无法判定（交给 --resolve-live）")
                if not try_auto_close(ctx, sd, page, p):
                    raise PendingError(f"有非终态运行日志 {p.name}（交给 --resolve-live）")
            res = nonterminal_logs(ctx, sd, "resolve", frozenset({"done"}))
            if res:
                raise PendingError(f"有未完成的处置 {[p.name for p in res]}")
            recs = read_records(ctx, sd)
        except OSError as e:
            raise RefuseError(f"状态目录读不出：{e}") from e
        if not recs:
            raise RefuseError("本页还没有任何记录：先 --baseline-live（L-25）")
        why = ctx.ls.record_line_problem(recs[-1], page)
        if why:
            try_stop(ctx, sd, f"{rid}: {why}")
            raise PendingError(f"{why}（已尽量写 STOP，交给 --resolve-live --mismatch）")
        last = recs[-1]
        # 5 C 现状
        old_b, old_g = c_pair(ctx, page)
        want = (None, None) if last["result"] == "absent" else (last.get("html_sha256"), last.get("gz_sha256"))
        if orphans and pair_matches(ctx, old_b, old_g, *want):
            try:
                clear_orphan_intents(ctx, sd, page, run, "C＝最近记录")
            except OSError as e:
                raise NotWrittenError(f"孤立的意图临时件删不掉：{e}") from e
        if not pair_matches(ctx, old_b, old_g, *want):
            try_stop(ctx, sd, f"{rid}: C 与最近记录（{last.get('run_id') or last.get('resolve_id')}）不符")
            raise PendingError("C 与最近记录不符（已尽量写 STOP，交给 --resolve-live --mismatch）")
        # 6 空间
        need = 2 * GIB + 4 * len(body)
        ctx.point("space")
        if not (_space_ok(Path(ctx.roots.deploy), need) and _space_ok(sd, need)):
            raise NotWrittenError(f"空间或 inode 不足（要 {need} 字节、{MIN_INODES} inode）")
        # 7 成对备份；8 临时件
        bdir = make_backup(ctx, sd, rid, page, old_b, old_g)
        tb, tg = write_c_temps(ctx, page, rid, body, gz)
        # 9 意图日志
        log = {"v": 1, "run_id": rid, "page": page, "phase": "intent", "phase_at": ctx.fs.iso(now),
               "started_utc": ctx.fs.iso(now), "registry_commit": reg.commit, "source_repo": OWNER,
               "source_sha": source_sha, "tool_release": ctx.release, "backup_dir": str(bdir),
               "old": {"html": want[0], "gz": want[1]},
               "new": {"html": ctx.fs.sha256_bytes(body), "gz": ctx.fs.sha256_bytes(gz)},
               "tmp": [str(tb), str(tg)]}
        tmp_log = sd / "runs" / f".{rid}.tmp"
        final_log = sd / "runs" / f"{rid}.json"
        try:
            ctx.point("intent_write")
            ctx.fs.write_new_file(tmp_log, ctx.fs.dumps(log))
        except OSError as e:
            for p in (tmp_log, tb, tg):
                try:
                    os.unlink(p)
                except OSError:
                    pass
            raise NotWrittenError(f"意图日志没写成：{e}") from e
        ctx.point("before_intent_rename")
        run.after_intent = True          # rename 调用之前就进入「不确定」；两项证明都成立才降回 5
        try:
            ctx.point("intent_rename")
            os.replace(tmp_log, final_log)
            ctx.point("after_intent_rename")
            ctx.fs.fsync_dir(sd / "runs")
            if read_log(ctx, final_log) != log:
                raise OSError("意图日志重读不符")
        except Exception as e:  # noqa: BLE001
            try:
                ctx.point("intent_lstat")
                os.lstat(final_log)
                exists = True
            except FileNotFoundError:
                exists = False
            except OSError:
                exists = True
            try:
                nb, ng = c_pair(ctx, page)
                c_same = pair_matches(ctx, nb, ng, *want)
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
        try:
            ctx.point("gz_replace")
            os.replace(tg, d / (page + ".gz"))
            ctx.fs.fsync_dir(d)
            ctx.point("after_gz_replace")
            _best_effort_phase(ctx, sd, log, "gz_replaced")
            ctx.point("html_replace")
            os.replace(tb, d / page)
            ctx.fs.fsync_dir(d)
            ctx.point("after_html_replace")
            _best_effort_phase(ctx, sd, log, "html_replaced")
            ctx.point("readback")
            nb, ng = c_pair(ctx, page)
            if not pair_matches(ctx, nb, ng, log["new"]["html"], log["new"]["gz"]):
                raise OSError("读回不符")
            if not c_modes_ok(ctx, page):
                raise OSError(f"读回权限不是 {LIVE_MODE:o}")
        except Exception as e:  # noqa: BLE001
            failed = e
        if failed is not None:
            ok = restore_same_run(ctx, page, rid, old_b, old_g)
            _best_effort_phase(ctx, sd, log, "restored_same_run" if ok else "restore_failed")
            try_stop(ctx, sd, f"{rid}: 换入或读回失败（{failed}），同次恢复{'成功' if ok else '失败'}")
            raise PendingError(f"换入或读回失败，同次恢复{'成功' if ok else '失败'}（日志保持非终态，交给 --resolve-live）")
        # 13 归档（结果记下，不影响退出码）
        try:
            ctx.point("archive")
            arch = ctx.arch.archive_page(sd, run_id=rid, resolve_id=None, ts_utc=now, gz_bytes=gz)
            arch["prune"] = ctx.arch.prune_page(sd, today_bjt=ctx.fs.utc_now().astimezone(BJT).strftime("%Y-%m-%d"))
        except Exception as e:  # noqa: BLE001
            arch = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        # 14 记录
        rec = make_record(ctx, run_id=rid, resolve_id=None, page=page, reg_commit=reg.commit, source_sha=source_sha,
                          body=body, gz=gz, backup_dir=str(bdir), result="done", archive_res=arch, now=now,
                          with_source=True, note=note)
        ctx.point("before_record")
        try:
            append_record(ctx, sd, rec)
        except Exception as e:  # noqa: BLE001
            _best_effort_phase(ctx, sd, log, "record_failed")
            raise RecordError(f"页面已发布，记录没写成：{e}") from e
        ctx.point("after_record")
        try:
            ctx.point("record_ok")
            set_phase(ctx, sd, log, "record_ok")
        except Exception as e:  # noqa: BLE001
            _best_effort_phase(ctx, sd, log, "record_failed")
            raise RecordError(f"记录已写，record_ok 没写成：{e}") from e
        ctx.point("before_done")
        run.info = {"html_sha256": rec["html_sha256"], "gz_sha256": rec["gz_sha256"]}
        # 15 终态与清理
        try:
            ctx.point("done_phase")
            set_phase(ctx, sd, dict(log, phase="record_ok"), "done")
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


# ================================================================ baseline（§2.7、§5.2）

def save_baseline_bytes(ctx: Ctx, sd: Path, rid: str, page: str, body: bytes | None, gz: bytes | None) -> str:
    hd = sd / "handover" / rid
    try:
        ctx.point("baseline_bytes")
        ctx.fs.ensure_dir_chain(sd, hd / "C")
        lines = []
        for name, b in ((page, body), (page + ".gz", gz)):
            if b is None:
                lines.append(f"absent  C/{name}")
                continue
            ctx.fs.write_new_file(hd / "C" / name, b)
            if ctx.fs.read_regular(hd / "C" / name, len(b) + 1) != b:
                raise OSError(f"C/{name} 重读不符")
            lines.append(f"{ctx.fs.sha256_bytes(b)}  C/{name}")
        data = ("\n".join(lines) + "\n").encode("ascii")
        ctx.fs.write_new_file(hd / "SHA256SUMS", data)
        for dd in (hd / "C", hd, hd.parent):
            ctx.fs.fsync_dir(dd)
        if ctx.fs.read_regular(hd / "SHA256SUMS", len(data) + 1) != data:
            raise OSError("SHA256SUMS 重读不符")
    except OSError as e:
        raise NotWrittenError(f"底稿字节没存成（{hd}）：{e}") from e
    return str(hd)


BASELINE_INTENT = "baseline-intent.json"


def _never_initialised(sd: Path, present: list[str], intent: dict | None = None) -> bool:
    """状态目录是否「从未有过本页的任何历史」：只允许 preserve 建的 handover/rollback-*、以及首次初始化中断留下的
    空子目录和空 records.jsonl。有底稿目录、备份、归档、运行/处置日志、非空记录 → False（证据可能被删，交给人工）。
    Codex r3 M4：有本页的底稿意图（intent）时，另外只认它自己的 handover/<运行ID> 与它的意图文件；records.jsonl
    非空只在意图落盘的追加起点是 0 时认（偏移之后的字节是不是本次的，由 append_resumable 逐字节核）。"""
    allowed = {"handover", "runs", "backup", "archive", "resolve", "records.jsonl"}
    own = intent.get("run_id") if intent else None
    if own:
        allowed.add(BASELINE_INTENT)
    # Codex r4 MAJOR 3：底稿意图原子写的临时件（换入前中断留下的 .baseline-intent.json.tmp.<pid>）不算历史
    present = [n for n in present if not re.fullmatch(re.escape(f".{BASELINE_INTENT}.tmp.") + r"[0-9]+", n)]
    if not set(present) <= allowed:
        return False
    try:
        for sub in ("runs", "backup", "archive", "resolve"):
            names = os.listdir(sd / sub) if sub in present else []
            if sub == "runs":           # r3 M4：每次运行（含被拒的底稿尝试）都写 runs/<运行ID>.exit，它不是状态历史
                names = [n for n in names if not (RUN_RE.fullmatch(n[:-5]) and n.endswith(".exit"))]
            if names:
                return False
        if "handover" in present and any(not re.fullmatch(r"rollback-[0-9]{8}T[0-9]{6}Z", n) and n != own
                                         for n in os.listdir(sd / "handover")):
            return False
        if "records.jsonl" in present and os.lstat(sd / "records.jsonl").st_size \
                and not (own and intent.get("append_offset") == 0):
            return False
    except OSError:
        return False
    return True


def _trust_anchor(ctx: Ctx) -> Path:
    """读保全清单的起点（同 docs-site a-status `_trust_anchor`，fix/live-pages-rollback-tr 0b52a403）：测试根＝roots.outer
    或 roots.root；生产根＝生产用户家目录（其下 .local/state/gmia-publish/… 每一级都不跟随链接）。"""
    r = ctx.roots
    if r.test:
        return Path(r.outer if r.outer is not None else r.root)
    return ctx.ls._prod_home()


def _read_nofollow(anchor: Path, parts: tuple[str, ...], limit: int = 1 << 20) -> bytes:
    """Codex r3 M1：从可信根 anchor 起，每一级以 O_DIRECTORY|O_NOFOLLOW 持目录描述符往下开，末级 O_NOFOLLOW 读且须是
    普通文件（照 a-status `_read_nofollow`）。任何一级是链接、不是目录、是 . / .. 或读不出 → OSError。"""
    if not parts or any(x in ("", ".", "..") or "/" in x for x in parts):
        raise OSError(f"路径分段不合法：{parts}")
    dflags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fds: list[int] = []
    try:
        fds.append(os.open(anchor, dflags))
        for part in parts[:-1]:
            fds.append(os.open(part, dflags, dir_fd=fds[-1]))
        fds.append(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fds[-1]))
        if not _stat.S_ISREG(os.fstat(fds[-1]).st_mode):
            raise OSError(f"{parts[-1]} 不是普通文件")
        chunks, n = [], 0
        while True:
            b = os.read(fds[-1], 1 << 16)
            if not b:
                break
            n += len(b)
            if n > limit:
                raise OSError(f"{parts[-1]} 超过 {limit} 字节")
            chunks.append(b)
        return b"".join(chunks)
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _read_preserved_sums(ctx: Ctx, sums: Path) -> bytes:
    anchor = _trust_anchor(ctx)
    try:
        rel = Path(sums).relative_to(anchor)
    except ValueError:
        raise OSError(f"{sums} 不在可信根 {anchor} 之下") from None
    return _read_nofollow(anchor, rel.parts)


def _check_c_equals_preserved(ctx: Ctx, t: dict, page: str, sd: Path, body: bytes | None, gz: bytes | None) -> None:
    """回退票下补底稿的前提：C 两件＝本票 preserved[页] 清单里的 C/<页>、C/<页>.gz（清单文件 sha256＝票里记的，
    目录在本页状态目录 handover/rollback-* 下）。不成立 → 2。"""
    pr = (t.get("preserved") or {}).get(page)
    if not isinstance(pr, dict) or not isinstance(pr.get("dir"), str):
        raise RefuseError(f"回退票 {t['tid']} 没有 {page} 的保全记录")
    d = Path(pr["dir"])
    if d.parent != sd / "handover" or not re.fullmatch(r"rollback-[0-9]{8}T[0-9]{6}Z", d.name):
        raise RefuseError(f"保全目录 {d} 不在本页状态目录 handover/rollback-<UTC> 下")
    try:
        ctx.roots.verify_path(d / "SHA256SUMS")         # 测试根：路径上不得有链接（生产根为空操作）
        data = _read_preserved_sums(ctx, d / "SHA256SUMS")
    except Exception as e:  # noqa: BLE001 — OSError、RegistryError
        raise RefuseError(f"保全清单读不出：{e}") from e
    if ctx.fs.sha256_bytes(data) != pr.get("sha256sums"):
        raise RefuseError("保全清单 sha256 与票里记的不符")
    want: dict[str, str] = {}
    for ln in data.decode("ascii", "replace").splitlines():
        h, _, n = ln.partition("  ")
        if n in want:
            raise RefuseError(f"保全清单里 {n} 出现不止一次")
        want[n] = h
    for name, b in ((page, body), (page + ".gz", gz)):
        got = "absent" if b is None else ctx.fs.sha256_bytes(b)
        if want.get(f"C/{name}") != got:
            raise RefuseError(f"C/{name} 与本票保全不一致：先按获批清单处置，不能补底稿")


def _baseline_manifest(ctx: Ctx, page: str, body: bytes | None, gz: bytes | None) -> bytes:
    lines = []
    for name, b in ((page, body), (page + ".gz", gz)):
        lines.append(f"absent  C/{name}" if b is None else f"{ctx.fs.sha256_bytes(b)}  C/{name}")
    return ("\n".join(lines) + "\n").encode("ascii")


def _baseline_bytes_ok(ctx: Ctx, hd: Path, page: str, body: bytes | None, gz: bytes | None) -> bool:
    """底稿目录 hd 是否已完整且恰是这对字节（清单与每个文件都核）。"""
    try:
        if ctx.fs.read_regular(hd / "SHA256SUMS", 1 << 16) != _baseline_manifest(ctx, page, body, gz):
            return False
        for name, b in ((page, body), (page + ".gz", gz)):
            if b is None:
                if os.path.lexists(hd / "C" / name):
                    return False
            elif ctx.fs.read_regular(hd / "C" / name, len(b) + 1) != b:
                return False
        return True
    except OSError:
        return False


def _c_digest(ctx: Ctx, body: bytes | None, gz: bytes | None) -> dict:
    return {"html": None if body is None else ctx.fs.sha256_bytes(body),
            "gz": None if gz is None else ctx.fs.sha256_bytes(gz)}


def _read_baseline_intent(ctx: Ctx, sd: Path, present: list[str]) -> dict | None:
    if BASELINE_INTENT not in present:
        return None
    try:
        obj = ctx.fs.loads(ctx.fs.read_regular(sd / BASELINE_INTENT, 1 << 20))
    except Exception as e:  # noqa: BLE001
        raise PendingError(f"底稿意图 {BASELINE_INTENT} 读不出（{e}）：保留现场，人工处理") from e
    if not isinstance(obj, dict) or not RUN_RE.fullmatch(str(obj.get("run_id"))):
        raise PendingError(f"底稿意图 {BASELINE_INTENT} 不合格：保留现场，人工处理")
    return obj


def _write_baseline_intent(ctx: Ctx, sd: Path, obj: dict) -> None:
    ctx.point("baseline_intent")
    ctx.fs.atomic_write_json(sd / BASELINE_INTENT, obj)


def _finish_baseline(ctx: Ctx, run: Run, sd: Path, page: str, intent: dict, body: bytes | None,
                     gz: bytes | None) -> int:
    """底稿意图已落盘之后的步骤（首次与续跑同一段）：底稿字节（已完整且相同就不重写；本运行 ID 自己的残缺目录先删）
    → 可续跑追加记录 → 删意图。"""
    rid, rec = intent["run_id"], intent["record"]
    hd = sd / "handover" / rid
    if not _baseline_bytes_ok(ctx, hd, page, body, gz):
        try:
            st = os.lstat(hd)
        except FileNotFoundError:
            st = None
        except OSError as e:
            raise PendingError(f"底稿目录 {hd} 读不出：{e}") from e
        if st is not None:
            if not _stat.S_ISDIR(st.st_mode):
                raise PendingError(f"底稿目录 {hd} 不是目录：保留现场")
            import shutil
            shutil.rmtree(hd)                              # 只删本意图自己的运行 ID 目录（残缺）
            ctx.fs.fsync_dir(hd.parent)
        save_baseline_bytes(ctx, sd, rid, page, body, gz)
    ctx.point("baseline_after_bytes")
    append_resumable(ctx, sd, rec, intent, lambda f: _write_baseline_intent(ctx, sd, dict(intent, **f)))
    try:
        os.unlink(sd / BASELINE_INTENT)
        ctx.fs.fsync_dir(sd)
    except OSError as e:
        run.warn.append(f"底稿记录已写成，但意图文件没删掉（{e}）：下次 --baseline-live 会认出已完成并删掉")
    run.run_id = rid
    run.info = {"html_sha256": rec["html_sha256"], "gz_sha256": rec["gz_sha256"], "result": rec["result"]}
    return 0


def baseline(ctx: Ctx, run: Run, *, page: str, allow_absent: bool, consent: str | None, wait_s: float) -> int:
    """取底稿：把 C 当前成对的状态记成一行 baseline（或 absent）。不写 C。票下允许；没有票须 --consent。"""
    _check_target(ctx, page)
    now = ctx.fs.utc_now()
    run.run_id = rid = new_run_id(now)
    early_state_dir(ctx, run, page)
    fd = take_lock(ctx, wait_s)
    try:
        write_holder(ctx, rid, f"baseline {page}")
        reg = live_gate.gate(ctx.L, page, for_baseline=True)
        tks = live_gate.nonterminal_tickets(ctx.L, page)
        if not tks and not (consent or "").strip():
            raise RefuseError("没有交接票时 --baseline-live 须当次同意（--consent <说明>）")
        rb = [t for t in tks if t.get("kind") == "rollback"]
        if rb:          # Codex r1 M1：回退票下只给「原交接没做完底稿」的页补底稿，且 C 须等于本票保全
            t = rb[0]
            if t.get("stage") != "preserved" or t.get("disposal_closed"):
                raise RefuseError(f"回退票 {t['tid']} 在 {t.get('stage')}（处置关闭={bool(t.get('disposal_closed'))}）："
                                  f"只有 preserved 且未关闭处置时才能补底稿")
        sd = sd_of(ctx, page)
        try:
            ctx.roots.verify_path(sd)
            present = sorted(os.listdir(sd)) if os.path.lexists(sd) else []
        except Exception as e:  # noqa: BLE001
            raise RefuseError(f"状态目录读不出：{e}") from e
        intent = _read_baseline_intent(ctx, sd, present) if present else None   # r3 M4：未完成的底稿
        fresh = _never_initialised(sd, present, intent)  # 首次（含首次初始化中断）；有任何历史证据就不是（r2 M1）
        try:
            sd = ensure_state_dir(ctx, page) if fresh else sd
        except OSError as e:
            raise RefuseError(f"状态目录建不了：{e}") from e
        if not fresh:                                  # 既有状态：只核不建，缺件 → 2（不把「证据被删」当首次初始化）
            verify_state_dir(ctx, sd)
            if not os.path.lexists(sd / "records.jsonl"):
                raise RefuseError("既有状态目录缺 records.jsonl（证据被删？）：不补建，交给人工")
        run.sd = sd
        if stop_exists(sd):
            raise PendingError("有 STOP，--baseline-live 拒绝")
        bad = nonterminal_logs(ctx, sd) + nonterminal_logs(ctx, sd, "resolve", frozenset({"done"}))
        if bad:
            raise PendingError(f"有非终态日志 {[x.name for x in bad]}，--baseline-live 拒绝")
        if intent is not None:
            return _resume_baseline(ctx, run, sd, page, intent, tks, consent, rb, fresh)
        recs = read_records(ctx, sd)
        if not fresh and not recs:
            # Codex r4 MAJOR 3（r3 遗留）：有历史证据（底稿目录、备份、归档、日志……）却没有任何记录＝记录被清空，不重建证据
            raise RefuseError("状态目录有历史证据但 records.jsonl 没有任何记录（被清空？）：不重建底稿，交给人工")
        cur_b, cur_g = c_pair(ctx, page)
        if rb:
            if recs or not fresh:
                raise RefuseError("回退票下本页已有记录或历史证据（底稿/备份/归档/日志）：只能补「从未做过底稿」的页；"
                                  "C 偏离记录走获批 --resolve-live")
            _check_c_equals_preserved(ctx, rb[0], page, sd, cur_b, cur_g)
        if recs:                                       # Codex r1 M1：已有记录时 C 须等于最近合格记录（漂移走 resolve）
            last = recs[-1]
            why = ctx.ls.record_line_problem(last, page)
            want = (None, None) if (not why and last["result"] == "absent") else \
                (_field(last, "html_sha256"), _field(last, "gz_sha256"))
            if why or not pair_matches(ctx, cur_b, cur_g, *want):
                raise PendingError("C 与最近记录不符（或最近记录不合格）：漂移走 --resolve-live --mismatch，不能用底稿覆盖")
        body, gz = cur_b, cur_g                       # 比较与记录用同一对字节（r2 M1）
        if body is None and gz is None:
            if not allow_absent:
                raise PendingError("C 上两个文件都不存在：确认是预期空再加 --allow-absent")
            result = "absent"
        else:
            try:
                ok = gz_equals(gz, body)
            except Exception:  # noqa: BLE001
                ok = False
            if not ok:
                raise PendingError("C 上两个文件不成对（交给 --resolve-live --mismatch）")
            result = "baseline"
        rec = make_record(ctx, run_id=rid, resolve_id=None, page=page, reg_commit=reg.commit, source_sha=None,
                          body=body, gz=gz, backup_dir=None, result=result, archive_res=None, now=now,
                          with_source=False)
        rec["note"] = ("ticket " + ",".join(t["tid"] for t in tks)) if tks else f"consent: {consent}"
        rec["baseline_dir"] = str(sd / "handover" / rid)
        # Codex r3 M4：先落盘底稿意图（绑定票或当次同意、页、C 摘要、预期记录），再写底稿字节与记录；中断后同参数续跑
        intent = {"v": 1, "run_id": rid, "page": page, "tickets": [t["tid"] for t in tks],
                  "consent": None if tks else consent, "c": _c_digest(ctx, body, gz), "record": rec,
                  "started_utc": ctx.fs.iso(now)}
        try:
            _write_baseline_intent(ctx, sd, intent)
        except OSError as e:
            raise NotWrittenError(f"底稿意图没写成：{e}") from e
        return _finish_baseline(ctx, run, sd, page, intent, body, gz)
    finally:
        os.close(fd)


def _take_over_intent(ctx: Ctx, sd: Path, page: str, intent: dict, t: dict, fresh: bool) -> dict:
    """Codex r4 MAJOR 3：正向（原交接票下）底稿意图没做完就中断、原票已被本回退票接替（supersedes＝意图里的票）→
    回退票接管这份意图：C 须仍＝意图摘要、本页「从未初始化」（只多出这份意图自己的东西）、C＝本票保全。
    记录还没写 → 意图改绑本票（预期记录 note 改成本票，去掉旧的追加起点）；预期行已完整写成 → 保留原记录，只收尾。
    其余（起点之后有别的字节）→ 6。"""
    if t.get("stage") != "preserved" or t.get("disposal_closed"):
        raise RefuseError(f"回退票 {t['tid']} 不在 preserved（或已关闭处置）：不能接管底稿意图")
    if not fresh:
        raise RefuseError("回退票下本页除这份未完成底稿外还有别的历史证据：交给人工")
    body, gz = c_pair(ctx, page)
    if _c_digest(ctx, body, gz) != intent.get("c"):
        raise PendingError(f"底稿 {intent.get('run_id')}：C 在意图之后变了：停，保留现场")
    _check_c_equals_preserved(ctx, t, page, sd, body, gz)
    whole = ctx.fs.read_regular(sd / "records.jsonl", 256 << 20)
    off = intent.get("append_offset")
    if off is not None:
        old_line = ctx.fs.dumps_line(intent["record"])
        if not isinstance(off, int) or ctx.fs.sha256_bytes(whole[:off]) != intent.get("append_prefix_sha256"):
            raise PendingError("记录文件在底稿意图的追加起点之前变了：停，保留现场")
        if whole[off:] == old_line:
            return dict(intent, _present=True)
        if whole[off:]:
            raise PendingError("记录文件在底稿意图的追加起点之后有不完整的字节：不截，保留现场")
    elif whole:
        raise PendingError("底稿意图没有追加起点，记录文件却非空：停，保留现场")
    new = {k: v for k, v in intent.items() if not k.startswith("append_")}
    new.update(tickets=[t["tid"]], consent=None, taken_over_from=intent.get("tickets"),
               record=dict(intent["record"], note=f"ticket {t['tid']}"))
    _write_baseline_intent(ctx, sd, new)
    return new


def _resume_baseline(ctx: Ctx, run: Run, sd: Path, page: str, intent: dict, tks: list, consent: str | None,
                     rb: list, fresh: bool) -> int:
    """续跑未完成的底稿（Codex r3 M4）：同一页、同一授权（同一组票；或都没有票、都带当次同意）、C 仍是意图里那对字节；
    回退票下另核「从未初始化」（只多出本意图自己的东西）与 C＝本票保全。不成立 → 2/6，不动任何东西。"""
    rid, rec = intent["run_id"], intent.get("record")
    if intent.get("page") != page or not isinstance(rec, dict) or rec.get("run_id") != rid \
            or rec.get("page") != page or rec.get("result") not in ("baseline", "absent") \
            or rec.get("baseline_dir") != str(sd / "handover" / rid):
        raise PendingError(f"底稿意图 {rid} 与本页不符或缺预期记录：保留现场，人工处理")
    if intent.get("tickets") != [t["tid"] for t in tks] and rb and \
            intent.get("tickets") == [rb[0].get("supersedes")] and rb[0].get("supersedes"):
        intent = _take_over_intent(ctx, sd, page, intent, rb[0], fresh)
        rec = intent["record"]
        if intent.get("_present"):
            return _finish_baseline(ctx, run, sd, page, {k: v for k, v in intent.items() if k != "_present"},
                                    *c_pair(ctx, page))
    if intent.get("tickets") != [t["tid"] for t in tks]:
        raise RefuseError(f"有未完成的底稿 {rid}：续跑的授权（票 {[t['tid'] for t in tks]}）与意图里的"
                          f"（{intent.get('tickets')}）不同")
    if not tks and not ((intent.get("consent") or "").strip() and (consent or "").strip()):
        raise RefuseError(f"有未完成的底稿 {rid}（无票）：续跑须带当次同意 --consent")
    want_note = ("ticket " + ",".join(intent["tickets"])) if intent["tickets"] else f"consent: {intent.get('consent')}"
    if rec.get("note") != want_note:
        raise PendingError(f"底稿意图 {rid} 的预期记录与授权不符：保留现场")
    body, gz = c_pair(ctx, page)
    if _c_digest(ctx, body, gz) != intent.get("c") or \
            (rec["html_sha256"], rec["gz_sha256"]) != (intent["c"]["html"], intent["c"]["gz"]):
        raise PendingError(f"底稿 {rid}：C 在意图之后变了：停，保留现场")
    if rb:
        if not fresh:
            raise RefuseError("回退票下本页除这份未完成底稿外还有别的历史证据：交给人工")
        _check_c_equals_preserved(ctx, rb[0], page, sd, body, gz)
    return _finish_baseline(ctx, run, sd, page, intent, body, gz)


# ================================================================ resolve（§2.5）

def _backup_identity(ctx: Ctx, sd: Path, backup_id: str | None) -> str:
    if not backup_id:
        return "-"
    if "/" in backup_id or backup_id.startswith("."):
        raise RefuseError(f"--backup 不合法：{backup_id!r}")
    try:
        return f"{backup_id}:{ctx.fs.sha256_bytes(ctx.fs.read_regular(sd / 'backup' / backup_id / 'SHA256SUMS'))}"
    except OSError as e:
        raise RefuseError(f"备份 {backup_id} 读不出：{e}") from e


def _resolve_ticket_check(ctx: Ctx, page: str, tid: str | None, action: str, ident: str) -> None:
    tks = live_gate.nonterminal_tickets(ctx.L, page)
    if not tks:
        if tid:
            raise RefuseError(f"--ticket {tid} 不覆盖本页或已是终态")
        return
    if not tid or [t["tid"] for t in tks] != [tid]:
        raise RefuseError(f"{page} 有非终态交接票 {[t['tid'] for t in tks]}：--resolve-live 一律拒绝"
                          f"（回退票获批处置须带 --ticket）")
    t = tks[0]
    if t["kind"] != "rollback" or t["stage"] != "preserved":
        raise RefuseError(f"票 {tid} 是 {t['kind']}/{t['stage']}：只有回退票 preserved 阶段允许获批处置")
    if t.get("disposal_closed"):
        raise RefuseError(f"票 {tid} 已写处置关闭，之后的 --resolve-live 一律拒绝")
    want = {"page": page, "action": action, "backup": ident}
    if want not in (t.get("approved_resolves") or []):
        raise RefuseError(f"这次处置 {want} 不在票 {tid} 的获批清单里")


def _tail_cut(ctx: Ctx, b: bytes) -> int:
    """记录文件「尾部损坏」的起点（Codex r1 M2）：末尾没有换行的残行，以及紧挨着它、以换行结尾却解析不了的末行，
    都算尾部；返回最后一行可解析的完整行之后的偏移。中间的坏行不算尾部（交给人工）。"""
    cut = b.rfind(b"\n") + 1
    while cut > 0:
        start = b.rfind(b"\n", 0, cut - 1) + 1
        try:
            ctx.fs.loads(b[start:cut - 1])
            break
        except Exception:  # noqa: BLE001
            cut = start
    return cut


def _records_tail(ctx: Ctx, sd: Path) -> tuple[bytes, int, bytes]:
    """(尾部字节, 尾部起点偏移, 整个文件)。"""
    b = ctx.fs.read_regular(sd / "records.jsonl", 256 << 20)
    cut = _tail_cut(ctx, b)
    return b[cut:], cut, b


def _parse_complete_lines(ctx: Ctx, sd: Path) -> list:
    b = ctx.fs.read_regular(sd / "records.jsonl", 256 << 20)
    b = b[: _tail_cut(ctx, b)]
    out = []
    for ln in b.split(b"\n")[:-1] if b else []:
        try:
            out.append(ctx.fs.loads(ln))
        except Exception as e:  # noqa: BLE001
            raise PendingError(f"记录中间有解析不了的行：{e}") from e
    return out


def _bound_run_log(ctx: Ctx, sd: Path, page: str, run_arg: str) -> dict:
    rp = sd / "runs" / f"{run_arg}.json"
    try:
        ctx.roots.verify_path(rp)
        orig = read_log(ctx, rp)
    except Exception as e:  # noqa: BLE001
        raise RefuseError(f"运行日志 {run_arg} 读不出：{e}") from e
    if not isinstance(orig, dict):
        raise RefuseError(f"运行日志 {rp.name} 不是 JSON 对象")
    if orig.get("page") != page or orig.get("run_id") != run_arg:
        raise RefuseError(f"运行日志 {rp.name} 不属于本页本次运行（page={orig.get('page')!r}，"
                          f"run_id={orig.get('run_id')!r}）")
    return orig


def _read_backup_paired(ctx: Ctx, sd: Path, backup_id: str, page: str, err: type) -> tuple:
    try:
        b, g, _sums = read_backup(ctx, sd / "backup" / backup_id, page)
    except OSError as e:
        raise err(f"备份 {backup_id} 不可用：{e}") from e
    if b is None and g is None:
        return b, g
    try:
        ok = gz_equals(g, b)
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        raise err(f"备份 {backup_id} 两件不成对（只有一件，或解压后与原件不符）")
    return b, g


def _check_action_pre(ctx: Ctx, sd: Path, page: str, action: str, backup_id: str | None) -> None:
    body, gz = c_pair(ctx, page)
    if action == "restore":
        _read_backup_paired(ctx, sd, backup_id, page, RefuseError)
    elif action == "accept":
        if body is None or not pair_matches(ctx, body, gz, ctx.fs.sha256_bytes(body),
                                            None if gz is None else ctx.fs.sha256_bytes(gz)):
            raise RefuseError("accept 要求 C 上两个文件成对一致")
    elif body is not None or gz is not None:
        raise RefuseError("accept-absent 要求 C 上两个文件都不存在")


def _check_action_post(ctx: Ctx, page: str, action: str) -> None:
    body, gz = c_pair(ctx, page)
    if action == "accept":
        try:
            ok = gz_equals(gz, body)
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            raise PendingError("accept：C 已不成对")
    if action == "accept-absent" and (body is not None or gz is not None):
        raise PendingError("accept-absent：C 上又出现了文件")


def _record_mismatch(ctx: Ctx, rec: object, *, run_arg: str | None, backup_id: str | None, action: str, exp: dict,
                     body: bytes | None, page: str, rid: str) -> list[str]:
    """acted 时持久化的预期记录须与本次处置参数、动作后确认的 C 字节一致（同 livepub._record_mismatch）。"""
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
              "input_digest": None if body is None else ctx.fs.sha256_bytes(body),
              "bytes": None if body is None else len(body), "page": page, "resolve_id": rid}
    bad += [k for k, v in checks.items() if k not in rec or rec.get(k) != v or type(rec.get(k)) is not type(v)]
    return bad


def _canon(obj: object) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def resolve(ctx: Ctx, run: Run, *, page: str, run_arg: str | None, mismatch: bool, action: str,
            backup_id: str | None, ticket_id: str | None, consent: str | None, wait_s: float) -> int:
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
        raise RefuseError("--resolve-live 须当次同意（--consent <说明>）或回退票获批（--ticket）")
    now = ctx.fs.utc_now()
    early_state_dir(ctx, run, page)
    fd = take_lock(ctx, wait_s)
    try:
        sd = sd_of(ctx, page)
        verify_state_dir(ctx, sd)
        run.sd = sd
        pend0 = nonterminal_logs(ctx, sd, "resolve", frozenset({"done"}))
        rid = "R" + new_run_id(now)
        if len(pend0) == 1:
            # Codex r1 M3：采信日志里的 RID 之前核格式、实际文件名、页面；不合格 → 保留现场 6
            try:
                lg = read_log(ctx, pend0[0])
            except Exception:  # noqa: BLE001
                lg = None
            got = lg.get("rid") if isinstance(lg, dict) else None
            if not (isinstance(got, str) and RID_RE.fullmatch(got) and pend0[0].name == f"{got}.json"
                    and lg.get("page") == page):
                raise PendingError(f"未完成的处置日志 {pend0[0].name} 不合格（RID、文件名或页面不符）：保留现场，人工处理")
            rid = got
            run.after_intent = True     # r2 M4：已有处置意图，C 可能已被改过；之后的未分类异常一律 6
        run.run_id = rid
        write_holder(ctx, rid, f"resolve {page}")
        ident = _backup_identity(ctx, sd, backup_id)
        live_gate.gate(ctx.L, page, allow_ticket=ticket_id)
        _resolve_ticket_check(ctx, page, ticket_id, action, ident)
        pend = nonterminal_logs(ctx, sd, "resolve", frozenset({"done"}))
        if len(pend) > 1:
            raise PendingError(f"有多个未完成的处置 {[x.name for x in pend]}：人工处理")
        if pend:
            log = read_log(ctx, pend[0])
            if (log.get("action"), log.get("backup"), log.get("mode"), log.get("run_id")) != \
                    (action, ident, "mismatch" if mismatch else "run", run_arg):
                raise RefuseError(f"有未完成的处置 {log.get('rid')}：须用同样的动作、目标、备份续跑")
            if log["rid"] != rid:
                raise PendingError(f"未完成处置的 RID {log['rid']} 与持锁时认定的 {rid} 不符：停")
            # r2 M3：授权来源须与意图一致（同一张票；或都没有票、都带当次同意）
            if log.get("ticket") != ticket_id or (not ticket_id and not (log.get("consent") or "").strip()):
                raise RefuseError(f"有未完成的处置 {rid}：续跑的授权（票 {ticket_id!r}）与意图里的（{log.get('ticket')!r}）不同")
            if "tail_offset" not in log and log.get("phase") == "intent":
                raise PendingError(f"处置 {rid} 的意图缺记录尾部证据（旧格式）：不盲截，保留现场")
            if run_arg:
                try:
                    _bound_run_log(ctx, sd, page, run_arg)
                except RefuseError as e:
                    raise PendingError(f"处置 {rid}：原运行日志不再可用（{e}）：停，保留现场") from e
        else:
            old_b, old_g = c_pair(ctx, page)
            tail, cut0, whole = _records_tail(ctx, sd)
            evidence: dict = {"c_now": {"html": None if old_b is None else ctx.fs.sha256_bytes(old_b),
                                        "gz": None if old_g is None else ctx.fs.sha256_bytes(old_g)}}
            if mismatch:
                recs_all = _parse_complete_lines(ctx, sd)
                bad_last = ctx.ls.record_line_problem(recs_all[-1], page) if recs_all else None
                recs_ok = [r for r in recs_all if _is_ok_record(r)]
                last = recs_ok[-1] if recs_ok else None
                want = (None, None) if (last is None or last["result"] == "absent") else \
                    (last.get("html_sha256"), last.get("gz_sha256"))
                if bad_last is None and not tail and last is not None and pair_matches(ctx, old_b, old_g, *want):
                    raise RefuseError("现场重做第 5 步比对：C 与最近记录一致、记录尾部完好，没有不符可处置")
                if tail:
                    evidence["record_tail_damaged"] = len(tail)
                evidence["last_record"] = None if last is None else (last.get("run_id") or last.get("resolve_id"))
                if bad_last:
                    evidence["bad_last_record"] = bad_last
            else:
                orig = _bound_run_log(ctx, sd, page, run_arg)
                if ctx.ls.phase_of(orig) in DONE_PHASES:
                    raise RefuseError(f"运行 {run_arg} 已结案（{orig.get('phase')}）")
            _check_action_pre(ctx, sd, page, action, backup_id)
            log = {"v": 1, "rid": rid, "page": page, "mode": "mismatch" if mismatch else "run",
                   "run_id": run_arg, "action": action, "backup": ident, "ticket": ticket_id,
                   "consent": consent, "evidence": evidence, "tail_copy_hex": tail.hex(), "tail_offset": cut0,
                   "tail_prefix_sha256": ctx.fs.sha256_bytes(whole[:cut0]),
                   "phase": "intent", "phase_at": ctx.fs.iso(now), "started_utc": ctx.fs.iso(now)}
            # 1 持久化处置意图
            try:
                ctx.point("resolve_intent")
                ctx.fs.atomic_write_json(sd / "resolve" / f"{rid}.json", log)
            except OSError as e:
                # r2 M4：换入之后（fsync 目录、读回）才失败时意图可能已生效：能确认不存在才是 5，否则 6
                try:
                    os.lstat(sd / "resolve" / f"{rid}.json")
                    gone = False
                except FileNotFoundError:
                    gone = True
                except OSError:
                    gone = False
                if gone:
                    raise NotWrittenError(f"处置意图没写成（已确认不存在）：{e}") from e
                run.after_intent = True
                raise PendingError(f"处置意图写入结果不明（{e}）：保留现场，用同样参数续跑") from e
        run.run_id = rid
        run.after_intent = True        # Codex r1 M4：处置意图已持久，之后 C 可能被改，未分类异常一律 6
        ctx.point("resolve_after_intent")
        rpath = sd / "resolve" / f"{rid}.json"

        def phase(ph: str, **extra) -> None:
            nonlocal log
            log = dict(log, phase=ph, phase_at=ctx.fs.iso(ctx.fs.utc_now()), **extra)
            ctx.fs.atomic_write_json(rpath, log)
        try:
            # 2 截掉记录尾部残行
            tail, cut, whole = _records_tail(ctx, sd)
            if log["phase"] == "intent" and "tail_offset" in log:
                # Codex r1 M2：只截意图里保全过的那段尾部；前缀或尾部在意图之后变了 → 不截，保留现场
                off = log["tail_offset"]
                saved = bytes.fromhex(log.get("tail_copy_hex") or "")
                if not isinstance(off, int) or ctx.fs.sha256_bytes(whole[:off]) != log.get("tail_prefix_sha256"):
                    raise PendingError(f"处置 {rid}：记录文件前缀在意图之后变了：停，保留现场")
                rest = whole[off:]
                if rest not in (saved, b""):
                    raise PendingError(f"处置 {rid}：记录尾部在意图之后变了（不截后来写入的数据）：停，保留现场")
                tail, cut = rest, off
            elif log["phase"] != "intent":
                tail = b""
            if tail:
                cut_records(ctx, sd, cut, ctx.fs.sha256_bytes(whole[:cut]) if "tail_offset" not in log
                            else log["tail_prefix_sha256"], tail)
            ctx.point("resolve_after_truncate")
            # 3 过闸门（同一次持锁内再核一次），然后执行动作
            reg3 = live_gate.gate(ctx.L, page, allow_ticket=ticket_id)
            _resolve_ticket_check(ctx, page, ticket_id, action, ident)
            if log["phase"] in ("intent", "truncated"):
                phase("truncated")
                if action == "restore":
                    b, g = _read_backup_paired(ctx, sd, backup_id, page, PendingError)
                    if not restore_same_run(ctx, page, rid, b, g):
                        raise PendingError("恢复写入或读回失败（处置日志保留，重跑续上）")
                _check_action_post(ctx, page, action)
                ab, ag = c_pair(ctx, page)
                if action == "accept":
                    # Codex r3 M3：首次与续跑都用「生成记录的这同一对字节」核意图里的 C 摘要（accept 只接受意图时的 C）
                    got_c = {"html": None if ab is None else ctx.fs.sha256_bytes(ab),
                             "gz": None if ag is None else ctx.fs.sha256_bytes(ag)}
                    if got_c != (log.get("evidence") or {}).get("c_now"):
                        raise PendingError(f"处置 {rid}：C 在意图之后又变了（accept 只接受意图时的 C）：停，保留现场")
                res0 = {"restore": "restored", "accept": "accepted", "accept-absent": "absent"}[action]
                if action == "restore" and ab is None and ag is None:
                    res0 = "absent"
                rec0 = make_record(ctx, run_id=run_arg, resolve_id=rid, page=page, reg_commit=reg3.commit,
                                   source_sha=None, body=ab, gz=ag, backup_dir=backup_id, result=res0,
                                   archive_res=None, now=ctx.fs.utc_now(), with_source=False)
                phase("acted", expected={"html": None if ab is None else ctx.fs.sha256_bytes(ab),
                                         "gz": None if ag is None else ctx.fs.sha256_bytes(ag)}, record=rec0)
            ctx.point("resolve_after_act")
            # 4 追加一行记录（以 RID 去重）
            body, gz = c_pair(ctx, page)
            exp = log.get("expected")
            if not isinstance(exp, dict) or not pair_matches(ctx, body, gz, exp.get("html"), exp.get("gz")):
                raise PendingError(f"处置 {rid}：C 不等于动作后确认的结果 {exp}（或不成对）：停，保留现场")
            want_rec = log.get("record")
            if not isinstance(want_rec, dict) or want_rec.get("resolve_id") != rid or want_rec.get("page") != page:
                raise PendingError(f"处置 {rid} 的日志里没有可用的预期记录：停，保留现场")
            bad = _record_mismatch(ctx, want_rec, run_arg=run_arg, backup_id=backup_id, action=action, exp=exp,
                                   body=body, page=page, rid=rid)
            if bad:
                raise PendingError(f"处置 {rid} 的预期记录与已确认的结果不符（{bad}）：停，保留现场")
            result = want_rec.get("result")
            existing = [r for r in _parse_complete_lines(ctx, sd) if _field(r, "resolve_id") == rid]
            if existing and "append_offset" not in log:     # 旧格式日志（追加前没落盘起点）且已写成
                r = existing[-1]
                if len(existing) != 1 or ctx.ls.record_line_problem(r, page) \
                        or _record_mismatch(ctx, r, run_arg=run_arg, backup_id=backup_id, action=action, exp=exp,
                                            body=body, page=page, rid=rid) \
                        or _canon(r) != _canon(want_rec):
                    raise PendingError(f"同一 RID {rid} 的记录行与现场对不上：停，保留现场")
                fdr = os.open(sd / "records.jsonl", os.O_RDONLY | os.O_CLOEXEC)
                try:
                    os.fsync(fdr)
                finally:
                    os.close(fdr)
            else:
                # Codex r3 M2：首次追加前先落盘起始偏移、前缀摘要、预期行摘要；续跑只修该偏移之后属于本 RID 的字节
                append_resumable(ctx, sd, want_rec, log, lambda f: phase(log["phase"], **f))
            phase("recorded")
            ctx.point("resolve_after_record")
            clear_orphan_intents(ctx, sd, page, run, "处置后 C＝本次记录")
            if run_arg:                    # Codex r1 D4：原运行留在 C 目录的换入临时件（只按本页已校验的运行 ID 算名字）
                left = [t for t in _tmp_names(ctx, page, run_arg) if os.path.lexists(t)]
                for t in left:
                    os.unlink(t)
                if left:
                    ctx.fs.fsync_dir(Path(ctx.roots.deploy))
                    run.warn.append(f"已清掉原运行 {run_arg} 遗留的换入临时件 {[t.name for t in left]}")
            # 5 补写归档：时刻用原运行的 started_utc（--run）或本 RID 的 started_utc（--mismatch）
            arch = None
            if gz is not None:
                try:
                    if run_arg:
                        ts = ctx.fs.parse_iso(_bound_run_log(ctx, sd, page, run_arg)["started_utc"])
                    else:
                        ts = ctx.fs.parse_iso(log["started_utc"])
                    arch = ctx.arch.archive_page(sd, run_id=run_arg, resolve_id=rid, ts_utc=ts,
                                                 gz_bytes=gz, is_resolve=True)
                except Exception as e:  # noqa: BLE001
                    arch = {"ok": False, "action": "skipped", "warn": [f"补写归档失败：{type(e).__name__}: {e}"]}
                run.warn += [f"补写归档：{x}" for x in arch.get("warn", [])]
            mark_resolved = None
            if run_arg:
                try:
                    o = _bound_run_log(ctx, sd, page, run_arg)
                except RefuseError as e:
                    raise PendingError(f"处置 {rid}：原运行日志不再可用（{e}）：停，保留现场") from e
                if ctx.ls.phase_of(o) not in DONE_PHASES:
                    mark_resolved = o
            # 6 删除 STOP
            try:
                os.unlink(sd / "STOP")
            except FileNotFoundError:
                pass
            ctx.fs.fsync_dir(sd)
            ctx.point("resolve_after_stop")
            # 7 原运行日志标 resolved，处置日志标 done
            if mark_resolved is not None:
                set_phase(ctx, sd, mark_resolved, "resolved")
            phase("done", archive=arch)
        except LiveError:
            raise
        except OSError as e:
            raise PendingError(f"处置中途失败（{e}）：处置日志保留，重跑续上") from e
        run.info = {"resolve_id": rid, "result": result}
        return 0
    finally:
        os.close(fd)


# ================================================================ clear-orphans（对应 livepub clear-orphans，r3 R3-4）

def clear_orphans(ctx: Ctx, run: Run, *, page: str, ticket_id: str | None, consent: str | None,
                  wait_s: float) -> int:
    _check_target(ctx, page)
    if not ticket_id and not (consent or "").strip():
        raise RefuseError("--clear-orphans-live 须当次同意（--consent <说明>）或回退票（--ticket）")
    fd = take_lock(ctx, wait_s)
    try:
        sd = sd_of(ctx, page)
        verify_state_dir(ctx, sd)
        write_holder(ctx, "O" + new_run_id(ctx.fs.utc_now()), f"clear-orphans {page}")
        live_gate.gate(ctx.L, page, allow_ticket=ticket_id)
        if ticket_id:
            t = [x for x in live_gate.nonterminal_tickets(ctx.L, page) if x["tid"] == ticket_id]
            if not t or t[0]["kind"] != "rollback" or t[0]["stage"] != "preserved" or t[0].get("disposal_closed"):
                raise RefuseError(f"票 {ticket_id} 不是本页 preserved 阶段、未写处置关闭的回退票")
        if stop_exists(sd):
            raise RefuseError("有 STOP：C 与记录不符的现场交给 --resolve-live")
        orph = orphan_intents(sd)
        names = {f.name for _oid, f in orph}
        other = [x.name for x in nonterminal_logs(ctx, sd) if x.name not in names]
        res = nonterminal_logs(ctx, sd, "resolve", frozenset({"done"}))
        if other or res:
            raise RefuseError(f"还有别的未结案运行 {other} 或处置 {[x.name for x in res]}：交给 --resolve-live")
        try:
            recs = read_records(ctx, sd)
        except PendingError as e:
            raise RefuseError(f"记录不完整（{e}）：交给 --resolve-live") from e
        if not recs:
            raise RefuseError("本页还没有任何记录")
        last = recs[-1]
        why = ctx.ls.record_line_problem(last, page)
        if why:
            raise RefuseError(f"{why}：不能据它判定孤立件，交给 --resolve-live")
        want = (None, None) if last["result"] == "absent" else (last["html_sha256"], last["gz_sha256"])
        old_b, old_g = c_pair(ctx, page)
        if not pair_matches(ctx, old_b, old_g, *want):
            raise RefuseError("C 与最近记录不符：不是单纯的孤立意图件，走 --resolve-live --mismatch")
        try:
            gone = clear_orphan_intents(ctx, sd, page, run, "clear-orphans：C＝最近记录")
        except OSError as e:
            raise NotWrittenError(f"孤立的意图临时件删不掉：{e}") from e
        run.info = {"cleared": gone}
        return 0
    finally:
        os.close(fd)


# ================================================================ 入口共用

def source_identity(repo: Path, runner: Callable | None = None) -> tuple[str | None, str | None]:
    """生成开始时取一次 GMIA 检出的 (source_sha, note)（P1c 补丁 1、4）。HEAD 取不到或不是 40 位小写十六进制 →
    (None, "source sha unavailable")；publish.py、config/sources.json 有未提交改动 → note 加
    "source dirty: <文件>"；status 本身失败 → 也按取不到处理（不能担保来源）。从不因此拒发。"""
    run = runner or (lambda argv: subprocess.run(argv, capture_output=True, timeout=20))
    base = ["git", "--no-optional-locks", "-C", str(repo)]
    try:
        r = run(base + ["rev-parse", "HEAD"])
        sha = r.stdout.decode("ascii", "replace").strip() if r.returncode == 0 else ""
        if not SHA_RE.fullmatch(sha):
            return None, NOTE_SHA_UNAVAILABLE
        s = run(base + ["status", "--porcelain", "-z", "--", *SOURCE_FILES])
        if s.returncode != 0:
            return None, NOTE_SHA_UNAVAILABLE
    except Exception:  # noqa: BLE001
        return None, NOTE_SHA_UNAVAILABLE
    dirty = set()
    for ent in s.stdout.split(b"\0"):
        if len(ent) > 3:
            path = ent[3:].decode("utf-8", "replace")
            if path in SOURCE_FILES:
                dirty.add(path)
    note = f"source dirty: {','.join(sorted(dirty))}" if dirty else None
    return sha, note


def _run_engine(fn: Callable, *, page: str, env: Mapping[str, str] | None, **kw) -> LiveResult:
    """模式＋加载＋执行＋异常映射＋写 .exit＋一行摘要。异常类 → 码（§2.6）；未捕获：分界前 5、后 6。"""
    run = Run()
    ctx = None
    rc = 6
    try:
        mode = live_gate.mode_from_env(env)
        ctx = Ctx(live_gate.load(mode))
        rc = fn(ctx, run, page=page, **kw)
    except LiveError as e:
        rc = e.code
        print(f"{type(e).__name__.replace('Error', '').upper()}: {e}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        rc = 6 if run.after_intent else 5
        print(f"UNEXPECTED: {type(e).__name__}: {e}", file=sys.stderr)
    if run.run_id and run.run_id.startswith("R") and run.sd is not None and ctx is not None:
        # Codex r1 M3：处置的每次尝试各写一份退出证据（同一 RID 的并发重试不互相覆盖），放 resolve/ 下
        try:
            ctx.fs.atomic_write(run.sd / "resolve" / f"{run.run_id}.{new_run_id(ctx.fs.utc_now())}.exit",
                                ctx.fs.dumps({"run_id": run.run_id, "rc": rc, "ts_utc": ctx.fs.iso(ctx.fs.utc_now())}))
        except OSError as e:
            print(f"WARN: 退出证据没写成：{e}", file=sys.stderr)
    else:
        write_exit(ctx, run.sd, run.run_id, rc)
    summary = {"rc": rc, "page": page, "run_id": run.run_id, "warn": run.warn, **run.info}
    print("GMIA-LIVE " + json.dumps(summary, ensure_ascii=True, sort_keys=True))
    return LiveResult(rc=rc, run_id=run.run_id, html_sha256=run.info.get("html_sha256"),
                      gz_sha256=run.info.get("gz_sha256"), warn=list(run.warn), info=dict(run.info))


def publish_page(page: str, body: bytes, *, wait_s: float, source_sha: str | None, note: str | None,
                 env: Mapping[str, str] | None = None) -> LiveResult:
    return _run_engine(publish, page=page, env=env, body=body, source_sha=source_sha, note=note, wait_s=wait_s)


def baseline_page(page: str, *, allow_absent: bool, consent: str | None, wait_s: float,
                  env: Mapping[str, str] | None = None) -> LiveResult:
    return _run_engine(baseline, page=page, env=env, allow_absent=allow_absent, consent=consent, wait_s=wait_s)


def resolve_page(page: str, *, run_arg: str | None, mismatch: bool, action: str, backup_id: str | None,
                 ticket_id: str | None, consent: str | None, wait_s: float,
                 env: Mapping[str, str] | None = None) -> LiveResult:
    return _run_engine(resolve, page=page, env=env, run_arg=run_arg, mismatch=mismatch, action=action,
                       backup_id=backup_id, ticket_id=ticket_id, consent=consent, wait_s=wait_s)


def clear_orphans_page(page: str, *, ticket_id: str | None, consent: str | None, wait_s: float,
                       env: Mapping[str, str] | None = None) -> LiveResult:
    return _run_engine(clear_orphans, page=page, env=env, ticket_id=ticket_id, consent=consent, wait_s=wait_s)


def add_admin_args(ap) -> None:
    """--baseline-live / --resolve-live / --clear-orphans-live（互斥；带了就不生成页面、不跑预检）。"""
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--baseline-live", action="store_true", help="取底稿：把 C 当前成对状态记成一行 baseline")
    g.add_argument("--resolve-live", action="store_true", help="处置非终态运行（--run ID）或不符（--mismatch）")
    g.add_argument("--clear-orphans-live", action="store_true", help="结案孤立的意图临时件（C＝最近记录时）")
    ap.add_argument("--allow-absent", action="store_true", help="--baseline-live：C 上两件都不存在时记 absent")
    ap.add_argument("--consent", help="当次同意的说明（只记录）")
    ap.add_argument("--run", dest="live_run", help="--resolve-live：非终态运行 ID")
    ap.add_argument("--mismatch", action="store_true", help="--resolve-live：处置第 5 步发现的不符")
    ap.add_argument("--action", dest="live_action", help="--resolve-live：restore|accept|accept-absent")
    ap.add_argument("--backup", dest="live_backup", help="--resolve-live --action restore：备份 ID")
    ap.add_argument("--ticket", dest="live_ticket", help="回退票 preserved 阶段的获批处置")


def admin_requested(a) -> bool:
    return bool(a.baseline_live or a.resolve_live or a.clear_orphans_live)


def admin_args_problem(a, *, other_output: bool) -> str | None:
    """（Codex r1 M7）在任何生成或管理操作之前核完整参数组合：附属参数漏写主开关、管理命令又带输出位置 → 说明；
    合法 → None。两入口共用。"""
    stray = [n for n, v in (("--allow-absent", a.allow_absent), ("--consent", a.consent), ("--run", a.live_run),
                            ("--mismatch", a.mismatch), ("--action", a.live_action), ("--backup", a.live_backup),
                            ("--ticket", a.live_ticket)) if v not in (None, False)]   # 空字符串也算出现（r2 M7）
    if not admin_requested(a):
        return f"{stray} 只能与 --baseline-live/--resolve-live/--clear-orphans-live 一起用" if stray else None
    if other_output:
        return "管理命令不接受 --output/--out/--json（页面由入口决定）"
    return None


def run_admin(a, page: str, wait_s: float, env: Mapping[str, str] | None = None) -> int:
    """入口的三个管理命令；只看 page（由入口决定，不接受 --page）。返回退出码。"""
    if a.baseline_live:
        if a.live_run or a.mismatch or a.live_action or a.live_backup or a.live_ticket:
            print("REFUSE: --baseline-live 只接受 --allow-absent、--consent", file=sys.stderr)
            return 2
        res = baseline_page(page, allow_absent=a.allow_absent, consent=a.consent, wait_s=wait_s, env=env)
    elif a.resolve_live:
        if a.allow_absent:
            print("REFUSE: --resolve-live 不接受 --allow-absent", file=sys.stderr)
            return 2
        res = resolve_page(page, run_arg=a.live_run, mismatch=a.mismatch, action=a.live_action or "",
                           backup_id=a.live_backup, ticket_id=a.live_ticket, consent=a.consent, wait_s=wait_s,
                           env=env)
    else:
        if a.live_run or a.mismatch or a.live_action or a.live_backup or a.allow_absent:
            print("REFUSE: --clear-orphans-live 只接受 --ticket 或 --consent", file=sys.stderr)
            return 2
        res = clear_orphans_page(page, ticket_id=a.live_ticket, consent=a.consent, wait_s=wait_s, env=env)
    for w in res.warn:
        print(f"WARN: {w}", file=sys.stderr)
    return res.rc
