"""/slack-paste form, confirm and supersede routes; /files ignoring superseded items.

Synthetic fixtures only; everything lives under the per-test tmp Workcall.
"""

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from analyzer import filing, manifest, supersede, ui

NEW = "2026-12-05 Slack Canvas (covers 2026-12-01 to 2026-12-05).md"
OLD_OUT = filing.build_output_filename(NEW, run_time=datetime(2026, 12, 6, 9, 0, 0))[0]
FORM = {"start": "2026-12-01", "end": "2026-12-05", "title": "Slack Canvas", "content": "# canvas body\n"}


@pytest.fixture
def client(workcall):
    app = ui.create_app()
    app.testing = True
    return app.test_client()


def _write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _set_manifest(w, entries: dict) -> None:
    w.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    w.manifest_path.write_text(json.dumps(entries), encoding="utf-8")


def _analysis_text() -> str:
    return (
        "---\nmeeting_date: 2026-12-05\nperiod_start: 2026-12-01\nperiod_end: 2026-12-05\n"
        "workstream: SI RCA\nscope: siemens\n---\n\nbody\n"
    )


@pytest.fixture
def analyzed(workcall):
    """An already-analyzed Slack canvas for Dec 1-5: analysis in root, source in _Processed."""
    w = workcall
    _write(w.analyzed / OLD_OUT, _analysis_text())
    _write(w.processed / "2026-12" / NEW, "slack text")
    _set_manifest(w, {NEW: {
        "mode": "transcript", "output_filename": OLD_OUT, "analyzed_at": "2026-12-06T09:00:00+00:00",
    }})
    return w


def _inbox_files(w) -> list[str]:
    return sorted(p.name for p in w.inbox.iterdir() if p.is_file())


def _tree(w) -> dict:
    return {str(p): p.read_bytes() for p in sorted(w.root.rglob("*")) if p.is_file()}


class TestForm:
    def test_defaults_and_hint_render(self, client, workcall):
        _write(workcall.inbox / "2026-12-04 Slack Canvas.md")
        html = client.get("/slack-paste").get_data(as_text=True)
        assert 'type="date"' in html and 'name="start"' in html and 'name="end"' in html
        assert 'name="title"' in html and 'value="Slack Canvas"' in html
        assert 'name="content"' in html
        assert "Last covered through Dec 4 (Fri)" in html
        assert str(workcall.inbox) in html
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        assert f'max="{tomorrow}"' in html
        # Default range starts the day after the last covered end.
        assert re.search(r'name="start"[^>]*value="2026-12-05"|value="2026-12-05"[^>]*name="start"', html)

    def test_hint_when_nothing_found(self, client, workcall):
        html = client.get("/slack-paste").get_data(as_text=True)
        assert "No Slack summaries found yet" in html

    def test_archive_dirs_feed_the_hint(self, client, workcall):
        _write(workcall.analyzed / "_Archive" / "2026-11" / "2026-11-20 Slack Canvas [ANALYZED].txt",
               "---\nmeeting_date: 2026-11-20\n---\nx\n")
        html = client.get("/slack-paste").get_data(as_text=True)
        assert "Last covered through Nov 20 (Fri)" in html

    def test_shows_filename_to_be_written(self, client, workcall):
        html = client.get("/slack-paste").get_data(as_text=True)
        assert re.search(r"Slack Canvas[^<]*\.md", html)


class TestSave:
    def test_range_filename_written(self, client, workcall):
        r = client.post("/slack-paste", data=FORM)
        assert r.status_code == 302 and "Saved" in r.headers["Location"]
        assert (workcall.inbox / NEW).read_text(encoding="utf-8") == FORM["content"]

    def test_single_day_filename(self, client, workcall):
        r = client.post("/slack-paste", data={**FORM, "start": "2026-12-05", "end": "2026-12-05"})
        assert r.status_code == 302
        assert _inbox_files(workcall) == ["2026-12-05 Slack Canvas.md"]

    def test_blank_title_defaults(self, client, workcall):
        client.post("/slack-paste", data={**FORM, "title": "  "})
        assert _inbox_files(workcall) == [NEW]

    @pytest.mark.parametrize("override", [
        {"start": "garbage"},
        {"end": ""},
        {"start": "2026-12-06", "end": "2026-12-01"},
        {"start": "2025-01-01", "end": "2026-12-05"},          # span too long
        {"start": "2099-01-01", "end": "2099-01-02"},          # future
        {"content": "   \n"},
    ])
    def test_validation_errors_preserve_input(self, client, workcall, override):
        data = {**FORM, "content": "KEEP ME <b>please</b>", **override}
        r = client.post("/slack-paste", data=data)
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "ta-flash-err" in html
        assert _inbox_files(workcall) == []
        if "content" not in override:
            assert "KEEP ME &lt;b&gt;please&lt;/b&gt;" in html
        for k in ("start", "end"):
            if k not in override:
                assert f'value="{data[k]}"' in html

    def test_inbox_collision_refused_content_preserved(self, client, workcall):
        _write(workcall.inbox / NEW, "pending original")
        r = client.post("/slack-paste", data={**FORM, "content": "NEW TEXT"})
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "ta-flash-err" in html and "already exists" in html
        assert "NEW TEXT" in html
        assert (workcall.inbox / NEW).read_text(encoding="utf-8") == "pending original"

    def test_partial_overlap_is_non_blocking(self, client, workcall):
        old = "2026-12-03 Slack Canvas (covers 2026-11-30 to 2026-12-03).md"
        out = filing.build_output_filename(old, run_time=datetime(2026, 12, 4, 9, 0, 0))[0]
        _write(workcall.analyzed / out, _analysis_text())
        _set_manifest(workcall, {old: {"mode": "transcript", "output_filename": out,
                                       "analyzed_at": "2026-12-04T09:00:00+00:00"}})
        r = client.post("/slack-paste", data=FORM)
        assert r.status_code == 302
        assert (workcall.inbox / NEW).exists()
        landed = client.get(r.headers["Location"]).get_data(as_text=True)
        assert "overlaps" in landed and "ta-flash-ok" in landed
        assert (workcall.analyzed / out).exists()


class TestConfirm:
    def test_confirm_page_shown_nothing_written(self, client, analyzed):
        before = _tree(analyzed)
        r = client.post("/slack-paste", data=FORM)
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "Dec 1–5 was analyzed on" in html and "Replace it?" in html
        assert OLD_OUT in html and "#superseded-" in html
        assert 'action="/slack-paste/supersede"' in html
        for name in ("start", "end", "title", "content"):
            assert f'type="hidden" name="{name}"' in html
        assert _tree(analyzed) == before

    def test_confirm_lists_mentions(self, client, analyzed):
        _write(analyzed.analyzed / "2026-12-06 [DAILY PULSE].md", f"used {OLD_OUT}")
        html = client.post("/slack-paste", data=FORM).get_data(as_text=True)
        assert "2026-12-06 [DAILY PULSE].md" in html
        assert "already used the old analysis" in html

    def test_confirm_applies(self, client, analyzed):
        r = client.post("/slack-paste/supersede", data=FORM)
        assert r.status_code == 302 and "Replaced" in r.headers["Location"]
        w = analyzed
        assert not (w.analyzed / OLD_OUT).exists()
        assert OLD_OUT in {p.name for p in (w.analyzed / "_Superseded").rglob("*")}
        assert not (w.processed / "2026-12" / NEW).exists()
        assert NEW in {p.name for p in (w.processed / "_Superseded").rglob("*")}
        keys = list(manifest.load())
        assert NEW not in keys and any(manifest.is_superseded_key(k) for k in keys)
        assert (w.inbox / NEW).read_text(encoding="utf-8") == FORM["content"]

    def test_confirm_refuses_on_blockers(self, client, analyzed):
        _write(analyzed.inbox / NEW, "pending")
        before = _tree(analyzed)
        r = client.post("/slack-paste/supersede", data=FORM)
        assert r.status_code == 200
        assert "ta-flash-err" in r.get_data(as_text=True)
        assert _tree(analyzed) == before

    def test_confirm_revalidates(self, client, analyzed):
        before = _tree(analyzed)
        r = client.post("/slack-paste/supersede", data={**FORM, "start": "nope"})
        assert r.status_code == 200 and "ta-flash-err" in r.get_data(as_text=True)
        assert _tree(analyzed) == before

    def test_apply_failure_does_not_write_new_file(self, client, analyzed, monkeypatch):
        monkeypatch.setattr(supersede, "apply", lambda p: supersede.Result(done=[], failed=["boom"]))
        r = client.post("/slack-paste/supersede", data=FORM)
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "ta-flash-err" in html and "boom" in html
        assert not (analyzed.inbox / NEW).exists()

    def test_confirm_with_nothing_to_supersede_just_saves(self, client, workcall):
        r = client.post("/slack-paste/supersede", data=FORM)
        assert r.status_code == 302
        assert (workcall.inbox / NEW).exists()


class TestFilesIgnoreSuperseded:
    def test_superseded_rows_and_files_hidden(self, client, analyzed):
        sup_out = "2026-12-06T10-00-00 - Old - 2026-12-05 [ANALYZED].txt"
        sup_key = f"Old.md{manifest.SUPERSEDED_MARK}20261207T000000"
        _write(analyzed.analyzed / "_Superseded" / "2026-12" / sup_out, _analysis_text())
        _set_manifest(analyzed, {
            NEW: {"mode": "transcript", "output_filename": OLD_OUT, "analyzed_at": "2026-12-06T09:00:00+00:00"},
            sup_key: {"mode": "transcript", "output_filename": sup_out, "analyzed_at": "2026-12-06T10:00:00+00:00"},
        })
        rows = ui._analyzed_files()
        assert [r["source"] for r in rows] == [NEW]
        html = client.get("/files").get_data(as_text=True)
        assert sup_out not in html and "superseded" not in html.lower().replace("_superseded", "")
