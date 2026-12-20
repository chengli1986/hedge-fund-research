#!/usr/bin/env python3
"""T5: export tonight's read-only snapshot for the Mac Mini (TASKBOOK §4.4).

Runs on EC2 at 03:20 BJT, before the Mini's 03:45 fetch. The snapshot is the
Mini's starting point for the night -- it never reuses yesterday's working
copy -- so it carries everything stages 0-2 read:

    articles.jsonl          the whole store, byte for byte (under the store lock)
    sources.json            EC2's effective config/sources.json (§4.1, r4-09:
                            the Mini never takes source config from GitHub)
    entrypoints.json        config/entrypoints.json (stage 1 picks the active URL)
    inspection_state.json   config/inspection_state.json (stage 1 metrics), if any
    fund_candidates.json    config/fund_candidates.json as EC2 has it (the health
                            probe's --include-validated reads it; EC2's copy is
                            the effective one, like sources.json), if any
    ab-gate.jsonl           data/ab-gate.jsonl: the A/B gate's history, so the
                            Mini judges "failed last time too" against EC2's one
                            record and keeps none of its own; empty when EC2 has
                            none yet (the Mini stops the task on a missing file)
    msci-form-pause.json    data/msci-form-pause.json, if any: an MSCI form pause
                            set on EC2 that the Mini must inherit (§4.8a)
    audit-baseline/*.txt    the weekly content audit's accepted baselines
    content-manifest.json   {name: sha256} of content/*.txt -- the Mini syncs its
                            read-only mirror against this (receiver content-delta)
    pending-content.json    ids stage 2 would fetch now: a hint only, the Mini
                            recomputes the queue after its own stage 1/1b
    manifest.json           ids, epoch, purpose, sha256 + size of every file above
    READY                   sha256 of manifest.json; written last

Written into outbox/snapshots/.tmp-<id>/ and renamed into place, so a reader
never sees half a snapshot. With the handoff mode "off" nothing is exported.

Exit: 0 exported (or mode off), 1 could not export.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import handoff_common as hc
import jsonl_store

BASE_DIR = Path(__file__).resolve().parent
KEEP_SNAPSHOTS = 7


def _git_head(repo: Path) -> str:
    try:
        return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                              text=True, timeout=10, check=True).stdout.strip()
    except Exception:  # noqa: BLE001 -- the sha is informational
        return "unknown"


def _next_snapshot_id(snap_dir: Path, registry: Path, day: str) -> str:
    """S<day>-<NN>, one past the highest NN issued today (registry or on disk)."""
    used = set(hc.read_issued(registry.parent.parent))
    if snap_dir.exists():
        used.update(p.name for p in snap_dir.iterdir())
    nn = max((hc.snapshot_key(s)[1] for s in used
              if hc.SNAPSHOT_ID_RE.match(s) and hc.snapshot_key(s)[0] == day), default=0) + 1
    if nn > 99:
        raise RuntimeError(f"more than 99 snapshots on {day}")
    return f"S{day}-{nn:02d}"


def pending_content_ids(rows: list[dict]) -> list[str]:
    """What stage 2 would fetch now, by its own rule (a hint for the Mini)."""
    try:
        import fetch_content
        return [r["id"] for r in rows if r.get("id") and fetch_content.is_content_pending(r)]
    except Exception as exc:  # noqa: BLE001 -- a hint; the Mini recomputes it
        print(f"WARN: pending-content hint not computed: {type(exc).__name__}: {exc}")
        return []


def export(root: Path, base_dir: Path = BASE_DIR, now=None, keep: int = KEEP_SNAPSHOTS) -> str | None:
    """Write one snapshot; return its id (None when the mode is off)."""
    enable = hc.load_enable(root)
    if enable["mode"] == "off":
        print("handoff mode is off: no snapshot exported")
        return None
    snap_dir = root / "outbox" / "snapshots"
    registry = root / "state" / "snapshots.jsonl"
    snap_dir.mkdir(parents=True, exist_ok=True)
    with hc.exclusive_lock(root / "state" / "export.lock", timeout=30):
        day = hc.business_date(now)
        sid = _next_snapshot_id(snap_dir, registry, day)
        tmp = snap_dir / f".tmp-{sid}"
        if tmp.exists():
            shutil.rmtree(tmp)
        tmp.mkdir()
        try:
            files: dict[str, dict] = {}

            def put(name: str, data: bytes) -> None:
                dest = tmp / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                files[name] = {"sha256": hc.sha256_bytes(data), "bytes": len(data)}

            store = base_dir / "data" / "articles.jsonl"
            # Byte for byte under the shared lock: a copy taken mid-rewrite
            # would hand the Mini a store that never existed.
            with jsonl_store.file_lock(store, exclusive=False):
                store_bytes = store.read_bytes() if store.exists() else b""
            put("articles.jsonl", store_bytes)
            rows, damaged = jsonl_store._parse_rows(store, store_bytes, None, None)

            for name, src in (("sources.json", "config/sources.json"),
                              ("entrypoints.json", "config/entrypoints.json"),
                              ("inspection_state.json", "config/inspection_state.json"),
                              ("fund_candidates.json", "config/fund_candidates.json")):
                p = base_dir / src
                if p.exists():
                    put(name, p.read_bytes())
                elif name == "sources.json":
                    raise FileNotFoundError(p)

            ab = base_dir / "data" / "ab-gate.jsonl"
            if ab.exists():
                with jsonl_store.file_lock(ab, exclusive=False):
                    put("ab-gate.jsonl", ab.read_bytes())
            else:
                put("ab-gate.jsonl", b"")
            pause = base_dir / "data" / "msci-form-pause.json"
            if pause.exists():
                put("msci-form-pause.json", pause.read_bytes())

            baseline = base_dir / "logs" / "content-audit" / "baseline"
            if baseline.is_dir():
                for p in sorted(baseline.glob("*.txt")):
                    put(f"audit-baseline/{p.name}", p.read_bytes())

            content_dir = base_dir / "content"
            manifest_content = {p.name: hc.sha256_file(p)
                                for p in sorted(content_dir.glob("*.txt"))} if content_dir.is_dir() else {}
            put("content-manifest.json",
                json.dumps(manifest_content, sort_keys=True).encode("utf-8"))
            put("pending-content.json",
                json.dumps(pending_content_ids(rows)).encode("utf-8"))

            manifest = {
                "format": hc.FORMAT, "snapshot_id": sid, "business_date": day,
                "created_at": hc.now_iso(), "epoch": enable["epoch"], "purpose": enable["mode"],
                "ec2_code_sha": _git_head(base_dir), "store_rows": len(rows),
                "store_damaged_rows": damaged, "content_files": len(manifest_content),
                "files": files,
            }
            mbytes = (json.dumps(manifest, sort_keys=True, indent=1) + "\n").encode("utf-8")
            (tmp / "manifest.json").write_bytes(mbytes)
            (tmp / "READY").write_text(hc.sha256_bytes(mbytes) + "\n", encoding="ascii")
            for p in tmp.rglob("*"):
                if p.is_file():
                    p.chmod(0o444)
            hc.fsync_dir(tmp)
            # Issue (register) BEFORE the snapshot becomes downloadable: a
            # crash in between then leaves a registered snapshot nobody can
            # fetch, never a fetchable one whose batches EC2 would refuse as
            # "not issued here" (T11 r1-13).
            hc.append_issued(root, {"snapshot_id": sid, "epoch": enable["epoch"],
                                    "purpose": enable["mode"],
                                    "created_at": manifest["created_at"]})
            (tmp).rename(snap_dir / sid)
            hc.fsync_dir(snap_dir)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        _prune(snap_dir, keep)
    print(f"exported snapshot {sid} (purpose={enable['mode']}, epoch={enable['epoch']}, "
          f"{len(rows)} rows, {len(manifest_content)} content files)")
    return sid


def _prune(snap_dir: Path, keep: int) -> None:
    ready = sorted((p for p in snap_dir.iterdir() if hc.SNAPSHOT_ID_RE.match(p.name)),
                   key=lambda p: hc.snapshot_key(p.name))
    for p in ready[:-keep] if keep else []:
        for f in p.rglob("*"):
            if f.is_file():
                f.chmod(0o644)
        shutil.rmtree(p, ignore_errors=True)


def latest_ready(root: Path) -> Path | None:
    """The newest snapshot whose READY matches its manifest, or None."""
    snap_dir = root / "outbox" / "snapshots"
    if not snap_dir.is_dir():
        return None
    for p in sorted((p for p in snap_dir.iterdir() if hc.SNAPSHOT_ID_RE.match(p.name)),
                    key=lambda p: hc.snapshot_key(p.name), reverse=True):
        try:
            if (p / "READY").read_text(encoding="ascii").strip() == hc.sha256_file(p / "manifest.json"):
                return p
        except OSError:
            continue
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", type=Path, default=None, help="handoff root (default ~/gmia-handoff)")
    args = ap.parse_args(argv)
    root = args.root or hc.handoff_root()
    try:
        export(root)
    except Exception as exc:  # noqa: BLE001 -- cron alerts on the exit code
        print(f"ERROR: snapshot export failed: {type(exc).__name__}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
