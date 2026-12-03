"""run_pipeline.sh, executed for real against stub stages.

Until 2026-09-14 nothing ran this script in a test; earlier fixes to it
(the --written-after epoch) were pinned only by reading its text. Each test
builds a fake ~/hedge-fund-research whose stage scripts exit with chosen
codes, runs the real run_pipeline.sh with HOME pointed at it, and checks the
exit code, the reported failed stages, and whether Stage 5 ran.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "run_pipeline.sh"


def _run(tmp_path, publish_rc=0, analyze_rc=0, validator=None, tag_rc=0, refine_rc=0):
    home = tmp_path / "home"
    repo = home / "hedge-fund-research"
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "config").mkdir()
    if validator is None:
        (repo / "config" / ".last_validated").touch()      # skip the weekly validation
    else:
        (repo / "validate_entrypoints.py").write_text(validator)
    marker = tmp_path / "stage5-ran"
    stubs = {
        "fetch_articles.py": 0, "fetch_content.py": 0,
        "analyze_articles.py": analyze_rc, "publish.py": publish_rc,
    }
    for name, rc in stubs.items():
        (repo / name).write_text(f"import sys; sys.exit({rc})\n")
    (repo / "scripts" / "tag_articles.py").write_text(f"import sys; sys.exit({tag_rc})\n")
    (repo / "scripts" / "refine_dates.py").write_text(f"import sys; sys.exit({refine_rc})\n")
    (repo / "scripts" / "check_dashboard_html.py").write_text(
        f"open({str(marker)!r}, 'w').write('ran')\n")
    env = dict(os.environ, HOME=str(home))
    proc = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, env=env, timeout=60)
    return proc.returncode, proc.stdout + proc.stderr, marker.exists()


class TestEntrypointValidationReachesAHuman:
    """The weekly entrypoint check found problems and told the log (audit A2).

    run_pipeline.sh computed a list of sources whose entrypoints are not ok and
    `echo`ed it; cron-wrapper.sh alerts on the exit code and nothing else, so
    the one check that can notice an entrypoint going bad had no destination --
    the seventh instance of that shape in this repo. The result is now written
    where the daily health email can read it, and its stderr is kept instead of
    being sent to /dev/null.
    """
    BAD = ('import json, sys\n'
           'print(json.dumps({"aqr": [{"url": "https://www.aqr.com/x", "status": "404"}],'
           ' "gmo": [{"url": "https://www.gmo.com/y", "status": "ok"}]}))\n')
    CRASH = 'import sys; sys.stderr.write("boom\\n"); sys.exit(2)\n'

    def test_the_result_is_written_where_the_health_check_can_read_it(self, tmp_path):
        rc, out, _ = _run(tmp_path, validator=self.BAD)
        written = tmp_path / "home" / "hedge-fund-research" / "logs" / "entrypoint-validation.json"
        assert written.exists(), "the validation result went nowhere but the console"
        data = json.loads(written.read_text())
        assert data["aqr"][0]["status"] == "404"
        assert rc == 0, "an entrypoint problem is reported, not a reason to fail the night"

    def test_a_validator_that_crashes_leaves_its_reason(self, tmp_path):
        rc, out, _ = _run(tmp_path, validator=self.CRASH)
        written = tmp_path / "home" / "hedge-fund-research" / "logs" / "entrypoint-validation.json"
        assert written.exists()
        data = json.loads(written.read_text())
        assert "boom" in data.get("_error", ""), data
        assert rc == 0

    def test_a_crash_does_not_mark_the_week_as_validated(self, tmp_path):
        _run(tmp_path, validator=self.CRASH)
        marker = tmp_path / "home" / "hedge-fund-research" / "config" / ".last_validated"
        assert not marker.exists(), "a failed validation must be retried tomorrow"


def test_all_stages_ok(tmp_path):
    rc, out, stage5 = _run(tmp_path)
    assert rc == 0 and "all stages OK" in out and stage5


def _run_diag(tmp_path, publish_rc, pin="ok", diag_rc=0):
    """Like _run, but with a livepub.pin whose script records that it ran.

    pin: "ok" = pin file points at a stub exiting diag_rc; "missing" = no
    pin file; "unreadable" = pin file is a directory (cat fails).
    """
    diag_marker = tmp_path / "diag-ran"
    diag = tmp_path / "live_gate_stub_unused.py"   # r2 D5：诊断走仓里的 live_gate.diagnose()，见下
    diag.write_text(
        "import sys\n"
        f"open({str(diag_marker)!r}, 'w').write(' '.join(sys.argv[1:]))\n"
        f"sys.exit({diag_rc})\n")
    # _run builds the repo itself; pre-create the pin in the same fake home.
    repo = tmp_path / "home" / "hedge-fund-research"
    repo.mkdir(parents=True)
    if pin == "ok":       # 仓里的 live_gate 替身：记录诊断被调用、返回 diag_rc
        (repo / "live_gate.py").write_text(
            "def diagnose():\n"
            f"    open({str(diag_marker)!r}, 'w').write('status --json')\n"
            f"    return {diag_rc}\n")
    elif pin == "unreadable":
        (repo / "live_gate.py").mkdir()
    rc, out, stage5 = _run(tmp_path, publish_rc=publish_rc)
    return rc, out, stage5, diag_marker


@pytest.mark.parametrize("code,mark", [(4, "Stage4:precheck"), (2, "Stage4:not-written"),
                                       (5, "Stage4:not-written")])
def test_g9_not_written_codes_skip_stage5(tmp_path, code, mark):
    rc, out, stage5, diag = _run_diag(tmp_path, code)
    assert rc == 1 and mark in out and not stage5
    assert "Stage4:pending" not in out and not diag.exists()


@pytest.mark.parametrize("code", [6, 1, 3, 9, 128, 130, 143])
def test_g9_pending_codes_skip_stage5_and_run_the_diagnostic(tmp_path, code):
    rc, out, stage5, diag = _run_diag(tmp_path, code)
    assert rc == 1 and "Stage4:pending" in out and not stage5
    assert "Stage4:publish" not in out
    assert diag.exists() and diag.read_text() == "status --json"


def test_g9_record_failure_still_runs_stage5(tmp_path):
    rc, out, stage5, diag = _run_diag(tmp_path, 7)
    assert rc == 1 and "Stage4:record" in out and stage5
    assert not diag.exists()


def test_g9_success_has_no_diagnostic(tmp_path):
    rc, out, stage5, diag = _run_diag(tmp_path, 0)
    assert rc == 0 and stage5 and not diag.exists()


@pytest.mark.parametrize("pin,diag_rc", [("ok", 3), ("missing", 0), ("unreadable", 0)])
def test_g9_a_failing_diagnostic_does_not_change_the_verdict(tmp_path, pin, diag_rc):
    rc, out, stage5, diag = _run_diag(tmp_path, 6, pin=pin, diag_rc=diag_rc)
    assert rc == 1 and "Stage4:pending" in out and not stage5
    assert "Stage4:publish" not in out
    if pin == "ok":
        assert diag.exists()
        assert f"rc={diag_rc}" in out
    assert "诊断不可用" in out


def test_the_docs_site_sync_stage_is_gone(tmp_path):
    assert "docs-sync" not in SCRIPT.read_text()


def test_an_unknown_publish_failure_skips_stage5(tmp_path):
    rc, out, stage5 = _run(tmp_path, publish_rc=1)
    assert rc == 1 and "Stage4:pending" in out and not stage5


def test_an_analysis_failure_still_publishes_and_checks(tmp_path):
    rc, out, stage5 = _run(tmp_path, analyze_rc=1)
    assert rc == 1 and "Stage3:analyze" in out and stage5


def test_articles_left_untagged_are_logged_not_alerted(tmp_path):
    rc, out, stage5 = _run(tmp_path, tag_rc=1)
    assert rc == 0 and "left some articles untagged" in out and stage5


def test_a_tagging_stop_alerts_but_the_page_is_still_published(tmp_path):
    rc, out, stage5 = _run(tmp_path, tag_rc=2)
    assert rc == 1 and "Stage3b:tag" in out and stage5


def test_tagging_runs_even_when_analysis_failed(tmp_path):
    rc, out, _ = _run(tmp_path, analyze_rc=1, tag_rc=2)
    assert "Stage3:analyze" in out and "Stage3b:tag" in out


def test_a_date_refinement_failure_only_warns(tmp_path):
    rc, out, stage5 = _run(tmp_path, refine_rc=1)
    assert rc == 0 and "Stage 1b (date refinement) failed" in out and stage5
