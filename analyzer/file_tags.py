"""Sidecar tag store: ``Workcall/file-tags.json``, keyed by ``analysis_id``.

The id is derived from the manifest key (the source filename in ``.processed.json``),
so it survives renames of the analyzed output. Records carry human/UI overrides:

    {"scope": str|None, "tags": [str], "speakers": {str: str}, "updated_at": ISO-8601}

Only the UI and backfill write; the pipeline only reads, so ``load``/``get`` never
raise. ``set`` is the opposite: it refuses to touch a file it cannot parse, because
the sidecar is hand-editable and must never be silently clobbered.
"""

import copy
import hashlib
import json
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from .config import CONFIG
from .filesystem import write_text

SCOPES = frozenset({"siemens", "internal", "other-client", "personal"})
_FIELDS = frozenset({"scope", "tags", "speakers"})


def analysis_id(manifest_key: str) -> str:
    # NFC first: macOS returns NFD filenames while Drive stores NFC, and the
    # same accented name must hash to the same id on both sides.
    normalized = unicodedata.normalize("NFC", manifest_key)
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:12]


class TagStoreUnreadable(RuntimeError):
    """The sidecar exists (or may exist) but could not be read or parsed."""


def _read() -> tuple[dict, str | None]:
    """Return (data, error). A missing file is ({}, None); unreadable is ({}, reason)."""
    path = CONFIG.file_tags_path
    # Not Path.exists(): it maps some stat errors to "missing". Only a genuine
    # ENOENT means "no store"; anything else (EDEADLK from Drive's File
    # Provider, EACCES, a directory in the way) is an unreadable store.
    try:
        path.stat()
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as e:
        return {}, f"{type(e).__name__}: {e}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return {}, f"{type(e).__name__}: {e}"
    if not isinstance(data, dict):
        return {}, f"expected a JSON object, got {type(data).__name__}"
    return data, None


def load() -> dict:
    """Lenient: an unreadable store is treated as empty. For display callers only."""
    data, err = _read()
    if err:
        print(f"WARNING: ignoring file-tags store {CONFIG.file_tags_path}: {err}", file=sys.stderr)
    return data


def load_strict() -> dict:
    """Like ``load`` but raises TagStoreUnreadable instead of returning {} on error.

    Scope gates use this: treating an unreadable store as empty would silently
    drop a manual ``personal`` tag and let the item through.
    """
    data, err = _read()
    if err:
        raise TagStoreUnreadable(f"file-tags store {CONFIG.file_tags_path} unreadable: {err}")
    return data


def _with_defaults(record) -> dict:
    rec = copy.deepcopy(record) if isinstance(record, dict) else {}
    rec.setdefault("scope", None)
    rec.setdefault("tags", [])
    rec.setdefault("speakers", {})
    return rec


def get(aid: str) -> dict:
    return _with_defaults(load().get(aid))


def _validate(fields: dict) -> None:
    # The module-level set() shadows the builtin here, hence no set(...) calls.
    unknown = fields.keys() - _FIELDS
    if unknown:
        raise ValueError(f"unknown field(s): {sorted(unknown)}")
    if "scope" in fields:
        scope = fields["scope"]
        if scope is not None and not (isinstance(scope, str) and scope in SCOPES):
            raise ValueError(f"scope must be None or one of {sorted(SCOPES)}, got {scope!r}")
    if "tags" in fields:
        tags = fields["tags"]
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise ValueError("tags must be a list of str")
    if "speakers" in fields:
        sp = fields["speakers"]
        if not isinstance(sp, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in sp.items()
        ):
            raise ValueError("speakers must be a dict[str, str]")


def set(aid: str, **fields) -> dict:  # noqa: A001 - public API name per the store contract
    """Merge ``fields`` into the record for ``aid`` and persist; return the record.

    Merge is per top-level field: ``scope=None`` clears the scope, while ``tags``
    and ``speakers`` REPLACE the stored value wholesale (no element-level merge).
    Keys already in the stored record that this module doesn't know are kept.
    Raises ValueError on invalid input and RuntimeError if the existing file is
    unparseable (it is left untouched).
    """
    _validate(fields)
    data, err = _read()
    if err:
        raise RuntimeError(
            f"refusing to overwrite unreadable file-tags store {CONFIG.file_tags_path}: {err}"
        )
    existing = data.get(aid)
    if existing is not None and not isinstance(existing, dict):
        raise RuntimeError(
            f"refusing to overwrite non-object record {aid!r} in {CONFIG.file_tags_path}"
        )
    record = _with_defaults(existing)
    record.update(copy.deepcopy(fields))
    record["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    data[aid] = record
    write_text(
        CONFIG.file_tags_path,
        json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
    )
    return copy.deepcopy(record)


# --- manual tags ---------------------------------------------------------------

# Derived tags (person:/type:/program:/scope:) are computed by the UI at render
# time; a manual tag in one of these namespaces would be indistinguishable.
RESERVED_TAG_NAMESPACES = frozenset({"person", "type", "program", "scope"})
MAX_TAG_LEN = 40
MAX_TAGS = 20
_TAG_WS = re.compile(r"\s+")


def normalize_tag(raw) -> str:
    """Canonical manual tag: lowercase, whitespace runs -> '-', 1..40 chars.

    Raises ValueError for empty/overlong input, commas (the UI's wire format is
    comma-separated), and reserved derived-tag namespaces.
    """
    if not isinstance(raw, str):
        raise ValueError(f"tag must be a string, got {type(raw).__name__}")
    tag = _TAG_WS.sub("-", raw.strip().lower())
    if not tag:
        raise ValueError("tag must not be empty")
    if len(tag) > MAX_TAG_LEN:
        raise ValueError(f"tag {tag[:MAX_TAG_LEN]}… is longer than {MAX_TAG_LEN} characters")
    if "," in tag:
        raise ValueError(f"tag {tag!r} must not contain a comma")
    if ":" in tag and tag.split(":", 1)[0] in RESERVED_TAG_NAMESPACES:
        raise ValueError(f"tag {tag!r} uses a reserved namespace ({tag.split(':', 1)[0]}:)")
    return tag


def normalize_tags(value) -> list[str]:
    """Normalize a comma-separated string or a list; dedupe (first seen wins), max 20."""
    if isinstance(value, str):
        parts = [p for p in value.split(",") if p.strip()]
    elif isinstance(value, list):
        parts = value
    else:
        raise ValueError(f"tags must be a string or list, got {type(value).__name__}")
    out: list[str] = []
    for part in parts:
        tag = normalize_tag(part)
        if tag not in out:
            out.append(tag)
    if len(out) > MAX_TAGS:
        raise ValueError(f"at most {MAX_TAGS} tags per file (got {len(out)})")
    return out


def vocabulary(tags: dict, exclude_aids=()) -> list[str]:
    """Sorted unique manual tags across the store, skipping ``exclude_aids``.

    The store is hand-editable, so malformed records/entries are ignored.
    """
    if not isinstance(tags, dict):
        return []
    skip = frozenset(exclude_aids)
    found = {
        t.strip()
        for aid, rec in tags.items()
        if aid not in skip and isinstance(rec, dict) and isinstance(rec.get("tags"), list)
        for t in rec["tags"]
        if isinstance(t, str) and t.strip()
    }
    return sorted(found)


# --- scope resolution ----------------------------------------------------------

_HEAD_CHARS = 16384  # frontmatter opens within 10 lines and closes within 80
_PERSONAL_DIR = "_Personal"


def _as_str(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def rules_scope(meta: dict, path=None) -> str | None:
    """Return "internal" when deterministic rules say so, else None (never another value).

    Internal means: a manual ``_admin`` program override, an admin-title keyword,
    or a practice-team title / practice-team 1:1. ``workstream: internal`` on its
    own is NOT enough (the model uses it for real program syncs), and neither is a
    practice-team participant in a non-1:1 meeting. A workstream in ``_ADMIN_WS``
    therefore only matters when a title/1:1 rule already holds, which makes it
    redundant with those rules; it is deliberately not a separate trigger.
    """
    # Lazy: identity imports file_tags, and these modules pull in the pipeline.
    from . import program_pulse, synthesize

    meta = meta if isinstance(meta, dict) else {}
    p = Path(path) if path is not None and str(path) != "" else None
    name = p.name if p is not None else ""

    if name and program_pulse._load_overrides().get(name) == program_pulse._ADMIN_PROGRAM:
        return "internal"

    title = _as_str(meta.get("title"))
    if not title and name:
        title = program_pulse._TITLE_STRIP.sub("", p.stem).strip()
    if program_pulse._ADMIN_TITLE_KW.search(title):
        return "internal"

    # Same predicate as synthesize._is_practice_one_on_one, over parsed meta:
    # practice-team name in the title/filename, or a 1:1 whose participants include them.
    if synthesize._TAYO_RE.search(name) or synthesize._TAYO_RE.search(title):
        return "internal"
    meeting_type = meta.get("meeting_type")
    if meeting_type == 61:  # YAML 1.1 reads an unquoted `1:1` as base-60 int 61
        meeting_type = "1:1"
    participants = meta.get("participants")
    if isinstance(participants, (list, tuple)):
        participants = ", ".join(str(x) for x in participants)
    if (
        _as_str(meeting_type).lower() in synthesize._ONE_ON_ONE_TYPES
        and isinstance(participants, str)
        and synthesize._TAYO_RE.search(participants)
    ):
        return "internal"
    return None


def _read_head(path) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            return fh.read(_HEAD_CHARS)
    except (OSError, ValueError, TypeError):
        return ""


_SCOPE_LINE = re.compile(r"""^\s*scope:\s*['"]?([\w-]+)""", re.IGNORECASE | re.MULTILINE)
_NO_BLOCK_HEAD_LINES = 40


def _salvage_scope(text: str) -> str | None:
    """Regex-read `scope:` when the frontmatter block didn't parse (or is absent).

    Scans the block when one exists (YAML-hostile titles break the parse but
    not the scope line), else the first ~40 lines. Any `personal` token wins so
    a garbled block fails closed.
    """
    from . import frontmatter

    lines = text.splitlines(keepends=True)
    block = frontmatter.find_block(text)
    if block is not None:
        region = "".join(lines[block[0] + 1 : block[1]])
    else:
        region = "".join(lines[:_NO_BLOCK_HEAD_LINES])
    found = [t.lower() for t in _SCOPE_LINE.findall(region)]
    if "personal" in found:
        return "personal"
    return next((t for t in found if t in SCOPES), None)


def manual_scope(record) -> str | None:
    """A sidecar record's scope, normalized (the file is hand-editable); unknown -> None."""
    scope = record.get("scope") if isinstance(record, dict) else None
    if isinstance(scope, str):
        scope = scope.strip().lower()
        if scope in SCOPES:
            return scope
    return None


_manifest_index_cache: tuple[tuple, dict] | None = None


def load_manifest_index() -> dict:
    """Map analyzed output filename (NFC) -> manifest key. Never raises.

    Lets a file whose frontmatter was never stamped (no analysis_id/source_file)
    still be matched to its sidecar record. Cached on the manifest's
    (path, mtime, size) so per-file callers don't re-parse a large manifest.
    """
    global _manifest_index_cache
    from . import manifest

    path = manifest.CONFIG.manifest_path
    try:
        st = path.stat()
    except (OSError, ValueError):
        return {}
    stamp = (str(path), st.st_mtime_ns, st.st_size)
    if _manifest_index_cache is not None and _manifest_index_cache[0] == stamp:
        return _manifest_index_cache[1]
    try:
        data = manifest.load()
    except (OSError, ValueError):
        return {}
    index = {}
    if isinstance(data, dict):
        for key, entry in data.items():
            if manifest.is_superseded_key(key):
                continue
            out = entry.get("output_filename") if isinstance(entry, dict) else None
            if isinstance(out, str) and out:
                index[unicodedata.normalize("NFC", out)] = key
    _manifest_index_cache = (stamp, index)
    return index


def scope_resolution(
    path,
    *,
    text: str | None = None,
    tags: dict | None = None,
    manifest_index: dict | None = None,
) -> tuple[str, str]:
    """Return (scope, source); source is path|manual|model|rules|default. Never raises.

    First match wins: a ``_Personal`` path part, a manual sidecar scope, the
    model's frontmatter ``scope``, deterministic rules, then "siemens".
    ``manifest_index`` (from ``load_manifest_index()``) is only consulted for files
    with no identity stamp; ``None`` loads it lazily.
    """
    from . import frontmatter

    p = Path(path) if path is not None and str(path) != "" else None
    if p is not None and _PERSONAL_DIR in p.parts:
        return "personal", "path"

    if text is None:
        text = _read_head(p) if p is not None else ""
    meta = frontmatter.parse(text)[0]

    aid = _as_str(meta.get("analysis_id"))
    if not aid:
        src = _as_str(meta.get("source_file"))
        aid = analysis_id(src) if src else ""
    if not aid and p is not None:
        index = load_manifest_index() if manifest_index is None else manifest_index
        key = index.get(unicodedata.normalize("NFC", p.name))
        aid = analysis_id(key) if isinstance(key, str) and key else ""
    if aid:
        manual = manual_scope((load() if tags is None else tags).get(aid))
        if manual is not None:
            return manual, "manual"

    model = _as_str(meta.get("scope")).lower()
    if model in SCOPES:
        return model, "model"
    if not meta:
        salvaged = _salvage_scope(text)
        if salvaged is not None:
            return salvaged, "model"

    rules = rules_scope(meta, p)
    if rules is not None:
        return rules, "rules"
    return "siemens", "default"


def scope_of(path, *, text: str | None = None, tags: dict | None = None) -> str:
    return scope_resolution(path, text=text, tags=tags)[0]
