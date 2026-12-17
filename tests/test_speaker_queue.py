"""analyzer/speaker_queue.py: review queue store, merge, and gated writes (synthetic data only)."""
import json
from datetime import timedelta

import pytest

from analyzer import file_tags, frontmatter, speaker_queue as sq
from analyzer.calendar_reader import CalendarFetch
from test_resolve_speakers import (  # noqa: F401  (fixtures + helpers shared with the resolver tests)
    BODY, KEY, OTHER, OUT, SHARE, T0, TITLE, EMAIL, Env, analysis, body, det, env, event, meta,
)

AID = file_tags.analysis_id(KEY)


@pytest.fixture
def qpath(tmp_path, monkeypatch):
    p = tmp_path / "cache" / "speaker-queue.json"
    monkeypatch.setattr(sq, "_QUEUE_PATH", p)
    return p


def scan(env, qpath, *extra):
    rc, _ = env.run("--queue", str(qpath), *extra)
    assert rc == 0
    return sq.load(qpath)


def only(data, kind):
    return [i for i in data["items"] if i["kind"] == kind]


def tier_b(env):
    env.fetch = lambda s, e: CalendarFetch("ok", events=[event(title="Alpha"), event(
        title="Beta", attendees=[det("Pat Kim", "pat@example.test")])])


# ------------------------------------------------------------------ scan / store

def test_scan_builds_proposal_with_eval_keys(env, qpath):
    f = env.add()
    data = scan(env, qpath)
    assert data["version"] == 1 and data["scanned_at"]
    (item,) = data["items"]
    assert (item["id"], item["label"], item["proposed"], item["source"]) == (AID, "Speaker 1", OTHER, "calendar-2p")
    assert item["kind"] == "proposal" and item["tier"] == "A" and item["verdict"] is None
    assert item["file_label"] == f"2026-12-11 · {AID}"
    assert "snippets" in item and "suggestions" in item
    blob = qpath.read_text(encoding="utf-8")
    assert TITLE not in blob and EMAIL not in blob          # calendar title / email never stored
    assert f.read_bytes()                       # dry-run: analysis untouched


def test_snippets_come_from_source_transcript_and_are_capped(env, qpath, monkeypatch):
    env.add()
    monkeypatch.setattr(sq._bin("resolve_speakers"), "_source_transcript", lambda key: "Speaker 1: " + "x" * 2000)
    (item,) = scan(env, qpath)["items"]
    assert item["snippets"].startswith("Speaker 1:") and len(item["snippets"]) == 700


def test_tier_b_becomes_manual_with_suggestions(env, qpath):
    tier_b(env)
    env.add()
    (item,) = scan(env, qpath)["items"]
    assert item["kind"] == "manual" and item["proposed"] is None and item["tier"] == "B"
    assert OTHER in item["suggestions"] and "Pat Kim" in item["suggestions"]


def test_sidecar_blocked_label_not_queued(env, qpath):
    env.add()
    env.sidecar({"Speaker 1": ""})
    assert scan(env, qpath)["items"] == []


def test_personal_scope_never_queued(env, qpath):
    env.add(analysis(scope="personal"))
    assert scan(env, qpath)["items"] == []


def test_rescan_keeps_verdict_and_drops_resolved(env, qpath):
    env.add()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "unsure", path=qpath)[0]
    data = scan(env, qpath)
    (item,) = data["items"]
    assert item["verdict"] == "unsure" and item["decided_at"]
    assert sq.is_pending(item)
    # label becomes resolved outside the queue: an undecided item is dropped on the next scan
    data["items"][0].update(verdict=None, decided_at=None)
    sq.save(data, qpath)
    env.add(analysis(participants="[Sam Lee, Alex Rivera]", unresolved="[]"))
    assert scan(env, qpath)["items"] == []


def test_unsure_missing_from_rescan_is_kept_as_evidence_but_not_listed(env, qpath):
    env.add()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "unsure", path=qpath)[0]
    env.add(analysis(participants="[Sam Lee, Alex Rivera]", unresolved="[]"))
    (item,) = scan(env, qpath)["items"]
    assert item["verdict"] == "unsure" and not sq.is_pending(item)
    assert sq.gate_items([item]) == [item]
    assert sq.summary([item])["unsure"] == 1


def test_rescan_merges_without_duplicates(env, qpath):
    env.add()
    scan(env, qpath)
    assert len(scan(env, qpath)["items"]) == 1


def test_never_reproposes_a_wrong_name(env, qpath):
    env.add()
    scan(env, qpath)
    ok, _ = sq.decide(AID, "Speaker 1", "wrong", path=qpath)
    assert ok
    data = scan(env, qpath)
    assert [i["kind"] for i in data["items"] if i["verdict"] is None] == ["manual"]
    wrong = [i for i in data["items"] if i["verdict"] == "wrong"]
    assert len(wrong) == 1 and wrong[0]["proposed"] == OTHER
    assert not [i for i in data["items"] if i["kind"] == "proposal" and i["verdict"] is None]
    # the wrong name is also dropped from the manual row's suggestion chips
    manual = only(data, "manual")[0]
    assert OTHER not in manual["suggestions"]


# ------------------------------------------------------------------ decide

def test_right_writes_both_files_body_unchanged_no_calendar_in_shareable(env, qpath):
    f = env.add()
    s = f.with_name(SHARE)
    bodies = (body(f), body(s))
    scan(env, qpath)
    ok, msg = sq.decide(AID, "Speaker 1", "right", path=qpath)
    assert ok, msg
    assert OTHER not in msg and TITLE not in msg
    for p in (f, s):
        m = meta(p)
        assert m["speakers"] == {"Speaker 1": OTHER}
        assert m["speakers_source"] == {"Speaker 1": "calendar-2p"}
        assert OTHER in m["participants"]
    assert (body(f), body(s)) == bodies
    assert not any(k in meta(f) for k in ("calendar_event", "calendar_start", "calendar_attendees"))
    assert not any(k in meta(s) for k in ("calendar_event", "calendar_start", "calendar_attendees"))
    (item,) = sq.load(qpath)["items"]
    assert item["verdict"] == "right" and item["decided_at"]
    assert file_tags.load_strict().get(AID) is None        # calendar-sourced: no sidecar write


def test_right_with_spelling_edit_is_manual_and_sidecar(env, qpath):
    f = env.add()
    scan(env, qpath)
    ok, msg = sq.decide(AID, "Speaker 1", "right", name="Álex Rivera", path=qpath)
    assert ok, msg
    assert meta(f)["speakers"] == {"Speaker 1": "Álex Rivera"}
    assert meta(f)["speakers_source"] == {"Speaker 1": "manual"}
    assert file_tags.load_strict()[AID]["speakers"] == {"Speaker 1": "Álex Rivera"}
    (item,) = sq.load(qpath)["items"]
    assert item["verdict"] == "right" and item["correct_name"] == "Álex Rivera"


def test_right_with_different_name_counts_as_wrong_and_writes_manual(env, qpath):
    f = env.add()
    scan(env, qpath)
    ok, msg = sq.decide(AID, "Speaker 1", "right", name="Jordan Park", path=qpath)
    assert ok, msg
    m = meta(f)
    assert m["speakers"] == {"Speaker 1": "Jordan Park"}
    assert m["speakers_source"] == {"Speaker 1": "manual"}
    assert file_tags.load_strict()[AID]["speakers"] == {"Speaker 1": "Jordan Park"}
    (item,) = sq.load(qpath)["items"]
    assert item["verdict"] == "wrong" and item["correct_name"] == "Jordan Park"
    assert sq.summary(sq.load(qpath)["items"])["wrong"] == 1


def test_wrong_without_name_leaves_label_unresolved(env, qpath):
    f = env.add()
    before = f.read_bytes()
    scan(env, qpath)
    ok, _ = sq.decide(AID, "Speaker 1", "wrong", path=qpath)
    assert ok and f.read_bytes() == before
    kinds = sorted((i["kind"], i["verdict"]) for i in sq.load(qpath)["items"])
    assert kinds == [("manual", None), ("proposal", "wrong")]


def test_wrong_with_name_is_manual_assignment(env, qpath):
    f = env.add()
    scan(env, qpath)
    ok, msg = sq.decide(AID, "Speaker 1", "wrong", name="Jordan Park", path=qpath)
    assert ok, msg
    assert meta(f)["speakers_source"] == {"Speaker 1": "manual"}
    assert file_tags.load_strict()[AID]["speakers"] == {"Speaker 1": "Jordan Park"}


def test_sidecar_speakers_are_merged_not_replaced(env, qpath):
    env.add(analysis(participants="[Sam Lee, Speaker 1, Speaker 2]", unresolved="[Speaker 1, Speaker 2]"))
    env.sidecar({"Speaker 2": ""})
    env.add(analysis(participants="[Sam Lee, Speaker 1, Speaker 2]", unresolved="[Speaker 1, Speaker 2]"))
    data = scan(env, qpath)
    item = next(i for i in data["items"] if i["label"] == "Speaker 1")
    ok, msg = sq.decide(AID, "Speaker 1", "wrong", name="Jordan Park", path=qpath)
    assert ok, msg
    assert file_tags.load_strict()[AID]["speakers"] == {"Speaker 2": "", "Speaker 1": "Jordan Park"}
    assert item["kind"] in ("proposal", "manual")


def test_unsure_records_only(env, qpath):
    f = env.add()
    before = f.read_bytes()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "unsure", path=qpath)[0]
    assert f.read_bytes() == before
    assert sq.load(qpath)["items"][0]["verdict"] == "unsure"


def test_unknown_verdict_and_unknown_item_refused(env, qpath):
    env.add()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "maybe", path=qpath)[0] is False
    assert sq.decide("ffffffffffff", "Speaker 1", "right", path=qpath)[0] is False
    assert sq.decide(AID, "Speaker 9", "right", path=qpath)[0] is False


def test_personal_refused_at_decide_time(env, qpath):
    f = env.add()
    scan(env, qpath)
    env.w.config.file_tags_path.write_text(json.dumps({AID: {"scope": "personal"}}), encoding="utf-8")
    before = (f.read_bytes(), f.with_name(SHARE).read_bytes())
    ok, msg = sq.decide(AID, "Speaker 1", "right", path=qpath)
    assert not ok and "personal" in msg
    assert (f.read_bytes(), f.with_name(SHARE).read_bytes()) == before
    assert sq.load(qpath)["items"][0]["verdict"] is None


def test_blocked_label_refused_at_decide_time(env, qpath):
    f = env.add()
    scan(env, qpath)
    env.sidecar({"Speaker 1": ""})
    before = f.read_bytes()
    ok, msg = sq.decide(AID, "Speaker 1", "right", path=qpath)
    assert not ok and "manual override" in msg and f.read_bytes() == before


def test_already_resolved_label_refused(env, qpath):
    f = env.add()
    scan(env, qpath)
    env.add(analysis(participants="[Sam Lee, Alex Rivera]", unresolved="[]"))
    ok, msg = sq.decide(AID, "Speaker 1", "right", path=qpath)
    assert not ok and "no longer unresolved" in msg


def test_unreadable_tag_store_fails_closed(env, qpath):
    f = env.add()
    scan(env, qpath)
    env.w.config.file_tags_path.write_text("{not json", encoding="utf-8")
    before = (f.read_bytes(), f.with_name(SHARE).read_bytes())
    ok, msg = sq.decide(AID, "Speaker 1", "right", path=qpath)
    assert not ok and "unreadable" in msg
    assert (f.read_bytes(), f.with_name(SHARE).read_bytes()) == before
    assert sq.assign(AID, "Speaker 1", "Jordan Park", path=qpath)[0] is False
    items, err = sq.visible(sq.load(qpath))
    assert items == [] and "unreadable" in err


def test_path_outside_analyzed_is_refused(env, qpath, tmp_path):
    env.add()
    scan(env, qpath)
    data = sq.load(qpath)
    stray = tmp_path / "elsewhere.txt"
    stray.write_text(analysis(), encoding="utf-8")
    data["items"][0]["path"] = str(stray)
    sq.save(data, qpath)
    ok, _ = sq.decide(AID, "Speaker 1", "right", path=qpath)
    assert not ok and stray.read_text(encoding="utf-8") == analysis()


def test_body_change_aborts_before_any_write(env, qpath, monkeypatch):
    f = env.add()
    scan(env, qpath)
    before = (f.read_bytes(), f.with_name(SHARE).read_bytes())
    real = sq.speakers.apply_to_text

    def bad(text, *a, **k):
        return real(text, *a, **k).rstrip("\n") + "\nTAMPER\n"

    monkeypatch.setattr(sq.speakers, "apply_to_text", bad)
    ok, _ = sq.decide(AID, "Speaker 1", "right", path=qpath)
    assert not ok and (f.read_bytes(), f.with_name(SHARE).read_bytes()) == before


# ------------------------------------------------------------------ manual rows

def test_assign_writes_manual_source_and_sidecar(env, qpath):
    tier_b(env)
    f = env.add()
    scan(env, qpath)
    ok, msg = sq.assign(AID, "Speaker 1", "Pat Kim", path=qpath)
    assert ok, msg
    for p in (f, f.with_name(SHARE)):
        assert meta(p)["speakers_source"] == {"Speaker 1": "manual"}
        assert meta(p)["speakers"] == {"Speaker 1": "Pat Kim"}
    assert file_tags.load_strict()[AID]["speakers"] == {"Speaker 1": "Pat Kim"}
    assert sq.summary(sq.load(qpath)["items"])["total"] == 0      # manual rows never feed the gate


def test_assign_requires_full_name(env, qpath):
    tier_b(env)
    env.add()
    scan(env, qpath)
    assert sq.assign(AID, "Speaker 1", "Pat", path=qpath)[0] is False


def test_leave_unresolved_pins_blank_in_sidecar(env, qpath):
    tier_b(env)
    f = env.add()
    before = f.read_bytes()
    scan(env, qpath)
    ok, _ = sq.leave_unresolved(AID, "Speaker 1", path=qpath)
    assert ok and f.read_bytes() == before
    assert file_tags.load_strict()[AID]["speakers"] == {"Speaker 1": ""}
    assert scan(env, qpath)["items"][0]["verdict"] == "left"
    assert [i for i in sq.load(qpath)["items"] if i["verdict"] is None] == []


# ------------------------------------------------------------------ undo

def test_undo_reverts_both_files_and_clears_verdict(env, qpath):
    f = env.add()
    s = f.with_name(SHARE)
    before = (f.read_bytes(), s.read_bytes())
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "right", path=qpath)[0]
    assert f.read_bytes() != before[0]
    ok, msg = sq.undo(AID, "Speaker 1", path=qpath)
    assert ok, msg
    assert "speakers" not in meta(f) and "speakers" not in meta(s)
    assert (body(f), body(s)) == (body_of(before[0]), body_of(before[1]))
    (item,) = sq.load(qpath)["items"]
    assert item["verdict"] is None and not item.get("applied")


def body_of(raw: bytes) -> str:
    return frontmatter.parse(raw.decode("utf-8"))[1]


def test_undo_manual_assignment_removes_sidecar_entry(env, qpath):
    tier_b(env)
    f = env.add()
    scan(env, qpath)
    sq.assign(AID, "Speaker 1", "Pat Kim", path=qpath)
    ok, _ = sq.undo(AID, "Speaker 1", path=qpath)
    assert ok and "speakers" not in meta(f)
    assert file_tags.load_strict().get(AID, {}).get("speakers", {}) == {}


def test_undo_of_unsure_has_nothing_to_undo(env, qpath):
    env.add()
    scan(env, qpath)
    sq.decide(AID, "Speaker 1", "unsure", path=qpath)
    assert sq.undo(AID, "Speaker 1", path=qpath)[0] is False


# ------------------------------------------------------------------ summary

_ids = iter(range(10_000))


def mk(verdict, source="calendar-llm", kind="proposal", aid=None, label="Speaker 1"):
    return {"id": aid or f"a{next(_ids)}", "label": label, "proposed": "X Y", "source": source, "kind": kind,
            "snippets": "", "verdict": verdict}


def test_summary_counts_only_calendar_proposals():
    items = [mk("right") for _ in range(29)] + [mk("right", "calendar-2p")]
    items += [mk("wrong", "manual"), mk(None, None, kind="manual")]
    s = sq.summary(items)
    assert s["total"] == 30 and s["gate"].startswith("PASS")


def test_summary_wrong_in_2p_fails_gate():
    items = [mk("right") for _ in range(40)] + [mk("wrong", "calendar-2p")]
    s = sq.summary(items)
    assert s["two_person_wrong"] == 1 and s["gate"].startswith("FAIL")


def test_scan_writes_atomically(env, qpath):
    env.add()
    scan(env, qpath)
    assert not qpath.with_suffix(".json.tmp").exists()
    assert json.loads(qpath.read_text(encoding="utf-8"))["version"] == 1


# ------------------------------------------------------------------ review fixes (P7 review)

def report_for(f, name, *, source="calendar-llm", label="Speaker 1"):
    return {"files": [{
        "id": AID, "key": KEY, "tier": "A", "path": str(f), "meeting_date": "2026-12-11",
        "resolved": {label: name}, "sources": {label: source}, "suggestions": [],
        "unresolved": [], "blocked": [], "choices": [], "status": "resolved",
    }]}


def direct_scan(qpath, report):
    return sq.scan(report, path=qpath, source_fn=lambda key: "")


def open_for(data, label="Speaker 1"):
    return [i for i in data["items"] if i["label"] == label and (sq._is_open(i) or sq.is_pending(i))]


# B1
def test_visible_hides_item_whose_file_moved_to_personal(env, qpath):
    f = env.add()
    scan(env, qpath)
    (env.w.analyzed / "_Personal").mkdir()
    f.rename(env.w.analyzed / "_Personal" / f.name)
    env.w.config.file_tags_path.write_text(json.dumps({AID: {"scope": "personal"}}), encoding="utf-8")
    items, err = sq.visible(sq.load(qpath))
    assert items == [] and err is None


def test_visible_hides_item_whose_file_is_missing(env, qpath):
    f = env.add()
    scan(env, qpath)
    f.unlink()
    assert sq.visible(sq.load(qpath))[0] == []


def test_visible_hides_item_with_manual_personal_scope_even_without_file(env, qpath):
    f = env.add()
    scan(env, qpath)
    f.unlink()
    env.w.config.file_tags_path.write_text(json.dumps({AID: {"scope": "personal"}}), encoding="utf-8")
    assert sq.visible(sq.load(qpath))[0] == []
    assert sq.countable(sq.load(qpath))[0] == []


def test_countable_keeps_decided_evidence_whose_file_was_archived(env, qpath):
    f = env.add()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "right", path=qpath)[0]
    f.rename(f.with_name("moved.txt"))
    data = sq.load(qpath)
    assert sq.visible(data)[0] == []
    assert len(sq.countable(data)[0]) == 1


def test_drop_removes_only_that_analysis_and_never_raises(env, qpath):
    env.add()
    scan(env, qpath)
    data = sq.load(qpath)
    data["items"].append(dict(data["items"][0], id="bbbbbbbbbbbb"))
    sq.save(data, qpath)
    assert sq.drop(AID) == 1
    assert [i["id"] for i in sq.load(qpath)["items"]] == ["bbbbbbbbbbbb"]
    assert sq.drop(AID) == 0
    qpath.write_text("{broken", encoding="utf-8")
    assert sq.drop(AID) is None and qpath.read_text(encoding="utf-8") == "{broken"


def test_drop_missing_queue_is_zero(qpath):
    assert sq.drop(AID) == 0 and not qpath.exists()


def test_quarantine_apply_drops_speaker_queue_items(env, qpath):
    from analyzer import quarantine
    env.add()
    scan(env, qpath)
    plan = quarantine.plan(AID, "personal")
    result = quarantine.apply(plan)
    assert sq.load(qpath)["items"] == []
    assert "1 speaker-review item(s) dropped" in result.done
    assert not any(OTHER in d for d in result.done + result.failed)


# B2
def test_undo_manual_assign_after_nameless_wrong(env, qpath):
    f = env.add()
    before = f.read_bytes()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "wrong", path=qpath)[0]
    ok, msg = sq.assign(AID, "Speaker 1", "Jordan Park", path=qpath)
    assert ok, msg
    assert meta(f)["speakers"] == {"Speaker 1": "Jordan Park"}
    ok, msg = sq.undo(AID, "Speaker 1", path=qpath)
    assert ok, msg
    assert f.read_bytes() == before
    assert file_tags.load_strict().get(AID, {}).get("speakers", {}) == {}
    manual = only(sq.load(qpath), "manual")[0]
    assert manual["verdict"] is None and not manual.get("applied")
    assert only(sq.load(qpath), "proposal")[0]["verdict"] == "wrong"


def test_undo_with_explicit_kind(env, qpath):
    f = env.add()
    scan(env, qpath)
    sq.decide(AID, "Speaker 1", "wrong", path=qpath)
    sq.assign(AID, "Speaker 1", "Jordan Park", path=qpath)
    assert sq.undo(AID, "Speaker 1", kind="proposal", path=qpath)[0] is False   # the Wrong wrote nothing
    assert sq.undo(AID, "Speaker 1", kind="manual", path=qpath)[0] is True
    assert "speakers" not in meta(f)


def test_undo_wrong_with_name_still_works(env, qpath):
    f = env.add()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "wrong", name="Jordan Park", path=qpath)[0]
    ok, msg = sq.undo(AID, "Speaker 1", path=qpath)
    assert ok, msg
    assert "speakers" not in meta(f)
    assert file_tags.load_strict().get(AID, {}).get("speakers", {}) == {}


# M2
def test_rescan_new_name_after_nameless_wrong_keeps_single_manual_row(env, qpath):
    f = env.add()
    direct_scan(qpath, report_for(f, OTHER))
    assert sq.decide(AID, "Speaker 1", "wrong", path=qpath)[0]
    data = direct_scan(qpath, report_for(f, "Jordan Park"))
    (row,) = open_for(sq.load(qpath))
    assert row["kind"] == "manual" and "Jordan Park" in row["suggestions"]
    assert data["proposals"] == 0
    direct_scan(qpath, report_for(f, "Casey Ng"))
    assert len(open_for(sq.load(qpath))) == 1


def test_rescan_reopens_only_after_wrong_with_a_new_name(env, qpath):
    f = env.add()
    direct_scan(qpath, report_for(f, OTHER))
    assert sq.decide(AID, "Speaker 1", "wrong", path=qpath)[0]
    data = sq.load(qpath)                     # the manual row went away (e.g. file was unreadable)
    data["items"] = only(data, "proposal")
    sq.save(data, qpath)
    direct_scan(qpath, report_for(f, "Jordan Park"))
    (row,) = open_for(sq.load(qpath))
    assert row["kind"] == "proposal" and row["proposed"] == "Jordan Park"
    # gate: the first decided proposal for the label is the only evidence
    assert sq.decide(AID, "Speaker 1", "unsure", path=qpath)[0]
    gate = sq.gate_items(sq.load(qpath)["items"])
    assert [i["proposed"] for i in gate] == [OTHER]


def test_rescan_does_not_reopen_after_unsure(env, qpath):
    f = env.add()
    direct_scan(qpath, report_for(f, OTHER))
    assert sq.decide(AID, "Speaker 1", "unsure", path=qpath)[0]
    direct_scan(qpath, report_for(f, "Jordan Park"))
    items = sq.load(qpath)["items"]
    assert [i["proposed"] for i in items] == [OTHER]
    assert len(sq.gate_items(items)) == 1


def test_gate_items_counts_first_decided_per_label_only():
    a = [mk("wrong", aid="x"), mk("right", aid="x"), mk(None, aid="x"), mk(None, aid="y")]
    assert sq.gate_items(a) == [a[0], a[3]]


# L4
def test_wrong_name_variant_is_not_reproposed(env, qpath):
    f = env.add()
    direct_scan(qpath, report_for(f, OTHER))
    assert sq.decide(AID, "Speaker 1", "wrong", path=qpath)[0]
    data = sq.load(qpath)
    data["items"] = only(data, "proposal")
    sq.save(data, qpath)
    direct_scan(qpath, report_for(f, "Álex  RIVERA"))
    (row,) = open_for(sq.load(qpath))
    assert row["kind"] == "manual"


# M3 / L2
def test_failing_shareable_write_rolls_back_sidecar_and_internal(env, qpath, monkeypatch):
    f = env.add()
    s = f.with_name(SHARE)
    env.sidecar({"Speaker 2": ""})
    before = (f.read_bytes(), s.read_bytes(), file_tags.load_strict()[AID]["speakers"])
    scan(env, qpath)
    real = sq.filesystem.write_text

    def flaky(path, content):
        if "[SHAREABLE]" in str(path):
            raise OSError("disk full")
        return real(path, content)

    monkeypatch.setattr(sq.filesystem, "write_text", flaky)
    ok, msg = sq.decide(AID, "Speaker 1", "wrong", name="Jordan Park", path=qpath)
    assert not ok and "Jordan" not in msg and AID in msg and "rolled back" in msg
    assert (f.read_bytes(), s.read_bytes(), file_tags.load_strict()[AID]["speakers"]) == before
    assert sq.load(qpath)["items"][0]["verdict"] is None


def test_failing_internal_write_rolls_back_sidecar(env, qpath, monkeypatch):
    f = env.add()
    before = f.read_bytes()
    scan(env, qpath)

    def boom(path, content):
        raise OSError("read-only")

    monkeypatch.setattr(sq.filesystem, "write_text", boom)
    ok, msg = sq.decide(AID, "Speaker 1", "wrong", name="Jordan Park", path=qpath)
    assert not ok and "rolled back" in msg
    assert f.read_bytes() == before
    assert file_tags.load_strict().get(AID, {}).get("speakers", {}) == {}


def test_sidecar_write_merges_into_fresh_read(env, qpath, monkeypatch):
    env.add()
    scan(env, qpath)
    real = sq._load_target

    def racing(item, label):
        out = real(item, label)
        file_tags.set(AID, speakers={"Speaker 7": ""})        # someone else wrote meanwhile
        return out

    monkeypatch.setattr(sq, "_load_target", racing)
    assert sq.decide(AID, "Speaker 1", "wrong", name="Jordan Park", path=qpath)[0]
    assert file_tags.load_strict()[AID]["speakers"] == {"Speaker 7": "", "Speaker 1": "Jordan Park"}


# M4
BAD_NAMES = [
    "Jordan", "Jordan\nPark", "Jordan\tPark", "Jordan Park\r", "Jordan Park",
    "Jordan Park or Casey Ng", "Jordan (?) Park", "Speaker 2 Park", "Jordan " + "P" * 80,
    "Jordan\x00Park", "Jordan Park\x1b",
]


@pytest.mark.parametrize("bad", BAD_NAMES)
def test_decide_wrong_rejects_bad_name(env, qpath, bad):
    f = env.add()
    before = f.read_bytes()
    scan(env, qpath)
    ok, msg = sq.decide(AID, "Speaker 1", "wrong", name=bad, path=qpath)
    assert not ok and "Jordan" not in msg and f.read_bytes() == before
    assert sq.load(qpath)["items"][0]["verdict"] is None


@pytest.mark.parametrize("bad", BAD_NAMES)
def test_decide_right_edit_rejects_bad_name(env, qpath, bad):
    f = env.add()
    before = f.read_bytes()
    scan(env, qpath)
    ok, msg = sq.decide(AID, "Speaker 1", "right", name=bad, path=qpath)
    assert not ok and "Jordan" not in msg and f.read_bytes() == before


@pytest.mark.parametrize("bad", BAD_NAMES)
def test_assign_rejects_bad_name(env, qpath, bad):
    tier_b(env)
    f = env.add()
    before = f.read_bytes()
    scan(env, qpath)
    ok, msg = sq.assign(AID, "Speaker 1", bad, path=qpath)
    assert not ok and "Jordan" not in msg and f.read_bytes() == before
    assert file_tags.load_strict().get(AID) is None


def test_valid_name_accepts_ordinary_full_names():
    for good in ("Jordan Park", "Álex Rivera", "Mary-Kate O'Neil", "  Pat Kim  "):
        assert sq._valid_name(good)


# L1
def test_undo_refuses_when_label_changed_since(env, qpath):
    f = env.add()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "right", path=qpath)[0]
    changed = frontmatter.set_fields(f.read_text(encoding="utf-8"), speakers={"Speaker 1": "Casey Ng"})
    f.write_text(changed, encoding="utf-8")
    ok, msg = sq.undo(AID, "Speaker 1", path=qpath)
    assert not ok and "Casey" not in msg
    assert f.read_text(encoding="utf-8") == changed
    assert sq.load(qpath)["items"][0]["verdict"] == "right"


def test_undo_refuses_when_sidecar_changed_since(env, qpath):
    tier_b(env)
    f = env.add()
    scan(env, qpath)
    assert sq.assign(AID, "Speaker 1", "Pat Kim", path=qpath)[0]
    file_tags.set(AID, speakers={"Speaker 1": "Casey Ng"})
    snap = f.read_bytes()
    ok, msg = sq.undo(AID, "Speaker 1", path=qpath)
    assert not ok and "Casey" not in msg and f.read_bytes() == snap
    assert file_tags.load_strict()[AID]["speakers"] == {"Speaker 1": "Casey Ng"}


def test_undo_left_refuses_when_sidecar_now_has_a_name(env, qpath):
    tier_b(env)
    env.add()
    scan(env, qpath)
    assert sq.leave_unresolved(AID, "Speaker 1", path=qpath)[0]
    file_tags.set(AID, speakers={"Speaker 1": "Casey Ng"})
    assert sq.undo(AID, "Speaker 1", path=qpath)[0] is False
    assert file_tags.load_strict()[AID]["speakers"] == {"Speaker 1": "Casey Ng"}


# ------------------------------------------------------------------ P7b: decisions feed speaker memory

from analyzer import speaker_memory as smem  # noqa: E402
from test_resolve_speakers import ME  # noqa: E402

SERIES = smem.series_id(TITLE)


def three_person(env):
    env.fetch = lambda s, e: CalendarFetch("ok", events=[event(attendees=[
        det(ME, "sam.lee@example.test", is_self=True), det(OTHER, EMAIL), det("Pat Kim", "pat@example.test")])])


def memory_empty():
    return smem.load() == {"version": 1, "extra_attendees": {}, "confusions": {}, "variants": []}


def test_scan_carries_series_invitees_and_picker_rev(env, qpath):
    env.add()
    (item,) = scan(env, qpath)["items"]
    assert item["series"] == SERIES and item["invitees"] == [OTHER]
    assert item["picker_rev"] == sq.speaker_pick.PICKER_REV == 2
    assert smem.series_key(TITLE) not in qpath.read_text(encoding="utf-8").casefold()


def test_tier_b_items_have_no_series(env, qpath):
    tier_b(env)
    env.add()
    (item,) = scan(env, qpath)["items"]
    assert item["series"] == "" and item["invitees"] == []


def test_right_on_speaker_n_learns_nothing(env, qpath):
    env.add()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "right", path=qpath)[0]
    assert memory_empty()


def test_wrong_with_name_learns_extra_and_confusion_and_undo_reverses(env, qpath):
    env.add()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "wrong", name="Jordan Park", path=qpath)[0]
    assert smem.extra_attendees(SERIES) == ["Jordan Park"]
    assert smem.confusions_for(SERIES) == [{"proposed": OTHER, "actual": "Jordan Park", "count": 1}]
    assert smem.variants() == []                         # "Speaker 1" is not a heard name
    assert sq.undo(AID, "Speaker 1", path=qpath)[0]
    assert memory_empty()
    assert "learned" not in sq.load(qpath)["items"][0]


def test_right_with_different_person_edit_learns_confusion(env, qpath):
    env.add()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "right", name="Jordan Park", path=qpath)[0]
    assert smem.confusions_for(SERIES)[0]["actual"] == "Jordan Park"
    assert smem.extra_attendees(SERIES) == ["Jordan Park"]


def test_wrong_without_name_and_unsure_learn_nothing(env, qpath):
    env.add()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "unsure", path=qpath)[0]
    assert sq.decide(AID, "Speaker 1", "wrong", path=qpath)[0]
    assert memory_empty()


def test_right_on_mangled_label_records_variant_and_undo_reverses(env, qpath):
    env.add(analysis(participants="[Sam Lee, Alexx Riviera]", unresolved="[Alexx Riviera]"))
    scan(env, qpath)
    assert sq.decide(AID, "Alexx Riviera", "right", path=qpath)[0]
    assert smem.variants() == [{"heard": "Alexx Riviera", "canonical": OTHER, "count": 1}]
    assert smem.extra_attendees(SERIES) == []            # an invitee is never an "extra"
    assert sq.undo(AID, "Alexx Riviera", path=qpath)[0]
    assert memory_empty()


def test_assign_learns_extra_only_for_non_invitees(env, qpath):
    three_person(env)
    env.add()
    (item,) = scan(env, qpath)["items"]
    assert item["kind"] == "manual" and item["series"] == SERIES
    assert sq.assign(AID, "Speaker 1", "Pat Kim", path=qpath)[0]
    assert memory_empty()
    assert sq.undo(AID, "Speaker 1", path=qpath)[0]
    assert sq.assign(AID, "Speaker 1", "Jordan Park", path=qpath)[0]
    assert smem.extra_attendees(SERIES) == ["Jordan Park"]
    assert smem.confusions_for(SERIES) == []             # nothing was proposed, so nothing confused
    assert sq.undo(AID, "Speaker 1", path=qpath)[0]
    assert memory_empty()


def test_tier_b_assign_learns_no_extra(env, qpath):
    tier_b(env)
    env.add()
    scan(env, qpath)
    assert sq.assign(AID, "Speaker 1", "Jordan Park", path=qpath)[0]
    assert memory_empty()


def test_personal_file_never_contributes_to_memory(env, qpath):
    env.add()
    scan(env, qpath)
    env.w.config.file_tags_path.write_text(json.dumps({AID: {"scope": "personal"}}), encoding="utf-8")
    assert sq.decide(AID, "Speaker 1", "wrong", name="Jordan Park", path=qpath)[0] is False
    assert memory_empty()


def test_drop_forgets_what_the_analysis_taught(env, qpath):
    env.add()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "wrong", name="Jordan Park", path=qpath)[0]
    assert not memory_empty()
    assert sq.drop(AID, path=qpath) >= 1
    assert memory_empty()


def test_queue_save_failure_forgets_learning(env, qpath, monkeypatch):
    env.add()
    scan(env, qpath)

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(sq, "save", boom)
    ok, _ = sq.decide(AID, "Speaker 1", "wrong", name="Jordan Park", path=qpath)
    assert not ok and memory_empty()


def test_review_label_becomes_proposal_with_confusion_note(env, qpath):
    smem.record_confusion(SERIES, OTHER, "Jordan Park")
    env.add()
    (item,) = scan(env, qpath)["items"]
    assert item["kind"] == "proposal" and item["proposed"] == OTHER and item["source"] == "calendar-2p"
    assert item["review"] is True and item["confused_with"] == ["Jordan Park"]
    assert sq.decide(AID, "Speaker 1", "right", path=qpath)[0]     # Brad can still confirm it


# ------------------------------------------------------------------ P7b: few-shot examples

def _decided(i, *, series=SERIES, verdict="right", proposed=OTHER, correct=None, at="2026-12-01T00:00:00",
             snippets="Speaker 1: thanks for joining"):
    return {"id": f"aid{i}", "label": "Speaker 1", "kind": "proposal", "path": f"/nowhere/{i}.txt",
            "series": series, "proposed": proposed, "source": "calendar-llm", "verdict": verdict,
            "correct_name": correct, "decided_at": at, "snippets": snippets}


def test_fewshot_examples_order_and_names(workcall):
    items = [
        _decided(1, series="other", at="2026-12-09T00:00:00", snippets="newest other"),
        _decided(2, at="2026-12-01T00:00:00", snippets="old same"),
        _decided(3, at="2026-12-05T00:00:00", verdict="wrong", correct="Jordan Park", snippets="wrong same"),
        _decided(4, verdict="wrong", snippets="nameless wrong"),
        _decided(5, verdict="unsure", snippets="unsure"),
        {**_decided(6, snippets="manual"), "kind": "manual"},
        _decided(7, at=None, verdict=None, snippets="open"),
    ]
    ex = sq.fewshot_examples(SERIES, data={"items": items})
    assert [e["snippet"] for e in ex] == ["wrong same", "old same", "newest other"]
    assert [e["name"] for e in ex] == ["Jordan Park", OTHER, OTHER]
    assert all(set(e) == {"label", "name", "snippet"} for e in ex)


def test_fewshot_examples_limit_and_exclude_current_file(workcall):
    items = [_decided(i, at=f"2026-12-{i + 1:02d}T00:00:00") for i in range(9)]
    assert len(sq.fewshot_examples(SERIES, data={"items": items})) == 6
    assert len(sq.fewshot_examples(SERIES, limit=2, data={"items": items})) == 2
    ex = sq.fewshot_examples(SERIES, data={"items": items[:1]}, exclude_id="aid0")
    assert ex == []


def test_fewshot_examples_exclude_personal_and_fail_closed(workcall):
    items = [_decided(1, snippets="private"), _decided(2, snippets="fine")]
    workcall.config.file_tags_path.write_text(json.dumps({"aid1": {"scope": "personal"}}), encoding="utf-8")
    assert [e["snippet"] for e in sq.fewshot_examples(SERIES, data={"items": items})] == ["fine"]
    workcall.config.file_tags_path.write_text("{bad", encoding="utf-8")
    assert sq.fewshot_examples(SERIES, data={"items": items}) == []


def test_rescan_flags_existing_open_proposal_for_review(env, qpath):
    env.add()
    (item,) = scan(env, qpath)["items"]
    assert not item.get("review")
    smem.record_confusion(SERIES, OTHER, "Jordan Park")
    (item,) = scan(env, qpath)["items"]
    assert item["review"] is True and item["confused_with"] == ["Jordan Park"]
    smem.forget([{"kind": "confusion", "series": SERIES, "proposed": OTHER, "actual": "Jordan Park"}])
    (item,) = scan(env, qpath)["items"]
    assert not item.get("review") and not item.get("confused_with")


# ------------------------------------------------------------------ P7b review fixes

def test_gate_items_exclude_review_proposals():
    base = {"kind": "proposal", "source": "calendar-llm", "verdict": None, "decided_at": None}
    items = [{**base, "id": "a1", "label": "Speaker 1"},
             {**base, "id": "a2", "label": "Speaker 1", "review": True},
             {**base, "id": "a3", "label": "Speaker 1", "review": True, "verdict": "right", "decided_at": "x"}]
    assert [i["id"] for i in sq.gate_items(items)] == ["a1"]


def _wrong_with_name(env, qpath):
    env.add()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "wrong", name="Jordan Park", path=qpath)[0]
    assert not memory_empty()
    return smem.load(), qpath.read_bytes()


def test_undo_aborts_untouched_when_forget_fails(env, qpath, monkeypatch):
    mem, queue_before = _wrong_with_name(env, qpath)
    f = env.w.analyzed / OUT
    file_before = f.read_bytes()
    monkeypatch.setattr(sq.speaker_memory, "forget", lambda *a, **k: False)
    ok, msg = sq.undo(AID, "Speaker 1", path=qpath)
    assert not ok and AID in msg and "Jordan" not in msg
    assert qpath.read_bytes() == queue_before and f.read_bytes() == file_before
    assert smem.load() == mem
    assert file_tags.load_strict()[AID]["speakers"] == {"Speaker 1": "Jordan Park"}


def test_undo_commit_failure_restores_memory_so_retry_does_not_double_decrement(env, qpath, monkeypatch):
    mem, _ = _wrong_with_name(env, qpath)
    real_save = sq.save

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(sq, "save", boom)
    ok, _ = sq.undo(AID, "Speaker 1", path=qpath)
    assert not ok
    assert smem.load() == mem                       # forgotten effect re-recorded
    assert sq.load(qpath)["items"][0].get("learned")
    monkeypatch.setattr(sq, "save", real_save)
    # a second learner of the same pair must survive the retry
    smem.record_confusion(SERIES, OTHER, "Jordan Park")
    assert sq.undo(AID, "Speaker 1", path=qpath)[0]
    assert smem.confusions_for(SERIES) == [{"proposed": OTHER, "actual": "Jordan Park", "count": 1}]
    assert "learned" not in sq.load(qpath)["items"][0]


def test_drop_keeps_rows_when_forget_fails(env, qpath, monkeypatch):
    mem, queue_before = _wrong_with_name(env, qpath)
    monkeypatch.setattr(sq.speaker_memory, "forget", lambda *a, **k: False)
    assert sq.drop(AID, path=qpath) is None
    assert qpath.read_bytes() == queue_before and smem.load() == mem


def test_drop_queue_save_failure_restores_memory(env, qpath, monkeypatch):
    mem, queue_before = _wrong_with_name(env, qpath)

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(sq, "save", boom)
    assert sq.drop(AID, path=qpath) is None
    assert qpath.read_bytes() == queue_before and smem.load() == mem


def test_quarantine_surfaces_name_free_warning_when_drop_fails(env, qpath, monkeypatch):
    from analyzer import quarantine
    _wrong_with_name(env, qpath)
    monkeypatch.setattr(sq.speaker_memory, "forget", lambda *a, **k: False)
    result = quarantine.apply(quarantine.plan(AID, "personal"))
    (msg,) = [m for m in result.failed if "speaker" in m]
    assert "memory" in msg and "not dropped" in msg
    assert not any(n in m for m in result.done + result.failed for n in ("Jordan", OTHER, TITLE))
    assert len(sq.load(qpath)["items"]) == 1


def test_wrong_without_name_then_assign_records_confusion_and_undo_reverses(env, qpath):
    env.add()
    scan(env, qpath)
    assert sq.decide(AID, "Speaker 1", "wrong", path=qpath)[0]
    assert memory_empty()
    assert sq.assign(AID, "Speaker 1", "Jordan Park", path=qpath)[0]
    assert smem.confusions_for(SERIES) == [{"proposed": OTHER, "actual": "Jordan Park", "count": 1}]
    assert smem.extra_attendees(SERIES) == ["Jordan Park"]
    assert sq.undo(AID, "Speaker 1", kind="manual", path=qpath)[0]
    assert memory_empty()


def test_fewshot_pool_computed_once_and_filtered_per_file(workcall, monkeypatch):
    items = [_decided(1, snippets="one"), _decided(2, series="other", snippets="two")]
    calls = []
    real = sq.countable
    monkeypatch.setattr(sq, "countable", lambda d: calls.append(1) or real(d))
    pool = sq.fewshot_pool({"items": items})
    assert len(calls) == 1
    a = sq.fewshot_examples(SERIES, exclude_id="aid1", pool=pool)
    b = sq.fewshot_examples("other", pool=pool)
    assert len(calls) == 1
    assert [e["snippet"] for e in a] == ["two"]
    assert [e["snippet"] for e in b] == ["two", "one"]
    assert all(set(e) == {"label", "name", "snippet"} for e in a + b)
