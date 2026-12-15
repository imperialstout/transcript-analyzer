"""program_pulse must never let non-siemens files contribute to STATUS.md signals.

Synthetic fixtures only (public repo).
"""

import pytest

from analyzer import claude_cli, file_tags, program_pulse as pp

_STATUS = "---\nlabel: SI RCA\nlast_analyzed_file: {wm}\nlast_updated: 2026-01-01\n---\n## Open signals\n\n*(none yet — sweep will populate)*\n"


@pytest.fixture(autouse=True)
def _isolate(workcall, monkeypatch, tmp_path):
    monkeypatch.setattr(pp, "_OVERRIDES_PATH", tmp_path / "no-overrides.json")
    return workcall


@pytest.fixture
def gov(tmp_path):
    root = tmp_path / "gov"
    (root / "SI-RCA").mkdir(parents=True)
    (root / "SI-RCA" / "STATUS.md").write_text(_STATUS.format(wm="null"), encoding="utf-8")
    return root


@pytest.fixture
def sent(monkeypatch):
    """Record the prompt of every (stubbed) summary call."""
    prompts = []

    def _fake(prompt, *, model, system=None, timeout=None):
        prompts.append(prompt)
        return {"result": "- a signal"}

    monkeypatch.setattr(claude_cli, "run_claude_p", _fake)
    return prompts


def _analyzed(w, stamp, title, extra_fm=""):
    name = f"{stamp} - {title} - 2026-05-04 [ANALYZED].txt"
    p = w.analyzed / name
    p.write_text(f"---\nworkstream: SI RCA\n{extra_fm}---\n\nbody\n", encoding="utf-8")
    return p


def _wm(gov):
    fm, _ = pp._read_status(gov / "SI-RCA" / "STATUS.md")
    return fm["last_analyzed_file"]


def test_pulse_skips_non_siemens_files(workcall, gov, sent, capsys):
    ok = _analyzed(workcall, "2026-05-04T09-00-00", "Design Sync")
    _analyzed(workcall, "2026-05-04T10-00-00", "Vendor Call", "scope: other-client\n")
    file_tags.set(file_tags.analysis_id("manual.txt"), scope="internal")
    _analyzed(workcall, "2026-05-04T11-00-00", "Manual Tagged", "source_file: manual.txt\n")

    assert pp.run_program_pulse(gov_repo_path=gov) == 0

    out = capsys.readouterr().out
    assert len(sent) == 1
    assert "Design Sync" in sent[0]
    assert "Vendor Call" not in sent[0] and "Manual Tagged" not in sent[0]
    assert "Vendor Call" not in out and "Manual Tagged" not in out
    assert "1 new file(s)" in out
    assert "Scope-skipped (non-siemens) files: 2" in out
    assert _wm(gov) == ok.name


def test_skipped_file_does_not_advance_watermark(workcall, gov, sent):
    ok = _analyzed(workcall, "2026-05-04T09-00-00", "Design Sync")
    _analyzed(workcall, "2026-05-05T09-00-00", "Vendor Call", "scope: other-client\n")
    pp.run_program_pulse(gov_repo_path=gov)
    assert _wm(gov) == ok.name


def test_only_skipped_files_means_no_call_and_no_write(workcall, gov, sent, capsys):
    _analyzed(workcall, "2026-05-04T09-00-00", "Vendor Call", "scope: other-client\n")
    before = (gov / "SI-RCA" / "STATUS.md").read_text(encoding="utf-8")
    pp.run_program_pulse(gov_repo_path=gov)
    assert sent == []
    assert (gov / "SI-RCA" / "STATUS.md").read_text(encoding="utf-8") == before
    assert "no new files since watermark" in capsys.readouterr().out


def test_dry_run_does_not_list_skipped(workcall, gov, sent, capsys):
    _analyzed(workcall, "2026-05-04T09-00-00", "Design Sync")
    _analyzed(workcall, "2026-05-04T10-00-00", "Vendor Call", "scope: other-client\n")
    pp.run_program_pulse(gov_repo_path=gov, dry_run=True)
    out = capsys.readouterr().out
    assert "Design Sync" in out and "Vendor Call" not in out
    assert "Scope-skipped (non-siemens) files: 1" in out
    assert sent == []


def test_watermark_still_filters_siemens_files(workcall, gov, sent):
    old = _analyzed(workcall, "2026-05-04T09-00-00", "Old Sync")
    _analyzed(workcall, "2026-05-05T09-00-00", "New Sync")
    (gov / "SI-RCA" / "STATUS.md").write_text(_STATUS.format(wm=old.name), encoding="utf-8")
    pp.run_program_pulse(gov_repo_path=gov)
    assert len(sent) == 1 and "New Sync" in sent[0] and "Old Sync" not in sent[0]


def test_admin_skip_still_works(workcall, gov, sent, monkeypatch):
    _analyzed(workcall, "2026-05-04T09-00-00", "Design Sync")
    # Force the legacy _admin branch independently of scope (scope says siemens).
    admin = _analyzed(workcall, "2026-05-04T10-00-00", "Quiet Admin Thing")
    real = pp.classify_program
    monkeypatch.setattr(pp, "classify_program", lambda f: pp._ADMIN_PROGRAM if f == admin else real(f))
    pp.run_program_pulse(gov_repo_path=gov)
    assert len(sent) == 1 and "Quiet Admin Thing" not in sent[0]


def test_backfill_skips_non_siemens_files(workcall, gov, sent, capsys):
    _analyzed(workcall, "2026-05-04T09-00-00", "Design Sync")
    _analyzed(workcall, "2026-05-04T10-00-00", "Vendor Call", "scope: other-client\n")
    assert pp.run_program_backfill(gov_repo_path=gov, programs=["SI-RCA"]) == 0
    out = capsys.readouterr().out
    assert len(sent) == 1 and "Design Sync" in sent[0] and "Vendor Call" not in sent[0]
    assert "Scope-skipped (non-siemens) files: 1" in out


def test_tags_sidecar_loaded_once_per_run(workcall, gov, sent, monkeypatch):
    for i in range(3):
        _analyzed(workcall, f"2026-05-0{i + 1}T09-00-00", f"Sync {i}")
    calls = []
    real = file_tags.load_strict
    monkeypatch.setattr(file_tags, "load_strict", lambda: calls.append(1) or real())
    monkeypatch.setattr(file_tags, "load", lambda: calls.append("lenient") or {})
    pp.run_program_pulse(gov_repo_path=gov)
    assert calls == [1]  # strict, once; never the lenient loader


def test_pulse_aborts_without_writing_on_unreadable_sidecar(workcall, gov, sent, capsys):
    _analyzed(workcall, "2026-05-04T09-00-00", "Design Sync")
    workcall.config.file_tags_path.write_text("{not json", encoding="utf-8")
    before = (gov / "SI-RCA" / "STATUS.md").read_text(encoding="utf-8")
    assert pp.run_program_pulse(gov_repo_path=gov) == 1
    assert sent == []
    assert (gov / "SI-RCA" / "STATUS.md").read_text(encoding="utf-8") == before
    assert "file-tags store" in capsys.readouterr().err


def test_backfill_aborts_on_unreadable_sidecar(workcall, gov, sent, capsys):
    _analyzed(workcall, "2026-05-04T09-00-00", "Design Sync")
    workcall.config.file_tags_path.write_text("{not json", encoding="utf-8")
    assert pp.run_program_pulse(gov_repo_path=gov, backfill=True) == 1
    assert sent == []
    assert "file-tags store" in capsys.readouterr().err
