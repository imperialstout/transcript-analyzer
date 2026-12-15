import importlib.util
import json
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "backfill_frontmatter_period",
    Path(__file__).resolve().parent.parent / "bin" / "backfill_frontmatter.py",
)
bf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bf)


def _fm(**fields) -> str:
    lines = "".join(f"{k}: {v}\n" for k, v in fields.items())
    return f"---\n{lines}participants: [Alice Example]\nworkstream: SI RCA\n---\n\nBody.\n"


def _put(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _run(tmp_path, *argv) -> dict:
    out = tmp_path / "period.json"
    rc = bf.main(["--period-report", *argv, "--json", str(out)])
    assert rc == 0
    return json.loads(out.read_text(encoding="utf-8"))


SRC = "2026-12-05 Slack Canvas (covers 2026-12-01 to 2026-12-05).md"
UNSTAMPED = "2026-12-06T09-00-00 - Slack Canvas - 2026-12-05 [ANALYZED].md"


def _tree(w) -> dict[str, Path]:
    a = w.analyzed
    return {
        # A: explicit range in source_file, no period_* yet
        "a": _put(a / UNSTAMPED, _fm(meeting_date="2026-12-04", source_file=f'"{SRC}"')),
        # A via the analysis filename itself (legacy range form, no source_file)
        "a_name": _put(
            a / "_Archive" / "2026-11" / "Slack Summary 2026-11-20 to 2026-11-24 [ANALYZED].md",
            _fm(meeting_date="2026-11-24"),
        ),
        # already stamped explicitly: not in A, contract holds
        "ok": _put(
            a / "2026-12-13T09-00-00 - Slack Canvas - 2026-12-12 [ANALYZED].md",
            _fm(meeting_date="2026-12-12", period_start="2026-12-08", period_end="2026-12-12",
                period_source="explicit",
                source_file='"2026-12-12 Slack Canvas (covers 2026-12-08 to 2026-12-12).md"'),
        ),
        # B: model-sourced range
        "b": _put(
            a / "2026-11-15T09-00-00 - Slack Summary - 2026-11-13 [ANALYZED].md",
            _fm(meeting_date="2026-11-13", period_start="2026-11-10", period_end="2026-11-13",
                period_source="model"),
        ),
        # C: meeting_date != period_end
        "c": _put(
            a / "2026-11-08T09-00-00 - Slack Canvas - 2026-11-06 [ANALYZED].md",
            _fm(meeting_date="2026-11-05", period_start="2026-11-02", period_end="2026-11-06",
                period_source="explicit"),
        ),
        # not a Slack summary: ignored even though its name carries a range
        "other": _put(
            a / "2026-12-06T09-00-00 - Offsite 2026-12-01 to 2026-12-03 [ANALYZED].md",
            _fm(meeting_date="2026-12-03"),
        ),
        # skipped locations
        "personal": _put(
            a / "_Personal" / "2026-12" / "Slack Canvas 2026-12-01 to 2026-12-05 [ANALYZED].md",
            _fm(meeting_date="2026-12-05", period_source="model"),
        ),
        "superseded": _put(
            a / "_Archive" / "_Superseded" / "2026-12" / "Slack Canvas 2026-12-01 to 2026-12-04 [ANALYZED].md",
            _fm(meeting_date="2026-12-04", period_source="model"),
        ),
        # D: synthesis inside the A range (Dec 1-5 is Tue-Sat, week of Nov 30)
        "pulse_in": _put(
            a / "2026-12-02T18-00-00 - Daily Pulse - 2026-12-02 [DAILY PULSE].md",
            _fm(meeting_date="2026-12-02"),
        ),
        "pulse_out": _put(
            a / "2026-12-07T18-00-00 - Daily Pulse - 2026-12-07 [DAILY PULSE].md",
            _fm(meeting_date="2026-12-07"),
        ),
        "weekly_in": _put(
            a / "2026-12-06T18-00-00 - Slack Delta - Week of 2026-11-30 [SLACK DELTA].md",
            _fm(meeting_date="2026-12-05"),
        ),
    }


def _files(rows) -> set[str]:
    return {r["file"] for r in rows}


def test_section_a_unstamped_explicit_ranges(workcall, tmp_path):
    t = _tree(workcall)
    r = _run(tmp_path)
    assert r["report"] == "period"
    assert _files(r["unstamped_explicit"]) == {t["a"].name, t["a_name"].name}
    row = next(x for x in r["unstamped_explicit"] if x["file"] == t["a"].name)
    assert (row["period_start"], row["period_end"], row["meeting_date"]) == (
        "2026-12-01", "2026-12-05", "2026-12-04",
    )


def test_section_b_model_ranges(workcall, tmp_path):
    t = _tree(workcall)
    r = _run(tmp_path)
    assert _files(r["model_ranges"]) == {t["b"].name}
    row = r["model_ranges"][0]
    assert (row["period_start"], row["period_end"], row["meeting_date"]) == (
        "2026-11-10", "2026-11-13", "2026-11-13",
    )


def test_section_c_contract_violations(workcall, tmp_path):
    t = _tree(workcall)
    r = _run(tmp_path)
    assert _files(r["contract_violations"]) == {t["c"].name}
    assert r["contract_violations"][0]["meeting_date"] == "2026-11-05"
    assert r["contract_violations"][0]["period_end"] == "2026-11-06"


def test_section_d_impact_and_reruns(workcall, tmp_path):
    t = _tree(workcall)
    r = _run(tmp_path)
    impact = {x["file"]: x for x in r["impact"]}
    dec = impact[t["a"].name]
    assert dec["daily_pulses"] == [t["pulse_in"].name]
    assert dec["weeklies"] == [t["weekly_in"].name]
    assert dec["weeks"] == ["2026-11-30"]
    cmds = {x["command"] for x in r["suggested_reruns"]}
    # weekly windows run Monday..anchor, so the anchor is the week's Sunday
    assert "python -m analyzer synthesize --mode weekly --date 2026-12-06" in cmds
    assert "python -m analyzer synthesize --mode weekly --date 2026-11-22" in cmds
    assert all(x["kind"] == "weekly" for x in r["suggested_reruns"])


def test_skips_personal_and_superseded(workcall, tmp_path):
    t = _tree(workcall)
    r = _run(tmp_path)
    seen = _files(r["unstamped_explicit"]) | _files(r["model_ranges"]) | _files(r["contract_violations"])
    assert t["personal"].name not in seen
    assert t["superseded"].name not in seen
    assert r["counts"]["scanned"] == 6


def test_read_only(workcall, tmp_path, capsys):
    _tree(workcall)
    before = {p: p.read_bytes() for p in workcall.analyzed.rglob("*") if p.is_file()}
    _run(tmp_path)
    after = {p: p.read_bytes() for p in workcall.analyzed.rglob("*") if p.is_file()}
    assert before == after
    out = capsys.readouterr().out
    assert "PERIOD REPORT" in out and "--mode weekly --date 2026-12-06" in out


def test_refuses_apply(workcall, capsys):
    t = _tree(workcall)
    before = t["a"].read_bytes()
    assert bf.main(["--period-report", "--apply"]) == 2
    assert "read-only" in capsys.readouterr().err
    assert t["a"].read_bytes() == before


def test_exclusive_with_scope_report(workcall):
    with pytest.raises(SystemExit):
        bf.main(["--period-report", "--scope-report"])
