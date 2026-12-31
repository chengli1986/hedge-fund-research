#!/usr/bin/python3
"""T6: the EC2 end of the Mac Mini handoff channel (TASKBOOK §4.8; standard library only).

Run as the forced command of ONE dedicated SSH key in ~/.ssh/authorized_keys
(registered by the user, §8 item 2), e.g.

    restrict,command="/usr/bin/python3 -I /home/ubuntu/hedge-fund-research/scripts/gmia-handoff-receive.py" ssh-ed25519 AAAA... gmia-mini

The Mini's requested command arrives in SSH_ORIGINAL_COMMAND and must be one
of the verbs below, word for word; anything else is refused. Nothing is
executed from the request, and every path is built here from checked ids:

    snapshot-latest                 print the newest READY snapshot id
    snapshot-get <snapshot_id>      tar of that snapshot directory on stdout
    content-get                     stdin: JSON list of "<16 hex>.txt" names (<= 5000);
                                    stdout: tar of those content/ files that exist
    batch-put <batch_id>            stdin: tar of one batch; stored under
                                    inbox/incoming/<batch_id> only if it unpacks
                                    cleanly and carries DONE
    report-put <task> <run_id>      stdin: tar of a task's receipt + outputs
                                    (must hold receipt.json) -> inbox/reports/<task>/<run_id>
    acks-get                        stdout: every ack, one JSON object per line

Uploads unpack into a dot-named temp directory (the importer skips those),
accept only regular files and directories with plain relative names (no
absolute paths, "..", links or devices), are capped in size and count, and
are renamed into place last. The last stdout line of an upload is
"OK ...", "ACK <status>" (already decided; the Mini may drop its copy) or
"REFUSED: <why>" (exit 1).
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import sys
import tarfile
from pathlib import Path

ROOT = Path.home() / "gmia-handoff"
CONTENT_DIR = Path(__file__).resolve().parent.parent / "content"

SNAPSHOT_ID_RE = re.compile(r"\AS\d{8}-\d{2}\Z")
BATCH_ID_RE = re.compile(r"\AB-S\d{8}-\d{2}-(main|recovery)-\d{2}\Z")
CONTENT_NAME_RE = re.compile(r"\A[0-9a-f]{16}\.txt\Z")
RUN_ID_RE = re.compile(r"\A\d{8}T\d{6}Z\Z")
REPORT_TASKS = ("gmia-fetch", "gmia-nightly-test", "gmia-fetcher-health",
                "gmia-content-audit", "gmia-ab-gate",
                "gmia-candidate-assist")

MAX_BATCH_BYTES = 256 * 1024 * 1024
MAX_BATCH_FILES = 20000
MAX_REPORT_BYTES = 32 * 1024 * 1024
MAX_REPORT_FILES = 200
MAX_CONTENT_NAMES = 5000
MAX_REQUEST_BYTES = 1024 * 1024


class Refused(Exception):
    pass


def _safe_rel(rel: str) -> bool:
    parts = rel.split("/")
    return (bool(rel) and not rel.startswith("/") and "\\" not in rel and "\x00" not in rel
            and all(p not in ("", ".", "..") for p in parts) and len(rel) <= 200)


def _tar_dir(src: Path, out) -> None:
    with tarfile.open(fileobj=out, mode="w|") as tar:
        for p in sorted(src.rglob("*")):
            if p.is_symlink() or not p.is_file():
                continue
            rel = str(p.relative_to(src))
            info = tarfile.TarInfo(rel)
            info.size = p.stat().st_size
            info.mode = 0o444
            with p.open("rb") as f:
                tar.addfile(info, f)


class _Capped:
    """A read-only stream that refuses to give more than `limit` bytes: tar
    extension headers are read before a member is seen, so the budget has to
    hold on the raw input as well (T11 r2-07)."""

    def __init__(self, raw, limit: int):
        self.raw, self.left = raw, limit

    def read(self, n: int = -1) -> bytes:
        want = self.left + 1 if n is None or n < 0 else min(n, self.left + 1)
        data = self.raw.read(want)
        self.left -= len(data)
        if self.left < 0:
            raise Refused("upload too large")
        return data


def unpack(stream, dest: Path, max_bytes: int, max_files: int) -> int:
    """Unpack a tar stream into the empty directory `dest`; Refused on anything odd."""
    total = 0
    count = 0
    made: set[str] = set()
    # Raw input: the file data plus headers and padding for every member.
    stream = _Capped(stream, max_bytes + 1024 * (max_files + 8))
    try:
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            for member in tar:
                name = member.name.rstrip("/") if member.isdir() else member.name
                if name.startswith("./"):
                    name = name[2:]
                if not _safe_rel(name):
                    raise Refused(f"unsafe name in upload: {member.name!r}")
                # Every member -- directories too -- counts against the
                # budget, with 512 bytes for its header (T11 r1-16).
                # Implicit parent directories count as members too (r2-07).
                parts = name.split("/")
                new_dirs = {"/".join(parts[:i]) for i in range(1, len(parts))} - made
                made |= new_dirs | ({name} if member.isdir() else set())
                count += 1 + len(new_dirs)
                total += 512 * (1 + len(new_dirs)) + (member.size if member.isfile() else 0)
                if count > max_files or total > max_bytes:
                    raise Refused("upload too large")
                if member.isdir():
                    (dest / name).mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isfile():
                    raise Refused(f"not a regular file: {member.name!r}")
                target = dest / name
                target.parent.mkdir(parents=True, exist_ok=True)
                # O_NOFOLLOW|O_EXCL: no link and no second copy of a name.
                fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
                with os.fdopen(fd, "wb") as out:
                    src = tar.extractfile(member)
                    shutil.copyfileobj(src, out)
                    out.flush()
                    os.fsync(out.fileno())
    except tarfile.TarError as exc:
        raise Refused(f"not a readable tar stream: {exc}") from None
    except FileExistsError:
        raise Refused("a name appears twice in the upload") from None
    return count


def _registry_status(root: Path, bid: str) -> str | None:
    try:
        reg = json.loads((root / "state" / "batches.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    return (reg.get(bid) or {}).get("status")


def batch_put(root: Path, bid: str, stream, out) -> None:
    status = _registry_status(root, bid)
    if status in ("imported", "disabled"):
        out.write(f"ACK {status}\n")
        return
    incoming = root / "inbox" / "incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    final = incoming / bid
    if final.exists():
        out.write("OK already waiting for import\n")
        return
    tmp = incoming / f".partial-{bid}-{os.getpid()}"
    tmp.mkdir()
    try:
        n = unpack(stream, tmp, MAX_BATCH_BYTES, MAX_BATCH_FILES)
        if not (tmp / "DONE").is_file() or not (tmp / "manifest.json").is_file():
            raise Refused("upload has no DONE marker or manifest.json")
        os.rename(str(tmp), str(final))
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    out.write(f"OK received {bid} ({n} files)\n")


RECEIPT_FIELDS = ("task", "run_id", "started_at", "finished_at", "exit_code", "timed_out",
                  "mini_code_sha", "purpose", "epoch")
# What a successful run of each task must send besides its receipt (T11 r1-18).
REQUIRED_ON_SUCCESS = {
    "gmia-fetcher-health": ("site-probe.json",),
    "gmia-ab-gate": ("ab-gate.jsonl",),
    "gmia-content-audit": ("content-audit-*.json|baseline/*.txt",),
    "gmia-candidate-assist": ("assist.json",),
}


def _check_receipt(rec, task: str, run_id: str, tmp: Path) -> None:
    """Refuse a report EC2 could not use, so the Mini keeps it and re-sends a
    fixed one under a new run id -- never an OK for a report missing its file."""
    if not isinstance(rec, dict):
        raise Refused("receipt.json is not an object")
    missing = [k for k in RECEIPT_FIELDS if k not in rec]
    if missing:
        raise Refused(f"receipt lacks {missing}")
    if rec["task"] != task or rec["run_id"] != run_id:
        raise Refused("receipt task/run_id differ from the command's")
    if rec["purpose"] not in ("live", "shadow") or not _is_int(rec["epoch"]):
        raise Refused("receipt purpose/epoch invalid")
    if not (rec["exit_code"] is None or _is_int(rec["exit_code"])) \
            or not isinstance(rec["timed_out"], bool):
        raise Refused("receipt exit_code must be an integer and timed_out a boolean")
    for k in ("started_at", "finished_at"):
        if not _is_aware_iso(rec[k]):
            raise Refused(f"receipt {k} must be an ISO time with a time zone")
    if rec["exit_code"] == 0 and not rec["timed_out"]:
        for need in REQUIRED_ON_SUCCESS.get(task, ()):
            if not any(p.is_file() and not p.is_symlink()
                       for alt in need.split("|") for p in tmp.glob(alt)):
                raise Refused(f"a successful {task} run must send {need}")
    if task == "gmia-fetcher-health" and (tmp / "site-probe.json").is_file():
        try:
            data = json.loads((tmp / "site-probe.json").read_text(encoding="utf-8"))
        except ValueError:
            raise Refused("site-probe.json does not parse") from None
        if (not isinstance(data, dict) or not isinstance(data.get("per_source", {}), dict)
                or not isinstance(data.get("per_candidate", {}), dict)
                or not all(isinstance(v, dict) for v in data.get("per_source", {}).values())
                or not isinstance(data.get("runtime_s", 0), (int, float))
                or isinstance(data.get("runtime_s", 0), bool)):
            raise Refused("site-probe.json: per_source/per_candidate must be objects of "
                          "objects and runtime_s a number")


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_aware_iso(v) -> bool:
    from datetime import datetime
    try:
        return isinstance(v, str) and datetime.fromisoformat(v).tzinfo is not None
    except ValueError:
        return False


def _fsync_dir(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def report_put(root: Path, task: str, run_id: str, stream, out) -> None:
    base = root / "inbox" / "reports" / task
    base.mkdir(parents=True, exist_ok=True)
    final = base / run_id
    if final.exists():
        out.write("OK already received\n")
        return
    tmp = base / f".partial-{run_id}-{os.getpid()}"
    tmp.mkdir()
    try:
        n = unpack(stream, tmp, MAX_REPORT_BYTES, MAX_REPORT_FILES)
        receipt = tmp / "receipt.json"
        if not receipt.is_file():
            raise Refused("report has no receipt.json")
        try:
            rec = json.loads(receipt.read_text(encoding="utf-8"))
        except ValueError:
            raise Refused("receipt.json does not parse") from None
        _check_receipt(rec, task, run_id, tmp)
        os.rename(str(tmp), str(final))
        _fsync_dir(base)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    out.write(f"OK received {task} {run_id} ({n} files)\n")


def latest_snapshot(root: Path) -> str | None:
    import hashlib
    d = root / "outbox" / "snapshots"
    if not d.is_dir():
        return None
    for p in sorted((p for p in d.iterdir() if SNAPSHOT_ID_RE.match(p.name)),
                    key=lambda p: p.name, reverse=True):
        try:
            want = (p / "READY").read_text(encoding="ascii").strip()
            if hashlib.sha256((p / "manifest.json").read_bytes()).hexdigest() == want:
                return p.name
        except OSError:
            continue
    return None


def content_get(stream, out, content_dir: Path) -> None:
    raw = stream.read(MAX_REQUEST_BYTES + 1)
    if len(raw) > MAX_REQUEST_BYTES:
        raise Refused("request too large")
    try:
        names = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise Refused("request is not a JSON list") from None
    if not isinstance(names, list) or len(names) > MAX_CONTENT_NAMES:
        raise Refused(f"request must be a list of at most {MAX_CONTENT_NAMES} names")
    for n in names:
        if not isinstance(n, str) or not CONTENT_NAME_RE.match(n):
            raise Refused(f"bad content name: {n!r}")
    with tarfile.open(fileobj=out, mode="w|") as tar:
        for n in sorted(set(names)):
            p = content_dir / n
            if p.is_symlink() or not p.is_file():
                continue
            info = tarfile.TarInfo(n)
            info.size = p.stat().st_size
            info.mode = 0o444
            with p.open("rb") as f:
                tar.addfile(info, f)


def acks_get(root: Path, out) -> None:
    d = root / "outbox" / "acks"
    if not d.is_dir():
        return
    for p in sorted(d.glob("*.json")):
        if BATCH_ID_RE.match(p.stem):
            out.write(json.dumps(json.loads(p.read_text(encoding="utf-8")), ensure_ascii=False) + "\n")


def dispatch(command: str, stdin, stdout_bin, root: Path = ROOT, content_dir: Path = CONTENT_DIR) -> int:
    """Run one request. stdin/stdout_bin are binary streams."""
    text = io.TextIOWrapper(stdout_bin, encoding="utf-8", write_through=True)
    words = command.split(" ") if command else []
    try:
        if words == ["snapshot-latest"]:
            sid = latest_snapshot(root)
            if sid is None:
                raise Refused("no ready snapshot")
            text.write(sid + "\n")
        elif len(words) == 2 and words[0] == "snapshot-get" and SNAPSHOT_ID_RE.match(words[1]):
            src = root / "outbox" / "snapshots" / words[1]
            if not (src / "READY").is_file():
                raise Refused("no such ready snapshot")
            _tar_dir(src, stdout_bin)
        elif words == ["content-get"]:
            content_get(stdin, stdout_bin, content_dir)
        elif len(words) == 2 and words[0] == "batch-put" and BATCH_ID_RE.match(words[1]):
            batch_put(root, words[1], stdin, text)
        elif (len(words) == 3 and words[0] == "report-put" and words[1] in REPORT_TASKS
              and RUN_ID_RE.match(words[2])):
            report_put(root, words[1], words[2], stdin, text)
        elif words == ["acks-get"]:
            acks_get(root, text)
        else:
            raise Refused("unknown request")
    except Refused as exc:
        text.write(f"REFUSED: {exc}\n")
        return 1
    except Exception as exc:  # noqa: BLE001 -- the client only needs the reason
        text.write(f"REFUSED: internal error: {type(exc).__name__}\n")
        print(f"gmia-handoff-receive: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        text.flush()
        text.detach()
    return 0


def main() -> int:
    os.umask(0o027)
    command = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    return dispatch(command, sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    sys.exit(main())
