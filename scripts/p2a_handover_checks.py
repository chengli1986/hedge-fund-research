#!/usr/bin/env python3
"""P2a 交接/回退清单里两处「代码不拦、靠人核」的步骤，做成只读可执行核对（Codex P2a 代码 r1 M6、B3）。

  abort-precheck  撤 handover 票（open/drained）之前：GMIA 部署没有生效——本地检出 HEAD＝P0 且干净、GMIA 远端
                  main＝P0；A 的 HEAD 与 B（A 的 origin main）都＝票的 H；票没登记过任何快进操作。任一不成立或读不出
                  → 退出 1（不明即维持停旧，按回退票走），全部成立 → 0。固定版本的 abort 只核阶段、操作与 crontab，不核这些。
  check-tr        接替（supersede）之前核回退提交 T_r（从 Kd 读；绑定回退票；树项须普通文件、C 原件须普通文件）（docs-site 手册 handover-ticket-runbook.md §5.2「接替前先核 T_r」）：
                  ① T_r 里各页登记是 legacy/not_handed_over/null；② T_r 的唯一父提交＝H；kept 页树项变了，或者没变时
                     H 树项是普通文件、blob＝H 登记的 frozen_blob 且 C 的字节恰好等于它（等字节例外）；
                  ③ C 上 <页> 的 sha256＝T_r:pages/<页> 的 sha256（C 上缺 → 停）。不成立 → 1。

只读：git 命令一律 --no-optional-locks；不改票、不写 A、不写 C。测试模式（PUBLISH_SH_TEST_ROOT）下 C 与票目录取测试根。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import live_gate  # noqa: E402

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REG = "metadata/live-pages.json"


def git(repo: Path | str, *args: str) -> tuple[int, bytes]:
    try:
        r = subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *args], capture_output=True, timeout=60)
    except Exception as e:  # noqa: BLE001
        return 99, str(e).encode()
    return r.returncode, r.stdout


def head(repo) -> str | None:
    rc, out = git(repo, "rev-parse", "HEAD")
    s = out.decode().strip()
    return s if rc == 0 and SHA_RE.fullmatch(s) else None


def remote_main(repo) -> str | None:
    rc, out = git(repo, "ls-remote", "origin", "refs/heads/main")
    parts = out.decode().split()
    return parts[0] if rc == 0 and parts and SHA_RE.fullmatch(parts[0]) else None


def _loaded():
    return live_gate.load(live_gate.mode_from_env())


def _ticket(L, tid: str) -> dict:
    """用固定读端读票（字段校验、拒重复键、拒坏票目录）；找不到 → LiveError。"""
    try:
        tks = L.ls.read_tickets(L.roots)
    except Exception as e:  # noqa: BLE001
        raise live_gate.RefuseError(f"票目录读不出：{e}") from e
    hit = [t for t in tks if t["tid"] == tid]
    if len(hit) != 1:
        raise live_gate.RefuseError(f"找不到票 {tid}")
    return hit[0]


def _same(a: str, b: str | None) -> bool:
    return bool(b) and os.path.realpath(a) == os.path.realpath(b)


def abort_precheck(g: str, p0: str, a: str, h: str, tid: str) -> list[str]:
    bad = []
    hg = head(g)
    if hg != p0:
        bad.append(f"GMIA 检出 HEAD {hg} ≠ P0 {p0}（部署已生效或读不出）")
    rc, out = git(g, "status", "--porcelain")
    if rc != 0 or out.strip():
        bad.append("GMIA 检出不干净或读不出")
    rg = remote_main(g)
    if rg != p0:
        bad.append(f"GMIA 远端 main {rg} ≠ P0（可能已推未拉，或读不出）")
    ha, ra = head(a), remote_main(a)
    if ha != h:
        bad.append(f"A HEAD {ha} ≠ 票的 H {h}")
    if ra != h:
        bad.append(f"B（A 的 origin main）{ra} ≠ 票的 H {h}")
    try:
        L = _loaded()
        t = _ticket(L, tid)
        if t.get("kind") != "handover":
            bad.append(f"票 {tid} 不是交接票")
        if not _same(g, t.get("deploy_repo")):
            bad.append(f"--g {g} 不是票里的 deploy_repo {t.get('deploy_repo')}")
        if not _same(a, str(L.roots.registry_repo)):
            bad.append(f"--a {a} 不是实际的 A {L.roots.registry_repo}")
        if t.get("stage") not in ("open", "drained"):
            bad.append(f"票在 {t.get('stage')}：只有 open/drained 能撤")
        if t.get("ops"):
            bad.append(f"票上登记过快进操作 {[o.get('n') for o in t['ops']]}：不能撤")
        if t.get("h") != h:
            bad.append("命令行 H 与票里的 H 不同")
    except Exception as e:  # noqa: BLE001
        bad.append(f"票读不出：{type(e).__name__}: {e}")
    return bad


def _blob(a: str, spec: str) -> bytes | None:
    rc, out = git(a, "cat-file", "blob", spec)
    return out if rc == 0 else None


def _tree_entry(a: str, commit: str, rel: str) -> tuple[str, str] | None:
    rc, out = git(a, "ls-tree", commit, "--", rel)
    parts = out.decode().split()
    return (parts[0], parts[2]) if rc == 0 and len(parts) >= 4 else None


def check_tr(kd: str, h: str, t: str, tid: str, pages: list[str]) -> list[str]:
    """候选 T_r 从 Kd 读（它还没进 A）；绑定回退票的 H、T、页面集合（固定读端读票）；页面树项须普通文件（100644/100755），
    C 原件须是普通文件。"""
    bad = []
    L = _loaded()
    try:
        tk = _ticket(L, tid)
        if tk.get("kind") != "rollback" or tk.get("h") != h or tk.get("t") != t or sorted(tk["pages"]) != sorted(pages):
            bad.append(f"票 {tid} 不是 H={h[:12]}、T={t[:12]}、页面 {sorted(pages)} 的回退票"
                       f"（票：{tk.get('kind')} H={str(tk.get('h'))[:12]} T={str(tk.get('t'))[:12]} {tk.get('pages')}）")
    except live_gate.LiveError as e:
        bad.append(str(e))
    rc, out = git(kd, "rev-list", "--parents", "-n", "1", t)
    if rc != 0 or out.decode().split() != [t, h]:
        bad.append(f"T_r 的父提交不是恰好 H（rev-list --parents：{out.decode().strip()}）")
    reg_t, reg_h = _blob(kd, f"{t}:{REG}"), _blob(kd, f"{h}:{REG}")
    try:
        pt = json.loads(reg_t)["pages"]
        ph = json.loads(reg_h)["pages"]
    except Exception as e:  # noqa: BLE001
        return bad + [f"登记读不出：{e}"]
    c_dir = Path(L.roots.deploy)
    for page in pages:
        e = pt.get(page, {})
        if (e.get("write_mode"), e.get("state"), e.get("frozen_blob")) != ("legacy", "not_handed_over", None):
            bad.append(f"{page}：T_r 里登记不是 legacy/not_handed_over/null（{e}）")
        te_h, te_t = _tree_entry(kd, h, f"pages/{page}"), _tree_entry(kd, t, f"pages/{page}")
        if te_t is None or te_t[0] not in ("100644", "100755"):
            bad.append(f"{page}：T_r 里 pages/{page} 不是普通文件树项（须 100644/100755，现在 {te_t}）")
        eh = ph.get(page, {})
        if eh.get("state") == "handed_over_kept" and (te_h is None or te_h[0] not in ("100644", "100755")):
            bad.append(f"{page}：H 里 pages/{page} 不是普通文件树项（{te_h}）")
        cp = c_dir / page
        try:
            st = os.lstat(cp)
        except FileNotFoundError:
            bad.append(f"{page}：C 上没有这一页（原票落过登记）→ 停，报告用户")
            continue
        import stat as _st
        if not _st.S_ISREG(st.st_mode):
            bad.append(f"{page}：C 上的原件不是普通文件（链接等）")
            continue
        cb = cp.read_bytes()
        tb = _blob(kd, f"{t}:pages/{page}")
        if tb is None or hashlib.sha256(tb).hexdigest() != hashlib.sha256(cb).hexdigest():
            bad.append(f"{page}：T_r:pages/{page} 与 C 此刻的字节不同（只改登记、A 正文≠C 原件？）")
        if eh.get("state") == "handed_over_kept" and te_h == te_t:
            if not (te_h and te_h[1] == eh.get("frozen_blob")):
                bad.append(f"{page}：页面树项没变，但 H 里的树项不是登记的冻结 blob（不适用等字节例外）")
        if eh.get("state") == "removed" and (te_h is not None or te_t is None):
            bad.append(f"{page}：removed 页须「H 树里没有 → T_r 树里有」")
    return bad


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    x = sub.add_parser("abort-precheck")
    x.add_argument("--g", required=True)
    x.add_argument("--p0", required=True)
    x.add_argument("--a", required=True)
    x.add_argument("--h", required=True)
    x.add_argument("--tid", required=True)
    y = sub.add_parser("check-tr")
    y.add_argument("--kd", required=True, help="候选 T_r 所在的文档站取证克隆（T_r 还没进 A）")
    y.add_argument("--tid", required=True, help="回退票 TID（核 H、T、页面集合）")
    y.add_argument("--h", required=True)
    y.add_argument("--t", required=True)
    y.add_argument("--pages", required=True)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "abort-precheck":
            bad = abort_precheck(args.g, args.p0, args.a, args.h, args.tid)
        else:
            bad = check_tr(args.kd, args.h, args.t, args.tid, args.pages.split(","))
    except live_gate.LiveError as e:
        bad = [f"读不出：{e}"]
    for b in bad:
        print(f"STOP: {b}")
    if bad:
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
