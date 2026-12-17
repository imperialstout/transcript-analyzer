"""Map unresolved transcript speaker labels to a closed candidate list.

A constrained, grounded LLM call: the model may only answer with an exact
candidate name (or "unresolved") and must quote the transcript as evidence.
`validate` re-checks every claim in code, so a hallucinated name, an invented
quote, or a low-confidence guess is dropped rather than trusted.

Never raises: any failure collapses to "unresolved" for every label.
"""

import json
import re
import sys
import unicodedata
from dataclasses import dataclass

from . import claude_cli
from .config import CONFIG


# Bump when the prompt or validation changes, so verdicts can be compared across revisions.
PICKER_REV = 2


@dataclass
class Pick:
    label: str
    name: str | None  # None = unresolved
    evidence: str
    confidence: str  # 'high' | 'low'


_SYSTEM = (
    "You identify who a transcript speaker is, using only the supplied snippets "
    "and a closed list of candidate names. Reply with ONLY the JSON object "
    "requested. Prefer \"unresolved\" over a guess."
)

_CLOCK = r"\d{1,2}:\d{2}(?::\d{2})?"
_TS = rf"[\[(]?{_CLOCK}(?:\s*[-–]\s*{_CLOCK})?[\])]?"
_TS_ONLY = re.compile(rf"^{_TS}$")
_BARE_FOLLOW_MAX = 4
_NOTE_LINES_MAX = 5
_NOTE_CHARS_MAX = 400
_CHUNK_SEP = "\n---\n"
_EXAMPLES_MAX = 6
_EXAMPLE_SNIPPET_CHARS = 300
_EXAMPLES_TOTAL_CHARS = 2500


def _norm(s: str) -> str:
    return " ".join(unicodedata.normalize("NFC", s).casefold().split())


def _header_re(label: str) -> re.Pattern:
    return re.compile(
        rf"^\s*(?:{_TS}[\s\-–]*)?{re.escape(unicodedata.normalize('NFC', label))}"
        rf"(?:\s*:\s*|\s+(?={_TS}(?:\s|$))|\s*$)(?P<rest>.*)$",
        re.IGNORECASE,
    )


def extract_snippets(
    transcript: str, labels: list[str], *, per_label: int = 8
) -> dict[str, str]:
    """For each label, up to `per_label` of its turns, each with the line before it."""
    lines = transcript.splitlines()
    # Match on a markup-stripped NFC copy; return the original lines untouched.
    clean = [
        unicodedata.normalize("NFC", re.sub(r"\*\*|__", "", ln)) for ln in lines
    ]
    out: dict[str, str] = {}
    for label in labels:
        pat = _header_re(label)
        keep: list[int] = []
        turns = 0
        for i, ln in enumerate(clean):
            m = pat.match(ln)
            if not m:
                continue
            rest = m.group("rest").strip()
            if turns >= per_label:
                break
            turns += 1
            prev = i - 1
            while prev >= 0 and not lines[prev].strip():
                prev -= 1
            idxs = [prev] if prev >= 0 else []
            idxs.append(i)
            if not rest or _TS_ONLY.match(rest):
                # Bare header: the speech is on the following lines.
                j = i + 1
                while (
                    j < len(lines)
                    and lines[j].strip()
                    and j <= i + _BARE_FOLLOW_MAX
                ):
                    idxs.append(j)
                    j += 1
            keep.extend(idxs)
        chunks: list[list[str]] = []
        last = None
        for idx in sorted(set(keep)):
            if last is not None and idx == last + 1:
                chunks[-1].append(lines[idx])
            else:
                chunks.append([lines[idx]])
            last = idx
        out[label] = _CHUNK_SEP.join("\n".join(c) for c in chunks)
    return out


_EXAMPLE_TOKEN = "[SPEAKER]"
_EXAMPLE_SKIP = ("---", "===", "Candidates:")
_EXAMPLES_HEADER = (
    "Past decisions a person confirmed in other recordings (to show the kind of "
    "evidence that identifies a speaker; they are not evidence about this "
    "transcript, and their names count only if on the candidate list):"
)


def _example_text(ex: dict) -> str | None:
    name, snippet = str(ex.get("name") or "").strip(), str(ex.get("snippet") or "").strip()
    if not name or not snippet:
        return None
    # Labels are arbitrary per recording: "Speaker 1" there is not "Speaker 1" here.
    words = str(ex.get("label") or "").split()
    pat = re.compile(r"(?<!\w)" + r"\s+".join(map(re.escape, words)) + r"(?!\w)", re.IGNORECASE) if words else None
    lines = []
    for line in snippet[:_EXAMPLE_SNIPPET_CHARS].splitlines():
        # Lines that mimic the prompt's own structure could be read as instructions.
        if line.lstrip().startswith(_EXAMPLE_SKIP):
            continue
        lines.append("> " + (pat.sub(_EXAMPLE_TOKEN, line) if pat else line))
    if not lines:
        return None
    return f"--- {_EXAMPLE_TOKEN} was {name}:\n" + "\n".join(lines)


def _examples_block(examples) -> list[str]:
    """Past confirmed decisions, capped by count, per-snippet and total size (header included)."""
    out: list[str] = []
    used = len(_EXAMPLES_HEADER) + 2          # the blank line, the header, and their newlines
    for ex in examples or []:
        if len(out) >= _EXAMPLES_MAX or not isinstance(ex, dict):
            break
        text = _example_text(ex)
        if text is None:
            continue
        if used + len(text) + 1 > _EXAMPLES_TOTAL_CHARS:
            break
        out.append(text)
        used += len(text) + 1
    if not out:
        return []
    return ["", _EXAMPLES_HEADER, *out]


def build_prompt(
    snippets: dict[str, str], candidates: list[str], rolodex_notes: dict[str, str],
    examples: list[dict] | None = None,
) -> str:
    parts = [
        "Identify which person each speaker label refers to.",
        "",
        "The candidate list is CLOSED. Answer for each label with exactly one "
        "candidate name, spelled as listed, or \"unresolved\". Never use a name "
        "that is not on the list.",
        "",
        "Rules:",
        "- Base the answer only on the transcript snippets below.",
        "- Cite a verbatim quote (25 words or fewer) copied from that label's "
        "snippets as evidence. Do not paraphrase.",
        "- Prefer \"unresolved\" when unsure. A wrong name is worse than none.",
        "- Use confidence \"high\" only when the quote directly shows who the "
        "speaker is (for example being addressed or introducing themselves).",
        *_examples_block(examples),
        "",
        "Candidates:",
    ]
    parts += [f"- {c}" for c in candidates]
    notes = {c: rolodex_notes[c] for c in candidates if rolodex_notes.get(c)}
    if notes:
        parts += ["", "Background notes on the candidates (context only, not evidence):"]
        parts += [f"- {c}: {n}" for c, n in notes.items()]
    parts += ["", "Transcript snippets:"]
    for label, text in snippets.items():
        parts += ["", f"=== {label} ===", text]
    parts += [
        "",
        "Output a single JSON object and nothing else, in this form:",
        '{"<label>": {"name": "<exact candidate>"|"unresolved", '
        '"evidence": "<verbatim quote>", "confidence": "high"|"low"}}',
    ]
    return "\n".join(parts)


def _extract_json(raw: str):
    text = (raw or "").strip()
    candidates = [text]
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if fence:
        candidates.append(fence.group(1).strip())
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for c in candidates:
        try:
            data = json.loads(c)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict):
            return data
    return {}


def validate(
    raw_json_text: str, snippets: dict[str, str], candidates: list[str]
) -> list[Pick]:
    """Accept a pick only if high-confidence, an exact candidate, quoted from the
    label's own snippets, and not claimed by another label."""
    try:
        data = _extract_json(raw_json_text)
        by_key = {_norm(str(k)): v for k, v in data.items()}
        canon = {_norm(c): c for c in candidates}
        accepted: dict[str, Pick] = {}
        for label, snippet in snippets.items():
            entry = by_key.get(_norm(label))
            if not isinstance(entry, dict):
                continue
            name, evidence = entry.get("name"), entry.get("evidence")
            if (
                entry.get("confidence") != "high"
                or not isinstance(name, str)
                or not isinstance(evidence, str)
            ):
                continue
            chosen = canon.get(_norm(name))
            ev = _norm(evidence)
            if chosen is None or not ev or ev not in _norm(snippet):
                continue
            accepted[label] = Pick(label, chosen, evidence, "high")
        counts: dict[str, int] = {}
        for p in accepted.values():
            counts[p.name] = counts.get(p.name, 0) + 1
        return [
            accepted[label]
            if label in accepted and counts[accepted[label].name] == 1
            else Pick(label, None, "", "low")
            for label in snippets
        ]
    except Exception:
        return [Pick(label, None, "", "low") for label in snippets]


def _notes_for(candidates: list[str], rolodex_text: str) -> dict[str, str]:
    if not rolodex_text:
        return {}
    lines = [ln.strip() for ln in rolodex_text.splitlines() if ln.strip()]
    notes: dict[str, str] = {}
    for cand in candidates:
        key = _norm(cand)
        hits = [ln[:_NOTE_CHARS_MAX] for ln in lines if key in _norm(ln)]
        if hits:
            notes[cand] = " / ".join(hits[:_NOTE_LINES_MAX])
    return notes


def pick_speakers(
    transcript: str,
    labels: list[str],
    candidates: list[str],
    *,
    rolodex_text: str = "",
    model: str | None = None,
    examples: list[dict] | None = None,
) -> list[Pick]:
    """Never raises; makes no LLM call when there is nothing to ground a pick on."""
    snippets = extract_snippets(transcript, labels)
    unresolved = [Pick(label, None, "", "low") for label in labels]
    present = {k: v for k, v in snippets.items() if v}
    if not candidates or not present:
        return unresolved
    try:
        data = claude_cli.run_claude_p(
            build_prompt(present, candidates, _notes_for(candidates, rolodex_text), examples),
            model=model or CONFIG.classifier_model,
            system=_SYSTEM,
            timeout=120,
        )
        raw = claude_cli.result_text(data)
    except Exception as e:
        # Type only — the exception text can echo transcript content.
        print(
            f"  [speaker_pick] call failed ({type(e).__name__}); leaving unresolved",
            file=sys.stderr,
        )
        return unresolved
    by_label = {p.label: p for p in validate(raw, present, candidates)}
    return [by_label.get(label, p) for label, p in zip(labels, unresolved)]
