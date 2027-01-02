# GMIA on the Mac Mini (T7–T9)

The Mini runs the fetch half of the nightly pipeline and four checks, and hands
the results to EC2. Rules: `docs/mini-migration/TASKBOOK.md`; wire format:
`docs/mini-migration/HANDOFF_CONTRACT.md`; code: `mini_handoff.py`,
`gmia_compliance.py`.

## Schedule (launchd, America/Vancouver = UTC−7 all year since 2026-11-01)

| Job | Vancouver | BJT | Command |
|---|---|---|---|
| com.gmia.nightly-test | daily 12:30 | 03:30 | `mini_handoff.py nightly-test` |
| com.gmia.fetch | daily 12:45 | 03:45 | `mini_handoff.py fetch` (stages 0/1/1b/2, 32 min budget, batch before 04:25) |
| com.gmia.fetcher-health | daily 13:30 | 04:30 | `mini_handoff.py health` |
| com.gmia.candidate-assist | daily 14:10 | 05:10 | `mini_handoff.py candidate-assist` (pages EC2 was refused, DISCOVERY-FALLBACK §4.1③; 30 navigations, 1500 s) |
| com.gmia.content-audit | Sat 15:05 | Sun 06:05 | `mini_handoff.py content-audit` |
| com.gmia.ab-gate | Sun 16:20 | Mon 07:20 | `mini_handoff.py ab-gate` |

Each job sets `GMIA_COMPLIANT=1 GMIA_HEADFUL=1 GMIA_RUN_ENV=mini`; `fetch` and
every task refuse to run without `GMIA_COMPLIANT=1`. The browser opens a window,
so the jobs load only in the logged-in desktop session (`LimitLoadToSessionType
Aqua`; the Mini logs in automatically).

## One-time setup (each step needs the user's approval in the Mini session)

1. `~/gmia-env`: Python 3.12 venv with `requirements.txt` + pytest, Chromium in
   `~/gmia-env/browsers` (done 12-20).
2. `git clone` this repository to `~/gmia-mini/repo` (the launcher; stages run
   `git archive` of `GMIA_CODE_REF`, default `origin/main`, never the work tree).
3. A dedicated SSH key `~/gmia-env/keys/gmia-mini` (600); the user registers its
   public half on EC2 with the forced command (HANDOFF_CONTRACT §1).
4. MSCI reader details: `~/gmia-env/msci/msci_form.local.json`, mode 600, put
   there by the user (§8-3). The pause marker and form lock live next to it.
5. `mkdir -p ~/gmia-mini/logs` (launchd opens the log files before the job starts), then
   install the plists: replace `__HOME__` and `__EC2_USER_AT_HOST__` in
   `mini/launchd/*.plist.in`, copy to `~/Library/LaunchAgents/`, `launchctl
   bootstrap gui/$(id -u) <plist>`.

Before step 5, the first real check: a launchd job that opens a headful
Chromium on about:blank (TASKBOOK §2 lists it as unverified).

## Which code runs

- The launcher (`mini_handoff.py` itself, which holds the batch format) runs
  from the work tree of `~/gmia-mini/repo`. `git fetch` does not move it:
  updating the launcher is a deliberate `git pull` there, with the user's OK.
- The stages and tasks run `git archive` of `GMIA_CODE_REF`. Default
  `origin/main`; during the shadow trial, before this branch is merged, set
  it to `origin/feat/mini-handoff-mini` in the plists.
- `config/sources.json`, `config/fund_candidates.json`, `data/articles.jsonl`,
  `data/ab-gate.jsonl` always come from EC2's snapshot; a task whose file is
  missing from the snapshot stops instead of using the repository's copy.

## Known limits

- Stage 2 (`fetch_content.py`) rewrites the store once, at the end. A night
  cut at the 32-minute budget therefore sends stage 1's new rows but none of
  stage 2's bodies; the files it wrote stay in the run directory unused and
  the articles are fetched again the next night.
- Compliance mode keeps no MSCI session, so each gated paper is a form
  submission (with the 72-hour pause after any failure, shared by stage 2,
  the health probe and the content audit).

## Log names and the jobs board
The jobs board (jobs-board, collected from the MacBook Air every 30 min) takes a
job's last run from its launchd log and from every file in that folder whose
name contains the last part of the job's label. `fetch` is a substring of
`fetcher-health`, so the health job logs to `launchd-site-health.log` and the
task logs go to `logs/tasks/`: no file in `logs/` other than the fetch job's own
contains "fetch" (a fetch that did not run must not look alive).

A run that exits non-zero ends its launchd log with one `reason: ...` line
(at most 100 characters, a URL cut to its host), which the board shows under a
red job (jobs-board PR #21; user 12-21): the failed stage or a receipt that did
not reach EC2, plus the last lines of the stage log that say what went wrong
(`✗`, `FAILED`, `[ERROR]`, an exception, pytest's "N failed").

## Working tree (`~/gmia-mini`)

`snapshots/` verified EC2 snapshots · `content-mirror/` EC2's content/ ·
`runs/<snapshot>/` one fetch run (kept 3 days after it is sealed) ·
`outbox/` batches until EC2 acknowledges them (re-sent on every run, never
given up; a WARN line once EC2 has answered on 3 nights without importing one) · `reports/` receipts until EC2 answers OK
(refused ones go to `reports-refused/`) · `state/` locks, push counts ·
`logs/` one log per run.

A run that dies (power cut, reboot) is left `running`, and a run whose stage
1 or 2 failed is marked `failed` (EC2 skips that night's main batch, §4.3).
The next `fetch` first seals what either saved into a `recovery` batch.

## Rollback

`launchctl bootout gui/$(id -u)/com.gmia.<job>` for all five, then check no
`mini_handoff.py` or Chromium is left (`pgrep -fl mini_handoff`). EC2's side:
HANDOFF_CONTRACT §7.
