#!/usr/bin/env python3
"""livepub 的 prune 与 status 子命令实现（P1b T5；设计 §5.1、§3.3、L-29）。

CLI 接线在 livepub.py 里；本模块只含两个函数，便于测试。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TextIO

import archive
import fsutil
import livestate

BJT = timezone(timedelta(hours=8))
LOCK_WAIT_S = 10.0
_LIVEPUB_PAGES = tuple(sorted(p for p in livestate.LIVE_PAGES if p not in livestate.GMIA_PAGES))
_GMIA_PAGES = tuple(sorted(livestate.GMIA_PAGES))


def cmd_prune(roots: livestate.LiveRoots, *, all_pages: bool, dry_run: bool, print_bytes: bool,
              out: TextIO = sys.stdout, now: datetime | None = None) -> int:
    """逐页清理过期归档。**不得在持有任何页锁时调用**（本函数自己按页拿 lock_for(页)，最多等 10 秒；
    在持锁的 publish/resolve 内调用会自己等自己）。发布第 13 步只用 archive.prune_page 清本页。

    all_pages=False → 只处理 livepub 的页；True → 再加两个 GMIA 页（状态目录存在才处理）。
    某页拿不到锁 → 输出「忙 <页>」并跳过（不算失败）。dry_run 不删，print_bytes 时最后一行为 `BYTES <n>`
    （只统计拿到锁的页）。删除失败逐项输出，返回 1；否则 0。"""
    now = now or fsutil.utc_now()
    today = now.astimezone(BJT).strftime("%Y-%m-%d")
    pages = _LIVEPUB_PAGES + (_GMIA_PAGES if all_pages else ())
    total, failed_any = 0, False
    for page in pages:
        try:
            sd = livestate.state_dir_for(page, roots)
            lock = livestate.lock_for(page, roots)
            roots.verify_path(sd / "archive")      # r1 D-03：实际要动的路径先过测试根的符号链接检查
            roots.verify_path(lock)
            if not (sd / "archive").is_dir():
                continue
        except Exception as e:  # noqa: BLE001
            print(f"失败 {page}: {type(e).__name__}: {e}", file=out)
            failed_any = True
            continue
        fd = None
        try:
            try:
                fd = fsutil.open_lock(lock, create=False)
            except FileNotFoundError:
                # r1 D-03：没有锁文件不等于没有写入方——不无锁删除；先建锁（写入方自己的域，建法同 take_page_lock），
                # 再按同样的等待拿锁。GMIA 页只在它的锁文件父目录已存在时建文件，不建目录链。
                # dry-run 只统计、不删，也不建锁文件（不写任何文件），fd 留空。
                if not dry_run:
                    if page in livestate.GMIA_PAGES:
                        if not lock.parent.is_dir():
                            raise OSError(f"锁目录 {lock.parent} 不存在，不无锁清理")
                    else:
                        fsutil.ensure_dir_chain(roots.live_state.parent, lock.parent)
                    fd = fsutil.open_lock(lock)
            if fd is None and not dry_run:
                raise OSError("没有拿到页锁，不清理")
            if fd is not None and not fsutil.flock_wait(fd, LOCK_WAIT_S):
                print(f"忙 {page}", file=out)
                continue
            res = archive.prune_page(sd, today_bjt=today, dry_run=dry_run)
        except Exception as e:  # noqa: BLE001
            print(f"失败 {page}: {type(e).__name__}: {e}", file=out)
            failed_any = True
            continue
        finally:
            if fd is not None:
                os.close(fd)
        total += res["bytes"]
        for f in res["failed"]:
            print(f"失败 {page}: {f}", file=out)
            failed_any = True
        if dry_run:
            for f in res["would_delete"]:
                print(f"将删 {f}", file=out)
        else:
            for f in res["deleted"]:
                print(f"已删 {f}", file=out)
    if print_bytes:
        print(f"BYTES {total}", file=out)
    return 1 if failed_any else 0


def _last_record(sd: Path, roots: livestate.LiveRoots | None = None) -> dict | None:
    if roots is not None:
        roots.verify_path(sd / "records.jsonl")      # r1 D-03：失败由调用方记为 {"unreadable": ...}
    b = fsutil.read_or_none(sd / "records.jsonl", 256 << 20)
    if not b:
        return None
    lines = [x for x in b.split(b"\n") if x.strip()]
    if not lines:
        return None
    try:
        r = fsutil.loads(lines[-1])
    except Exception as e:  # noqa: BLE001
        return {"unreadable": f"{type(e).__name__}: {e}"}
    if not isinstance(r, dict):                       # r6：末行是合法 JSON 但不是对象
        return {"unreadable": f"最后一行记录不是 JSON 对象（{type(r).__name__}）"}
    keys = ("ts_utc", "run_id", "resolve_id", "result", "html_sha256", "gz_sha256", "source_sha")
    return {k: r.get(k) for k in keys if k in r}


def _ignored_temps(roots: livestate.LiveRoots, sd: Path) -> list[str]:
    """runs/、resolve/ 下发布与采样都忽略的点文件（阶段更新、.exit 的原子写临时件；不含意图临时件 .<ID>.tmp），
    只提示（r1 M-09）。与 livepub.nonterminal_logs 同一口径。"""
    out = []
    for sub in ("runs", "resolve"):
        d = sd / sub
        roots.verify_path(d)
        try:
            names = sorted(os.listdir(d))
        except FileNotFoundError:
            continue
        out += [f"{sub}/{n}" for n in names if livestate.log_entry_kind(n) == "ignored"]
    return out


def cmd_status(roots: livestate.LiveRoots, *, as_json: bool, out: TextIO = sys.stdout,
               now: datetime | None = None) -> int:
    """纯只读：不拿锁（sample_page 只做非阻塞只读试锁）、不建文件目录、不删。
    登记或票读不出 → 如实报告并返回 2；否则 0。"""
    now = now or fsutil.utc_now()
    result: dict = {"ok": True, "registry_error": None, "tickets_error": None, "pages": {}}
    reg = None
    try:
        reg = livestate.live_registry(roots)
    except Exception as e:  # noqa: BLE001
        result["registry_error"] = f"{type(e).__name__}: {e}"
    tks: list[dict] = []
    try:
        tks = livestate.nonterminal_tickets_for(livestate.LIVE_PAGES, roots)
    except Exception as e:  # noqa: BLE001
        result["tickets_error"] = f"{type(e).__name__}: {e}"
    for page in sorted(livestate.LIVE_PAGES):
        info: dict = {}
        e = reg.pages.get(page) if reg is not None else None
        info["registry"] = (None if e is None else
                            {"owner": e.owner, "write_mode": e.write_mode, "state": e.state,
                             "frozen_blob": e.frozen_blob})
        info["tickets"] = [{"tid": t["tid"], "kind": t["kind"], "stage": t["stage"], "stage_since": t["stage_since"]}
                           for t in tks if page in t["pages"]]
        try:
            st = livestate.sample_page(page, roots, roots.deploy, now,
                                       handed_over=bool(reg is not None and reg.is_direct_c(page)))
            info["sample"] = {"verdict": st.verdict, "detail": st.detail, "alert": st.alert, "holder": st.holder}
        except Exception as ex:  # noqa: BLE001
            info["sample"] = {"verdict": "unverified", "detail": f"{type(ex).__name__}: {ex}", "alert": True,
                              "holder": ""}
        try:
            info["ignored_tmp"] = _ignored_temps(roots, livestate.state_dir_for(page, roots))
        except Exception as ex:  # noqa: BLE001
            info["ignored_tmp"] = [f"读不出：{type(ex).__name__}: {ex}"]
        try:
            info["last_record"] = _last_record(livestate.state_dir_for(page, roots), roots)
        except Exception as ex:  # noqa: BLE001
            info["last_record"] = {"unreadable": f"{type(ex).__name__}: {ex}"}
        result["pages"][page] = info
    if result["registry_error"] or result["tickets_error"]:
        result["ok"] = False
    if as_json:
        out.write(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=1) + "\n")
    else:
        if result["registry_error"]:
            print(f"登记读不出：{result['registry_error']}", file=out)
        if result["tickets_error"]:
            print(f"票读不出：{result['tickets_error']}", file=out)
        for page, info in result["pages"].items():
            r, s = info["registry"], info["sample"]
            print(f"== {page}", file=out)
            print("  登记：" + ("未知" if r is None else f"{r['owner']} {r['write_mode']}/{r['state']}"), file=out)
            print(f"  采样：{s['verdict']}{'（告警）' if s['alert'] else ''} {s['detail']}", file=out)
            for t in info["tickets"]:
                print(f"  票：{t['tid']} {t['kind']} 停在 {t['stage']}（自 {t['stage_since']}）", file=out)
            if info["ignored_tmp"]:
                print(f"  忽略的临时件（可人工清理）：{info['ignored_tmp']}", file=out)
            lr = info["last_record"]
            print("  最近记录：" + ("无" if lr is None else json.dumps(lr, ensure_ascii=False, sort_keys=True)),
                  file=out)
    return 0 if result["ok"] else 2
