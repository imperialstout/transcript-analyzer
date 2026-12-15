"""Pinned-behavior tests for analyzer/notes_intake.py (characterization, not spec)."""
import dataclasses
from datetime import date
from pathlib import Path

import pytest

from analyzer import manifest
from analyzer import notes_intake as ni


# ---- _parse_header_date ---------------------------------------------------


@pytest.mark.parametrize("line,expected", [
    ("Jun 01, 2026", date(2026, 6, 1)),        # Gemini: abbreviated, padded
    ("June 1, 2026", date(2026, 6, 1)),        # Slack: full month, unpadded
    ("jun 01, 2026", date(2026, 6, 1)),        # case-insensitive month
    ("Sep 03, 2026", date(2026, 9, 3)),
    ("May 31, 2026", date(2026, 5, 31)),       # %b and %B agree on "May"
])
def test_parse_header_date_accepts(line, expected):
    assert ni._parse_header_date(line) == expected


@pytest.mark.parametrize("line", [
    "", "Weekly Sync", "2026-06-01", "Jun 1 2026", "Jun 01, 2026 ",
    "Sept 03, 2026", "Feb 30, 2026", "May 18–19, 2026",
])
def test_parse_header_date_rejects(line):
    assert ni._parse_header_date(line) is None


# ---- _date_from_filename --------------------------------------------------


@pytest.mark.parametrize("stem,expected", [
    ("Daily Slack Summary – June 1, 2026", date(2026, 6, 1)),
    ("Daily Slack Summary – Jun 01, 2026", date(2026, 6, 1)),
    ("Daily Status Summary – May 18–19, 2026", date(2026, 5, 19)),   # range -> later day
    ("Daily Status Summary – May 18-19, 2026", date(2026, 5, 19)),   # hyphen
    ("Daily Status Summary – May 18 — 19, 2026", date(2026, 5, 19)), # em dash
    ("Status – Jun 1 – 3, 2026", date(2026, 6, 3)),
    ("Weekly Summary - June 1, 2026 - extra", date(2026, 6, 1)),
])
def test_date_from_filename_matches(stem, expected):
    assert ni._date_from_filename(stem) == expected


@pytest.mark.parametrize("stem", [
    "No date here", "2026-06-01 Weekly", "Summary Sept 3, 2026", "Jun 2 2026",
    "Summary 30 May – 2 Jun 2026", "Summary May 30th, 2026",
])
def test_date_from_filename_no_match(stem):
    assert ni._date_from_filename(stem) is None


@pytest.mark.parametrize("stem,expected", [
    ("Daily Status Summary – May 30–Jun 2, 2026", date(2026, 6, 2)),
    ("Daily Status Summary – May 30 – Jun 2, 2026", date(2026, 6, 2)),
    ("Weekly – Jan 30 – Feb 2, 2026", date(2026, 2, 2)),
])
def test_month_crossing_range_with_single_trailing_year_resolves_to_end_date(stem, expected):
    # The regex only models `Mon D-D, YYYY`. For `Mon D - Mon D, YYYY` the
    # range alternative fails and re.search slides forward to the trailing
    # `Mon D, YYYY`, which happens to be the later (desired) date. Works by
    # accident, not by design; pinned so a regex rewrite keeps it.
    assert ni._date_from_filename(stem) == expected


# ---- parse_gemini_header --------------------------------------------------


def test_header_date_and_title_from_first_two_nonblank_lines():
    assert ni.parse_gemini_header("Jun 01, 2026\nWeekly Sync\nbody\n") == (date(2026, 6, 1), "Weekly Sync")


def test_header_blank_lines_and_padding_are_ignored():
    assert ni.parse_gemini_header("\n\n  Jun 01, 2026  \n  Weekly Sync \n") == (date(2026, 6, 1), "Weekly Sync")


def test_header_date_only_returns_no_title():
    assert ni.parse_gemini_header("Jun 01, 2026") == (date(2026, 6, 1), None)


@pytest.mark.parametrize("meta", ["Workstream: Siemens All", "Meeting Type: Daily Slack Summary", "  workstream : x"])
def test_header_metadata_second_line_means_no_title(meta):
    assert ni.parse_gemini_header(f"June 1, 2026\n{meta}\n") == (date(2026, 6, 1), None)


@pytest.mark.parametrize("text", ["", "   \n\n", "Weekly Sync\nJun 01, 2026"])
def test_header_without_date_on_first_line_is_none_none(text):
    assert ni.parse_gemini_header(text) == (None, None)


def test_header_utf8_bom_on_line_one_is_not_stripped_here():
    # _fetch_gdoc_text strips the BOM before this function sees the text.
    # parse_gemini_header itself does NOT: str.strip() leaves U+FEFF in place,
    # so a raw BOM-prefixed body fails to parse. Pinned so a future "fix"
    # (or removal of the upstream strip) is a conscious decision.
    assert ni.parse_gemini_header("﻿Jun 01, 2026\nTitle\n") == (None, None)


def test_header_parses_once_bom_is_stripped_like_fetch_gdoc_text_does():
    text = "﻿Jun 01, 2026\nTitle\n".lstrip("﻿")
    assert ni.parse_gemini_header(text) == (date(2026, 6, 1), "Title")


def test_fetch_gdoc_text_strips_bom_for_bytes_and_str():
    class _Exp:
        def __init__(self, payload):
            self.payload = payload

        def execute(self):
            return self.payload

    class _Files:
        def __init__(self, payload):
            self.payload = payload

        def export(self, **kw):
            return _Exp(self.payload)

    class _Svc:
        def __init__(self, payload):
            self.payload = payload

        def files(self):
            return _Files(self.payload)

    assert ni._fetch_gdoc_text("id", _Svc("﻿Jun 01, 2026".encode("utf-8"))) == "Jun 01, 2026"
    assert ni._fetch_gdoc_text("id", _Svc("﻿Jun 01, 2026")) == "Jun 01, 2026"


# ---- parse_frontmatter ----------------------------------------------------


def test_frontmatter_returns_metadata_and_text_unchanged():
    text = "---\nmeeting_date: 2026-06-01\nworkstream: X\n---\nbody\n"
    meta, full = ni.parse_frontmatter(text)
    assert meta == {"meeting_date": date(2026, 6, 1), "workstream": "X"}  # YAML parses ISO dates
    assert full == text


def test_frontmatter_tolerates_crlf_and_trailing_spaces_on_fences():
    meta, _ = ni.parse_frontmatter("---  \r\nmeeting_date: 2026-06-01\r\n---  \r\nx")
    assert meta == {"meeting_date": date(2026, 6, 1)}


@pytest.mark.parametrize("text", [
    "",
    "no frontmatter\n---\n",
    "\n---\na: 1\n---\n",        # fence must be line 1
    "---\na: 1\n",               # unterminated
    "---\na: [\n---\n",          # invalid YAML
    "---\n- x\n---\n",           # YAML list, not a mapping
    "---\n---\n",                # empty block -> None, not a dict
    "﻿---\na: 1\n---\n",    # BOM before the fence
])
def test_frontmatter_malformed_returns_none(text):
    assert ni.parse_frontmatter(text) is None


def test_validate_txt_flags_missing_and_empty_fields():
    assert ni.validate_txt({"meeting_date": "2026-06-01", "workstream": "", "meeting_type": None}) == [
        "workstream", "meeting_type",
    ]
    assert ni.validate_txt({"meeting_date": "x", "workstream": "y", "meeting_type": "z"}) == []


# ---- _file_summary_body: which date wins ---------------------------------


@pytest.fixture
def filing_env(tmp_path, monkeypatch):
    cfg = dataclasses.replace(
        ni.CONFIG,
        analyzed_path=tmp_path / "Analyzed",
        notes_path=tmp_path / "notes",
        notes_processed_path=tmp_path / "notes" / "_Processed",
        manifest_path=tmp_path / "processed.json",
    )
    (tmp_path / "notes").mkdir()
    monkeypatch.setattr(ni, "CONFIG", cfg)
    monkeypatch.setattr(manifest, "CONFIG", cfg)
    return cfg


def _file(cfg, stem: str, body: str):
    src = cfg.notes_path / f"{stem}.md"
    src.write_text(body, encoding="utf-8")
    entry = ni._file_summary_body(src, body)
    return entry, sorted(p.name for p in cfg.analyzed_path.iterdir()) if cfg.analyzed_path.exists() else []


_META = "Workstream: Siemens All Projects\nMeeting Type: Daily Slack Summary\n"


def test_body_line_one_date_is_used_when_filename_has_no_date(filing_env):
    entry, out = _file(filing_env, "Weekly Sync", f"Jun 01, 2026\n{_META}\nbody")
    assert entry is not None
    assert len(out) == 1 and out[0].endswith("Weekly Sync - 2026-06-01 [ANALYZED].txt")
    assert "meeting_date: 2026-06-01" in (filing_env.analyzed_path / out[0]).read_text()


def test_filename_date_is_used_when_body_has_no_date_on_line_one(filing_env):
    entry, out = _file(filing_env, "Daily Slack Summary – June 3, 2026", f"Some Title\n{_META}\nbody")
    assert entry is not None
    assert out[0].endswith("Daily Slack Summary – June 3, 2026 - 2026-06-03 [ANALYZED].txt")


def test_no_date_anywhere_fails_closed_and_leaves_source(filing_env):
    entry, out = _file(filing_env, "Weekly Sync", f"Some Title\n{_META}")
    assert entry is None and out == []
    assert (filing_env.notes_path / "Weekly Sync.md").exists()


def test_missing_workstream_fails_closed(filing_env):
    entry, out = _file(filing_env, "Weekly Sync", "Jun 01, 2026\nMeeting Type: x\n")
    assert entry is None and out == []


def test_successful_filing_moves_source_into_processed_month(filing_env):
    _file(filing_env, "Weekly Sync", f"Jun 01, 2026\n{_META}")
    assert (filing_env.notes_processed_path / "2026-06" / "Weekly Sync.md").exists()
    assert not (filing_env.notes_path / "Weekly Sync.md").exists()


# ---- KNOWN BUGS (desired behaviour; strict xfail until fixed) ------------


@pytest.mark.xfail(
    strict=True,
    reason="_file_summary_body prefers body line-1 date over the filename date; "
    "Slack summaries should be filed under the date in the filename.",
)
def test_filename_date_wins_over_body_line_one_date(filing_env):
    entry, out = _file(
        filing_env, "Daily Slack Summary – June 1, 2026", f"June 5, 2026\n{_META}\nbody"
    )
    assert entry is not None
    assert out[0].endswith(" - 2026-06-01 [ANALYZED].txt")
    assert "meeting_date: 2026-06-01" in (filing_env.analyzed_path / out[0]).read_text()


@pytest.mark.xfail(
    strict=True,
    reason="parse_gemini_header/_parse_header_date only accept `Mon D, YYYY`; a "
    "range header like `May 30 – Jun 2, 2026` returns (None, None). Desired: end date.",
)
def test_month_crossing_range_on_header_line_parses_to_end_date():
    assert ni.parse_gemini_header("May 30 – Jun 2, 2026\nWorkstream: X\n") == (date(2026, 6, 2), None)


@pytest.mark.xfail(
    strict=True,
    reason="_FILENAME_DATE_RE matches only the first `Mon D, YYYY` when both ends "
    "carry a year, so `May 30, 2026 – Jun 2, 2026` yields the START date. Desired: end date.",
)
def test_month_crossing_range_with_both_years_in_filename_resolves_to_end_date():
    assert ni._date_from_filename("Weekly Summary – May 30, 2026 – Jun 2, 2026") == date(2026, 6, 2)


@pytest.mark.xfail(
    strict=True,
    reason="_FILENAME_DATE_RE is month-first only; day-first names like "
    "`30 May – 2 Jun 2026` return None. Desired: end date.",
)
def test_day_first_month_crossing_range_in_filename_parses():
    assert ni._date_from_filename("Weekly Summary – 30 May – 2 Jun 2026") == date(2026, 6, 2)


# ---- scope: personal notes are quarantined (no LLM, no shareable/alerts/signals) ----


@pytest.fixture
def scope_env(filing_env, tmp_path, monkeypatch):
    from analyzer import file_tags
    monkeypatch.setattr(
        file_tags, "CONFIG",
        dataclasses.replace(file_tags.CONFIG, file_tags_path=tmp_path / "file-tags.json"),
    )
    return filing_env


def _personal_files(cfg):
    folder = cfg.analyzed_path / "_Personal"
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def _root_files(cfg):
    return sorted(p.name for p in cfg.analyzed_path.iterdir() if p.is_file())


def _file_files(cfg, stem: str, body: str):
    entry, _ = _file(cfg, stem, body)
    return entry, _root_files(cfg)


def test_scope_header_line_personal_is_quarantined(scope_env):
    entry, root = _file_files(scope_env, "Family Plans", f"Jun 01, 2026\n{_META}Scope: personal\n\nbody")
    assert entry is not None and root == []
    (name,) = _personal_files(scope_env)
    assert name.endswith("Family Plans - 2026-06-01 [ANALYZED].txt")
    text = (scope_env.analyzed_path / "_Personal" / name).read_text()
    assert "scope: personal" in text.split("---")[1]
    assert (scope_env.notes_processed_path / "_Personal" / "2026-06" / "Family Plans.md").exists()
    assert not (scope_env.notes_processed_path / "2026-06").exists()
    assert manifest.load()["Family Plans.md"]["output_filename"] == name


def test_scope_header_other_client_files_normally(scope_env):
    entry, root = _file_files(scope_env, "Acme Sync", f"Jun 01, 2026\n{_META}Scope: other-client\n\nbody")
    assert entry is not None and len(root) == 1
    assert "scope: other-client" in (scope_env.analyzed_path / root[0]).read_text().split("---")[1]
    assert (scope_env.notes_processed_path / "2026-06" / "Acme Sync.md").exists()


def test_invalid_scope_header_is_ignored_and_files_normally(scope_env):
    entry, root = _file_files(scope_env, "Weekly Sync", f"Jun 01, 2026\n{_META}Scope: banana\n\nbody")
    assert entry is not None and len(root) == 1
    assert "scope:" not in (scope_env.analyzed_path / root[0]).read_text().split("---")[1]
    assert _personal_files(scope_env) == []


def test_scope_prose_in_body_is_not_a_valid_scope(scope_env):
    entry, root = _file_files(scope_env, "Weekly Sync", f"Jun 01, 2026\n{_META}\nScope: personal finance tooling\n")
    assert entry is not None and len(root) == 1
    assert _personal_files(scope_env) == []


def test_manual_sidecar_personal_overrides_note_without_scope(scope_env):
    import json
    from analyzer import file_tags
    file_tags.CONFIG.file_tags_path.write_text(
        json.dumps({file_tags.analysis_id("Weekly Sync.md"): {"scope": "personal"}}), encoding="utf-8"
    )
    entry, root = _file_files(scope_env, "Weekly Sync", f"Jun 01, 2026\n{_META}\nbody")
    assert entry is not None and root == []
    assert len(_personal_files(scope_env)) == 1


def test_manual_sidecar_siemens_overrides_note_scope_personal(scope_env):
    import json
    from analyzer import file_tags
    file_tags.CONFIG.file_tags_path.write_text(
        json.dumps({file_tags.analysis_id("Weekly Sync.md"): {"scope": "siemens"}}), encoding="utf-8"
    )
    entry, root = _file_files(scope_env, "Weekly Sync", f"Jun 01, 2026\n{_META}Scope: personal\n\nbody")
    assert entry is not None and len(root) == 1
    assert _personal_files(scope_env) == []


_TXT_NOTE = "---\nmeeting_date: 2026-06-02\nworkstream: SI RCA\nmeeting_type: internal-sync\n{extra}---\n\nbody\n"


def _txt(cfg, name: str, extra: str):
    src = cfg.notes_path / name
    src.write_text(_TXT_NOTE.format(extra=extra), encoding="utf-8")
    return ni._process_txt(src)


def test_txt_frontmatter_scope_personal_is_quarantined(scope_env):
    assert _txt(scope_env, "Medical.txt", "scope: personal\n") is not None
    assert _root_files(scope_env) == []
    assert len(_personal_files(scope_env)) == 1
    assert (scope_env.notes_processed_path / "_Personal" / "2026-06" / "Medical.txt").exists()


def test_txt_frontmatter_invalid_scope_is_ignored_with_warning(scope_env, capsys):
    assert _txt(scope_env, "Odd.txt", "scope: banana\n") is not None
    assert len(_root_files(scope_env)) == 1 and _personal_files(scope_env) == []
    assert "ignoring invalid scope" in capsys.readouterr().err


def test_txt_without_scope_is_unchanged(scope_env):
    assert _txt(scope_env, "Plain.txt", "") is not None
    assert len(_root_files(scope_env)) == 1 and _personal_files(scope_env) == []
    assert (scope_env.notes_processed_path / "2026-06" / "Plain.txt").exists()


# ---- generated frontmatter always parses (YAML-hostile titles/values) ----


@pytest.mark.parametrize("title", [
    "Dr. Patel: results",
    "[Personal] call",
    "#1 priority & next steps",
    "- leading dash",
    "Notes: 'quoted' \"both\"",
    "yes",
])
def test_generated_frontmatter_parses_for_hostile_titles(scope_env, title):
    from analyzer import frontmatter
    body = f"Jun 01, 2026\n{title}\n\n{_META}Scope: personal\n\nbody"
    entry, _ = _file(scope_env, "Hostile", body)
    assert entry is not None
    (name,) = _personal_files(scope_env)
    meta, _ = frontmatter.parse((scope_env.analyzed_path / "_Personal" / name).read_text())
    assert meta["title"] == title
    assert meta["scope"] == "personal"
    assert str(meta["meeting_date"]) == "2026-06-01"
    assert meta["workstream"] == "Siemens All Projects"
    assert meta["source"] == "gemini-summary"


def test_hostile_meeting_type_value_still_parses(scope_env):
    from analyzer import frontmatter
    body = "Jun 01, 2026\nSync\n\nWorkstream: SI: RCA [core]\nMeeting Type: 1:1\nScope: other-client\n\nbody"
    entry, root = _file(scope_env, "Sync", body)
    assert entry is not None and len(root) == 1
    meta, _ = frontmatter.parse((scope_env.analyzed_path / root[0]).read_text())
    assert meta["workstream"] == "SI: RCA [core]"
    assert meta["meeting_type"] == "1:1"
    assert meta["scope"] == "other-client"
