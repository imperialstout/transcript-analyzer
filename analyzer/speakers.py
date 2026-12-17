"""Pure calendar-to-speaker matching and resolution logic (no I/O)."""

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import frontmatter

# Tier thresholds, in minutes (start_delta = recording start - event start).
TIER_A_MIN_DELTA_MIN = -10
TIER_A_MAX_DELTA_MIN = 15
TIER_A_MIN_OVERLAP = 0.5
TIER_C_AFTER_END_MAX_MIN = 10
ATTENDEE_CAP = 25
DEFAULT_WINDOW_MINUTES = 30

_CALENDAR_KEYS = ("calendar_event", "calendar_start", "calendar_attendees")

_ZONES = {
    "CET": "Europe/Berlin", "CEST": "Europe/Berlin",
    "EST": "America/New_York", "EDT": "America/New_York",
    "CST": "America/Chicago", "CDT": "America/Chicago",
    "MST": "America/Denver", "MDT": "America/Denver",
    "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles",
    "UTC": "UTC", "GMT": "UTC",
}
_GEMINI_TIME = re.compile(
    r"(\d{4})[_\-/](\d{2})[_\-/](\d{2})[ T]+(\d{2})[_:.](\d{2})\s+([A-Za-z]{2,5})\b"
)
_SPEAKER_N = re.compile(r"\bspeaker\s+\d+\b", re.IGNORECASE)
_HEDGE_MARKERS = ("unidentified", "surname unknown", "(?", " or ", "likely", "unknown")


@dataclass
class MatchResult:
    tier: str  # 'A' | 'B' | 'C' | 'none'
    event: object = None
    candidates: list = field(default_factory=list)


class Labels(list):
    """Unresolved labels in order; `.blocked` lists those the sidecar pins to ''."""

    def __init__(self, labels=(), blocked=()):
        super().__init__(labels)
        self.blocked = list(blocked)


@dataclass
class Resolution:
    speakers: dict = field(default_factory=dict)
    sources: dict = field(default_factory=dict)
    unresolved: list = field(default_factory=list)
    reasons: dict = field(default_factory=dict)
    # Labels held back for human review (P7b): proposed name, its source, and the
    # names it was previously confused with. Never applied by the resolver.
    review: dict = field(default_factory=dict)
    review_sources: dict = field(default_factory=dict)
    review_with: dict = field(default_factory=dict)


def _nk(s) -> str:
    return " ".join(unicodedata.normalize("NFC", str(s or "")).casefold().split())


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ------------------------------------------------------------------ windows

def recording_window(start_utc, duration_secs, *, default_minutes=DEFAULT_WINDOW_MINUTES):
    """(start, end) in UTC; a missing or non-positive duration uses `default_minutes`."""
    start = _utc(start_utc)
    if isinstance(duration_secs, (int, float)) and not isinstance(duration_secs, bool) and duration_secs > 0:
        return start, start + timedelta(seconds=duration_secs)
    return start, start + timedelta(minutes=default_minutes)


def gemini_filename_time(name):
    """(start_utc, end_utc) from a name like '2026_12_11 13_00 CET', else None."""
    m = _GEMINI_TIME.search(name or "")
    if not m:
        return None
    zone = _ZONES.get(m.group(6).upper())
    if zone is None:
        return None
    y, mo, d, h, mi = (int(m.group(i)) for i in range(1, 6))
    try:
        local = datetime(y, mo, d, h, mi, tzinfo=ZoneInfo(zone))
    except ValueError:
        return None
    return recording_window(local, None)


# ------------------------------------------------------------------ tiers

def _declined_by_self(event) -> bool:
    return any(
        a.is_self and (a.status or "").lower() == "declined"
        for a in getattr(event, "attendee_details", None) or []
    )


def _eligible(event) -> bool:
    return (
        not event.all_day
        and event.start is not None
        and event.end is not None
        and not _declined_by_self(event)
    )


def _metrics(window, event):
    """(start_delta_min, overlap_frac, minutes_after_event_end)."""
    rec_s, rec_e = _utc(window[0]), _utc(window[1])
    ev_s, ev_e = _utc(event.start), _utc(event.end)
    delta = (rec_s - ev_s).total_seconds() / 60
    after_end = (rec_s - ev_e).total_seconds() / 60
    overlap = max(0.0, (min(rec_e, ev_e) - max(rec_s, ev_s)).total_seconds())
    shorter = min((rec_e - rec_s).total_seconds(), (ev_e - ev_s).total_seconds())
    return delta, (overlap / shorter if shorter > 0 else 0.0), after_end


def match_event(window, events, *, tzinfo_local=None):
    """Tier a recording window against calendar events (A unique, B ambiguous, C adjacent)."""
    eligible = [e for e in events if _eligible(e)]
    strong, adjacent = [], []
    for e in eligible:
        delta, overlap_frac, after_end = _metrics(window, e)
        if TIER_A_MIN_DELTA_MIN <= delta <= TIER_A_MAX_DELTA_MIN and overlap_frac >= TIER_A_MIN_OVERLAP:
            strong.append(e)
        elif 0 <= after_end <= TIER_C_AFTER_END_MAX_MIN or (delta > TIER_A_MAX_DELTA_MIN and after_end < 0):
            adjacent.append(e)
    if len(strong) == 1:
        return MatchResult("A", strong[0], [strong[0]])
    if len(strong) > 1:
        return MatchResult("B", None, strong)
    if adjacent:
        return MatchResult("C", None, adjacent)
    tz = tzinfo_local or timezone.utc
    day = _utc(window[0]).astimezone(tz).date()
    same_day = [e for e in eligible if _utc(e.start).astimezone(tz).date() == day]
    return MatchResult("none", None, sorted(same_day, key=lambda e: _utc(e.start)))


# ------------------------------------------------------------------ attendee names

def _title(s: str) -> str:
    return re.sub(r"[^\W\d_]+", lambda m: m.group().capitalize(), s)


def _email_local(detail) -> str:
    for raw in (detail.email, detail.name):
        if raw and "@" in raw:
            return raw.split("@", 1)[0].split("+", 1)[0].strip().lower()
    return ""


_WORD = r"[^\W\d_]+(?:['\u2019\-][^\W\d_]+)*"
_LAST_FIRST = re.compile(rf"^({_WORD}(?: {_WORD}){{0,2}}), ({_WORD}(?: {_WORD}){{0,2}})$")


def _fold(s) -> str:
    """Case/accent/apostrophe/hyphen/period-insensitive key for matching a known spelling."""
    decomposed = unicodedata.normalize("NFKD", str(s or ""))
    kept = "".join(c for c in decomposed if not unicodedata.combining(c) and c not in "'\u2019\u2018`-.")
    return " ".join(kept.casefold().split())


def _canonical(display: str) -> str:
    """'Last, First [Middle]' -> 'First [Middle] Last'; anything else is returned unchanged."""
    m = _LAST_FIRST.match(" ".join(display.split()))
    return f"{m.group(2)} {m.group(1)}" if m else display


def attendee_name(detail, known_names):
    """(name | None, confident); a raw email is never returned as a name."""
    known = {_nk(k): k for k in known_names or [] if k}
    folded = {_fold(k): k for k in known_names or [] if k}

    display = (detail.name or "").strip()
    if " " in display and "@" not in display:
        name = _canonical(display)
        return folded.get(_fold(name), name), True

    local = _email_local(detail)
    if not local:
        return None, False

    parts = [p for p in local.split(".") if p]
    if len(parts) >= 2 and len(parts[0]) >= 2 and all(re.fullmatch(r"[^\W\d_]+(?:['\-][^\W\d_]+)*", p) for p in (parts[0], parts[-1])):
        derived = f"{_title(parts[0])} {_title(parts[-1])}"
        if _fold(derived) in folded:
            return folded[_fold(derived)], True
        return derived, False

    squashed = _nk(local.replace(".", ""))
    hits = set()
    for full in known.values():
        tokens = full.split()
        if len(tokens) >= 2 and _nk(tokens[0][0] + tokens[-1]) == squashed:
            hits.add(full)
    if len(hits) == 1:
        return hits.pop(), True
    return None, False


def event_attendee_names(event, known_names, *, exclude_self=True, cap=ATTENDEE_CAP):
    """Deduped attendee names, skipping self (optional), declined, rooms and unnameable entries."""
    out, seen = [], set()
    for d in getattr(event, "attendee_details", None) or []:
        if exclude_self and d.is_self:
            continue
        if (d.status or "").lower() == "declined" or (d.role or "").lower() == "non-participant":
            continue
        name, _ = attendee_name(d, known_names)
        if not name or _nk(name) in seen:
            continue
        seen.add(_nk(name))
        out.append(name)
        if len(out) >= cap:
            break
    return out


# ------------------------------------------------------------------ label detection

def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if v is not None and str(v).strip()]
    return [str(value).strip()] if str(value).strip() else []


def _is_hedged(entry: str) -> bool:
    low = entry.lower()
    return bool(_SPEAKER_N.search(entry)) or any(m in low for m in _HEDGE_MARKERS)


def unresolved_labels(frontmatter_dict, body, *, sidecar_speakers=None):
    """Labels still needing a name; `.blocked` marks sidecar-pinned-empty ones."""
    meta = frontmatter_dict or {}
    if meta.get("participants_unresolved") is not None:
        raw = _as_list(meta.get("participants_unresolved"))
    else:
        raw = []
        for entry in _as_list(meta.get("participants")):
            if _is_hedged(entry):
                m = _SPEAKER_N.search(entry)
                raw.append(m.group() if m else entry)
        raw.extend(m.group() for m in _SPEAKER_N.finditer(body or ""))

    resolved = {
        _nk(k) for k, v in (meta.get("speakers") or {}).items() if str(v or "").strip()
    }
    sidecar = {_nk(k): str(v or "").strip() for k, v in (sidecar_speakers or {}).items()}
    resolved |= {k for k, v in sidecar.items() if v}

    labels, seen = [], set()
    for label in raw:
        key = _nk(label)
        if key in seen or key in resolved:
            continue
        seen.add(key)
        labels.append(label)
    blocked = [label for label in labels if sidecar.get(_nk(label)) == "" and _nk(label) in sidecar]
    return Labels(labels, blocked)


# ------------------------------------------------------------------ resolution

_REVIEW_CONFUSED = "needs review: previously confused in this series"
_REVIEW_LEARNED = "needs review: learned attendee not on the invite"
_REVIEW_SERIES = "needs review: this series has a recorded confusion"


def resolve(labels, event_attendees, *, self_name, sidecar_speakers, named_participants, pick_fn=None,
            extra_candidates=None, confusions=None):
    """Map unresolved labels to calendar attendees by the 2-person rule or a constrained pick.

    `extra_candidates` (learned, not invited) only widen the pool; a label that lands
    on one, or on a name in a recorded `confusions` pair, goes to `review` instead of
    being resolved. Any confusion for the series also blocks the 2-person rule.
    """
    res = Resolution()
    sidecar = {_nk(k): (k, str(v or "").strip()) for k, v in (sidecar_speakers or {}).items()}
    taken = {_nk(n) for n in named_participants or []}

    for _, (label, value) in sidecar.items():
        if value:
            res.speakers[label] = value
            res.sources[label] = "manual"
            taken.add(_nk(value))

    pending, seen = [], set()
    for label in labels:
        key = _nk(label)
        if key in seen:
            continue
        seen.add(key)
        entry = sidecar.get(key)
        if entry is None:
            pending.append(label)
        elif not entry[1]:
            res.unresolved.append(label)
            res.reasons[label] = "blocked by manual override"

    def fail(reason, targets=None):
        for label in targets if targets is not None else pending:
            if label not in res.speakers:
                res.unresolved.append(label)
                res.reasons[label] = reason

    if not pending:
        return _ordered(res, labels)

    me = _nk(self_name)
    others, seen_o = [], set()
    for a in event_attendees or []:
        k = _nk(a)
        if k and k != me and k not in seen_o:
            seen_o.add(k)
            others.append(a)
    invited = set(seen_o)
    for a in extra_candidates or []:
        k = _nk(a)
        if k and k != me and k not in seen_o and _fold(a) not in {_fold(o) for o in others}:
            seen_o.add(k)
            others.append(a)
    confused: dict = {}
    for c in confusions or []:
        p, a = (c.get("proposed"), c.get("actual")) if isinstance(c, dict) else (None, None)
        if p and a:
            confused.setdefault(_fold(p), []).append(a)
            confused.setdefault(_fold(a), []).append(p)

    def review(label, name, source, reason):
        res.review[label] = name
        res.review_sources[label] = source
        res.review_with[label] = list(dict.fromkeys(confused.get(_fold(name), [])))
        res.reasons[label] = reason

    if not others:
        fail("no calendar attendees to choose from")
        return _ordered(res, labels)

    if len(others) == 1 and len(pending) == 1:
        x = others[0]
        if _nk(x) in taken:
            fail("only other attendee is already named in the transcript")
        elif confused:
            review(pending[0], x, "calendar-2p", _REVIEW_SERIES)
        elif _nk(x) not in invited:
            review(pending[0], x, "calendar-2p", _REVIEW_LEARNED)
        else:
            res.speakers[pending[0]] = x
            res.sources[pending[0]] = "calendar-2p"
        return _ordered(res, labels)

    if len(others) == 1 and len(pending) == 2:
        pool = ([self_name] if self_name else []) + others
    else:
        pool = others + ([self_name] if self_name else [])
    candidates = [c for c in pool if _nk(c) not in taken]

    if pick_fn is None or not candidates:
        fail("no confident calendar match" if candidates else "no unclaimed calendar candidates")
        return _ordered(res, labels)

    try:
        picks = list(pick_fn(list(pending), list(candidates)) or [])
    except Exception:
        fail("speaker pick failed")
        return _ordered(res, labels)

    canon = {_nk(c): c for c in candidates}
    chosen: dict[str, str] = {}
    for p in picks:
        label = next((l for l in pending if _nk(l) == _nk(getattr(p, "label", ""))), None)
        name = canon.get(_nk(getattr(p, "name", None)))
        if label is not None and name is not None:
            chosen[label] = name
    counts = Counter(_nk(n) for n in chosen.values())
    for label in pending:
        name = chosen.get(label)
        if name is not None and counts[_nk(name)] == 1:
            if _fold(name) in confused:
                review(label, name, "calendar-llm", _REVIEW_CONFUSED)
            elif _nk(name) not in invited and _nk(name) != me:
                review(label, name, "calendar-llm", _REVIEW_LEARNED)
            else:
                res.speakers[label] = name
                res.sources[label] = "calendar-llm"
        else:
            fail("no confident calendar match", [label])
    return _ordered(res, labels)


def _ordered(res: Resolution, labels) -> Resolution:
    order = {_nk(l): i for i, l in enumerate(labels)}
    res.unresolved.sort(key=lambda l: order.get(_nk(l), len(order)))
    return res


# ------------------------------------------------------------------ apply / undo

def _dedupe(names) -> list:
    out, seen = [], set()
    for n in names:
        if _nk(n) not in seen:
            seen.add(_nk(n))
            out.append(n)
    return out


def _speaker_values(speakers: dict) -> list:
    return [str(v).strip() for v in speakers.values() if str(v or "").strip()]


def apply_to_text(text, resolution_or_speakers, sources=None, *, event=None, is_shareable=False, known_names=None):
    """Write speakers/participants (and calendar_* unless shareable) into the frontmatter."""
    if isinstance(resolution_or_speakers, Resolution):
        new_speakers, new_sources = resolution_or_speakers.speakers, resolution_or_speakers.sources
    else:
        new_speakers, new_sources = resolution_or_speakers or {}, sources or {}
    new_speakers = {k: str(v).strip() for k, v in new_speakers.items() if str(v or "").strip()}

    meta, _ = frontmatter.parse(text)
    if not meta:
        return text

    fields = {}
    if new_speakers:
        merged = {**(meta.get("speakers") or {}), **new_speakers}
        merged_src = {**(meta.get("speakers_source") or {}),
                      **{k: new_sources[k] for k in new_speakers if k in new_sources}}
        model = _as_list(meta["participants_model"]) if "participants_model" in meta else _as_list(meta.get("participants"))
        participants = _dedupe(model + _speaker_values(merged))
        if "participants_model" not in meta:
            fields["participants_model"] = model
        fields["speakers"] = merged
        if merged_src:
            fields["speakers_source"] = merged_src
        if participants != _as_list(meta.get("participants")):
            fields["participants"] = participants

    if event is not None and not is_shareable:
        fields["calendar_event"] = event.title
        if event.start is not None:
            fields["calendar_start"] = event.start.isoformat()
        fields["calendar_attendees"] = event_attendee_names(event, known_names or [])

    out = frontmatter.set_fields(text, **fields) if fields else text
    if is_shareable:
        out = frontmatter.drop_fields(out, _CALENDAR_KEYS)
    return out


def undo_label(text, label):
    """Remove one resolved label and recompute participants from participants_model."""
    meta, _ = frontmatter.parse(text)
    current = dict(meta.get("speakers") or {})
    key = next((k for k in current if _nk(k) == _nk(label)), None)
    if key is None:
        return text

    del current[key]
    sources = {k: v for k, v in (meta.get("speakers_source") or {}).items() if _nk(k) != _nk(label)}
    remaining = {k: v for k, v in current.items() if str(v or "").strip()}
    has_model = "participants_model" in meta
    model = _as_list(meta.get("participants_model"))

    out = text
    if remaining:
        out = frontmatter.set_fields(out, speakers=remaining, **({"speakers_source": sources} if sources else {}))
        if not sources:
            out = frontmatter.drop_fields(out, ["speakers_source"])
    else:
        out = frontmatter.drop_fields(out, ["speakers", "speakers_source"])

    if has_model:
        participants = _dedupe(model + _speaker_values(remaining))
        if participants != _as_list(meta.get("participants")):
            out = frontmatter.set_fields(out, participants=participants)
        if not remaining:
            out = frontmatter.drop_fields(out, ["participants_model"])
    return out


# ------------------------------------------------------------------ personal hint

def is_personal_calendar(event, personal_calendar_titles):
    """True if the event's calendar title or source matches a configured personal calendar."""
    wanted = {_nk(t) for t in personal_calendar_titles or [] if _nk(t)}
    return bool(wanted) and any(
        _nk(v) in wanted for v in (getattr(event, "calendar", ""), getattr(event, "source", "")) if _nk(v)
    )
