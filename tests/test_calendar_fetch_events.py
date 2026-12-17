"""calendar_reader.fetch_events: raw lookup that reports why it returned nothing."""
import json
import subprocess
import sys
from datetime import date
from types import SimpleNamespace

import pytest

from analyzer import calendar_reader as cr

D1 = date(2026, 12, 14)
D2 = date(2026, 12, 15)


def _raw(**kw):
    base = {
        "title": "Synthetic Weekly Sync",
        "start": "10:00", "end": "11:00",
        "start_iso": "2026-12-14T10:00:00-05:00",
        "end_iso": "2026-12-14T11:00:00-05:00",
        "calendar": "Work", "all_day": False,
        "attendees": ["Alex Example", "pat@example.test"],
        "location": "",
    }
    base.update(kw)
    return base


def _stub(monkeypatch, *, stdout="", stderr="", returncode=0, raises=None, exists=True):
    monkeypatch.setattr(cr, "_BINARY", SimpleNamespace(exists=lambda: exists, __str__=lambda s: "/x/calendar_fetch"))

    def fake_run(cmd, **kw):
        if raises:
            raise raises
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    monkeypatch.setattr(cr.subprocess, "run", fake_run)


def test_ok_new_format(monkeypatch):
    raw = _raw(
        event_id="evt-1", organizer="Alex Example", source="Example Corp",
        calendar_type="exchange",
        attendee_details=[
            {"name": "Alex Example", "email": "alex@example.test", "status": "accepted",
             "role": "chair", "is_self": False},
            {"name": "Me", "email": "me@example.test", "status": "pending",
             "role": "required", "is_self": True},
        ],
    )
    _stub(monkeypatch, stdout=json.dumps([raw]))
    res = cr.fetch_events(D1, D2)
    assert res.status == "ok"
    ev = res.events[0]
    assert (ev.event_id, ev.organizer, ev.source, ev.calendar_type) == (
        "evt-1", "Alex Example", "Example Corp", "exchange")
    assert ev.attendee_details[0] == cr.AttendeeDetail(
        name="Alex Example", email="alex@example.test", status="accepted",
        role="chair", is_self=False)
    assert ev.attendee_details[1].is_self is True
    assert ev.attendees == ["Alex Example", "pat@example.test"]


def test_old_format_synthesizes_details(monkeypatch):
    _stub(monkeypatch, stdout=json.dumps([_raw()]))
    res = cr.fetch_events(D1, D2)
    assert res.status == "ok"
    ev = res.events[0]
    assert ev.event_id == "" and ev.organizer == "" and ev.source == ""
    assert ev.attendee_details == [
        cr.AttendeeDetail(name="Alex Example", email="", status="unknown", role="", is_self=False),
        cr.AttendeeDetail(name="", email="pat@example.test", status="unknown", role="", is_self=False),
    ]


def test_all_day_dropped_but_short_and_noise_kept(monkeypatch):
    rows = [
        _raw(title="Company Holiday", all_day=True),
        _raw(title="Quick ping", start_iso="2026-12-14T10:00:00-05:00",
             end_iso="2026-12-14T10:10:00-05:00"),
        _raw(title="Lunch block"),
        _raw(title="Mixed", calendar="Birthdays"),
    ]
    _stub(monkeypatch, stdout=json.dumps(rows))
    res = cr.fetch_events(D1, D2)
    assert [e.title for e in res.events] == ["Quick ping", "Lunch block", "Mixed"]
    assert not any(e.prep_worthy or e.program_key for e in res.events)


def test_denied_marker_on_stderr(monkeypatch):
    _stub(monkeypatch, stderr="CALENDAR_ERROR: denied\n", returncode=2)
    res = cr.fetch_events(D1, D2)
    assert res.status == "denied" and res.events == []


def test_denied_marker_on_stdout_with_zero_exit(monkeypatch):
    _stub(monkeypatch, stdout="CALENDAR_ERROR: denied\n", returncode=0)
    assert cr.fetch_events(D1, D2).status == "denied"


def test_no_binary(monkeypatch):
    _stub(monkeypatch, exists=False)
    assert cr.fetch_events(D1, D2).status == "no_binary"


def test_oserror_is_no_binary(monkeypatch):
    _stub(monkeypatch, raises=FileNotFoundError("nope"))
    assert cr.fetch_events(D1, D2).status == "no_binary"


def test_timeout(monkeypatch):
    _stub(monkeypatch, raises=subprocess.TimeoutExpired(cmd="x", timeout=30))
    assert cr.fetch_events(D1, D2).status == "timeout"


def test_bad_json_is_error(monkeypatch):
    _stub(monkeypatch, stdout="{not json")
    res = cr.fetch_events(D1, D2)
    assert res.status == "error" and res.events == [] and res.detail


def test_non_list_json_is_error(monkeypatch):
    _stub(monkeypatch, stdout='{"a": 1}')
    assert cr.fetch_events(D1, D2).status == "error"


def test_nonzero_exit_is_error(monkeypatch):
    _stub(monkeypatch, stderr="boom", returncode=1)
    res = cr.fetch_events(D1, D2)
    assert res.status == "error" and "1" in res.detail


def test_empty_list_is_ok(monkeypatch):
    _stub(monkeypatch, stdout="[]")
    res = cr.fetch_events(D1, D2)
    assert res.status == "ok" and res.events == []


def test_fetch_range_unchanged(monkeypatch):
    rows = [
        _raw(title="Zeta Siemens RCA review", start="14:00", end="15:00"),
        _raw(title="Company Holiday", all_day=True),
        _raw(title="Quick ping", end_iso="2026-12-14T10:10:00-05:00"),
        _raw(title="Lunch block"),
        _raw(title="Alpha design board", start="09:00", end="10:00"),
    ]
    _stub(monkeypatch, stdout=json.dumps(rows))
    out = cr.fetch_range(D1, D2)
    assert [e.title for e in out] == ["Alpha design board", "Zeta Siemens RCA review"]
    assert all(e.prep_worthy for e in out)


@pytest.mark.parametrize("kw", [
    {"exists": False},
    {"raises": subprocess.TimeoutExpired(cmd="x", timeout=30)},
    {"stderr": "CALENDAR_ERROR: denied", "returncode": 2},
    {"stdout": "not json"},
    {"stdout": ""},
])
def test_fetch_range_still_empty_on_any_failure(monkeypatch, kw):
    _stub(monkeypatch, **kw)
    assert cr.fetch_range(D1, D2) == []


def test_calendar_probe_prints_aggregates_only(monkeypatch, capsys):
    rows = [
        _raw(title="SECRET TITLE", attendees=["Hidden Person"], calendar="Work",
             source="Example Corp", calendar_type="exchange"),
        _raw(title="Other", calendar="Work", source="Example Corp", calendar_type="exchange"),
        _raw(title="Third", calendar="Personal", source="iCloud", calendar_type="calDAV"),
    ]
    _stub(monkeypatch, stdout=json.dumps(rows))
    monkeypatch.setattr(sys, "argv", ["analyzer", "calendar-probe", "--days", "2"])
    rc = cr.probe_main(["--days", "2"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "status: ok" in out and "events: 3" in out
    assert "Work" in out and "Example Corp" in out and "exchange" in out
    assert "SECRET TITLE" not in out and "Hidden Person" not in out


def test_calendar_probe_reports_denied(monkeypatch, capsys):
    _stub(monkeypatch, stderr="CALENDAR_ERROR: denied", returncode=2)
    rc = cr.probe_main([])
    out = capsys.readouterr().out
    assert "status: denied" in out
    assert rc != 0


def test_probe_records_source_and_quiet_ok(monkeypatch, capsys, tmp_path):
    from analyzer import calendar_health as ch
    monkeypatch.setattr(ch, "_HEALTH_PATH", tmp_path / "h.json")
    _stub(monkeypatch, stdout=json.dumps([_raw()]))
    assert cr.probe_main(["--days", "0", "--source", "launchd", "--quiet-ok"]) == 0
    assert capsys.readouterr().out == ""
    d = ch.load()
    assert d["probes"]["launchd"]["status"] == "ok" and d["query"] is None

    _stub(monkeypatch, stderr="CALENDAR_ERROR: denied", returncode=2)
    assert cr.probe_main(["--source", "launchd", "--quiet-ok"]) != 0
    assert "status: denied" in capsys.readouterr().out
    assert ch.load()["probes"]["launchd"]["status"] == "denied"
