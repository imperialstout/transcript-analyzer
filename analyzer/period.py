"""Covered-range dating for Slack canvas summaries.

A Slack canvas summary can cover several days. Its frontmatter carries
`period_start` / `period_end` (with `meeting_date == period_end`); files without
them behave as a single day, start = end = meeting_date.

Pure helpers: callers pass `today` so results are deterministic. Must not
import `analyzer.synthesize` (it will import this module).
"""

import re
from datetime import date, datetime, timedelta
from pathlib import Path

from analyzer import filing
from analyzer import frontmatter

MAX_SPAN_DAYS = 31
_TITLE_MAX = 80
_HEAD_BYTES = 2048

_ISO_RANGE = re.compile(r"(\d{4}-\d{2}-\d{2})\s+to\s+(\d{4}-\d{2}-\d{2})")
# Same shape as notes_intake._FILENAME_DATE_RE, but the second day is required:
# only a day range ("May 18–19, 2026") is a covered range.
_PROSE_RANGE = re.compile(
    r"(?P<month>[A-Za-z]+)\s+(?P<d1>\d{1,2})"
    r"\s*[–—-]\s*(?P<d2>\d{1,2}),\s*(?P<year>\d{4})"
)
_SLACK_SUMMARY = re.compile(r"slack\s+(?:canvas|summary)", re.IGNORECASE)


def _iso(token: str) -> date | None:
    try:
        return datetime.strptime(token, "%Y-%m-%d").date()
    except ValueError:
        return None


def _prose(month: str, day: str, year: str) -> date | None:
    for fmt in ("%B %d %Y", "%b %d %Y"):
        try:
            return datetime.strptime(f"{month} {day} {year}", fmt).date()
        except ValueError:
            continue
    return None


def validate(start: date, end: date, today: date) -> str | None:
    """Error message for an unacceptable range, or None if it's fine."""
    if start > end:
        return f"start {start} is after end {end}"
    if end > today + timedelta(days=1):
        return f"end {end} is in the future"
    span = (end - start).days + 1
    if span > MAX_SPAN_DAYS:
        return f"range spans {span} days (max {MAX_SPAN_DAYS})"
    return None


def covered_range(name: str, today: date | None = None) -> tuple[date, date] | None:
    """The explicit (start, end) range a source filename carries, or None."""
    today = today or date.today()
    base = Path(name).name
    start = end = None
    m = _ISO_RANGE.search(base)
    if m:
        start, end = _iso(m.group(1)), _iso(m.group(2))
    else:
        m = _PROSE_RANGE.search(base)
        if m:
            start = _prose(m.group("month"), m.group("d1"), m.group("year"))
            end = _prose(m.group("month"), m.group("d2"), m.group("year"))
    if start is None or end is None or validate(start, end, today):
        return None
    return start, end


def is_slack_summary(name: str) -> bool:
    return bool(_SLACK_SUMMARY.search(Path(name).name))


def _as_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return _iso(value.strip()[:10])
    return None


def period_of(fm: dict, fallback_date: date | None) -> tuple[date, date] | None:
    """(period_start, period_end) from frontmatter; single-day if absent."""
    start = _as_date(fm.get("period_start"))
    end = _as_date(fm.get("period_end"))
    if start and end and start <= end:
        return start, end
    day = _as_date(fm.get("meeting_date")) or fallback_date
    if day is None:
        return None
    return day, day


def overlaps(a: tuple[date, date], b: tuple[date, date]) -> bool:
    return a[0] <= b[1] and b[0] <= a[1]


def _md(d: date) -> str:
    return f"{d:%b} {d.day}"


def format_range(start: date, end: date) -> str:
    if start == end:
        return _md(start)
    if start.year != end.year:
        return f"{_md(start)}, {start.year}–{_md(end)}, {end.year}"
    if start.month == end.month:
        return f"{_md(start)}–{end.day}"
    return f"{_md(start)}–{_md(end)}"


def previous_workday(today: date) -> date:
    d = today - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def canvas_filename(start: date, end: date, title: str = "Slack Canvas") -> str:
    # The closing ")" is deliberate: filing._TRAILING_DATE would otherwise strip
    # the end date off the title when this name is filed.
    clean = title.replace("/", "_").replace("\\", "_").replace("\x00", "")
    clean = clean.strip()[:_TITLE_MAX].strip() or "Slack Canvas"
    if start == end:
        return f"{end} {clean}.md"
    return f"{end} {clean} (covers {start} to {end}).md"


def _end_from_head(path: Path) -> date | None:
    try:
        with path.open("rb") as fh:
            head = fh.read(_HEAD_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return None
    meta, _ = frontmatter.parse(head)
    rng = period_of(meta, None)
    return rng[1] if rng else None


def latest_covered_end(dirs: list[Path], today: date | None = None) -> date | None:
    """Latest covered end date across Slack summaries directly in `dirs`."""
    today = today or date.today()
    latest = None
    for d in dirs:
        d = Path(d)
        if not d.is_dir():
            continue
        for path in d.iterdir():
            if not path.is_file() or not is_slack_summary(path.name):
                continue
            rng = covered_range(path.name, today=today)
            end = rng[1] if rng else _end_from_head(path) or filing.source_date(path.name)
            if end and (latest is None or end > latest):
                latest = end
    return latest


_SAME_DAY_HOUR = 15


def default_range(latest_end: date | None, now: datetime) -> tuple[date, date]:
    """Suggested next range: the day after the last covered end through the
    previous workday (today once it's 15:00 on a weekday), never inverted."""
    today = now.date()
    to = today if (now.hour >= _SAME_DAY_HOUR and today.weekday() < 5) else previous_workday(today)
    start = latest_end + timedelta(days=1) if latest_end else to
    if start > to:
        to = start
    return start, to
