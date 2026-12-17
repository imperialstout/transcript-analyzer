#!/bin/bash
# Wrapper for scheduled runs of the transcript analyzer. Designed to be invoked
# by launchd every N minutes. Stays silent on no-op runs; fires a macOS banner
# when something actually happened (analyses written, or failures).

set -uo pipefail

# Derive repo root from the script's own location so this works wherever the
# repo lives, without hardcoded paths.
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT" || { echo "ERROR: cannot cd to $REPO_ROOT"; exit 1; }

VENV_PYTHON="$HOME/.venvs/transcript-analyzer/bin/python"
LOG_DIR="$HOME/Library/Logs"
LOG_FILE="$LOG_DIR/transcript-analyzer.log"
LAST_RUN="$LOG_DIR/transcript-analyzer-last.log"
NOTIFY="$(cd "$(dirname "$0")" && pwd)/notify.sh"

mkdir -p "$LOG_DIR"

# Concurrency guard. Analyses take 3+ min and launchd fires every 30 min, but
# manual `python -m analyzer` runs can overlap with a scheduled tick — when
# they do, both pay Claude for the same transcript and the loser collides on
# the source-file move. `mkdir` is atomic, dependency-free, and portable.
LOCK_DIR="$HOME/Library/Caches/transcript-analyzer.lock"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    echo "[$(date -Iseconds)] another run in progress (lock at $LOCK_DIR); skipping" >> "$LOG_FILE"
    exit 0
fi
trap 'rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT

if [[ ! -x "$VENV_PYTHON" ]]; then
    echo "[$(date -Iseconds)] ERROR: venv python not found at $VENV_PYTHON" >> "$LOG_FILE"
    exit 1
fi

# Capture this run's output separately so we can parse it; also tee to the
# rolling log for forensic browsing.
{
    echo "----- $(date -Iseconds) -----"
    "$VENV_PYTHON" -u -m analyzer 2>&1
    echo "exit=$?"
} | tee "$LAST_RUN" >> "$LOG_FILE"

# Parse the summary line. Notify only when something actually happened.
SUMMARY=$(grep -E "^All done\." "$LAST_RUN" | tail -1)
if [[ -n "$SUMMARY" ]]; then
    SUCCEEDED=$(echo "$SUMMARY" | sed -nE 's/.*([0-9]+) succeeded.*/\1/p')
    FAILED=$(echo "$SUMMARY" | sed -nE 's/.*([0-9]+) failed.*/\1/p')
    SUCCEEDED=${SUCCEEDED:-0}
    FAILED=${FAILED:-0}
    if [[ "$SUCCEEDED" -gt 0 || "$FAILED" -gt 0 ]]; then
        TITLE="Transcript Analyzer"
        BODY="$SUMMARY"
        if [[ "$FAILED" -gt 0 ]]; then
            TITLE="Transcript Analyzer — $FAILED failed"
            # Surface terminal failure reasons in the banner so Brad doesn't
            # have to open the log to find which file/why. Catches both the
            # notes pipeline (`  [notes] file.gdoc: reason`) and the transcript
            # pipeline (`  [1/1] FAILED: ExceptionType: message`).
            # Quarantine notices (`PERSONAL scope: quarantined <title>`) also match
            # `[notes] .+:` and carry a personal title — never let them reach a banner.
            FAIL_DETAILS=$(grep -E "^[[:space:]]*(\[notes\] .+:|\[[0-9]+/[0-9]+\] FAILED:)" "$LAST_RUN" \
                | grep -v -e 'PERSONAL scope' -e 'quarantined' \
                | sed -E -e 's/^[[:space:]]*\[notes\] //' -e 's/^[[:space:]]*\[[0-9]+\/[0-9]+\] //' \
                | head -3)
            if [[ -n "$FAIL_DETAILS" ]]; then
                BODY="$FAIL_DETAILS"
            fi
        fi
        # Clicking opens this run's output (bin/notify.sh; never fatal).
        "$NOTIFY" "$TITLE" "$BODY" "$LAST_RUN" "" "transcript-analyzer"
    fi

    # Triage alert notification — separate, more urgent banner when this run
    # produced new pending alerts. Distinct title so it stands out.
    ALERT_COUNT=$(echo "$SUMMARY" | grep -oE '[0-9]+ triage alert' | grep -oE '[0-9]+' || true)
    ALERT_COUNT="${ALERT_COUNT//[^0-9]/}"
    ALERT_COUNT="${ALERT_COUNT:-0}"
    if [[ "$ALERT_COUNT" -gt 0 ]]; then
        ALERT_BODY="$ALERT_COUNT item$([ "$ALERT_COUNT" -gt 1 ] && echo 's require' || echo ' requires') your attention. Open the dashboard or run /morning-brief."
        # Clicking opens the dashboard (only answers if `python -m analyzer ui` is running).
        "$NOTIFY" "⚠ Triage Alert" "$ALERT_BODY" "http://localhost:7070" "Basso" "transcript-analyzer-triage"
    fi
else
    # No summary line means the script crashed before completion. Always notify.
    "$NOTIFY" "Transcript Analyzer — error" "Run did not complete cleanly. Click to open the log." "$LOG_FILE" "Basso" "transcript-analyzer"
fi
# Status of the notification block above; this script's exit status.
NOTIFY_RC=$?

# Calendar probe (card R4). EventKit access under launchd is unverified, and this is the only
# place that runs in launchd's context before inline speaker resolution exists. Records the
# verdict to calendar-health.json (shown on /speakers); logs only when it is not ok. Bounded
# by calendar_fetch's own 30s timeout; never alters this script's exit status.
PROBE_OUT=$("$VENV_PYTHON" -m analyzer calendar-probe --days 0 --source launchd --quiet-ok 2>&1) || \
    printf '[%s] calendar-probe (launchd) not ok:\n%s\n' "$(date -Iseconds)" "$PROBE_OUT" >> "$LOG_FILE"

# State snapshot (card R1). Best-effort and bounded: a hung Drive mount must not hold the
# lock dir above, so give it 2 minutes and move on. Never alters this script's exit status.
if [[ -f "$SCRIPT_DIR/backup_state.py" ]]; then
    "$VENV_PYTHON" "$SCRIPT_DIR/backup_state.py" >> "$LOG_FILE" 2>&1 &
    BACKUP_PID=$!
    for _ in $(seq 1 120); do
        kill -0 "$BACKUP_PID" 2>/dev/null || break
        sleep 1
    done
    if kill -0 "$BACKUP_PID" 2>/dev/null; then
        kill "$BACKUP_PID" 2>/dev/null
        # A process stuck on the mount may ignore TERM; `wait` below must not hang on it.
        for _ in 1 2 3 4 5; do
            kill -0 "$BACKUP_PID" 2>/dev/null || break
            sleep 1
        done
        kill -9 "$BACKUP_PID" 2>/dev/null
    fi
    wait "$BACKUP_PID" 2>/dev/null
fi
exit "$NOTIFY_RC"
