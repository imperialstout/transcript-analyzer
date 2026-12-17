"""Move one analysis into / out of the ``_Personal`` quarantine (the /files Scope control).

``plan()`` is read-only: it locates every artifact the change touches so the UI can
show a confirmation page. ``apply()`` re-plans nothing; the caller passes a fresh
plan and only calls it when ``plan.blockers`` is empty.

Order of operations (quarantine), chosen so a failure midway is never a leak:

1. sidecar tag ``personal`` -- from here on every scope gate excludes the file even
   if a later step fails; if this fails nothing else is attempted.
2. move the [ANALYZED] file into ``Analyzed/_Personal/``.
3. delete the [SHAREABLE] sibling -- only if step 2 succeeded (or the analysis was
   already quarantined), so a failed move never loses the redacted copy alone.
4. move the raw source into ``<_Processed root>/_Personal/<same subdir>``.
5. drop open brief-state items sourced from it; remove matching legacy alerts.
6. drop its rows from the /speakers review queue (best-effort).

Synthesis artifacts that may quote it are only listed, never edited.
"""

import json
import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from . import brief_state, file_tags, filesystem, speaker_queue
from .config import CONFIG
from .filesystem import PERSONAL_DIR, SUPERSEDED_DIR
from .filing import shareable_filename

_OPEN_STATUSES = frozenset({"pending", "deferred"})
_SYNTH_TAG = re.compile(r"\[([A-Z][A-Z ]+)\]")
_NOT_SYNTH = frozenset({"ANALYZED", "SHAREABLE"})
_LEAD_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d-]+ - ")
_TRAIL_DATE = re.compile(r" - (\d{4}-\d{2}-\d{2})$")
_MIN_TITLE_MATCH = 6
_GOV_ROOT = "~/code/SiemensRCAGov"


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


@dataclass
class Plan:
    aid: str
    to: str
    kind: str                       # quarantine | unquarantine | tag
    manifest_key: str
    output: str
    current: Path                   # where the analysis lives now
    analyzed_move: tuple[Path, Path] | None = None
    shareable: Path | None = None
    source_move: tuple[Path, Path] | None = None
    source_note: str = ""
    alerts_note: str = ""
    items: list[dict] = field(default_factory=list)
    alerts: list[dict] = field(default_factory=list)
    mentions: list[Path] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)


@dataclass
class Result:
    done: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def _alerts_path() -> Path:
    return brief_state._STATE_PATH.with_name("alerts.json")


def _in_personal(path: Path, root: Path) -> bool:
    try:
        return PERSONAL_DIR in path.relative_to(root).parts
    except ValueError:
        return False


def _find(root: Path, name: str, skip: tuple[str, ...] = ()) -> list[Path]:
    """Files named ``name`` under ``root``; ``_Superseded`` is never searched (not live)."""
    want = _nfc(name)
    hits = []
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x != SUPERSEDED_DIR and x not in skip]
        for f in files:
            if _nfc(f) == want:
                hits.append(Path(d) / f)
    return hits


def _manifest_entry(aid: str) -> tuple[str, dict] | None:
    from . import manifest

    for key, entry in manifest.load().items():
        if key.startswith("plaud:") or not isinstance(entry, dict) or manifest.is_superseded_key(key):
            continue
        if file_tags.analysis_id(key) == aid:
            return key, entry
    return None


def _label(output: str) -> tuple[str, str]:
    """(alerts-style label, trailing meeting date) for an [ANALYZED] filename."""
    label = _LEAD_STAMP.sub("", output)
    label = re.sub(r"\s*\[ANALYZED\]\.\w+$", "", label)
    m = _TRAIL_DATE.search(label)
    return label, (m.group(1) if m else "")


def _title(output: str) -> str:
    label, _ = _label(output)
    return _TRAIL_DATE.sub("", label).strip()


def _matching_items(output: str) -> list[dict]:
    want = _nfc(output)
    return [
        i for i in brief_state._load()
        if i.get("status") in _OPEN_STATUSES
        and want in (_nfc(i.get("source_analyzed") or ""), _nfc(i.get("source_brief") or ""))
    ]


def _load_alerts() -> list | None:
    """Legacy alerts.json list; [] if absent, None if unreadable (never clobbered)."""
    p = _alerts_path()
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, list) else None


def _alert_matches(alert, output: str) -> bool:
    if not isinstance(alert, dict):
        return False
    label, date = _label(output)
    src = _nfc(str(alert.get("source") or ""))
    if src == _nfc(label):
        return True
    # Older alerts carry the title without the trailing date; require the date to agree.
    return bool(date) and alert.get("source_date") == date and src == _nfc(_title(output))


def _mentions(output: str, aid: str) -> list[Path]:
    title = _title(output).lower()
    needles = [aid.lower(), _nfc(output).lower()]
    if len(title) >= _MIN_TITLE_MATCH:
        needles.append(_nfc(title))
    candidates: list[Path] = []
    root = CONFIG.analyzed_path
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x != PERSONAL_DIR]
        for f in files:
            tags = set(_SYNTH_TAG.findall(f))
            if tags and not tags & _NOT_SYNTH:
                candidates.append(Path(d) / f)
    gov = Path(_GOV_ROOT).expanduser()
    if gov.is_dir():
        candidates.extend(gov.rglob("STATUS.md"))
    hits = []
    for p in sorted(candidates):
        try:
            text = _nfc(p.read_text(encoding="utf-8", errors="ignore")).lower()
        except OSError:
            continue
        if any(n in text for n in needles):
            hits.append(p)
    return hits


def _source_move(key: str) -> tuple[tuple[Path, Path] | None, str]:
    already = None
    for root in (CONFIG.processed_path, CONFIG.notes_processed_path, CONFIG.docs_processed_path):
        hits = _find(root, key) if root.is_dir() else []
        outside = [h for h in hits if not _in_personal(h, root)]
        if outside:
            return (outside[0], root / PERSONAL_DIR / outside[0].relative_to(root)), ""
        if hits and already is None:
            already = hits[0]
    if already is not None:
        return None, "raw source already quarantined"
    return None, "raw source not found in any _Processed folder; skipped"


def plan(aid: str, to: str) -> Plan | None:
    """Read-only. None if ``aid`` has no manifest entry or analysis file on disk.

    The caller must already have verified the sidecar is readable (load_strict).
    """
    if to not in file_tags.SCOPES:
        raise ValueError(f"unknown scope {to!r}")
    found = _manifest_entry(aid)
    if found is None:
        return None
    key, entry = found
    output = entry.get("output_filename") or ""
    root = CONFIG.analyzed_path
    hits = _find(root, output) if output and root.is_dir() else []
    if not hits:
        return None
    personal = [h for h in hits if _in_personal(h, root)]
    outside = [h for h in hits if not _in_personal(h, root)]
    current = outside[0] if outside else personal[0]

    if to == "personal":
        p = Plan(aid, to, "quarantine", key, output, current)
        if outside:
            dst = root / PERSONAL_DIR / current.name
            p.analyzed_move = (current, dst)
            if personal:
                p.blockers.append(f"{PERSONAL_DIR}/{current.name} already exists; not overwriting")
        share_name = entry.get("shareable_filename") or shareable_filename(output)
        if share_name and "[SHAREABLE]" in share_name and share_name != output:
            share_hits = [h for h in _find(root, share_name) if not _in_personal(h, root)]
            p.shareable = share_hits[0] if share_hits else None
        p.source_move, p.source_note = _source_move(key)
        if p.source_move and p.source_move[1].exists():
            p.blockers.append(f"{p.source_move[1]} already exists; not overwriting")
        p.items = _matching_items(output)
        alerts = _load_alerts()
        if alerts is None:
            # Legacy store nothing reads any more; not worth blocking a quarantine on.
            p.alerts_note = "alerts.json is unreadable; skipped"
        else:
            p.alerts = [a for a in alerts if _alert_matches(a, output)]
        p.mentions = _mentions(output, aid)
        return p

    if personal:
        p = Plan(aid, to, "unquarantine", key, output, personal[0])
        dst = root / personal[0].name
        p.analyzed_move = (personal[0], dst)
        if outside:
            p.blockers.append(
                f"copies exist both in {PERSONAL_DIR}/ and outside it ({outside[0].relative_to(root)}); "
                "resolve manually"
            )
        elif dst.exists():
            p.blockers.append(f"Analyzed/{dst.name} already exists; not overwriting")
        return p
    return Plan(aid, to, "tag", key, output, current)


def _move(src: Path, dst: Path) -> None:
    # Same check-then-rename as filesystem.move_to_processed; os.rename would
    # silently replace an existing target on POSIX.
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        raise FileExistsError(f"{dst} already exists")
    src.rename(dst)


def _err(e: Exception) -> str:
    return f"{type(e).__name__}: {e}"


def apply(p: Plan) -> Result:
    if p.blockers:
        raise ValueError("plan has blockers: " + "; ".join(p.blockers))
    r = Result()
    try:
        file_tags.set(p.aid, scope=p.to)
        r.done.append(f"scope tag set to {p.to}")
    except Exception as e:
        r.failed.append(f"scope tag ({_err(e)})")
        return r

    moved = p.analyzed_move is None
    if p.analyzed_move:
        try:
            _move(*p.analyzed_move)
            moved = True
            r.done.append("analysis moved")
        except Exception as e:
            r.failed.append(f"analysis move ({_err(e)})")
    if p.kind != "quarantine":
        return r

    if p.shareable:
        if moved:
            try:
                p.shareable.unlink()
                r.done.append("shareable deleted")
            except Exception as e:
                r.failed.append(f"shareable delete ({_err(e)})")
        else:
            r.failed.append("shareable kept (analysis not moved)")
    if p.source_move:
        try:
            _move(*p.source_move)
            r.done.append("source moved")
        except Exception as e:
            r.failed.append(f"source move ({_err(e)})")
    if p.items:
        try:
            ids = {i["id"] for i in p.items}
            items = brief_state._load()
            now = brief_state._now_iso()
            dropped = 0
            for item in items:
                if item.get("id") in ids and item.get("status") in _OPEN_STATUSES:
                    item["status"] = "dropped"
                    item["closed_at"] = now
                    # The Closed tab hides these: their text is derived from personal content.
                    item["quarantined"] = True
                    brief_state._append_note(item, "source quarantined as personal")
                    dropped += 1
            brief_state._save(items)
            r.done.append(f"{dropped} item(s) dropped")
        except Exception as e:
            r.failed.append(f"brief-state items ({_err(e)})")
    if p.alerts:
        try:
            current = _load_alerts()
            if current is None:
                raise ValueError("alerts.json unreadable")
            ids = {a.get("id") for a in p.alerts}
            kept = [a for a in current if not (isinstance(a, dict) and a.get("id") in ids)]
            filesystem.write_text(_alerts_path(), json.dumps(kept, indent=2) + "\n")
            r.done.append(f"{len(current) - len(kept)} alert(s) removed")
        except Exception as e:
            r.failed.append(f"alerts ({_err(e)})")
    n = speaker_queue.drop(p.aid)
    if n is None:
        r.failed.append("speaker-review queue unreadable, or it or speaker memory could not be updated; its items were not dropped")
    elif n:
        r.done.append(f"{n} speaker-review item(s) dropped")
    return r
