"""analyzer/speaker_memory.py: learned speaker facts from /speakers decisions (synthetic data only)."""
import json

import pytest

from analyzer import speaker_memory as sm

SERIES = "zebra planning"


@pytest.fixture
def mpath(tmp_path, monkeypatch):
    p = tmp_path / "cache" / "speaker-memory.json"
    monkeypatch.setattr(sm, "_MEMORY_PATH", p)
    return p


# ------------------------------------------------------------------ series_key

@pytest.mark.parametrize("title", [
    "Zebra Planning",
    "  zebra   PLANNING ",
    "Fwd: Zebra Planning",
    "RE: Fwd: Zebra Planning",
    "Zebra Planning 2026-12-11",
    "Zebra Planning - 12/11",
    "Zebra Planning (Dec 11)",
    "Zebra Planning 11 December 2026",
    "Zebra Planning 14:00 CET",
    "Zebra Planning - 2026-12-11 10:30",
    "Zebra Planning 10am",
])
def test_series_key_normalizes(title):
    assert sm.series_key(title) == SERIES


def test_series_id_is_an_opaque_hash_of_the_key():
    a, b = sm.series_id("Zebra Planning 2026-12-11"), sm.series_id("Fwd: zebra planning")
    assert a == b and len(a) == 16 and "zebra" not in a
    assert sm.series_id("") == sm.series_id("Fwd: 2026-12-11") == ""


def test_series_key_nfc_and_empty():
    assert sm.series_key("Réunion hebdo") == sm.series_key("Réunion hebdo") == "réunion hebdo"
    assert sm.series_key("") == sm.series_key(None) == ""
    assert sm.series_key("Fwd: 2026-12-11") == ""
    assert sm.series_key("Q4 Review") == "q4 review"        # a digit inside the title is kept


# ------------------------------------------------------------------ store

def test_missing_and_corrupt_load_empty(mpath):
    assert sm.load() == {"version": 1, "extra_attendees": {}, "confusions": {}, "variants": []}
    mpath.parent.mkdir(parents=True)
    mpath.write_text("{nope", encoding="utf-8")
    assert sm.load()["variants"] == []
    mpath.write_text(json.dumps({"version": 1, "extra_attendees": [], "confusions": "x", "variants": [1, {}]}),
                     encoding="utf-8")
    assert sm.load() == {"version": 1, "extra_attendees": {}, "confusions": {}, "variants": []}
    assert sm.extra_attendees(SERIES) == [] and sm.confusions_for(SERIES) == [] and sm.variants() == []


def test_record_assignment_skips_invitees_and_counts(mpath):
    assert sm.record_assignment(SERIES, "Alex Rivera", invitees=["alex rivera"]) is None
    e1 = sm.record_assignment(SERIES, "Jordan Park", invitees=["Alex Rivera"])
    e2 = sm.record_assignment(SERIES, "jordan park", invitees=[])
    assert e1 == {"kind": "extra", "series": SERIES, "name": "Jordan Park"}
    assert sm.extra_attendees(SERIES) == ["Jordan Park"]
    assert sm.load()["extra_attendees"][SERIES]["jordan park"]["count"] == 2
    assert sm.record_assignment("", "Jordan Park", invitees=[]) is None
    assert sm.extra_attendees("other series") == []
    assert not mpath.with_suffix(".json.tmp").exists()
    sm.forget([e1])
    assert sm.extra_attendees(SERIES) == ["Jordan Park"]
    sm.forget([e2])
    assert sm.load()["extra_attendees"] == {}


def test_record_confusion_and_forget(mpath):
    assert sm.record_confusion(SERIES, "Alex Rivera", "álex rivera") is None   # same person, folded
    e = sm.record_confusion(SERIES, "Alex Rivera", "Jordan Park")
    sm.record_confusion(SERIES, "alex rivera", "Jordan Park")
    assert sm.confusions_for(SERIES) == [{"proposed": "Alex Rivera", "actual": "Jordan Park", "count": 2}]
    sm.forget([e, e])
    assert sm.load()["confusions"] == {}


def test_record_variant_rules(mpath):
    assert sm.record_variant("Speaker 2", "Alex Rivera") is None          # generic label
    assert sm.record_variant("Unknown participant", "Alex Rivera") is None
    assert sm.record_variant("ALEX RIVÉRA", "Alex Rivera") is None        # case/accent only
    e = sm.record_variant("Alexx Riviera", "Alex Rivera")
    sm.record_variant("alexx riviera", "Alex Rivera")
    assert sm.variants() == [{"heard": "Alexx Riviera", "canonical": "Alex Rivera", "count": 2}]
    sm.forget([e])
    assert sm.variants()[0]["count"] == 1
    sm.forget([e])
    assert sm.variants() == []


def test_forget_tolerates_junk_and_missing(mpath):
    sm.forget([None, {"kind": "extra", "series": SERIES, "name": "Nobody Here"}, {"kind": "bogus"}, "x"])
    assert sm.load()["variants"] == []


def test_writes_never_raise(mpath, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(sm, "save", boom)
    assert sm.record_assignment(SERIES, "Jordan Park", invitees=[]) is None
    assert sm.record_confusion(SERIES, "Alex Rivera", "Jordan Park") is None
    assert sm.record_variant("Alexx Riviera", "Alex Rivera") is None
    assert sm.forget([{"kind": "variant", "heard": "a b", "canonical": "c d"}]) is False


@pytest.mark.parametrize("junk", ["{nope", "[1, 2]", ""])
def test_corrupt_file_is_moved_aside_never_overwritten(mpath, junk, caplog):
    mpath.parent.mkdir(parents=True)
    mpath.write_text(junk, encoding="utf-8")
    e = sm.record_variant("Alexx Riviera", "Alex Rivera")
    aside = mpath.with_name("speaker-memory.json.corrupt-1")
    assert aside.read_text(encoding="utf-8") == junk
    assert e is not None and sm.variants() == [{"heard": "Alexx Riviera", "canonical": "Alex Rivera", "count": 1}]
    assert "Alex" not in caplog.text and "corrupt" in caplog.text


def test_second_corruption_gets_next_free_suffix(mpath):
    mpath.parent.mkdir(parents=True)
    mpath.with_name("speaker-memory.json.corrupt-1").write_text("old", encoding="utf-8")
    mpath.write_text("{nope", encoding="utf-8")
    assert sm.forget([{"kind": "variant", "heard": "a b", "canonical": "c d"}]) is True
    assert mpath.with_name("speaker-memory.json.corrupt-1").read_text(encoding="utf-8") == "old"
    assert mpath.with_name("speaker-memory.json.corrupt-2").read_text(encoding="utf-8") == "{nope"


def test_unreadable_file_refuses_the_write(mpath, monkeypatch):
    sm.record_variant("Alexx Riviera", "Alex Rivera")
    before = mpath.read_bytes()
    real = sm.Path.read_text

    def deny(self, *a, **k):
        if self == mpath:
            raise PermissionError("denied")
        return real(self, *a, **k)
    monkeypatch.setattr(sm.Path, "read_text", deny)
    assert sm.record_variant("Alexx Riviera", "Alex Rivera") is None
    assert sm.forget([{"kind": "variant", "heard": "Alexx Riviera", "canonical": "Alex Rivera"}]) is False
    monkeypatch.undo()
    assert mpath.read_bytes() == before
    assert not list(mpath.parent.glob("*.corrupt-*"))


def test_restore_reapplies_forgotten_effects(mpath):
    e1 = sm.record_assignment(SERIES, "Jordan Park", invitees=[])
    e2 = sm.record_confusion(SERIES, "Alex Rivera", "Jordan Park")
    e3 = sm.record_variant("Alexx Riviera", "Alex Rivera")
    before = sm.load()
    assert sm.forget([e1, e2, e3]) is True
    assert sm.load() == {"version": 1, "extra_attendees": {}, "confusions": {}, "variants": []}
    assert sm.restore([e1, e2, e3, None, {"kind": "bogus"}]) is True
    assert sm.load() == before
    assert sm.restore([]) is True


def test_readers_accept_preloaded_data(mpath):
    sm.record_assignment(SERIES, "Jordan Park", invitees=[])
    data = sm.load()
    mpath.unlink()
    assert sm.extra_attendees(SERIES, data=data) == ["Jordan Park"]


# ------------------------------------------------------------------ rolodex suggestions

HEADING_ROLODEX = """# People
## How to read this file
```
## Name
- **Plaud variants:** ...
```
## Team
### Alex Rivera
- **Org / role:** synthetic
- **Plaud variants:** Alex Riviera
"""


def _assigned(aid, name, verdict="assigned", kind="manual"):
    return {"id": aid, "label": "Speaker 1", "kind": kind, "verdict": verdict, "correct_name": name}


def test_suggestions_from_repeated_variants_and_names():
    variants = [{"heard": "Jordan Parke", "canonical": "Jordan Park", "count": 2},
                {"heard": "Jordon Park", "canonical": "Jordan Park", "count": 1},      # once: not enough
                {"heard": "Alexx Rivera", "canonical": "Alex Rivera", "count": 3}]      # in rolodex, variant new
    items = [_assigned("a1", "Pat Kim"), _assigned("a2", "pat kim"),
             _assigned("a3", "Casey Moe"),                                             # one file only
             _assigned("a4", "Robin Ray"), _assigned("a4", "Robin Ray"),               # same file twice
             _assigned("a5", "Lee Fox", "wrong", "proposal"), _assigned("a6", "Lee Fox", "right", "proposal")]
    out = {s["name"]: s for s in sm.rolodex_suggestions(HEADING_ROLODEX, variants, items)}
    assert set(out) == {"Jordan Park", "Pat Kim", "Lee Fox", "Alex Rivera"}
    assert out["Jordan Park"]["variants"] == ["Jordan Parke"]
    assert out["Jordan Park"]["line"] == "### Jordan Park\n- **Plaud variants:** Jordan Parke"
    assert out["Pat Kim"]["line"] == "### Pat Kim"
    assert out["Alex Rivera"]["line"] == "### Alex Rivera\n- **Plaud variants:** Alexx Rivera"


def test_names_already_in_rolodex_are_skipped_with_folding():
    variants = [{"heard": "Alex Riviera", "canonical": "ALEX RIVERA", "count": 5}]
    items = [_assigned("a1", "Álex Rivera"), _assigned("a2", "Alex Rivera")]
    assert sm.rolodex_suggestions(HEADING_ROLODEX, variants, items) == []


def test_fallback_format_without_recognizable_entries():
    variants = [{"heard": "Jordan Parke", "canonical": "Jordan Park", "count": 2},
                {"heard": "Jordin Park", "canonical": "Jordan Park", "count": 2}]
    (s,) = sm.rolodex_suggestions("", variants, [])
    assert s["line"] == "- Jordan Park (also heard as: Jordan Parke, Jordin Park)"
    (s,) = sm.rolodex_suggestions("", [], [_assigned("a1", "Pat Kim"), _assigned("a2", "Pat Kim")])
    assert s["line"] == "- Pat Kim"


def test_suggestions_ignore_junk_and_open_items():
    items = [{"id": "a1", "kind": "manual", "verdict": None, "correct_name": "Pat Kim"},
             {"id": "a2", "kind": "manual", "verdict": "assigned", "correct_name": "Pat Kim"},
             "junk", {"id": "a3", "verdict": "left", "correct_name": None}]
    assert sm.rolodex_suggestions(None, [None, {"heard": 1}], items) == []
