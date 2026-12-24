import pytest
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import os

try:    # captured before _no_network replaces it for every test
    from playwright.sync_api import sync_playwright as _real_sync_playwright
except ImportError:
    _real_sync_playwright = None


# ---------------------------------------------------------------------------
# Tests that need a real browser (page JavaScript: Tags view, Load more, the
# phone layout) take the `chromium` fixture. Where no browser is installed
# they skip -- except in CI (GitHub sets CI=true), where a skip is a failure:
# CI installed no browser and every browser test skipped on every run, green,
# until the stage-4 audit (2026-10-09) read the log.
# ---------------------------------------------------------------------------

def browser_unavailable(reason: str):
    if os.environ.get("CI"):
        pytest.fail(f"CI must run the browser tests, but: {reason}", pytrace=False)
    pytest.skip(reason)


@pytest.fixture(scope="module")
def chromium():
    if _real_sync_playwright is None:
        browser_unavailable("playwright is not installed")
    with _real_sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:
            browser_unavailable(f"chromium unavailable: {exc}")
        yield browser
        browser.close()


def pytest_configure(config):
    config.addinivalue_line("markers", "live: tests that hit live websites")
    config.addinivalue_line("markers", "nightly: nightly regression tests")
    config.addinivalue_line("markers", "slow: long sandbox drills (live-pages P2a handover); run locally and in CI")


# ---------------------------------------------------------------------------
# Keeping the test suite out of production data
#
# Two leaks were found this way, one day apart, and both were the SAME shape:
# a production path enumerated somewhere a future writer would not think to
# look.  2026-09-06 the token accounting made tests/test_unit_analyze.py append
# fake rows to logs/analyze-usage.jsonl.  2026-09-07 an audit found (a)
# scripts/write_session_heartbeat.py pinned its path into a DEFAULT ARGUMENT so
# every monkeypatch of it was dead code -- 551 of 560 heartbeat rows in
# logs/fetcher-synthesis-history.jsonl were test artefacts forging the
# freshness signal gmia_liveness_audit.py trusts -- and (b) four tests writing
# fabricated source ids into config/inspection_state.json.
#
# So there are two layers here, deliberately:
#   PREVENT  — redirect the paths we know about, so a normal run stays clean.
#   DETECT   — fingerprint the production directories and fail if ANY file
#              changed.  This layer enumerates nothing, imports nothing, and
#              survives a rename or a path added later.  The prevention layer
#              is a list, and lists are what we keep getting wrong.
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent
# site-publish 第 3 期：GMIA 发布锁/备份/记录的状态根。在任何测试模块导入 publish 之前设好环境变量，
# 让本进程与子进程（profile-refresh、pipeline 的 shell 测试）都落到临时目录，绝不碰 ~/.local/state/gmia-publish。
import tempfile as _tempfile  # noqa: E402
import atexit as _atexit  # noqa: E402
import shutil as _shutil  # noqa: E402
# 无条件新建：不沿用外面传进来的值（可能是指向生产的别名）。
GMIA_TEST_STATE_ROOT = os.path.realpath(_tempfile.mkdtemp(prefix="gmia-publish-state-test-"))
os.environ["GMIA_PUBLISH_STATE_ROOT"] = GMIA_TEST_STATE_ROOT
_atexit.register(_shutil.rmtree, GMIA_TEST_STATE_ROOT, True)

# Mac Mini handoff: never read or write the real ~/gmia-handoff from a test,
# and never inherit a GMIA_RUN_ENV from the shell (it changes known_block).
GMIA_TEST_HANDOFF_ROOT = os.path.realpath(_tempfile.mkdtemp(prefix="gmia-handoff-test-"))
os.environ["GMIA_HANDOFF_ROOT"] = GMIA_TEST_HANDOFF_ROOT
os.environ.pop("GMIA_RUN_ENV", None)
_atexit.register(_shutil.rmtree, GMIA_TEST_HANDOFF_ROOT, True)

# live-pages P2a：测试模式的唯一开关＝PUBLISH_SH_TEST_ROOT（任务书实现选择第 3、13 条）。无条件新建一个会话级测试根
# （不沿用外面传进来的值），本进程与所有子进程（profile-refresh、pipeline 的 shell 测试、交接演练）都按它进测试模式；
# 各用例要独立的根时自己 monkeypatch 成 tmp_path 下的新根。读端从仓内 vendored 固定版本 import。
GMIA_TEST_LIVE_ROOT = os.path.realpath(_tempfile.mkdtemp(prefix="gmia-live-test-root-"))
os.environ["PUBLISH_SH_TEST_ROOT"] = GMIA_TEST_LIVE_ROOT
os.environ["GMIA_LIVE_TEST_LIVESTATE_DIR"] = str(
    REPO_ROOT / "tests" / "vendor" / "livepub-e8306cdd" / "tools" / "livepub")
for _k in [k for k in os.environ if k.startswith("LIVEPAGES_")]:
    del os.environ[_k]
_atexit.register(_shutil.rmtree, GMIA_TEST_LIVE_ROOT, True)

# 进程内审计钩子：测试写 /var/www/overview、~/docs-site、~/.local/state、~/.local/lib/livepub、生产检出
# ~/hedge-fund-research（只放开 __pycache__/.pytest_cache）一律抛异常（tests/live_guard.py）。
# 只有在 profile-refresh 的沙箱（只复制了 conftest.py 的最小仓）里 live_guard.py 不存在时才跳过；仓里有这个文件却
# import 失败 → 照样报错，不静默降级。
sys.path.insert(0, str(REPO_ROOT / "tests"))
# 守卫只在「不是真检出」的最小沙箱里可以缺（profile-refresh 测试的沙箱只复制 conftest.py，也没有 live_publish.py）；
# 真检出（有 live_publish.py）缺 live_guard.py → import 照样报错，不静默取消保护（Codex r1 M8）。
if (REPO_ROOT / "tests" / "live_guard.py").exists() or (REPO_ROOT / "live_publish.py").exists():
    import live_guard as _live_guard  # noqa: E402
    _live_guard.install()
else:
    _live_guard = None


@pytest.fixture(scope="session", autouse=True)
def _no_live_pages_prod_changes():
    """会话首尾核 ~/.local/lib/livepub、A 的登记、生产票目录的 inode＋mtime＋大小不变（这些路径生产上没有定时写入者）。"""
    if _live_guard is None:
        yield
        return
    before = _live_guard.fingerprint()
    yield
    after = _live_guard.fingerprint()
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    assert not changed, "测试会话期间生产实时页路径有变化：\n  " + "\n  ".join(changed)

PRODUCTION_DIRS = ("logs", "config", "data", "content", "pending_profiles")

# Filled by the redirect fixture with each module's TRUE path, captured before
# patching.  Tests must compare against this rather than rebuilding the path by
# hand: a hand-copied literal keeps passing after the real path is renamed,
# which is the test and the code failing to share one abstraction.
PRODUCTION_PATHS: dict[str, Path] = {}

_REDIRECTED = (("analyze_articles", "USAGE_LOG_FILE"),
               ("analyze_articles", "TAG_USAGE_LOG_FILE"),
               ("fetch_articles", "INSPECTION_STATE_FILE"),
               ("fetch_content", "CONTENT_FAILURE_LOG"),
               ("publish", "GMIA_STATE_ROOT"))       # site-publish 第 3 期：GMIA 发布锁/备份/记录


@pytest.fixture(scope="session")
def _production_sink(tmp_path_factory):
    """One throwaway directory for the whole session.

    Session-scoped on purpose: a per-test tmp_path cost ~12% of total wall
    clock and left 11M of litter, to hold files nothing ever reads.
    """
    return tmp_path_factory.mktemp("production-sink")


@pytest.fixture(autouse=True)
def _redirect_production_writes(_production_sink, monkeypatch):
    """Point known production write targets at the throwaway sink.

    Import failures are swallowed rather than raised: making this autouse
    fixture import modules means one broken import would error all ~940 tests
    instead of the two files that actually use it.  Nothing is silently lost —
    the fingerprint guard below still fails the run if anything reaches a real
    production file.
    """
    import importlib
    for mod_name, attr in _REDIRECTED:
        try:
            mod = importlib.import_module(mod_name)
        except Exception:
            continue
        if (mod_name, attr) == ("publish", "GMIA_STATE_ROOT") and not hasattr(mod, attr):
            continue              # 只对这一项放宽：profile-refresh 测试用的假 publish.py 没有它
        real = getattr(mod, attr)
        if real is None:
            continue
        PRODUCTION_PATHS[attr] = real
        monkeypatch.setattr(mod, attr, _production_sink / real.name)


def _fingerprint() -> dict[str, tuple[int, int]]:
    """size + mtime_ns of every file under the production directories."""
    out: dict[str, tuple[int, int]] = {}
    for d in PRODUCTION_DIRS:
        root = REPO_ROOT / d
        if not root.is_dir():
            continue
        for f in root.rglob("*"):
            if f.is_file():
                st = f.stat()
                out[str(f.relative_to(REPO_ROOT))] = (st.st_size, st.st_mtime_ns)
    return out


@pytest.fixture(scope="session", autouse=True)
def _no_production_writes():
    """Fail the session if a test changed anything under the production dirs.

    Detection, not prevention — but it is the only half that cannot be outrun
    by a renamed constant or a path nobody remembered to add to the list.
    """
    before = _fingerprint()
    yield
    after = _fingerprint()
    changed = sorted(k for k in set(before) | set(after)
                     if before.get(k) != after.get(k))
    assert not changed, (
        "test run modified production files (see tests/conftest.py):\n  "
        + "\n  ".join(changed))


@pytest.fixture(autouse=True)
def _no_network(request, monkeypatch):
    """Unit tests must not reach the network.

    Found 2026-09-07: tests/test_unit_discover.py never patched
    discover_entrypoints._call_llm, so two of its cases made real, billed
    gemini-2.5-pro requests on every run -- 8.5s and 6.0s, about half the
    suite's wall clock -- and neither asserted anything about the reply.  The
    daily gmia-nightly-test and gmia-auto-promote crons each run pytest, so it
    was a standing charge.

    Blocked centrally rather than mocked case by case: patching each call site
    is the shape that gets forgotten, and the next test to reach a live API
    would do it silently.  Tests marked `live` or `nightly` are exempt --
    reaching real sites is their whole purpose.
    """
    if request.node.get_closest_marker("live") or request.node.get_closest_marker("nightly"):
        yield
        return
    import socket
    # Recorded as well as raised, like the browser launches below: code under
    # test that swallows the RuntimeError would otherwise pass for the wrong reason.
    connects: list[str] = []
    request.node.blocked_connects = connects   # the guard's self-test clears it

    def _blocked(self, *args, **kwargs):
        connects.append(f"{request.node.nodeid} -> {args[0] if args else '?'}")
        raise RuntimeError(
            "a unit test tried to open a network connection "
            f"({args[0] if args else '?'}) — mock the caller, or mark the test "
            "`live`/`nightly` if it is meant to hit the real thing")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked)

    # A browser is a separate process, so blocking socket.connect here does not
    # stop it. Found 2026-10-02: test_sample_article_quality_tracks_js_only_count
    # had launched a real Chromium against example.com on every run since
    # 2026-07-01, when the trial manager gained a Playwright fallback the test
    # never stubbed -- the page it fetched sent the code down another branch,
    # and the test failed with a KeyError that hid the cause. Every launch in
    # this codebase does `from playwright.sync_api import sync_playwright`
    # inside the function (test_playwright_is_only_imported_inside_functions
    # holds that), so replacing the attribute catches all of them; a test's
    # own fake, set on the same attribute, still wins.
    launches: list[str] = []
    try:
        import playwright.sync_api as _pw
    except ImportError:
        yield
        assert not connects, f"a unit test tried to open a network connection: {connects}"
        return

    def _no_browser(*args, **kwargs):
        launches.append(request.node.nodeid)
        raise RuntimeError(
            "a unit test tried to launch a real browser — stub the Playwright "
            "call, or mark the test `live`/`nightly` if it is meant to hit the real thing")

    monkeypatch.setattr(_pw, "sync_playwright", _no_browser)
    yield
    # Checked after the test as well as raised during it: code under test
    # often swallows a fetcher's exception and carries on as if the page were
    # empty -- the trial manager's Playwright fallback does -- and then the
    # RuntimeError above is never seen and the test passes for the wrong
    # reason.
    assert not connects, (
        "a unit test tried to open a network connection (the error may have been "
        f"swallowed by the code under test): {connects}")
    assert not launches, (
        "a unit test tried to launch a real browser (the error may have been "
        "swallowed by the code under test) — stub the Playwright call, or mark "
        "the test `live`/`nightly`")


@pytest.fixture
def preview_dir():
    """预览只能写到预览根下（live-pages P2a，Codex r2 B1）：本会话测试根的 preview/ 下给每个用例一个新目录。"""
    import uuid
    d = Path(os.environ["PUBLISH_SH_TEST_ROOT"]) / "preview" / f"t-{uuid.uuid4().hex[:12]}"
    d.mkdir(parents=True)
    return d


# live-pages P2a（Codex r2 M8）：在生产检出（~/hedge-fund-research，或 GMIA_LIVE_GUARD_PROD_CHECKOUT 指定的合成
# 生产检出）里跑 pytest 时——每晚 nightly、每月 profile-refresh 就这样跑——所有会写测试根状态/C/锁、或起有写能力
# 子进程的实时页用例一律 skip（在 Kg 与 CI 覆盖）。审计钩子只是尽力而为的第二道防线。
_LIVE_TEST_PREFIXES = ("test_live_", "test_publish_live", "test_p2a_handover_drill")


def _running_in_production_checkout() -> bool:
    here = os.path.realpath(REPO_ROOT)
    prods = {os.path.realpath("/home/ubuntu/hedge-fund-research")}
    extra = os.environ.get("GMIA_LIVE_GUARD_PROD_CHECKOUT", "")
    if extra and os.path.isabs(extra):
        prods.add(os.path.realpath(extra))
    return here in prods


def pytest_collection_modifyitems(config, items):
    if not _running_in_production_checkout():
        return
    skip = pytest.mark.skip(reason="生产检出里不跑实时页写入类用例（会写测试根状态/C/锁或起子进程）；在 Kg 与 CI 覆盖")
    for item in items:
        # Codex r4 MAJOR 5：写预览的用例（都经 preview_dir 夹具；publish_html 以 dir_fd＋相对名写暂存件，审计钩子按 cwd
        # 解析会误判成写生产检出）也一并 skip，守卫本身不开任何名字豁免
        if os.path.basename(str(item.fspath)).startswith(_LIVE_TEST_PREFIXES) or \
                "preview_dir" in getattr(item, "fixturenames", ()):
            item.add_marker(skip)
