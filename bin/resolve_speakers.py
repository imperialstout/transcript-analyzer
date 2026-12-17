#!/usr/bin/env python3
"""Replace "Speaker 1"-style labels in EXISTING analyses with calendar-derived names.

Frontmatter only: writes `speakers`, `speakers_source`, `participants_model`,
`participants` (and, on the internal file only, `calendar_event` /
`calendar_start` / `calendar_attendees`). The body is never touched; each file's
body is verified byte-identical after the edit or the file is aborted.

Only a tier-A calendar match (exactly one event, recording start within the
event's window) stamps or auto-resolves. Tiers B / C / none write nothing and
are reported as suggestions (candidate names only, `--verbose`).

DRY-RUN is the default; nothing is written without --apply. --apply also needs
--backup-dir <existing, non-empty dir> or --yes-backed-up.

    python bin/resolve_speakers.py [--since YYYY-MM-DD] [--limit N]
    python bin/resolve_speakers.py --no-llm          # 2-person rule only, no pick call
    python bin/resolve_speakers.py --fetch-missing   # ask the Plaud CLI for missing start times
    python bin/resolve_speakers.py --apply --backup-dir <dir>
    python bin/resolve_speakers.py --queue [PATH]    # dry-run + refresh the /speakers review queue

Needs SELF_NAME in .env (the reader's own name, never matched as "the other
person"). PERSONAL_CALENDARS (comma-separated calendar titles) marks a recording
personal; such files are skipped and counted, never listed.

PRIVACY: output carries counts and analysis ids only. People's names appear only
in the final per-file section under --verbose. Event titles, attendee emails and
transcript text are never printed.

Exit codes: 0 ok, 1 per-file errors, 2 refused / misconfigured, 3 calendar unavailable.
"""
from __future__ import annotations

import argparse
import glob
import os
import sys
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from analyzer import calendar_health, calendar_reader, file_tags, frontmatter, plaud_intake, prompts, speaker_pick, speakers  # noqa: E402
from analyzer import filesystem, speaker_memory, speaker_queue  # noqa: E402
from analyzer import manifest as manifest_mod  # noqa: E402
from analyzer.config import CONFIG  # noqa: E402

_SKIP_DIRS = {file_tags._PERSONAL_DIR, filesystem.SUPERSEDED_DIR}
_CALENDAR_KEYS = ("calendar_event", "calendar_start", "calendar_attendees")
_SUGGESTION_CAP = 10


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def _as_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _list_analyses(analyzed: Path) -> list[Path]:
    """[ANALYZED] files in the Analyzed/ root and _Archive/**; never _Personal/_Superseded."""
    out: list[Path] = []
    if not analyzed.is_dir():
        return out
    for f in sorted(analyzed.iterdir()):
        if f.is_file() and "[ANALYZED]" in f.name:
            out.append(f)
    archive = analyzed / "_Archive"
    if archive.is_dir():
        for d, dirs, files in os.walk(archive):
            dirs[:] = sorted(x for x in dirs if x not in _SKIP_DIRS)
            out += [Path(d) / n for n in sorted(files) if "[ANALYZED]" in n]
    return out


def _shareable_sibling(path: Path, key: str, manifest: dict) -> Path | None:
    entry = manifest.get(key) if isinstance(manifest.get(key), dict) else {}
    names = []
    if entry.get("shareable_filename"):
        names.append(entry["shareable_filename"])
    names.append(path.name.replace("[ANALYZED]", "[SHAREABLE]"))
    for name in names:
        cand = path.with_name(name)
        if cand.is_file():
            return cand
        # NFC/NFD: macOS names vs the manifest's Drive-side spelling.
        for sib in path.parent.iterdir():
            if _nfc(sib.name) == _nfc(name) and sib.is_file():
                return sib
    return None


def _source_transcript(key: str) -> str | None:
    """The original transcript from its processed/inbox location, else None."""
    roots = [Path(CONFIG.processed_path), Path(CONFIG.call_transcripts_path)]
    for form in (key, _nfc(key), unicodedata.normalize("NFD", key)):
        for root in roots:
            hits = [Path(root) / form]
            hits += [Path(p) for p in glob.glob(str(Path(glob.escape(str(root))) / "*" / glob.escape(form)))]
            for p in hits:
                try:
                    if p.is_file():
                        return filesystem.read_text(p)
                except OSError:
                    continue
    return None


def _full_names(values) -> list[str]:
    return [
        str(v).strip() for v in values or []
        if isinstance(v, str) and " " in v.strip() and not speakers._is_hedged(v.strip())
    ]


def _recording_window(key: str, *, fetch_missing: bool):
    """(window | None, skip_reason | None). Date-only names never yield a window."""
    start, duration = plaud_intake.start_for_source(key, fetch_if_missing=fetch_missing)
    if start is not None:
        return speakers.recording_window(start, duration), None
    if plaud_intake.recording_id_for_source(key):
        return None, "no_start"
    window = speakers.gemini_filename_time(key)
    if window is not None:
        return window, None
    return None, "no_time"


def run(
    *, since: date | None = None, apply: bool = False, no_llm: bool = False,
    limit: int | None = None, fetch_missing: bool = False, queue_path: Path | None = None,
) -> tuple[int, dict]:
    """Scan, match and (with apply) write. Returns (exit_code, report)."""
    report: dict = {
        "mode": "apply" if apply else "dry-run",
        "counts": Counter(), "tiers": Counter(), "sources": Counter(),
        "skipped": Counter(), "unresolved": Counter(), "files": [], "errors": [],
        "calendar": None,
    }
    counts, skipped = report["counts"], report["skipped"]

    try:
        tags = file_tags.load_strict()
    except file_tags.TagStoreUnreadable:
        report["fatal"] = "file-tags store unreadable; refusing to run (scope gate fails closed)"
        return 2, report
    try:
        manifest = manifest_mod.load()
    except (OSError, ValueError):
        manifest = {}
    if not isinstance(manifest, dict):
        manifest = {}
    index = file_tags.load_manifest_index()

    # ---- pass 1: read everything, drop what must never be touched ------------
    scanned: list[dict] = []
    known: dict[str, str] = {}
    for path in _list_analyses(Path(CONFIG.analyzed_path)):
        counts["scanned"] += 1
        try:
            text = filesystem._read_text_raw(path)
        except OSError:
            counts["errors"] += 1
            report["errors"].append({"id": "unreadable", "error": "OSError"})
            continue
        meta, body = frontmatter.parse(text)
        if not meta:
            skipped["no_frontmatter"] += 1
            continue
        key = meta.get("source_file") if isinstance(meta.get("source_file"), str) else None
        key = key or index.get(_nfc(path.name))
        if not key:
            skipped["no_source_key"] += 1
            continue
        aid = file_tags.analysis_id(key)
        if file_tags.scope_resolution(path, text=text, tags=tags)[0] == "personal":
            skipped["personal"] += 1
            continue
        people = meta.get("participants_model") or meta.get("participants")
        for name in _full_names(people if isinstance(people, list) else []):
            known.setdefault(_nfc(name).casefold(), name)
        day = _as_date(meta.get("meeting_date"))
        if since and (day is None or day < since):
            skipped["before_since"] += 1
            continue
        scanned.append({"path": path, "text": text, "meta": meta, "body": body,
                        "key": key, "aid": aid, "day": day})

    # ---- pass 2: which files still have labels and a usable recording time ----
    work: list[dict] = []
    for item in sorted(scanned, key=lambda i: (i["day"] or date.min, i["path"].name)):
        record = tags.get(item["aid"])
        sidecar = record.get("speakers") if isinstance(record, dict) and isinstance(record.get("speakers"), dict) else {}
        labels = speakers.unresolved_labels(item["meta"], item["body"], sidecar_speakers=sidecar)
        item.update(labels=labels, sidecar=sidecar)
        if not labels:
            counts["unchanged" if item["meta"].get("speakers") else "no_labels"] += 1
            continue
        window, why = _recording_window(item["key"], fetch_missing=fetch_missing)
        if window is None:
            skipped[why] += 1
            continue
        if limit is not None and len(work) >= limit:
            skipped["over_limit"] += 1
            continue
        item["window"] = window
        work.append(item)

    if not work:
        calendar_health.record(calendar_health.IDLE, source="resolver")
        return 0, report
    if not CONFIG.self_name:
        report["fatal"] = "SELF_NAME is not set (add it to ~/.config/transcript-analyzer/.env)"
        return 2, report

    # ---- calendar: fetched once for the whole range ---------------------------
    lo = min(i["window"][0] for i in work).astimezone(timezone.utc).date() - timedelta(days=1)
    hi = max(i["window"][1] for i in work).astimezone(timezone.utc).date() + timedelta(days=1)
    fetch = calendar_reader.fetch_events(lo, hi)
    report["calendar"] = fetch.status
    calendar_health.record(fetch.status, source="resolver", detail=fetch.detail,
                           events=len(fetch.events), files_waiting=len(work))
    if fetch.status != "ok":
        report["fatal"] = (f"calendar unavailable ({fetch.status}); nothing was written; "
                           f"{len(work)} file{'s' if len(work) != 1 else ''} skipped")
        return 3, report

    tz = datetime.now().astimezone().tzinfo
    known_names = list(known.values())
    rolodex = prompts.load_rolodex()
    self_name = CONFIG.self_name
    personal_cals = CONFIG.personal_calendars
    memory = speaker_memory.load()
    # Scope-filtered once per run; each file only filters out itself and orders by series.
    pool = (speaker_queue.fewshot_pool(speaker_queue.load(queue_path))
            if CONFIG.speaker_fewshot and not no_llm else None)

    for item in work:
        _process(item, fetch.events, report, apply=apply, no_llm=no_llm, tz=tz,
                 known_names=known_names, rolodex=rolodex, self_name=self_name,
                 personal_cals=personal_cals, manifest=manifest, memory=memory, pool=pool)
    return (1 if report["errors"] else 0), report


def _suggestions(events, self_name, known_names) -> list[str]:
    names: list[str] = []
    seen = {speakers._nk(self_name)}
    for ev in events:
        for n in speakers.event_attendee_names(ev, known_names):
            if speakers._nk(n) not in seen:
                seen.add(speakers._nk(n))
                names.append(n)
    return names[:_SUGGESTION_CAP]


def _process(item, events, report, *, apply, no_llm, tz, known_names, rolodex, self_name,
             personal_cals, manifest, memory=None, pool=None) -> None:
    counts, skipped = report["counts"], report["skipped"]
    aid, labels, text = item["aid"], item["labels"], item["text"]
    entry = {"id": aid, "key": item["key"], "tier": None, "resolved": {}, "sources": {},
             "suggestions": [], "status": "",
             # Queue-only extras (speaker_queue.scan); never printed by format_report.
             "path": str(item["path"]), "meeting_date": item["day"].isoformat() if item["day"] else "",
             "unresolved": [], "blocked": list(getattr(labels, "blocked", [])), "choices": [],
             "series": "", "invitees": [], "review": {}, "review_sources": {}, "review_with": {}}
    report["files"].append(entry)

    match = speakers.match_event(item["window"], events, tzinfo_local=tz)
    report["tiers"][match.tier] += 1
    entry["tier"] = match.tier

    if personal_cals and match.tier != "none" and any(
        speakers.is_personal_calendar(e, personal_cals) for e in match.candidates
    ):
        # Personal-calendar hint: skip entirely, never surface its names.
        skipped["calendar_personal"] += 1
        entry["status"] = "calendar_personal"
        return

    if match.tier != "A":
        entry["suggestions"] = _suggestions(match.candidates, self_name, known_names)
        entry["unresolved"], entry["choices"] = list(labels), list(entry["suggestions"])
        report["unresolved"][f"tier {match.tier}: no auto-resolve"] += len(labels)
        entry["status"] = f"tier_{match.tier}"
        return

    event = match.event
    attendees = speakers.event_attendee_names(event, known_names)
    series = speaker_memory.series_id(event.title)
    entry["series"], entry["invitees"] = series, list(attendees)
    memory = memory if memory is not None else speaker_memory.load()
    extras = speaker_memory.extra_attendees(series, data=memory)
    meta = item["meta"]
    model_participants = meta.get("participants_model") or meta.get("participants") or []
    named = [p for p in (model_participants if isinstance(model_participants, list) else [])
             if isinstance(p, str) and not speakers._is_hedged(p)]

    pick_fn = None
    if not no_llm:
        cache: dict = {}

        def pick_fn(lbls, cands):
            if "t" not in cache:
                cache["t"] = _source_transcript(item["key"]) or item["body"]
            examples = (speaker_queue.fewshot_examples(series, exclude_id=item["aid"], pool=pool)
                        if pool is not None else [])
            return speaker_pick.pick_speakers(cache["t"], lbls, cands, rolodex_text=rolodex,
                                              examples=examples)

    res = speakers.resolve(
        labels, attendees, self_name=self_name, sidecar_speakers=item["sidecar"],
        named_participants=named, pick_fn=pick_fn,
        extra_candidates=extras, confusions=speaker_memory.confusions_for(series, data=memory),
    )
    for label in [*res.unresolved, *res.review]:
        report["unresolved"][res.reasons.get(label, "unresolved")] += 1
    entry["unresolved"] = list(res.unresolved)
    # Review labels are queue proposals only; they never reach the apply path below.
    entry["review"], entry["review_sources"] = dict(res.review), dict(res.review_sources)
    entry["review_with"] = {k: list(v) for k, v in res.review_with.items()}
    choices = _suggestions([event], self_name, known_names)
    entry["choices"] = choices + [x for x in extras if speakers._fold(x) not in {speakers._fold(c) for c in choices}]
    new_labels = {k: v for k, v in res.speakers.items() if res.sources.get(k) != "manual"}
    if not new_labels:
        entry["status"] = "review" if res.review else "unresolved"
        return

    try:
        new_text = speakers.apply_to_text(text, res, event=event, is_shareable=False, known_names=known_names)
        _check_body(text, new_text)
        share_path = _shareable_sibling(item["path"], item["key"], manifest)
        share_old = share_new = None
        if share_path is not None:
            share_old = filesystem._read_text_raw(share_path)
            share_new = speakers.apply_to_text(share_old, res, is_shareable=True, known_names=known_names)
            _check_body(share_old, share_new)
            if any(k in frontmatter.parse(share_new)[0] for k in _CALENDAR_KEYS):
                raise ValueError("shareable copy would carry calendar fields")
    except Exception as e:
        counts["errors"] += 1
        report["errors"].append({"id": aid, "error": type(e).__name__})
        entry["status"] = "error"
        return

    if new_text == text and (share_new is None or share_new == share_old):
        counts["unchanged"] += 1
        entry["status"] = "unchanged"
        return

    entry["resolved"] = dict(new_labels)
    entry["sources"] = {k: res.sources.get(k) for k in new_labels}
    counts["files_resolved"] += 1
    for label, src in ((k, res.sources.get(k)) for k in new_labels):
        counts["labels_resolved"] += 1
        report["sources"][src] += 1
    entry["status"] = "resolved"

    if apply:
        try:
            if new_text != text:
                filesystem.write_text(item["path"], new_text)
            if share_new is not None and share_new != share_old:
                filesystem.write_text(share_path, share_new)
            counts["files_written"] += 1
            entry["status"] = "written"
        except Exception as e:
            counts["errors"] += 1
            report["errors"].append({"id": aid, "error": type(e).__name__})
            entry["status"] = "error"


def _check_body(old: str, new: str) -> None:
    if frontmatter.parse(old)[1].encode("utf-8") != frontmatter.parse(new)[1].encode("utf-8"):
        raise ValueError("body would change")


def format_report(r: dict, *, verbose: bool = False) -> str:
    c, sk = r["counts"], r["skipped"]
    lines = [
        f"RESOLVE SPEAKERS ({r['mode'].upper()})",
        "  calendar: " + (r["calendar"] or ("not queried" if r.get("fatal") else "not queried (no file needed it)")),
        f"  scanned analyses:             {c['scanned']}",
        f"  no unresolved labels:         {c['no_labels']}",
        f"  unchanged (already resolved): {c['unchanged']}",
        "  match tiers (files with labels): "
        + ", ".join(f"{t}={r['tiers'].get(t, 0)}" for t in ("A", "B", "C", "none")),
        f"  files {'written' if r['mode'] == 'apply' else 'resolvable'}:".ljust(33)
        + str(c["files_written"] if r["mode"] == "apply" else c["files_resolved"]),
        f"  labels resolved:              {c['labels_resolved']}"
        + "".join(f"  [{k}={v}]" for k, v in sorted(r["sources"].items())),
        "  skipped:",
    ]
    for reason in ("personal", "calendar_personal", "no_time", "no_start", "no_frontmatter",
                   "no_source_key", "before_since", "over_limit"):
        if sk.get(reason):
            lines.append(f"    {reason}: {sk[reason]}")
    if r["unresolved"]:
        lines.append("  unresolved labels by reason:")
        lines += [f"    {n} x {why}" for why, n in r["unresolved"].most_common()]
    if r["errors"]:
        lines.append(f"  errors: {len(r['errors'])}")
        lines += [f"    {e['id']}: {e['error']}" for e in r["errors"]]
    if r.get("fatal"):
        lines.append(f"  ABORTED: {r['fatal']}")
    if verbose:
        lines += ["", "PER-FILE (names; keep out of logs and commits)"]
        for f in r["files"]:
            bits = [f"{f['id']}  tier={f['tier']}  {f['status']}"]
            if f["resolved"]:
                bits.append("resolved: " + ", ".join(f"{k} -> {v}" for k, v in f["resolved"].items()))
            if f["suggestions"]:
                bits.append("candidates: " + ", ".join(f["suggestions"]))
            lines.append("  " + "  |  ".join(bits))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--since", type=date.fromisoformat, help="only files with meeting_date on/after YYYY-MM-DD")
    ap.add_argument("--apply", action="store_true", help="write changes (default: dry-run)")
    ap.add_argument("--no-llm", action="store_true", help="2-person rule only; never call the picker")
    ap.add_argument("--limit", type=int, help="process at most N files that have unresolved labels")
    ap.add_argument("--fetch-missing", action="store_true",
                    help="ask the Plaud CLI for start times missing from the manifest")
    ap.add_argument("--backup-dir", help="existing, non-empty backup of Analyzed/ (required with --apply)")
    ap.add_argument("--yes-backed-up", action="store_true", help="assert Analyzed/ is already backed up")
    ap.add_argument("--verbose", action="store_true", help="append a per-file section with people's names")
    ap.add_argument("--queue", nargs="?", const="", metavar="PATH",
                    help="dry-run, then write the /speakers review queue (default path: "
                         "~/.cache/transcript-analyzer/speaker-queue.json); excludes --apply")
    args = ap.parse_args(argv)

    if args.queue is not None and args.apply:
        print("--queue is a dry-run scan and cannot be combined with --apply", file=sys.stderr)
        return 2

    if args.apply:
        backup_ok = False
        if args.backup_dir:
            b = Path(args.backup_dir).expanduser()
            backup_ok = b.is_dir() and any(b.iterdir())
        if not (backup_ok or args.yes_backed_up):
            stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
            print(
                "Refusing to --apply without a backup. Run, then pass --backup-dir (or --yes-backed-up):\n"
                f'  cp -R "{CONFIG.analyzed_path}" ~/.cache/transcript-analyzer/Analyzed-backup-preSpeakers-{stamp}',
                file=sys.stderr,
            )
            return 2

    code, report = run(
        since=args.since, apply=args.apply, no_llm=args.no_llm,
        limit=args.limit, fetch_missing=args.fetch_missing,
        queue_path=Path(args.queue).expanduser() if args.queue else None,
    )
    print(format_report(report, verbose=args.verbose))
    if args.queue is not None and code not in (2, 3):
        from analyzer import speaker_queue

        n = speaker_queue.scan(report, path=Path(args.queue).expanduser() if args.queue else None)
        print(f"  review queue: {n['proposals']} proposals, {n['manual']} unresolved, "
              f"{n['kept']} kept, {n['dropped']} dropped")
    return code


if __name__ == "__main__":
    sys.exit(main())
