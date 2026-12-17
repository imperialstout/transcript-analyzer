#!/usr/bin/env python3
"""Precision eval for calendar speaker auto-resolution (Phase 5 card P6).

Gemini notes are summaries with no per-turn speaker headers, so there is no
automatic ground truth. Precision comes from a human check of every label the
resolver would auto-resolve.

    python bin/eval_speakers.py --since 2026-10-01 [--fetch-missing] [--out FILE]
        Dry-run the resolver and write a review sheet (JSON). Nothing in
        Analyzed/ is written. Each item: label, proposed name, how it was
        resolved, and the label's own transcript snippets. Fill in each item's
        "verdict": "right" | "wrong" | "unsure".

    python bin/eval_speakers.py --score FILE      # a filled sheet or the /speakers queue file
        Score the filled sheet against the gate: >= 30 judged auto-resolved
        labels, precision >= 95%, and 0 wrong among calendar-2p labels.
        "unsure" and unjudged items count against precision. For a queue file,
        also prints the /speakers spot-check result (advisory; it does not change
        the gate) from the speaker-audit.json beside it.

PRIVACY: the sheet holds names and transcript snippets. It is written under
~/.cache/transcript-analyzer/ (never the repo). Stdout carries counts only.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from analyzer import paths, speaker_pick  # noqa: E402

_spec = importlib.util.spec_from_file_location("resolve_speakers", Path(__file__).with_name("resolve_speakers.py"))
rs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rs)

GATE_MIN_LABELS = 30
GATE_MIN_PRECISION = 0.95
SNIPPET_CHARS = 700
VERDICTS = ("right", "wrong", "unsure")
_DEFAULT_DIR = paths.state_dir()


def build_sheet(report: dict) -> list[dict]:
    """One item per auto-resolved label, with that label's snippets."""
    items: list[dict] = []
    for f in report["files"]:
        if not f["resolved"]:
            continue
        src = rs._source_transcript(f["key"]) or ""
        labels = list(f["resolved"])
        snippets = speaker_pick.extract_snippets(src, labels) if src else {}
        for label, name in f["resolved"].items():
            items.append({
                "id": f["id"],
                "label": label,
                "proposed": name,
                "source": f["sources"].get(label),
                "snippets": (snippets.get(label) or "")[:SNIPPET_CHARS],
                "verdict": None,
            })
    return items


def score(items: list[dict]) -> dict:
    """Gate arithmetic. Anything not marked 'right' is a miss; only 'wrong' is an error."""
    total = len(items)
    verdicts = Counter(i.get("verdict") for i in items)
    right, wrong = verdicts["right"], verdicts["wrong"]
    two_p = [i for i in items if i.get("source") == "calendar-2p"]
    two_p_wrong = sum(1 for i in two_p if i.get("verdict") == "wrong")
    unjudged = sum(1 for i in items if i.get("verdict") not in VERDICTS)
    precision = right / total if total else 0.0
    passed = (
        total >= GATE_MIN_LABELS and unjudged == 0
        and precision >= GATE_MIN_PRECISION and two_p_wrong == 0
    )
    reasons = []
    if total < GATE_MIN_LABELS:
        reasons.append(f"only {total} labels (< {GATE_MIN_LABELS})")
    if unjudged:
        reasons.append(f"{unjudged} unjudged")
    if total and precision < GATE_MIN_PRECISION:
        reasons.append(f"precision {precision:.0%} (< {GATE_MIN_PRECISION:.0%})")
    if two_p_wrong:
        reasons.append(f"{two_p_wrong} wrong in calendar-2p")
    return {
        "total": total, "right": right, "wrong": wrong, "unsure": verdicts["unsure"],
        "unjudged": unjudged, "precision": precision,
        "two_person": len(two_p), "two_person_wrong": two_p_wrong,
        "by_source": dict(Counter(i.get("source") for i in items)),
        "gate": "PASS: auto-resolve may be enabled" if passed else "FAIL: stay suggest-only",
        "reasons": reasons,
    }


def format_score(s: dict) -> str:
    lines = [
        "SPEAKER EVAL",
        f"  labels judged:   {s['total'] - s['unjudged']} of {s['total']}  "
        f"(right={s['right']} wrong={s['wrong']} unsure={s['unsure']} unjudged={s['unjudged']})",
        f"  precision:       {s['precision']:.0%}",
        f"  by source:       " + ", ".join(f"{k}={v}" for k, v in sorted(s["by_source"].items(), key=str)),
        f"  calendar-2p:     {s['two_person']} labels, {s['two_person_wrong']} wrong",
        f"  gate:            {s['gate']}",
    ]
    lines += [f"    - {r}" for r in s["reasons"]]
    return "\n".join(lines)


def _audit_line(path: Path, kept: list[dict]) -> str:
    """Spot-check result from the audit file beside the queue (R2); advisory, never changes the gate."""
    from analyzer import speaker_audit as sa
    data = sa.load(path)
    avail = sa.avail_of(kept)
    rnd = sa.latest_done(data, avail) or sa.current(data, avail)
    return sa.format_summary(sa.summary(rnd, avail))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--since", type=date.fromisoformat, help="only files with meeting_date on/after YYYY-MM-DD")
    ap.add_argument("--fetch-missing", action="store_true", help="ask the Plaud CLI for missing start times")
    ap.add_argument("--out", help="review sheet path (default: ~/.cache/transcript-analyzer/speaker-eval-<ts>.json)")
    ap.add_argument("--score", metavar="FILE", help="score a filled-in review sheet")
    args = ap.parse_args(argv)

    audit_line = ""
    if args.score:
        try:
            items = json.loads(Path(args.score).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            print("cannot read review sheet", file=sys.stderr)
            return 2
        if isinstance(items, dict) and isinstance(items.get("items"), list):
            # /speakers queue file: same evidence filter as the page (personal scope excluded).
            from analyzer import speaker_queue
            kept, err = speaker_queue.countable(items)
            if err:
                print(err, file=sys.stderr)
                return 2
            audit_line = _audit_line(Path(args.score).expanduser().with_name("speaker-audit.json"), kept)
            items = speaker_queue.gate_items(kept)
        elif not isinstance(items, list):
            print("review sheet must be a JSON list or a speaker-queue object", file=sys.stderr)
            return 2
        print(format_score(score(items)))
        if audit_line:
            print(audit_line)
        return 0

    code, report = rs.run(since=args.since, apply=False, no_llm=False, fetch_missing=args.fetch_missing)
    if code in (2, 3):
        print(rs.format_report(report))
        return code
    items = build_sheet(report)
    out = Path(args.out).expanduser() if args.out else _DEFAULT_DIR / f"speaker-eval-{datetime.now():%Y%m%dT%H%M%S}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")
    by = Counter(i["source"] for i in items)
    print(f"review sheet: {out}")
    print(f"  auto-resolved labels: {len(items)}  " + "  ".join(f"[{k}={v}]" for k, v in sorted(by.items(), key=str)))
    print(f"  gate needs >= {GATE_MIN_LABELS} judged labels; fill each \"verdict\", then --score")
    return 0


if __name__ == "__main__":
    sys.exit(main())
