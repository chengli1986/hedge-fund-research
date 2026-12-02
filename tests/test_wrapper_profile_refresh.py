"""wrapper-profile-refresh.sh end to end, in a throwaway git repo.

Stage-4 audit (2026-10-09): the monthly refresh published, committed and
pushed whatever apply_refresh wrote without running a single test; its
`git commit` had no pathspec, in a working tree other jobs stage files in; and
its summary mail never left (no env sourced, no SMTP_HOST). Here the real
wrapper runs against a sandbox: a fake `claude` writes the draft, the remote
is a local bare repo, and the mail sender is a stub that records what it got.
Nothing touches the production tree, the network or a real mailbox.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

PUBLISH = '''"""publish.py fixture."""
import html

_FUND_PROFILES: dict[str, dict] = {
    "kkr": {
        "founded": "1976", "aum": "~$758B", "hq": "New York, NY",
        "type_en": "Listed PE Manager", "type_zh": "上市私募股权",
        "desc_zh": "全球领先的另类资产管理机构之一，1976 年创立，业务覆盖私募股权、基础设施、房地产与私募信贷等多个领域。",
        "notable_en": "LBO pioneer.",
        "notable_zh": "杠杆收购先驱。",
    },
}


def generate_html(articles):
    return "".join(html.escape(v) for p in _FUND_PROFILES.values() for v in p.values())


if __name__ == "__main__":
    import os, sys
    generate_html([])
    import glob
    if os.environ.get("FAKE_PUBLISH_TOUCH"):          # another writer, mid-run
        open("config/sources.json", "a").write("\\n")
    if os.environ.get("FAKE_PUBLISH_BREAK_BACKUP"):   # one backup file unusable
        for f in glob.glob("logs/profile-refresh-backup.*/sources.json"):
            os.remove(f)
    if os.environ.get("FAKE_PUBLISH_WARN"):
        print(os.environ["FAKE_PUBLISH_WARN"], file=sys.stderr)
    print("published")
    rc = int(os.environ.get("FAKE_PUBLISH_RC", "0"))
    seq = os.environ.get("FAKE_PUBLISH_RCS")           # "4,0": first, second call
    if seq:
        counter = os.environ["FAKE_PUBLISH_COUNTER"]
        n = int(open(counter).read()) if os.path.exists(counter) else 0
        open(counter, "w").write(str(n + 1))
        rcs = seq.split(",")
        rc = int(rcs[min(n, len(rcs) - 1)])
    sys.exit(rc)
'''

SOURCES = {"sources": [{"id": "kkr", "description": "Global alternatives leader (~$758B AUM)."}],
           "settings": {}}

DRAFT = {"id": "kkr", "aum": "~$800B", "aum_source": "https://www.sec.gov/x",
         "change_log": [{"field": "aum", "old": "~$758B", "new": "~$800B",
                         "reason": "Q2 10-Q", "source": "https://www.sec.gov/x"}]}

# Records what the wrapper handed it instead of sending anything.
SUMMARY_STUB = '''import json, os, sys
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
json.dump({"smtp_user": os.environ.get("SMTP_USER", ""), "mail_to": os.environ.get("MAIL_TO", ""),
           "applied": args.get("--applied", ""), "flagged": args.get("--flagged", "")},
          open("logs/summary.json", "w"))
'''


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout


def _sandbox(tmp_path: Path, tests_pass: bool, gate: str = "", claude_script: str = "") -> tuple[Path, dict]:
    repo = tmp_path / "repo"
    for d in ("config", "scripts", "pending_profiles", "logs", "tests", "auto-promote"):
        (repo / d).mkdir(parents=True)
    (repo / "publish.py").write_text(PUBLISH, encoding="utf-8")
    (repo / "config" / "sources.json").write_text(json.dumps(SOURCES, indent=2), encoding="utf-8")
    for f in ("apply_refresh.py", "profile_edit.py", "validate_pending_profile.py",
              "wrapper-profile-refresh.sh"):
        shutil.copy(REPO / "scripts" / f, repo / "scripts" / f)
    (repo / "scripts" / "send_refresh_summary.py").write_text(SUMMARY_STUB)
    (repo / "auto-promote" / "refresh-program.md").write_text("refresh the profiles\n")
    (repo / "tests" / "test_gate.py").write_text(gate or f"def test_gate():\n    assert {tests_pass}\n")
    # The real conftest, with its guard that fails a run which changes logs/,
    # config/, pending_profiles/...: a gate tested without it passed here while
    # failing every real run (pre-merge review, 2026-10-10).
    shutil.copy(REPO / "tests" / "conftest.py", repo / "tests" / "conftest.py")
    (repo / ".gitignore").write_text("logs/\npending_profiles/\n__pycache__/\n")
    _git(repo.parent, "init", "-q", "-b", "main", str(repo))
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "main")

    claude = tmp_path / "claude"
    claude.write_text(claude_script or ("#!/usr/bin/env bash\ncat > pending_profiles/kkr.refresh.json <<'EOF'\n"
                                        + json.dumps(DRAFT) + "\nEOF\n"))
    claude.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".stock-monitor.env").write_text("SMTP_USER=bot@163.com\nSMTP_PASS=pw\nMAIL_TO=me@example.com\n")

    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SMTP_", "MAIL_", "ANTHROPIC_", "GIT_"))}
    env.update(HOME=str(home), CLAUDE_BIN=str(claude), ALERT_ONLY="0",
               PROFILE_REFRESH_REPO=str(repo), PROFILE_REFRESH_LOCK=str(tmp_path / "lock"),
               GIT_CONFIG_GLOBAL="/dev/null")
    return repo, env


def _run(repo, env):
    return subprocess.run(["bash", str(repo / "scripts" / "wrapper-profile-refresh.sh")],
                          env=env, capture_output=True, text=True, timeout=300)


def test_sandbox_is_not_production(tmp_path):
    repo, env = _sandbox(tmp_path, tests_pass=True)
    assert Path(env["PROFILE_REFRESH_REPO"]).resolve() != REPO.resolve()
    assert str(tmp_path) in env["PROFILE_REFRESH_LOCK"]


def test_a_passing_run_commits_only_the_two_profile_files(tmp_path):
    repo, env = _sandbox(tmp_path, tests_pass=True)
    (repo / "unrelated.txt").write_text("staged by someone else\n")
    _git(repo, "add", "unrelated.txt")
    head = _git(repo, "rev-parse", "HEAD").strip()

    r = _run(repo, env)
    assert r.returncode == 0, r.stdout + r.stderr

    assert _git(repo, "rev-parse", "HEAD~1").strip() == head, "expected exactly one new commit"
    committed = set(_git(repo, "show", "--name-only", "--format=", "HEAD").split())
    assert committed == {"publish.py", "config/sources.json"}
    assert "unrelated.txt" in _git(repo, "diff", "--cached", "--name-only"), "other staged work was taken"
    assert _git(repo, "rev-parse", "origin/main").strip() == _git(repo, "rev-parse", "HEAD").strip()
    assert '"aum": "~$800B"' in (repo / "publish.py").read_text()
    assert "(~$800B AUM)" in (repo / "config" / "sources.json").read_text()
    assert not list((repo / "logs").glob("profile-refresh-backup.*")), "backup left behind"


def test_failing_tests_roll_both_files_back_and_commit_nothing(tmp_path):
    repo, env = _sandbox(tmp_path, tests_pass=False)
    before = ((repo / "publish.py").read_bytes(), (repo / "config" / "sources.json").read_bytes())
    head = _git(repo, "rev-parse", "HEAD").strip()

    r = _run(repo, env)
    assert r.returncode == 1, r.stdout + r.stderr   # needs a person: cron-wrapper alerts

    assert ((repo / "publish.py").read_bytes(), (repo / "config" / "sources.json").read_bytes()) == before
    assert _git(repo, "rev-parse", "HEAD").strip() == head
    assert (repo / "pending_profiles" / "rolled_back" / "kkr.refresh.json").exists()
    assert not (repo / "pending_profiles" / "kkr.refresh.json").exists(), "would be re-applied next month"
    summary = json.loads((repo / "logs" / "summary.json").read_text())
    assert summary["applied"] == "" and "rolled back" in summary["flagged"]


def test_summary_gets_the_mail_settings_from_the_env_file(tmp_path):
    repo, env = _sandbox(tmp_path, tests_pass=True)
    assert _run(repo, env).returncode == 0
    summary = json.loads((repo / "logs" / "summary.json").read_text())
    assert summary["smtp_user"] == "bot@163.com" and summary["mail_to"] == "me@example.com"
    assert summary["applied"].strip() == "kkr"


@pytest.mark.parametrize("tests_pass", [True, False])
def test_wrapper_never_touches_the_production_tree(tmp_path, tests_pass):
    trees = {REPO.resolve(), (Path.home() / "hedge-fund-research").resolve()}
    watched = [t / f for t in trees for f in ("publish.py", "config/sources.json") if (t / f).exists()]
    before = [p.read_bytes() for p in watched]
    repo, env = _sandbox(tmp_path, tests_pass=tests_pass)
    _run(repo, env)
    assert [p.read_bytes() for p in watched] == before


# ── pre-merge review, 2026-10-10 ─────────────────────────────────────────────

def _summary(repo):
    return json.loads((repo / "logs" / "summary.json").read_text())


def test_the_test_gate_passes_under_the_real_conftest(tmp_path):
    """pytest's output went to logs/ inside the repo, which the conftest guard
    fingerprints: every real run failed its own gate and rolled back."""
    repo, env = _sandbox(tmp_path, tests_pass=True)
    assert _run(repo, env).returncode == 0
    assert _summary(repo)["applied"].strip() == "kkr", _summary(repo)
    assert (tmp_path / "home" / "logs" / "profile-refresh-pytest.log").exists()


def test_a_rejected_draft_is_parked_not_left_to_fail_next_month(tmp_path):
    bad = dict(DRAFT, change_log=[dict(DRAFT["change_log"][0], old="~$700B")])     # old != publish.py
    script = ("#!/usr/bin/env bash\ncat > pending_profiles/kkr.refresh.json <<'EOF'\n"
              + json.dumps(bad) + "\nEOF\n")
    repo, env = _sandbox(tmp_path, tests_pass=True, claude_script=script)
    assert _run(repo, env).returncode == 0
    assert not (repo / "pending_profiles" / "kkr.refresh.json").exists()
    assert (repo / "pending_profiles" / "flagged" / "kkr.refresh.json").exists()
    assert "apply_refresh rc=1" in _summary(repo)["flagged"]
    # ... and says why, in apply_refresh's own words
    assert "does not match publish.py" in _summary(repo)["flagged"], _summary(repo)["flagged"]


@pytest.mark.parametrize("edit,commits", [
    ("sed -i 's/~\\$758B/<b>~$9T<\\/b>/' publish.py", False),                       # the agent edits
    ("echo '# x' >> publish.py && git commit -qam 'agent edit'", True),               # ... and commits
])
def test_tracked_changes_during_the_agent_run_stop_the_apply(tmp_path, edit, commits):
    script = ("#!/usr/bin/env bash\n" + edit + "\n"
              "cat > pending_profiles/kkr.refresh.json <<'EOF'\n" + json.dumps(DRAFT) + "\nEOF\n")
    repo, env = _sandbox(tmp_path, tests_pass=True, claude_script=script)
    assert _run(repo, env).returncode == 1   # needs a person: cron-wrapper alerts
    s = _summary(repo)
    assert s["applied"] == "" and "changed while the agent ran" in s["flagged"]
    assert '"aum": "~$800B"' not in (repo / "publish.py").read_text()
    assert _git(repo, "rev-parse", "origin/main").strip() != _git(repo, "rev-parse", "HEAD").strip() or not commits, \
        "the wrapper pushed the agent's commit"


def test_a_change_made_by_someone_else_meanwhile_is_not_overwritten(tmp_path):
    """The check cannot tell the agent from a person: it must never copy the
    backup over what is there."""
    script = ("#!/usr/bin/env bash\nsed -i 's/Global alternatives leader/Global leader/' config/sources.json\n"
              "cat > pending_profiles/kkr.refresh.json <<'EOF'\n" + json.dumps(DRAFT) + "\nEOF\n")
    repo, env = _sandbox(tmp_path, tests_pass=True, claude_script=script)
    assert _run(repo, env).returncode == 1   # needs a person: cron-wrapper alerts
    assert "Global leader" in (repo / "config" / "sources.json").read_text()
    assert _summary(repo)["applied"] == ""


def test_other_jobs_committing_their_state_files_do_not_stop_the_refresh(tmp_path):
    script = ("#!/usr/bin/env bash\necho '{}' > config/trial-state.json && git add config/trial-state.json "
              "&& git commit -qm 'trial: update state' && git push -q\n"
              "cat > pending_profiles/kkr.refresh.json <<'EOF'\n" + json.dumps(DRAFT) + "\nEOF\n")
    repo, env = _sandbox(tmp_path, tests_pass=True, claude_script=script)
    assert _run(repo, env).returncode == 0
    assert _summary(repo)["applied"].strip() == "kkr", _summary(repo)


def test_a_rollback_does_not_overwrite_another_writer(tmp_path):
    """Another job changes publish.py after the apply; the tests then fail."""
    gate = ("from pathlib import Path\n"
            "def test_gate():\n"
            "    p = Path(__file__).resolve().parent.parent / 'publish.py'\n"
            "    p.write_text(p.read_text() + '# written by another job\\n')\n"
            "    assert False\n")
    repo, env = _sandbox(tmp_path, tests_pass=False, gate=gate)
    assert _run(repo, env).returncode == 1   # needs a person: cron-wrapper alerts
    assert "# written by another job" in (repo / "publish.py").read_text()
    assert "another writer" in _summary(repo)["flagged"]


def test_a_publish_exit_3_is_an_unknown_code_not_a_docs_sync_note(tmp_path):
    """The docs-site sync is gone, so 3 is no longer "page fine, keep going"."""
    repo, env = _sandbox(tmp_path, tests_pass=True)
    env["FAKE_PUBLISH_RC"] = "3"
    head = _git(repo, "rev-parse", "HEAD").strip()
    assert _run(repo, env).returncode == 1
    assert _git(repo, "rev-parse", "HEAD").strip() == head


# -- design 6.1: first-publish and republish exit-code tables (G-11) ----------

ORIG_PUBLISH = PUBLISH
FIRST_KEEP = [5, 2, 6, 1, 3, 9, 143]     # not 0, 4, 7: keep the scene, no commit


def _counted(tmp_path, env, rcs):
    env["FAKE_PUBLISH_RCS"] = ",".join(str(c) for c in rcs)
    env["FAKE_PUBLISH_COUNTER"] = str(tmp_path / "pubcount")


def _calls(tmp_path):
    f = tmp_path / "pubcount"
    return int(f.read_text()) if f.exists() else 0


def _backup(repo):
    return list((repo / "logs").glob("profile-refresh-backup.*"))


def _draft_in(repo, where):
    return (repo / "pending_profiles" / where / "kkr.refresh.json").exists()


def _applied_content(repo):
    return '"aum": "~$800B"' in (repo / "publish.py").read_text()


def test_g11_first_0_commits_and_cleans_up(tmp_path):
    repo, env = _sandbox(tmp_path, tests_pass=True)
    _counted(tmp_path, env, [0])
    assert _run(repo, env).returncode == 0
    assert _calls(tmp_path) == 1 and not _backup(repo)
    assert _git(repo, "rev-parse", "origin/main").strip() == _git(repo, "rev-parse", "HEAD").strip()


@pytest.mark.parametrize("first", FIRST_KEEP)
def test_g11_first_5_2_6_signal_unknown_keep_the_scene(tmp_path, first):
    repo, env = _sandbox(tmp_path, tests_pass=True)
    _counted(tmp_path, env, [first, 0])
    head = _git(repo, "rev-parse", "HEAD").strip()
    assert _run(repo, env).returncode == 1
    assert _calls(tmp_path) == 1, "no republish"
    assert _git(repo, "rev-parse", "HEAD").strip() == head, "nothing committed"
    assert _applied_content(repo), "config must NOT be rolled back"
    assert _backup(repo), "BACKUP_DIR must stay"
    assert _draft_in(repo, "applied") and not _draft_in(repo, "rolled_back")
    flagged = _summary(repo)["flagged"]
    assert {5: "未写", 2: "未写"}.get(first, "待处置") in flagged
    assert "rolled back" not in flagged


def test_g11_first_7_commits_and_alerts_but_keeps_the_scene(tmp_path):
    repo, env = _sandbox(tmp_path, tests_pass=True)
    _counted(tmp_path, env, [7, 0])
    head = _git(repo, "rev-parse", "HEAD").strip()
    assert _run(repo, env).returncode == 1
    assert _calls(tmp_path) == 1
    assert _git(repo, "rev-parse", "HEAD~1").strip() == head, "page is live: commit the config"
    assert _applied_content(repo)
    assert "页面已发，记录失败" in _summary(repo)["flagged"]
    assert _backup(repo)
    assert not _draft_in(repo, "rolled_back")


@pytest.mark.parametrize("second", [0, 4, 5, 2, 6, 7, 1, 3, 143])
def test_g11_first_4_then_every_republish_code(tmp_path, second):
    repo, env = _sandbox(tmp_path, tests_pass=True)
    _counted(tmp_path, env, [4, second])
    before = ((repo / "publish.py").read_bytes(), (repo / "config" / "sources.json").read_bytes())
    head = _git(repo, "rev-parse", "HEAD").strip()
    r = _run(repo, env)
    assert r.returncode == 1, "every rollback ends in exit 1"
    assert _calls(tmp_path) == 2
    assert ((repo / "publish.py").read_bytes(), (repo / "config" / "sources.json").read_bytes()) == before
    assert _git(repo, "rev-parse", "HEAD").strip() == head, "nothing committed"
    assert _draft_in(repo, "rolled_back") and not _draft_in(repo, "applied")
    flagged = _summary(repo)["flagged"]
    if second == 0:
        assert "旧配置已重发" in flagged and not _backup(repo)
    else:
        assert _backup(repo)
        expect = {4: "旧配置也过不了预检", 5: "重发未写"}.get(second, f"exit {second}")
        assert expect in flagged, flagged


@pytest.mark.parametrize("how", ["another_writer", "half_restored"])
def test_g11_a_restore_that_returns_1_does_not_republish_or_move_drafts(tmp_path, how):
    repo, env = _sandbox(tmp_path, tests_pass=True)
    _counted(tmp_path, env, [4, 0])
    env["FAKE_PUBLISH_TOUCH" if how == "another_writer" else "FAKE_PUBLISH_BREAK_BACKUP"] = "1"
    assert _run(repo, env).returncode == 1
    assert _calls(tmp_path) == 1, "no republish after a failed restore"
    assert _draft_in(repo, "applied") and not _draft_in(repo, "rolled_back")
    assert _backup(repo)
    assert "RESTORE FAILED" in _summary(repo)["flagged"]
    assert "rolled back" not in _summary(repo)["flagged"].replace("RESTORE FAILED", "")


def test_g11_pytest_failure_with_a_failed_restore_leaves_the_drafts(tmp_path):
    gate = ("from pathlib import Path\n"
            "def test_gate():\n"
            "    p = Path(__file__).resolve().parent.parent / 'publish.py'\n"
            "    p.write_text(p.read_text() + '# written by another job\\n')\n"
            "    assert False\n")
    repo, env = _sandbox(tmp_path, tests_pass=False, gate=gate)
    assert _run(repo, env).returncode == 1
    assert _draft_in(repo, "applied") and not _draft_in(repo, "rolled_back")
    assert _backup(repo) and "RESTORE FAILED" in _summary(repo)["flagged"]


def test_g19_exit_0_with_a_warn_is_a_success_and_the_warn_is_logged(tmp_path):
    repo, env = _sandbox(tmp_path, tests_pass=True)
    env["FAKE_PUBLISH_WARN"] = "WARN: published; resolve log awaiting closure"
    head = _git(repo, "rev-parse", "HEAD").strip()
    assert _run(repo, env).returncode == 0
    assert _git(repo, "rev-parse", "HEAD~1").strip() == head
    assert "awaiting closure" in (repo / "logs" / "profile-refresh.log").read_text()
    assert not _backup(repo)


def test_uncommitted_edits_in_the_two_files_stop_the_run(tmp_path):
    """They were applied on top of, committed and pushed as "the refresh"."""
    repo, env = _sandbox(tmp_path, tests_pass=True)
    with (repo / "publish.py").open("a") as f:
        f.write("# PERSON WIP\n")
    head = _git(repo, "rev-parse", "HEAD").strip()
    assert _run(repo, env).returncode == 1   # needs a person: cron-wrapper alerts
    assert _git(repo, "rev-parse", "HEAD").strip() == head
    assert "# PERSON WIP" in (repo / "publish.py").read_text()
    assert "uncommitted changes" in _summary(repo)["flagged"]


def test_the_summary_names_what_changed_and_the_parked_draft(tmp_path):
    script = ("#!/usr/bin/env bash\necho '# x' >> publish.py && git commit -qm 'agent edit' -- publish.py\n"
              "cat > pending_profiles/kkr.refresh.json <<'EOF'\n" + json.dumps(DRAFT) + "\nEOF\n")
    repo, env = _sandbox(tmp_path, tests_pass=True, claude_script=script)
    with (repo / "tests" / "test_gate.py").open("a") as f:      # unrelated dirt from before the run
        f.write("# dirty\n")
    assert _run(repo, env).returncode == 1   # needs a person: cron-wrapper alerts
    flagged = _summary(repo)["flagged"]
    assert "committed: publish.py" in flagged and "test_gate.py" not in flagged
    assert "kkr (not applied" in flagged


def test_a_draft_that_changes_nothing_is_refused_not_reported_as_applied(tmp_path):
    same = dict(DRAFT, change_log=[dict(DRAFT["change_log"][0], new="~$758B")])
    script = ("#!/usr/bin/env bash\ncat > pending_profiles/kkr.refresh.json <<'EOF'\n"
              + json.dumps(same) + "\nEOF\n")
    repo, env = _sandbox(tmp_path, tests_pass=True, claude_script=script)
    head = _git(repo, "rev-parse", "HEAD").strip()
    assert _run(repo, env).returncode == 0
    assert _summary(repo)["applied"] == "" and "apply_refresh rc=1" in _summary(repo)["flagged"]
    assert _git(repo, "rev-parse", "HEAD").strip() == head


def test_older_unpushed_commits_are_not_pushed_with_the_refresh(tmp_path):
    repo, env = _sandbox(tmp_path, tests_pass=True)
    (repo / "notes.txt").write_text("local only\n")
    _git(repo, "add", "notes.txt")
    _git(repo, "commit", "-q", "-m", "local, unpushed")
    remote_before = _git(repo, "rev-parse", "origin/main").strip()
    r = _run(repo, env)
    assert r.returncode == 1
    assert _git(tmp_path / "remote.git", "rev-parse", "main").strip() == remote_before
    assert "NOT pushed" in _summary(repo)["flagged"]


def test_the_summary_can_show_what_an_applied_draft_changed(tmp_path):
    """The summary reads the archived draft for field / old -> new / source."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("srs_real", REPO / "scripts" / "send_refresh_summary.py")
    srs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srs)
    repo, env = _sandbox(tmp_path, tests_pass=True)
    assert _run(repo, env).returncode == 0
    details = srs.load_details(["kkr"], repo / "pending_profiles")
    html = srs.render_summary(applied=["kkr"], flagged=[], alert_only=False, details=details,
                              names=srs.load_names(repo / "config" / "sources.json"))
    assert "~$758B → ~$800B" in html and "https://www.sec.gov/x" in html


# code review 2026-10-12: with no `set -e`, a missing playbook left a prompt
# with no task, the agent did nothing and the run exited 0.
def test_a_missing_playbook_stops_before_the_agent(tmp_path):
    marker = tmp_path / "agent-ran"
    repo, env = _sandbox(tmp_path, tests_pass=True,
                         claude_script=f"#!/usr/bin/env bash\ntouch {marker}\n")
    (repo / "auto-promote" / "refresh-program.md").unlink()
    r = _run(repo, env)
    assert r.returncode != 0, r.stdout + r.stderr
    assert not marker.exists(), "the agent was started with no playbook"
    assert "refresh-program.md not found" in r.stdout + r.stderr
