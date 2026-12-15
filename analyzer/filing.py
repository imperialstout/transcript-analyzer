import re
from datetime import date, datetime
from pathlib import Path

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

# Plaud / Zap source filenames look like:
#   "2026-04-28T10:04:27Z - 2026-04-28 10:04:27 - RCA Weekly Raid meet.txt"
# (Finder/Drive display the colons as slashes — the on-disk character is `:`.)
# We strip BOTH leading blocks so the title doesn't end up with a redundant
# date+time stuck on the front. The second block is optional because some
# sources only have one prefix.
#
# Time separators vary by source: Plaud uses colons (T10:04:27Z), but some
# Zap-renamed files use hyphens (T10-04-27) because colons are illegal on
# Windows/NTFS and get substituted in transit. Both forms must be stripped.
_TIME_SEP = r"[\d]{2}[:\-]\d{2}[:\-]\d{2}Z?"
LEADING_PREFIX = re.compile(
    r"^"
    r"\d{4}-\d{2}-\d{2}(?:T" + _TIME_SEP + r")?"
    r"\s*-\s*"
    r"(?:\d{4}-\d{2}-\d{2}(?:[\sT]" + _TIME_SEP + r")?\s*-\s*)?"
)
_TRAILING_DATE = re.compile(r"\s*-?\s*\d{4}-\d{2}-\d{2}\s*$")


_UNDERSCORE_DATE = re.compile(r"\d{4}_\d{2}_\d{2}")


def source_date(name: str) -> date | None:
    """The date a source filename carries, or None if it carries none.

    Lets callers tell "the filename has a date" from "no date at all", which
    `_extract_meeting_date` can't (it falls back to today()). Looks at the
    basename only so a dated parent directory never leaks in.
    """
    name = Path(name).name
    m = _DATE.search(name)
    if m:
        try:
            return datetime.strptime(m.group(0), "%Y-%m-%d").date()
        except ValueError:
            pass
    # Gemini/Teams source names carry the date with underscores
    # (`… - 2026_06_22 09_30 CDT - Notes by Gemini.md`) and no hyphenated token,
    # so the hyphen search above misses it and we'd otherwise fall back to today()
    # — which is exactly the late-download bug. Try the underscore form before
    # giving up.
    m = _UNDERSCORE_DATE.search(name)
    if m:
        try:
            return datetime.strptime(m.group(0), "%Y_%m_%d").date()
        except ValueError:
            pass
    return None


def has_conflicting_dates(name: str) -> bool:
    """True if the basename carries two or more *different* dates.

    A late download (run-stamp plus the real meeting date) or an unparsed range
    has no single authoritative date, so callers must not let the filename
    override the model. Explicit Slack ranges are handled before this check
    (`period.covered_range` in `identity.stamp`), so they never reach it.
    """
    name = Path(name).name
    found = set(_DATE.findall(name))
    found.update(t.replace("_", "-") for t in _UNDERSCORE_DATE.findall(name))
    return len(found) > 1


def _extract_meeting_date(transcript_filename: str) -> date:
    return source_date(transcript_filename) or date.today()


def _original_title(transcript_filename: str) -> str:
    stem = Path(transcript_filename).stem
    stem = LEADING_PREFIX.sub("", stem)
    stem = _TRAILING_DATE.sub("", stem)
    # Defensive: strip path separators in case a transcript name ever contains
    # one (would otherwise let the assembled output filename escape Analyzed/).
    stem = stem.replace("/", "_").replace("\\", "_")
    return stem.strip(" -")


def build_output_filename(
    transcript_filename: str,
    run_time: datetime | None = None,
    meeting_date_override: date | None = None,
    extension: str = ".txt",
) -> tuple[str, date]:
    """`[ISO-timestamp] - [Title] - [Date] [ANALYZED]<ext>` per the doc convention.

    Returns (output_filename, meeting_date). The meeting_date is also fed to
    `move_to_processed` so the source ends up under _Processed/<YYYY-MM>/.

    `meeting_date_override` lets callers (notes intake) supply the date from
    an authoritative source like YAML frontmatter, bypassing filename parsing.

    `extension` defaults to `.txt` for transcripts; pass `.md` for documents
    and synthesis outputs.
    """
    run_time = run_time or datetime.now()
    iso = run_time.strftime("%Y-%m-%dT%H-%M-%S")
    title = _original_title(transcript_filename)
    meeting_date = meeting_date_override or _extract_meeting_date(transcript_filename)
    ext = extension if extension.startswith(".") else f".{extension}"
    # Reserve chars for the fixed frame: iso (19) + " -  - " (6) +
    # date (10) + " [ANALYZED]" (11) + ext (up to 4) = ~50 chars of overhead.
    # macOS limit is 255; leave a 10-char buffer for the .tmp suffix used by
    # write_text()'s atomic rename.
    _MAX_TITLE = 255 - 50 - 10
    if len(title) > _MAX_TITLE:
        title = title[:_MAX_TITLE].rstrip(" -")
    name = f"{iso} - {title} - {meeting_date.isoformat()} [ANALYZED]{ext}"
    # Final safety net: ensure no path components survived assembly.
    name = Path(name).name
    return name, meeting_date


def shareable_filename(analyzed_filename: str) -> str:
    """Derive the `[SHAREABLE]` sibling of an `[ANALYZED]` output name.

    Swaps the `[ANALYZED]` tag for `[SHAREABLE]` so the redacted, leads-readable
    version shares the exact timestamp/title/date stem as the internal file and
    sorts adjacent to it in `Analyzed/`. Falls back to a suffix insert if the
    tag isn't present (shouldn't happen, but never returns a colliding name).
    """
    if "[ANALYZED]" in analyzed_filename:
        name = analyzed_filename.replace("[ANALYZED]", "[SHAREABLE]")
    else:
        stem = Path(analyzed_filename).stem
        suffix = Path(analyzed_filename).suffix or ".txt"
        name = f"{stem} [SHAREABLE]{suffix}"
    return Path(name).name
