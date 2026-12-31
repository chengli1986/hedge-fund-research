"""Shared block record / Mini request helpers (DISCOVERY-FALLBACK.md §4.1)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import status_util as su  # noqa: E402

NOW = "2026-12-31T09:05:00+08:00"
LATER = "2027-01-01T09:05:00+08:00"


def cand(**kw):
    c = {"id": "acme", "status": "discovered", "research_url": "https://acme.com/insights"}
    c.update(kw)
    return c


def test_block_rules():
    assert su.is_block(403) and su.is_block(429)
    assert su.is_block(200, "Just a moment...") and su.is_block(200, "Access Denied")
    assert not su.is_block(200, "Insights | Acme")
    assert not su.is_block(None) and not su.is_block(503) and not su.is_block(404)


def test_record_creates_request_and_holds():
    c = cand()
    held = su.record_block(c, "screen", 403, "", c["research_url"], kind="page",
                           urls=[c["research_url"]], now=NOW)
    assert held is True
    assert c["access_block"] == {"stage": "screen", "http_status": 403, "block_title": None,
                                 "url": c["research_url"], "at": NOW}
    r = c["mini_request"]
    assert r["id"] == f"acme:screen:{NOW}" and r["kind"] == "page" and r["stage"] == "screen"
    assert r["urls"] == [c["research_url"]] and r["attempts"] == 0 and r["counted_days"] == []
    assert c["status"] == "discovered"          # the step writes no result


def test_reblock_updates_block_but_keeps_request_and_attempts():
    c = cand()
    su.record_block(c, "screen", 403, "", c["research_url"], kind="page",
                    urls=[c["research_url"]], now=NOW)
    c["mini_request"]["attempts"] = 2
    c["mini_request"]["counted_days"] = ["2026-12-30", "2026-12-31"]
    held = su.record_block(c, "screen", 429, "", c["research_url"], kind="page",
                           urls=[c["research_url"]], now=LATER)
    assert held is True
    assert c["access_block"]["http_status"] == 429 and c["access_block"]["at"] == LATER
    assert c["mini_request"]["id"] == f"acme:screen:{NOW}"
    assert c["mini_request"]["attempts"] == 2


def test_trial_candidate_only_records():
    c = cand(status="visitable")
    held = su.record_block(c, "agent", 403, "", c["research_url"], kind="article_texts",
                           urls=[c["research_url"]], now=NOW, in_trial=True)
    assert held is False
    assert c["access_block"]["stage"] == "agent"
    assert "mini_request" not in c


def test_exhausted_step_is_not_requested_again_and_marker_survives():
    c = cand(access_block={"stage": "screen", "http_status": 403, "block_title": None,
                           "url": "u", "at": NOW, "mini_exhausted": True})
    held = su.record_block(c, "screen", 403, "", "u", kind="page", urls=["u"], now=LATER)
    assert held is False
    assert "mini_request" not in c
    assert c["access_block"]["mini_exhausted"] is True and c["access_block"]["at"] == LATER


def test_exhausted_marker_is_per_stage():
    c = cand(access_block={"stage": "screen", "http_status": 403, "block_title": None,
                           "url": "u", "at": NOW, "mini_exhausted": True})
    held = su.record_block(c, "entrypoint", 403, "", "u", kind="page", urls=["u"], now=LATER)
    assert held is True
    assert "mini_exhausted" not in c["access_block"]
    assert c["mini_request"]["stage"] == "entrypoint"


def test_one_request_at_a_time():
    c = cand()
    su.record_block(c, "screen", 403, "", "u", kind="page", urls=["u"], now=NOW)
    held = su.record_block(c, "agent", 403, "", "v", kind="article_texts", urls=["v"], now=LATER)
    assert held is True
    assert c["mini_request"]["stage"] == "screen"


def test_block_title_recorded():
    c = cand()
    su.record_block(c, "screen", 200, "Just a moment...", "u", kind="page", urls=["u"], now=NOW)
    assert c["access_block"]["block_title"] == "Just a moment..."


def test_clear_on_own_success_same_stage_only():
    c = cand()
    su.record_block(c, "screen", 403, "", "u", kind="page", urls=["u"], now=NOW)
    assert su.clear_block(c, "entrypoint") is False
    assert "access_block" in c and "mini_request" in c
    assert su.clear_block(c, "screen") is True
    assert "access_block" not in c and "mini_request" not in c


def test_pending_request():
    c = cand()
    assert su.pending_request(c) is None
    su.record_block(c, "screen", 403, "", "u", kind="page", urls=["u"], now=NOW)
    assert su.pending_request(c)["stage"] == "screen"


def test_a_step_the_mini_already_answered_is_not_requested_again():
    """DISCOVERY-FALLBACK §4.1② (12-31): the Mini's answer was used but the
    step did not move on (no research page, no entrypoint). EC2 refused again
    at the same step: block updated, no new request, the original rule runs
    -- otherwise the Mini would open the site every night and the seed's
    stall routing would never fire."""
    c = {"id": "acme", "status": "seed",
         "access_block": {"stage": "discover", "http_status": 403, "block_title": None,
                          "url": "u", "at": "t",
                          "mini_result": {"run_id": "r", "outcome": "answered", "at": "t"}}}
    held = su.record_block(c, "discover", 403, "", "u", kind="page", urls=["u"])
    assert held is False and "mini_request" not in c
    assert c["access_block"]["mini_result"]["run_id"] == "r"
    # Another step is a new block: the Mini is asked again.
    assert su.record_block(c, "screen", 403, "", "u", kind="page", urls=["u"]) is True
    assert c["mini_request"]["stage"] == "screen"
