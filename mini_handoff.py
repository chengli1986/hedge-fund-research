#!/usr/bin/env python3
"""T7-T9: the Mac Mini end of the GMIA fetch handoff (docs/mini-migration/).

EC2 stays the only writer of data/articles.jsonl and content/ (TASKBOOK §4.1).
Each night the Mini takes EC2's snapshot, runs stages 0/1/1b/2 on a private
copy, and returns what changed as a batch (HANDOFF_CONTRACT §3). Five other
tasks (nightly regression, health probe, candidate assist, content audit,
A/B gate) run here too and send a receipt each (§5). Every fetch is in
compliance mode (gmia_compliance: GMIA_COMPLIANT=1, a headful browser,
GMIA_RUN_ENV=mini).

    python3 mini_handoff.py fetch                    # 03:45 BJT: stages 0-2 -> batch
    python3 mini_handoff.py nightly-test             # 03:30 BJT
    python3 mini_handoff.py health                   # 04:30 BJT: site-side probe
    python3 mini_handoff.py candidate-assist         # 05:10 BJT: pages EC2 was refused (DISCOVERY-FALLBACK)
    python3 mini_handoff.py content-audit [--accept ID ...]   # Sun 06:05 BJT
    python3 mini_handoff.py ab-gate                  # Mon 07:20 BJT
    python3 mini_handoff.py push                     # resend whatever is still unacknowledged

Layout under MINI_ROOT (default ~/gmia-mini, GMIA_MINI_ROOT overrides):

    repo/                    clone of this repository; stages run `git archive` of
                             GMIA_CODE_REF (default origin/main), never the work tree
    snapshots/<sid>/         EC2 snapshots, verified before they are renamed in
    content-mirror/          EC2's content/ as listed by the newest snapshot
    runs/<sid>/              one fetch run: code/ (code + snapshot data), base.jsonl,
                             after-stage1.jsonl, run.json -- kept until sealed and old
    tasks/<task>/<run_id>/   a T9 task's scratch copy, deleted after the run
    outbox/<batch_id>/       sealed batches until EC2 acknowledges them
    reports/<task>/<run_id>/ receipt packages until EC2 answers OK
    state/                   locks, push counts, last entrypoint check, A/B history
    logs/                    one log per run

Configuration comes from the environment (the launchd plist sets it):
GMIA_EC2 (user@host), GMIA_SSH_KEY (the dedicated key, §8-2), GMIA_CODE_REF,
PLAYWRIGHT_BROWSERS_PATH, GMIA_MSCI_DIR, GMIA_COMPLIANT=1, GMIA_HEADFUL=1.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import handoff_common as hc

DEFAULT_MINI_ROOT = Path.home() / "gmia-mini"
DEFAULT_CODE_REF = "origin/main"

SNAPSHOT_KEEP = 7
RUN_KEEP_DAYS = 3
WARN_PUSH_NIGHTS = 3             # nights EC2 answered without acknowledging: logged loudly
BATCH_PUT_TIMEOUT_S = 300
BACKLOG_BUDGET_S = 300           # all older batches together, per push
CONTENT_CHUNK = 5000             # receiver limit for content-get
FETCH_BUDGET_MIN = 32            # 03:45 + 32 min leaves 8 min before the 04:25 cut-off
SKIPPED = 255                    # a stage that did not run (its predecessor failed)
TIMED_OUT = 124
STAGE_LOG_TAIL = 2000
SUCCESS_STATUSES = ("ok", "metadata_only")
LISTING_KEYS = ("url", "title", "date", "date_raw", "summary", "category", "gsam_summary")
ROW_TEXT_KEYS = ("title", "date", "date_raw", "date_listed", "source_name")
CONTENT_NAME_RE = re.compile(r"\A[0-9a-f]{16}\.txt\Z")

# Exit codes of the commands (and of the receipts they send).
RC_OK, RC_STAGE, RC_CONFIG, RC_NO_SNAPSHOT, RC_PUSH, RC_NO_OUTPUT = 0, 1, 2, 3, 4, 5

# EC2's cron-wrapper timeouts (ec2-health 12-20); the probe must be back before
# EC2's 04:50 health page, 20 minutes after it starts.
TASK_TIMEOUT_S = {"gmia-nightly-test": 450, "gmia-fetcher-health": 1080,
                  "gmia-content-audit": 1200, "gmia-ab-gate": 600,
                  "gmia-candidate-assist": 1800}     # 1500 s budget inside (DISCOVERY-FALLBACK §4.1③)


class HandoffError(Exception):
    """Something the run cannot get past; the message goes into the log."""


def mini_root() -> Path:
    env = os.environ.get("GMIA_MINI_ROOT")
    return Path(env) if env else DEFAULT_MINI_ROOT


def log(msg: str) -> None:
    print(f"[{hc.now_iso()}] {msg}", flush=True)


# Why a run failed, in one line after the exit line ("reason: ..."): the jobs
# board shows it under a red job (jobs-board PR #21; user 12-21).
_REASONS: list[str] = []
REASON_MAX = 100
_REASON_LINE = re.compile(r"^\s*(✗|FAILED |E\s{2,}|\S*(Error|Exception)\b)|\[ERROR\]|\b\d+ failed\b")
_STAMP = re.compile(r"^(\[[^\]]*\]\s*|\d{4}-\d\d-\d\d[ T][\d:,.]+\s*)+")


def note_reason(text: str) -> None:
    text = " ".join(str(text).split())
    if text and text not in _REASONS:
        _REASONS.append(text)


def reason_from_log(path: Path, limit: int = 2) -> str:
    """The last lines in a stage log that say what went wrong."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, f.seek(0, 2) - 256 * 1024))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    picked: list[str] = []
    for line in reversed(lines):  # the end of the log is nearest the failure
        if _REASON_LINE.search(line):
            line = " ".join(_STAMP.sub("", line.strip()).split())
            if line and line not in picked:
                picked.append(line)
            if len(picked) >= limit:
                break
    return "; ".join(reversed(picked))


def reason_line(rc: int) -> str:
    text = "; ".join(_REASONS) or f"exit {rc}, no cause recorded"
    text = re.sub(r"https?://([^/\s?#]+)\S*", r"\1", text)  # a URL shows as its host only
    return text if len(text) <= REASON_MAX else text[:REASON_MAX - 1] + "…"


def utc_run_id(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def fresh_run_id(root: Path, task: str) -> str:
    """A run id this task has not used: EC2 files a second report under the
    same id as already received (§5), so two runs in one second must differ."""
    mark = root / "state" / f"last-run-id-{task}"
    last = mark.read_text().strip() if mark.is_file() else ""
    rid = utc_run_id()
    while rid <= last:
        time.sleep(0.2)
        rid = utc_run_id()
    mark.parent.mkdir(parents=True, exist_ok=True)
    mark.write_text(rid)
    return rid


# ------------------------------------------------------------------ channel

class SshChannel:
    """The dedicated key's forced command on EC2 (scripts/gmia-handoff-receive.py)."""

    def __init__(self, target: str, key: str):
        self.target, self.key = target, key

    def call(self, command: str, data: bytes = b"", timeout: float = 900) -> tuple[int, bytes]:
        argv = ["ssh", "-i", self.key, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=30", self.target, command]
        try:
            p = subprocess.run(argv, input=data, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return TIMED_OUT, b""
        if p.returncode not in (0, 1):
            log(f"ssh {command.split(' ')[0]}: exit {p.returncode}: "
                f"{p.stderr.decode('utf-8', 'replace')[-300:]}")
        return p.returncode, p.stdout


def channel_from_env() -> SshChannel:
    target, key = os.environ.get("GMIA_EC2"), os.environ.get("GMIA_SSH_KEY")
    if not target or not key:
        raise HandoffError("GMIA_EC2 and GMIA_SSH_KEY must be set")
    return SshChannel(target, key)


def _last_line(out: bytes) -> str:
    lines = out.decode("utf-8", "replace").strip().splitlines()
    return lines[-1].strip() if lines else ""


# ------------------------------------------------------------------ tar

def _safe_rel(rel: str) -> bool:
    parts = rel.split("/")
    return (bool(rel) and not rel.startswith("/") and "\\" not in rel and "\x00" not in rel
            and all(p not in ("", ".", "..") for p in parts))


def extract_tar(data: bytes, dest: Path) -> list[str]:
    """Unpack `data` into the empty directory `dest`: regular files and
    directories with plain relative names only. Returns the file names."""
    names = []
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        members = tar.getmembers()
        for m in members:
            name = m.name[2:] if m.name.startswith("./") else m.name
            name = name.rstrip("/") if m.isdir() else name
            if not _safe_rel(name) or not (m.isfile() or m.isdir()):
                raise HandoffError(f"unsafe tar member {m.name!r}")
            m.name = name
            if m.isfile():
                names.append(name)
        tar.extractall(dest, members=members, filter="data")
    return names


def tar_dir(src: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for p in sorted(src.rglob("*")):
            if p.is_symlink() or not p.is_file():
                continue
            info = tarfile.TarInfo(str(p.relative_to(src)))
            info.size = p.stat().st_size
            info.mode = 0o444
            with p.open("rb") as f:
                tar.addfile(info, f)
    return buf.getvalue()


# ------------------------------------------------------------------ snapshot + content mirror

def verify_snapshot(d: Path, sid: str) -> dict:
    """The snapshot's manifest after READY and every file check out; HandoffError otherwise."""
    try:
        mbytes = (d / "manifest.json").read_bytes()
        ready = (d / "READY").read_text(encoding="ascii").strip()
    except OSError as exc:
        raise HandoffError(f"snapshot {sid}: no manifest/READY ({exc})") from None
    if ready != hc.sha256_bytes(mbytes):
        raise HandoffError(f"snapshot {sid}: READY does not match manifest.json")
    manifest = json.loads(mbytes)
    if manifest.get("snapshot_id") != sid or manifest.get("purpose") not in ("shadow", "live") \
            or not isinstance(manifest.get("epoch"), int):
        raise HandoffError(f"snapshot {sid}: manifest id/purpose/epoch wrong")
    files = manifest.get("files") or {}
    for rel, meta in files.items():
        p = d / rel
        if not _safe_rel(rel) or p.is_symlink() or not p.is_file():
            raise HandoffError(f"snapshot {sid}: {rel} missing")
        if p.stat().st_size != meta.get("bytes") or hc.sha256_file(p) != meta.get("sha256"):
            raise HandoffError(f"snapshot {sid}: {rel} does not match its manifest entry")
    extra = {str(p.relative_to(d)) for p in d.rglob("*") if p.is_file()} \
        - set(files) - {"manifest.json", "READY"}
    if extra:
        raise HandoffError(f"snapshot {sid}: unlisted files {sorted(extra)[:3]}")
    if "articles.jsonl" not in files or "sources.json" not in files:
        raise HandoffError(f"snapshot {sid}: articles.jsonl or sources.json missing")
    return manifest


def fetch_snapshot(ch, root: Path) -> tuple[str, Path, dict]:
    """The newest READY snapshot, downloaded to a temp dir, verified, renamed in.
    One process at a time: tasks woken together share the temp dir (r1-11)."""
    try:
        with hc.exclusive_lock(root / "state" / "snapshot.lock", timeout=900):
            return _fetch_snapshot(ch, root)
    except TimeoutError:
        raise HandoffError("another process has been fetching a snapshot for 15 minutes") from None


def _fetch_snapshot(ch, root: Path) -> tuple[str, Path, dict]:
    rc, out = ch.call("snapshot-latest", timeout=120)
    sid = _last_line(out)
    if rc != 0 or not hc.SNAPSHOT_ID_RE.match(sid):
        raise HandoffError(f"snapshot-latest: exit {rc}: {sid[:200]}")
    snaps = root / "snapshots"
    final = snaps / sid
    if final.is_dir():
        return sid, final, verify_snapshot(final, sid)
    rc, data = ch.call(f"snapshot-get {sid}", timeout=1200)
    if rc != 0:
        raise HandoffError(f"snapshot-get {sid}: exit {rc}: {_last_line(data)[:200]}")
    tmp = snaps / f".tmp-{sid}"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        extract_tar(data, tmp)
        manifest = verify_snapshot(tmp, sid)
        tmp.rename(final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    hc.fsync_dir(snaps)
    _prune_snapshots(snaps)
    log(f"snapshot {sid} verified ({manifest.get('store_rows')} rows, "
        f"purpose={manifest['purpose']}, epoch={manifest['epoch']})")
    return sid, final, manifest


def _prune_snapshots(snaps: Path, keep: int = SNAPSHOT_KEEP) -> None:
    have = sorted((p for p in snaps.iterdir() if hc.SNAPSHOT_ID_RE.match(p.name)),
                  key=lambda p: hc.snapshot_key(p.name))
    for p in have[:-keep]:
        shutil.rmtree(p, ignore_errors=True)


def latest_local_snapshot(root: Path) -> tuple[str, Path, dict] | None:
    snaps = root / "snapshots"
    if not snaps.is_dir():
        return None
    for p in sorted((p for p in snaps.iterdir() if hc.SNAPSHOT_ID_RE.match(p.name)),
                    key=lambda p: hc.snapshot_key(p.name), reverse=True):
        try:
            return p.name, p, verify_snapshot(p, p.name)
        except (HandoffError, ValueError):
            continue
    return None


def sync_mirror(ch, root: Path, snap: Path) -> int:
    """Make content-mirror/ match the snapshot's content-manifest.json; how many
    files are still missing or wrong (fetched again next night)."""
    try:
        with hc.exclusive_lock(root / "state" / "snapshot.lock", timeout=900):
            return _sync_mirror(ch, root, snap)
    except TimeoutError:
        raise HandoffError("the content mirror has been busy for 15 minutes") from None


def _sync_mirror(ch, root: Path, snap: Path) -> int:
    want = json.loads((snap / "content-manifest.json").read_text(encoding="utf-8"))
    mirror = root / "content-mirror"
    mirror.mkdir(parents=True, exist_ok=True)
    for p in mirror.iterdir():
        if p.name not in want or p.is_symlink() or not p.is_file():
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
            else:
                p.unlink()
    need = sorted(n for n, sha in want.items()
                  if CONTENT_NAME_RE.match(n)
                  and not ((mirror / n).is_file() and hc.sha256_file(mirror / n) == sha))
    for i in range(0, len(need), CONTENT_CHUNK):
        chunk = need[i:i + CONTENT_CHUNK]
        rc, data = ch.call("content-get", json.dumps(chunk).encode("utf-8"), timeout=1200)
        if rc != 0:
            log(f"content-get: exit {rc}: {_last_line(data)[:200]}")
            continue
        tmp = root / "state" / ".content-get"
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            for n in extract_tar(data, tmp):
                if n in want and CONTENT_NAME_RE.match(n) and hc.sha256_file(tmp / n) == want[n]:
                    os.replace(tmp / n, mirror / n)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    missing = sum(1 for n, sha in want.items() if CONTENT_NAME_RE.match(n)
                  and not ((mirror / n).is_file() and hc.sha256_file(mirror / n) == sha))
    if missing:
        log(f"content mirror: {missing} of {len(want)} files still missing or wrong")
    return missing


# ------------------------------------------------------------------ code + working copy

def code_sha(root: Path) -> str:
    repo = root / "repo"
    ref = os.environ.get("GMIA_CODE_REF", DEFAULT_CODE_REF)
    fetched = subprocess.run(["git", "-C", str(repo), "fetch", "-q", "origin"],
                             capture_output=True, text=True, timeout=300)
    if fetched.returncode != 0:
        log(f"git fetch failed ({fetched.stderr.strip()[-200:]}); using the last fetched {ref}")
    out = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", f"{ref}^{{commit}}"],
                         capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise HandoffError(f"cannot resolve {ref} in {repo}: {out.stderr.strip()[-200:]}")
    return out.stdout.strip()


def export_code(root: Path, sha: str, dest: Path) -> None:
    data = subprocess.run(["git", "-C", str(root / "repo"), "archive", "--format=tar", sha],
                          capture_output=True, timeout=300, check=True).stdout
    extract_tar(data, dest)


def _clone_tree(src: Path, dest: Path) -> None:
    """Copy a directory; APFS clones (cp -c) on the Mini, a plain copy elsewhere."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        r = subprocess.run(["cp", "-c", "-R", str(src), str(dest)], capture_output=True)
        if r.returncode == 0:
            return
        shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(src, dest)


def build_workdir(root: Path, snap: Path, sha: str, dest: Path, with_content: bool) -> Path:
    """dest/code: the code at `sha` with the snapshot's data and config laid over it.
    config/sources.json is EC2's live copy, never the repository's (§4.1, r4-09)."""
    code = dest / "code"
    export_code(root, sha, code)
    (code / "data").mkdir(exist_ok=True)
    (code / "logs").mkdir(exist_ok=True)
    shutil.copyfile(snap / "articles.jsonl", code / "data" / "articles.jsonl")
    for name in ("sources.json", "entrypoints.json", "inspection_state.json", "fund_candidates.json"):
        if (snap / name).is_file():
            shutil.copyfile(snap / name, code / "config" / name)
        elif name == "fund_candidates.json":
            (code / "config" / name).unlink(missing_ok=True)    # never the repository's copy
    if (snap / "ab-gate.jsonl").is_file():
        shutil.copyfile(snap / "ab-gate.jsonl", code / "data" / "ab-gate.jsonl")
    base = snap / "audit-baseline"
    if base.is_dir():
        shutil.copytree(base, code / "logs" / "content-audit" / "baseline")
    if with_content:
        shutil.rmtree(code / "content", ignore_errors=True)
        _clone_tree(root / "content-mirror", code / "content")
    return code


def stage_env(root: Path, purpose: str) -> dict:
    """The environment every Mini stage and task runs in (§4.2, HANDOFF_CONTRACT §6).
    The MSCI form is submitted here only once the handoff is live: during the
    shadow trial EC2 still runs production and is the one machine that
    submits (§4.8a)."""
    env = dict(os.environ)
    form = "0" if os.environ.get("GMIA_MSCI_FORM") == "0" or purpose != "live" else "1"
    env.update({"GMIA_COMPLIANT": "1", "GMIA_RUN_ENV": "mini", "PYTHONDONTWRITEBYTECODE": "1",
                "GMIA_MSCI_FORM": form})
    env.setdefault("GMIA_HEADFUL", "1")
    env.setdefault("GMIA_MSCI_DIR", str(Path.home() / "gmia-env" / "msci"))
    return env


def _descendants(pid: int) -> list[int]:
    """Every process below `pid`, by parent links (a browser Playwright starts
    sits in a process group of its own, so killpg alone misses it)."""
    out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True).stdout
    children: dict[int, list[int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, todo = [], [pid]
    while todo:
        for c in children.get(todo.pop(), []):
            if c not in found:
                found.append(c)
                todo.append(c)
    return found


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def kill_tree(p: subprocess.Popen) -> None:
    """SIGTERM the stage's group and every descendant, then SIGKILL whatever is
    left; returns once none of them is alive (or after 30 s)."""
    tree = _descendants(p.pid)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(p.pid, sig)
        for pid in [p.pid, *tree]:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, sig)
        end = time.time() + 15
        while time.time() < end:
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(timeout=0.2)
            if not any(_alive(x) for x in tree) and p.poll() is not None:
                return
        tree = [x for x in tree if _alive(x)] + _descendants(p.pid)


def kill_marked(marker: str) -> int:
    """Kill every process whose command line names `marker` (a stage's own
    TMPDIR: Playwright puts each browser profile there, so a Chromium that was
    reparented away from the stage's tree is still found, review r2-02)."""
    out = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,args="], capture_output=True, text=True).stdout
    me, n = os.getpid(), 0
    for line in out.splitlines():
        pid_s, _, args = line.strip().partition(" ")
        if marker in args and pid_s.isdigit() and int(pid_s) != me:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(int(pid_s), signal.SIGKILL)
                n += 1
    return n


MSCI_PAUSE_NAME = "msci-form-pause.json"     # msci_gate.FORM_PAUSE_NAME


def inherit_msci_pause(snap: Path, env: dict) -> None:
    """EC2's unexpired MSCI pause becomes the Mini's (§4.8a, HANDOFF_CONTRACT §2):
    copied over the local marker when it ends later, under the form lock (so a
    concurrent claim is never overwritten, r3-01); one that cannot be read is a
    pause here too. When this cannot be done the run goes on without the form
    (GMIA_MSCI_FORM=0 in `env`), never with it and never stopped (r3-02)."""
    src = snap / MSCI_PAUSE_NAME
    if not src.is_file():
        return
    now = datetime.now(timezone.utc)

    def until(raw: bytes) -> datetime:
        u = datetime.fromisoformat(json.loads(raw)["until"])
        return u if u.tzinfo else u.replace(tzinfo=timezone.utc)

    try:
        data = src.read_bytes()
        try:
            theirs = until(data)
        except Exception:  # noqa: BLE001 -- unreadable: a pause, never a go-ahead
            data = json.dumps({"since": now.isoformat(timespec="seconds"),
                               "until": (now + timedelta(hours=72)).isoformat(timespec="seconds"),
                               "reason": "EC2's pause marker could not be read"}).encode()
            theirs = until(data)
        if theirs <= now:
            return
        msci = Path(env["GMIA_MSCI_DIR"])
        with hc.exclusive_lock(msci / "msci-form.lock", timeout=150):   # msci_gate.FORM_LOCK_NAME
            local = msci / MSCI_PAUSE_NAME
            try:
                mine = until(local.read_bytes()) if local.is_file() else None
            except Exception:  # noqa: BLE001 -- an unreadable local marker already blocks the form
                return
            if mine is None or theirs > mine:
                hc.write_atomic(local, data)
                log(f"MSCI form pause inherited from EC2 (until {theirs.isoformat()})")
    except Exception as exc:  # noqa: BLE001
        env["GMIA_MSCI_FORM"] = "0"
        log(f"MSCI pause from EC2 not applied ({type(exc).__name__}: {exc}); no form this run")


def run_stage(argv: list[str], cwd: Path, env: dict, deadline: float, log_path: Path,
              stdout_path: Path | None = None) -> tuple[int, bool]:
    """(exit code, timed out). At the deadline the stage, its process group and
    every descendant are killed (r1-06); after any end, whatever still runs from
    the stage's private TMPDIR is killed too (r2-02), before anything is sealed."""
    left = deadline - time.time()
    if left <= 0:
        return TIMED_OUT, True
    tmpdir = Path(cwd).parent / "tmp" / f"{Path(argv[1] if len(argv) > 1 else argv[0]).stem}-{os.getpid()}-{time.time_ns()}"
    tmpdir.mkdir(parents=True, exist_ok=True)
    env = {**env, "TMPDIR": str(tmpdir) + "/"}
    try:
        return _run_stage(argv, cwd, env, left, log_path, stdout_path)
    finally:
        killed = kill_marked(str(tmpdir))
        if killed:
            with open(log_path, "ab") as lf:
                lf.write(f"=== killed {killed} leftover process(es) of the stage\n".encode())
        shutil.rmtree(tmpdir, ignore_errors=True)


def _run_stage(argv, cwd, env, left, log_path, stdout_path) -> tuple[int, bool]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as lf, \
            (open(stdout_path, "wb") if stdout_path else contextlib.nullcontext(lf)) as so:
        lf.write(f"\n=== {' '.join(argv)} ({hc.now_iso()})\n".encode())
        lf.flush()
        p = subprocess.Popen(argv, cwd=cwd, env=env, stdout=so, stderr=lf,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            return p.wait(timeout=left), False
        except subprocess.TimeoutExpired:
            kill_tree(p)
            lf.write(f"=== killed at the deadline ({hc.now_iso()})\n".encode())
            return TIMED_OUT, True


# ------------------------------------------------------------------ batch

def read_rows(path: Path) -> dict[str, dict]:
    """{id: row} of a JSONL store; a line that does not parse is skipped."""
    out: dict[str, dict] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            out[row["id"]] = row
    return out


def compute_results(base: dict, stage1: dict, final: dict, content_dir: Path
                    ) -> tuple[list[dict], dict[str, Path], list[tuple[str, str]]]:
    """(results.jsonl lines, {id: content file to send}, [(id, why left out)]).

    An update carries both field groups as they were in the snapshot (base)
    and as they are now (after). A success the snapshot did not have must
    bring its file (HANDOFF_CONTRACT §3, §4); one whose file is not there is
    sent without its content group, so EC2 keeps what it has and the article
    stays pending."""
    results, files, skipped = [], {}, []
    for aid, row in final.items():
        if not hc.ARTICLE_ID_RE.match(aid):
            skipped.append((aid, "not an article id"))
            continue
        rel = f"content/{aid}.txt"
        f = content_dir / f"{aid}.txt"
        if aid in base:
            b = hc.project(base[aid], hc.WHITELIST)
            a = hc.project(row, hc.WHITELIST)
            if a == b:
                continue
            res = {"op": "update", "id": aid, "base": b, "after": a}
            new_success = (a.get("content_status") in SUCCESS_STATUSES
                           and hc.project(a, hc.CONTENT_FIELDS) != hc.project(b, hc.CONTENT_FIELDS))
            if new_success:
                if a.get("content_path") == rel and f.is_file() and not f.is_symlink():
                    res["content"] = {"file": rel, "sha256": hc.sha256_file(f)}
                    files[aid] = f
                else:
                    skipped.append((aid, "success without its content file; content group not sent"))
                    res["after"] = {**hc.project(b, hc.CONTENT_FIELDS), **hc.project(a, hc.DATE_FIELDS)}
                    if res["after"] == b:
                        continue
            results.append(res)
            continue
        new = {k: v for k, v in row.items() if k in (hc.STAGE1_FIELDS | hc.WHITELIST)}
        for k in ROW_TEXT_KEYS:
            if new.get(k) is None:
                new.pop(k, None)
        if not all(isinstance(new.get(k), str) and new[k] for k in ("source_id", "url", "title")) \
                or not all(isinstance(new[k], str) for k in ROW_TEXT_KEYS if k in new):
            skipped.append((aid, "new row lacks source_id/url/title or has non-text fields"))
            continue
        seen = stage1.get(aid) or row
        listing = {k: seen[k] for k in LISTING_KEYS if isinstance(seen.get(k), str)}
        if "url" not in listing:
            skipped.append((aid, "no listing url"))
            continue
        res = {"op": "new", "id": aid, "listing": listing, "row": new}
        if new.get("content_status") in SUCCESS_STATUSES:
            if new.get("content_path") == rel and f.is_file() and not f.is_symlink():
                res["content"] = {"file": rel, "sha256": hc.sha256_file(f)}
                files[aid] = f
            else:
                skipped.append((aid, "new success without its content file; sent without content"))
                for k in hc.CONTENT_FIELDS:
                    new.pop(k, None)
        results.append(res)
    return results, files, skipped


def _whole_lines(src: Path) -> bytes:
    """The lines of a JSONL ledger that parse: a power cut mid-append leaves a
    torn last line, which would get the whole batch rejected (r1-07)."""
    keep = []
    for line in src.read_bytes().splitlines():
        try:
            json.loads(line)
            keep.append(line)
        except ValueError:
            continue
    return b"".join(line + b"\n" for line in keep)


def side_files(code: Path, validated: bool) -> dict[str, Path | bytes]:
    """The batch's optional side/ files (HANDOFF_CONTRACT §3)."""
    out: dict[str, Path | bytes] = {}
    for rel, src in (("side/content-failures.jsonl", code / "logs" / "content-failures.jsonl"),
                     ("side/refine-dates.jsonl", code / "logs" / "refine-dates.jsonl")):
        if src.is_file():
            data = _whole_lines(src)
            if data:
                out[rel] = data
    for rel, src, wanted in (("side/inspection_state.json", code / "config" / "inspection_state.json", True),
                             ("side/entrypoint-validation.json",
                              code / "logs" / "entrypoint-validation.json", validated)):
        if wanted and src.is_file():
            try:
                if isinstance(json.loads(src.read_text(encoding="utf-8")), dict):
                    out[rel] = src
            except ValueError:
                log(f"{src.name} does not parse; not sent")
    return out


def next_batch_id(root: Path, sid: str, kind: str) -> str:
    taken = {p.name for p in (root / "outbox").iterdir()} if (root / "outbox").is_dir() else set()
    n = 1
    while f"B-{sid}-{kind}-{n:02d}" in taken:
        n += 1
    return f"B-{sid}-{kind}-{n:02d}"


def write_batch(root: Path, bid: str, meta: dict, results: list[dict], contents: dict[str, Path],
                sides: dict[str, Path]) -> Path:
    """Write the batch under a temp name, DONE last, then rename it into outbox/."""
    outbox = root / "outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    tmp = outbox / f".tmp-{bid}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    try:
        files: dict[str, dict] = {}

        def put(rel: str, data: bytes, **extra) -> None:
            hc.write_atomic(tmp / rel, data)           # fsynced, directory too (r1-08)
            files[rel] = {"sha256": hc.sha256_bytes(data), **extra}

        body = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in results)
        put("results.jsonl", body.encode("utf-8"), lines=len(results))
        for aid, src in contents.items():
            put(f"content/{aid}.txt", src.read_bytes())
        for rel, src in sides.items():
            put(rel, src if isinstance(src, bytes) else src.read_bytes())
        for res in results:     # the sha in results.jsonl is the sha of the copy sent
            c = res.get("content")
            if c and files[c["file"]]["sha256"] != c["sha256"]:
                raise HandoffError(f"{c['file']} changed while the batch was written")
        manifest = {"format": hc.FORMAT, "batch_id": bid, **meta, "files": files}
        mbytes = (json.dumps(manifest, sort_keys=True, indent=1) + "\n").encode("utf-8")
        hc.write_atomic(tmp / "manifest.json", mbytes)
        hc.write_atomic(tmp / "DONE", (hc.sha256_bytes(mbytes) + "\n").encode("ascii"))
        tmp.rename(outbox / bid)
        hc.fsync_dir(outbox)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return outbox / bid


def seal_run(root: Path, run: Path, kind: str) -> Path | None:
    """Turn a run directory into a batch of `kind`. A recovery batch is written
    only when the interrupted run left something to send (§4.5 r4-04)."""
    info = hc.read_json(run / "run.json", default={}) or {}
    code = run / "code"
    sid = info["snapshot_id"]
    base = read_rows(run / "base.jsonl")
    stage1 = read_rows(run / "after-stage1.jsonl")
    final = read_rows(code / "data" / "articles.jsonl")
    results, contents, skipped = compute_results(base, stage1, final, code / "content")
    for aid, why in skipped:
        log(f"  {aid}: {why}")
    sides = side_files(code, bool(info.get("validated")))
    if kind == "recovery" and not results and not sides:
        log(f"run {sid}: interrupted with nothing to send")
        return None
    stages = info.get("stages") or {}
    meta = {"kind": kind, "snapshot_id": sid, "epoch": info["epoch"], "purpose": info["purpose"],
            "mini_code_sha": info["code_sha"], "started_at": info["started_at"],
            "finished_at": hc.now_iso(),
            "stage_status": {k: int(stages.get(k, SKIPPED)) for k in ("stage0", "stage1", "stage1b",
                                                                        "stage2")}}
    bid = next_batch_id(root, sid, kind)
    path = write_batch(root, bid, meta, results, contents, sides)
    log(f"batch {bid}: {len(results)} results, {len(contents)} content files, "
        f"{len(sides)} side files, {len(skipped)} left out")
    return path


def _set_run(run: Path, **kw) -> dict:
    info = hc.read_json(run / "run.json", default={}) or {}
    info.update(kw)
    hc.write_json(run / "run.json", info)
    return info


def seal_interrupted(root: Path) -> list[Path]:
    """Before a new run: every run left 'running' becomes a recovery batch."""
    out = []
    runs = root / "runs"
    if not runs.is_dir():
        return out
    for run in sorted(runs.iterdir(), key=lambda p: p.name):
        info = hc.read_json(run / "run.json", default=None)
        if not isinstance(info, dict):
            continue
        if info.get("status") == "preparing":
            shutil.rmtree(run, ignore_errors=True)       # nothing ran on it
            continue
        # 'running': the run died. 'failed': its main batch reported a failed
        # stage, which EC2 does not import that night (§4.3); what was saved
        # per source goes in as recovery on the NEXT run, never the same night.
        if info.get("status") not in ("running", "failed"):
            continue
        log(f"run {run.name} was {'interrupted' if info['status'] == 'running' else 'reported failed'};"
            " sealing what it saved")
        path = seal_run(root, run, "recovery")
        _set_run(run, status="sealed", batch=path.name if path else None, sealed_at=hc.now_iso())
        if path:
            out.append(path)
    return out


def prune_runs(root: Path, now: float | None = None) -> None:
    runs = root / "runs"
    if not runs.is_dir():
        return
    cutoff = (now or time.time()) - RUN_KEEP_DAYS * 86400
    for run in runs.iterdir():
        info = hc.read_json(run / "run.json", default={}) or {}
        if info.get("status") in ("built", "sealed") and (run / "run.json").stat().st_mtime < cutoff:
            shutil.rmtree(run, ignore_errors=True)


# ------------------------------------------------------------------ push + acks

def _answered_nights(root: Path, bid: str, add: bool) -> int:
    """How many BJT dates EC2 answered a send of `bid` without acknowledging it.
    Only answered sends count: a night EC2 cannot be reached costs nothing."""
    path = root / "state" / "push-nights.json"
    nights = hc.read_json(path, default={}) or {}
    days = set(nights.get(bid, []))
    if add:
        days.add(hc.business_date())
        nights[bid] = sorted(days)
        hc.write_json(path, nights)
    return len(days)


def _reached(rc: int) -> bool:
    """Did the forced command answer (0 or 1), as opposed to ssh failing (255) or a timeout?"""
    return rc in (0, 1)


def apply_acks(ch, root: Path) -> None:
    rc, out = ch.call("acks-get", timeout=120)
    if rc != 0:
        log(f"acks-get: exit {rc}")
        return
    for line in out.decode("utf-8", "replace").splitlines():
        try:
            ack = json.loads(line)
        except ValueError:
            continue
        bid, status = ack.get("batch_id"), ack.get("status")
        local = root / "outbox" / str(bid)
        if hc.BATCH_ID_RE.match(str(bid)) and status in ("imported", "disabled") and local.is_dir():
            shutil.rmtree(local)
            log(f"batch {bid}: EC2 says {status}; local copy removed")


def push_batch(ch, root: Path, b: Path, timeout: float) -> bool:
    """Send one batch; True when EC2 took it (OK) or decided it (ACK)."""
    try:
        with hc.exclusive_lock(root / "state" / "locks" / f"{b.name}.lock"):
            if not b.is_dir():
                return True                      # acknowledged meanwhile
            last_try = root / "state" / "push-last.json"
            tries = hc.read_json(last_try, default={}) or {}
            tries[b.name] = time.time()
            hc.write_json(last_try, tries)
            nights = _answered_nights(root, b.name, add=False)
            if nights >= WARN_PUSH_NIGHTS:
                log(f"WARN batch {b.name}: EC2 has answered on {nights} nights without importing it")
            rc, out = ch.call(f"batch-put {b.name}", tar_dir(b), timeout=timeout)
            last = _last_line(out)
            if _reached(rc):
                _answered_nights(root, b.name, add=True)
            if last.startswith("ACK imported") or last.startswith("ACK disabled"):
                shutil.rmtree(b)
                log(f"batch {b.name}: {last}; local copy removed")
                return True
            if rc == 0 and last.startswith("OK"):
                log(f"batch {b.name}: {last}")
                return True
            log(f"batch {b.name}: not taken (exit {rc}: {last[:200]}); kept for the next run")
            return False
    except TimeoutError:
        log(f"batch {b.name}: being sent by another process")
        return False


def push_batches(ch, root: Path, skip: frozenset = frozenset()) -> bool:
    """Every unacknowledged batch is re-sent on every run until EC2 says
    imported or disabled (HANDOFF_CONTRACT §4). The newest snapshot's batches
    go first; the rest take turns, least recently tried first, inside one
    shared budget, so no batch is starved (r2-03) and the backlog never holds
    a push past BACKLOG_BUDGET_S (r2-04). EC2 imports in snapshot order
    whatever order batches arrive in. True when all went through."""
    outbox = root / "outbox"
    if not outbox.is_dir():
        return True
    batches = [p for p in outbox.iterdir() if hc.BATCH_ID_RE.match(p.name)]
    if not batches:
        return True
    key = lambda p: hc.snapshot_key(hc.BATCH_ID_RE.match(p.name).group(1))  # noqa: E731
    newest = max(key(p) for p in batches)
    tries = hc.read_json(root / "state" / "push-last.json", default={}) or {}
    # The newest snapshot's batches have a budget of their own only when no
    # caller has sent tonight's already (r3-03); everything else shares one.
    first = [] if skip else sorted(p for p in batches if key(p) == newest)
    rest = sorted((p for p in batches if p not in first and p.name not in skip),
                  key=lambda p: tries.get(p.name, 0.0))
    ok = all([push_batch(ch, root, b, BATCH_PUT_TIMEOUT_S) for b in first])
    end = time.monotonic() + BACKLOG_BUDGET_S
    for b in rest:
        left = end - time.monotonic()
        if left < 30:
            log(f"backlog budget spent; {b.name} and later wait for the next run")
            return False
        ok = push_batch(ch, root, b, min(BATCH_PUT_TIMEOUT_S, left)) and ok
    return ok


def push_reports(ch, root: Path) -> bool:
    reports = root / "reports"
    if not reports.is_dir():
        return True
    ok = True
    for task_dir in sorted(reports.iterdir()):
        for r in sorted(task_dir.iterdir()) if task_dir.is_dir() else []:
            if not hc.RUN_ID_RE.match(r.name):
                continue
            rc, out = ch.call(f"report-put {task_dir.name} {r.name}", tar_dir(r), timeout=600)
            last = _last_line(out)
            if rc == 0 and last.startswith("OK"):
                shutil.rmtree(r)
            elif _reached(rc) and last.startswith("REFUSED"):
                # A refused report is fixed and sent under a new run id (§5); keep it for a look.
                dest = root / "reports-refused" / task_dir.name
                dest.mkdir(parents=True, exist_ok=True)
                r.rename(dest / r.name)
                log(f"report {task_dir.name}/{r.name}: {last[:200]}")
                ok = False
            else:
                ok = False
                log(f"report {task_dir.name}/{r.name}: not sent (exit {rc}); kept")
    return ok


def push_all(ch, root: Path, first: Path | None = None) -> bool:
    """Tonight's batch (`first`) straight away, outside the shared lock, so
    another task's push can never hold it past 04:25 (r2-04); then acks and
    the backlog; then receipts, under a lock of their own."""
    ok = True
    if first is not None:
        ok = push_batch(ch, root, first, BATCH_PUT_TIMEOUT_S)
    try:        # receipts before the backlog: the health page reads them at 04:50 (r3-03)
        with hc.exclusive_lock(root / "state" / "reports.lock", timeout=120):
            ok = push_reports(ch, root) and ok
    except TimeoutError:
        log("another process is sending receipts; left to it")
        ok = False
    try:
        with hc.exclusive_lock(root / "state" / "push.lock", timeout=60):
            apply_acks(ch, root)
            ok = push_batches(ch, root, frozenset({first.name}) if first else frozenset()) and ok
    except TimeoutError:
        log("another process is sending the backlog; left to it")
        ok = False
    return ok


# ------------------------------------------------------------------ receipts

def write_report(root: Path, task: str, run_id: str, started_at: str, exit_code: int,
                 timed_out: bool, sha: str, purpose: str, epoch: int,
                 attachments: dict[str, Path]) -> Path:
    d = root / "reports" / task / run_id
    tmp = d.with_name(f".tmp-{run_id}")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    for rel, src in attachments.items():
        (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, tmp / rel)
    hc.write_json(tmp / "receipt.json", {
        "task": task, "run_id": run_id, "started_at": started_at, "finished_at": hc.now_iso(),
        "exit_code": int(exit_code), "timed_out": bool(timed_out), "mini_code_sha": sha,
        "purpose": purpose, "epoch": int(epoch)})
    shutil.rmtree(d, ignore_errors=True)
    tmp.rename(d)
    return d


def _purpose_epoch(manifest: dict | None) -> tuple[str, int]:
    if manifest:
        return manifest["purpose"], manifest["epoch"]
    return "shadow", 0      # no snapshot ever arrived: EC2 files it, never counts it as live


# ------------------------------------------------------------------ commands

def _require_compliance() -> None:
    if os.environ.get("GMIA_COMPLIANT") != "1":
        raise HandoffError("refusing to fetch without GMIA_COMPLIANT=1 (TASKBOOK §4.2)")


def _due_validation(root: Path, now: float) -> bool:
    marker = root / "state" / "last_validated"
    return not marker.exists() or now - marker.stat().st_mtime > 7 * 86400


class _Done(Exception):
    def __init__(self, rc: int):
        self.rc = rc


def cmd_fetch(root: Path, ch, budget_min: float = FETCH_BUDGET_MIN, py: str = sys.executable) -> int:
    started_at, run_id, t0 = hc.now_iso(), fresh_run_id(root, "gmia-fetch"), time.time()
    deadline = t0 + budget_min * 60
    sha, manifest, timed_out = "", None, False
    rc = RC_OK
    tonight: Path | None = None
    try:
        _require_compliance()
        seal_interrupted(root)
        prune_runs(root)
        try:
            sid, snap, manifest = fetch_snapshot(ch, root)
        except (HandoffError, ValueError) as exc:
            log(f"no snapshot: {exc}")
            note_reason(f"no snapshot from EC2: {exc}")
            local = latest_local_snapshot(root)
            manifest = local[2] if local else None
            raise _Done(RC_NO_SNAPSHOT) from None
        run = root / "runs" / sid
        if run.exists():
            # One run per snapshot: batch ids are per snapshot, and EC2 did not
            # export tonight (it alerts on that itself).
            log(f"snapshot {sid} was already fetched by an earlier run; not run twice")
            note_reason(f"EC2 exported no new snapshot (only {sid}, already fetched)")
            raise _Done(RC_NO_SNAPSHOT)
        sync_mirror(ch, root, snap)
        sha = code_sha(root)
        run.mkdir(parents=True)
        _set_run(run, snapshot_id=sid, status="preparing", epoch=manifest["epoch"],
                 purpose=manifest["purpose"], code_sha=sha, started_at=started_at, stages={})
        code = build_workdir(root, snap, sha, run, with_content=True)
        shutil.copyfile(snap / "articles.jsonl", run / "base.jsonl")
        info = _set_run(run, status="running")
        env = stage_env(root, manifest["purpose"])
        inherit_msci_pause(snap, env)
        logp = root / "logs" / f"gmia-fetch-{run_id}.log"
        stages = {}

        def done(name, result):
            nonlocal timed_out
            stages[name] = result[0]
            timed_out = timed_out or result[1]
            _set_run(run, stages=stages)
            log(f"{name}: exit {result[0]}{' (deadline)' if result[1] else ''}")

        if _due_validation(root, t0):
            out = code / "logs" / "entrypoint-validation.json"
            r = run_stage([py, "validate_entrypoints.py", "--json"], code, env, deadline, logp,
                          stdout_path=out.with_suffix(".json.tmp"))
            done("stage0", r)
            if r[0] == 0:
                os.replace(out.with_suffix(".json.tmp"), out)
                (root / "state").mkdir(exist_ok=True)
                (root / "state" / "last_validated").touch()
            else:
                out.with_suffix(".json.tmp").unlink(missing_ok=True)
                tail = logp.read_text(encoding="utf-8", errors="replace")[-STAGE_LOG_TAIL:]
                hc.write_json(out, {"_error": tail or "validate_entrypoints.py exited non-zero"})
            _set_run(run, validated=True)
        r1 = run_stage([py, "fetch_articles.py"], code, env, deadline, logp)
        done("stage1", r1)
        shutil.copyfile(code / "data" / "articles.jsonl", run / "after-stage1.jsonl")
        if r1[0] == 0:
            done("stage1b", run_stage([py, "scripts/refine_dates.py"], code, env, deadline, logp))
            done("stage2", run_stage([py, "fetch_content.py"], code, env, deadline, logp))
        else:
            stages.update(stage1b=SKIPPED, stage2=SKIPPED)
            _set_run(run, stages=stages)
        path = seal_run(root, run, "main")
        failed = stages.get("stage1") != 0 or stages.get("stage2") != 0
        _set_run(run, status="failed" if failed else "built", batch=path.name if path else None)
        if failed:
            rc = RC_STAGE
            bad = [f"{k} exit {v}" for k, v in stages.items() if v not in (0, SKIPPED)]
            note_reason(", ".join(bad + (["deadline"] if timed_out else [])))
            note_reason(reason_from_log(logp))
        tonight = path
    except _Done as d:
        rc = d.rc
    except HandoffError as exc:
        log(f"fetch: {exc}")
        note_reason(str(exc))
        rc = RC_CONFIG
    except Exception as exc:  # noqa: BLE001 -- the receipt must still go out
        log(f"fetch: {type(exc).__name__}: {exc}")
        note_reason(f"{type(exc).__name__}: {exc}")
        rc = RC_STAGE
    purpose, epoch = _purpose_epoch(manifest)
    write_report(root, "gmia-fetch", run_id, started_at, rc, timed_out, sha, purpose, epoch, {})
    if not push_all(ch, root, first=tonight) and rc == RC_OK:
        rc = RC_PUSH
        note_reason("the batch or receipt did not reach EC2")
    return rc


def run_task(root: Path, ch, task: str, argv_for, attachments_for, *, with_content: bool = False,
             py: str = sys.executable, prepare=None, extra_env: dict | None = None,
             needs: tuple[str, ...] = ()) -> int:
    """One T9 task: a scratch copy of the code at GMIA_CODE_REF with the newest
    snapshot's data, the command, the receipt with its attachments, a push."""
    started_at, run_id = hc.now_iso(), fresh_run_id(root, task)
    sha, manifest, timed_out, rc = "", None, False, RC_OK
    work = root / "tasks" / task / run_id
    attachments: dict[str, Path] = {}
    try:
        _require_compliance()
        try:
            sid, snap, manifest = fetch_snapshot(ch, root)
        except (HandoffError, ValueError) as exc:
            log(f"snapshot refresh failed ({exc}); using the newest local one")
            local = latest_local_snapshot(root)
            if local is None:
                raise HandoffError("no snapshot at all") from None
            sid, snap, manifest = local
        missing = [n for n in needs if not (snap / n).is_file()]
        if missing:
            raise HandoffError(f"snapshot {sid} lacks {missing}; EC2's copy is the only one used")
        if with_content:
            sync_mirror(ch, root, snap)
        sha = code_sha(root)
        code = build_workdir(root, snap, sha, work, with_content=with_content)
        out = work / "out"
        out.mkdir()
        if prepare:
            prepare(code)
        deadline = time.time() + TASK_TIMEOUT_S[task]
        # The snapshot id tells a task whether it runs on today's export or a
        # local fallback (candidate assist opens nothing on a stale one).
        env = {**stage_env(root, manifest["purpose"]), **(extra_env or {}), "GMIA_SNAPSHOT_ID": sid}
        inherit_msci_pause(snap, env)
        task_log = root / "logs" / "tasks" / f"{task}-{run_id}.log"
        rc, timed_out = run_stage([py, *argv_for(code, out)], code, env, deadline, task_log)
        attachments = attachments_for(code, out)
        if rc == 0 and not timed_out and attachments is None:
            rc = RC_NO_OUTPUT
            note_reason("finished without writing its output file")
        if timed_out:
            note_reason(f"timed out after {TASK_TIMEOUT_S[task]}s")
        if rc not in (0, RC_NO_OUTPUT):
            note_reason(reason_from_log(task_log))
        report_dir = write_report(root, task, run_id, started_at, rc, timed_out, sha,
                                  *_purpose_epoch(manifest), attachments or {})
        log(f"{task}: exit {rc}; receipt {report_dir.name}")
    except Exception as exc:  # noqa: BLE001 -- HandoffError or a crash: the receipt still goes out
        log(f"{task}: {type(exc).__name__}: {exc}")
        note_reason(str(exc) if isinstance(exc, HandoffError) else f"{type(exc).__name__}: {exc}")
        rc = RC_CONFIG if isinstance(exc, HandoffError) else RC_STAGE
        write_report(root, task, run_id, started_at, rc, False, sha, *_purpose_epoch(manifest), {})
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if not push_all(ch, root) and rc == RC_OK:
        rc = RC_PUSH
        note_reason("the receipt did not reach EC2")
    return rc


def cmd_nightly_test(root: Path, ch, py: str = sys.executable) -> int:
    # An independent copy of the code (review 10); the live guard also covers
    # the Mini's fetch runs, as it covers the production checkout on EC2.
    return run_task(root, ch, "gmia-nightly-test",
                    lambda code, out: ["-m", "pytest", "tests/", "-m", "nightly", "--tb=short", "-q",
                                       "-p", "no:cacheprovider"],
                    lambda code, out: {}, py=py,
                    extra_env={"GMIA_LIVE_GUARD_PROD_CHECKOUT": str(root / "runs")})


def cmd_health(root: Path, ch, py: str = sys.executable) -> int:
    def attach(code, out):
        p = out / "site-probe.json"
        return {"site-probe.json": p} if p.is_file() else None
    return run_task(root, ch, "gmia-fetcher-health",
                    lambda code, out: ["scripts/gmia-fetcher-health.py", "--site-only", str(out),
                                       "--include-validated"],
                    attach, py=py, needs=("fund_candidates.json",))


def cmd_candidate_assist(root: Path, ch, py: str = sys.executable) -> int:
    """Open the pages EC2 was refused; assist.json and files/ go back as the
    receipt (DISCOVERY-FALLBACK §4.1③, CANDIDATE_ASSIST_CONTRACT §2)."""
    def attach(code, out):
        p = out / "assist.json"
        if not p.is_file():
            return None
        files = {"assist.json": p}
        files.update({str(f.relative_to(out)): f for f in sorted((out / "files").rglob("*"))
                      if f.is_file()})
        return files
    return run_task(root, ch, "gmia-candidate-assist",
                    lambda code, out: ["scripts/candidate_assist.py", "--out", str(out)],
                    attach, py=py, needs=("fund_candidates.json",))


def cmd_content_audit(root: Path, ch, accept: list[str] | None = None,
                      py: str = sys.executable) -> int:
    before: dict[str, str] = {}
    bad = [a for a in accept or [] if not hc.ARTICLE_ID_RE.fullmatch(a)]
    if bad:
        log(f"content-audit --accept: not article ids: {bad}")
        return RC_CONFIG

    def prepare(code):
        b = code / "logs" / "content-audit" / "baseline"
        for aid in accept or []:        # a failed accept must not send the old one (r2-06)
            (b / f"{aid}.txt").unlink(missing_ok=True)
        before.update({p.name: hc.sha256_file(p) for p in b.glob("*.txt")} if b.is_dir() else {})

    def argv(code, out):
        a = ["scripts/content_audit.py", "--report-dir", str(out)]
        return a + ["--accept", *accept] if accept else a

    def attach(code, out):
        files = {p.name: p for p in sorted(out.glob("content-audit-*.json"))}
        b = code / "logs" / "content-audit" / "baseline"
        for p in sorted(b.glob("*.txt")) if b.is_dir() else []:
            if before.get(p.name) != hc.sha256_file(p) or p.stem in (accept or []):
                files[f"baseline/{p.name}"] = p
        return files or None
    return run_task(root, ch, "gmia-content-audit", argv, attach, with_content=True, py=py,
                    prepare=prepare)


def cmd_ab_gate(root: Path, ch, py: str = sys.executable) -> int:
    """EC2's data/ab-gate.jsonl (from the snapshot) is the history; only the
    lines this run appends go back, and EC2 appends them (one writer)."""
    seen = {"lines": 0}

    def prepare(code):
        p = code / "data" / "ab-gate.jsonl"
        seen["lines"] = len(p.read_text(encoding="utf-8").splitlines())

    def attach(code, out):
        p = code / "data" / "ab-gate.jsonl"
        lines = p.read_text(encoding="utf-8").splitlines()[seen["lines"]:] if p.is_file() else []
        if not lines:
            return None
        new = out / "ab-gate.jsonl"
        new.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"ab-gate.jsonl": new}
    return run_task(root, ch, "gmia-ab-gate",
                    lambda code, out: ["scripts/compare_fetchers.py", "--all", "--recheck"],
                    attach, py=py, prepare=prepare, needs=("ab-gate.jsonl",))


COMMANDS = ("fetch", "nightly-test", "health", "candidate-assist", "content-audit", "ab-gate",
            "push")


def main(argv: list[str] | None = None) -> int:
    _REASONS.clear()
    rc = _main(argv)
    if rc != RC_OK:
        log(f"reason: {reason_line(rc)}")
    return rc


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=COMMANDS)
    ap.add_argument("--accept", nargs="+", metavar="ID", help="content-audit: accept these baselines")
    ap.add_argument("--budget-min", type=float, default=FETCH_BUDGET_MIN,
                    help="fetch: minutes the stages may take in all")
    args = ap.parse_args(argv)
    root = mini_root()
    for d in ("state", "logs"):
        (root / d).mkdir(parents=True, exist_ok=True)
    try:
        ch = channel_from_env()
    except HandoffError as exc:
        log(str(exc))
        note_reason(str(exc))
        return RC_CONFIG
    lock = root / "state" / f"{args.command}.lock"
    try:
        with hc.exclusive_lock(lock):
            if args.command == "fetch":
                return cmd_fetch(root, ch, args.budget_min)
            if args.command == "nightly-test":
                return cmd_nightly_test(root, ch)
            if args.command == "health":
                return cmd_health(root, ch)
            if args.command == "candidate-assist":
                return cmd_candidate_assist(root, ch)
            if args.command == "content-audit":
                return cmd_content_audit(root, ch, args.accept)
            if args.command == "ab-gate":
                return cmd_ab_gate(root, ch)
            if push_all(ch, root):
                return RC_OK
            note_reason("reports did not reach EC2")
            return RC_PUSH
    except TimeoutError:
        log(f"{args.command} is already running; not started twice")
        note_reason("an earlier run still holds the lock")
        return RC_CONFIG


if __name__ == "__main__":
    sys.exit(main())
