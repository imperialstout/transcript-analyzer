#!/usr/bin/env python3
"""Corpus snapshot / diff — regression check to run before and after a refactor phase.

Walks every [ANALYZED] file the pipeline knows about (Analyzed/ root,
Analyzed/_Archive/**, and Analyzed/_Personal/** if present), runs the real
classification and bucketing functions over each one, and records the result as
JSON. Diffing two snapshots shows exactly which files changed meeting date,
program, timecard row, or synthesis-window membership.

No LLM calls. Read-only on Drive; the only write is the JSON under
~/.cache/transcript-analyzer/.

    python bin/corpus_snapshot.py --label baseline
    python bin/corpus_snapshot.py --diff baseline              # vs. a fresh in-memory snapshot
    python bin/corpus_snapshot.py --diff baseline --label current  # vs. a saved snapshot
"""
from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from analyzer import file_tags, frontmatter, program_pulse, synthesize, timecard  # noqa: E402
from analyzer.config import CONFIG  # noqa: E402

CACHE_DIR = Path("~/.cache/transcript-analyzer").expanduser()

# Fields compared by --diff, in display order.
FIELDS = (
    "archived",
    "personal",
    "meeting_date",
    "frontmatter_meeting_date",
    "program",
    "timecard_row",
    "daily_bucket",
    "weekly_bucket",
    "in_daily",
    "in_weekly",
    "in_career",
    "scope",
    "scope_source",
    "period_start",
    "period_end",
    "period_source",
)

# Fields recorded after older snapshots were taken whose absence means "no value":
# a missing key compares as None, so only files that really carry one show a change.
_ABSENT_IS_NONE = frozenset({"period_start", "period_end", "period_source"})


def snapshot_path(label: str) -> Path:
    return CACHE_DIR / f"corpus-snapshot-{label}.json"


def _frontmatter_meeting_date(path: Path) -> str | None:
    """Raw `meeting_date:` value, unparsed — surfaces malformed dates the parser skips."""
    try:
        with path.open("r", encoding="utf-8") as fh:
            head = fh.read(2048)
    except OSError:
        return None
    for line in head.splitlines():
        if line.startswith("meeting_date:"):
            return line.split(":", 1)[1].strip()
    return None


def _period_fields(path: Path) -> dict[str, str | None]:
    """Raw period_* frontmatter values (ISO strings), None when absent."""
    try:
        with path.open("r", encoding="utf-8") as fh:
            head = fh.read(2048)
    except OSError:
        head = ""
    meta, _ = frontmatter.parse(head)
    out = {}
    for key in ("period_start", "period_end", "period_source"):
        value = meta.get(key)
        out[key] = value.isoformat() if hasattr(value, "isoformat") else (None if value is None else str(value))
    return out


def _walk(analyzed: Path) -> list[Path]:
    """[ANALYZED] files under the root, _Archive/**, and _Personal/**."""
    files = [f for f in analyzed.iterdir() if f.is_file()]
    for sub in ("_Archive", "_Personal"):
        d = analyzed / sub
        if d.is_dir():
            files.extend(f for f in d.rglob("*") if f.is_file())
    return sorted(f for f in files if "[ANALYZED]" in f.name)


def _week_label(d: date) -> str:
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def build_snapshot(analyzed: Path) -> dict[str, dict]:
    """Classify every analysis file under ``analyzed``; key = path relative to it."""
    daily_cache: dict[date, set[Path]] = {}
    weekly_cache: dict[date, set[Path]] = {}
    tags = file_tags.load()  # once per run, shared with every _files_for_mode call
    modes = synthesize._MODE_SCOPES  # same scope filter run() applies per mode
    career = set(synthesize._files_for_mode("career", analyzed, scopes=modes["career"], tags=tags))

    def daily_members(d: date) -> set[Path]:
        if d not in daily_cache:
            daily_cache[d] = set(
                synthesize._files_for_mode(
                    "daily", analyzed, target_date=d, scopes=modes["daily"], tags=tags
                )
            )
        return daily_cache[d]

    def weekly_members(d: date) -> set[Path]:
        # Anchor on the week's Sunday so the whole Mon-Sun week is in the window.
        sunday = d + timedelta(days=6 - d.weekday())
        if sunday not in weekly_cache:
            weekly_cache[sunday] = set(
                synthesize._files_for_mode(
                    "weekly", analyzed, target_date=sunday, scopes=modes["weekly"], tags=tags
                )
            )
        return weekly_cache[sunday]

    records: dict[str, dict] = {}
    for f in _walk(analyzed):
        rel = f.relative_to(analyzed)
        parts = rel.parts
        md = synthesize._meeting_date(f)
        scope, scope_source = file_tags.scope_resolution(f, tags=tags)
        records[unicodedata.normalize("NFC", rel.as_posix())] = {
            "archived": parts[0] == "_Archive",
            "personal": parts[0] == "_Personal",
            "meeting_date": md.isoformat() if md else None,
            "frontmatter_meeting_date": _frontmatter_meeting_date(f),
            "program": program_pulse.classify_program(f),
            "timecard_row": timecard._classify(timecard._parse_meta(f)),
            "daily_bucket": md.isoformat() if md else None,
            "weekly_bucket": _week_label(md) if md else None,
            "in_daily": bool(md) and f in daily_members(md),
            "in_weekly": bool(md) and f in weekly_members(md),
            "in_career": f in career,
            "scope": scope,
            "scope_source": scope_source,
            **_period_fields(f),
        }
    return records


def write_snapshot(label: str, records: dict[str, dict]) -> Path:
    doc = {
        "label": label,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "file_count": len(records),
        "files": records,
    }
    out = snapshot_path(label)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(out)
    return out


def load_snapshot(label: str) -> dict[str, dict] | None:
    path = snapshot_path(label)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))["files"]
    except (OSError, ValueError, KeyError):
        return None


def diff_snapshots(old: dict[str, dict], new: dict[str, dict]) -> dict:
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    changed: dict[str, dict[str, tuple]] = {}
    # A field the baseline never recorded (older snapshot format) is a schema
    # change, not a per-file reclassification; count it instead of listing every file.
    fields_added: Counter = Counter()
    for key in sorted(set(old) & set(new)):
        deltas = {}
        for f in FIELDS:
            if f not in old[key] and f in new[key] and f not in _ABSENT_IS_NONE:
                fields_added[f] += 1
            elif old[key].get(f) != new[key].get(f):
                deltas[f] = (old[key].get(f), new[key].get(f))
        if deltas:
            changed[key] = deltas
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "fields_added": {f: fields_added[f] for f in FIELDS if f in fields_added},
    }


def format_diff(d: dict) -> str:
    lines: list[str] = []
    if d["added"]:
        lines.append(f"ADDED ({len(d['added'])})")
        lines.extend(f"  + {k}" for k in d["added"])
    if d["removed"]:
        lines.append(f"REMOVED ({len(d['removed'])})")
        lines.extend(f"  - {k}" for k in d["removed"])
    if d["changed"]:
        by_field = Counter(f for deltas in d["changed"].values() for f in deltas)
        lines.append(f"CHANGED ({len(d['changed'])} files)")
        lines.append("  by field: " + ", ".join(f"{f}={by_field[f]}" for f in FIELDS if f in by_field))
        for key, deltas in d["changed"].items():
            lines.append(f"  ~ {key}")
            for f, (a, b) in deltas.items():
                lines.append(f"      {f}: {a!r} -> {b!r}")
    for f, n in d.get("fields_added", {}).items():
        lines.append(f"{f}: field added to {n} records")
    lines.append(
        f"{len(d['changed'])} changed / {len(d['added'])} added / {len(d['removed'])} removed"
    )
    return "\n".join(lines)


def _snapshot_or_none(analyzed: Path) -> dict[str, dict] | None:
    if not analyzed.is_dir():
        print(
            f"Analyzed folder not found: is Drive mounted and DRIVE_BASE set? ({analyzed})",
            file=sys.stderr,
        )
        return None
    records = build_snapshot(analyzed)
    if not records:
        print("No [ANALYZED] files found under the Analyzed folder (empty corpus).", file=sys.stderr)
    return records


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Snapshot/diff the analysis corpus classification.")
    ap.add_argument("--label", help="snapshot label to write (or, with --diff, to compare against)")
    ap.add_argument("--diff", metavar="BASELINE", help="label of the snapshot to diff against")
    args = ap.parse_args(argv)

    if not args.diff and not args.label:
        ap.error("provide --label to write a snapshot, or --diff BASELINE to compare")

    if args.diff:
        old = load_snapshot(args.diff)
        if old is None:
            print(f"No readable snapshot for label '{args.diff}' at {snapshot_path(args.diff)}", file=sys.stderr)
            return 0
        if args.label:
            new = load_snapshot(args.label)
            if new is None:
                print(f"No readable snapshot for label '{args.label}' at {snapshot_path(args.label)}", file=sys.stderr)
                return 0
        else:
            new = _snapshot_or_none(CONFIG.analyzed_path)
            if new is None:
                return 0
        print(format_diff(diff_snapshots(old, new)))
        return 0

    records = _snapshot_or_none(CONFIG.analyzed_path)
    if records is None:
        return 1
    out = write_snapshot(args.label, records)
    print(f"Wrote {len(records)} files to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
