#!/usr/bin/env python3
"""09:03 discovery, first step: use what the Mac Mini brought back
(DISCOVERY-FALLBACK.md §4.1②④, §4.2; CANDIDATE_ASSIST_CONTRACT.md §3).

Each run the Mini sent (handoff_reports.py filed it under
data/candidate-assist/<run_id>/) is used once:

  answered   the page goes to the step that was refused -- its own
             judge-and-write function, marked via "mini"; the request closes,
             the block stays (EC2 itself is still refused). article_texts for
             the discovery agent are left on the request for it to score.
  blocked / error / too_large
             one night counted per Beijing day; after 3 the request is
             withdrawn, access_block.mini_exhausted is set and the step's
             original rule applies from the next EC2 attempt on.
  not_run    nothing (the Mini ran out of budget before it).

A stale run (the Mini saw an old snapshot) visits nothing and counts
nothing. The discovery chain stays the only writer of config/. Errors are
logged; the exit code is 1 only when the step itself crashed.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

import discover_candidate_entrypoints as dce  # noqa: E402
import discover_fund_sites as dfs  # noqa: E402
import screen_fund_candidates as sfc  # noqa: E402
from entrypoint_scorer import load_weights  # noqa: E402
from status_util import (BJT, MAX_MINI_NIGHTS, decode_html, is_block, pending_request,  # noqa: E402
                         tag_note, write_json_atomic)

log = logging.getLogger("apply_candidate_assist")
ASSIST_SUBDIR = Path("data") / "candidate-assist"
COUNTED = ("blocked", "error", "too_large")
OVERDUE_NIGHTS = 3


def _read(run_dir: Path, page: dict | None) -> str | None:
    """The decoded body of a page the Mini sent, or None."""
    rel = (page or {}).get("body_file")
    if not rel:
        return None
    p = (run_dir / rel).resolve()
    if run_dir.resolve() not in p.parents or not p.is_file():
        return None
    return decode_html(p.read_bytes(), page.get("content_type"))


def _ok(page: dict | None) -> bool:
    s = (page or {}).get("http_status")
    return isinstance(s, int) and 200 <= s < 300


def _use_page(c: dict, res: dict, run_dir: Path, candidates: list[dict], ep_data: dict,
              now: str) -> None:
    stage = res["stage"]
    pages = res.get("pages") or []
    main = pages[0] if pages else None
    if stage == "discover":
        html = _read(run_dir, main)
        if _ok(main) and html is not None:
            dfs.apply_discovery(candidates, c, dfs.discovery_from_html(c, html), via="mini")
        # Not 2xx: EC2's own rule skips the seed (raise_for_status); nothing to write.
    elif stage == "screen":
        html = _read(run_dir, main)
        if main is not None and html is not None:
            result = sfc.screen_from_mini(main, html)
            result["id"] = c["id"]
            sfc.apply_screen(c, result, now, via="mini")
    elif stage == "entrypoint":
        bodies = {p["url"]: _read(run_dir, p) for p in pages if _ok(p)}
        weights = load_weights(str(dce.WEIGHTS_FILE))
        result = dce.validate_candidate(c, weights, fetch=bodies.get)
        dce.apply_validation(c, result, ep_data, now, via="mini")


def _count_night(c: dict, req: dict, day: str, now: str) -> bool:
    """One more night the Mini could not get through; True if it was the last."""
    if day not in req.setdefault("counted_days", []):
        req["counted_days"].append(day)
        req["attempts"] = int(req.get("attempts") or 0) + 1
    if req["attempts"] < MAX_MINI_NIGHTS:
        return False
    c.pop("mini_request", None)
    block = c.setdefault("access_block", {"stage": req.get("stage"), "http_status": None,
                                          "block_title": None, "url": (req.get("urls") or [""])[0],
                                          "at": now})
    block["mini_exhausted"] = True
    tag_note(c, f"[{now[:10]}] EC2 和 Mini 都被拦（{req.get('stage')}，Mini 试了 "
                f"{req['attempts']} 晚）")
    return True


def apply_run(run_id: str, run_dir: Path, assist: dict, candidates: list[dict], ep_data: dict,
              now: str, summary: dict) -> None:
    by_id = {c["id"]: c for c in candidates}
    day = str(assist.get("assist_date") or "")
    for res in assist.get("requests") or []:
        c = by_id.get(res.get("candidate_id"))
        req = pending_request(c) if c else None
        if not req or req.get("id") != res.get("request_id"):
            summary["late"].append(res.get("request_id"))
            log.info("result for %s does not match an open request; logged only",
                     res.get("request_id"))
            continue
        outcome = res.get("outcome")
        arts = res.get("articles") or []
        if (outcome == "answered" and req.get("kind") == "article_texts" and arts
                and not any(a.get("text_file") for a in arts)
                and any(is_block(a.get("http_status"), a.get("block_title") or "") for a in arts)):
            # The research page opened, every sampled article was refused:
            # nothing to score from (code review 1/3 #3).
            outcome = "blocked"
        entry = {"candidate_id": c["id"], "stage": req.get("stage"), "kind": req.get("kind"),
                 "outcome": outcome, "run_id": run_id}
        if outcome == "answered":
            if req.get("kind") == "article_texts" and req.get("stage") == "agent":
                req["result"] = {"run_id": run_id, "dir": str(ASSIST_SUBDIR / run_id)}
            else:
                if req.get("kind") == "page":
                    try:
                        _use_page(c, res, run_dir, candidates, ep_data, now)
                    except Exception as exc:  # noqa: BLE001 -- counted as a failed night
                        log.warning("%s: could not use the Mini's pages (%s: %s)",
                                    c["id"], type(exc).__name__, exc)
                        entry.update(outcome="error", error=str(exc)[:200])
                        entry["exhausted"] = _count_night(c, req, day, now)
                        entry["attempts"] = req.get("attempts")
                        summary["counted"].append(entry)
                        continue
                else:
                    entry.update(links=len(res.get("links") or []),
                                 articles=[{k: a.get(k) for k in ("url", "title", "date", "chars")}
                                           for a in res.get("articles") or []])
                c.pop("mini_request", None)
                c.setdefault("access_block", {"stage": req.get("stage")})["mini_result"] = {
                    "run_id": run_id, "outcome": outcome, "at": now}
            entry["status"] = c.get("status")
            summary["applied"].append(entry)
        elif outcome in COUNTED:
            entry["exhausted"] = _count_night(c, req, day, now)
            entry["attempts"] = req.get("attempts")
            summary["counted"].append(entry)


def assist_overdue(state: dict, today: date, candidates: list[dict]) -> bool:
    """True when a request has waited OVERDUE_NIGHTS nights and none of them
    brought a usable (non-stale) receipt: the Mini is not running, not
    installed or not getting through. The email shows it red (§4.1②)."""
    nights = state.get("nights") or {}
    window = [(today - timedelta(days=i)).isoformat() for i in range(OVERDUE_NIGHTS)]
    if any(nights.get(d) == "ok" for d in window):
        return False
    first = (today - timedelta(days=OVERDUE_NIGHTS - 1)).isoformat()
    for c in candidates:
        r = pending_request(c)
        if r and str(r.get("requested_at", ""))[:10] < first:
            return True
    return False


def run(base_dir: Path = BASE_DIR, now: datetime | None = None) -> dict:
    now_dt = (now or datetime.now(BJT)).astimezone(BJT)
    now_s = now_dt.isoformat()
    cand_path = base_dir / "config" / "fund_candidates.json"
    ep_path = base_dir / "config" / "candidate_entrypoints.json"
    assist_dir = base_dir / ASSIST_SUBDIR
    state_path = assist_dir / "state.json"
    summary: dict = {"at": now_s, "date": now_dt.date().isoformat(), "runs": [], "applied": [],
                     "counted": [], "late": []}
    # No run filed yet (the Mini task not installed) still counts as nights
    # without a receipt, so the email can turn red (§4.1②).
    assist_dir.mkdir(parents=True, exist_ok=True)
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
    state.setdefault("applied", {})
    state.setdefault("nights", {})
    candidates = json.loads(cand_path.read_text(encoding="utf-8"))
    ep_data = json.loads(ep_path.read_text(encoding="utf-8")) if ep_path.is_file() else {}
    ep_data.setdefault("sources", {})
    before = json.dumps([candidates, ep_data], sort_keys=True)

    for run_dir in sorted(p for p in assist_dir.iterdir() if p.is_dir() and p.name[0] != "."):
        if run_dir.name in state["applied"]:
            continue
        try:
            assist = json.loads((run_dir / "assist.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("%s: unreadable assist.json (%s); skipped", run_dir.name, exc)
            state["applied"][run_dir.name] = {"at": now_s, "error": str(exc)[:200]}
            continue
        day = str(assist.get("assist_date") or "")
        if assist.get("stale"):
            if day and state["nights"].get(day) != "ok":
                state["nights"][day] = "stale"
        else:
            if day:
                state["nights"][day] = "ok"
            apply_run(run_dir.name, run_dir, assist, candidates, ep_data, now_s, summary)
        state["applied"][run_dir.name] = {"at": now_s, "assist_date": day,
                                          "stale": bool(assist.get("stale"))}
        summary["runs"].append(run_dir.name)

    if json.dumps([candidates, ep_data], sort_keys=True) != before:
        write_json_atomic(cand_path, candidates)
        write_json_atomic(ep_path, ep_data)
    summary["overdue"] = assist_overdue(state, now_dt.date(), candidates)
    write_json_atomic(state_path, state)
    write_json_atomic(assist_dir / "last-apply.json", summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.parse_args(argv)
    try:
        s = run()
    except Exception as exc:  # noqa: BLE001 -- logged; discovery goes on without it
        log.error("apply_candidate_assist failed: %s: %s", type(exc).__name__, exc)
        return 1
    print(f"Mini results: {len(s['runs'])} run(s), {len(s['applied'])} used, "
          f"{len(s['counted'])} counted, {len(s['late'])} unmatched"
          + ("; MINI OVERDUE" if s.get("overdue") else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
