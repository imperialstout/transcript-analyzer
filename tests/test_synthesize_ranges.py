"""Phase 3: covered-range (period_start/period_end) handling in synthesis."""
import dataclasses
import importlib.util
import json
import logging
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from analyzer import file_tags, program_pulse
from analyzer import synthesize as syn

# 2026-11-23 is a Monday; its ISO week is Mon 11-23 .. Sun 11-29.
MON = date(2026, 11, 23)
WED = date(2026, 11, 25)
SUN = date(2026, 11, 29)


def _mk(directory: Path, name: str, body: str = "body") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    p = directory / name
    p.write_text(body, encoding="utf-8")
    return p


def _name(stamp: str, title: str, meeting: str) -> str:
    return f"{stamp} - {title} - {meeting} [ANALYZED].txt"


def _fm(meeting: str, start: str | None = None, end: str | None = None,
        source: str | None = None, extra: str = "") -> str:
    lines = [f"meeting_date: {meeting}"]
    if start:
        lines.append(f"period_start: {start}")
    if end:
        lines.append(f"period_end: {end}")
    if source:
        lines.append(f"period_source: {source}")
    return "---\n" + "\n".join(lines) + "\n" + extra + "---\n"


def _range(directory: Path, title: str, start: str, end: str, body: str = "RANGE-BODY",
           stamp: str = "2026-12-04T09-00-00", extra: str = "") -> Path:
    return _mk(directory, _name(stamp, title, end), _fm(end, start, end, "filename", extra) + body)


def _single(directory: Path, title: str, meeting: str, body: str = "SINGLE-BODY",
            stamp: str = "2026-12-04T08-00-00", extra: str = "") -> Path:
    return _mk(directory, _name(stamp, title, meeting), _fm(meeting, extra=extra) + body)


def _names(files):
    return sorted(f.name for f in files)


@pytest.fixture
def analyzed(tmp_path):
    root = tmp_path / "Analyzed"
    root.mkdir()
    return root


@pytest.fixture(autouse=True)
def _isolate_scope_inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(file_tags, "CONFIG", dataclasses.replace(
        file_tags.CONFIG, file_tags_path=tmp_path / "file-tags.json"))
    monkeypatch.setattr(program_pulse, "_OVERRIDES_PATH", tmp_path / "no-overrides.json")


@pytest.fixture
def run_env(analyzed, monkeypatch):
    """synthesize.run() with every external dependency stubbed; returns captured calls."""
    calls = []
    monkeypatch.setattr(syn, "CONFIG", dataclasses.replace(
        syn.CONFIG, analyzed_path=analyzed,
        call_transcripts_path=analyzed / "_none", docs_path=analyzed / "_none",
        context_brief_path=analyzed / "_none.md"))
    monkeypatch.setattr(syn.brief_state, "expire_stale", lambda: [])
    monkeypatch.setattr(syn.brief_state, "resurface_deferred", lambda: [])
    monkeypatch.setattr(syn, "_load_synthesis_prompts",
                        lambda: {"D1": "daily prompt", "D2": "weekly prompt", "D3": "career prompt"})
    monkeypatch.setattr(syn.prompts_mod, "load_rolodex", lambda: "")
    monkeypatch.setattr(syn.prompts_mod, "load_program_reference", lambda: "")
    monkeypatch.setattr(syn.manifest_mod, "record_synthesis", lambda *a, **k: {})
    monkeypatch.setattr(syn.claude_cli, "_usage_from_json", lambda d: syn.manifest_mod.Usage(0, 0, 0, 0))

    def fake_run(prompt, model, system):
        calls.append(SimpleNamespace(prompt=prompt, system=system))
        return {"result": "x" * 2000}

    monkeypatch.setattr(syn.claude_cli, "run_claude_p", fake_run)
    return calls


# ---- weekly selection: overlap with the week window -----------------------


def test_weekly_includes_range_that_starts_in_week_and_ends_after_it(analyzed):
    r = _range(analyzed, "Canvas", "2026-11-28", "2026-12-03")
    assert syn._files_for_mode("weekly", analyzed, target_date=SUN) == [r]


def test_weekly_includes_range_spanning_the_whole_week(analyzed):
    r = _range(analyzed, "Canvas", "2026-11-20", "2026-12-02")
    assert syn._files_for_mode("weekly", analyzed, target_date=SUN) == [r]


def test_weekly_finds_range_archived_under_a_later_month(analyzed):
    r = _range(analyzed / "_Archive" / "2026-12", "Canvas", "2026-11-28", "2026-12-03")
    assert syn._files_for_mode("weekly", analyzed, target_date=SUN) == [r]


def test_weekly_excludes_ranges_outside_the_week_boundaries(analyzed):
    _range(analyzed, "Before", "2026-11-19", "2026-11-22")  # ends the Sunday before
    _range(analyzed, "After", "2026-11-30", "2026-12-03", stamp="2026-12-04T09-00-01")  # starts next Monday
    edge = _range(analyzed, "Edge", "2026-11-19", "2026-11-23", stamp="2026-12-04T09-00-02")  # ends on Monday
    assert syn._files_for_mode("weekly", analyzed, target_date=SUN) == [edge]


def test_weekly_window_end_is_the_anchor_for_a_mid_week_run(analyzed):
    _range(analyzed, "Future", "2026-11-26", "2026-11-27")  # starts after the Wed anchor
    straddle = _range(analyzed, "Straddle", "2026-11-25", "2026-12-01", stamp="2026-12-04T09-00-01")
    assert syn._files_for_mode("weekly", analyzed, target_date=WED) == [straddle]


def test_weekly_last_uses_overlap_too(analyzed):
    r = _range(analyzed, "Canvas", "2026-11-28", "2026-12-03")
    assert syn._files_for_mode("weekly", analyzed, week="last", target_date=date(2026, 12, 2)) == [r]


def test_weekly_lookahead_months_do_not_pull_in_misfiled_single_day_files(analyzed):
    # A single-day Nov file archived under 2026-12 was never seen by the Nov weekly;
    # the look-ahead scan exists for ranges only and must not change that.
    _single(analyzed / "_Archive" / "2026-12", "Misfiled", "2026-11-24")
    in_month = _single(analyzed / "_Archive" / "2026-11", "Filed", "2026-11-25", stamp="2026-12-04T08-00-01")
    assert syn._files_for_mode("weekly", analyzed, target_date=SUN) == [in_month]


def test_weekly_archive_scan_does_not_reach_beyond_week_end_plus_31_days(analyzed):
    _range(analyzed / "_Archive" / "2027-01", "Far", "2026-11-28", "2026-12-03")
    assert syn._files_for_mode("weekly", analyzed, target_date=SUN) == []


# ---- back-compat: files without period_* select exactly as before ---------


def test_files_without_period_select_by_meeting_date_only(analyzed):
    mon = _single(analyzed, "Mon", "2026-11-23")
    sun = _single(analyzed, "Sun", "2026-11-29", stamp="2026-12-04T08-00-01")
    _single(analyzed, "PrevSun", "2026-11-22", stamp="2026-12-04T08-00-02")
    _single(analyzed, "NextMon", "2026-11-30", stamp="2026-12-04T08-00-03")
    plain = _mk(analyzed, _name("2026-12-04T08-00-04", "NoFm", "2026-11-24"))
    assert _names(syn._files_for_mode("weekly", analyzed, target_date=SUN)) == _names([mon, sun, plain])


@pytest.mark.parametrize("fm", [
    "---\nmeeting_date: 2026-11-24\nperiod_start: 2026-11-20\n---\n",           # end missing
    "---\nmeeting_date: 2026-11-24\nperiod_end: 2026-12-03\n---\n",             # start missing
    "---\nmeeting_date: 2026-11-24\nperiod_start: 2026-12-03\nperiod_end: 2026-11-20\n---\n",  # inverted
    "---\nmeeting_date: 2026-11-24\nperiod_start: nope\nperiod_end: 2026-12-03\n---\n",  # garbage
])
def test_incomplete_or_invalid_period_falls_back_to_the_meeting_date(analyzed, fm):
    f = _mk(analyzed, _name("2026-12-04T08-00-00", "Odd", "2026-11-24"), fm + "body")
    assert syn._period(f) == (date(2026, 11, 24), date(2026, 11, 24))
    assert syn._files_for_mode("weekly", analyzed, target_date=SUN) == [f]
    assert syn._files_for_mode("weekly", analyzed, target_date=date(2026, 12, 6)) == []


def test_period_of_undated_file_is_none(analyzed):
    assert syn._period(_mk(analyzed, "undated [ANALYZED].txt")) is None


# ---- daily / catch-up stay keyed on meeting_date (= period_end) -----------


def test_range_lands_in_its_end_day_daily_only(analyzed):
    r = _range(analyzed, "Canvas", "2026-11-28", "2026-12-03")
    assert syn._files_for_mode("daily", analyzed, target_date=date(2026, 12, 3)) == [r]
    for day in (28, 29, 30):
        assert syn._files_for_mode("daily", analyzed, target_date=date(2026, 11, day)) == []
    for day in (1, 2):
        assert syn._files_for_mode("daily", analyzed, target_date=date(2026, 12, day)) == []


def test_catch_up_buckets_a_range_on_its_end_day(analyzed, monkeypatch):
    monkeypatch.setattr(syn, "CONFIG", dataclasses.replace(syn.CONFIG, analyzed_path=analyzed))
    days = []
    monkeypatch.setattr(syn, "run", lambda mode, **kw: days.append(kw["target_date"]) or 0)
    _range(analyzed, "Canvas", "2026-11-28", "2026-12-03")
    assert syn.run_catch_up() == 0
    assert days == [date(2026, 12, 3)]


# ---- archiving -------------------------------------------------------------


def test_weekly_bundles_but_does_not_archive_a_range_ending_after_the_window(analyzed, run_env):
    plain = _single(analyzed, "Plain", "2026-11-24", "PLAIN-BODY")
    r = _range(analyzed, "Canvas", "2026-11-28", "2026-12-03", "CANVAS-BODY")
    assert syn.run("weekly", target_date=SUN) == 0
    assert "PLAIN-BODY" in run_env[0].prompt and "CANVAS-BODY" in run_env[0].prompt
    assert (analyzed / "_Archive" / "2026-11" / plain.name).exists()
    assert r.exists() and r.parent == analyzed
    assert not (analyzed / "_Archive" / "2026-12").exists()


def test_weekly_selection_and_archive_guard_share_one_anchor_date(analyzed, run_env, monkeypatch):
    # A run crossing midnight Sun->Mon must not select against one week and guard
    # the archive against the next: the second today() would put window_end past
    # 12-03 and archive a range the selection treated as still open.
    class _CrossingMidnight(date):
        calls = 0

        @classmethod
        def today(cls):
            cls.calls += 1
            return date(2026, 11, 29) if cls.calls == 1 else date(2026, 12, 7)

    monkeypatch.setattr(syn, "date", _CrossingMidnight)
    r = _range(analyzed, "Canvas", "2026-11-28", "2026-12-03")
    assert syn.run("weekly") == 0
    assert r.exists() and r.parent == analyzed


def test_weekly_does_not_announce_keeping_an_already_archived_range(analyzed, run_env, capsys):
    in_root = _range(analyzed, "Root canvas", "2026-11-28", "2026-12-03", stamp="2026-12-04T09-00-00")
    archived = _range(analyzed / "_Archive" / "2026-12", "Archived canvas", "2026-11-27", "2026-12-02",
                      stamp="2026-12-04T09-00-01")
    assert syn.run("weekly", target_date=SUN) == 0
    out = capsys.readouterr().out
    assert out.count("kept in place") == 1
    assert f"→ {in_root.name}" in out
    assert f"→ {archived.name}" not in out
    assert archived.exists()


def test_back_dated_mid_week_weekly_keeps_range_ending_after_anchor(analyzed, run_env):
    r = _range(analyzed, "Canvas", "2026-11-24", "2026-11-26")
    assert syn.run("weekly", target_date=WED) == 0
    assert r.exists() and r.parent == analyzed


def test_weekly_archives_a_range_that_ends_inside_the_window(analyzed, run_env):
    r = _range(analyzed, "Canvas", "2026-11-23", "2026-11-25")
    assert syn.run("weekly", target_date=SUN) == 0
    assert (analyzed / "_Archive" / "2026-11" / r.name).exists()


def test_range_archived_by_daily_under_end_month_is_still_seen_by_overlapping_weeklies(analyzed, run_env):
    r = _range(analyzed, "Canvas", "2026-11-28", "2026-12-03")
    assert syn.run("weekly", target_date=SUN) == 0
    assert r.parent == analyzed
    assert syn.run("daily", target_date=date(2026, 12, 3)) == 0
    archived = analyzed / "_Archive" / "2026-12" / r.name
    assert archived.exists() and not r.exists()
    assert syn._files_for_mode("weekly", analyzed, target_date=SUN) == [archived]
    assert syn._files_for_mode("weekly", analyzed, target_date=date(2026, 12, 6)) == [archived]


def test_archive_folder_for_a_range_is_its_end_month(analyzed):
    r = _range(analyzed, "Canvas", "2026-11-28", "2026-12-03")
    syn._archive([r], analyzed)
    assert (analyzed / "_Archive" / "2026-12" / r.name).exists()


# ---- bundle marker + range rule -------------------------------------------


def test_file_block_marks_a_range_summary(analyzed):
    r = _range(analyzed, "Canvas", "2026-12-01", "2026-12-05")
    block = syn._file_block(r)
    assert block.startswith(f"=== ANALYSIS FILE: {r.name} ===\n[RANGE SUMMARY — covers Dec 1–5]\n")


@pytest.mark.parametrize("make", [
    lambda d: _single(d, "Plain", "2026-12-05"),
    lambda d: _range(d, "OneDay", "2026-12-05", "2026-12-05"),
    lambda d: _mk(d, _name("2026-12-04T08-00-00", "NoFm", "2026-12-05"), "raw body"),
])
def test_file_block_unchanged_without_a_multi_day_range(analyzed, make):
    f = make(analyzed)
    assert syn._file_block(f) == f"=== ANALYSIS FILE: {f.name} ===\n\n{f.read_text(encoding='utf-8')}"


def test_file_block_keeps_practice_marker_alongside_range_marker(analyzed):
    r = _range(analyzed, "Tayo sync", "2026-12-01", "2026-12-05")
    block = syn._file_block(r)
    assert "[RANGE SUMMARY — covers Dec 1–5]" in block and syn._PRACTICE_MARKER in block


def _expected_system(prompt_body: str) -> str:
    return (
        "You are analyzing filed meeting analyses for an enterprise program. Use the Program "
        "Context Brief below for background on the program and its people."
        f"\n\n=== SYNTHESIS INSTRUCTIONS ===\n{prompt_body}\n\n{syn._PRACTICE_RULE}"
    )


def test_system_prompt_is_byte_identical_without_ranges(analyzed, run_env):
    f = _single(analyzed, "Plain", "2026-12-03", "PLAIN-BODY")
    assert syn.run("daily", target_date=date(2026, 12, 3)) == 0
    assert run_env[0].system == _expected_system("daily prompt")
    assert run_env[0].prompt.endswith(f"=== ANALYSIS FILE: {f.name} ===\n\n{_fm('2026-12-03')}PLAIN-BODY")
    assert "RANGE" not in run_env[0].prompt


def test_range_rule_is_appended_when_a_bundled_file_has_a_range(analyzed, run_env):
    _single(analyzed, "Plain", "2026-12-03")
    _range(analyzed, "Canvas", "2026-11-28", "2026-12-03")
    assert syn.run("daily", target_date=date(2026, 12, 3)) == 0
    assert run_env[0].system == _expected_system("daily prompt") + "\n\n" + syn._RANGE_RULE
    assert "[RANGE SUMMARY — covers Nov 28–Dec 3]" in run_env[0].prompt


def test_digest_system_gets_range_rule_only_with_ranges(analyzed, run_env, monkeypatch):
    monkeypatch.setattr(syn, "_SINGLE_PASS_BUDGET_CHARS", 10)
    _single(analyzed, "Plain", "2026-12-03")
    assert syn.run("daily", target_date=date(2026, 12, 3)) == 0
    assert syn._RANGE_RULE not in run_env[0].system
    run_env.clear()
    _range(analyzed, "Canvas", "2026-11-28", "2026-12-04")
    assert syn.run("daily", target_date=date(2026, 12, 4)) == 0
    assert run_env[0].system.endswith(syn._RANGE_RULE)


# ---- scope filtering still applies to range files --------------------------


def test_scope_filter_applies_to_range_files(analyzed):
    keep = _range(analyzed, "Sie", "2026-11-28", "2026-12-03", extra="scope: siemens\n")
    internal = _range(analyzed, "Int", "2026-11-28", "2026-12-03", stamp="2026-12-04T09-00-01",
                      extra="scope: internal\n")
    _range(analyzed, "Per", "2026-11-28", "2026-12-03", stamp="2026-12-04T09-00-02", extra="scope: personal\n")
    got = syn._files_for_mode("weekly", analyzed, target_date=SUN, scopes=syn._MODE_SCOPES["weekly"])
    assert got == [keep]
    unfiltered = syn._files_for_mode("weekly", analyzed, target_date=SUN)
    assert _names(unfiltered) == _names([keep, internal])


# ---- gap advisory ----------------------------------------------------------

# Tue 2026-12-08, last pulse Tue 12-01 -> gap 7 days; workdays 12-01..12-04, 12-07, 12-08.
GAP_ANCHOR = date(2026, 12, 8)


def _canvas(directory: Path, start: str, end: str, stamp: str = "2026-12-08T09-00-00") -> Path:
    name = (f"{stamp} - {end} Slack Canvas (covers {start} to {end}) - {end} [ANALYZED].md"
            if start != end else f"{stamp} - {end} Slack Canvas - {end} [ANALYZED].md")
    return _mk(directory, name, _fm(end, start, end, "filename") + "canvas")


def _advisory(capsys, gap_days=7, **kw) -> str:
    syn._print_gap_advisory(gap_days, GAP_ANCHOR, None, **kw)
    return capsys.readouterr().out


@pytest.mark.parametrize("gap_days,gap_start", [(7, "2026-12-01"), (14, "2026-11-24")])
def test_gap_advisory_unchanged_without_slack_coverage(analyzed, capsys, gap_days, gap_start):
    before = _advisory(capsys, gap_days)
    _range(analyzed, "Not slack", "2026-12-01", "2026-12-05")  # a range, but not a Slack summary
    _canvas(analyzed / "_Archive" / "2026-11", "2026-11-02", "2026-11-06")  # Slack, outside the gap
    _canvas(analyzed, "2026-12-05", "2026-12-06", stamp="2026-12-08T09-00-01")  # Slack, weekend only
    assert _advisory(capsys, gap_days, analyzed_path=analyzed) == before
    assert f"{gap_start} through 2026-12-08" in before


def test_gap_advisory_omits_slack_request_when_every_workday_is_covered(analyzed, capsys):
    _canvas(analyzed / "_Archive" / "2026-12", "2026-12-01", "2026-12-05")
    _canvas(analyzed, "2026-12-07", "2026-12-07", stamp="2026-12-08T09-00-01")
    _canvas(analyzed, "2026-12-08", "2026-12-08", stamp="2026-12-08T09-00-02")
    out = _advisory(capsys, analyzed_path=analyzed)
    assert "ADVISORY" in out and "--mode catch-up --since 2026-12-02" in out
    assert "Slack" not in out and "request a summary" not in out


def test_hard_gap_advisory_renumbers_after_omitting_slack_step(analyzed, capsys):
    # gap 14 from 12-08 starts 11-24; one canvas covers every workday of it.
    _canvas(analyzed, "2026-11-24", "2026-12-08")
    out = _advisory(capsys, 14, analyzed_path=analyzed)
    assert "significant gap" in out
    assert "Slack" not in out
    assert "  3. Then re-run this synthesis." in out


def test_hard_gap_advisory_narrows_its_slack_step(analyzed, capsys):
    _canvas(analyzed, "2026-11-24", "2026-12-04")
    out = _advisory(capsys, 14, analyzed_path=analyzed)
    assert "  3. Request a Slack summary for 2026-12-07 through 2026-12-08 to capture" in out
    assert "  4. Then re-run this synthesis." in out


def test_gap_advisory_narrows_to_the_uncovered_span(analyzed, capsys):
    _canvas(analyzed / "_Archive" / "2026-12", "2026-12-01", "2026-12-04")
    out = _advisory(capsys, analyzed_path=analyzed)
    assert "request a summary for 2026-12-07 through 2026-12-08" in out
    assert "2026-12-01 through" not in out


def test_gap_advisory_narrows_from_both_ends(analyzed, capsys):
    _canvas(analyzed, "2026-12-01", "2026-12-02")
    _canvas(analyzed, "2026-12-07", "2026-12-08", stamp="2026-12-08T09-00-01")
    out = _advisory(capsys, analyzed_path=analyzed)
    assert "request a summary for 2026-12-03 through 2026-12-04" in out


def test_gap_advisory_does_not_request_slack_for_the_prior_pulse_day(analyzed, capsys):
    # Last pulse 12-01: that day already has a pulse. Slack covering 12-02..today
    # leaves nothing to request.
    _canvas(analyzed, "2026-12-02", "2026-12-08")
    out = _advisory(capsys, analyzed_path=analyzed)
    assert "ADVISORY" in out
    assert "Slack" not in out and "request a summary" not in out


def test_gap_advisory_narrowing_starts_after_the_prior_pulse_day(analyzed, capsys):
    _canvas(analyzed, "2026-12-02", "2026-12-04")
    out = _advisory(capsys, analyzed_path=analyzed)
    assert "request a summary for 2026-12-07 through 2026-12-08" in out
    assert "2026-12-01" not in out.split("request a summary")[1]


def test_gap_advisory_ignores_non_analyzed_slack_files(analyzed, capsys):
    before = _advisory(capsys)
    _mk(analyzed, "2026-12-08T09-00-00 - Slack Canvas - 2026-12-05 [SHAREABLE].md",
        _fm("2026-12-05", "2026-12-01", "2026-12-08") + "x")
    assert _advisory(capsys, analyzed_path=analyzed) == before


def test_run_passes_analyzed_path_to_gap_advisory(analyzed, run_env, capsys):
    _mk(analyzed, "2026-12-01T18-00-00 - Daily Pulse - 2026-12-01 [DAILY PULSE].md")
    _canvas(analyzed / "_Archive" / "2026-12", "2026-12-01", "2026-12-07")
    _single(analyzed, "Today", "2026-12-08")
    assert syn.run("daily", target_date=GAP_ANCHOR) == 0
    out = capsys.readouterr().out
    assert "ADVISORY: Last daily pulse was 7 days ago (2026-12-01)" in out
    assert "request a summary for 2026-12-08 through 2026-12-08" in out


# ---- header-read limit ----------------------------------------------------


def test_head_meta_honours_the_shared_period_header_limit(analyzed, monkeypatch):
    f = _range(analyzed, "Canvas", "2026-11-28", "2026-12-03")
    assert syn._head_meta(f).get("period_start") is not None
    monkeypatch.setattr(syn.period, "_HEAD_BYTES", 20)
    assert syn._head_meta(f) == {}


def test_period_in_unclosed_oversized_frontmatter_falls_back_and_logs(analyzed, caplog):
    pad = "".join(f"filler_{i}: {'x' * 40}\n" for i in range(60))  # pushes the closing --- past the head
    f = _mk(analyzed, _name("2026-12-04T09-00-00", "Long", "2026-12-03"),
            "---\nmeeting_date: 2026-12-03\nperiod_start: 2026-11-28\nperiod_end: 2026-12-03\n"
            + pad + "---\nbody")
    with caplog.at_level(logging.DEBUG, logger=syn.__name__):
        assert syn._period(f) == (date(2026, 12, 3), date(2026, 12, 3))
    assert any("period_" in r.getMessage() and f.name in r.getMessage() for r in caplog.records)


def test_no_header_log_when_frontmatter_closes_in_the_head(analyzed, caplog):
    f = _range(analyzed, "Canvas", "2026-11-28", "2026-12-03")
    with caplog.at_level(logging.DEBUG, logger=syn.__name__):
        assert syn._period(f) == (date(2026, 11, 28), date(2026, 12, 3))
    assert not caplog.records


# ---- corpus snapshot records period_* ------------------------------------

_spec = importlib.util.spec_from_file_location(
    "corpus_snapshot", Path(__file__).resolve().parent.parent / "bin" / "corpus_snapshot.py"
)
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)


@pytest.fixture
def snap_env(analyzed, tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(cs, "CONFIG", SimpleNamespace(analyzed_path=analyzed))
    _single(analyzed, "Plain", "2026-12-03")
    _range(analyzed, "Canvas", "2026-11-28", "2026-12-03")
    return analyzed


def test_snapshot_records_period_fields(snap_env):
    records = cs.build_snapshot(snap_env)
    plain = next(r for k, r in records.items() if "Plain" in k)
    canvas = next(r for k, r in records.items() if "Canvas" in k)
    assert (plain["period_start"], plain["period_end"], plain["period_source"]) == (None, None, None)
    assert (canvas["period_start"], canvas["period_end"], canvas["period_source"]) == (
        "2026-11-28", "2026-12-03", "filename")


def _strip_period(cache: Path, label: str) -> None:
    path = cache / f"corpus-snapshot-{label}.json"
    doc = json.loads(path.read_text())
    for rec in doc["files"].values():
        for k in ("period_start", "period_end", "period_source"):
            rec.pop(k, None)
    path.write_text(json.dumps(doc))


def test_diff_against_pre_period_snapshot_treats_missing_as_none(snap_env, tmp_path, capsys):
    cs.main(["--label", "old"])
    _strip_period(tmp_path / "cache", "old")
    capsys.readouterr()
    assert cs.main(["--diff", "old"]) == 0
    out = capsys.readouterr().out
    # The plain file (None) is no change; the canvas really gained a period -> visible.
    assert "period_start: None -> '2026-11-28'" in out
    assert "Plain" not in out
    assert "field added" not in out
    assert out.strip().splitlines()[-1] == "1 changed / 0 added / 0 removed"
