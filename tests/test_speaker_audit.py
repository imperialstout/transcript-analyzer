"""analyzer/speaker_audit.py: gate-inflation spot check (synthetic data only)."""
import json
import random

import pytest

from analyzer import speaker_audit as sa, speaker_queue as sq

NAMES = ["Alex Rivera", "Blair Chen", "Casey Moore", "Drew Patel", "Emery Stone", "Finley Ross",
         "Gray Lopez", "Harper Quinn", "Indy Walsh", "Jules Hart", "Kai Bell", "Lane Cole", "Max Dunn"]


def row(i, verdict="right", name=None, **kw):
    return {"id": f"a{i:02d}", "label": "Speaker 1", "kind": "proposal", "tier": "A",
            "proposed": name or NAMES[i % len(NAMES)], "source": "calendar-llm",
            "snippets": f"Speaker 1: snippet {i}", "verdict": verdict, "decided_at": "t",
            "invitees": [], **kw}


def pool(n=20, wrong=4):
    return [row(i, "wrong" if i < wrong else "right") for i in range(n)]


@pytest.fixture
def apath(tmp_path):
    return tmp_path / "audit.json"


def start(items, apath, seed=1):
    ok, msg = sa.start(items, path=apath, rng=random.Random(seed))
    assert ok, msg
    return sa.load(apath)["rounds"][-1]


def answer_all(apath, fn):
    rnd = sa.load(apath)["rounds"][-1]
    for e in rnd["entries"]:
        ok, msg = sa.answer(e["eid"], fn(e), path=apath)
        assert ok, msg
    return sa.load(apath)["rounds"][-1]


def test_round_has_ten_replays_and_decoys_with_known_expectations(apath):
    rnd = start(pool(), apath)
    rep = [e for e in rnd["entries"] if e["kind"] == "replay"]
    dec = [e for e in rnd["entries"] if e["kind"] == "decoy"]
    assert len(rep) == 10 and 1 <= len(dec) <= 3
    assert sum(1 for e in rep if e["expected"] == "wrong") <= 3
    assert all(e["expected"] == "wrong" for e in dec)
    assert [e["eid"] for e in rnd["entries"]] == [str(n) for n in range(len(rnd["entries"]))]
    assert all(e["answer"] is None for e in rnd["entries"])


def test_decoy_name_is_a_different_person_and_no_snippet_repeats(apath):
    items = pool()
    by = {i["id"]: i for i in items}
    rnd = start(items, apath)
    refs = [(e["id"], e["label"]) for e in rnd["entries"]]
    assert len(refs) == len(set(refs))                   # each row shown once
    for e in (e for e in rnd["entries"] if e["kind"] == "decoy"):
        base = by[e["id"]]
        assert e["shown"] != base["proposed"] and e["shown"] in NAMES
        assert e["shown"].casefold() not in base["snippets"].casefold()


def test_decoy_never_uses_an_invitee_or_a_name_in_the_snippet(apath):
    items = [row(i, invitees=NAMES[:-1]) for i in range(12)]    # everyone is invited everywhere
    ok, msg = sa.start(items, path=apath, rng=random.Random(2))
    assert not ok and "decoy" in msg
    items = [row(i, snippets="Speaker 1: " + " ".join(NAMES)) for i in range(12)]
    assert sa.start(items, path=apath, rng=random.Random(2))[0] is False


def test_replay_does_not_expose_previous_verdict_or_source(apath):
    rnd = start(pool(), apath)
    blob = json.dumps(rnd)
    assert "calendar-llm" not in blob and "calendar-2p" not in blob and '"review"' not in blob


def test_too_few_judged_rows_refuses_and_writes_nothing(apath):
    ok, msg = sa.start(pool(n=3, wrong=0), path=apath)
    assert not ok and "judge more" in msg and not apath.exists()


def test_pool_skips_open_unsure_review_snippetless_and_spelling_fixes(apath):
    items = pool(12) + [
        row(50, verdict=None, decided_at=None), row(51, verdict="unsure"), row(52, review=True),
        row(53, snippets=""), row(54, correct_name="Other Person"),
    ]
    ids = {i["id"] for i in sa._pool(items)}
    assert not ids & {"a50", "a51", "a52", "a53", "a54"} and len(ids) == 12


def test_small_pool_scales_down(apath):
    rnd = start(pool(n=6, wrong=1), apath)
    kinds = [e["kind"] for e in rnd["entries"]]
    assert kinds.count("decoy") == 1 and kinds.count("replay") == 5


def test_start_never_touches_the_queue(apath, tmp_path):
    q = tmp_path / "q.json"
    sq.save({"version": 1, "scanned_at": None, "items": pool()}, q)
    before = q.read_bytes()
    start(sq.load(q)["items"], apath)
    assert q.read_bytes() == before


def test_perfect_round_is_ok(apath):
    start(pool(), apath)
    rnd = answer_all(apath, lambda e: e["expected"])
    s = sa.summary(rnd)
    assert s["state"] == "done" and s["ok"] and s["reasons"] == []
    assert s["agreement"] == 1.0 and s["decoys_caught"] == s["decoys"] and s["decoys_accepted"] == 0
    assert "OK" in sa.format_summary(s)


def test_accepting_a_decoy_warns_even_at_full_agreement(apath):
    start(pool(), apath)
    rnd = answer_all(apath, lambda e: "right" if e["kind"] == "decoy" else e["expected"])
    s = sa.summary(rnd)
    assert not s["ok"] and s["decoys_accepted"] == s["decoys"] and s["agreement"] == 1.0
    assert any("decoys accepted" in r for r in s["reasons"])
    assert "WARNING" in sa.format_summary(s)


def test_flipped_replays_below_ninety_percent_warn(apath):
    start(pool(), apath)
    flip = {"right": "wrong", "wrong": "right"}
    seen = []

    def fn(e):
        if e["kind"] == "decoy":
            return "wrong"
        seen.append(e)
        return flip[e["expected"]] if len(seen) <= 2 else e["expected"]

    s = sa.summary(answer_all(apath, fn))
    assert s["flipped"] == 2 and s["agree"] == 8 and not s["ok"]
    assert any("agreement 80%" in r for r in s["reasons"])


def test_one_flip_in_ten_is_within_tolerance(apath):
    start(pool(), apath)
    first = []

    def fn(e):
        if e["kind"] == "replay" and not first:
            first.append(e)
            return "wrong" if e["expected"] == "right" else "right"
        return "wrong" if e["kind"] == "decoy" else e["expected"]

    s = sa.summary(answer_all(apath, fn))
    assert s["agreement"] == 0.9 and s["ok"]


def test_unsure_on_replay_is_not_agreement_and_not_a_flip(apath):
    start(pool(), apath)
    s = sa.summary(answer_all(apath, lambda e: "unsure" if e["kind"] == "replay" else "wrong"))
    assert s["agree"] == 0 and s["flipped"] == 0 and s["replay_unsure"] == 10 and not s["ok"]


def test_answer_rules(apath):
    assert sa.answer("0", "right", path=apath) == (False, "no spot check in progress")
    start(pool(), apath)
    assert sa.answer("0", "bogus", path=apath)[0] is False
    assert sa.answer("99", "right", path=apath) == (False, "no such spot-check row")
    assert sa.answer("0", "right", path=apath)[0] is True
    assert sa.answer("0", "wrong", path=apath) == (False, "already answered")
    assert sa.load(apath)["rounds"][-1]["entries"][0]["answer"] == "right"


def test_open_round_is_current_then_latest_done(apath):
    start(pool(), apath)
    data = sa.load(apath)
    assert sa.current(data) is data["rounds"][-1] and sa.latest_done(data) is None
    answer_all(apath, lambda e: e["expected"])
    data = sa.load(apath)
    assert sa.current(data) is None and sa.latest_done(data) is data["rounds"][-1]


def test_restart_drops_unfinished_round_but_keeps_completed(apath):
    start(pool(), apath)
    answer_all(apath, lambda e: e["expected"])
    start(pool(), apath, seed=2)                         # open round 2
    start(pool(), apath, seed=3)                         # restart: round 2 dropped
    rounds = sa.load(apath)["rounds"]
    assert len(rounds) == 2 and sa.summary(rounds[0])["state"] == "done" and sa.summary(rounds[1])["state"] == "open"


def _answer_right(apath, rnd, refs=None):
    for e in rnd["entries"]:
        if refs is None or (e["id"], sq._nk(e["label"])) in refs:
            sa.answer(e["eid"], e["expected"], path=apath)


def test_vanished_rows_do_not_block_or_count(apath):
    rnd = start(pool(), apath)
    allrefs = {(e["id"], sq._nk(e["label"])) for e in rnd["entries"]}
    two = {(e["id"], sq._nk(e["label"])) for e in rnd["entries"] if e["kind"] == "replay"}
    two = set(list(two)[:2])
    keep = allrefs - two
    _answer_right(apath, rnd, keep)
    data = sa.load(apath)
    assert sa.current(data) is not None                  # unfiltered: two rows unanswered
    assert sa.current(data, keep) is None                # those two rows are no longer allowed
    live = sa._live(data["rounds"][-1], keep)
    assert sa.summary(data["rounds"][-1], keep)["total"] == len(live) and len(live) <= len(keep)


def test_round_with_nothing_answerable_is_not_current(apath):
    start(pool(), apath)
    data = sa.load(apath)
    assert sa.current(data, set()) is None and sa.latest_done(data, set()) is None


def test_finished_result_is_frozen_against_later_availability(apath):
    rnd = start(pool(), apath)
    done = answer_all(apath, lambda e: e["expected"])
    assert done["result"]["ok"]
    data = sa.load(apath)
    assert sa.latest_done(data, set()) is data["rounds"][-1]          # nothing left available: result still stands
    assert sa.summary(data["rounds"][-1], set()) == done["result"]


def test_stale_round_id_is_refused(apath):
    first = start(pool(), apath)
    second = start(pool(), apath, seed=2)
    assert first["id"] != second["id"]
    ok, msg = sa.answer("0", "right", rid=first["id"], path=apath)
    assert not ok and "restarted" in msg
    assert all(e["answer"] is None for e in sa.load(apath)["rounds"][-1]["entries"])
    assert sa.answer("0", "right", rid=second["id"], path=apath)[0]


def test_wrong_replays_stay_capped_so_all_wrong_cannot_pass(apath):
    items = [row(i, "wrong" if i < 12 else "right") for i in range(16)]
    rnd = start(items, apath)
    reps = [e for e in rnd["entries"] if e["kind"] == "replay"]
    assert sum(1 for e in reps if e["expected"] == "wrong") <= sa.MAX_WRONG_REPLAYS
    s = sa.summary(answer_all(apath, lambda e: "wrong"))
    assert not s["ok"] and s["agreement"] < sa.AGREE_MIN


def test_decoy_avoids_first_or_last_name_mentioned_and_accents(apath):
    items = [row(i, snippets="Speaker 1: thanks Blair and Zoë") for i in range(12)]
    rnd = start(items, apath)
    for e in (e for e in rnd["entries"] if e["kind"] == "decoy"):
        assert "Blair" not in e["shown"]
    items = [row(i, name=NAMES[i % 2]) for i in range(12)]            # only Alex Rivera and Blair Chen
    for i in items:
        i["snippets"] = "Speaker 1: Álex was here"
    rnd = start(items, apath)
    for e in (e for e in rnd["entries"] if e["kind"] == "decoy"):
        assert e["shown"] == "Blair Chen"                 # "Álex" in the snippet rules Alex Rivera out


def test_decoy_hidden_when_its_donor_becomes_unavailable(apath):
    rnd = start(pool(), apath)
    decoy = next(e for e in rnd["entries"] if e["kind"] == "decoy")
    refs = {(e["id"], sq._nk(e["label"])) for e in rnd["entries"]}
    refs |= {tuple(e["donor"]) for e in rnd["entries"] if e.get("donor")}
    assert decoy in sa._live(rnd, refs)
    assert decoy not in sa._live(rnd, refs - {tuple(decoy["donor"])})


def test_summary_of_nothing_and_unreadable_store(apath):
    assert sa.summary(None) == {"state": "none"}
    assert "not run" in sa.format_summary({"state": "none"})
    apath.write_text("{bad", encoding="utf-8")
    assert sa.load(apath) == {"version": 1, "rounds": []}
    apath.write_text(json.dumps({"rounds": "x"}), encoding="utf-8")
    assert sa.load(apath)["rounds"] == []
