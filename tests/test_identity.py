"""Unit tests for analyzer.identity.stamp (source_file / analysis_id / date reconcile)."""

import datetime as dt

from analyzer import file_tags, frontmatter, identity

KEY = "2026-12-11T10-00-00 - Example 1on1 - 2026-12-11.txt"
AID = file_tags.analysis_id(KEY)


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


def _meta(text):
    return frontmatter.parse(text)[0]


def test_dates_disagree_filename_wins_and_model_date_kept(capsys):
    r = identity.stamp(_doc("2026-12-05"), KEY)
    meta = _meta(r.text)
    assert str(meta["meeting_date"]) == "2026-12-11"
    assert str(meta["meeting_date_model"]) == "2026-12-05"
    assert meta["source_file"] == KEY
    assert meta["analysis_id"] == AID
    assert r.changed and r.date_corrected and r.has_block
    assert r.model_date == dt.date(2026, 12, 5)
    assert r.source_date == dt.date(2026, 12, 11)
    err = capsys.readouterr().err
    assert "WARNING" in err and KEY in err and "2026-12-05" in err and "2026-12-11" in err


def test_meeting_date_is_corrected_in_place_not_appended():
    r = identity.stamp(_doc("2026-12-05"), KEY)
    lines = r.text.splitlines()
    assert lines[1] == "meeting_date: 2026-12-11"
    assert lines.count("meeting_date: 2026-12-11") == 1


def test_dates_agree_leaves_date_untouched(capsys):
    r = identity.stamp(_doc("2026-12-11"), KEY)
    meta = _meta(r.text)
    assert "meeting_date_model" not in meta
    assert not r.date_corrected
    assert r.changed
    assert capsys.readouterr().err == ""


def test_no_source_date_model_date_stands():
    key = "Untitled Call.txt"
    r = identity.stamp(_doc("2026-12-05"), key)
    meta = _meta(r.text)
    assert str(meta["meeting_date"]) == "2026-12-05"
    assert "meeting_date_model" not in meta
    assert meta["source_file"] == key
    assert meta["analysis_id"] == file_tags.analysis_id(key)
    assert not r.date_corrected and r.source_date is None


def test_missing_model_date_filled_from_filename_without_model_field():
    r = identity.stamp(_doc(None), KEY)
    meta = _meta(r.text)
    assert str(meta["meeting_date"]) == "2026-12-11"
    assert "meeting_date_model" not in meta
    assert r.date_corrected and r.model_date is None


def test_invalid_model_date_treated_as_missing():
    r = identity.stamp(_doc("sometime in december"), KEY)
    meta = _meta(r.text)
    assert str(meta["meeting_date"]) == "2026-12-11"
    assert "meeting_date_model" not in meta
    assert r.date_corrected and r.model_date is None


def test_quoted_string_date_is_coerced():
    r = identity.stamp(_doc("'2026-12-05'"), KEY)
    assert r.model_date == dt.date(2026, 12, 5)
    assert r.date_corrected
    assert str(_meta(r.text)["meeting_date_model"]) == "2026-12-05"


def test_datetime_model_date_is_not_a_date():
    r = identity.stamp(_doc("2026-12-05 10:00:00"), KEY)
    assert r.model_date is None
    assert r.date_corrected  # falls through to "no usable model date" -> filename


def test_idempotent_second_stamp_is_a_noop(capsys):
    once = identity.stamp(_doc("2026-12-05"), KEY)
    capsys.readouterr()
    twice = identity.stamp(once.text, KEY)
    assert twice.text == once.text
    assert not twice.changed and not twice.date_corrected
    assert capsys.readouterr().err == ""


def test_meeting_date_model_preserved_on_restamp():
    once = identity.stamp(_doc("2026-12-05"), KEY)
    twice = identity.stamp(once.text, KEY)
    assert str(_meta(twice.text)["meeting_date_model"]) == "2026-12-05"


def test_shareable_with_dropped_identity_is_restored_with_same_fields():
    internal = identity.stamp(_doc("2026-12-05"), KEY).text
    # redactor dropped the identity fields and reverted to the model's date
    garbled = _doc("2026-12-05")
    shareable = identity.stamp(garbled, KEY).text
    assert _meta(shareable) == _meta(internal)


def test_no_block_returns_text_unchanged():
    text = "## Summary\nNo frontmatter at all.\n"
    r = identity.stamp(text, KEY)
    assert r.text == text
    assert not r.has_block and not r.changed and not r.date_corrected


def test_fenced_block_is_stamped_and_fence_preserved():
    text = "```yaml\n" + _doc("2026-12-05") + "```\n"
    r = identity.stamp(text, KEY)
    assert r.has_block
    assert r.text.startswith("```yaml\n---\n")
    assert r.text.endswith("```\n")
    meta = _meta(r.text)
    assert meta["source_file"] == KEY
    assert str(meta["meeting_date"]) == "2026-12-11"


def test_reconcile_date_false_leaves_dates_alone():
    r = identity.stamp(_doc("2026-12-05"), KEY, reconcile_date=False)
    meta = _meta(r.text)
    assert str(meta["meeting_date"]) == "2026-12-05"
    assert "meeting_date_model" not in meta
    assert meta["source_file"] == KEY and meta["analysis_id"] == AID
    assert not r.date_corrected


def test_existing_source_file_is_overwritten_with_right_key():
    r = identity.stamp(_doc("2026-12-11", extra="source_file: wrong.txt\nanalysis_id: deadbeef0000\n"), KEY)
    meta = _meta(r.text)
    assert meta["source_file"] == KEY
    assert meta["analysis_id"] == AID
    assert r.text.count("source_file:") == 1 and r.text.count("analysis_id:") == 1


def test_already_stamped_identical_text_reports_unchanged():
    stamped = identity.stamp(_doc("2026-12-11"), KEY).text
    r = identity.stamp(stamped, KEY)
    assert r.text == stamped and not r.changed


def test_source_file_with_colon_and_accents_round_trips():
    key = "Réunion: Design - 2026-12-11.txt"
    r = identity.stamp(_doc("2026-12-11"), key)
    assert _meta(r.text)["source_file"] == key


def test_range_filename_with_two_dates_leaves_model_date():
    key = "2026-11-04 to 2026-11-09 Slack Canvas.md"
    r = identity.stamp(_doc("2026-11-09"), key)
    assert str(_meta(r.text)["meeting_date"]) == "2026-11-09"
    assert "meeting_date_model" not in _meta(r.text)
    assert not r.date_corrected


def test_late_download_with_runstamp_and_meeting_date_leaves_model_date():
    key = "2026-06-22T08-00-00Z - Weekly Sync - 2026-06-16.txt"
    r = identity.stamp(_doc("2026-06-16"), key)
    assert str(_meta(r.text)["meeting_date"]) == "2026-06-16"
    assert not r.date_corrected


def test_same_date_repeated_still_reconciles():
    key = "2026-12-11 - Title - 2026-12-11.txt"
    r = identity.stamp(_doc("2026-12-05"), key)
    assert str(_meta(r.text)["meeting_date"]) == "2026-12-11"
