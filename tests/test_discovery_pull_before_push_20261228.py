"""push_or_flag pulls main before it pushes (2026-12-28, user-approved).

The wrapper pushed without pulling. Each merge to main (PR #13, #14, #15)
made the next 09:03 BJT run's push be refused (fetch first) and the job
exit 3 (12-27, 12-28). The user accepted that EC2 then follows main: a
merge reaches the EC2 production checkout at the next 09:03 run.
A failed pull aborts the rebase and is flagged like a failed push (exit 3).
"""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WRAPPER = (ROOT / "scripts" / "wrapper-candidate-discovery.sh").read_text()


def _push_or_flag() -> str:
    m = re.search(r"^push_or_flag\(\) \{\n.*?^\}\n", WRAPPER, re.S | re.M)
    assert m, "push_or_flag not found in the wrapper"
    return m.group(0)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def _setup(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A bare remote, the EC2 checkout (ec2) and another clone (other)."""
    remote, ec2, other = tmp_path / "remote.git", tmp_path / "ec2", tmp_path / "other"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    for w in (ec2, other):
        subprocess.run(["git", "clone", "-q", str(remote), str(w)], check=True, capture_output=True)
        _git(w, "config", "user.email", "t@t")
        _git(w, "config", "user.name", "t")
        _git(w, "checkout", "-q", "-B", "main")
    (ec2 / "shared.txt").write_text("base\n")
    _git(ec2, "add", "shared.txt")
    _git(ec2, "commit", "-qm", "base")
    assert _git(ec2, "push", "-q", "-u", "origin", "main").returncode == 0
    _git(other, "pull", "-q", "origin", "main")
    _git(other, "branch", "-q", "-u", "origin/main")
    return remote, ec2, other


def _commit(w: Path, name: str, text: str, msg: str) -> None:
    (w / name).write_text(text)
    _git(w, "add", name)
    assert _git(w, "commit", "-qm", msg).returncode == 0
    if w.name == "other":
        assert _git(w, "push", "-q", "origin", "main").returncode == 0


def _run(ec2: Path, guard_failed: str = "") -> str:
    script = (
        "ts() { echo '[t]'; }\n"
        f"PUSH_FAILED=''\nGUARD_FAILED='{guard_failed}'\n"
        + _push_or_flag()
        + 'push_or_flag "discovery + guard"\necho "PUSH_FAILED=<$PUSH_FAILED>"\n'
    )
    p = subprocess.run(["bash", "-c", script], cwd=ec2, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout


def test_a_merge_on_main_no_longer_makes_the_push_fail(tmp_path):
    remote, ec2, other = _setup(tmp_path)
    _commit(other, "merged.txt", "a PR merged on GitHub\n", "merge PR")
    _commit(ec2, "fund_candidates.json", "{}\n", "discovery data")
    out = _run(ec2)
    assert "PUSH_FAILED=<>" in out, out
    log = _git(remote, "log", "--format=%s", "main").stdout.split("\n")
    assert log[:3] == ["discovery data", "merge PR", "base"]


def test_a_conflicting_pull_is_aborted_and_flagged(tmp_path):
    remote, ec2, other = _setup(tmp_path)
    _commit(other, "shared.txt", "theirs\n", "merge PR")
    _commit(ec2, "shared.txt", "ours\n", "discovery data")
    remote_before = _git(remote, "rev-parse", "main").stdout
    out = _run(ec2)
    assert "PUSH_FAILED=<discovery + guard>" in out, out
    assert _git(remote, "rev-parse", "main").stdout == remote_before
    # no rebase left half-done; the local commit is still there
    assert not (ec2 / ".git" / "rebase-merge").exists()
    assert not (ec2 / ".git" / "rebase-apply").exists()
    assert _git(ec2, "log", "-1", "--format=%s").stdout.strip() == "discovery data"
    assert (ec2 / "shared.txt").read_text() == "ours\n"


def test_a_held_push_does_not_pull_either(tmp_path):
    remote, ec2, other = _setup(tmp_path)
    _commit(other, "merged.txt", "x\n", "merge PR")
    _commit(ec2, "fund_candidates.json", "{}\n", "discovery data")
    head_before = _git(ec2, "rev-parse", "HEAD").stdout
    out = _run(ec2, guard_failed="no snapshot")
    assert "held" in out
    assert _git(ec2, "rev-parse", "HEAD").stdout == head_before


def test_the_running_wrapper_survives_a_pull_that_rewrites_it(tmp_path):
    """bash reads a script as it runs; the pull may bring a new wrapper."""
    remote, ec2, other = _setup(tmp_path)
    body = (
        "#!/bin/bash\nts() { echo '[t]'; }\nPUSH_FAILED=''\nGUARD_FAILED=''\n"
        + _push_or_flag()
        + 'push_or_flag "x"\necho "old wrapper continued <$PUSH_FAILED>"\nexit 0\n'
    )
    _commit(ec2, "w.sh", body, "wrapper")
    assert _git(ec2, "push", "-q", "origin", "main").returncode == 0
    _git(other, "pull", "-q", "origin", "main")
    _commit(other, "w.sh", "#!/bin/bash\n" + "# padding\n" * 200 + 'echo "NEW CODE RAN"\n' + body,
            "merge PR rewriting the wrapper")
    _commit(ec2, "fund_candidates.json", "{}\n", "discovery data")
    p = subprocess.run(["bash", str(ec2 / "w.sh")], cwd=ec2, capture_output=True, text=True)
    assert "old wrapper continued <>" in p.stdout, p.stdout + p.stderr
    assert "NEW CODE RAN" not in p.stdout
    assert "NEW CODE RAN" in (ec2 / "w.sh").read_text()
