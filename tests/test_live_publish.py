"""P2a T3：live_publish.publish（设计 §2.4 的 15 步）——G-1～G-6、第 9 步分界、L-19/L-21/L-25/L-27、G-12、
P1c 补丁 1～4、6，以及与 vendored livestate/tickets 的格式兼容。全部只写 tmp 测试根。"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import live_gate  # noqa: E402
import live_publish as lp  # noqa: E402
from live_fx import HEALTH, MAIN, World  # noqa: E402

VEC = REPO / "tests" / "vendor" / "livepub-vectors"
SHA = "a" * 40
TS_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
TS_BJT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$")


def base(w: World, page: str = MAIN, allow_absent: bool = False, **env) -> lp.LiveResult:
    return lp.baseline_page(page, allow_absent=allow_absent, consent="test", wait_s=5, env={**w.env, **env})


def pub(w: World, body: bytes = b"<html>NEW</html>\n", page: str = MAIN, sha: str | None = SHA,
        note: str | None = None, wait: float = 5, **env) -> lp.LiveResult:
    return lp.publish_page(page, body, wait_s=wait, source_sha=sha, note=note, env={**w.env, **env})


@pytest.fixture
def w(tmp_path):
    w = World(tmp_path)
    assert base(w).rc == 0
    assert base(w, HEALTH).rc == 0
    return w


def nonterminal(w: World, page: str = MAIN) -> list[str]:
    return w.L.ls.nonterminal_log_names(w.sd(page) / "runs", frozenset({"done", "resolved"}))


# ---------------------------------------------------------------- 正常路径

def test_publish_writes_pair_record_archive_and_closes(w):
    body = b"<html>NEW page</html>\n"
    r = pub(w, body)
    assert r.rc == 0 and r.run_id and not r.warn
    b, g = w.c_bytes(MAIN)
    assert b == body and gzip.decompress(g) == body
    assert g == gzip.compress(body, compresslevel=9, mtime=0)           # 确定性 .gz
    for n in (MAIN, MAIN + ".gz"):
        assert os.stat(w.c / n).st_mode & 0o777 == 0o664
    rec = w.records(MAIN)[-1]
    assert set(rec) == lp.RECORD_KEYS                                   # 没有 note
    assert rec["result"] == "done" and rec["run_id"] == r.run_id
    assert rec["owner"] == rec["source_repo"] == "hedge-fund-research"
    assert rec["source_sha"] == SHA and rec["registry_commit"] == w.t
    assert rec["html_sha256"] == rec["input_digest"] == hashlib.sha256(body).hexdigest()
    assert rec["gz_sha256"] == hashlib.sha256(g).hexdigest() and rec["bytes"] == len(body)
    assert TS_UTC_RE.match(rec["ts_utc"]) and TS_BJT_RE.match(rec["ts_bjt"])
    assert rec["archive"]["ok"] is True and rec["archive"]["action"] == "written"
    day = rec["archive"]["date"]
    arch = w.sd(MAIN) / "archive"
    assert (arch / f"{day}.html.gz").read_bytes() == g
    side = json.loads((arch / f"{day}.json").read_text())
    assert side == {"run_id": r.run_id, "resolve_id": None, "ts_utc": rec["ts_utc"],
                    "gz_sha256": hashlib.sha256(g).hexdigest()}
    log = json.loads((w.sd(MAIN) / "runs" / f"{r.run_id}.json").read_text())
    assert log["phase"] == "done"
    assert json.loads((w.sd(MAIN) / "runs" / f"{r.run_id}.exit").read_text())["rc"] == 0
    hold = json.loads((Path(w.roots.gmia_lock).parent / "lock.holder").read_text())
    assert hold["run_id"] == r.run_id and hold["pid"] == os.getpid()
    st = w.judge(MAIN)
    assert st.verdict == "ok", st


def test_health_page_record_fields(w):
    r = pub(w, b"<html>health</html>\n", page=HEALTH, wait=lp.WAIT_HEALTH)
    assert r.rc == 0
    rec = w.records(HEALTH)[-1]
    assert rec["page"] == HEALTH and rec["owner"] == rec["source_repo"] == "hedge-fund-research"
    assert w.judge(HEALTH).verdict == "ok"


def test_state_dir_mode_and_layout(w):
    sd = w.sd(MAIN)
    assert sd == Path(w.roots.gmia_state) / MAIN
    for p in [sd] + [sd / s for s in ("runs", "backup", "handover", "archive", "resolve")]:
        assert os.stat(p).st_mode & 0o777 == 0o700


def test_first_run_without_baseline_refuses(tmp_path):
    w = World(tmp_path)
    r = pub(w)
    assert r.rc == 2
    assert w.c_bytes(MAIN)[0] == b"<html>main old</html>\n"


def test_keeps_only_three_backups(w):
    for i in range(5):
        assert pub(w, f"<html>{i}</html>".encode()).rc == 0
    assert len([p for p in (w.sd(MAIN) / "backup").iterdir()]) == 3


def test_republish_same_bytes_is_fine(w):
    assert pub(w, b"same").rc == 0
    assert pub(w, b"same").rc == 0
    assert w.judge(MAIN).verdict == "ok"


# ---------------------------------------------------------------- G-1 锁

def test_lock_timeout_returns_5_and_c_untouched(w):
    lock = Path(w.roots.gmia_lock)
    holder = subprocess.Popen([sys.executable, "-c",
                               "import fcntl,os,sys,time; fd=os.open(sys.argv[1], os.O_RDWR|os.O_CREAT, 0o600); "
                               "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); time.sleep(30)",
                               str(lock)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        t0 = time.monotonic()
        r = pub(w, wait=0.5)
        assert r.rc == 5 and 0.4 < time.monotonic() - t0 < 5
    finally:
        holder.kill()
        holder.wait()
    assert w.c_bytes(MAIN)[0] == b"<html>main old</html>\n"
    assert json.loads((w.sd(MAIN) / "runs" / f"{r.run_id}.exit").read_text())["rc"] == 5


def test_lock_released_within_wait_then_publishes(w):
    lock = Path(w.roots.gmia_lock)
    holder = subprocess.Popen([sys.executable, "-c",
                               "import fcntl,os,sys,time; fd=os.open(sys.argv[1], os.O_RDWR|os.O_CREAT, 0o600); "
                               "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); time.sleep(0.6)",
                               str(lock)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        assert pub(w, wait=10).rc == 0
    finally:
        holder.wait()


# ---------------------------------------------------------------- G-2、L-19 备份、临时件、空间

@pytest.mark.parametrize("fault", ["backup:28", "backup_fsync:5", "c_temps:28", "c_temps:122", "space:5"])
def test_not_written_failures_return_5(w, fault):
    old = w.c_bytes(MAIN)
    r = pub(w, GMIA_LIVE_TEST_FAULT=fault)
    assert r.rc == 5
    assert w.c_bytes(MAIN) == old
    if fault.startswith("backup"):
        assert not list((w.sd(MAIN) / "backup").iterdir())                 # 半成品已删
    assert not [n for n in os.listdir(w.c) if n.startswith(".")]          # 临时件已删
    assert nonterminal(w) == []
    assert w.judge(MAIN).verdict == "ok"
    assert pub(w).rc == 0


def test_inode_or_space_shortage_returns_5(w, monkeypatch):
    import collections
    VFS = collections.namedtuple("VFS", "f_bavail f_frsize f_favail")
    monkeypatch.setattr(lp.os, "statvfs", lambda p: VFS(10 ** 9, 4096, 10))
    assert pub(w).rc == 5
    monkeypatch.setattr(lp.os, "statvfs", lambda p: VFS(10, 4096, 10 ** 6))
    assert pub(w).rc == 5
    assert w.c_bytes(MAIN)[0] == b"<html>main old</html>\n"


# ---------------------------------------------------------------- G-3 换入顺序

def test_gz_replaced_before_body(w, monkeypatch):
    seen = []
    real = os.replace

    def spy(src, dst, *a, **k):
        seen.append(os.path.basename(dst))
        return real(src, dst, *a, **k)
    monkeypatch.setattr(lp.os, "replace", spy)
    assert pub(w).rc == 0
    c_targets = [n for n in seen if n in (MAIN, MAIN + ".gz")]
    assert c_targets == [MAIN + ".gz", MAIN]


# ---------------------------------------------------------------- G-4 读回不符、同次恢复

@pytest.mark.parametrize("fault", ["gz_replace:5", "after_gz_replace:5", "html_replace:5", "readback:5"])
def test_swap_or_readback_failure_restores_same_run_and_returns_6(w, fault):
    old = w.c_bytes(MAIN)
    r = pub(w, GMIA_LIVE_TEST_FAULT=fault)
    assert r.rc == 6
    assert w.c_bytes(MAIN) == old                                         # 已同次恢复
    log = json.loads((w.sd(MAIN) / "runs" / f"{r.run_id}.json").read_text())
    assert log["phase"] == "restored_same_run"
    assert (w.sd(MAIN) / "STOP").exists()
    assert w.judge(MAIN).verdict == "pending"
    assert pub(w).rc == 6                                                 # 下次仍停发


def test_same_run_restore_back_to_absent(tmp_path):
    w = World(tmp_path, c_body={MAIN: None})
    assert base(w, allow_absent=True).rc == 0
    assert w.records(MAIN)[-1]["result"] == "absent"
    r = pub(w, GMIA_LIVE_TEST_FAULT="readback:5")
    assert r.rc == 6
    assert w.c_bytes(MAIN) == (None, None)


def test_restore_failure_still_6_and_logged(w):
    r = pub(w, GMIA_LIVE_TEST_FAULT="readback:5,restore:5")
    assert r.rc == 6
    log = json.loads((w.sd(MAIN) / "runs" / f"{r.run_id}.json").read_text())
    assert log["phase"] == "restore_failed"


# ---------------------------------------------------------------- G-5 STOP、未处置、票

def test_stop_blocks_with_6(w):
    (w.sd(MAIN) / "STOP").write_text("x\n")
    assert pub(w).rc == 6


def test_unresolved_run_blocks_with_6(w):
    assert pub(w, GMIA_LIVE_TEST_FAULT="record_append:5").rc == 7
    assert pub(w).rc == 6


def test_unfinished_resolve_blocks_with_6(w):
    (w.sd(MAIN) / "resolve" / "R20261203T000000Z-1-aaaaaa.json").write_text(json.dumps({"phase": "acted"}))
    assert pub(w).rc == 6


def test_ticket_blocks_with_2(w):
    w.write_ticket("drained")
    old = w.c_bytes(MAIN)
    assert pub(w).rc == 2
    assert w.c_bytes(MAIN) == old


def test_legacy_registry_blocks_with_2(w):
    w.set_registry("legacy")
    assert pub(w).rc == 2


def test_c_changed_outside_returns_6_and_stop_persists(w):
    w.put_c(MAIN, b"<html>written by old code</html>\n")
    r = pub(w)
    assert r.rc == 6 and (w.sd(MAIN) / "STOP").exists()
    assert w.c_bytes(MAIN)[0] == b"<html>written by old code</html>\n"
    assert pub(w).rc == 6


def test_c_mismatch_when_stop_cannot_be_written_still_6_next_time(w):
    w.put_c(MAIN, b"<html>drift</html>\n")
    assert pub(w, GMIA_LIVE_TEST_FAULT="stop_write:28").rc == 6
    assert not (w.sd(MAIN) / "STOP").exists()
    assert pub(w).rc == 6                                    # 不符本身留在 C 上，下次再发现


def test_same_bytes_written_back_by_old_code_is_harmless(w):
    assert pub(w, b"<html>v1</html>").rc == 0
    w.put_c(MAIN, b"<html>v1</html>")                       # 旧代码写回同样字节（同一 mtime=0 gzip）
    assert pub(w, b"<html>v2</html>").rc == 0


# ---------------------------------------------------------------- G-6 记录

def test_record_write_failure_returns_7_page_is_new(w):
    r = pub(w, b"<html>NEW7</html>", GMIA_LIVE_TEST_FAULT="record_append:5")
    assert r.rc == 7
    assert w.c_bytes(MAIN)[0] == b"<html>NEW7</html>"
    log = json.loads((w.sd(MAIN) / "runs" / f"{r.run_id}.json").read_text())
    assert log["phase"] == "record_failed"


def test_record_fsync_failure_returns_7_and_no_auto_close(w):
    """L-20：记录写进去了但 fsync 报错 → 7；日志 record_failed，下次不自动结案 → 6。"""
    r = pub(w, GMIA_LIVE_TEST_FAULT="record_fsync:5")
    assert r.rc == 7
    assert any(x.get("run_id") == r.run_id for x in w.records(MAIN))
    assert pub(w).rc == 6


def test_record_ok_failure_returns_7(w):
    r = pub(w, GMIA_LIVE_TEST_FAULT="record_ok:5")
    assert r.rc == 7
    assert pub(w).rc == 6


def test_done_phase_failure_returns_0_with_warn_then_auto_closes(w, capsys):
    r = pub(w, GMIA_LIVE_TEST_FAULT="done_phase:5")
    assert r.rc == 0 and r.warn and "日志待结案" in r.warn[0]
    assert "WARN: 已发布，日志待结案" in capsys.readouterr().err
    assert w.judge(MAIN).verdict == "pending"
    r2 = pub(w, b"<html>after</html>")
    assert r2.rc == 0
    log = json.loads((w.sd(MAIN) / "runs" / f"{r.run_id}.json").read_text())
    assert log["phase"] == "done"


def test_auto_close_refetch_fsync_failure_is_6(w):
    """L-34：自动结案前重新 fsync 失败 → 不结案 → 6。"""
    assert pub(w, GMIA_LIVE_TEST_FAULT="done_phase:5").rc == 0
    assert pub(w, GMIA_LIVE_TEST_FAULT="autoclose_fsync:5").rc == 6


# ---------------------------------------------------------------- 第 9 步分界

def test_intent_write_failure_is_5_and_clean(w):
    r = pub(w, GMIA_LIVE_TEST_FAULT="intent_write:28")
    assert r.rc == 5
    assert not [n for n in os.listdir(w.sd(MAIN) / "runs") if n.startswith(".")]
    assert not [n for n in os.listdir(w.c) if n.startswith(".")]
    assert pub(w).rc == 0


def test_rename_error_but_absent_and_c_same_is_5(w):
    r = pub(w, GMIA_LIVE_TEST_FAULT="intent_rename:5")
    assert r.rc == 5
    assert not [n for n in os.listdir(w.c) if n.startswith(".")]
    assert nonterminal(w) == []
    assert pub(w).rc == 0


def test_error_after_rename_is_6(w):
    r = pub(w, GMIA_LIVE_TEST_FAULT="after_intent_rename:5")
    assert r.rc == 6
    assert (w.sd(MAIN) / "runs" / f"{r.run_id}.json").exists()
    assert pub(w).rc == 6


def test_rename_error_and_lstat_failure_is_6(w):
    r = pub(w, GMIA_LIVE_TEST_FAULT="intent_rename:5,intent_lstat:5")
    assert r.rc == 6


def test_uncaught_exception_maps_by_boundary(w, monkeypatch):
    real = lp.make_backup

    def boom(*a, **k):
        raise ValueError("unexpected before boundary")
    monkeypatch.setattr(lp, "make_backup", boom)
    assert pub(w).rc == 5
    monkeypatch.setattr(lp, "make_backup", real)

    def boom2(*a, **k):
        raise ValueError("unexpected after boundary")
    monkeypatch.setattr(lp, "restore_same_run", boom2)
    # 换入阶段抛 ValueError 被同次恢复分支接住；恢复本身再抛 ValueError → 未捕获 → 分界后 → 6
    assert pub(w, GMIA_LIVE_TEST_FAULT="readback:5").rc == 6


# ---------------------------------------------------------------- L-21 残行

def test_record_tail_partial_line_is_6(w):
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write(b'{"v":1,"partial')
    assert pub(w).rc == 6
    assert w.judge(MAIN).verdict == "bad_record"


def test_last_record_not_qualified_is_6_with_stop(w):
    with open(w.sd(MAIN) / "records.jsonl", "ab") as f:
        f.write(b'["not","an","object"]\n')
    assert pub(w).rc == 6
    assert (w.sd(MAIN) / "STOP").exists()


# ---------------------------------------------------------------- P1c 补丁 1、4：source_sha 与 note

def test_source_identity_unavailable_when_git_fails(tmp_path):
    class R:
        def __init__(self, rc, out=b""):
            self.returncode, self.stdout = rc, out
    assert lp.source_identity(tmp_path, runner=lambda argv: R(128)) == (None, "source sha unavailable")
    assert lp.source_identity(tmp_path, runner=lambda argv: R(0, b"nothex\n")) == (None, "source sha unavailable")


def test_source_identity_dirty_note(tmp_path):
    class R:
        def __init__(self, rc, out=b""):
            self.returncode, self.stdout = rc, out

    def run(argv):
        if "rev-parse" in argv:
            return R(0, (SHA + "\n").encode())
        return R(0, b" M publish.py\0 M config/sources.json\0?? other.txt\0")
    assert lp.source_identity(tmp_path, runner=run) == (SHA, "source dirty: config/sources.json,publish.py")


def test_source_identity_on_real_repo(tmp_path):
    from live_fx import Repo
    r = Repo(tmp_path / "g")
    head = r.commit({"publish.py": b"x\n", "config/sources.json": b"{}\n"}, "init")
    assert lp.source_identity(r.path) == (head, None)
    (r.path / "publish.py").write_text("changed\n")
    assert lp.source_identity(r.path) == (head, "source dirty: publish.py")


def test_publish_with_unavailable_sha_records_null_and_note(w):
    r = pub(w, sha=None, note="source sha unavailable")
    assert r.rc == 0
    rec = w.records(MAIN)[-1]
    assert rec["source_sha"] is None and rec["note"] == "source sha unavailable"
    assert set(rec) == lp.RECORD_KEYS | {"note"}
    assert w.judge(MAIN).verdict == "ok"


@pytest.mark.parametrize("note", ["source dirty: /home/ubuntu/hedge-fund-research/publish.py",
                                  "source dirty: publish.py,config/sources.json", "free text",
                                  "source dirty: run_pipeline.sh", "", "source dirty: "])
def test_note_outside_allowed_set_refuses(w, note):
    with pytest.raises(ValueError):
        lp.check_note(note)
    assert pub(w, note=note).rc == 2


def test_note_combined_allowed():
    lp.check_note("source dirty: config/sources.json,publish.py; source sha unavailable")


# ---------------------------------------------------------------- G-12 与共用向量（P1c 补丁 3、6）

def test_shared_vector_file_is_pinned():
    data = (VEC / "live-records-v1.jsonl").read_bytes()
    assert hashlib.sha256(data).hexdigest() == "5de0d7a07e59da107eeb67ae56e6077b02edb274a11b350c6ee75116e74ac17e"


def _vectors() -> list[dict]:
    return [json.loads(x) for x in (VEC / "live-records-v1.jsonl").read_text().splitlines() if x.strip()]


def _types(d: dict) -> dict:
    skip = {"archive", "tool_release"}
    return {k: (type(v).__name__ if v is not None else "null") for k, v in d.items() if k not in skip}


def _check_formats(rec: dict) -> None:
    assert TS_UTC_RE.match(rec["ts_utc"]) and TS_BJT_RE.match(rec["ts_bjt"])
    if rec["run_id"] is not None:
        assert lp.RUN_RE.fullmatch(rec["run_id"])
    if rec["resolve_id"] is not None:
        assert rec["resolve_id"][0] == "R" and lp.RUN_RE.fullmatch(rec["resolve_id"][1:])


def test_records_match_shared_vectors_shape(w):
    v = _vectors()
    for x in v:
        _check_formats(x)
    # 第 3 行：baseline（fixture 里两页已做）
    b = w.records(MAIN)[-1]
    assert b["result"] == "baseline"
    assert set(b) == set(v[2]) and _types(b) == _types(v[2])
    # 第 1 行：done + source dirty
    assert pub(w, note="source dirty: publish.py").rc == 0
    d1 = w.records(MAIN)[-1]
    assert set(d1) == set(v[0]) and _types(d1) == _types(v[0]) and d1["note"] == v[0]["note"]
    _check_formats(d1)
    # 第 2 行：健康页 done + source sha unavailable
    assert pub(w, page=HEALTH, sha=None, note="source sha unavailable").rc == 0
    d2 = w.records(HEALTH)[-1]
    assert set(d2) == set(v[1]) and _types(d2) == _types(v[1]) and d2["note"] == v[1]["note"]
    _check_formats(d2)
    # 第 4 行：accepted 处置（C 被外部改成成对的新内容 → --mismatch accept）
    w.put_c(MAIN, b"<html>accepted</html>")
    assert pub(w).rc == 6
    r = lp.resolve_page(MAIN, run_arg=None, mismatch=True, action="accept", backup_id=None, ticket_id=None,
                        consent="test", wait_s=5, env=w.env)
    assert r.rc == 0
    a = w.records(MAIN)[-1]
    assert a["result"] == "accepted" and set(a) == set(v[3])
    vt = _types(v[3])
    vt["run_id"] = "null"
    assert _types(a) == vt
    _check_formats(a)


def test_archive_names_and_sidecar_match_livepub_vectors(w, tmp_path):
    names = json.loads((VEC / "archive_names.json").read_text())["cases"]
    for c in names:
        assert w.L.arch.bjt_date(w.L.fs.parse_iso(c["ts_utc"])) == c["date"]
    for c in json.loads((VEC / "sidecar.json").read_text())["cases"]:
        sd = tmp_path / f"sd-{c['ts_utc'][11:13]}"
        (sd / "archive").mkdir(parents=True)
        res = w.L.arch.archive_page(sd, run_id=c["run_id"], resolve_id=c["resolve_id"],
                                    ts_utc=w.L.fs.parse_iso(c["ts_utc"]), gz_bytes=c["gz_text"].encode())
        assert res["ok"]
        side = (sd / "archive" / f"{res['date']}.json").read_bytes()
        assert json.loads(side) == c["expect"]
        assert side == w.L.fs.dumps(c["expect"])
    shapes = json.loads((VEC / "record_lines.json").read_text())["cases"]
    assert pub(w).rc == 0
    got = w.records(MAIN)[-1]["archive"]
    assert set(got) - {"prune"} == set(shapes[0]["archive"])


def test_archive_retention_30_dates(w):
    ad = w.sd(MAIN) / "archive"
    today = datetime.now(timezone.utc).astimezone(lp.BJT).date()
    for k in (0, 29, 30, 45):
        d = (today - timedelta(days=k)).isoformat()
        (ad / f"{d}.html.gz").write_bytes(b"x")
        (ad / f"{d}.json").write_text("{}")
    os.unlink(ad / f"{today.isoformat()}.html.gz")
    os.unlink(ad / f"{today.isoformat()}.json")
    assert pub(w).rc == 0
    left = sorted(p.name[:10] for p in ad.iterdir() if p.name.endswith(".html.gz"))
    assert left == sorted({(today - timedelta(days=29)).isoformat(), today.isoformat()})


# ---------------------------------------------------------------- 与 livestate/tickets 的读取兼容

def test_livestate_and_tickets_read_gmia_state(w):
    import importlib
    tickets = importlib.import_module("tickets")
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    t = {"pages": [MAIN, HEALTH], "stage_at": {"registry_landed": since}}
    got = tickets._baselines_from_records(t, tickets.Probes(w.roots))
    assert got[MAIN]["html_sha256"] == w.records(MAIN)[-1]["html_sha256"]
    assert w.judge(MAIN).verdict == "ok"
    st = w.L.ls.judge_page_held(MAIN, w.roots, w.c, datetime.now(timezone.utc), handed_over=True)
    assert st.verdict == "ok"
    assert pub(w, note="source dirty: publish.py").rc == 0             # 带 note 的 done 记录
    assert w.judge(MAIN).verdict == "ok"
    assert tickets.unfinished_runs(w.roots, MAIN) == [] and tickets.unfinished_rids(w.roots, MAIN) == []
    w.put_c(MAIN, b"drift")
    assert w.judge(MAIN).verdict == "mismatch"


def test_livestate_sees_in_flight_while_gmia_lock_held(w):
    """P-10：持 GMIA 锁写入时，采样 → in_flight。"""
    r = subprocess.Popen([sys.executable, "-c",
                          "import sys; sys.path.insert(0, %r); import live_publish as lp; "
                          "r = lp.publish_page(%r, b'x', wait_s=5, source_sha=None, note=None); sys.exit(r.rc)"
                          % (str(REPO), MAIN)],
                         env={**w.env, "GMIA_LIVE_TEST_PAUSE_AT": "after_lock:2"})
    try:
        deadline = time.monotonic() + 10
        seen = None
        while time.monotonic() < deadline:
            seen = w.judge(MAIN).verdict
            if seen == "in_flight":
                break
            time.sleep(0.05)
        assert seen == "in_flight"
    finally:
        assert r.wait(timeout=30) == 0


def test_record_keys_equal_livepub(w):
    assert lp.RECORD_KEYS == w.L.lp.RECORD_KEYS
