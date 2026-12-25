"""The liveness audit watches the Mini's receipts during the shadow trial too
(docs/mini-migration/SHADOW_MONITOR.md v1.0, user 12-20: option 2)."""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import handoff_common as hc  # noqa: E402
import gmia_liveness_audit as la  # noqa: E402

BJT = timezone(timedelta(hours=8))
DAILY = ("gmia-fetch", "gmia-nightly-test", "gmia-fetcher-health")


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "gmia-handoff"
    monkeypatch.setenv("GMIA_HANDOFF_ROOT", str(r))
    return r


def _start(root, mode, at):
    hc.set_mode(root, mode)
    path = root / "state" / "enable.json"
    e = json.loads(path.read_text())
    e["changed_at"] = at.isoformat()
    path.write_text(json.dumps(e))
    return e


def _receipt(root, task, run, finished, exit_code=0, timed_out=False, purpose="shadow", epoch=1):
    d = root / "inbox" / "reports" / task / run
    d.mkdir(parents=True)
    (d / "receipt.json").write_text(json.dumps({
        "task": task, "run_id": run, "started_at": finished.isoformat(),
        "finished_at": finished.isoformat(), "exit_code": exit_code, "timed_out": timed_out,
        "mini_code_sha": "x", "purpose": purpose, "epoch": epoch}))


def _verdicts(now):
    return {v["stage"]: v["status"] for v in la.check_handoff(now)}


def test_a_normal_shadow_night_raises_nothing(root):
    e = _start(root, "shadow", datetime(2026, 12, 20, 15, 0, tzinfo=BJT))
    night = datetime(2026, 12, 21, 4, 20, tzinfo=BJT)
    for t in DAILY:
        _receipt(root, t, f"{t}-1", night, epoch=e["epoch"])
    v = _verdicts(datetime(2026, 12, 21, 5, 2, tzinfo=BJT))
    assert v and all(s == la.OK for s in v.values()), v
    assert all(k.startswith(f"mini(shadow e{e['epoch']}):") for k in v)


def test_a_failed_or_timed_out_task_is_reported(root):
    e = _start(root, "shadow", datetime(2026, 12, 20, 15, 0, tzinfo=BJT))
    night = datetime(2026, 12, 21, 4, 20, tzinfo=BJT)
    _receipt(root, "gmia-fetch", "f1", night, exit_code=4, epoch=e["epoch"])
    _receipt(root, "gmia-fetcher-health", "h1", night, timed_out=True, epoch=e["epoch"])
    _receipt(root, "gmia-nightly-test", "n1", night, epoch=e["epoch"])
    v = _verdicts(datetime(2026, 12, 21, 5, 2, tzinfo=BJT))
    lab = f"mini(shadow e{e['epoch']})"
    assert v[f"{lab}:gmia-fetch"] == la.BAIL
    assert v[f"{lab}:gmia-fetcher-health"] == la.BAIL
    assert v[f"{lab}:gmia-nightly-test"] == la.OK


def test_a_mini_that_sends_nothing_is_reported(root):
    e = _start(root, "shadow", datetime(2026, 12, 20, 15, 0, tzinfo=BJT))
    lab = f"mini(shadow e{e['epoch']})"
    assert _verdicts(datetime(2026, 12, 21, 5, 2, tzinfo=BJT))[f"{lab}:gmia-fetch"] == la.OK  # grace
    assert _verdicts(datetime(2026, 12, 21, 7, 0, tzinfo=BJT))[f"{lab}:gmia-fetch"] == la.STALE


def test_live_and_old_epoch_receipts_do_not_count_in_shadow(root):
    e = _start(root, "shadow", datetime(2026, 12, 20, 15, 0, tzinfo=BJT))
    night = datetime(2026, 12, 21, 4, 20, tzinfo=BJT)
    _receipt(root, "gmia-fetch", "live", night, purpose="live", epoch=e["epoch"])
    _receipt(root, "gmia-fetch", "old", night, epoch=e["epoch"] - 1)
    v = _verdicts(datetime(2026, 12, 21, 7, 0, tzinfo=BJT))
    assert v[f"mini(shadow e{e['epoch']}):gmia-fetch"] == la.STALE


def test_offsets_cannot_hide_a_later_failure(root):
    """sm4-04: compared in UTC, not as strings."""
    e = _start(root, "shadow", datetime(2026, 12, 20, 15, 0, tzinfo=BJT))
    _receipt(root, "gmia-fetch", "ok", datetime(2026, 12, 21, 4, 0, tzinfo=BJT), epoch=e["epoch"])
    _receipt(root, "gmia-fetch", "bad", datetime(2026, 12, 20, 20, 43, tzinfo=timezone.utc),
             exit_code=1, epoch=e["epoch"])
    v = _verdicts(datetime(2026, 12, 21, 5, 2, tzinfo=BJT))
    assert v[f"mini(shadow e{e['epoch']}):gmia-fetch"] == la.BAIL


def test_off_reports_nothing_and_live_is_unchanged(root):
    assert la.check_handoff(datetime.now(timezone.utc)) == []
    _start(root, "live", datetime(2026, 12, 20, 15, 0, tzinfo=BJT))
    v = _verdicts(datetime(2026, 12, 21, 7, 0, tzinfo=BJT))
    assert v and all(k.startswith("mini:") or k.startswith("handoff") for k in v)
