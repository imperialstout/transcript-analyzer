"""speaker_pick: constrained, grounded mapping of speaker labels to a closed candidate list."""
import json
import unicodedata

import pytest

from analyzer import claude_cli, speaker_pick
from analyzer.config import CONFIG

CANDIDATES = ["Alex Rivera", "Jordan Lee", "Sam Okafor"]


class _Stub:
    def __init__(self, reply=None, exc=None):
        self.reply, self.exc, self.calls = reply, exc, []

    def __call__(self, prompt, *, model, system=None, timeout=None):
        self.calls.append({"prompt": prompt, "model": model, "system": system})
        if self.exc is not None:
            raise self.exc
        return {"result": self.reply, "usage": {}}


@pytest.fixture
def stub(monkeypatch):
    def _install(**kw):
        s = _Stub(**kw)
        monkeypatch.setattr(claude_cli, "run_claude_p", s)
        return s
    return _install


def _reply(**picks):
    return json.dumps(picks)


def _p(name, evidence, confidence="high"):
    return {"name": name, "evidence": evidence, "confidence": confidence}


SNIP = {
    "Speaker 1": "Speaker 2: thanks, Alex\nSpeaker 1: happy to walk through the pricing model",
    "Speaker 2": "Speaker 1: over to you\nSpeaker 2: the billing cutover is next week",
}


# ---------------------------------------------------------------- extract_snippets

def test_extract_colon_format_includes_preceding_line():
    t = "Speaker 2: thanks, Alex\nSpeaker 1: happy to walk through it\nSpeaker 2: great"
    out = speaker_pick.extract_snippets(t, ["Speaker 1"])
    assert out["Speaker 1"] == "Speaker 2: thanks, Alex\nSpeaker 1: happy to walk through it"


def test_extract_timestamp_format():
    t = "[00:11] Speaker 2: thanks, Alex\n[00:12] Speaker 1: happy to walk through it"
    out = speaker_pick.extract_snippets(t, ["Speaker 1"])
    assert "[00:11] Speaker 2: thanks, Alex" in out["Speaker 1"]
    assert "[00:12] Speaker 1: happy to walk through it" in out["Speaker 1"]


def test_extract_plaud_timestamp_range_format():
    t = (
        "[00:11 - 00:14] Speaker 2: thanks, Alex\n"
        "[00:14 - 00:20] Speaker 1: happy to walk through it\n"
        "[00:20 - 00:25] Speaker 2: great"
    )
    out = speaker_pick.extract_snippets(t, ["Speaker 1"])
    assert out["Speaker 1"] == (
        "[00:11 - 00:14] Speaker 2: thanks, Alex\n[00:14 - 00:20] Speaker 1: happy to walk through it"
    )


def test_extract_bold_format():
    t = "**Speaker 2**: thanks, Alex\n**Speaker 1**: happy to walk through it"
    out = speaker_pick.extract_snippets(t, ["Speaker 1"])
    assert out["Speaker 1"] == t


def test_extract_bold_colon_inside():
    t = "**Speaker 2:** thanks, Alex\n**Speaker 1:** happy to walk through it"
    out = speaker_pick.extract_snippets(t, ["Speaker 1"])
    assert "happy to walk through it" in out["Speaker 1"]
    assert "thanks, Alex" in out["Speaker 1"]


def test_extract_bare_label_on_own_line():
    t = "Speaker 2\nthanks, Alex\n\nSpeaker 1\nhappy to walk through it\nand more\n\nSpeaker 2\nok"
    out = speaker_pick.extract_snippets(t, ["Speaker 1"])
    s = out["Speaker 1"]
    assert "thanks, Alex" in s
    assert "happy to walk through it" in s
    assert "and more" in s
    assert "\nok" not in s


def test_extract_bare_label_with_timestamp():
    t = "Speaker 2  00:11\nthanks, Alex\n\nSpeaker 1  00:12\nhappy to walk through it"
    out = speaker_pick.extract_snippets(t, ["Speaker 1"])
    assert "happy to walk through it" in out["Speaker 1"]


def test_extract_name_as_heard():
    t = "Speaker 2: thanks\nAlex: sure thing\n"
    out = speaker_pick.extract_snippets(t, ["Alex"])
    assert "Alex: sure thing" in out["Alex"]


def test_extract_label_prefix_not_confused():
    t = "Speaker 10: not me\nSpeaker 2: filler\nSpeaker 1: me"
    out = speaker_pick.extract_snippets(t, ["Speaker 1"])
    assert "not me" not in out["Speaker 1"]
    assert "Speaker 1: me" in out["Speaker 1"]


def test_extract_narrative_mention_not_a_turn():
    t = "we heard Speaker 1 is on vacation\nSpeaker 1 is great at this"
    assert speaker_pick.extract_snippets(t, ["Speaker 1"])["Speaker 1"] == ""


def test_extract_missing_label_is_empty_string():
    out = speaker_pick.extract_snippets("Speaker 2: hi", ["Speaker 9"])
    assert out == {"Speaker 9": ""}


def test_extract_caps_at_per_label():
    t = "\n".join(f"Speaker 1: line {i}" for i in range(20))
    out = speaker_pick.extract_snippets(t, ["Speaker 1"], per_label=3)
    assert "line 2" in out["Speaker 1"]
    assert "line 3" not in out["Speaker 1"]


# ---------------------------------------------------------------- build_prompt

def test_build_prompt_contract():
    p = speaker_pick.build_prompt(
        SNIP, CANDIDATES, {"Alex Rivera": "Alex Rivera: pricing lead"}
    )
    assert "CLOSED" in p
    for c in CANDIDATES:
        assert c in p
    assert "unresolved" in p
    assert "25 words" in p
    assert "Speaker 1" in p and "happy to walk through the pricing model" in p
    assert "pricing lead" in p
    assert '"confidence"' in p


def test_build_prompt_rolodex_only_for_candidates():
    p = speaker_pick.build_prompt(SNIP, CANDIDATES, {})
    assert "Rolodex" not in p


# ---------------------------------------------------------------- validate

def test_validate_grounded_accept():
    raw = _reply(**{"Speaker 1": _p("Alex Rivera", "thanks, Alex")})
    picks = {x.label: x for x in speaker_pick.validate(raw, SNIP, CANDIDATES)}
    assert picks["Speaker 1"].name == "Alex Rivera"
    assert picks["Speaker 1"].confidence == "high"
    assert picks["Speaker 1"].evidence == "thanks, Alex"
    assert picks["Speaker 2"].name is None


def test_validate_fenced_json_and_prose():
    raw = "Here you go:\n```json\n" + _reply(**{"Speaker 1": _p("Alex Rivera", "thanks, Alex")}) + "\n```"
    assert speaker_pick.validate(raw, SNIP, CANDIDATES)[0].name == "Alex Rivera"


def test_validate_low_confidence_rejected():
    raw = _reply(**{"Speaker 1": _p("Alex Rivera", "thanks, Alex", "low")})
    assert all(x.name is None for x in speaker_pick.validate(raw, SNIP, CANDIDATES))


def test_validate_evidence_not_in_snippet_rejected():
    raw = _reply(**{"Speaker 1": _p("Alex Rivera", "I am Alex Rivera from pricing")})
    assert all(x.name is None for x in speaker_pick.validate(raw, SNIP, CANDIDATES))


def test_validate_empty_evidence_rejected():
    raw = _reply(**{"Speaker 1": _p("Alex Rivera", "")})
    assert all(x.name is None for x in speaker_pick.validate(raw, SNIP, CANDIDATES))


def test_validate_evidence_whitespace_and_case_normalized():
    raw = _reply(**{"Speaker 1": _p("Alex Rivera", "THANKS,   Alex")})
    assert speaker_pick.validate(raw, SNIP, CANDIDATES)[0].name == "Alex Rivera"


def test_validate_non_candidate_rejected():
    raw = _reply(**{"Speaker 1": _p("Taylor Smith", "thanks, Alex")})
    assert all(x.name is None for x in speaker_pick.validate(raw, SNIP, CANDIDATES))


def test_validate_candidate_case_returns_canonical_spelling():
    raw = _reply(**{"Speaker 1": _p("  alex   RIVERA ", "thanks, Alex")})
    assert speaker_pick.validate(raw, SNIP, CANDIDATES)[0].name == "Alex Rivera"


def test_validate_unresolved_string():
    raw = _reply(**{"Speaker 1": _p("unresolved", "thanks, Alex")})
    assert all(x.name is None for x in speaker_pick.validate(raw, SNIP, CANDIDATES))


def test_validate_duplicate_name_collision_both_unresolved():
    raw = _reply(**{
        "Speaker 1": _p("Alex Rivera", "thanks, Alex"),
        "Speaker 2": _p("Alex Rivera", "billing cutover is next week"),
    })
    assert all(x.name is None for x in speaker_pick.validate(raw, SNIP, CANDIDATES))


@pytest.mark.parametrize("raw", ["", "not json", "{", "[1, 2]", '{"Speaker 1": "Alex Rivera"}',
                                 '{"Speaker 1": {"name": 5, "evidence": null, "confidence": "high"}}'])
def test_validate_malformed_never_raises(raw):
    picks = speaker_pick.validate(raw, SNIP, CANDIDATES)
    assert [x.label for x in picks] == ["Speaker 1", "Speaker 2"]
    assert all(x.name is None for x in picks)


def test_validate_nfc_nfd_name_accepted():
    nfd = unicodedata.normalize("NFD", "Zoë Müller")
    nfc = unicodedata.normalize("NFC", "Zoë Müller")
    snips = {"Speaker 1": "Speaker 1: hello from Zoë"}
    raw = _reply(**{"Speaker 1": _p(nfd, "hello from Zoë")})
    pick = speaker_pick.validate(raw, snips, [nfc])[0]
    assert pick.name == nfc


def test_validate_nfd_evidence_matches_nfc_snippet():
    snips = {"Speaker 1": unicodedata.normalize("NFC", "Speaker 1: hello from Zoë")}
    raw = _reply(**{"Speaker 1": _p("Alex Rivera", unicodedata.normalize("NFD", "hello from Zoë"))})
    assert speaker_pick.validate(raw, snips, CANDIDATES)[0].name == "Alex Rivera"


# ---------------------------------------------------------------- pick_speakers

TRANSCRIPT = (
    "Speaker 2: thanks, Alex\n"
    "Speaker 1: happy to walk through the pricing model\n"
    "Speaker 2: great\n"
)


def test_pick_speakers_grounded_accept_uses_classifier_model(stub):
    s = stub(reply=_reply(**{"Speaker 1": _p("Alex Rivera", "thanks, Alex")}))
    picks = speaker_pick.pick_speakers(TRANSCRIPT, ["Speaker 1"], CANDIDATES)
    assert picks[0].name == "Alex Rivera"
    assert len(s.calls) == 1
    assert s.calls[0]["model"] == CONFIG.classifier_model
    assert "Alex Rivera" in s.calls[0]["prompt"]


def test_pick_speakers_model_override(stub):
    s = stub(reply="{}")
    speaker_pick.pick_speakers(TRANSCRIPT, ["Speaker 1"], CANDIDATES, model="m-x")
    assert s.calls[0]["model"] == "m-x"


def test_pick_speakers_rolodex_only_lines_for_candidates(stub):
    s = stub(reply="{}")
    rolodex = (
        "- Alex Rivera: pricing lead\n"
        "- Casey Nobody: should never leak into the prompt\n"
        "- Jordan Lee: billing architect\n"
    )
    speaker_pick.pick_speakers(TRANSCRIPT, ["Speaker 1"], ["Alex Rivera"], rolodex_text=rolodex)
    prompt = s.calls[0]["prompt"]
    assert "pricing lead" in prompt
    assert "Casey Nobody" not in prompt
    assert "billing architect" not in prompt


def test_pick_speakers_no_candidates_no_call(stub):
    s = stub(reply="{}")
    picks = speaker_pick.pick_speakers(TRANSCRIPT, ["Speaker 1"], [])
    assert s.calls == []
    assert [(p.label, p.name) for p in picks] == [("Speaker 1", None)]


def test_pick_speakers_no_snippets_no_call(stub):
    s = stub(reply="{}")
    picks = speaker_pick.pick_speakers(TRANSCRIPT, ["Speaker 9"], CANDIDATES)
    assert s.calls == []
    assert [(p.label, p.name) for p in picks] == [("Speaker 9", None)]


def test_pick_speakers_only_labels_with_snippets_in_prompt(stub):
    s = stub(reply="{}")
    speaker_pick.pick_speakers(TRANSCRIPT, ["Speaker 1", "Speaker 9"], CANDIDATES)
    assert "Speaker 9" not in s.calls[0]["prompt"]


def test_pick_speakers_exception_all_unresolved(stub):
    stub(exc=claude_cli.ClaudeCliError("boom: private words"))
    picks = speaker_pick.pick_speakers(TRANSCRIPT, ["Speaker 1"], CANDIDATES)
    assert [(p.label, p.name) for p in picks] == [("Speaker 1", None)]


def test_pick_speakers_garbage_reply_all_unresolved(stub):
    stub(reply="I think Speaker 1 is Alex")
    picks = speaker_pick.pick_speakers(TRANSCRIPT, ["Speaker 1"], CANDIDATES)
    assert picks[0].name is None
