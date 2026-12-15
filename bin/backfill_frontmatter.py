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

--scope-report is a separate, rules-only mode (no manifest, no LLM): it proposes
`scope: internal` for files the deterministic rules call internal, lists
`workstream: internal` files that matched no rule for a manual decision, and
flags frontmatter / manual / override disagreements. With --apply it stamps only
the proposed-internal files (`scope`, `scope_source: rules`); it never overwrites
an existing scope and never touches review-list or conflict files.

    python bin/backfill_frontmatter.py --scope-report            # dry-run report
    python bin/backfill_frontmatter.py --scope-report --apply    # stamp section A

--period-report is READ-ONLY (it refuses --apply): (A) Slack summaries whose
source filename carries an explicit covered range but whose frontmatter has no
period_start/period_end yet, (B) model-sourced ranges that need a date check,
(C) period_* files where meeting_date != period_end, and (D) the existing Daily
Pulses / Weekly Deltas inside each (A) range plus the weekly re-run commands.
Skips _Superseded and _Personal.

    python bin/backfill_frontmatter.py --period-report [--json out.json]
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

from analyzer import file_tags, frontmatter, identity, period, program_pulse, synthesize  # noqa: E402
from analyzer import manifest as manifest_mod  # noqa: E402
from analyzer.config import CONFIG  # noqa: E402
from analyzer.filesystem import write_text  # noqa: E402

_DATE_RECONCILED_MODES = {"transcript", "document"}
_NO_BLOCK_PREVIEW = 15
_CORRECTION_PREVIEW = 10**9
_DAILY_TAGS = ("[DAILY PULSE]",)
_WEEKLY_TAGS = ("[WEEKLY SUMMARY]", "[SLACK DELTA]")
_PERSONAL_DIR = "_Personal"


def _nfc(name: str) -> str:
    return unicodedata.normalize("NFC", name)


def _index_analyses(analyzed: Path) -> dict[str, Path]:
    """NFC filename -> path for the Analyzed/ root, _Archive/** and _Personal/**.

    NFC on both sides absorbs the macOS NFD / Drive NFC filename mismatch. The
    root wins over an archive copy of the same name, which wins over _Personal.
    """
    idx: dict[str, Path] = {}
    for f in sorted(analyzed.iterdir()):
        if f.is_file():
            idx.setdefault(_nfc(f.name), f)
    for sub in ("_Archive", _PERSONAL_DIR):
        folder = analyzed / sub
        if folder.is_dir():
            for d, _, files in os.walk(folder):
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
        if _PERSONAL_DIR in path.parts:
            continue  # personal synthesis never counts as an existing Siemens pulse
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
        if key.startswith("plaud:") or manifest_mod.is_superseded_key(key):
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


# --- --scope-report -------------------------------------------------------------

_SCOPE_KEY = "scope"


def _scope_title(meta: dict, path: Path) -> str:
    # Mirrors the title derivation inside file_tags.rules_scope.
    title = file_tags._as_str(meta.get("title"))
    if not title:
        title = program_pulse._TITLE_STRIP.sub("", path.stem).strip()
    return title


def _internal_reason(meta: dict, path: Path) -> str:
    """Why rules_scope said internal (it only returns the verdict)."""
    if program_pulse._load_overrides().get(path.name) == program_pulse._ADMIN_PROGRAM:
        return "override"
    title = _scope_title(meta, path)
    if program_pulse._ADMIN_TITLE_KW.search(title):
        return "admin title"
    if synthesize._TAYO_RE.search(path.name) or synthesize._TAYO_RE.search(title):
        return "practice title"
    return "practice 1:1"


def _existing_scope(meta: dict) -> str | None:
    value = meta.get(_SCOPE_KEY)
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    return None


def _is_workstream_internal(meta: dict) -> bool:
    ws = meta.get("workstream")
    return isinstance(ws, str) and ws.strip().lower() == "internal"


def build_scope_report(apply: bool) -> dict:
    analyzed = CONFIG.analyzed_path
    idx = _index_analyses(analyzed)
    tags = file_tags.load()
    overrides = program_pulse._load_overrides()

    counts = dict.fromkeys(
        ("scanned", "personal_path", "existing_scope", "proposed_internal", "internal_no_block",
         "review_workstream_internal", "conflicts", "override_conflicts", "stamped", "errors"), 0,
    )
    proposed: list[dict] = []
    internal_no_block: list[dict] = []
    review: list[dict] = []
    existing = {"by_value": {}, "by_source": {}, "files": []}
    conflicts: list[dict] = []
    override_conflicts: list[dict] = []
    errors: list[dict] = []
    resolved_by_scope: dict[str, int] = {}
    paths: dict[str, Path] = {}

    for name, path in sorted(idx.items()):
        if "[ANALYZED]" not in name:
            continue
        counts["scanned"] += 1
        try:
            text = path.read_text(encoding="utf-8")
            meta = frontmatter.parse(text)[0]
            has_block = frontmatter.find_block(text) is not None
            scope, source = file_tags.scope_resolution(path, text=text, tags=tags)
            rules_internal = file_tags.rules_scope(meta, path) == "internal"
        except Exception as e:
            counts["errors"] += 1
            errors.append({"file": path.name, "error": f"{type(e).__name__}: {e}"})
            continue

        resolved_by_scope[scope] = resolved_by_scope.get(scope, 0) + 1
        is_personal_path = source == "path"
        if is_personal_path:
            counts["personal_path"] += 1

        override = overrides.get(path.name)
        override_vs_rules = (
            rules_internal and isinstance(override, str)
            and override.strip() not in ("", program_pulse._ADMIN_PROGRAM)
        )
        if override_vs_rules:
            counts["override_conflicts"] += 1
            override_conflicts.append({
                "file": path.name, "override": override.strip(),
                "reason": _internal_reason(meta, path),
            })

        fm_scope = _existing_scope(meta)
        if fm_scope is not None:
            counts["existing_scope"] += 1
            existing["by_value"][fm_scope] = existing["by_value"].get(fm_scope, 0) + 1
            existing["by_source"][source] = existing["by_source"].get(source, 0) + 1
            existing["files"].append({"file": path.name, "scope": fm_scope, "source": source})
            other = None
            if source in ("path", "manual"):
                other = (scope, source)
            elif rules_internal:
                other = ("internal", "rules")
            if other is not None and fm_scope in file_tags.SCOPES and other[0] != fm_scope:
                counts["conflicts"] += 1
                conflicts.append({
                    "file": path.name, "frontmatter_scope": fm_scope,
                    "other_scope": other[0], "other_source": other[1],
                })
            continue

        if is_personal_path:
            continue
        if rules_internal:
            if override_vs_rules:
                continue  # Brad decides; never stamped
            row = {"file": path.name, "reason": _internal_reason(meta, path)}
            if has_block:
                counts["proposed_internal"] += 1
                proposed.append(row)
                paths[path.name] = path
            else:
                counts["internal_no_block"] += 1
                internal_no_block.append(row)
        elif _is_workstream_internal(meta):
            counts["review_workstream_internal"] += 1
            review.append({"file": path.name})

    if apply:
        for row in proposed:
            path = paths[row["file"]]
            try:
                text = path.read_text(encoding="utf-8")
                if _existing_scope(frontmatter.parse(text)[0]) is not None:
                    continue
                new_text = frontmatter.set_fields(text, scope="internal", scope_source="rules")
                if new_text == text or not new_text.strip():
                    raise ValueError("scope stamp produced no usable change; refusing to write")
                write_text(path, new_text)
                counts["stamped"] += 1
            except Exception as e:
                counts["errors"] += 1
                errors.append({"file": row["file"], "error": f"{type(e).__name__}: {e}"})

    return {
        "mode": "apply" if apply else "dry-run",
        "report": "scope",
        "counts": counts,
        "resolved_by_scope": resolved_by_scope,
        "scope_internal": proposed,
        "scope_internal_no_block": internal_no_block,
        "review_workstream_internal": review,
        "existing_scope": existing,
        "conflicts": conflicts,
        "override_conflicts": override_conflicts,
        "errors": errors,
    }


def format_scope_report(r: dict) -> str:
    c = r["counts"]
    stamped = "stamped" if r["mode"] == "apply" else "would stamp"
    lines = [f"SCOPE REPORT ({r['mode'].upper()})", ""]

    lines.append(f"(A) PROPOSED scope: internal via rules ({len(r['scope_internal'])}) - {stamped}")
    lines += [f"  [{x['reason']}] {x['file']}" for x in r["scope_internal"]]
    if r["scope_internal_no_block"]:
        lines.append(f"  internal by rules but NO frontmatter block - skipped ({len(r['scope_internal_no_block'])}):")
        lines += [f"  [{x['reason']}] {x['file']}" for x in r["scope_internal_no_block"]]

    lines += ["", f"(B) REVIEW LIST - workstream: internal, matched no rule ({len(r['review_workstream_internal'])}); "
                  "NOT auto-internal, never stamped"]
    lines += [f"  {x['file']}" for x in r["review_workstream_internal"]]

    ex = r["existing_scope"]
    lines += ["", f"(C) EXISTING scope in frontmatter ({c['existing_scope']})"]
    lines.append("  by value:  " + (", ".join(f"{k}={v}" for k, v in sorted(ex["by_value"].items())) or "none"))
    lines.append("  by source: " + (", ".join(f"{k}={v}" for k, v in sorted(ex["by_source"].items())) or "none"))

    lines += ["", f"(D) CONFLICTS - frontmatter scope vs manual/path/rules ({len(r['conflicts'])}); never stamped"]
    lines += [
        f"  {x['file']}: frontmatter={x['frontmatter_scope']} vs {x['other_source']}={x['other_scope']}"
        for x in r["conflicts"]
    ]

    lines += ["", f"OVERRIDE-VS-RULES CONFLICTS ({len(r['override_conflicts'])}) - manual program override says "
                  "Siemens-side, rules say internal; would drop from the Daily Pulse; not stamped"]
    lines += [f"  {x['file']}: override={x['override']} vs rules={x['reason']}" for x in r["override_conflicts"]]

    lines += [
        "", "(E) TOTALS",
        f"  analyses scanned:                {c['scanned']}",
        f"  _Personal (path):                {c['personal_path']}",
        f"  proposed internal:               {c['proposed_internal']}",
        f"  internal but no block:           {c['internal_no_block']}",
        f"  review list:                     {c['review_workstream_internal']}",
        f"  existing scope:                  {c['existing_scope']}",
        f"  conflicts:                       {c['conflicts']}",
        f"  override-vs-rules conflicts:     {c['override_conflicts']}",
        f"  stamped:                         {c['stamped']}",
        f"  errors:                          {c['errors']}",
        "  resolved scope today:            "
        + (", ".join(f"{k}={v}" for k, v in sorted(r["resolved_by_scope"].items())) or "none"),
    ]
    if r["errors"]:
        lines += ["", f"ERRORS ({len(r['errors'])})"]
        lines += [f"  {e['file']}: {e['error']}" for e in r["errors"]]
    return "\n".join(lines)


# --- --period-report ------------------------------------------------------------

_SUPERSEDED_DIR = "_Superseded"


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def _range_mondays(rng: tuple[date, date]) -> list[date]:
    out, m = [], _monday(rng[0])
    while m <= rng[1]:
        out.append(m)
        m += timedelta(days=7)
    return out


def build_period_report(today: date | None = None) -> dict:
    today = today or date.today()
    idx = _index_analyses(CONFIG.analyzed_path)
    daily_idx, weekly_idx = _synthesis_index(idx)

    counts = dict.fromkeys(
        ("scanned", "unstamped_explicit", "model_ranges", "contract_violations", "errors"), 0,
    )
    unstamped: list[dict] = []
    model: list[dict] = []
    violations: list[dict] = []
    impact: list[dict] = []
    errors: list[dict] = []
    weeks: dict[date, bool] = {}

    for name, path in sorted(idx.items()):
        if "[ANALYZED]" not in name or {_SUPERSEDED_DIR, _PERSONAL_DIR} & set(path.parts):
            continue
        counts["scanned"] += 1
        try:
            meta = frontmatter.parse(path.read_text(encoding="utf-8"))[0]
        except Exception as e:
            counts["errors"] += 1
            errors.append({"file": path.name, "error": f"{type(e).__name__}: {e}"})
            continue

        meeting = period._as_date(meta.get("meeting_date"))
        has_period = meta.get("period_start") is not None or meta.get("period_end") is not None
        source = file_tags._as_str(meta.get("source_file")) or path.name

        if not has_period:
            rng = period.covered_range(source, today=today) if period.is_slack_summary(source) else None
            if rng:
                counts["unstamped_explicit"] += 1
                unstamped.append({
                    "file": path.name, "source": source, "period_start": _iso(rng[0]),
                    "period_end": _iso(rng[1]), "range": period.format_range(*rng),
                    "meeting_date": _iso(meeting),
                })
                mondays = _range_mondays(rng)
                impact.append({
                    "file": path.name, "range": period.format_range(*rng),
                    "daily_pulses": [
                        n for d, ns in sorted(daily_idx.items()) if rng[0] <= d <= rng[1] for n in ns
                    ],
                    "weeklies": [n for m in mondays for n in weekly_idx.get(m, [])],
                    "weeks": [_iso(m) for m in mondays],
                })
                for m in mondays:
                    weeks[m] = weeks.get(m, False) or bool(weekly_idx.get(m))
            continue

        rng = period.period_of(meta, None)
        row = {
            "file": path.name,
            "period_start": _iso(period._as_date(meta.get("period_start"))),
            "period_end": _iso(period._as_date(meta.get("period_end"))),
            "range": period.format_range(*rng) if rng else None,
            "meeting_date": _iso(meeting),
        }
        if file_tags._as_str(meta.get("period_source")) == "model":
            counts["model_ranges"] += 1
            model.append(row)
        if row["period_end"] is None or row["period_end"] != row["meeting_date"]:
            counts["contract_violations"] += 1
            violations.append(row)

    # Weekly windows run Monday..anchor, so the anchor is the week's Sunday.
    reruns = []
    for m in sorted(weeks):
        sunday = (m + timedelta(days=6)).isoformat()
        reruns.append({
            "kind": "weekly", "date": sunday, "existing_synthesis": weeks[m],
            "command": f"python -m analyzer synthesize --mode weekly --date {sunday}",
        })

    return {
        "mode": "dry-run",
        "report": "period",
        "counts": counts,
        "unstamped_explicit": unstamped,
        "model_ranges": model,
        "contract_violations": violations,
        "impact": impact,
        "suggested_reruns": reruns,
        "errors": errors,
    }


def format_period_report(r: dict) -> str:
    c = r["counts"]
    lines = ["PERIOD REPORT (READ-ONLY)", ""]

    lines.append(f"(A) EXPLICIT RANGE IN SOURCE, NO period_* YET ({c['unstamped_explicit']}) - "
                 "stamped on re-analysis")
    for x in r["unstamped_explicit"]:
        lines.append(f"  {x['file']}")
        lines.append(f"      range {x['period_start']}..{x['period_end']} ({x['range']}); "
                     f"meeting_date {x['meeting_date']}")

    lines += ["", f"(B) period_source: model - needs date check ({c['model_ranges']})"]
    for x in r["model_ranges"]:
        lines.append(f"  {x['file']}")
        lines.append(f"      range {x['period_start']}..{x['period_end']}; meeting_date {x['meeting_date']}")

    lines += ["", f"(C) CONTRACT VIOLATIONS - meeting_date != period_end ({c['contract_violations']})"]
    for x in r["contract_violations"]:
        lines.append(f"  {x['file']}")
        lines.append(f"      meeting_date {x['meeting_date']} vs period_end {x['period_end']}")

    lines += ["", f"(D) IMPACT of (A) on existing synthesis ({len(r['impact'])})"]
    for x in r["impact"]:
        lines.append(f"  {x['file']} ({x['range']})")
        lines.append("      daily pulses: " + (", ".join(x["daily_pulses"]) or "none"))
        lines.append("      weeklies:     " + (", ".join(x["weeklies"]) or "none"))
    if r["suggested_reruns"]:
        lines += ["", "SUGGESTED WEEKLY RE-RUNS"]
        for s in r["suggested_reruns"]:
            note = "existing synthesis affected" if s["existing_synthesis"] else "no existing synthesis"
            lines.append(f"  {s['command']}    # {note}")

    lines += ["", f"  analyses scanned: {c['scanned']}   errors: {c['errors']}"]
    if r["errors"]:
        lines += ["", f"ERRORS ({len(r['errors'])})"]
        lines += [f"  {e['file']}: {e['error']}" for e in r["errors"]]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Backfill identity frontmatter into existing analyses.")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="report only (the default)")
    mode.add_argument("--apply", action="store_true", help="write stamped files in place")
    ap.add_argument("--json", metavar="PATH", help="also write the full report as JSON")
    report_mode = ap.add_mutually_exclusive_group()
    report_mode.add_argument(
        "--scope-report", action="store_true",
        help="rules-only scope report; with --apply stamps scope: internal on section (A) only",
    )
    report_mode.add_argument(
        "--period-report", action="store_true",
        help="read-only covered-range (period_*) report; refuses --apply",
    )
    args = ap.parse_args(argv)

    if args.period_report and args.apply:
        print("--period-report is read-only; it never writes. Drop --apply.", file=sys.stderr)
        return 2
    if not (args.scope_report or args.period_report) and not CONFIG.manifest_path.exists():
        print(f"Manifest not found: {CONFIG.manifest_path}", file=sys.stderr)
        return 1
    if not CONFIG.analyzed_path.is_dir():
        print(
            f"Analyzed folder not found: is Drive mounted and DRIVE_BASE set? "
            f"({CONFIG.analyzed_path})",
            file=sys.stderr,
        )
        return 1

    if args.period_report:
        report = build_period_report()
        print(format_period_report(report))
    elif args.scope_report:
        report = build_scope_report(apply=args.apply)
        print(format_scope_report(report))
    else:
        report = build_report(apply=args.apply)
        print(format_report(report))
    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
