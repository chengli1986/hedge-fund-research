"""The discovery email's "Mini 代办" section (DISCOVERY-FALLBACK §4.1⑤)."""
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import candidate_assist_report as car  # noqa: E402

TODAY = date(2026, 12, 31)
REQ = {"id": "a:screen:t", "kind": "page", "stage": "screen", "urls": ["u"],
       "requested_at": "2026-12-29T09:05:00+08:00", "attempts": 1, "counted_days": ["2026-12-30"]}


def test_lists_requests_results_and_trial_waits(tmp_path):
    (tmp_path / "last-apply.json").write_text(json.dumps({
        "date": "2026-12-31", "overdue": False,
        "applied": [{"candidate_id": "b", "stage": "backfill", "outcome": "answered",
                     "links": 12, "articles": [{"title": "Outlook 2027", "date": "2026-12-20"}]}],
        "counted": [{"candidate_id": "a", "stage": "screen", "outcome": "blocked", "attempts": 1}]}))
    cands = [{"id": "a", "name": "Acme", "status": "discovered",
              "access_block": {"stage": "screen", "http_status": 403}, "mini_request": dict(REQ)},
             {"id": "b", "name": "Beta", "status": "rejected"},
             {"id": "v", "name": "Vee", "status": "visitable",
              "access_block": {"stage": "entrypoint", "http_status": 429}}]
    out = car.mini_section(cands, tmp_path, TODAY)
    assert "Mini 代办" in out and "Acme" in out and "1/3 晚" in out and "2 天" in out
    assert "Outlook 2027" in out and "12 条带日期链接" in out
    assert "等第 2 期 Mini 试运行" in out and "Vee" in out
    assert "⚠️" not in out


def test_old_summary_is_not_shown_and_overdue_is_red(tmp_path):
    (tmp_path / "last-apply.json").write_text(json.dumps({
        "date": "2026-12-30", "overdue": True,
        "counted": [{"candidate_id": "a", "stage": "screen", "outcome": "blocked"}]}))
    cands = [{"id": "a", "name": "Acme", "status": "discovered", "mini_request": dict(REQ)}]
    out = car.mini_section(cands, tmp_path, TODAY)
    assert "Mini 也被拦" not in out
    assert "连续 3 晚" in out and car.RED in out


def test_no_files_yet(tmp_path):
    out = car.mini_section([{"id": "x", "status": "seed"}], tmp_path / "missing", TODAY)
    assert "（无）" in out
