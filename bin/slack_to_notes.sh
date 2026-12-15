#!/bin/bash
# slack_to_notes.sh — prepend date/workstream/type/covers headers to clipboard
# content and write as a .md note into the transcript-analyzer notes inbox.
#
# Usage: copy Slack Canvas content, then run this script (or invoke via Shortcut).
#   slack_to_notes.sh [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--force]
#
#   --to     last day the summary covers. Default: today on a weekday from
#            15:00, else the previous workday (Mon -> Fri, Sat/Sun -> Fri).
#   --from   first day covered. Default: the day after the newest Slack
#            summary already in the notes folder (incl. _Processed), else --to.
#            Never later than an explicit --to.
#   --force  overwrite an existing note of the same name.
#
# The resulting file is picked up by notes_intake on the next Run Analysis.

set -euo pipefail

ENV_FILE="$HOME/.config/transcript-analyzer/.env"
MAX_SPAN_DAYS=31
SAME_DAY_HOUR=15

die() {
    echo "slack_to_notes: $*" >&2
    exit 1
}

# Month names must parse/format in English regardless of the user's locale.
_date() { LC_ALL=C date "$@"; }

# Epoch at local noon, so adding whole days never crosses a DST-shifted midnight.
_epoch() { _date -j -f "%Y-%m-%d %H:%M:%S" "$1 12:00:00" "+%s" 2>/dev/null; }
_iso_of() { _date -j -r "$1" "+%Y-%m-%d"; }
_add_days() { _iso_of $(( $(_epoch "$1") + $2 * 86400 )); }

_valid_iso() {
    local d="$1" e
    [[ "$d" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || return 1
    # BSD date normalizes impossible dates (Feb 30 -> Mar 2); a round trip catches it.
    e=$(_epoch "$d") || return 1
    [ "$(_iso_of "$e")" = "$d" ]
}

_check_date_arg() {
    local flag="$1" val="$2"
    [[ "$val" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || die "$flag: expected YYYY-MM-DD, got '$val'"
    _valid_iso "$val" || die "$flag: not a valid date: $val"
}

FROM=""
TO=""
FORCE=0
while [ $# -gt 0 ]; do
    case "$1" in
        --from) [ $# -ge 2 ] || die "--from needs a value (YYYY-MM-DD)"; FROM="$2"; shift 2 ;;
        --to) [ $# -ge 2 ] || die "--to needs a value (YYYY-MM-DD)"; TO="$2"; shift 2 ;;
        --force) FORCE=1; shift ;;
        *) die "unknown argument: $1 (usage: [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--force])" ;;
    esac
done
[ -z "$FROM" ] || _check_date_arg --from "$FROM"
[ -z "$TO" ] || _check_date_arg --to "$TO"

# Read a key from the .env file (returns empty string if key absent)
_env_val() {
    local key="$1"
    grep -E "^${key}=" "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2- | tr -d '"' || true
}

# Resolve notes folder: NOTES_PATH wins, else DRIVE_BASE + default subpath,
# else fall back to the work Drive location.
if [ -f "$ENV_FILE" ]; then
    NOTES_PATH=$(_env_val "NOTES_PATH" || true)
    DRIVE_BASE=$(_env_val "DRIVE_BASE" || true)
fi

if [ -n "${NOTES_PATH:-}" ]; then
    NOTES_DIR="${NOTES_PATH/#\~/$HOME}"
elif [ -n "${DRIVE_BASE:-}" ]; then
    NOTES_DIR="${DRIVE_BASE/#\~/$HOME}/Call Transcripts/notes"
else
    NOTES_DIR="$HOME/Library/CloudStorage/GoogleDrive-brad.gross@salesforce.com/My Drive/Workcall/Call Transcripts/notes"
fi

TODAY=$(_date "+%Y-%m-%d")

_previous_workday() {
    local d
    d=$(_add_days "$1" -1)
    while [ "$(_date -j -f "%Y-%m-%d" "$d" "+%u")" -ge 6 ]; do
        d=$(_add_days "$d" -1)
    done
    echo "$d"
}

# End date a summary filename carries: "(covers S to E)" -> E, else a trailing
# "Month D, YYYY" before the extension. Prints nothing if neither parses.
_summary_end() {
    local name="$1" covers_re trailing_re d
    covers_re='\(covers ([0-9]{4}-[0-9]{2}-[0-9]{2}) to ([0-9]{4}-[0-9]{2}-[0-9]{2})\)'
    trailing_re='([A-Za-z]+) ([0-9]{1,2}), ([0-9]{4})\.[A-Za-z]+$'
    if [[ "$name" =~ $covers_re ]]; then
        d="${BASH_REMATCH[2]}"
        _valid_iso "$d" && echo "$d"
        return 0
    fi
    if [[ "$name" =~ $trailing_re ]]; then
        local prose="${BASH_REMATCH[1]} ${BASH_REMATCH[2]}, ${BASH_REMATCH[3]}"
        _date -j -f "%B %d, %Y" "$prose" "+%Y-%m-%d" 2>/dev/null \
            || _date -j -f "%b %d, %Y" "$prose" "+%Y-%m-%d" 2>/dev/null \
            || true
    fi
}

_latest_summary_end() {
    local latest="" f end
    [ -d "$NOTES_DIR" ] || return 0
    while IFS= read -r f; do
        end=$(_summary_end "$(basename "$f")")
        if [ -n "$end" ] && { [ -z "$latest" ] || [[ "$end" > "$latest" ]]; }; then
            latest="$end"
        fi
    done < <(
        find "$NOTES_DIR" -maxdepth 1 -type f \( -iname '*slack summary*' -o -iname '*slack canvas*' \)
        [ -d "$NOTES_DIR/_Processed" ] && find "$NOTES_DIR/_Processed" -type f \
            \( -iname '*slack summary*' -o -iname '*slack canvas*' \)
        true
    )
    echo "$latest"
}

TO_DEFAULTED=0
if [ -z "$TO" ]; then
    TO_DEFAULTED=1
    weekday=$(_date "+%u")
    hour=$(_date "+%H")
    if [ "$weekday" -le 5 ] && [ $((10#$hour)) -ge "$SAME_DAY_HOUR" ]; then
        TO="$TODAY"
    else
        TO=$(_previous_workday "$TODAY")
    fi
fi

if [ -z "$FROM" ]; then
    LATEST=$(_latest_summary_end)
    if [ -n "$LATEST" ]; then
        FROM=$(_add_days "$LATEST" 1)
    else
        FROM="$TO"
    fi
    # Backfilling an older day with an explicit --to: don't start after it.
    if [ "$TO_DEFAULTED" -eq 0 ] && [[ "$FROM" > "$TO" ]]; then
        FROM="$TO"
    fi
fi

# A start past the defaulted end (e.g. today's summary before 15:00) moves the
# end forward; an explicit --to is never silently changed.
if [ "$TO_DEFAULTED" -eq 1 ] && [[ "$FROM" > "$TO" ]]; then
    TO="$FROM"
fi

[[ "$FROM" > "$TO" ]] && die "start $FROM is after end $TO"
[[ "$TO" > "$(_add_days "$TODAY" 1)" ]] && die "end $TO is in the future"
SPAN=$(( ( $(_epoch "$TO") - $(_epoch "$FROM") + 43200 ) / 86400 + 1 ))
[ "$SPAN" -le "$MAX_SPAN_DAYS" ] || die "range spans $SPAN days (max $MAX_SPAN_DAYS)"

# Format: "July 29, 2026" — matches what parse_gemini_header expects
DATE_HEADER=$(_date -j -f "%Y-%m-%d" "$TO" "+%B %-d, %Y")
if [ "$FROM" = "$TO" ]; then
    FILENAME="Daily Slack Summary – ${DATE_HEADER}.md"
else
    # The closing ")" keeps filing._TRAILING_DATE from stripping the end date off the title.
    FILENAME="Daily Slack Summary – ${DATE_HEADER} (covers ${FROM} to ${TO}).md"
fi
DEST="$NOTES_DIR/$FILENAME"

if [ -e "$DEST" ] && [ "$FORCE" -ne 1 ]; then
    die "$FILENAME already exists in $NOTES_DIR; re-run with --force to overwrite"
fi

mkdir -p "$NOTES_DIR"

# Write to a temp file first: a half-written note would block the next run.
TMP="$DEST.tmp.$$"
trap 'rm -f "$TMP"' EXIT
{
    printf "%s\n" "$DATE_HEADER"
    printf "Workstream: Siemens All Projects\n"
    printf "Meeting Type: Daily Slack Summary\n"
    printf "Covers: %s to %s\n" "$FROM" "$TO"
    printf "\n"
    pbpaste
} > "$TMP"
mv -f "$TMP" "$DEST"

echo "Written: $DEST"
