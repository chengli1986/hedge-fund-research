"""GMIA 实时页测试夹具（P2a）：测试根下的夹具 A（git init＋提交生成）、C、GMIA 状态目录、交接票。

根一律由 livestate.roots_from_env({"PUBLISH_SH_TEST_ROOT": <根>}) 推出，与 livepub 测试模式、GMIA 新代码同一套。
本模块不是测试文件；各测试 `from live_fx import World`。
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import live_gate  # noqa: E402

MAIN = live_gate.MAIN_PAGE
HEALTH = live_gate.HEALTH_PAGE
LIVE_PAGES = ("hedge-fund-research.html", "hedge-fund-research-health.html", "tdrpm.html", "hirpm.html")
OWNERS = {MAIN: "hedge-fund-research", HEALTH: "hedge-fund-research", "tdrpm.html": "tdrpm", "hirpm.html": "hirpm"}
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}


def loaded(env: dict):
    """测试模式下加载 vendored 读端（与被测代码同一个模块实例）。"""
    return live_gate.load(live_gate.mode_from_env(env))


def blob_sha1(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def site_paths() -> bytes:
    pages = {"index.html": "docs-site", **OWNERS}
    return json.dumps({"pages": pages, "co_writers": {}, "sensitive_prefixes": [], "forbidden": []},
                      indent=1).encode()


def entry(page: str, mode: str = "legacy", blob: str | None = None) -> dict:
    state = {"legacy": "not_handed_over", "kept": "handed_over_kept", "removed": "removed"}[mode]
    return {"owner": OWNERS[page], "write_mode": "legacy" if mode == "legacy" else "direct_c", "state": state,
            "frozen_blob": blob if mode == "kept" else None}


def registry_bytes(over: dict | None = None) -> bytes:
    pages = {p: entry(p) for p in LIVE_PAGES}
    pages.update(over or {})
    return (json.dumps({"version": 1, "pages": pages}, indent=1) + "\n").encode()


class Repo:
    def __init__(self, path: Path, init: bool = True):
        self.path = Path(path)
        if init:
            self.path.mkdir(parents=True, exist_ok=True)
            self.git("init", "-q", "-b", "main")

    def git(self, *args: str, check: bool = True) -> str:
        r = subprocess.run(["git", "-C", str(self.path), *args], capture_output=True,
                           env={**os.environ, **GIT_ENV})
        if check and r.returncode != 0:
            raise RuntimeError(f"git {args} failed: {r.stderr.decode()}")
        return r.stdout.decode().strip()

    def commit(self, files: dict, msg: str = "c") -> str:
        for rel, data in files.items():
            p = self.path / rel
            if data is None:
                if p.exists():
                    p.unlink()
                self.git("rm", "-q", "--cached", "--ignore-unmatch", rel)
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
            self.git("add", rel)
        self.git("commit", "-q", "--allow-empty", "-m", msg)
        return self.git("rev-parse", "HEAD")


class World:
    """一个 GMIA 测试根：夹具 A（site-paths＋登记＋4 页）、C（两页旧字节）、可选 direct_c 登记与底稿。"""

    def __init__(self, tmp: Path, *, registry: str = "kept", c_body: dict | None = None, extra: dict | None = None):
        self.tr = Path(os.path.realpath(tmp)) / "tr"
        self.tr.mkdir(parents=True, exist_ok=True)
        self.env = {**_clean_env(), "PUBLISH_SH_TEST_ROOT": str(self.tr),
                    "GMIA_LIVE_TEST_LIVESTATE_DIR": str(live_gate.VENDORED_LIVEPUB_DIR)}
        self.L = loaded(self.env)
        self.roots = self.L.roots
        self.c = Path(self.roots.deploy)
        self.c.mkdir(parents=True, exist_ok=True)
        (self.tr / "state").mkdir(exist_ok=True)
        self.a = Repo(self.roots.registry_repo)
        self.files = {"metadata/site-paths.json": site_paths(), "metadata/live-pages.json": registry_bytes()}
        for p in LIVE_PAGES:
            self.files["pages/" + p] = f"<html>{p} frozen</html>\n".encode()
        self.files.update(extra or {})                     # r4：例如真实发布守卫 scripts/verify-pages.sh
        self.h = self.a.commit(self.files, "H legacy")
        self.t = None
        if registry == "kept":
            self.set_registry("kept")
        for p, b in (c_body or {MAIN: b"<html>main old</html>\n", HEALTH: b"<html>health old</html>\n"}).items():
            self.put_c(p, b)

    # ---- 登记
    def set_registry(self, mode: str, pages=(MAIN, HEALTH)) -> str:
        over = {p: entry(p, mode, blob_sha1(self.files["pages/" + p])) for p in pages}
        self.t = self.a.commit({"metadata/live-pages.json": registry_bytes(over)}, f"registry {mode}")
        return self.t

    # ---- C
    def put_c(self, page: str, body: bytes | None, gz: bytes | None = ...) -> None:
        for name, data in ((page, body), (page + ".gz", gzip.compress(body, mtime=0) if gz is ... and body
                                          is not None else (None if gz is ... else gz))):
            p = self.c / name
            if data is None:
                if os.path.lexists(p):
                    p.unlink()
            else:
                p.write_bytes(data)
                os.chmod(p, 0o664)

    def c_bytes(self, page: str) -> tuple[bytes | None, bytes | None]:
        out = []
        for name in (page, page + ".gz"):
            p = self.c / name
            out.append(p.read_bytes() if p.exists() else None)
        return out[0], out[1]

    # ---- 状态目录
    def sd(self, page: str) -> Path:
        return self.L.ls.state_dir_for(page, self.roots)

    def records(self, page: str) -> list[dict]:
        p = self.sd(page) / "records.jsonl"
        if not p.exists():
            return []
        return [json.loads(x) for x in p.read_bytes().splitlines() if x.strip()]

    def judge(self, page: str):
        return self.L.ls.sample_page(page, self.roots, self.c, datetime.now(timezone.utc), handed_over=True)

    # ---- 票
    def write_ticket(self, stage: str = "open", kind: str = "handover", pages=(MAIN, HEALTH), tid: str | None = None,
                     **extra) -> str:
        d = Path(self.roots.live_state) / "handover-tickets"
        d.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc) - timedelta(seconds=1)
        tid = tid or f"{kind}-{now.strftime('%Y%m%dT%H%M%SZ')}-{os.urandom(3).hex()}"
        t = {"v": 1, "tid": tid, "kind": kind, "pages": list(pages), "h": self.h, "t": self.t or self.h,
             "deploy_sha": None, "ops": [], "stage": stage, "stage_since": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
        t.update(extra)
        (d / f"{tid}.json").write_text(json.dumps(t))
        return tid


def _clean_env() -> dict:
    """子进程用的环境：去掉会影响模式判定的变量，再由调用方补上测试根。"""
    drop = ("PUBLISH_SH_TEST_ROOT", "GMIA_LIVE_TEST_", "LIVEPAGES_", "HEDGE_FUND_RESEARCH_", "GMIA_PUBLISH_STATE_ROOT")
    return {k: v for k, v in os.environ.items() if not k.startswith(drop)}
