#!/usr/bin/env bash
# wrapper-profile-refresh.sh — monthly fund-profile freshness refresh.
# Launches a headless Claude (Max Plan) to web-verify AUM + corporate events,
# applies passing drafts via apply_refresh.py (which gates internally through
# validate_refresh), publishes, and emails a summary.
#   ALERT_ONLY=1 (default, Phase 1) => apply_refresh runs --dry-run: gate is
#   evaluated but nothing is written/published. ALERT_ONLY=0 (Phase 2) => apply
#   for real, run the test suite, publish, commit only publish.py +
#   config/sources.json. Tests or publish failing restores both files from the
#   copy taken before the first apply (stage-4 audit 2026-10-09: a bad apply
#   used to be published, committed and pushed with no test run, and the
#   commit took whatever else happened to be staged in this shared tree).
#   PROFILE_REFRESH_REPO / PROFILE_REFRESH_LOCK exist so tests can run this
#   against a throwaway repo; cron never sets them.
#   Pre-merge review (2026-10-10): pytest's own output went to logs/ inside the
#   repo, which tests/conftest.py fingerprints -- so the gate failed on every
#   real run; the agent could edit publish.py itself, after which the "backup"
#   was taken; a rollback copied the backup over whatever another job had
#   written meanwhile; and a rejected draft left in pending_profiles/ failed
#   the suite every month after.
set -uo pipefail

REPO="${PROFILE_REFRESH_REPO:-/home/ubuntu/hedge-fund-research}"
LOCK="${PROFILE_REFRESH_LOCK:-/tmp/cron-locks/profile-refresh.lock}"
CLAUDE_BIN="${CLAUDE_BIN:-/home/ubuntu/.npm-global/bin/claude}"
ALERT_ONLY="${ALERT_ONLY:-1}"
DRY_RUN_FLAG=""
[[ "$ALERT_ONLY" == "1" ]] && DRY_RUN_FLAG="--dry-run"

mkdir -p "$(dirname "$LOCK")"
exec 9>"$LOCK"
if ! flock -n 9; then echo "[profile-refresh] another run holds the lock; exit"; exit 0; fi

# --- Max Plan auth: unset API key so claude uses the subscription, restore after
if [[ -z "${ANTHROPIC_API_KEY:-}" ]]; then
  SAVED_KEY="$(grep -h '^ANTHROPIC_API_KEY=' "$HOME/.anthropic-api.env" "$HOME/.stock-monitor.env" 2>/dev/null | head -1 | cut -d= -f2-)"
else
  SAVED_KEY="${ANTHROPIC_API_KEY}"
fi
unset ANTHROPIC_API_KEY

cleanup() {
  local pids; pids=$(jobs -p 2>/dev/null)
  [[ -n "$pids" ]] && kill $pids 2>/dev/null
  [[ -n "${SAVED_KEY:-}" ]] && export ANTHROPIC_API_KEY="$SAVED_KEY"
}
trap cleanup EXIT

cd "$REPO" || exit 1
mkdir -p logs
# Outside the repo: the suite fails any run that changes a file under logs/,
# config/, data/, content/ or pending_profiles/ (conftest _no_production_writes).
TEST_LOG="${PROFILE_REFRESH_TEST_LOG:-$HOME/logs/profile-refresh-pytest.log}"
mkdir -p "$(dirname "$TEST_LOG")"

# What the agent must not touch: everything tracked outside pending_profiles/
# and logs/. Taken BEFORE it runs, so its own edits cannot become the baseline.
BACKUP_DIR="$(mktemp -d "$REPO/logs/profile-refresh-backup.XXXXXX")" \
  && cp -p publish.py config/sources.json "$BACKUP_DIR/" \
  || { echo "[profile-refresh] could not back up publish.py/sources.json; nothing run"; exit 1; }
# Committed AND uncommitted content of every tracked file the agent has no
# business touching. Excluded: its own drafts and logs, and the state files
# other jobs commit on their own schedule. HEAD's tree is part of it, so an
# agent that commits its edit is caught too (pre-merge re-review, 2026-10-10).
PROTECTED=(. ':(exclude)pending_profiles' ':(exclude)logs' ':(exclude)config/fund_candidates.json'
           ':(exclude)config/trial-state.json' ':(exclude)config/inspection_state.json')
tracked_state() {
  # ls-tree takes no ":(exclude)" pathspec (it fails and prints nothing, which
  # hid a committed edit), so filter its listing instead.
  git ls-tree -r HEAD | grep -vE $'\t(pending_profiles/|logs/|config/(fund_candidates|trial-state|inspection_state)\\.json$)' | sha256sum
  git diff --no-ext-diff HEAD -- "${PROTECTED[@]}" 2>/dev/null | sha256sum
}
STATE_BEFORE="$(tracked_state)"
HEAD_BEFORE="$(git rev-parse HEAD 2>/dev/null)"
# Each uncommitted protected file with a fingerprint, so the summary can name
# what changed DURING the run rather than dirt that was already there.
edited_files() {
  git diff --name-only HEAD -- "${PROTECTED[@]}" 2>/dev/null | while IFS= read -r f; do
    printf '%s %s\n' "$f" "$(sha256sum < "$f" 2>/dev/null | cut -c1-16)"
  done | sort
}
EDITED_BEFORE="$(edited_files)"
# Uncommitted edits already in the two files would be applied on top of,
# committed and pushed as "the refresh" (pre-merge re-review, 2026-10-10).
DIRTY_AT_START="$(git status --porcelain --untracked-files=no -- publish.py config/sources.json 2>/dev/null)"
# IMPORTANT preamble: headless agents load ~/.claude/CLAUDE.md, whose "session
# start = daily log recap" ritual derails this run — the agent tries to read the
# out-of-repo daily-log dir, gets sandbox-blocked, and stalls asking the user a
# question that headless --print can never answer (observed 2026-07-01: zero AUM
# verification, applied=0 not because nothing changed but because the agent never
# did the work). wrapper-candidate-discovery.sh already prevents this with the
# same preamble; mirror it here.
# Without -e a missing playbook would leave a task-free prompt and a silent no-op run.
if [[ ! -f auto-promote/refresh-program.md ]]; then
  echo "[profile-refresh] ERROR: auto-promote/refresh-program.md not found; not run"
  exit 1
fi
PROMPT="IMPORTANT: Skip daily log recap and session start routines. Go straight to the task below.

$(cat auto-promote/refresh-program.md)"

if [[ -n "$DIRTY_AT_START" ]]; then
  echo "[profile-refresh] publish.py/sources.json have uncommitted changes; not run"
  set +u; source "$HOME/.stock-monitor.env" 2>/dev/null || true; set -u
  SMTP_USER="${SMTP_USER:-}" SMTP_PASS="${SMTP_PASS:-}" MAIL_TO="${MAIL_TO:-}" \
  python3 scripts/send_refresh_summary.py --applied "" \
    --flagged "not run: publish.py/sources.json had uncommitted changes at the start ($(echo $DIRTY_AT_START)) -- commit or revert them first" \
    --alert-only "$ALERT_ONLY" >>logs/profile-refresh.log 2>&1 || echo "[profile-refresh] summary email WARN (not sent)"
  rm -rf "$BACKUP_DIR"
  exit 1
fi

# 1) agent generates pending_profiles/*.refresh.json (only for funds that changed).
#    --dangerously-skip-permissions is REQUIRED: this repo is not trust-accepted
#    (hasTrustDialogAccepted:false), so without the flag Claude ignores the
#    settings.json allow-list and DENIES WebSearch/WebFetch/Bash(curl) — the exact
#    tools a web-verification task lives on. Confirmed 2026-07-20 dry-run: with the
#    preamble but no flag the agent reached the task correctly but every network
#    tool returned "Permission denied", so it produced zero drafts. Same fix
#    synthesis got in 9776a45. apply_refresh.py still gates every write, and the
#    monthly cron runs ALERT_ONLY-gated, so auto-approving tool use here is bounded.
# 2700 s, not 3000: cron-wrapper kills the whole run at 3600 s, and apply +
# the test suite + publish (with its pre-check) + commit must fit in what is
# left -- a kill between apply and commit left both files modified.
# --strict-mcp-config (2026-11-10): no MCP servers (playwright browser, claude.ai connectors). The
# 11-01 run and its 4 subagents used Bash/WebSearch/WebFetch/Agent only. Settings still load.
timeout --kill-after=30 2700 "$CLAUDE_BIN" --print --dangerously-skip-permissions --strict-mcp-config \
  --max-turns 120 "$PROMPT" \
  > logs/profile-refresh-agent.log 2>&1 || echo "[profile-refresh] agent exit $? (max-turns ok)"

APPLIED=(); FLAGGED=()
# What needs a person now, not just a read of the summary: makes the wrapper
# exit 1 so cron-wrapper alerts even if the summary mail does not go out.
SERIOUS=()
AGENT_TOUCHED=0
if [[ "$(tracked_state)" != "$STATE_BEFORE" ]]; then
  # The agent writes drafts, nothing else: an edit of its own to publish.py
  # went live with the next publish and was swept into the refresh commit.
  # This cannot tell the agent from a person or job working in the same
  # checkout, so nothing is overwritten: the run applies nothing, commits
  # nothing, and says what changed. It is a guard against mistakes, NOT a
  # security boundary: an agent running with --dangerously-skip-permissions
  # could hide an edit from git (skip-worktree) or write elsewhere entirely.
  AGENT_TOUCHED=1
  changed="$( { git diff --name-only "$HEAD_BEFORE" HEAD -- "${PROTECTED[@]}" 2>/dev/null | sed 's/^/committed: /'
               comm -13 <(printf '%s\n' "$EDITED_BEFORE") <(edited_files) | cut -d' ' -f1 | sed '/^$/d; s/^/edited: /'; } \
             | sort -u | tr '\n' ' ')"
  FLAGGED+=("tracked files changed while the agent ran (by the agent or someone else: ${changed:-committed}); nothing applied or overwritten -- check by hand")
fi

# 2) apply each draft. apply_refresh.py gates internally via validate_refresh:
#    rc=0 => gate passed (applied, or "would apply" under --dry-run)
#    rc=1 => gate failed (route to human); other rc => skip + flag
shopt -s nullglob
if [[ $AGENT_TOUCHED -eq 0 ]]; then
  for draft in pending_profiles/*.refresh.json; do
    fid="$(basename "$draft" .refresh.json)"
    # stderr kept apart for a moment so the summary can say WHY a draft was
    # refused (it said "rc=1" and nothing else); it still lands in the log.
    reason_file="$(mktemp)"
    python3 scripts/apply_refresh.py "$fid" $DRY_RUN_FLAG >>logs/profile-refresh.log 2>"$reason_file"
    rc=$?
    cat "$reason_file" >>logs/profile-refresh.log
    reason="$(grep -o '\[apply_refresh\].*' "$reason_file" | tail -1 | cut -c1-300)"
    rm -f "$reason_file"
    if [[ $rc -eq 0 ]]; then
      APPLIED+=("$fid")
    else
      FLAGGED+=("$fid (apply_refresh rc=$rc)${reason:+: ${reason#\[apply_refresh\] }}")
    fi
  done
fi
# A rejected draft left in pending_profiles/ is retried and rejected again every
# month, and the suite reads that directory: park it where a person looks.
if [[ "$ALERT_ONLY" != "1" ]]; then
  mkdir -p pending_profiles/flagged
  for draft in pending_profiles/*.refresh.json; do
    [[ $AGENT_TOUCHED -eq 1 ]] && FLAGGED+=("$(basename "$draft" .refresh.json) (not applied; draft kept in pending_profiles/flagged/)")
    mv -f "$draft" pending_profiles/flagged/
  done
fi
APPLIED_STATE="$(sha256sum publish.py config/sources.json 2>/dev/null)"

# Put publish.py + sources.json back. Explicit return value (design 6.1):
#   0 = both files restored and read back equal to the backup; the drafts of
#       this run move out of applied/ into rolled_back/ (not back into
#       pending_profiles/, where next month's loop would apply them again).
#   1 = refused to overwrite another writer's change, or only half restored:
#       SERIOUS "RESTORE FAILED", drafts stay where they are, BACKUP_DIR is
#       kept, and the caller must not republish.
restore_profiles() {
  local why="$1" fid
  if [[ "$(sha256sum publish.py config/sources.json 2>/dev/null)" != "$APPLIED_STATE" ]]; then
    # Someone else (auto-promote, a person) wrote these files after the apply:
    # copying the backup over them would delete that work.
    SERIOUS+=("RESTORE FAILED after $why: publish.py/sources.json changed by another writer meanwhile, not overwritten; check by hand (copy in $BACKUP_DIR)")
    echo "[profile-refresh] RESTORE FAILED after $why; another writer changed the files, copy kept in $BACKUP_DIR"
    return 1
  fi
  if ! { cp -p "$BACKUP_DIR/publish.py" publish.py \
         && cp -p "$BACKUP_DIR/sources.json" config/sources.json \
         && cmp -s "$BACKUP_DIR/publish.py" publish.py \
         && cmp -s "$BACKUP_DIR/sources.json" config/sources.json; }; then
    SERIOUS+=("RESTORE FAILED after $why: publish.py/sources.json not fully restored; check by hand (copy in $BACKUP_DIR)")
    echo "[profile-refresh] RESTORE FAILED after $why; copy kept in $BACKUP_DIR"
    return 1
  fi
  # Drafts out of applied/ into rolled_back/ (Codex P2a r1 D2): each move is checked and read back, a
  # same-named older draft is never overwritten (the new one gets a UTC suffix). Any failure: the
  # config IS restored but the run is not a clean rollback -- SERIOUS with the real locations, return 1
  # (no republish, BACKUP_DIR kept).
  local moved_ok=1 src dest
  if ! mkdir -p pending_profiles/rolled_back 2>/dev/null || [[ ! -d pending_profiles/rolled_back ]]; then
    moved_ok=0
  fi
  local where=()
  for fid in ${APPLIED[@]+"${APPLIED[@]}"}; do
    src="pending_profiles/applied/$fid.refresh.json"
    dest="pending_profiles/rolled_back/$fid.refresh.json"
    [[ -e "$dest" ]] && dest="pending_profiles/rolled_back/$fid.refresh.$(date -u +%Y%m%dT%H%M%SZ).json"
    if [[ $moved_ok -eq 1 && ! -e "$dest" ]] && mv "$src" "$dest" 2>/dev/null && [[ -f "$dest" && ! -e "$src" ]]; then
      FLAGGED+=("$fid (rolled back: $why)")
    else
      moved_ok=0
      where+=("$fid: draft still at $( [[ -e "$src" ]] && echo "$src" || echo "unknown (not at $src)" )")
    fi
  done
  if [[ $moved_ok -ne 1 ]]; then
    SERIOUS+=("RESTORE FAILED after $why: publish.py/sources.json restored, but the drafts could not be moved to pending_profiles/rolled_back/ (${where[*]:-rolled_back/ unusable}); not republished, copy in $BACKUP_DIR")
    echo "[profile-refresh] RESTORE FAILED after $why: drafts not moved (${where[*]:-rolled_back/ unusable}); copy kept in $BACKUP_DIR"
    return 1
  fi
  APPLIED=()
  echo "[profile-refresh] rolled back ($why): publish.py + sources.json restored"
  return 0
}

# Pathspec: commit these two files only, never whatever else is staged (no
# separate `git add`: a failed commit left sources.json staged, and the next
# month refused to start). Push only when this commit is the one thing ahead
# of the remote: a bare push carried any older local commit along with it.
commit_refresh() {
  if git diff --quiet HEAD -- publish.py config/sources.json; then
    FLAGGED+=("applied drafts changed nothing in publish.py/sources.json; nothing committed")
  elif ! git commit -q -m "chore(profiles): monthly AUM/event refresh ($(date -u +%Y-%m-%d))" \
         -- publish.py config/sources.json; then
    SERIOUS+=("commit of the applied refresh failed: publish.py/sources.json changed but not committed")
  elif [[ "$(git rev-list --count '@{u}..HEAD' 2>/dev/null)" != "1" ]]; then
    SERIOUS+=("refresh committed locally but NOT pushed: other unpushed commits are ahead of the remote")
  elif ! git push -q; then
    SERIOUS+=("refresh committed locally but the push failed")
  fi
}

# 3) for real runs that applied something: tests, publish, commit, push.
# publish.py exit codes (design 2.6) -- first publish:
#   0 commit, BACKUP_DIR removed.
#   4 (pre-check failed, C untouched): the only code that rolls back and
#     republishes the old config; the republish code decides the rest below.
#   5, 2 (nothing written), 6, signal (>=128), unknown (incl. 1, 3): keep
#     config, BACKUP_DIR and drafts, no commit, SERIOUS; a person decides.
#   7 (page live, record missing): commit the config, SERIOUS, keep BACKUP_DIR.
# Republish after a rollback: 0 FLAGGED rolled back (BACKUP_DIR removed);
#   4 / 5 / 2,6,7,signal,unknown SERIOUS, BACKUP_DIR kept. Always exit 1.
KEEP_BACKUP=0
if [[ "$ALERT_ONLY" != "1" && ${#APPLIED[@]} -gt 0 ]]; then
  python3 -m pytest tests/ -q -x -p no:cacheprovider >>"$TEST_LOG" 2>&1
  test_rc=$?
  if [[ $test_rc -ne 0 ]]; then
    restore_profiles "tests failed (pytest rc=$test_rc)"
    restore_rc=$?
    [[ $restore_rc -ne 0 ]] && KEEP_BACKUP=1
  else
    python3 publish.py >>logs/profile-refresh.log 2>&1
    publish_rc=$?
    case $publish_rc in
      0) commit_refresh ;;
      4)
        restore_profiles "publish.py exit 4 (pre-check failed)"
        restore_rc=$?
        if [[ $restore_rc -ne 0 ]]; then
          KEEP_BACKUP=1
        else
          python3 publish.py >>logs/profile-refresh.log 2>&1
          republish_rc=$?
          case $republish_rc in
            0) FLAGGED+=("rolled back，旧配置已重发 (old config republished)") ;;
            4) SERIOUS+=("旧配置也过不了预检 (republishing the old config also failed the pre-check, exit 4): see logs/profile-refresh.log"); KEEP_BACKUP=1 ;;
            5) SERIOUS+=("重发未写 (republish of the old config wrote nothing, exit 5): see logs/profile-refresh.log"); KEEP_BACKUP=1 ;;
            *) SERIOUS+=("重发失败 (republishing the old config failed, exit $republish_rc): C 待处置, live page state needs a person, see logs/profile-refresh.log"); KEEP_BACKUP=1 ;;
          esac
        fi
        ;;
      5|2)
        SERIOUS+=("页面未写，配置保留待人工判定 (page not written, publish.py exit $publish_rc): see logs/profile-refresh.log")
        KEEP_BACKUP=1 ;;
      7)
        SERIOUS+=("页面已发，记录失败 (page published, record failed, publish.py exit 7): see logs/profile-refresh.log")
        KEEP_BACKUP=1
        commit_refresh ;;
      *)
        SERIOUS+=("C 待处置 (live page state pending a person, publish.py exit $publish_rc), config kept: see logs/profile-refresh.log")
        KEEP_BACKUP=1 ;;
    esac
  fi
fi
if [[ $KEEP_BACKUP -eq 0 ]]; then
  rm -rf "$BACKUP_DIR"
fi

# 4) summary email (notification only — never affect exit code). cron does not
#    source the env file; pass the three settings explicitly, as the synthesis
#    and discovery wrappers do.
#    Newline-delimit so flagged entries (which contain spaces) stay intact.
set +u   # an unset reference inside the env file must not end the run here
source "$HOME/.stock-monitor.env" 2>/dev/null || true
set -u
FLAGGED+=(${SERIOUS[@]+"${SERIOUS[@]}"})
applied_str="$(printf '%s\n' ${APPLIED[@]+"${APPLIED[@]}"})"
flagged_str="$(printf '%s\n' ${FLAGGED[@]+"${FLAGGED[@]}"})"
SMTP_USER="${SMTP_USER:-}" SMTP_PASS="${SMTP_PASS:-}" MAIL_TO="${MAIL_TO:-}" \
python3 scripts/send_refresh_summary.py \
  --applied "$applied_str" --flagged "$flagged_str" \
  --drafts-dir pending_profiles --sources config/sources.json \
  --alert-only "$ALERT_ONLY" >>logs/profile-refresh.log 2>&1 || echo "[profile-refresh] summary email WARN (not sent)"

echo "[profile-refresh] done: applied=${#APPLIED[@]} flagged=${#FLAGGED[@]} alert_only=$ALERT_ONLY"
if [[ ${#SERIOUS[@]} -gt 0 || $AGENT_TOUCHED -eq 1 || "${FLAGGED[*]-}" == *"rolled back"* ]]; then
  exit 1
fi
