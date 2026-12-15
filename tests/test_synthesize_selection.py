"""Pinned-behavior tests for file selection / archiving in analyzer/synthesize.py."""
import dataclasses
from datetime import date, datetime
from pathlib import Path

import pytest

from analyzer import file_tags, program_pulse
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


@pytest.fixture(autouse=True)
def _isolate_scope_inputs(tmp_path, monkeypatch):
    """Scope resolution reads the sidecar and the program-pulse overrides; never touch the real ones."""
    monkeypatch.setattr(file_tags, "CONFIG", dataclasses.replace(
        file_tags.CONFIG, file_tags_path=tmp_path / "file-tags.json"))
    monkeypatch.setattr(program_pulse, "_OVERRIDES_PATH", tmp_path / "no-overrides.json")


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


def test_first_date_token_last_resort_skips_the_leading_run_stamp(analyzed):
    # No `DATE [TAG]` trailer: the first token AFTER the run-stamp is used.
    p = _mk(analyzed, "2026-07-01T09-00-00 - Sync 2026-03-03.txt")
    assert syn._meeting_date(p) == date(2026, 3, 3)


def test_run_stamp_alone_is_not_a_meeting_date(analyzed):
    assert syn._meeting_date(_mk(analyzed, "2026-07-01T09-00-00 - Sync.txt")) is None


def test_first_date_token_last_resort_without_run_stamp_is_unchanged(analyzed):
    p = _mk(analyzed, "Sync 2026-03-03 and 2026-04-04.txt")
    assert syn._meeting_date(p) == date(2026, 3, 3)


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


# ---- scope filtering -------------------------------------------------------


def _scoped(analyzed, title, scope, meeting="2026-06-10", stamp="2026-06-10T09-00-00", extra=""):
    fm = f"---\nscope: {scope}\n{extra}---\nbody" if scope else "body"
    return _mk(analyzed, _analyzed(stamp, title, meeting), fm)


def test_scopes_filter_daily_keeps_only_siemens(analyzed):
    sie = _scoped(analyzed, "Sie", "siemens")
    _scoped(analyzed, "Int", "internal", stamp="2026-06-10T09-00-01")
    _scoped(analyzed, "Oth", "other-client", stamp="2026-06-10T09-00-02")
    got = syn._files_for_mode("daily", analyzed, target_date=WED, scopes=frozenset({"siemens"}))
    assert got == [sie]


def test_scopes_filter_weekly_keeps_only_siemens(analyzed):
    sie = _scoped(analyzed, "Sie", "siemens", meeting="2026-06-08")
    _scoped(analyzed, "Int", "internal", meeting="2026-06-09", stamp="2026-06-10T09-00-01")
    got = syn._files_for_mode("weekly", analyzed, target_date=WED, scopes=frozenset({"siemens"}))
    assert got == [sie]


def test_scopes_career_set_excludes_personal_only(analyzed):
    a = _scoped(analyzed, "Sie", "siemens")
    b = _scoped(analyzed, "Int", "internal", stamp="2026-06-10T09-00-01")
    c = _scoped(analyzed, "Oth", "other-client", stamp="2026-06-10T09-00-02")
    _scoped(analyzed, "Per", "personal", stamp="2026-06-10T09-00-03")
    got = syn._files_for_mode(
        "career", analyzed, scopes=frozenset({"siemens", "internal", "other-client"}))
    assert _names(got) == _names([a, b, c])


def test_scope_less_files_default_to_siemens_and_pass_the_filter(analyzed):
    hit = _scoped(analyzed, "Plain", None)
    assert syn._files_for_mode("daily", analyzed, target_date=WED, scopes=frozenset({"siemens"})) == [hit]


@pytest.mark.parametrize("mode", ["daily", "weekly", "career"])
def test_personal_is_never_returned_even_without_scopes(analyzed, mode):
    keep = _scoped(analyzed, "Sie", "siemens")
    _scoped(analyzed, "Per", "personal", stamp="2026-06-10T09-00-01")
    got = syn._files_for_mode(mode, analyzed, target_date=WED)
    assert got == [keep]


def test_personal_via_sidecar_is_never_returned_even_without_scopes(analyzed):
    f = _scoped(analyzed, "Sie", "siemens", extra="analysis_id: aid123\n")
    file_tags.set("aid123", scope="personal")
    assert syn._files_for_mode("daily", analyzed, target_date=WED) == []
    assert f.exists()


def test_scopes_none_keeps_internal_and_other_client_for_timecard(analyzed):
    a = _scoped(analyzed, "Sie", "siemens")
    b = _scoped(analyzed, "Int", "internal", stamp="2026-06-10T09-00-01")
    c = _scoped(analyzed, "Oth", "other-client", stamp="2026-06-10T09-00-02")
    assert _names(syn._files_for_mode("weekly", analyzed, target_date=WED)) == _names([a, b, c])


def test_sidecar_manual_scope_overrides_frontmatter(analyzed):
    promoted = _scoped(analyzed, "Promoted", "internal", extra="analysis_id: aid-up\n")
    _scoped(analyzed, "Demoted", "siemens", stamp="2026-06-10T09-00-01", extra="analysis_id: aid-down\n")
    file_tags.set("aid-up", scope="siemens")
    file_tags.set("aid-down", scope="internal")
    got = syn._files_for_mode("daily", analyzed, target_date=WED, scopes=frozenset({"siemens"}))
    assert got == [promoted]


def test_sidecar_is_loaded_once_per_call(analyzed, monkeypatch):
    for i in range(3):
        _scoped(analyzed, f"F{i}", "siemens", stamp=f"2026-06-10T09-00-0{i}", extra=f"analysis_id: a{i}\n")
    real, calls = file_tags.load_strict, []
    monkeypatch.setattr(file_tags, "load_strict", lambda: calls.append(1) or real())
    monkeypatch.setattr(file_tags, "load", lambda: calls.append("lenient") or {})
    syn._files_for_mode("daily", analyzed, target_date=WED, scopes=frozenset({"siemens"}))
    assert calls == [1]  # strict, once; never the lenient loader


def test_passed_tags_are_used_and_sidecar_is_not_loaded(analyzed, monkeypatch):
    kept = _scoped(analyzed, "Kept", "internal", extra="analysis_id: aid-kept\n")
    _scoped(analyzed, "Dropped", "siemens", stamp="2026-06-10T09-00-01", extra="analysis_id: aid-drop\n")
    calls = []
    monkeypatch.setattr(file_tags, "load", lambda: calls.append(1) or {})
    # The passed dict (not the sidecar) decides scope: promote one file, demote the other.
    tags = {"aid-kept": {"scope": "siemens"}, "aid-drop": {"scope": "internal"}}
    got = syn._files_for_mode("daily", analyzed, target_date=WED,
                              scopes=frozenset({"siemens"}), tags=tags)
    assert got == [kept]
    assert calls == []


# ---- run(): scopes wired per mode, non-selected files left alone -----------


@pytest.fixture
def mode_env(analyzed, career_env, monkeypatch):
    """career_env's stubs plus a D1/D2 prompt; returns the captured prompt list."""
    monkeypatch.setattr(syn, "_load_synthesis_prompts",
                        lambda: {"D1": "daily prompt", "D2": "weekly prompt", "D3": "career prompt"})
    return career_env


def test_daily_run_bundles_only_siemens_and_leaves_internal_in_place(analyzed, mode_env):
    _mk(analyzed, _analyzed("2026-06-10T09-00-00", "Sie", "2026-06-10"), "SIEMENS-BODY")
    internal = _mk(analyzed, _analyzed("2026-06-10T09-00-01", "Int", "2026-06-10"),
                   "---\nscope: internal\n---\nINTERNAL-BODY")
    assert syn.run("daily", target_date=WED) == 0
    assert "SIEMENS-BODY" in mode_env[0] and "INTERNAL-BODY" not in mode_env[0]
    assert internal.exists() and internal.parent == analyzed
    assert not (analyzed / "_Archive" / "2026-06" / internal.name).exists()


def test_daily_with_only_internal_files_skips_the_model_call(analyzed, mode_env):
    _scoped(analyzed, "Int", "internal")
    assert syn.run("daily", target_date=WED) == 0
    assert mode_env == []


def test_weekly_run_excludes_other_client(analyzed, mode_env):
    _mk(analyzed, _analyzed("2026-06-10T09-00-00", "Sie", "2026-06-10"), "SIEMENS-BODY")
    _mk(analyzed, _analyzed("2026-06-10T09-00-01", "Oth", "2026-06-10"),
        "---\nscope: other-client\n---\nOTHER-BODY")
    assert syn.run("weekly", target_date=WED) == 0
    assert "SIEMENS-BODY" in mode_env[0] and "OTHER-BODY" not in mode_env[0]


def test_career_run_includes_other_client_and_internal_but_never_personal(analyzed, mode_env):
    for title, scope, body in [("A", "siemens", "SIE-BODY"), ("B", "internal", "INT-BODY"),
                               ("C", "other-client", "OTHER-BODY"), ("D", "personal", "PERSONAL-BODY")]:
        _mk(analyzed, _analyzed(f"2026-06-10T09-00-0{ord(title) - 65}", title, "2026-06-10"),
            f"---\nscope: {scope}\n---\n{body}")
    assert syn.run("career") == 0
    prompt = mode_env[0]
    assert "SIE-BODY" in prompt and "INT-BODY" in prompt and "OTHER-BODY" in prompt
    assert "PERSONAL-BODY" not in prompt


def test_map_reduce_digests_only_the_filtered_files(analyzed, mode_env, monkeypatch):
    _mk(analyzed, _analyzed("2026-06-10T09-00-00", "Sie", "2026-06-10"), "SIEMENS-BODY")
    _mk(analyzed, _analyzed("2026-06-10T09-00-01", "Int", "2026-06-10"),
        "---\nscope: internal\n---\nINTERNAL-BODY")
    monkeypatch.setattr(syn, "_SINGLE_PASS_BUDGET_CHARS", 10)
    digested = []
    monkeypatch.setattr(syn, "_digest_batches", lambda files, system, model: digested.extend(files) or "digest")
    assert syn.run("daily", target_date=WED) == 0
    assert [f.name for f in digested] == [_analyzed("2026-06-10T09-00-00", "Sie", "2026-06-10")]


# ---- run_catch_up backlog --------------------------------------------------


@pytest.fixture
def catch_up_env(analyzed, monkeypatch):
    monkeypatch.setattr(syn, "CONFIG", dataclasses.replace(syn.CONFIG, analyzed_path=analyzed))
    days = []
    monkeypatch.setattr(syn, "run", lambda mode, **kw: days.append(kw["target_date"]) or 0)
    return days


def test_catch_up_internal_only_day_yields_no_backlog(analyzed, catch_up_env, capsys):
    _scoped(analyzed, "Int", "internal")
    assert syn.run_catch_up() == 0
    assert catch_up_env == []
    assert "nothing to catch up on" in capsys.readouterr().out


def test_catch_up_runs_only_days_with_siemens_files(analyzed, catch_up_env):
    _scoped(analyzed, "Sie", "siemens", meeting="2026-06-09")
    _scoped(analyzed, "Int", "internal", meeting="2026-06-10", stamp="2026-06-10T09-00-01")
    _scoped(analyzed, "Per", "personal", meeting="2026-06-11", stamp="2026-06-10T09-00-02")
    assert syn.run_catch_up() == 0
    assert catch_up_env == [date(2026, 6, 9)]


# ---- unreadable sidecar aborts synthesis (never drops a manual personal tag) ----


def test_files_for_mode_raises_on_unreadable_sidecar(analyzed):
    _mk(analyzed, _analyzed("2026-06-05T08-00-00", "New", "2026-06-05"))
    file_tags.CONFIG.file_tags_path.write_text("{not json", encoding="utf-8")
    with pytest.raises(file_tags.TagStoreUnreadable):
        syn._files_for_mode("career", analyzed)


def test_run_aborts_with_clear_message_on_unreadable_sidecar(analyzed, career_env, capsys):
    _mk(analyzed, _analyzed("2026-06-05T08-00-00", "New", "2026-06-05"), "NEW-BODY")
    file_tags.CONFIG.file_tags_path.write_text("{not json", encoding="utf-8")
    assert syn.run("career") == 1
    assert career_env == []
    assert "aborting" in capsys.readouterr().err


def test_catch_up_aborts_on_unreadable_sidecar(analyzed, career_env, capsys):
    _mk(analyzed, _analyzed("2026-06-05T08-00-00", "New", "2026-06-05"))
    file_tags.CONFIG.file_tags_path.write_text("{not json", encoding="utf-8")
    assert syn.run_catch_up() == 1
    assert career_env == []
    captured = capsys.readouterr()
    assert "file-tags store" in captured.err and "aborting" in captured.err
    assert "Catch-up:" not in captured.out
