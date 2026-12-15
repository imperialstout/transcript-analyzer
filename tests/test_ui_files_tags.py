"""/files manual tags: chips, filter tokens, the Edit-tags dialog, POST /files/set-tags,
render-time derived tags, and personal-item privacy.

Synthetic fixtures only; everything lives under the per-test tmp Workcall.
"""

import html as htmllib
import json
import re
from urllib.parse import parse_qs, urlparse

import pytest

from analyzer import file_tags, ui

ROOT = "2026-12-05T09-00-00 - Siemens Sync - 2026-12-05 [ANALYZED].txt"
ROOT_SRC = "Siemens Sync.txt"
OTHER = "2026-12-04T09-00-00 - Vendor Review - 2026-12-04 [ANALYZED].txt"
OTHER_SRC = "Vendor Review.txt"
NOFILE = "2026-12-03T09-00-00 - Lost Sync - 2026-12-03 [ANALYZED].txt"
NOFILE_SRC = "Lost Sync.txt"
PERS = "2026-12-01T09-00-00 - Career Chat - 2026-12-01 [ANALYZED].txt"
PERS_SRC = "Career Chat.txt"
PULSE = "2026-12-06T18-00-00 - Daily Pulse - 2026-12-06 [DAILY PULSE].md"

AID = {k: file_tags.analysis_id(k) for k in (ROOT_SRC, OTHER_SRC, NOFILE_SRC, PERS_SRC)}
HOSTILE = '"><script>alert(1)</script>'


def _doc(participants="[Alice Example, Bob Sample]", **fm) -> str:
    lines = ["---", "meeting_date: 2026-12-01", f"participants: {participants}"]
    lines += [f"{k}: {v}" for k, v in fm.items()]
    lines += ["---", "", "## Summary", "Synthetic."]
    return "\n".join(lines) + "\n"


def _entry(name: str, day: str) -> dict:
    return {
        "output_filename": name, "shareable_filename": None, "category": "STANDUP",
        "prompt_key": "STANDUP", "model": "claude-sonnet-4-6", "cost_usd": 0.1,
        "analyzed_at": f"{day}T09:30:00Z", "duration_seconds": 5, "mode": "transcript",
    }


@pytest.fixture
def client(workcall):
    app = ui.create_app()
    app.testing = True
    return app.test_client()


@pytest.fixture
def tree(workcall):
    w = workcall
    pers = w.analyzed / "_Personal"
    pers.mkdir(parents=True)
    (w.analyzed / ROOT).write_text(_doc(meeting_type="design-review"), encoding="utf-8")
    (w.analyzed / OTHER).write_text(_doc(participants="[Carol Fixture]"), encoding="utf-8")
    (pers / PERS).write_text(_doc(participants="[Dana Private]", meeting_type="1-on-1"), encoding="utf-8")
    (w.analyzed / PULSE).write_text("# Pulse\n", encoding="utf-8")
    w.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    w.manifest_path.write_text(json.dumps({
        ROOT_SRC: _entry(ROOT, "2026-12-05"),
        OTHER_SRC: _entry(OTHER, "2026-12-04"),
        NOFILE_SRC: _entry(NOFILE, "2026-12-03"),
        PERS_SRC: _entry(PERS, "2026-12-01"),
    }), encoding="utf-8")
    file_tags.set(AID[ROOT_SRC], tags=["budget", "q4-planning"])
    file_tags.set(AID[OTHER_SRC], tags=["vendor-x", "budget"])
    file_tags.set(AID[PERS_SRC], scope="personal", tags=["secret-tag"])
    ui._PARTICIPANTS_CACHE.clear()
    ui._MEETING_TYPE_CACHE.clear()
    return w


def _row_tag(html: str, needle: str) -> str:
    for m in re.finditer(r"<tr [^>]*>", html):
        if needle in m.group(0):
            return m.group(0)
    raise AssertionError(f"no <tr> carrying {needle!r}")


def _row_html(html: str, needle: str) -> str:
    start = html.index(_row_tag(html, needle))
    return html[start : html.index("</tr>", start)]


def _search(html: str, needle: str) -> list[str]:
    m = re.search(r'data-search="([^"]*)"', _row_tag(html, needle))
    return htmllib.unescape(m.group(1)).split()


def _qs(location: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlparse(location).query).items()}


def _datalist(html: str) -> list[str]:
    m = re.search(r'<datalist id="files-tag-vocab">(.*?)</datalist>', html, re.S)
    assert m, "vocabulary datalist missing"
    return [htmllib.unescape(v) for v in re.findall(r'<option value="([^"]*)"', m.group(1))]


def _edit_item(row: str) -> str | None:
    m = re.search(r'<button[^>]*role="menuitem"[^>]*data-tags-json=[^>]*>Edit tags…</button>', row)
    return m.group(0) if m else None


def _stored():
    return file_tags.load_strict()


# --- derived tags (pure) -------------------------------------------------------------

class TestDerivedTags:
    def test_all_namespaces(self):
        row = {"participants": "Alice Example, Bob O'Sample", "program": "SI-RCA", "scope": "siemens"}
        assert ui._derived_tags(row, "design-review") == [
            "person:alice-example", "person:bob-o-sample",
            "type:design-review", "program:SI-RCA", "scope:siemens",
        ]

    def test_missing_meeting_type_program_scope_omitted(self):
        assert ui._derived_tags({"participants": "Alice Example", "program": "", "scope": ""}, "") == [
            "person:alice-example",
        ]

    def test_no_participants(self):
        assert ui._derived_tags({"participants": "", "scope": "internal"}, "") == ["scope:internal"]

    def test_person_slug_trims_and_dedupes(self):
        row = {"participants": "  --Alice  Example!! , alice example, , Renée Exemple"}
        assert ui._derived_tags(row, "") == ["person:alice-example", "person:renée-exemple"]

    def test_meeting_type_slugged(self):
        assert ui._derived_tags({}, "Client SteerCo") == ["type:client-steerco"]

    def test_meeting_type_reader(self, tree):
        assert ui._meeting_type_for(tree.analyzed / ROOT) == "design-review"
        assert ui._meeting_type_for(tree.analyzed / OTHER) == ""
        assert ui._meeting_type_for(tree.analyzed / "missing.txt") == ""

    def test_meeting_type_reader_yaml_sexagesimal(self, tree):
        p = tree.analyzed / OTHER
        p.write_text(_doc(meeting_type="1:1"), encoding="utf-8")
        assert ui._meeting_type_for(p) == "1:1"

    def test_meeting_type_reader_cached_by_mtime(self, tree, monkeypatch):
        p = tree.analyzed / ROOT
        assert ui._meeting_type_for(p) == "design-review"
        monkeypatch.setattr(ui, "_read_head", lambda _p: (_ for _ in ()).throw(AssertionError("re-read")))
        assert ui._meeting_type_for(p) == "design-review"

    def test_rows_carry_manual_and_derived(self, tree):
        rows = {r["output"]: r for r in ui._annotate_scope(ui._analyzed_files())}
        assert rows[ROOT]["tags"] == ["budget", "q4-planning"]
        assert "type:design-review" in rows[ROOT]["derived_tags"]
        assert "scope:siemens" in rows[ROOT]["derived_tags"]
        assert "person:alice-example" in rows[ROOT]["derived_tags"]
        assert rows[PULSE]["tags"] == [] and rows[PULSE]["derived_tags"] == []

    def test_annotate_reads_sidecar_once(self, tree, monkeypatch):
        calls = []
        real = file_tags.load
        monkeypatch.setattr(file_tags, "load", lambda: calls.append(1) or real())
        ui._annotate_scope(ui._analyzed_files())
        assert len(calls) == 1


# --- row rendering ----------------------------------------------------------------------

class TestRender:
    def test_manual_tag_chips(self, client, tree):
        row = _row_html(client.get("/files").get_data(as_text=True), ROOT)
        chips = re.findall(r'<button type="button" class="ta-badge ta-badge-tag"[^>]*>', row)
        assert len(chips) == 2
        assert 'aria-label="Filter by tag budget"' in chips[0]
        assert 'aria-label="Filter by tag q4-planning"' in chips[1]

    def test_search_contains_manual_and_derived(self, client, tree):
        words = _search(client.get("/files").get_data(as_text=True), ROOT)
        for w in ("budget", "q4-planning", "person:alice-example", "person:bob-sample",
                  "type:design-review", "scope:siemens"):
            assert w in words

    def test_filter_box_mentions_tags(self, client, tree):
        html = client.get("/files").get_data(as_text=True)
        box = re.search(r'<input id="files-search"[^>]*>', html, re.S).group(0)
        assert "tag" in re.search(r'aria-label="([^"]*)"', box).group(1).lower()
        assert "tag" in re.search(r'placeholder="([^"]*)"', box).group(1).lower()

    def test_edit_tags_menu_item(self, client, tree):
        row = _row_html(client.get("/files").get_data(as_text=True), ROOT)
        item = _edit_item(row)
        assert item and 'tabindex="-1"' in item
        raw = re.search(r'data-tags-json="([^"]*)"', item).group(1)
        assert json.loads(htmllib.unescape(raw)) == ["budget", "q4-planning"]
        assert f'data-aid="{AID[ROOT_SRC]}"' in item

    def test_dialog_rendered_once_with_form(self, client, tree):
        html = client.get("/files?loc=root&scope=siemens").get_data(as_text=True)
        assert html.count('<dialog id="files-tags-dialog"') == 1
        dlg = re.search(r'<dialog id="files-tags-dialog".*?</dialog>', html, re.S).group(0)
        assert "<table" not in dlg
        form = re.search(r'<form[^>]*method="post"[^>]*action="/files/set-tags"[^>]*>.*?</form>', dlg, re.S).group(0)
        for name, value in (("aid", ""), ("tags", ""), ("loc", "root"), ("scope", "siemens")):
            assert f'<input type="hidden" name="{name}" value="{value}">' in form
        assert re.search(r'<input[^>]*list="files-tag-vocab"', dlg)
        assert re.search(r'<button type="submit"[^>]*>Save</button>', dlg)
        assert re.search(r'<button type="button"[^>]*>Cancel</button>', dlg)
        assert re.search(r'<button type="button"[^>]*>Add</button>', dlg)

    def test_datalist_vocabulary_from_other_rows(self, client, tree):
        assert _datalist(client.get("/files").get_data(as_text=True)) == ["budget", "q4-planning", "vendor-x"]

    def test_synthesis_row_has_no_tags(self, client, tree):
        row = _row_html(client.get("/files").get_data(as_text=True), PULSE)
        assert "ta-badge-tag" not in row and _edit_item(row) is None

    def test_missing_analysis_row_not_editable(self, client, tree):
        row = _row_html(client.get("/files").get_data(as_text=True), NOFILE_SRC)
        assert _edit_item(row) is None

    def test_tags_error_disables_editor(self, client, tree):
        tree.config.file_tags_path.write_text("{not json", encoding="utf-8")
        html = client.get("/files").get_data(as_text=True)
        assert "Edit tags" not in html
        assert "<dialog id=" not in html and "/files/set-tags" not in html


# --- privacy ------------------------------------------------------------------------------

class TestPrivacy:
    def test_default_view_personal_row_leaks_no_tags(self, client, tree):
        html = client.get("/files").get_data(as_text=True)
        row = _row_html(html, f'data-aid="{AID[PERS_SRC]}"')
        assert "(personal item)" in row
        assert "ta-badge-tag" not in row
        assert not any(w.startswith(("person:", "type:", "program:", "scope:")) for w in _search(html, f'data-aid="{AID[PERS_SRC]}"'))
        assert "secret-tag" not in html and "dana" not in html.lower() and "1-on-1" not in html

    def test_personal_tags_excluded_from_datalist_in_every_view(self, client, tree):
        for qs in ("", "?scope=personal", "?loc=all"):
            assert "secret-tag" not in _datalist(client.get(f"/files{qs}").get_data(as_text=True))

    def test_manual_personal_root_tags_excluded_from_vocab(self, client, tree):
        file_tags.set(AID[OTHER_SRC], scope="personal")
        html = client.get("/files").get_data(as_text=True)
        assert "vendor-x" not in html
        assert _datalist(html) == ["budget", "q4-planning"]

    def test_orphan_record_excluded_from_vocab(self, client, tree):
        file_tags.set("0123456789ab", tags=["orphan-tag"])
        assert "orphan-tag" not in client.get("/files").get_data(as_text=True)

    def test_personal_filter_shows_tags_but_no_editor(self, client, tree):
        html = client.get("/files?scope=personal").get_data(as_text=True)
        row = _row_html(html, PERS)
        assert 'aria-label="Filter by tag secret-tag"' in row
        assert "type:1-on-1" in _search(html, PERS)
        assert _edit_item(row) is None


# --- escaping -----------------------------------------------------------------------------

class TestEscaping:
    def test_hostile_tag_escaped_everywhere(self, client, tree):
        file_tags.set(AID[ROOT_SRC], tags=[HOSTILE, "it's"])
        html = client.get("/files").get_data(as_text=True)
        assert "<script>alert(1)" not in html
        row = _row_html(html, ROOT)
        raw = re.search(r'data-tags-json="([^"]*)"', _edit_item(row)).group(1)
        assert json.loads(htmllib.unescape(raw)) == [HOSTILE, "it's"]
        assert HOSTILE in _datalist(html)
        assert HOSTILE in htmllib.unescape(re.search(r'data-search="([^"]*)"', _row_tag(html, ROOT)).group(1))


# --- POST /files/set-tags ------------------------------------------------------------------

class TestSetTagsRoute:
    def test_happy_path(self, client, tree):
        file_tags.set(AID[ROOT_SRC], scope="internal")
        r = client.post("/files/set-tags", data={
            "aid": AID[ROOT_SRC], "tags": "Budget, New  Tag,budget", "loc": "root", "scope": "nonsiemens",
        })
        assert r.status_code == 302 and urlparse(r.headers["Location"]).path == "/files"
        q = _qs(r.headers["Location"])
        assert (q["ft"], q["loc"], q["scope"]) == ("ok", "root", "nonsiemens")
        assert q["flash"] == "Tags updated (2)"
        rec = _stored()[AID[ROOT_SRC]]
        assert rec["tags"] == ["budget", "new-tag"]
        assert rec["scope"] == "internal"

    def test_scope_not_written_when_absent(self, client, tree):
        client.post("/files/set-tags", data={"aid": AID[ROOT_SRC], "tags": "x"})
        assert _stored()[AID[ROOT_SRC]]["scope"] is None

    def test_empty_clears(self, client, tree):
        r = client.post("/files/set-tags", data={"aid": AID[ROOT_SRC], "tags": ""})
        assert _qs(r.headers["Location"])["flash"] == "Tags updated (0)"
        assert _stored()[AID[ROOT_SRC]]["tags"] == []

    def test_analysis_file_untouched(self, client, tree):
        before = (tree.analyzed / ROOT).read_bytes()
        client.post("/files/set-tags", data={"aid": AID[ROOT_SRC], "tags": "x"})
        assert (tree.analyzed / ROOT).read_bytes() == before

    @pytest.mark.parametrize("aid", ["deadbeef0000", "", AID[NOFILE_SRC]])
    def test_unknown_or_missing_analysis(self, client, tree, aid):
        before = tree.config.file_tags_path.read_bytes()
        r = client.post("/files/set-tags", data={"aid": aid, "tags": "x", "scope": "siemens"})
        q = _qs(r.headers["Location"])
        assert (q["ft"], q["flash"], q["scope"]) == ("err", "Analysis not found", "siemens")
        assert tree.config.file_tags_path.read_bytes() == before

    def test_personal_refused(self, client, tree):
        before = tree.config.file_tags_path.read_bytes()
        r = client.post("/files/set-tags", data={"aid": AID[PERS_SRC], "tags": "x", "scope": "personal"})
        q = _qs(r.headers["Location"])
        assert q["ft"] == "err" and q["flash"].startswith("Personal item")
        assert q["scope"] == "personal"
        assert tree.config.file_tags_path.read_bytes() == before

    def test_model_personal_refused(self, client, tree):
        (tree.analyzed / OTHER).write_text(_doc(scope="personal"), encoding="utf-8")
        before = tree.config.file_tags_path.read_bytes()
        r = client.post("/files/set-tags", data={"aid": AID[OTHER_SRC], "tags": "x"})
        assert _qs(r.headers["Location"])["ft"] == "err"
        assert tree.config.file_tags_path.read_bytes() == before

    def test_unreadable_sidecar_refused_no_write(self, client, tree):
        tree.config.file_tags_path.write_text("{not json", encoding="utf-8")
        r = client.post("/files/set-tags", data={"aid": AID[ROOT_SRC], "tags": "x", "loc": "archived"})
        q = _qs(r.headers["Location"])
        assert q["ft"] == "err" and "unreadable" in q["flash"] and q["loc"] == "archived"
        assert q["flash"].startswith("Tags unchanged")
        assert tree.config.file_tags_path.read_text(encoding="utf-8") == "{not json"

    @pytest.mark.parametrize("bad, needle", [
        ("ok,person:bob", "reserved"),
        ("x" * 41, "40"),
        (",".join(f"t{i}" for i in range(21)), "20"),
    ])
    def test_invalid_tags_flash(self, client, tree, bad, needle):
        before = tree.config.file_tags_path.read_bytes()
        r = client.post("/files/set-tags", data={"aid": AID[ROOT_SRC], "tags": bad})
        q = _qs(r.headers["Location"])
        assert q["ft"] == "err" and needle in q["flash"]
        assert tree.config.file_tags_path.read_bytes() == before
