"""The "Mini 代办" section of the discovery email (DISCOVERY-FALLBACK §4.1⑤).

What was handed to the Mini, what it brought back (the 09:03 Stage 0 summary,
data/candidate-assist/last-apply.json), where each refused candidate stands,
and the candidates that wait for the phase-2 Mini trial. Red when requests
wait and 3 nights brought no usable receipt. The wrapper calls mini_section()
inside try/except: an error here only drops the section.
"""
from __future__ import annotations

import html
import json
from datetime import date
from pathlib import Path

from status_util import pending_request

STAGE_CN = {"discover": "找研究页", "screen": "初筛", "entrypoint": "找入口",
            "agent": "深度分析", "backfill": "回填"}
OUTCOME_CN = {"answered": "Mini 打开了", "blocked": "Mini 也被拦", "error": "Mini 出错",
              "too_large": "页面过大", "not_run": "没轮到"}
RED = "#cf222e"
GREY = "#57606a"


def _days(since: str | None, today: date) -> str:
    try:
        return f"{(today - date.fromisoformat(str(since)[:10])).days} 天"
    except (TypeError, ValueError):
        return "—"


def _table(head: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return '<p style="color:#959da5;font-size:12px;padding:4px 0;margin:0">（无）</p>'
    th = "".join(f'<th style="text-align:left;padding:4px 8px;border-bottom:2px solid #e1e4e8;'
                 f'font-size:12px">{h}</th>' for h in head)
    body = "".join("<tr>" + "".join(f'<td style="padding:4px 8px;border-bottom:1px solid #eee">'
                                    f'{c}</td>' for c in r) + "</tr>" for r in rows)
    return (f'<table style="width:100%;border-collapse:collapse;font-size:13px">'
            f'<tr style="background:#f6f8fa">{th}</tr>{body}</table>')


def mini_section(candidates: list[dict], assist_dir: Path, today: date) -> str:
    esc = html.escape
    try:
        last = json.loads((assist_dir / "last-apply.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = {}
    names = {c["id"]: c.get("name") or c["id"] for c in candidates}

    waiting = []
    for c in candidates:
        r = pending_request(c)
        if not r:
            continue
        b = c.get("access_block") or {}
        state = "Mini 文本已到，等发现代理打分" if r.get("result") else "等 Mini"
        waiting.append([esc(names[c["id"]]), STAGE_CN.get(r.get("stage"), esc(str(r.get("stage")))),
                        esc(str(b.get("http_status") or b.get("block_title") or "—")),
                        f'{int(r.get("attempts") or 0)}/3 晚', _days(r.get("requested_at"), today),
                        state])

    results = []
    if str(last.get("date")) == today.isoformat():
        for e in (last.get("applied") or []) + (last.get("counted") or []):
            what = OUTCOME_CN.get(e.get("outcome"), esc(str(e.get("outcome"))))
            if e.get("exhausted"):
                what += "，满 3 晚已撤单（EC2 和 Mini 都被拦）"
            elif e.get("attempts"):
                what += f"（第 {e['attempts']} 晚）"
            if e.get("stage") == "backfill" and e.get("outcome") == "answered":
                arts = e.get("articles") or []
                what += f"：{e.get('links', 0)} 条带日期链接，{len(arts)} 篇正文"
                what += "".join(f'<br><span style="font-size:11px;color:{GREY}">'
                                f'{esc(str(a.get("date") or ""))} {esc(str(a.get("title") or a.get("url")))}'
                                f'</span>' for a in arts)
            results.append([esc(names.get(e.get("candidate_id"), str(e.get("candidate_id")))),
                            STAGE_CN.get(e.get("stage"), esc(str(e.get("stage")))), what,
                            esc(str(e.get("status") or ""))])

    trial_wait = [[esc(names[c["id"]]), STAGE_CN.get((c.get("access_block") or {}).get("stage"), "—"),
                   esc(str((c.get("access_block") or {}).get("http_status") or "—"))]
                  for c in candidates
                  if c.get("status") == "visitable" and c.get("access_block")]

    overdue = bool(last.get("overdue"))
    banner = "" if not overdue else (
        f'<div style="background:#ffebe9;border:1px solid {RED};border-radius:6px;padding:8px 14px;'
        f'margin:0 0 8px;font-size:13px;color:{RED};font-weight:600">⚠️ 有请求在等 Mini，但连续 3 晚'
        f'没有收到可用的 Mini 代办回执（Mini 没跑、没装好，或只送回「快照过期」）。不计数、不撤单，'
        f'请检查 Mini 的 com.gmia.candidate-assist</div>')
    color = RED if overdue else "#0969da"
    return f"""
<div style="margin:0 0 20px;border-left:3px solid {color};padding-left:10px">
  <div style="display:flex;align-items:baseline;gap:8px;margin-bottom:6px">
    <span style="font-size:15px;font-weight:700;color:{color}">🖥️ Mini 代办</span>
    <span style="background:{color};color:#fff;border-radius:10px;padding:1px 8px;font-size:11px;font-weight:600">{len(waiting)}</span>
    <span style="color:#959da5;font-size:12px">EC2 被网站拒绝的页面交给 Mac Mini 的浏览器打开</span>
  </div>
  {banner}
  <div style="font-size:12px;color:{GREY};margin:4px 0">今天用上的 Mini 结果</div>
  {_table(["Fund", "步骤", "结果", "现在状态"], results)}
  <div style="font-size:12px;color:{GREY};margin:8px 0 4px">还在等 Mini 的请求</div>
  {_table(["Fund", "步骤", "EC2 被拒", "已试", "已等", "情况"], waiting)}
  <div style="font-size:12px;color:{GREY};margin:8px 0 4px">等第 2 期 Mini 试运行（EC2 被拒，不进 EC2 试运行）</div>
  {_table(["Fund", "被拒步骤", "EC2 被拒"], trial_wait)}
</div>"""
