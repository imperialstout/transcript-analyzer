"""Plaud recording metadata: true start time for calendar matching (Phase 5).

Synthetic stdout and a tmp manifest only -- no network, no real CLI.
"""
import json
import subprocess
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import pytest

from analyzer import manifest, plaud_intake

REC_ID = "a" * 32
OTHER_ID = "b" * 32

FILE_STDOUT = """- Fetching file...

File Details:

  id:           {id}
  name:         07-29 Synthetic Weekly Sync
  created_at:   2026-07-29T14:04:10.250000
  start_at:     2026-07-29T14:04:10.250000
  duration:     1h02m05s
  serial_number: SN-0001
  audio:        available
  transcript:   available
  summary:      available
""".format(id=REC_ID)


def _cp(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["plaud"], returncode=returncode, stdout=stdout, stderr="")


def _set_manifest(w, entries: dict) -> None:
    w.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    w.manifest_path.write_text(json.dumps(entries), encoding="utf-8")


def _plaud_entry(source_filename: str, **extra) -> dict:
    return {"analyzed_at": "2026-07-29T15:00:00+00:00", "mode": "plaud-sync",
            "source_filename": source_filename, **extra}


# --- parsing -----------------------------------------------------------------

def test_parse_file_details_ok():
    meta = plaud_intake._parse_file_details(FILE_STDOUT)
    assert meta == {"start_at": "2026-07-29T14:04:10.250000+00:00", "duration_secs": 3725}


def test_parse_accepts_z_suffix_and_offset_normalized_to_utc():
    out = "  start_at:     2026-07-29T14:04:10Z\n  duration:     5m\n"
    assert plaud_intake._parse_file_details(out)["start_at"] == "2026-07-29T14:04:10+00:00"
    out = "  start_at:     2026-07-29T16:04:10+02:00\n"
    assert plaud_intake._parse_file_details(out)["start_at"] == "2026-07-29T14:04:10+00:00"


@pytest.mark.parametrize("stdout", ["", "garbage\nnot key values\n", "  start_at:     not-a-date\n  duration: 5m\n"])
def test_parse_malformed_returns_none(stdout):
    assert plaud_intake._parse_file_details(stdout) is None


def test_parse_missing_start_at_returns_none():
    assert plaud_intake._parse_file_details("  duration:     5m\n  id: x\n") is None


def test_parse_missing_or_bad_duration_gives_none_duration():
    out = "  start_at:     2026-07-29T14:04:10\n"
    assert plaud_intake._parse_file_details(out) == {"start_at": "2026-07-29T14:04:10+00:00", "duration_secs": None}
    out = "  start_at:     2026-07-29T14:04:10\n  duration:     unknown\n"
    assert plaud_intake._parse_file_details(out)["duration_secs"] is None


# --- recording_meta (subprocess stubbed) --------------------------------------

def test_recording_meta_ok(monkeypatch):
    calls = []

    def fake_run(args, plaud_bin, timeout=30):
        calls.append((args, plaud_bin))
        return _cp(FILE_STDOUT)

    monkeypatch.setattr(plaud_intake, "_run", fake_run)
    meta = plaud_intake.recording_meta(REC_ID, plaud_bin="plaud-x")
    assert meta == {"start_at": "2026-07-29T14:04:10.250000+00:00", "duration_secs": 3725}
    assert calls == [(["file", REC_ID], "plaud-x")]


@pytest.mark.parametrize("failure", ["nonzero", "timeout", "oserror", "garbage"])
def test_recording_meta_never_raises(monkeypatch, failure):
    def fake_run(args, plaud_bin, timeout=30):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd="plaud", timeout=30)
        if failure == "oserror":
            raise FileNotFoundError("plaud")
        if failure == "nonzero":
            return _cp("✗ [NOT_FOUND] File not found: x\n", returncode=1)
        return _cp("nothing useful here")

    monkeypatch.setattr(plaud_intake, "_run", fake_run)
    assert plaud_intake.recording_meta(REC_ID) is None


# --- manifest recording at download time -----------------------------------------

def test_record_plaud_sync_stores_meta_and_preserves_fields(workcall):
    entry = manifest.record_plaud_sync(
        f"plaud:{REC_ID}", source_filename="f.txt",
        start_at="2026-07-29T14:04:10+00:00", duration_secs=120,
    )
    stored = workcall.manifest()[f"plaud:{REC_ID}"]
    assert stored == entry
    assert stored["mode"] == "plaud-sync" and stored["source_filename"] == "f.txt"
    assert stored["start_at"] == "2026-07-29T14:04:10+00:00" and stored["duration_secs"] == 120


def test_record_plaud_sync_without_meta_keeps_old_shape(workcall):
    entry = manifest.record_plaud_sync(f"plaud:{REC_ID}", source_filename="f.txt")
    assert set(entry) == {"analyzed_at", "mode", "source_filename"}


def test_sync_records_start_and_duration(workcall, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _b: "/bin/plaud")
    row = f"{REC_ID}  07-29 Synthetic Weekly Sync  2026-07-29  1h02m05s\n"

    def fake_run(args, plaud_bin, timeout=30):
        if args[0] == "recent":
            return _cp(row)
        if args[0] == "transcript":
            Path(args[3]).write_text("hello", encoding="utf-8")
            return _cp("")
        if args[0] == "file":
            return _cp(FILE_STDOUT)
        raise AssertionError(args)

    monkeypatch.setattr(plaud_intake, "_run", fake_run)
    assert plaud_intake.sync(days=1) == 1
    stored = workcall.manifest()[f"plaud:{REC_ID}"]
    assert stored["source_filename"] == "2026-07-29 - 07-29 Synthetic Weekly Sync - 2026-07-29.txt"
    assert stored["start_at"] == "2026-07-29T14:04:10.250000+00:00"
    assert stored["duration_secs"] == 3725


def test_sync_still_records_when_meta_unavailable(workcall, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _b: "/bin/plaud")
    row = f"{REC_ID}  07-29 Synthetic Weekly Sync  2026-07-29  1h02m05s\n"

    def fake_run(args, plaud_bin, timeout=30):
        if args[0] == "recent":
            return _cp(row)
        if args[0] == "transcript":
            Path(args[3]).write_text("hello", encoding="utf-8")
            return _cp("")
        return _cp("boom", returncode=1)

    monkeypatch.setattr(plaud_intake, "_run", fake_run)
    assert plaud_intake.sync(days=1) == 1
    stored = workcall.manifest()[f"plaud:{REC_ID}"]
    assert "start_at" not in stored
    # Falls back to the duration the listing already gave us.
    assert stored["duration_secs"] == 3725


# --- reverse lookup ---------------------------------------------------------------

def test_recording_id_for_source_exact_and_casefold(workcall):
    _set_manifest(workcall, {
        f"plaud:{REC_ID}": _plaud_entry("2026-07-29 - Weekly Sync - 2026-07-29.txt"),
        f"plaud:{OTHER_ID}": _plaud_entry("2026-07-30 - Other - 2026-07-30.txt"),
        "2026-07-29 - Weekly Sync - 2026-07-29.txt": {"mode": "transcript"},
    })
    assert plaud_intake.recording_id_for_source("2026-07-29 - Weekly Sync - 2026-07-29.txt") == REC_ID
    assert plaud_intake.recording_id_for_source("2026-07-29 - WEEKLY SYNC - 2026-07-29.TXT") == REC_ID
    assert plaud_intake.recording_id_for_source("2026-07-31 - Nope - 2026-07-31.txt") is None


def test_recording_id_for_source_nfc_nfd(workcall):
    nfc = unicodedata.normalize("NFC", "2026-07-29 - Réunion hebdomadaire - 2026-07-29.txt")
    nfd = unicodedata.normalize("NFD", nfc)
    assert nfc != nfd
    _set_manifest(workcall, {f"plaud:{REC_ID}": _plaud_entry(nfc)})
    assert plaud_intake.recording_id_for_source(nfd) == REC_ID
    _set_manifest(workcall, {f"plaud:{REC_ID}": _plaud_entry(nfd)})
    assert plaud_intake.recording_id_for_source(nfc) == REC_ID


def test_recording_id_for_source_ignores_empty_and_non_plaud(workcall):
    _set_manifest(workcall, {
        f"plaud:{REC_ID}": _plaud_entry(""),          # too-short recording: no file
        "not-plaud-key": _plaud_entry("x.txt"),
        f"plaud:{OTHER_ID}": "legacy-non-dict",
    })
    assert plaud_intake.recording_id_for_source("") is None
    assert plaud_intake.recording_id_for_source("x.txt") is None


# --- start_for_source ---------------------------------------------------------------

def test_start_for_source_from_manifest_no_cli(workcall, monkeypatch):
    _set_manifest(workcall, {f"plaud:{REC_ID}": _plaud_entry(
        "f.txt", start_at="2026-07-29T14:04:10.250000+00:00", duration_secs=3725)})

    def boom(*a, **k):
        raise AssertionError("CLI must not be called")

    monkeypatch.setattr(plaud_intake, "_run", boom)
    start, dur = plaud_intake.start_for_source("f.txt", fetch_if_missing=True)
    assert start == datetime(2026, 7, 29, 14, 4, 10, 250000, tzinfo=timezone.utc)
    assert dur == 3725


def test_start_for_source_old_entry_without_fields_no_fetch(workcall, monkeypatch):
    _set_manifest(workcall, {f"plaud:{REC_ID}": _plaud_entry("f.txt")})
    monkeypatch.setattr(plaud_intake, "_run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no CLI")))
    assert plaud_intake.start_for_source("f.txt") == (None, None)
    assert plaud_intake.start_for_source("f.txt", fetch_if_missing=False) == (None, None)


def test_start_for_source_unknown_source(workcall):
    _set_manifest(workcall, {})
    assert plaud_intake.start_for_source("f.txt", fetch_if_missing=True) == (None, None)


def test_start_for_source_fetch_writes_back_and_preserves_entry(workcall, monkeypatch):
    original = _plaud_entry("f.txt")
    _set_manifest(workcall, {f"plaud:{REC_ID}": original, "other.txt": {"mode": "transcript"}})
    monkeypatch.setattr(plaud_intake, "_run", lambda args, b, timeout=30: _cp(FILE_STDOUT))

    start, dur = plaud_intake.start_for_source("f.txt", fetch_if_missing=True)
    assert start == datetime(2026, 7, 29, 14, 4, 10, 250000, tzinfo=timezone.utc)
    assert dur == 3725
    stored = workcall.manifest()
    assert stored[f"plaud:{REC_ID}"] == {**original, "start_at": "2026-07-29T14:04:10.250000+00:00",
                                         "duration_secs": 3725}
    assert stored["other.txt"] == {"mode": "transcript"}

    # Second call is served from the manifest, no CLI.
    monkeypatch.setattr(plaud_intake, "_run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no CLI")))
    assert plaud_intake.start_for_source("f.txt", fetch_if_missing=True) == (start, 3725)


def test_start_for_source_fetch_failure_leaves_manifest_untouched(workcall, monkeypatch):
    original = _plaud_entry("f.txt")
    _set_manifest(workcall, {f"plaud:{REC_ID}": original})
    monkeypatch.setattr(plaud_intake, "_run", lambda args, b, timeout=30: _cp("x", returncode=1))
    assert plaud_intake.start_for_source("f.txt", fetch_if_missing=True) == (None, None)
    assert workcall.manifest() == {f"plaud:{REC_ID}": original}


def test_start_for_source_corrupt_stored_start_is_none(workcall):
    _set_manifest(workcall, {f"plaud:{REC_ID}": _plaud_entry("f.txt", start_at="garbage", duration_secs=60)})
    assert plaud_intake.start_for_source("f.txt") == (None, 60)
