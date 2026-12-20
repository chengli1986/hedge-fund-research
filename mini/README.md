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
5. Install the plists: replace `__HOME__` and `__EC2_USER_AT_HOST__` in
   `mini/launchd/*.plist.in`, copy to `~/Library/LaunchAgents/`, `launchctl
   bootstrap gui/$(id -u) <plist>`.

Before step 5, the first real check: a launchd job that opens a headful
Chromium on about:blank (TASKBOOK §2 lists it as unverified).

## Working tree (`~/gmia-mini`)

`snapshots/` verified EC2 snapshots · `content-mirror/` EC2's content/ ·
`runs/<snapshot>/` one fetch run (kept 3 days after it is sealed) ·
`outbox/` batches until EC2 acknowledges them (re-sent nightly, parked after 7
tries in `outbox-parked/`) · `reports/` receipts until EC2 answers OK
(refused ones go to `reports-refused/`) · `state/` locks, A/B history ·
`logs/` one log per run.

A run that dies (power cut, reboot) is left `running`; the next `fetch`
first seals what it saved into a `recovery` batch.

## Rollback

`launchctl bootout gui/$(id -u)/com.gmia.<job>` for all five, then check no
`mini_handoff.py` or Chromium is left (`pgrep -fl mini_handoff`). EC2's side:
HANDOFF_CONTRACT §7.
