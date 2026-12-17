"""analyzer/calendar_health.py: calendar health signal (synthetic data only)."""
import json

import pytest

from analyzer import calendar_health as ch


@pytest.fixture
def hp(tmp_path):
    return tmp_path / "state" / "calendar-health.json"


def test_never_queried(hp):
    s = ch.summary(ch.load(hp))
    assert s["level"] == "unknown" and "never queried" in s["line"]


def test_ok_records_events_and_resets_streak(hp):
    ch.record("denied", source="resolver", files_waiting=3, path=hp, now="2026-12-17T10:00:00Z")
    ch.record("ok", source="resolver", events=42, files_waiting=3, path=hp, now="2026-12-17T11:00:00Z")
    d = ch.load(hp)
    assert d["fail_streak"] == 0 and d["last_ok_at"] == "2026-12-17T11:00:00Z"
    s = ch.summary(d)
    assert s["level"] == "ok" and "42 events" in s["line"]


def test_failure_counts_skipped_files_and_streak(hp):
    ch.record("denied", source="resolver", detail="calendar access not granted", files_waiting=5, path=hp)
    ch.record("denied", source="resolver", files_waiting=1, path=hp)
    s = ch.summary(ch.load(hp))
    assert s["level"] == "fail"
    assert "denied" in s["line"] and "1 file skipped" in s["line"] and "2 failures in a row" in s["line"]
    assert "Never succeeded" in s["line"] and "Privacy" in s["hint"]


def test_idle_does_not_mask_a_failure(hp):
    ch.record("timeout", source="resolver", files_waiting=4, path=hp, now="2026-12-17T10:00:00Z")
    ch.record(ch.IDLE, source="resolver", path=hp, now="2026-12-17T12:00:00Z")
    d = ch.load(hp)
    assert d["fail_streak"] == 1 and d["query"]["status"] == "timeout"
    s = ch.summary(d)
    assert s["level"] == "fail" and "4 files skipped" in s["line"]
    assert "nothing to resolve" in s["line"] and "12:00:00Z" in s["line"]


def test_idle_after_ok_is_distinguishable(hp):
    ch.record("ok", source="resolver", events=3, path=hp)
    ch.record(ch.IDLE, source="resolver", path=hp)
    s = ch.summary(ch.load(hp))
    assert s["level"] == "ok" and "nothing to resolve" in s["line"]


def test_history_is_capped(hp):
    for _ in range(ch.KEEP + 5):
        ch.record("ok", source="resolver", path=hp)
    assert len(ch.load(hp)["history"]) == ch.KEEP


def test_corrupt_or_odd_file_is_empty_not_fatal(hp):
    hp.parent.mkdir(parents=True)
    hp.write_text("{nope", encoding="utf-8")
    assert ch.load(hp)["query"] is None
    hp.write_text(json.dumps({"query": {"status": 5}, "fail_streak": "x", "history": "no"}), encoding="utf-8")
    d = ch.load(hp)
    assert d["query"] is None and d["fail_streak"] == 0 and d["history"] == []
    ch.record("ok", source="resolver", path=hp)          # recovers
    assert ch.load(hp)["query"]["status"] == "ok"


def test_record_never_raises_on_unwritable_path(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    ch.record("ok", source="resolver", path=blocker / "sub" / "h.json")


def test_no_names_or_titles_stored(hp):
    ch.record("error", source="resolver", detail="exit 1", files_waiting=2, path=hp)
    assert set(ch.load(hp)["query"]) == {"at", "status", "source", "events", "files_waiting", "files_skipped", "detail"}
