"""Phase 2 scope handling in analyzer/timecard.py (synthetic fixtures only).

personal -> dropped; internal -> ROW_ADMIN; other-client -> its own non-client row;
siemens -> the pre-existing keyword logic, unchanged.
"""

from datetime import date, datetime

import pytest

from analyzer import calendar_reader, claude_cli, file_tags, program_pulse
from analyzer import timecard as tc

WED = date(2026, 6, 10)  # ISO week Mon 06-08 .. Fri 06-12


@pytest.fixture(autouse=True)
def _isolate(workcall, monkeypatch, tmp_path):
    """Hermetic CONFIG (sidecar under tmp_path), no program overrides, no calendar binary."""
    monkeypatch.setattr(program_pulse, "_OVERRIDES_PATH", tmp_path / "no-overrides.json")
    monkeypatch.setattr(calendar_reader, "fetch_range", lambda *a, **k: [])
    return workcall


@pytest.fixture
def compress_calls(monkeypatch):
    """Record every claude -p call the timecard makes; never shell out."""
    calls = []

    def fake(prompt, *, model, system=None, timeout=None):
        calls.append({"prompt": prompt, "system": system})
        return {"result": "did the work"}

    monkeypatch.setattr(claude_cli, "run_claude_p", fake)
    return calls


def _write(analyzed, title, scope=None, workstream="SI RCA", extra="", stamp="2026-06-10T09-00-00"):
    fm = ["---", "meeting_date: 2026-06-10", f"workstream: {workstream}", "meeting_type: sync"]
    if scope:
        fm.append(f"scope: {scope}")
    if extra:
        fm.append(extra.rstrip("\n"))
    fm += ["---", "", f"Body for {title}."]
    p = analyzed / f"{stamp} - {title} - 2026-06-10 [ANALYZED].txt"
    p.write_text("\n".join(fm), encoding="utf-8")
    return p


def _row(path, **kw):
    return tc._classify(tc._parse_meta(path), **kw)


# ---- constants -------------------------------------------------------------


def test_new_row_is_defined_and_not_a_client_row():
    assert tc.ROW_OTHER_CLIENT == "Other Client / Non-Siemens Presales"
    assert tc.ROW_OTHER_CLIENT in tc._ALL_ROWS
    assert tc.ROW_OTHER_CLIENT not in tc._CLIENT_ROWS
    assert tc.ROW_OTHER_CLIENT != tc.ROW_PRESALES


# ---- _classify -------------------------------------------------------------


def test_internal_frontmatter_goes_to_admin(workcall):
    p = _write(workcall.analyzed, "Quarterly Roadmap", scope="internal", workstream="DI-SW")
    assert _row(p) == tc.ROW_ADMIN


def test_other_client_goes_to_its_own_row_even_with_presales_signals(workcall):
    p = _write(workcall.analyzed, "Energy Discovery", scope="other-client", workstream="Energy")
    assert _row(p) == tc.ROW_OTHER_CLIENT


def test_personal_is_skipped(workcall):
    p = _write(workcall.analyzed, "Dentist Call", scope="personal")
    assert _row(p) is None


def test_personal_via_path_is_skipped(workcall):
    d = workcall.analyzed / "_Personal"
    d.mkdir()
    assert _row(_write(d, "Dentist Call")) is None


def test_sidecar_manual_override_is_respected(workcall):
    up = _write(workcall.analyzed, "Alpha Sync", scope="siemens", extra="analysis_id: aid-up")
    gone = _write(workcall.analyzed, "Beta Sync", scope="siemens", extra="analysis_id: aid-gone",
                  stamp="2026-06-10T09-00-01")
    oc = _write(workcall.analyzed, "Gamma Sync", scope="siemens", extra="analysis_id: aid-oc",
                stamp="2026-06-10T09-00-02")
    file_tags.set("aid-up", scope="internal")
    file_tags.set("aid-gone", scope="personal")
    file_tags.set("aid-oc", scope="other-client")
    assert _row(up) == tc.ROW_ADMIN
    assert _row(gone) is None
    assert _row(oc) == tc.ROW_OTHER_CLIENT


def test_explicit_tags_argument_is_used_instead_of_the_sidecar(workcall, monkeypatch):
    p = _write(workcall.analyzed, "Alpha Sync", scope="siemens", extra="analysis_id: aid-x")
    monkeypatch.setattr(file_tags, "load", lambda: pytest.fail("sidecar must not be re-read"))
    assert _row(p, tags={"aid-x": {"scope": "other-client"}}) == tc.ROW_OTHER_CLIENT


def test_siemens_and_unscoped_files_use_existing_logic(workcall):
    explicit = _write(workcall.analyzed, "Weekly Sync", scope="siemens", workstream="DI-SW")
    unscoped = _write(workcall.analyzed, "Healthineers Discovery", workstream="", stamp="2026-06-10T09-00-01")
    fallback = _write(workcall.analyzed, "Hana Alignment", workstream="cross-stream", stamp="2026-06-10T09-00-02")
    assert _row(explicit) == tc.ROW_DISW
    assert _row(unscoped) == tc.ROW_PRESALES
    assert _row(fallback) == tc.ROW_Z_PROJECT


def test_rules_derived_internal_does_not_outrank_existing_priority(workcall):
    # Existing order puts DISW before the admin title keywords; the scope pre-check
    # only honours explicit scopes, so a rules-derived "internal" must not reroute this.
    p = _write(workcall.analyzed, "Energy Billing Tune-In", workstream="")
    assert _row(p) == tc.ROW_DISW


def test_calendar_stub_path_is_unchanged_and_never_touches_the_sidecar(monkeypatch):
    monkeypatch.setattr(file_tags, "load", lambda: pytest.fail("calendar stubs must not read the sidecar"))
    ev = calendar_reader.CalendarEvent(
        title="Healthineers Discovery",
        start=datetime(2026, 6, 10, 9, 0),
        end=datetime(2026, 6, 10, 10, 0),
        start_str="09:00",
        end_str="10:00",
        calendar="Work",
        all_day=False,
    )
    assert tc._classify_calendar_event(ev) == tc.ROW_PRESALES


# ---- run_timecard ----------------------------------------------------------


def test_run_timecard_routes_by_scope_and_never_summarizes_personal(workcall, compress_calls, capsys):
    a = workcall.analyzed
    _write(a, "Design Sync", scope="siemens", stamp="2026-06-10T09-00-00")
    _write(a, "Staff Meeting", scope="internal", stamp="2026-06-10T09-00-01")
    _write(a, "Acme Discovery", scope="other-client", stamp="2026-06-10T09-00-02")
    _write(a, "Dentist Callback", scope="personal", stamp="2026-06-10T09-00-03")

    assert tc.run_timecard(WED) == 0
    out = capsys.readouterr().out

    assert f"[{tc.ROW_Z_PROJECT}] 2026-06-10 — Design Sync" in out
    assert f"[{tc.ROW_ADMIN}] 2026-06-10 — Staff Meeting" in out
    assert f"[{tc.ROW_OTHER_CLIENT}] 2026-06-10 — Acme Discovery" in out
    assert "Dentist" not in out
    assert not any("Dentist" in c["prompt"] for c in compress_calls)
    assert any("Acme Discovery" in c["prompt"] for c in compress_calls)
    assert f"## {tc.ROW_OTHER_CLIENT}" in out


def test_other_client_row_is_omitted_when_the_week_has_none(workcall, compress_calls, capsys):
    _write(workcall.analyzed, "Design Sync", scope="siemens")
    tc.run_timecard(WED)
    assert tc.ROW_OTHER_CLIENT not in capsys.readouterr().out


def test_other_client_cell_uses_the_internal_style_prompt(workcall, compress_calls, capsys):
    _write(workcall.analyzed, "Acme Discovery", scope="other-client")
    tc.run_timecard(WED)
    capsys.readouterr()
    assert len(compress_calls) == 1
    assert tc._COMPRESS_SYSTEM_INTERNAL in compress_calls[0]["system"]
    assert tc._COMPRESS_SYSTEM_CLIENT not in compress_calls[0]["system"]


def test_run_timecard_with_only_personal_files_has_nothing_to_compile(workcall, compress_calls, capsys):
    _write(workcall.analyzed, "Dentist Callback", scope="personal")
    assert tc.run_timecard(WED) == 0
    assert "nothing to compile" in capsys.readouterr().out
    assert compress_calls == []


def test_run_timecard_applies_sidecar_override(workcall, compress_calls, capsys):
    _write(workcall.analyzed, "Design Sync", scope="siemens", extra="analysis_id: aid-1")
    file_tags.set("aid-1", scope="personal")
    tc.run_timecard(WED)
    assert "Design Sync" not in capsys.readouterr().out
    assert compress_calls == []


def test_run_timecard_loads_the_sidecar_once(workcall, compress_calls, monkeypatch, capsys):
    for i in range(3):
        _write(workcall.analyzed, f"Sync {i}", scope="siemens", extra=f"analysis_id: a{i}",
               stamp=f"2026-06-10T09-00-0{i}")
    real, calls = file_tags.load, []
    monkeypatch.setattr(file_tags, "load", lambda: calls.append(1) or real())
    tc.run_timecard(WED)
    assert len(calls) == 1


def test_calendar_event_matching_a_personal_analysis_is_consumed_not_stubbed(
    workcall, compress_calls, monkeypatch, capsys
):
    # Without suppression the event would become a cal-only stub, leaking the
    # personal meeting's title/duration onto the timecard.
    _write(workcall.analyzed, "Design Sync", scope="siemens")
    _write(workcall.analyzed, "Dentist Callback", scope="personal", stamp="2026-06-10T09-00-01")
    ev = calendar_reader.CalendarEvent(
        title="Dentist Callback",
        start=datetime(2026, 6, 10, 14, 0),
        end=datetime(2026, 6, 10, 15, 0),
        start_str="14:00",
        end_str="15:00",
        calendar="Work",
        all_day=False,
    )
    monkeypatch.setattr(calendar_reader, "fetch_range", lambda *a, **k: [ev])

    assert tc.run_timecard(WED) == 0
    out = capsys.readouterr().out
    assert "Dentist" not in out
    assert "0 calendar-only event(s)" in out
    assert not any("Dentist" in c["prompt"] for c in compress_calls)


def test_calendar_event_matching_a_quarantined_analysis_is_consumed(
    workcall, compress_calls, monkeypatch, capsys
):
    d = workcall.analyzed / "_Personal"
    d.mkdir()
    _write(d, "Therapy Session")
    _write(workcall.analyzed, "Design Sync", scope="siemens")
    ev = calendar_reader.CalendarEvent(
        title="Therapy Session",
        start=datetime(2026, 6, 10, 16, 0),
        end=datetime(2026, 6, 10, 17, 0),
        start_str="16:00",
        end_str="17:00",
        calendar="Work",
        all_day=False,
    )
    monkeypatch.setattr(calendar_reader, "fetch_range", lambda *a, **k: [ev])

    assert tc.run_timecard(WED) == 0
    out = capsys.readouterr().out
    assert "Therapy" not in out
    assert "0 calendar-only event(s)" in out
