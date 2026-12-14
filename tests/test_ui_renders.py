"""Smoke/characterization tests for the Flask dashboard (`analyzer.ui.create_app`).

Every data path (manifest, Analyzed/, brief-state, program overrides, log, env,
gov repo under HOME) is redirected to tmp_path by the `workcall` fixture, so the
pages render only synthetic data. Markers asserted here are deliberately the
stable, user-visible strings -- not CSS or layout.
"""

import json
import re

import pytest

from analyzer import brief_state, ui
from conftest import CANNED_ANALYSIS

ANALYZED_A = "2026-05-04T09-00-00 - Weekly Design Sync - 2026-05-04 [ANALYZED].txt"
ANALYZED_B = "2026-05-05T09-00-00 - Energy Pipeline Review - 2026-05-05 [ANALYZED].txt"
PULSE = "2026-05-05T18-00-00 - Daily Pulse - 2026-05-05 [DAILY PULSE].md"

ENERGY_ANALYSIS = CANNED_ANALYSIS.replace("workstream: SI RCA", "workstream: Siemens Energy")


@pytest.fixture
def client(workcall):
    app = ui.create_app()
    app.testing = True
    return app.test_client()


@pytest.fixture
def seeded(workcall):
    """Two analyzed files (+ manifest rows), one daily pulse, one STATUS.md."""
    (workcall.analyzed / ANALYZED_A).write_text(CANNED_ANALYSIS, encoding="utf-8")
    (workcall.analyzed / ANALYZED_B).write_text(ENERGY_ANALYSIS, encoding="utf-8")
    (workcall.analyzed / PULSE).write_text("# Daily Pulse\n", encoding="utf-8")

    workcall.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    workcall.manifest_path.write_text(json.dumps({
        "Weekly Design Sync.txt": {
            "output_filename": ANALYZED_A, "shareable_filename": None,
            "category": "STANDUP", "prompt_key": "STANDUP", "model": "claude-sonnet-4-6",
            "cost_usd": 0.25, "analyzed_at": "2026-05-04T09:30:00Z",
            "duration_seconds": 12, "mode": "transcript",
        },
        "Energy Pipeline Review.txt": {
            "output_filename": ANALYZED_B, "shareable_filename": None,
            "category": "EXEC", "prompt_key": "EXEC", "model": "claude-opus-4-7",
            "cost_usd": 0.5, "analyzed_at": "2026-05-05T09:30:00Z",
            "duration_seconds": 30, "mode": "transcript",
        },
        "plaud:abc123": {
            "output_filename": "ignored.txt", "analyzed_at": "2026-05-06T00:00:00Z",
            "cost_usd": 99.0, "mode": "transcript",
        },
    }), encoding="utf-8")

    status = workcall.home / "code" / "SiemensRCAGov" / "SI-RCA" / "STATUS.md"
    status.parent.mkdir(parents=True)
    status.write_text(
        '---\nprogram: SI-RCA\nlabel: "SI RCA Program"\nlast_updated: 2020-01-01\n---\n# Status\n',
        encoding="utf-8",
    )
    return workcall


def _add_item(**kw):
    item = {"text": "placeholder", "type": "act", "owner": "Brad"}
    item.update(kw)
    brief_state.upsert(item)


# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------

class TestIsolation:
    def test_ui_module_paths_point_into_tmp(self, workcall, tmp_path):
        for p in (ui._ENV_PATH, ui._LOG_PATH, ui._PROGRAM_OVERRIDES_PATH, ui._PROG_ORDER_PATH,
                  brief_state._STATE_PATH):
            assert tmp_path in p.parents, p

    def test_rendering_all_pages_writes_nothing_outside_tmp(self, client, seeded):
        import os
        from pathlib import Path
        for url in ("/files", "/brief-state", "/slack-paste"):
            assert client.get(url).status_code == 200
        sess_home = Path(os.environ["HOME"])
        assert not (sess_home / ".cache" / "transcript-analyzer").exists()
        assert not (sess_home / ".config" / "transcript-analyzer").exists()


# ---------------------------------------------------------------------------
# /
# ---------------------------------------------------------------------------

class TestRoot:
    def test_root_redirects_to_brief_state(self, client):
        r = client.get("/")
        assert r.status_code == 302
        assert r.headers["Location"].endswith("/brief-state")

    def test_root_redirect_followed_renders_brief_state(self, client):
        r = client.get("/", follow_redirects=True)
        assert r.status_code == 200
        assert "<title>Brief State" in r.get_data(as_text=True)


# ---------------------------------------------------------------------------
# /files
# ---------------------------------------------------------------------------

class TestFilesPage:
    def test_empty_state_renders(self, client, workcall):
        r = client.get("/files")
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "Analyzed files — 0 total" in html
        assert "Total analyzed" in html

    def test_lists_manifest_rows_and_stats(self, client, seeded):
        r = client.get("/files")
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "<title>Files" in html
        # two real manifest rows + the daily pulse picked up from Analyzed/; plaud: row excluded
        assert "Analyzed files — 3 total" in html
        assert ANALYZED_A in html and ANALYZED_B in html
        assert PULSE in html
        assert "ignored.txt" not in html
        # cost excludes the plaud: row ($0.25 + $0.50)
        assert "$0.75" in html and "$99" not in html

    def test_stat_cards_count_by_mode(self, client, seeded):
        html = client.get("/files").get_data(as_text=True)
        stats = {
            lbl: val
            for val, lbl in re.findall(
                r'<div class="val"[^>]*>([^<]*)</div><div class="lbl">([^<]*)</div>', html
            )
        }
        assert stats["Total analyzed"] == "2"
        assert stats["Transcripts"] == "2"
        assert stats["Notes filed"] == "0"
        assert stats["Syntheses"] == "1"

    def test_program_classification_shown_per_row(self, client, seeded):
        html = client.get("/files").get_data(as_text=True)
        # classify_program runs against the Analyzed/ files: SI RCA catch-all and presales-energy
        assert "SI-RCA" in html
        assert "presales-energy" in html

    def test_program_override_wins_over_classifier(self, client, seeded):
        ui._PROGRAM_OVERRIDES_PATH.write_text(json.dumps({ANALYZED_B: "DISW-CPQ"}), encoding="utf-8")
        html = client.get("/files").get_data(as_text=True)
        assert "DISW-CPQ" in html

    def test_flash_message_is_rendered_and_truncated(self, client, workcall):
        html = client.get("/files?flash=" + "x" * 500 + "&ft=ok").get_data(as_text=True)
        assert "x" * 200 in html and "x" * 201 not in html

    def test_set_program_post_writes_override_to_tmp(self, client, seeded):
        r = client.post("/files/set-program", data={"output": ANALYZED_A, "program": "DISW-RCA"})
        assert r.status_code == 302
        assert json.loads(ui._PROGRAM_OVERRIDES_PATH.read_text())[ANALYZED_A] == "DISW-RCA"


# ---------------------------------------------------------------------------
# /brief-state
# ---------------------------------------------------------------------------

class TestBriefStatePage:
    def test_empty_state_renders_all_tabs(self, client, workcall):
        r = client.get("/brief-state")
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "<title>Brief State" in html
        for tab in ("act", "watch", "waiting", "closed"):
            assert f'id="bs-tab-{tab}"' in html
            assert f'id="bs-panel-{tab}"' in html
        # The Inbox tab is only rendered when there are candidates.
        assert 'id="bs-tab-inbox"' not in html

    def test_inbox_tab_appears_with_candidates(self, client, workcall):
        _add_item(text="Confirm the vendor contract renewal", source_analyzed=ANALYZED_A)
        html = client.get("/brief-state").get_data(as_text=True)
        assert 'id="bs-tab-inbox"' in html

    def test_pending_act_with_overdue_deadline(self, client, workcall):
        _add_item(text="Send the quarterly estimate to finance", deadline="2020-01-01", program="SI-RCA")
        html = client.get("/brief-state").get_data(as_text=True)
        assert "Send the quarterly estimate to finance" in html
        assert "OVERDUE" in html
        assert 'action="/brief-state/close/' in html

    def test_watch_and_they_owe_items_render(self, client, workcall):
        _add_item(text="Track vendor sandbox refresh schedule", type="watch")
        _add_item(text="Partner owes the data mapping spreadsheet", type="they-owe", owner="Partner")
        html = client.get("/brief-state").get_data(as_text=True)
        assert "Track vendor sandbox refresh schedule" in html
        assert "Partner owes the data mapping spreadsheet" in html

    def test_inbox_candidate_and_urgent_count(self, client, workcall):
        _add_item(
            text="Confirm cutover plan immediately", source_analyzed=ANALYZED_A,
            urgency="high", status="pending",
        )
        html = client.get("/brief-state").get_data(as_text=True)
        assert "Confirm cutover plan immediately" in html
        assert "ta-bs-tab-count urgent" in html

    def test_closed_item_appears_in_closed_tab_only_when_recent(self, client, workcall):
        from datetime import date
        _add_item(text="Archive the old workshop deck", status="complete", closed_at=date.today().isoformat())
        _add_item(text="Rotate the sandbox credentials", status="complete", closed_at="2020-01-01")
        html = client.get("/brief-state").get_data(as_text=True)
        assert "Archive the old workshop deck" in html
        assert "Rotate the sandbox credentials" not in html

    def test_pinned_item_shown_under_todays_focus(self, client, workcall):
        _add_item(text="Prepare steering committee talking points", pinned=True)
        html = client.get("/brief-state").get_data(as_text=True)
        assert "Today's Focus" in html
        assert "Prepare steering committee talking points" in html

    def test_program_group_label_comes_from_status_md(self, client, seeded):
        _add_item(text="Review the SI design board agenda", program="SI-RCA")
        html = client.get("/brief-state").get_data(as_text=True)
        assert "SI RCA Program" in html

    def test_single_program_group_has_no_section_header(self, client, workcall):
        # QUIRK: the Act table only prints group headers when there are 2+ groups.
        _add_item(text="Draft the onboarding checklist")
        html = client.get("/brief-state").get_data(as_text=True)
        assert "Draft the onboarding checklist" in html
        assert "Unassigned" not in html

    def test_multiple_program_groups_get_section_headers(self, client, workcall):
        _add_item(text="Draft the onboarding checklist")
        _add_item(text="Review the design board agenda", program="SI-RCA")
        html = client.get("/brief-state").get_data(as_text=True)
        assert "Unassigned" in html

    def test_last_pulse_never_run_when_no_pulse(self, client, workcall):
        assert "Never run" in client.get("/brief-state").get_data(as_text=True)

    def test_close_item_post_updates_tmp_state(self, client, workcall):
        _add_item(text="Book the readout meeting room")
        (item,) = brief_state.pending_acts()
        r = client.post(f"/brief-state/close/{item['id']}", data={"status": "complete"})
        assert r.status_code in (200, 302)
        assert brief_state.pending_acts() == []
        assert json.loads(workcall.state_path.read_text())[0]["status"] == "complete"


# ---------------------------------------------------------------------------
# /slack-paste
# ---------------------------------------------------------------------------

class TestSlackPaste:
    def test_get_renders_form(self, client, workcall):
        r = client.get("/slack-paste")
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "<title>Slack Paste" in html
        assert "Paste Slack canvas" in html
        assert '<form method="post" action="/slack-paste">' in html
        assert 'name="filename"' in html and 'name="content"' in html
        assert str(workcall.inbox) in html          # target inbox is the tmp one

    def test_default_filename_is_todays_date(self, client, workcall):
        from datetime import date
        html = client.get("/slack-paste").get_data(as_text=True)
        assert f'value="{date.today().isoformat()} Slack Canvas"' in html

    def test_post_saves_markdown_into_tmp_inbox(self, client, workcall):
        r = client.post("/slack-paste", data={"filename": "Canvas/One", "content": "# hello\n"})
        assert r.status_code == 302
        saved = workcall.inbox / "Canvas-One.md"
        assert saved.read_text(encoding="utf-8") == "# hello\n"
        assert "Saved" in r.headers["Location"]

    def test_post_empty_content_saves_nothing(self, client, workcall):
        r = client.post("/slack-paste", data={"filename": "Empty", "content": "   "})
        assert r.status_code == 302
        assert "ft=err" in r.headers["Location"]
        assert list(workcall.inbox.glob("*.md")) == []
