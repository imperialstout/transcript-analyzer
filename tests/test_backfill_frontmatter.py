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


# --- --scope-report -------------------------------------------------------------

from analyzer import program_pulse  # noqa: E402


def _scoped(workstream="SI RCA", meeting_type="working-session", participants="[Alice Example]",
            title=None, scope=None, body="Synthetic body.") -> str:
    lines = ["---", "meeting_date: 2026-12-08", f"participants: {participants}",
             f"workstream: {workstream}", f"meeting_type: {meeting_type}"]
    if title:
        lines.append(f"title: {title}")
    if scope:
        lines.append(f"scope: {scope}")
    return "\n".join(lines + ["---", "", body, ""])


def _name(title: str, stamp="2026-12-10T09-00-00") -> str:
    return f"{stamp} - {title} - 2026-12-08 [ANALYZED].txt"


def _overrides(workcall, mapping: dict) -> None:
    program_pulse._OVERRIDES_PATH.parent.mkdir(parents=True, exist_ok=True)
    program_pulse._OVERRIDES_PATH.write_text(json.dumps(mapping), encoding="utf-8")


def _scope_run(tmp_path, *argv) -> dict:
    return _run(tmp_path, "--scope-report", *argv)


def _fm(path: Path) -> dict:
    return frontmatter.parse(path.read_text(encoding="utf-8"))[0]


def _names(rows) -> list[str]:
    return sorted(r["file"] for r in rows)


def test_scope_report_lists_practice_one_on_one_and_apply_stamps(workcall, tmp_path):
    f = _put(workcall.analyzed / _name("Weekly Check-in"),
             _scoped(meeting_type="1:1", participants="[Alice Example, Tayo Sample]"))

    dry = _scope_run(tmp_path)

    assert dry["mode"] == "dry-run"
    (row,) = dry["scope_internal"]
    assert row["file"] == f.name
    assert row["reason"] == "practice 1:1"
    assert "scope" not in _fm(f)

    applied = _scope_run(tmp_path, "--apply")

    assert applied["mode"] == "apply"
    assert applied["counts"]["stamped"] == 1
    meta = _fm(f)
    assert (meta["scope"], meta["scope_source"]) == ("internal", "rules")


def test_scope_apply_second_run_is_noop(workcall, tmp_path):
    f = _put(workcall.analyzed / _name("Tune-In Session"), _scoped())
    _scope_run(tmp_path, "--apply")
    after_first = f.read_bytes()

    second = _scope_run(tmp_path, "--apply")

    assert second["scope_internal"] == []
    assert second["counts"]["stamped"] == 0
    assert second["counts"]["existing_scope"] == 1
    assert f.read_bytes() == after_first


def test_scope_reasons_cover_override_admin_title_and_practice_title(workcall, tmp_path):
    ov = _put(workcall.analyzed / _name("Budget Chat"), _scoped())
    adm = _put(workcall.analyzed / _name("Tune-In Session", "2026-12-10T09-00-01"), _scoped())
    tayo = _put(workcall.analyzed / _name("Tayo Sync", "2026-12-10T09-00-02"), _scoped())
    _overrides(workcall, {ov.name: "_admin"})

    report = _scope_run(tmp_path)

    reasons = {r["file"]: r["reason"] for r in report["scope_internal"]}
    assert reasons == {ov.name: "override", adm.name: "admin title", tayo.name: "practice title"}


def test_workstream_internal_only_goes_to_review_list_and_is_not_stamped(workcall, tmp_path):
    plain = _put(workcall.analyzed / _name("Program Sync"), _scoped(workstream="internal"))
    quoted = _put(workcall.analyzed / _name("Other Sync", "2026-12-10T09-00-01"),
                  _scoped(workstream='"Internal"'))
    siemens = _put(workcall.analyzed / _name("Design Sync", "2026-12-10T09-00-02"), _scoped())
    before = {p: p.read_bytes() for p in (plain, quoted, siemens)}

    report = _scope_run(tmp_path, "--apply")

    assert _names(report["review_workstream_internal"]) == sorted([plain.name, quoted.name])
    assert report["scope_internal"] == []
    assert report["counts"]["stamped"] == 0
    assert {p: p.read_bytes() for p in before} == before


def test_existing_scope_is_counted_and_never_overwritten(workcall, tmp_path):
    pers = _put(workcall.analyzed / _name("Career Chat"), _scoped(scope="personal"))
    other = _put(workcall.analyzed / _name("Other Client Call", "2026-12-10T09-00-01"),
                 _scoped(scope="other-client"))
    before = {pers: pers.read_bytes(), other: other.read_bytes()}

    report = _scope_run(tmp_path, "--apply")

    assert report["counts"]["existing_scope"] == 2
    assert report["existing_scope"]["by_value"] == {"other-client": 1, "personal": 1}
    assert report["conflicts"] == []
    assert {p: p.read_bytes() for p in before} == before


def test_frontmatter_scope_vs_rules_is_a_conflict_and_not_stamped(workcall, tmp_path):
    f = _put(workcall.analyzed / _name("Weekly Check-in"),
             _scoped(meeting_type="1:1", participants="[Tayo Sample]", scope="personal"))
    g = _put(workcall.analyzed / _name("Tune-In Session", "2026-12-10T09-00-01"),
             _scoped(scope="siemens"))
    agree = _put(workcall.analyzed / _name("Tayo Sync", "2026-12-10T09-00-02"),
                 _scoped(scope="internal"))
    before = {p: p.read_bytes() for p in (f, g, agree)}

    report = _scope_run(tmp_path, "--apply")

    assert _names(report["conflicts"]) == sorted([f.name, g.name])
    by_file = {c["file"]: c for c in report["conflicts"]}
    assert (by_file[f.name]["frontmatter_scope"], by_file[f.name]["other_scope"]) == ("personal", "internal")
    assert report["counts"]["stamped"] == 0
    assert {p: p.read_bytes() for p in before} == before


def test_manual_scope_disagreeing_with_frontmatter_is_a_conflict(workcall, tmp_path):
    from analyzer import file_tags

    f = _put(workcall.analyzed / _name("Design Sync"), _scoped(scope="siemens"))
    meta_aid = file_tags.analysis_id("Design Sync 2026-12-08.txt")
    f.write_text(frontmatter.set_fields(f.read_text(encoding="utf-8"), analysis_id=meta_aid),
                 encoding="utf-8")
    file_tags.set(meta_aid, scope="other-client")

    report = _scope_run(tmp_path)

    (c,) = report["conflicts"]
    assert (c["frontmatter_scope"], c["other_scope"], c["other_source"]) == ("siemens", "other-client", "manual")


def test_override_vs_rules_conflict_is_flagged_and_not_stamped(workcall, tmp_path):
    f = _put(workcall.analyzed / _name("Tune-In Session"), _scoped())
    ok = _put(workcall.analyzed / _name("Tayo Sync", "2026-12-10T09-00-01"), _scoped())
    _overrides(workcall, {f.name: "SI-RCA", ok.name: ""})
    before = f.read_bytes()

    report = _scope_run(tmp_path, "--apply")

    (c,) = report["override_conflicts"]
    assert (c["file"], c["override"]) == (f.name, "SI-RCA")
    assert f.name not in _names(report["scope_internal"])
    assert f.read_bytes() == before
    assert "scope" in _fm(ok) and _fm(ok)["scope"] == "internal"


def test_personal_folder_is_indexed_and_never_stamped_by_scope_apply(workcall, tmp_path):
    p = _put(workcall.analyzed / "_Personal" / _name("Tayo Career Chat"), _scoped())
    assert bf._nfc(p.name) in bf._index_analyses(workcall.analyzed)
    before = p.read_bytes()

    report = _scope_run(tmp_path, "--apply")

    assert report["counts"]["personal_path"] == 1
    assert report["scope_internal"] == []
    assert p.read_bytes() == before


def test_phase1_stamps_a_personal_manifest_entry(workcall, tmp_path):
    p = _put(workcall.analyzed / "_Personal" / OUT, _analysis("2026-12-08"))
    _manifest(workcall, {KEY: _entry(OUT)})

    report = _run(tmp_path, "--apply")

    assert report["counts"]["missing"] == 0
    assert report["counts"]["would_stamp"] == 1
    assert _fm(p)["source_file"] == KEY


def test_personal_synthesis_files_do_not_count_as_existing_pulses(workcall):
    pulse = "2026-12-09T18-00-00 - Daily Pulse - 2026-12-08 [DAILY PULSE].md"
    _put(workcall.analyzed / "_Personal" / pulse, "x")

    daily, _ = bf._synthesis_index(bf._index_analyses(workcall.analyzed))

    assert daily == {}


def test_scope_dry_run_writes_nothing(workcall, tmp_path):
    files = [
        _put(workcall.analyzed / _name("Tune-In Session"), _scoped()),
        _put(workcall.analyzed / _name("Program Sync", "2026-12-10T09-00-01"), _scoped(workstream="internal")),
        _put(workcall.analyzed / "_Personal" / _name("Career Chat"), _scoped()),
        _put(workcall.analyzed / "_Archive" / "2026-12" / _name("Tayo Sync"), _scoped()),
    ]
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}

    report = _scope_run(tmp_path)

    assert report["mode"] == "dry-run"
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files} == before
    assert not list(workcall.analyzed.rglob("*.tmp"))


def test_scope_apply_skips_files_without_a_block_and_reports_them(workcall, tmp_path):
    f = _put(workcall.analyzed / _name("Tune-In Session"), "Just prose, no frontmatter.\n")
    before = f.read_bytes()

    report = _scope_run(tmp_path, "--apply")

    assert [n["file"] for n in report["scope_internal_no_block"]] == [f.name]
    assert report["counts"]["stamped"] == 0
    assert report["counts"]["internal_no_block"] == 1
    assert f.read_bytes() == before


def test_scope_apply_failure_on_one_file_does_not_abort_others(workcall, tmp_path, monkeypatch):
    bad = _put(workcall.analyzed / _name("Tune-In Session"), _scoped())
    good = _put(workcall.analyzed / _name("Tayo Sync", "2026-12-10T09-00-01"), _scoped())
    real = bf.write_text

    def flaky(path, text):
        if Path(path) == bad:
            raise OSError("disk says no")
        return real(path, text)

    monkeypatch.setattr(bf, "write_text", flaky)

    report = _scope_run(tmp_path, "--apply")

    assert report["counts"]["errors"] == 1
    assert report["counts"]["stamped"] == 1
    assert report["errors"][0]["file"] == bad.name
    assert "scope" not in _fm(bad)
    assert _fm(good)["scope"] == "internal"


def test_scope_report_skips_shareable_and_synthesis_files(workcall, tmp_path):
    _put(workcall.analyzed / "x - Tune-In [SHAREABLE].txt", _scoped())
    _put(workcall.analyzed / "x - Daily Pulse [DAILY PULSE].md", _scoped())

    report = _scope_run(tmp_path, "--apply")

    assert report["counts"]["scanned"] == 0


def test_scope_report_needs_no_manifest_and_prints_sections(workcall, tmp_path, capsys):
    assert not workcall.manifest_path.exists()
    _put(workcall.analyzed / _name("Tune-In Session"), _scoped())
    _put(workcall.analyzed / _name("Program Sync", "2026-12-10T09-00-01"), _scoped(workstream="internal"))

    assert bf.main(["--scope-report"]) == 0

    out = capsys.readouterr().out
    for header in ("SCOPE REPORT (DRY-RUN)", "(A) PROPOSED scope: internal", "(B) REVIEW LIST",
                   "(C) EXISTING scope", "(D) CONFLICTS", "OVERRIDE-VS-RULES CONFLICTS", "(E) TOTALS"):
        assert header in out
    assert "Tune-In Session" in out and "admin title" in out
    assert "Program Sync" in out


def test_scope_report_refused_without_analyzed_dir(workcall, capsys):
    workcall.analyzed.rmdir()
    assert bf.main(["--scope-report"]) == 1
    assert "Analyzed" in capsys.readouterr().err
