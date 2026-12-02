#!/usr/bin/env python3
"""实时页归档（设计 §5.1；P1b T5）。publish 第 13 步与 resolve 第 5 步调用。

接口（调用方只依赖返回的 dict，不依赖异常；普通 I/O 问题一律转成返回值）：
  archive_page(sd, *, run_id, resolve_id, ts_utc, gz_bytes, is_resolve) -> dict
      写 <sd>/archive/<北京日期>.html.gz 与边车 <北京日期>.json（{run_id, resolve_id, ts_utc, gz_sha256}）；
      先归档、后边车，各自 临时文件→fsync→rename→fsync（fsutil.atomic_write）。日期取 ts_utc（运行开始时刻）
      换算的北京日期。同日后一次覆盖前一次，覆盖前先核对边车 gz_sha256 ＝ 同日归档的实际摘要：
        - 边车缺失／读不出／摘要不符 → 保留原归档、不覆盖、告警（ok=False，action=kept）；
        - 补写（is_resolve）且边车 ts_utc 比本次更晚 → 保留（ok=True，action=kept，不算异常）。
      返回 {"ok": bool, "date": ..., "action": "written|kept|skipped", "warn": [...]}；
      skipped ＝ 因 I/O 失败没写成（写到一半失败时 warn 里说明）。
  prune_page(sd, *, today_bjt, dry_run=False) -> dict
      只清本页：删掉早于「today−29 天」的归档与边车（保留 30 个日期含今天）；
      返回 {"ok", "deleted": [...], "failed": [...], "bytes": n, "would_delete": [...]}；
      dry_run 只统计 bytes 与 would_delete，不删。归档目录里名字不合格式的文件不碰。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import fsutil

BJT = timezone(timedelta(hours=8))
KEEP_DAYS = 30
_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2})\.(html\.gz|json)$")


def bjt_date(ts_utc: datetime) -> str:
    return ts_utc.astimezone(BJT).strftime("%Y-%m-%d")


def archive_page(sd: Path, *, run_id: str | None, resolve_id: str | None, ts_utc: datetime,
                 gz_bytes: bytes, is_resolve: bool = False) -> dict:
    try:
        d = bjt_date(ts_utc)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "date": None, "action": "skipped", "warn": [f"时间不可用：{type(e).__name__}: {e}"]}
    out: dict = {"ok": False, "date": d, "action": "skipped", "warn": []}
    partial = False
    try:
        ad = Path(sd) / "archive"
        gz_p, js_p = ad / f"{d}.html.gz", ad / f"{d}.json"
        old = fsutil.read_or_none(gz_p, 1 << 30)
        if old is not None:
            raw = fsutil.read_or_none(js_p, 1 << 20)
            if raw is None:
                out.update(action="kept", warn=[f"{d} 的边车缺失，保留原归档、不覆盖"])
                return out
            try:
                side = fsutil.loads(raw)
                side_sha = side["gz_sha256"]
                side_ts = fsutil.parse_iso(side["ts_utc"]) if is_resolve else None
            except Exception as e:  # noqa: BLE001
                out.update(action="kept", warn=[f"{d} 的边车读不出（{type(e).__name__}），保留原归档、不覆盖"])
                return out
            if side_sha != fsutil.sha256_bytes(old):
                out.update(action="kept", warn=[f"{d} 的边车摘要与归档实际摘要不符，保留原归档、不覆盖"])
                return out
            if side_ts is not None and side_ts > ts_utc:
                out.update(ok=True, action="kept")
                return out
        fsutil.atomic_write(gz_p, gz_bytes)
        partial = True   # 归档已换，边车未写
        fsutil.atomic_write(js_p, fsutil.dumps({"run_id": run_id, "resolve_id": resolve_id,
                                                "ts_utc": fsutil.iso(ts_utc),
                                                "gz_sha256": fsutil.sha256_bytes(gz_bytes)}))
        out.update(ok=True, action="written")
        return out
    except Exception as e:  # noqa: BLE001
        msg = f"归档{'边车' if partial else ''}写入失败：{type(e).__name__}: {e}"
        if partial:
            msg += "（归档已换入、边车未写，下次覆盖会被边车闸门拦下）"
        out.update(ok=False, action="skipped", warn=[msg])
        return out


def prune_page(sd: Path, *, today_bjt: str, dry_run: bool = False) -> dict:
    res: dict = {"ok": True, "deleted": [], "failed": [], "bytes": 0, "would_delete": []}
    try:
        cutoff = (date.fromisoformat(today_bjt) - timedelta(days=KEEP_DAYS - 1)).isoformat()
        ad = Path(sd) / "archive"
        try:
            names = sorted(p.name for p in ad.iterdir())
        except FileNotFoundError:
            return res
        for name in names:
            m = _NAME.match(name)
            if not m or m.group(1) >= cutoff:
                continue
            p = ad / name
            try:
                size = p.lstat().st_size
            except OSError as e:
                res["failed"].append(f"{p}: {type(e).__name__}: {e}")
                continue
            if dry_run:
                res["would_delete"].append(str(p))
                res["bytes"] += size
                continue
            try:
                p.unlink()
                res["deleted"].append(str(p))
                res["bytes"] += size
            except Exception as e:  # noqa: BLE001
                res["failed"].append(f"{p}: {type(e).__name__}: {e}")
        if res["deleted"]:
            try:
                fsutil.fsync_dir(ad)
            except OSError as e:
                res["failed"].append(f"{ad}: fsync 目录失败：{e}")
    except Exception as e:  # noqa: BLE001
        res["failed"].append(f"{sd}: {type(e).__name__}: {e}")
    res["ok"] = not res["failed"]
    return res
