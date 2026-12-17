"""Gate-inflation spot check for the /speakers review (roadmap R2).

Judging hundreds of proposals invites rubber-stamping, which would inflate the
auto-resolve gate. A round re-shows about 10 already-judged calendar rows with
their previous verdict, source and review flag hidden, plus a few seeded decoys:
a row judged Right whose name is swapped for a different person's. A decoy is
known-wrong, so accepting one is direct evidence of rubber-stamping.

Persisted at <state_dir>/speaker-audit.json (never the repo; picked up by
bin/backup_state.py's state glob):

    {"version": 1, "rounds": [round, ...]}        # completed rounds + at most one open

A round is {"id", "started_at", "gate_judged", "entries": [entry, ...]}; an entry
is {"eid", "id", "label", "kind": "replay"|"decoy", "shown", "expected":
"right"|"wrong", "answer", "answered_at"}. Entries hold names and refs only: the
snippets are read from the queue at render time, so nothing else is duplicated and
a row that has since become personal stops being shown.

This module never writes the queue, the file-tags sidecar, speaker memory or any
analysis file: an audit answer changes nothing but this file.
"""
from __future__ import annotations

import json
import random
import re
import threading
from pathlib import Path

from . import paths, speaker_queue as sq, speakers

_AUDIT_PATH = paths.state_dir() / "speaker-audit.json"
VERSION = 1
VERDICTS = ("right", "wrong", "unsure")
REPLAYS = 10
MAX_DECOYS = 3
MAX_WRONG_REPLAYS = 3
MIN_REPLAYS = 3
AGREE_MIN = 0.90
KEEP_ROUNDS = 5
_LOCK = threading.RLock()


# ------------------------------------------------------------------ store

def load(path: Path | None = None) -> dict:
    p = Path(path) if path else _AUDIT_PATH
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": VERSION, "rounds": []}
    if not isinstance(data, dict) or not isinstance(data.get("rounds"), list):
        return {"version": VERSION, "rounds": []}
    data["rounds"] = [r for r in data["rounds"] if isinstance(r, dict) and isinstance(r.get("entries"), list)]
    return data


def save(data: dict, path: Path | None = None) -> None:
    p = Path(path) if path else _AUDIT_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def _entries(rnd: dict) -> list[dict]:
    return [e for e in rnd.get("entries", []) if isinstance(e, dict)]


def _ref(e: dict) -> tuple:
    return (e.get("id"), sq._nk(e.get("label")))


def avail_of(items) -> set:
    """Refs of the queue rows that may be shown. Callers pass countable rows (personal excluded);
    a row whose analysis was merely archived still counts, since the snippets live in the queue."""
    return {(i.get("id"), sq._nk(i.get("label"))) for i in items}


def _live(rnd: dict, avail: set | None = None) -> list[dict]:
    """Entries still answerable: their row is available and, for a decoy, so is the row its name came from."""
    if avail is None:
        return _entries(rnd)
    return [e for e in _entries(rnd) if _ref(e) in avail
            and (not e.get("donor") or tuple(e["donor"]) in avail)]


def _complete(rnd: dict, avail: set | None = None) -> bool:
    if rnd.get("result"):
        return True
    es = _live(rnd, avail)
    return bool(es) and all(e.get("answer") in VERDICTS for e in es)


def current(data: dict, avail: set | None = None) -> dict | None:
    """The newest round that is still being answered, if any (None if nothing in it can be answered)."""
    rounds = data.get("rounds") or []
    if rounds and not _complete(rounds[-1], avail) and _live(rounds[-1], avail):
        return rounds[-1]
    return None


def latest_done(data: dict, avail: set | None = None) -> dict | None:
    for rnd in reversed(data.get("rounds") or []):
        if _complete(rnd, avail):
            return rnd
    return None


# ------------------------------------------------------------------ build a round

def _true_name(item: dict) -> str:
    return item.get("correct_name") or item.get("proposed") or ""


def _pool(items) -> list[dict]:
    """Judged calendar rows a replay can use: decisive, with snippets, spelling-fix rows excluded."""
    out = []
    for i in sq.gate_items(items):
        if i.get("verdict") not in ("right", "wrong") or not i.get("snippets") or not i.get("proposed"):
            continue
        if i["verdict"] == "right" and i.get("correct_name"):
            continue                          # right-with-edit: what was shown differs from what was kept
        out.append(i)
    return out


def _words(text: str) -> set[str]:
    return set(re.findall(r"[^\W\d_]{3,}", speakers._fold(text)))


def _decoy_name(base: dict, pool: list[dict], rng) -> tuple[str, dict] | None:
    """A different person's name taken from another Right-judged row, with that row as the donor.

    Never an invitee, the row's own person, or anyone whose first/last name the snippet mentions.
    """
    true = speakers._fold(_true_name(base))
    invited = {speakers._fold(n) for n in base.get("invitees") or []}
    heard = _words(base.get("snippets") or "")
    names: dict[str, tuple[str, dict]] = {}
    for i in pool:
        if i.get("verdict") != "right" or i["id"] == base["id"]:
            continue
        n = i["proposed"]
        f = speakers._fold(n)
        if not f or f == true or f in invited or _words(n) & heard:
            continue
        names.setdefault(f, (n, i))
    return names[rng.choice(sorted(names))] if names else None


def start(items, *, path: Path | None = None, rng=None) -> tuple[bool, str]:
    """Open a new round from queue items (callers pass countable, non-personal rows).

    An unfinished earlier round is dropped; completed rounds are kept (newest KEEP_ROUNDS).
    """
    try:
        rng = rng or random.SystemRandom()
        pool = _pool(items)
        decoys = max(1, min(MAX_DECOYS, len(pool) // 4))
        shuffled = pool[:]
        rng.shuffle(shuffled)
        wrong = [i for i in shuffled if i["verdict"] == "wrong"][:MAX_WRONG_REPLAYS]
        right = [i for i in shuffled if i["verdict"] == "right"]
        # Decoys come from right-judged rows, kept out of the replay set so no snippet is shown twice.
        decoy_bases = right[:decoys]
        picked = wrong + [i for i in right[decoys:]][:REPLAYS - len(wrong)]
        picked = picked[:REPLAYS]
        if len(picked) < MIN_REPLAYS or not [i for i in picked if i["verdict"] == "right"]:
            return False, (f"judge more proposals first: need at least {MIN_REPLAYS + 1} "
                           f"decided Right/Wrong calendar rows with snippets (have {len(pool)})")
        entries = [{"id": i["id"], "label": i["label"], "kind": "replay", "shown": i["proposed"],
                    "expected": i["verdict"]} for i in picked]
        for base in decoy_bases:
            got = _decoy_name(base, pool, rng)
            if got:
                name, donor = got
                entries.append({"id": base["id"], "label": base["label"], "kind": "decoy", "shown": name,
                                "expected": "wrong", "donor": [donor["id"], sq._nk(donor["label"])]})
        if not any(e["kind"] == "decoy" for e in entries):
            return False, "could not build a decoy from the judged rows; judge more proposals first"
        rng.shuffle(entries)
        for n, e in enumerate(entries):
            e.update(eid=str(n), answer=None, answered_at=None)
        with _LOCK:
            data = load(path)
            done = [r for r in data["rounds"] if _complete(r)]
            rnd = {"id": f"{rng.getrandbits(32):08x}", "started_at": sq._now(),
                   "gate_judged": sum(1 for i in sq.gate_items(items) if not sq._is_open(i)), "entries": entries}
            data["rounds"] = (done + [rnd])[-KEEP_ROUNDS:]
            data["version"] = VERSION
            save(data, path)
        return True, f"spot check started: {len(entries)} rows to re-judge"
    except Exception as e:  # never raise to the UI
        return False, f"unexpected {type(e).__name__}; no spot check started"


# ------------------------------------------------------------------ answer

def answer(eid: str, verdict: str, *, rid: str | None = None, path: Path | None = None) -> tuple[bool, str]:
    """Record one blind verdict on the open round. Writes only the audit file.

    rid, when given, must be the open round's id: a stale form from before a restart is refused.
    """
    try:
        if verdict not in VERDICTS:
            return False, "unknown verdict"
        with _LOCK:
            data = load(path)
            rnd = current(data)
            if rnd is None:
                return False, "no spot check in progress"
            if rid is not None and rid != rnd.get("id"):
                return False, "that spot check was restarted; reload the page"
            entry = next((e for e in _entries(rnd) if e.get("eid") == eid), None)
            if entry is None:
                return False, "no such spot-check row"
            if entry.get("answer") is not None:
                return False, "already answered"
            entry["answer"] = verdict
            entry["answered_at"] = sq._now()
            left = sum(1 for e in _entries(rnd) if e.get("answer") is None)
            if not left:
                rnd["result"] = summary(rnd)
            save(data, path)
        return True, "spot check complete" if not left else f"recorded; {left} left"
    except Exception as e:
        return False, f"unexpected {type(e).__name__}; nothing recorded"


# ------------------------------------------------------------------ results

def summary(rnd: dict | None, avail: set | None = None) -> dict:
    """Agreement and decoy numbers for one round.

    avail, when given, is the set of (analysis id, normalized label) still allowed
    (not personal); other rows are excluded so a vanished row can't block a round.
    """
    if not rnd:
        return {"state": "none"}
    if isinstance(rnd.get("result"), dict):
        return rnd["result"]                       # frozen when the round was finished: later moves can't change it
    es = _live(rnd, avail)
    rep = [e for e in es if e.get("kind") == "replay"]
    dec = [e for e in es if e.get("kind") == "decoy"]
    answered = [e for e in es if e.get("answer") in VERDICTS]
    agree = sum(1 for e in rep if e.get("answer") == e.get("expected"))
    flipped = sum(1 for e in rep if e.get("answer") in ("right", "wrong") and e["answer"] != e.get("expected"))
    caught = sum(1 for e in dec if e.get("answer") == "wrong")
    accepted = sum(1 for e in dec if e.get("answer") == "right")
    done = bool(es) and len(answered) == len(es)
    agreement = agree / len(rep) if rep else 0.0
    reasons = []
    if done:
        if not dec:
            reasons.append("no decoys left to check")
        if rep and agreement < AGREE_MIN:
            reasons.append(f"agreement {agreement:.0%} (< {AGREE_MIN:.0%}): {flipped} flipped")
        if accepted:
            reasons.append(f"{accepted} of {len(dec)} decoys accepted as Right")
    return {
        "state": "done" if done else "open", "id": rnd.get("id"), "started_at": rnd.get("started_at"),
        "gate_judged": rnd.get("gate_judged"), "total": len(es), "answered": len(answered),
        "replays": len(rep), "agree": agree, "flipped": flipped,
        "replay_unsure": sum(1 for e in rep if e.get("answer") == "unsure"),
        "agreement": agreement, "decoys": len(dec), "decoys_caught": caught,
        "decoys_accepted": accepted, "decoys_unsure": sum(1 for e in dec if e.get("answer") == "unsure"),
        "ok": done and bool(dec) and not reasons,
        "reasons": reasons,
    }


def format_summary(s: dict) -> str:
    """Plain-text lines for bin/eval_speakers.py --score (counts only)."""
    if s.get("state") == "none":
        return "  spot check:      not run (run one on /speakers before enabling auto-resolve)"
    if s["state"] == "open":
        return f"  spot check:      in progress ({s['answered']} of {s['total']} answered)"
    verdict = "OK" if s["ok"] else "WARNING: the gate verdicts may be inflated"
    lines = [
        f"  spot check:      {s['agree']} of {s['replays']} replays agree ({s['agreement']:.0%}), "
        f"{s['decoys_caught']} of {s['decoys']} decoys caught, {s['decoys_accepted']} accepted: {verdict}",
    ]
    lines += [f"    - {r}" for r in s["reasons"]]
    return "\n".join(lines)
