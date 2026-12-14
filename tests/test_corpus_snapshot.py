import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from analyzer import program_pulse, timecard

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
