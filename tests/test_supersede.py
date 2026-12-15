"""Supersede an already-analyzed Slack summary when the same date range is re-pasted."""
import importlib.util
import json
from datetime import date, datetime
from pathlib import Path

import pytest

from analyzer import filesystem, filing, manifest, quarantine, supersede
from analyzer import synthesize as syn

NEW = "2026-12-05 Slack Canvas (covers 2026-12-01 to 2026-12-05).md"
OLD_KEY = NEW
OLD_OUT = filing.build_output_filename(OLD_KEY, run_time=datetime(2026, 12, 6, 9, 0, 0))[0]
OLD_SHARE = filing.shareable_filename(OLD_OUT)
RANGE = (date(2026, 12, 1), date(2026, 12, 5))


def _analysis_text() -> str:
    return (
        "---\nmeeting_date: 2026-12-05\nperiod_start: 2026-12-01\nperiod_end: 2026-12-05\n"
        "workstream: SI RCA\nscope: siemens\n---\n\nbody\n"
    )


def _write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _set_manifest(w, entries: dict) -> None:
    w.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    w.manifest_path.write_text(json.dumps(entries), encoding="utf-8")


def _entry(output: str, shareable: str | None = None, at: str = "2026-12-06T09:00:00+00:00") -> dict:
    e = {"mode": "transcript", "output_filename": output, "analyzed_at": at}
    if shareable:
        e["shareable_filename"] = shareable
    return e


@pytest.fixture
def w(workcall):
    return workcall


@pytest.fixture
def tree(w):
    """One analyzed Slack canvas: analysis + shareable in the root, source in _Processed."""
    _write(w.analyzed / OLD_OUT, _analysis_text())
    _write(w.analyzed / OLD_SHARE, _analysis_text())
    _write(w.processed / "2026-12" / OLD_KEY, "slack text")
    _set_manifest(w, {OLD_KEY: _entry(OLD_OUT, OLD_SHARE)})
    return w


def _snapshot(*roots: Path) -> dict:
    out = {}
    for r in roots:
        for p in sorted(r.rglob("*")):
            if p.is_file():
                out[str(p)] = p.read_bytes()
    return out


class TestPlanMatching:
    def test_match_by_exact_key_collects_artifacts(self, tree):
        p = supersede.plan(*RANGE, NEW)
        assert [m.key for m in p.matches] == [OLD_KEY]
        m = p.matches[0]
        assert {a.name for a in m.analyses} == {OLD_OUT, OLD_SHARE}
        assert m.source == tree.processed / "2026-12" / OLD_KEY
        assert m.analyzed_at == "2026-12-06T09:00:00+00:00"
        assert p.blockers == []

    def test_match_by_range_in_a_different_filename(self, w):
        key = "Slack Summary 2026-12-01 to 2026-12-05.md"
        out = "2026-12-06T09-00-00 - Slack Summary - 2026-12-05 [ANALYZED].txt"
        _write(w.analyzed / out)
        _set_manifest(w, {key: _entry(out)})
        p = supersede.plan(*RANGE, NEW)
        assert [m.key for m in p.matches] == [key]

    def test_match_by_single_day_fallback(self, w):
        key = "2026-12-05 Slack Canvas.md"
        out = "2026-12-06T09-00-00 - Slack Canvas - 2026-12-05 [ANALYZED].txt"
        _set_manifest(w, {key: _entry(out)})
        p = supersede.plan(date(2026, 12, 5), date(2026, 12, 5), "2026-12-05 Slack Canvas v2.md")
        assert [m.key for m in p.matches] == [key]

    def test_key_equal_to_new_filename_matches_even_if_range_differs(self, w):
        key = "2026-12-05 Slack Canvas.md"
        _set_manifest(w, {key: _entry("x [ANALYZED].txt")})
        p = supersede.plan(*RANGE, key)
        assert [m.key for m in p.matches] == [key]

    def test_partial_overlap_is_warning_only(self, w):
        key = "Slack Summary 2026-12-03 to 2026-12-09.md"
        _set_manifest(w, {key: _entry("o [ANALYZED].txt")})
        p = supersede.plan(*RANGE, NEW)
        assert p.matches == []
        assert [k for k, _ in p.warnings] == [key]
        assert p.warnings[0][1] == "Dec 3–9"
        assert p.blockers == []

    def test_non_slack_never_matches_or_warns(self, w):
        key = "2026-12-05 Weekly Sync (covers 2026-12-01 to 2026-12-05).md"
        _set_manifest(w, {key: _entry("o [ANALYZED].txt")})
        p = supersede.plan(*RANGE, NEW)
        assert p.matches == [] and p.warnings == []

    def test_skips_plaud_superseded_and_non_dict_keys(self, w):
        _set_manifest(w, {
            "plaud:abc": {"mode": "plaud-sync"},
            OLD_KEY + "#superseded-20261210T101530": _entry("o [ANALYZED].txt"),
            "junk": "not a dict",
        })
        p = supersede.plan(*RANGE, "Slack Canvas other.md")
        assert p.matches == [] and p.warnings == []

    def test_mentions_listed(self, tree):
        _write(tree.analyzed / "2026-12-07T09-00-00 - Daily - 2026-12-07 [DAILY PULSE].md",
               f"see {OLD_OUT}")
        p = supersede.plan(*RANGE, NEW)
        assert [x.name for x in p.mentions] == ["2026-12-07T09-00-00 - Daily - 2026-12-07 [DAILY PULSE].md"]

    def test_finds_archived_analysis_and_ignores_personal_and_superseded_copies(self, w):
        arch = _write(w.analyzed / "_Archive" / "2026-12" / OLD_OUT)
        _write(w.analyzed / "_Personal" / OLD_OUT)
        _write(w.analyzed / "_Superseded" / "2026-12" / OLD_OUT)
        _write(w.processed / "_Superseded" / "2026-12" / OLD_KEY)
        _write(w.processed / "_Personal" / "2026-12" / OLD_KEY)
        _set_manifest(w, {OLD_KEY: _entry(OLD_OUT)})
        m = supersede.plan(*RANGE, NEW).matches[0]
        assert m.analyses == [arch]
        assert m.source is None

    def test_source_found_under_notes_and_docs_processed(self, w):
        src = _write(w.notes_processed / "2026-12" / OLD_KEY)
        _set_manifest(w, {OLD_KEY: _entry(OLD_OUT)})
        assert supersede.plan(*RANGE, NEW).matches[0].source == src


class TestPlanBlockers:
    def test_inbox_collision_blocks(self, tree):
        _write(tree.inbox / NEW)
        p = supersede.plan(*RANGE, NEW)
        assert any("already exists" in b for b in p.blockers)
        with pytest.raises(ValueError):
            supersede.apply(p)

    def test_target_collision_gets_numeric_suffix(self, tree):
        _write(tree.analyzed / "_Superseded" / "2026-12" / OLD_OUT)
        _write(tree.analyzed / "_Superseded" / "2026-12" / OLD_OUT.replace(".txt", " (2).txt"))
        p = supersede.plan(*RANGE, NEW)
        dst = {src.name: d for src, d in p.matches[0].analysis_moves}[OLD_OUT]
        assert dst.name == OLD_OUT.replace(".txt", " (3).txt")
        assert p.blockers == []

    def test_plan_is_read_only(self, tree):
        _write(tree.analyzed / "2026-12-07T09-00-00 - Daily - 2026-12-07 [DAILY PULSE].md", OLD_OUT)
        before = _snapshot(tree.root)
        mbefore = tree.manifest_path.read_bytes()
        supersede.plan(*RANGE, NEW)
        assert _snapshot(tree.root) == before
        assert tree.manifest_path.read_bytes() == mbefore
        assert not (tree.analyzed / "_Superseded").exists()


class TestApply:
    def test_moves_root_analysis_shareable_source_and_rekeys(self, tree):
        r = supersede.apply(supersede.plan(*RANGE, NEW), stamp="20261215T101530")
        assert r.failed == []
        sup = tree.analyzed / "_Superseded" / "2026-12"
        assert (sup / OLD_OUT).read_text() == _analysis_text()
        assert (sup / OLD_SHARE).exists()
        assert not (tree.analyzed / OLD_OUT).exists()
        assert not (tree.analyzed / OLD_SHARE).exists()
        assert (tree.processed / "_Superseded" / "2026-12" / OLD_KEY).read_text() == "slack text"
        assert not (tree.processed / "2026-12" / OLD_KEY).exists()
        m = tree.manifest()
        assert OLD_KEY not in m
        e = m[OLD_KEY + "#superseded-20261215T101530"]
        assert e["output_filename"] == OLD_OUT
        assert e["analyzed_at"] == "2026-12-06T09:00:00+00:00"
        assert e["superseded_at"]

    def test_moves_archived_analysis(self, w):
        _write(w.analyzed / "_Archive" / "2026-12" / OLD_OUT)
        _write(w.processed / "2026-12" / OLD_KEY)
        _set_manifest(w, {OLD_KEY: _entry(OLD_OUT)})
        r = supersede.apply(supersede.plan(*RANGE, NEW))
        assert r.failed == []
        assert (w.analyzed / "_Superseded" / "2026-12" / OLD_OUT).exists()
        assert not (w.analyzed / "_Archive" / "2026-12" / OLD_OUT).exists()

    def test_month_falls_back_to_analyzed_at(self, w):
        out = "2026-11-02T09-00-00 - Slack Canvas [ANALYZED].txt"
        _write(w.analyzed / out)
        _set_manifest(w, {OLD_KEY: _entry(out, at="2026-12-06T09:00:00+00:00")})
        supersede.apply(supersede.plan(*RANGE, NEW))
        assert (w.analyzed / "_Superseded" / "2026-12" / out).exists()

    def test_collision_suffix_never_overwrites(self, tree):
        keep = _write(tree.analyzed / "_Superseded" / "2026-12" / OLD_OUT, "older")
        supersede.apply(supersede.plan(*RANGE, NEW))
        assert keep.read_text() == "older"
        assert (tree.analyzed / "_Superseded" / "2026-12" / OLD_OUT.replace(".txt", " (2).txt")).exists()

    def test_missing_files_are_not_failures(self, w):
        _set_manifest(w, {OLD_KEY: _entry(OLD_OUT)})
        r = supersede.apply(supersede.plan(*RANGE, NEW), stamp="S1")
        assert r.failed == []
        assert OLD_KEY + "#superseded-S1" in w.manifest()

    def test_analysis_move_failure_skips_manifest(self, tree, monkeypatch):
        def boom(src, dst):
            raise OSError("disk says no")
        monkeypatch.setattr(quarantine, "_move", boom)
        r = supersede.apply(supersede.plan(*RANGE, NEW))
        assert any("analysis move" in f for f in r.failed)
        assert OLD_KEY in tree.manifest()
        assert (tree.processed / "2026-12" / OLD_KEY).exists()

    def test_source_move_failure_skips_manifest(self, tree, monkeypatch):
        real = quarantine._move

        def flaky(src, dst):
            if src.name == OLD_KEY:
                raise OSError("locked")
            real(src, dst)
        monkeypatch.setattr(quarantine, "_move", flaky)
        r = supersede.apply(supersede.plan(*RANGE, NEW))
        assert any("source move" in f for f in r.failed)
        assert OLD_KEY in tree.manifest()
        assert not any("#superseded-" in k for k in tree.manifest())

    def test_second_supersede_of_same_key(self, tree):
        supersede.apply(supersede.plan(*RANGE, NEW), stamp="20261215T101530")
        # The re-pasted canvas is analyzed under the same key, then re-pasted again.
        _write(tree.analyzed / OLD_OUT, _analysis_text())
        _write(tree.processed / "2026-12" / OLD_KEY, "second")
        m = tree.manifest()
        m[OLD_KEY] = _entry(OLD_OUT)
        _set_manifest(tree, m)
        r = supersede.apply(supersede.plan(*RANGE, NEW), stamp="20261216T080000")
        assert r.failed == []
        keys = sorted(tree.manifest())
        assert keys == [OLD_KEY + "#superseded-20261215T101530", OLD_KEY + "#superseded-20261216T080000"]
        assert (tree.analyzed / "_Superseded" / "2026-12" / OLD_OUT.replace(".txt", " (2).txt")).exists()

    def test_does_not_touch_brief_state_or_pulses(self, tree):
        pulse = _write(tree.analyzed / "2026-12-07T09-00-00 - Daily - 2026-12-07 [DAILY PULSE].md", OLD_OUT)
        supersede.apply(supersede.plan(*RANGE, NEW))
        assert pulse.read_text() == OLD_OUT


class TestManifestSupersede:
    def test_rekeys_atomically_and_keeps_entry(self, w):
        _set_manifest(w, {"a.md": _entry("o"), "b.md": _entry("p")})
        manifest.supersede("a.md", "20261215T101530")
        m = w.manifest()
        assert "a.md" not in m
        assert m["a.md#superseded-20261215T101530"]["output_filename"] == "o"
        assert "superseded_at" in m["a.md#superseded-20261215T101530"]
        assert m["b.md"]["output_filename"] == "p"
        assert not list(w.manifest_path.parent.glob("*.tmp"))

    def test_missing_key_raises(self, w):
        _set_manifest(w, {})
        with pytest.raises(KeyError):
            manifest.supersede("nope.md", "S")

    def test_same_stamp_collision_does_not_overwrite(self, w):
        _set_manifest(w, {"a.md": _entry("o"), "a.md#superseded-S": _entry("older")})
        manifest.supersede("a.md", "S")
        m = w.manifest()
        assert m["a.md#superseded-S"]["output_filename"] == "older"
        assert m["a.md#superseded-S-2"]["output_filename"] == "o"


class TestEndToEnd:
    def _files(self, w, **kw):
        return [f.name for f in syn._files_for_mode(
            "weekly", w.analyzed, target_date=date(2026, 12, 5), **kw)]

    def test_superseded_analysis_is_invisible_to_the_pipeline(self, tree):
        archived = _write(tree.analyzed / "_Archive" / "2026-12" / OLD_OUT.replace("09-00-00", "09-00-01"),
                          _analysis_text())
        assert OLD_OUT in self._files(tree)
        inbox_file = tree.inbox / NEW
        assert filesystem.fuzzy_match(inbox_file) is not None  # the trap supersede must defuse

        supersede.apply(supersede.plan(*RANGE, NEW))
        assert archived.exists()  # unrelated archived analysis untouched
        _write(inbox_file, "re-pasted")

        assert manifest.is_recorded(NEW) is False
        assert filesystem.fuzzy_match(inbox_file) is None or "_Superseded" not in str(
            filesystem.fuzzy_match(inbox_file))
        assert OLD_OUT not in self._files(tree)
        assert OLD_SHARE not in self._files(tree)
        assert OLD_OUT not in [f.name for f in syn._files_for_mode("career", tree.analyzed)]

    def test_new_inbox_copy_survives_move_to_processed(self, tree):
        supersede.apply(supersede.plan(*RANGE, NEW))
        inbox_file = _write(tree.inbox / NEW, "re-pasted")
        target = filesystem.move_to_processed(inbox_file, date(2026, 12, 5))
        assert target.read_text() == "re-pasted"

    def test_superseded_files_not_found_by_fuzzy_match(self, tree):
        supersede.apply(supersede.plan(*RANGE, NEW))
        inbox_file = _write(tree.inbox / NEW, "re-pasted")
        assert filesystem.fuzzy_match(inbox_file) is None


class TestQuarantineIgnoresSuperseded:
    def test_find_skips_superseded_dirs_and_manifest_entry_skips_superseded_keys(self, tree):
        supersede.apply(supersede.plan(*RANGE, NEW), stamp="S1")
        assert quarantine._find(tree.analyzed, OLD_OUT) == []
        assert quarantine._find(tree.processed, OLD_KEY) == []
        sup_key = OLD_KEY + "#superseded-S1"
        from analyzer import file_tags
        assert quarantine._manifest_entry(file_tags.analysis_id(sup_key)) is None
        assert quarantine.plan(file_tags.analysis_id(sup_key), "personal") is None


_spec = importlib.util.spec_from_file_location(
    "backfill_frontmatter",
    Path(__file__).resolve().parent.parent / "bin" / "backfill_frontmatter.py",
)
bf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bf)


class TestBackfillSkipsSuperseded:
    def test_superseded_manifest_keys_are_not_scanned(self, tree):
        supersede.apply(supersede.plan(*RANGE, NEW), stamp="S1")
        assert bf.build_report(apply=False)["counts"]["scanned"] == 0
