#!/usr/bin/env python3
"""The discovery agent's three moves around a refused site (DISCOVERY-FALLBACK §4.2,
candidate-discovery/program.md "Refused sites"):

  record --id X --http-status 403 --url U [--title T]
        WebFetch was refused (403 / 429 / a block page) while scoring X:
        record it and ask the Mini for the page's text. X keeps its status
        and is not scored this session.
  show --id X
        X's open Mini request; when the Mini's text has arrived, the local
        files to Read (never WebFetch X again for this).
  close --id X --request RID
        after the score from the Mini's text is written: close the request.

Only these fields change (access_block, mini_request); status stays the
agent's own business (watchlist / rejected), checked by the guard.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from status_util import is_block, pending_request, record_block, write_json_atomic  # noqa: E402


def _load(base: Path) -> list[dict]:
    return json.loads((base / "config" / "fund_candidates.json").read_text(encoding="utf-8"))


def _in_trial(base: Path, cid: str) -> bool:
    p = base / "config" / "trial-state.json"
    if not p.is_file():
        return False
    state = json.loads(p.read_text(encoding="utf-8"))
    return cid in {t.get("id") for t in state.get("active_trials", [])}


def _texts(base: Path, req: dict) -> dict:
    """The Mini's files for this request, relative to the repository."""
    res = req.get("result") or {}
    run = base / res.get("dir", "")
    try:
        assist = json.loads((run / "assist.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    for r in assist.get("requests") or []:
        if r.get("request_id") == req.get("id"):
            rel = Path(res["dir"])

            def local(name):
                return str(rel / name) if name and (base / rel / name).is_file() else None
            return {"index_html": local((r.get("index") or {}).get("body_file")),
                    "links": r.get("links") or [],
                    "articles": [{**{k: a.get(k) for k in ("url", "title", "date")},
                                  "text": local(a.get("text_file"))}
                                 for a in r.get("articles") or []]}
    return {}


def main(argv: list[str] | None = None, base: Path = BASE_DIR) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("--id", required=True)
    r.add_argument("--http-status", type=int, required=True)
    r.add_argument("--url", required=True)
    r.add_argument("--title", default="")
    s = sub.add_parser("show")
    s.add_argument("--id", required=True)
    c = sub.add_parser("close")
    c.add_argument("--id", required=True)
    c.add_argument("--request", required=True)
    args = ap.parse_args(argv)

    candidates = _load(base)
    cand = next((x for x in candidates if x["id"] == args.id), None)
    if cand is None:
        print(f"no candidate {args.id}")
        return 2
    path = base / "config" / "fund_candidates.json"
    if args.cmd == "record":
        if not is_block(args.http_status, args.title):
            print("not a refusal (only 403, 429 or a block page are); nothing recorded")
            return 2
        # article_texts opens the research page; the refused URL (often a
        # sampled article) is kept on the block (code review 1/3 #2).
        held = record_block(cand, "agent", args.http_status, args.title, args.url,
                            kind="article_texts", urls=[cand.get("research_url") or args.url],
                            in_trial=_in_trial(base, args.id))
        write_json_atomic(path, candidates)
        print(json.dumps({"held": held, "mini_request": pending_request(cand)},
                         ensure_ascii=False))
        return 0
    req = pending_request(cand)
    if args.cmd == "show":
        out = {"mini_request": req}
        if req and req.get("result"):
            out["mini_text"] = _texts(base, req)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    if not req or req.get("id") != args.request:
        print("no such open request; nothing closed")
        return 2
    cand.pop("mini_request", None)
    write_json_atomic(path, candidates)
    print("closed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
