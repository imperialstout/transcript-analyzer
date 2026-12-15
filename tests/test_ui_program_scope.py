"""/files Program dropdown: synthetic `internal` / `other-client` entries (C3).

Selecting a synthetic entry writes the manual scope tag in the file-tags sidecar;
selecting a real program on a non-siemens (non-personal) file flips the tag back
to siemens. Synthetic keys never reach STATUS.md-backed surfaces (prep, backfill,
brief-state). Synthetic fixtures only, under the per-test tmp Workcall.
"""

import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from analyzer import brief_state, file_tags, ui

SIEM = "2026-12-05T09-00-00 - Siemens Sync - 2026-12-05 [ANALYZED].txt"
TAG_INT = "2026-12-04T09-00-00 - Tagged Internal - 2026-12-04 [ANALYZED].txt"
TAG_OTHER = "2026-12-03T09-00-00 - Tagged Other - 2026-12-03 [ANALYZED].txt"
MODEL_INT = "2026-12-02T09-00-00 - Model Internal - 2026-12-02 [ANALYZED].txt"
TAG_PERS = "2026-12-01T09-00-00 - Tagged Personal - 2026-12-01 [ANALYZED].txt"
PATH_PERS = "2026-11-30T09-00-00 - Path Personal - 2026-11-30 [ANALYZED].txt"

KEYS = {
    SIEM: "Siemens Sync.txt",
    TAG_INT: "Tagged Internal.txt",
    TAG_OTHER: "Tagged Other.txt",
    MODEL_INT: "Model Internal.txt",
    TAG_PERS: "Tagged Personal.txt",
    PATH_PERS: "Path Personal.txt",
}


def _aid(output: str) -> str:
    return file_tags.analysis_id(KEYS[output])


def _doc(**fm) -> str:
    lines = ["---", "meeting_date: 2026-12-01", "participants: [Alice Example]"]
    lines += [f"{k}: {v}" for k, v in fm.items()]
    lines += ["---", "", "## Summary", "Synthetic."]
    return "\n".join(lines) + "\n"


def _entry(name: str, day: str) -> dict:
    return {
        "output_filename": name, "shareable_filename": None, "category": "STANDUP",
        "prompt_key": "STANDUP", "model": "claude-sonnet-4-6", "cost_usd": 0.1,
        "analyzed_at": f"{day}T09:30:00Z", "duration_seconds": 5, "mode": "transcript",
    }


def _qs(location: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlparse(location).query).items()}


def _snapshot(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _row_html(html: str, name: str) -> str:
    for m in re.finditer(r"<tr [^>]*>", html):
        if name in m.group(0):
            start = m.start()
            return html[start : html.index("</tr>", start)]
    raise AssertionError(f"no <tr> carrying {name!r}")


def _selected(row: str) -> list[str]:
    sel = re.search(r'<select name="program".*?</select>', row, re.S).group(0)
    return re.findall(r'<option value="([^"]*)"\s*selected', sel)


def _tag(output: str):
    return file_tags.load_strict().get(_aid(output), {}).get("scope")


def _overrides() -> dict:
    p = ui._PROGRAM_OVERRIDES_PATH
    return json.loads(p.read_text()) if p.exists() else {}


@pytest.fixture
def client(workcall):
    app = ui.create_app()
    app.testing = True
    return app.test_client()


@pytest.fixture
def tree(workcall):
    a = workcall.analyzed
    (a / "_Personal").mkdir()
    (a / SIEM).write_text(_doc(), encoding="utf-8")
    (a / TAG_INT).write_text(_doc(), encoding="utf-8")
    (a / TAG_OTHER).write_text(_doc(), encoding="utf-8")
    (a / MODEL_INT).write_text(_doc(scope="internal"), encoding="utf-8")
    (a / TAG_PERS).write_text(_doc(), encoding="utf-8")
    (a / "_Personal" / PATH_PERS).write_text(_doc(), encoding="utf-8")
    workcall.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    workcall.manifest_path.write_text(json.dumps({
        key: _entry(out, f"2026-12-{i + 1:02d}") for i, (out, key) in enumerate(KEYS.items())
    }), encoding="utf-8")
    file_tags.set(_aid(TAG_INT), scope="internal")
    file_tags.set(_aid(TAG_OTHER), scope="other-client")
    file_tags.set(_aid(TAG_PERS), scope="personal")
    status = workcall.home / "code" / "SiemensRCAGov" / "SI-RCA" / "STATUS.md"
    status.parent.mkdir(parents=True)
    status.write_text(
        '---\nprogram: SI-RCA\nlabel: "SI RCA Program"\nlast_updated: 2020-01-01\n---\n# Status\n',
        encoding="utf-8",
    )
    ui._PARTICIPANTS_CACHE.clear()
    return workcall


def _set(client, output, program, **extra):
    return client.post("/files/set-program", data={"output": output, "program": program, **extra})


# --- dropdown ---------------------------------------------------------------------

class TestDropdown:
    def test_files_dropdown_has_labelled_synthetic_options(self, client, tree):
        row = _row_html(client.get("/files").get_data(as_text=True), SIEM)
        assert '<option value="internal"' in row and "— Internal (Salesforce) —" in row
        assert '<option value="other-client"' in row and "— Other client / non-Siemens —" in row
        assert '<option value="SI-RCA"' in row

    def test_get_programs_itself_stays_status_md_only(self, tree):
        assert {p["key"] for p in ui._get_programs()} == {"SI-RCA"}

    def test_internal_row_selects_internal(self, client, tree):
        assert _selected(_row_html(client.get("/files").get_data(as_text=True), TAG_INT)) == ["internal"]

    def test_model_internal_row_selects_internal(self, client, tree):
        assert _selected(_row_html(client.get("/files").get_data(as_text=True), MODEL_INT)) == ["internal"]

    def test_other_client_row_selects_and_labels_other_client(self, client, tree):
        row = _row_html(client.get("/files").get_data(as_text=True), TAG_OTHER)
        assert _selected(row) == ["other-client"]
        assert '<option value="">— other-client —</option>' in row

    def test_siemens_row_selects_classified_program(self, client, tree):
        row = _row_html(client.get("/files").get_data(as_text=True), SIEM)
        assert _selected(row) == ["SI-RCA"]
        assert '<option value="">— project —</option>' in row


# --- writes -----------------------------------------------------------------------

class TestSyntheticWrites:
    @pytest.mark.parametrize("to", ["internal", "other-client"])
    def test_selecting_synthetic_writes_manual_scope_tag(self, client, tree, to):
        r = _set(client, SIEM, to)
        assert _qs(r.headers["Location"])["ft"] == "ok"
        assert _tag(SIEM) == to
        assert SIEM not in _overrides()

    def test_internal_then_other_client_switches_tag(self, client, tree):
        _set(client, TAG_INT, "other-client")
        assert _tag(TAG_INT) == "other-client"

    def test_cascade_tags_brief_items_with_scope_key(self, client, tree):
        brief_state._save([{"id": "i1", "text": "t", "type": "act", "status": "pending",
                            "source_analyzed": SIEM, "program": "SI-RCA"}])
        _set(client, SIEM, "internal")
        assert brief_state._load()[0]["program"] == "internal"

    def test_synthetic_without_manifest_entry_errors(self, client, tree, tmp_path):
        before = _snapshot(tmp_path)
        r = _set(client, "2026-01-01T00-00-00 - Unknown - 2026-01-01 [ANALYZED].txt", "internal")
        assert _qs(r.headers["Location"])["ft"] == "err"
        assert _snapshot(tmp_path) == before


class TestRealProgramClearsScope:
    @pytest.mark.parametrize("output", [TAG_INT, TAG_OTHER, MODEL_INT])
    def test_real_program_flips_non_siemens_back_to_siemens(self, client, tree, output):
        r = _set(client, output, "SI-RCA")
        assert _qs(r.headers["Location"])["ft"] == "ok"
        assert _tag(output) == "siemens"
        assert _overrides()[output] == "SI-RCA"
        assert file_tags.scope_of(tree.analyzed / output) == "siemens"

    def test_real_program_on_siemens_file_leaves_sidecar_alone(self, client, tree):
        before = tree.config.file_tags_path.read_bytes()
        _set(client, SIEM, "SI-RCA")
        assert tree.config.file_tags_path.read_bytes() == before
        assert _overrides()[SIEM] == "SI-RCA"


class TestPersonalUntouched:
    @pytest.mark.parametrize("output", [TAG_PERS, PATH_PERS])
    @pytest.mark.parametrize("to", ["internal", "other-client"])
    def test_synthetic_on_personal_errors_and_changes_nothing(self, client, tree, tmp_path, output, to):
        before = _snapshot(tmp_path)
        r = _set(client, output, to, scope="personal")
        q = _qs(r.headers["Location"])
        assert q["ft"] == "err" and q["scope"] == "personal"
        assert _snapshot(tmp_path) == before

    def test_real_program_on_personal_keeps_personal_tag(self, client, tree):
        _set(client, TAG_PERS, "SI-RCA", scope="personal")
        assert _tag(TAG_PERS) == "personal"
        assert _overrides()[TAG_PERS] == "SI-RCA"


class TestUnreadableSidecar:
    @pytest.fixture
    def broken(self, tree):
        tree.config.file_tags_path.write_text("{not json", encoding="utf-8")
        return tree

    @pytest.mark.parametrize("program", ["internal", "other-client", "SI-RCA"])
    def test_errors_and_changes_nothing(self, client, broken, tmp_path, program):
        before = _snapshot(tmp_path)
        r = _set(client, SIEM, program, loc="root", scope="nonsiemens")
        q = _qs(r.headers["Location"])
        assert q["ft"] == "err" and q["loc"] == "root" and q["scope"] == "nonsiemens"
        assert _snapshot(tmp_path) == before


class TestRedirects:
    @pytest.mark.parametrize("program", ["internal", "other-client", "SI-RCA"])
    def test_keep_loc_and_scope(self, client, tree, program):
        q = _qs(_set(client, TAG_OTHER, program, loc="archived", scope="nonsiemens").headers["Location"])
        assert q["loc"] == "archived" and q["scope"] == "nonsiemens"


# --- exclusions -------------------------------------------------------------------

class TestSyntheticExcluded:
    def test_prep_page_has_no_synthetic_options(self, client, tree):
        html = client.get("/prep").get_data(as_text=True)
        assert 'value="SI-RCA"' in html
        assert 'value="internal"' not in html and 'value="other-client"' not in html

    @pytest.mark.parametrize("key", ["internal", "other-client"])
    def test_meeting_prep_rejects_synthetic_key(self, client, tree, key):
        assert client.post("/meeting-prep", json={"program": key}).status_code == 400

    def test_settings_has_no_synthetic_backfill_buttons(self, client, tree):
        html = client.get("/settings").get_data(as_text=True)
        assert 'name="program" value="internal"' not in html
        assert 'name="program" value="other-client"' not in html

    def test_brief_state_dropdowns_have_no_synthetic_options(self, client, tree):
        brief_state._save([{"id": "i1", "text": "t", "type": "act", "status": "pending",
                            "created_at": "2026-12-14T00:00:00", "program": None}])
        html = client.get("/brief-state").get_data(as_text=True)
        assert "— Internal (Salesforce) —" not in html
        assert 'value="other-client"' not in html
