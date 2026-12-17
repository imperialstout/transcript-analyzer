"""speakers: pure calendar matching + speaker-label resolution (synthetic data only)."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from analyzer import frontmatter as fm
from analyzer import speakers
from analyzer.calendar_reader import AttendeeDetail, CalendarEvent
from analyzer.speaker_pick import Pick

UTC = timezone.utc
T0 = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)  # recording start used by most tests


def ev(start=T0, minutes=30, *, title="Pipeline Sync", attendees=(), all_day=False,
       calendar="Work", source="Exchange", end=None):
    return CalendarEvent(
        title=title, start=start, end=end or start + timedelta(minutes=minutes),
        start_str="", end_str="", calendar=calendar, all_day=all_day,
        source=source, attendee_details=list(attendees),
    )


def att(name="", email="", status="accepted", is_self=False):
    return AttendeeDetail(name=name, email=email, status=status, is_self=is_self)


def window(start=T0, minutes=30):
    return start, start + timedelta(minutes=minutes)


# ------------------------------------------------------------------ windows

def test_recording_window_uses_duration():
    s, e = speakers.recording_window(T0, 600)
    assert (s, e) == (T0, T0 + timedelta(seconds=600))


@pytest.mark.parametrize("dur", [None, 0, -5])
def test_recording_window_default(dur):
    assert speakers.recording_window(T0, dur) == (T0, T0 + timedelta(minutes=30))
    assert speakers.recording_window(T0, dur, default_minutes=45)[1] == T0 + timedelta(minutes=45)


def test_recording_window_naive_is_utc():
    s, _ = speakers.recording_window(datetime(2026, 12, 11, 14, 0), 60)
    assert s == T0 and s.utcoffset() == timedelta(0)


def test_gemini_time_cet_winter():
    s, e = speakers.gemini_filename_time("Weekly Sync 2026_12_11 13_00 CET Notes by Gemini")
    assert s == datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    assert e - s == timedelta(minutes=30)


def test_gemini_time_cest_summer():
    s, _ = speakers.gemini_filename_time("2026_07_10 13_00 CEST")
    assert s == datetime(2026, 7, 10, 11, 0, tzinfo=UTC)


def test_gemini_time_same_label_follows_dst_of_date():
    # "CET" written on a summer date still means Berlin wall time (CEST).
    s, _ = speakers.gemini_filename_time("2026_07_10 13_00 CET")
    assert s == datetime(2026, 7, 10, 11, 0, tzinfo=UTC)


@pytest.mark.parametrize("zone,expected_hour", [
    ("EST", 18), ("EDT", 17), ("CST", 19), ("CDT", 18), ("MST", 20), ("MDT", 19),
    ("PST", 21), ("PDT", 20), ("UTC", 13), ("GMT", 13),
])
def test_gemini_time_zones(zone, expected_hour):
    # Dates chosen so the abbreviation matches the actual offset.
    date = "2026_12_11" if zone in {"EST", "CST", "MST", "PST", "UTC", "GMT"} else "2026_07_10"
    s, _ = speakers.gemini_filename_time(f"{date} 13_00 {zone}")
    assert s.hour == expected_hour


@pytest.mark.parametrize("name", [
    "2026_12_11 13_00 XYZ", "no date here", "2026_13_40 13_00 CET", "2026_12_11 25_00 CET",
])
def test_gemini_time_unknown_or_invalid(name):
    assert speakers.gemini_filename_time(name) is None


# ------------------------------------------------------------------ tiers

def _delta_match(delta_min, *, rec_min=30, ev_min=30):
    """Event starts delta_min before the recording (delta = rec - event start)."""
    e = ev(T0 - timedelta(minutes=delta_min), ev_min)
    return speakers.match_event(window(T0, rec_min), [e]), e


@pytest.mark.parametrize("delta,tier", [
    (-10, "A"), (-9, "A"), (0, "A"), (15, "A"), (-11, "none"),
])
def test_tier_start_delta_boundaries(delta, tier):
    r, e = _delta_match(delta, ev_min=60)
    assert r.tier == tier
    if tier == "A":
        assert r.event is e


def test_start_delta_plus_16_is_adjacent_not_a():
    r, e = _delta_match(16, ev_min=60)
    assert r.tier == "C" and r.candidates == [e] and r.event is None


def test_overlap_exactly_half_passes_and_below_fails():
    rec = (T0, T0 + timedelta(minutes=100))
    start = T0 - timedelta(minutes=10)
    # 20-min event starting 10 min early: overlap 10 / min(100, 20) = 0.5
    half = ev(start, 20)
    assert speakers.match_event(rec, [half]).tier == "A"
    # 1176 s event: overlap 576 s / 1176 s = 0.4898
    just_below = ev(start, end=start + timedelta(seconds=1176))
    assert speakers.match_event(rec, [just_below]).tier != "A"


def test_overlap_uses_shorter_of_recording_and_event():
    rec = (T0, T0 + timedelta(minutes=10))  # short recording fully inside a long event
    assert speakers.match_event(rec, [ev(T0 - timedelta(minutes=5), 120)]).tier == "A"


def test_tier_b_two_candidates():
    a = ev(T0, title="One")
    b = ev(T0 + timedelta(minutes=5), title="Two")
    r = speakers.match_event(window(), [a, b])
    assert r.tier == "B" and r.event is None and r.candidates == [a, b]


def test_tier_b_only_counts_eligible():
    good = ev(T0)
    declined = ev(T0, attendees=[att("Self Person", "me@example.com", "declined", True)])
    allday = ev(T0, all_day=True)
    r = speakers.match_event(window(), [good, declined, allday])
    assert r.tier == "A" and r.event is good


def test_declined_by_other_attendee_is_still_eligible():
    e = ev(T0, attendees=[att("Alex Rivera", "alex.rivera@example.com", "declined", False),
                          att("Me", "me@example.com", "accepted", True)])
    assert speakers.match_event(window(), [e]).tier == "A"


def test_declined_and_all_day_excluded_entirely():
    d = ev(T0, attendees=[att("Me", "me@example.com", "declined", True)])
    a = ev(T0, all_day=True)
    r = speakers.match_event(window(), [d, a])
    assert r.tier == "none" and r.candidates == []


def test_adjacent_after_event_ends():
    e = ev(T0 - timedelta(minutes=40), 30)  # ends 10 min before T0
    r = speakers.match_event(window(), [e])
    assert r.tier == "C" and r.candidates == [e]


def test_adjacent_after_end_limit():
    r_ok = speakers.match_event(window(), [ev(T0 - timedelta(minutes=40), 30)])      # 10 after end
    r_far = speakers.match_event(window(), [ev(T0 - timedelta(minutes=41), 30)])     # 11 after end
    assert r_ok.tier == "C" and r_far.tier == "none"


def test_adjacent_when_recording_starts_just_after_end():
    e = ev(T0 - timedelta(minutes=30), 30)  # ends exactly at T0
    assert speakers.match_event(window(), [e]).tier == "C"


def test_adjacent_late_into_event():
    e = ev(T0 - timedelta(minutes=20), 60)  # recording starts 20 min in
    r = speakers.match_event(window(), [e])
    assert r.tier == "C" and r.candidates == [e]


def test_none_lists_that_days_events_only():
    same_day = ev(T0 + timedelta(hours=5), title="Later")
    other_day = ev(T0 + timedelta(days=1), title="Tomorrow")
    all_day = ev(T0, all_day=True)
    r = speakers.match_event(window(), [same_day, other_day, all_day])
    assert r.tier == "none" and r.candidates == [same_day]


def test_none_day_uses_local_tz():
    # 23:30 UTC is already next day in Berlin.
    late = datetime(2026, 12, 11, 23, 30, tzinfo=UTC)
    berlin = ZoneInfo("Europe/Berlin")
    next_day_event = ev(datetime(2026, 12, 12, 8, 0, tzinfo=UTC), title="Morning")
    r = speakers.match_event(window(late), [next_day_event], tzinfo_local=berlin)
    assert r.tier == "none" and r.candidates == [next_day_event]
    r_utc = speakers.match_event(window(late), [next_day_event])
    assert r_utc.candidates == []


def test_event_in_other_timezone_compared_in_utc():
    local = ev(datetime(2026, 12, 11, 15, 0, tzinfo=ZoneInfo("Europe/Berlin")))  # 14:00 UTC
    assert speakers.match_event(window(), [local]).tier == "A"


def test_events_without_times_ignored():
    e = ev(T0)
    e.start = None
    assert speakers.match_event(window(), [e]).tier == "none"


def test_constants_are_module_level():
    assert speakers.TIER_A_MIN_DELTA_MIN == -10
    assert speakers.TIER_A_MAX_DELTA_MIN == 15
    assert speakers.TIER_A_MIN_OVERLAP == 0.5
    assert speakers.TIER_C_AFTER_END_MAX_MIN == 10


# ------------------------------------------------------------------ attendee names

KNOWN = ["Alex Rivera", "Jordan Lee", "Sam Okafor"]


def test_name_from_display():
    assert speakers.attendee_name(att("Alex Rivera", "x@example.com"), KNOWN) == ("Alex Rivera", True)


def test_name_derived_from_first_last_email():
    assert speakers.attendee_name(att("", "pat.nguyen@example.com"), KNOWN) == ("Pat Nguyen", False)


def test_name_derived_hyphen_and_plus_tag():
    name, _ = speakers.attendee_name(att("", "anne-marie.o'neil+cal@example.com"), [])
    assert name == "Anne-Marie O'Neil"


def test_single_word_display_falls_back_to_email():
    assert speakers.attendee_name(att("Pat", "pat.nguyen@example.com"), [])[0] == "Pat Nguyen"


def test_display_that_is_an_email_is_not_a_name():
    assert speakers.attendee_name(att("pat.nguyen@example.com", ""), [])[0] == "Pat Nguyen"


def test_first_last_email_prefers_known_spelling():
    assert speakers.attendee_name(att("", "alex.rivera@example.com"), KNOWN) == ("Alex Rivera", True)
    assert speakers.attendee_name(att("", "ÁLEX.rivera@example.com"), ["Álex Rivera"])[0] is not None


def test_flast_matches_known():
    assert speakers.attendee_name(att("", "arivera@example.com"), KNOWN) == ("Alex Rivera", True)


def test_flast_ambiguous_known_is_none():
    assert speakers.attendee_name(att("", "arivera@example.com"), ["Alex Rivera", "Anna Rivera"]) == (None, False)


def test_flast_unknown_is_none_never_raw_email():
    assert speakers.attendee_name(att("", "zqx@example.com"), KNOWN) == (None, False)
    assert speakers.attendee_name(att("", ""), KNOWN) == (None, False)


def test_event_attendee_names_filters_dedupes_caps():
    people = [
        att("Me Myself", "me@example.com", "accepted", True),
        att("Alex Rivera", "alex.rivera@example.com"),
        att("alex rivera", "alex.rivera@example.com"),
        att("Jordan Lee", "jlee@example.com", "declined"),
        att("", "zqx@example.com"),
        att("Sam Okafor", "sam.okafor@example.com", "tentative"),
    ]
    out = speakers.event_attendee_names(ev(attendees=people), KNOWN)
    assert out == ["Alex Rivera", "Sam Okafor"]


def test_event_attendee_names_include_self_when_asked():
    people = [att("Me Myself", "me@example.com", "accepted", True), att("Alex Rivera")]
    assert speakers.event_attendee_names(ev(attendees=people), [], exclude_self=False) == ["Me Myself", "Alex Rivera"]


def test_event_attendee_names_cap():
    people = [att(f"Person{chr(65 + i)} Example{i}") for i in range(26)]
    assert len(speakers.event_attendee_names(ev(attendees=people), [])) == 25
    assert len(speakers.event_attendee_names(ev(attendees=people), [], cap=3)) == 3


def test_event_attendee_names_nfc_dedupe():
    nfd = "René Muller"
    nfc = "René Muller"
    out = speakers.event_attendee_names(ev(attendees=[att(nfd), att(nfc)]), [])
    assert len(out) == 1


# ------------------------------------------------------------------ label detection

def test_labels_from_participants_unresolved():
    fmd = {"participants": ["Alex Rivera"], "participants_unresolved": ["Speaker 2", "Pat"]}
    got = speakers.unresolved_labels(fmd, "Speaker 7: ignored\n")
    assert list(got) == ["Speaker 2", "Pat"] and got.blocked == []


def test_labels_unresolved_key_present_and_empty_trusts_model():
    fmd = {"participants": ["Alex Rivera"], "participants_unresolved": []}
    assert list(speakers.unresolved_labels(fmd, "Speaker 1: hi")) == []


@pytest.mark.parametrize("entry", [
    "Speaker 3", "Alex (surname unknown)", "Pat (unidentified)", "Sam (?)", "Jo (?",
    "Alex or Alexa", "likely Jordan Lee", "Unknown speaker",
])
def test_old_style_hedged_participants_become_labels(entry):
    fmd = {"participants": ["Alex Rivera", entry]}
    assert list(speakers.unresolved_labels(fmd, "")) == [entry]


def test_clean_participants_not_flagged():
    fmd = {"participants": ["Alex Rivera", "Doug Orr", "Anne-Marie Orr"]}
    assert list(speakers.unresolved_labels(fmd, "")) == []


def test_body_speaker_labels_in_order_deduped():
    body = "Speaker 2: hi\nSpeaker 1: yo\nspeaker 2: again\nSpeaker 10: x\n"
    fmd = {"participants": ["Alex Rivera"]}
    assert list(speakers.unresolved_labels(fmd, body)) == ["Speaker 2", "Speaker 1", "Speaker 10"]


def test_participants_hedged_and_body_dedupe():
    fmd = {"participants": ["Speaker 1", "Alex Rivera"]}
    assert list(speakers.unresolved_labels(fmd, "Speaker 1: a\nSpeaker 2: b")) == ["Speaker 1", "Speaker 2"]


def test_frontmatter_speakers_subtracted():
    fmd = {"participants_unresolved": ["Speaker 1", "Speaker 2"], "speakers": {"Speaker 1": "Alex Rivera"}}
    assert list(speakers.unresolved_labels(fmd, "")) == ["Speaker 2"]


def test_frontmatter_empty_speaker_value_not_subtracted():
    fmd = {"participants_unresolved": ["Speaker 1"], "speakers": {"Speaker 1": ""}}
    assert list(speakers.unresolved_labels(fmd, "")) == ["Speaker 1"]


def test_sidecar_nonempty_subtracts_and_empty_blocks():
    fmd = {"participants_unresolved": ["Speaker 1", "Speaker 2", "Speaker 3"]}
    got = speakers.unresolved_labels(
        fmd, "", sidecar_speakers={"Speaker 1": "Alex Rivera", "Speaker 2": ""}
    )
    assert list(got) == ["Speaker 2", "Speaker 3"]
    assert got.blocked == ["Speaker 2"]


def test_blocked_only_reported_when_label_present():
    got = speakers.unresolved_labels(
        {"participants_unresolved": ["Speaker 3"]}, "", sidecar_speakers={"Speaker 9": ""}
    )
    assert list(got) == ["Speaker 3"] and got.blocked == []


def test_scalar_unresolved_coerced():
    assert list(speakers.unresolved_labels({"participants_unresolved": "Speaker 1"}, "")) == ["Speaker 1"]


# ------------------------------------------------------------------ resolve

ME = "Brad Example"
X = "Alex Rivera"


def _res(labels, attendees, *, sidecar=None, named=(), pick_fn=None, self_name=ME):
    return speakers.resolve(
        labels, attendees, self_name=self_name,
        sidecar_speakers=sidecar or {}, named_participants=list(named), pick_fn=pick_fn,
    )


def test_two_person_single_label():
    r = _res(["Speaker 1"], [X])
    assert r.speakers == {"Speaker 1": X} and r.sources == {"Speaker 1": "calendar-2p"}
    assert r.unresolved == []


def test_two_person_excludes_self_from_attendees():
    r = _res(["Speaker 1"], [ME, X])
    assert r.speakers == {"Speaker 1": X}


def test_two_person_x_already_named_is_unresolved_with_reason():
    r = _res(["Speaker 1"], [X], named=[X])
    assert r.speakers == {} and r.unresolved == ["Speaker 1"] and r.reasons["Speaker 1"]


def test_two_person_name_match_is_normalized():
    r = _res(["Speaker 1"], [X], named=["alex  rivera"])
    assert r.speakers == {}


def test_two_person_two_labels_uses_pick_with_self_and_x():
    calls = []

    def pick(labels, cands):
        calls.append((list(labels), list(cands)))
        return [Pick("Speaker 1", X, "q", "high"), Pick("Speaker 2", ME, "q", "high")]

    r = _res(["Speaker 1", "Speaker 2"], [X], pick_fn=pick)
    assert calls == [(["Speaker 1", "Speaker 2"], [ME, X])]
    assert r.speakers == {"Speaker 1": X, "Speaker 2": ME}
    assert set(r.sources.values()) == {"calendar-llm"}


def test_two_person_two_labels_no_pick_fn_unresolved():
    r = _res(["Speaker 1", "Speaker 2"], [X])
    assert r.speakers == {} and r.unresolved == ["Speaker 1", "Speaker 2"]
    assert set(r.reasons) == {"Speaker 1", "Speaker 2"}


def test_pick_fn_partial_and_none_names():
    def pick(labels, cands):
        return [Pick("Speaker 1", X, "q", "high"), Pick("Speaker 2", None, "", "low")]

    r = _res(["Speaker 1", "Speaker 2"], [X], pick_fn=pick)
    assert r.speakers == {"Speaker 1": X}
    assert r.unresolved == ["Speaker 2"]


def test_larger_meeting_uses_pick_with_candidates_minus_named():
    seen = {}

    def pick(labels, cands):
        seen["c"] = list(cands)
        return [Pick("Speaker 1", "Jordan Lee", "q", "high")]

    r = _res(["Speaker 1"], [X, "Jordan Lee", "Sam Okafor"], named=[X], pick_fn=pick)
    assert seen["c"] == ["Jordan Lee", "Sam Okafor", ME]
    assert r.speakers == {"Speaker 1": "Jordan Lee"} and r.sources["Speaker 1"] == "calendar-llm"


def test_larger_meeting_no_pick_fn_unresolved():
    r = _res(["Speaker 1"], [X, "Jordan Lee"])
    assert r.speakers == {} and r.unresolved == ["Speaker 1"]


def test_pick_outside_candidates_rejected():
    def pick(labels, cands):
        return [Pick("Speaker 1", "Invented Person", "q", "high")]

    r = _res(["Speaker 1"], [X, "Jordan Lee"], pick_fn=pick)
    assert r.speakers == {} and r.unresolved == ["Speaker 1"]


def test_pick_already_named_rejected():
    def pick(labels, cands):
        return [Pick("Speaker 1", X, "q", "high")]

    r = _res(["Speaker 1"], [X, "Jordan Lee"], named=[X], pick_fn=pick)
    assert r.speakers == {}


def test_pick_collision_two_labels_one_name_drops_both():
    def pick(labels, cands):
        return [Pick("Speaker 1", X, "q", "high"), Pick("Speaker 2", X, "q", "high")]

    r = _res(["Speaker 1", "Speaker 2"], [X, "Jordan Lee"], pick_fn=pick)
    assert r.speakers == {} and r.unresolved == ["Speaker 1", "Speaker 2"]


def test_pick_fn_not_called_without_candidates():
    called = []
    r = _res(["Speaker 1"], [X], named=[X, ME], pick_fn=lambda *a: called.append(1) or [])
    assert called == [] and r.unresolved == ["Speaker 1"]


def test_pick_fn_exception_leaves_unresolved():
    def pick(labels, cands):
        raise RuntimeError("boom")

    r = _res(["Speaker 1"], [X, "Jordan Lee"], pick_fn=pick)
    assert r.unresolved == ["Speaker 1"] and r.reasons["Speaker 1"]


def test_sidecar_manual_kept_and_never_overwritten():
    r = _res(["Speaker 1"], [X], sidecar={"Speaker 1": "Pat Nguyen"})
    assert r.speakers == {"Speaker 1": "Pat Nguyen"}
    assert r.sources == {"Speaker 1": "manual"} and r.unresolved == []


def test_sidecar_name_blocks_calendar_reuse():
    # Manual took Alex for Speaker 1; Speaker 2 must not also become Alex.
    r = _res(["Speaker 1", "Speaker 2"], [X], sidecar={"Speaker 1": X})
    assert r.speakers == {"Speaker 1": X} and r.unresolved == ["Speaker 2"]


def test_sidecar_blocked_label_skipped():
    r = _res(["Speaker 1"], [X], sidecar={"Speaker 1": ""})
    assert r.speakers == {} and r.unresolved == ["Speaker 1"]
    assert "block" in r.reasons["Speaker 1"].lower()


def test_blocked_label_not_sent_to_pick_and_other_label_still_resolves():
    # Speaker 1 blocked -> one effective label left -> 2-person rule applies.
    r = _res(["Speaker 1", "Speaker 2"], [X], sidecar={"Speaker 1": ""})
    assert r.speakers == {"Speaker 2": X}
    assert r.unresolved == ["Speaker 1"]


def test_no_labels_no_attendees():
    r = _res([], [])
    assert r.speakers == {} and r.unresolved == []


def test_self_name_none_tolerated():
    r = _res(["Speaker 1"], [X], self_name=None)
    assert r.speakers == {"Speaker 1": X}


# ------------------------------------------------------------------ apply / undo

DOC = (
    "---\n"
    "meeting_date: 2026-12-11\n"
    "participants: [Brad Example, Speaker 1]\n"
    "participants_unresolved: [Speaker 1]\n"
    "workstream: Alpha\n"
    "---\n"
    "\n# Title\n\nSpeaker 1: hello there\nBrad Example: hi\n\n---\n\nTail é text  \n"
)
DOC_CLEAN = DOC.replace("[Brad Example, Speaker 1]", "[Brad Example]")


def _resolution(label="Speaker 1", name=X, source="calendar-2p"):
    return speakers.Resolution(speakers={label: name}, sources={label: source})


def _event():
    return ev(T0, title="Pipeline Sync", attendees=[
        att("Brad Example", "me@example.com", "accepted", True),
        att("Alex Rivera", "alex.rivera@example.com"),
    ])


def _body(text):
    return fm.parse(text)[1]


def test_apply_writes_fields_and_recomputes_participants():
    out = speakers.apply_to_text(DOC_CLEAN, _resolution(), event=_event())
    meta, _ = fm.parse(out)
    assert meta["participants_model"] == ["Brad Example"]
    assert meta["speakers"] == {"Speaker 1": X}
    assert meta["speakers_source"] == {"Speaker 1": "calendar-2p"}
    assert meta["participants"] == ["Brad Example", X]
    assert meta["calendar_event"] == "Pipeline Sync"
    assert meta["calendar_start"] == T0.isoformat()
    assert meta["calendar_attendees"] == [X]


def test_apply_body_untouched_byte_for_byte():
    out = speakers.apply_to_text(DOC_CLEAN, _resolution(), event=_event())
    assert _body(out) == _body(DOC_CLEAN)
    assert out.endswith(_body(DOC_CLEAN))


def test_apply_accepts_dict_and_sources():
    out = speakers.apply_to_text(DOC_CLEAN, {"Speaker 1": X}, {"Speaker 1": "calendar-llm"})
    assert fm.parse(out)[0]["speakers_source"] == {"Speaker 1": "calendar-llm"}


def test_apply_idempotent():
    once = speakers.apply_to_text(DOC_CLEAN, _resolution(), event=_event())
    twice = speakers.apply_to_text(once, _resolution(), event=_event())
    assert once == twice


def test_apply_participants_model_written_once():
    once = speakers.apply_to_text(DOC_CLEAN, _resolution(), event=_event())
    again = speakers.apply_to_text(
        once, speakers.Resolution({"Speaker 2": "Jordan Lee"}, {"Speaker 2": "calendar-llm"})
    )
    meta = fm.parse(again)[0]
    assert meta["participants_model"] == ["Brad Example"]
    assert meta["speakers"] == {"Speaker 1": X, "Speaker 2": "Jordan Lee"}
    assert meta["participants"] == ["Brad Example", X, "Jordan Lee"]


def test_apply_participants_dedupe_nfc_casefold_keeps_original_first():
    text = DOC_CLEAN.replace("[Brad Example]", "[Brad Example, alex rivera]")
    meta = fm.parse(speakers.apply_to_text(text, _resolution()))[0]
    assert meta["participants"] == ["Brad Example", "alex rivera"]


def test_apply_skips_empty_values():
    r = speakers.Resolution({"Speaker 1": ""}, {"Speaker 1": "manual"})
    assert speakers.apply_to_text(DOC_CLEAN, r) == DOC_CLEAN


def test_apply_without_event_adds_no_calendar_fields():
    meta = fm.parse(speakers.apply_to_text(DOC_CLEAN, _resolution()))[0]
    assert not any(k.startswith("calendar_") for k in meta)


def test_apply_shareable_drops_calendar_fields():
    internal = speakers.apply_to_text(DOC_CLEAN, _resolution(), event=_event())
    assert "calendar_event" in fm.parse(internal)[0]
    share = speakers.apply_to_text(internal, _resolution(), event=_event(), is_shareable=True)
    meta = fm.parse(share)[0]
    assert not any(k.startswith("calendar_") for k in meta)
    assert meta["speakers"] == {"Speaker 1": X} and meta["participants"] == ["Brad Example", X]
    assert "Pipeline Sync" not in share and "alex.rivera" not in share


def test_apply_shareable_fresh_copy_never_gets_calendar_fields():
    share = speakers.apply_to_text(DOC_CLEAN, _resolution(), event=_event(), is_shareable=True)
    assert not any(k.startswith("calendar_") for k in fm.parse(share)[0])
    assert _body(share) == _body(DOC_CLEAN)


def test_apply_known_names_used_for_attendees():
    e = ev(T0, attendees=[att("", "arivera@example.com")])
    out = speakers.apply_to_text(DOC_CLEAN, _resolution(), event=e, known_names=[X])
    assert fm.parse(out)[0]["calendar_attendees"] == [X]


def test_apply_event_title_with_yaml_specials_roundtrips():
    e = ev(T0, title='Q4: "Planning" #2 - sync', attendees=[])
    meta = fm.parse(speakers.apply_to_text(DOC_CLEAN, _resolution(), event=e))[0]
    assert meta["calendar_event"] == 'Q4: "Planning" #2 - sync'


def test_apply_no_frontmatter_is_noop():
    assert speakers.apply_to_text("just text\n", _resolution()) == "just text\n"


def test_apply_unparseable_frontmatter_is_noop():
    bad = "---\nparticipants: [unclosed\n---\nbody\n"
    assert speakers.apply_to_text(bad, _resolution()) == bad


def test_undo_round_trip_exact():
    applied = speakers.apply_to_text(DOC_CLEAN, _resolution())
    assert speakers.undo_label(applied, "Speaker 1") == DOC_CLEAN


def test_undo_round_trip_exact_with_hedged_original_participants():
    applied = speakers.apply_to_text(DOC, _resolution())
    assert speakers.undo_label(applied, "speaker 1") == DOC


def test_undo_keeps_other_labels():
    r = speakers.Resolution(
        {"Speaker 1": X, "Speaker 2": "Jordan Lee"},
        {"Speaker 1": "calendar-llm", "Speaker 2": "calendar-llm"},
    )
    applied = speakers.apply_to_text(DOC_CLEAN, r)
    out = speakers.undo_label(applied, "Speaker 1")
    meta = fm.parse(out)[0]
    assert meta["speakers"] == {"Speaker 2": "Jordan Lee"}
    assert meta["speakers_source"] == {"Speaker 2": "calendar-llm"}
    assert meta["participants"] == ["Brad Example", "Jordan Lee"]
    assert meta["participants_model"] == ["Brad Example"]
    assert _body(out) == _body(DOC_CLEAN)


def test_undo_unknown_label_noop():
    applied = speakers.apply_to_text(DOC_CLEAN, _resolution())
    assert speakers.undo_label(applied, "Speaker 9") == applied
    assert speakers.undo_label(DOC_CLEAN, "Speaker 1") == DOC_CLEAN


def test_undo_leaves_calendar_fields():
    applied = speakers.apply_to_text(DOC_CLEAN, _resolution(), event=_event())
    meta = fm.parse(speakers.undo_label(applied, "Speaker 1"))[0]
    assert meta["calendar_event"] == "Pipeline Sync" and "speakers" not in meta
    assert "participants_model" not in meta and meta["participants"] == ["Brad Example"]


# ------------------------------------------------------------------ personal hint

@pytest.mark.parametrize("titles,expected", [
    ([], False), (["Work"], False), (["family"], True), (["  FAMILY "], True),
    (["Other", "Home"], False), (["Other", "Family"], True),
])
def test_is_personal_calendar_by_calendar_title(titles, expected):
    assert speakers.is_personal_calendar(ev(calendar="Family"), titles) is expected


def test_is_personal_calendar_by_source():
    assert speakers.is_personal_calendar(ev(calendar="Cal", source="iCloud"), ["icloud"]) is True
    assert speakers.is_personal_calendar(ev(calendar="", source=""), [""]) is False


def test_module_never_prints_titles(capsys):
    speakers.match_event(window(), [ev(T0, title="Secret Title")])
    speakers.apply_to_text(DOC_CLEAN, _resolution(), event=ev(T0, title="Secret Title"))
    out = capsys.readouterr()
    assert "Secret Title" not in out.out + out.err


# ------------------------------------------------------------------ name canonicalization

def test_last_first_display_is_flipped():
    assert speakers.attendee_name(att("Roeder, Brett", "b@example.com"), []) == ("Brett Roeder", True)
    assert speakers.attendee_name(att("Van Berg, Jan Willem", ""), []) == ("Jan Willem Van Berg", True)


def test_last_first_flip_then_known_spelling():
    known = ["Brett Roeder"]
    assert speakers.attendee_name(att("Roeder, Brett", ""), known) == ("Brett Roeder", True)


def test_display_folds_to_known_spelling():
    known = ["Colin O'Neill", "Zoë Müller", "Anne-Marie Fox"]
    assert speakers.attendee_name(att("Colin Oneill", ""), known) == ("Colin O'Neill", True)
    assert speakers.attendee_name(att("colin o’neill", ""), known) == ("Colin O'Neill", True)
    assert speakers.attendee_name(att("Zoe Muller", ""), known) == ("Zoë Müller", True)
    assert speakers.attendee_name(att("Anne Marie Fox", ""), known)[0] == "Anne Marie Fox"  # space != hyphen
    assert speakers.attendee_name(att("AnneMarie Fox", ""), known) == ("Anne-Marie Fox", True)


def test_email_derived_name_folds_to_known_spelling():
    assert speakers.attendee_name(att("", "colin.oneill@example.com"), ["Colin O'Neill"]) == ("Colin O'Neill", True)


@pytest.mark.parametrize("display", [
    "Acme Corp Inc., Support Desk",   # corporate suffix before the comma
    "Smith, Pat, Jr",                 # two commas
    "Room 4, Building 2",             # digits
    "Doe, Pat <pat@example.com>",     # email marker
    "Lee,",                           # empty side
])
def test_last_first_flip_negatives_left_alone(display):
    name, _ = speakers.attendee_name(att(display, ""), [])
    assert name != "Pat Doe" and (name is None or "@" not in name)
    if " " in display and "@" not in display:
        assert name == display


def test_event_attendee_names_uses_canonical_names():
    people = [att("Roeder, Brett", ""), att("Colin Oneill", "")]
    assert speakers.event_attendee_names(ev(attendees=people), ["Colin O'Neill"]) == ["Brett Roeder", "Colin O'Neill"]


# ------------------------------------------------------------------ P7b: learned extras + confusions

J = "Jordan Lee"
P = "Pat Kim"


def _picker(*picks, seen=None):
    def pick(labels, cands):
        if seen is not None:
            seen.append(list(cands))
        return [Pick(lbl, name, "q", "high") for lbl, name in picks]
    return pick


def test_resolve_signature_backward_compatible():
    r = speakers.resolve(["Speaker 1"], [X], self_name=ME, sidecar_speakers={}, named_participants=[])
    assert r.speakers == {"Speaker 1": X} and r.review == {} and r.review_with == {}


def test_extras_join_the_candidate_pool_and_disable_2p():
    seen = []
    r = speakers.resolve(["Speaker 1"], [X], self_name=ME, sidecar_speakers={}, named_participants=[],
                         pick_fn=_picker(("Speaker 1", X), seen=seen), extra_candidates=[J, "alex rivera", ME])
    assert seen == [[X, J, ME]]                       # deduped, self not an "other"
    assert r.speakers == {"Speaker 1": X} and r.sources["Speaker 1"] == "calendar-llm"


def test_extras_without_picker_stay_unresolved_not_2p():
    r = _res(["Speaker 1"], [X])
    assert r.speakers == {"Speaker 1": X}
    r = speakers.resolve(["Speaker 1"], [X], self_name=ME, sidecar_speakers={}, named_participants=[],
                         extra_candidates=[J])
    assert r.speakers == {} and r.unresolved == ["Speaker 1"]


def test_pick_of_learned_extra_goes_to_review_not_auto():
    r = speakers.resolve(["Speaker 1"], [X, P], self_name=ME, sidecar_speakers={}, named_participants=[],
                         pick_fn=_picker(("Speaker 1", J)), extra_candidates=[J])
    assert r.speakers == {} and r.unresolved == []
    assert r.review == {"Speaker 1": J} and r.review_sources == {"Speaker 1": "calendar-llm"}
    assert J not in r.reasons["Speaker 1"] and "review" in r.reasons["Speaker 1"]


def test_only_extra_with_no_invitees_is_review_not_2p():
    r = speakers.resolve(["Speaker 1"], [], self_name=ME, sidecar_speakers={}, named_participants=[],
                         extra_candidates=[J])
    assert r.speakers == {} and r.review == {"Speaker 1": J} and r.review_sources["Speaker 1"] == "calendar-2p"


@pytest.mark.parametrize("pair", [(X, J), (J, X), ("álex rivera", P)])
def test_confused_pick_goes_to_review_with_note(pair):
    conf = [{"proposed": pair[0], "actual": pair[1], "count": 1}]
    r = speakers.resolve(["Speaker 1", "Speaker 2"], [X, P, J], self_name=ME, sidecar_speakers={},
                         named_participants=[], pick_fn=_picker(("Speaker 1", X)), confusions=conf)
    assert r.speakers == {} and r.review == {"Speaker 1": X}
    assert r.review_with["Speaker 1"] == [pair[1] if speakers._fold(pair[0]) == speakers._fold(X) else pair[0]]
    assert X not in r.reasons["Speaker 1"] and pair[1] not in r.reasons["Speaker 1"]
    assert r.unresolved == ["Speaker 2"]


def test_unrelated_confusion_does_not_block_a_pick():
    conf = [{"proposed": P, "actual": J, "count": 1}]
    r = speakers.resolve(["Speaker 1"], [X, P, J], self_name=ME, sidecar_speakers={}, named_participants=[],
                         pick_fn=_picker(("Speaker 1", X)), confusions=conf)
    assert r.speakers == {"Speaker 1": X} and r.review == {}


def test_any_series_confusion_blocks_2p():
    conf = [{"proposed": P, "actual": J, "count": 1}]
    r = speakers.resolve(["Speaker 1"], [X], self_name=ME, sidecar_speakers={}, named_participants=[],
                         confusions=conf)
    assert r.speakers == {} and r.review == {"Speaker 1": X}
    assert r.review_sources == {"Speaker 1": "calendar-2p"} and r.review_with["Speaker 1"] == []


def test_review_respects_collision_rule():
    r = speakers.resolve(["Speaker 1", "Speaker 2"], [X, P], self_name=ME, sidecar_speakers={},
                         named_participants=[], pick_fn=_picker(("Speaker 1", J), ("Speaker 2", J)),
                         extra_candidates=[J])
    assert r.review == {} and r.unresolved == ["Speaker 1", "Speaker 2"]
