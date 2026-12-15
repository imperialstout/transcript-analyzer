"""P7 end-to-end: /slack-paste -> pipeline -> daily / weekly synthesis -> gap advisory.

Synthetic Workcall, stubbed claude. Real Flask route, real pipeline, real synthesize.run.
"""
import dataclasses
from datetime import date
from types import SimpleNamespace

import pytest

from analyzer import file_tags, frontmatter, program_pulse
from analyzer import synthesize as syn
from analyzer import ui

RANGE_NAME = "2026-12-05 Slack Canvas (covers 2026-12-01 to 2026-12-05).md"
SLACK_ANALYSIS = """\
---
meeting_date: 2026-12-02
participants: []
workstream: Siemens All Projects
meeting_type: other
scope: siemens
---

## Summary
Synthetic five-day Slack summary. RANGE-CANVAS-BODY
"""
SINGLE = """\
---
meeting_date: {d}
participants: []
workstream: SI RCA
meeting_type: other
scope: siemens
---

## Summary
SINGLE-{d}
"""


@pytest.fixture
def synth(workcall, monkeypatch):
    class Calls(list):
        arm = None

    calls = Calls()
    monkeypatch.setattr(file_tags, "CONFIG", dataclasses.replace(
        file_tags.CONFIG, file_tags_path=workcall.root / "file-tags.json"))
    monkeypatch.setattr(program_pulse, "_OVERRIDES_PATH", workcall.root / "no-overrides.json")
    monkeypatch.setattr(syn, "CONFIG", dataclasses.replace(
        syn.CONFIG, analyzed_path=workcall.analyzed, call_transcripts_path=workcall.inbox,
        docs_path=workcall.docs, context_brief_path=workcall.root / "Program_Context_Brief.md"))
    monkeypatch.setattr(syn.brief_state, "expire_stale", lambda: [])
    monkeypatch.setattr(syn.brief_state, "resurface_deferred", lambda: [])
    monkeypatch.setattr(syn, "_load_synthesis_prompts", lambda: {"D1": "daily", "D2": "weekly", "D3": "career"})
    monkeypatch.setattr(syn.prompts_mod, "load_rolodex", lambda: "")
    monkeypatch.setattr(syn.prompts_mod, "load_program_reference", lambda: "")
    monkeypatch.setattr(syn.manifest_mod, "record_synthesis", lambda *a, **k: {})
    monkeypatch.setattr(syn.claude_cli, "_usage_from_json", lambda d: syn.manifest_mod.Usage(0, 0, 0, 0))

    def fake_run(prompt, model, system):
        calls.append(SimpleNamespace(prompt=prompt, system=system))
        return {"result": "x" * 2000}

    # Armed after the pipeline pass: both share claude_cli.run_claude_p with stub_claude.
    calls.arm = lambda: monkeypatch.setattr(syn.claude_cli, "run_claude_p", fake_run)
    return calls


def _seed_single(w, d: str):
    p = w.analyzed / f"2026-12-0{d[-1]}T08-00-00 - SI sync - {d} [ANALYZED].txt"
    p.write_text(SINGLE.format(d=d), encoding="utf-8")
    return p


def _paste_and_analyze(workcall, stub_claude, run_pipeline):
    stub_claude.texts["analyze"] = SLACK_ANALYSIS
    app = ui.create_app()
    app.testing = True
    r = app.test_client().post("/slack-paste", data={
        "start": "2026-12-01", "end": "2026-12-05", "title": "Slack Canvas",
        "content": "Channels scanned: #x\n" + "synthetic canvas text " * 10})
    assert r.status_code == 302 and "Saved" in r.headers["Location"]
    assert (workcall.inbox / RANGE_NAME).exists()
    assert run_pipeline() == 0
    [analysis] = workcall.analyzed_files()
    return analysis


def test_paste_stamps_range_and_synthesis_honours_it(workcall, stub_claude, run_pipeline, synth, capsys):
    analysis = _paste_and_analyze(workcall, stub_claude, run_pipeline)

    # 1. Paste -> frontmatter: explicit range wins over the model's 12-02.
    meta, _ = frontmatter.parse(analysis.read_text(encoding="utf-8"))
    assert str(meta["period_start"]) == "2026-12-01"
    assert str(meta["period_end"]) == "2026-12-05"
    assert str(meta["meeting_date"]) == "2026-12-05"
    assert meta["period_source"] == "explicit"
    assert analysis.name.endswith(" - 2026-12-05 [ANALYZED].txt")

    synth.arm()
    # 2. Daily for 12-05 bundles it, with the range marker, and archives under its end month.
    _seed_single(workcall, "2026-12-03")
    assert syn.run("daily", target_date=date(2026, 12, 5)) == 0
    prompt = synth[-1].prompt
    assert "RANGE-CANVAS-BODY" in prompt
    assert "[RANGE SUMMARY — covers Dec 1–5]" in prompt or "[RANGE SUMMARY — covers" in prompt
    assert "SINGLE-2026-12-03" not in prompt  # other day's file is not in the 12-05 pulse

    # 3. Weekly for the week of 11-30 sees it (archived by the daily) and keeps the range rule.
    assert syn.run("weekly", target_date=date(2026, 12, 6)) == 0
    wk = synth[-1]
    assert "RANGE-CANVAS-BODY" in wk.prompt
    assert "RANGE SUMMARY" in wk.system or "RANGE SUMMARY" in wk.prompt

    # 4. The prior week's weekly (11-23..11-29) does not include it.
    n = len(synth)
    assert syn.run("weekly", target_date=date(2026, 11, 29)) == 0
    assert len(synth) == n  # nothing in that week, so no synthesis call was made


def test_gap_advisory_silent_for_covered_days(workcall, stub_claude, run_pipeline, capsys):
    _paste_and_analyze(workcall, stub_claude, run_pipeline)
    capsys.readouterr()
    # Last pulse Mon 12-01 (gap 7 from Tue 12-08): 12-02..12-05 covered by the range;
    # only 12-07 and 12-08 should be requested.
    syn._print_gap_advisory(7, date(2026, 12, 8), None, analyzed_path=workcall.analyzed)
    out = capsys.readouterr().out
    assert "request a summary for 2026-12-07 through 2026-12-08" in out
    assert "2026-12-01 through" not in out
