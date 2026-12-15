"""Characterization tests for the two keyword classifiers.

`program_pulse.classify_program(path)` maps an Analyzed/ file to a program key;
`timecard._classify(meta)` maps the same kind of file to a timecard row. Both are
pinned as they behave TODAY (including a few quirks, marked QUIRK) so later phases
that change them do so deliberately.

Note: the brief refers to `classify_file`; no such function exists in
`program_pulse` -- `classify_program` is the real entry point.
"""

import json

import pytest

from analyzer import program_pulse as pp
from analyzer import timecard as tc


@pytest.fixture(autouse=True)
def _no_real_overrides(tmp_path, monkeypatch):
    """Never read the real ~/.cache/.../program-overrides.json."""
    monkeypatch.setattr(pp, "_OVERRIDES_PATH", tmp_path / "program-overrides.json")


def _write(tmp_path, title, workstream="", participants=(), meeting_type=""):
    """Synthetic Analyzed/ file named like the pipeline names them."""
    fm = ["---", "meeting_date: 2026-05-04"]
    if participants:
        fm.append("participants: [" + ", ".join(participants) + "]")
    if workstream:
        fm.append(f"workstream: {workstream}")
    if meeting_type:
        fm.append(f"meeting_type: {meeting_type}")
    fm += ["---", "", "Body text."]
    path = tmp_path / f"2026-05-04T09-00-00 - {title} - 2026-05-04 [ANALYZED].txt"
    path.write_text("\n".join(fm), encoding="utf-8")
    return path


def _program(tmp_path, title, **kw):
    return pp.classify_program(_write(tmp_path, title, **kw))


def _row(tmp_path, title, **kw):
    return tc._classify(tc._parse_meta(_write(tmp_path, title, **kw)))


# ---------------------------------------------------------------------------
# program_pulse.classify_program
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("title,workstream,expected", [
    # --- admin: internal workstream, title keywords -----------------------
    ("Quarterly Planning", "internal", "_admin"),
    ("Quarterly Planning", "Internal-Salesforce", "_admin"),
    ("Tune-In Weekly", "SI RCA", "_admin"),
    ("Practice Team Sync", "DI-SW", "_admin"),
    ("Practice  Team Sync", "", "_admin"),
    ("RevCloud Community Hour", "", "_admin"),
    ("Introduction to Agentforce", "", "_admin"),
    ("Pulse Survey Readout", "", "_admin"),
    # --- presales ---------------------------------------------------------
    ("Siemens Energy Kickoff", "", "presales-energy"),
    ("SE Account Plan", "", "presales-energy"),
    ("Pricing Sync", "Energy", "presales-energy"),
    ("Healthineers Discovery", "", "presales-healthineers"),
    ("SHS Pricing Review", "", "presales-healthineers"),
    ("Financial Services Intro Call", "", "presales-financial-services"),
    ("SFS Roadmap", "", "presales-financial-services"),
    ("SX-PRD Backlog Grooming", "", "presales-sx-prd"),
    ("Subscription Management Deep Dive", "", "presales-sx-prd"),
    ("Territory Planning Session", "", "presales-disw-spm"),
    ("Forecast Review", "DISW SPM", "presales-disw-spm"),
    ("SIESALES Pipeline", "", "presales-siesales-cpqplus"),
    ("Grid Software Demo", "", "presales-siesales-cpqplus"),
    # --- SI-B-Migration ---------------------------------------------------
    ("Germany Go-Live Readiness", "", "SI-B-Migration"),
    ("Country Rollout Planning", "", "SI-B-Migration"),
    ("Readiness Pre-check Review", "", "SI-B-Migration"),
    ("SI-B Cutover", "SI RCA", "SI-B-Migration"),
    # --- DISW-RCA ---------------------------------------------------------
    ("Weekly Sync", "DI-SW RCA PoC", "DISW-RCA"),
    ("Weekly Sync", "RCA PoC", "DISW-RCA"),
    ("Weekly Sync", "DISW RCA", "DISW-RCA"),
    ("RCA PoC Standup", "", "DISW-RCA"),
    ("PoC Demo Prep", "", "DISW-RCA"),
    ("DISW RCA Design Review", "", "DISW-RCA"),
    # --- DISW-CPQ ---------------------------------------------------------
    ("Weekly Sync", "DI-SW", "DISW-CPQ"),
    ("Weekly Sync", "DISW Billing", "DISW-CPQ"),
    ("Digital Industries Pricing", "", "DISW-CPQ"),
    ("Tequila Backlog", "", "DISW-CPQ"),
    ("Neeraj 1:1 Followup", "", "DISW-CPQ"),
    # --- SI-RCA -----------------------------------------------------------
    ("SI-RCA Design Board", "", "SI-RCA"),
    ("SI RCA Planning", "", "SI-RCA"),
    ("Weekly Sync", "SI", "SI-RCA"),
    ("Weekly Sync", "SI RCA", "SI-RCA"),
    ("Weekly Sync", "SI-RCA", "SI-RCA"),
    ("Weekly Sync", "SI stream", "SI-RCA"),
    # --- siemens-general --------------------------------------------------
    ("Weekly Sync", "Siemens All", "siemens-general"),
    ("Weekly Sync", "cross-stream", "siemens-general"),
    ("Weekly Sync", "cross-division", "siemens-general"),
    ("Hana Alignment", "", "siemens-general"),
    ("Steerco Prep with Eike", "unclassified", "siemens-general"),
    # --- catch-all --------------------------------------------------------
    ("Something Unrelated", "", "SI-RCA"),
    ("Something Unrelated", "unclassified", "SI-RCA"),
])
def test_classify_program_keyword_tiers(tmp_path, title, workstream, expected):
    assert _program(tmp_path, title, workstream=workstream) == expected


class TestPriorityOrder:
    def test_admin_beats_everything(self, tmp_path):
        # internal workstream wins over Energy / Germany / DISW signals
        assert _program(tmp_path, "Siemens Energy Germany DISW", workstream="internal") == "_admin"

    def test_tayo_in_title_is_admin_even_for_siemens_content(self, tmp_path):
        assert _program(tmp_path, "Tayo 1-1 SI RCA Review", workstream="SI RCA") == "_admin"

    def test_tayo_in_participants_is_admin(self, tmp_path):
        assert _program(tmp_path, "Weekly Sync", workstream="SI RCA",
                        participants=["Tayo Example", "Alice Example"]) == "_admin"

    def test_sx_prd_beats_healthineers(self, tmp_path):
        assert _program(tmp_path, "Healthineers SX-PRD Sync") == "presales-sx-prd"

    def test_disw_spm_beats_energy(self, tmp_path):
        assert _program(tmp_path, "Energy SPM Review") == "presales-disw-spm"

    def test_presales_beats_si_b(self, tmp_path):
        assert _program(tmp_path, "Germany Energy Rollout") == "presales-energy"

    def test_si_b_beats_disw_rca(self, tmp_path):
        assert _program(tmp_path, "Germany PoC Review") == "SI-B-Migration"

    def test_disw_rca_workstream_beats_si_title(self, tmp_path):
        assert _program(tmp_path, "SI-RCA Review", workstream="DI-SW RCA PoC") == "DISW-RCA"

    def test_si_rca_title_beats_disw_cpq_keyword(self, tmp_path):
        # The explicit SI-RCA title match exists so DISW-CPQ's broad keyword
        # doesn't grab it.
        assert _program(tmp_path, "DISW and SI-RCA Alignment") == "SI-RCA"

    def test_disw_cpq_workstream_beats_si_workstream_tag(self, tmp_path):
        assert _program(tmp_path, "Weekly Sync", workstream="DI-SW") == "DISW-CPQ"

    def test_si_workstream_beats_exec_name_in_title(self, tmp_path):
        # SI workstream tag outranks the exec-name heuristics (Gunnar et al.)
        assert _program(tmp_path, "Hana Weekly Review", workstream="SI RCA") == "SI-RCA"

    def test_exec_name_in_title_beats_nothing_when_ws_unrecognised(self, tmp_path):
        assert _program(tmp_path, "Tara Review", workstream="Platform Delivery") == "siemens-general"

    def test_exec_participant_only_counts_without_workstream(self, tmp_path):
        assert _program(tmp_path, "Weekly Sync", participants=["Hana Example"]) == "siemens-general"
        # With a workstream tag present, the participant name is ignored -> catch-all
        assert _program(tmp_path, "Weekly Sync", workstream="Platform Delivery",
                        participants=["Hana Example"]) == "SI-RCA"

    @pytest.mark.parametrize("participant", ["Chandan Example", "Sanjay Example"])
    def test_disw_rca_participants(self, tmp_path, participant):
        # Participant tokens are compared against the *whole* lowercased entry, so a
        # bare first name matches but a full name does not. (QUIRK: full-name
        # participants fall through to the catch-all.)
        assert _program(tmp_path, "Weekly Sync", participants=[participant]) == "SI-RCA"

    @pytest.mark.parametrize("participant", ["Chandan", "Sanjay"])
    def test_disw_rca_participants_bare_first_name(self, tmp_path, participant):
        assert _program(tmp_path, "Weekly Sync", participants=[participant]) == "DISW-RCA"


class TestQuirks:
    def test_se_word_in_title_is_energy(self, tmp_path):
        # QUIRK: bare "SE" token routes to Energy presales.
        assert _program(tmp_path, "SE Sync") == "presales-energy"

    def test_spm_substring_in_workstream_is_presales(self, tmp_path):
        # QUIRK: the SPM workstream pattern is an unanchored substring match.
        assert _program(tmp_path, "Weekly Sync", workstream="RCA spmx stream") == "presales-disw-spm"

    def test_workstream_match_is_case_insensitive(self, tmp_path):
        assert _program(tmp_path, "Weekly Sync", workstream="SIEMENS ALL") == "siemens-general"

    def test_file_without_frontmatter_falls_to_title_only(self, tmp_path):
        p = tmp_path / "2026-05-04T09-00-00 - Healthineers Sync - 2026-05-04 [ANALYZED].txt"
        p.write_text("no frontmatter here", encoding="utf-8")
        assert pp.classify_program(p) == "presales-healthineers"

    def test_missing_file_is_title_only_not_an_error(self, tmp_path):
        p = tmp_path / "2026-05-04T09-00-00 - Germany Readiness - 2026-05-04 [ANALYZED].txt"
        assert pp.classify_program(p) == "SI-B-Migration"

    def test_title_strip_keeps_trailing_meeting_date(self, tmp_path):
        # QUIRK: program_pulse strips the run-stamp and [TAG] in a single regex
        # pass, so the "- YYYY-MM-DD" before the tag survives. timecard._parse_meta
        # strips sequentially and drops it (see TestTimecardSupport).
        meta = pp._parse_analyzed_meta(_write(tmp_path, "Design Review"))
        assert meta["title"] == "Design Review - 2026-05-04"

    def test_every_non_admin_result_is_a_known_program_or_admin(self, tmp_path):
        for i, title in enumerate(["A", "Energy", "Germany", "PoC", "Hana", "Tune-In"]):
            assert _program(tmp_path, f"{title} {i}") in set(pp.PROGRAMS) | {"_admin"}


class TestOverrides:
    def test_override_beats_regex_classifier(self, tmp_path, monkeypatch):
        path = _write(tmp_path, "Siemens Energy Kickoff")
        assert pp.classify_program(path) == "presales-energy"
        overrides = tmp_path / "overrides.json"
        overrides.write_text(json.dumps({path.name: "DISW-CPQ"}))
        monkeypatch.setattr(pp, "_OVERRIDES_PATH", overrides)
        assert pp.classify_program(path) == "DISW-CPQ"

    def test_override_is_keyed_on_filename_only(self, tmp_path, monkeypatch):
        path = _write(tmp_path, "Siemens Energy Kickoff")
        overrides = tmp_path / "overrides.json"
        overrides.write_text(json.dumps({"some other file.txt": "DISW-CPQ"}))
        monkeypatch.setattr(pp, "_OVERRIDES_PATH", overrides)
        assert pp.classify_program(path) == "presales-energy"

    def test_override_value_is_returned_verbatim(self, tmp_path, monkeypatch):
        path = _write(tmp_path, "Whatever")
        overrides = tmp_path / "overrides.json"
        overrides.write_text(json.dumps({path.name: "_admin"}))
        monkeypatch.setattr(pp, "_OVERRIDES_PATH", overrides)
        assert pp.classify_program(path) == "_admin"

    def test_corrupt_overrides_file_is_ignored(self, tmp_path, monkeypatch):
        overrides = tmp_path / "overrides.json"
        overrides.write_text("{not json")
        monkeypatch.setattr(pp, "_OVERRIDES_PATH", overrides)
        assert pp.classify_program(_write(tmp_path, "Germany Readiness")) == "SI-B-Migration"


# ---------------------------------------------------------------------------
# timecard._classify
# ---------------------------------------------------------------------------

def test_row_constants_are_pinned():
    # These strings are pasted into the timecard system; renaming is a breaking change.
    assert tc.ROW_DISW == "Siemens Digital Industries Software (DISW)"
    assert tc.ROW_PRESALES == "Presales"
    assert tc.ROW_Z_PROJECT == "Z-Project Support"
    assert tc.ROW_SI_B == "SI-B Migration"
    assert tc.ROW_ADMIN == "Z-Administrative Tasks"
    assert tc.ROW_OTHER_CLIENT == "Other Client / Non-Siemens Presales"
    assert tc._ALL_ROWS == [
        tc.ROW_DISW, tc.ROW_PRESALES, tc.ROW_SI_B, tc.ROW_OTHER_CLIENT, tc.ROW_Z_PROJECT, tc.ROW_ADMIN,
    ]


@pytest.mark.parametrize("title,workstream,expected", [
    # --- DISW (incl. the merged DISW POC row) -----------------------------
    ("Weekly Sync", "DI-SW RCA PoC", tc.ROW_DISW),
    ("Weekly Sync", "RCA PoC", tc.ROW_DISW),
    ("Weekly Sync", "DISW RCA", tc.ROW_DISW),
    ("RCA PoC Standup", "", tc.ROW_DISW),
    ("PoC Demo Prep", "", tc.ROW_DISW),
    ("DI-SW RCA Design", "", tc.ROW_DISW),
    ("Weekly Sync", "DI-SW", tc.ROW_DISW),
    ("Weekly Sync", "DISW Billing", tc.ROW_DISW),
    ("Digital Industries Pricing", "", tc.ROW_DISW),
    ("Landscape Review", "", tc.ROW_DISW),
    ("Billing Deep Dive", "", tc.ROW_DISW),
    ("Neeraj Followup", "", tc.ROW_DISW),
    ("EDA Integration Review", "", tc.ROW_DISW),
    ("GSCS Planning", "", tc.ROW_DISW),
    # --- Presales ---------------------------------------------------------
    ("Siemens Energy Kickoff", "", tc.ROW_PRESALES),
    ("Healthineers Discovery", "", tc.ROW_PRESALES),
    ("SHS Pricing", "", tc.ROW_PRESALES),
    ("Financial Services Intro", "", tc.ROW_PRESALES),
    ("Weekly Sync", "Energy", tc.ROW_PRESALES),
    ("Weekly Sync", "SE", tc.ROW_PRESALES),
    ("SX-PRD Backlog", "", tc.ROW_PRESALES),
    ("Subscription Management Review", "", tc.ROW_PRESALES),
    ("Honeycomb Planning", "", tc.ROW_PRESALES),
    # --- SI-B Migration ---------------------------------------------------
    ("Germany Go-Live Readiness", "", tc.ROW_SI_B),
    ("Country Rollout Planning", "", tc.ROW_SI_B),
    ("Readiness Pre-check", "", tc.ROW_SI_B),
    ("SI-B Cutover", "", tc.ROW_SI_B),
    ("Weekly Sync", "SI-B", tc.ROW_SI_B),
    # --- Admin ------------------------------------------------------------
    ("Quarterly Planning", "internal", tc.ROW_ADMIN),
    ("Quarterly Planning", "Internal-Salesforce", tc.ROW_ADMIN),
    ("Tune-In Weekly", "", tc.ROW_ADMIN),
    ("Practice Team Sync", "", tc.ROW_ADMIN),
    ("Pulse Survey Readout", "", tc.ROW_ADMIN),
    ("All Company Call", "", tc.ROW_ADMIN),
    ("Financial Results Q2", "", tc.ROW_ADMIN),
    ("World Tour Debrief", "", tc.ROW_ADMIN),
    ("Break Room Chat", "", tc.ROW_ADMIN),
    # --- Z-Project Support (SI RCA, everything else) ----------------------
    ("Weekly Design Sync", "SI RCA", tc.ROW_Z_PROJECT),
    ("Weekly Design Sync", "SI", tc.ROW_Z_PROJECT),
    ("SI-RCA Design Board", "", tc.ROW_Z_PROJECT),
    ("Weekly Sync", "cross-stream", tc.ROW_Z_PROJECT),
    ("Weekly Sync", "Siemens All", tc.ROW_Z_PROJECT),
    ("Hana Alignment", "", tc.ROW_Z_PROJECT),
    ("Something Unrelated", "", tc.ROW_Z_PROJECT),
    ("Something Unrelated", "unclassified", tc.ROW_Z_PROJECT),
])
def test_timecard_classify_rows(tmp_path, title, workstream, expected):
    assert _row(tmp_path, title, workstream=workstream) == expected


class TestTimecardPriority:
    def test_tayo_title_is_admin_over_siemens_workstream(self, tmp_path):
        assert _row(tmp_path, "Tayo Sync", workstream="DI-SW") == tc.ROW_ADMIN

    def test_tayo_one_on_one_participant_is_admin(self, tmp_path):
        assert _row(tmp_path, "Weekly Sync", workstream="DI-SW", meeting_type="1-on-1",
                    participants=["Tayo Example"]) == tc.ROW_ADMIN

    def test_tayo_participant_without_one_on_one_is_not_admin(self, tmp_path):
        # Unlike program_pulse (any Tayo participant -> _admin), the timecard rule
        # needs a 1-on-1 meeting_type. QUIRK / divergence between the classifiers.
        assert _row(tmp_path, "Weekly Sync", workstream="DI-SW",
                    participants=["Tayo Example"]) == tc.ROW_DISW

    def test_sx_prd_beats_si_b_and_disw(self, tmp_path):
        assert _row(tmp_path, "Germany SX-PRD Review", workstream="DI-SW") == tc.ROW_PRESALES

    def test_si_b_beats_disw_poc(self, tmp_path):
        assert _row(tmp_path, "Germany PoC Review") == tc.ROW_SI_B

    def test_disw_beats_presales_and_admin(self, tmp_path):
        assert _row(tmp_path, "Energy Billing Tune-In") == tc.ROW_DISW

    def test_presales_beats_admin(self, tmp_path):
        assert _row(tmp_path, "Energy Tune-In") == tc.ROW_PRESALES

    def test_internal_workstream_loses_to_disw_title(self, tmp_path):
        assert _row(tmp_path, "DISW Planning", workstream="internal") == tc.ROW_DISW

    def test_no_participant_rule_for_poc(self, tmp_path):
        # DISW POC participants (Colin etc.) must NOT force the DISW row:
        # "Colin also does SI RCA design".
        assert _row(tmp_path, "Weekly Sync", workstream="SI RCA",
                    participants=["Colin"]) == tc.ROW_Z_PROJECT

    def test_exec_names_do_not_matter_for_timecard(self, tmp_path):
        assert _row(tmp_path, "Weekly Sync", participants=["Hana"]) == tc.ROW_Z_PROJECT

    def test_every_result_is_a_known_row(self, tmp_path):
        for i, title in enumerate(["A", "Energy", "Germany", "PoC", "Hana", "Tune-In", "DISW"]):
            assert _row(tmp_path, f"{title} {i}") in tc._ALL_ROWS


class TestTimecardSupport:
    def test_parse_meta_extracts_frontmatter_and_title(self, tmp_path):
        meta = tc._parse_meta(_write(
            tmp_path, "Design Review", workstream="SI RCA", meeting_type="design-review",
            participants=["Alice Example", "Bob Sample"],
        ))
        assert meta.title == "Design Review"
        assert meta.workstream == "SI RCA"
        assert meta.meeting_type == "design-review"
        assert meta.participants == ["Alice Example", "Bob Sample"]
        assert str(meta.meeting_date) == "2026-05-04"

    def test_noise_files(self, tmp_path):
        assert tc._is_noise_file(tc._parse_meta(_write(tmp_path, "Slack Canvas Export")))
        assert tc._is_noise_file(tc._parse_meta(_write(tmp_path, "Monologue 4")))
        assert not tc._is_noise_file(tc._parse_meta(_write(tmp_path, "Design Review")))

    def test_noise_body_marker_only_in_short_files(self, tmp_path):
        p = tmp_path / "2026-05-04T09-00-00 - Voice Note - 2026-05-04 [ANALYZED].txt"
        p.write_text("No meeting content was found.", encoding="utf-8")
        assert tc._is_noise_file(tc._parse_meta(p))
        p.write_text("No meeting content " + "x" * 900, encoding="utf-8")
        assert not tc._is_noise_file(tc._parse_meta(p))

    @pytest.mark.parametrize("title,meeting_type,expected", [
        ("Weekly Sync", "", 60),
        ("Quick Sync 30 min", "", 30),
        ("Weekly Sync", "standup", 30),
        ("Weekly Sync", "daily", 30),
        ("Weekly Sync", "design-review", 60),
    ])
    def test_duration(self, tmp_path, title, meeting_type, expected):
        assert tc._duration(tc._parse_meta(_write(tmp_path, title, meeting_type=meeting_type))) == expected

    def test_calendar_event_classification_reuses_classify(self):
        from datetime import datetime
        from analyzer.calendar_reader import CalendarEvent

        def ev(title, attendees=()):
            return CalendarEvent(
                title=title, start=datetime(2026, 5, 4, 9, 0), end=datetime(2026, 5, 4, 9, 30),
                start_str="09:00", end_str="09:30", calendar="work", all_day=False,
                attendees=list(attendees),
            )

        assert tc._classify_calendar_event(ev("Germany Readiness")) == tc.ROW_SI_B
        assert tc._classify_calendar_event(ev("DISW Planning")) == tc.ROW_DISW
        assert tc._classify_calendar_event(ev("Mystery Meeting")) == tc.ROW_Z_PROJECT
        assert tc._duration_from_calendar(ev("x")) == 30
