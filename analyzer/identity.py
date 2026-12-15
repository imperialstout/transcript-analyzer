"""Stamp `source_file` / `analysis_id` into an analysis's frontmatter and make the
source filename's date beat a wrong model-emitted `meeting_date` (unless the name
carries several different dates, e.g. a late download).

A Slack canvas whose name carries a covered range gets `period_start` /
`period_end` / `period_source: explicit` and `meeting_date = period_end`. Without
one, a Slack summary may keep a model-emitted range (`period_source: model`) if
it ends on the reconciled `meeting_date`. Anything else carries no period fields.

Shared by the transcript, document and notes pipelines (and the backfill). The
redactor is an LLM rewrite, so the shareable copy is stamped again after it runs.
"""

import datetime as dt
import sys
from typing import NamedTuple

from . import file_tags, filing, frontmatter, period

_PERIOD_KEYS = ("period_start", "period_end", "period_source")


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


def _drop_fields(text: str, keys) -> str:
    block = frontmatter.find_block(text)
    if block is None:
        return text
    lines = text.splitlines(keepends=True)
    open_idx, close_idx = block
    for key in keys:
        span = frontmatter._key_span(lines, open_idx + 1, close_idx, key)
        if span is not None:
            del lines[span[0] : span[1]]
            close_idx -= span[1] - span[0]
    return "".join(lines)


def _model_range(meta: dict, meeting_date, manifest_key: str, today: dt.date):
    """The model-emitted (start, end) if acceptable for this file, else None."""
    start = _coerce_date(meta.get("period_start"))
    end = _coerce_date(meta.get("period_end"))
    if not period.is_slack_summary(manifest_key) or start is None or end is None:
        return None
    if start >= end or period.validate(start, end, today):
        return None
    if end != meeting_date:
        print(
            f"WARNING: {manifest_key}: model period_end {end} != meeting_date "
            f"{meeting_date}; dropping model period range",
            file=sys.stderr,
        )
        return None
    return start, end


def stamp(text: str, manifest_key: str, *, reconcile_date: bool = True) -> StampResult:
    if frontmatter.find_block(text) is None:
        return StampResult(text, False, False, None, None, False)

    today = dt.date.today()
    fields: dict = {
        "source_file": manifest_key,
        "analysis_id": file_tags.analysis_id(manifest_key),
    }
    model_date = source_date = None
    date_corrected = False
    meta = frontmatter.parse(text)[0]
    explicit = period.covered_range(manifest_key, today=today) if reconcile_date else None

    if explicit is not None:
        start, end = explicit
        source_date = end
        model_date = _coerce_date(meta.get("meeting_date"))
        fields.update(period_start=start, period_end=end, period_source="explicit")
        if model_date != end:
            fields["meeting_date"] = end
            date_corrected = True
            if model_date is not None:
                fields["meeting_date_model"] = model_date
                print(
                    f"WARNING: {manifest_key}: model meeting_date {model_date} != "
                    f"covered-range end {end}; using range end",
                    file=sys.stderr,
                )
    elif reconcile_date and not filing.has_conflicting_dates(manifest_key):
        source_date = filing.source_date(manifest_key)
        model_date = _coerce_date(meta.get("meeting_date"))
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

    stamped = text
    if reconcile_date and explicit is None:
        final_date = fields.get("meeting_date") or _coerce_date(meta.get("meeting_date"))
        model_range = _model_range(meta, final_date, manifest_key, today)
        if model_range is not None:
            fields.update(
                period_start=model_range[0], period_end=model_range[1], period_source="model"
            )
        else:
            # Back-compat: a file without an accepted range carries no period fields.
            stamped = _drop_fields(stamped, _PERIOD_KEYS)

    stamped = frontmatter.set_fields(stamped, **fields)
    return StampResult(stamped, stamped != text, date_corrected, model_date, source_date, True)
