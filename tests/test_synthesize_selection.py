"""Pinned-behavior tests for file selection / archiving in analyzer/synthesize.py."""
import dataclasses
from datetime import date, datetime
from pathlib import Path

import pytest

from analyzer import synthesize as syn

# 2026-06-10 is a Wednesday; ISO week = Mon 06-08 .. Sun 06-14.
WED = date(2026, 6, 10)


def _mk(directory: Path, name: str, body: str = "body") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    p = directory / name
    p.write_text(body, encoding="utf-8")
    return p


def _analyzed(stamp: str, title: str, meeting: str, ext: str = ".txt") -> str:
    return f"{stamp} - {title} - {meeting} [ANALYZED]{ext}"


@pytest.fixture
def analyzed(tmp_path):
    root = tmp_path / "Analyzed"
    root.mkdir()
    return root


def _names(files):
    return sorted(f.name for f in files)


# ---- _meeting_date precedence --------------------------------------------


def test_frontmatter_beats_trailing_filename_token(analyzed):
    p = _mk(analyzed, _analyzed("2026-07-01T09-00-00", "Sync", "2026-06-01"),
            "---\nmeeting_date: 2026-06-10\n---\nbody")
    assert syn._meeting_date(p) == date(2026, 6, 10)


def test_trailing_token_beats_leading_run_stamp(analyzed):
    p = _mk(analyzed, _analyzed("2026-07-01T09-00-00", "Sync", "2026-06-03"))
    assert syn._meeting_date(p) == date(2026, 6, 3)


def test_trailing_token_beats_earlier_date_in_title(analyzed):
    p = _mk(analyzed, _analyzed("2026-07-01T09-00-00", "Recap of 2026-01-01 kickoff", "2026-06-03"))
    assert syn._meeting_date(p) == date(2026, 6, 3)


def test_first_date_token_is_last_resort_and_is_the_run_stamp(analyzed):
    # No `DATE [TAG]` trailer: the first token is picked, which is the leading
    # run-stamp. Pinned as-is; the "never the run-stamp" rule only holds when
    # a trailing token exists.
    p = _mk(analyzed, "2026-07-01T09-00-00 - Sync 2026-03-03.txt")
    assert syn._meeting_date(p) == date(2026, 7, 1)


def test_no_date_anywhere_is_none(analyzed):
    assert syn._meeting_date(_mk(analyzed, "undated [ANALYZED].txt")) is None


def test_invalid_frontmatter_date_falls_through_to_filename(analyzed):
    p = _mk(analyzed, _analyzed("2026-07-01T09-00-00", "Sync", "2026-06-03"),
            "---\nmeeting_date: 2026-13-45\n---\n")
    assert syn._meeting_date(p) == date(2026, 6, 3)


def test_frontmatter_beyond_first_2048_chars_is_ignored(analyzed):
    p = _mk(analyzed, _analyzed("2026-07-01T09-00-00", "Sync", "2026-06-03"),
            "x" * 3000 + "\nmeeting_date: 2026-06-10\n")
    assert syn._meeting_date(p) == date(2026, 6, 3)


def test_filed_timestamp_reads_only_the_leading_run_stamp():
    assert syn._filed_timestamp("2026-06-10T08-00-00 - x") == datetime(2026, 6, 10, 8, 0, 0)
    assert syn._filed_timestamp("x - 2026-06-10T08-00-00") is None
    assert syn._filed_timestamp("2026-06-10 - x") is None


# ---- _files_for_mode ------------------------------------------------------


def test_daily_selects_only_the_anchor_meeting_date_not_run_stamp(analyzed):
    hit = _mk(analyzed, _analyzed("2026-06-30T09-00-00", "Late download", "2026-06-10"))
    _mk(analyzed, _analyzed("2026-06-10T09-00-00", "Wrong day", "2026-06-09"))
    assert syn._files_for_mode("daily", analyzed, target_date=WED) == [hit]


def test_daily_uses_frontmatter_over_filename_date(analyzed):
    hit = _mk(analyzed, _analyzed("2026-06-30T09-00-00", "A", "2026-06-01"),
              "---\nmeeting_date: 2026-06-10\n---\n")
    assert syn._files_for_mode("daily", analyzed, target_date=WED) == [hit]


@pytest.mark.parametrize("tag", [
    "[SHAREABLE]", "[DAILY PULSE]", "[WEEKLY SUMMARY]", "[SLACK DELTA]",
    "[CAREER TRAJECTORY]", "[PROGRAM REFERENCE]",
])
def test_non_analyzed_tags_are_never_selected(analyzed, tag):
    # Skipping is implicit: only names containing "[ANALYZED]" qualify.
    hit = _mk(analyzed, _analyzed("2026-06-10T09-00-00", "Real", "2026-06-10"))
    _mk(analyzed, f"2026-06-10T09-00-00 - Other - 2026-06-10 {tag}.md")
    assert syn._files_for_mode("daily", analyzed, target_date=WED) == [hit]
    assert syn._files_for_mode("career", analyzed) == [hit]


def test_subdirectories_other_than_archive_are_not_scanned(analyzed):
    hit = _mk(analyzed, _analyzed("2026-06-10T09-00-00", "Real", "2026-06-10"))
    _mk(analyzed / "Other", _analyzed("2026-06-10T09-00-00", "Hidden", "2026-06-10"))
    assert syn._files_for_mode("daily", analyzed, target_date=WED) == [hit]


def test_daily_also_scans_the_archive_month_of_the_anchor(analyzed):
    root_hit = _mk(analyzed, _analyzed("2026-06-10T09-00-00", "Root", "2026-06-10"))
    arch_hit = _mk(analyzed / "_Archive" / "2026-06", _analyzed("2026-06-10T10-00-00", "Arch", "2026-06-10"))
    _mk(analyzed / "_Archive" / "2026-05", _analyzed("2026-05-10T10-00-00", "OtherMonth", "2026-06-10"))
    assert _names(syn._files_for_mode("daily", analyzed, target_date=WED)) == _names([root_hit, arch_hit])


def test_root_only_skips_archive(analyzed):
    root_hit = _mk(analyzed, _analyzed("2026-06-10T09-00-00", "Root", "2026-06-10"))
    _mk(analyzed / "_Archive" / "2026-06", _analyzed("2026-06-10T10-00-00", "Arch", "2026-06-10"))
    assert syn._files_for_mode("daily", analyzed, target_date=WED, root_only=True) == [root_hit]
    assert syn._files_for_mode("career", analyzed, root_only=True) == [root_hit]


def test_weekly_window_is_monday_through_anchor(analyzed):
    mon = _mk(analyzed, _analyzed("2026-06-30T09-00-00", "Mon", "2026-06-08"))
    wed = _mk(analyzed, _analyzed("2026-06-30T09-00-01", "Wed", "2026-06-10"))
    _mk(analyzed, _analyzed("2026-06-30T09-00-02", "PrevSun", "2026-06-07"))
    _mk(analyzed, _analyzed("2026-06-30T09-00-03", "Thu", "2026-06-11"))
    assert _names(syn._files_for_mode("weekly", analyzed, target_date=WED)) == _names([mon, wed])


def test_weekly_last_shifts_to_prior_full_week(analyzed):
    prior_mon = _mk(analyzed, _analyzed("2026-06-30T09-00-00", "PM", "2026-06-01"))
    prior_sun = _mk(analyzed, _analyzed("2026-06-30T09-00-01", "PS", "2026-06-07"))
    _mk(analyzed, _analyzed("2026-06-30T09-00-02", "Cur", "2026-06-08"))
    got = syn._files_for_mode("weekly", analyzed, week="last", target_date=WED)
    assert _names(got) == _names([prior_mon, prior_sun])


def test_career_returns_everything_including_all_archive_months_and_undated(analyzed):
    a = _mk(analyzed, _analyzed("2026-06-10T09-00-00", "A", "2026-06-10"))
    b = _mk(analyzed / "_Archive" / "2026-01", _analyzed("2026-01-10T09-00-00", "B", "2026-01-10"))
    c = _mk(analyzed / "_Archive" / "2025-12", "undated [ANALYZED].txt")
    assert _names(syn._files_for_mode("career", analyzed)) == _names([a, b, c])


def test_archive_dir_missing_is_fine_for_career(analyzed):
    a = _mk(analyzed, _analyzed("2026-06-10T09-00-00", "A", "2026-06-10"))
    assert syn._files_for_mode("career", analyzed) == [a]


# ---- career incremental vs --full (lives in run(), driven with stubs) -----


@pytest.fixture
def career_env(analyzed, monkeypatch):
    """Run synthesize.run('career') with every external dependency stubbed."""
    prompts = {"D3": "career prompt"}
    calls = []
    monkeypatch.setattr(syn, "CONFIG", dataclasses.replace(
        syn.CONFIG, analyzed_path=analyzed,
        call_transcripts_path=analyzed / "_none", docs_path=analyzed / "_none",
        context_brief_path=analyzed / "_none.md"))
    monkeypatch.setattr(syn.brief_state, "expire_stale", lambda: [])
    monkeypatch.setattr(syn.brief_state, "resurface_deferred", lambda: [])
    monkeypatch.setattr(syn, "_load_synthesis_prompts", lambda: prompts)
    monkeypatch.setattr(syn.prompts_mod, "load_rolodex", lambda: "")
    monkeypatch.setattr(syn.prompts_mod, "load_program_reference", lambda: "")
    monkeypatch.setattr(syn.manifest_mod, "record_synthesis", lambda *a, **k: {})
    monkeypatch.setattr(syn.claude_cli, "_usage_from_json", lambda d: syn.manifest_mod.Usage(0, 0, 0, 0))

    def fake_run(prompt, model, system):
        calls.append(prompt)
        return {"result": "x" * 2000}

    monkeypatch.setattr(syn.claude_cli, "run_claude_p", fake_run)
    return calls


def _seed_career(analyzed):
    _mk(analyzed, "2026-06-01T08-00-00 - Career Trajectory - 2026-06-01 [CAREER TRAJECTORY].md")
    _mk(analyzed, _analyzed("2026-05-20T08-00-00", "Old", "2026-05-20"), "OLD-BODY")
    # back-dated meeting, but filed AFTER the prior review -> still caught
    _mk(analyzed, _analyzed("2026-06-05T08-00-00", "Backdated", "2026-01-15"), "NEW-BODY")


def test_career_incremental_feeds_only_files_filed_after_prior_trajectory(analyzed, career_env):
    _seed_career(analyzed)
    assert syn.run("career") == 0
    prompt = career_env[0]
    assert "NEW-BODY" in prompt and "OLD-BODY" not in prompt


def test_career_full_rereads_everything(analyzed, career_env):
    _seed_career(analyzed)
    assert syn.run("career", full=True) == 0
    prompt = career_env[0]
    assert "NEW-BODY" in prompt and "OLD-BODY" in prompt


def test_career_incremental_with_nothing_new_skips_the_model_call(analyzed, career_env):
    _mk(analyzed, "2026-06-09T08-00-00 - Career Trajectory - 2026-06-09 [CAREER TRAJECTORY].md")
    _mk(analyzed, _analyzed("2026-05-20T08-00-00", "Old", "2026-05-20"))
    assert syn.run("career") == 0
    assert career_env == []


def test_career_without_prior_trajectory_bootstraps_with_all_files(analyzed, career_env):
    _mk(analyzed, _analyzed("2026-05-20T08-00-00", "Old", "2026-05-20"), "OLD-BODY")
    _mk(analyzed, _analyzed("2026-06-05T08-00-00", "New", "2026-06-05"), "NEW-BODY")
    assert syn.run("career") == 0
    assert "OLD-BODY" in career_env[0] and "NEW-BODY" in career_env[0]


def test_career_never_archives_inputs(analyzed, career_env):
    _seed_career(analyzed)
    syn.run("career", full=True)
    assert not (analyzed / "_Archive").exists()


# ---- _archive -------------------------------------------------------------


def test_archive_moves_into_month_folder_keyed_on_meeting_date(analyzed):
    # Filed in July, meeting in June -> June folder.
    f = _mk(analyzed, _analyzed("2026-07-01T09-00-00", "Late", "2026-06-10"))
    syn._archive([f], analyzed)
    assert not f.exists()
    assert (analyzed / "_Archive" / "2026-06" / f.name).read_text() == "body"


def test_archive_uses_frontmatter_date_for_folder(analyzed):
    f = _mk(analyzed, _analyzed("2026-07-01T09-00-00", "Late", "2026-07-01"),
            "---\nmeeting_date: 2026-05-31\n---\n")
    syn._archive([f], analyzed)
    assert (analyzed / "_Archive" / "2026-05" / f.name).exists()


def test_archive_undated_file_goes_to_unknown(analyzed):
    f = _mk(analyzed, "undated [ANALYZED].txt")
    syn._archive([f], analyzed)
    assert (analyzed / "_Archive" / "unknown" / f.name).exists()


def test_archive_refuses_to_overwrite_existing_target(analyzed):
    name = _analyzed("2026-07-01T09-00-00", "Dup", "2026-06-10")
    src = _mk(analyzed, name, "new")
    existing = _mk(analyzed / "_Archive" / "2026-06", name, "old")
    with pytest.raises(FileExistsError, match="refusing to archive"):
        syn._archive([src], analyzed)
    assert src.read_text() == "new"
    assert existing.read_text() == "old"


def test_archive_skips_files_already_in_archive(analyzed):
    already = _mk(analyzed / "_Archive" / "2026-06", _analyzed("2026-06-10T09-00-00", "A", "2026-06-10"))
    syn._archive([already], analyzed)
    assert already.exists()
    assert [p.name for p in (analyzed / "_Archive").iterdir()] == ["2026-06"]
