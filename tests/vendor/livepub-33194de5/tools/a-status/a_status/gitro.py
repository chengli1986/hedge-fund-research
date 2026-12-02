"""只读 git 封装（设计 V0.3 §1-2「性质」+ Codex r3 MEDIUM 1-2）。

- 每条命令都是 `git --no-optional-locks <OVERRIDES> -C <仓> <子命令> …`，子命令限定在白名单内；
  白名单里没有 fetch / pull / checkout / restore / stash / clean / add / commit / update-ref 等任何会写的子命令；
  `config` 只允许 `--get` / `--get-regexp` 读取（见 _CONFIG_READ_FLAGS）。
- OVERRIDES（Codex r1 第 2 条）：core.fsmonitor=false（不启动 fsmonitor 钩子/守护进程）、core.hooksPath=/dev/null
  （即便将来有子命令触发钩子也找不到）、gc.auto=0 与 maintenance.auto=false（不触发自动维护）。
  clean/process 过滤器无法用 -c 可靠关掉 → 由 filters.py 先检测，适用时不做任何检查工作区内容的 git 调用。
- 除唯一一次 `ls-remote origin refs/heads/main` 外，每条命令都带 LOCAL_ONLY_GIT_ENV：
  partial clone 缺对象时 git 会向 promisor 远端按需取回（lazy fetch），`--no-optional-locks` 挡不住；
  GIT_NO_LAZY_FETCH=1 + GIT_ALLOW_PROTOCOL=none 让它直接失败（与 tools/drift-watch/drift_watch/config.py
  的 LOCAL_ONLY_GIT_ENV 同值，tests/a_status/test_env.py 钉住两边一致；本模块不 import drift-watch）。
- 另带 GIT_CEILING_DIRECTORIES=<仓 realpath 的父目录>：给的目录本身不是仓时不向上找到外层的仓。
- ls-remote 每个实例最多一次，第二次直接抛错（报告只允许一次远端访问）。
- 子进程环境最小化：只传 HOME/PATH/LANG 等基本变量 + 上面的 git 变量（不把 API key 之类带进子进程）。
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

LOCAL_ONLY_GIT_ENV = {
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_ALLOW_PROTOCOL": "none",
}
COMMON_GIT_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_SSH_COMMAND": ("ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o UpdateHostKeys=no "
                        "-o ControlMaster=no -o ControlPath=none"),
}
BASE_ENV_KEYS = ("HOME", "PATH", "LANG", "LC_ALL", "USER", "LOGNAME", "TZ")

# 只读子命令白名单。ls-remote 不在这里：只能经 ls_remote_main() 调一次。
ALLOWED = frozenset({
    "rev-parse", "symbolic-ref", "status", "cat-file", "ls-tree", "rev-list",
    "merge-base", "diff-tree", "diff", "log", "ls-files", "config", "var",
})
_VAR_NAMES = frozenset({"GIT_ATTR_GLOBAL", "GIT_ATTR_SYSTEM"})
_CONFIG_READ_FLAGS = frozenset({"--get", "--get-regexp", "-z", "--null", "--path", "--show-origin"})
# core.attributesFile=/dev/null + 环境 GIT_ATTR_NOSYSTEM=1 + 不传 XDG_CONFIG_HOME（Codex r2 第 1 条）：
# 全局/系统 attributes 一律不生效，过滤器预检只需看仓内 .gitattributes（工作区与索引）和 info/attributes，
# 不必去「预测」git 会从哪里读全局属性文件（相对路径、XDG 都会让预测与实际不一致）。
OVERRIDES = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
             "-c", "core.attributesFile=/dev/null",
             "-c", "gc.auto=0", "-c", "maintenance.auto=false")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def split_git_lines(out: bytes) -> list[bytes]:
    """命令输出切行（r5 R5-1，写端 switch_a.split_git_lines 同一规则，tests 钉住）：只去掉最后一个换行终止符，
    不 strip、不解码——末尾空格是本地路径的一部分，比较一律按原始字节。空输出＝无条目。"""
    if not out:
        return []
    if out.endswith(b"\n"):
        out = out[:-1]
    return out.split(b"\n")


@dataclass(frozen=True)
class GitResult:
    rc: int
    out: bytes
    err: bytes = b""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.rc == 0 and not self.timed_out

    def text(self) -> str:
        return self.out.decode("utf-8", "replace")


@dataclass
class CallRecord:
    argv: list[str]
    env: dict[str, str]


@dataclass
class GitRO:
    repo: Path
    timeout: float = 60.0
    calls: list[CallRecord] = field(default_factory=list)
    _ls_remote_used: bool = False

    def __post_init__(self) -> None:
        self.repo = Path(self.repo)
        try:
            ceiling = str(Path(os.path.realpath(self.repo)).parent)
        except Exception:  # noqa: BLE001 — 算不出就整个实例失败（fail closed）
            ceiling = ""
        self._broken = (not ceiling) or (":" in ceiling)
        self._ceiling = ceiling

    def _env(self, network: bool) -> dict[str, str]:
        env = {k: os.environ[k] for k in BASE_ENV_KEYS if k in os.environ}
        env.update(COMMON_GIT_ENV)
        env["GIT_ATTR_NOSYSTEM"] = "1"
        env.pop("XDG_CONFIG_HOME", None)
        if not network:
            env.update(LOCAL_ONLY_GIT_ENV)
        else:
            # r4 R4-4：远端访问不读系统 git 配置——与写端 switch_a 的 git_env() 同一网络策略（两端读到同一个 B；
            # tests/test_switch_a_ticket.py 钉住两端网络相关键一致）。本地只读调用照旧读系统配置（过滤器等预检要看实际生效值）。
            env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CEILING_DIRECTORIES"] = self._ceiling
        return env

    def _exec(self, argv: list[str], env: dict[str, str], timeout: float) -> GitResult:
        self.calls.append(CallRecord(list(argv), dict(env)))
        if self._broken:
            return GitResult(-1, b"", b"repo path unusable")
        try:
            p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                               env=env, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return GitResult(-1, b"", b"timeout", timed_out=True)
        except OSError as e:
            return GitResult(127, b"", str(e).encode())
        return GitResult(p.returncode, p.stdout, p.stderr)

    def run(self, sub: str, *args: str, timeout: float | None = None) -> GitResult:
        if sub not in ALLOWED:
            raise ValueError(f"git subcommand not allowed: {sub}")
        if sub == "config":
            flags = [a for a in args if a.startswith("-")]
            if not flags or not set(flags) <= _CONFIG_READ_FLAGS or not ({"--get", "--get-regexp"} & set(flags)):
                raise ValueError(f"git config only allowed for reading: {args}")
        # config 只读取值，不运行钩子、不启动 fsmonitor、不跑过滤器；不带 OVERRIDES，才能读到仓库**实际生效**的
        # core.fsmonitor / core.hooksPath（带了就只会读回本工具自己的覆盖值）。其余子命令一律带 OVERRIDES。
        env = self._env(network=False)
        if sub == "var":
            # 只用于 gates.global_attr_reasons：按**部署侧**（普通 git）的环境取全局/系统 attributes 路径——
            # 不带 core.attributesFile 覆盖、不设 GIT_ATTR_NOSYSTEM、保留调用方的 XDG_CONFIG_HOME。
            if len(args) != 1 or args[0] not in _VAR_NAMES:
                raise ValueError(f"git var only allowed for {sorted(_VAR_NAMES)}")
            env.pop("GIT_ATTR_NOSYSTEM", None)
            if "XDG_CONFIG_HOME" in os.environ:
                env["XDG_CONFIG_HOME"] = os.environ["XDG_CONFIG_HOME"]
        ov = () if sub in ("config", "var") else OVERRIDES
        argv = ["git", "--no-optional-locks", *ov, "-C", str(self.repo), sub, *args]
        return self._exec(argv, env, timeout or self.timeout)

    def origin_bound_problem(self) -> str | None:
        """远端地址绑定（r4 R4-4、r5 R5-1，与 tools/site-deploy/switch_a.py 的 check_origin_bound 同一规则）：
        仓库 .git/config 里恰好一个非空 remote.origin.url、没有 remote.origin.pushurl（键是否存在按 config --get-all
        的返回码：0 有、1 无、其他 → 问题）；有效读取地址列表（remote get-url --all、ls-remote --get-url）与有效推送
        地址列表（remote get-url --push --all）都恰好一行且按原始字节逐字等于它（切行用 split_git_lines，不 strip）。
        只读本地配置，不访问网络；用与 ls_remote_main 相同的（网络）环境，读到的就是 ls-remote 会用的地址。
        返回问题说明；None＝绑定成立。"""
        env = self._env(network=True)
        try:
            gd = Path(os.path.realpath(self.repo)) / ".git"
        except Exception:  # noqa: BLE001
            return "repo path unusable"

        def lines(*args: str, ok_rcs: tuple = (0,)) -> tuple[int, list[bytes]] | None:
            r = self._exec(["git", "--no-optional-locks", "-C", str(self.repo), *args], env, 30)
            if r.timed_out or r.rc not in ok_rcs:
                return None
            return r.rc, split_git_lines(r.out)

        got = lines("config", "--file", str(gd / "config"), "--get-all", "remote.origin.url", ok_rcs=(0, 1))
        if got is None or len(got[1]) != 1 or not got[1][0]:
            return f"origin url 缺失或不唯一：{(got[1] if got else [])[:3]}"
        raw = got[1]
        pu = lines("config", "--file", str(gd / "config"), "--get-all", "remote.origin.pushurl", ok_rcs=(0, 1))
        if pu is None or pu[0] == 0:
            return f"origin 配了 pushurl（或读不出）：{(pu[1] if pu else ['?'])[:3]}"
        fetch_all = lines("remote", "get-url", "--all", "origin")
        push_all = lines("remote", "get-url", "--push", "--all", "origin")
        ls_url = lines("ls-remote", "--get-url", "origin")
        if any(x is None for x in (fetch_all, push_all, ls_url)):
            return "origin 有效地址读不出"
        if fetch_all[1] != raw or push_all[1] != raw or ls_url[1] != raw:
            return f"origin 被改写：url {raw[0]!r}，读 {fetch_all[1]}，ls-remote {ls_url[1]}，推 {push_all[1]}"
        return None

    # ---- 唯一一次远端访问 ----
    def ls_remote_main(self) -> tuple[str | None, str]:
        """返回 (R, 说明)。R 为 None 表示没拿到。每个实例只能调一次。"""
        if self._ls_remote_used:
            raise RuntimeError("ls-remote already used once in this report")
        self._ls_remote_used = True
        argv = ["git", "--no-optional-locks", *OVERRIDES,
                "-C", str(self.repo), "ls-remote", "--exit-code", "origin", "refs/heads/main"]
        r = self._exec(argv, self._env(network=True), 60)
        if not r.ok:
            return None, f"ls-remote 失败（rc={r.rc}{'，超时' if r.timed_out else ''}）"
        lines = [ln for ln in r.text().splitlines() if ln.strip()]
        if len(lines) != 1:
            return None, f"ls-remote 返回 {len(lines)} 行，期望恰好 1 行"
        parts = lines[0].split("\t")
        if len(parts) != 2 or parts[1] != "refs/heads/main" or not SHA_RE.match(parts[0]):
            return None, "ls-remote 输出格式不符"
        return parts[0], "ok"

    # ---- 便利方法（全部本地只读） ----
    def rev_verify(self, expr: str) -> str | None:
        if expr.startswith("-"):
            return None
        r = self.run("rev-parse", "--verify", "--quiet", expr)
        s = r.text().strip()
        return s if r.ok and SHA_RE.match(s) else None

    def symbolic_head(self) -> str | None:
        r = self.run("symbolic-ref", "-q", "HEAD")
        s = r.text().strip()
        return s if r.ok and s else None

    def git_dir(self) -> Path | None:
        r = self.run("rev-parse", "--absolute-git-dir")
        s = r.text().strip()
        return Path(s) if r.ok and s else None

    def has_commit(self, sha: str) -> bool:
        if not SHA_RE.match(sha or ""):
            return False
        return self.run("cat-file", "-e", f"{sha}^{{commit}}").ok

    def has_object(self, sha: str) -> bool:
        if not SHA_RE.match(sha or ""):
            return False
        return self.run("cat-file", "-e", sha).ok

    def tree_entry(self, commit: str, path: str) -> tuple[str, str]:
        st, sha, _mode = self.tree_entry_mode(commit, path)
        return st, sha

    def tree_entry_mode(self, commit: str, path: str) -> tuple[str, str, str]:
        """("ok", blob_sha, mode) / ("absent", "", "") / ("missing", <缺的对象>, "") / ("error", "", "")。
        先 ls-tree 找条目（只要 commit 与 tree 对象），再由调用方取 blob，这样能区分「路径不在树里」与「缺对象」。"""
        if not SHA_RE.match(commit or "") or path.startswith("-"):
            return "error", "", ""
        if not self.has_commit(commit):
            return "missing", commit, ""
        r = self.run("ls-tree", "-z", "--full-tree", commit, "--", path)
        if not r.ok:
            return "missing", commit, ""   # commit 在而 tree 读不出 → 缺 tree 对象，按缺对象报
        out = r.out.rstrip(b"\0")
        if not out:
            return "absent", "", ""
        meta, _, name = out.partition(b"\t")
        parts = meta.split()
        if len(parts) != 3 or name.decode("utf-8", "replace") != path or parts[1] != b"blob":
            return "error", "", ""
        return "ok", parts[2].decode("ascii"), parts[0].decode("ascii")

    def blob_at(self, commit: str, path: str) -> tuple[str, bytes, str]:
        """(状态, 内容, 缺的对象)：状态 ok / absent / missing / error。"""
        st, sha = self.tree_entry(commit, path)
        if st != "ok":
            return st, b"", sha
        r = self.run("cat-file", "blob", sha)
        if not r.ok:
            return "missing", b"", sha
        return "ok", r.out, ""

    def is_ancestor(self, a: str, b: str) -> bool | None:
        r = self.run("merge-base", "--is-ancestor", a, b)
        if r.timed_out:
            return None
        if r.rc == 0:
            return True
        if r.rc == 1:
            return False
        return None

    def rev_list(self, rng: str) -> list[str] | None:
        r = self.run("rev-list", "--reverse", rng)
        if not r.ok:
            return None
        shas = [s for s in r.text().split() if s]
        return shas if all(SHA_RE.match(s) for s in shas) else None

    def left_right(self, a: str, b: str) -> tuple[int, int] | None:
        r = self.run("rev-list", "--left-right", "--count", f"{a}...{b}")
        if not r.ok:
            return None
        parts = r.text().split()
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            return None
        return int(parts[0]), int(parts[1])

    def parents(self, sha: str) -> list[str] | None:
        r = self.run("rev-list", "--parents", "-n", "1", sha)
        if not r.ok:
            return None
        parts = r.text().split()
        if not parts or parts[0] != sha:
            return None
        return parts[1:]

    def changed_paths(self, sha: str) -> list[str] | None:
        r = self.run("diff-tree", "-r", "-z", "--no-renames", "--no-commit-id", "--name-only", "--root", "-m", sha)
        if not r.ok:
            return None
        return sorted({p.decode("utf-8", "replace") for p in r.out.split(b"\0") if p})

    def diff_names(self, a: str, b: str) -> list[str] | None:
        # --no-renames（Codex r1 第 1 条）：默认的改名检测会让「a 改名为 b」只列出 b，漏掉 D∩W 里的 a
        r = self.run("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", a, b, "--")
        if not r.ok:
            return None
        return sorted({p.decode("utf-8", "replace") for p in r.out.split(b"\0") if p})

    def disambiguate(self, prefix: str) -> list[str] | None:
        """本地所有以 prefix 开头的对象（任何类型）。prefix 须 4～40 位小写十六进制。"""
        if not re.fullmatch(r"[0-9a-f]{4,40}", prefix or ""):
            return None
        r = self.run("rev-parse", f"--disambiguate={prefix}")
        if r.timed_out:
            return None
        return [s for s in r.text().split() if SHA_RE.match(s)]

    def status_z(self) -> GitResult:
        # --ignore-submodules=all（Codex r2 第 2 条）：不进子模块跑 status（子模块有自己的过滤器配置）；
        # 另外索引里只要有 gitlink，report.py 根本不跑 status，W 记未核实。
        return self.run("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all",
                        "--ignored=matching", "--ignore-submodules=all")

    def index_entries(self) -> dict[str, list[tuple[str, str, str]]] | None:
        """`ls-files -s -z`（只读索引，不看工作区内容）：路径 → [(mode, oid, stage)]。"""
        r = self.run("ls-files", "-s", "-z")
        if not r.ok:
            return None
        out: dict[str, list[tuple[str, str, str]]] = {}
        for rec in r.out.split(b"\0"):
            if not rec:
                continue
            meta, _, name = rec.partition(b"\t")
            parts = meta.split()
            if len(parts) != 3:
                return None
            out.setdefault(name.decode("utf-8", "replace"), []).append(
                (parts[0].decode(), parts[1].decode(), parts[2].decode()))
        return out

    def git_var(self, name: str) -> str | None:
        r = self.run("var", name)
        return r.text().strip() if r.ok else None

    def tree_gitlinks(self, commit: str) -> list[str] | None:
        """commit 树里模式为 160000（子模块）的路径；读不出返回 None。只读对象库，不碰索引。"""
        if not SHA_RE.match(commit or ""):
            return None
        r = self.run("ls-tree", "-r", "-z", "--full-tree", commit)
        if not r.ok:
            return None
        out = []
        for rec in r.out.split(b"\0"):
            if rec.startswith(b"160000 "):
                out.append(rec.partition(b"\t")[2].decode("utf-8", "replace"))
        return sorted(out)

    def config_get(self, key: str, path: bool = False) -> tuple[str, str | None]:
        """("ok", 值) / ("unset", None) / ("error", None)。"""
        args = (["--path"] if path else []) + ["--get", key]
        r = self.run("config", *args)
        if r.rc == 0:
            return "ok", r.text().rstrip("\n")
        if r.rc == 1:
            return "unset", None
        return "error", None

    def config_regexp(self, rx: str) -> list[tuple[str, str]] | None:
        r = self.run("config", "-z", "--get-regexp", rx)
        if r.rc == 1:
            return []
        if not r.ok:
            return None
        res = []
        for rec in r.out.split(b"\0"):
            if rec:
                k, _, v = rec.decode("utf-8", "replace").partition("\n")
                res.append((k, v))
        return res
