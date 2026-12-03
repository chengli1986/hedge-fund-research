"""P2a T10：沙箱交接演练（设计 §8 H 组，GMIA 两页）。只用测试根，不 sudo、不碰生产。

票命令用 vendored 固定版本（＝已安装的 33194de5）的 tickets 模块，与 GMIA 新代码共用同一个测试根；
GMIA 入口以子进程真跑（publish.py / scripts/publish_health.py，生成部分换成固定页面）。
  H-1：交接顺序 1～9 完整一遍；票到终态前两页新入口一律 2；released 后两页同时放行、首发 0。
  H-2：deployed 之后中断 → 回退票接替、保全、处置关闭、登记恢复、代码恢复、验证、最后恢复 crontab 再放行；
       回退期间新入口一律 2；旧代码（不读票）恢复后到点会写 C——所以清单把 crontab 放在放行前一刻（断言清单顺序）。
  §3.4：新代码在票下直接运行 → 2；旧代码写 C 后新代码下一次写入第 5 步 → 6；同字节写回不报；
        当前版本 publish.sh 对两页拒发（有文档站检出时用其 git archive 导出跑 --dry-run，否则跳过）。
"""
from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import live_publish as lp  # noqa: E402
from live_fx import HEALTH, MAIN, Repo, World  # noqa: E402

pytestmark = pytest.mark.slow
PAGES = [MAIN, HEALTH]
CRON_RESTORE = b"45 19 * * * ~/cron-wrapper.sh --name gmia-daily -- bash run_pipeline.sh\n"
CRON_STOPPED = b"#P2A-STOP 45 19 * * * ~/cron-wrapper.sh --name gmia-daily -- bash run_pipeline.sh\n"
QUIESCE = ["GMIA-P2A-DRILL-never-matches-7c1e"]
KD = Path("/home/ubuntu/tmp/ds-pkg1")

ENTRY = '''import os, sys
sys.path.insert(0, {kg!r}); sys.path.insert(0, {kg!r} + "/scripts")
import live_publish
live_publish.WAIT_PUBLISH = live_publish.WAIT_HEALTH = 3.0
if sys.argv[1] == "main":
    import publish
    publish.load_articles = lambda: []
    publish.generate_html = lambda arts: sys.argv[2]
    publish._precheck = lambda h, a: []
    sys.exit(publish.main([]))
import publish_health
publish_health.render_html = lambda health: sys.argv[2]
publish_health.exit_code = lambda health: 0
sys.exit(publish_health.main([]))
'''


def old_code_write(page: Path, html: str) -> None:
    """P0 的写法（publish_html：正文 write_text，.gz 用 gzip.open 文本模式、mtime＝当前时刻）。新 publish_html 已拒绝写 C。"""
    import time
    page.write_text(html, encoding="utf-8")
    time.sleep(1.1)
    with gzip.open(str(page) + ".gz", "wt", encoding="utf-8") as f:
        f.write(html)


class Drill:
    def __init__(self, tmp: Path, extra: dict | None = None):
        self.w = World(tmp, registry="legacy", extra=extra)
        w = self.w
        self.tk = sys.modules["tickets"]
        self.fs = w.L.fs
        self.h = w.h
        self.t = w.set_registry("kept")
        w.a.git("reset", "-q", "--hard", self.h)
        self.bare = w.tr / "live" / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.bare)], check=True)
        w.a.git("remote", "add", "origin", str(self.bare))
        w.a.git("push", "-q", "origin", f"{self.h}:refs/heads/main")
        self.dep = Repo(w.tr / "live" / "deploy")            # GMIA「生产检出」：P0（旧）→ D（新）
        self.p0 = self.dep.commit({"publish.py": b"old\n"}, "P0")
        self.d = self.dep.commit({"publish.py": b"new\n"}, "D")
        self.dep.git("reset", "-q", "--hard", self.p0)
        self.dep_bare = w.tr / "live" / "gmia-origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.dep_bare)], check=True)
        self.dep.git("remote", "add", "origin", str(self.dep_bare))
        self.dep.git("push", "-q", "origin", f"{self.p0}:refs/heads/main")
        self.cron(CRON_STOPPED)

    def checks(self, *args: str, env_extra: dict | None = None) -> tuple[int, str]:
        p = subprocess.run([sys.executable, str(REPO / "scripts" / "p2a_handover_checks.py"), *args],
                           env={**self.w.env, **(env_extra or {})},
                           capture_output=True, text=True, timeout=120, cwd=self.w.tr)
        return p.returncode, p.stdout + p.stderr

    def make_tr(self, registry_only: bool = False) -> str:
        """回退提交 T_r（手册 §5.2）：A 当前 HEAD 的直接子提交；两页登记改回 legacy；页面换成 C 此刻的字节。"""
        from live_fx import registry_bytes
        files = {"metadata/live-pages.json": registry_bytes()}
        if not registry_only:
            for p in PAGES:
                files["pages/" + p] = (self.w.c / p).read_bytes()
        # Codex r2 B3：候选 T_r 建在 Kd（文档站取证克隆），A 里还没有这个对象；check-tr 从 Kd 读
        self.kd = self.w.tr.parent / "kd"
        if not self.kd.exists():
            subprocess.run(["git", "clone", "-q", str(self.bare), str(self.kd)], check=True)
        kd = Repo(self.kd, init=False)
        kd.git("fetch", "-q", "origin")
        kd.git("reset", "-q", "--hard", self.w.a.git("rev-parse", "HEAD"))
        return kd.commit(files, "T_r legacy")

    def fetch_object_only(self, sha: str) -> None:
        """清单回退节第 2 项（甲）的「只取对象」命令，从清单逐字取出，只换 A、Kd、T_r 三处（Codex r3 BLOCKER 2）。
        取完读回：A 的 HEAD、B、index 与工作树快照都不变，对象已在 A。"""
        import shlex
        text = (REPO / "docs" / "p2a-handover-checklist.md").read_text()
        line = [x.strip() for x in text.splitlines() if "fetch --no-tags --no-write-fetch-head" in x]
        assert len(line) == 1, line
        cmd = line[0].strip("`").replace("~/docs-site", shlex.quote(str(self.w.roots.registry_repo))) \
            .replace("/home/ubuntu/tmp/ds-pkg1", shlex.quote(str(self.kd))).replace("<T_r>", sha)
        assert "<" not in cmd and "~" not in cmd, cmd
        before = (self.w.a.git("rev-parse", "HEAD"), self.w.a.git("ls-remote", "origin", "refs/heads/main"),
                  self.w.a.git("for-each-ref"))
        rc, snap0 = self.checks("snapshot")
        assert rc == 0, snap0
        p = subprocess.run(["bash", "-c", cmd], env=self.w.env, capture_output=True, text=True, timeout=120)
        assert p.returncode == 0, p.stderr
        assert self.w.a.git("cat-file", "-t", sha) == "commit"
        assert (self.w.a.git("rev-parse", "HEAD"), self.w.a.git("ls-remote", "origin", "refs/heads/main"),
                self.w.a.git("for-each-ref")) == before                     # 不动 HEAD、B，不建任何引用
        rc, snap1 = self.checks("snapshot")
        assert rc == 0 and snap1 == snap0, (snap0, snap1)                  # index 与工作树也不动

    # ---- 现场
    def cron(self, b: bytes) -> None:
        (Path(self.w.roots.root) / "crontab.txt").write_bytes(b)

    def entry(self, which: str, body: str) -> int:
        p = subprocess.run([sys.executable, "-c", ENTRY.format(kg=str(REPO)), which, body], env=self.w.env,
                           capture_output=True, text=True, timeout=120, cwd=self.w.tr)
        return p.returncode

    def both_refuse(self) -> None:
        before = {p: self.w.c_bytes(p) for p in PAGES}
        assert self.entry("main", "<html>try main</html>") == 2
        assert self.entry("health", "<html>try health</html>") == 2
        assert {p: self.w.c_bytes(p) for p in PAGES} == before

    def admin(self, script: str, *args: str) -> int:
        return subprocess.run([sys.executable, str(REPO / script), *args], env=self.w.env, capture_output=True,
                              text=True, timeout=120, cwd=self.w.tr).returncode

    def stage(self, tid: str) -> str:
        return self.tk._read(self.w.roots, tid)["stage"]

    def land(self, tid: str, h: str, t: str) -> None:
        tk, roots = self.tk, self.w.roots
        if getattr(self, "kd", None) and self.w.a.git("cat-file", "-t", t, check=False) != "commit":
            self.fetch_object_only(t)                                        # 把 T 取进 A（只取对象，r3 BLOCKER 2）
        n = tk.op_check(roots, tid, op="start", h=h, t=t, r=h)
        self.w.a.git("push", "-q", "-f", "origin", f"{t}:refs/heads/main")    # 推 B
        fd = self.fs.open_lock(tk.op_lock_path(roots, tid, n), create=False)
        try:
            assert self.fs.flock_wait(fd, 1)
            env = {tk.OP_LOCK_VAR: str(fd)}
            tk.op_begin(roots, tid, n, env=env, holder_pid=os.getpid())
            self.w.a.git("merge", "-q", "--ff-only", t)
            assert tk.op_end(roots, tid, n, env=env) == "done"
        finally:
            os.close(fd)

    def open_handover(self) -> str:
        t = self.tk.open_ticket(self.w.roots, kind="handover", pages=PAGES, h=self.h, t=self.t,
                                deploy_sha=self.d, deploy_repo=str(self.dep.path), approved_ops=["start", "resume"],
                                cron_stopped_sha256=self.fs.sha256_bytes(CRON_STOPPED),
                                cron_restore_sha256=self.fs.sha256_bytes(CRON_RESTORE),
                                quiesce_patterns=QUIESCE, evidence=["演练：停旧读回、用户确认"])
        return t["tid"]

    def to_deployed(self) -> str:
        tid = self.open_handover()
        self.both_refuse()
        self.tk.drain(self.w.roots, tid, wait_s=5)
        self.both_refuse()
        self.tk.advance(self.w.roots, tid, "deploying")
        self.dep.git("reset", "-q", "--hard", self.d)             # 第 4 步：部署（pull --ff-only）
        self.tk.advance(self.w.roots, tid, "deployed")
        self.both_refuse()
        return tid


@pytest.fixture
def dr(tmp_path):
    return Drill(tmp_path)


def test_h1_full_handover_then_first_publish(dr):
    w, tk, roots = dr.w, dr.tk, dr.w.roots
    old = {p: w.c_bytes(p) for p in PAGES}
    dr.both_refuse()                                           # 交接前：登记 legacy → 新代码 2
    tid = dr.to_deployed()
    dr.land(tid, dr.h, dr.t)                                   # 第 5 步：落登记
    tk.advance(roots, tid, "registry_landed")
    dr.both_refuse()
    assert dr.admin("publish.py", "--baseline-live") == 0       # 第 6 步：票下底稿，不带 --consent
    assert dr.admin("scripts/publish_health.py", "--baseline-live") == 0
    for p in PAGES:
        rec = w.records(p)[-1]
        assert rec["result"] == "baseline" and rec["note"] == f"ticket {tid}"
        assert (Path(rec["baseline_dir"]) / "SHA256SUMS").exists()
    tk.advance(roots, tid, "baselined")
    dr.both_refuse()
    with pytest.raises(tk.TicketError):                        # crontab 还是停旧版 → 不能 verified
        tk.advance(roots, tid, "verified", evidence=["§3.4 证据"])
    dr.cron(CRON_RESTORE)                                      # 第 7 步：恢复 crontab
    tk.advance(roots, tid, "verified", evidence=["§3.4 证据：publish.sh 拒发、旧检出清单、新代码票下 2"])
    dr.both_refuse()
    tk.release(roots, tid)                                     # 第 8 步
    assert dr.stage(tid) == "released"
    assert {p: w.c_bytes(p) for p in PAGES} == old              # 放行前 C 一直没动
    assert dr.entry("main", "<html>first main</html>") == 0    # 第 9 步：两页同时放行
    assert dr.entry("health", "<html>first health</html>") == 0
    for p, body in ((MAIN, b"<html>first main</html>"), (HEALTH, b"<html>first health</html>")):
        b, g = w.c_bytes(p)
        assert b == body and gzip.decompress(g) == body
        assert w.records(p)[-1]["result"] == "done" and w.records(p)[-1]["registry_commit"] == dr.t
        assert w.judge(p).verdict == "ok"
    assert w.a.git("rev-parse", "HEAD") == dr.t                 # A 里没有新提交（GMIA 不写 A）


def _open_rollback(dr, tid, t_r):
    tk, roots = dr.tk, dr.w.roots
    return tk.open_ticket(roots, kind="rollback", pages=PAGES, h=dr.t, t=t_r, supersedes=tid, old_sha=dr.p0,
                          deploy_repo=str(dr.dep.path), approved_ops=["start"],
                          cron_stopped_sha256=dr.fs.sha256_bytes(CRON_STOPPED),
                          cron_restore_sha256=dr.fs.sha256_bytes(CRON_RESTORE), quiesce_patterns=QUIESCE,
                          evidence=["演练：回退"])["tid"]


def _to_partial_baseline(dr) -> str:
    tid = dr.to_deployed()
    dr.land(tid, dr.h, dr.t)
    dr.tk.advance(dr.w.roots, tid, "registry_landed")
    assert dr.admin("publish.py", "--baseline-live") == 0       # 只做完一页底稿就中断
    return tid


def test_b3_registry_only_tr_is_rejected_before_supersede(dr):
    """Codex r1 B3：A 的冻结副本（… frozen）≠ C 原件（… old）时，只改登记的 T_r 必须在接替前被拦。"""
    tid = _to_partial_baseline(dr)
    t_r = dr.make_tr(registry_only=True)
    r = _open_rollback(dr, tid, t_r)
    dr.tk.drain(dr.w.roots, r, wait_s=5)
    rc, out = dr.checks("check-tr", "--kd", str(dr.kd), "--h", dr.t, "--t", t_r, "--tid", r,
                        "--pages", ",".join(PAGES))
    assert rc == 1 and "字节不同" in out, out
    assert dr.stage(tid) == "registry_landed"                  # 没接替：原票仍在，回退票还能撤


def test_h2_interrupted_after_deployed_rollback_ticket(dr):
    w, tk, roots = dr.w, dr.tk, dr.w.roots
    tid = _to_partial_baseline(dr)
    with pytest.raises(tk.TicketError):
        tk.abort(roots, tid, evidence="x")                     # deployed 之后不能撤
    assert all(o["state"] == "done" for o in tk._read(roots, tid)["ops"])   # 原票操作已结案，才选回退分支
    t_r = dr.make_tr()                                         # 页面＝C 此刻字节（停旧读回之后、建票之前读）
    r = _open_rollback(dr, tid, t_r)
    dr.both_refuse()
    tk.drain(roots, r, wait_s=5)
    rc, out = dr.checks("check-tr", "--kd", str(dr.kd), "--h", dr.t, "--t", t_r, "--tid", r,
                        "--pages", ",".join(PAGES))
    assert rc == 0, out                                        # 接替前三项核对
    tk.supersede(roots, r)
    assert dr.stage(tid) == "superseded"
    dr.both_refuse()                                           # 接替之后由回退票接着停，没有空窗
    tk.preserve(roots, r)
    for p in PAGES:
        assert any((w.sd(p) / "handover").glob("rollback-*/SHA256SUMS"))
    dr.both_refuse()
    # 原票只做了一页底稿：另一页已是 direct_c 却没有记录（采样 bad_record）→ 处置关闭会被拒。
    with pytest.raises(tk.TicketError, match="bad_record"):
        tk.close_disposal(roots, r, wait_s=5)
    # 已有底稿的页不能借补底稿掩盖漂移（M1）；缺底稿且 C＝保全的页可以补
    assert dr.admin("publish.py", "--baseline-live") == 2
    assert dr.admin("scripts/publish_health.py", "--baseline-live") == 0
    tk.close_disposal(roots, r, wait_s=5)
    assert dr.admin("publish.py", "--resolve-live", "--mismatch", "--action", "accept", "--ticket", r) == 2
    assert dr.admin("scripts/publish_health.py", "--baseline-live") == 2      # 处置关闭之后也不行（M1）
    tk.advance(roots, r, "disposed")
    dr.land(r, dr.t, t_r)
    tk.advance(roots, r, "registry_restored")
    for p in PAGES:                                            # 切回后 A 的正文＝保全原件＝C
        assert (Path(roots.registry_repo) / "pages" / p).read_bytes() == w.c_bytes(p)[0]
    dr.dep.git("reset", "-q", "--hard", dr.p0)                 # 代码回到 P0（crontab 仍为停旧版）
    tk.advance(roots, r, "code_restored")
    tk.advance(roots, r, "verified", evidence=["P0 只生成＋预检（隔离 HOME），A/C 前后不变"])
    dr.both_refuse()
    dr.cron(CRON_RESTORE)                                      # 放行前最后一步恢复 crontab
    tk.release(roots, r)
    assert dr.stage(r) == "released"
    dr.both_refuse()                                           # 登记已回 legacy：新代码（若误跑）仍是 2


def test_m5_release_failure_after_cron_restore_restops_then_reverifies(dr):
    """Codex r1 M5：恢复 crontab 后 release 失败（超过 10 分钟）→ 票仍非终态 → 立即重新停旧、reverify、再恢复、放行。"""
    from datetime import timedelta
    w, tk, roots = dr.w, dr.tk, dr.w.roots
    tid = _to_partial_baseline(dr)
    t_r = dr.make_tr()
    r = _open_rollback(dr, tid, t_r)
    tk.drain(roots, r, wait_s=5)
    tk.supersede(roots, r)
    tk.preserve(roots, r)
    assert dr.admin("scripts/publish_health.py", "--baseline-live") == 0
    tk.close_disposal(roots, r, wait_s=5)
    tk.advance(roots, r, "disposed")
    dr.land(r, dr.t, t_r)
    tk.advance(roots, r, "registry_restored")
    dr.dep.git("reset", "-q", "--hard", dr.p0)
    tk.advance(roots, r, "code_restored")
    tk.advance(roots, r, "verified", evidence=["x"])
    dr.cron(CRON_RESTORE)
    late = dr.fs.utc_now() + timedelta(minutes=11)
    with pytest.raises(tk.TicketError, match="10"):
        tk.release(roots, r, now=late)
    assert dr.stage(r) == "verified"                           # 票仍非终态，旧定时行却已恢复 → 立即重新停旧
    with pytest.raises(tk.TicketError):
        tk.reverify(roots, r, evidence=["重核"])                # cron 还是恢复版 → reverify 不过
    dr.cron(CRON_STOPPED)
    tk.reverify(roots, r, evidence=["重新停旧并读回；进程/cwd/锁重核"])
    dr.cron(CRON_RESTORE)
    tk.release(roots, r)
    assert dr.stage(r) == "released"


@pytest.mark.parametrize("stage", ["open", "drained"])
@pytest.mark.parametrize("state", ["pulled", "pushed_not_pulled", "clean"])
def test_m6_abort_precheck(dr, stage, state):
    """Codex r1 M6：open/drained 撤票前的可执行核对——部署已生效（已拉，或已推未拉）→ 不得撤；干净 → 可撤。"""
    tk, roots = dr.tk, dr.w.roots
    tid = dr.open_handover()
    if stage == "drained":
        tk.drain(roots, tid, wait_s=5)
    if state == "pulled":
        dr.dep.git("reset", "-q", "--hard", dr.d)
    elif state == "pushed_not_pulled":
        dr.dep.git("push", "-q", "-f", "origin", f"{dr.d}:refs/heads/main")
    rc, out = dr.checks("abort-precheck", "--g", str(dr.dep.path), "--p0", dr.p0, "--a", str(roots.registry_repo),
                        "--h", dr.h, "--tid", tid)
    if state == "clean":
        assert rc == 0, out
        dr.cron(CRON_RESTORE)
        tk.abort(roots, tid, evidence="abort-precheck OK；crontab 已恢复并读回")
        assert dr.stage(tid) == "aborted"
    else:
        assert rc == 1, out
        dr.cron(CRON_RESTORE)
        tk.abort(roots, tid, evidence="演示：代码本身不拦")       # 固定版本照样允许——所以清单必须先跑核对
        assert dr.stage(tid) == "aborted"


A_LIVE = Path("/home/ubuntu/docs-site")
S_LIVEPUB = Path("/home/ubuntu/.local/lib/livepub/releases/33194de587e41ad57cdd89de93c30980df421937"
                 "/tools/livepub/livepub.py")
B2_STOP = ["gmia-daily", "gmia-health-page", "gmia-profile-refresh", "gmia-auto-promote",
           "gmia-fetcher-synthesis", "gmia-candidate-discovery"]
B2_GATE_WRAPPER = """\
import importlib.util, subprocess, sys, types
spec = importlib.util.spec_from_file_location("deploy_gate", {gate!r})
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
real = subprocess.run
def run(argv, **kw):
    if list(argv[:2]) == ["crontab", "-l"]:
        with open({cron!r}, "rb") as fh:
            return subprocess.CompletedProcess(argv, 0, fh.read(), b"")
    return real(argv, **kw)
m.subprocess = types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired,
                                     CompletedProcess=subprocess.CompletedProcess)
m.A_DIR = {a!r}
m.LIVEPUB_ARGV = [sys.executable, "-I", {livepub!r}]
m.LIVEPUB_ENV = {{"PUBLISH_SH_TEST_ROOT": {tr!r}}}
sys.exit(m.main(sys.argv[1:] + {extra!r}))
"""


def _b2_setup(dr, tmp_path, monkeypatch, clock: str):
    """A 里真实闸门（~/docs-site HEAD 的 tools/site-deploy，git archive 只读导出）＋已安装固定版本 livepub S；
    crontab 恢复版＝本机 `crontab -l` 实读，停旧版＝清单第 1 步按 6 个任务名加 `#P2A-STOP `（只写测试根）。"""
    import hashlib
    import importlib.util
    import tarfile
    exp = tmp_path / "a-export"
    exp.mkdir()
    r = subprocess.run(["git", "-C", str(A_LIVE), "--no-optional-locks", "archive", "--format=tar", "HEAD",
                        "tools/site-deploy"], capture_output=True)
    assert r.returncode == 0, r.stderr
    tar = tmp_path / "a-export.tar"
    tar.write_bytes(r.stdout)
    with tarfile.open(tar) as tf:
        tf.extractall(exp, filter="data")
    gate_src = exp / "tools" / "site-deploy" / "deploy_gate.py"
    pin = (exp / "tools" / "site-deploy" / "livepub.pin").read_text().strip()
    assert pin == str(S_LIVEPUB), pin                     # A 的 pin 仍指向 S；变了就该重审本用例
    cr = subprocess.run(["crontab", "-l"], capture_output=True)
    if cr.returncode != 0 or not cr.stdout:
        pytest.skip("本机读不到 crontab")
    restore = cr.stdout
    spec = importlib.util.spec_from_file_location("deploy_gate_b2", gate_src)
    g = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g)
    out, hit = [], {}
    for ln in restore.decode().split("\n"):
        m = g.STRICT_LINE.fullmatch(ln) if ln and not ln.startswith("#") else None
        if m and m["name"] in B2_STOP:
            hit[m["name"]] = hit.get(m["name"], 0) + 1
            ln = "#P2A-STOP " + ln                        # 清单第 1 步原文前缀（不取被测代码的常量）
        out.append(ln)
    assert hit == {n: 1 for n in B2_STOP}, hit           # 清单第 1 步：每个名字恰好命中一行
    stopped = "\n".join(out).encode()
    dr.cron(stopped)
    cron = Path(dr.w.roots.root) / "crontab.txt"
    spec = importlib.util.spec_from_file_location("switch_a_b2", exp / "tools" / "site-deploy" / "switch_a.py")
    sw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sw)
    wrapper = tmp_path / "gate_wrapper.py"
    wrapper.write_text(B2_GATE_WRAPPER.format(gate=str(gate_src), cron=str(cron), a=str(dr.w.roots.registry_repo),
                                              livepub=str(S_LIVEPUB), tr=str(dr.w.tr),
                                              extra=["--at", "2026-12-03T03:30Z"] if clock == "fixed" else []))
    if clock == "live":
        # 真实时钟：闸门会因真实时刻（如 seafile 偶数点 :25）正当拒绝——那不是被测行为。先用恢复版 crontab 在
        # 「现在」「现在＋2 分钟」各问一次真实闸门（无停旧标记，不读票），不在窗口内就 skip 并写明原因。
        from datetime import datetime, timedelta, timezone
        rfile = tmp_path / "crontab.restore.txt"
        rfile.write_bytes(restore)
        for dt in (0, 2):
            at = (datetime.now(timezone.utc) + timedelta(minutes=dt)).strftime("%Y-%m-%dT%H:%MZ")
            pw = tmp_path / f"gate_precheck_{dt}.py"
            pw.write_text(B2_GATE_WRAPPER.format(gate=str(gate_src), cron=str(rfile), a=str(dr.w.roots.registry_repo),
                                                 livepub=str(S_LIVEPUB), tr=str(dr.w.tr), extra=["--at", at]))
            r = subprocess.run([sys.executable, str(pw)], capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                import re as _re
                refuse = [ln for ln in r.stdout.splitlines() if ln.startswith("REFUSE: ")]
                timing = _re.compile(r"REFUSE: \S+ (starts at \d\d:\d\dZ \(within \d+ min\)"
                                     r"|started \d\d:\d\dZ, may run until \S+ \(\+\d+ min buffer\))$")
                # 只有「退出 1 且每条拒绝都是时间冲突」才算窗口外（Codex b2-r2 MEDIUM）；其他非零一律失败并带全量诊断
                assert r.returncode == 1 and refuse and all(timing.fullmatch(x) for x in refuse), \
                    (r.returncode, r.stdout, r.stderr)
                pytest.skip(f"真实时刻 {at} 不在闸门窗口内（恢复版 crontab 本身就被拒）：{refuse}")
    # 不删 PYTEST*：switch_a 在 pytest 下自查「cron-swap 锁不是生产目录、crontab 来源不是 crontab -l」（Codex b2-r1 MAJOR）；
    # livepub 子进程只拿 HOME/PATH/LANG＋显式测试根，不受影响。
    monkeypatch.setenv("PUBLISH_SH_TEST_ROOT", str(dr.w.tr))
    monkeypatch.setattr(sw, "CRONTAB_ARGV", ["cat", str(cron)])
    monkeypatch.setattr(sw, "CRON_LOCK", str(dr.w.tr / "state" / "cron-swap.lock"))
    monkeypatch.setattr(sw, "A_DIR", str(dr.w.roots.registry_repo))
    monkeypatch.setattr(sw, "RECORDS", str(tmp_path / "switch-a-records"))
    monkeypatch.setattr(sw, "GATE", str(wrapper))
    monkeypatch.setattr(sw, "LIVEPUB_ARGV", [sys.executable, "-I", str(S_LIVEPUB)])
    monkeypatch.setattr(sw, "LIVEPUB_ENV", {"PUBLISH_SH_TEST_ROOT": str(dr.w.tr)})
    sha = lambda b: hashlib.sha256(b).hexdigest()  # noqa: E731
    return sw, sha(stopped), sha(restore), restore


def _b2_start_interrupt_resume(dr, sw, monkeypatch, capsys, tmp_path, h, t, tid) -> None:
    """switch_a start 在推 B 之后中断（记录停在 pushed），再 resume 收尾；两次都要经真实闸门的获批停旧窗口。"""
    commits = tmp_path / f"commits-{t[:8]}.txt"
    commits.write_text("\n".join(dr.w.a.git("rev-list", "--reverse", f"{h}..{t}").split()) + "\n")
    real = sw.step_ff

    def boom(rec, path, dl):
        raise sw.Stop("simulated interruption after push")
    monkeypatch.setattr(sw, "step_ff", boom)
    capsys.readouterr()
    assert sw.main(["start", t, h, h, str(commits), "--ticket", tid]) == 1
    out = capsys.readouterr().out
    monkeypatch.setattr(sw, "step_ff", real)
    assert out.count("GATE PASS") == 2 and out.count(f"stopped under ticket {tid} ") == 2, out
    rec = sorted(Path(sw.RECORDS).glob("*/record.json"), key=lambda p: p.stat().st_mtime)[-1]
    assert json.loads(rec.read_text())["stage"] == "pushed"
    assert dr.w.a.git("ls-remote", "origin", "refs/heads/main").split()[0] == t
    assert dr.w.a.git("rev-parse", "HEAD") == h
    rc = sw.main(["resume", str(rec)])
    out = capsys.readouterr().out
    assert rc == 0 and "DONE verified" in out, out
    assert out.count("GATE PASS") == 1 and f"stopped under ticket {tid} " in out, out   # Codex b2-r1 MEDIUM
    assert dr.w.a.git("rev-parse", "HEAD") == t
    assert [o["state"] for o in dr.tk._read(dr.w.roots, tid)["ops"]] == ["done"]


@pytest.mark.parametrize("clock", ["fixed", "live"])
def test_b2_real_deploy_gate_accepts_approved_stop_window(tmp_path, monkeypatch, capsys, clock):
    """B2（清单第 0 步开窗硬条件的回归）：A 里真实的 deploy_gate／switch_a，在停旧版 crontab＋获批停旧窗口的票下，
    正向（handover：start 中断 → resume → 登记落地）与回退（rollback 接替：start 中断 → resume → 落回 legacy）都走通；
    对照：crontab 与票里停旧版摘要不符 → 真实闸门拒绝，B、A 不动。clock＝fixed（--at）／live（真实时刻＋/proc 扫描）。"""
    if not (A_LIVE / ".git").exists() or not S_LIVEPUB.exists():   # 在建 Drill 之前判（Codex b2-r1 MEDIUM）
        pytest.skip("本机没有文档站 A 或已安装的 livepub S（CI）：真实闸门联跑只在 EC2 跑")
    dr = Drill(tmp_path)
    tk, roots = dr.tk, dr.w.roots
    sw, stopped_sha, restore_sha, restore = _b2_setup(dr, tmp_path, monkeypatch, clock)

    def open_ticket(**kw):
        args = dict(pages=PAGES, approved_ops=["start", "resume"], cron_stopped_sha256=stopped_sha,
                    cron_restore_sha256=restore_sha, quiesce_patterns=QUIESCE, evidence=["B2 联跑"])
        args.update(kw)
        return tk.open_ticket(roots, **args)["tid"]

    # 对照：改一个字节 → 拒绝（建票后改表）
    tid0 = open_ticket(kind="handover", h=dr.h, t=dr.t, deploy_sha=dr.d, deploy_repo=str(dr.dep.path))
    tk.drain(roots, tid0, wait_s=5)
    tk.advance(roots, tid0, "deploying")
    dr.dep.git("reset", "-q", "--hard", dr.d)
    tk.advance(roots, tid0, "deployed")
    stopped = (Path(roots.root) / "crontab.txt").read_bytes()
    dr.cron(stopped + b"# edited after the ticket was opened\n")
    commits = tmp_path / "commits-control.txt"
    commits.write_text(dr.t + "\n")
    capsys.readouterr()
    assert sw.main(["start", dr.t, dr.h, dr.h, str(commits), "--ticket", tid0]) == 1
    out = capsys.readouterr().out
    assert "deploy_gate refused" in out and "cron_stopped_sha256" in out, out
    assert dr.w.a.git("rev-parse", "HEAD") == dr.h
    assert dr.w.a.git("ls-remote", "origin", "refs/heads/main").split()[0] == dr.h
    dr.cron(stopped)

    # 正向：同一张票
    _b2_start_interrupt_resume(dr, sw, monkeypatch, capsys, tmp_path, dr.h, dr.t, tid0)
    tk.advance(roots, tid0, "registry_landed")
    assert dr.admin("publish.py", "--baseline-live") == 0        # 清单第 6 步：票下底稿（GMIA 新代码真跑）
    assert dr.admin("scripts/publish_health.py", "--baseline-live") == 0
    tk.advance(roots, tid0, "baselined")

    # 回退：回退票接替，T_r＝两页登记改回 legacy（页面字节不变）
    from live_fx import registry_bytes
    t_r = dr.w.a.commit({"metadata/live-pages.json": registry_bytes()}, "T_r legacy")
    dr.w.a.git("reset", "-q", "--hard", dr.t)
    tid1 = open_ticket(kind="rollback", supersedes=tid0, h=dr.t, t=t_r, old_sha=dr.p0,
                       deploy_repo=str(dr.dep.path))
    tk.drain(roots, tid1, wait_s=5)
    tk.supersede(roots, tid1)
    tk.preserve(roots, tid1)
    tk.close_disposal(roots, tid1)
    tk.advance(roots, tid1, "disposed")
    _b2_start_interrupt_resume(dr, sw, monkeypatch, capsys, tmp_path, dr.t, t_r, tid1)
    tk.advance(roots, tid1, "registry_restored")
    assert dr.stage(tid1) == "registry_restored"
    assert json.loads(dr.w.a.git("show", "HEAD:metadata/live-pages.json")) == json.loads(registry_bytes())


def test_b4_p0_cli_would_sync_docs_site_and_checklist_does_not_run_it():
    """Codex r1 B4：P0 的 publish.py main 在 --output 之后仍无条件同步 ~/docs-site，所以回退验证不能在生产 HOME 跑 P0 CLI。"""
    r = subprocess.run(["git", "-C", str(REPO), "show", "6e9257c:publish.py"], capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("本克隆没有 P0（6e9257c）的历史（CI 浅克隆）")
    main_src = r.stdout[r.stdout.index("def main()"):]
    assert 'sync_docs_site(Path.home() / "docs-site"' in main_src
    text = (REPO / "docs" / "p2a-handover-checklist.md").read_text()
    rb = text[text.index("## 2. 中断与回退"):]
    assert "publish.py --output" not in rb and "--output <临时目录>" not in rb
    assert "p2a_p0_verify.sh" in rb


def test_b4_p0_generation_only_verification_leaves_a_and_c_untouched(dr, tmp_path):
    r = subprocess.run(["git", "-C", str(REPO), "cat-file", "-e", "6e9257c^{commit}"])
    if r.returncode != 0:
        pytest.skip("本克隆没有 P0（6e9257c）的历史（CI 浅克隆）")
    w = dr.w
    snap = lambda: (w.a.git("rev-parse", "HEAD"), w.a.git("status", "--porcelain"),  # noqa: E731
                    w.a.git("ls-remote", "origin", "refs/heads/main"), w.c_bytes(MAIN), w.c_bytes(HEALTH))
    before = snap()
    import json as _json
    sys.path.insert(0, str(REPO / "tests"))
    from test_dashboard_prepublish import ARTICLES       # 能过预检的代表性数据（预检不过时脚本退 4，见 test_live_r2）
    data = tmp_path / "articles.jsonl"
    data.write_text("".join(_json.dumps(a, ensure_ascii=False) + "\n" for a in ARTICLES))
    p = subprocess.run(["bash", str(REPO / "scripts" / "p2a_p0_verify.sh"), str(REPO), "6e9257c", str(data)],
                       capture_output=True, text=True, timeout=300, env={**w.env, "HOME": str(tmp_path / "home")})
    assert p.returncode == 0, p.stdout + p.stderr
    assert "P0 生成与预检完成" in p.stdout
    assert snap() == before


def test_h2_interrupt_in_each_stage_rechecks_readback(dr):
    """每个阶段中断后续做都重核：读回条件被破坏 → 推进被拒，票不动，两页照样 2。"""
    w, tk, roots = dr.w, dr.tk, dr.w.roots
    tid = dr.open_handover()
    tk.drain(roots, tid, wait_s=5)
    dr.cron(CRON_RESTORE)                                      # 有人在 drained 时改回了 crontab
    with pytest.raises(tk.TicketError):
        tk.advance(roots, tid, "deploying")
    dr.cron(CRON_STOPPED)
    tk.advance(roots, tid, "deploying")
    with pytest.raises(tk.TicketError):                        # 部署没生效 → 不能 deployed
        tk.advance(roots, tid, "deployed")
    dr.dep.commit({"stray": b"x"}, "stray")                    # 检出 HEAD 不是 D
    with pytest.raises(tk.TicketError):
        tk.advance(roots, tid, "deployed")
    dr.dep.git("reset", "-q", "--hard", dr.d)
    (dr.dep.path / "dirty").write_text("x")                    # 工作区不干净
    with pytest.raises(tk.TicketError):
        tk.advance(roots, tid, "deployed")
    os.unlink(dr.dep.path / "dirty")
    tk.advance(roots, tid, "deployed")
    with pytest.raises(tk.TicketError):                        # 登记还没落 → 不能 registry_landed
        tk.advance(roots, tid, "registry_landed")
    dr.both_refuse()


def test_checklist_restores_crontab_last_in_rollback_and_deploying_before_deploy():
    """R7-B4：回退时 crontab 最后恢复（放行前一刻）；交接时 deploying 在部署之前。"""
    text = (REPO / "docs" / "p2a-handover-checklist.md").read_text()
    rb = text[text.index("## 2. 中断与回退"):]
    i_code = rb.index("code_restored")
    i_cron = rb.index("放行前最后一步恢复 crontab")
    i_rel = rb.index("ticket release --tid <R>")
    assert i_code < i_cron < i_rel
    ho = text[:text.index("## 2. 中断与回退")]
    assert ho.index("--to deploying") < ho.index("push origin <D>:refs/heads/main")
    assert ho.index("### 第 1 步 停旧") < ho.index("### 第 2 步 建票")


def test_old_code_write_then_new_code_detects_and_same_bytes_harmless(dr):
    """§3.4「旧代码写 C」：交接后旧版 publish_html 写 C → 新代码下一次第 5 步发现不符 → 6；同字节写回不报。"""
    w, tk, roots = dr.w, dr.tk, dr.w.roots
    tid = dr.to_deployed()
    dr.land(tid, dr.h, dr.t)
    tk.advance(roots, tid, "registry_landed")
    assert dr.admin("publish.py", "--baseline-live") == 0
    assert dr.admin("scripts/publish_health.py", "--baseline-live") == 0
    tk.advance(roots, tid, "baselined")
    dr.cron(CRON_RESTORE)
    tk.advance(roots, tid, "verified", evidence=["x"])
    tk.release(roots, tid)
    assert dr.entry("main", "<html>v1</html>") == 0
    pair = w.c_bytes(MAIN)
    w.put_c(MAIN, pair[0], pair[1])                            # 同字节写回（两件字节都相同，例如从备份 cp）→ 不报
    assert w.judge(MAIN).verdict == "ok"
    assert dr.entry("main", "<html>v2</html>") == 0
    # 旧代码（P0 的 publish_html：gzip.open 文本写，带时间戳）即使写同样的 HTML，.gz 字节也不同 → 新代码第 5 步 6
    old_code_write(w.c / MAIN, "<html>v2</html>")
    assert w.c_bytes(MAIN)[1] != gzip.compress(b"<html>v2</html>", compresslevel=9, mtime=0)
    assert w.judge(MAIN).verdict == "mismatch"
    assert dr.entry("main", "<html>v3</html>") == 6
    assert (w.c / MAIN).read_text() == "<html>v2</html>"
    old_code_write(w.c / HEALTH, "<html>old code page</html>")   # 旧代码写了不同的页面
    assert dr.entry("health", "<html>h3</html>") == 6
    assert (w.c / HEALTH).read_text() == "<html>old code page</html>"


# ---------------------------------------------------------------- 当前版本 publish.sh 对两页拒发

@pytest.fixture(scope="module")
def kd_export(tmp_path_factory):
    if not (KD / ".git").exists():
        pytest.skip("本机没有文档站取证克隆 ~/tmp/ds-pkg1（CI）：publish.sh 拒发由文档站 P1a 自己的测试覆盖")
    d = tmp_path_factory.mktemp("kd-export")
    arc = subprocess.run(["git", "-C", str(KD), "archive", "HEAD", "scripts", "tools"], capture_output=True,
                         check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(d)], input=arc, check=True)
    return d


def test_publish_sh_dry_run_refuses_both_pages_after_handover(dr, kd_export):
    w = dr.w
    w.a.git("merge", "-q", "--ff-only", dr.t)                 # A 落了登记（direct_c/kept）
    for page in PAGES:
        env = {**w.env, "REPO_DIR": str(w.roots.registry_repo), "DEPLOY_DIR": str(w.c), "PAGE_LIST": page}
        env.pop("PUBLISH_LIB_TEST_PAUSE_AT", None)
        p = subprocess.run(["bash", str(kd_export / "scripts" / "publish.sh"), "--dry-run"], env=env,
                           capture_output=True, text=True, timeout=120, cwd=w.tr)
        out = p.stdout + p.stderr
        assert p.returncode == 2, out
        assert "direct_c" in out or "已交接" in out, out
        assert w.c_bytes(page)[0] is not None


def test_r3_checklist_open_command_verbatim(dr):
    """Codex r3 BLOCKER 1：从清单第 2 步的代码块逐字取建票命令（只替换 $LP、尖括号占位与部署检出路径，按清单约定补
    `--a`），交 bash 执行；`--quiesce='--name gmia-'` 等 8 个片段必须原样进票。然后撤票。"""
    import shlex
    text = (REPO / "docs" / "p2a-handover-checklist.md").read_text()
    blk = text[text.index("### 第 2 步 建票 `open`"):]
    cmd = blk[blk.index("```\n") + 4:blk.index("\n```", blk.index("```\n") + 4)]
    lp_py = REPO / "tests" / "vendor" / "livepub-33194de5" / "tools" / "livepub" / "livepub.py"
    subs = {"$LP": f"{shlex.quote(sys.executable)} -I {shlex.quote(str(lp_py))}", "<H>": dr.h, "<T>": dr.t,
            "<D>": dr.d, "<CRON_STOPPED>": dr.fs.sha256_bytes(CRON_STOPPED),
            "<CRON_RESTORE>": dr.fs.sha256_bytes(CRON_RESTORE), "/home/ubuntu/hedge-fund-research": str(dr.dep.path)}
    for k, v in subs.items():
        cmd = cmd.replace(k, v)
    cmd = cmd.replace('--evidence "<第 1 步读回：时刻、crontab 摘要、进程与 cwd 扫描结果、锁、用户确认>"',
                      "--evidence 演练 --a " + shlex.quote(str(dr.w.roots.registry_repo)))
    assert "<" not in cmd, cmd
    p = subprocess.run(["bash", "-c", cmd], env=dr.w.env, capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stderr
    t = json.loads([x for x in p.stdout.splitlines() if x.startswith("{")][0])
    assert t["quiesce_patterns"] == ["run_pipeline.sh", "python3 publish.py", "publish_health.py",
                                     "wrapper-profile-refresh.sh", "wrapper-auto-promote.sh",
                                     "wrapper-fetcher-synthesis.sh", "wrapper-candidate-discovery.sh", "--name gmia-"]
    dr.cron(CRON_RESTORE)
    dr.tk.abort(dr.w.roots, t["tid"], evidence="演练完撤票")


# ---------------------------------------------------------------- Codex r3 后半段（r3b）

DS_TR = Path("/home/ubuntu/tmp/ds-p2a-tr")          # docs-site fix/live-pages-rollback-tr（只读，git archive 导出）
AST_VERSION = "0b52a403"                            # a-status 取这一版（回退票证据取自票 preserved）
DS_GATE = Path("/home/ubuntu/tmp/ds-p2a-gate")      # docs-site fix/live-pages-gate-stopped-window（只读）
GATE_VERSION = "f6aa15ae"                           # cron_swap.py（r4 时闸门分支 HEAD；ffef5daf 定名）
SAFE_NOW = "2026-12-03T10:00:00Z"                   # 离 19:45Z 的旧任务远（M5 余量检查用测试时钟）
LP_PY = REPO / "tests" / "vendor" / "livepub-33194de5" / "tools" / "livepub" / "livepub.py"


def _lp(dr, *args: str) -> subprocess.CompletedProcess:
    """固定版本 CLI（vendored＝已安装的 33194de5），与清单 `$LP` 同一入口。"""
    return subprocess.run([sys.executable, "-I", str(LP_PY), *args, "--a", str(dr.w.roots.registry_repo)],
                          env=dr.w.env, capture_output=True, text=True, timeout=120)


def _export(repo: Path, rev: str, dest: Path, *paths: str) -> Path:
    if not (repo / ".git").exists() or subprocess.run(["git", "-C", str(repo), "cat-file", "-e", rev + "^{commit}"],
                                                       capture_output=True).returncode != 0:
        pytest.skip(f"本机没有 {repo} 或其中没有 {rev}（CI）")
    dest.mkdir(parents=True, exist_ok=True)
    arc = subprocess.run(["git", "-C", str(repo), "archive", rev, *paths], capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(dest)], input=arc, check=True)
    return dest


A_STATUS = r'''
import dataclasses, json, sys
from pathlib import Path
exp, cfgj = Path(sys.argv[1]), json.loads(sys.argv[2])
for d in ("tools/a-status", "tools/livepub", "tests/a_status"):
    sys.path.insert(0, str(exp / d))
import livestate
from astat_helpers import FIXED_NOW, build_world
from a_status.report import Config, Report
aw = build_world(Path(cfgj["aw"]))
r = cfgj["roots"]
roots = livestate.LiveRoots(**{k: (Path(v) if isinstance(v, str) and k != "test" else v) for k, v in r.items()})
cfg = Config(repo=Path(cfgj["repo"]), deploy=Path(cfgj["deploy"]), cra_repo=aw.cra, cra_expected="",
             tdrpm_log=aw.tdrpm_log, hirpm_repo=aw.hirpm, hirpm_ref="refs/remotes/origin/docs/dashboard-sync",
             hirpm_record_path="tools/progress-dashboard/PUBLISH_RECORD.md", crontab_file=aw.crontab,
             live_roots=roots, target=cfgj["target"])
text, not_basis = Report(cfg, clock=lambda: FIXED_NOW).build()
print(text)
print("NOT_BASIS=" + str(bool(not_basis)))
'''


def _a_status(dr, exp: Path, target: str, n: int) -> str:
    import dataclasses
    roots = {k: (str(v) if isinstance(v, Path) else v) for k, v in dataclasses.asdict(dr.w.roots).items()}
    cfg = {"aw": str(dr.w.tr.parent / f"aw{n}"), "roots": roots, "repo": str(dr.w.roots.registry_repo),
           "deploy": str(dr.w.c), "target": target}
    p = subprocess.run([sys.executable, "-I", "-c", A_STATUS, str(exp), json.dumps(cfg)], env=dr.w.env,
                       capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stdout[-2000:] + p.stderr[-3000:]
    return p.stdout


A_STATUS_CLI = r'''
import dataclasses, json, sys
from pathlib import Path
exp, cfgj = Path(sys.argv[1]), json.loads(sys.argv[2])
for d in ("tools/a-status", "tools/livepub", "tests/a_status"):
    sys.path.insert(0, str(exp / d))
import livestate
from astat_helpers import build_world
from a_status import cli
aw = build_world(Path(cfgj["aw"]))
r = cfgj["roots"]
roots = livestate.LiveRoots(**{k: (Path(v) if isinstance(v, str) and k != "test" else v) for k, v in r.items()})
cli.live_roots_for = lambda repo: dataclasses.replace(roots, registry_repo=repo)   # 只把实时页根换成测试根
argv = ["--repo", cfgj["repo"], "--deploy", cfgj["deploy"], "--cra-repo", str(aw.cra), "--cra-expected", "",
        "--tdrpm-log", str(aw.tdrpm_log), "--hirpm-repo", str(aw.hirpm), "--crontab-file", str(aw.crontab),
        "--target", cfgj["target"]]
sys.exit(cli.main(argv))
'''


def _a_status_cli(dr, exp: Path, target: str, n: int) -> tuple[int, str]:
    """清单「保全后验收」的 a-status-report CLI（cli.main，参数同清单；只把实时页根从生产换成测试根）。"""
    import dataclasses
    roots = {k: (str(v) if isinstance(v, Path) else v) for k, v in dataclasses.asdict(dr.w.roots).items()}
    cfg = {"aw": str(dr.w.tr.parent / f"awcli{n}"), "roots": roots, "repo": str(dr.w.roots.registry_repo),
           "deploy": str(dr.w.c), "target": target}
    p = subprocess.run([sys.executable, "-I", "-B", "-c", A_STATUS_CLI, str(exp), json.dumps(cfg)], env=dr.w.env,
                       capture_output=True, text=True, timeout=300)
    return p.returncode, p.stdout + p.stderr


def test_r4_blocker_a_status_cli_exit_0_with_real_guard_in_h(tmp_path):
    """Codex r4 BLOCKER：H 带真实发布守卫（docs-site 0b52a403 的 scripts/verify-pages.sh）时，清单「保全后验收」的
    a-status-report CLI 退出 0、两页判「单页切回」、没有「不能作为推送依据」。check-tr 在 supersede 之前。"""
    exp = _export(DS_TR, AST_VERSION, tmp_path / f"ds-{AST_VERSION}", "tools/a-status", "tools/livepub",
                  "tests/a_status/astat_helpers.py", "scripts/inject_counts.py", "scripts/verify-pages.sh",
                  "metadata/site-paths.json")
    guard = (exp / "scripts" / "verify-pages.sh").read_bytes()
    dr = Drill(tmp_path / "d", extra={"scripts/verify-pages.sh": guard})
    tk, roots = dr.tk, dr.w.roots
    tid = _to_partial_baseline(dr)
    t_r = dr.make_tr()
    r = _open_rollback(dr, tid, t_r)
    tk.drain(roots, r, wait_s=5)
    rc, out = dr.checks("check-tr", "--kd", str(dr.kd), "--h", dr.t, "--t", t_r, "--tid", r,
                        "--pages", ",".join(PAGES))
    assert rc == 0, out                                                 # ④ 在接替之前
    dr.fetch_object_only(t_r)
    tk.supersede(roots, r)
    tk.preserve(roots, r)
    rc, text = _a_status_cli(dr, exp, t_r, 1)
    (Path(os.environ.get("P2A_R3B_EVIDENCE_DIR", tmp_path)) / "r4-blocker-a-status-cli.txt").write_text(
        f"a-status 版本 {AST_VERSION}；CLI 退出码 {rc}\n{text}")
    assert rc == 0, text[-4000:]
    assert "不能作为推送依据" not in text
    for p in PAGES:
        v = _verdicts(text, p)
        assert v and all("判定「单页切回" in x and "异常" not in x for x in v), text[-4000:]


def _verdicts(text: str, page: str) -> list[str]:
    return [ln for ln in text.splitlines()
            if f"实时页 {page}：handed_over_kept→not_handed_over" in ln and "H→T" not in ln]


def test_r3_blocker2_rollback_chain_object_fetch_needs_supersede_preserve_a_status(dr, tmp_path):
    """Codex r3 BLOCKER 2：（甲）分支在独立 Kd 与 A 上串跑 check-tr → 只取对象 → ticket needs → 接替 → 保全 →
    a-status --target T_r（a-status＝docs-site fix/live-pages-rollback-tr 0b52a403 的 git archive 导出）。
    T_r 只在 Kd 时固定版 `ticket needs` 读不出（所以清单把取对象放在 needs 之前），取对象不动 A 的 HEAD、B、引用、
    index 与工作树。"""
    exp = _export(DS_TR, AST_VERSION, tmp_path / f"ds-{AST_VERSION}", "tools/a-status", "tools/livepub",
                  "tests/a_status/astat_helpers.py", "scripts/inject_counts.py", "scripts/verify-pages.sh",
                  "metadata/site-paths.json")
    w, tk, roots = dr.w, dr.tk, dr.w.roots
    tid = _to_partial_baseline(dr)
    t_r = dr.make_tr()
    Repo(dr.kd, init=False).git("branch", "p2a-rollback-20261203T000000Z", t_r)    # 清单：Kd 里给 T_r 建本地分支
    assert w.a.git("cat-file", "-t", t_r, check=False) != "commit"           # T_r 还只在 Kd
    r = _open_rollback(dr, tid, t_r)
    tk.drain(roots, r, wait_s=5)
    rc, out = dr.checks("check-tr", "--kd", str(dr.kd), "--h", dr.t, "--t", t_r, "--tid", r,
                        "--pages", ",".join(PAGES))
    assert rc == 0, out
    early = _lp(dr, "ticket", "needs", "--H", dr.t, "--T", t_r)
    assert early.returncode != 0, early.stdout                          # 取对象之前：固定版 needs 从 A 读不到 T_r
    dr.fetch_object_only(t_r)                                           # 清单（甲）的只取对象命令，逐字
    needs = _lp(dr, "ticket", "needs", "--H", dr.t, "--T", t_r)
    assert needs.returncode == 0, needs.stderr
    assert json.loads(needs.stdout.splitlines()[0]) == sorted(PAGES)    # 恰好两页
    before = _a_status(dr, exp, t_r, 1)
    assert _verdicts(before, MAIN) and all("★ 异常" in x for x in _verdicts(before, MAIN)), before[-3000:]
    tk.supersede(roots, r)
    tk.preserve(roots, r)
    after = _a_status(dr, exp, t_r, 2)
    for p in PAGES:
        v = _verdicts(after, p)
        assert v and all("判定「单页切回" in x and "异常" not in x for x in v), after[-4000:]
    assert w.a.git("rev-parse", "HEAD") == dr.t                         # 全程 A 仍在 H
    (Path(os.environ.get("P2A_R3B_EVIDENCE_DIR", tmp_path)) / "r3b-blocker2-a-status.txt").write_text(
        f"a-status 版本 {AST_VERSION}（{DS_TR} git archive）\nneeds 取对象前 rc={early.returncode}: "
        f"{(early.stdout + early.stderr).strip()[:300]}\nneeds 取对象后: {needs.stdout.strip()}\n\n"
        f"===== 保全前 =====\n{before}\n===== 保全后 =====\n{after}\n")


def test_r3_b4_snapshot_catches_byte_change_that_status_does_not(dr, tmp_path):
    """Codex r3 B4：A 里已有改动的文件在验证期间又被改——HEAD、status、B 都不变（旧比对看不出），
    p2a_p0_verify.sh 自己取的前后快照（index＋工作树逐文件 sha256）必须看出来并退 5。"""
    r = subprocess.run(["git", "-C", str(REPO), "cat-file", "-e", "6e9257c^{commit}"])
    if r.returncode != 0:
        pytest.skip("本克隆没有 P0（6e9257c）的历史（CI 浅克隆）")
    w = dr.w
    f = Path(w.roots.registry_repo) / "metadata" / "site-paths.json"
    f.write_bytes(f.read_bytes() + b"\n")                               # 先就脏着
    old_snap = lambda: (w.a.git("rev-parse", "HEAD"), w.a.git("status", "--porcelain"),  # noqa: E731
                        w.a.git("ls-remote", "origin", "refs/heads/main"), w.c_bytes(MAIN), w.c_bytes(HEALTH))
    before = old_snap()
    sys.path.insert(0, str(REPO / "tests"))
    from test_dashboard_prepublish import ARTICLES
    data = tmp_path / "articles.jsonl"
    data.write_text("".join(json.dumps(a, ensure_ascii=False) + "\n" for a in ARTICLES))
    env = {**w.env, "HOME": str(tmp_path / "home"),
           "P2A_P0_VERIFY_TEST_BETWEEN": f"printf ' ' >> {f}"}            # 验证期间同一文件又被改（仍是 M）
    p = subprocess.run(["bash", str(REPO / "scripts" / "p2a_p0_verify.sh"), str(REPO), "6e9257c", str(data)],
                       capture_output=True, text=True, timeout=300, env=env)
    assert old_snap() == before                                         # 旧比对（HEAD/status/B/C）看不出
    assert p.returncode == 5, p.stdout + p.stderr
    assert "worktree_sha256" in p.stdout and "P0 生成与预检完成" not in p.stdout


# ---------------------------------------------------------------- M5：restore-and-release / restop

@pytest.fixture
def swap(tmp_path):
    d = _export(DS_GATE, GATE_VERSION, tmp_path / f"gate-{GATE_VERSION}", "tools/site-deploy/cron_swap.py")
    return d / "tools" / "site-deploy" / "cron_swap.py"


def _verified_rollback(dr) -> str:
    tk, roots = dr.tk, dr.w.roots
    tid = _to_partial_baseline(dr)
    t_r = dr.make_tr()
    r = _open_rollback(dr, tid, t_r)
    tk.drain(roots, r, wait_s=5)
    tk.supersede(roots, r)
    tk.preserve(roots, r)
    assert dr.admin("scripts/publish_health.py", "--baseline-live") == 0
    tk.close_disposal(roots, r, wait_s=5)
    tk.advance(roots, r, "disposed")
    dr.land(r, dr.t, t_r)
    tk.advance(roots, r, "registry_restored")
    dr.dep.git("reset", "-q", "--hard", dr.p0)
    tk.advance(roots, r, "code_restored")
    tk.advance(roots, r, "verified", evidence=["x"])
    return r


def _cron_files(dr, tmp_path) -> tuple[Path, Path]:
    assert Path(dr.w.roots.root) == dr.w.tr / "live"            # 票的 Probes 与 cron_swap 读同一份 TR/live/crontab.txt
    s, r = tmp_path / "crontab.stopped", tmp_path / "crontab.restore"
    s.write_bytes(CRON_STOPPED)
    r.write_bytes(CRON_RESTORE)
    return s, r


def _now_cron(dr) -> bytes:
    return (Path(dr.w.roots.root) / "crontab.txt").read_bytes()


def _rr(dr, swap, s, r, tid, *extra, now: str = SAFE_NOW, **env) -> tuple[int, str]:
    return dr.checks("restore-and-release", "--tid", tid, "--stopped-file", str(s), "--restore-file", str(r),
                     "--cron-swap", str(swap), *extra, env_extra={"P2A_CHECKS_TEST_NOW": now, **env})


def test_m5_restore_and_release_happy_path(dr, swap, tmp_path):
    r = _verified_rollback(dr)
    s, rf = _cron_files(dr, tmp_path)
    rc, out = _rr(dr, swap, s, rf, r)
    assert rc == 0, out
    assert dr.stage(r) == "released" and _now_cron(dr) == CRON_RESTORE


def test_m5_release_failure_restops_immediately_then_reverify_and_retry(dr, swap, tmp_path):
    """release 失败（verified 已超 10 分钟）→ 命令自己立即装回停旧版并读回、退 1；reverify 之后重跑成功。"""
    r = _verified_rollback(dr)
    s, rf = _cron_files(dr, tmp_path)
    p = Path(dr.w.roots.live_state) / "handover-tickets" / f"{r}.json"
    t = json.loads(p.read_text())
    t["stage_at"]["verified"] = "2026-01-01T00:00:00.000000Z"
    p.write_text(json.dumps(t))
    rc, out = _rr(dr, swap, s, rf, r)
    assert rc == 1, out
    assert "已重新装回停旧版" in out and "reverify" in out, out
    assert _now_cron(dr) == CRON_STOPPED and dr.stage(r) == "verified"
    dr.tk.reverify(dr.w.roots, r, evidence=["重新停旧并读回；进程/cwd/锁重核"])
    rc, out = _rr(dr, swap, s, rf, r)
    assert rc == 0, out
    assert dr.stage(r) == "released" and _now_cron(dr) == CRON_RESTORE


def test_m5_cron_swap_busy_leaves_crontab_stopped_and_does_not_release(dr, swap, tmp_path):
    import fcntl
    r = _verified_rollback(dr)
    s, rf = _cron_files(dr, tmp_path)
    lk = dr.w.tr / "state" / "cron-swap.lock"                  # 测试模式锁＝TR/state/cron-swap.lock
    lk.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lk, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)                             # switch_a 正持锁推 B／切 A
    try:
        rc, out = _rr(dr, swap, s, rf, r, "--wait", "0.3", "--busy-retries", "2")
    finally:
        os.close(fd)
    assert rc == 1 and "锁忙" in out, out
    assert out.count("cron_swap rc=3") == 2
    assert _now_cron(dr) == CRON_STOPPED and dr.stage(r) == "verified"


def test_m5_cron_swap_refuses_when_current_is_not_stopped_version(dr, swap, tmp_path):
    r = _verified_rollback(dr)
    s, rf = _cron_files(dr, tmp_path)
    dr.cron(CRON_STOPPED + b"# someone edited\n")
    rc, out = _rr(dr, swap, s, rf, r)
    assert rc == 1 and "拒绝" in out, out
    assert _now_cron(dr) == CRON_STOPPED + b"# someone edited\n" and dr.stage(r) == "verified"


@pytest.mark.parametrize("ticket_state", ["nonterminal", "unreadable"])
def test_m5_restop_after_session_died_between_restore_and_release(dr, swap, tmp_path, ticket_state):
    """恢复 crontab 之后会话中断（没来得及 release）：新会话第一步 restop——票非终态或读不出 → 装回停旧版并读回、退 1。"""
    r = _verified_rollback(dr)
    s, rf = _cron_files(dr, tmp_path)
    dr.cron(CRON_RESTORE)                                      # 上个会话恢复了 crontab 后死掉
    if ticket_state == "unreadable":
        (Path(dr.w.roots.live_state) / "handover-tickets" / "junk.txt").write_text("x")
    args = ["restop", "--tid", r, "--stopped-file", str(s), "--cron-swap", str(swap),
            "--cron-stopped-sha256", dr.fs.sha256_bytes(CRON_STOPPED),
            "--cron-restore-sha256", dr.fs.sha256_bytes(CRON_RESTORE)]
    rc, out = dr.checks(*args)
    assert rc == 1, out
    assert _now_cron(dr) == CRON_STOPPED
    if ticket_state == "nonterminal":
        rc, out = dr.checks(*args)                             # 再跑一次：已是停旧版，幂等
        assert rc == 1 and "已是停旧版" in out, out


def test_m5_restop_does_nothing_when_ticket_released(dr, swap, tmp_path):
    r = _verified_rollback(dr)
    s, rf = _cron_files(dr, tmp_path)
    assert _rr(dr, swap, s, rf, r)[0] == 0
    rc, out = dr.checks("restop", "--tid", r, "--stopped-file", str(s), "--cron-swap", str(swap),
                        "--cron-stopped-sha256", dr.fs.sha256_bytes(CRON_STOPPED),
                        "--cron-restore-sha256", dr.fs.sha256_bytes(CRON_RESTORE))
    assert rc == 0 and "终态" in out, out
    assert _now_cron(dr) == CRON_RESTORE


def test_r3_checklist_every_crontab_install_goes_through_cron_swap():
    """主会话 12-03：清单第 1、7 步与回退节里每处安装/恢复 crontab 都写成 cron_swap.py install（不只靠总约定）。"""
    import re
    text = (REPO / "docs" / "p2a-handover-checklist.md").read_text()
    bare = re.findall(r"`crontab (?!-l)[^`]*`", text)
    assert bare == [], bare
    n = text.count("cron_swap.py install --file")
    assert n >= 5, n                                  # 停旧装入、交接恢复、撤票恢复、回退重新停旧（＋总约定）
    assert "restore-and-release --tid <R>" in text and "restop --tid <R>" in text


# ---------------------------------------------------------------- Codex r4 MAJOR 4：联合读回、退 4、余量

def test_r4_release_persisted_but_cli_errors_is_success_not_restop(dr, swap, tmp_path):
    """固定版写票换入 released 后才报错：读回票 released＋crontab＝恢复版 → 0，不得重新停旧。"""
    r = _verified_rollback(dr)
    s, rf = _cron_files(dr, tmp_path)
    rc, out = _rr(dr, swap, s, rf, r, P2A_CHECKS_TEST_RELEASE_RC="1")
    assert rc == 0, out
    assert "WARN" in out and dr.stage(r) == "released" and _now_cron(dr) == CRON_RESTORE


def test_r4_cron_swap_uncertain_after_install_restops(dr, swap, tmp_path):
    """cron_swap 已装恢复版却退 4（读回失败）→ 读回表与票：表是恢复版、票非终态 → 立即装回停旧版、退 1、给出下一步。"""
    r = _verified_rollback(dr)
    s, rf = _cron_files(dr, tmp_path)
    fake = tmp_path / "cron_swap_4.py"
    fake.write_text(
        "import subprocess, sys\n"
        f"rc = subprocess.run([sys.executable, '-I', {str(swap)!r}] + sys.argv[1:]).returncode\n"
        f"new = sys.argv[sys.argv.index('--expect-new-sha256') + 1]\n"
        f"sys.exit(4 if rc == 0 and new == {dr.fs.sha256_bytes(CRON_RESTORE)!r} else rc)\n")
    rc, out = _rr(dr, fake, s, rf, r)
    assert rc == 1, out
    assert "安装结果不明" in out and "reverify" in out, out
    assert _now_cron(dr) == CRON_STOPPED and dr.stage(r) == "verified"


def test_r4_margin_to_next_old_job_checked_at_restore_time(dr, swap, tmp_path):
    """恢复前按当下时刻重核余量：离 19:45Z 的旧任务只剩 45 分钟 → 不恢复、不放行。"""
    r = _verified_rollback(dr)
    s, rf = _cron_files(dr, tmp_path)
    rc, out = _rr(dr, swap, s, rf, r, now="2026-12-03T19:00:00Z")
    assert rc == 1 and "不足 60 分钟" in out, out
    assert _now_cron(dr) == CRON_STOPPED and dr.stage(r) == "verified"


def test_r6c_released_ticket_with_stopped_crontab_stops_for_user(dr, swap, tmp_path):
    """r6c（主会话 12-03）：票已 released、crontab 仍是停旧版 → 不再自动恢复：退 1、提示人工处置报用户，表不动、票不动。"""
    r = _verified_rollback(dr)
    s, rf = _cron_files(dr, tmp_path)
    assert _rr(dr, swap, s, rf, r)[0] == 0
    dr.cron(CRON_STOPPED)
    rc, out = _rr(dr, swap, s, rf, r)
    assert rc == 1 and "票已放行但定时行仍停旧，人工处置，报用户" in out, out
    assert _now_cron(dr) == CRON_STOPPED and dr.stage(r) == "released"


def test_r6_restop_reads_under_cron_swap_lock_and_exits_4_while_install_in_flight(dr, swap, tmp_path):
    """Codex r5 MAJOR 4 余：cron_swap 的安装子进程还在途（持着 cron-swap.lock、尚未写入恢复版）时，restop 读到
    「停旧版」不能就退 1——要在同一把锁下读；等不到锁 → 退 4（结果不确定），表不动。"""
    import fcntl
    r = _verified_rollback(dr)
    s, rf = _cron_files(dr, tmp_path)
    dr.cron(CRON_STOPPED)
    lk = dr.w.tr / "state" / "cron-swap.lock"
    lk.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lk, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)                             # 在途的安装子进程（继承了锁 fd）
    try:
        rc, out = dr.checks("restop", "--tid", r, "--stopped-file", str(s), "--cron-swap", str(swap),
                            "--cron-stopped-sha256", dr.fs.sha256_bytes(CRON_STOPPED),
                            "--cron-restore-sha256", dr.fs.sha256_bytes(CRON_RESTORE), "--wait", "0.3")
    finally:
        os.close(fd)
    assert rc == 4, out
    assert "已是停旧版" not in out and _now_cron(dr) == CRON_STOPPED
    rc, out = dr.checks("restop", "--tid", r, "--stopped-file", str(s), "--cron-swap", str(swap),
                        "--cron-stopped-sha256", dr.fs.sha256_bytes(CRON_STOPPED),
                        "--cron-restore-sha256", dr.fs.sha256_bytes(CRON_RESTORE), "--wait", "0.3")
    assert rc == 1 and "已是停旧版" in out, out                # 锁放开后持锁读：确认停旧


def test_r6_snapshot_fails_when_index_unreadable_before_and_after(dr, tmp_path):
    """Codex r5 MAJOR 6 余：A 的 index 坏了（前后都读不出）→ 快照本身失败、不写出带 null 的快照文件，
    前后比较也就拿不到「一致」的成功证据。"""
    a = Path(dr.w.roots.registry_repo)
    (a / ".git" / "index").write_bytes(b"not an index")
    outs = []
    for n in ("before", "after"):
        f = tmp_path / f"{n}.json"
        rc, out = dr.checks("snapshot", "--out", str(f))
        assert rc != 0 and "快照读不全" in out, out
        assert not f.exists(), f.read_text()
        outs.append(out)
    assert "null" not in "".join(outs)


def test_r6_restore_and_release_refuses_old_ticket_when_newer_ticket_exists(dr, swap, tmp_path):
    """Codex r5 新 MAJOR：旧票已 released、新票未终态、两组 crontab 摘要相同 → 拿旧票跑 restore-and-release
    不能恢复新票的停旧窗口；只允许对状态目录里最新那张票恢复。"""
    from datetime import datetime, timedelta, timezone
    r = _verified_rollback(dr)
    s, rf = _cron_files(dr, tmp_path)
    assert _rr(dr, swap, s, rf, r)[0] == 0 and dr.stage(r) == "released"
    d = Path(dr.w.roots.live_state) / "handover-tickets"
    t = json.loads((d / f"{r}.json").read_text())
    later = datetime.strptime(t["created_utc"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc) + timedelta(minutes=5)
    t2 = dict(t, tid=f"{t['kind']}-{later.strftime('%Y%m%dT%H%M%SZ')}-0a0b0c", stage="verified",
              created_utc=later.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    (d / f"{t2['tid']}.json").write_text(json.dumps(t2))          # 新票：同两组摘要、未终态、正在停旧窗口
    dr.cron(CRON_STOPPED)
    rc, out = _rr(dr, swap, s, rf, r)
    assert rc == 1 and "更新的票" in out, out
    assert _now_cron(dr) == CRON_STOPPED and dr.stage(t2["tid"]) == "verified"


def test_r6b_readback_after_install_uses_wait_and_busy_is_exit_4(dr, swap, tmp_path):
    """Codex r6 MEDIUM：安装后读回用调用方的 --wait；cron-swap 锁仍被占（安装子进程在途）→ 退 4，不放行。"""
    r = _verified_rollback(dr)
    s, rf = _cron_files(dr, tmp_path)
    lk = dr.w.tr / "state" / "cron-swap.lock"
    fake = tmp_path / "cron_swap_inflight.py"
    fake.write_text(
        "import subprocess, sys\n"
        f"rc = subprocess.run([sys.executable, '-I', {str(swap)!r}] + sys.argv[1:]).returncode\n"
        "holder = ('import fcntl, os, time; fd = os.open(%r, os.O_RDWR); fcntl.flock(fd, fcntl.LOCK_EX); '\n"
        f"          'open(%r, \"w\").close(); time.sleep(8)') % ({str(lk)!r}, {str(tmp_path / 'held')!r})\n"
        "subprocess.Popen([sys.executable, '-c', holder], start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "import os, time\n"
        f"while not os.path.exists({str(tmp_path / 'held')!r}): time.sleep(0.05)\n"
        "sys.exit(rc)\n")
    rc, out = _rr(dr, fake, s, rf, r, "--wait", "0.5")
    assert rc == 4, out
    assert dr.stage(r) == "verified", out


def test_r4_checklist_check_tr_is_inside_pre_supersede_checks():
    """Codex r4 BLOCKER：check-tr 在接替前核对清单内（supersede 那一条之前）。"""
    text = (REPO / "docs" / "p2a-handover-checklist.md").read_text()
    rb = text[text.index("## 2. 中断与回退"):]
    assert rb.index("p2a_handover_checks.py check-tr") < rb.index("ticket supersede --tid <R>")
