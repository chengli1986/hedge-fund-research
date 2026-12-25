#!/usr/bin/env python3
"""livepub 安装脚本（P1b T8；设计 §2.1、§7 P1b 行）：把审定的提交 S 装成只读的 releases/S，并写回执。

用法：
  install.py --sha <40 位提交号> --k <仓库路径> [--root ~/.local/lib/livepub]
  install.py --write-manifest        # 按本检出的工作树重生成 tools/livepub/MANIFEST.sha256

步骤：核对 S 是 K 里的完整提交 → git archive 导出到 <root>/releases/ 下的临时目录 → 导出结果与 MANIFEST
一致、且每个文件的 sha256 等于 K 里 `git show S:<path>` → rename 成 releases/S（fsync 父目录）→ chmod -R a-w →
写回执 receipts/S.json（0444，原子）→ 用装好的副本自己的 self_check 自检，通过才打印 `INSTALLED <路径>`。
已存在 releases/S 或 receipts/S.json 一律拒绝，没有覆盖选项。失败时原样留着并说明，本脚本从不删除任何东西。

卸载（回退，需当次同意；本脚本不提供）：
  chmod -R u+w <root>/releases/<S> && rm -rf <root>/releases/<S> && rm <root>/receipts/<S>.json
  （安装中途失败留下的 <root>/releases/.tmp-* 目录同理，可直接 rm -rf。）

退出码：0 成功；2 拒绝或自检失败。pytest 下拒绝使用默认根。
"""
from __future__ import annotations

import argparse
import io
import os
import pwd
import re
import subprocess
import sys
import tarfile
from pathlib import Path

sys.dont_write_bytecode = True
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import fsutil  # noqa: E402

MANIFEST_REL = "tools/livepub/MANIFEST.sha256"
ASTATUS_FILES = ("tools/a-status/a_status/__init__.py", "tools/a-status/a_status/gitro.py")
SHA_RE = re.compile(r"[0-9a-f]{40}")
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"}


class Refuse(Exception):
    """拒绝安装（退出码 2）。"""


# ---------------------------------------------------------------- 清单（业务文件）

def manifest_paths(repo: Path) -> list[str]:
    """清单收录的业务文件：tools/livepub/*.py（不含 test_*）＋ a_status 的 __init__/gitro；不含清单自身。"""
    repo = Path(repo)
    out = [f"tools/livepub/{p.name}" for p in (repo / "tools" / "livepub").glob("*.py")
           if p.is_file() and not p.name.startswith("test_")]
    out += list(ASTATUS_FILES)
    return sorted(out)


def build_manifest(repo: Path) -> bytes:
    lines = [f"{fsutil.sha256_bytes((Path(repo) / rel).read_bytes())}  {rel}\n" for rel in manifest_paths(repo)]
    return "".join(lines).encode("ascii")


def parse_manifest(data: bytes) -> dict[str, str]:
    out: dict[str, str] = {}
    for ln in data.decode("ascii").splitlines():
        h, sep, rel = ln.partition("  ")
        if not sep or not re.fullmatch(r"[0-9a-f]{64}", h) or not rel or rel in out:
            raise Refuse(f"MANIFEST 行不合格：{ln!r}")
        out[rel] = h
    if not out:
        raise Refuse("MANIFEST 为空")
    return out


# ---------------------------------------------------------------- git

def _git(k: Path, *args: str) -> bytes:
    r = subprocess.run(["git", "-C", str(k), *args], capture_output=True, env={**os.environ, **GIT_ENV})
    if r.returncode != 0:
        raise Refuse(f"git {' '.join(args[:2])} 失败：{r.stderr.decode(errors='replace').strip()[:200]}")
    return r.stdout


def _check_commit(k: Path, sha: str) -> None:
    if not SHA_RE.fullmatch(sha):
        raise Refuse("--sha 必须是 40 位小写十六进制的完整提交号")
    out = _git(k, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}").decode().strip()
    if out != sha:
        raise Refuse(f"{sha} 不是 {k} 里的完整提交")


def _export(k: Path, sha: str, dest: Path) -> list[str]:
    """git archive → dest（只允许普通文件与目录，路径不得越界）；返回导出的文件相对路径。"""
    data = _git(k, "archive", "--format=tar", sha, "--", "tools/livepub", *ASTATUS_FILES)
    files: list[str] = []
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        for m in tf.getmembers():
            parts = Path(m.name).parts
            if m.name.startswith("/") or ".." in parts:
                raise Refuse(f"导出含越界路径 {m.name}")
            if m.isdir():
                (dest / m.name).mkdir(parents=True, exist_ok=True)
            elif m.isreg():
                if "__pycache__" in parts:
                    raise Refuse(f"S 里跟踪了 {m.name}")
                p = dest / m.name
                p.parent.mkdir(parents=True, exist_ok=True)
                f = tf.extractfile(m)
                assert f is not None
                p.write_bytes(f.read())
                os.chmod(p, 0o755 if m.mode & 0o111 else 0o644)
                files.append(m.name)
            else:
                raise Refuse(f"导出含非普通文件 {m.name}")
    for dp, dns, _fns in os.walk(dest):
        for n in dns:
            os.chmod(Path(dp) / n, 0o755)
    return sorted(files)


def _verify_export(k: Path, sha: str, dest: Path, files: list[str]) -> dict[str, str]:
    """导出的文件集合 == MANIFEST 条目＋MANIFEST；每个 sha256 == K 里 `git show S:<path>`。返回回执的 files。"""
    mf = dest / MANIFEST_REL
    if not mf.is_file():
        raise Refuse(f"S 里没有 {MANIFEST_REL}")
    man = parse_manifest(mf.read_bytes())
    want = sorted([*man, MANIFEST_REL])
    if files != want:
        extra, miss = sorted(set(files) - set(want)), sorted(set(want) - set(files))
        raise Refuse(f"导出文件集合与 MANIFEST 不符（多 {extra[:3]} 少 {miss[:3]}）")
    out: dict[str, str] = {}
    for rel in files:
        got = fsutil.sha256_file(dest / rel)
        ref = fsutil.sha256_bytes(_git(k, "cat-file", "blob", f"{sha}:{rel}"))
        if got != ref:
            raise Refuse(f"{rel} 导出摘要与 git 里的不符")
        if rel != MANIFEST_REL and man[rel] != ref:
            raise Refuse(f"{rel} 摘要与 MANIFEST 不符")
        out[rel] = ref
    return out


# ---------------------------------------------------------------- 安装

def _lock_tree(d: Path) -> None:
    for dp, dns, fns in os.walk(d, topdown=False):
        for n in [*fns, *dns]:
            p = Path(dp) / n
            os.chmod(p, os.stat(p).st_mode & ~0o222)
    os.chmod(d, os.stat(d).st_mode & ~0o222)


def _default_roots() -> set[Path]:
    homes = {Path(os.path.expanduser("~")), Path(pwd.getpwuid(os.getuid()).pw_dir)}
    return {(h / ".local" / "lib" / "livepub").resolve() for h in homes}


def _selfcheck_installed(rel: Path, receipts: Path) -> tuple[bool, str]:
    code = ("import sys\nfrom pathlib import Path\nd = Path(sys.argv[1])\n"
            "sys.path.insert(0, str(d / 'tools' / 'livepub'))\nimport livepub\n"
            "livepub.self_check(d, Path(sys.argv[2]))\nprint('SELFCHECK OK')\n")
    r = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(rel), str(receipts)],
                       capture_output=True, text=True)
    return r.returncode == 0 and "SELFCHECK OK" in r.stdout, (r.stdout + r.stderr).strip()


def install(sha: str, k: Path, root: Path) -> Path:
    k, root = Path(k).resolve(), Path(root)
    if "PYTEST_CURRENT_TEST" in os.environ and root.resolve() in _default_roots():
        raise Refuse("pytest 下拒绝使用默认根 ~/.local/lib/livepub")
    _check_commit(k, sha)
    releases, receipts = root / "releases", root / "receipts"
    rel, rcp = releases / sha, receipts / f"{sha}.json"
    if os.path.lexists(rel) or os.path.lexists(rcp):
        raise Refuse(f"{rel} 或 {rcp} 已存在；本脚本没有覆盖选项")
    releases.mkdir(parents=True, exist_ok=True)
    receipts.mkdir(parents=True, exist_ok=True)
    tmp = releases / f".tmp-{sha}-{os.getpid()}"
    tmp.mkdir(mode=0o755)
    files = _export(k, sha, tmp)
    rec_files = _verify_export(k, sha, tmp, files)
    os.rename(tmp, rel)
    fsutil.fsync_dir(releases)
    _lock_tree(rel)
    receipt = {"sha": sha, "files": rec_files, "installed_utc": fsutil.iso(fsutil.utc_now()), "k": str(k)}
    fsutil.atomic_write(rcp, fsutil.dumps(receipt), 0o444)
    ok, msg = _selfcheck_installed(rel, receipts)
    if not ok:
        raise Refuse(f"装好后自检未通过（{rel} 与 {rcp} 原样保留，删除须当次同意）：{msg[-400:]}")
    return rel


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sha")
    ap.add_argument("--k")
    ap.add_argument("--root", default=str(Path(os.path.expanduser("~")) / ".local" / "lib" / "livepub"))
    ap.add_argument("--write-manifest", action="store_true")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return 0 if e.code == 0 else 2
    try:
        if a.write_manifest:
            repo = _HERE.parents[1]
            fsutil.atomic_write(repo / MANIFEST_REL, build_manifest(repo), 0o644)
            print(f"WROTE {repo / MANIFEST_REL}")
            return 0
        if not a.sha or not a.k:
            raise Refuse("需要 --sha 与 --k")
        print(f"INSTALLED {install(a.sha, Path(a.k), Path(a.root))}")
        return 0
    except Refuse as e:
        print(f"REFUSE: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001
        print(f"UNEXPECTED: {type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
