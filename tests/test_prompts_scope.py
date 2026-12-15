"""The frontmatter contract must ask the model for `scope` with the exact agreed wording."""
import yaml

from analyzer import prompts

_SCOPE_FIELD = (
    "- `scope`: one of `siemens` (any work on the Siemens/SherpaX program, including "
    "Salesforce-internal syncs about it), `internal` (Salesforce work not tied to Siemens: "
    "practice team, training, career, manager 1:1s), `other-client` (work for a different "
    "customer), `personal` (clearly non-work: family, medical, personal finance). "
    "If unsure between the three work scopes, use `siemens`. If the meeting could be "
    "personal (family, medical, personal finance, or anything else clearly non-work), "
    "use `personal`: personal items are quarantined, not lost, so a false positive is "
    "cheap. A work meeting with a colleague is never `personal` merely because it is informal."
)


def test_scope_is_a_required_field_with_exact_wording():
    text = prompts.frontmatter_instruction()
    assert _SCOPE_FIELD in text
    required, optional = text.split("Optional fields", 1)
    assert "`scope`" in required.split("Required fields:", 1)[1]
    assert "`scope`" not in optional.split("Example:", 1)[0]


def test_example_block_carries_scope_siemens_and_stays_valid_yaml():
    text = prompts.frontmatter_instruction()
    example = text.split("Example:\n\n---\n", 1)[1].split("\n---\n", 1)[0]
    meta = yaml.safe_load(example)
    assert meta["scope"] == "siemens"
    assert meta["meeting_type"] == "escalation"


def test_existing_required_fields_still_present():
    text = prompts.frontmatter_instruction()
    for field in ("meeting_date", "participants", "workstream", "meeting_type"):
        assert f"- `{field}`:" in text


def test_old_siemens_bias_sentence_is_gone():
    text = prompts.frontmatter_instruction()
    assert "Never use `personal` for a work meeting." not in text
    assert "If unsure, use `siemens`." not in text
