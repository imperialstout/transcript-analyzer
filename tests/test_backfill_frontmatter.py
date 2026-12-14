import importlib.util
import json
import unicodedata
from pathlib import Path

import pytest

from analyzer import frontmatter, identity

_spec = importlib.util.spec_from_file_location(
    "backfill_frontmatter",
    Path(__file__).resolve().parent.parent / "bin" / "backfill_frontmatter.py",
)
bf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bf)


def _analysis(meeting_date: str, body: str = "Synthetic body.") -> str:
    return (
        f"---\nmeeting_date: {meeting_date}\nparticipants: [Alice Example]\n"
        f"workstream: SI RCA\nmeeting_type: working-session\n---\n\n{body}\n"
    )


def _manifest(workcall, entries: dict) -> None:
    workcall.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    workcall.manifest_path.write_text(json.dumps(entries), encoding="utf-8")


def _entry(output: str, mode="transcript", shareable: str | None = None) -> dict:
    e = {"mode": mode, "output_filename": output, "analyzed_at": "2026-12-10T09:00:00+00:00"}
    if shareable:
        e["shareable_filename"] = shareable
    return e


def _put(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _run(tmp_path, *argv) -> dict:
    out = tmp_path / "report.json"
    rc = bf.main([*argv, "--json", str(out)])
    assert rc == 0
    return json.loads(out.read_text(encoding="utf-8"))


KEY = "Design Sync 2026-12-08.txt"
OUT = "2026-12-10T09-00-00 - Design Sync - 2026-12-08 [ANALYZED].txt"
SHARE = "2026-12-10T09-00-00 - Design Sync - 2026-12-08 [SHAREABLE].txt"


def test_dry_run_is_default_and_changes_nothing(workcall, tmp_path):
    f = _put(workcall.analyzed / OUT, _analysis("2026-12-06"))
    s = _put(workcall.analyzed / SHARE, _analysis("2026-12-06"))
    _manifest(workcall, {KEY: _entry(OUT, shareable=SHARE)})
    before = (f.read_bytes(), s.read_bytes())

    report = _run(tmp_path)

    assert report["mode"] == "dry-run"
    assert report["counts"]["date_corrected"] == 1
    assert report["counts"]["shareable_touched"] == 1
    assert (f.read_bytes(), s.read_bytes()) == before
    assert not list(workcall.analyzed.rglob("*.tmp"))


def test_apply_stamps_root_archive_and_shareable(workcall, tmp_path):
    root = _put(workcall.analyzed / OUT, _analysis("2026-12-08"))
    share = _put(workcall.analyzed / SHARE, _analysis("2026-12-08"))
    arch_key = "Old Call 2026-11-10.txt"
    arch_out = "2026-11-12T09-00-00 - Old Call - 2026-11-10 [ANALYZED].txt"
    arch = _put(workcall.analyzed / "_Archive" / "2026-11" / arch_out, _analysis("2026-11-10"))
    _manifest(workcall, {KEY: _entry(OUT, shareable=SHARE), arch_key: _entry(arch_out)})

    report = _run(tmp_path, "--apply")

    assert report["mode"] == "apply"
    assert report["counts"]["would_stamp"] == 2
    assert report["counts"]["shareable_touched"] == 1
    for path, key in ((root, KEY), (share, KEY), (arch, arch_key)):
        meta, _ = frontmatter.parse(path.read_text(encoding="utf-8"))
        assert meta["source_file"] == key
        assert meta["analysis_id"]
    assert arch.parent.name == "2026-11"


def test_second_apply_is_idempotent(workcall, tmp_path):
    _put(workcall.analyzed / OUT, _analysis("2026-12-06"))
    _put(workcall.analyzed / SHARE, _analysis("2026-12-06"))
    _manifest(workcall, {KEY: _entry(OUT, shareable=SHARE)})

    first = _run(tmp_path, "--apply")
    assert first["counts"]["date_corrected"] == 1
    snapshot = {p: p.read_bytes() for p in workcall.analyzed.iterdir()}

    second = _run(tmp_path, "--apply")
    c = second["counts"]
    assert (c["would_stamp"], c["date_corrected"], c["shareable_touched"]) == (0, 0, 0)
    assert c["already_current"] == 1
    assert second["corrections"] == []
    assert {p: p.read_bytes() for p in workcall.analyzed.iterdir()} == snapshot


def test_date_correction_lists_old_new_and_week_labels(workcall, tmp_path):
    # 2026-12-06 is a Sunday (week of 2026-11-30); 2026-12-08 is Tuesday (week of 2026-12-07).
    _put(workcall.analyzed / OUT, _analysis("2026-12-06"))
    _manifest(workcall, {KEY: _entry(OUT)})

    report = _run(tmp_path)

    (row,) = report["corrections"]
    assert row["file"] == OUT
    assert (row["old_date"], row["new_date"]) == ("2026-12-06", "2026-12-08")
    assert row["day_changed"] is True
    assert (row["old_week"], row["new_week"]) == ("week of 2026-11-30", "week of 2026-12-07")
    assert row["week_changed"] is True


def test_same_week_correction_does_not_flag_week(workcall, tmp_path):
    _put(workcall.analyzed / OUT, _analysis("2026-12-07"))
    _manifest(workcall, {KEY: _entry(OUT)})

    report = _run(tmp_path)

    (row,) = report["corrections"]
    assert row["day_changed"] is True
    assert row["week_changed"] is False
    assert [r["command"] for r in report["suggested_reruns"]] == [
        "python -m analyzer synthesize --mode daily --date 2026-12-07",
        "python -m analyzer synthesize --mode daily --date 2026-12-08",
    ]


def test_notes_mode_is_not_date_reconciled(workcall, tmp_path):
    note_out = "2026-12-10T09-00-00 - Team Notes - 2026-12-08 [ANALYZED].md"
    f = _put(workcall.analyzed / note_out, _analysis("2026-12-06"))
    _manifest(workcall, {"Team Notes 2026-12-08.md": _entry(note_out, mode="notes")})

    report = _run(tmp_path, "--apply")

    assert report["counts"]["date_corrected"] == 0
    assert report["counts"]["would_stamp"] == 1
    meta, _ = frontmatter.parse(f.read_text(encoding="utf-8"))
    assert str(meta["meeting_date"]) == "2026-12-06"
    assert "meeting_date_model" not in meta


def test_missing_file_reported_not_error(workcall, tmp_path):
    _manifest(workcall, {KEY: _entry(OUT, shareable=SHARE)})

    report = _run(tmp_path)

    assert report["counts"]["missing"] == 2
    assert report["counts"]["errors"] == 0
    assert {m["file"] for m in report["missing"]} == {OUT, SHARE}


def test_nfd_filename_on_disk_matches_nfc_manifest(workcall, tmp_path):
    nfc_out = "2026-12-10T09-00-00 - Réunion hebdomadaire - 2026-12-08 [ANALYZED].txt"
    nfd_out = unicodedata.normalize("NFD", nfc_out)
    key = "Réunion hebdomadaire 2026-12-08.txt"
    f = _put(workcall.analyzed / nfd_out, _analysis("2026-12-08"))
    _manifest(workcall, {key: _entry(nfc_out)})

    report = _run(tmp_path, "--apply")

    assert report["counts"]["missing"] == 0
    assert report["counts"]["would_stamp"] == 1
    assert "source_file" in frontmatter.parse(f.read_text(encoding="utf-8"))[0]


def test_no_frontmatter_block_listed_and_untouched(workcall, tmp_path):
    f = _put(workcall.analyzed / OUT, "Just prose, no frontmatter block.\n")
    before = f.read_bytes()
    _manifest(workcall, {KEY: _entry(OUT)})

    report = _run(tmp_path, "--apply")

    assert report["counts"]["no_block"] == 1
    assert [n["file"] for n in report["no_block"]] == [OUT]
    assert f.read_bytes() == before


def test_archive_month_mismatch_reported_not_moved(workcall, tmp_path):
    f = _put(workcall.analyzed / "_Archive" / "2026-11" / OUT, _analysis("2026-11-30"))
    _manifest(workcall, {KEY: _entry(OUT)})

    report = _run(tmp_path, "--apply")

    (row,) = report["corrections"]
    assert row["archive_folder"] == "2026-11"
    assert row["archive_mismatch"] is True
    assert f.exists()
    assert not (workcall.analyzed / "_Archive" / "2026-12").exists()


def test_archive_month_match_not_flagged(workcall, tmp_path):
    _put(workcall.analyzed / "_Archive" / "2026-12" / OUT, _analysis("2026-12-01"))
    _manifest(workcall, {KEY: _entry(OUT)})

    (row,) = _run(tmp_path)["corrections"]
    assert row["archive_mismatch"] is False


def test_suggested_reruns_and_existing_pulse_crosscheck(workcall, tmp_path, capsys):
    _put(workcall.analyzed / OUT, _analysis("2026-12-06"))
    pulse = "2026-12-09T18-00-00 - Daily Pulse - 2026-12-08 [DAILY PULSE].md"
    delta = "2026-12-14T18-00-00 - Slack Delta - Week of 2026-12-07 [SLACK DELTA].md"
    _put(workcall.analyzed / pulse, "pulse")
    _put(workcall.analyzed / "_Archive" / "2026-12" / delta, "delta")
    _manifest(workcall, {KEY: _entry(OUT)})

    report = _run(tmp_path)

    (row,) = report["corrections"]
    assert row["pulses_new_day"] == [pulse]
    assert row["pulses_old_day"] == []
    assert row["weeklies_new_week"] == [delta]
    # Weekly window is Monday..anchor, so the anchor must be the week's Sunday.
    cmds = [r["command"] for r in report["suggested_reruns"]]
    assert cmds == [
        "python -m analyzer synthesize --mode daily --date 2026-12-06",
        "python -m analyzer synthesize --mode daily --date 2026-12-08",
        "python -m analyzer synthesize --mode weekly --date 2026-12-06",
        "python -m analyzer synthesize --mode weekly --date 2026-12-13",
    ]
    out = capsys.readouterr().out
    assert "SUGGESTED RE-RUNS" in out
    assert f"pulse exists ({pulse}) - re-run needed" in out
    assert "no pulse found" in out


def test_skips_plaud_and_synthesis_entries(workcall, tmp_path):
    _put(workcall.analyzed / OUT, _analysis("2026-12-08"))
    synth = "2026-12-09T18-00-00 - Daily Pulse - 2026-12-08 [DAILY PULSE].md"
    _put(workcall.analyzed / synth, "no frontmatter")
    _manifest(workcall, {
        KEY: _entry(OUT),
        "plaud:abc123": {"mode": "plaud-sync", "source_filename": "x.txt"},
        synth: _entry(synth, mode="synthesis"),
    })

    report = _run(tmp_path)

    assert report["counts"]["scanned"] == 1
    assert report["counts"]["no_block"] == 0


def test_stamp_exception_counted_and_run_continues(workcall, tmp_path, monkeypatch):
    out2 = "2026-12-10T10-00-00 - Other Call - 2026-12-09 [ANALYZED].txt"
    _put(workcall.analyzed / OUT, _analysis("2026-12-08"))
    _put(workcall.analyzed / out2, _analysis("2026-12-09"))
    _manifest(workcall, {KEY: _entry(OUT), "Other Call 2026-12-09.txt": _entry(out2)})
    real = identity.stamp

    def boom(text, key, **kw):
        if key == KEY:
            raise ValueError("boom")
        return real(text, key, **kw)

    monkeypatch.setattr(identity, "stamp", boom)

    report = _run(tmp_path, "--apply")

    assert report["counts"]["errors"] == 1
    assert report["counts"]["would_stamp"] == 1


def test_apply_never_writes_empty_content(workcall, tmp_path, monkeypatch):
    f = _put(workcall.analyzed / OUT, _analysis("2026-12-08"))
    before = f.read_bytes()
    _manifest(workcall, {KEY: _entry(OUT)})
    monkeypatch.setattr(
        identity, "stamp",
        lambda text, key, **kw: identity.StampResult("", True, False, None, None, True),
    )

    report = _run(tmp_path, "--apply")

    assert report["counts"]["errors"] == 1
    assert f.read_bytes() == before


def test_apply_refused_without_manifest_or_analyzed_dir(workcall, tmp_path, capsys):
    assert bf.main(["--apply"]) == 1
    assert "Manifest" in capsys.readouterr().err

    _manifest(workcall, {})
    workcall.analyzed.rmdir()
    assert bf.main(["--apply"]) == 1
    assert "Analyzed" in capsys.readouterr().err


def test_apply_and_dry_run_are_mutually_exclusive(workcall):
    with pytest.raises(SystemExit):
        bf.main(["--apply", "--dry-run"])
