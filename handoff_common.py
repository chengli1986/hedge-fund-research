#!/usr/bin/env python3
"""Shared pieces of the EC2 <-> Mac Mini handoff (docs/mini-migration/).

The Mini runs the fetch half of the nightly pipeline (stages 0-2) and returns
a batch; EC2 stays the only writer of data/articles.jsonl and content/
(TASKBOOK §4.1). This module holds what both directions agree on: where the
handoff tree lives, the id formats, the field groups the Mini may change, and
the enable state (mode + epoch, §4.11).

Layout under HANDOFF_ROOT (default ~/gmia-handoff, outside the repo and /tmp):

    outbox/snapshots/<snapshot_id>/    EC2 -> Mini, read-only (handoff_export.py)
    outbox/acks/<batch_id>.json        EC2 -> Mini, one per batch decision
    inbox/incoming/<batch_id>/         Mini -> EC2 (receiver), awaiting import
    inbox/reports/<task>/<run_id>/     Mini -> EC2 task outputs + receipts
    archive/<batch_id>/                imported batches, pruned after ARCHIVE_DAYS
    shadow/<batch_id>/                 shadow-purpose batches (compare only)
    quarantine/                        stale/rejected batches, replaced content
    state/                             enable state, registry, ledger, nights
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

BJT = timezone(timedelta(hours=8))

DEFAULT_ROOT = Path.home() / "gmia-handoff"


def handoff_root() -> Path:
    """HANDOFF_ROOT; GMIA_HANDOFF_ROOT overrides it (tests, a manual dry run)."""
    env = os.environ.get("GMIA_HANDOFF_ROOT")
    return Path(env) if env else DEFAULT_ROOT


FORMAT = 1

# S<YYYYMMDD>-<NN>: the EC2 business date (BJT) and the sequence within it.
# Batches are ordered by this, never by the Mini's clock (TASKBOOK §9).
SNAPSHOT_ID_RE = re.compile(r"\AS(\d{8})-(\d{2})\Z")
BATCH_ID_RE = re.compile(r"\AB-(S\d{8}-\d{2})-(main|recovery)-(\d{2})\Z")
ARTICLE_ID_RE = re.compile(r"\A[0-9a-f]{16}\Z")
# Tasks that moved to the Mini and send a receipt / report (§4.5, §4.7).
REPORT_TASKS = ("gmia-fetch", "gmia-nightly-test", "gmia-fetcher-health",
                "gmia-content-audit", "gmia-ab-gate",
                "gmia-candidate-assist")
RUN_ID_RE = re.compile(r"\A\d{8}T\d{6}Z\Z")

MODES = ("off", "shadow", "live")

# Fields the Mini may change on a stored row, in groups that are applied
# whole (§4.6 3b, 8): stage 2 writes the content group together, stages 1b and
# 2 write the date group together. Everything else on a stored row --
# summaries, analysis, tags, title, url -- is EC2's and is never touched.
CONTENT_FIELDS = ("content_status", "content_path", "content_attempts", "content_failure",
                  "content_retry_after", "content_permafailed_at")
DATE_FIELDS = ("date", "date_listed", "date_basis", "date_fetch_errors")
GROUPS = {"content": CONTENT_FIELDS, "date": DATE_FIELDS}
WHITELIST = frozenset(CONTENT_FIELDS + DATE_FIELDS)

# What stage 1 writes on a NEW row (fetch_articles.fetch_source) besides the
# groups above. A new row from the Mini may carry only these plus WHITELIST.
STAGE1_FIELDS = frozenset({"id", "source_id", "source_name", "title", "url", "date_raw",
                           "fetched_at", "summarized", "summary", "category", "gsam_summary"})

# Ranking of a content result (§4.6 8): verified full text > a usable teaser >
# a failure. The rank is derived on EC2 from content_status, never taken from
# the Mini's word.
GRADE_RANK = {"ok": 3, "metadata_only": 2, "failed": 1, "permafail": 1}


def content_rank(group: dict) -> int:
    return GRADE_RANK.get(group.get("content_status") or "", 0)


def project(row: dict, fields) -> dict:
    """The fields of `row` that are present, as a dict (absent stays absent)."""
    return {k: row[k] for k in fields if k in row}


def group_hash(values: dict) -> str:
    return sha256_bytes(json.dumps(values, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_key(snapshot_id: str) -> tuple[str, int]:
    m = SNAPSHOT_ID_RE.match(snapshot_id or "")
    if not m:
        raise ValueError(f"not a snapshot id: {snapshot_id!r}")
    return m.group(1), int(m.group(2))


def now_iso() -> str:
    return datetime.now(BJT).isoformat(timespec="seconds")


def business_date(now: datetime | None = None) -> str:
    return (now or datetime.now(BJT)).astimezone(BJT).strftime("%Y%m%d")


# ------------------------------------------------------------------ files

def write_atomic(path: Path, data: bytes, mode: int = 0o644) -> None:
    """temp file in the same directory, fsync, rename, fsync the directory.

    Raises on any failure: a caller that cannot persist must not go on to
    acknowledge (TASKBOOK §9: no success ack after a failed write)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(str(tmp), str(path))
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    fsync_dir(path.parent)


def write_json(path: Path, obj) -> None:
    write_atomic(path, (json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
                 .encode("utf-8"))


def read_json(path: Path, default=None):
    """Parsed JSON, `default` when the file is absent. A file that exists and
    does not parse raises: state that cannot be read must stop the caller,
    not read as empty."""
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        return default
    return json.loads(data.decode("utf-8"))


def fsync_dir(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def exclusive_lock(path: Path, timeout: float = 0.0):
    """flock on `path`; TimeoutError if not had within `timeout` seconds."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{path} is held by another process")
                time.sleep(0.05)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ------------------------------------------------------------------ enable state

def load_enable(root: Path) -> dict:
    """{"mode": off|shadow|live, "epoch": int, ...}. No file = off, epoch 0."""
    state = read_json(root / "state" / "enable.json", default=None)
    if state is None:
        return {"mode": "off", "epoch": 0}
    if state.get("mode") not in MODES or not isinstance(state.get("epoch"), int):
        raise ValueError(f"unreadable enable state: {state!r}")
    return state


IMPORT_WAIT_SECONDS = 1800


def read_issued(root: Path) -> dict[str, dict]:
    """state/snapshots.jsonl as {snapshot_id: record}. A line that does not
    parse (a half-written append on a full disk) is skipped, so one failed
    write never stops every later export and import (T11 r2-04)."""
    reg = Path(root) / "state" / "snapshots.jsonl"
    out: dict[str, dict] = {}
    if reg.exists():
        for line in reg.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("snapshot_id"), str):
                out[rec["snapshot_id"]] = rec
    return out


def append_issued(root: Path, rec: dict) -> None:
    """Append one record durably, on a line of its own even after a torn one."""
    reg = Path(root) / "state" / "snapshots.jsonl"
    reg.parent.mkdir(parents=True, exist_ok=True)
    lead = b""
    if reg.exists() and reg.stat().st_size:
        with reg.open("rb") as f:
            f.seek(-1, os.SEEK_END)
            lead = b"" if f.read(1) == b"\n" else b"\n"
    with reg.open("ab") as f:
        f.write(lead + (json.dumps(rec) + "\n").encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())
    fsync_dir(reg.parent)


def live_start_day(enable: dict) -> str | None:
    """The first business date whose 04:25 import falls inside the live epoch
    now in force; None when not live (T11 r2-10)."""
    if enable.get("mode") != "live" or not enable.get("changed_at"):
        return None
    t = datetime.fromisoformat(enable["changed_at"]).astimezone(BJT)
    if (t.hour, t.minute) > (4, 25):
        t += timedelta(days=1)
    return t.strftime("%Y%m%d")


def night_streak(nights: dict, day: str, start: str | None = None) -> int:
    """Nights in a row, ending at `day`, with no imported batch. Counted by
    calendar day: a night with no entry (the import never ran or died before
    recording) counts too (T11 r1-22). Counting starts at `start` (the live
    epoch's first night, r2-10) or else at the first recorded night."""
    from datetime import datetime as _dt, timedelta as _td
    if start is None and not nights:
        return 0
    first = start or min(nights)
    d = _dt.strptime(day, "%Y%m%d")
    streak = 0
    while d.strftime("%Y%m%d") >= first:
        if nights.get(d.strftime("%Y%m%d")) == "imported":
            break
        streak += 1
        d -= _td(days=1)
    return streak


def receipt_is_current(receipt, enable: dict) -> bool:
    """A receipt counts for EC2's alerts, baselines and mail only if it was
    made for the live epoch now in force (§4.11, T11 r1-17); shadow-run and
    old-epoch receipts are kept for comparison, never consumed."""
    return (isinstance(receipt, dict) and enable.get("mode") == "live"
            and receipt.get("purpose") == "live"
            and receipt.get("epoch") == enable.get("epoch"))


def set_mode(root: Path, mode: str, note: str = "") -> dict:
    """Change the mode. Every change opens a new epoch (§4.11): a batch made
    under an earlier one -- before a fallback, during shadow -- can never be
    imported afterwards, it is answered "disabled"."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    # The import lock too: set_mode returns only after a running import has
    # finished, and no import can start between its mode check and its
    # commit under the old epoch (T11 r1-12). An import takes minutes at most.
    # ...and the reports lock: a report run that read the old epoch finishes
    # before the new one is in force (T11 r2-08).
    with exclusive_lock(root / "state" / "import.lock", timeout=IMPORT_WAIT_SECONDS), \
            exclusive_lock(root / "state" / "reports.lock", timeout=IMPORT_WAIT_SECONDS), \
            exclusive_lock(root / "state" / "enable.lock", timeout=10):
        old = load_enable(root)
        new = {"mode": mode, "epoch": old["epoch"] + 1, "changed_at": now_iso(),
               "previous": {"mode": old["mode"], "epoch": old["epoch"]}, "note": note}
        write_json(root / "state" / "enable.json", new)
        with (root / "state" / "enable-history.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(new, ensure_ascii=False) + "\n")
    return new


# ------------------------------------------------------------------ run environment (§4.8b)

RUN_ENVS = ("ec2", "mini")


def run_env(root: Path | None = None) -> str:
    """Where the site-facing checks of this run happen: "ec2" or "mini".

    GMIA_RUN_ENV wins (the Mini's launchd jobs set it to "mini"). Otherwise,
    on EC2: "mini" once the handoff is live -- the probe results EC2 reads
    then come from the Mini -- else "ec2". An unreadable enable state reads
    as "ec2", the configuration EC2 has always run with."""
    env = os.environ.get("GMIA_RUN_ENV")
    if env in RUN_ENVS:
        return env
    try:
        return "mini" if load_enable(root or handoff_root())["mode"] == "live" else "ec2"
    except Exception as exc:  # noqa: BLE001
        print(f"WARN: handoff enable state unreadable ({type(exc).__name__}: {exc}); "
              "treating this run as ec2")
        return "ec2"


def effective_sources(sources: list[dict], env: str | None = None) -> list[dict]:
    """sources.json as it applies in `env` (TASKBOOK §4.8b).

    A source may scope its decided refusal to the machines it was decided
    on: "known_block_env": ["ec2"]. Elsewhere the exemption does not apply --
    known_block / known_block_listing are dropped from the copy -- so a
    source that recovered on the Mini alerts again if it is refused there.
    Without "known_block_env" a known_block applies everywhere, as before.
    The health probe, the zero-fetch check, the content audit, the A/B gate
    and the health page all read sources through this one rule."""
    env = env or run_env()
    out = []
    for s in sources:
        scope = s.get("known_block_env")
        if scope is not None and s.get("known_block"):
            scope = [scope] if isinstance(scope, str) else list(scope)
            if env not in scope:
                s = {k: v for k, v in s.items() if k not in ("known_block", "known_block_listing")}
        out.append(s)
    return out
