"""Pinned-behavior tests for analyzer/filing.py (characterization, not spec)."""
from datetime import date, datetime
from pathlib import Path

import pytest

from analyzer import filesystem as fs
from analyzer import filing

RUN = datetime(2026, 7, 1, 9, 8, 7)
RUN_STAMP = "2026-07-01T09-08-07"
TODAY = date(2026, 12, 14)


@pytest.fixture
def frozen_today(monkeypatch):
    class FakeDate(date):
        @classmethod
        def today(cls):
            return TODAY

    monkeypatch.setattr(filing, "date", FakeDate)


# ---- build_output_filename ------------------------------------------------


def test_default_extension_is_txt_and_shape():
    name, d = filing.build_output_filename("2026-04-28 - RCA Weekly.md", run_time=RUN)
    assert name == f"{RUN_STAMP} - RCA Weekly - 2026-04-28 [ANALYZED].txt"
    assert d == date(2026, 4, 28)


@pytest.mark.parametrize("ext", [".md", "md"])
def test_md_extension_with_or_without_dot(ext):
    name, _ = filing.build_output_filename("Doc 2026-04-28.pdf", run_time=RUN, extension=ext)
    assert name == f"{RUN_STAMP} - Doc - 2026-04-28 [ANALYZED].md"


def test_meeting_date_override_wins_over_filename_date():
    name, d = filing.build_output_filename(
        "Sync 2026-04-28.txt", run_time=RUN, meeting_date_override=date(2026, 1, 2)
    )
    assert d == date(2026, 1, 2)
    assert name.endswith(" - 2026-01-02 [ANALYZED].txt")


@pytest.mark.parametrize("source", [
    "2026-04-28T10:04:27Z - 2026-04-28 10:04:27 - RCA Weekly Raid meet.txt",   # Plaud, colons
    "2026-04-28T10-04-27 - 2026-04-28 10-04-27 - RCA Weekly Raid meet.txt",    # Zap, hyphens
    "2026-04-28T10:04:27Z - 2026-04-28T10:04:27Z - RCA Weekly Raid meet.txt",  # both T-form
    "2026-04-28T10:04:27Z - RCA Weekly Raid meet.txt",                         # single block
    "2026-04-28 - RCA Weekly Raid meet.txt",                                   # date only
])
def test_leading_prefix_blocks_stripped_from_title(source):
    name, d = filing.build_output_filename(source, run_time=RUN)
    assert name == f"{RUN_STAMP} - RCA Weekly Raid meet - 2026-04-28 [ANALYZED].txt"
    assert d == date(2026, 4, 28)


def test_trailing_date_stripped_from_title_and_reappended():
    name, _ = filing.build_output_filename("RCA Weekly - 2026-04-28.txt", run_time=RUN)
    assert name == f"{RUN_STAMP} - RCA Weekly - 2026-04-28 [ANALYZED].txt"


def test_path_separators_in_title_become_underscores():
    name, _ = filing.build_output_filename("a/b\\c - 2026-05-01.txt", run_time=RUN)
    assert name == f"{RUN_STAMP} - b_c - 2026-05-01 [ANALYZED].txt"
    assert "/" not in name and "\\" not in name


def test_overlong_title_is_truncated_to_fit_filename_budget():
    name, _ = filing.build_output_filename("T" * 400 + ".txt", run_time=RUN, meeting_date_override=date(2026, 1, 2))
    assert len(name) == 245
    assert name.endswith(" - 2026-01-02 [ANALYZED].txt")


def test_malformed_date_token_is_kept_in_title_and_falls_back_to_today(frozen_today):
    name, d = filing.build_output_filename("2026-13-45 Bad.txt", run_time=RUN)
    assert d == TODAY
    assert name == f"{RUN_STAMP} - 2026-13-45 Bad - 2026-12-14 [ANALYZED].txt"


# ---- _extract_meeting_date ------------------------------------------------


def test_extract_iso_date_first_token_wins():
    assert filing._extract_meeting_date("x 2026-04-28 y 2026-05-01.txt") == date(2026, 4, 28)


def test_extract_underscore_date_for_gemini_names():
    name = "Weekly Sync - 2026_06_22 09_30 CDT - Notes by Gemini.md"
    assert filing._extract_meeting_date(name) == date(2026, 6, 22)


def test_extract_prefers_hyphen_form_over_underscore_form():
    assert filing._extract_meeting_date("2026_01_01 and 2026-02-02.txt") == date(2026, 2, 2)


def test_extract_invalid_hyphen_date_then_valid_underscore_date():
    assert filing._extract_meeting_date("2026-13-45 2026_06_22.txt") == date(2026, 6, 22)


def test_extract_no_date_falls_back_to_today(frozen_today):
    assert filing._extract_meeting_date("Plain Title.txt") == TODAY


def test_extract_gemini_style_month_name_is_not_parsed(frozen_today):
    # Month-name dates ("Jun 22, 2026") are notes_intake's job, not filing's.
    assert filing._extract_meeting_date("Daily Slack Summary - June 22, 2026.md") == TODAY


# ---- source_date ----------------------------------------------------------

DATED_SOURCE_NAMES = [
    ("2026-04-28T10:04:27Z - 2026-04-28 10:04:27 - Weekly Sync.txt", date(2026, 4, 28)),
    ("2026-04-28T10-04-27 - 2026-04-28 10-04-27 - Weekly Sync.txt", date(2026, 4, 28)),
    ("Weekly Sync - 2026_06_22 09_30 CDT - Notes by Gemini.md", date(2026, 6, 22)),
    ("x 2026-04-28 y 2026-05-01.txt", date(2026, 4, 28)),
    ("2026_01_01 and 2026-02-02.txt", date(2026, 2, 2)),
    ("2026-13-45 2026_06_22.txt", date(2026, 6, 22)),
]


@pytest.mark.parametrize("name,expected", DATED_SOURCE_NAMES)
def test_source_date_returns_the_date_the_name_carries(name, expected):
    assert filing.source_date(name) == expected


@pytest.mark.parametrize("name,_expected", DATED_SOURCE_NAMES)
def test_source_date_agrees_with_extract_meeting_date_when_dated(name, _expected):
    assert filing.source_date(name) == filing._extract_meeting_date(name)


def test_source_date_returns_a_date_not_a_datetime():
    result = filing.source_date("Weekly Sync - 2026-04-28.txt")
    assert type(result) is date


def test_source_date_none_when_no_date_but_extract_still_falls_back_to_today(frozen_today):
    assert filing.source_date("Plain Title.txt") is None
    assert filing._extract_meeting_date("Plain Title.txt") == TODAY


def test_source_date_none_for_month_name_dates():
    assert filing.source_date("Daily Slack Summary - June 22, 2026.md") is None


def test_source_date_none_when_only_token_is_invalid():
    assert filing.source_date("Bad 2026-13-45.txt") is None
    assert filing.source_date("Bad 2026_13_45.txt") is None


def test_source_date_ignores_dated_directory_in_path():
    assert filing.source_date("/x/2026-01-01/Plain Title.txt") is None
    assert filing.source_date("/x/2026-01-01/Weekly - 2026-04-28.txt") == date(2026, 4, 28)


# ---- shareable_filename ---------------------------------------------------


def test_shareable_swaps_tag_or_appends_suffix():
    assert filing.shareable_filename("a - 2026-01-02 [ANALYZED].txt") == "a - 2026-01-02 [SHAREABLE].txt"
    assert filing.shareable_filename("plain.md") == "plain [SHAREABLE].md"


# ---- LEADING_PREFIX <-> filesystem._core_title coupling ------------------

PREFIX_NAMES = [
    "2026-04-28T10:04:27Z - 2026-04-28 10:04:27 - RCA Weekly Raid meet.txt",
    "2026-04-28T10-04-27 - 2026-04-28 10-04-27 - RCA Weekly Raid meet.txt",
    "2026-04-28T10:04:27Z - RCA Weekly Raid meet.txt",
    "2026-04-28 - RCA Weekly Raid meet.md",
    "RCA Weekly Raid meet.txt",
]


def test_filesystem_reuses_the_same_leading_prefix_object():
    assert fs.LEADING_PREFIX is filing.LEADING_PREFIX


@pytest.mark.parametrize("source", PREFIX_NAMES)
def test_core_title_and_original_title_strip_prefix_identically(source):
    assert fs._core_title(source) == fs._normalize(filing._original_title(source))
    assert fs._core_title(source) == "rca weekly raid meet"


def test_core_title_keeps_trailing_date_that_original_title_strips():
    # Known divergence: only _original_title removes a trailing date. The
    # fuzzy matcher therefore sees "<title> 2026-04-28" as its needle.
    source = "RCA Weekly 2026-04-28.txt"
    assert filing._original_title(source) == "RCA Weekly"
    assert fs._core_title(source) == "rca weekly 2026-04-28"


def test_core_title_does_not_sanitise_path_separators():
    assert fs._core_title("a/b\\c - 2026-05-01.txt") == "b\\c - 2026-05-01"
    assert filing._original_title("a/b\\c - 2026-05-01.txt") == "b_c"


def test_has_conflicting_dates():
    assert filing.has_conflicting_dates("2026-11-04 to 2026-11-09 Slack Canvas.md")
    assert filing.has_conflicting_dates("2026-06-22T08-00-00Z - Sync - 2026-06-16.txt")
    assert filing.has_conflicting_dates("x - 2026_06_22 09_30 - 2026-06-16.md")
    assert not filing.has_conflicting_dates("2026-12-11 - Title - 2026-12-11.txt")
    assert not filing.has_conflicting_dates("2026-06-22 Slack Canvas.md")
    assert not filing.has_conflicting_dates("/x/2026-01-01/Plain Title.txt")
