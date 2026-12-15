"""file_tags scope resolver: rules_scope / scope_resolution / scope_of.

Synthetic fixtures only (public repo). "Tayo" is the practice-team person the
existing synthesize/timecard logic already keys on.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from analyzer import file_tags, program_pulse


@pytest.fixture(autouse=True)
def _isolate(workcall, monkeypatch, tmp_path):
    # Never read the real ~/.cache overrides file.
    monkeypatch.setattr(program_pulse, "_OVERRIDES_PATH", tmp_path / "no-overrides.json")
    return workcall


def _write(tmp_path, name, **fm):
    lines = ["---"] + [f"{k}: {v}" for k, v in fm.items()] + ["---", "", "body"]
    p = tmp_path / name
    p.write_text("\n".join(lines), encoding="utf-8")
    return p


def _tag(aid, scope):
    file_tags.set(aid, scope=scope)


# --- resolution order -----------------------------------------------------------

def test_default_is_siemens(tmp_path):
    p = _write(tmp_path, "2026-05-04T09-00-00 - Weekly Design Sync - 2026-05-04 [ANALYZED].txt",
               workstream="SI RCA", meeting_type="working-session")
    assert file_tags.scope_resolution(p) == ("siemens", "default")
    assert file_tags.scope_of(p) == "siemens"


def test_model_scope_used(tmp_path):
    p = _write(tmp_path, "a [ANALYZED].txt", scope="other-client")
    assert file_tags.scope_resolution(p) == ("other-client", "model")


def test_model_scope_case_and_whitespace_tolerant(tmp_path):
    p = _write(tmp_path, "a [ANALYZED].txt", scope="'  Other-Client '")
    # quoted yaml string with padding
    assert file_tags.scope_resolution(p) == ("other-client", "model")


def test_invalid_model_scope_ignored(tmp_path):
    p = _write(tmp_path, "a [ANALYZED].txt", scope="bogus")
    assert file_tags.scope_resolution(p) == ("siemens", "default")


def test_non_string_model_scope_ignored(tmp_path):
    p = _write(tmp_path, "a [ANALYZED].txt", scope="[internal]")
    assert file_tags.scope_resolution(p) == ("siemens", "default")


def test_model_beats_rules(tmp_path):
    p = _write(tmp_path, "Tune-In Call [ANALYZED].txt", scope="other-client")
    assert file_tags.scope_resolution(p) == ("other-client", "model")


def test_manual_beats_model_and_rules(tmp_path):
    p = _write(tmp_path, "Tune-In Call [ANALYZED].txt", scope="other-client",
               source_file="src one.txt")
    _tag(file_tags.analysis_id("src one.txt"), "personal")
    assert file_tags.scope_resolution(p) == ("personal", "manual")


def test_manual_by_analysis_id(tmp_path):
    p = _write(tmp_path, "a [ANALYZED].txt", analysis_id="abc123def456")
    _tag("abc123def456", "internal")
    assert file_tags.scope_resolution(p) == ("internal", "manual")


def test_analysis_id_preferred_over_source_file(tmp_path):
    p = _write(tmp_path, "a [ANALYZED].txt", analysis_id="abc123def456", source_file="s.txt")
    _tag(file_tags.analysis_id("s.txt"), "internal")
    _tag("abc123def456", "other-client")
    assert file_tags.scope_resolution(p) == ("other-client", "manual")


def test_manual_record_with_null_scope_falls_through(tmp_path):
    p = _write(tmp_path, "a [ANALYZED].txt", analysis_id="abc123def456", scope="other-client")
    file_tags.set("abc123def456", tags=["x"])  # scope stays None
    assert file_tags.scope_resolution(p) == ("other-client", "model")


def test_no_id_skips_manual(tmp_path):
    p = _write(tmp_path, "a [ANALYZED].txt")
    file_tags.set(file_tags.analysis_id("a [ANALYZED].txt"), scope="personal")
    assert file_tags.scope_resolution(p) == ("siemens", "default")


def test_path_personal_beats_manual_siemens(tmp_path):
    d = tmp_path / "_Personal"
    d.mkdir()
    p = _write(d, "a [ANALYZED].txt", analysis_id="abc123def456", scope="siemens")
    _tag("abc123def456", "siemens")
    assert file_tags.scope_resolution(p) == ("personal", "path")


def test_path_personal_applies_to_nonexistent_file(tmp_path):
    assert file_tags.scope_resolution(tmp_path / "_Personal" / "x.txt") == ("personal", "path")


def test_preloaded_tags_do_not_touch_sidecar(tmp_path, monkeypatch):
    p = _write(tmp_path, "a [ANALYZED].txt", analysis_id="abc123def456")

    def boom():
        raise AssertionError("load() must not be called when tags= is supplied")

    monkeypatch.setattr(file_tags, "load", boom)
    tags = {"abc123def456": {"scope": "internal", "tags": [], "speakers": {}}}
    assert file_tags.scope_resolution(p, tags=tags) == ("internal", "manual")
    assert file_tags.scope_of(p, tags={}) == "siemens"


def test_sidecar_loaded_once_when_tags_none(tmp_path, monkeypatch):
    p = _write(tmp_path, "a [ANALYZED].txt", analysis_id="abc123def456")
    calls = []
    real = file_tags.load
    monkeypatch.setattr(file_tags, "load", lambda: calls.append(1) or real())
    file_tags.scope_of(p)
    assert len(calls) == 1


def test_text_param_used_instead_of_reading(tmp_path):
    text = "---\nscope: internal\n---\nbody"
    assert file_tags.scope_resolution(tmp_path / "missing.txt", text=text) == ("internal", "model")


def test_fenced_frontmatter_tolerated(tmp_path):
    text = "```yaml\n---\nscope: other-client\n---\n```\nbody"
    assert file_tags.scope_resolution(tmp_path / "x.txt", text=text) == ("other-client", "model")


# --- never raises ---------------------------------------------------------------

def test_dot_path_is_siemens():
    assert file_tags.scope_resolution(Path(".")) == ("siemens", "default")


def test_nonexistent_path_is_siemens(tmp_path):
    assert file_tags.scope_of(tmp_path / "nope" / "x.txt") == "siemens"


def test_unparseable_frontmatter_is_siemens(tmp_path):
    p = tmp_path / "a.txt"
    p.write_text("---\n: : [unclosed\n---\nbody", encoding="utf-8")
    assert file_tags.scope_of(p) == "siemens"


def test_binary_garbage_is_siemens(tmp_path):
    p = tmp_path / "a.txt"
    p.write_bytes(b"\xff\xfe\x00\x01garbage")
    assert file_tags.scope_of(p) == "siemens"


def test_none_path_with_no_text_is_siemens():
    assert file_tags.scope_of(None) == "siemens"


# --- rules_scope ----------------------------------------------------------------

def test_rules_admin_title_keyword_is_internal(tmp_path):
    p = _write(tmp_path, "2026-05-04T09-00-00 - Tune-In Call - 2026-05-04 [ANALYZED].txt",
               workstream="SI RCA")
    assert file_tags.scope_resolution(p) == ("internal", "rules")


def test_rules_admin_title_kw_via_meta_title():
    assert file_tags.rules_scope({"title": "Practice Team Sync"}) == "internal"


def test_rules_override_admin_is_internal(tmp_path, monkeypatch):
    p = _write(tmp_path, "Some Meeting [ANALYZED].txt", workstream="SI RCA")
    ov = tmp_path / "ov.json"
    ov.write_text(json.dumps({p.name: "_admin"}), encoding="utf-8")
    monkeypatch.setattr(program_pulse, "_OVERRIDES_PATH", ov)
    assert file_tags.scope_resolution(p) == ("internal", "rules")


def test_rules_practice_one_on_one_is_internal(tmp_path):
    p = _write(tmp_path, "Weekly Catch-up [ANALYZED].txt",
               meeting_type="1:1", participants="[Brad, Tayo]")
    assert file_tags.scope_resolution(p) == ("internal", "rules")


@pytest.mark.parametrize("mt", ["1-on-1", "one-on-one", "1on1"])
def test_rules_practice_one_on_one_type_variants(mt):
    meta = {"meeting_type": mt, "participants": ["Brad", "Tayo"]}
    assert file_tags.rules_scope(meta) == "internal"


def test_rules_practice_block_style_participants():
    meta = {"meeting_type": "1:1", "participants": ["Brad", "Tayo"]}
    assert file_tags.rules_scope(meta) == "internal"


def test_rules_practice_title_is_internal(tmp_path):
    p = _write(tmp_path, "2026-05-04T09-00-00 - Brad and Tayo - 2026-05-04 [ANALYZED].txt",
               meeting_type="working-session")
    assert file_tags.scope_resolution(p) == ("internal", "rules")


def test_rules_practice_person_in_group_meeting_is_siemens(tmp_path):
    p = _write(tmp_path, "Design Review [ANALYZED].txt",
               meeting_type="working-session", workstream="SI RCA",
               participants="[Brad, Tayo, Pat]")
    assert file_tags.scope_resolution(p) == ("siemens", "default")


def test_rules_one_on_one_without_practice_person_is_siemens(tmp_path):
    p = _write(tmp_path, "Check-in [ANALYZED].txt",
               meeting_type="1:1", participants="[Brad, Pat]")
    assert file_tags.scope_resolution(p) == ("siemens", "default")


def test_rules_internal_sync_is_siemens(tmp_path):
    p = _write(tmp_path, "Team Sync [ANALYZED].txt", meeting_type="internal-sync",
               workstream="SI RCA")
    assert file_tags.scope_resolution(p) == ("siemens", "default")


@pytest.mark.parametrize("ws", ["internal", "internal-salesforce", "Internal"])
def test_rules_workstream_internal_alone_is_siemens(tmp_path, ws):
    p = _write(tmp_path, "Architecture Sync [ANALYZED].txt", workstream=ws,
               meeting_type="working-session", participants="[Brad, Pat]")
    assert file_tags.scope_resolution(p) == ("siemens", "default")


def test_rules_workstream_internal_plus_admin_title_is_internal(tmp_path):
    p = _write(tmp_path, "Tune-In Call [ANALYZED].txt", workstream="internal")
    assert file_tags.scope_resolution(p) == ("internal", "rules")


def test_rules_workstream_internal_plus_practice_one_on_one_is_internal():
    meta = {"workstream": "internal", "meeting_type": "1:1", "participants": ["Brad", "Tayo"]}
    assert file_tags.rules_scope(meta) == "internal"


@pytest.mark.parametrize("ws", ["Presales Energy", "DI-SW RCA", "SI RCA", "Siemens All"])
def test_rules_program_workstreams_are_not_internal(tmp_path, ws):
    p = _write(tmp_path, "Planning Session [ANALYZED].txt", workstream=ws)
    assert file_tags.scope_resolution(p) == ("siemens", "default")


def test_rules_scope_only_returns_internal_or_none():
    assert file_tags.rules_scope({}) is None
    assert file_tags.rules_scope({"scope": "personal", "workstream": "x"}) is None
    assert file_tags.rules_scope({"participants": None, "meeting_type": None}) is None


# --- imports ----------------------------------------------------------------------

@pytest.mark.parametrize("mods", ["analyzer.file_tags, analyzer.identity",
                                  "analyzer.identity, analyzer.file_tags"])
def test_no_import_cycle_in_fresh_interpreter(mods):
    r = subprocess.run([sys.executable, "-c", f"import {mods}"],
                       capture_output=True, text=True,
                       cwd=Path(__file__).resolve().parent.parent)
    assert r.returncode == 0, r.stderr


# --- strict loader (fail closed at scope gates) -----------------------------------

def _sidecar(workcall):
    return workcall.config.file_tags_path


def test_load_strict_missing_file_is_empty(workcall):
    assert not _sidecar(workcall).exists()
    assert file_tags.load_strict() == {}


@pytest.mark.parametrize("raw", ["{not json", "[1, 2]", "\"str\""])
def test_load_strict_raises_on_unparseable_or_non_object(workcall, raw):
    _sidecar(workcall).write_text(raw, encoding="utf-8")
    with pytest.raises(file_tags.TagStoreUnreadable):
        file_tags.load_strict()
    assert file_tags.load() == {}  # lenient display loader unchanged


def test_load_strict_raises_on_directory(workcall):
    _sidecar(workcall).mkdir()
    with pytest.raises(file_tags.TagStoreUnreadable):
        file_tags.load_strict()


def test_load_strict_raises_on_edeadlk_and_lenient_load_does_not(workcall, monkeypatch):
    import errno
    target = _sidecar(workcall)
    target.write_text("{}", encoding="utf-8")
    real_read, real_stat = Path.read_text, Path.stat

    def deadlock(self, *a, **k):
        if self == target:
            raise OSError(errno.EDEADLK, "Resource deadlock avoided")
        return (real_read if deadlock.kind == "read" else real_stat)(self, *a, **k)

    for kind, attr in (("read", "read_text"), ("stat", "stat")):
        deadlock.kind = kind
        monkeypatch.setattr(Path, attr, deadlock)
        with pytest.raises(file_tags.TagStoreUnreadable):
            file_tags.load_strict()
        assert file_tags.load() == {}
        monkeypatch.setattr(Path, attr, real_read if kind == "read" else real_stat)


def test_load_strict_returns_valid_store(workcall):
    file_tags.set("abc123def456", scope="internal")
    assert file_tags.load_strict()["abc123def456"]["scope"] == "internal"


# --- unparseable frontmatter must not lose a `personal` scope --------------------

def test_unparseable_block_with_personal_scope_resolves_personal(tmp_path):
    p = tmp_path / "a.txt"
    p.write_text("---\ntitle: Dr. Patel: results\nscope: personal\n---\nbody", encoding="utf-8")
    assert file_tags.scope_resolution(p) == ("personal", "model")


@pytest.mark.parametrize("line", ["scope: 'personal'", 'scope: "Personal"', "  scope:personal  "])
def test_unparseable_block_scope_token_variants(line):
    text = f"---\ntitle: [Personal] call: x\n{line}\n---\nbody"
    assert file_tags.scope_resolution(None, text=text) == ("personal", "model")


def test_unparseable_block_non_personal_token_also_recovered():
    text = "---\ntitle: a: b: c\nscope: other-client\n---\nbody"
    assert file_tags.scope_resolution(None, text=text) == ("other-client", "model")


def test_no_block_scope_line_in_head_resolves_personal():
    text = "Preamble the model wrote\nscope: personal\n\n## Summary\nbody"
    assert file_tags.scope_resolution(None, text=text) == ("personal", "model")


def test_no_block_scope_line_beyond_40_lines_is_ignored():
    text = "\n".join(["filler"] * 45) + "\nscope: personal\n"
    assert file_tags.scope_resolution(None, text=text) == ("siemens", "default")


def test_scope_prose_after_parsed_block_is_not_scanned():
    text = "---\nworkstream: SI RCA\n---\nscope: personal\n"
    assert file_tags.scope_resolution(None, text=text) == ("siemens", "default")


def test_unparseable_block_unknown_scope_falls_through():
    text = "---\ntitle: a: b\nscope: banana\n---\nbody"
    assert file_tags.scope_resolution(None, text=text) == ("siemens", "default")


# --- unstamped files: reverse manifest lookup for manual tags --------------------

def _manifest_with(workcall, key, output_filename):
    workcall.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    workcall.manifest_path.write_text(
        json.dumps({key: {"mode": "transcript", "output_filename": output_filename}}), encoding="utf-8"
    )


def test_unstamped_file_honors_manual_tag_via_manifest(workcall, tmp_path):
    p = _write(tmp_path, "2026-05-04T09-00-00 - Old Sync - 2026-05-04 [ANALYZED].txt", workstream="SI RCA")
    _manifest_with(workcall, "Old Sync.txt", p.name)
    _tag(file_tags.analysis_id("Old Sync.txt"), "personal")
    assert file_tags.scope_resolution(p) == ("personal", "manual")


def test_unstamped_file_with_no_manifest_entry_falls_through(workcall, tmp_path):
    p = _write(tmp_path, "x [ANALYZED].txt", workstream="SI RCA")
    _manifest_with(workcall, "Other.txt", "different [ANALYZED].txt")
    _tag(file_tags.analysis_id("Other.txt"), "personal")
    assert file_tags.scope_resolution(p) == ("siemens", "default")


def test_preloaded_manifest_index_is_used_without_reading_manifest(workcall, tmp_path, monkeypatch):
    from analyzer import manifest
    p = _write(tmp_path, "y [ANALYZED].txt")
    monkeypatch.setattr(manifest, "load", lambda: pytest.fail("manifest must not be read"))
    tags = {file_tags.analysis_id("Y.txt"): {"scope": "internal"}}
    assert file_tags.scope_resolution(p, tags=tags, manifest_index={p.name: "Y.txt"}) == ("internal", "manual")


def test_stamped_files_never_read_the_manifest(workcall, tmp_path, monkeypatch):
    from analyzer import manifest
    p = _write(tmp_path, "z [ANALYZED].txt", analysis_id="abc123def456")
    monkeypatch.setattr(manifest, "load", lambda: pytest.fail("manifest must not be read"))
    assert file_tags.scope_resolution(p, tags={}) == ("siemens", "default")


def test_manifest_index_loaded_once_across_calls(workcall, tmp_path, monkeypatch):
    from analyzer import manifest
    _manifest_with(workcall, "Old Sync.txt", "nope [ANALYZED].txt")
    real, calls = manifest.load, []
    monkeypatch.setattr(manifest, "load", lambda: calls.append(1) or real())
    for i in range(3):
        file_tags.scope_resolution(_write(tmp_path, f"u{i} [ANALYZED].txt"), tags={})
    assert len(calls) <= 1


# --- manual sidecar scope normalization --------------------------------------------

@pytest.mark.parametrize("raw", [" Personal ", "PERSONAL", "personal\n"])
def test_hand_edited_manual_scope_is_normalized(tmp_path, raw):
    p = _write(tmp_path, "a [ANALYZED].txt", analysis_id="abc123def456", scope="siemens")
    assert file_tags.scope_resolution(p, tags={"abc123def456": {"scope": raw}}) == ("personal", "manual")


def test_unknown_manual_scope_is_ignored(tmp_path):
    p = _write(tmp_path, "a [ANALYZED].txt", analysis_id="abc123def456", scope="other-client")
    assert file_tags.scope_resolution(p, tags={"abc123def456": {"scope": "banana"}}) == ("other-client", "model")


def test_resolve_scope_at_intake_normalizes_manual(workcall):
    from analyzer import filesystem as fs
    workcall.config.file_tags_path.write_text(
        json.dumps({file_tags.analysis_id("src.txt"): {"scope": " Personal "}}), encoding="utf-8"
    )
    assert fs.resolve_scope("no frontmatter", "src.txt") == ("personal", "manual")
