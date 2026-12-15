"""/files page: Scope column, ?scope= filter, composition with ?loc=, count heading.

Synthetic fixtures only; everything lives under the per-test tmp Workcall.
"""

import json
import re

import pytest

from analyzer import file_tags, ui

SIEM = "2026-12-05T09-00-00 - Siemens Sync - 2026-12-05 [ANALYZED].txt"
INTERNAL = "2026-12-04T09-00-00 - Internal Sync - 2026-12-04 [ANALYZED].txt"
OTHER = "2026-12-03T09-00-00 - Other Client Sync - 2026-12-03 [ANALYZED].txt"
PERSONAL = "2026-12-02T09-00-00 - Personal Note - 2026-12-02 [ANALYZED].txt"
ARCH_INT = "2026-11-20T09-00-00 - Archived Internal - 2026-11-20 [ANALYZED].txt"
ARCH_SIEM = "2026-11-19T09-00-00 - Archived Siemens - 2026-11-19 [ANALYZED].txt"
MISSING = "2026-11-01T09-00-00 - Missing Sync - 2026-11-01 [ANALYZED].txt"

ALL_VISIBLE = {SIEM, INTERNAL, OTHER, PERSONAL, ARCH_INT, ARCH_SIEM, MISSING}
# The mixed views redact personal rows to their analysis_id (C2), so map it back.
_BY_AID = {file_tags.analysis_id("Personal Note.txt"): PERSONAL}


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


@pytest.fixture
def client(workcall):
    app = ui.create_app()
    app.testing = True
    return app.test_client()


@pytest.fixture
def scoped(workcall):
    arch = workcall.analyzed / "_Archive" / "2026-12"
    pers = workcall.analyzed / "_Personal"
    arch.mkdir(parents=True)
    pers.mkdir(parents=True)
    (workcall.analyzed / SIEM).write_text(_doc(), encoding="utf-8")
    (workcall.analyzed / INTERNAL).write_text(_doc(scope="internal"), encoding="utf-8")
    (workcall.analyzed / OTHER).write_text(_doc(source_file="Other Sync.txt"), encoding="utf-8")
    (pers / PERSONAL).write_text(_doc(), encoding="utf-8")
    (arch / ARCH_INT).write_text(_doc(scope="internal"), encoding="utf-8")
    (arch / ARCH_SIEM).write_text(_doc(scope="siemens"), encoding="utf-8")
    file_tags.set(file_tags.analysis_id("Other Sync.txt"), scope="other-client")
    workcall.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    workcall.manifest_path.write_text(json.dumps({
        "Siemens Sync.txt": _entry(SIEM, "2026-12-05"),
        "Internal Sync.txt": _entry(INTERNAL, "2026-12-04"),
        "Other Sync.txt": _entry(OTHER, "2026-12-03"),
        "Personal Note.txt": _entry(PERSONAL, "2026-12-02"),
        "Archived Internal.txt": _entry(ARCH_INT, "2026-11-20"),
        "Archived Siemens.txt": _entry(ARCH_SIEM, "2026-11-19"),
        "Missing Sync.txt": _entry(MISSING, "2026-11-01"),
    }), encoding="utf-8")
    ui._PARTICIPANTS_CACHE.clear()
    return workcall


def _row_tag(html: str, name: str) -> str:
    for m in re.finditer(r"<tr [^>]*>", html):
        if name in m.group(0):
            return m.group(0)
    raise AssertionError(f"no <tr> carrying {name!r}")


def _row_html(html: str, name: str) -> str:
    start = html.index(_row_tag(html, name))
    return html[start : html.index("</tr>", start)]


def _shown(html: str) -> set[str]:
    """Names of rows the server renders as visible (no inline display:none)."""
    out = set()
    for tag in re.findall(r"<tr [^>]*data-search=[^>]*>", html):
        if "display:none" in tag:
            continue
        m = re.search(r"(\d{4}-\d\d-\d\dT[\d-]+ - [^\"]*?\[ANALYZED\]\.txt)", tag)
        out.add(m.group(1) if m else _BY_AID[re.search(r'data-aid="([^"]+)"', tag).group(1)])
    return out


def _heading(html: str) -> str:
    m = re.search(r'<h2[^>]*id="files-heading"[^>]*>(.*?)</h2>', html, re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(1))).strip()


def _pressed(html: str, attr: str) -> dict[str, str]:
    out = {}
    for tag in re.findall(rf"<button[^>]*{attr}=\"[^\"]+\"[^>]*>", html):
        key = re.search(rf'{attr}="([^"]+)"', tag).group(1)
        out[key] = re.search(r'aria-pressed="(true|false)"', tag).group(1)
    return out


class TestScopeColumn:
    def test_row_data_scope_and_source(self, scoped):
        rows = {r["output"]: r for r in ui._annotate_scope(ui._analyzed_files())}
        assert (rows[SIEM]["scope"], rows[SIEM]["scope_source"]) == ("siemens", "default")
        assert (rows[INTERNAL]["scope"], rows[INTERNAL]["scope_source"]) == ("internal", "model")
        assert (rows[OTHER]["scope"], rows[OTHER]["scope_source"]) == ("other-client", "manual")
        assert (rows[PERSONAL]["scope"], rows[PERSONAL]["scope_source"]) == ("personal", "path")
        assert rows[MISSING]["scope"] == ""

    def test_sidecar_loaded_once_per_request(self, scoped, monkeypatch):
        calls = []
        real = file_tags.load
        monkeypatch.setattr(file_tags, "load", lambda: (calls.append(1), real())[1])
        ui._annotate_scope(ui._analyzed_files())
        assert len(calls) == 1

    @pytest.mark.parametrize(
        "name,scope,source",
        [
            (INTERNAL, "internal", "model"),
            (OTHER, "other-client", "manual"),
            (PERSONAL, "personal", "path"),
        ],
    )
    def test_badge_rendered_with_text_and_source_tooltip(self, client, scoped, name, scope, source):
        # Personal rows only carry their name under the Personal filter (C2 redaction).
        html = client.get("/files?scope=personal" if scope == "personal" else "/files").get_data(as_text=True)
        row = _row_html(html, name)
        m = re.search(r'<span class="ta-badge ta-badge-scope-([a-z-]+)"[^>]*title="([^"]*)"[^>]*>([^<]+)</span>', row)
        assert m, row
        assert m.group(1) == scope
        assert m.group(3).strip() == scope          # text, not colour alone
        assert source in m.group(2)
        assert f'data-scope="{scope}"' in _row_tag(html, name)

    def test_siemens_row_has_no_badge(self, client, scoped):
        html = client.get("/files").get_data(as_text=True)
        row = _row_html(html, SIEM)
        assert "ta-badge-scope-" not in row
        assert 'data-scope="siemens"' in _row_tag(html, SIEM)

    def test_missing_analysis_row_has_no_badge(self, client, scoped):
        html = client.get("/files").get_data(as_text=True)
        assert "ta-badge-scope-" not in _row_html(html, MISSING)
        assert 'data-scope=""' in _row_tag(html, MISSING)

    def test_scope_model_cost_shareable_columns_removed(self, client, scoped):
        html = client.get("/files").get_data(as_text=True)
        for h in ("Scope", "Model", "Cost", "Shareable"):
            assert f"<th>{h}</th>" not in html

    def test_text_filter_data_matches_scope(self, client, scoped):
        html = client.get("/files").get_data(as_text=True)
        search = re.search(r'data-search="([^"]*)"', _row_tag(html, OTHER)).group(1)
        assert "other-client" in search.split(" ")


class TestScopeFilter:
    def test_default_lists_every_row(self, client, scoped):
        html = client.get("/files").get_data(as_text=True)
        assert _shown(html) == ALL_VISIBLE
        assert _pressed(html, "data-scope-key") == {
            "all": "true", "siemens": "false", "nonsiemens": "false", "personal": "false",
        }

    def test_control_is_labelled_group(self, client, scoped):
        html = client.get("/files").get_data(as_text=True)
        assert re.search(r'id="files-scope"[^>]*role="group"[^>]*aria-label="[^"]+"', html) or re.search(
            r'role="group"[^>]*aria-label="[^"]*[Ss]cope[^"]*"', html
        )

    def test_nonsiemens(self, client, scoped):
        html = client.get("/files?scope=nonsiemens").get_data(as_text=True)
        assert _shown(html) == {INTERNAL, OTHER, ARCH_INT}
        assert _pressed(html, "data-scope-key")["nonsiemens"] == "true"

    def test_personal(self, client, scoped):
        html = client.get("/files?scope=personal").get_data(as_text=True)
        assert _shown(html) == {PERSONAL}

    def test_siemens(self, client, scoped):
        html = client.get("/files?scope=siemens").get_data(as_text=True)
        assert _shown(html) == {SIEM, ARCH_SIEM}

    def test_unknown_scope_falls_back_to_all(self, client, scoped):
        html = client.get("/files?scope=bogus").get_data(as_text=True)
        assert _shown(html) == ALL_VISIBLE
        assert _pressed(html, "data-scope-key")["all"] == "true"

    def test_composes_with_loc_archived(self, client, scoped):
        html = client.get("/files?loc=archived&scope=nonsiemens").get_data(as_text=True)
        assert _shown(html) == {ARCH_INT}
        assert _pressed(html, "data-loc")["archived"] == "true"
        assert _pressed(html, "data-scope-key")["nonsiemens"] == "true"

    def test_composes_with_loc_root(self, client, scoped):
        html = client.get("/files?loc=root&scope=siemens").get_data(as_text=True)
        assert _shown(html) == {SIEM}

    def test_loc_alone_filters_initial_render(self, client, scoped):
        html = client.get("/files?loc=archived").get_data(as_text=True)
        assert _shown(html) == {ARCH_INT, ARCH_SIEM}


class TestCountHeading:
    def test_unfiltered_heading_unchanged(self, client, scoped):
        assert _heading(client.get("/files").get_data(as_text=True)) == "Analyzed files — 7 total"

    @pytest.mark.parametrize(
        "qs",
        ["scope=nonsiemens", "scope=personal", "loc=archived", "loc=archived&scope=nonsiemens", "loc=root"],
    )
    def test_heading_count_equals_rows_shown(self, client, scoped, qs):
        html = client.get(f"/files?{qs}").get_data(as_text=True)
        n = len(_shown(html))
        assert _heading(html) == f"Analyzed files — {n} of 7 total"

    def test_heading_when_filter_matches_nothing(self, client, workcall):
        html = client.get("/files?scope=personal").get_data(as_text=True)
        assert "Analyzed files — 0 total" in _heading(html) + " "


class TestSetProgramRedirect:
    def _post(self, client, **extra):
        data = {"output": SIEM, "program": "DISW-RCA", **extra}
        return client.post("/files/set-program", data=data)

    def test_preserves_loc_and_scope(self, client, scoped):
        r = self._post(client, loc="archived", scope="nonsiemens")
        assert r.status_code == 302
        loc = r.headers["Location"]
        assert "loc=archived" in loc and "scope=nonsiemens" in loc

    def test_preserves_each_alone(self, client, scoped):
        assert "loc=root" in self._post(client, loc="root").headers["Location"]
        assert "scope=personal" in self._post(client, scope="personal").headers["Location"]

    def test_defaults_and_junk_are_dropped(self, client, scoped):
        loc = self._post(client, loc="all", scope="bogus").headers["Location"]
        assert "loc=" not in loc and "scope=" not in loc

    def test_empty_output_redirect_also_preserves(self, client, scoped):
        r = client.post("/files/set-program", data={"output": "", "loc": "root", "scope": "personal"})
        assert "loc=root" in r.headers["Location"] and "scope=personal" in r.headers["Location"]

    def test_forms_carry_current_filters(self, client, scoped):
        html = client.get("/files?loc=archived&scope=nonsiemens").get_data(as_text=True)
        row = _row_html(html, ARCH_INT)
        assert re.search(r'<input type="hidden" name="loc" value="archived">', row)
        assert re.search(r'<input type="hidden" name="scope" value="nonsiemens">', row)


class TestAdminProgramLabel:
    def test_admin_classified_row_labelled_internal_in_select(self, client, workcall):
        name = "2026-12-06T09-00-00 - Practice Team Tune-In - 2026-12-06 [ANALYZED].txt"
        (workcall.analyzed / name).write_text(_doc(workstream="internal", title="Tune-In"), encoding="utf-8")
        workcall.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        workcall.manifest_path.write_text(json.dumps({"Tune.txt": _entry(name, "2026-12-06")}), encoding="utf-8")
        ui._PARTICIPANTS_CACHE.clear()
        rows = ui._analyzed_files()
        assert rows[0]["program"] == ""
        assert rows[0]["program_admin"] is True
        html = client.get("/files").get_data(as_text=True)
        assert '<option value="">— internal —</option>' in _row_html(html, name)
