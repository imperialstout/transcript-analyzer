"""/files page: covered-range badge and model-range "check dates" warning.

Synthetic fixtures only; everything lives under the per-test tmp Workcall.
"""

import json
import re

import pytest

from analyzer import ui

EXPLICIT = "2026-12-05T09-00-00 - Slack Canvas - 2026-12-05 [ANALYZED].md"
MODEL = "2026-12-04T09-00-00 - Slack Summary - 2026-12-04 [ANALYZED].md"
PLAIN = "2026-12-03T09-00-00 - Siemens Sync - 2026-12-03 [ANALYZED].txt"
BROKEN = "2026-12-02T09-00-00 - Broken Header - 2026-12-02 [ANALYZED].txt"


def _doc(*lines: str) -> str:
    return "\n".join(["---", *lines, "---", "", "## Summary", "Synthetic."]) + "\n"


def _entry(name: str, day: str) -> dict:
    return {
        "output_filename": name, "shareable_filename": None, "category": "STANDUP",
        "prompt_key": "STANDUP", "model": "claude-sonnet-4-6", "cost_usd": 0.1,
        "analyzed_at": f"{day}T09:30:00Z", "duration_seconds": 5, "mode": "transcript",
    }


@pytest.fixture
def client(workcall):
    a = workcall.analyzed
    (a / EXPLICIT).write_text(_doc(
        "meeting_date: 2026-12-05", "period_start: 2026-12-01",
        "period_end: 2026-12-05", "period_source: explicit",
    ), encoding="utf-8")
    (a / MODEL).write_text(_doc(
        "meeting_date: 2026-12-04", "period_start: 2026-11-28",
        "period_end: 2026-12-04", "period_source: model",
    ), encoding="utf-8")
    (a / PLAIN).write_text(_doc("meeting_date: 2026-12-03"), encoding="utf-8")
    (a / BROKEN).write_text("---\nperiod_start: [unclosed\nperiod_source: : :\n---\n", encoding="utf-8")
    workcall.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    workcall.manifest_path.write_text(json.dumps({
        "Slack Canvas.md": _entry(EXPLICIT, "2026-12-05"),
        "Slack Summary.md": _entry(MODEL, "2026-12-04"),
        "Siemens Sync.txt": _entry(PLAIN, "2026-12-03"),
        "Broken Header.txt": _entry(BROKEN, "2026-12-02"),
    }), encoding="utf-8")
    ui._PARTICIPANTS_CACHE.clear()
    ui._PERIOD_CACHE.clear()
    app = ui.create_app()
    app.testing = True
    return app.test_client()


def _cell(html: str, name: str) -> str:
    for m in re.finditer(r'<td class="td-source">(.*?)</td>', html, re.S):
        if name in m.group(1):
            return m.group(1)
    raise AssertionError(f"no Analysis cell carrying {name!r}")


@pytest.fixture
def html(client):
    resp = client.get("/files?loc=all")
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def test_explicit_range_gets_range_badge_only(html):
    cell = _cell(html, EXPLICIT)
    assert "ta-badge-range" in cell
    assert "Dec 1–5" in cell
    assert "check dates" not in cell


def test_model_range_gets_check_dates_warning(html):
    cell = _cell(html, MODEL)
    assert "Nov 28–Dec 4" in cell
    assert "check dates" in cell
    assert "Covered range was inferred by the model — verify" in cell


def test_single_day_file_has_no_period_badges(html):
    cell = _cell(html, PLAIN)
    assert "ta-badge-range" not in cell
    assert "check dates" not in cell


def test_malformed_frontmatter_renders_without_badges(html):
    cell = _cell(html, BROKEN)
    assert "ta-badge-range" not in cell
    assert "check dates" not in cell
