"""The frontmatter contract offers optional period_start/period_end for multi-day summaries."""
import yaml

from analyzer import prompts


def _optional_section(text):
    return text.split("Optional fields", 1)[1].split("Example:", 1)[0]


def test_period_fields_are_optional_with_last_day_rule():
    text = prompts.frontmatter_instruction()
    optional = _optional_section(text)
    assert "`period_start`" in optional and "`period_end`" in optional
    assert "YYYY-MM-DD" in optional
    assert "only for summaries/canvases that cover more than one day" in optional
    assert "infer from the content" in optional
    assert "`meeting_date` is the LAST day" in optional


def test_period_fields_not_required():
    required = prompts.frontmatter_instruction().split("Optional fields", 1)[0]
    assert "period_start" not in required and "period_end" not in required


def test_example_block_unchanged_and_has_no_period():
    text = prompts.frontmatter_instruction()
    example = text.split("Example:\n\n---\n", 1)[1].split("\n---\n", 1)[0]
    meta = yaml.safe_load(example)
    assert "period_start" not in meta and "period_end" not in meta
    assert meta["scope"] == "siemens"
