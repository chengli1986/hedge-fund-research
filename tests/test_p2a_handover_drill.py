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


class Drill:
    def __init__(self, tmp: Path):
        self.w = World(tmp, registry="legacy")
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
        self.cron(CRON_STOPPED)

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
        n = tk.op_check(roots, tid, op="start", h=h, t=t, r=h)
        self.w.a.git("push", "-q", "-f", "origin", f"{t}:refs/heads/main")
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


def test_h2_interrupted_after_deployed_rollback_ticket(dr):
    w, tk, roots = dr.w, dr.tk, dr.w.roots
    tid = dr.to_deployed()
    dr.land(tid, dr.h, dr.t)
    tk.advance(roots, tid, "registry_landed")
    assert dr.admin("publish.py", "--baseline-live") == 0       # 只做完一页底稿就中断
    with pytest.raises(tk.TicketError):
        tk.abort(roots, tid, evidence="x")                     # deployed 之后不能撤
    # 回退：crontab 仍是停旧版；T_r＝从 A 当前 HEAD 把两页登记改回 legacy（页面字节未变，无需换）
    from live_fx import registry_bytes
    t_r = w.a.commit({"metadata/live-pages.json": registry_bytes()}, "T_r legacy")
    w.a.git("reset", "-q", "--hard", dr.t)
    r = tk.open_ticket(roots, kind="rollback", pages=PAGES, h=dr.t, t=t_r, supersedes=tid, old_sha=dr.p0,
                       deploy_repo=str(dr.dep.path), approved_ops=["start"],
                       cron_stopped_sha256=dr.fs.sha256_bytes(CRON_STOPPED),
                       cron_restore_sha256=dr.fs.sha256_bytes(CRON_RESTORE), quiesce_patterns=QUIESCE,
                       evidence=["演练：回退"])["tid"]
    dr.both_refuse()
    tk.drain(roots, r, wait_s=5)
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
    # 清单回退第 4 项：缺底稿的页在回退票下补做 --baseline-live（票下允许、不带 --consent、不写 C）
    assert dr.admin("scripts/publish_health.py", "--baseline-live") == 0
    tk.close_disposal(roots, r, wait_s=5)
    assert dr.admin("publish.py", "--resolve-live", "--mismatch", "--action", "accept", "--ticket", r) == 2
    tk.advance(roots, r, "disposed")
    dr.land(r, dr.t, t_r)
    tk.advance(roots, r, "registry_restored")
    dr.dep.git("reset", "-q", "--hard", dr.p0)                 # 代码回到 P0（crontab 仍为停旧版）
    tk.advance(roots, r, "code_restored")
    tk.advance(roots, r, "verified", evidence=["旧代码预览能生成、Kg 的 P0 上测试绿"])
    dr.both_refuse()
    dr.cron(CRON_RESTORE)                                      # 放行前最后一步恢复 crontab
    tk.release(roots, r)
    assert dr.stage(r) == "released"
    # 登记已回 legacy：新代码（若误跑）仍是 2；旧代码按旧方式写 C（不读票）
    dr.both_refuse()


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


def test_pull_applied_but_ticket_still_drained_goes_forward_not_abort(dr):
    """git pull 已生效但票仍 drained：只能 deploying→deployed（再走回退票）。代码只在 crontab 已恢复时才允许撤票、
    不核检出 HEAD——这一条靠清单约束（不能撤），用例钉住清单写了这句。"""
    tk, roots = dr.tk, dr.w.roots
    tid = dr.open_handover()
    tk.drain(roots, tid, wait_s=5)
    dr.dep.git("reset", "-q", "--hard", dr.d)                  # 部署已生效
    tk.advance(roots, tid, "deploying")
    tk.advance(roots, tid, "deployed")
    with pytest.raises(tk.TicketError):
        tk.abort(roots, tid, evidence="x")
    text = (REPO / "docs" / "p2a-handover-checklist.md").read_text()
    assert "不得 abort" in text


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
    import publish
    # 旧代码（P0 的 publish_html）即使写同样的 HTML，.gz 也带时间戳、字节不同 → 新代码第 5 步判不符 → 6（安全方向）
    publish.publish_html(w.c / MAIN, "<html>v2</html>")
    assert w.c_bytes(MAIN)[1] != gzip.compress(b"<html>v2</html>", compresslevel=9, mtime=0)
    assert w.judge(MAIN).verdict == "mismatch"
    assert dr.entry("main", "<html>v3</html>") == 6
    assert (w.c / MAIN).read_text() == "<html>v2</html>"
    publish.publish_html(w.c / HEALTH, "<html>old code page</html>")   # 旧代码写了不同的页面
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
