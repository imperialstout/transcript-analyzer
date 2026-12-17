"""bin/eval_speakers.py: review-sheet build and gate scoring (synthetic data only)."""
import importlib.util
import json
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "eval_speakers", Path(__file__).resolve().parent.parent / "bin" / "eval_speakers.py"
)
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)


def item(verdict, source="calendar-llm", label="Speaker 1"):
    return {"id": "a1", "label": label, "proposed": "Alex Rivera", "source": source,
            "snippets": "", "verdict": verdict}


def test_gate_passes_at_threshold():
    items = [item("right", "calendar-llm") for _ in range(29)] + [item("right", "calendar-2p")]
    s = ev.score(items)
    assert s["gate"].startswith("PASS")
    assert s["precision"] == 1.0 and s["reasons"] == []


def test_gate_fails_below_min_labels():
    s = ev.score([item("right") for _ in range(29)])
    assert s["gate"].startswith("FAIL")
    assert any("29 labels" in r for r in s["reasons"])


def test_gate_fails_on_precision():
    items = [item("right") for _ in range(28)] + [item("wrong"), item("wrong")]  # 93%
    s = ev.score(items)
    assert s["gate"].startswith("FAIL") and any("precision" in r for r in s["reasons"])


def test_gate_allows_one_wrong_in_thirty_plus():
    items = [item("right") for _ in range(39)] + [item("wrong")]  # 97.5%
    assert ev.score(items)["gate"].startswith("PASS")


def test_any_wrong_two_person_fails_even_at_high_precision():
    items = [item("right") for _ in range(59)] + [item("wrong", "calendar-2p")]
    s = ev.score(items)
    assert s["gate"].startswith("FAIL")
    assert s["two_person_wrong"] == 1


def test_unjudged_and_unsure_block_the_gate():
    items = [item("right") for _ in range(30)] + [item(None)]
    s = ev.score(items)
    assert s["unjudged"] == 1 and s["gate"].startswith("FAIL")
    s2 = ev.score([item("right") for _ in range(30)] + [item("unsure")])
    assert s2["unsure"] == 1 and s2["precision"] < 1.0


def test_empty_sheet_fails_without_dividing_by_zero():
    s = ev.score([])
    assert s["total"] == 0 and s["gate"].startswith("FAIL")


def test_build_sheet_includes_only_resolved_labels_with_snippets(monkeypatch):
    transcript = "[00:01 - 00:05] Speaker 1: hello there\n[00:05 - 00:09] Speaker 2: hi"
    monkeypatch.setattr(ev.rs, "_source_transcript", lambda key: transcript)
    report = {"files": [
        {"id": "a1", "key": "k1", "resolved": {"Speaker 1": "Alex Rivera"}, "sources": {"Speaker 1": "calendar-llm"}},
        {"id": "a2", "key": "k2", "resolved": {}, "sources": {}},
    ]}
    sheet = ev.build_sheet(report)
    assert len(sheet) == 1
    assert sheet[0]["label"] == "Speaker 1" and sheet[0]["proposed"] == "Alex Rivera"
    assert sheet[0]["source"] == "calendar-llm" and sheet[0]["verdict"] is None
    assert "Speaker 1: hello there" in sheet[0]["snippets"]


def test_build_sheet_missing_transcript_gives_empty_snippets(monkeypatch):
    monkeypatch.setattr(ev.rs, "_source_transcript", lambda key: None)
    report = {"files": [{"id": "a1", "key": "k1", "resolved": {"Speaker 1": "X Y"}, "sources": {"Speaker 1": "calendar-2p"}}]}
    assert ev.build_sheet(report)[0]["snippets"] == ""


def test_score_cli_prints_counts_only(tmp_path, capsys):
    sheet = tmp_path / "s.json"
    sheet.write_text(json.dumps([item("right") for _ in range(30)]), encoding="utf-8")
    assert ev.main(["--score", str(sheet)]) == 0
    out = capsys.readouterr().out
    assert "PASS" in out and "Alex Rivera" not in out


def test_score_cli_rejects_bad_sheet(tmp_path):
    bad = tmp_path / "s.json"
    bad.write_text("{}", encoding="utf-8")
    assert ev.main(["--score", str(bad)]) == 2
    assert ev.main(["--score", str(tmp_path / "missing.json")]) == 2


def test_score_accepts_speaker_queue_dict(workcall, tmp_path, capsys):
    items = [dict(item("right"), id=f"a{n}") for n in range(30)]
    items += [dict(item("wrong"), kind="manual", source=None),             # manual rows never count
              dict(item("wrong", source="manual"), kind="proposal")]       # nor non-calendar sources
    queue = tmp_path / "q.json"
    queue.write_text(json.dumps({"version": 1, "scanned_at": "x", "items": items}), encoding="utf-8")
    assert ev.main(["--score", str(queue)]) == 0
    out = capsys.readouterr().out
    assert "PASS" in out and "30 of 30" in out


def test_score_queue_counts_first_decided_per_label_and_skips_personal(workcall, tmp_path, capsys):
    items = [dict(item("right"), id=f"a{n}", kind="proposal") for n in range(30)]
    items.append(dict(item("wrong"), id="a0", kind="proposal"))            # a re-proposal of a decided label
    items.append(dict(item("wrong"), id="pp", kind="proposal"))            # personal-scope analysis
    workcall.config.file_tags_path.write_text(json.dumps({"pp": {"scope": "personal"}}), encoding="utf-8")
    queue = tmp_path / "q.json"
    queue.write_text(json.dumps({"version": 1, "scanned_at": "x", "items": items}), encoding="utf-8")
    assert ev.main(["--score", str(queue)]) == 0
    out = capsys.readouterr().out
    assert "30 of 30" in out and "wrong=0" in out and "PASS" in out


def test_score_queue_refuses_when_sidecar_unreadable(workcall, tmp_path, capsys):
    workcall.config.file_tags_path.write_text("{bad", encoding="utf-8")
    queue = tmp_path / "q.json"
    queue.write_text(json.dumps({"version": 1, "items": [dict(item("right"), kind="proposal")]}), encoding="utf-8")
    assert ev.main(["--score", str(queue)]) == 2


def _judged_queue(tmp_path, n=30):
    items = [dict(item("wrong" if k < 3 else "right"), id=f"a{k:02d}", kind="proposal",
                  proposed=f"Person{k % 12} Name", snippets=f"Speaker 1: line {k}", decided_at="t")
             for k in range(n)]
    queue = tmp_path / "q.json"
    queue.write_text(json.dumps({"version": 1, "scanned_at": "x", "items": items}), encoding="utf-8")
    return queue, items


def test_score_queue_reports_spot_check_not_run(workcall, tmp_path, capsys):
    queue, _ = _judged_queue(tmp_path)
    assert ev.main(["--score", str(queue)]) == 0
    assert "spot check:      not run" in capsys.readouterr().out


def test_score_queue_prints_failed_spot_check_but_gate_is_unchanged(workcall, tmp_path, capsys):
    from analyzer import speaker_audit as sa
    queue, items = _judged_queue(tmp_path)
    audit = tmp_path / "speaker-audit.json"
    assert sa.start(items, path=audit)[0]
    for e in sa.load(audit)["rounds"][-1]["entries"]:
        sa.answer(e["eid"], "right" if e["kind"] == "decoy" else e["expected"], path=audit)
    assert ev.main(["--score", str(queue)]) == 0
    out = capsys.readouterr().out
    assert "WARNING" in out and "decoys accepted" in out
    assert ("PASS" in out) == ("PASS" in ev.score([i for i in items if i["verdict"]])["gate"])


def test_score_sheet_list_has_no_spot_check_line(tmp_path, capsys):
    sheet = tmp_path / "s.json"
    sheet.write_text(json.dumps([item("right")]), encoding="utf-8")
    assert ev.main(["--score", str(sheet)]) == 0
    assert "spot check" not in capsys.readouterr().out
