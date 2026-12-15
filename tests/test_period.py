"""analyzer.period: covered-range dating helpers for Slack canvas summaries."""
from datetime import date, datetime

import pytest

from analyzer import filing
from analyzer import period

TODAY = date(2026, 12, 15)  # a Tuesday


# ---- covered_range ---------------------------------------------------------


@pytest.mark.parametrize(
    "name, expected",
    [
        # canonical
        (
            "2026-12-05 Slack Canvas (covers 2026-12-01 to 2026-12-05).md",
            (date(2026, 12, 1), date(2026, 12, 5)),
        ),
        # legacy leading range
        ("2026-11-20 to 2026-11-30 Slack Canvas.md", (date(2026, 11, 20), date(2026, 11, 30))),
        # any filename containing the range
        ("Notes 2026-11-28 to 2026-12-03 recap.md", (date(2026, 11, 28), date(2026, 12, 3))),
        # year boundary
        (
            "2027-01-02 Slack Canvas (covers 2026-12-29 to 2027-01-02).md",
            (date(2026, 12, 29), date(2027, 1, 2)),
        ),
        # leap day
        ("2028-02-27 to 2028-03-01 Slack Canvas.md", (date(2028, 2, 27), date(2028, 3, 1))),
        # Gemini/Slack-summary prose style, en dash
        ("Daily Slack Summary – May 18–19, 2026.md", (date(2026, 5, 18), date(2026, 5, 19))),
        # hyphen separator, abbreviated month
        ("Daily Slack Summary - Dec 1-5, 2026.md", (date(2026, 12, 1), date(2026, 12, 5))),
        # basename only: a dated parent directory never leaks in
        (
            "/tmp/2026-01-01 to 2026-01-05/Slack Canvas.md",
            None,
        ),
    ],
)
def test_covered_range_shapes(name, expected):
    # Late `today` so future-dated fixtures (2027/2028) exercise parsing only.
    assert period.covered_range(name, today=date(2030, 1, 1)) == expected


@pytest.mark.parametrize(
    "name",
    [
        "2026-12-05 Slack Canvas.md",  # single date, no range
        "Daily Slack Summary – May 18, 2026.md",  # single prose date
        "RCA Weekly Raid.txt",  # no date at all
        "2026-12-10 to 2026-12-01 Slack Canvas.md",  # start > end
        "2026-11-01 to 2026-12-02 Slack Canvas.md",  # 32-day span
        "2026-12-10 to 2026-12-20 Slack Canvas.md",  # end in the future
        "2026-02-27 to 2026-02-30 Slack Canvas.md",  # not a real date
        "Daily Slack Summary – Feb 28–30, 2026.md",  # not a real date
    ],
)
def test_covered_range_rejects(name):
    assert period.covered_range(name, today=TODAY) is None


# ---- validate --------------------------------------------------------------


@pytest.mark.parametrize(
    "start, end, ok",
    [
        (date(2026, 12, 1), date(2026, 12, 5), True),
        (date(2026, 12, 5), date(2026, 12, 5), True),
        (date(2026, 12, 16), date(2026, 12, 16), True),  # today + 1 allowed
        (date(2026, 12, 17), date(2026, 12, 17), False),  # today + 2 rejected
        (date(2026, 12, 6), date(2026, 12, 5), False),  # start > end
        (date(2026, 11, 15), date(2026, 12, 15), True),  # 31-day span
        (date(2026, 11, 14), date(2026, 12, 15), False),  # 32-day span
    ],
)
def test_validate(start, end, ok):
    err = period.validate(start, end, TODAY)
    if ok:
        assert err is None
    else:
        assert isinstance(err, str) and err


def test_max_span_days():
    assert period.MAX_SPAN_DAYS == 31


# ---- is_slack_summary ------------------------------------------------------


@pytest.mark.parametrize(
    "name, expected",
    [
        ("2026-12-05 Slack Canvas.md", True),
        ("Daily Slack Summary – May 18–19, 2026.md", True),
        ("daily slack summary.md", True),
        ("SLACK CANVAS recap.txt", True),
        ("RCA Weekly Raid.txt", False),
        ("/x/Slack Canvas/RCA Weekly.txt", False),
    ],
)
def test_is_slack_summary(name, expected):
    assert period.is_slack_summary(name) is expected


# ---- period_of -------------------------------------------------------------


@pytest.mark.parametrize(
    "fm, fallback, expected",
    [
        (
            {"period_start": date(2026, 12, 1), "period_end": date(2026, 12, 5),
             "meeting_date": date(2026, 12, 5)},
            None,
            (date(2026, 12, 1), date(2026, 12, 5)),
        ),
        (
            {"period_start": "2026-12-01", "period_end": "2026-12-05"},
            None,
            (date(2026, 12, 1), date(2026, 12, 5)),
        ),
        # back-compat: no period_* → start = end = meeting_date
        ({"meeting_date": date(2026, 12, 3)}, None, (date(2026, 12, 3), date(2026, 12, 3))),
        ({"meeting_date": "2026-12-03"}, date(2026, 1, 1), (date(2026, 12, 3), date(2026, 12, 3))),
        # no meeting_date → fallback
        ({}, date(2026, 12, 4), (date(2026, 12, 4), date(2026, 12, 4))),
        ({"meeting_date": "garbage"}, date(2026, 12, 4), (date(2026, 12, 4), date(2026, 12, 4))),
        # only one period bound → treated as absent
        ({"period_end": "2026-12-05", "meeting_date": "2026-12-05"}, None,
         (date(2026, 12, 5), date(2026, 12, 5))),
        # inverted period → treated as absent
        ({"period_start": "2026-12-09", "period_end": "2026-12-05",
          "meeting_date": "2026-12-05"}, None, (date(2026, 12, 5), date(2026, 12, 5))),
        ({}, None, None),
        ({"meeting_date": None}, None, None),
    ],
)
def test_period_of(fm, fallback, expected):
    assert period.period_of(fm, fallback) == expected


# ---- overlaps --------------------------------------------------------------

D = date


@pytest.mark.parametrize(
    "a, b, expected",
    [
        ((D(2026, 12, 1), D(2026, 12, 5)), (D(2026, 12, 5), D(2026, 12, 9)), True),  # touching
        ((D(2026, 12, 1), D(2026, 12, 5)), (D(2026, 12, 6), D(2026, 12, 9)), False),
        ((D(2026, 12, 1), D(2026, 12, 9)), (D(2026, 12, 3), D(2026, 12, 4)), True),  # contained
        ((D(2026, 12, 3), D(2026, 12, 3)), (D(2026, 12, 3), D(2026, 12, 3)), True),
        ((D(2026, 12, 6), D(2026, 12, 9)), (D(2026, 12, 1), D(2026, 12, 5)), False),
    ],
)
def test_overlaps(a, b, expected):
    assert period.overlaps(a, b) is expected
    assert period.overlaps(b, a) is expected


# ---- format_range ----------------------------------------------------------


@pytest.mark.parametrize(
    "start, end, expected",
    [
        (D(2026, 12, 1), D(2026, 12, 5), "Dec 1–5"),
        (D(2026, 11, 28), D(2026, 12, 3), "Nov 28–Dec 3"),
        (D(2026, 12, 1), D(2026, 12, 1), "Dec 1"),
        (D(2026, 12, 29), D(2027, 1, 2), "Dec 29, 2026–Jan 2, 2027"),
        (D(2028, 2, 28), D(2028, 2, 29), "Feb 28–29"),
    ],
)
def test_format_range(start, end, expected):
    assert period.format_range(start, end) == expected


# ---- previous_workday ------------------------------------------------------


@pytest.mark.parametrize(
    "today, expected",
    [
        (D(2026, 12, 14), D(2026, 12, 11)),  # Mon → Fri
        (D(2026, 12, 15), D(2026, 12, 14)),  # Tue → Mon
        (D(2026, 12, 18), D(2026, 12, 17)),  # Fri → Thu
        (D(2026, 12, 19), D(2026, 12, 18)),  # Sat → Fri
        (D(2026, 12, 20), D(2026, 12, 18)),  # Sun → Fri
        (D(2027, 1, 4), D(2027, 1, 1)),  # Mon across a year boundary
        (D(2028, 3, 1), D(2028, 2, 29)),  # Wed after leap day
    ],
)
def test_previous_workday(today, expected):
    assert period.previous_workday(today) == expected


# ---- canvas_filename -------------------------------------------------------


def test_canvas_filename_range_and_single():
    assert (
        period.canvas_filename(D(2026, 12, 1), D(2026, 12, 5))
        == "2026-12-05 Slack Canvas (covers 2026-12-01 to 2026-12-05).md"
    )
    assert period.canvas_filename(D(2026, 12, 5), D(2026, 12, 5)) == "2026-12-05 Slack Canvas.md"


def test_canvas_filename_sanitizes_title():
    name = period.canvas_filename(D(2026, 12, 1), D(2026, 12, 5), title="a/b\\c\x00d")
    assert "/" not in name and "\\" not in name and "\x00" not in name
    assert name.startswith("2026-12-05 a_b_cd (covers")
    long = period.canvas_filename(D(2026, 12, 5), D(2026, 12, 5), title="x" * 200)
    assert long == "2026-12-05 " + "x" * 80 + ".md"


def test_canvas_filename_round_trips_through_covered_range():
    name = period.canvas_filename(D(2026, 12, 29), D(2027, 1, 2))
    assert period.covered_range(name, today=D(2027, 1, 5)) == (D(2026, 12, 29), D(2027, 1, 2))
    assert period.is_slack_summary(name)


@pytest.mark.parametrize(
    "start, end",
    [(D(2026, 12, 1), D(2026, 12, 5)), (D(2026, 12, 5), D(2026, 12, 5))],
)
def test_canvas_filename_plays_with_filing(start, end):
    name = period.canvas_filename(start, end)
    title = filing._original_title(name)
    assert "Slack Canvas" in title
    if start != end:
        # The closing ")" keeps _TRAILING_DATE from eating the covered range.
        assert title.endswith(f"(covers {start} to {end})")
    assert filing.source_date(name) == end


# ---- latest_covered_end ----------------------------------------------------


def test_latest_covered_end_mixed_sources(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "2026-12-05 Slack Canvas (covers 2026-12-01 to 2026-12-05).md").write_text("x")
    (a / "2026-11-20 to 2026-11-30 Slack Canvas.md").write_text("x")
    # Frontmatter-derived: name has no range, period_end is the latest.
    (b / "Slack Summary export.md").write_text(
        "---\nmeeting_date: 2026-12-09\nperiod_start: 2026-12-08\nperiod_end: 2026-12-09\n---\nbody\n"
    )
    # Not a slack summary — ignored even though it's newest.
    (b / "2026-12-12 RCA Weekly.txt").write_text("x")
    # Recursive content is ignored.
    (b / "sub").mkdir()
    (b / "sub" / "2026-12-11 Slack Canvas.md").write_text("x")
    assert period.latest_covered_end([a, b, tmp_path / "missing"], today=TODAY) == D(2026, 12, 9)


def test_latest_covered_end_frontmatter_meeting_date(tmp_path):
    (tmp_path / "Slack Canvas notes.md").write_text("---\nmeeting_date: 2026-12-07\n---\n")
    assert period.latest_covered_end([tmp_path], today=TODAY) == D(2026, 12, 7)


def test_latest_covered_end_filename_date_fallback(tmp_path):
    (tmp_path / "2026-12-04 Slack Canvas.md").write_text("no frontmatter here")
    assert period.latest_covered_end([tmp_path], today=TODAY) == D(2026, 12, 4)


def test_latest_covered_end_none(tmp_path):
    (tmp_path / "RCA Weekly 2026-12-04.txt").write_text("x")
    (tmp_path / "Slack Canvas undated.md").write_text("nothing")
    assert period.latest_covered_end([tmp_path], today=TODAY) is None
    assert period.latest_covered_end([tmp_path / "missing"], today=TODAY) is None
    assert period.latest_covered_end([], today=TODAY) is None


# ---- default_range ---------------------------------------------------------


@pytest.mark.parametrize(
    "latest_end, now, expected",
    [
        (None, datetime(2026, 12, 15, 10), (D(2026, 12, 14), D(2026, 12, 14))),  # Tue am, no history
        (None, datetime(2026, 12, 14, 10), (D(2026, 12, 11), D(2026, 12, 11))),  # Mon am -> Fri
        (D(2026, 12, 10), datetime(2026, 12, 14, 10), (D(2026, 12, 11), D(2026, 12, 11))),
        (D(2026, 12, 4), datetime(2026, 12, 14, 10), (D(2026, 12, 5), D(2026, 12, 11))),  # catch up a week
        (D(2026, 12, 18), datetime(2026, 12, 20, 10), (D(2026, 12, 19), D(2026, 12, 19))),  # Sun, Fri done
        (D(2026, 12, 14), datetime(2026, 12, 15, 10), (D(2026, 12, 15), D(2026, 12, 15))),  # already current
        (D(2026, 12, 31), datetime(2027, 1, 4, 10), (D(2027, 1, 1), D(2027, 1, 1))),  # year boundary
        (D(2026, 12, 10), datetime(2026, 12, 11, 16), (D(2026, 12, 11), D(2026, 12, 11))),  # Fri 16:00 -> Fri
        (D(2026, 12, 9), datetime(2026, 12, 11, 10), (D(2026, 12, 10), D(2026, 12, 10))),  # Fri 10:00 -> Thu
        (D(2026, 12, 10), datetime(2026, 12, 12, 16), (D(2026, 12, 11), D(2026, 12, 11))),  # Sat 16:00 -> Fri
        (D(2026, 12, 10), datetime(2026, 12, 11, 15), (D(2026, 12, 11), D(2026, 12, 11))),  # 15:00 boundary: today
        (D(2026, 12, 9), datetime(2026, 12, 11, 14, 59), (D(2026, 12, 10), D(2026, 12, 10))),  # just before
    ],
)
def test_default_range(latest_end, now, expected):
    start, end = period.default_range(latest_end, now)
    assert (start, end) == expected
    assert start <= end
