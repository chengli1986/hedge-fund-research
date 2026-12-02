#!/usr/bin/env python3
"""livepub 写端共用的文件与进程小工具（P1b）。

- 写文件一律：同目录临时文件（O_EXCL|O_NOFOLLOW）→ 写 → fsync → rename → fsync 目录 → 读回逐字节核对。
- JSON 一律 ASCII、sort_keys、拒绝重复键。
- 持锁证明：/proc/self/fdinfo/<fd> 的 lock 行须是 FLOCK WRITE，且设备号＋inode 等于锁文件（设计 §2.2）；
  不用「对自己的 fd 再试 LOCK_NB」作证明。
- 进程身份：pid 连同 /proc/<pid>/stat 第 22 列（启动时刻，jiffies）一起记，防 pid 复用。
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import stat as _stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


class LockProofError(Exception):
    """持锁证明无效（调用方映射为 2）。"""


class WriteError(OSError):
    """原子写或读回失败。"""


# ---------------------------------------------------------------- 时间

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso(s: str) -> datetime:
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError(f"no tz: {s!r}")
    return t


# ---------------------------------------------------------------- JSON

def _no_dup(pairs):
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


def dumps(obj: Any, indent: int | None = 1) -> bytes:
    return (json.dumps(obj, ensure_ascii=True, sort_keys=True, indent=indent,
                       separators=(",", ": ") if indent is not None else (",", ":")) + "\n").encode("ascii")


def loads(data: bytes) -> Any:
    return json.loads(data.decode("ascii"), object_pairs_hook=_no_dup)


def dumps_line(obj: Any) -> bytes:
    """记录行：一行 ASCII JSON，以 \\n 结尾。"""
    return dumps(obj, indent=None)


# ---------------------------------------------------------------- 文件

def fsync_dir(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_regular(p: Path, limit: int = 64 << 20) -> bytes:
    """只读普通文件（O_NOFOLLOW|O_NONBLOCK，fstat 是普通文件，超长拒绝）。不存在 → FileNotFoundError。"""
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not _stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, f"{p} 不是普通文件")
        chunks, n = [], 0
        while True:
            b = os.read(fd, 1 << 20)
            if not b:
                break
            n += len(b)
            if n > limit:
                raise OSError(errno.EFBIG, f"{p} 超过 {limit} 字节")
            chunks.append(b)
        return b"".join(chunks)
    finally:
        os.close(fd)


def read_or_none(p: Path, limit: int = 64 << 20) -> bytes | None:
    try:
        return read_regular(p, limit)
    except FileNotFoundError:
        return None


def write_new_file(p: Path, data: bytes, mode: int = 0o600, *, exact_mode: bool = False) -> None:
    """建一个原本不存在的文件（O_EXCL），写入并 fsync（不 fsync 目录，由调用方决定）。
    exact_mode：创建后 fchmod 成 mode，不受调用方 umask 影响（线上文件要别的 UID 能读；r1 D-04）。"""
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        if exact_mode:
            os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            k = os.write(fd, view)
            view = view[k:]
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(p: Path, data: bytes, mode: int = 0o600) -> None:
    """临时文件 → fsync → rename → fsync 目录 → 读回。任何一步失败抛 OSError；rename 前失败会删掉临时文件。"""
    p = Path(p)
    tmp = p.parent / f".{p.name}.tmp.{os.getpid()}"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    try:
        write_new_file(tmp, data, mode)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    fsync_dir(p.parent)
    back = read_regular(p, max(len(data) + 1, 1 << 20))
    if back != data:
        raise WriteError(errno.EIO, f"{p} 读回与写入不符")


def atomic_write_json(p: Path, obj: Any) -> bytes:
    data = dumps(obj)
    atomic_write(p, data)
    return data


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(p: Path) -> str | None:
    """普通文件的 sha256；不存在 → None；其他错误原样抛出。"""
    b = read_or_none(p, 1 << 34)
    return None if b is None else sha256_bytes(b)


def ensure_dir_chain(top: Path, target: Path, mode: int = 0o700) -> None:
    """从 top（须已存在）往下逐级建到 target：每建一级就 fsync 它的父目录（设计 §2.3、L-28）。
    已存在的级别只核对：必须是真目录（不是链接）。"""
    top, target = Path(top), Path(target)
    rel = target.relative_to(top)
    cur = top
    st = os.lstat(cur)
    if not _stat.S_ISDIR(st.st_mode):
        raise OSError(errno.ENOTDIR, f"{cur} 不是目录")
    for part in rel.parts:
        nxt = cur / part
        try:
            st = os.lstat(nxt)
        except FileNotFoundError:
            os.mkdir(nxt, mode)
            fsync_dir(cur)
            st = os.lstat(nxt)
        if not _stat.S_ISDIR(st.st_mode):
            raise OSError(errno.ENOTDIR, f"{nxt} 不是目录（或是链接）")
        cur = nxt


# ---------------------------------------------------------------- 锁

def open_lock(p: Path, create: bool = True) -> int:
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
    if create:
        flags |= os.O_CREAT
    fd = os.open(p, flags, 0o600)
    if not _stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(errno.EINVAL, f"{p} 不是普通文件")
    return fd


def flock_wait(fd: int, wait_s: float, shared: bool = False) -> bool:
    """在 wait_s 秒内拿到锁 → True；超时 → False。wait_s=0 等于非阻塞试一次。"""
    op = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        try:
            fcntl.flock(fd, op)
            return True
        except OSError as e:
            if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                raise
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def fd_holds_write_lock(fd: int, lock: Path) -> None:
    """本进程的 fd 持有 lock 的 FLOCK 写锁（看 /proc/self/fdinfo），否则抛 LockProofError。"""
    try:
        st_fd = os.fstat(fd)
        st_lock = os.stat(lock)
        info = Path(f"/proc/self/fdinfo/{fd}").read_text()
    except OSError as e:
        raise LockProofError(f"持锁证明无效：fd {fd} 或锁文件 {lock} 不可用（{e}）") from e
    if (st_fd.st_dev, st_fd.st_ino) != (st_lock.st_dev, st_lock.st_ino):
        raise LockProofError(f"持锁证明无效：fd {fd} 不是锁文件 {lock}")
    for line in info.splitlines():
        if not line.startswith("lock:"):
            continue
        tok = line.split()
        if len(tok) < 7 or tok[2] != "FLOCK" or tok[4] != "WRITE":
            continue
        try:
            maj, mnr, ino = tok[6].split(":")
            same = (int(maj, 16) == os.major(st_lock.st_dev) and int(mnr, 16) == os.minor(st_lock.st_dev)
                    and int(ino) == st_lock.st_ino)
        except ValueError:
            continue
        if same:
            return
    raise LockProofError(f"持锁证明无效：fd {fd} 上没有 {lock.name} 的 FLOCK 写锁")


def lock_proof_from_env(env: Mapping[str, str], var: str, lock: Path) -> int:
    s = env.get(var, "")
    if not s.isdigit():
        raise LockProofError(f"缺持锁证明 {var}")
    fd = int(s)
    fd_holds_write_lock(fd, lock)
    return fd


# ---------------------------------------------------------------- 进程

def pid_start(pid: int) -> str | None:
    """/proc/<pid>/stat 第 22 列（进程启动时刻）；进程不在或读不出 → None。"""
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return None
    try:
        rest = raw[raw.rindex(b")") + 2:].split()
        return rest[19].decode("ascii")
    except (ValueError, IndexError):
        return None


def pid_alive(pid: int, start: str | None) -> bool:
    """pid 还在且启动时刻相同（start 为 None 时只看 pid 是否在）。"""
    s = pid_start(pid)
    if s is None:
        return False
    return start is None or s == start


def ancestors(pid: int | None = None) -> set[int]:
    """pid（默认自己）及其全部祖先。"""
    out: set[int] = set()
    cur = os.getpid() if pid is None else pid
    while cur > 0 and cur not in out:
        out.add(cur)
        try:
            raw = Path(f"/proc/{cur}/stat").read_bytes()
            cur = int(raw[raw.rindex(b")") + 2:].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return out


def iter_procs():
    """(pid, argv 列表, cwd 或 None, comm)；读不出的进程跳过。"""
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            argv = [a.decode("utf-8", "replace") for a in
                    Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0") if a]
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
        except OSError:
            continue
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            cwd = None
        yield pid, argv, cwd, comm
