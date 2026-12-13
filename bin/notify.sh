#!/bin/bash
# notify.sh — post a macOS notification that opens something useful when clicked.
#
#   notify.sh TITLE BODY [OPEN] [SOUND] [GROUP]
#
#   OPEN   what a click opens: an absolute file path (opened in its default app,
#          e.g. Console for a .log) or a URL (http://…). Empty = no click action.
#   SOUND  macOS sound name, e.g. Basso. Empty = silent.
#   GROUP  notifications sharing a group replace each other instead of stacking.
#
# Why not plain `osascript -e 'display notification …'`: macOS attributes those
# banners to Script Editor, so clicking one opens an empty Script Editor window
# and the alert's context is lost. terminal-notifier can attach a click action.
#
# Reliability: if terminal-notifier is missing (uninstalled, brew cleanup), fall
# back to osascript — a banner you can't click beats no banner. Never fatal:
# a notification failure must not fail the job that sent it.
#
# Absolute paths throughout — launchd's PATH does not include /opt/homebrew/bin.

TITLE="${1:-Notification}"
BODY="${2:-}"
OPEN="${3:-}"
SOUND="${4:-}"
GROUP="${5:-}"

TN=/opt/homebrew/bin/terminal-notifier

if [[ -x "$TN" ]]; then
    # terminal-notifier parses a message starting with '-' as an option.
    [[ "$BODY" == -* ]] && BODY="\\$BODY"
    args=(-title "$TITLE" -message "$BODY")
    if [[ -n "$OPEN" ]]; then
        if [[ "$OPEN" == /* ]]; then
            # File path → percent-encoded file:// URL (Drive paths have spaces
            # and brackets).
            OPEN="file://$(/usr/bin/python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1]))' "$OPEN")"
        fi
        args+=(-open "$OPEN")
    fi
    [[ -n "$SOUND" ]] && args+=(-sound "$SOUND")
    [[ -n "$GROUP" ]] && args+=(-group "$GROUP")
    "$TN" "${args[@]}" >/dev/null 2>&1 && exit 0
fi

# Fallback. AppleScript embeds strings in double quotes — escape \ and ".
esc() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'; }
script="display notification \"$(esc "$BODY")\" with title \"$(esc "$TITLE")\""
[[ -n "$SOUND" ]] && script+=" sound name \"$(esc "$SOUND")\""
/usr/bin/osascript -e "$script" >/dev/null 2>&1 || true
exit 0
