"""Shared status_since stamping helper for config/fund_candidates.json.

Every pipeline stage that flips a candidate's status should go through
set_status() instead of assigning c["status"] directly, so status_since only
moves when the status genuinely changes — never on a same-status re-write
(the bug that made last_discovered_at churn daily and hide real stalls).
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

BJT = timezone(timedelta(hours=8))


def write_json_atomic(path, obj) -> None:
    """Write obj as indented JSON via a temp file + os.replace, keeping the
    file's mode. A kill mid-write leaves the old file, never half of one
    (stage 6 minor, 2026-10-18: trial manager, guard and the synthesis
    writers wrote fund_candidates.json / trial-state.json in place)."""
    path = Path(path)
    mode = path.stat().st_mode & 0o777 if path.exists() else None
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def now_iso() -> str:
    return datetime.now(BJT).isoformat()


def set_status(candidate: dict, new_status: str) -> bool:
    """Set candidate["status"], stamping status_since only on an actual change.

    Returns True if the status changed (and status_since was stamped).
    """
    if candidate.get("status") == new_status:
        return False
    candidate["status"] = new_status
    candidate["status_since"] = now_iso()
    return True


def days_since(candidate: dict) -> int | None:
    """Whole days elapsed since candidate["status_since"], or None if unset."""
    since = candidate.get("status_since")
    if not since:
        return None
    parsed = datetime.fromisoformat(since.replace("Z", "+00:00"))
    return (datetime.now(BJT) - parsed).days


def tag_note(candidate: dict, marker: str) -> None:
    """Prepend an audit marker to candidate["notes"], truncated to 300 chars
    (matches the on-disk convention used by guard_candidate_status.py)."""
    existing = candidate.get("notes") or ""
    candidate["notes"] = (marker + " " + existing)[:300]


def awaiting_auto_promote(candidates: list[dict], production_ids: set[str]) -> list[str]:
    """Ids the discovery report lists as "Awaiting Auto-Promote".

    The rule wrapper-auto-promote.sh wires by: status "promoted" and not yet
    in config/sources.json. A trial-history "pass" is not enough -- PineBridge
    passed in May, was rejected in July, and kept showing as awaiting.
    """
    return [c["id"] for c in candidates
            if c.get("status") == "promoted" and c["id"] not in production_ids]


def days_since_last_new_candidate(candidates: list[dict], now: datetime | None = None) -> int | None:
    """Whole days since the newest candidate's added_at (BJT date), or None
    when no candidate carries one. The discovery report shows it so a run of
    sessions that never look for new funds is visible (2026-10-14)."""
    # The agent can write added_at too; a value that is not an ISO date is
    # skipped, not allowed to crash the report (review 2026-10-15).
    dates = []
    for c in candidates:
        try:
            dates.append(datetime.fromisoformat(str(c.get("added_at"))[:10]).date())
        except ValueError:
            continue
    if not dates:
        return None
    today = (now or datetime.now(BJT)).astimezone(BJT).date()
    return (today - max(dates)).days


# ---------------------------------------------------------------------------
# Access blocks and Mini requests (DISCOVERY-FALLBACK.md §4.1,
# docs/mini-migration/CANDIDATE_ASSIST_CONTRACT.md). One helper decides what
# counts as "blocked" for every stage and for the Mini, so the two machines
# cannot disagree.
# ---------------------------------------------------------------------------

BLOCK_STATUSES = (403, 429)
MAX_MINI_NIGHTS = 3


def _block_titles() -> tuple[str, ...]:
    from gmia_browser_fetch import _BLOCK_TITLES
    return _BLOCK_TITLES


def page_title(html: str | bytes) -> str:
    """The page's <title>, unescaped and stripped ("" if none)."""
    import html as _html
    import re
    if isinstance(html, bytes):
        html = html[:65536].decode("utf-8", "replace")
    m = re.search(r"<title[^>]*>(.*?)</title", (html or "")[:65536], re.I | re.S)
    return _html.unescape(m.group(1)).strip() if m else ""


def block_title(title: str) -> str:
    """`title` when it is a block or challenge page, else ""."""
    t = (title or "").lower()
    return title if any(b in t for b in _block_titles()) else ""


def is_block(http_status: int | None, title: str = "") -> bool:
    """403, 429, or a page whose title is a block/challenge page. Timeouts,
    5xx and DNS errors are not blocks (they have no status here)."""
    if http_status in BLOCK_STATUSES:
        return True
    return http_status is not None and http_status < 400 and bool(block_title(title))


def decode_html(body: bytes, content_type: str | None) -> str:
    """Text of a page body the way the discovery chain reads it: the charset
    the Content-Type header names, else UTF-8 (httpx's default). A charset
    declared only inside the HTML is not looked for (known limit, §7)."""
    import re
    m = re.search(r"charset=([\w.:-]+)", content_type or "", re.I)
    enc = m.group(1).strip("\"'") if m else "utf-8"
    try:
        return body.decode(enc, "replace")
    except LookupError:
        return body.decode("utf-8", "replace")


def pending_request(candidate: dict) -> dict | None:
    """The candidate's open Mini request, or None."""
    r = candidate.get("mini_request")
    return r if isinstance(r, dict) else None


def waiting_on_mini(candidate: dict, stage: str) -> bool:
    """True while a Mini request for `stage` is open: only EC2's own 2xx answer
    may end it (DISCOVERY-FALLBACK §4.1②; code review 1/3 #1)."""
    r = pending_request(candidate)
    return bool(r and r.get("stage") == stage)


def record_block(candidate: dict, stage: str, http_status: int | None, title: str, url: str,
                 *, kind: str, urls: list[str], now: str | None = None,
                 in_trial: bool = False) -> bool:
    """Record that EC2 was refused at `stage`; open a Mini request when allowed.

    Returns True when the step must hold (a request is open, so the caller
    writes no result, changes no status and counts no failure), False when
    the caller goes on with its original rule: the candidate is in a trial
    (block recorded only), the Mini already tried this step for 3 nights, or
    the Mini already answered this step (its pages were used; the step did
    not move on, so asking again would only reopen the site every night).
    A second block keeps the open request and its attempts.
    """
    now = now or now_iso()
    old = candidate.get("access_block") if isinstance(candidate.get("access_block"), dict) else {}
    block = {"stage": stage, "http_status": http_status, "block_title": block_title(title) or None,
             "url": url, "at": now}
    same = old.get("stage") == stage
    exhausted = bool(old.get("mini_exhausted")) and same
    if exhausted:
        block["mini_exhausted"] = True
    answered = old.get("mini_result") if same else None
    if answered:
        block["mini_result"] = answered
    candidate["access_block"] = block
    if pending_request(candidate):
        return True
    if in_trial or exhausted or answered:
        return False
    candidate["mini_request"] = {"id": f"{candidate['id']}:{stage}:{now}", "kind": kind,
                                 "stage": stage, "urls": list(urls), "requested_at": now,
                                 "attempts": 0, "counted_days": []}
    return True


def clear_block(candidate: dict, stage: str) -> bool:
    """EC2 got through `stage` itself: drop that stage's block and request."""
    block = candidate.get("access_block")
    if not isinstance(block, dict) or block.get("stage") != stage:
        return False
    candidate.pop("access_block", None)
    r = pending_request(candidate)
    if r and r.get("stage") == stage:
        candidate.pop("mini_request", None)
    return True
