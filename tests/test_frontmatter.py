"""analyzer.frontmatter: tolerant read/patch of the YAML block in analyses."""

import datetime as dt
import re

import pytest

from analyzer import frontmatter as fm
from analyzer import notes_intake as ni

BODY = "\n# Title\n\nSome body text.\n\n---\n\nAfter a rule.\n"

BARE = (
    "---\n"
    "meeting_date: 2026-03-04\n"
    "participants: [Alice Example, Bob Sample]\n"
    "workstream: Alpha\n"
    "meeting_type: standup\n"
    "---\n" + BODY
)

FENCED_YAML = "```yaml\n" + BARE + "```\n"
FENCED_BARE = "```\n" + BARE + "```\n"
FENCED_MD = "```markdown\n" + BARE + "```\n"

PREAMBLE = (
    "Looking at this transcript, here is the analysis. Running the prompt now.\n"
    "\n" + BARE
)

MULTILINE = (
    "---\n"
    "meeting_date: 2026-03-04\n"
    "participants:\n"
    "  - Alice Example (lead, long note that\n"
    "    wraps onto a continuation line)\n"
    "  - Bob Sample\n"
    "workstream: Alpha\n"
    "---\n" + BODY
)


# ---- find_block -----------------------------------------------------------


def test_find_block_bare():
    assert fm.find_block(BARE) == (0, 5)


@pytest.mark.parametrize("text", [FENCED_YAML, FENCED_BARE, FENCED_MD])
def test_find_block_fenced(text):
    assert fm.find_block(text) == (1, 6)


def test_find_block_preamble():
    assert fm.find_block(PREAMBLE) == (2, 7)


def test_find_block_none_without_frontmatter():
    assert fm.find_block("# Heading\n\njust text\n") is None
    assert fm.find_block("") is None


def test_horizontal_rule_far_below_is_not_frontmatter():
    text = "# T\n" + "line\n" * 12 + "---\nmore\n---\nend\n"
    assert fm.find_block(text) is None


def test_single_rule_near_top_without_close_is_none():
    assert fm.find_block("# Title\n\n---\n\nbody\n") is None


def test_close_must_be_within_80_lines():
    text = "---\n" + "a: 1\n" * 100 + "---\n"
    assert fm.find_block(text) is None


def test_find_block_tolerates_crlf():
    assert fm.find_block(BARE.replace("\n", "\r\n")) == (0, 5)


# ---- parse ----------------------------------------------------------------


def test_parse_bare():
    meta, body = fm.parse(BARE)
    assert meta == {
        "meeting_date": dt.date(2026, 3, 4),
        "participants": ["Alice Example", "Bob Sample"],
        "workstream": "Alpha",
        "meeting_type": "standup",
    }
    assert body == BODY


@pytest.mark.parametrize("text", [FENCED_YAML, FENCED_BARE, PREAMBLE])
def test_parse_tolerant_forms_match_bare_metadata(text):
    assert fm.parse(text)[0] == fm.parse(BARE)[0]


def test_parse_fenced_body_is_everything_after_close():
    assert fm.parse(FENCED_YAML)[1] == BODY + "```\n"


def test_parse_multiline_list():
    meta, _ = fm.parse(MULTILINE)
    assert meta["participants"] == [
        "Alice Example (lead, long note that wraps onto a continuation line)",
        "Bob Sample",
    ]
    assert meta["workstream"] == "Alpha"


def test_parse_no_frontmatter():
    text = "# Heading\n\nno block\n"
    assert fm.parse(text) == ({}, text)


def test_parse_invalid_yaml():
    text = "---\nkey: [unclosed\nother: : :\n---\nbody\n"
    assert fm.parse(text) == ({}, text)


def test_parse_non_dict_yaml():
    text = "---\n- a\n- b\n---\nbody\n"
    assert fm.parse(text) == ({}, text)


def test_parse_matches_notes_intake_for_well_formed_blocks():
    samples = [
        BARE,
        "---\r\nmeeting_date: 2026-03-04\r\ntags: [a, b]\r\n---\r\nbody\r\n",
        "---\nworkstream: Beta\ndecisions_count: 3\nrisks_surfaced: true\n---\n",
        "---\ntitle: 'Quoted: value'\nparticipants: []\n---\ntext\n",
    ]
    for text in samples:
        expected, _ = ni.parse_frontmatter(text)
        assert fm.parse(text)[0] == expected


# ---- set_fields -----------------------------------------------------------


def test_set_fields_replaces_in_place_keeping_order():
    out = fm.set_fields(BARE, workstream="Gamma")
    assert out == BARE.replace("workstream: Alpha", "workstream: Gamma")
    assert list(fm.parse(out)[0]) == list(fm.parse(BARE)[0])


def test_set_fields_replaces_multiline_list_with_flow_list():
    out = fm.set_fields(MULTILINE, participants=["Carol Test", "Dan Demo"])
    assert out == (
        "---\n"
        "meeting_date: 2026-03-04\n"
        "participants: [Carol Test, Dan Demo]\n"
        "workstream: Alpha\n"
        "---\n" + BODY
    )


def test_set_fields_appends_new_keys_before_close_in_kwarg_order():
    out = fm.set_fields(BARE, zeta="z", alpha="a")
    lines = out.splitlines()
    assert lines[5:8] == ["zeta: z", "alpha: a", "---"]
    assert out.endswith(BODY)


def test_set_fields_none_is_skipped():
    assert fm.set_fields(BARE, brand_new=None) == BARE
    assert fm.set_fields(BARE, workstream=None) == BARE


def test_set_fields_idempotent():
    fields = dict(
        workstream="Gamma",
        tags=["x", "y"],
        meeting_date=dt.date(2026, 5, 6),
        added="new",
    )
    once = fm.set_fields(MULTILINE, **fields)
    assert fm.set_fields(once, **fields) == once


def test_set_fields_date_stays_unquoted():
    out = fm.set_fields(BARE, meeting_date=dt.date(2026, 5, 6))
    assert re.search(r"^meeting_date:\s*(\d{4}-\d{2}-\d{2})\s*$", out, re.M)
    assert "meeting_date: 2026-05-06\n" in out
    new = fm.set_fields(BARE, other_date=dt.date(2026, 5, 6))
    assert "other_date: 2026-05-06\n" in new


def test_set_fields_list_renders_inline_flow_matching_corpus_reader():
    out = fm.set_fields(BARE, participants=["Carol Test", "Dan Demo"], tags=[])
    assert re.search(r"^participants:\s*\[([^\]]*)\]", out, re.M).group(1) == (
        "Carol Test, Dan Demo"
    )
    assert "tags: []\n" in out


def test_set_fields_scalars_bool_int():
    out = fm.set_fields(BARE, flag=True, off=False, count=3)
    assert "flag: true\n" in out
    assert "off: false\n" in out
    assert "count: 3\n" in out
    assert fm.parse(out)[0]["count"] == 3


@pytest.mark.parametrize(
    "value",
    ["Plan: phase two", "# not a comment", "- dash lead", "has #hash after space #x",
     "2026-01-01", "true", "", "it's: tricky"],
)
def test_set_fields_awkward_strings_round_trip(value):
    out = fm.set_fields(BARE, note=value)
    assert fm.parse(out)[0]["note"] == value


def test_set_fields_plain_string_stays_plain():
    assert "workstream: Gamma Delta\n" in fm.set_fields(BARE, workstream="Gamma Delta")


def test_set_fields_colon_string_is_quoted():
    out = fm.set_fields(BARE, note="Plan: phase two")
    line = [l for l in out.splitlines() if l.startswith("note:")][0]
    assert line != "note: Plan: phase two"
    assert fm.parse(out)[0]["note"] == "Plan: phase two"


def test_set_fields_list_items_with_commas_round_trip():
    value = ["Doe, Jane", "Plan: x", "plain"]
    out = fm.set_fields(BARE, participants=value)
    assert fm.parse(out)[0]["participants"] == value


def test_set_fields_body_byte_identical():
    _, before = fm.parse(BARE)
    out = fm.set_fields(BARE, workstream="Gamma", extra="e")
    assert fm.parse(out)[1] == before
    assert out.endswith("---\n" + BODY)


def test_set_fields_no_block_returns_text_unchanged():
    text = "# Heading\n\nno block\n---\n"
    assert fm.set_fields(text, a="b") == text


@pytest.mark.parametrize("wrapped", [FENCED_YAML, FENCED_BARE, PREAMBLE])
def test_set_fields_keeps_fence_and_preamble_intact(wrapped):
    out = fm.set_fields(wrapped, workstream="Gamma", extra="e")
    open_idx, close_idx = fm.find_block(wrapped)
    before = wrapped.splitlines(keepends=True)
    after = out.splitlines(keepends=True)
    assert after[:open_idx + 1] == before[:open_idx + 1]
    assert after[-(len(before) - close_idx):] == before[close_idx:]
    meta = fm.parse(out)[0]
    assert meta["workstream"] == "Gamma"
    assert meta["extra"] == "e"


def test_set_fields_preserves_crlf():
    text = BARE.replace("\n", "\r\n")
    out = fm.set_fields(text, workstream="Gamma", extra="e", tags=["a"])
    assert "\n" not in out.replace("\r\n", "")
    assert "workstream: Gamma\r\n" in out
    assert "extra: e\r\n" in out
    assert out.endswith(BODY.replace("\n", "\r\n"))


def test_set_fields_only_touches_matching_key_not_prefix_keys():
    text = "---\nworkstream_note: keep\nworkstream: a\n---\n"
    out = fm.set_fields(text, workstream="b")
    assert out == "---\nworkstream_note: keep\nworkstream: b\n---\n"


def test_set_fields_replacing_last_key_with_continuations():
    text = "---\nmeeting_date: 2026-03-04\nparticipants:\n  - A\n  - B\n---\nbody\n"
    out = fm.set_fields(text, participants=["C"])
    assert out == "---\nmeeting_date: 2026-03-04\nparticipants: [C]\n---\nbody\n"
