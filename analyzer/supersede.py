"""Supersede an already-analyzed Slack summary when the same date range is re-pasted.

``plan()`` is read-only and finds every manifest entry whose Slack summary covers
exactly the new range (or has the new filename), plus the artifacts that would move.
``apply()`` takes a fresh plan; it refuses if ``plan.blockers`` is non-empty.

Per match, in this order:

1. move the [ANALYZED] / [SHAREABLE] files to ``Analyzed/_Superseded/<YYYY-MM>/``.
2. move the old raw source to ``<its _Processed root>/_Superseded/<YYYY-MM>/``. This is
   required: otherwise ``filesystem.move_to_processed`` later finds the old source at
   the target path and deletes the *new* inbox copy as a "stale duplicate".
3. re-key the manifest entry (``manifest.supersede``) so the source name is free to be
   analyzed again.

If 1 or 2 fails, 3 is skipped for that match (the old entry stays live and the failure
is reported). Brief-state items, alerts and synthesis files are never touched; pulses
that quote the old analysis are only listed.
"""

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from . import file_tags, filing, manifest, period, quarantine
from .config import CONFIG
from .filesystem import PERSONAL_DIR, SUPERSEDED_DIR

_TRAIL_MONTH = re.compile(r"(\d{4}-\d{2})-\d{2}\s*\[[A-Z ]+\]\.\w+$")
_MONTH_DIR = re.compile(r"^\d{4}-\d{2}$")
_MAX_SUFFIX = 99


@dataclass
class Match:
    key: str
    entry: dict
    analyzed_at: str
    analyses: list[Path] = field(default_factory=list)
    analysis_moves: list[tuple[Path, Path]] = field(default_factory=list)
    source: Path | None = None
    source_move: tuple[Path, Path] | None = None


@dataclass
class Plan:
    start: date
    end: date
    new_filename: str
    matches: list[Match] = field(default_factory=list)
    warnings: list[tuple[str, str]] = field(default_factory=list)
    mentions: list[Path] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)


@dataclass
class Result:
    done: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def _range_of(key: str) -> tuple[date, date] | None:
    rng = period.covered_range(key)
    if rng:
        return rng
    d = filing.source_date(key)
    return (d, d) if d else None


def _month(name: str, analyzed_at: str) -> str:
    m = _TRAIL_MONTH.search(name)
    return m.group(1) if m else (analyzed_at or "")[:7] or "unknown"


def _unique(dst: Path, taken: set[Path]) -> Path | None:
    if not dst.exists() and dst not in taken:
        return dst
    for n in range(2, _MAX_SUFFIX + 1):
        cand = dst.with_name(f"{dst.stem} ({n}){dst.suffix}")
        if not cand.exists() and cand not in taken:
            return cand
    return None


def _locate_analyses(entry: dict) -> list[Path]:
    names = [entry.get("output_filename"), entry.get("shareable_filename")]
    root = CONFIG.analyzed_path
    hits: list[Path] = []
    if not root.is_dir():
        return hits
    for name in dict.fromkeys(n for n in names if n):
        hits.extend(quarantine._find(root, name, skip=(PERSONAL_DIR,)))
    return hits


def _locate_source(key: str) -> Path | None:
    for root in (CONFIG.processed_path, CONFIG.notes_processed_path, CONFIG.docs_processed_path):
        if root.is_dir():
            hits = quarantine._find(root, key, skip=(PERSONAL_DIR,))
            if hits:
                return hits[0]
    return None


def _source_root(src: Path) -> Path:
    for root in (CONFIG.processed_path, CONFIG.notes_processed_path, CONFIG.docs_processed_path):
        try:
            src.relative_to(root)
            return root
        except ValueError:
            continue
    raise ValueError(f"{src} is not under a _Processed root")


def _inbox_has(name: str) -> bool:
    root = CONFIG.call_transcripts_path
    if not root.is_dir():
        return False
    want = _nfc(name)
    return any(_nfc(p.name) == want for p in root.iterdir())


def plan(start: date, end: date, new_filename: str) -> Plan:
    """Read-only. Everything a re-paste of ``start``..``end`` as ``new_filename`` would replace."""
    p = Plan(start, end, new_filename)
    if _inbox_has(new_filename):
        p.blockers.append(f"{new_filename} already exists in Call Transcripts/ (a pending file); not overwriting")

    want = (start, end)
    taken: set[Path] = set()
    seen_mentions: set[Path] = set()
    for key, entry in sorted(manifest.load().items()):
        if key.startswith("plaud:") or not isinstance(entry, dict) or manifest.is_superseded_key(key):
            continue
        if not period.is_slack_summary(key):
            continue
        rng = _range_of(key)
        if _nfc(key) != _nfc(new_filename) and rng != want:
            if rng and period.overlaps(rng, want):
                p.warnings.append((key, period.format_range(*rng)))
            continue

        at = entry.get("analyzed_at") or ""
        m = Match(key, entry, at)
        m.analyses = _locate_analyses(entry)
        for src in m.analyses:
            dst = _unique(CONFIG.analyzed_path / SUPERSEDED_DIR / _month(src.name, at) / src.name, taken)
            if dst is None:
                p.blockers.append(f"no free name for {src.name} in {SUPERSEDED_DIR}/")
                continue
            taken.add(dst)
            m.analysis_moves.append((src, dst))

        m.source = _locate_source(key)
        if m.source is not None:
            root = _source_root(m.source)
            parent = m.source.parent.name
            month = parent if _MONTH_DIR.match(parent) else _month(m.source.name, at)
            dst = _unique(root / SUPERSEDED_DIR / month / m.source.name, taken)
            if dst is None:
                p.blockers.append(f"no free name for {m.source.name} in {SUPERSEDED_DIR}/")
            else:
                taken.add(dst)
                m.source_move = (m.source, dst)

        output = entry.get("output_filename")
        if output:
            for path in quarantine._mentions(output, file_tags.analysis_id(key)):
                if path not in seen_mentions:
                    seen_mentions.add(path)
                    p.mentions.append(path)
        p.matches.append(m)
    return p


def _err(e: Exception) -> str:
    return f"{type(e).__name__}: {e}"


def apply(p: Plan, stamp: str | None = None) -> Result:
    if p.blockers:
        raise ValueError("plan has blockers: " + "; ".join(p.blockers))
    stamp = stamp or datetime.now().strftime("%Y%m%dT%H%M%S")
    r = Result()
    for m in p.matches:
        ok = True
        for src, dst in m.analysis_moves:
            try:
                quarantine._move(src, dst)
                r.done.append(f"moved {src.name}")
            except Exception as e:
                ok = False
                r.failed.append(f"analysis move {src.name} ({_err(e)})")
        if m.source_move:
            try:
                quarantine._move(*m.source_move)
                r.done.append(f"moved source {m.key}")
            except Exception as e:
                ok = False
                r.failed.append(f"source move {m.key} ({_err(e)})")
        if not ok:
            r.failed.append(f"manifest entry {m.key} left live (a move failed)")
            continue
        try:
            manifest.supersede(m.key, stamp)
            r.done.append(f"manifest entry {m.key} superseded")
        except Exception as e:
            r.failed.append(f"manifest {m.key} ({_err(e)})")
    return r
