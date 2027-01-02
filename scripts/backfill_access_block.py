#!/usr/bin/env python3
"""One-off (DISCOVERY-FALLBACK.md §4.6, user approved 2026-12-31): the 6
candidates rejected or parked because EC2 was refused get an access_block
(stage "backfill") and a Mini request for their research page's text.
status is not touched and nothing is re-enabled; the user decides each one
once the Mini's text is in the discovery email. UBS is not on the list.

  python3 scripts/backfill_access_block.py            # show what would change
  python3 scripts/backfill_access_block.py --apply    # write config/fund_candidates.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from status_util import pending_request, record_block, write_json_atomic  # noqa: E402

# id -> (refused URL, status code; None = the WAF answered without one), §4.6.
BACKFILL = {
    "blackstone": ("https://www.blackstone.com/insights/", 403),
    "morganstanley-im": ("https://www.morganstanley.com/im/en-us/institutional-investor/"
                         "insights/all-insights.html", 403),
    "neuberger-berman": ("https://www.nb.com/en/global/insights", 429),
    "nuveen": ("https://www.nuveen.com/en-us/insights", None),
    "eaton-vance": ("https://www.eatonvance.com/insights", 403),
    "ninety-one": ("https://ninetyone.com/en/insights", 403),
}


def main(argv: list[str] | None = None, base: Path = BASE_DIR) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    path = base / "config" / "fund_candidates.json"
    candidates = json.loads(path.read_text(encoding="utf-8"))
    changed = 0
    for c in candidates:
        if c.get("id") not in BACKFILL:
            continue
        if (c.get("access_block") or {}).get("stage") == "backfill" or pending_request(c):
            print(f"  {c['id']}: already has a block or an open request; left as is")
            continue
        url, status = BACKFILL[c["id"]]
        before = c.get("status")
        record_block(c, "backfill", status, "", url, kind="article_texts", urls=[url])
        assert c.get("status") == before
        changed += 1
        print(f"  {c['id']}: status={before} stays; asks the Mini for {url}")
    missing = sorted(set(BACKFILL) - {c.get("id") for c in candidates})
    if missing:
        print(f"  not in fund_candidates.json: {', '.join(missing)}")
    if args.apply and changed:
        write_json_atomic(path, candidates)
    print(f"{'wrote' if args.apply else 'would write'} {changed} candidate(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
