"""Review queue behind the /speakers page (Phase 5 card P7).

Persisted at <state_dir>/speaker-queue.json (default ~/.cache/transcript-analyzer; see
analyzer/paths.py). Never the repo: it holds names and transcript snippets. It may live in
Drive only per machine, by pointing STATE_DIR at Workcall/_state/<machine>/:

    {"version": 1, "scanned_at": iso, "items": [item, ...]}

An item is one label of one analysis. It carries the eval-sheet keys (`id`,
`label`, `proposed`, `source`, `snippets`, `verdict`) plus `kind`
("proposal" | "manual"), `tier`, `suggestions`, a title-free `file_label`,
`decided_at`, `correct_name`, `note` and `applied` (what was written, for undo).
P7b adds `series` (speaker_memory.series_id of the tier-A event, "" otherwise),
`invitees` (that event's attendee names), `picker_rev` on new proposals, and
`learned` (the speaker_memory effects a decision applied, reversed on undo),
and `rejected` on a manual row opened by a nameless Wrong (the proposal it rejected).

PRIVACY: the file holds names and transcript snippets, so it stays under the
cache dir. Nothing here logs; results and errors name analysis ids and counts
only. Emails and event titles are never stored; a series is only an opaque
hash (speaker_memory.series_id).

Every write is gated the same way the resolver is: the analysis is re-read from
disk, the scope is re-resolved with the fail-closed sidecar loader (personal is
refused), the label must still be unresolved and not pinned blank, and each
file's body must be byte-identical after the edit.
"""
from __future__ import annotations

import importlib.util
import json
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from . import file_tags, filesystem, frontmatter, paths, speaker_memory, speaker_pick, speakers
from .config import CONFIG

_QUEUE_PATH = paths.state_dir() / "speaker-queue.json"
VERSION = 1
VERDICTS = ("right", "wrong", "unsure")

_BIN = Path(__file__).resolve().parent.parent / "bin"
_mods: dict = {}


def _bin(name: str):
    """Load bin/<name>.py once (the bin scripts are not a package)."""
    if name not in _mods:
        spec = importlib.util.spec_from_file_location(f"_queue_{name}", _BIN / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _mods[name] = mod
    return _mods[name]


def _nk(s) -> str:
    return speakers._nk(s)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------ store

def load(path: Path | None = None) -> dict:
    """The queue, or an empty one when absent/unreadable (display only)."""
    p = Path(path) if path else _QUEUE_PATH
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": VERSION, "scanned_at": None, "items": []}
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return {"version": VERSION, "scanned_at": None, "items": []}
    data["items"] = [i for i in data["items"] if isinstance(i, dict)]
    return data


def save(data: dict, path: Path | None = None) -> None:
    p = Path(path) if path else _QUEUE_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def _is_open(item: dict) -> bool:
    return item.get("verdict") is None and not item.get("decided_at")


def is_pending(item: dict) -> bool:
    """An 'unsure' proposal whose label the latest scan still saw: listed for another look."""
    return item.get("kind") == "proposal" and item.get("verdict") == "unsure" and not item.get("stale")


def _listed(item: dict) -> bool:
    return _is_open(item) or is_pending(item)


_MAX_NAME = 80


def _valid_name(name) -> str | None:
    """The cleaned full name, or None (needs 2+ words, no hedges, no control/line-break chars, <= 80)."""
    raw = str(name or "")
    if any(c != " " and unicodedata.category(c)[0] in "CZ" for c in raw):
        return None
    clean = " ".join(raw.split())
    if len(clean) > _MAX_NAME or len(clean.split()) < 2 or speakers._is_hedged(clean):
        return None
    return clean


_BAD_NAME = "enter a full name (first and last, one line, no '?' or 'or')"


def _key(item: dict) -> tuple:
    return (item.get("id"), _nk(item.get("label")), item.get("kind"),
            _nk(item.get("proposed")) if item.get("kind") == "proposal" else "")


# ------------------------------------------------------------------ scan

def _wrong_names(items) -> set:
    return {(i.get("id"), _nk(i.get("label")), speakers._fold(i.get("proposed")))
            for i in items if i.get("kind") == "proposal" and i.get("verdict") == "wrong"}


def scan(report: dict, *, path: Path | None = None, source_fn=None) -> dict:
    """Merge a resolver dry-run report into the queue file; returns counts only."""
    data = load(path)
    old = data["items"]
    wrongs = _wrong_names(old)
    old_by_key = {_key(i): i for i in old}
    if source_fn is None:
        source_fn = _bin("resolve_speakers")._source_transcript
    snippet_chars = _bin("eval_speakers").SNIPPET_CHARS

    fresh: list[dict] = []
    for f in report.get("files", []):
        if f.get("status") == "calendar_personal":
            continue
        base = {
            "id": f["id"], "tier": f.get("tier"), "path": f.get("path", ""),
            "meeting_date": f.get("meeting_date", ""),
            "file_label": f"{f.get('meeting_date') or 'undated'} · {f['id']}",
            "verdict": None, "decided_at": None, "correct_name": None, "note": "",
            "series": f.get("series") or "", "invitees": list(f.get("invitees") or []),
        }
        choices = list(f.get("choices") or f.get("suggestions") or [])
        for label, name in (f.get("resolved") or {}).items():
            if (f["id"], _nk(label), speakers._fold(name)) in wrongs:
                fresh.append({**base, "label": label, "proposed": None, "source": None,
                              "kind": "manual",
                              "suggestions": [c for c in choices if (f["id"], _nk(label), speakers._fold(c)) not in wrongs]})
            else:
                fresh.append({**base, "label": label, "proposed": name,
                              "source": (f.get("sources") or {}).get(label),
                              "kind": "proposal", "suggestions": [], "picker_rev": speaker_pick.PICKER_REV})
        for label, name in (f.get("review") or {}).items():
            if (f["id"], _nk(label), speakers._fold(name)) in wrongs:
                continue
            fresh.append({**base, "label": label, "proposed": name,
                          "source": (f.get("review_sources") or {}).get(label),
                          "kind": "proposal", "suggestions": [], "picker_rev": speaker_pick.PICKER_REV,
                          "review": True, "confused_with": list((f.get("review_with") or {}).get(label) or [])})
        blocked = {_nk(b) for b in f.get("blocked") or []}
        for label in f.get("unresolved") or []:
            if _nk(label) in blocked:
                continue
            fresh.append({**base, "label": label, "proposed": None, "source": None,
                          "kind": "manual",
                          "suggestions": [c for c in choices if (f["id"], _nk(label), speakers._fold(c)) not in wrongs]})

    fresh_by_key = {_key(i): i for i in fresh}
    fresh_labels = {(i["id"], _nk(i["label"])) for i in fresh}
    merged: list[dict] = []
    kept = dropped = 0
    for item in old:
        new = fresh_by_key.get(_key(item))
        if new is not None:
            item.update(path=new["path"], tier=new["tier"], suggestions=new["suggestions"],
                        meeting_date=new["meeting_date"], file_label=new["file_label"],
                        series=new["series"], invitees=new["invitees"])
            if _is_open(item):
                item.pop("review", None)
                item.pop("confused_with", None)
                item.update({k: new[k] for k in ("review", "confused_with") if k in new})
            item.pop("stale", None)
            merged.append(item)
            kept += 1
        elif not _is_open(item):
            if item.get("verdict") == "unsure":
                item["stale"] = True          # still evidence for the gate, no longer listed
            merged.append(item)               # decisions are evidence; never dropped
            kept += 1
        elif item.get("kind") == "manual" and (item["id"], _nk(item["label"])) in fresh_labels:
            merged.append(item)               # label still unresolved, now with a different proposal
            kept += 1
        else:
            dropped += 1                      # label resolved (or file gone) since the last scan
    have = {_key(i) for i in merged}
    open_manual = {(i["id"], _nk(i["label"])): i for i in merged if i.get("kind") == "manual" and _is_open(i)}
    # Re-proposal policy: one open row per label. A label with a decided proposal is
    # only re-opened when every verdict on it was 'wrong' and the new name is none of
    # them; gate_items counts only the first decided proposal per label either way.
    decided_props: dict = {}
    for i in merged:
        if i.get("kind") == "proposal" and not _is_open(i):
            decided_props.setdefault((i["id"], _nk(i["label"])), []).append(i)
    transcripts: dict = {}
    for item in fresh:
        lk = (item["id"], _nk(item["label"]))
        if _key(item) in have:
            continue
        if lk in open_manual:
            row = open_manual[lk]
            name = item.get("proposed")
            if name and not any(speakers._fold(name) == speakers._fold(c) for c in row.get("suggestions") or []):
                row["suggestions"] = [*(row.get("suggestions") or []), name]
            continue
        if item["kind"] == "proposal" and lk in decided_props:
            prior = decided_props[lk]
            if any(i.get("verdict") != "wrong" for i in prior) or any(
                    speakers._fold(i.get("proposed")) == speakers._fold(item["proposed"]) for i in prior):
                continue
        old_item = old_by_key.get(_key(item))
        if old_item is not None:
            continue
        if item["id"] not in transcripts:
            key = next((f["key"] for f in report["files"] if f["id"] == item["id"]), "")
            transcripts[item["id"]] = (source_fn(key) if key else None) or ""
        src = transcripts[item["id"]]
        item["snippets"] = (
            (speaker_pick.extract_snippets(src, [item["label"]]).get(item["label"]) or "")[:snippet_chars]
            if src else ""
        )
        merged.append(item)
        have.add(_key(item))
        if item["kind"] == "manual":
            open_manual[lk] = item

    data.update(version=VERSION, scanned_at=_now(), items=merged)
    save(data, path)
    open_items = [i for i in merged if _is_open(i)]
    return {
        "proposals": sum(1 for i in open_items if i["kind"] == "proposal"),
        "manual": sum(1 for i in open_items if i["kind"] == "manual"),
        "kept": kept, "dropped": dropped,
    }


# ------------------------------------------------------------------ gate numbers

def gate_items(items) -> list[dict]:
    """Calendar-resolved proposals, and only the first decided one per (analysis, label)."""
    # Review-routed proposals were never going to be auto-applied, so they say nothing about the gate.
    props = [i for i in items if isinstance(i, dict) and not i.get("review")
             and i.get("kind", "proposal") == "proposal" and str(i.get("source") or "").startswith("calendar-")]
    decided_keys = {(i.get("id"), _nk(i.get("label"))) for i in props if not _is_open(i)}
    out, seen = [], set()
    for i in props:
        k = (i.get("id"), _nk(i.get("label")))
        if _is_open(i):
            if k not in decided_keys:
                out.append(i)
        elif k not in seen:
            seen.add(k)
            out.append(i)
    return out


def summary(items) -> dict:
    """Live gate numbers, using bin/eval_speakers.score so thresholds live in one place."""
    return _bin("eval_speakers").score(gate_items(items))


# ------------------------------------------------------------------ visibility

_UNREADABLE = "file-tags sidecar unreadable; the queue is hidden until it can be read"


def _personal(item: dict, tags: dict) -> bool:
    record = tags.get(item.get("id"))
    if isinstance(record, dict) and record.get("scope") == "personal":
        return True
    p = Path(item.get("path") or "")
    return file_tags._PERSONAL_DIR in p.parts or (
        p.is_file() and file_tags.scope_resolution(p, tags=tags)[0] == "personal")


def countable(data: dict) -> tuple[list[dict], str | None]:
    """Items that may feed counts: everything except personal-scope analyses (fail closed).

    A decided item whose file moved (archived) still counts as gate evidence.
    """
    try:
        tags = file_tags.load_strict()
    except file_tags.TagStoreUnreadable:
        return [], _UNREADABLE
    return [i for i in data.get("items", []) if isinstance(i, dict) and not _personal(i, tags)], None


def visible(data: dict) -> tuple[list[dict], str | None]:
    """Items safe to show: not personal, and the analysis is still where the queue says."""
    items, err = countable(data)
    return [i for i in items if Path(i.get("path") or "").is_file()], err


def fewshot_pool(data: dict) -> list[dict]:
    """Every confirmed proposal usable as a picker example; compute once per run.

    Right gives the written name, Wrong the corrected one; nameless Wrong and Unsure
    teach nothing. Personal-scope items never appear (fail closed: none at all if
    the sidecar is unreadable).
    """
    try:
        items, err = countable(data)
        if err:
            return []
        rows = []
        for i in items:
            if i.get("kind") != "proposal" or not i.get("snippets"):
                continue
            if i.get("verdict") == "right":
                name = i.get("correct_name") or i.get("proposed")
            elif i.get("verdict") == "wrong":
                name = i.get("correct_name")
            else:
                continue
            if name:
                rows.append({"id": i.get("id"), "series": i.get("series"), "decided_at": i.get("decided_at"),
                             "label": i.get("label"), "name": name, "snippet": i["snippets"]})
        return rows
    except Exception:
        return []


def fewshot_examples(series, limit: int = 6, *, exclude_id: str | None = None,
                     path: Path | None = None, data: dict | None = None,
                     pool: list[dict] | None = None) -> list[dict]:
    """Picker examples for one file: same series first, then most recent; never the file itself."""
    try:
        if pool is None:
            pool = fewshot_pool(data if data is not None else load(path))
        rows = [r for r in pool if r.get("id") != exclude_id]
        rows.sort(key=lambda r: r.get("decided_at") or "", reverse=True)
        rows.sort(key=lambda r: not (series and r.get("series") == series))
        return [{"label": r["label"], "name": r["name"], "snippet": r["snippet"]} for r in rows[:limit]]
    except Exception:
        return []


def drop(aid: str, path: Path | None = None) -> int | None:
    """Remove every item for `aid` (quarantine) and forget what they taught.

    Count removed, or None (rows kept, nothing forgotten) if the queue is unreadable
    or the queue/memory could not be updated. Never raises.
    """
    try:
        p = Path(path) if path else _QUEUE_PATH
        if not p.exists():
            return 0
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            return None
        kept = [i for i in data["items"] if not (isinstance(i, dict) and i.get("id") == aid)]
        n = len(data["items"]) - len(kept)
        if n:
            gone = [i for i in data["items"] if isinstance(i, dict) and i.get("id") == aid]
            learned = [e for i in gone for e in i.get("learned") or []]
            # A quarantined (personal) analysis must not keep teaching the matcher. Forget
            # first and keep the rows on failure, so a retry still knows what to forget.
            if not speaker_memory.forget(learned):
                return None
            data["items"] = kept
            try:
                save(data, p)
            except Exception:
                speaker_memory.restore(learned)
                return None
        return n
    except Exception:
        return None


# ------------------------------------------------------------------ writes

class Refused(Exception):
    """A gate said no; the message is safe to show (ids and counts only)."""


def _under_analyzed(p: Path) -> bool:
    try:
        rel = p.resolve().relative_to(Path(CONFIG.analyzed_path).resolve())
    except (OSError, ValueError):
        return False
    return file_tags._PERSONAL_DIR not in rel.parts and filesystem.SUPERSEDED_DIR not in rel.parts


def _load_target(item: dict, label: str):
    """Fresh read + every gate. Returns (path, text, meta, key, tags)."""
    aid = item["id"]
    try:
        tags = file_tags.load_strict()
    except file_tags.TagStoreUnreadable:
        raise Refused("file-tags sidecar unreadable; nothing changed")
    path = Path(item.get("path") or "")
    if not path.name or not path.is_file() or not _under_analyzed(path):
        raise Refused(f"{aid}: analysis file not found; rescan")
    try:
        text = filesystem._read_text_raw(path)
    except OSError:
        raise Refused(f"{aid}: analysis unreadable")
    meta, body = frontmatter.parse(text)
    key = meta.get("source_file") if isinstance(meta.get("source_file"), str) else None
    if not meta or not key or file_tags.analysis_id(key) != aid:
        raise Refused(f"{aid}: analysis identity mismatch; rescan")
    if file_tags.scope_resolution(path, text=text, tags=tags)[0] == "personal":
        raise Refused(f"{aid}: personal scope; refused")
    record = tags.get(aid)
    sidecar = record.get("speakers") if isinstance(record, dict) and isinstance(record.get("speakers"), dict) else {}
    labels = speakers.unresolved_labels(meta, body, sidecar_speakers=sidecar)
    if any(_nk(b) == _nk(label) for b in labels.blocked):
        raise Refused(f"{aid}: label is pinned unresolved by a manual override")
    if not any(_nk(l) == _nk(label) for l in labels):
        raise Refused(f"{aid}: label is no longer unresolved; rescan")
    return path, text, meta, key, sidecar


def _shareable(path: Path, key: str):
    rs = _bin("resolve_speakers")
    try:
        manifest = rs.manifest_mod.load()
    except (OSError, ValueError):
        manifest = {}
    return rs._shareable_sibling(path, key, manifest if isinstance(manifest, dict) else {})


def _sidecar_speakers(aid: str) -> dict:
    record = file_tags.load_strict().get(aid)
    sp = record.get("speakers") if isinstance(record, dict) else None
    return dict(sp) if isinstance(sp, dict) else {}


def _apply_name(item: dict, label: str, name: str, source: str) -> dict:
    """Write `label -> name` into the analysis (+ shareable); sidecar too for 'manual'.

    Everything is validated first; then sidecar, internal file, shareable. A failed
    file write restores what was already written (files and sidecar).
    """
    aid = item["id"]
    path, text, _meta, key, _sidecar = _load_target(item, label)
    rs = _bin("resolve_speakers")
    new_text = speakers.apply_to_text(text, {label: name}, {label: source}, is_shareable=False)
    rs._check_body(text, new_text)
    share = _shareable(path, key)
    share_old = share_new = None
    if share is not None:
        share_old = filesystem._read_text_raw(share)
        share_new = speakers.apply_to_text(share_old, {label: name}, {label: source}, is_shareable=True)
        rs._check_body(share_old, share_new)
        if any(k in frontmatter.parse(share_new)[0] for k in rs._CALENDAR_KEYS):
            raise Refused(f"{aid}: shareable copy would carry calendar fields")
    prev = None
    if source == "manual":
        try:
            prev = _sidecar_speakers(aid)          # fresh read: don't clobber a concurrent edit
            file_tags.set(aid, speakers={**prev, label: name})
        except Exception:
            raise Refused(f"{aid}: sidecar write failed; nothing changed")
    written: list = []
    try:
        if new_text != text:
            filesystem.write_text(path, new_text)
            written.append((path, text))
        if share_new is not None and share_new != share_old:
            filesystem.write_text(share, share_new)
            written.append((share, share_old))
    except OSError:
        clean = True
        for p, old in reversed(written):
            try:
                filesystem.write_text(p, old)
            except OSError:
                clean = False
        if prev is not None:
            try:
                file_tags.set(aid, speakers=prev)
            except Exception:
                clean = False
        raise Refused(f"{aid}: writing the analysis failed; " + (
            "changes rolled back" if clean else "rollback incomplete; restore from backup"))
    return {"name": name, "source": source}


def _find(items, aid, label, *, kind=None, want="open"):
    decided: list = []
    for item in items:
        if item.get("id") != aid or _nk(item.get("label")) != _nk(label):
            continue
        if kind and item.get("kind") != kind:
            continue
        if want == "open" and _listed(item):
            return item
        if want == "decided" and not _is_open(item):
            decided.append(item)
    # Prefer the row that actually wrote something: a nameless Wrong and the manual
    # assignment that followed it share (aid, label).
    return next((i for i in decided if i.get("applied") or i.get("verdict") == "left"),
                decided[0] if decided else None)


def _commit(data: dict, path: Path | None, ok_msg: str) -> tuple[bool, str]:
    try:
        save(data, path)
    except OSError:
        return False, "analysis updated but the queue could not be saved; rescan to reconcile"
    return True, ok_msg


def _learn(item: dict, name: str, *, extra: bool = False, confusion: bool = False) -> list:
    """Feed one written decision into speaker_memory; returns the effects for undo."""
    series = item.get("series") or ""
    effects = []
    if extra:
        effects.append(speaker_memory.record_assignment(series, name, invitees=item.get("invitees") or []))
    if confusion:
        # A manual row after a nameless Wrong carries the rejected proposal as `rejected`.
        effects.append(speaker_memory.record_confusion(series, item.get("proposed") or item.get("rejected"), name))
    effects.append(speaker_memory.record_variant(item.get("label"), name))
    return [e for e in effects if e]


def _commit_learned(data: dict, path, item: dict, learned: list, ok_msg: str) -> tuple[bool, str]:
    if learned:
        item["learned"] = learned
    ok, msg = _commit(data, path, ok_msg)
    if not ok:
        speaker_memory.forget(learned)
    return ok, msg


def decide(aid: str, label: str, verdict: str, *, name: str | None = None, path: Path | None = None) -> tuple[bool, str]:
    """Record a verdict on a proposal. Returns (ok, message); never raises."""
    try:
        if verdict not in VERDICTS:
            return False, "unknown verdict"
        data = load(path)
        item = _find(data["items"], aid, label, kind="proposal")
        if item is None:
            return False, "no such proposal in the queue"
        raw, name = name or "", (name or "").strip()
        edited = verdict == "right" and bool(name) and _nk(name) != _nk(item["proposed"])
        if edited or (verdict == "wrong" and name):
            name = _valid_name(raw)
            if name is None:
                return False, _BAD_NAME
        if edited and speakers._fold(name) != speakers._fold(item["proposed"]):
            verdict = "wrong"                    # a different person, not a spelling fix
        learned: list = []
        if verdict == "right":
            if edited:                           # spelling fix: right, but written as a manual name
                item["applied"] = _apply_name(item, item["label"], name, "manual")
                item["correct_name"] = name
            else:
                item["applied"] = _apply_name(item, item["label"], item["proposed"], item["source"])
            learned = _learn(item, item["correct_name"] if edited else item["proposed"])
            msg = f"{aid}: recorded right and wrote the name"
        elif verdict == "wrong":
            if name:
                item["applied"] = _apply_name(item, item["label"], name, "manual")
                item["correct_name"] = name
                learned = _learn(item, name, extra=True, confusion=True)
                msg = f"{aid}: recorded wrong" + (" (different name)" if edited else "") + "; wrote the corrected name"
            else:
                msg = f"{aid}: recorded wrong; label stays unresolved"
                manual = _find(data["items"], aid, label, kind="manual")
                if manual is None:
                    manual = {
                        **{k: item.get(k) for k in ("id", "label", "tier", "path", "meeting_date", "file_label",
                                                    "snippets", "series", "invitees")},
                        "proposed": None, "source": None, "kind": "manual", "verdict": None,
                        "decided_at": None, "correct_name": None, "note": "",
                        "suggestions": [s for s in item.get("suggestions") or []
                                        if speakers._fold(s) != speakers._fold(item["proposed"])],
                    }
                    data["items"].append(manual)
                manual["rejected"] = item["proposed"]
        else:
            msg = f"{aid}: recorded unsure"
        item["verdict"] = verdict
        item["decided_at"] = _now()
        return _commit_learned(data, path, item, learned, msg)
    except Refused as e:
        return False, str(e)
    except Exception as e:  # never raise to the UI
        return False, f"{aid}: unexpected {type(e).__name__}; nothing recorded"


def assign(aid: str, label: str, name: str, *, path: Path | None = None) -> tuple[bool, str]:
    """Manual assignment for an unresolved label (sidecar + frontmatter)."""
    try:
        name = _valid_name(name)
        if name is None:
            return False, _BAD_NAME
        data = load(path)
        item = _find(data["items"], aid, label, kind="manual")
        if item is None:
            return False, "no such unresolved label in the queue"
        item["applied"] = _apply_name(item, item["label"], name, "manual")
        item["verdict"], item["correct_name"], item["decided_at"] = "assigned", name, _now()
        learned = _learn(item, name, extra=True, confusion=bool(item.get("rejected")))
        return _commit_learned(data, path, item, learned, f"{aid}: assigned")
    except Refused as e:
        return False, str(e)
    except Exception as e:
        return False, f"{aid}: unexpected {type(e).__name__}; nothing recorded"


def leave_unresolved(aid: str, label: str, *, path: Path | None = None) -> tuple[bool, str]:
    """Pin the label blank in the sidecar so no resolver proposes it again."""
    try:
        data = load(path)
        item = _find(data["items"], aid, label, kind="manual")
        if item is None:
            return False, "no such unresolved label in the queue"
        _load_target(item, item["label"])      # same gates; also proves the store is readable
        record = file_tags.load_strict().get(aid)
        current = record.get("speakers") if isinstance(record, dict) and isinstance(record.get("speakers"), dict) else {}
        try:
            file_tags.set(aid, speakers={**current, item["label"]: ""})
        except Exception:
            return False, f"{aid}: sidecar write failed"
        item["verdict"], item["decided_at"] = "left", _now()
        return _commit(data, path, f"{aid}: left unresolved")
    except Refused as e:
        return False, str(e)
    except Exception as e:
        return False, f"{aid}: unexpected {type(e).__name__}; nothing recorded"


def _changed(aid: str) -> tuple[bool, str]:
    return False, f"{aid}: the label changed since this decision; nothing undone"


def undo(aid: str, label: str, *, kind: str | None = None, path: Path | None = None) -> tuple[bool, str]:
    """Revert a decision that wrote files (or pinned a label) and clear its verdict.

    Refused if the file or sidecar now holds a different value than the decision wrote.
    """
    try:
        data = load(path)
        item = _find(data["items"], aid, label, kind=kind or None, want="decided")
        if item is None or not (item.get("applied") or item.get("verdict") == "left"):
            return False, "nothing to undo"
        tags = file_tags.load_strict()
        applied = item.get("applied") or {}
        record = tags.get(aid)
        current = dict(record.get("speakers") or {}) if isinstance(record, dict) and isinstance(record.get("speakers"), dict) else {}
        k = next((x for x in current if _nk(x) == _nk(item["label"])), None)
        if item.get("verdict") == "left":
            if k is not None and current[k] != "":
                return _changed(aid)
        elif applied.get("source") == "manual" and k is not None and _nk(current[k]) != _nk(applied.get("name")):
            return _changed(aid)
        p = Path(item.get("path") or "")
        writes: list = []
        if applied:
            if not p.is_file() or not _under_analyzed(p):
                return False, f"{aid}: analysis file not found; rescan"
            text = filesystem._read_text_raw(p)
            meta = frontmatter.parse(text)[0]
            key = meta.get("source_file") if isinstance(meta.get("source_file"), str) else ""
            if not key or file_tags.analysis_id(key) != aid:
                return False, f"{aid}: analysis identity mismatch; rescan"
            if file_tags.scope_resolution(p, text=text, tags=tags)[0] == "personal":
                return False, f"{aid}: personal scope; refused"
            rs = _bin("resolve_speakers")
            share = _shareable(p, key)
            share_old = filesystem._read_text_raw(share) if share is not None else None
            for t in (text, share_old):
                sp = frontmatter.parse(t)[0].get("speakers") if t is not None else None
                sp = sp if isinstance(sp, dict) else {}
                fk = next((x for x in sp if _nk(x) == _nk(item["label"])), None)
                if fk is not None and _nk(sp[fk]) != _nk(applied.get("name")):
                    return _changed(aid)
            new_text = speakers.undo_label(text, item["label"])
            rs._check_body(text, new_text)
            share_new = speakers.undo_label(share_old, item["label"]) if share is not None else None
            if share is not None:
                rs._check_body(share_old, share_new)
            if new_text != text:
                writes.append((p, new_text))
            if share is not None and share_new != share_old:
                writes.append((share, share_new))
        learned = item.get("learned") or []
        # Forget before any write: on failure nothing has changed yet. Anything failing
        # after it re-records, so the queue's `learned` and the memory stay in step and
        # a retried undo does not decrement twice.
        if not speaker_memory.forget(learned):
            return False, f"{aid}: speaker memory could not be updated; nothing undone"
        try:
            for target, new in writes:
                filesystem.write_text(target, new)
            if k is not None and (item.get("verdict") == "left" or applied.get("source") == "manual"):
                fresh = _sidecar_speakers(aid)
                fk = next((x for x in fresh if _nk(x) == _nk(item["label"])), None)
                if fk is not None:
                    del fresh[fk]
                    file_tags.set(aid, speakers=fresh)
            for field in ("applied", "correct_name", "learned"):
                item.pop(field, None)
            item["verdict"] = item["decided_at"] = None
            ok, msg = _commit(data, path, f"{aid}: undone")
        except Exception:
            speaker_memory.restore(learned)
            raise
        if not ok:
            speaker_memory.restore(learned)
        return ok, msg
    except file_tags.TagStoreUnreadable:
        return False, "file-tags sidecar unreadable; nothing changed"
    except Exception as e:
        return False, f"{aid}: unexpected {type(e).__name__}; nothing undone"
