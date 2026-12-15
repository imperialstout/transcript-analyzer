"""The frontmatter contract keeps hedged/unknown speakers out of `participants`."""
import yaml

from analyzer import prompts

_PARTICIPANTS = (
    "- `participants`: full names of people who spoke or were clearly present. Include "
    "someone only when the transcript identifies them (named, addressed by name, "
    "self-introduced) or a mistranscribed name clearly resolves to one person in the "
    "Program Context Brief or People Rolodex. Never include a guess, a hedge "
    "(\"likely X\"), alternatives (\"X or Y\"), a generic label (`Speaker 1`), or a "
    "first name with an unknown surname."
)
_UNRESOLVED = (
    "- `participants_unresolved`: anyone you could not identify with confidence, as the "
    "label appears in the transcript (e.g. `Speaker 1`) or the name as heard (e.g. "
    "`Alex`). Omit when everyone is identified. In the body keep using the label; any "
    "tentative identification belongs in the Private read section only."
)
_CALENDAR = (
    "If a `Calendar context` block precedes the transcript, it lists people INVITED, not "
    "confirmed attendees. Use it to spell names and to identify a speaker only when the "
    "transcript supports it. Never add an invitee to `participants` just because they "
    "were invited."
)


def test_participants_bullet_is_required_with_exact_wording():
    required, optional = prompts.frontmatter_instruction().split("Optional fields", 1)
    assert _PARTICIPANTS in required
    assert "most likely full name" not in prompts.frontmatter_instruction()


def test_participants_unresolved_is_optional_with_exact_wording():
    required, optional = prompts.frontmatter_instruction().split("Optional fields", 1)
    assert _UNRESOLVED in optional.split("Example:", 1)[0]
    assert "participants_unresolved" not in required


def test_calendar_context_paragraph_present_before_example():
    text = prompts.frontmatter_instruction()
    assert _CALENDAR in text.split("Example:", 1)[0]


def test_example_shows_unresolved_and_stays_valid_yaml():
    text = prompts.frontmatter_instruction()
    example = text.split("Example:\n\n---\n", 1)[1].split("\n---\n", 1)[0]
    meta = yaml.safe_load(example)
    assert meta["participants_unresolved"] == ["Speaker 2"]
    assert "Speaker 2" not in meta["participants"]
    assert meta["scope"] == "siemens"
