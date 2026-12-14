"""/files page: archived badge, Root/Archived/All control, participants-aware filter.

Synthetic fixtures only. Rows come from the manifest; the analysis file is located
by the NFC filename walk, so an archived analysis is just a file under `_Archive/`.
"""

import json
import os
import re

import pytest

from analyzer import ui
from conftest import CANNED_ANALYSIS

ROOT_NAME = "2026-12-01T09-00-00 - Root Sync - 2026-12-01 [ANALYZED].txt"
ARCH_NAME = "2026-11-20T09-00-00 - Archived Sync - 2026-11-20 [ANALYZED].txt"
SUPER_NAME = "2026-11-10T09-00-00 - Superseded Sync - 2026-11-10 [ANALYZED].txt"
MISSING_NAME = "2026-11-01T09-00-00 - Missing Sync - 2026-11-01 [ANALYZED].txt"

FENCED = (
    "```yaml\n---\nmeeting_date: 2026-11-10\n"
    "participants: [Carol Fixture, Dan Placeholder]\n---\n```\n\n## Summary\nx\n"
)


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
def mixed(workcall):
    arch = workcall.analyzed / "_Archive" / "2026-12"
    sup = workcall.analyzed / "_Archive" / "_Superseded"
    arch.mkdir(parents=True)
    sup.mkdir(parents=True)
    (workcall.analyzed / ROOT_NAME).write_text(CANNED_ANALYSIS, encoding="utf-8")
    (arch / ARCH_NAME).write_text(CANNED_ANALYSIS, encoding="utf-8")
    (sup / SUPER_NAME).write_text(FENCED, encoding="utf-8")
    workcall.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    workcall.manifest_path.write_text(json.dumps({
        "Root Sync.txt": _entry(ROOT_NAME, "2026-12-01"),
        "Archived Sync.txt": _entry(ARCH_NAME, "2026-11-20"),
        "Superseded Sync.txt": _entry(SUPER_NAME, "2026-11-10"),
        "Missing Sync.txt": _entry(MISSING_NAME, "2026-11-01"),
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


def _by_output(rows: list[dict]) -> dict[str, dict]:
    return {r["output"]: r for r in rows}


class TestRowData:
    def test_archived_flag_by_path_parts(self, mixed):
        rows = _by_output(ui._analyzed_files())
        assert rows[ROOT_NAME]["archived"] is False
        assert rows[ARCH_NAME]["archived"] is True
        assert rows[SUPER_NAME]["archived"] is True       # _Archive/_Superseded counts
        assert rows[MISSING_NAME]["archived"] is False    # no output_path

    def test_participants_comma_joined(self, mixed):
        rows = _by_output(ui._analyzed_files())
        assert rows[ROOT_NAME]["participants"] == "Alice Example, Bob Sample"

    def test_participants_found_after_yaml_fence(self, mixed):
        rows = _by_output(ui._analyzed_files())
        assert rows[SUPER_NAME]["participants"] == "Carol Fixture, Dan Placeholder"

    def test_missing_file_gives_empty_participants(self, mixed):
        assert _by_output(ui._analyzed_files())[MISSING_NAME]["participants"] == ""

    def test_unreadable_file_gives_empty_participants(self, mixed, monkeypatch):
        def boom(path):
            raise PermissionError("denied")
        monkeypatch.setattr(ui, "_read_head", boom)
        ui._PARTICIPANTS_CACHE.clear()
        rows = _by_output(ui._analyzed_files())
        assert rows[ROOT_NAME]["participants"] == ""

    def test_closing_delimiter_beyond_head_is_skipped(self, mixed):
        p = mixed.analyzed / ROOT_NAME
        p.write_text(
            "---\nnotes: " + ("x" * 5000) + "\nparticipants: [Late Person]\n---\nbody\n",
            encoding="utf-8",
        )
        ui._PARTICIPANTS_CACHE.clear()
        assert _by_output(ui._analyzed_files())[ROOT_NAME]["participants"] == ""

    def test_only_head_is_read(self, mixed):
        p = mixed.analyzed / ROOT_NAME
        p.write_text(CANNED_ANALYSIS + ("y" * 100_000), encoding="utf-8")
        assert len(ui._read_head(p)) <= ui._HEAD_BYTES

    def test_cache_skips_reread_when_unchanged(self, mixed, monkeypatch):
        p = mixed.analyzed / ROOT_NAME
        calls = []
        real = ui._read_head
        monkeypatch.setattr(ui, "_read_head", lambda path: (calls.append(path), real(path))[1])
        ui._PARTICIPANTS_CACHE.clear()

        assert ui._participants_for(p) == "Alice Example, Bob Sample"
        assert ui._participants_for(p) == "Alice Example, Bob Sample"
        assert len(calls) == 1

        st = p.stat()
        os.utime(p, (st.st_atime, st.st_mtime + 10))
        ui._participants_for(p)
        assert len(calls) == 2


class TestFilesPageRender:
    def test_renders_200(self, client, mixed):
        assert client.get("/files").status_code == 200

    def test_archived_row_has_badge_and_data_attr(self, client, mixed):
        html = client.get("/files").get_data(as_text=True)
        assert 'data-archived="1"' in _row_tag(html, ARCH_NAME)
        assert 'data-archived="1"' in _row_tag(html, SUPER_NAME)
        arch_row = _row_html(html, ARCH_NAME)
        assert "ta-badge-archived" in arch_row
        assert "In Analyzed/_Archive" in arch_row

    def test_root_row_has_no_badge(self, client, mixed):
        html = client.get("/files").get_data(as_text=True)
        assert 'data-archived="0"' in _row_tag(html, ROOT_NAME)
        assert "ta-badge-archived" not in _row_html(html, ROOT_NAME)
        assert 'data-archived="0"' in _row_tag(html, MISSING_NAME)

    def test_participants_in_filter_data_attribute_not_a_column(self, client, mixed):
        html = client.get("/files").get_data(as_text=True)
        assert "Alice Example, Bob Sample" in _row_tag(html, ROOT_NAME)
        assert "Alice Example" not in _row_html(html, ROOT_NAME).split(">", 1)[1]
        assert "Carol Fixture" in _row_tag(html, SUPER_NAME)

    def _pressed(self, html: str) -> dict[str, str]:
        out = {}
        for tag in re.findall(r"<button[^>]*data-loc=\"[^\"]+\"[^>]*>", html):
            loc = re.search(r'data-loc="([^"]+)"', tag).group(1)
            out[loc] = re.search(r'aria-pressed="(true|false)"', tag).group(1)
        return out

    def test_default_is_all(self, client, mixed):
        html = client.get("/files").get_data(as_text=True)
        assert self._pressed(html) == {"root": "false", "archived": "false", "all": "true"}

    @pytest.mark.parametrize("loc", ["root", "archived", "all"])
    def test_query_param_selects_state(self, client, mixed, loc):
        html = client.get(f"/files?loc={loc}").get_data(as_text=True)
        pressed = self._pressed(html)
        assert pressed[loc] == "true"
        assert [k for k, v in pressed.items() if v == "true"] == [loc]

    def test_unknown_loc_falls_back_to_all(self, client, mixed):
        html = client.get("/files?loc=bogus").get_data(as_text=True)
        assert self._pressed(html)["all"] == "true"

    def test_control_is_labelled_group(self, client, mixed):
        html = client.get("/files").get_data(as_text=True)
        assert re.search(r'role="group"[^>]*aria-label="[^"]+"', html)

    def test_missing_analysis_row_still_renders(self, client, mixed):
        html = client.get("/files").get_data(as_text=True)
        assert MISSING_NAME in html
