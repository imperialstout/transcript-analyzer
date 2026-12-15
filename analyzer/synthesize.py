"""Daily Pulse (D1), Weekly Slack Delta (D2), and Career Trajectory (D3) synthesis.

Reads filed [ANALYZED] outputs from Analyzed/, bundles them with the matching
prompt from dailyAndWeeklyPrompts.md, runs a single claude -p call, writes
the synthesis to Analyzed/, and (for daily/weekly) archives the inputs to
Analyzed/_Archive/YYYY-MM/.

Usage:
    python -m analyzer synthesize --mode daily
    python -m analyzer synthesize --mode weekly
    python -m analyzer synthesize --mode career

Design choices:
- Only [ANALYZED] files are bundled — [SHAREABLE] and prior synthesis outputs
  ([DAILY PULSE], [WEEKLY SUMMARY], [SLACK DELTA], [CAREER TRAJECTORY]) are excluded.
- Archive moves files to Analyzed/_Archive/YYYY-MM/ keyed on the meeting date
  embedded in the filename. Refuses to overwrite existing targets (fail closed).
- career mode does NOT archive: its trajectory is cumulative, so it keeps its
  inputs and chains off the prior [CAREER TRAJECTORY] for continuity. daily/weekly
  use a date window (today / this ISO week). career is INCREMENTAL: because it
  never archives, the full set grows without bound, so each run feeds the prior
  trajectory (continuity) + only analyses filed since it. The first run (no prior)
  reads everything to bootstrap; `--full` forces a complete re-read to re-baseline.
- When a bundle would overflow a single claude -p call (a busy weekly, or a
  career --full / bootstrap over a large history), run() map-reduces: digest the
  files in budget-sized batches, then synthesize over the digests.
- The synthesis file itself is NOT archived — it stays in Analyzed/ as context
  for the next pulse/delta/review.
- dailyAndWeeklyPrompts.md is parsed by the same `### KEY.` + fenced-block
  convention as PromptLibrary.md; keys are D1, D2, D3.
- If the synthesis prompt is missing, the run fails with a clear message.
"""

import argparse
import logging
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from . import brief_state
from . import claude_cli
from . import file_tags
from . import frontmatter
from . import manifest as manifest_mod
from . import period
from . import prompts as prompts_mod
from .config import CONFIG, model_for
from .filesystem import write_text

logger = logging.getLogger(__name__)

_DAILY_PROMPTS_PATH = (
    CONFIG.analyzed_path.parent / "dailyAndWeeklyPrompts.md"
)

# Keys in dailyAndWeeklyPrompts.md
_MODE_KEY = {"daily": "D1", "weekly": "D2", "career": "D3"}
_MODE_SUFFIX = {
    "daily": "[DAILY PULSE]",
    "weekly": "[SLACK DELTA]",
    "career": "[CAREER TRAJECTORY]",
}

_DATE_TOKEN = re.compile(r"\d{4}-\d{2}-\d{2}")

# When the bundled inputs would overflow a single `claude -p` call, fall back to
# map-reduce: split the files into batches that each fit, run a detail-preserving
# digest pass per batch, then run the real synthesis prompt over the digests.
# This keeps the "read all N files" value of the weekly (catching what the daily
# compression dropped) without blowing claude_cli's char ceiling or the model
# window. A busy week (~50 meetings) overflows; a normal day/career run does not,
# so the single-pass path below is unchanged for those.
#
# Single-pass threshold sits under claude_cli._MAX_PROMPT_CHARS (650K) with
# margin for the task prefix + system prefix; the per-batch budget is smaller
# still so each digest call has ample headroom for the system prefix + output.
_SINGLE_PASS_BUDGET_CHARS = 580_000
_MIN_SYNTHESIS_CHARS = 1500
_BUNDLE_BUDGET_CHARS = 380_000

_DIGEST_TASK = (
    "You are PRE-DIGESTING a batch of filed meeting analyses as one stage of a "
    "larger synthesis — do NOT write the final synthesis. Extract and preserve, "
    "with attribution and specifics, everything a strategic review would need "
    "from THIS batch: decisions made/reversed and who drove them; risks, "
    "blockers, and slippage; commitments and owners; political signals "
    "(alignment, friction, territory, who is gaining or losing ground); missed "
    "opportunities and unaddressed threads; and notable attributed quotes. Keep "
    "names. Prefer completeness over brevity — this digest is the ONLY thing the "
    "final synthesis will see from these files. Output structured notes, not prose."
)

# Heading pattern for D1/D2 keys in dailyAndWeeklyPrompts.md
_HEADING = re.compile(r"^### (D\d)\.", re.MULTILINE)
_FENCED = re.compile(r"^```\s*\n(.*?)\n```", re.DOTALL | re.MULTILINE)


def _load_synthesis_prompts() -> dict[str, str]:
    p = _DAILY_PROMPTS_PATH
    if not p.exists():
        raise FileNotFoundError(f"dailyAndWeeklyPrompts.md not found at {p}")
    text = p.read_text(encoding="utf-8")
    matches = list(_HEADING.finditer(text))
    out: dict[str, str] = {}
    for i, m in enumerate(matches):
        key = m.group(1)
        section_start = m.end()
        section_end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        fenced = _FENCED.search(text, section_start, section_end)
        if fenced:
            out[key] = fenced.group(1).strip()
    return out


# Authoritative meeting date for an analysis file. Selection and archiving must
# key on when the MEETING happened, not when the file was processed — otherwise a
# late/bulk download (a vacation catch-up) collapses every backlog day into one
# bucket, because each file's leading run-stamp gets the download day. The LLM
# emits `meeting_date:` in the YAML frontmatter and that is the source of truth;
# it stays correct even when both filename date tokens are wrong (a late download
# wrongly stamps the leading run-stamp, and the trailing token can itself be off
# when filing couldn't parse an underscore date). Fallback chain:
#   1. frontmatter `meeting_date:`            (authoritative)
#   2. trailing filename token `… - DATE [TAG]` (what build_output_filename writes)
#   3. first date token after the leading run-stamp (last resort; None if the
#      run-stamp is the only date — it is processing time, never a meeting day)
_FRONTMATTER_DATE = re.compile(r"^meeting_date:\s*(\d{4}-\d{2}-\d{2})\s*$", re.MULTILINE)
_TRAILING_MEETING_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})\s*\[[A-Z][A-Z ]*\]")


def _date_from_frontmatter(path: Path) -> date | None:
    try:
        with path.open("r", encoding="utf-8") as fh:
            head = fh.read(2048)  # frontmatter is at the very top; don't read the body
    except OSError:
        return None
    m = _FRONTMATTER_DATE.search(head)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            pass
    return None


def _date_from_filename(name: str) -> date | None:
    # Prefer the trailing meeting-date token (before the [TAG]); fall back to the
    # first date token only if there's no trailing one. The leading run-stamp
    # (YYYY-MM-DDTHH-MM-SS) records processing time, never the meeting day.
    m = _TRAILING_MEETING_DATE.search(name)
    token = m.group(1) if m else None
    if token is None:
        m = _DATE_TOKEN.search(_LEADING_ISO.sub("", name, count=1))
        token = m.group(0) if m else None
    if token:
        try:
            return datetime.strptime(token, "%Y-%m-%d").date()
        except ValueError:
            pass
    return None


def _meeting_date(path: Path) -> date | None:
    """The meeting date for an analysis file — frontmatter first, then filename."""
    return _date_from_frontmatter(path) or _date_from_filename(path.name)


def _head_meta(path: Path) -> dict:
    """Parsed frontmatter from the head of the file ({} if none/unreadable)."""
    try:
        with path.open("r", encoding="utf-8") as fh:
            head = fh.read(period._HEAD_BYTES)
    except OSError:
        return {}
    meta = frontmatter.parse(head)[0]
    if not meta and re.search(r"^period_", head, re.MULTILINE):
        logger.debug(
            "period_* in %s ignored: frontmatter not closed within the first %d chars; "
            "treating as a single day", path.name, period._HEAD_BYTES,
        )
    return meta


def _period(path: Path) -> tuple[date, date] | None:
    """Covered (start, end) for an analysis file; (meeting_date, meeting_date) without period_*.

    Only period_* is taken from the parsed header: the single-day fallback is
    exactly `_meeting_date`, so files without a range select as they always did.
    """
    meta = _head_meta(path)
    fm = {k: meta.get(k) for k in ("period_start", "period_end")}
    return period.period_of(fm, _meeting_date(path))


def _is_range(path: Path) -> bool:
    rng = _period(path)
    return bool(rng and rng[0] < rng[1])


def _weekly_window(anchor: date, week: str = "current") -> tuple[date, date, date]:
    """(monday, window_end, week_end) for the ISO week containing the anchor.

    The window runs Monday through min(week_end, anchor); "last" shifts back 7 days.
    """
    monday = anchor - timedelta(days=anchor.weekday())
    if week == "last":
        monday = monday - timedelta(weeks=1)
    week_end = monday + timedelta(days=6)
    return monday, min(week_end, anchor), week_end


def _months_between(start: date, end: date) -> list[str]:
    months = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        months.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return months


# Leading ISO run-stamp every filed output carries: "YYYY-MM-DDTHH-MM-SS - ...".
# Used to scope incremental career synthesis to "everything filed since the last
# career review" — robust to back-dated meetings (their *filed* stamp is recent
# even if their meeting date is old), unlike a meeting-date window.
_LEADING_ISO = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})")


def _filed_timestamp(name: str) -> datetime | None:
    m = _LEADING_ISO.match(name)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%dT%H-%M-%S")
        except ValueError:
            pass
    return None


# Which scopes each mode bundles. Personal is in none of them (and is also
# excluded unconditionally inside _files_for_mode).
_MODE_SCOPES = {
    "daily": frozenset({"siemens"}),
    "weekly": frozenset({"siemens"}),
    "career": frozenset({"siemens", "internal", "other-client"}),
}


def _files_for_mode(
    mode: str,
    analyzed_path: Path,
    week: str = "current",
    target_date: date | None = None,
    root_only: bool = False,
    scopes: frozenset[str] | None = None,
    tags: dict | None = None,
) -> list[Path]:
    """Return the [ANALYZED] files to bundle for this mode.

    daily  → the anchor day's meetings; weekly → the anchor's ISO week (Mon–anchor);
    career → all current analyses (no date window — the trajectory is a
    bigger-picture read over everything still in Analyzed/).

    ``target_date`` back-dates daily/weekly to recover a missed run; when None the
    anchor is today (unchanged behavior).

    ``root_only`` restricts the scan to the Analyzed/ root and skips the _Archive
    folders. daily/weekly archive their inputs, so the root holds exactly the
    *un-synthesized* backlog — this is what catch-up iterates so a re-run doesn't
    re-pull already-archived same-date files.

    ``scopes`` keeps only files whose resolved scope is in the set. ``None`` means
    no scope filter (timecard needs internal files), but a ``personal`` file is
    never returned either way.

    ``tags`` is an already-loaded ``file_tags.load()`` dict; callers that invoke this
    repeatedly (the corpus snapshot) pass it to avoid re-reading the sidecar per call.
    ``None`` loads it once for this call, strictly: raises
    ``file_tags.TagStoreUnreadable`` rather than lose a manual ``personal`` tag.
    """
    anchor = target_date or date.today()
    window = None  # weekly: (monday, window_end); a file qualifies when its period overlaps it
    lookahead: set[str] = set()  # weekly archive months scanned for range files only
    if mode == "career":
        target_dates = None  # no window
        archive_months = None
    elif mode == "daily":
        target_dates = {anchor}
        archive_months = [f"{anchor.year:04d}-{anchor.month:02d}"]
    else:
        monday, window_end, week_end = _weekly_window(anchor, week)
        target_dates = None
        window = (monday, window_end)
        archive_months = _months_between(monday, window_end)
        # A range is archived under its END month, which can be well after the
        # week (a canvas covering Nov 28–Dec 3 lands in 2026-12), so look ahead
        # by the longest span a range may have. Single-day files found there are
        # misfiled archives today's selection never saw; keep ignoring them.
        lookahead = set(
            _months_between(monday, week_end + timedelta(days=period.MAX_SPAN_DAYS))
        ) - set(archive_months)
        archive_months += sorted(lookahead)

    # Determine which archive month folders to also scan
    archive_root = analyzed_path / "_Archive"
    if root_only:
        # catch-up: the un-archived backlog lives only in the Analyzed/ root.
        scan_dirs = [analyzed_path]
    elif archive_months is None:
        # career mode: scan all archive subdirs
        extra_dirs = sorted(archive_root.iterdir()) if archive_root.is_dir() else []
        scan_dirs = [analyzed_path] + [d for d in extra_dirs if d.is_dir()]
    else:
        scan_dirs = [analyzed_path] + [
            archive_root / m for m in archive_months
            if (archive_root / m).is_dir()
        ]

    if tags is None:
        tags = file_tags.load_strict()  # once per call; scope_of reuses it for every file

    def _in_scope(f: Path) -> bool:
        scope = file_tags.scope_of(f, tags=tags)
        return scope != "personal" and (scopes is None or scope in scopes)

    found = []
    for scan_dir in scan_dirs:
        for f in sorted(scan_dir.iterdir()):
            if f.is_dir():
                continue
            name = f.name
            if "[ANALYZED]" not in name:
                continue
            if target_dates is not None:
                d = _meeting_date(f)
                if not (d and d in target_dates):
                    continue
            if window is not None:
                rng = _period(f)
                if not (rng and period.overlaps(rng, window)):
                    continue
                if scan_dir.parent == archive_root and scan_dir.name in lookahead and rng[0] == rng[1]:
                    continue
            if _in_scope(f):
                found.append(f)
    return found


def _print_tag_store_abort(err: Exception) -> None:
    print(
        f"ERROR: {err} — aborting synthesis: scope (incl. manual personal tags) "
        f"can't be resolved safely. Fix or restore the sidecar and re-run.",
        file=sys.stderr,
    )


def _most_recent_synthesis(analyzed_path: Path, tag: str) -> Path | None:
    """Find the most recent synthesis file with the given tag, for context."""
    candidates = [
        f for f in analyzed_path.iterdir()
        if not f.is_dir() and tag in f.name
    ]
    return max(candidates, key=lambda f: f.name, default=None)


def _n_most_recent_syntheses(analyzed_path: Path, tag: str, n: int) -> list[Path]:
    """Return the N most recent synthesis files with the given tag, oldest-first."""
    candidates = [
        f for f in analyzed_path.iterdir()
        if not f.is_dir() and tag in f.name
    ]
    return sorted(candidates, key=lambda f: f.name)[-n:]


def _build_prior_context(
    mode: str, analyzed_path: Path, anchor_date: date
) -> tuple[list[Path], int]:
    """Return (priors, gap_days) for the synthesis run.

    priors — list of prior synthesis files to prepend as continuity context,
              in chronological order (oldest first so the model reads forward).
    gap_days — calendar days since the most recent prior daily pulse (0 if
               same day, -1 if no prior exists). Only meaningful for daily/catch-up.

    Escalation rules:
    - career: single most recent [CAREER TRAJECTORY], no gap concept.
    - weekly: last 2 [SLACK DELTA] files — always (gives a 2-week trend arc).
    - daily/catch-up:
        - Always include the most recent [DAILY PULSE].
        - If gap_days > 1 (multi-day gap, holiday, weekend-plus) OR no prior
          daily exists, also include the most recent [SLACK DELTA]. The weekly
          summary bridges the gap so the model has program thread continuity
          even when it has no intermediate daily pulses to chain from.
    """
    if mode == "career":
        prior = _most_recent_synthesis(analyzed_path, _MODE_SUFFIX["career"])
        return ([prior] if prior else [], -1)

    if mode == "weekly":
        priors = _n_most_recent_syntheses(analyzed_path, _MODE_SUFFIX["weekly"], 2)
        return (priors, -1)

    # daily / catch-up
    # Chain only off pulses for days BEFORE the anchor, so a back-dated or
    # same-day re-run never treats a later (or its own) pulse as "prior".
    earlier_dailies = [
        f for f in analyzed_path.iterdir()
        if not f.is_dir() and _MODE_SUFFIX["daily"] in f.name
        and (d := _date_from_filename(f.name)) and d < anchor_date
    ]
    prior_daily = max(earlier_dailies, key=lambda f: f.name, default=None)
    prior_weekly = _most_recent_synthesis(analyzed_path, _MODE_SUFFIX["weekly"])

    gap_days = -1
    if prior_daily:
        prior_date = _date_from_filename(prior_daily.name)
        if prior_date:
            gap_days = (anchor_date - prior_date).days

    priors: list[Path] = []
    if prior_daily:
        priors.append(prior_daily)

    # Inject the weekly summary on any multi-day gap (or when there's no prior
    # daily at all) so the model has broader program-arc context to chain from.
    if (gap_days > 1 or gap_days == -1) and prior_weekly:
        priors.append(prior_weekly)

    return (priors, gap_days)


_GAP_SOFT_THRESHOLD = 5   # days: soft advisory (suggest catch-up + Slack)
_GAP_HARD_THRESHOLD = 14  # days: strong advisory (full re-entry checklist)


def _slack_covered_days(analyzed_path: Path) -> set[date]:
    """Every day covered by a Slack summary in the Analyzed/ root or _Archive/."""
    archive_root = analyzed_path / "_Archive"
    candidates = [f for f in analyzed_path.iterdir() if f.is_file()]
    if archive_root.is_dir():
        candidates += [f for f in archive_root.rglob("*") if f.is_file()]
    days: set[date] = set()
    for f in candidates:
        if "[ANALYZED]" not in f.name or not period.is_slack_summary(f.name):
            continue
        rng = _period(f)
        if rng:
            days.update(rng[0] + timedelta(days=i) for i in range((rng[1] - rng[0]).days + 1))
    return days


def _slack_request_span(
    gap_start: date, gap_end: date, analyzed_path: Path | None
) -> tuple[date, date] | None:
    """The span to request a Slack summary for, or None if Slack already covers the gap.

    Untouched (gap_start, gap_end) unless some Slack summary covers a workday in it.
    """
    if analyzed_path is None:
        return gap_start, gap_end
    covered = _slack_covered_days(analyzed_path)

    def _workdays(first: date) -> list[date]:
        return [
            d for i in range((gap_end - first).days + 1)
            if (d := first + timedelta(days=i)).weekday() < 5
        ]

    if not covered.intersection(_workdays(gap_start)):
        return gap_start, gap_end
    # gap_start is the prior pulse's own day: it needs no Slack, so it can't be "uncovered".
    uncovered = [d for d in _workdays(gap_start + timedelta(days=1)) if d not in covered]
    if not uncovered:
        return None
    return uncovered[0], uncovered[-1]


def _print_gap_advisory(
    gap_days: int,
    anchor_date: date,
    prior_daily: Path | None,
    analyzed_path: Path | None = None,
) -> None:
    """Print a gap advisory when enough time has passed since the last daily pulse.

    With ``analyzed_path``, existing Slack summaries narrow (or drop) the
    "request a Slack summary" suggestion to the workdays they don't cover.
    """
    if gap_days < _GAP_SOFT_THRESHOLD:
        return

    prior_date_str = ""
    if prior_daily:
        d = _date_from_filename(prior_daily.name)
        prior_date_str = d.isoformat() if d else prior_daily.name

    span = _slack_request_span(anchor_date - timedelta(days=gap_days), anchor_date, analyzed_path)
    catchup_since = (anchor_date - timedelta(days=gap_days - 1)).isoformat()

    if gap_days >= _GAP_HARD_THRESHOLD:
        slack_step = [
            f"  3. Request a Slack summary for {span[0].isoformat()} through {span[1].isoformat()} to capture",
            f"     asynchronous decisions and updates made during your absence.",
        ] if span else []
        lines = [
            f"",
            f"ADVISORY: Last daily pulse was {gap_days} days ago ({prior_date_str}) — significant gap.",
            f"The model's thread continuity will be limited. Recommended re-entry sequence:",
            f"  1. Obtain and drop any missed meeting transcripts into Call Transcripts/,",
            f"     then run:  python -m analyzer",
            f"  2. Run catch-up to emit one daily pulse per missed day:",
            f"       python -m analyzer synthesize --mode catch-up --since {catchup_since}",
            *slack_step,
            f"  {4 if span else 3}. Then re-run this synthesis.",
            f"Continuing anyway — ctrl-C to abort.",
            f"",
        ]
    else:
        slack_step = [
            f"  3. For Slack coverage of the gap, request a summary for "
            f"{span[0].isoformat()} through {span[1].isoformat()}.",
        ] if span else []
        lines = [
            f"",
            f"ADVISORY: Last daily pulse was {gap_days} days ago ({prior_date_str}).",
            f"The prior weekly summary has been added as context, but threads from missed days",
            f"may still be incomplete. Consider running:",
            f"  1. catch-up mode to generate pulses for the missed days:",
            f"       python -m analyzer synthesize --mode catch-up --since {catchup_since}",
            f"  2. Then re-run today's daily.",
            *slack_step,
            f"Continuing with current context...",
            f"",
        ]
    print("\n".join(lines))


def _archive(files: list[Path], analyzed_path: Path) -> None:
    archive_root = analyzed_path / "_Archive"
    for f in files:
        # Already in the archive — was included for bundling but needs no move.
        if archive_root in f.parents:
            continue
        d = _meeting_date(f)
        folder = f"{d.year:04d}-{d.month:02d}" if d else "unknown"
        target_dir = archive_root / folder
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f.name
        if target.exists():
            raise FileExistsError(
                f"refusing to archive {f.name}: target already exists at {target}"
            )
        f.rename(target)
        print(f"  archived → _Archive/{folder}/{f.name}")


_TAYO_RE = re.compile(r"\btayo\b", re.IGNORECASE)
_FM_MEETING_TYPE = re.compile(r"^meeting_type:\s*(.+)$", re.MULTILINE)
_FM_PARTICIPANTS = re.compile(r"^participants:\s*\[([^\]]*)\]", re.MULTILINE)
_ONE_ON_ONE_TYPES = {"1-on-1", "1:1", "one-on-one", "1on1"}

_PRACTICE_MARKER = (
    "[PRACTICE 1:1 — Brad/Tayo. Practice-lead conversation, NOT SherpaX program "
    "signal. Extract only commitments Brad owes or is owed and sales "
    "opportunities/DSRs; do not derive program risks, stakeholder politics, or "
    "Tayo's stance on SherpaX from this file.]"
)

_PRACTICE_RULE = (
    "Files marked [PRACTICE 1:1] are Brad's practice-lead 1:1s with Tayo, not "
    "Siemens program signal. Keep them out of 'What changed', 'Quiet items', and "
    "the private read. Surface only their commitments and sales opportunities, as "
    "short entries prefixed '[PRACTICE 1:1]' under 'New entries to the board' or "
    "'Suggested dispositions'. Never attribute a 'waiting for SherpaX / SI RCA to "
    "go red' stance to Tayo — that is Brad's own read."
)


_RANGE_RULE = (
    "Files marked [RANGE SUMMARY — covers …] are Slack summaries spanning several "
    "days, not a single meeting. Treat their items as happening somewhere in the "
    "covered range, not on the file's date; don't count an item twice when a "
    "single-day analysis in the bundle already reports it."
)


def _range_marker(f: Path) -> str:
    rng = _period(f)
    if rng and rng[0] < rng[1]:
        return f"[RANGE SUMMARY — covers {period.format_range(*rng)}]\n"
    return ""


def _is_practice_one_on_one(f: Path) -> bool:
    if _TAYO_RE.search(f.name):
        return True
    try:
        with f.open("r", encoding="utf-8") as fh:
            head = fh.read(2048)
    except OSError:
        return False
    mt = _FM_MEETING_TYPE.search(head)
    pt = _FM_PARTICIPANTS.search(head)
    return bool(
        mt and mt.group(1).strip().lower() in _ONE_ON_ONE_TYPES
        and pt and _TAYO_RE.search(pt.group(1))
    )


def _file_block(f: Path) -> str:
    """One file rendered as a bundle section (header + body)."""
    marker = _range_marker(f) + (f"{_PRACTICE_MARKER}\n" if _is_practice_one_on_one(f) else "")
    return f"=== ANALYSIS FILE: {f.name} ===\n{marker}\n{f.read_text(encoding='utf-8')}"


def _prior_label(p: Path) -> str:
    """Human-readable label for a prior synthesis file used in bundle headers."""
    name = p.name
    if "[DAILY PULSE]" in name:
        d = _date_from_filename(name)
        return f"PRIOR DAILY PULSE ({d.isoformat() if d else name})"
    if "[SLACK DELTA]" in name or "[WEEKLY SUMMARY]" in name:
        d = _date_from_filename(name)
        return f"PRIOR WEEKLY SUMMARY (week of {d.isoformat() if d else name})"
    if "[CAREER TRAJECTORY]" in name:
        return "PRIOR CAREER TRAJECTORY"
    return "PRIOR SUMMARY"


def _build_bundle(files: list[Path], priors: list[Path]) -> str:
    parts = []
    for p in priors:
        if p.exists():
            label = _prior_label(p)
            parts.append(
                f"=== {label} ===\n"
                f"(File: {p.name})\n\n"
                f"{p.read_text(encoding='utf-8')}"
            )
    for f in files:
        parts.append(_file_block(f))
    return "\n\n---\n\n".join(parts)


def _batch_by_budget(files: list[Path], budget_chars: int) -> list[list[Path]]:
    """Greedily pack files into batches whose rendered size stays under budget.

    A single file larger than the budget gets its own batch (it still overflows,
    but the digest call will raise a legible error rather than silently dropping
    it — fail closed). Preserves file order so date grouping stays intact.
    """
    batches: list[list[Path]] = []
    current: list[Path] = []
    current_chars = 0
    for f in files:
        size = len(_file_block(f)) + len("\n\n---\n\n")
        if current and current_chars + size > budget_chars:
            batches.append(current)
            current = []
            current_chars = 0
        current.append(f)
        current_chars += size
    if current:
        batches.append(current)
    return batches


def _digest_batches(files: list[Path], system: str, model: str) -> str:
    """Map step: digest files in budget-sized batches, return concatenated digests.

    Each batch runs through the digest task (detail-preserving extraction, not
    final synthesis) so the reduce step sees a compact-but-complete stand-in for
    every file. Raises on any batch failure — fail closed, consistent with run().

    The digest call uses a minimal system prompt — the full system (context brief
    + rolodex + program reference + synthesis instructions) can be 150K+ chars,
    which combined with the batch content would overflow the ceiling. The digest
    only needs to extract facts; the reduce step has the full system for synthesis.
    """
    batches = _batch_by_budget(files, _BUNDLE_BUDGET_CHARS)
    print(
        f"  bundle exceeds single-pass budget — map-reduce over "
        f"{len(batches)} batch(es) of {len(files)} file(s)"
    )
    digest_system = (
        "You are extracting structured notes from meeting analyses. Preserve all names, "
        "decisions, risks, commitments, and political signals with full attribution. "
        + _PRACTICE_RULE
    )
    if any(_is_range(f) for f in files):
        digest_system += " " + _RANGE_RULE
    digests = []
    for i, batch in enumerate(batches, 1):
        batch_bundle = "\n\n---\n\n".join(_file_block(f) for f in batch)
        print(f"  digesting batch {i}/{len(batches)} ({len(batch)} file(s))...")
        data = claude_cli.run_claude_p(
            f"{_DIGEST_TASK}\n\nBatch {i} of {len(batches)}:\n\n{batch_bundle}",
            model=model,
            system=digest_system,
        )
        digest = claude_cli.result_text(data)
        if not digest.strip():
            raise claude_cli.ClaudeCliError(
                f"digest batch {i}/{len(batches)} returned empty result"
            )
        digests.append(f"=== BATCH {i} DIGEST ({len(batch)} file(s)) ===\n\n{digest}")
    return "\n\n---\n\n".join(digests)


def _output_filename(mode: str, target_date: date | None = None) -> str:
    # iso prefix uses real wall-clock time (filename uniqueness + correct
    # newest-first sort for continuity chaining), even when back-dating.
    now = datetime.now()
    iso = now.strftime("%Y-%m-%dT%H-%M-%S")
    anchor = (target_date or date.today()).isoformat()
    suffix = _MODE_SUFFIX[mode]
    if mode == "daily":
        return f"{iso} - Daily Pulse - {anchor} {suffix}.md"
    elif mode == "career":
        return f"{iso} - Career Trajectory - {anchor} {suffix}.md"
    else:
        anchor_date = target_date or date.today()
        monday = anchor_date - timedelta(days=anchor_date.weekday())
        return f"{iso} - Slack Delta - Week of {monday.isoformat()} {suffix}.md"


def _pending_intake_warning() -> None:
    """Warn if unprocessed transcripts or docs are waiting in Call Transcripts/."""
    try:
        ct = CONFIG.call_transcripts_path
        docs = CONFIG.docs_path
        pending = []

        # Root-level .txt/.md files are transcript candidates (subfolders are intentionally ignored).
        if ct.is_dir():
            for f in ct.iterdir():
                if f.is_file() and f.suffix.lower() in (".txt", ".md"):
                    pending.append(f"  {f.name}")

        # docs/ holds documents pending the document pipeline.
        if docs.is_dir():
            for f in docs.iterdir():
                if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in (".pdf", ".docx", ".md", ".txt"):
                    pending.append(f"  docs/{f.name}")

        if pending:
            print(
                f"\nWARNING: {len(pending)} unprocessed file(s) in Call Transcripts/ — "
                f"run `python -m analyzer` first to include them in this synthesis:\n"
                + "\n".join(pending)
                + "\nContinuing synthesis without them...\n"
            )
    except Exception as e:
        print(f"WARNING: intake pre-flight check failed: {e}", file=sys.stderr)


def run(
    mode: str,
    week: str = "current",
    target_date: date | None = None,
    full: bool = False,
    root_only: bool = False,
) -> int:
    analyzed_path = CONFIG.analyzed_path
    if not analyzed_path.exists():
        print(f"ERROR: Analyzed/ path does not exist: {analyzed_path}", file=sys.stderr)
        return 1

    _pending_intake_warning()

    # Expire stale and resurface deferred brief-state items before synthesis.
    # Best-effort: failure here does not affect synthesis.
    try:
        expired = brief_state.expire_stale()
        resurfaced = brief_state.resurface_deferred()
        msgs = []
        if expired:
            msgs.append(f"{len(expired)} expired/promoted")
        if resurfaced:
            msgs.append(f"{len(resurfaced)} deferred item(s) resurfaced")
        if msgs:
            print(f"Brief state: {', '.join(msgs)}.")
    except Exception as _e:
        print(f"WARNING: brief_state stale/defer pass failed: {_e}", file=sys.stderr)

    try:
        synthesis_prompts = _load_synthesis_prompts()
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    key = _MODE_KEY[mode]
    if key not in synthesis_prompts:
        found = ", ".join(sorted(synthesis_prompts)) or "none"
        lines = [
            f"ERROR: synthesis prompt {key!r} (--mode {mode}) is not defined for this machine.",
            f"  Looked in: {_DAILY_PROMPTS_PATH}",
            f"  Blocks present there: {found}",
            f"  Active routing profile: {CONFIG.routing_profile}",
        ]
        # Career (D3) is the personal machine's tool. The work Drive deliberately
        # never had a D3 block, so this error on a `work` profile almost always
        # means "wrong machine," not "missing config to add."
        if mode == "career" and CONFIG.routing_profile != "personal":
            lines += [
                "",
                "  Career trajectory (D3) runs on the PERSONAL machine "
                "(ROUTING_PROFILE=personal, personal Drive). This looks like the work seat —",
                "  re-run there. If you genuinely want D3 on this seat, add a "
                f"### {key}. block with a fenced body to the file above.",
            ]
        else:
            lines.append(
                f"  Fix: add a ### {key}. block with a fenced body to the file above."
            )
        print("\n".join(lines), file=sys.stderr)
        return 1

    # One anchor for the whole run: a run crossing midnight must select and
    # archive-guard against the same weekly window.
    anchor_date = target_date or date.today()

    try:
        files = _files_for_mode(
            mode, analyzed_path, week=week, target_date=anchor_date, root_only=root_only,
            scopes=_MODE_SCOPES[mode],
        )
    except file_tags.TagStoreUnreadable as e:
        _print_tag_store_abort(e)
        return 1
    if not files:
        if target_date and mode in ("daily", "weekly"):
            label = f"{target_date.isoformat()}" + (" (its ISO week)" if mode == "weekly" else "")
        else:
            label = {"daily": "today", "weekly": "this week", "career": "in Analyzed/"}[mode]
        print(f"No [ANALYZED] files found for {label} — nothing to synthesize.")
        return 0

    priors, gap_days = _build_prior_context(mode, analyzed_path, anchor_date)

    # Career is INCREMENTAL: it never archives, so the full set grows without
    # bound (97 files / ~1.2M chars after one month). Re-reading everything each
    # run would mean re-digesting the entire history forever. The prior
    # [CAREER TRAJECTORY] is already an Opus-authored compression of the whole
    # arc, so we feed that as continuity + only the analyses filed *since* it,
    # bounding every run to near-constant size. `--full` forces a complete
    # re-read (re-baseline); the first-ever run (no prior) also reads everything.
    if mode == "career":
        prior = priors[0] if priors else None
        if prior and not full:
            cutoff = _filed_timestamp(prior.name)
            if cutoff is not None:
                newer = [f for f in files if (ts := _filed_timestamp(f.name)) and ts > cutoff]
                skipped = len(files) - len(newer)
                if not newer:
                    print(
                        f"No analyses filed since the last career review "
                        f"({prior.name}) — nothing new to synthesize. "
                        f"Use --full to re-read all {len(files)} file(s)."
                    )
                    return 0
                print(
                    f"Incremental career: {len(newer)} new file(s) since "
                    f"{prior.name} ({skipped} prior file(s) carried by the trajectory; "
                    f"--full re-reads all)."
                )
                files = newer
            else:
                print(
                    f"WARNING: could not parse a filed-timestamp from prior career "
                    f"file {prior.name!r}; reading all {len(files)} file(s)."
                )

    # Gap advisory: remind the user to catch up on missed days / pull Slack
    # context before accepting a synthesis with a large continuity hole.
    if mode in ("daily", "catch-up"):
        prior_daily = next((p for p in priors if "[DAILY PULSE]" in p.name), None)
        _print_gap_advisory(gap_days, anchor_date, prior_daily, analyzed_path=analyzed_path)

    print(f"Found {len(files)} file(s) for {mode} synthesis:")
    for f in files:
        print(f"  {f.name}")
    for p in priors:
        print(f"Including prior context: {p.name}")

    prompt_body = synthesis_prompts[key]

    context_brief = ""
    if CONFIG.context_brief_path.exists():
        context_brief = CONFIG.context_brief_path.read_text(encoding="utf-8")
        brief_age_days = (date.today() - date.fromtimestamp(CONFIG.context_brief_path.stat().st_mtime)).days
        if brief_age_days > 60:
            modified_str = date.fromtimestamp(CONFIG.context_brief_path.stat().st_mtime).isoformat()
            print(
                f"WARNING: Program Context Brief is {brief_age_days} days old "
                f"(last modified {modified_str}). "
                f"Factual inaccuracies may result. Update the brief in Drive to restore accuracy."
            )

    rolodex = prompts_mod.load_rolodex()
    program_reference = prompts_mod.load_program_reference()

    system_parts = ["You are analyzing filed meeting analyses for an enterprise program. Use the Program Context Brief below for background on the program and its people."]
    if context_brief:
        system_parts.append(f"=== PROGRAM CONTEXT BRIEF ===\n{context_brief}")
    if program_reference:
        system_parts.append(f"=== PROGRAM REFERENCE (pipeline-maintained facts) ===\n{program_reference}")
    if rolodex:
        system_parts.append(f"=== PEOPLE ROLODEX ===\n{rolodex}")
    system_parts.append(f"=== SYNTHESIS INSTRUCTIONS ===\n{prompt_body}\n\n{_PRACTICE_RULE}")
    # Only when a range is bundled, so runs without one keep a byte-identical prefix.
    if any(_is_range(f) for f in files):
        system_parts.append(_RANGE_RULE)
    system = "\n\n".join(system_parts)

    # Daily/weekly pulses are cheap recaps → Sonnet. Career trajectory is
    # high-value strategic reasoning → the B4 (political/career) model, which is
    # Opus on the personal machine. model_for honors MODEL_OVERRIDE.
    model = model_for("B4") if mode == "career" else CONFIG.models.get("STANDUP", "claude-sonnet-4-6")
    print(f"Running {mode} synthesis with {model}...")
    _t0 = datetime.now()

    try:
        task = {"daily": "Generate the Daily Pulse.", "weekly": "Generate the Weekly Slack Delta.", "career": "Generate the Career Trajectory synthesis."}[mode]
        # Map-reduce when the full bundle would overflow a single call: digest the
        # files in budget-sized batches first, then synthesize over the digests.
        # Prior synthesis files (continuity) are kept whole in the reduce step.
        bundle = _build_bundle(files, priors)
        if len(bundle) + len(system) > _SINGLE_PASS_BUDGET_CHARS:
            digests = _digest_batches(files, system, model)
            reduce_parts = []
            for p in priors:
                if p.exists():
                    label = _prior_label(p)
                    reduce_parts.append(
                        f"=== {label} ===\n"
                        f"(File: {p.name})\n\n{p.read_text(encoding='utf-8')}"
                    )
            reduce_parts.append(
                "=== BATCH DIGESTS (detail-preserving extracts of every analysis "
                "file this period) ===\n\n" + digests
            )
            bundle = "\n\n---\n\n".join(reduce_parts)
            print(f"  reducing {len(digests):,}-char digest set into final {mode} synthesis...")
            # The reduce task must be explicit: the batch digests below are SOURCE
            # MATERIAL, not a prior conversation. Without this, the model reads the
            # labeled "BATCH N DIGEST" blocks as earlier turns and replies ABOUT the
            # work ("delivered inline above…") instead of producing the document.
            task = (
                f"{task} The material below is your complete source input: the prior "
                f"summary (continuity) followed by detail-preserving digests of every "
                f"analysis file this period. It is NOT a conversation and there is "
                f"nothing 'above' — synthesize directly from it. Output ONLY the "
                f"finished synthesis document per the instructions, following the "
                f"section structure exactly. No preamble, no meta-commentary about "
                f"the process, no notes about where the file will be written."
            )
        else:
            task = (
                f"{task} The material below is your complete source input, including "
                f"any prior pulse kept for continuity. It is NOT a conversation, you "
                f"have not produced any output before, and nothing has been delivered "
                f"'above'. Output ONLY the finished document per the instructions, "
                f"following the section structure exactly. No preamble, no "
                f"meta-commentary about the process."
            )
        data = claude_cli.run_claude_p(f"{task}\n\n{bundle}", model=model, system=system)
        text = claude_cli.result_text(data)
    except Exception as e:
        print(f"ERROR: synthesis failed — {type(e).__name__}: {e}", file=sys.stderr)
        return 1

    if not text.strip():
        print("ERROR: synthesis returned empty result", file=sys.stderr)
        return 1

    # A real pulse/delta is thousands of chars. A tiny reply means the model
    # answered ABOUT the task instead of doing it; fail before writing the file
    # or archiving the inputs so the run can simply be retried.
    if len(text.strip()) < _MIN_SYNTHESIS_CHARS:
        print(
            f"ERROR: synthesis output is only {len(text.strip())} chars "
            f"(min {_MIN_SYNTHESIS_CHARS}) — not writing or archiving. "
            f"Model said: {text.strip()[:200]!r}",
            file=sys.stderr,
        )
        return 1

    out_name = _output_filename(mode, target_date=anchor_date)
    out_path = analyzed_path / out_name
    write_text(out_path, text)
    print(f"Synthesis written → {out_name}")

    duration = (datetime.now() - _t0).total_seconds()
    usage = claude_cli._usage_from_json(data)
    cost = manifest_mod.estimate_cost(model, usage)
    manifest_mod.record_synthesis(out_name, mode=mode, model=model, usage=usage, duration_seconds=duration)
    print(f"  ({model}, {usage.input_tokens} in / {usage.output_tokens} out, ${cost:.4f})")

    # career keeps its inputs: the trajectory is cumulative and chains off the
    # prior review, so we don't archive (or pay to re-derive) the analyses.
    if mode == "career":
        print(f"All done. {len(files)} analysis file(s) reviewed (kept in place — not archived).")
        return 0

    # Archive input files after successful write (daily/weekly only). A weekly
    # never archives a range that ends after its window: that file still belongs
    # to its end-day daily/catch-up, which only scans the root.
    to_archive = files
    if mode == "weekly":
        _, window_end, _ = _weekly_window(anchor_date, week)
        archive_root = analyzed_path / "_Archive"
        to_archive = []
        for f in files:
            rng = _period(f)
            if rng and rng[1] > window_end:
                if archive_root in f.parents:
                    continue  # already archived; never a candidate to move
                print(f"  kept in place (range ends {rng[1].isoformat()}, after this week's window) → {f.name}")
            else:
                to_archive.append(f)
    try:
        _archive(to_archive, analyzed_path)
    except Exception as e:
        print(
            f"WARNING: archive step failed ({type(e).__name__}: {e}); "
            f"synthesis file is written but inputs were NOT archived.",
            file=sys.stderr,
        )
        return 2

    print(f"All done. {len(to_archive)} file(s) archived.")
    return 0


def run_catch_up(since: date | None = None) -> int:
    """Emit one Daily Pulse per backlog day — the vacation catch-up workflow.

    Scans the un-synthesized backlog (un-archived [ANALYZED] files in the
    Analyzed/ root), groups them by *meeting date* (frontmatter-authoritative,
    so late/bulk downloads bucket correctly), and runs a daily pulse for each
    day in chronological order. Because daily synthesis archives its inputs and
    chains off the most recent prior pulse, each day is consumed before the next
    begins — the pulses come out dated and in order, just like running them live
    across the week. ``since`` (inclusive) skips older backlog days.
    """
    analyzed_path = CONFIG.analyzed_path
    if not analyzed_path.exists():
        print(f"ERROR: Analyzed/ path does not exist: {analyzed_path}", file=sys.stderr)
        return 1

    # Backlog = un-archived analyses in the root, bucketed by meeting date.
    try:
        backlog = _files_for_mode("career", analyzed_path, root_only=True, scopes=_MODE_SCOPES["daily"])
    except file_tags.TagStoreUnreadable as e:
        _print_tag_store_abort(e)
        return 1
    by_day: dict[date, int] = {}
    for f in backlog:
        d = _meeting_date(f)
        if d is None or (since and d < since):
            continue
        by_day[d] = by_day.get(d, 0) + 1

    if not by_day:
        scope = f" since {since.isoformat()}" if since else ""
        print(f"No un-synthesized backlog{scope} — nothing to catch up on.")
        return 0

    days = sorted(by_day)
    print(
        f"Catch-up: {sum(by_day.values())} backlog file(s) across {len(days)} day(s): "
        + ", ".join(f"{d.isoformat()} ({by_day[d]})" for d in days)
    )

    failures = 0
    for d in days:
        print(f"\n===== Daily Pulse for {d.isoformat()} =====")
        rc = run("daily", target_date=d, root_only=True)
        if rc != 0:
            failures += 1
            print(f"  (day {d.isoformat()} returned exit {rc})", file=sys.stderr)

    print(f"\nCatch-up complete. {len(days) - failures}/{len(days)} day(s) synthesized.")
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="python -m analyzer synthesize",
        description="Run D1 (daily pulse), D2 (weekly slack delta), or D3 (career trajectory) synthesis.",
    )
    parser.add_argument(
        "--mode",
        choices=["daily", "weekly", "career", "catch-up", "timecard", "program-pulse"],
        required=True,
        help=(
            "daily = D1 pulse over today's analyses; weekly = D2 delta over this "
            "week's; career = D3 position-trajectory review over all current "
            "analyses; catch-up = one daily pulse per backlog day (vacation recovery); "
            "timecard = weekly timecard compiler (Mon–Fri, 5 rows); "
            "program-pulse = sweep Analyzed/ files into governance STATUS.md files"
        ),
    )
    parser.add_argument(
        "--week",
        choices=["current", "last"],
        default="current",
        help="weekly only: 'current' = Mon–today (default); 'last' = prior full Mon–Sun week",
    )
    parser.add_argument(
        "--date",
        default=None,
        help=(
            "daily/weekly: anchor the window on this YYYY-MM-DD instead of today "
            "(back-date a missed run); ignored for career"
        ),
    )
    parser.add_argument(
        "--since",
        default=None,
        help=(
            "catch-up only: only synthesize backlog days on/after this YYYY-MM-DD "
            "(skip older un-synthesized analyses); default = the whole backlog"
        ),
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help=(
            "career only: re-read ALL analyses instead of just those filed since "
            "the last [CAREER TRAJECTORY] (re-baseline the trajectory). Career is "
            "incremental by default to keep each run bounded as Analyzed/ grows"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "program-pulse only: print what would be appended to each STATUS.md "
            "without writing anything"
        ),
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help=(
            "program-pulse only: rebuild full history by batching all files "
            "into 2-week windows and appending oldest-first below the current signal block"
        ),
    )
    parser.add_argument(
        "--programs",
        default=None,
        help=(
            "program-pulse --backfill only: comma-separated list of program keys to "
            "restrict backfill to (e.g. 'SI-RCA,siemens-general')"
        ),
    )
    args = parser.parse_args()

    target_date = None
    if args.date:
        try:
            target_date = datetime.strptime(args.date, "%Y-%m-%d").date()
        except ValueError:
            print(f"ERROR: --date must be YYYY-MM-DD, got {args.date!r}", file=sys.stderr)
            return 1

    if args.mode == "catch-up":
        since = None
        if args.since:
            try:
                since = datetime.strptime(args.since, "%Y-%m-%d").date()
            except ValueError:
                print(f"ERROR: --since must be YYYY-MM-DD, got {args.since!r}", file=sys.stderr)
                return 1
        return run_catch_up(since=since)

    if args.mode == "timecard":
        from .timecard import run_timecard
        return run_timecard(target_date=target_date)

    if args.mode == "program-pulse":
        from .program_pulse import run_program_pulse
        backfill_programs = None
        if args.programs:
            backfill_programs = [p.strip() for p in args.programs.split(",") if p.strip()]
        return run_program_pulse(
            dry_run=args.dry_run,
            backfill=args.backfill,
            backfill_programs=backfill_programs,
        )

    return run(args.mode, week=args.week, target_date=target_date, full=args.full)


if __name__ == "__main__":
    sys.exit(main())
