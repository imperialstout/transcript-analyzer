"""file_tags: the Drive sidecar tag store (Workcall/file-tags.json).

Synthetic fixtures only (public repo).
"""

import json
import os
import re
import subprocess
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

import pytest

from analyzer import file_tags


@pytest.fixture
def tags_path(workcall):
    p = workcall.root / "file-tags.json"
    assert workcall.config.file_tags_path == p
    return p


# --- analysis_id -------------------------------------------------------------

def test_analysis_id_is_stable_12_hex():
    aid = file_tags.analysis_id("2026-05-04T09-00-00 - Weekly Design Sync.txt")
    assert re.fullmatch(r"[0-9a-f]{12}", aid)
    assert aid == file_tags.analysis_id("2026-05-04T09-00-00 - Weekly Design Sync.txt")


def test_analysis_id_differs_per_key():
    assert file_tags.analysis_id("a.txt") != file_tags.analysis_id("b.txt")


def test_analysis_id_nfc_equals_nfd():
    nfc = unicodedata.normalize("NFC", "Réunion hebdomadaire.txt")
    nfd = unicodedata.normalize("NFD", nfc)
    assert nfc != nfd
    assert file_tags.analysis_id(nfc) == file_tags.analysis_id(nfd)


# --- load --------------------------------------------------------------------

def test_load_missing_file_is_empty(tags_path):
    assert file_tags.load() == {}


def test_load_returns_stored_dict(tags_path):
    tags_path.write_text(json.dumps({"abc": {"scope": "siemens"}}), encoding="utf-8")
    assert file_tags.load() == {"abc": {"scope": "siemens"}}


def test_load_corrupt_json_warns_and_returns_empty(tags_path, capsys):
    tags_path.write_text("{not json", encoding="utf-8")
    assert file_tags.load() == {}
    assert "file-tags" in capsys.readouterr().err


def test_load_non_dict_warns_and_returns_empty(tags_path, capsys):
    tags_path.write_text("[1, 2]", encoding="utf-8")
    assert file_tags.load() == {}
    assert "file-tags" in capsys.readouterr().err


# --- get ---------------------------------------------------------------------

def test_get_unknown_id_returns_defaults(tags_path):
    rec = file_tags.get("nope")
    assert rec["scope"] is None
    assert rec["tags"] == []
    assert rec["speakers"] == {}


def test_get_fills_defaults_for_partial_record(tags_path):
    tags_path.write_text(json.dumps({"abc": {"scope": "internal"}}), encoding="utf-8")
    rec = file_tags.get("abc")
    assert rec["scope"] == "internal"
    assert rec["tags"] == []
    assert rec["speakers"] == {}


def test_get_returns_a_copy(tags_path):
    tags_path.write_text(
        json.dumps({"abc": {"tags": ["x"], "speakers": {"A": "Alice"}}}), encoding="utf-8"
    )
    rec = file_tags.get("abc")
    rec["tags"].append("y")
    rec["speakers"]["B"] = "Bob"
    again = file_tags.get("abc")
    assert again["tags"] == ["x"]
    assert again["speakers"] == {"A": "Alice"}


# --- set ---------------------------------------------------------------------

def test_set_creates_file_and_record(tags_path):
    rec = file_tags.set("abc", scope="siemens", tags=["design"], speakers={"S1": "Alice Example"})
    assert rec["scope"] == "siemens"
    on_disk = json.loads(tags_path.read_text(encoding="utf-8"))
    assert on_disk["abc"]["scope"] == "siemens"
    assert on_disk["abc"]["tags"] == ["design"]
    assert on_disk["abc"]["speakers"] == {"S1": "Alice Example"}
    assert file_tags.get("abc")["scope"] == "siemens"


def test_set_stamps_iso_updated_at(tags_path):
    rec = file_tags.set("abc", scope="internal")
    datetime.fromisoformat(rec["updated_at"])
    assert json.loads(tags_path.read_text(encoding="utf-8"))["abc"]["updated_at"] == rec["updated_at"]


def test_set_merges_fields_and_leaves_other_records(tags_path):
    file_tags.set("abc", scope="siemens", tags=["a"])
    file_tags.set("other", scope="personal")
    file_tags.set("abc", tags=["b", "c"])
    rec = file_tags.get("abc")
    assert rec["scope"] == "siemens"          # untouched by the second call
    assert rec["tags"] == ["b", "c"]          # replaced wholesale, not appended
    assert file_tags.get("other")["scope"] == "personal"


def test_set_speakers_replace_wholesale(tags_path):
    file_tags.set("abc", speakers={"A": "Alice", "B": "Bob"})
    file_tags.set("abc", speakers={"C": "Carol"})
    assert file_tags.get("abc")["speakers"] == {"C": "Carol"}


def test_set_none_clears_scope(tags_path):
    file_tags.set("abc", scope="siemens")
    rec = file_tags.set("abc", scope=None)
    assert rec["scope"] is None
    assert file_tags.get("abc")["scope"] is None


def test_set_preserves_unknown_keys(tags_path):
    tags_path.write_text(
        json.dumps({"abc": {"scope": "internal", "note": "hand-added", "extra": {"k": 1}}}),
        encoding="utf-8",
    )
    file_tags.set("abc", tags=["x"])
    stored = json.loads(tags_path.read_text(encoding="utf-8"))["abc"]
    assert stored["note"] == "hand-added"
    assert stored["extra"] == {"k": 1}
    assert stored["tags"] == ["x"]


def test_set_preserves_other_records_unknown_keys(tags_path):
    tags_path.write_text(json.dumps({"keep": {"mystery": True}}), encoding="utf-8")
    file_tags.set("abc", scope="internal")
    assert json.loads(tags_path.read_text(encoding="utf-8"))["keep"] == {"mystery": True}


@pytest.mark.parametrize("scope", ["siemens", "internal", "other-client", "personal", None])
def test_set_accepts_scope_vocabulary(tags_path, scope):
    assert file_tags.set("abc", scope=scope)["scope"] == scope


@pytest.mark.parametrize("bad", ["Siemens", "work", "", 3])
def test_set_rejects_bad_scope(tags_path, bad):
    with pytest.raises(ValueError):
        file_tags.set("abc", scope=bad)
    assert not tags_path.exists()


@pytest.mark.parametrize("bad", ["design", ["ok", 3], ("a",), {"a": "b"}, None])
def test_set_rejects_bad_tags(tags_path, bad):
    with pytest.raises(ValueError):
        file_tags.set("abc", tags=bad)
    assert not tags_path.exists()


@pytest.mark.parametrize("bad", [["A"], {"A": 1}, {1: "Alice"}, "A=Alice", None])
def test_set_rejects_bad_speakers(tags_path, bad):
    with pytest.raises(ValueError):
        file_tags.set("abc", speakers=bad)
    assert not tags_path.exists()


def test_set_rejects_unknown_field_values_without_writing(tags_path):
    file_tags.set("abc", scope="internal")
    before = tags_path.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        file_tags.set("abc", scope="bogus", tags=["x"])
    assert tags_path.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '"str"', ""])
def test_set_refuses_to_overwrite_corrupt_file(tags_path, content):
    tags_path.write_text(content, encoding="utf-8")
    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        file_tags.set("abc", scope="internal")
    assert tags_path.read_text(encoding="utf-8") == content


def test_set_leaves_no_tmp_file(tags_path):
    file_tags.set("abc", scope="internal")
    assert [p.name for p in tags_path.parent.glob("file-tags*")] == ["file-tags.json"]


def test_set_output_format_is_readable(tags_path):
    file_tags.set("b", scope="internal", tags=["z"])
    file_tags.set("a", scope="personal")
    text = tags_path.read_text(encoding="utf-8")
    assert text.endswith("}\n")
    assert text.index('"a"') < text.index('"b"')   # sort_keys
    assert '\n  "a": {' in text                     # indent=2


def test_set_keeps_non_ascii_unescaped(tags_path):
    file_tags.set("abc", speakers={"S1": "Renée Exemple"})
    assert "Renée Exemple" in tags_path.read_text(encoding="utf-8")


# --- config ------------------------------------------------------------------

def _config_path(env_extra: dict) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("DRIVE_BASE", "FILE_TAGS_PATH")}
    env.update(env_extra)
    out = subprocess.run(
        [sys.executable, "-c", "from analyzer.config import CONFIG; print(CONFIG.file_tags_path)"],
        env=env, capture_output=True, text=True, check=True,
        cwd=Path(__file__).parent.parent,
    )
    return out.stdout.strip().splitlines()[-1]


def test_config_default_follows_drive_base(tmp_path):
    base = tmp_path / "Drive Base"
    assert _config_path({"DRIVE_BASE": str(base)}) == str(base / "file-tags.json")


def test_config_env_override_wins_over_drive_base(tmp_path):
    override = tmp_path / "elsewhere" / "tags.json"
    got = _config_path({"DRIVE_BASE": str(tmp_path / "Base"), "FILE_TAGS_PATH": str(override)})
    assert got == str(override)


# --- manual tag normalization ------------------------------------------------

@pytest.mark.parametrize("raw, want", [
    ("design", "design"),
    ("Design", "design"),
    ("  Design   Review  ", "design-review"),
    ("Q4\tplanning\nitem", "q4-planning-item"),
    ("note:followup", "note:followup"),
    ("x" * 40, "x" * 40),
])
def test_normalize_tag(raw, want):
    assert file_tags.normalize_tag(raw) == want


@pytest.mark.parametrize("bad", [
    "", "   ", "x" * 41, None, 3, ["a"],
    "person:bob", "Type:sync", "program:si-rca", "scope:personal", "SCOPE: siemens",
    "a,b",
])
def test_normalize_tag_rejects(bad):
    with pytest.raises(ValueError):
        file_tags.normalize_tag(bad)


def test_normalize_tag_reserved_message_names_namespace():
    with pytest.raises(ValueError, match="reserved"):
        file_tags.normalize_tag("person:alice-example")


@pytest.mark.parametrize("raw, want", [
    ("a, B ,a", ["a", "b"]),
    (["Foo", "foo", " FOO "], ["foo"]),
    ("Design Review,budget,design review", ["design-review", "budget"]),
    ("a,,b,", ["a", "b"]),
    ("", []),
    ("  ", []),
    ([], []),
    (["b", "a"], ["b", "a"]),          # first-seen order, not sorted
])
def test_normalize_tags(raw, want):
    assert file_tags.normalize_tags(raw) == want


def test_normalize_tags_cap():
    twenty = [f"t{i}" for i in range(20)]
    assert file_tags.normalize_tags(twenty) == twenty
    assert file_tags.normalize_tags(twenty + ["t0"]) == twenty   # duplicates don't count
    with pytest.raises(ValueError, match="20"):
        file_tags.normalize_tags(twenty + ["t20"])


@pytest.mark.parametrize("bad", ["ok,person:bob", ["ok", 3], ["ok", "x" * 41], None, 7])
def test_normalize_tags_rejects(bad):
    with pytest.raises(ValueError):
        file_tags.normalize_tags(bad)


def test_set_applies_no_tag_normalization(tags_path):
    file_tags.set("abc", tags=["Raw Tag"])
    assert file_tags.get("abc")["tags"] == ["Raw Tag"]


# --- vocabulary --------------------------------------------------------------

_VOCAB_STORE = {
    "x": {"tags": ["b", "a"]},
    "y": {"tags": ["a", "c"], "scope": "personal"},
    "z": "garbage",
    "w": {"tags": "not-a-list"},
    "v": {"tags": ["ok", 3, "  ", None]},
    "u": {"scope": "internal"},
}


def test_vocabulary_sorted_unique_and_tolerant():
    assert file_tags.vocabulary(_VOCAB_STORE) == ["a", "b", "c", "ok"]


def test_vocabulary_exclude_aids():
    assert file_tags.vocabulary(_VOCAB_STORE, exclude_aids=["y", "v"]) == ["a", "b"]


def test_vocabulary_empty_and_non_dict():
    assert file_tags.vocabulary({}) == []
    assert file_tags.vocabulary(None) == []
