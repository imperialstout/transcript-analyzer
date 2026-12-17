"""What /speakers decisions taught the matcher (Phase 5 card P7b).

Persisted at <state_dir>/speaker-memory.json (default ~/.cache/transcript-analyzer; see
analyzer/paths.py). Never the repo: it holds names. It may live in Drive only per machine,
by pointing STATE_DIR at Workcall/_state/<machine>/:

    {"version": 1,
     "extra_attendees": {series_id: {fold(name): {"name", "count"}}},
     "confusions":      {series_id: [{"proposed", "actual", "count"}]},
     "variants":        [{"heard", "canonical", "count"}]}

A series is identified by `series_id`: a hash of the normalized calendar title
(CalendarEvent has no recurring series id). Titles are private, so not even the
normalized title is stored: only the hash, here and on queue items, and it is
never printed, logged, or written to frontmatter or a [SHAREABLE] copy.

Learning is conservative by construction: extra attendees only ADD picker
candidates, and confusions only route a label to review. Nothing here makes the
resolver write more. A "Speaker N" label is arbitrary per recording, so nothing
is ever remembered against a literal label.

Every record_* returns the effect it applied (store it with the decision) so
`forget` can reverse exactly that on undo (`restore` re-applies it if the undo
fails later). Reads are lenient (empty on any error); writes are strict: an
unreadable file refuses the write and an unparseable one is moved aside to
`.corrupt-<n>` first, so it is never overwritten. Nothing here raises into the
UI or the resolver.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from pathlib import Path

from . import paths, speakers

log = logging.getLogger(__name__)

_MEMORY_PATH = paths.state_dir() / "speaker-memory.json"
VERSION = 1

# ------------------------------------------------------------------ series key

_PREFIX = re.compile(r"^(?:(?:fwd?|fw|re|aw|wg)\s*:\s*)+")
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_TZ = r"(?:\s*(?:cet|cest|utc|gmt|[ecmp][sd]t))?"
_DATE_TIME = "|".join((
    r"\d{4}[-/._]\d{1,2}[-/._]\d{1,2}",
    r"\d{1,2}[-/.]\d{1,2}(?:[-/.]\d{2,4})?",
    rf"\d{{1,2}}(?::\d{{2}})?\s*[ap]\.?m\.?{_TZ}",
    rf"\d{{1,2}}:\d{{2}}{_TZ}",
    rf"{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?",
    rf"\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}(?:\s+\d{{4}})?",
    r"(?:19|20)\d{2}",
))
# A trailing token must follow a separator (or be the whole title), so "v1.2" stays intact.
_TRAILING = re.compile(rf"(?:^|[\s\-–—|:,/@(\[]+)(?:{_DATE_TIME})\s*[)\]]?\s*$")
_TRAILING_SEP = re.compile(r"[\s\-–—|:,/@(\[]+$")


def series_key(title) -> str:
    """Normalized event title: NFC, casefold, single spaces, no Fwd:/Re:, no trailing dates/times."""
    s = " ".join(unicodedata.normalize("NFC", str(title or "")).casefold().split())
    s = _PREFIX.sub("", s)
    while True:
        cut = _TRAILING.sub("", s)
        if cut == s:
            break
        s = cut
    return " ".join(_TRAILING_SEP.sub("", s).split())


def series_id(title) -> str:
    """Opaque stable id for the series of `title` ("" when the title has no series key)."""
    key = series_key(title)
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16] if key else ""


# ------------------------------------------------------------------ store

def _empty() -> dict:
    return {"version": VERSION, "extra_attendees": {}, "confusions": {}, "variants": []}


def _count(v) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def _strs(d: dict, *keys) -> bool:
    return all(isinstance(d.get(k), str) and d.get(k).strip() for k in keys)


def load(path: Path | None = None) -> dict:
    """The memory, or an empty one when absent/unreadable; malformed parts are dropped."""
    try:
        data = json.loads(Path(path or _MEMORY_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty()
    return _sanitize(data)


def _load_for_write(path: Path | None) -> dict | None:
    """Strict load for writers: None (refuse) if unreadable; an unparseable file is moved aside first."""
    p = Path(path or _MEMORY_PATH)
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty()
    except OSError:
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except ValueError:
        n = 1
        while p.with_name(f"{p.name}.corrupt-{n}").exists():
            n += 1
        try:
            p.rename(p.with_name(f"{p.name}.corrupt-{n}"))
        except OSError:
            return None
        log.warning("speaker memory unparseable; moved aside as .corrupt-%d, starting empty", n)
        return _empty()
    return _sanitize(data)


def _sanitize(data) -> dict:
    out = _empty()
    if not isinstance(data, dict):
        return out
    extras = data.get("extra_attendees")
    for series, people in (extras.items() if isinstance(extras, dict) else ()):
        if not isinstance(people, dict):
            continue
        kept = {k: {"name": v["name"], "count": _count(v.get("count"))} for k, v in people.items()
                if isinstance(v, dict) and _strs(v, "name") and _count(v.get("count"))}
        if kept:
            out["extra_attendees"][series] = kept
    conf = data.get("confusions")
    for series, pairs in (conf.items() if isinstance(conf, dict) else ()):
        kept = [{"proposed": p["proposed"], "actual": p["actual"], "count": _count(p.get("count"))}
                for p in (pairs if isinstance(pairs, list) else [])
                if isinstance(p, dict) and _strs(p, "proposed", "actual") and _count(p.get("count"))]
        if kept:
            out["confusions"][series] = kept
    var = data.get("variants")
    out["variants"] = [{"heard": v["heard"], "canonical": v["canonical"], "count": _count(v.get("count"))}
                       for v in (var if isinstance(var, list) else [])
                       if isinstance(v, dict) and _strs(v, "heard", "canonical") and _count(v.get("count"))]
    return out


def save(data: dict, path: Path | None = None) -> None:
    p = Path(path or _MEMORY_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def _update(fn, path):
    """Load, apply `fn(data) -> effect | None`, save if something changed. Never raises."""
    try:
        data = _load_for_write(path)
        if data is None:
            return None
        effect = fn(data)
        if effect is not None:
            save(data, path)
        return effect
    except Exception:
        return None


_fold = speakers._fold
_GENERIC = re.compile(
    r"^(?:speaker|participant|guest|unknown|unidentified|person|attendee|host|presenter|caller|user)\b",
    re.IGNORECASE)


def is_generic_label(label) -> bool:
    """True for labels that say nothing about who spoke ('Speaker 2', 'Guest', hedges)."""
    s = " ".join(str(label or "").split())
    return (not s or not any(c.isalpha() for c in s) or bool(_GENERIC.match(s))
            or speakers._is_hedged(s))


# ------------------------------------------------------------------ record

def record_assignment(series, name, *, invitees=(), path: Path | None = None) -> dict | None:
    """Remember `name` as a (non-invited) attendee of the series; skipped if already invited."""
    name = " ".join(str(name or "").split())
    if not series or not name or _fold(name) in {_fold(i) for i in invitees or []}:
        return None

    def fn(data):
        _add_extra(data, series, name)
        return {"kind": "extra", "series": series, "name": name}
    return _update(fn, path)


def _add_extra(data, series, name):
    row = data["extra_attendees"].setdefault(series, {}).setdefault(_fold(name), {"name": name, "count": 0})
    row["count"] += 1


def _add_confusion(data, series, proposed, actual):
    pairs = data["confusions"].setdefault(series, [])
    row = next((p for p in pairs if _fold(p["proposed"]) == _fold(proposed)
                and _fold(p["actual"]) == _fold(actual)), None)
    if row is None:
        row = {"proposed": proposed, "actual": actual, "count": 0}
        pairs.append(row)
    row["count"] += 1


def _add_variant(data, heard, canonical):
    row = next((v for v in data["variants"] if _fold(v["heard"]) == _fold(heard)
                and _fold(v["canonical"]) == _fold(canonical)), None)
    if row is None:
        row = {"heard": heard, "canonical": canonical, "count": 0}
        data["variants"].append(row)
    row["count"] += 1


def record_confusion(series, proposed, actual, *, path: Path | None = None) -> dict | None:
    """Remember that the series' `proposed` was really `actual` (a different person)."""
    if not series or not proposed or not actual or _fold(proposed) == _fold(actual):
        return None

    def fn(data):
        _add_confusion(data, series, proposed, actual)
        return {"kind": "confusion", "series": series, "proposed": proposed, "actual": actual}
    return _update(fn, path)


def record_variant(heard, canonical, *, path: Path | None = None) -> dict | None:
    """Remember a mangled spelling; only when it differs beyond case/accent folding."""
    heard = " ".join(str(heard or "").split())
    if not canonical or is_generic_label(heard) or _fold(heard) == _fold(canonical):
        return None

    def fn(data):
        _add_variant(data, heard, canonical)
        return {"kind": "variant", "heard": heard, "canonical": canonical}
    return _update(fn, path)


def forget(effects, *, path: Path | None = None) -> bool:
    """Reverse effects returned by record_*: decrement, drop at zero. False if the save failed."""
    def fn(data):
        for e in effects or []:
            if not isinstance(e, dict):
                continue
            kind = e.get("kind")
            if kind == "extra":
                people = data["extra_attendees"].get(e.get("series"), {})
                row = people.get(_fold(e.get("name")))
                if row:
                    row["count"] -= 1
                    if row["count"] <= 0:
                        del people[_fold(e.get("name"))]
                    if not people:
                        data["extra_attendees"].pop(e.get("series"), None)
            elif kind == "confusion":
                pairs = data["confusions"].get(e.get("series"), [])
                row = next((p for p in pairs if _fold(p["proposed"]) == _fold(e.get("proposed"))
                            and _fold(p["actual"]) == _fold(e.get("actual"))), None)
                if row:
                    row["count"] -= 1
                    if row["count"] <= 0:
                        pairs.remove(row)
                    if not pairs:
                        data["confusions"].pop(e.get("series"), None)
            elif kind == "variant":
                row = next((v for v in data["variants"] if _fold(v["heard"]) == _fold(e.get("heard"))
                            and _fold(v["canonical"]) == _fold(e.get("canonical"))), None)
                if row:
                    row["count"] -= 1
                    if row["count"] <= 0:
                        data["variants"].remove(row)
        return True
    if not effects:
        return True
    return _update(fn, path) is True


def restore(effects, *, path: Path | None = None) -> bool:
    """Re-apply effects a `forget` reversed (an undo that failed after it). False if the save failed."""
    def fn(data):
        for e in effects or []:
            if not isinstance(e, dict):
                continue
            kind = e.get("kind")
            if kind == "extra" and _strs(e, "series", "name"):
                _add_extra(data, e["series"], e["name"])
            elif kind == "confusion" and _strs(e, "series", "proposed", "actual"):
                _add_confusion(data, e["series"], e["proposed"], e["actual"])
            elif kind == "variant" and _strs(e, "heard", "canonical"):
                _add_variant(data, e["heard"], e["canonical"])
        return True
    if not effects:
        return True
    return _update(fn, path) is True


# ------------------------------------------------------------------ read

def extra_attendees(series, *, path: Path | None = None, data: dict | None = None) -> list[str]:
    """Learned non-invited attendees of the series, most frequent first."""
    if not series:
        return []
    people = (data if data is not None else load(path))["extra_attendees"].get(series, {})
    return [r["name"] for r in sorted(people.values(), key=lambda r: -r["count"])]


def confusions_for(series, *, path: Path | None = None, data: dict | None = None) -> list[dict]:
    if not series:
        return []
    return [dict(p) for p in (data if data is not None else load(path))["confusions"].get(series, [])]


def variants(*, path: Path | None = None, data: dict | None = None) -> list[dict]:
    return [dict(v) for v in (data if data is not None else load(path))["variants"]]


# ------------------------------------------------------------------ rolodex suggestions

_FENCE = re.compile(r"^\s*(```|~~~)")
_HEADING = re.compile(r"^(#{1,6})\s+\S")
_VARIANT_BULLET = re.compile(r"^\s*-\s*\*\*([^*]*variants?[^*]*?):?\*\*", re.IGNORECASE)


def _entry_format(rolodex_text: str) -> tuple[str, str] | None:
    """(heading marks, variants label) of real entries, ignoring fenced templates; None if unrecognized."""
    fenced, level = False, None
    for line in rolodex_text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if fenced:
            continue
        h = _HEADING.match(line)
        if h:
            level = h.group(1)
            continue
        m = _VARIANT_BULLET.match(line)
        if m and level:
            return level, m.group(1).strip()
    return None


def _manual_name(item: dict):
    """The name a person typed for this item (assigned, corrected or respelled), else None."""
    if item.get("verdict") in ("assigned", "wrong", "right") and isinstance(item.get("correct_name"), str):
        return item["correct_name"].strip() or None
    return None


def rolodex_suggestions(rolodex_text, variants, items) -> list[dict]:
    """Paste-ready rolodex lines for names/variants the rolodex does not have yet.

    Pure: callers pass the rolodex text, memory variants and (non-personal) queue
    items. A name qualifies when typed for 2+ distinct analyses, a variant when
    heard 2+ times. Returns [{"name", "variants", "line"}], sorted by name.
    """
    text = str(rolodex_text or "")
    known = " " + _fold(text) + " "

    def in_rolodex(s):
        return bool(re.search(rf"(?<!\w){re.escape(_fold(s))}(?!\w)", known))

    names: dict[str, str] = {}
    heard: dict[str, list[str]] = {}
    for v in variants or []:
        if not (isinstance(v, dict) and _strs(v, "heard", "canonical") and _count(v.get("count")) >= 2):
            continue
        key = _fold(v["canonical"])
        names.setdefault(key, v["canonical"].strip())
        if not in_rolodex(v["heard"]) and _fold(v["heard"]) not in {_fold(h) for h in heard.get(key, [])}:
            heard.setdefault(key, []).append(v["heard"].strip())
    files: dict[str, set] = {}
    for i in items or []:
        name = _manual_name(i) if isinstance(i, dict) else None
        if name:
            files.setdefault(_fold(name), set()).add(i.get("id"))
            names.setdefault(_fold(name), name)

    fmt = _entry_format(text)
    out = []
    for key, name in names.items():
        vs = heard.get(key, [])
        typed = len(files.get(key, ())) >= 2
        if not (vs or (typed and not in_rolodex(name))):
            continue
        if fmt:
            line = f"{fmt[0]} {name}" + (f"\n- **{fmt[1]}:** {', '.join(vs)}" if vs else "")
        else:
            line = f"- {name}" + (f" (also heard as: {', '.join(vs)})" if vs else "")
        out.append({"name": name, "variants": vs, "line": line})
    return sorted(out, key=lambda s: s["name"].casefold())
