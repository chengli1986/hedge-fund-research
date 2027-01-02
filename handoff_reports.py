#!/usr/bin/env python3
"""T10: take in the reports the Mac Mini's weekly tasks send back (TASKBOOK §4.5, §4.7).

The Mini has no mail credentials (§8 item 4), so EC2 files what it sends and
mails on its behalf, with the rules each task always had:

  gmia-content-audit  content-audit-*.json -> logs/content-audit/, accepted
                      baselines (baseline/*.txt) -> logs/content-audit/baseline/;
                      mailed when it has alerts (content_audit.py --email rule)
  gmia-ab-gate        ab-gate.jsonl rows -> appended to data/ab-gate.jsonl
                      (the health page reads them); a failed run alerts through
                      its receipt (gmia_liveness_audit.py)
  gmia-candidate-assist  the whole run -> data/candidate-assist/<run_id>/, used by
                      the 09:03 discovery run (scripts/apply_candidate_assist.py)

gmia-fetcher-health is read directly by `gmia-fetcher-health.py --from-mini`,
gmia-nightly-test and gmia-fetch only through their receipts.

Every run is handled once (state/reports-done.json, written after the
run's files are in place and the mail went out; a failed mail is retried on
the next run). Exit 0 ok, 1 something could not be handled.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import handoff_common as hc

BASE_DIR = Path(__file__).resolve().parent
TASKS = ("gmia-content-audit", "gmia-ab-gate", "gmia-candidate-assist")


def _runs(root: Path, task: str) -> list[Path]:
    d = root / "inbox" / "reports" / task
    if not d.is_dir():
        return []
    return sorted(p for p in d.iterdir() if hc.RUN_ID_RE.match(p.name))


def handle_content_audit(run: Path, base_dir: Path, send) -> None:
    import importlib.util
    reports = sorted(run.glob("content-audit-*.json"))
    baselines = sorted((run / "baseline").glob("*.txt")) if (run / "baseline").is_dir() else []
    dest = base_dir / "logs" / "content-audit"
    if baselines:
        # A `content_audit.py --accept` run sends only baselines and no report
        # (T11 r1-23); a weekly run may send both.
        (dest / "baseline").mkdir(parents=True, exist_ok=True)
        for p in baselines:
            hc.write_atomic(dest / "baseline" / p.name, p.read_bytes())
    if not reports:
        receipt = hc.read_json(run / "receipt.json", default={})
        if receipt.get("exit_code") == 0 and not baselines:
            raise RuntimeError(f"{run.name}: exit 0 but neither a report nor a baseline")
        return                                   # a failed run: its receipt alerts
    dest.mkdir(parents=True, exist_ok=True)
    for p in reports:
        shutil.copyfile(p, dest / p.name)
    report = json.loads(reports[-1].read_text(encoding="utf-8"))
    spec = importlib.util.spec_from_file_location("content_audit", base_dir / "scripts" / "content_audit.py")
    ca = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ca)
    results = report.get("results") or []
    alerts = [r for r in results if ca.is_alert(r)]
    if alerts:
        subject = f"GMIA 每周正文体检：{len(alerts)} 篇需要处理（Mac Mini）"
        html_body = ca.render_email(results, report.get("sources_audited", 0),
                                    report.get("skipped_gone", 0))
        if not send(ca, html_body, subject):
            raise RuntimeError("content audit mail did not go out")


def handle_ab_gate(run: Path, base_dir: Path, send) -> None:
    import jsonl_store
    p = run / "ab-gate.jsonl"
    if not p.is_file():
        return
    rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
    jsonl_store.append_rows(base_dir / "data" / "ab-gate.jsonl", rows)


def handle_candidate_assist(run: Path, base_dir: Path, send) -> None:
    """File the run as it came under data/candidate-assist/<run_id>/ (not in
    git); the 09:03 discovery run uses it (scripts/apply_candidate_assist.py,
    DISCOVERY-FALLBACK §4.1④). A run already filed is left as it is."""
    dest = base_dir / "data" / "candidate-assist" / run.name
    if dest.exists():
        return
    tmp = dest.with_name(f".tmp-{run.name}")
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.copytree(run, tmp, symlinks=False)
    tmp.rename(dest)


HANDLERS = {"gmia-content-audit": handle_content_audit, "gmia-ab-gate": handle_ab_gate,
            "gmia-candidate-assist": handle_candidate_assist}


def _send(ca, html_body: str, subject: str) -> bool:
    return bool(ca.send_email(html_body, subject))


def run(root: Path, base_dir: Path = BASE_DIR, send=_send, tasks=TASKS) -> int:
    done_path = root / "state" / "reports-done.json"
    rc = 0
    with hc.exclusive_lock(root / "state" / "reports.lock", timeout=0):
        done = hc.read_json(done_path, default={})
        enable = hc.load_enable(root)
        for task in tasks:
            for run_dir in _runs(root, task):
                key = f"{task}/{run_dir.name}"
                if key in done:
                    continue
                try:
                    receipt = hc.read_json(run_dir / "receipt.json", default={})
                    if not hc.receipt_is_current(receipt, enable):
                        # Shadow or old-epoch run: kept for comparison, never
                        # installed or mailed (T11 r1-17). Decided again on a
                        # later run only if it were to become current -- it can't.
                        if enable.get("mode") == "live":
                            done[key] = f"skipped: purpose={receipt.get('purpose')} " \
                                        f"epoch={receipt.get('epoch')}"
                            hc.write_json(done_path, done)
                        continue
                    HANDLERS[task](run_dir, base_dir, send)
                except Exception as exc:  # noqa: BLE001 -- reported, retried next run
                    print(f"ERROR: {key}: {type(exc).__name__}: {exc}")
                    rc = 1
                    continue
                done[key] = hc.now_iso()
                hc.write_json(done_path, done)
                print(f"handled {key}")
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", type=Path, default=None)
    ap.add_argument("--task", choices=TASKS, action="append")
    args = ap.parse_args(argv)
    try:
        return run(args.root or hc.handoff_root(), tasks=tuple(args.task or TASKS))
    except TimeoutError as exc:
        print(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
