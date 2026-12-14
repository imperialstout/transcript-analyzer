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
import sys
import unicodedata
from datetime import datetime, timezone

from .config import CONFIG
from .filesystem import write_text

SCOPES = frozenset({"siemens", "internal", "other-client", "personal"})
_FIELDS = frozenset({"scope", "tags", "speakers"})


def analysis_id(manifest_key: str) -> str:
    # NFC first: macOS returns NFD filenames while Drive stores NFC, and the
    # same accented name must hash to the same id on both sides.
    normalized = unicodedata.normalize("NFC", manifest_key)
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:12]


def _read() -> tuple[dict, str | None]:
    """Return (data, error). A missing file is ({}, None); unreadable is ({}, reason)."""
    path = CONFIG.file_tags_path
    if not path.exists():
        return {}, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return {}, f"{type(e).__name__}: {e}"
    if not isinstance(data, dict):
        return {}, f"expected a JSON object, got {type(data).__name__}"
    return data, None


def load() -> dict:
    data, err = _read()
    if err:
        print(f"WARNING: ignoring file-tags store {CONFIG.file_tags_path}: {err}", file=sys.stderr)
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
