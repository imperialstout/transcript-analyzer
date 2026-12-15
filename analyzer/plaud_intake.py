"""Plaud CLI intake — pull recent recordings into the transcript inbox.

Calls the `plaud` CLI (https://docs.plaud.ai/plaud-mcp-cli/cli) to list
recordings from the past N days and download any that haven't been processed
yet, dropping them as .txt files into Call Transcripts/ for the existing
transcript pipeline to pick up in the same run.

Dedup key in the manifest: `plaud:<id>` — stable across re-runs, regardless
of how the output filename gets assembled.

Enable via PLAUD_ENABLED=true in ~/.config/transcript-analyzer/.env.
"""

import json
import re
import subprocess
import sys
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path

from . import manifest as manifest_mod
from .config import CONFIG


def _run(args: list[str], plaud_bin: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        [plaud_bin] + args,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _parse_recent(output: str) -> list[dict]:
    """Parse `plaud recent` / `plaud today` stdout into a list of recording dicts.

    Plaud CLI outputs clean stdout. We try JSON first (in case a future version
    adds --json), then fall back to line-oriented text parsing of the current
    human-readable format, which looks like:

        1. Meeting Title (45:23)
           ID: abc123def456
           Date: 2026-07-29 10:04

    Returns a list of dicts with at least: id, title, recording_date (date).
    Any recording that can't be parsed is skipped with a warning.
    """
    output = output.strip()
    if not output:
        return []

    # JSON fast path
    if output.startswith("[") or output.startswith("{"):
        try:
            data = json.loads(output)
            if isinstance(data, dict):
                data = data.get("recordings", data.get("files", data.get("items", [])))
            return [_normalize_json_recording(r) for r in data if isinstance(r, dict)]
        except (json.JSONDecodeError, KeyError):
            pass

    return _parse_text_output(output)


def _normalize_json_recording(r: dict) -> dict:
    """Normalize a JSON recording object to our internal shape."""
    rec_id = str(r.get("id") or r.get("fileId") or r.get("file_id") or "")
    title = str(r.get("title") or r.get("name") or r.get("fileName") or "Recording")
    raw_date = r.get("date") or r.get("created_at") or r.get("start_time") or r.get("createdAt") or ""
    recording_date = _parse_date(str(raw_date)) or date.today()
    return {"id": rec_id, "title": title, "recording_date": recording_date}


# Table row format (actual `plaud recent` output):
#   ece0d8da...  07-29 Some Title  2026-07-29  24m37s
# Fields are separated by 2+ spaces. ID is a 32-char hex string, optionally
# prefixed by f_ or of_ depending on CLI version.
_TABLE_ROW_RE = re.compile(
    r"^\s*((?:f_|of_)?[0-9a-f]{32})\s{2,}(.+?)\s{2,}(\d{4}-\d{2}-\d{2})\s{2,}(\S+)"
)

# Minimum recording length to attempt transcript download (accidental taps, etc.)
_MIN_DURATION_SECONDS = 30


def _parse_duration_seconds(dur: str) -> int:
    """Parse a duration string like '1h23m', '24m37s', '5s' into total seconds."""
    total = 0
    for m in re.finditer(r"(\d+)([hms])", dur):
        val, unit = int(m.group(1)), m.group(2)
        total += val * {"h": 3600, "m": 60, "s": 1}[unit]
    return total


def _parse_text_output(output: str) -> list[dict]:
    """Parse the human-readable table output of `plaud recent`.

    Actual format (space-separated columns, 2+ spaces between fields):
        <32-char-hex-id>  <title>  <YYYY-MM-DD>  <duration>
    """
    recordings = []
    for line in output.splitlines():
        m = _TABLE_ROW_RE.match(line)
        if not m:
            continue
        rec_id, title, raw_date, duration_str = m.group(1), m.group(2).strip(), m.group(3), m.group(4)
        recording_date = _parse_date(raw_date) or date.today()
        duration_secs = _parse_duration_seconds(duration_str)
        recordings.append({"id": rec_id, "title": title, "recording_date": recording_date, "duration_secs": duration_secs})

    if not recordings:
        print(
            "[plaud] WARNING: could not parse `plaud recent` output — "
            "no recordings extracted. Raw output:\n" + output[:800],
            file=sys.stderr,
        )

    return recordings


def _parse_date(s: str) -> date | None:
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            from datetime import datetime
            return datetime.strptime(s[:len(fmt) + 2].strip(), fmt).date()
        except ValueError:
            continue
    return None


def _safe_title(title: str) -> str:
    """Sanitize a Plaud recording title for use in a filename."""
    # Strip characters illegal on macOS/Windows filesystems
    title = re.sub(r'[/\\:*?"<>|]', "_", title)
    # Collapse runs of whitespace/underscores
    title = re.sub(r"[\s_]+", " ", title).strip(" _-")
    return title or "Recording"


def _inbox_filename(recording: dict) -> str:
    """Build the .txt filename that gets dropped into Call Transcripts/.

    Format matches what Plaud/Zap historically produces so filing.py's
    LEADING_PREFIX stripping and date extraction work without modification:
        2026-07-29 - <Title> - 2026-07-29.txt
    The plaud:<id> manifest key is the real dedup handle — the filename just
    needs to be unique and parseable.
    """
    d = recording["recording_date"].isoformat()
    title = _safe_title(recording["title"])
    # Keep title under 100 chars so the full filename stays well under 255
    if len(title) > 100:
        title = title[:100].rstrip(" _-")
    return f"{d} - {title} - {d}.txt"


_DURATION_RE = re.compile(r"(?:\d+h)?(?:\d+m)?(?:\d+s)?")
_DETAIL_RE = re.compile(r"^\s*(start_at|duration):\s*(.+?)\s*$", re.MULTILINE)


def _parse_file_details(output: str) -> dict | None:
    """Parse `plaud file <id>` stdout into {start_at, duration_secs}.

    Output is `key:   value` lines; `start_at` is a naive UTC timestamp
    (`2026-07-29T14:04:10.250000`) and `duration` is `1h02m05s`-style. Returns
    None unless `start_at` parses; a missing/unparseable duration becomes None.
    """
    fields = {m.group(1): m.group(2) for m in _DETAIL_RE.finditer(output or "")}
    raw_start = fields.get("start_at")
    if not raw_start:
        return None
    try:
        start = datetime.fromisoformat(raw_start.replace("Z", "+00:00"))
    except ValueError:
        return None
    start = start.replace(tzinfo=timezone.utc) if start.tzinfo is None else start.astimezone(timezone.utc)

    raw_dur = fields.get("duration", "")
    duration_secs = _parse_duration_seconds(raw_dur) if raw_dur and _DURATION_RE.fullmatch(raw_dur) else None
    return {"start_at": start.isoformat(), "duration_secs": duration_secs}


def recording_meta(recording_id: str, plaud_bin: str | None = None) -> dict | None:
    """True start time and length of a recording via `plaud file <id>` (~1s).

    Best effort: returns None on any failure and never raises.
    """
    try:
        result = _run(["file", recording_id], plaud_bin or CONFIG.plaud_bin, timeout=30)
        if result.returncode != 0:
            return None
        return _parse_file_details(result.stdout)
    except Exception:
        return None


def _plaud_entry_for_source(source_filename: str) -> tuple[str, dict] | None:
    """The `(plaud:<id> key, entry)` whose inbox filename matches, NFC/casefold-exact."""
    def norm(s: str) -> str:
        return unicodedata.normalize("NFC", s).casefold()

    want = norm(source_filename or "")
    if not want:
        return None
    try:
        entries = manifest_mod.load()
    except (OSError, ValueError):
        return None
    for key, entry in entries.items():
        if not key.startswith("plaud:") or not isinstance(entry, dict):
            continue
        name = entry.get("source_filename")
        if isinstance(name, str) and name and norm(name) == want:
            return key, entry
    return None


def recording_id_for_source(source_filename: str) -> str | None:
    """Plaud recording id for an inbox source filename, or None if it isn't a Plaud download."""
    found = _plaud_entry_for_source(source_filename)
    return found[0][len("plaud:"):] if found else None


def start_for_source(
    source_filename: str, *, fetch_if_missing: bool = False
) -> tuple[datetime | None, int | None]:
    """`(start_utc, duration_secs)` for a Plaud-sourced file; `(None, None)` when unknown.

    The manifest wins. The CLI is called only when `fetch_if_missing` is set and
    the entry lacks a start time, and a successful fetch is written back.
    """
    found = _plaud_entry_for_source(source_filename)
    if not found:
        return None, None
    key, entry = found

    start_raw, duration_secs = entry.get("start_at"), entry.get("duration_secs")
    if not isinstance(duration_secs, int) or isinstance(duration_secs, bool):
        duration_secs = None

    if not start_raw and fetch_if_missing:
        meta = recording_meta(key[len("plaud:"):])
        if meta:
            start_raw = meta["start_at"]
            if meta["duration_secs"] is not None:
                duration_secs = meta["duration_secs"]
            manifest_mod.set_plaud_meta(key, start_at=start_raw, duration_secs=meta["duration_secs"])

    start = None
    if isinstance(start_raw, str):
        try:
            start = datetime.fromisoformat(start_raw)
        except ValueError:
            start = None
        else:
            start = start.replace(tzinfo=timezone.utc) if start.tzinfo is None else start.astimezone(timezone.utc)
    return start, duration_secs


def sync(days: int = 1, plaud_bin: str = "plaud") -> int:
    """Pull unprocessed recordings from the past `days` days into the inbox.

    Returns the number of transcripts downloaded (0 if nothing new or on error).
    Errors are logged to stderr; this function never raises — a Plaud failure
    must not abort the rest of the analysis pipeline.
    """
    import shutil
    if shutil.which(plaud_bin) is None:
        print(
            f"[plaud] WARNING: `{plaud_bin}` not found on PATH — skipping Plaud sync. "
            f"Install with: npm install -g @plaud-ai/cli",
            file=sys.stderr,
        )
        return 0

    try:
        result = _run(["recent", "--days", str(days)], plaud_bin, timeout=30)
    except subprocess.TimeoutExpired:
        print("[plaud] WARNING: `plaud recent` timed out — skipping sync.", file=sys.stderr)
        return 0
    except Exception as e:
        print(f"[plaud] WARNING: could not run `plaud recent` — {e}", file=sys.stderr)
        return 0

    if result.returncode == 2:
        print(
            "[plaud] Not authenticated. Run `plaud login` once to authorize, "
            "then re-run the analyzer.",
            file=sys.stderr,
        )
        return 0
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        print(
            f"[plaud] WARNING: `plaud recent` exited {result.returncode}"
            + (f" — {stderr}" if stderr else ""),
            file=sys.stderr,
        )
        return 0

    recordings = _parse_recent(result.stdout)
    if not recordings:
        print(f"[plaud] No recordings found in the past {days} day(s).")
        return 0

    existing = manifest_mod.load()
    inbox = CONFIG.call_transcripts_path
    inbox.mkdir(parents=True, exist_ok=True)

    downloaded = 0
    for rec in recordings:
        rec_id = rec.get("id", "")
        if not rec_id:
            print(f"[plaud] Skipping recording with no ID: {rec.get('title')}", file=sys.stderr)
            continue

        manifest_key = f"plaud:{rec_id}"
        if manifest_mod.is_recorded(manifest_key, existing):
            continue

        duration_secs = rec.get("duration_secs", 0)
        if duration_secs < _MIN_DURATION_SECONDS:
            print(
                f"[plaud] Skipping {rec_id} ({rec['title']!r}) — "
                f"too short ({duration_secs}s < {_MIN_DURATION_SECONDS}s)."
            )
            manifest_mod.record_plaud_sync(manifest_key, source_filename="")
            existing = manifest_mod.load()
            continue

        filename = _inbox_filename(rec)
        dest = inbox / filename

        # Don't overwrite a file already sitting in the inbox (e.g. a previous
        # partial download that wasn't yet analyzed).
        if dest.exists():
            print(f"[plaud] {filename} already in inbox — skipping download.")
            continue

        print(f"[plaud] Downloading: {rec['title']} ({rec_id})")
        try:
            dl = _run(["transcript", rec_id, "-o", str(dest)], plaud_bin, timeout=120)
        except subprocess.TimeoutExpired:
            print(f"[plaud] WARNING: download timed out for {rec_id}", file=sys.stderr)
            dest.unlink(missing_ok=True)
            continue
        except Exception as e:
            print(f"[plaud] WARNING: download failed for {rec_id} — {e}", file=sys.stderr)
            dest.unlink(missing_ok=True)
            continue

        if dl.returncode != 0:
            stderr = (dl.stderr or "").strip()
            print(
                f"[plaud] WARNING: transcript download failed for {rec_id} "
                + (f"— {stderr}" if stderr else f"(exit {dl.returncode})"),
                file=sys.stderr,
            )
            dest.unlink(missing_ok=True)
            continue

        if not dest.exists() or dest.stat().st_size == 0:
            dest.unlink(missing_ok=True)
            if duration_secs < _MIN_DURATION_SECONDS:
                # Too short to ever have a real transcript — mark done permanently.
                print(f"[plaud] Skipping {rec_id} ({rec['title']!r}) — too short, no transcript.")
                manifest_mod.record_plaud_sync(manifest_key, source_filename="")
                existing = manifest_mod.load()
            else:
                # Transcript not ready yet (Plaud still processing) — leave unrecorded so next run retries.
                print(f"[plaud] Transcript not ready yet for {rec_id} ({rec['title']!r}) — will retry next run.")
            continue

        # Record in manifest so re-runs skip this recording even after the
        # transcript file moves to _Processed/. The transcript pipeline will
        # record its own entry keyed by filename once analysis completes.
        meta = recording_meta(rec_id, plaud_bin=plaud_bin) or {}
        manifest_mod.record_plaud_sync(
            manifest_key,
            source_filename=filename,
            start_at=meta.get("start_at"),
            duration_secs=meta.get("duration_secs") if meta.get("duration_secs") is not None else duration_secs,
        )
        print(f"[plaud] → {filename}")
        downloaded += 1

    if downloaded:
        print(f"[plaud] Downloaded {downloaded} new transcript(s) into inbox.")
    else:
        print(f"[plaud] All {len(recordings)} recording(s) already processed.")

    return downloaded
