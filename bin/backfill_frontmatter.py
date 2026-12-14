#!/usr/bin/env python3
"""Backfill the identity contract into EXISTING analyses.

Runs the same `identity.stamp` the pipeline now uses over every analysis the
manifest knows about (Analyzed/ root and Analyzed/_Archive/**, plus each
[SHAREABLE] sibling): stamps `source_file` / `analysis_id`, and for transcript /
document entries lets the source filename's date beat a wrong model-emitted
`meeting_date`. Then reports which already-written Daily Pulses / Weekly Deltas
were built on the wrong dates and the exact commands to regenerate them.

DRY-RUN is the default; nothing is written without --apply. Never moves or
deletes anything. No LLM calls, no network.

    python bin/backfill_frontmatter.py                  # dry-run report
    python bin/backfill_frontmatter.py --json out.json  # + machine-readable detail
    python bin/backfill_frontmatter.py --apply          # stamp files in place
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import unicodedata
from datetime import date, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from analyzer import identity, synthesize  # noqa: E402
from analyzer import manifest as manifest_mod  # noqa: E402
from analyzer.config import CONFIG  # noqa: E402
from analyzer.filesystem import write_text  # noqa: E402

_DATE_RECONCILED_MODES = {"transcript", "document"}
_NO_BLOCK_PREVIEW = 15
_CORRECTION_PREVIEW = 10**9
_DAILY_TAGS = ("[DAILY PULSE]",)
_WEEKLY_TAGS = ("[WEEKLY SUMMARY]", "[SLACK DELTA]")


def _nfc(name: str) -> str:
    return unicodedata.normalize("NFC", name)


def _index_analyses(analyzed: Path) -> dict[str, Path]:
    """NFC filename -> path for the Analyzed/ root and everything under _Archive/.

    NFC on both sides absorbs the macOS NFD / Drive NFC filename mismatch. The
    root wins over an archive copy of the same name.
    """
    idx: dict[str, Path] = {}
    for f in sorted(analyzed.iterdir()):
        if f.is_file():
            idx.setdefault(_nfc(f.name), f)
    archive = analyzed / "_Archive"
    if archive.is_dir():
        for d, _, files in os.walk(archive):
            for name in sorted(files):
                idx.setdefault(_nfc(name), Path(d) / name)
    return idx


def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _week_label(d: date) -> str:
    return f"week of {_monday(d).isoformat()}"


def _archive_folder(path: Path, analyzed: Path) -> str | None:
    try:
        parts = path.relative_to(analyzed).parts
    except ValueError:
        return None
    return parts[1] if len(parts) >= 3 and parts[0] == "_Archive" else None


def _synthesis_index(idx: dict[str, Path]) -> tuple[dict[date, list[str]], dict[date, list[str]]]:
    """Existing daily pulses by day, weekly deltas by their week's Monday."""
    daily: dict[date, list[str]] = {}
    weekly: dict[date, list[str]] = {}
    for name, path in sorted(idx.items()):
        for tags, bucket, norm in (
            (_DAILY_TAGS, daily, lambda d: d),
            (_WEEKLY_TAGS, weekly, _monday),
        ):
            if any(t in name for t in tags):
                d = synthesize._meeting_date(path)
                if d:
                    bucket.setdefault(norm(d), []).append(name)
    return daily, weekly


def _quiet_stamp(text: str, key: str, *, reconcile_date: bool):
    # stamp() warns on stderr for every date correction; the report lists them.
    with contextlib.redirect_stderr(io.StringIO()):
        return identity.stamp(text, key, reconcile_date=reconcile_date)


def build_report(apply: bool) -> dict:
    analyzed = CONFIG.analyzed_path
    idx = _index_analyses(analyzed)
    daily_idx, weekly_idx = _synthesis_index(idx)

    counts = dict.fromkeys(
        ("scanned", "already_current", "would_stamp", "date_corrected", "no_block",
         "missing", "shareable_touched", "errors"), 0,
    )
    missing: list[dict] = []
    no_block: list[dict] = []
    errors: list[dict] = []
    corrections: list[dict] = []

    manifest = manifest_mod.load()
    for key, entry in sorted(manifest.items()):
        if key.startswith("plaud:"):
            continue
        mode = entry.get("mode")
        if mode not in ("transcript", "notes", "document") or not entry.get("output_filename"):
            continue
        counts["scanned"] += 1
        reconcile = mode in _DATE_RECONCILED_MODES and entry.get("category") != "DOCUMENT"

        targets = [("analysis", entry["output_filename"])]
        if entry.get("shareable_filename"):
            targets.append(("shareable", entry["shareable_filename"]))

        for kind, name in targets:
            path = idx.get(_nfc(name))
            if path is None:
                counts["missing"] += 1
                missing.append({"file": name, "kind": kind, "source": key})
                continue
            try:
                text = path.read_text(encoding="utf-8")
                result = _quiet_stamp(text, key, reconcile_date=reconcile)
                if result.changed and not result.text.strip():
                    raise ValueError("stamp produced empty content; refusing to write")
            except Exception as e:
                counts["errors"] += 1
                errors.append({"file": name, "kind": kind, "error": f"{type(e).__name__}: {e}"})
                continue

            if not result.has_block:
                counts["no_block"] += 1
                no_block.append({"file": name, "kind": kind, "source": key})
                continue
            if not result.changed:
                if kind == "analysis":
                    counts["already_current"] += 1
                continue

            if kind == "shareable":
                counts["shareable_touched"] += 1
            elif result.date_corrected:
                counts["date_corrected"] += 1
                corrections.append(_correction_row(
                    name, path, analyzed, result, daily_idx, weekly_idx,
                ))
            else:
                counts["would_stamp"] += 1

            if apply:
                try:
                    write_text(path, result.text)
                except Exception as e:
                    counts["errors"] += 1
                    errors.append({"file": name, "kind": kind, "error": f"{type(e).__name__}: {e}"})

    return {
        "mode": "apply" if apply else "dry-run",
        "counts": counts,
        "corrections": corrections,
        "missing": missing,
        "no_block": no_block,
        "errors": errors,
        "suggested_reruns": _suggested_reruns(corrections),
    }


def _correction_row(name, path, analyzed, result, daily_idx, weekly_idx) -> dict:
    old, new = result.model_date, result.source_date
    folder = _archive_folder(path, analyzed)
    new_month = f"{new.year:04d}-{new.month:02d}"
    old_week = _week_label(old) if old else None
    new_week = _week_label(new)
    return {
        "file": name,
        "old_date": old.isoformat() if old else None,
        "new_date": new.isoformat(),
        "day_changed": old != new,
        "old_week": old_week,
        "new_week": new_week,
        "week_changed": old_week != new_week,
        "archive_folder": folder,
        "archive_mismatch": folder is not None and folder != new_month,
        "pulses_old_day": daily_idx.get(old, []) if old else [],
        "pulses_new_day": daily_idx.get(new, []),
        "weeklies_old_week": weekly_idx.get(_monday(old), []) if old else [],
        "weeklies_new_week": weekly_idx.get(_monday(new), []),
    }


def _suggested_reruns(corrections: list[dict]) -> list[dict]:
    """Unique days/weeks to re-synthesize.

    Weekly windows run Monday..anchor, so the anchor must be the week's Sunday
    to cover the whole week.
    """
    days: dict[str, bool] = {}
    weeks: dict[str, bool] = {}
    for c in corrections:
        for field, pulses in (("old_date", "pulses_old_day"), ("new_date", "pulses_new_day")):
            if c[field]:
                days[c[field]] = days.get(c[field], False) or bool(c[pulses])
        for field, pulses in (("old_date", "weeklies_old_week"), ("new_date", "weeklies_new_week")):
            if c[field] and c["week_changed"]:
                sunday = (_monday(date.fromisoformat(c[field])) + timedelta(days=6)).isoformat()
                weeks[sunday] = weeks.get(sunday, False) or bool(c[pulses])

    out = [
        {"kind": "daily", "date": d, "existing_synthesis": days[d],
         "command": f"python -m analyzer synthesize --mode daily --date {d}"}
        for d in sorted(days)
    ]
    out += [
        {"kind": "weekly", "date": d, "existing_synthesis": weeks[d],
         "command": f"python -m analyzer synthesize --mode weekly --date {d}"}
        for d in sorted(weeks)
    ]
    return out


def _pulse_line(label: str, names: list[str]) -> str:
    if names:
        return f"{label}: pulse exists ({', '.join(names)}) - re-run needed"
    return f"{label}: no pulse found"


def format_report(r: dict) -> str:
    c = r["counts"]
    stamped = "stamped" if r["mode"] == "apply" else "would-stamp"
    lines = [
        f"BACKFILL FRONTMATTER ({r['mode'].upper()})",
        f"  scanned manifest entries:        {c['scanned']}",
        f"  already current:                 {c['already_current']}",
        f"  {stamped} (identity only):".ljust(35) + f"{c['would_stamp']}",
        f"  date-corrected:                  {c['date_corrected']}",
        f"  no frontmatter block:            {c['no_block']}",
        f"  missing file:                    {c['missing']}",
        f"  shareable siblings touched:      {c['shareable_touched']}",
        f"  errors:                          {c['errors']}",
    ]

    if r["no_block"]:
        lines += ["", f"NO FRONTMATTER BLOCK (cannot stamp; first {_NO_BLOCK_PREVIEW})"]
        lines += [f"  {n['file']}" for n in r["no_block"][:_NO_BLOCK_PREVIEW]]
    if r["missing"]:
        lines += ["", f"MISSING FILES ({len(r['missing'])})"]
        lines += [f"  [{m['kind']}] {m['file']}" for m in r["missing"]]
    if r["errors"]:
        lines += ["", f"ERRORS ({len(r['errors'])})"]
        lines += [f"  {e['file']}: {e['error']}" for e in r["errors"]]

    if r["corrections"]:
        lines += ["", f"DATE CORRECTIONS ({len(r['corrections'])})"]
        for row in r["corrections"][:_CORRECTION_PREVIEW]:
            lines.append(f"  {row['file']}")
            lines.append(f"      meeting_date: {row['old_date']} -> {row['new_date']}")
            if row["week_changed"]:
                lines.append(f"      week: {row['old_week']} -> {row['new_week']}")
            if row["archive_mismatch"]:
                lines.append(
                    f"      ARCHIVE MISMATCH: sits in _Archive/{row['archive_folder']} "
                    f"but new date belongs in _Archive/{row['new_date'][:7]} (not moved)"
                )
            if row["old_date"] and row["day_changed"]:
                lines.append("      " + _pulse_line(f"old day {row['old_date']}", row["pulses_old_day"]))
            lines.append("      " + _pulse_line(f"new day {row['new_date']}", row["pulses_new_day"]))
            if row["week_changed"] and row["old_week"]:
                lines.append("      " + _pulse_line(f"old {row['old_week']} (weekly)", row["weeklies_old_week"]))
            if row["week_changed"] or not row["old_week"]:
                lines.append("      " + _pulse_line(f"new {row['new_week']} (weekly)", row["weeklies_new_week"]))

    if r["suggested_reruns"]:
        lines += ["", "SUGGESTED RE-RUNS"]
        for s in r["suggested_reruns"]:
            note = "existing synthesis affected" if s["existing_synthesis"] else "no existing synthesis"
            lines.append(f"  {s['command']}    # {note}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Backfill identity frontmatter into existing analyses.")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="report only (the default)")
    mode.add_argument("--apply", action="store_true", help="write stamped files in place")
    ap.add_argument("--json", metavar="PATH", help="also write the full report as JSON")
    args = ap.parse_args(argv)

    if not CONFIG.manifest_path.exists():
        print(f"Manifest not found: {CONFIG.manifest_path}", file=sys.stderr)
        return 1
    if not CONFIG.analyzed_path.is_dir():
        print(
            f"Analyzed folder not found: is Drive mounted and DRIVE_BASE set? "
            f"({CONFIG.analyzed_path})",
            file=sys.stderr,
        )
        return 1

    report = build_report(apply=args.apply)
    print(format_report(report))
    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
