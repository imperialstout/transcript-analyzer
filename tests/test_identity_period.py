"""identity.stamp covered-range dating for Slack canvases (period_start/period_end/period_source)."""

import datetime as dt

from analyzer import frontmatter, identity

CANONICAL = "2026-12-05 Slack Canvas (covers 2026-12-01 to 2026-12-05).md"
LEGACY = "2026-11-20 to 2026-11-30 Slack Canvas.md"
TOO_WIDE = "2026-10-01 to 2026-11-09 Slack Canvas.md"  # 40 days > MAX_SPAN_DAYS
SINGLE_DAY_CANVAS = "2026-12-05 Slack Canvas.md"
PLAIN = "2026-12-11T10-00-00 - Example 1on1 - 2026-12-11.txt"

_PERIOD_KEYS = ("period_start", "period_end", "period_source")


def _doc(meeting_date="2026-12-05", extra="") -> str:
    md = f"meeting_date: {meeting_date}\n" if meeting_date is not None else ""
    return (
        "---\n"
        f"{md}"
        "participants: [Alice Example]\n"
        "workstream: SI RCA\n"
        f"{extra}"
        "---\n\n## Summary\nBody.\n"
    )


def _model_range(start, end) -> str:
    return f"period_start: {start}\nperiod_end: {end}\n"


def _meta(text):
    return frontmatter.parse(text)[0]


def _no_period(meta):
    return not any(k in meta for k in _PERIOD_KEYS)


# --- explicit range from the filename -------------------------------------------

def test_canonical_name_stamps_explicit_range(capsys):
    r = identity.stamp(_doc("2026-12-05"), CANONICAL)
    meta = _meta(r.text)
    assert meta["period_start"] == dt.date(2026, 12, 1)
    assert meta["period_end"] == dt.date(2026, 12, 5)
    assert meta["period_source"] == "explicit"
    assert meta["meeting_date"] == dt.date(2026, 12, 5)
    assert "meeting_date_model" not in meta
    assert capsys.readouterr().err == ""


def test_legacy_name_stamps_explicit_range_and_meeting_date_is_end():
    r = identity.stamp(_doc("2026-11-30"), LEGACY)
    meta = _meta(r.text)
    assert meta["period_start"] == dt.date(2026, 11, 20)
    assert meta["period_end"] == dt.date(2026, 11, 30)
    assert meta["period_source"] == "explicit"
    assert meta["meeting_date"] == dt.date(2026, 11, 30)


def test_explicit_range_overrides_model_date_and_records_it(capsys):
    r = identity.stamp(_doc("2026-11-20"), LEGACY)
    meta = _meta(r.text)
    assert meta["meeting_date"] == dt.date(2026, 11, 30)
    assert meta["meeting_date_model"] == dt.date(2026, 11, 20)
    assert r.date_corrected
    assert r.model_date == dt.date(2026, 11, 20)
    assert r.source_date == dt.date(2026, 11, 30)
    err = capsys.readouterr().err
    assert "WARNING" in err and LEGACY in err and "2026-11-20" in err and "2026-11-30" in err


def test_explicit_range_fills_missing_model_date():
    r = identity.stamp(_doc(None), CANONICAL)
    meta = _meta(r.text)
    assert meta["meeting_date"] == dt.date(2026, 12, 5)
    assert "meeting_date_model" not in meta


def test_explicit_range_beats_model_emitted_range():
    r = identity.stamp(_doc("2026-12-05", _model_range("2026-11-28", "2026-12-04")), CANONICAL)
    meta = _meta(r.text)
    assert meta["period_start"] == dt.date(2026, 12, 1)
    assert meta["period_end"] == dt.date(2026, 12, 5)
    assert meta["period_source"] == "explicit"
    assert r.text.count("period_start:") == 1 and r.text.count("period_end:") == 1


def test_explicit_range_is_idempotent(capsys):
    once = identity.stamp(_doc("2026-11-20"), LEGACY)
    capsys.readouterr()
    twice = identity.stamp(once.text, LEGACY)
    assert twice.text == once.text and not twice.changed
    assert _meta(twice.text)["meeting_date_model"] == dt.date(2026, 11, 20)
    assert capsys.readouterr().err == ""


def test_explicit_range_ignored_when_reconcile_date_false():
    r = identity.stamp(_doc("2026-11-20"), LEGACY, reconcile_date=False)
    meta = _meta(r.text)
    assert meta["meeting_date"] == dt.date(2026, 11, 20)
    assert _no_period(meta)


def test_stamped_range_round_trips_through_frontmatter_parse():
    r = identity.stamp(_doc("2026-12-05"), CANONICAL)
    meta, body = frontmatter.parse(r.text)
    assert body == "\n## Summary\nBody.\n"
    assert meta["source_file"] == CANONICAL
    assert (meta["period_start"], meta["period_end"], meta["period_source"]) == (
        dt.date(2026, 12, 1), dt.date(2026, 12, 5), "explicit"
    )
    assert meta["meeting_date"] == meta["period_end"]


# --- invalid explicit range falls back to Phase 1 ---------------------------------

def test_invalid_range_falls_back_to_phase1_behaviour(capsys):
    r = identity.stamp(_doc("2026-11-05"), TOO_WIDE)
    meta = _meta(r.text)
    assert meta["meeting_date"] == dt.date(2026, 11, 5)  # two dates: model date stands
    assert "meeting_date_model" not in meta
    assert _no_period(meta)
    assert not r.date_corrected
    assert capsys.readouterr().err == ""


# --- model fallback ----------------------------------------------------------------

def test_model_range_accepted_for_single_day_slack_canvas():
    r = identity.stamp(_doc("2026-12-05", _model_range("2026-12-01", "2026-12-05")), SINGLE_DAY_CANVAS)
    meta = _meta(r.text)
    assert meta["period_start"] == dt.date(2026, 12, 1)
    assert meta["period_end"] == dt.date(2026, 12, 5)
    assert meta["period_source"] == "model"
    assert meta["meeting_date"] == dt.date(2026, 12, 5)


def test_model_range_accepted_when_end_matches_filename_corrected_date():
    # model's meeting_date is wrong but its period_end matches the filename date
    r = identity.stamp(_doc("2026-12-01", _model_range("2026-12-01", "2026-12-05")), SINGLE_DAY_CANVAS)
    meta = _meta(r.text)
    assert meta["meeting_date"] == dt.date(2026, 12, 5)
    assert meta["meeting_date_model"] == dt.date(2026, 12, 1)
    assert meta["period_source"] == "model"


def test_model_range_accepted_after_invalid_explicit_range():
    r = identity.stamp(_doc("2026-11-09", _model_range("2026-11-03", "2026-11-09")), TOO_WIDE)
    meta = _meta(r.text)
    assert meta["period_source"] == "model"
    assert meta["period_end"] == meta["meeting_date"] == dt.date(2026, 11, 9)


def test_model_range_is_idempotent():
    once = identity.stamp(_doc("2026-12-05", _model_range("2026-12-01", "2026-12-05")), SINGLE_DAY_CANVAS)
    twice = identity.stamp(once.text, SINGLE_DAY_CANVAS)
    assert twice.text == once.text and not twice.changed


def test_model_range_rejected_when_end_disagrees_with_meeting_date(capsys):
    r = identity.stamp(_doc("2026-12-05", _model_range("2026-12-01", "2026-12-04")), SINGLE_DAY_CANVAS)
    meta = _meta(r.text)
    assert _no_period(meta)
    assert meta["meeting_date"] == dt.date(2026, 12, 5)
    err = capsys.readouterr().err
    assert "WARNING" in err and SINGLE_DAY_CANVAS in err and "2026-12-04" in err


def test_model_range_rejected_for_non_slack_file():
    r = identity.stamp(_doc("2026-12-11", _model_range("2026-12-08", "2026-12-11")), PLAIN)
    assert _no_period(_meta(r.text))


def test_model_range_rejected_when_only_one_end_given():
    r = identity.stamp(_doc("2026-12-05", "period_start: 2026-12-01\n"), SINGLE_DAY_CANVAS)
    assert _no_period(_meta(r.text))


def test_model_single_day_range_rejected():
    r = identity.stamp(_doc("2026-12-05", _model_range("2026-12-05", "2026-12-05")), SINGLE_DAY_CANVAS)
    assert _no_period(_meta(r.text))


def test_model_inverted_range_rejected():
    r = identity.stamp(_doc("2026-12-05", _model_range("2026-12-09", "2026-12-05")), SINGLE_DAY_CANVAS)
    assert _no_period(_meta(r.text))


def test_model_range_over_max_span_rejected():
    r = identity.stamp(_doc("2026-12-05", _model_range("2026-10-01", "2026-12-05")), SINGLE_DAY_CANVAS)
    assert _no_period(_meta(r.text))


def test_model_unparseable_range_rejected():
    r = identity.stamp(_doc("2026-12-05", _model_range("last week", "2026-12-05")), SINGLE_DAY_CANVAS)
    assert _no_period(_meta(r.text))


def test_model_period_source_is_not_trusted():
    r = identity.stamp(_doc("2026-12-11", "period_source: explicit\n"), PLAIN)
    assert _no_period(_meta(r.text))


# --- back-compat: no range, no period fields ------------------------------------------

def test_plain_file_gets_no_period_fields():
    r = identity.stamp(_doc("2026-12-05"), PLAIN)
    assert _no_period(_meta(r.text))
    assert "period" not in r.text


def test_slack_canvas_without_any_range_gets_no_period_fields():
    r = identity.stamp(_doc("2026-12-05"), SINGLE_DAY_CANVAS)
    assert _no_period(_meta(r.text))
    assert "period" not in r.text
