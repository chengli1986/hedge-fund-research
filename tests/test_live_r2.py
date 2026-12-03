"""Codex P2a 代码 r2 的修前红、修后绿用例（B1、B3、B4、M1、M2、M3/M4、M6、M7）。全部只写 tmp 测试根。"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))
import live_publish as lp  # noqa: E402
import publish  # noqa: E402
from live_fx import HEALTH, MAIN, Repo, World  # noqa: E402

OLD = b"<html>main old</html>\n"


@pytest.fixture
def w(tmp_path, monkeypatch):
    w = World(tmp_path / "w")
    for p in (MAIN, HEALTH):
        assert lp.baseline_page(p, allow_absent=False, consent="t", wait_s=5, env=w.env).rc == 0
    monkeypatch.setenv("PUBLISH_SH_TEST_ROOT", str(w.tr))
    return w


def pub(w, body=b"<html>NEW</html>", **env):
    return lp.publish_page(MAIN, body, wait_s=3, source_sha=None, note=None, env={**w.env, **env})


def res(w, **kw):
    a = dict(run_arg=None, mismatch=False, action="accept", backup_id=None, ticket_id=None, consent="ok", wait_s=3)
    a.update(kw)
    env = a.pop("env", {})
    return lp.resolve_page(MAIN, env={**w.env, **env}, **a)


# ---------------------------------------------------------------- B1 预览白名单

def test_b1_preview_outside_preview_root_refused(w, tmp_path):
    out = tmp_path / "elsewhere" / MAIN
    out.parent.mkdir(parents=True)
    assert publish.publish_live(out, "<html>x</html>", env=w.env).rc == 2
    assert not out.exists()
    with pytest.raises(Exception):
        publish.publish_html(out, "<html>x</html>")
    assert not out.exists()


def test_b1_site_lock_dir_not_writable_by_preview(w):
    d = w.tr / "state"
    before = sorted(x.name for x in d.iterdir())
    assert publish.publish_live(d / "site.lock.html", "<html>x</html>", env=w.env).rc == 2
    assert sorted(x.name for x in d.iterdir()) == before


def test_b1_link_at_any_level_inside_preview_root_refused(w, tmp_path):
    root = w.tr / "preview"
    root.mkdir(exist_ok=True)
    other = tmp_path / "other"
    other.mkdir()
    os.symlink(other, root / "lnk")
    with pytest.raises(Exception):
        publish.publish_html(root / "lnk" / MAIN, "<html>x</html>")
    assert list(other.iterdir()) == []


def test_b1_preview_root_itself_is_link_refused(w, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    os.symlink(other, w.tr / "preview")
    with pytest.raises(Exception):
        publish.publish_html(w.tr / "preview" / MAIN, "<html>x</html>")
    assert list(other.iterdir()) == []


def test_b1_preview_under_root_works(w):
    out = w.tr / "preview" / "a" / MAIN
    r = publish.publish_live(out, "<html>ok</html>", env=w.env)
    assert r.rc == 0 and r.preview and out.read_text() == "<html>ok</html>"


# ---------------------------------------------------------------- M7 空字符串也算出现

@pytest.mark.parametrize("argv", [["--action", ""], ["--ticket", ""], ["--consent", ""], ["--run", ""],
                                  ["--backup", ""]])
def test_m7_empty_string_admin_args_refuse(w, monkeypatch, argv):
    monkeypatch.setattr(publish, "load_articles", lambda: (_ for _ in ()).throw(AssertionError("generated")))
    assert publish.main(argv) == 2
    import publish_health
    monkeypatch.setattr(publish_health, "load_inputs", lambda now: (_ for _ in ()).throw(AssertionError("gen")))
    assert publish_health.main(argv) == 2
    assert w.c_bytes(MAIN)[0] == OLD and len(w.records(MAIN)) == 1


# ---------------------------------------------------------------- M2 resolve 自己的半行

def test_m2_resolve_own_short_write_converges(w):
    w.put_c(MAIN, b"<html>drift</html>")
    assert pub(w).rc == 6
    assert res(w, mismatch=True, env={"GMIA_LIVE_TEST_FAULT": "record_short:5"}).rc == 7
    assert (w.sd(MAIN) / "records.jsonl").read_bytes().endswith(b"\n")   # r4：本进程短写当场截回起点
    assert res(w, mismatch=True).rc == 0
    assert sum(1 for r in w.records(MAIN) if r.get("resolve_id")) == 1
    assert pub(w).rc == 0


def test_m2_old_intent_without_tail_evidence_is_not_blindly_truncated(w):
    rid = "R20261203T000000Z-1-aaaaaa"
    (w.sd(MAIN) / "resolve" / f"{rid}.json").write_text(json.dumps(
        {"v": 1, "rid": rid, "page": MAIN, "mode": "mismatch", "run_id": None, "action": "accept", "backup": "-",
         "ticket": None, "consent": "ok", "evidence": {}, "tail_copy_hex": "", "phase": "intent",
         "phase_at": "2026-12-03T00:00:00.000000Z", "started_utc": "2026-12-03T00:00:00.000000Z"}))
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write(b'{"later":')
    assert res(w, mismatch=True).rc == 6
    assert (w.sd(MAIN) / "records.jsonl").read_bytes().endswith(b'{"later":')


# ---------------------------------------------------------------- M3/M4 续跑绑定与分界

def _kill_after_intent(w, **kw):
    code = ("import sys, json; sys.path.insert(0, %r); import live_publish as lp; "
            "kw = json.loads(sys.argv[1]); lp.resolve_page(%r, **kw)") % (str(REPO), MAIN)
    a = dict(run_arg=None, mismatch=True, action="accept", backup_id=None, ticket_id=None, consent="ok", wait_s=3)
    a.update(kw)
    p = subprocess.run([sys.executable, "-c", code, json.dumps(a)],
                       env={**w.env, "GMIA_LIVE_TEST_KILL_AT": "resolve_after_intent"})
    assert p.returncode == -signal.SIGKILL


def test_m3_resume_with_switched_authority_refused(w):
    w.put_c(MAIN, b"<html>drift</html>")
    _kill_after_intent(w)
    tid = w.write_ticket("preserved", kind="rollback",
                         approved_resolves=[{"page": MAIN, "action": "accept", "backup": "-"}])
    assert res(w, mismatch=True, ticket_id=tid, consent=None).rc in (2, 6)
    assert not any(r.get("resolve_id") for r in w.records(MAIN))


def test_m3_accept_resume_after_c_changed_since_intent_is_6(w):
    w.put_c(MAIN, b"<html>drift</html>")
    _kill_after_intent(w)
    w.put_c(MAIN, b"<html>changed again after intent</html>")
    assert res(w, mismatch=True).rc == 6
    assert not any(r.get("resolve_id") for r in w.records(MAIN))


def test_m4_intent_written_but_fsync_failed_is_6(w, monkeypatch):
    w.put_c(MAIN, b"<html>drift</html>")
    real = w.L.fs.atomic_write_json

    def half(p, obj):
        real(p, obj)
        if Path(p).parent.name == "resolve" and obj.get("phase") == "intent":
            raise OSError(5, "fsync dir failed after rename")
    monkeypatch.setattr(w.L.fs, "atomic_write_json", half)
    assert res(w, mismatch=True).rc == 6


# ---------------------------------------------------------------- M1 历史被清空、首次初始化中断

def test_m1_rollback_baseline_refused_when_history_was_wiped(w):
    (w.sd(MAIN) / "records.jsonl").write_bytes(b"")             # 记录清空，但 handover/<底稿> 还在
    w.write_ticket("preserved", kind="rollback", approved_resolves=[])
    assert lp.baseline_page(MAIN, allow_absent=False, consent=None, wait_s=3, env=w.env).rc == 2


def test_m1_interrupted_first_init_can_finish(tmp_path):
    w = World(tmp_path / "f")
    sd = Path(w.roots.gmia_state) / MAIN
    os.makedirs(sd / "runs", mode=0o700)
    os.chmod(Path(w.roots.gmia_state), 0o700)
    os.chmod(sd, 0o700)
    assert lp.baseline_page(MAIN, allow_absent=False, consent="t", wait_s=3, env=w.env).rc == 0


# ---------------------------------------------------------------- B4 P0 预检失败不能给成功证据

def test_b4_p0_verify_fails_when_precheck_has_problems(w, tmp_path):
    abare = tmp_path / "a-origin.git"                          # 快照要读 B（A 的 origin main）
    subprocess.run(["git", "init", "-q", "--bare", str(abare)], check=True)
    w.a.git("remote", "add", "origin", str(abare))
    w.a.git("push", "-q", "origin", "HEAD:refs/heads/main")
    r = Repo(tmp_path / "p0repo")
    sha = r.commit({"publish.py": b"def load_articles():\n    return []\n\ndef generate_html(a):\n    return 'x'\n\n"
                                  b"def _precheck(h, a):\n    return ['total: mismatch']\n"}, "fake P0")
    data = tmp_path / "a.jsonl"
    data.write_text("")
    p = subprocess.run(["bash", str(REPO / "scripts" / "p2a_p0_verify.sh"), str(r.path), sha, str(data)],
                       capture_output=True, text=True, timeout=120, env={**w.env, "HOME": str(tmp_path)})
    assert p.returncode == 4, p.stdout + p.stderr                  # r3b：脚本自取前后快照，须在测试根里跑
    assert "P0 生成与预检完成" not in p.stdout


# ---------------------------------------------------------------- M6 abort-precheck 绑定票与实际检出

def _chk(w, *args):
    p = subprocess.run([sys.executable, str(REPO / "scripts" / "p2a_handover_checks.py"), *args], env=w.env,
                       capture_output=True, text=True, timeout=120, cwd=w.tr)
    return p.returncode, p.stdout


def test_m6_abort_precheck_binds_deploy_repo_and_a(w, tmp_path):
    dep = Repo(tmp_path / "dep")
    p0 = dep.commit({"x": b"1"}, "p0")
    bare = tmp_path / "dep.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    dep.git("remote", "add", "origin", str(bare))
    dep.git("push", "-q", "origin", f"{p0}:refs/heads/main")
    abare = tmp_path / "a.git"
    subprocess.run(["git", "init", "-q", "--bare", str(abare)], check=True)
    w.a.git("remote", "add", "origin", str(abare))
    head = w.a.git("rev-parse", "HEAD")
    w.a.git("push", "-q", "origin", f"{head}:refs/heads/main")
    other = Repo(tmp_path / "other")
    other.commit({"x": b"1"}, "p0")
    tid = w.write_ticket("drained", h=head, deploy_repo=str(other.path))
    rc, out = _chk(w, "abort-precheck", "--g", str(dep.path), "--p0", p0, "--a", str(w.roots.registry_repo),
                   "--h", head, "--tid", tid)
    assert rc == 1 and "deploy_repo" in out, out
    tid2 = w.write_ticket("drained", h=head, deploy_repo=str(dep.path), tid="handover-20261203T000001Z-abcdef")
    rc, out = _chk(w, "abort-precheck", "--g", str(dep.path), "--p0", p0, "--a", str(tmp_path / "dep"),
                   "--h", head, "--tid", tid2)
    assert rc == 1 and "A" in out, out


# ---------------------------------------------------------------- B3 check-tr 从 Kd 读、绑定票、树项模式

def _kd_with_tr(w, tmp_path, link_page: bool = False) -> tuple[Path, str, str]:
    kd = tmp_path / "kd"
    subprocess.run(["git", "clone", "-q", str(w.roots.registry_repo), str(kd)], check=True)
    k = Repo(kd, init=False)
    h = k.git("rev-parse", "HEAD")
    from live_fx import registry_bytes
    files = {"metadata/live-pages.json": registry_bytes()}
    for p in (MAIN, HEALTH):
        files["pages/" + p] = w.c_bytes(p)[0]
    t_r = k.commit(files, "T_r")
    if link_page:
        (kd / "pages" / MAIN).unlink()
        os.symlink("elsewhere", kd / "pages" / MAIN)
        k.git("add", "pages/" + MAIN)
        k.git("commit", "-q", "--amend", "-m", "T_r with link")
        t_r = k.git("rev-parse", "HEAD")
    return kd, h, t_r


def test_b3_check_tr_reads_kd_and_binds_ticket(w, tmp_path):
    kd, h, t_r = _kd_with_tr(w, tmp_path)
    tid = w.write_ticket("drained", kind="rollback", h=h, t=t_r)
    args = ["check-tr", "--kd", str(kd), "--h", h, "--t", t_r, "--tid", tid, "--pages", f"{MAIN},{HEALTH}"]
    rc, out = _chk(w, *args)
    assert rc == 0, out
    tid2 = w.write_ticket("drained", kind="rollback", h=h, t=h, tid="rollback-20261203T000001Z-abcdef")
    rc, out = _chk(w, "check-tr", "--kd", str(kd), "--h", h, "--t", t_r, "--tid", tid2, "--pages", f"{MAIN},{HEALTH}")
    assert rc == 1, out


def test_b3_check_tr_rejects_link_tree_item(w, tmp_path):
    kd, h, t_r = _kd_with_tr(w, tmp_path, link_page=True)
    tid = w.write_ticket("drained", kind="rollback", h=h, t=t_r)
    rc, out = _chk(w, "check-tr", "--kd", str(kd), "--h", h, "--t", t_r, "--tid", tid, "--pages", f"{MAIN},{HEALTH}")
    assert rc == 1 and "100644" in out, out


def test_b3_check_tr_rejects_c_original_that_is_a_link(w, tmp_path):
    kd, h, t_r = _kd_with_tr(w, tmp_path)
    tid = w.write_ticket("drained", kind="rollback", h=h, t=t_r)
    real = tmp_path / "real.html"
    real.write_bytes(w.c_bytes(MAIN)[0])
    os.unlink(w.c / MAIN)
    os.symlink(real, w.c / MAIN)
    rc, out = _chk(w, "check-tr", "--kd", str(kd), "--h", h, "--t", t_r, "--tid", tid, "--pages", f"{MAIN},{HEALTH}")
    assert rc == 1, out
