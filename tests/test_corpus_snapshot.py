import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from analyzer import file_tags, program_pulse, timecard

_spec = importlib.util.spec_from_file_location(
    "corpus_snapshot", Path(__file__).resolve().parent.parent / "bin" / "corpus_snapshot.py"
)
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)


def _write(path: Path, workstream: str, meeting_date: str, body: str = "body") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nmeeting_date: {meeting_date}\nworkstream: {workstream}\n"
        f"participants: [A, B]\nmeeting_type: working-session\n---\n{body}\n",
        encoding="utf-8",
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    analyzed = tmp_path / "Analyzed"
    analyzed.mkdir()
    cache = tmp_path / "cache"
    monkeypatch.setattr(cs, "CACHE_DIR", cache)
    monkeypatch.setattr(cs, "CONFIG", SimpleNamespace(analyzed_path=analyzed))
    monkeypatch.setattr(program_pulse, "_OVERRIDES_PATH", tmp_path / "no-overrides.json")
    monkeypatch.setattr(file_tags, "CONFIG", SimpleNamespace(file_tags_path=tmp_path / "no-tags.json"))

    _write(analyzed / "2026-12-07T09-00-00 - Weekly Sync - 2026-12-07 [ANALYZED].txt", "SI RCA", "2026-12-07")
    _write(analyzed / "2026-12-08T09-00-00 - Neeraj Review - 2026-12-08 [ANALYZED].txt", "DI-SW CPQ", "2026-12-08")
    _write(analyzed / "_Archive" / "2026-11" / "2026-11-10T09-00-00 - Old Call - 2026-11-10 [ANALYZED].txt", "SI RCA", "2026-11-10")
    _write(analyzed / "_Personal" / "2026-12-01T09-00-00 - Private - 2026-12-01 [ANALYZED].txt", "internal", "2026-12-01")
    # Must be skipped: shareable sibling and synthesis output.
    _write(analyzed / "2026-12-07T09-00-00 - Weekly Sync - 2026-12-07 [SHAREABLE].txt", "SI RCA", "2026-12-07")
    _write(analyzed / "2026-12-07T18-00-00 - Daily - 2026-12-07 [DAILY PULSE].md", "SI RCA", "2026-12-07")
    return SimpleNamespace(analyzed=analyzed, cache=cache)


def test_snapshot_walks_only_analyzed_files(env):
    records = cs.build_snapshot(env.analyzed)
    assert len(records) == 4
    assert not any("SHAREABLE" in k or "DAILY PULSE" in k for k in records)

    archived = [k for k, r in records.items() if r["archived"]]
    personal = [k for k, r in records.items() if r["personal"]]
    assert len(archived) == 1 and archived[0].startswith("_Archive/")
    assert len(personal) == 1 and personal[0].startswith("_Personal/")

    disw = next(r for k, r in records.items() if "Neeraj" in k)
    assert disw["meeting_date"] == "2026-12-08"
    assert disw["frontmatter_meeting_date"] == "2026-12-08"
    assert disw["program"] == "DISW-CPQ"
    assert disw["timecard_row"] == timecard.ROW_DISW
    assert disw["weekly_bucket"] == "2026-W50"
    assert disw["in_daily"] and disw["in_weekly"] and disw["in_career"]


def test_diff_reports_mutation_added_and_removed(env, capsys):
    assert cs.main(["--label", "baseline"]) == 0
    baseline = json.loads((env.cache / "corpus-snapshot-baseline.json").read_text())
    assert baseline["label"] == "baseline"
    assert baseline["file_count"] == 4

    # Mutate: reclassify one file, add one, remove one.
    changed = next(env.analyzed.glob("*Weekly Sync*[[]ANALYZED[]].txt"))
    _write(changed, "DI-SW CPQ", "2026-12-09")
    _write(env.analyzed / "2026-12-10T09-00-00 - New Call - 2026-12-10 [ANALYZED].txt", "SI RCA", "2026-12-10")
    next((env.analyzed / "_Archive").rglob("*.txt")).unlink()
    capsys.readouterr()

    assert cs.main(["--diff", "baseline"]) == 0
    out = capsys.readouterr().out
    assert out.strip().splitlines()[-1] == "1 changed / 1 added / 1 removed"
    assert "meeting_date: '2026-12-07' -> '2026-12-09'" in out
    assert "program: 'SI-RCA' -> 'DISW-CPQ'" in out
    assert "+ 2026-12-10T09-00-00 - New Call" in out
    assert "- _Archive/2026-11/" in out


def test_diff_against_saved_label_and_no_change(env, capsys):
    cs.main(["--label", "baseline"])
    cs.main(["--label", "current"])
    capsys.readouterr()
    assert cs.main(["--diff", "baseline", "--label", "current"]) == 0
    assert capsys.readouterr().out.strip() == "0 changed / 0 added / 0 removed"


def test_missing_drive_and_missing_baseline_do_not_raise(env, monkeypatch, capsys):
    monkeypatch.setattr(cs, "CONFIG", SimpleNamespace(analyzed_path=env.analyzed / "nope"))
    assert cs.main(["--label", "x"]) == 1
    assert "Analyzed folder not found" in capsys.readouterr().err
    assert not (env.cache / "corpus-snapshot-x.json").exists()

    assert cs.main(["--diff", "nonexistent"]) == 0
    assert "No readable snapshot" in capsys.readouterr().err


def test_empty_corpus_message(env, capsys):
    for f in list(env.analyzed.rglob("*")):
        if f.is_file():
            f.unlink()
    assert cs.main(["--label", "empty"]) == 0
    captured = capsys.readouterr()
    assert "empty corpus" in captured.err


def test_records_carry_scope_and_scope_source(env):
    records = cs.build_snapshot(env.analyzed)
    assert {r["scope"] for r in records.values() if not r["personal"]} == {"siemens"}
    assert {r["scope_source"] for r in records.values() if not r["personal"]} == {"default"}

    personal = next(r for r in records.values() if r["personal"])
    assert (personal["scope"], personal["scope_source"]) == ("personal", "path")


def test_frontmatter_scope_other_client_is_recorded(env):
    f = env.analyzed / "2026-12-11T09-00-00 - Acme Kickoff - 2026-12-11 [ANALYZED].txt"
    f.write_text(
        "---\nmeeting_date: 2026-12-11\nworkstream: SI RCA\nscope: other-client\n---\nbody\n",
        encoding="utf-8",
    )
    records = cs.build_snapshot(env.analyzed)
    rec = records[f.name]
    assert (rec["scope"], rec["scope_source"]) == ("other-client", "model")
    assert rec["personal"] is False
    assert rec["program"] == program_pulse.classify_program(f)


def test_tags_sidecar_loaded_once_per_snapshot(env, monkeypatch):
    calls = []
    monkeypatch.setattr(file_tags, "load", lambda: calls.append(1) or {})
    cs.build_snapshot(env.analyzed)
    assert len(calls) == 1


def test_diff_against_old_snapshot_without_scope_is_aggregate(env, capsys):
    cs.main(["--label", "old"])
    path = env.cache / "corpus-snapshot-old.json"
    doc = json.loads(path.read_text())
    for rec in doc["files"].values():
        rec.pop("scope", None)
        rec.pop("scope_source", None)
    path.write_text(json.dumps(doc))
    capsys.readouterr()

    assert cs.main(["--diff", "old"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert "scope: field added to 4 records" in lines
    assert "scope_source: field added to 4 records" in lines
    assert not any(l.startswith("  ~") for l in lines)
    assert lines[-1] == "0 changed / 0 added / 0 removed"


def test_diff_still_reports_real_scope_change(env, capsys):
    cs.main(["--label", "base"])
    f = next(env.analyzed.glob("*Weekly Sync*[[]ANALYZED[]].txt"))
    f.write_text(
        "---\nmeeting_date: 2026-12-07\nworkstream: SI RCA\nscope: internal\n---\nbody\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    assert cs.main(["--diff", "base"]) == 0
    out = capsys.readouterr().out
    assert "scope: 'siemens' -> 'internal'" in out
    assert "field added" not in out


def _write_scoped(path: Path, scope: str) -> None:
    path.write_text(
        f"---\nmeeting_date: 2026-12-08\nworkstream: SI RCA\nscope: {scope}\n---\nbody\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    "scope,daily,weekly,career",
    [
        ("siemens", True, True, True),
        ("internal", False, False, True),
        ("other-client", False, False, True),
    ],
)
def test_membership_flags_use_synthesize_mode_scopes(env, scope, daily, weekly, career):
    f = env.analyzed / f"2026-12-08T10-00-00 - Scoped {scope} - 2026-12-08 [ANALYZED].txt"
    _write_scoped(f, scope)
    rec = cs.build_snapshot(env.analyzed)[f.name]
    assert (rec["in_daily"], rec["in_weekly"], rec["in_career"]) == (daily, weekly, career)


def test_personal_file_is_in_no_synthesis_window(env):
    rec = next(r for r in cs.build_snapshot(env.analyzed).values() if r["personal"])
    assert (rec["in_daily"], rec["in_weekly"], rec["in_career"]) == (False, False, False)
