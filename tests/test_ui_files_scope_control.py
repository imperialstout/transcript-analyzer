"""/files scope control: row-menu Change scope group, personal quarantine confirm flow,
un-quarantine, and _Personal redaction in the default view.

Synthetic fixtures only; everything lives under the per-test tmp Workcall/state.
"""

import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from analyzer import brief_state, file_tags, ui

TARGET = "2026-12-05T09-00-00 - Career Chat - 2026-12-05 [ANALYZED].txt"
SHARE = "2026-12-05T09-00-00 - Career Chat - 2026-12-05 [SHAREABLE].txt"
OTHER = "2026-12-04T09-00-00 - Siemens Sync - 2026-12-04 [ANALYZED].txt"
PULSE_HIT = "2026-12-06T18-00-00 - Daily Pulse - 2026-12-06 [DAILY PULSE].md"
PULSE_MISS = "2026-12-01T18-00-00 - Daily Pulse - 2026-12-01 [DAILY PULSE].md"
SRC = "Career Chat.txt"
AID = file_tags.analysis_id(SRC)


def _doc(**fm) -> str:
    lines = ["---", "meeting_date: 2026-12-05", "participants: [Alice Example, Bob Sample]"]
    lines += [f"{k}: {v}" for k, v in fm.items()]
    lines += ["---", "", "## Summary", "Synthetic."]
    return "\n".join(lines) + "\n"


def _entry(name: str, day: str, shareable=None) -> dict:
    return {
        "output_filename": name, "shareable_filename": shareable, "category": "STANDUP",
        "prompt_key": "STANDUP", "model": "claude-sonnet-4-6", "cost_usd": 0.1,
        "analyzed_at": f"{day}T09:30:00Z", "duration_seconds": 5, "mode": "transcript",
    }


@pytest.fixture
def client(workcall):
    app = ui.create_app()
    app.testing = True
    return app.test_client()


def _alerts_path(w) -> Path:
    return w.state_path.with_name("alerts.json")


@pytest.fixture
def tree(workcall):
    w = workcall
    arch = w.analyzed / "_Archive" / "2026-12"
    arch.mkdir(parents=True)
    (arch / TARGET).write_text(_doc(), encoding="utf-8")
    (w.analyzed / SHARE).write_text(_doc(), encoding="utf-8")
    (w.analyzed / OTHER).write_text(_doc(), encoding="utf-8")
    (w.analyzed / PULSE_HIT).write_text("# Pulse\n- From Career Chat: notes\n", encoding="utf-8")
    (w.analyzed / PULSE_MISS).write_text("# Pulse\n- nothing relevant\n", encoding="utf-8")
    src_dir = w.processed / "2026-12"
    src_dir.mkdir(parents=True)
    (src_dir / SRC).write_text("raw transcript\n", encoding="utf-8")
    (src_dir / "Siemens Sync.txt").write_text("raw siemens\n", encoding="utf-8")

    status = w.home / "code" / "SiemensRCAGov" / "SI-RCA" / "STATUS.md"
    status.parent.mkdir(parents=True)
    status.write_text(f"---\nprogram: SI-RCA\n---\n## Open signals\n- see {AID}\n", encoding="utf-8")

    w.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    w.manifest_path.write_text(json.dumps({
        SRC: _entry(TARGET, "2026-12-05", shareable=SHARE),
        "Siemens Sync.txt": _entry(OTHER, "2026-12-04"),
    }), encoding="utf-8")

    brief_state._save([
        {"id": "sig1", "text": "Signal from chat", "type": "act", "status": "pending",
         "source_analyzed": TARGET, "source_brief": TARGET},
        {"id": "alr1", "text": "Alert from chat", "type": "act", "status": "pending",
         "source_analyzed": "Career Chat - 2026-12-05 · 2026-12-05", "source_brief": TARGET},
        {"id": "done1", "text": "Already done", "type": "act", "status": "complete",
         "source_analyzed": TARGET, "source_brief": TARGET},
        {"id": "keep1", "text": "Unrelated", "type": "act", "status": "pending",
         "source_analyzed": OTHER, "source_brief": OTHER},
    ])
    _alerts_path(w).write_text(json.dumps([
        {"id": "a1", "text": "x", "source": "Career Chat - 2026-12-05", "source_date": "2026-12-05",
         "extracted_at": "2026-12-05T10:00:00Z", "dismissed": False},
        {"id": "a2", "text": "y", "source": "Siemens Sync - 2026-12-04", "source_date": "2026-12-04",
         "extracted_at": "2026-12-04T10:00:00Z", "dismissed": False},
    ]), encoding="utf-8")
    ui._PARTICIPANTS_CACHE.clear()
    return w


def _snapshot(root: Path) -> dict:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*")) if p.is_file()
    }


def _qs(location: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlparse(location).query).items()}


def _items(w) -> dict:
    return {i["id"]: i for i in w.brief_items()}


def _row_tag(html: str, needle: str) -> str:
    for m in re.finditer(r"<tr [^>]*>", html):
        if needle in m.group(0):
            return m.group(0)
    raise AssertionError(f"no <tr> carrying {needle!r}")


def _row_html(html: str, needle: str) -> str:
    start = html.index(_row_tag(html, needle))
    return html[start : html.index("</tr>", start)]


def _quarantine(client, **filters):
    return client.post("/files/scope-apply", data={"aid": AID, "to": "personal", **filters})


# --- dropdown ------------------------------------------------------------------

class TestDropdown:
    # The per-row <select> moved into the row actions menu + one shared form.
    def test_rendered_with_four_scopes_and_current_selected(self, client, tree):
        html = client.get("/files?loc=archived&scope=siemens").get_data(as_text=True)
        row = _row_html(html, TARGET)
        group = re.search(r'<div role="group" aria-label="Change scope".*?</div>\s*</div>', row, re.S)
        assert group, row
        g = group.group(0)
        assert re.findall(r'data-to="([a-z-]+)"', g) == ["siemens", "internal", "other-client", "personal"]
        assert set(re.findall(r'data-aid="([^"]+)"', g)) == {AID}
        assert re.search(r'data-to="siemens" aria-current="true" disabled', g)
        f = re.search(r'<form id="files-scope-form" method="post" action="/files/set-scope".*?</form>', html, re.S).group(0)
        assert '<input type="hidden" name="loc" value="archived">' in f
        assert '<input type="hidden" name="scope" value="siemens">' in f

    def test_no_dropdown_without_analysis_file(self, client, tree):
        (tree.analyzed / "_Archive" / "2026-12" / TARGET).unlink()
        html = client.get("/files").get_data(as_text=True)
        assert "data-to=" not in _row_html(html, SRC)


# --- non-personal tag ----------------------------------------------------------

class TestSetTag:
    def test_sets_manual_tag_and_redirect_keeps_filters(self, client, tree):
        r = client.post("/files/set-scope", data={"aid": AID, "to": "internal", "loc": "archived", "scope": "nonsiemens"})
        assert r.status_code == 302
        q = _qs(r.headers["Location"])
        assert urlparse(r.headers["Location"]).path == "/files"
        assert (q["loc"], q["scope"], q["ft"]) == ("archived", "nonsiemens", "ok")
        assert file_tags.load_strict()[AID]["scope"] == "internal"
        assert (tree.analyzed / "_Archive" / "2026-12" / TARGET).exists()

    def test_invalid_scope_rejected(self, client, tree):
        r = client.post("/files/set-scope", data={"aid": AID, "to": "bogus"})
        assert _qs(r.headers["Location"])["ft"] == "err"
        assert not tree.config.file_tags_path.exists()

    def test_unknown_aid_rejected(self, client, tree):
        r = client.post("/files/set-scope", data={"aid": "nope", "to": "internal"})
        assert _qs(r.headers["Location"])["ft"] == "err"
        assert not tree.config.file_tags_path.exists()


# --- personal: confirmation step ------------------------------------------------

class TestPersonalConfirm:
    def test_select_goes_to_confirmation_and_touches_nothing(self, client, tree, tmp_path):
        before = _snapshot(tmp_path)
        r = client.post("/files/set-scope", data={"aid": AID, "to": "personal", "loc": "root", "scope": "siemens"})
        assert r.status_code == 302
        loc = r.headers["Location"]
        assert urlparse(loc).path == "/files/scope-confirm"
        q = _qs(loc)
        assert (q["aid"], q["to"], q["loc"], q["scope"]) == (AID, "personal", "root", "siemens")
        page = client.get(loc)
        assert page.status_code == 200
        assert _snapshot(tmp_path) == before

    def test_confirm_page_lists_every_effect(self, client, tree):
        html = client.get(f"/files/scope-confirm?aid={AID}&to=personal").get_data(as_text=True)
        assert TARGET in html and "_Personal" in html                      # analysis move
        assert SHARE in html                                                  # shareable deletion
        assert SRC in html and "_Processed/_Personal/2026-12" in html         # source move
        assert re.search(r"Drop 2 brief-state item", html)
        assert "Signal from chat" in html and "Alert from chat" in html
        assert "Already done" not in html and "Unrelated" not in html
        assert re.search(r"Remove 1 alert", html)
        assert PULSE_HIT in html and "STATUS.md" in html
        assert PULSE_MISS not in html
        assert re.search(r'<form method="post" action="/files/scope-apply"', html)
        assert re.search(r'<button[^>]*type="submit"[^>]*>\s*Confirm', html)

    def test_confirm_page_notes_missing_source(self, client, tree):
        (tree.processed / "2026-12" / SRC).unlink()
        html = client.get(f"/files/scope-confirm?aid={AID}&to=personal").get_data(as_text=True)
        assert "not found" in html
        assert re.search(r'action="/files/scope-apply"', html)

    def test_cancel_link_keeps_filters(self, client, tree):
        html = client.get(f"/files/scope-confirm?aid={AID}&to=personal&loc=archived&scope=siemens").get_data(as_text=True)
        assert re.search(r'href="/files\?[^"]*loc=archived[^"]*"', html)
        assert re.search(r'href="/files\?[^"]*scope=siemens[^"]*"', html)


# --- personal: apply ---------------------------------------------------------------

class TestPersonalApply:
    def test_confirm_performs_every_step(self, client, tree):
        r = _quarantine(client, loc="archived", scope="siemens")
        assert r.status_code == 302
        q = _qs(r.headers["Location"])
        assert (q["ft"], q["loc"], q["scope"]) == ("ok", "archived", "siemens")

        w = tree
        assert file_tags.load_strict()[AID]["scope"] == "personal"
        assert not (w.analyzed / "_Archive" / "2026-12" / TARGET).exists()
        assert (w.analyzed / "_Personal" / TARGET).exists()
        assert not (w.analyzed / SHARE).exists()
        assert not (w.processed / "2026-12" / SRC).exists()
        assert (w.processed / "_Personal" / "2026-12" / SRC).read_text() == "raw transcript\n"
        items = _items(w)
        assert items["sig1"]["status"] == "dropped" and items["alr1"]["status"] == "dropped"
        assert items["done1"]["status"] == "complete"
        assert items["keep1"]["status"] == "pending"
        alerts = json.loads(_alerts_path(w).read_text())
        assert [a["id"] for a in alerts] == ["a2"]
        # untouched: other analysis, its source, synthesis files (warning only)
        assert (w.analyzed / OTHER).exists()
        assert (w.processed / "2026-12" / "Siemens Sync.txt").exists()
        assert "Career Chat" in (w.analyzed / PULSE_HIT).read_text()

    def test_transcript_link_hidden_afterwards(self, client, tree):
        _quarantine(client)
        html = client.get("/files?scope=personal").get_data(as_text=True)
        row = _row_html(html, TARGET)
        assert "transcript ↗" not in row
        assert "_Processed" not in row

    def test_collision_blocks_and_changes_nothing(self, client, tree, tmp_path):
        (tree.analyzed / "_Personal").mkdir()
        (tree.analyzed / "_Personal" / TARGET).write_text("existing\n", encoding="utf-8")
        html = client.get(f"/files/scope-confirm?aid={AID}&to=personal").get_data(as_text=True)
        assert "already exists" in html
        assert not re.search(r'action="/files/scope-apply"', html)
        before = _snapshot(tmp_path)
        r = _quarantine(client)
        assert _qs(r.headers["Location"])["ft"] == "err"
        assert _snapshot(tmp_path) == before

    def test_source_collision_blocks(self, client, tree, tmp_path):
        d = tree.processed / "_Personal" / "2026-12"
        d.mkdir(parents=True)
        (d / SRC).write_text("other\n", encoding="utf-8")
        before = _snapshot(tmp_path)
        r = _quarantine(client)
        assert _qs(r.headers["Location"])["ft"] == "err"
        assert _snapshot(tmp_path) == before

    def test_midway_move_failure_leaves_safe_state(self, client, tree, monkeypatch):
        from analyzer import quarantine

        real = quarantine._move

        def boom(src, dst):
            if Path(src).name == TARGET:
                raise OSError("simulated EDEADLK")
            return real(src, dst)

        monkeypatch.setattr(quarantine, "_move", boom)
        r = _quarantine(client)
        assert _qs(r.headers["Location"])["ft"] == "err"
        # tag written first, so synthesis already excludes it
        assert file_tags.load_strict()[AID]["scope"] == "personal"
        assert (tree.analyzed / "_Archive" / "2026-12" / TARGET).exists()
        # shareable never deleted unless the analysis moved
        assert (tree.analyzed / SHARE).exists()

    def test_missing_source_skipped_with_note(self, client, tree):
        (tree.processed / "2026-12" / SRC).unlink()
        r = _quarantine(client)
        assert _qs(r.headers["Location"])["ft"] == "ok"
        assert (tree.analyzed / "_Personal" / TARGET).exists()


# --- unreadable sidecar ----------------------------------------------------------

class TestUnreadableSidecar:
    @pytest.fixture
    def broken(self, tree):
        tree.config.file_tags_path.write_text("{not json", encoding="utf-8")
        return tree

    @pytest.mark.parametrize("to", ["internal", "personal"])
    def test_set_scope_errors_and_changes_nothing(self, client, broken, tmp_path, to):
        before = _snapshot(tmp_path)
        r = client.post("/files/set-scope", data={"aid": AID, "to": to, "loc": "root"})
        assert urlparse(r.headers["Location"]).path == "/files"
        q = _qs(r.headers["Location"])
        assert q["ft"] == "err" and q["loc"] == "root"
        assert _snapshot(tmp_path) == before

    def test_apply_errors_and_changes_nothing(self, client, broken, tmp_path):
        before = _snapshot(tmp_path)
        r = _quarantine(client)
        assert _qs(r.headers["Location"])["ft"] == "err"
        assert _snapshot(tmp_path) == before

    def test_confirm_page_redirects_with_error(self, client, broken):
        r = client.get(f"/files/scope-confirm?aid={AID}&to=personal")
        assert r.status_code == 302
        assert _qs(r.headers["Location"])["ft"] == "err"


# --- un-quarantine ----------------------------------------------------------------

class TestUnquarantine:
    @pytest.fixture
    def quarantined(self, client, tree):
        assert _qs(_quarantine(client).headers["Location"])["ft"] == "ok"
        return tree

    def test_select_goes_to_confirmation(self, client, quarantined, tmp_path):
        before = _snapshot(tmp_path)
        r = client.post("/files/set-scope", data={"aid": AID, "to": "siemens", "scope": "personal"})
        loc = r.headers["Location"]
        assert urlparse(loc).path == "/files/scope-confirm"
        html = client.get(loc).get_data(as_text=True)
        assert "not regenerated" in html
        assert "not restored" in html
        assert re.search(r'action="/files/scope-apply"', html)
        assert _snapshot(tmp_path) == before

    def test_apply_moves_back_and_sets_tag(self, client, quarantined):
        r = client.post("/files/scope-apply", data={"aid": AID, "to": "siemens", "scope": "personal"})
        q = _qs(r.headers["Location"])
        assert q["ft"] == "ok" and q["scope"] == "personal"
        assert (quarantined.analyzed / TARGET).exists()
        assert not (quarantined.analyzed / "_Personal" / TARGET).exists()
        assert file_tags.load_strict()[AID]["scope"] == "siemens"
        assert not (quarantined.analyzed / SHARE).exists()          # not regenerated
        assert _items(quarantined)["sig1"]["status"] == "dropped"    # not restored

    def test_root_collision_blocks(self, client, quarantined, tmp_path):
        (quarantined.analyzed / TARGET).write_text("squatter\n", encoding="utf-8")
        before = _snapshot(tmp_path)
        r = client.post("/files/scope-apply", data={"aid": AID, "to": "siemens"})
        assert _qs(r.headers["Location"])["ft"] == "err"
        assert _snapshot(tmp_path) == before


# --- default view redaction ---------------------------------------------------------

class TestRedaction:
    @pytest.fixture
    def personal_tree(self, client, tree):
        _quarantine(client)
        ui._PARTICIPANTS_CACHE.clear()
        return tree

    def test_default_view_redacts_personal_row(self, client, personal_tree):
        html = client.get("/files").get_data(as_text=True)
        assert TARGET not in html
        assert SRC not in html
        row = _row_html(html, f'data-aid="{AID}"')
        assert "(personal item)" in row
        assert "Alice Example" not in row
        assert "/open-file" not in row
        assert "/files/set-program" not in row
        assert 'data-participants=""' in _row_tag(html, f'data-aid="{AID}"')
        assert "ta-badge-scope-personal" in row

    @pytest.mark.parametrize("qs", ["", "?loc=all", "?loc=root"])
    def test_all_scope_variants_never_leak_name(self, client, personal_tree, qs):
        assert "Career Chat" not in client.get(f"/files{qs}").get_data(as_text=True)

    def test_personal_filter_shows_full_detail(self, client, personal_tree):
        html = client.get("/files?scope=personal").get_data(as_text=True)
        row = _row_html(html, TARGET)
        assert "(personal item)" not in row
        assert "Alice Example" in _row_tag(html, TARGET)
        assert "/open-file" in row

    def test_manually_tagged_root_file_also_redacted(self, client, tree):
        file_tags.set(file_tags.analysis_id("Siemens Sync.txt"), scope="personal")
        assert OTHER not in client.get("/files").get_data(as_text=True)


# --- leak audit fixes -------------------------------------------------------------

class TestLeaks:
    def test_source_view_refuses_path_into_personal(self, client, tree):
        (tree.analyzed / "_Personal").mkdir()
        (tree.analyzed / "_Personal" / "secret.md").write_text("SECRET BODY", encoding="utf-8")
        brief_state._save([{"id": "p1", "text": "t", "type": "act", "status": "pending",
                            "source_pulse": "_Personal/secret.md"}])
        body = client.get("/source/p1").get_json()["text"]
        assert "SECRET BODY" not in body

    def test_bulk_classify_skips_personal(self, client, tree):
        _quarantine(client)
        client.post("/files/bulk-classify")
        overrides = json.loads(ui._PROGRAM_OVERRIDES_PATH.read_text())
        assert TARGET not in overrides

    def test_closed_tab_hides_quarantine_dropped_items(self, client, tree):
        _quarantine(client)
        html = client.get("/brief-state").get_data(as_text=True)
        assert "Signal from chat" not in html and "Alert from chat" not in html
        assert "Unrelated" in html

    def test_files_page_warns_when_sidecar_unreadable(self, client, tree):
        tree.config.file_tags_path.write_text("{not json", encoding="utf-8")
        html = client.get("/files").get_data(as_text=True)
        assert re.search(r'ta-flash-err[^>]*>[^<]*sidecar unreadable', html)
        assert "/files/set-scope" not in html
