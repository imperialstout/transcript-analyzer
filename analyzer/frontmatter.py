"""Tolerant, text-level read/patch of the YAML frontmatter in analysis files.

LLM-written analyses don't always open with a bare `---`: the block may be
wrapped in a ``` fence or follow a line or two of preamble prose. These helpers
locate the block anyway and patch it line-by-line so everything outside the
block (fence, preamble, body) is preserved byte-for-byte.
"""

import datetime as dt
import json
import re

import yaml

_OPEN_WINDOW = 10  # opening `---` must appear within the first N lines
_CLOSE_WINDOW = 80  # closing `---` must follow within N lines of the opener
_TOP_KEY = re.compile(r"^([A-Za-z_][\w.\-]*)[ \t]*:")


def find_block(text: str) -> tuple[int, int] | None:
    """Return (open_idx, close_idx) line indexes of the `---` delimiters.

    Indexes refer to `text.splitlines(keepends=True)`. Whatever precedes the
    opener (blank lines, a code fence, prose) is ignored.
    """
    lines = text.splitlines(keepends=True)
    for open_idx in range(min(_OPEN_WINDOW, len(lines))):
        if lines[open_idx].rstrip() != "---":
            continue
        stop = min(len(lines), open_idx + _CLOSE_WINDOW + 1)
        for close_idx in range(open_idx + 1, stop):
            if lines[close_idx].rstrip() == "---":
                return open_idx, close_idx
        return None
    return None


def parse(text: str) -> tuple[dict, str]:
    """Return (metadata, body-after-closing-delimiter). Never raises."""
    block = find_block(text)
    if block is None:
        return {}, text
    lines = text.splitlines(keepends=True)
    open_idx, close_idx = block
    try:
        metadata = yaml.safe_load("".join(lines[open_idx + 1 : close_idx]))
    except Exception:
        return {}, text
    if not isinstance(metadata, dict):
        return {}, text
    return metadata, "".join(lines[close_idx + 1 :])


def _render(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return value.isoformat()
    rendered = yaml.safe_dump(
        value, default_flow_style=True, width=10**9, allow_unicode=True
    )
    rendered = rendered.removesuffix("...\n").rstrip("\n")
    if "\n" in rendered:
        return json.dumps(str(value), ensure_ascii=False)
    return rendered


def _key_span(lines: list[str], start: int, stop: int, key: str) -> tuple[int, int] | None:
    """Half-open line range of `key` and its continuation lines, or None."""
    for i in range(start, stop):
        m = _TOP_KEY.match(lines[i])
        if not m or m.group(1) != key:
            continue
        j = i + 1
        while j < stop:
            line = lines[j]
            if line.strip() and (line[0] in " \t" or line.startswith("- ")):
                j += 1
            else:
                break
        return i, j
    return None


def drop_fields(text: str, keys) -> str:
    """Return `text` with each of `keys` (and continuation lines) removed from the frontmatter."""
    block = find_block(text)
    if block is None:
        return text
    lines = text.splitlines(keepends=True)
    open_idx, close_idx = block
    for key in keys:
        span = _key_span(lines, open_idx + 1, close_idx, key)
        if span is not None:
            del lines[span[0] : span[1]]
            close_idx -= span[1] - span[0]
    return "".join(lines)


def set_fields(text: str, **fields) -> str:
    """Return `text` with `fields` written into its frontmatter block.

    Existing keys are replaced in place (old continuation lines dropped); new
    keys are appended before the closing delimiter. None values are skipped.
    With no block, `text` is returned unchanged.
    """
    block = find_block(text)
    if block is None:
        return text
    lines = text.splitlines(keepends=True)
    open_idx, close_idx = block
    nl = "\r\n" if lines[open_idx].endswith("\r\n") else "\n"

    for key, value in fields.items():
        if value is None:
            continue
        new_line = f"{key}: {_render(value)}{nl}"
        span = _key_span(lines, open_idx + 1, close_idx, key)
        if span is None:
            lines.insert(close_idx, new_line)
            close_idx += 1
        else:
            start, end = span
            lines[start:end] = [new_line]
            close_idx -= end - start - 1
    return "".join(lines)
