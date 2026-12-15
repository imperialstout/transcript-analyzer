"""Covered-range dating for Slack summaries: notes_intake + bin/slack_to_notes.sh."""
import dataclasses
import os
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from analyzer import file_tags
from analyzer import frontmatter
from analyzer import manifest
from analyzer import notes_intake as ni
from analyzer import period

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "bin" / "slack_to_notes.sh"

_META = "Workstream: Siemens All Projects\nMeeting Type: Daily Slack Summary\n"


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = dataclasses.replace(
        ni.CONFIG,
        analyzed_path=tmp_path / "Analyzed",
        notes_path=tmp_path / "notes",
        notes_processed_path=tmp_path / "notes" / "_Processed",
        manifest_path=tmp_path / "processed.json",
    )
    (tmp_path / "notes").mkdir()
    monkeypatch.setattr(ni, "CONFIG", cfg)
    monkeypatch.setattr(manifest, "CONFIG", cfg)
    monkeypatch.setattr(
        file_tags, "CONFIG",
        dataclasses.replace(file_tags.CONFIG, file_tags_path=tmp_path / "file-tags.json"),
    )
    return cfg


def _file(cfg, stem: str, body: str):
    src = cfg.notes_path / f"{stem}.md"
    src.write_text(body, encoding="utf-8")
    entry = ni._file_summary_body(src, body)
    outs = sorted(cfg.analyzed_path.rglob("*[[]ANALYZED[]].txt")) if cfg.analyzed_path.exists() else []
    return entry, outs


def _meta(path: Path) -> dict:
    meta, _ = frontmatter.parse(path.read_text(encoding="utf-8"))
    return meta


# ---- parse_gemini_header: Covers line is metadata, not a title -----------


@pytest.mark.parametrize("line", [
    "Covers: 2026-06-01 to 2026-06-03",
    "covers: 2026-06-01 – 2026-06-03",
    "COVERS : 2026-06-01 through 2026-06-03",
])
def test_covers_line_on_line_two_is_not_taken_as_title(line):
    assert ni.parse_gemini_header(f"June 3, 2026\n{line}\n{_META}") == (date(2026, 6, 3), None)


# ---- _file_summary_body: range sources and precedence --------------------


def test_covers_header_sets_period_and_meeting_date_end(env):
    body = f"June 3, 2026\n{_META}Covers: 2026-06-01 to 2026-06-03\n\nbody"
    entry, (out,) = _file(env, "Daily Slack Summary – June 3, 2026", body)
    assert entry is not None
    meta = _meta(out)
    assert str(meta["period_start"]) == "2026-06-01"
    assert str(meta["period_end"]) == "2026-06-03"
    assert meta["period_source"] == "explicit"
    assert str(meta["meeting_date"]) == "2026-06-03"
    assert out.name.endswith(" - 2026-06-03 [ANALYZED].txt")


@pytest.mark.parametrize("sep", ["–", "—", "through", "TO"])
def test_covers_header_tolerates_separators(env, sep):
    body = f"June 3, 2026\n{_META}Covers: 2026-06-01 {sep} 2026-06-03\n\nbody"
    _, (out,) = _file(env, "Daily Slack Summary – June 3, 2026", body)
    assert str(_meta(out)["period_start"]) == "2026-06-01"


def test_filename_covers_range_is_used_without_header(env):
    stem = "Daily Slack Summary – June 3, 2026 (covers 2026-06-01 to 2026-06-03)"
    _, (out,) = _file(env, stem, f"June 3, 2026\n{_META}\nbody")
    meta = _meta(out)
    assert (str(meta["period_start"]), str(meta["period_end"])) == ("2026-06-01", "2026-06-03")
    assert str(meta["meeting_date"]) == "2026-06-03"


def test_canvas_filename_range_supplies_date_when_body_has_none(env, capsys):
    stem = period.canvas_filename(date(2026, 6, 1), date(2026, 6, 3))[:-3]
    entry, (out,) = _file(env, stem, f"Slack Canvas\n{_META}\nbody")
    assert entry is not None
    assert str(_meta(out)["meeting_date"]) == "2026-06-03"
    assert "disagrees" not in capsys.readouterr().err


def test_covers_header_wins_over_filename_range(env):
    stem = "Daily Slack Summary – June 3, 2026 (covers 2026-06-01 to 2026-06-03)"
    body = f"June 3, 2026\n{_META}Covers: 2026-06-02 to 2026-06-03\n\nbody"
    _, (out,) = _file(env, stem, body)
    assert str(_meta(out)["period_start"]) == "2026-06-02"


def test_legacy_prose_range_in_filename(env):
    _, (out,) = _file(env, "Daily Status Summary – May 18–19, 2026", f"Some Title\n{_META}\nbody")
    meta = _meta(out)
    assert (str(meta["period_start"]), str(meta["period_end"])) == ("2026-05-18", "2026-05-19")
    assert str(meta["meeting_date"]) == "2026-05-19"
    assert meta["period_source"] == "explicit"


def test_body_date_disagreeing_with_covers_end_warns_and_covers_wins(env, capsys):
    body = f"June 5, 2026\n{_META}Covers: 2026-06-01 to 2026-06-03\n\nbody"
    _, (out,) = _file(env, "Daily Slack Summary", body)
    assert str(_meta(out)["meeting_date"]) == "2026-06-03"
    err = capsys.readouterr().err
    assert "2026-06-05" in err and "2026-06-03" in err


@pytest.mark.parametrize("covers", [
    "2026-06-05 to 2026-06-01",                       # inverted
    "2026-01-01 to 2026-03-01",                       # too long
    f"{date.today()} to {date.today() + timedelta(days=5)}",  # future
])
def test_invalid_covers_range_warns_and_files_single_day(env, capsys, covers):
    body = f"June 5, 2026\n{_META}Covers: {covers}\n\nbody"
    entry, (out,) = _file(env, "Daily Slack Summary", body)
    assert entry is not None
    meta = _meta(out)
    assert not any(k.startswith("period_") for k in meta)
    assert str(meta["meeting_date"]) == "2026-06-05"
    assert "range" in capsys.readouterr().err.lower()


def test_invalid_prose_range_in_filename_warns_and_files_single_day(env, capsys):
    _, (out,) = _file(env, "Daily Status Summary – May 19–18, 2026", f"May 19, 2026\n{_META}\nbody")
    meta = _meta(out)
    assert not any(k.startswith("period_") for k in meta)
    assert str(meta["meeting_date"]) == "2026-05-19"
    assert "range" in capsys.readouterr().err.lower()


def test_no_range_output_is_byte_for_byte_unchanged(env, capsys):
    name = "Daily Slack Summary – June 3, 2026.md"
    body = f"June 3, 2026\n{_META}\nbody\n"
    _, (out,) = _file(env, name[:-3], body)
    expected = (
        "---\n"
        "meeting_date: 2026-06-03\n"
        "title: Daily Slack Summary – June 3, 2026\n"
        "workstream: Siemens All Projects\n"
        "meeting_type: Daily Slack Summary\n"
        "source: gemini-summary\n"
        f"source_file: {name}\n"
        f"analysis_id: {file_tags.analysis_id(name)}\n"
        "---\n\n" + body
    )
    assert out.read_text(encoding="utf-8") == expected
    assert capsys.readouterr().err == ""


def test_personal_range_note_is_quarantined_without_leaking_title(env, capsys):
    stem = "Family Trip (covers 2026-06-01 to 2026-06-03)"
    body = f"June 5, 2026\n{_META}Scope: personal\n\nbody"
    entry, (out,) = _file(env, stem, body)
    assert entry is not None
    assert out.parent.name == "_Personal"
    meta = _meta(out)
    assert meta["scope"] == "personal"
    assert str(meta["period_end"]) == "2026-06-03"
    assert (env.notes_processed_path / "_Personal" / "2026-06" / f"{stem}.md").exists()
    assert not list(env.analyzed_path.rglob("*SHAREABLE*"))
    logs = capsys.readouterr()
    assert "Family Trip" not in logs.out + logs.err


def test_range_note_without_scope_files_to_root(env):
    stem = "Daily Slack Summary – June 3, 2026 (covers 2026-06-01 to 2026-06-03)"
    _, (out,) = _file(env, stem, f"June 3, 2026\n{_META}\nbody")
    assert out.parent == env.analyzed_path
    assert (env.notes_processed_path / "2026-06" / f"{stem}.md").exists()
    assert not list(env.analyzed_path.rglob("*SHAREABLE*"))


# ---- bin/slack_to_notes.sh ------------------------------------------------


CLIP = "Slack canvas body\n- item one\n"


@pytest.fixture
def script_env(tmp_path):
    home = tmp_path / "home"
    (home / ".config" / "transcript-analyzer").mkdir(parents=True)
    notes = tmp_path / "notes"
    (home / ".config" / "transcript-analyzer" / ".env").write_text(f'NOTES_PATH="{notes}"\n')
    stub = tmp_path / "stubbin"
    stub.mkdir()
    pb = stub / "pbpaste"
    clip = tmp_path / "clipboard.txt"
    clip.write_text(CLIP)
    pb.write_text(f"#!/bin/bash\ncat '{clip}'\n")
    pb.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("NOTES_PATH", "DRIVE_BASE")}
    env.update(HOME=str(home), PATH=f"{stub}:{os.environ['PATH']}")

    def run(*args):
        return subprocess.run(
            ["/bin/bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30
        )

    run.notes = notes
    return run


def _long(d: date) -> str:
    return f"{d:%B} {d.day}, {d.year}"


def _expected_body(start: date, end: date) -> str:
    return (
        f"{_long(end)}\nWorkstream: Siemens All Projects\nMeeting Type: Daily Slack Summary\n"
        f"Covers: {start} to {end}\n\n{CLIP}"
    )


def _range_name(start: date, end: date) -> str:
    if start == end:
        return f"Daily Slack Summary – {_long(end)}.md"
    return f"Daily Slack Summary – {_long(end)} (covers {start} to {end}).md"


def test_script_default_is_single_day(script_env):
    _, to = period.default_range(None, datetime.now())
    r = script_env()
    assert r.returncode == 0, r.stderr
    dest = script_env.notes / _range_name(to, to)
    assert dest.read_text() == _expected_body(to, to)


def test_script_default_from_follows_newest_existing_summary(script_env):
    _, to = period.default_range(None, datetime.now())
    last = to - timedelta(days=4)
    old = script_env.notes / "_Processed" / f"{last:%Y-%m}"
    old.mkdir(parents=True)
    (old / _range_name(last - timedelta(days=2), last)).write_text("x")
    (script_env.notes / _range_name(last - timedelta(days=9), last - timedelta(days=9))).write_text("x")
    r = script_env()
    assert r.returncode == 0, r.stderr
    start = last + timedelta(days=1)
    assert (script_env.notes / _range_name(start, to)).read_text() == _expected_body(start, to)


def test_script_explicit_range(script_env):
    r = script_env("--from", "2026-06-01", "--to", "2026-06-03")
    assert r.returncode == 0, r.stderr
    dest = script_env.notes / "Daily Slack Summary – June 3, 2026 (covers 2026-06-01 to 2026-06-03).md"
    assert dest.read_text() == _expected_body(date(2026, 6, 1), date(2026, 6, 3))


def test_script_output_round_trips_through_notes_intake(script_env, env):
    assert script_env("--from", "2026-06-01", "--to", "2026-06-03").returncode == 0
    (src,) = script_env.notes.glob("*.md")
    meta = _meta(_file(env, src.stem, src.read_text())[1][0])
    assert (str(meta["period_start"]), str(meta["meeting_date"])) == ("2026-06-01", "2026-06-03")


def test_script_refuses_existing_file_then_force_overwrites(script_env):
    script_env.notes.mkdir()
    dest = script_env.notes / "Daily Slack Summary – June 3, 2026.md"
    dest.write_text("old")
    r = script_env("--from", "2026-06-03", "--to", "2026-06-03")
    assert r.returncode != 0
    assert "exists" in (r.stdout + r.stderr)
    assert dest.read_text() == "old"
    r = script_env("--from", "2026-06-03", "--to", "2026-06-03", "--force")
    assert r.returncode == 0, r.stderr
    assert dest.read_text() == _expected_body(date(2026, 6, 3), date(2026, 6, 3))


@pytest.mark.parametrize("args,needle", [
    (("--from", "2026-06-05", "--to", "2026-06-01"), "after"),
    (("--from", "2026-01-01", "--to", "2026-03-01"), "31"),
    (("--to", str(date.today() + timedelta(days=3))), "future"),
    (("--from", "2026-02-30", "--to", "2026-03-01"), "2026-02-30"),
    (("--from", "June 1"), "YYYY-MM-DD"),
    (("--bogus",), "--bogus"),
])
def test_script_bad_range_exits_nonzero(script_env, args, needle):
    r = script_env(*args)
    assert r.returncode != 0
    assert needle in r.stderr
    assert not script_env.notes.exists() or not list(script_env.notes.glob("*.md"))


def test_script_from_after_default_to_moves_to_forward(script_env):
    today = date.today()
    r = script_env("--from", str(today))
    assert r.returncode == 0, r.stderr
    assert (script_env.notes / _range_name(today, today)).exists()
