"""Calendar health signal for speaker resolution (roadmap R4).

EventKit under launchd is unverified, and a failed calendar fetch looks the same as "nothing
to resolve" unless something records it. Every speaker-resolution calendar query reports its
outcome here, and /speakers plus the log read it back.

Persisted at <state_dir>/calendar-health.json (never the repo; picked up by
bin/backup_state.py's state/*.json glob). Counts and statuses only: no event titles, names or
transcript text. Never raises: health bookkeeping must not break a resolve run.

  `query`  the last real calendar fetch (status ok|denied|no_binary|timeout|error)
  `run`    the last resolver run of any kind, including "idle" (nothing to resolve, calendar
           not queried), so an idle run cannot overwrite a recorded failure
  `probes` the latest standalone probe per source (`probe` = a manual Terminal run,
           `launchd` = the scheduled-run probe in bin/analyze.sh). Kept apart from `query` so a
           healthy probe can never mask a failed resolver run, and so the launchd verdict stays
           visible next to the Terminal one.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

from . import paths

_HEALTH_PATH = paths.state_dir() / "calendar-health.json"
VERSION = 1
IDLE = "idle"
STATUSES = ("ok", "denied", "no_binary", "timeout", "error")
KEEP = 10
_LOCK = threading.RLock()

_HINTS = {
    "denied": "Calendar access not granted to the process that ran this. System Settings > Privacy & Security > "
              "Calendars, then run `python -m analyzer calendar-probe` from the same context (Terminal, or the "
              "launchd job).",
    "no_binary": "bin/calendar_fetch is missing. Build it: swiftc bin/calendar_fetch.swift -o bin/calendar_fetch",
    "timeout": "calendar_fetch took longer than 30s. Calendar.app may be syncing; retry.",
    "error": "calendar_fetch failed. Run `python -m analyzer calendar-probe` for detail.",
}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _empty() -> dict:
    return {"version": VERSION, "query": None, "run": None, "last_ok_at": None, "fail_streak": 0, "history": [],
            "probes": {}}


def load(path: Path | None = None) -> dict:
    p = Path(path) if path else _HEALTH_PATH
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty()
    if not isinstance(data, dict):
        return _empty()
    out = _empty()
    for k in ("query", "run"):
        if isinstance(data.get(k), dict) and isinstance(data[k].get("status"), str):
            out[k] = data[k]
    if isinstance(data.get("last_ok_at"), str):
        out["last_ok_at"] = data["last_ok_at"]
    if isinstance(data.get("fail_streak"), int) and data["fail_streak"] > 0:
        out["fail_streak"] = data["fail_streak"]
    if isinstance(data.get("history"), list):
        out["history"] = [h for h in data["history"] if isinstance(h, dict)][-KEEP:]
    if isinstance(data.get("probes"), dict):
        out["probes"] = {k: v for k, v in data["probes"].items()
                         if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("status"), str)}
    return out


def _save(data: dict, path: Path | None = None) -> None:
    p = Path(path) if path else _HEALTH_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(p)


def _count(n) -> int:
    return n if isinstance(n, int) and n > 0 else 0


def record(status: str, *, source: str, detail: str = "", events: int = 0, files_waiting: int = 0,
           path: Path | None = None, now: str | None = None) -> None:
    """Note one resolver outcome. `files_waiting` = files that needed the calendar this run;
    they were skipped when the status is not ok. Best-effort: swallows OSError."""
    entry = {
        "at": now or _now(), "status": status, "source": source,
        "events": _count(events), "files_waiting": _count(files_waiting),
        "files_skipped": 0 if status in ("ok", IDLE) else _count(files_waiting),
    }
    if detail and status not in ("ok", IDLE):
        entry["detail"] = detail[:200]
    with _LOCK:
        try:
            data = load(path)
            data["run"] = entry
            if status != IDLE:
                data["query"] = entry
                if status == "ok":
                    data["last_ok_at"] = entry["at"]
                    data["fail_streak"] = 0
                else:
                    data["fail_streak"] += 1
            data["history"] = (data["history"] + [entry])[-KEEP:]
            _save(data, path)
        except OSError:
            pass


def record_probe(status: str, *, source: str, detail: str = "", events: int = 0,
                 path: Path | None = None, now: str | None = None) -> None:
    """Note a standalone probe. Touches only `probes[source]`: never the resolver's query/run,
    streak or history. Best-effort: swallows OSError."""
    entry = {"at": now or _now(), "status": status, "events": _count(events)}
    if detail and status != "ok":
        entry["detail"] = detail[:200]
    with _LOCK:
        try:
            data = load(path)
            data["probes"][source[:20]] = entry
            _save(data, path)
        except OSError:
            pass


def _probe_lines(d: dict) -> list[str]:
    names = {"launchd": "scheduled run (launchd)", "probe": "Terminal probe"}
    lines = []
    for src, e in sorted(d.get("probes", {}).items()):
        who = names.get(src, src)
        if e["status"] == "ok":
            lines.append(f"Probe, {who}: ok at {e.get('at', '')} ({e.get('events', 0)} events).")
        else:
            lines.append(f"Probe, {who}: {e['status']} at {e.get('at', '')}. {_HINTS.get(e['status'], '')}".rstrip())
    return lines


def summary(data: dict | None = None) -> dict:
    """Display model. `level`: unknown | ok | warn | fail.

    A failure stays `fail` until a real query succeeds, however many idle runs follow it.
    """
    d = data if data is not None else load()
    q, run = d.get("query"), d.get("run")
    out = {"level": "unknown", "line": "", "hint": "", "detail": "", "last_ok_at": d.get("last_ok_at"),
           "fail_streak": d.get("fail_streak", 0), "idle_since": None, "probes": _probe_lines(d)}
    if not q:
        out["line"] = "Calendar: never queried by speaker resolution (no scan has needed it yet)."
        return out
    when = q.get("at", "")
    if q["status"] == "ok":
        out["level"] = "ok"
        out["line"] = f"Calendar: ok at {when} ({q.get('events', 0)} events, {q.get('source', '?')})."
    else:
        out["level"] = "fail"
        skipped = q.get("files_skipped", 0)
        streak = out["fail_streak"]
        out["line"] = (f"Calendar: {q['status']} at {when} via {q.get('source', '?')}, "
                       f"{skipped} file{'s' if skipped != 1 else ''} skipped"
                       + (f", {streak} failures in a row" if streak > 1 else "") + ".")
        out["hint"] = _HINTS.get(q["status"], "")
        out["detail"] = q.get("detail", "")
        if d.get("last_ok_at"):
            out["line"] += f" Last ok {d['last_ok_at']}."
        else:
            out["line"] += " Never succeeded."
    if run and run.get("status") == IDLE:
        out["idle_since"] = run.get("at")
        out["line"] += f" Latest run at {run['at']} had nothing to resolve, so the calendar was not queried."
    return out


def log_line(data: dict | None = None) -> str:
    """One line for logs: counts and statuses only."""
    s = summary(data)
    return s["line"] + (f" Fix: {s['hint']}" if s["hint"] else "")
