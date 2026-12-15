"""Weekly Timecard Compiler.

Reads filed [ANALYZED] outputs for a target week (Mon–Fri), classifies each
meeting into one of the timecard rows using workstream frontmatter + title
keyword rules, then calls Claude to compress the per-row, per-day work into a
≤255-character summary. Writes a [TIMECARD].md file to Analyzed/.

Usage (via synthesize dispatch):
    python -m analyzer synthesize --mode timecard
    python -m analyzer synthesize --mode timecard --date 2026-08-25  # any date in target week

Rows (matching the Slack Weekly Timecard Compiler skill):
    DISW         — Digital Industries Software: CPQ+, RCA PoC + migration, DI-SW work
                   (the separate DISW POC row was merged in 2026-12-08)
    Presales     — Energy, Healthineers, Financial Services opportunity calls
    Z-Project Support — SI RCA governance, design board, architecture, cross-stream
                   (non-billable since the 2026-11-18 role change; uncredited "Z time")
    SI-B Migration — SI-B country rollouts (Germany first) onto the SI-RCA configuration
    Z-Admin      — Internal Salesforce, practice, admin, non-project 1:1s

Bucketing priority order (first match wins; SI-B Migration is checked before step 1):
    1. DISW      — workstream contains "RCA PoC" / "DI-SW RCA", or title has PoC keywords
    2. DISW      — workstream starts with "DI-SW" or contains "DISW" or
                   title keywords: DISW, Digital Industries, BT SW, Neeraj,
                   Tequila, Kortney, landscape, billing
    3. Presales  — workstream or title contains Energy, Healthineers, SHS,
                   Financial Services, SFS, Siemens Energy, SE (presales signals)
    4. Z-Admin   — workstream in ("internal", "internal-salesforce") OR title
                   keywords: Tune-In, Practice Team, RevCloud Community,
                   introduction to, survey, Jodi
    5. Z-Project Support — everything else Siemens (cross-stream, SI*, Siemens All*)
    (Unclassifiable files get a warning and are assigned to Z-Project Support as fallback)

Duration heuristic:
    meeting_type "standup" or "daily" → 30 min; else 60 min.
    If the title contains "30 min" / "30m" / "half hour" → 30 min.
    Result is advisory only (prepended to the LLM input so it can include
    it naturally in the summary, e.g. "1h — arch review, gap analysis").
"""

import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from . import claude_cli
from . import manifest as manifest_mod
from . import prompts as prompts_mod
from .config import CONFIG, model_for
from .synthesize import (
    _files_for_mode,
    _meeting_date,
    _DATE_TOKEN,
)
from . import calendar_reader
from . import file_tags

# ---------------------------------------------------------------------------
# Row constants — names must match what you paste into the timecard system
# ---------------------------------------------------------------------------
ROW_DISW = "Siemens Digital Industries Software (DISW)"
ROW_PRESALES = "Presales"
ROW_Z_PROJECT = "Z-Project Support"
ROW_SI_B = "SI-B Migration"
ROW_OTHER_CLIENT = "Other Client / Non-Siemens Presales"
ROW_ADMIN = "Z-Administrative Tasks"

_ALL_ROWS = [ROW_DISW, ROW_PRESALES, ROW_SI_B, ROW_OTHER_CLIENT, ROW_Z_PROJECT, ROW_ADMIN]

# ---------------------------------------------------------------------------
# Keyword sets for title-based classification
# ---------------------------------------------------------------------------
_DISW_POC_WORKSTREAMS = {"di-sw rca poc", "disw rca poc", "di-sw rca", "rca poc", "disw rca"}
_DISW_POC_TITLE_KW = re.compile(r"\bpoc\b|rca\s+poc|di-sw\s+rca", re.IGNORECASE)

_DISW_TITLE_KW = re.compile(
    r"\b(disw|digital\s+industries|bt\s+sw|neeraj|tequila|kortney|landscape|billing|di-sw)\b",
    re.IGNORECASE,
)
_DISW_WORKSTREAM_PREFIX = re.compile(r"^di-sw|^disw", re.IGNORECASE)

_SX_PRD_KW = re.compile(r"sx[-\s_]?prd|sx-mp|subscription\s+manag|honeycomb", re.IGNORECASE)

_PRESALES_WORKSTREAM_KW = re.compile(
    r"\benergy\b|siemens\s+energy|\bse\b|healthineers|\bshs\b|financial\s+services|\bsfs\b|siemens\s+financial",
    re.IGNORECASE,
)
_PRESALES_TITLE_KW = re.compile(
    r"\benergy\b|siemens\s+energy|\bshs\b|healthineers|financial\s+services|\bsfs\b|siemens\s+financial",
    re.IGNORECASE,
)

# SI-B country rollouts onto the SI-RCA configuration (Germany first).
_SI_B_KW = re.compile(
    r"\bsi[\s-]b\b|\bgermany\b|country\s+(?:readiness|rollout)|readiness\s+pre-?check",
    re.IGNORECASE,
)

# EDA is DI-SW only — never SI RCA.
_EDA_KW = re.compile(r"\beda\b|\bgscs\b", re.IGNORECASE)

# Files that are not billable meetings: Slack canvas exports and ambient audio.
_NOISE_TITLE_KW = re.compile(r"slack\s+canvas|\bmonologue\b", re.IGNORECASE)
_NOISE_BODY_KW = re.compile(r"no meeting content|no analysis produced", re.IGNORECASE)

_ADMIN_TITLE_KW = re.compile(
    r"tune-in|practice\s+team|revcloud\s+community|introduction\s+to|survey\b|jodi\b"
    r"|revcloud\s+and\s+spiff|spiff\s+practice|rc\s+practice|revenue\s+cloud\s+practice"
    r"|break\s+room\b"
    r"|tune\s+in\b|all\s+company\s+call|financial\s+results|world\s+tour"
    r"|\bai-201\b|revcloud\s+learning|meet\s+and\s+greet|emerging\s+specialist",
    re.IGNORECASE,
)
_ADMIN_WORKSTREAMS = {"internal", "internal-salesforce"}

_TAYO_TITLE_KW = re.compile(r"\btayo\b", re.IGNORECASE)
_ONE_ON_ONE_TYPES = {"1-on-1", "1:1", "one-on-one", "1on1"}

_DURATION_SHORT = re.compile(r"30\s*min|30m\b|half\s+hour", re.IGNORECASE)
_SHORT_MEETING_TYPES = {"standup", "daily", "stand-up", "standup/scrum"}


# ---------------------------------------------------------------------------
# Frontmatter parsing
# ---------------------------------------------------------------------------
_FM_PARTICIPANTS = re.compile(r"^participants:\s*\[([^\]]*)\]", re.MULTILINE)
_FM_WORKSTREAM = re.compile(r"^workstream:\s*(.+)$", re.MULTILINE)
_FM_MEETING_TYPE = re.compile(r"^meeting_type:\s*(.+)$", re.MULTILINE)


@dataclass
class _FileMeta:
    path: Path
    meeting_date: Optional[date]
    title: str
    workstream: str
    meeting_type: str
    participants: list[str]
    row: str = ""
    duration_min: int = 60


def _parse_meta(path: Path) -> _FileMeta:
    try:
        head = path.read_text(encoding="utf-8")[:3000]
    except OSError:
        head = ""

    ws_m = _FM_WORKSTREAM.search(head)
    workstream = ws_m.group(1).strip() if ws_m else ""

    mt_m = _FM_MEETING_TYPE.search(head)
    meeting_type = mt_m.group(1).strip() if mt_m else ""

    pt_m = _FM_PARTICIPANTS.search(head)
    participants = []
    if pt_m:
        raw = pt_m.group(1)
        participants = [p.strip().strip("'\"") for p in raw.split(",") if p.strip()]

    # Title: strip leading timestamp + trailing [TAG] from filename
    name = path.stem
    title = re.sub(r"^\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}\s*-\s*", "", name)
    title = re.sub(r"\s*\[(?:ANALYZED|SHAREABLE|[A-Z ]+)\]\s*$", "", title)
    title = re.sub(r"\s*-\s*\d{4}-\d{2}-\d{2}\s*$", "", title).strip()

    return _FileMeta(
        path=path,
        meeting_date=_meeting_date(path),
        title=title,
        workstream=workstream,
        meeting_type=meeting_type,
        participants=participants,
    )


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

def _is_noise_file(meta: _FileMeta) -> bool:
    if _NOISE_TITLE_KW.search(meta.title):
        return True
    try:
        head = meta.path.read_text(encoding="utf-8")[:1500]
    except OSError:
        return False
    return len(head) < 800 and bool(_NOISE_BODY_KW.search(head))


def _personal_metas(analyzed_path: Path, days: set[date], tags: dict) -> list[_FileMeta]:
    """Personal-scope analyses in ``days`` — the Analyzed/ root plus the _Personal/
    quarantine. Used only to suppress matching calendar events."""
    personal_dir = analyzed_path / file_tags._PERSONAL_DIR
    candidates = list(analyzed_path.glob("*[[]ANALYZED[]]*"))
    if personal_dir.is_dir():
        candidates += personal_dir.rglob("*[[]ANALYZED[]]*")
    out = []
    for f in candidates:
        if not f.is_file() or _meeting_date(f) not in days:
            continue
        if file_tags.scope_of(f, tags=tags) == "personal":
            out.append(_parse_meta(f))
    return out


def _classify(meta: _FileMeta, tags: Optional[dict] = None) -> Optional[str]:
    """Return the timecard row for a file, or None when it must not be billed at all (personal).

    ``tags`` is a preloaded ``file_tags.load()`` dict; ``None`` loads the sidecar for this call.
    """
    # Scope pre-check. Only an explicit scope (_Personal path, sidecar override, or the
    # model's frontmatter) short-circuits; a rules-derived "internal" falls through to the
    # keyword logic below, which has its own priority order (e.g. DISW outranks admin
    # title keywords). Calendar stubs carry no file, so they skip the check entirely.
    if meta.path != Path("."):
        scope, source = file_tags.scope_resolution(meta.path, tags=tags)
        if source not in ("rules", "default"):
            if scope == "personal":
                return None
            if scope == "internal":
                return ROW_ADMIN
            if scope == "other-client":
                return ROW_OTHER_CLIENT

    ws_lower = meta.workstream.lower().strip()
    title_lower = meta.title.lower()
    participants_lower = {p.lower() for p in meta.participants}

    # 0a. Tayo 1:1s are practice time, never a Siemens row, even when the
    #     conversation covers Siemens programs.
    if _TAYO_TITLE_KW.search(meta.title) or (
        meta.meeting_type.lower() in _ONE_ON_ONE_TYPES
        and any("tayo" in p for p in participants_lower)
    ):
        return ROW_ADMIN

    # 0b. SX-PRD / subscription management is presales, regardless of participants
    if _SX_PRD_KW.search(meta.workstream) or _SX_PRD_KW.search(meta.title):
        return ROW_PRESALES

    # 0c. SI-B Migration — country rollouts (billed separately from SI RCA)
    if _SI_B_KW.search(meta.workstream) or _SI_B_KW.search(meta.title):
        return ROW_SI_B

    # 1. DI-SW RCA PoC / migration work — billed to DISW since 2026-12-08 (the internally
    #    funded DISW POC project closed). No participant rule: Colin also does SI RCA design.
    if any(kw in ws_lower for kw in _DISW_POC_WORKSTREAMS):
        return ROW_DISW
    if _DISW_POC_TITLE_KW.search(meta.title):
        return ROW_DISW

    # 2. DISW — workstream prefix or title keyword
    if _DISW_WORKSTREAM_PREFIX.match(ws_lower):
        return ROW_DISW
    if _DISW_TITLE_KW.search(meta.title) or _EDA_KW.search(meta.title):
        return ROW_DISW

    # 3. Presales — workstream or title keyword signals Energy / Healthineers / FS
    if _PRESALES_WORKSTREAM_KW.search(meta.workstream):
        return ROW_PRESALES
    if _PRESALES_TITLE_KW.search(meta.title):
        return ROW_PRESALES

    # 4. Admin — workstream or title keyword
    if ws_lower in _ADMIN_WORKSTREAMS:
        return ROW_ADMIN
    if _ADMIN_TITLE_KW.search(meta.title):
        return ROW_ADMIN

    # 5. Z-Project Support (SI RCA, non-billable) — everything else Siemens
    #    (cross-stream, SI*, Siemens All*, etc.). Also catches unclassified / unknown.
    return ROW_Z_PROJECT


def _duration(meta: _FileMeta) -> int:
    if _DURATION_SHORT.search(meta.title):
        return 30
    if meta.meeting_type.lower() in _SHORT_MEETING_TYPES:
        return 30
    return 60


def _classify_calendar_event(ev: "calendar_reader.CalendarEvent") -> str:
    """Map a CalendarEvent to a timecard row using the same rules as _classify()."""
    # Synthesize a pseudo _FileMeta from the calendar event for reuse
    participants = [p for p in ev.attendees if p]
    meta = _FileMeta(
        path=Path("."),
        meeting_date=ev.start.date() if ev.start else None,
        title=ev.title,
        workstream="",
        meeting_type="",
        participants=participants,
    )
    return _classify(meta)


def _duration_from_calendar(ev: "calendar_reader.CalendarEvent") -> int:
    if ev.start and ev.end:
        mins = int((ev.end - ev.start).total_seconds() / 60)
        return 30 if mins <= 35 else 60
    return 60


# ---------------------------------------------------------------------------
# LLM compression call
# ---------------------------------------------------------------------------

_COMPRESS_SYSTEM_CLIENT = (
    "You are writing a timecard entry that a Siemens client will read to approve billable time.\n"
    "RULES — read carefully:\n"
    "- HARD limit: 255 characters total (including spaces). Count before outputting.\n"
    "- Frame as professional consulting work: architecture decisions, design reviews, stakeholder "
    "alignment, technical analysis, solution design. Justify the value of the time.\n"
    "- Actions and decisions ONLY. Drop internal process detail, uncertainty, and team friction.\n"
    "- Never name internal Salesforce team members or reference internal Salesforce dynamics.\n"
    "- Never mention staffing changes, departures, offboarding, backfill, resourcing, roll-off, "
    "escalations to Salesforce leadership, or account-team/engagement-model discussions. "
    "Omit those items entirely; if a meeting was only that, describe it as 'program resourcing and "
    "delivery planning'.\n"
    "- Do not name individuals at all except client executives where essential; prefer roles/topics.\n"
    "- Use comma-separated shorthand: 'pricing engine design review, amendment logic validated, "
    "UC3 scope aligned with client stakeholders'.\n"
    "- Include total hours at the start only if >1h, e.g. '(3h)'.\n"
    "- If you cannot fit everything, drop the least-important items — never exceed 255.\n"
    "- Output ONLY the summary. No preamble, labels, or explanation."
)

_COMPRESS_SYSTEM_INTERNAL = (
    "You are a timecard assistant. Summarize a day's meetings into ONE plain-text entry.\n"
    "RULES — read carefully:\n"
    "- HARD limit: 255 characters total (including spaces). Count before outputting.\n"
    "- Actions and decisions ONLY. Drop context, background, and informational content.\n"
    "- Use comma-separated shorthand: 'arch decision on X, unblocked Y, reviewed Z'.\n"
    "- Include total hours at the start only if >1h, e.g. '(3h)'.\n"
    "- If you cannot fit everything, drop the least-important items — never exceed 255.\n"
    "- Output ONLY the summary. No preamble, labels, or explanation."
)

_CLIENT_FORBIDDEN = re.compile(
    r"backfill|offboard|departure|depart\b|roll-?\s?off|resourc|staffing|engagement model|"
    r"\bEMs?\b|escalat\w* (?:path|to Brad)|Sanjay|Neeraj|Tequila|Kortney|Bill Schermer|Spielvogel|"
    r"transition (?:managed|scoped)|coverage",
    re.IGNORECASE,
)

_ROW_SCOPE = {
    ROW_Z_PROJECT: (
        "SCOPE: this entry is for non-billable Smart Infrastructure (SI) RCA program support only. Many source meetings "
        "are mixed-topic. Include ONLY SI RCA work (BuildingX, DocGen, SI pricing/quote scaling, "
        "translation, UC0-UC3, SIT/E2E readiness, Design Board). OMIT anything about the DI-SW PoC, "
        "DI-SW/EDA/GSCS, BRE-limit PoC workarounds, account pipeline, and SX-PRD/subscription management."
    ),
    ROW_SI_B: (
        "SCOPE: this entry is for the SI-B Migration project only — rolling additional SI-B countries "
        "(Germany first) onto RCA using the SI-RCA configuration: country readiness pre-check, "
        "global-template deviation, localization, integration/data readiness. OMIT SI RCA build work, "
        "DI-SW, and SX-PRD."
    ),
    ROW_DISW: (
        "SCOPE: this entry is for Digital Industries Software (DI-SW) only, including the DI-SW RCA "
        "proof-of-concept and CPQ-to-RCA migration work. OMIT SI RCA work and "
        "SX-PRD/SX-MP subscription management (billed to Presales)."
    ),
}

_CLIENT_ROWS = {ROW_DISW, ROW_SI_B, ROW_PRESALES}


def _compress(entries: list[_FileMeta], system: str, model: str, client_row: bool = False) -> str:
    """Call Claude to compress meeting summaries to ≤255 chars."""
    parts = []
    for m in entries:
        dur_str = f"{m.duration_min}min"
        snippet = m.path.read_text(encoding="utf-8")[:4000]
        parts.append(
            f"--- {m.title} ({dur_str}) ---\n{snippet}"
        )
    bundle = "\n\n".join(parts)
    prompt = (
        f"Summarize the work below into ≤255 characters for a timecard entry.\n\n"
        f"{bundle}"
    )
    data = claude_cli.run_claude_p(prompt, model=model, system=system)
    result = claude_cli.result_text(data).strip()
    for _ in range(3):
        bad = _CLIENT_FORBIDDEN.findall(result) if client_row else []
        if len(result) <= 255 and not bad:
            break
        reasons = []
        if len(result) > 255:
            reasons.append(f"it is {len(result)} characters; the hard limit is 255")
        if bad:
            reasons.append(
                "it contains internal staffing/people language that must not appear in a client-facing "
                f"timecard ({', '.join(sorted({b if isinstance(b, str) else b[0] for b in bad}))}); remove those items entirely"
            )
        retry = (
            f"Rewrite this timecard entry: {'; '.join(reasons)}. Keep only technical/architecture work. "
            f"Output ONLY the rewritten entry.\n\n{result}"
        )
        data = claude_cli.run_claude_p(retry, model=model, system=system)
        result = claude_cli.result_text(data).strip()
    if len(result) > 255:
        # Cut at the last comma that fits so the cell never ends mid-phrase
        cut = result[:255].rfind(",")
        result = result[:cut] if cut > 100 else result[:255].rstrip()
    return result


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

@dataclass
class _DayBucket:
    files: list[_FileMeta] = field(default_factory=list)


@dataclass
class _CalStub:
    meeting_date: Optional[date]
    title: str
    row: str
    duration_min: int


def run_timecard(target_date: Optional[date] = None) -> int:
    analyzed_path = CONFIG.analyzed_path
    if not analyzed_path.exists():
        print(f"ERROR: Analyzed/ path does not exist: {analyzed_path}", file=sys.stderr)
        return 1

    anchor = target_date or date.today()
    monday = anchor - timedelta(days=anchor.weekday())
    week_days = [monday + timedelta(days=i) for i in range(5)]  # Mon–Fri
    week_end = monday + timedelta(days=4)

    # Sidecar is read once per run and shared with file selection and classification.
    tags = file_tags.load()

    # Collect files for the whole week (daily mode windows to a single day;
    # we need Mon-Fri so scan weekly window then filter to exact days)
    files = _files_for_mode("weekly", analyzed_path, target_date=week_end, tags=tags)
    # Narrow to Mon–Fri of target week
    week_day_set = set(week_days)
    files = [f for f in files if (_d := _meeting_date(f)) and _d in week_day_set]

    # Parse metadata and classify transcript-backed files
    metas = [_parse_meta(f) for f in files]
    skipped = [m for m in metas if _is_noise_file(m)]
    metas = [m for m in metas if m not in skipped]
    for m in skipped:
        print(f"  [skipped-noise] {m.meeting_date} — {m.title}")
    for m in metas:
        m.row = _classify(m, tags)
        m.duration_min = _duration(m)

    # Personal analyses must still consume their matching calendar event, or the
    # event resurfaces as a cal-only stub carrying the personal title/duration.
    # _files_for_mode already drops personal files, so they are gathered here
    # (titles only — never printed, billed, or summarized).
    analyzed_titles_by_day: dict[date, set[str]] = {}
    for m in metas + _personal_metas(analyzed_path, week_day_set, tags):
        if m.meeting_date:
            analyzed_titles_by_day.setdefault(m.meeting_date, set()).add(
                m.title.lower().strip()
            )
    metas = [m for m in metas if m.row is not None]  # personal never reaches the timecard

    # Fetch calendar events for the week and identify gaps (meetings with no transcript)
    cal_events = calendar_reader.fetch_range(monday, week_end)

    # Calendar-only stubs: events that have no matching analyzed file
    cal_stubs: list[_CalStub] = []
    for ev in cal_events:
        ev_date = ev.start.date() if ev.start else None
        if ev_date not in week_day_set:
            continue
        ev_title_lower = ev.title.lower().strip()
        ev_words = set(re.split(r"[\W_]+", ev_title_lower)) - {"the", "a", "an", "and", "or", "of", "to", "in", "for", "with", "on", ""}
        already_analyzed = any(
            ev_title_lower in title or title in ev_title_lower
            or (len(ev_words) >= 2 and len(ev_words & (set(re.split(r"[\W_]+", title)) - {"the", "a", "an", "and", "or", "of", "to", "in", "for", "with", "on", ""})) >= min(2, len(ev_words) - 1))
            for title in analyzed_titles_by_day.get(ev_date, set())
        )
        if not already_analyzed:
            row = _classify_calendar_event(ev)
            dur = _duration_from_calendar(ev)
            cal_stubs.append(_CalStub(ev_date, ev.title, row, dur))

    if not files and not cal_stubs:
        print(
            f"No [ANALYZED] files or calendar events found for week of {monday.isoformat()} — nothing to compile."
        )
        return 0

    print(f"Timecard week: {monday.isoformat()} – {week_end.isoformat()}")
    print(f"Found {len(metas)} analyzed file(s), {len(cal_stubs)} calendar-only event(s):")
    for m in metas:
        print(f"  [analyzed] [{m.row}] {m.meeting_date} — {m.title} ({m.duration_min}min)")
    for s in cal_stubs:
        print(f"  [cal-only] [{s.row}] {s.meeting_date} — {s.title} ({s.duration_min}min)")

    # System context (brief + rolodex) — combined per-row in _system_for_row()
    context_brief = ""
    if CONFIG.context_brief_path.exists():
        context_brief = CONFIG.context_brief_path.read_text(encoding="utf-8")
    rolodex = prompts_mod.load_rolodex()

    model = CONFIG.models.get("STANDUP", "claude-sonnet-4-6")
    if CONFIG.model_override:
        model = CONFIG.model_override

    def _system_for_row(row: str) -> str:
        base = _COMPRESS_SYSTEM_CLIENT if row in _CLIENT_ROWS else _COMPRESS_SYSTEM_INTERNAL
        parts = [base]
        if row in _ROW_SCOPE:
            parts.append(_ROW_SCOPE[row])
        if context_brief:
            parts.append(f"=== PROGRAM CONTEXT ===\n{context_brief}")
        if rolodex:
            parts.append(f"=== PEOPLE ROLODEX ===\n{rolodex}")
        return "\n\n".join(parts)

    # Build per-row per-day buckets.
    # grid_analyzed: cells with transcript files → LLM-compressed summaries
    # grid_stubs: cells with calendar-only events → title stubs (no LLM call)
    grid: dict[str, dict[date, list[_FileMeta]]] = {
        row: {d: [] for d in week_days} for row in _ALL_ROWS
    }
    for m in metas:
        if m.meeting_date in week_day_set:
            grid[m.row][m.meeting_date].append(m)

    # Calendar stubs grouped by row+day
    grid_stubs: dict[str, dict[date, list[str]]] = {
        row: {d: [] for d in week_days} for row in _ALL_ROWS
    }
    for s in cal_stubs:
        if s.meeting_date in week_day_set:
            grid_stubs[s.row][s.meeting_date].append(
                f"{s.title} ({s.duration_min}min)"
            )

    day_names = ["Mon", "Tue", "Wed", "Thu", "Fri"]
    output_rows: dict[str, dict[date, str]] = {row: {} for row in _ALL_ROWS}
    total_cells = sum(
        1 for row in _ALL_ROWS for d in week_days if grid[row][d]
    )
    processed = 0

    for row in _ALL_ROWS:
        for d in week_days:
            entries = grid[row][d]
            stubs = grid_stubs[row][d]
            if not entries and not stubs:
                output_rows[row][d] = "—"
                continue
            if entries:
                processed += 1
                day_label = day_names[week_days.index(d)]
                print(
                    f"  Compressing {row} / {day_label} {d.isoformat()} "
                    f"({len(entries)} meeting(s), cell {processed}/{total_cells})..."
                )
                try:
                    compressed = _compress(entries, _system_for_row(row), model, client_row=row in _CLIENT_ROWS)
                except Exception as e:
                    print(
                        f"  WARNING: compression failed for {row}/{d} — {e}",
                        file=sys.stderr,
                    )
                    compressed = "; ".join(m.title for m in entries)[:255]
            else:
                compressed = ""
            # Cal-only stubs are listed in a separate section; don't append to LLM cells
            if stubs and not compressed:
                output_rows[row][d] = f"*(cal only)* {'; '.join(s.split(' (')[0] for s in stubs)}"
            else:
                output_rows[row][d] = compressed

    # --- Build the markdown output ---
    now = datetime.now()
    iso = now.strftime("%Y-%m-%dT%H-%M-%S")
    cal_total = len(cal_events)
    analyzed_count = len(metas)
    cal_only_count = len(cal_stubs)
    coverage_note = (
        f"*Calendar coverage: {analyzed_count} meetings have transcripts; "
        f"{cal_only_count} calendar-only (no transcript).*"
        if cal_total > 0
        else "*Calendar data unavailable — binary not found or permission not granted.*"
    )

    lines = [
        f"# Weekly Timecard — Week of {monday.isoformat()} – {week_end.isoformat()}",
        f"",
        f"*Generated {now.strftime('%Y-%m-%d %H:%M')} from {len(metas)} analyzed meeting file(s).*",
        coverage_note,
        f"*Note: hours are estimated (30min = standup/daily; 60min = all others). Adjust as needed.*",
        f"",
    ]

    for row in _ALL_ROWS:
        # Shown only in weeks that have such work, so a corpus without other-client
        # files renders exactly as it did before the row existed.
        if row == ROW_OTHER_CLIENT and all(c == "—" for c in output_rows[row].values()):
            continue
        lines.append(f"## {row}")
        lines.append("")
        for i, d in enumerate(week_days):
            day_label = day_names[i]
            cell = output_rows[row][d]
            char_note = f" *(⚠ {len(cell)}ch)*" if len(cell) > 255 else ""
            lines.append(f"- **{day_label} {d.isoformat()}**: {cell}{char_note}")
        lines.append("")

    # Key accomplishments: pull from non-admin, non-empty cells
    accomplishments = []
    for row in [ROW_DISW, ROW_PRESALES, ROW_SI_B]:
        for d in week_days:
            cell = output_rows[row][d]
            if cell and cell != "—" and not cell.startswith("*(cal only)*"):
                accomplishments.append(f"[{d.isoformat()} / {row.split('(')[0].strip().split(' — ')[0].strip()}] {cell}")

    if accomplishments:
        lines.append("## Key Accomplishments This Week")
        lines.append("")
        for a in accomplishments:
            lines.append(f"- {a}")
        lines.append("")

    lines.append("---")
    lines.append(f"*Source files: {', '.join(f.path.name for f in metas[:5])}")
    if len(metas) > 5:
        lines.append(f"  … and {len(metas) - 5} more.*")
    else:
        lines[-1] += "*"

    text = "\n".join(lines)
    print("\n" + text)
    return 0
