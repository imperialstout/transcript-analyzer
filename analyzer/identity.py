"""Stamp `source_file` / `analysis_id` into an analysis's frontmatter and make the
source filename's date beat a wrong model-emitted `meeting_date` (unless the name
carries several different dates, e.g. a range canvas or late download).

Shared by the transcript, document and notes pipelines (and the backfill). The
redactor is an LLM rewrite, so the shareable copy is stamped again after it runs.
"""

import datetime as dt
import sys
from typing import NamedTuple

from . import file_tags, filing, frontmatter


class StampResult(NamedTuple):
    text: str
    changed: bool
    date_corrected: bool
    model_date: dt.date | None
    source_date: dt.date | None
    has_block: bool


def _coerce_date(value) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return None
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        try:
            return dt.date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def stamp(text: str, manifest_key: str, *, reconcile_date: bool = True) -> StampResult:
    if frontmatter.find_block(text) is None:
        return StampResult(text, False, False, None, None, False)

    fields: dict = {
        "source_file": manifest_key,
        "analysis_id": file_tags.analysis_id(manifest_key),
    }
    model_date = source_date = None
    date_corrected = False

    if reconcile_date and not filing.has_conflicting_dates(manifest_key):
        source_date = filing.source_date(manifest_key)
        model_date = _coerce_date(frontmatter.parse(text)[0].get("meeting_date"))
        if source_date is not None and source_date != model_date:
            fields["meeting_date"] = source_date
            date_corrected = True
            if model_date is not None:
                fields["meeting_date_model"] = model_date
                print(
                    f"WARNING: {manifest_key}: model meeting_date {model_date} != "
                    f"filename date {source_date}; using filename date",
                    file=sys.stderr,
                )

    stamped = frontmatter.set_fields(text, **fields)
    return StampResult(stamped, stamped != text, date_corrected, model_date, source_date, True)
