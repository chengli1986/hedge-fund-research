"""Candidates waiting on the Mini are left alone by stall routing, the trial
queue and the health probe (DISCOVERY-FALLBACK §4.1②, §4.2)."""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import detect_stalled_candidates as dsc  # noqa: E402


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


OLD = "2026-12-01T09:00:00+08:00"
REQ = {"id": "x:screen:t", "kind": "page", "stage": "screen", "urls": ["u"],
       "requested_at": OLD, "attempts": 1, "counted_days": []}
BLOCK = {"stage": "entrypoint", "http_status": 403, "block_title": None, "url": "u", "at": OLD}


def test_stall_routing_skips_a_pending_request():
    cands = [
        {"id": "a", "status": "screen_failed", "status_since": OLD, "mini_request": dict(REQ)},
        {"id": "b", "status": "seed", "status_since": OLD, "mini_request": dict(REQ)},
        {"id": "c", "status": "screen_failed", "status_since": OLD},
    ]
    ids = [a["id"] for a in dsc.find_stalled(cands, dsc.DEFAULT_THRESHOLD_DAYS)]
    assert ids == ["c"]


def test_trial_queue_skips_an_open_block(monkeypatch):
    tm = _load("gtm_assist", "gmia-trial-manager.py")
    cands = [
        {"id": "blocked", "status": "visitable", "quality": "HIGH", "fit_score": 0.9,
         "access_block": dict(BLOCK)},
        {"id": "free", "status": "visitable", "quality": "HIGH", "fit_score": 0.8},
    ]
    monkeypatch.setattr(tm, "load_candidates", lambda: cands)
    ids = [c["id"] for c in tm.get_trial_queue({"history": [], "active_trials": []})]
    assert "blocked" not in ids and "free" in ids


def test_health_probe_skips_an_open_block(monkeypatch, tmp_path):
    gfh = _load("gfh_assist", "scripts/gmia-fetcher-health.py")
    f = tmp_path / "fund_candidates.json"
    f.write_text(json.dumps([
        {"id": "blocked", "status": "visitable", "access_block": dict(BLOCK)},
        {"id": "free", "status": "visitable"},
    ]))
    monkeypatch.setattr(gfh, "CANDIDATES_FILE", f)
    monkeypatch.setattr(gfh, "_active_trial_ids", lambda: set())
    assert [c["id"] for c in gfh.load_validated_candidates()] == ["free"]
