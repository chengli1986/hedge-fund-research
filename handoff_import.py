#!/usr/bin/env python3
"""T4: import the Mac Mini's fetch batches into the article store (TASKBOOK §4.5-4.6, 4.11).

EC2 stays the only writer of data/articles.jsonl and content/. A batch is a
directory the receiver (scripts/gmia-handoff-receive.py) has put under
inbox/incoming/; its format is docs/mini-migration/HANDOFF_CONTRACT.md.

Order of work for one run (§4.6):
  1. check every batch: manifest, DONE marker, sha256 of every file, snapshot
     id issued by this EC2, epoch and purpose (§4.11). A bad batch is not
     imported, is kept (moved to quarantine/rejected/), answered "rejected"
     so the Mini sends it again, and alerts.
  2. under the store lock: re-read the latest rows, decide every article --
     new ids through stage 1's own dedupe (fetch_articles.classify_listing_article),
     stored ids field group by field group with the conflict rules below --
     then put content files in place (temp file, sha256 check, rename), then
     rewrite the rows. Summaries, analysis and tags are never touched.
  3. after the rows are committed: record the batch as imported, then write
     its ack. A failure before that leaves the batch unrecorded and the next
     run does it again; doing a batch twice changes nothing (the second pass
     finds every value already in place).

Conflict rules for a stored article (§4.6 3b, 8). The Mini sends, per article,
the whole content group and the whole date group as they were in the
snapshot ("base") and as they are after its run ("after"):
  · current == base                    -> nobody changed it since the snapshot: apply.
  · current == after                   -> already applied (a re-run): nothing to do.
  · current is what an earlier import
    put there (ledger hash matches)    -> Mini vs Mini: apply only if better
                                          (ok > metadata_only > failed), equal grade
                                          only if from a newer snapshot.
  · otherwise EC2 itself wrote it after the snapshot (stage 3 set
    content_status failed, ...)        -> keep EC2's value, log a conflict.
Several batches in one run are merged per article the same way, best first.

Content file conflicts (§4.6 4): content/<id>.txt already there with other
bytes is replaced (old file moved to quarantine/content/) only if EC2's row
says failed/permafail/no body, or no row references the file and the store
read whole (orphan, r4-03); otherwise that article's content group is not
committed and a conflict is logged.

Exit codes (run_pipeline.sh --from-mini skips stage 3 on any non-zero):
  0  tonight's main batch imported and the Mini reported stages 1 and 2 ok
  1  could not run (lock held, unreadable state, store damaged beyond use)
  3  no main batch for tonight's snapshot (alert; 2 nights in a row escalates)
  4  a batch was rejected
  5  tonight's batch imported but the Mini reported a stage 1/2 failure
  6  handoff mode is not "live": nothing imported
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

import handoff_common as hc
import jsonl_store

BASE_DIR = Path(__file__).resolve().parent
ARCHIVE_DAYS = 14
MAX_RESULTS_BYTES = 64 * 1024 * 1024

EXIT_OK, EXIT_ERROR, EXIT_MISSING, EXIT_REJECTED, EXIT_MINI_FAILED, EXIT_NOT_LIVE = 0, 1, 3, 4, 5, 6
# Tonight's batch is fine but a late (older) batch was rejected: alert, and
# still run Stage 3 -- one bad old batch must not hold back a good night
# (T11 r1-01).
EXIT_LATE_REJECTED = 7


class BatchInvalid(Exception):
    pass


@dataclass
class Batch:
    path: Path
    batch_id: str
    snapshot_id: str
    kind: str
    manifest: dict
    results: list[dict]

    @property
    def order(self) -> tuple:
        return (hc.snapshot_key(self.snapshot_id), self.kind != "recovery", self.batch_id)


@dataclass
class Report:
    imported: list[str] = field(default_factory=list)
    rejected: list[tuple[str, str]] = field(default_factory=list)
    disabled: list[str] = field(default_factory=list)
    duplicate: list[str] = field(default_factory=list)
    new_rows: int = 0
    updated_groups: int = 0
    skipped_new: list[tuple[str, str]] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    content_written: int = 0
    content_quarantined: int = 0


# ------------------------------------------------------------------ batch checks

def _issued_snapshots(root: Path) -> dict[str, dict]:
    return hc.read_issued(root)


def _safe_rel(rel: str) -> bool:
    parts = rel.split("/")
    return (bool(rel) and not rel.startswith("/") and "\\" not in rel
            and all(p not in ("", ".", "..") for p in parts))


SIDE_JSON = ("side/inspection_state.json", "side/entrypoint-validation.json")
SIDE_JSONL = ("side/content-failures.jsonl", "side/refine-dates.jsonl")
SUCCESS_STATUSES = ("ok", "metadata_only")


def load_batch(path: Path) -> Batch:
    """Read and verify one batch directory; BatchInvalid says why not.

    Everything the import will rely on is checked here, before any row is
    touched: a batch whose JSON has the wrong shape is a bad batch like any
    other (rejected on its own), never an exception that stops the run and
    holds back every good batch behind it (T11 r1-06)."""
    try:
        return _load_batch(path)
    except BatchInvalid:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeDecodeError) as exc:
        raise BatchInvalid(f"malformed batch: {type(exc).__name__}: {exc}"[:300]) from None


def _load_batch(path: Path) -> Batch:
    bid = path.name
    m = hc.BATCH_ID_RE.match(bid)
    if not m:
        raise BatchInvalid("directory name is not a batch id")
    try:
        mbytes = (path / "manifest.json").read_bytes()
        done = (path / "DONE").read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise BatchInvalid(f"manifest or DONE marker missing: {exc}") from None
    if done != hc.sha256_bytes(mbytes):
        raise BatchInvalid("DONE marker does not match manifest.json")
    try:
        manifest = json.loads(mbytes)
    except ValueError as exc:
        raise BatchInvalid(f"manifest.json does not parse: {exc}") from None
    if manifest.get("format") != hc.FORMAT or manifest.get("batch_id") != bid:
        raise BatchInvalid("manifest format/batch_id mismatch")
    if manifest.get("snapshot_id") != m.group(1) or manifest.get("kind") != m.group(2):
        raise BatchInvalid("manifest snapshot_id/kind do not match the batch id")
    files = manifest.get("files")
    if not isinstance(files, dict) or "results.jsonl" not in files:
        raise BatchInvalid("manifest lists no results.jsonl")
    st = manifest.get("stage_status")
    if (not isinstance(st, dict)
            or not all(isinstance(st.get(k), int) and not isinstance(st.get(k), bool)
                       for k in ("stage1", "stage2"))):
        # §4.3 decides on these two; a batch that does not state them cannot
        # be judged and is not read as "no failure" (T11 r2-02).
        raise BatchInvalid("stage_status must give integer stage1 and stage2 exit codes")
    listed = set()
    for rel, meta in files.items():
        if not _safe_rel(rel):
            raise BatchInvalid(f"unsafe path in manifest: {rel!r}")
        p = path / rel
        if p.is_symlink() or not p.is_file():
            raise BatchInvalid(f"listed file missing or not a regular file: {rel}")
        if not isinstance(meta, dict) or hc.sha256_file(p) != meta.get("sha256"):
            raise BatchInvalid(f"sha256 mismatch: {rel}")
        listed.add(rel)
    for rel in listed - {"results.jsonl"}:
        if not (rel.startswith("content/") or rel in SIDE_JSON or rel in SIDE_JSONL):
            raise BatchInvalid(f"unexpected file: {rel}")
    for rel in SIDE_JSON:
        if rel in listed and not isinstance(json.loads((path / rel).read_bytes()), dict):
            raise BatchInvalid(f"{rel} is not a JSON object")
    for rel in SIDE_JSONL:
        if rel in listed:
            for line in (path / rel).read_text(encoding="utf-8").splitlines():
                if line.strip():
                    json.loads(line)
    on_disk = set()
    for dirpath, dirnames, filenames in os.walk(path):
        for name in dirnames + filenames:
            full = Path(dirpath) / name
            if full.is_symlink():
                raise BatchInvalid(f"symlink in batch: {full.relative_to(path)}")
        on_disk.update(str((Path(dirpath) / f).relative_to(path)) for f in filenames)
    extra = on_disk - listed - {"manifest.json", "DONE"}
    if extra:
        raise BatchInvalid(f"files not in the manifest: {sorted(extra)[:5]}")
    if (path / "results.jsonl").stat().st_size > MAX_RESULTS_BYTES:
        raise BatchInvalid("results.jsonl too large")
    results = []
    for n, line in enumerate((path / "results.jsonl").read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            res = json.loads(line)
        except ValueError:
            raise BatchInvalid(f"results.jsonl line {n} does not parse") from None
        if not isinstance(res, dict):
            raise BatchInvalid(f"results line {n} is not an object")
        _check_result(res, n, listed, files)
        results.append(res)
    want = files["results.jsonl"].get("lines")
    if want is not None and want != len(results):
        raise BatchInvalid(f"results.jsonl has {len(results)} results, manifest says {want}")
    return Batch(path, bid, m.group(1), m.group(2), manifest, results)


def _check_result(res: dict, n: int, listed: set[str], files: dict) -> None:
    op = res.get("op")
    aid = res.get("id")
    if op not in ("update", "new") or not isinstance(aid, str) or not hc.ARTICLE_ID_RE.match(aid):
        raise BatchInvalid(f"results line {n}: bad op/id")
    if op == "update":
        for k in ("base", "after"):
            if not isinstance(res.get(k), dict) or not set(res[k]) <= hc.WHITELIST:
                raise BatchInvalid(f"results line {n}: {k} must hold only {sorted(hc.WHITELIST)}")
        after = res["after"]
    else:
        row = res.get("row")
        listing = res.get("listing")
        if not isinstance(row, dict) or not isinstance(listing, dict):
            raise BatchInvalid(f"results line {n}: new needs row and listing")
        if row.get("id") != aid or not set(row) <= (hc.STAGE1_FIELDS | hc.WHITELIST):
            raise BatchInvalid(f"results line {n}: new row has foreign fields "
                               f"{sorted(set(row) - hc.STAGE1_FIELDS - hc.WHITELIST)[:5]}")
        for k in ("source_id", "url", "title"):
            if not isinstance(row.get(k), str) or not row[k]:
                raise BatchInvalid(f"results line {n}: new row lacks {k}")
        if not isinstance(listing.get("url"), str):
            raise BatchInvalid(f"results line {n}: listing lacks url")
        # Stage 1's dedupe reads these as text; anything else would raise
        # inside the lock and stop the whole run (T11 r2-02).
        for k in ("title", "date", "date_raw", "summary", "category", "gsam_summary"):
            if listing.get(k) is not None and not isinstance(listing[k], str):
                raise BatchInvalid(f"results line {n}: listing {k} must be text")
        for k in ("title", "date", "date_raw", "date_listed", "source_name"):
            if row.get(k) is not None and not isinstance(row[k], str):
                raise BatchInvalid(f"results line {n}: row {k} must be text")
        after = row
    # A body comes with a success, and only with one (T11 r1-05/07): a
    # success the Mini reached this run (status ok/metadata_only, different
    # from the snapshot) must carry its file under the canonical path, with
    # the same sha256 as the manifest; a failure never needs one -- stage 3
    # leaves the old content_path on a row it marks failed, and a failed
    # re-fetch keeps it, so a path alone proves nothing.
    content = res.get("content")
    rel = f"content/{aid}.txt"
    base = res.get("base", {}) if op == "update" else {}
    new_success = (after.get("content_status") in SUCCESS_STATUSES
                   and hc.project(after, hc.CONTENT_FIELDS) != hc.project(base, hc.CONTENT_FIELDS))
    if content is not None:
        if (not isinstance(content, dict) or content.get("file") != rel or rel not in listed
                or content.get("sha256") != files[rel].get("sha256")):
            raise BatchInvalid(f"results line {n}: content must name {rel} with the manifest's sha256")
        if not new_success or after.get("content_path") != rel:
            raise BatchInvalid(f"results line {n}: a content file goes with a new "
                               f"ok/metadata_only result whose content_path is {rel}")
    elif new_success:
        raise BatchInvalid(f"results line {n}: {after.get('content_status')} result without "
                           "its content file")


# ------------------------------------------------------------------ deciding

class Store:
    """The rows under the lock plus the ledger of what earlier imports wrote."""

    def __init__(self, rows: list[dict], damaged: int, ledger: dict):
        self.rows = rows
        self.damaged = damaged
        self.by_id = {r["id"]: r for r in rows if r.get("id")}
        self.ledger = ledger

    def referenced_paths(self) -> set[str]:
        return {r.get("content_path") for r in self.rows if r.get("content_path")}


def _acceptable(cur: dict, base: dict, after: dict, rank: int, seq: tuple,
                ledger_entry: dict | None) -> str:
    """'apply', 'noop' or 'conflict' for one group of one candidate."""
    if cur == after:
        return "noop"
    if cur == base:
        return "apply"
    if ledger_entry and ledger_entry.get("hash") == hc.group_hash(cur):
        prev = (ledger_entry.get("rank", 0), tuple(ledger_entry.get("seq", ("", 0))))
        return "apply" if (rank, seq) > prev else "noop"
    return "conflict"


def decide_updates(store: Store, candidates: dict[str, list[tuple[Batch, dict]]],
                   report: Report) -> list[tuple[str, str, Batch, dict]]:
    """Pick, per article and group, the candidate to apply (§4.6 3b and 8)."""
    chosen = []
    for aid, cands in candidates.items():
        row = store.by_id.get(aid)
        if row is None:
            continue
        for gname, fields in hc.GROUPS.items():
            cur = hc.project(row, fields)
            ledger_entry = store.ledger.get(aid, {}).get(gname)
            ranked = []
            for batch, res in cands:
                base = hc.project(res["base"], fields)
                after = hc.project(res["after"], fields)
                if base == after:
                    continue
                rank = hc.content_rank(after) if gname == "content" else 0
                ranked.append((rank, hc.snapshot_key(batch.snapshot_id), batch, res, base, after))
            ranked.sort(key=lambda t: (t[0], t[1]), reverse=True)
            conflicted = []
            for rank, seq, batch, res, base, after in ranked:
                verdict = _acceptable(cur, base, after, rank, seq, ledger_entry)
                if verdict == "apply":
                    chosen.append((aid, gname, batch, res))
                    break
                if verdict == "noop":
                    break
                conflicted.append(batch.batch_id)
            for bid in conflicted:
                report.conflicts.append(f"{aid} {gname}: EC2 changed it after snapshot of {bid}; "
                                        "kept EC2's value")
    return chosen


# ------------------------------------------------------------------ content files

def _place_content(content_dir: Path, quarantine: Path, aid_final: str, src: Path, want_sha: str,
                   row: dict | None, store: Store, report: Report, mini_owned: bool = False) -> bool:
    """Put src at content/<aid_final>.txt; False (and a logged conflict) if not allowed.

    mini_owned: the row's content group is exactly what an earlier import
    wrote (ledger), so the file there is the Mini's too and a better result
    (a teaser upgraded to full text) may replace it."""
    dest = content_dir / f"{aid_final}.txt"
    if hc.sha256_file(src) != want_sha:
        report.conflicts.append(f"{aid_final} content: batch file does not match its sha256")
        return False
    if dest.exists():
        if hc.sha256_file(dest) == want_sha:
            return True
        rel = f"content/{aid_final}.txt"
        status = (row or {}).get("content_status")
        broken = row is not None and (status in ("failed", "permafail") or not status)
        orphan = row is None and store.damaged == 0 and rel not in store.referenced_paths()
        if not (broken or orphan or mini_owned):
            report.conflicts.append(f"{aid_final} content: content/{dest.name} already holds other "
                                    f"text and EC2's row is {status!r}; not replaced")
            return False
    # The new body is copied and verified BEFORE the old one moves: a full
    # disk or a bad copy then leaves the row's current file where it was
    # (T11 r1-10).
    tmpdir = content_dir / ".handoff-tmp"
    tmpdir.mkdir(exist_ok=True)
    tmp = tmpdir / dest.name
    try:
        shutil.copyfile(src, tmp)
        with open(tmp, "rb+") as f:
            os.fsync(f.fileno())
        if hc.sha256_file(tmp) != want_sha:
            raise OSError(f"copy of {src} did not verify")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if dest.exists():
        qdir = quarantine / "content" / hc.business_date()
        qdir.mkdir(parents=True, exist_ok=True)
        target = qdir / f"{dest.name}.{os.getpid()}.{len(list(qdir.iterdir()))}"
        shutil.copy2(dest, target)           # a copy: dest is replaced atomically below
        hc.fsync_dir(qdir)
        report.content_quarantined += 1
    os.replace(str(tmp), str(dest))
    hc.fsync_dir(content_dir)
    report.content_written += 1
    return True


# ------------------------------------------------------------------ the run

def _ledger_path(root: Path) -> Path:
    return root / "state" / "ledger.json"


def _registry_path(root: Path) -> Path:
    return root / "state" / "batches.json"


def _ack(root: Path, bid: str, status: str, detail: str = "") -> None:
    hc.write_json(root / "outbox" / "acks" / f"{bid}.json",
                  {"batch_id": bid, "status": status, "at": hc.now_iso(), "detail": detail})


def _move(src: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    if dest.exists():
        dest = dest_dir / f"{src.name}.{hc.business_date()}.{os.getpid()}"
    os.replace(str(src), str(dest))


def _sources(base_dir: Path) -> dict[str, dict]:
    cfg = json.loads((base_dir / "config" / "sources.json").read_text(encoding="utf-8"))
    return {s["id"]: s for s in cfg["sources"]}


def apply_batches(batches: list[Batch], store_path: Path, content_dir: Path, root: Path,
                  base_dir: Path, report: Report) -> None:
    """Decide and commit every live batch under the store lock (§4.6 steps 2-3b)."""
    import fetch_articles as fa

    sources = _sources(base_dir)
    title_only = {sid for sid, s in sources.items() if s.get("dedupe_on_title")}
    quarantine = root / "quarantine"
    with jsonl_store.file_lock(store_path):
        damaged_lines: list[bytes] = []
        rows, damaged = jsonl_store._parse_rows(
            store_path, store_path.read_bytes() if store_path.exists() else b"", None, damaged_lines)
        ledger = hc.read_json(_ledger_path(root), default={})
        store = Store(rows, damaged, ledger)

        # New rows first, in snapshot order: stage 1's dedupe against the latest
        # rows and everything accepted earlier in this run (§4.6 3, r4-02).
        existing_ids = set(store.by_id)
        existing_keys = fa.title_date_keys(rows, title_only_sources=title_only)
        updates: dict[str, list[tuple[Batch, dict]]] = {}
        new_rows: list[tuple[dict, Batch, dict]] = []
        # The same new id in several batches (a late batch and tonight's):
        # keep the best result, ok > metadata_only > failed, then the newer
        # snapshot (§4.6 8), and run it through stage 1's dedupe once.
        best_new: dict[str, tuple[Batch, dict]] = {}
        for batch in batches:
            for res in batch.results:
                if res["op"] == "update" or res["id"] in store.by_id:
                    if res["op"] == "new":       # imported earlier: compare as an update
                        res = {**res, "base": {}, "after": hc.project(res["row"], hc.WHITELIST)}
                    updates.setdefault(res["id"], []).append((batch, res))
                    continue
                prev = best_new.get(res["id"])
                score = (hc.content_rank(res["row"]), hc.snapshot_key(batch.snapshot_id))
                if prev is None or score > (hc.content_rank(prev[1]["row"]),
                                            hc.snapshot_key(prev[0].snapshot_id)):
                    best_new[res["id"]] = (batch, res)
        for batch in batches:                    # snapshot order, as stage 1 would have met them
            for res in batch.results:
                if res["op"] != "new" or best_new.get(res["id"], (None, None))[1] is not res:
                    continue
                src = sources.get(res["row"]["source_id"])
                if src is None:
                    report.skipped_new.append((res["id"], "source not in EC2's sources.json"))
                    continue
                listing = dict(res["listing"])
                aid, reason = fa.classify_listing_article(src, listing, existing_ids, existing_keys,
                                                          store.by_id)
                if aid is None:
                    report.skipped_new.append((res["id"], reason))
                    continue
                row = {k: v for k, v in res["row"].items() if k in hc.STAGE1_FIELDS | hc.WHITELIST}
                row["id"] = aid
                row["source_name"] = src.get("short_name", row.get("source_name"))
                row["summarized"] = False
                if aid != res["id"] and row.get("content_path"):
                    row["content_path"] = f"content/{aid}.txt"
                new_rows.append((row, batch, res))

        chosen = decide_updates(store, updates, report)

        # Content files before rows (§4.6 2): a row never points at a file
        # that is not there yet. A file that cannot be placed drops the
        # group (or the new row's content fields), never the whole batch.
        def project_ledger(aid, gname, values, rank, batch):
            ledger.setdefault(aid, {})[gname] = {
                "hash": hc.group_hash(values), "rank": rank,
                "seq": list(hc.snapshot_key(batch.snapshot_id)), "batch": batch.batch_id}

        for aid, gname, batch, res in chosen:
            row = store.by_id[aid]
            after = hc.project(res["after"], hc.GROUPS[gname])
            if gname == "content" and res.get("content"):
                entry = store.ledger.get(aid, {}).get("content") or {}
                owned = entry.get("hash") == hc.group_hash(hc.project(row, hc.CONTENT_FIELDS))
                ok = _place_content(content_dir, quarantine, aid, batch.path / res["content"]["file"],
                                    res["content"]["sha256"], row, store, report, mini_owned=owned)
                if not ok:
                    continue
            for k in hc.GROUPS[gname]:
                row.pop(k, None)
            row.update(after)
            project_ledger(aid, gname, after, hc.content_rank(after) if gname == "content" else 0,
                           batch)
            report.updated_groups += 1

        appended = []
        for row, batch, res in new_rows:
            if res.get("content"):
                ok = _place_content(content_dir, quarantine, row["id"],
                                    batch.path / res["content"]["file"], res["content"]["sha256"],
                                    None, store, report)
                if not ok:
                    for k in hc.CONTENT_FIELDS:
                        row.pop(k, None)
            for gname, fields in hc.GROUPS.items():
                values = hc.project(row, fields)
                if values:
                    project_ledger(row["id"], gname, values,
                                   hc.content_rank(values) if gname == "content" else 0, batch)
            appended.append(row)
        report.new_rows = len(appended)

        # Ledger before rows: if the rewrite then fails the ledger names a
        # value that is not on the row, which reads as "EC2 wrote it" -- the
        # safe side. The other order could leave an imported value unowned.
        hc.write_json(_ledger_path(root), ledger)
        jsonl_store._rewrite_locked(store_path, rows + appended, damaged_lines)


def _append_side_ledgers(batch: Batch, base_dir: Path, root: Path) -> None:
    """Stage 2's failure ledger and stage 1b's date report: appended once per batch."""
    for rel, dest in (("side/content-failures.jsonl", "logs/content-failures.jsonl"),
                      ("side/refine-dates.jsonl", "logs/refine-dates.jsonl")):
        p = batch.path / rel
        if p.is_file() and p.stat().st_size:
            data = p.read_bytes()
            if not data.endswith(b"\n"):
                data += b"\n"
            out = base_dir / dest
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("ab") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())


def _install_side_state(batch: Batch, base_dir: Path, root: Path) -> None:
    """Stage 1 metrics and the entrypoint check, only from the newest snapshot seen."""
    marks_path = root / "state" / "side-installed.json"
    marks = hc.read_json(marks_path, default={})
    key = list(hc.snapshot_key(batch.snapshot_id))
    for rel, dest in (("side/inspection_state.json", "config/inspection_state.json"),
                      ("side/entrypoint-validation.json", "logs/entrypoint-validation.json")):
        p = batch.path / rel
        if not p.is_file() or (rel in marks and marks[rel] > key):
            continue
        data = p.read_bytes()
        json.loads(data)                 # must parse; raises otherwise
        hc.write_atomic(base_dir / dest, data)
        marks[rel] = key
    hc.write_json(marks_path, marks)


def _record_night(root: Path, day: str, status: str, start: str | None = None) -> int:
    """Store tonight's outcome; return how many nights in a row had no imported batch."""
    path = root / "state" / "nights.json"
    nights = hc.read_json(path, default={})
    if nights.get(day) != "imported":
        nights[day] = status
    hc.write_json(path, dict(sorted(nights.items())[-60:]))
    return hc.night_streak(nights, day, start)


def _prune_archive(root: Path, now_day: str, days: int = ARCHIVE_DAYS) -> None:
    from datetime import datetime, timedelta
    cutoff = (datetime.strptime(now_day, "%Y%m%d") - timedelta(days=days)).strftime("%Y%m%d")
    for sub in ("archive", "shadow"):
        d = root / sub
        if not d.is_dir():
            continue
        for p in d.iterdir():
            m = hc.BATCH_ID_RE.match(p.name.split(".")[0])
            if m and hc.snapshot_key(m.group(1))[0] < cutoff:
                shutil.rmtree(p, ignore_errors=True)
    # Uploads the receiver was killed in the middle of (it removes its own
    # temp dir on any error it sees): gone after a day.
    import time as _time
    for d in (root / "inbox" / "incoming", *(root / "inbox" / "reports").glob("*")):
        if d.is_dir():
            for p in d.glob(".partial-*"):
                if _time.time() - p.stat().st_mtime > 86400:
                    shutil.rmtree(p, ignore_errors=True)
    acks = root / "outbox" / "acks"
    if acks.is_dir():
        for p in acks.glob("*.json"):
            m = hc.BATCH_ID_RE.match(p.stem)
            if m and hc.snapshot_key(m.group(1))[0] < cutoff:
                p.unlink(missing_ok=True)


def run_import(root: Path, base_dir: Path = BASE_DIR, today: str | None = None,
               dry_run: bool = False) -> tuple[int, Report]:
    report = Report()
    today = today or hc.business_date()
    incoming = root / "inbox" / "incoming"
    store_path = base_dir / "data" / "articles.jsonl"
    content_dir = base_dir / "content"
    with hc.exclusive_lock(root / "state" / "import.lock", timeout=0):
        enable = hc.load_enable(root)          # under the lock set_mode also takes (r1-12)
        registry = hc.read_json(_registry_path(root), default={})
        issued = _issued_snapshots(root)
        dirs = sorted(p for p in incoming.iterdir() if p.is_dir()) if incoming.is_dir() else []
        live: list[Batch] = []
        for d in dirs:
            if d.name.startswith("."):
                continue                      # a receiver upload still in progress
            prev = registry.get(d.name, {}).get("status")
            if prev in ("imported", "disabled"):
                # Seen before: the Mini did not get the ack. Answer again (§4.6 6).
                report.duplicate.append(d.name)
                if not dry_run:
                    _ack(root, d.name, prev, "already decided")
                    _move(d, root / ("archive" if prev == "imported" else "quarantine/stale"))
                continue
            try:
                batch = load_batch(d)
                snap = issued.get(batch.snapshot_id)
                if snap is None:
                    raise BatchInvalid(f"snapshot {batch.snapshot_id} was not issued by this EC2")
                if (batch.manifest.get("epoch") != snap["epoch"]
                        or batch.manifest.get("purpose") != snap["purpose"]):
                    raise BatchInvalid("batch epoch/purpose differ from its snapshot's")
            except BatchInvalid as exc:
                report.rejected.append((d.name, str(exc)))
                if not dry_run:
                    m = hc.BATCH_ID_RE.match(d.name)
                    registry[d.name] = {"status": "rejected", "at": hc.now_iso(), "detail": str(exc),
                                        "snapshot_id": m.group(1) if m else None}
                    hc.write_json(_registry_path(root), registry)
                    _move(d, root / "quarantine" / "rejected")
                    _ack(root, d.name, "rejected", str(exc))
                continue
            if (enable["mode"] != "live" or snap["purpose"] != "live"
                    or snap["epoch"] != enable["epoch"]):
                # Shadow output, or made under a closed epoch (before a fallback):
                # never imported; the Mini stops re-sending it (§4.11).
                report.disabled.append(d.name)
                if not dry_run:
                    registry[d.name] = {"status": "disabled", "at": hc.now_iso(),
                                        "detail": f"purpose={snap['purpose']} epoch={snap['epoch']}"}
                    hc.write_json(_registry_path(root), registry)
                    _move(d, root / ("shadow" if snap["purpose"] == "shadow" else "quarantine/stale"))
                    _ack(root, d.name, "disabled", "shadow batch or closed epoch")
                continue
            live.append(batch)

        # §4.3: a main batch for tonight's snapshot in which the Mini reports
        # stage 1 or 2 failed is NOT imported (T11 r1-01); late batches are.
        tonight = sorted((sid for sid, rec in issued.items()
                          if hc.snapshot_key(sid)[0] == today and rec["purpose"] == "live"
                          and rec["epoch"] == enable["epoch"]), key=hc.snapshot_key)
        held = [b for b in live if b.snapshot_id in tonight and b.kind == "main"
                and _failed_stages(b)]
        for b in held:
            live.remove(b)
            print(f"ALERT: the Mini reported failed stages in {b.batch_id}: {_failed_stages(b)}; "
                  "tonight's batch not imported (§4.3)")
            if not dry_run:
                registry[b.batch_id] = {"status": "disabled", "at": hc.now_iso(),
                                        "snapshot_id": b.snapshot_id,
                                        "detail": f"mini stage failed: {_failed_stages(b)}"}
                hc.write_json(_registry_path(root), registry)
                _move(b.path, root / "quarantine" / "mini-failed")
                _ack(root, b.batch_id, "disabled", "the Mini reported a failed stage")
            report.disabled.append(b.batch_id)

        live.sort(key=lambda b: b.order)
        if live and not dry_run:
            apply_batches(live, store_path, content_dir, root, base_dir, report)
            for batch in live:
                _append_side_ledgers(batch, base_dir, root)
                _install_side_state(batch, base_dir, root)
                registry[batch.batch_id] = {"status": "imported", "at": hc.now_iso(),
                                            "snapshot_id": batch.snapshot_id}
                hc.write_json(_registry_path(root), registry)
                _ack(root, batch.batch_id, "imported")
                _move(batch.path, root / "archive")
                report.imported.append(batch.batch_id)
        elif live:
            report.imported.extend(f"(dry-run) {b.batch_id}" for b in live)

        if dry_run:
            return EXIT_OK, report
        _prune_archive(root, today)

        if enable["mode"] == "shadow":
            # The shadow-period cron job (gmia-handoff-import) only files the
            # Mini's batches under shadow/ and answers them (T11 r1-14): 0,
            # or 4 when a batch was malformed.
            return (EXIT_REJECTED if report.rejected else EXIT_OK), report
        if enable["mode"] != "live":
            return EXIT_NOT_LIVE, report
        tonight_main = {b: rec for b, rec in registry.items()
                        if rec.get("snapshot_id") in tonight and hc.BATCH_ID_RE.match(b)
                        and hc.BATCH_ID_RE.match(b).group(2) == "main"}
        imported = [b for b, rec in tonight_main.items() if rec.get("status") == "imported"]
        failed = [b for b, rec in tonight_main.items()
                  if rec.get("status") == "disabled"
                  and str(rec.get("detail", "")).startswith("mini stage failed")]
        bad = [b for b, rec in tonight_main.items() if rec.get("status") == "rejected"]
        # Any batch rejected this run alerts, even on a night whose main batch
        # did come in (a second, broken main batch must not pass silently,
        # T11 r2-01); Stage 3 still runs on rc 7.
        if report.rejected:
            print(f"ALERT: batch(es) rejected: {', '.join(b for b, _ in report.rejected)}")
        if imported:
            _record_night(root, today, "imported", hc.live_start_day(enable))
            rc = EXIT_LATE_REJECTED if report.rejected else EXIT_OK
        elif failed:
            # Recorded in the registry, so a same-day rerun says the same (r1-01).
            _record_night(root, today, "mini_failed", hc.live_start_day(enable))
            rc = EXIT_MINI_FAILED
        elif bad:
            _record_night(root, today, "rejected", hc.live_start_day(enable))
            rc = EXIT_REJECTED
        else:
            streak = _record_night(root, today, "missing", hc.live_start_day(enable))
            print(f"ALERT: no main batch from the Mini for tonight's snapshot "
                  f"({', '.join(tonight) or 'none exported'}); publishing from EC2's stored data")
            if streak >= 2:
                print(f"ESCALATION: {streak} nights in a row without a Mini batch -- check the Mini")
            rc = EXIT_MISSING
        return rc, report


def _failed_stages(batch: Batch) -> dict:
    st = batch.manifest.get("stage_status") or {}
    return {k: v for k, v in st.items() if k in ("stage1", "stage2") and v != 0}


def _print_report(rc: int, report: Report) -> None:
    print(f"handoff import: rc={rc} imported={len(report.imported)} new_rows={report.new_rows} "
          f"updated_groups={report.updated_groups} content_written={report.content_written} "
          f"quarantined={report.content_quarantined} rejected={len(report.rejected)} "
          f"disabled={len(report.disabled)} re-acked={len(report.duplicate)}")
    for bid, why in report.rejected:
        print(f"ALERT: rejected batch {bid}: {why}")
    for aid, why in report.skipped_new[:50]:
        print(f"  new row {aid} not stored: {why}")
    for c in report.conflicts[:100]:
        print(f"  CONFLICT {c}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", type=Path, default=None)
    ap.add_argument("--dry-run", action="store_true", help="check batches, change nothing")
    ap.add_argument("--set-mode", choices=hc.MODES,
                    help="change the handoff mode (opens a new epoch); a switch step, run by hand")
    ap.add_argument("--note", default="")
    ap.add_argument("--status", action="store_true", help="print mode, epoch and recent nights")
    args = ap.parse_args(argv)
    root = args.root or hc.handoff_root()
    try:
        if args.set_mode:
            print(json.dumps(hc.set_mode(root, args.set_mode, args.note), ensure_ascii=False))
            return EXIT_OK
        if args.status:
            print(json.dumps({"enable": hc.load_enable(root),
                              "nights": hc.read_json(root / "state" / "nights.json", default={})},
                             ensure_ascii=False, indent=1))
            return EXIT_OK
        rc, report = run_import(root, dry_run=args.dry_run)
    except TimeoutError as exc:
        print(f"ERROR: another import is running: {exc}")
        return EXIT_ERROR
    except Exception as exc:  # noqa: BLE001 -- cron alerts on the exit code
        print(f"ERROR: handoff import failed: {type(exc).__name__}: {exc}")
        return EXIT_ERROR
    _print_report(rc, report)
    return rc


if __name__ == "__main__":
    sys.exit(main())
