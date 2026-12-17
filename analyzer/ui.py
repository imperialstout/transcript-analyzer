"""Minimal web dashboard for transcript-analyzer.

Usage:
    python -m analyzer ui              # default port 7070
    python -m analyzer ui --port 7071

Routes:
    GET  /          → status page (analyzed files + costs)
    POST /synthesize  → run daily or weekly synthesis
    GET  /settings   → settings form
    POST /settings   → save settings to ~/.config/transcript-analyzer/.env
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import paths

_ENV_PATH = Path("~/.config/transcript-analyzer/.env").expanduser()
_LOG_PATH = Path("~/Library/Logs/transcript-analyzer.log").expanduser()
_PROGRAM_OVERRIDES_PATH = paths.state_dir() / "program-overrides.json"


_backup_mod = None
_backup_mod_lock = threading.Lock()


def _backup_module():
    """bin/backup_state.py, loaded once (bin scripts are not a package). The startup thread and
    a settings-page click can race to the first load."""
    global _backup_mod
    with _backup_mod_lock:
        if _backup_mod is None:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "_ta_backup_state", Path(__file__).resolve().parent.parent / "bin" / "backup_state.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _backup_mod = mod
        return _backup_mod


def _startup_backup() -> None:
    """Throttled snapshot at UI start; runs on a thread and can never block or break startup."""
    try:
        _backup_module().run_backup(force=False)
    except Exception:
        pass


def _load_program_overrides() -> dict:
    try:
        if _PROGRAM_OVERRIDES_PATH.exists():
            return json.loads(_PROGRAM_OVERRIDES_PATH.read_text())
    except Exception:
        pass
    return {}


def _save_program_override(output_filename: str, program_key: str) -> None:
    overrides = _load_program_overrides()
    if program_key:
        overrides[output_filename] = program_key
    else:
        overrides.pop(output_filename, None)
    _PROGRAM_OVERRIDES_PATH.parent.mkdir(parents=True, exist_ok=True)
    _PROGRAM_OVERRIDES_PATH.write_text(json.dumps(overrides, indent=2))

# Env vars the settings page exposes.  Tuple of (key, label, kind, description).
# kind: "text" | "url" | "toggle"
_SETTINGS_FIELDS = [
    ("SHARED_FOLDER_URL", "Shared meeting files URL", "url",
     "Link to the shared Drive / SharePoint folder where you upload shareable docs."),
    ("ROLODEX_PATH", "People rolodex path", "text",
     "Absolute path to 04_people_rolodex.md (leave blank to use Drive default)."),
    ("VOCABULARY_PATH", "Term glossary path", "text",
     "Absolute path to 05_vocabulary.md (leave blank to use Drive default)."),
    ("SHAREABLE_PASS", "Enable shareable redaction pass", "toggle",
     "Generate a redacted [SHAREABLE] sibling for every analysis."),
    ("PLAUD_ENABLED", "Enable Plaud sync", "toggle",
     "Automatically pull recent Plaud recordings into the inbox on each Run Analysis. Requires `plaud login` once."),
    ("PLAUD_DAYS", "Plaud pull window (days)", "text",
     "How many days back to look for new Plaud recordings (default: 1). Increase for catch-up after time away."),
    ("PLAUD_BIN", "Plaud CLI path", "text",
     "Path to the plaud binary (default: plaud). Set if it's not on PATH, e.g. /usr/local/bin/plaud."),
    ("BACKEND", "Execution backend", "text",
     "claude-cli (default, uses your Code seat) or api (uses ANTHROPIC_API_KEY)."),
    ("MODEL_OVERRIDE", "Model override", "text",
     "Force a specific model for all analysis runs (e.g. claude-opus-4-7). Leave blank for per-category defaults."),
]

# Background job state (simple — only one synthesis can run at a time).
_job_lock = threading.Lock()
_job: dict | None = None  # {"mode": str, "output": str, "done": bool, "returncode": int|None, "new_count": int}

# argv for the /restart self-re-exec, set by main(). We can't trust the live
# sys.argv: by the time a route fires, __main__.py has already stripped the "ui"
# subcommand and sys.argv[0] points at __main__.py — re-execing that would launch
# an analysis run, not the UI. main() reconstructs the real `-m analyzer ui` form.
_REEXEC_ARGV: list[str] = []

# Ambient warning state — set by the most recent _render() call so the
# indicator survives across pages without re-querying on every request.
_last_render_warnings: list[str] = []


def _load_env_file() -> dict[str, str]:
    vals: dict[str, str] = {}
    if not _ENV_PATH.exists():
        return vals
    for raw in _ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            k, _, v = line.partition("=")
            vals[k.strip()] = v.strip()
    return vals


def _save_env_key(key: str, value: str) -> None:
    """Write / update a single key in the env file, preserving comments."""
    _ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    lines = _ENV_PATH.read_text(encoding="utf-8").splitlines(keepends=True) if _ENV_PATH.exists() else []
    new_line = f"{key}={value}\n"
    found = False
    for i, raw in enumerate(lines):
        stripped = raw.strip()
        if stripped.startswith(f"{key}=") or (
            stripped.startswith("#") and stripped.lstrip("#").strip().startswith(f"{key}=")
        ):
            lines[i] = new_line
            found = True
            break
    if not found:
        lines.append(new_line)
    _ENV_PATH.write_text("".join(lines), encoding="utf-8")


def _run_job(cmd: list[str], mode: str) -> None:
    """Run a subprocess for a UI-triggered job, streaming output two ways.

    Updates the in-memory ``_job["output"]`` line-by-line so the dashboard's
    poller shows live progress, and tees the same lines into the rolling log
    (``transcript-analyzer.log``) in the same ``----- <iso> ----- … exit=N``
    frame ``bin/analyze.sh`` writes, so UI runs are forensically visible
    alongside scheduled runs. ``python -u`` keeps the child's stdout unbuffered
    so progress arrives as it happens rather than all at once on exit.
    """
    global _job
    from datetime import datetime as _dt
    label = _MODE_LABELS.get(mode, mode)

    # Snapshot manifest size before the run so we can report how many new files landed.
    _manifest_size_before = 0
    if mode == "analysis":
        try:
            from .manifest import load as _load_manifest
            _manifest_size_before = len(_load_manifest())
        except Exception:
            pass

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        cwd=str(Path(__file__).parent.parent),
    )
    with _job_lock:
        if _job is not None:
            _job["proc"] = proc
    buf: list[str] = []
    log = None
    try:
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        log = _LOG_PATH.open("a", encoding="utf-8")
        log.write(f"----- {_dt.now().isoformat(timespec='seconds')} ----- (UI: {label})\n")
        log.flush()
    except Exception:
        log = None  # logging is best-effort; never block the job on it
    for line in proc.stdout:
        buf.append(line)
        with _job_lock:
            _job["output"] = "".join(buf)
        if log is not None:
            try:
                log.write(line)
                log.flush()
            except Exception:
                log = None
    proc.wait()
    if log is not None:
        try:
            log.write(f"exit={proc.returncode}\n")
            log.close()
        except Exception:
            pass
    new_count = 0
    if mode == "analysis" and proc.returncode == 0 and _manifest_size_before > 0:
        try:
            from .manifest import load as _load_manifest
            new_count = max(0, len(_load_manifest()) - _manifest_size_before)
        except Exception:
            pass

    with _job_lock:
        _job["done"] = True
        _job["returncode"] = proc.returncode
        _job["new_count"] = new_count


_SYNTHESIS_TAGS = ("[DAILY PULSE]", "[SLACK DELTA]", "[WEEKLY SUMMARY]")

_MODE_LABELS = {
    "daily": "Daily Pulse synthesis",
    "weekly": "Weekly Delta synthesis",
    "career": "Career Trajectory review",
    "catch-up": "catch-up (one pulse per backlog day)",
    "timecard": "Weekly Timecard compilation",
    "program-pulse": "Program Pulse sweep",
    "analysis": "transcript analysis",
    "speakers-scan": "speaker review scan",
}


def _index_files(
    *roots: Path, skip_dirs: tuple[str, ...] = (), skip_top: tuple[str, ...] = ()
) -> dict[str, Path]:
    """Map NFC-normalized filename -> path across each root and its subfolders.

    One walk replaces a per-row search; NFC-normalizing both sides absorbs the
    macOS NFD / Drive NFC filename mismatch. First root wins on collisions.
    Subfolders named in ``skip_dirs`` are not descended into at any depth;
    ``skip_top`` skips only direct children of a root (supersede moves land in
    ``<root>/_Superseded``, while a legacy ``_Archive/_Superseded`` stays visible).
    """
    import os as _os
    import unicodedata
    idx: dict[str, Path] = {}
    for root in roots:
        for _dir, _dirs, _files in _os.walk(root):
            top = Path(_dir) == Path(root)
            _dirs[:] = [d for d in _dirs if d not in skip_dirs and not (top and d in skip_top)]
            for f in _files:
                idx.setdefault(unicodedata.normalize("NFC", f), Path(_dir) / f)
    return idx


_HEAD_BYTES = 4096
# str(path) -> (mtime, participants). The /files page lists ~860 rows, so each
# analysis head is read once per mtime rather than on every page load.
_PARTICIPANTS_CACHE: dict[str, tuple[float, str]] = {}


def _read_head(path: Path) -> str:
    with open(path, "rb") as fh:
        return fh.read(_HEAD_BYTES).decode("utf-8", errors="ignore")


def _participants_for(path: Path | str) -> str:
    """Comma-joined `participants:` from the analysis frontmatter, '' on any failure."""
    from . import frontmatter
    key = str(path)
    try:
        mtime = os.stat(key).st_mtime
        cached = _PARTICIPANTS_CACHE.get(key)
        if cached and cached[0] == mtime:
            return cached[1]
        meta, _ = frontmatter.parse(_read_head(Path(key)))
        raw = meta.get("participants")
        if isinstance(raw, (list, tuple)):
            value = ", ".join(str(p).strip() for p in raw if p is not None and str(p).strip())
        elif raw is None:
            value = ""
        else:
            value = str(raw).strip()
    except Exception:
        return ""
    _PARTICIPANTS_CACHE[key] = (mtime, value)
    return value


_PERIOD_CACHE: dict[str, tuple[float, tuple[str, str]]] = {}


def _period_badge_for(path: Path | str) -> tuple[str, str]:
    """(range label, period_source) for a multi-day covered range, ('', '') otherwise."""
    from . import frontmatter, period
    key = str(path)
    try:
        mtime = os.stat(key).st_mtime
        cached = _PERIOD_CACHE.get(key)
        if cached and cached[0] == mtime:
            return cached[1]
        meta, _ = frontmatter.parse(_read_head(Path(key)))
        value = ("", "")
        if meta.get("period_start") and meta.get("period_end"):
            rng = period.period_of(meta, None)
            source = str(meta.get("period_source") or "")
            if rng and (rng[0] != rng[1] or source == "explicit"):
                value = (period.format_range(*rng), source)
    except Exception:
        return ("", "")
    _PERIOD_CACHE[key] = (mtime, value)
    return value


_MEETING_TYPE_CACHE: dict[str, tuple[float, str]] = {}


def _meeting_type_for(path: Path | str) -> str:
    """`meeting_type:` from the analysis frontmatter, '' on any failure."""
    from . import frontmatter
    key = str(path)
    try:
        mtime = os.stat(key).st_mtime
        cached = _MEETING_TYPE_CACHE.get(key)
        if cached and cached[0] == mtime:
            return cached[1]
        raw = frontmatter.parse(_read_head(Path(key)))[0].get("meeting_type")
        if raw == 61:  # YAML 1.1 reads an unquoted `1:1` as base-60 int 61
            raw = "1:1"
        value = str(raw).strip() if raw is not None else ""
    except Exception:
        return ""
    _MEETING_TYPE_CACHE[key] = (mtime, value)
    return value


_SLUG_RE = re.compile(r"[\W_]+")


def _slug(text: str) -> str:
    return _SLUG_RE.sub("-", text.lower()).strip("-")


def _derived_tags(row: dict, meeting_type: str) -> list[str]:
    """Render-time tags (never stored): person:/type:/program:/scope: tokens for the filter."""
    out: list[str] = []
    for name in (row.get("participants") or "").split(","):
        slug = _slug(name)
        if slug and f"person:{slug}" not in out:
            out.append(f"person:{slug}")
    mt = _slug(meeting_type or "")
    if mt:
        out.append(f"type:{mt}")
    if row.get("program"):
        out.append(f"program:{row['program']}")
    if row.get("scope"):
        out.append(f"scope:{row['scope']}")
    return out


def _is_archived(path: Path | str) -> bool:
    return "_Archive" in Path(path).parts


def _analyzed_files() -> list[dict]:
    import unicodedata
    from .config import CONFIG
    from .file_tags import analysis_id
    from .filesystem import PERSONAL_DIR, SUPERSEDED_DIR
    from .manifest import is_superseded_key
    from .manifest import load as load_manifest
    from .program_pulse import classify_program
    manifest = load_manifest()
    overrides = _load_program_overrides()
    rows = []
    analyzed_idx = _index_files(CONFIG.analyzed_path, skip_top=(SUPERSEDED_DIR,))
    # Quarantined raw sources never get a transcript link, in any view.
    source_idx = _index_files(
        CONFIG.processed_path, CONFIG.notes_processed_path, CONFIG.docs_processed_path,
        skip_dirs=(PERSONAL_DIR,), skip_top=(SUPERSEDED_DIR,),
    )
    for src, entry in sorted(manifest.items(), key=lambda x: x[1].get("analyzed_at", ""), reverse=True):
        if src.startswith("plaud:") or is_superseded_key(src):
            continue
        output = entry.get("output_filename", "")
        # Compute program: override wins, else classify from the Analyzed/ file
        program = overrides.get(output, "")
        program_admin = False
        out_path = analyzed_idx.get(unicodedata.normalize("NFC", output)) if output else None
        period_label, period_source = _period_badge_for(out_path) if out_path else ("", "")
        src_path = source_idx.get(unicodedata.normalize("NFC", src))
        if not program and out_path:
            try:
                program = classify_program(out_path)
                if program == "_admin":
                    program = ""
                    program_admin = True
            except Exception:
                program = ""
        rows.append({
            "source": src,
            "aid": analysis_id(src),
            "output": output,
            "output_path": str(out_path) if out_path else "",
            "archived": _is_archived(out_path) if out_path else False,
            "participants": _participants_for(out_path) if out_path else "",
            "period_label": period_label,
            "period_source": period_source,
            "source_path": str(src_path) if src_path else "",
            "shareable": entry.get("shareable_filename", ""),
            "category": entry.get("category") or entry.get("prompt_key", ""),
            "model": entry.get("model", ""),
            "cost": entry.get("cost_usd", 0.0),
            "analyzed_at": entry.get("analyzed_at", ""),
            "duration": entry.get("duration_seconds", 0),
            "mode": entry.get("mode", "transcript"),
            "program": program,
            "program_admin": program_admin,
            "program_overridden": output in overrides,
        })

    # Synthesis outputs are now recorded in the manifest (new runs). Fall back to
    # scanning Analyzed/ for older files not yet in the manifest.
    manifest_keys = set(manifest.keys())
    try:
        import os
        from datetime import datetime as _dt
        analyzed_path = CONFIG.analyzed_path
        for fname in sorted(os.listdir(analyzed_path), reverse=True):
            if not any(tag in fname for tag in _SYNTHESIS_TAGS):
                continue
            if fname in manifest_keys:
                continue  # already covered by the manifest loop above
            fpath = analyzed_path / fname
            if fpath.is_dir():
                continue
            mtime = fpath.stat().st_mtime
            analyzed_at = _dt.fromtimestamp(mtime).strftime("%Y-%m-%dT%H:%M:%S")
            if "[DAILY PULSE]" in fname:
                category = "pulse"
            elif "[SLACK DELTA]" in fname:
                category = "delta"
            else:
                category = "synthesis"
            rows.append({
                "source": fname,
                "aid": "",
                "output": fname,
                "output_path": str(fpath),
                "archived": False,
                "participants": "",
                "source_path": "",
                "shareable": "",
                "category": category,
                "model": "",
                "cost": 0.0,
                "analyzed_at": analyzed_at,
                "duration": 0,
                "mode": "synthesis",
            })
    except Exception:
        pass

    rows.sort(key=lambda r: r.get("analyzed_at", ""), reverse=True)
    return rows


_FILES_LOCS = ("root", "archived", "all")
_FILES_SCOPES = ("all", "siemens", "nonsiemens", "personal")
_NONSIEMENS_SCOPES = frozenset({"internal", "other-client"})


def _norm_files_loc(value) -> str:
    return value if value in _FILES_LOCS else "all"


def _norm_files_scope(value) -> str:
    return value if value in _FILES_SCOPES else "all"


def _files_filter_args(source) -> dict:
    """Non-default ?loc= / ?scope= from a request mapping, for redirects back to /files."""
    out = {}
    loc = _norm_files_loc(source.get("loc"))
    scope = _norm_files_scope(source.get("scope"))
    if loc != "all":
        out["loc"] = loc
    if scope != "all":
        out["scope"] = scope
    return out


def _annotate_scope(rows: list[dict]) -> list[dict]:
    """Add scope / scope_source / tags / derived_tags to each row; the sidecar is read once.

    Rows with no analysis file (or synthesis outputs) have no meaningful scope
    and get "" so they never show a misleading default badge. They also get no
    tags: without a resolved scope nothing proves the item isn't personal.
    """
    from . import file_tags
    tags = file_tags.load()
    for r in rows:
        if r.get("output_path") and r.get("mode") != "synthesis":
            r["scope"], r["scope_source"] = file_tags.scope_resolution(r["output_path"], tags=tags)
            rec = tags.get(r.get("aid"))
            manual = rec.get("tags") if isinstance(rec, dict) else None
            # Hand-editable store: drop non-string / blank entries rather than fail the page.
            r["tags"] = [t for t in manual if isinstance(t, str) and t.strip()] if isinstance(manual, list) else []
            r["derived_tags"] = _derived_tags(r, _meeting_type_for(r["output_path"]))
        else:
            r["scope"], r["scope_source"] = "", ""
            r["tags"], r["derived_tags"] = [], []
    return rows


def _tag_vocabulary(rows: list[dict]) -> list[str]:
    """Manual tags for the editor's datalist, only from annotated rows proven non-personal.

    Built from the rows rather than the raw store so personal items and orphaned
    sidecar records never leak into suggestions.
    """
    from . import file_tags
    return file_tags.vocabulary({
        r["aid"]: {"tags": r["tags"]}
        for r in rows
        if r.get("aid") and r.get("scope") and r["scope"] != "personal" and r.get("tags")
    })


def _scope_matches(scope: str, key: str) -> bool:
    if key == "all":
        return True
    if key == "nonsiemens":
        return scope in _NONSIEMENS_SCOPES
    return scope == key


# Dropdown order; file_tags.SCOPES is an unordered frozenset.
_SCOPE_CHOICES = ("siemens", "internal", "other-client", "personal")
_REDACTED_KEYS = ("aid", "analyzed_at", "archived", "category", "mode", "model", "cost", "scope", "scope_source")


def _redact_row(r: dict) -> dict:
    """A personal row for the mixed view: no title, names, paths, or project."""
    out = {k: r.get(k) for k in _REDACTED_KEYS}
    out.update(source="", output="", output_path="", source_path="", participants="",
               shareable="", program="", program_admin=False, program_overridden=False,
               tags=[], derived_tags=[], redacted=True)
    return out


_DOWNLOAD_KINDS = ("transcript", "analysis")


class DownloadRefused(Exception):
    """Generic not-found; never says whether the item exists or is personal."""


def _safe_basename(name) -> bool:
    return (isinstance(name, str) and name not in ("", ".", "..")
            and "/" not in name and "\\" not in name and "\x00" not in name)


def _contained(path: Path, root: Path) -> bool:
    """`path` resolves (symlinks followed) to a regular file under `root`, outside _Personal."""
    from .filesystem import PERSONAL_DIR
    try:
        real, base = path.resolve(strict=True), root.resolve(strict=True)
        rel = real.relative_to(base)
    except (OSError, ValueError, RuntimeError):
        return False
    return PERSONAL_DIR not in rel.parts and real.is_file()


def _download_target(aid: str, kind: str) -> Path:
    """Resolve (aid, kind) to a file on disk, server-side only.

    Raises DownloadRefused for anything unknown, unsafe or personal, and
    file_tags.TagStoreUnreadable if the sidecar can't be read (a manual
    `personal` tag might be hiding in it).
    """
    import unicodedata
    from . import file_tags
    from .config import CONFIG
    from .filesystem import PERSONAL_DIR, SUPERSEDED_DIR
    from .manifest import is_superseded_key
    from .manifest import load as load_manifest

    if kind not in _DOWNLOAD_KINDS or not aid:
        raise DownloadRefused()
    tags = file_tags.load_strict()
    hit = next(
        ((k, e) for k, e in load_manifest().items()
         if not k.startswith("plaud:") and not is_superseded_key(k)
         and isinstance(e, dict) and file_tags.analysis_id(k) == aid),
        None,
    )
    if hit is None:
        raise DownloadRefused()
    key, entry = hit
    output = entry.get("output_filename")
    if not _safe_basename(output) or not _safe_basename(key):
        raise DownloadRefused()
    if file_tags.manual_scope(tags.get(aid)) == "personal":
        raise DownloadRefused()

    # The analysis decides the item's scope; with no analysis on disk there's
    # nothing to prove it isn't personal, so the transcript is refused too.
    analysis = _index_files(
        CONFIG.analyzed_path, skip_dirs=(PERSONAL_DIR,), skip_top=(SUPERSEDED_DIR,)).get(
        unicodedata.normalize("NFC", output))
    if analysis is None or not _contained(analysis, CONFIG.analyzed_path):
        raise DownloadRefused()
    if file_tags.scope_resolution(analysis, tags=tags)[0] == "personal":
        raise DownloadRefused()
    if kind == "analysis":
        return analysis

    want = unicodedata.normalize("NFC", key)
    for root in (CONFIG.processed_path, CONFIG.notes_processed_path, CONFIG.docs_processed_path):
        src = _index_files(root, skip_dirs=(PERSONAL_DIR,), skip_top=(SUPERSEDED_DIR,)).get(want)
        if src is not None and _contained(src, root):
            return src
    raise DownloadRefused()


def _read_bytes(path: Path) -> bytes:
    """open() with a short retry on EDEADLK (Drive File Provider under launchd)."""
    import errno
    for attempt in range(3):
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except OSError as e:
            if e.errno != errno.EDEADLK or attempt == 2:
                raise
            time.sleep(0.5 * (attempt + 1))
    raise OSError(f"unreadable: {path.name}")


def _attachment_disposition(name: str) -> str:
    """RFC 6266 / 5987: ASCII fallback plus a UTF-8 filename* for non-ASCII names."""
    import unicodedata
    from urllib.parse import quote
    name = unicodedata.normalize("NFC", name)
    fallback = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    fallback = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in fallback) or "download"
    if fallback == name:
        return f'attachment; filename="{name}"'
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


def _loc_matches(archived: bool, loc: str) -> bool:
    return loc == "all" or (loc == "archived") == bool(archived)


def _total_cost(rows: list[dict]) -> float:
    return round(sum(r["cost"] for r in rows), 4)


def _last_analyzed_at(rows: list[dict]) -> tuple[str, str]:
    """Return (formatted timestamp, staleness) for the most recent analyzed_at.

    staleness is '' | 'warn' (>8h) | 'danger' (>24h).
    """
    from datetime import datetime, timezone
    timestamps = [r["analyzed_at"] for r in rows if r.get("analyzed_at")]
    if not timestamps:
        return "", ""
    ts = max(timestamps)
    try:
        dt = datetime.fromisoformat(ts)
        formatted = dt.strftime("%b %-d, %Y %H:%M")
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600
        if age_hours > 24:
            staleness = "danger"
        elif age_hours > 8:
            staleness = "warn"
        else:
            staleness = ""
        return formatted, staleness
    except Exception:
        return ts[:16], ""


def _analyzed_path_url() -> str:
    from .config import CONFIG
    return CONFIG.analyzed_path.as_uri()


def _shared_folder_url() -> str:
    return os.environ.get("SHARED_FOLDER_URL", "") or _load_env_file().get("SHARED_FOLDER_URL", "")


_PAGE_TITLES = {
    "brief-state": "Brief State — Transcript Analyzer",
    "home": "Files — Transcript Analyzer",
    "scope-confirm": "Confirm scope change — Transcript Analyzer",
    "prep": "Meeting Prep — Transcript Analyzer",
    "speakers": "Speakers — Transcript Analyzer",
    "slack-paste": "Slack Paste — Transcript Analyzer",
    "slack-confirm": "Confirm Slack replace — Transcript Analyzer",
    "run": "Run — Transcript Analyzer",
    "settings": "Settings — Transcript Analyzer",
}

_HTML = """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{{ page_title }}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@salesforce-ux/design-system-2@2.0.0/dist/css/bundled/slds2.cosmos.css">
<script>
  (function() {
    var mode = localStorage.getItem('slds-ui-color-mode');
    // Default is now light; only apply dark if explicitly stored
    if (mode === 'dark') document.documentElement.classList.add('slds-color-scheme_dark');
  })();
</script>
<style>
  /* ── App-level reset on top of SLDS ── */
  * { box-sizing: border-box; }
  body { margin: 0; }

  /* ── Scrollbar ── */
  ::-webkit-scrollbar { width: 6px; height: 6px; }
  ::-webkit-scrollbar-track { background: var(--slds-g-color-surface-1, #f3f3f3); }
  ::-webkit-scrollbar-thumb { background: var(--slds-g-color-border-2, #c9c7c5); border-radius: 3px; }
  ::-webkit-scrollbar-thumb:hover { background: var(--slds-g-color-border-3, #aeacab); }

  /* ── Global chrome ── */
  header.ta-header {
    background: var(--slds-g-color-surface-1, #fff);
    border-bottom: 4px solid var(--slds-g-color-brand-2, #0176d3);
    padding: 10px 24px; display: flex; align-items: center; gap: 16px;
    position: sticky; top: 0; z-index: 10;
  }
  header.ta-header h1 {
    font-size: var(--slds-g-font-scale-2, 0.875rem);
    font-weight: 700;
    color: var(--slds-g-color-on-surface-2, #181818);
    white-space: nowrap;
  }
  nav.ta-nav { display: flex; gap: 2px; }
  nav.ta-nav a {
    color: var(--slds-g-color-on-surface-4, #706e6b);
    text-decoration: none;
    font-size: var(--slds-g-font-scale-2, 0.875rem);
    padding: 6px 10px;
    border-radius: var(--slds-g-radius-border-2, 0.25rem);
    transition: color .15s, background .15s;
  }
  nav.ta-nav a:hover, nav.ta-nav a.active {
    color: var(--slds-g-color-on-surface-2, #181818);
    background: var(--slds-g-color-surface-2, #f3f3f3);
  }
  nav.ta-nav a:focus-visible { outline: 2px solid var(--slds-g-color-brand-2, #0176d3); outline-offset: 2px; }

  .ta-content { padding: 24px; max-width: 1400px; }

  /* ── Buttons (ta-* prefix, layered on slds-button) ── */
  .ta-btn {
    display: inline-flex; align-items: center; gap: 6px;
    border-radius: var(--slds-g-radius-border-2, 0.25rem);
    padding: 8px 16px;
    font-size: var(--slds-g-font-scale-2, 0.875rem);
    font-weight: 600; cursor: pointer; text-decoration: none;
    border: none; transition: opacity .15s; white-space: nowrap;
    background: var(--slds-g-color-brand-2, #0176d3); color: #fff;
  }
  .ta-btn:hover { opacity: .85; }
  .ta-btn-secondary {
    background: var(--slds-g-color-surface-1, #fff);
    color: var(--slds-g-color-on-surface-2, #181818);
    border: 1px solid var(--slds-g-color-border-2, #c9c7c5);
  }
  .ta-btn-secondary:hover { background: var(--slds-g-color-surface-2, #f3f3f3); opacity: 1; }
  .ta-btn-destructive {
    background: var(--slds-g-color-error-2, #c23934);
    color: #fff;
    border: none;
  }
  .ta-btn-destructive:hover { background: #a61c17; opacity: 1; }
  .ta-btn-sm { padding: 3px 8px; font-size: 11px; border-radius: var(--slds-g-radius-border-1, 0.125rem); }
  .ta-btn-secondary[aria-pressed="true"] {
    background: var(--slds-g-color-brand-2, #0176d3); color: #fff;
    border-color: var(--slds-g-color-brand-2, #0176d3);
  }
  .ta-btn:focus-visible, .ta-btn-secondary:focus-visible, .ta-btn-destructive:focus-visible {
    outline: 2px solid var(--slds-g-color-brand-2, #0176d3); outline-offset: 2px;
  }

  /* Keep native <button> elements styled consistently */
  button:not([class]) {
    display: inline-flex; align-items: center; gap: 6px;
    border-radius: var(--slds-g-radius-border-2, 0.25rem);
    padding: 8px 16px; font-size: var(--slds-g-font-scale-2, 0.875rem);
    font-weight: 600; cursor: pointer; border: none; white-space: nowrap;
    background: var(--slds-g-color-brand-2, #0176d3); color: #fff; transition: opacity .15s;
  }
  button:not([class]):hover { opacity: .85; }

  /* ── Date input ── */
  input[type=date] {
    background: var(--slds-g-color-surface-1, #fff);
    border: 1px solid var(--slds-g-color-border-2, #c9c7c5);
    border-radius: var(--slds-g-radius-border-1, 0.125rem);
    color: var(--slds-g-color-on-surface-2, #181818);
    font-size: 11px; padding: 3px 6px;
  }
  input[type=date]:focus { outline: none; border-color: var(--slds-g-color-brand-2, #0176d3); }

  /* ── Flash messages ── */
  .ta-flash {
    padding: 10px 16px; border-radius: var(--slds-g-radius-border-2, 0.25rem);
    margin-bottom: 16px; font-size: var(--slds-g-font-scale-2, 0.875rem);
  }
  .ta-flash-ok  { background: #eaf5ec; color: var(--slds-g-color-success-2, #2e844a); border: 1px solid #c2e0c6; }
  .ta-flash-err { background: #fef1f1; color: var(--slds-g-color-error-2, #c23934); border: 1px solid #fac9c9; }

  /* ── Stats strip ── */
  .ta-stats { display: flex; gap: 16px; margin-bottom: 24px; flex-wrap: wrap; }
  .ta-stat {
    background: var(--slds-g-color-surface-1, #fff);
    border: 1px solid var(--slds-g-color-border-1, #e5e5e5);
    border-radius: var(--slds-g-radius-border-3, 0.5rem);
    padding: 14px 20px; min-width: 140px;
  }
  .ta-stat .val { font-size: 22px; font-weight: 700; color: var(--slds-g-color-on-surface-2, #181818); }
  .ta-stat .lbl {
    font-size: 11px; color: var(--slds-g-color-on-surface-4, #706e6b);
    text-transform: uppercase; letter-spacing: .05em; margin-top: 2px;
  }

  /* ── Card ── */
  .ta-card {
    background: var(--slds-g-color-surface-1, #fff);
    border: 1px solid var(--slds-g-color-border-1, #e5e5e5);
    border-radius: var(--slds-g-radius-border-3, 0.5rem);
    padding: 20px; margin-bottom: 20px;
  }
  .ta-card h2 {
    font-size: 11px; font-weight: 700; text-transform: uppercase;
    letter-spacing: .06em; color: var(--slds-g-color-on-surface-4, #706e6b); margin-bottom: 14px;
  }
  .ta-card-inbox {
    background: #fffdf0;
    border-color: var(--slds-g-color-warning-2, #dd7a01);
  }
  .ta-card-inbox h2 { color: var(--slds-g-color-warning-2, #dd7a01); }

  /* ── Action tiers ── */
  .ta-action-tier { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .ta-action-tier + .ta-action-tier {
    margin-top: 10px; padding-top: 10px;
    border-top: 1px solid var(--slds-g-color-border-1, #e5e5e5);
  }
  .ta-action-tier-label {
    font-size: 11px; font-weight: 700; text-transform: uppercase;
    letter-spacing: .07em; color: var(--slds-g-color-on-surface-4, #706e6b); margin-right: 4px;
  }
  .ta-action-group { display: flex; align-items: center; gap: 6px; }
  .ta-action-date-hint { font-size: 11px; color: var(--slds-g-color-on-surface-4, #706e6b); }

  /* ── Table ── */
  table { width: 100%; border-collapse: collapse; font-size: var(--slds-g-font-scale-2, 0.875rem); }
  th {
    text-align: left; color: var(--slds-g-color-on-surface-4, #706e6b);
    font-size: 11px; text-transform: uppercase; letter-spacing: .05em;
    padding: 6px 10px; border-bottom: 1px solid var(--slds-g-color-border-2, #c9c7c5);
  }
  td { padding: 7px 10px; border-bottom: 1px solid var(--slds-g-color-border-1, #e5e5e5); vertical-align: top; }
  .td-source { max-width: 380px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  tr:last-child td { border-bottom: none; }

  /* ── Badges (ta-badge-* namespace to avoid overriding .slds-badge) ── */
  .ta-badge {
    display: inline-block; padding: 2px 7px;
    border-radius: var(--slds-g-radius-border-2, 0.25rem);
    font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: .04em;
  }
  .ta-badge-exec      { background: #fef1f1; color: var(--slds-g-color-error-2, #c23934); }
  .ta-badge-solution  { background: #eaf1fb; color: var(--slds-g-color-brand-2, #0176d3); }
  .ta-badge-daily     { background: #eaf5ec; color: var(--slds-g-color-success-2, #2e844a); }
  .ta-badge-standup   { background: #fff3e0; color: var(--slds-g-color-warning-2, #dd7a01); }
  .ta-badge-notes     { background: #f5eafb; color: #6b3fa0; }
  .ta-badge-pulse     { background: #eaf5ec; color: var(--slds-g-color-success-2, #2e844a); }
  .ta-badge-delta     { background: #eaf5f5; color: #0d7377; }
  .ta-badge-synthesis { background: #f5eafb; color: #6b3fa0; }
  .ta-badge-act       { background: #fef1f1; color: var(--slds-g-color-error-2, #c23934); }
  .ta-badge-watch     { background: #fff3e0; color: var(--slds-g-color-warning-2, #dd7a01); }
  .ta-badge-delegate  { background: #eaf1fb; color: var(--slds-g-color-brand-2, #0176d3); }
  .ta-badge-they-owe  { background: #f5eafb; color: #6b3fa0; }
  .ta-badge-insight   { background: #eaf5f5; color: #0d7377; }
  .ta-badge-pending   { background: #eaf5ec; color: var(--slds-g-color-success-2, #2e844a); }
  .ta-badge-complete  { background: #eaf5ec; color: var(--slds-g-color-success-2, #2e844a); }
  .ta-badge-deferred  { background: #fff8e1; color: #8a6000; }
  .ta-badge-expired   { background: #fef1f1; color: var(--slds-g-color-error-2, #c23934); }
  .ta-badge-dropped   { background: var(--slds-g-color-surface-2, #f3f3f3); color: var(--slds-g-color-on-surface-4, #706e6b); }
  .ta-badge-overdue   { background: #fef1f1; color: var(--slds-g-color-error-2, #c23934); border: 1px solid #fac9c9; font-weight: 700; }
  .ta-badge-scope-siemens      { background: #eaf1fb; color: var(--slds-g-color-brand-2, #0176d3); }
  .ta-badge-scope-internal     { background: var(--slds-g-color-surface-2, #f3f3f3); color: var(--slds-g-color-on-surface-4, #706e6b); }
  .ta-badge-scope-other-client { background: #fff3e0; color: var(--slds-g-color-warning-2, #dd7a01); }
  .ta-badge-scope-personal     { background: #f5eafb; color: #6b3fa0; border: 1px solid #d9bdf0; }
  .ta-badge-archived  { background: var(--slds-g-color-surface-2, #f3f3f3); color: var(--slds-g-color-on-surface-4, #706e6b); font-size: 10px; margin-left: 6px; vertical-align: 1px; }
  .ta-badge-range       { background: var(--slds-g-color-surface-2, #f3f3f3); color: var(--slds-g-color-on-surface-4, #706e6b); font-size: 10px; margin-left: 6px; vertical-align: 1px; }
  .ta-badge-check-dates { background: #fff3e0; color: var(--slds-g-color-warning-2, #dd7a01); font-size: 10px; margin-left: 6px; vertical-align: 1px; cursor: help; }
  /* Manual tags are user text: no uppercase transform, so the chip shows what the filter matches. */
  .ta-badge-tag {
    background: #eef4ff; color: #2f4a8a; border: 1px solid #d3e0fb;
    font: inherit; font-size: 10px; font-weight: 600; text-transform: none; letter-spacing: 0;
    margin-left: 6px; vertical-align: 1px; cursor: pointer;
  }
  .ta-badge-tag:hover { background: #dfe9fd; }
  .ta-badge-tag:focus-visible { outline: 2px solid var(--slds-g-color-brand-2, #0176d3); outline-offset: 1px; }
  .ta-tag-remove::after { content: " ×"; font-weight: 700; }
  #files-tags-dialog {
    border: 1px solid var(--slds-g-color-border-1, #e5e5e5);
    border-radius: var(--slds-g-radius-border-2, 0.25rem);
    padding: 16px; width: min(420px, 92vw);
    background: var(--slds-g-color-surface-1, #fff); color: var(--slds-g-color-on-surface-2, #181818);
    box-shadow: var(--slds-g-shadow-2, 0 4px 16px rgba(0,0,0,.12));
  }
  #files-tags-dialog::backdrop { background: rgba(0,0,0,.25); }
  #files-tags-dialog h3 { margin: 0 0 10px; font-size: 14px; }
  .ta-tags-add { display: flex; gap: 6px; margin-bottom: 10px; }
  .ta-tags-add input { flex: 1; padding: 4px 8px; font-size: 12px; border: 1px solid var(--slds-g-color-border-2, #c9c7c5); border-radius: 4px; }
  .ta-tags-current { min-height: 22px; margin-bottom: 8px; }
  .ta-tags-current .ta-badge-tag { margin: 0 6px 6px 0; }
  .ta-tags-msg { font-size: 11px; color: var(--slds-g-color-error-2, #c23934); min-height: 14px; margin-bottom: 8px; }
  .ta-tags-actions { display: flex; justify-content: flex-end; gap: 6px; }

  /* ── Job panel ── */
  #job-status {
    background: var(--slds-g-color-surface-2, #f3f3f3);
    border: 1px solid var(--slds-g-color-border-1, #e5e5e5);
    border-radius: var(--slds-g-radius-border-3, 0.5rem);
    padding: 16px; margin-top: 16px; display: none;
  }
  #job-status h3 {
    font-size: 11px; text-transform: uppercase; letter-spacing: .06em;
    color: var(--slds-g-color-on-surface-4, #706e6b); margin-bottom: 10px;
  }
  #job-output {
    font: 12px/1.6 "SF Mono", "Menlo", monospace;
    color: var(--slds-g-color-on-surface-2, #181818);
    white-space: pre-wrap; max-height: 320px; overflow-y: auto; overflow-wrap: break-word;
  }
  .ta-spinner {
    display: inline-block; width: 12px; height: 12px;
    border: 2px solid var(--slds-g-color-border-2, #c9c7c5);
    border-top-color: var(--slds-g-color-brand-2, #0176d3);
    border-radius: 50%; animation: ta-spin .7s linear infinite;
  }
  @keyframes ta-spin { to { transform: rotate(360deg); } }

  /* ── Form fields ── */
  .ta-field { margin-bottom: 18px; }
  .ta-field label {
    display: block; font-size: 12px; font-weight: 600;
    color: var(--slds-g-color-on-surface-4, #706e6b);
    text-transform: uppercase; letter-spacing: .05em; margin-bottom: 5px;
  }
  .ta-field input[type=text], .ta-field input[type=url] {
    background: var(--slds-g-color-surface-1, #fff);
    border: 1px solid var(--slds-g-color-border-2, #c9c7c5);
    border-radius: var(--slds-g-radius-border-2, 0.25rem);
    color: var(--slds-g-color-on-surface-2, #181818);
    font-size: var(--slds-g-font-scale-2, 0.875rem); padding: 7px 10px; width: 100%;
  }
  .ta-field input[type=text]:focus, .ta-field input[type=url]:focus {
    outline: none; border-color: var(--slds-g-color-brand-2, #0176d3);
  }
  .ta-field .desc { font-size: 12px; color: var(--slds-g-color-on-surface-4, #706e6b); margin-top: 4px; }
  .ta-toggle-row { display: flex; align-items: center; gap: 10px; }
  .ta-toggle { position: relative; width: 36px; height: 20px; }
  .ta-toggle input { opacity: 0; width: 0; height: 0; position: absolute; }
  .ta-toggle input:focus-visible + .ta-slider {
    outline: 2px solid var(--slds-g-color-brand-2, #0176d3); outline-offset: 2px;
  }
  .ta-slider {
    position: absolute; cursor: pointer; inset: 0;
    background: var(--slds-g-color-border-2, #c9c7c5);
    border-radius: 20px; transition: .2s;
  }
  .ta-slider:before {
    content: ""; position: absolute; height: 14px; width: 14px;
    left: 3px; bottom: 3px; background: #fff; border-radius: 50%; transition: .2s;
  }
  input:checked + .ta-slider { background: var(--slds-g-color-brand-2, #0176d3); }
  input:checked + .ta-slider:before { transform: translateX(16px); }

  /* ── Quick links ── */
  .ta-quick-link {
    display: inline-flex; align-items: center; gap: 6px;
    color: var(--slds-g-color-brand-2, #0176d3);
    text-decoration: none; font-size: 12px; padding: 5px 0;
  }
  .ta-quick-link:hover { text-decoration: underline; }
  .ta-quick-link:focus-visible { outline: 2px solid var(--slds-g-color-brand-2, #0176d3); outline-offset: 2px; }
  hr.ta-sep { border: none; border-top: 1px solid var(--slds-g-color-border-1, #e5e5e5); margin: 24px 0; }
  .ta-section-title {
    font-size: 11px; font-weight: 700; text-transform: uppercase;
    letter-spacing: .07em; color: var(--slds-g-color-on-surface-4, #706e6b); margin-bottom: 14px;
  }
  .ta-muted { color: var(--slds-g-color-on-surface-4, #706e6b); }

  /* ── Slack paste ── */
  textarea.ta-paste-area {
    width: 100%; height: 360px;
    background: var(--slds-g-color-surface-1, #fff);
    border: 1px solid var(--slds-g-color-border-2, #c9c7c5);
    border-radius: var(--slds-g-radius-border-2, 0.25rem);
    color: var(--slds-g-color-on-surface-2, #181818);
    font: 13px/1.5 "SF Mono", "Menlo", monospace;
    padding: 10px; resize: vertical;
  }
  textarea.ta-paste-area:focus { outline: none; border-color: var(--slds-g-color-brand-2, #0176d3); }

  /* ── Inbox urgency headers ── */
  .ta-inbox-urgent-header {
    font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: .06em;
    color: var(--slds-g-color-error-2, #c23934); padding: 6px 0 8px;
    border-bottom: 1px solid #fac9c9; margin-bottom: 4px;
  }
  .ta-inbox-normal-header {
    font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: .06em;
    color: var(--slds-g-color-warning-2, #dd7a01); padding: 10px 0 8px;
    border-bottom: 1px solid #ffe0a0; margin-bottom: 4px;
  }
  .ta-bs-item-urgent {
    background: #fef7f7;
  }

  /* ── Brief State items ── */
  .ta-bs-item {
    display: flex; align-items: flex-start; gap: 12px; padding: 13px 0;
    border-top: 1px solid var(--slds-g-color-border-1, #e5e5e5);
  }
  .ta-bs-item:first-of-type { border-top: none; }
  .ta-bs-body { flex: 1; min-width: 0; }
  /* Type badge sits on its own line above the text, not inline */
  .ta-bs-type-row { display: flex; align-items: center; gap: 6px; margin-bottom: 4px; }
  .ta-bs-text {
    font-size: var(--slds-g-font-scale-2, 0.875rem); line-height: 1.5;
    overflow-wrap: break-word; word-break: break-word;
    /* Clamp to 3 lines; full text on hover via title attr */
    display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden;
  }
  .ta-bs-text.expanded { display: block; -webkit-line-clamp: unset; }
  .ta-bs-text-toggle {
    font-size: 11px; color: var(--slds-g-color-brand-2, #0176d3);
    background: none; border: none; padding: 0; cursor: pointer; margin-top: 2px;
  }
  .ta-bs-meta { font-size: 11px; color: var(--slds-g-color-on-surface-4, #706e6b); margin-top: 4px; }
  .ta-bs-meta-source {
    max-width: 480px; overflow: hidden; text-overflow: ellipsis;
    white-space: nowrap; display: inline-block; vertical-align: bottom;
  }
  .ta-bs-notes {
    font-size: 12px; color: var(--slds-g-color-on-surface-4, #706e6b); font-style: italic; margin-top: 3px;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 600px;
  }
  .ta-bs-actions { display: flex; gap: 4px; flex-shrink: 0; align-items: center; flex-wrap: nowrap; }
  .ta-bs-defer-sep {
    width: 1px; height: 16px;
    background: var(--slds-g-color-border-1, #e5e5e5); margin: 0 1px; flex-shrink: 0;
  }
  .ta-bs-empty { color: var(--slds-g-color-on-surface-4, #706e6b); font-size: var(--slds-g-font-scale-2, 0.875rem); padding: 12px 0; }
  .ta-bs-item-overdue {
    background: rgba(194,57,52,0.05); margin: 0 -20px; padding-left: 20px; padding-right: 20px;
  }
  .ta-bs-item-due-soon {
    background: rgba(221,122,1,0.05); margin: 0 -20px; padding-left: 20px; padding-right: 20px;
  }

  /* ── Program group headers ── */
  .ta-bs-program-header {
    font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: .08em;
    color: var(--slds-g-color-on-surface-4, #706e6b); padding: 10px 0 4px; margin-top: 6px;
    border-top: 1px solid var(--slds-g-color-border-1, #e5e5e5);
  }
  .ta-bs-program-header:first-child { border-top: none; margin-top: 0; }
  .ta-bs-program-header-toggle { cursor: pointer; list-style: none; display: flex; align-items: center; gap: 6px; user-select: none; }
  .ta-bs-program-header-toggle::-webkit-details-marker { display: none; }
  details.ta-bs-group-section { margin-top: 6px; }
  details.ta-bs-group-section > summary {
    border-top: 1px solid var(--slds-g-color-border-1, #e5e5e5); padding-top: 10px; margin-top: 0;
  }
  details.ta-bs-group-section:first-child > summary { border-top: none; padding-top: 4px; }
  details.ta-bs-group-section[open] summary .ta-bs-section-chevron { transform: rotate(90deg); }
  details.ta-bs-group-section .ta-bs-section-chevron { font-size: 10px; transition: transform 0.15s; }
  details.ta-bs-program-group { margin-top: 6px; }
  details.ta-bs-program-group > summary { padding-bottom: 2px; }
  details.ta-bs-program-group:first-child > summary { border-top: none; margin-top: 0; }
  details.ta-bs-program-group:not([open]) .ta-bs-program-chevron { transform: rotate(-90deg); }
  .ta-bs-program-chevron { font-size: 10px; display: inline-block; transition: transform 0.15s; }
  details.ta-bs-section summary {
    cursor: pointer; list-style: none; display: flex; align-items: center; gap: 8px;
    padding: 10px 0; color: var(--slds-g-color-on-surface-4, #706e6b);
    font-size: var(--slds-g-font-scale-2, 0.875rem); user-select: none;
  }
  details.ta-bs-section summary::-webkit-details-marker { display: none; }
  details.ta-bs-section summary .ta-bs-section-chevron { font-size: 10px; transition: transform 0.15s; }
  details.ta-bs-section[open] summary .ta-bs-section-chevron { transform: rotate(90deg); }
  details.ta-bs-section summary:focus-visible { outline: 2px solid var(--slds-g-color-brand-2, #0176d3); outline-offset: 2px; }

  /* ── Drag-to-reorder (program order list in Settings) ── */
  .ta-drag-handle {
    cursor: grab; color: var(--slds-g-color-border-2, #c9c7c5);
    font-size: 14px; padding: 0 6px 0 0; flex-shrink: 0; line-height: 1; user-select: none;
  }
  .ta-drag-handle:active { cursor: grabbing; }
  .ta-inline-program-form { margin-top: 4px; }

  /* ── Nav badge ── */
  .ta-nav-badge {
    background: var(--slds-g-color-brand-2, #0176d3); color: #fff;
    border-radius: 10px; padding: 0 6px; font-size: 12px; font-weight: 700;
    line-height: 18px; display: inline-block; vertical-align: middle; margin-left: 4px;
  }

  /* ── Inline code token ── */
  .ta-code-inline {
    color: var(--slds-g-color-on-surface-2, #181818);
    font-family: "SF Mono", "Menlo", monospace; font-size: 11px;
  }

  /* ── Render-warnings chip ── */
  .ta-render-warn-chip {
    display: inline-flex; align-items: center; gap: 5px;
    background: #fff3e0; color: var(--slds-g-color-warning-2, #dd7a01);
    border: 1px solid #f5c26b;
    border-radius: var(--slds-g-radius-border-2, 0.25rem); padding: 3px 10px;
    font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: .05em;
    white-space: nowrap; cursor: pointer; position: relative;
  }
  .ta-render-warn-chip:focus { outline: 2px solid var(--slds-g-color-warning-2, #dd7a01); outline-offset: 2px; }
  .ta-render-warn-popover {
    display: none; position: absolute; top: calc(100% + 6px); right: 0;
    background: var(--slds-g-color-surface-1, #fff);
    border: 1px solid var(--slds-g-color-border-1, #e5e5e5);
    border-radius: var(--slds-g-radius-border-3, 0.5rem); padding: 10px 14px;
    min-width: 220px; z-index: 100;
    box-shadow: var(--slds-g-shadow-2, 0 4px 16px rgba(0,0,0,.12));
  }
  .ta-render-warn-chip.open .ta-render-warn-popover { display: block; }
  .ta-render-warn-popover ul { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; }
  .ta-render-warn-popover li {
    font-size: 12px; color: var(--slds-g-color-on-surface-2, #181818);
    font-weight: 400; text-transform: none; letter-spacing: 0; line-height: 1.4;
  }

  /* ── Brief state overdue banner ── */
  .ta-bs-brief-banner {
    background: #fef1f1;
    border: 1px solid #fac9c9;
    border-left: 4px solid var(--slds-g-color-error-2, #c23934);
    border-radius: var(--slds-g-radius-border-3, 0.5rem);
    padding: 14px 20px; margin-bottom: 20px; display: flex; align-items: flex-start; gap: 12px;
  }
  .ta-bs-brief-banner-icon { flex-shrink: 0; padding-top: 2px; line-height: 0; }
  .ta-bs-brief-banner-icon svg { display: block; }
  .ta-bs-brief-banner-body { flex: 1; }
  .ta-bs-brief-banner-title {
    font-size: var(--slds-g-font-scale-2, 0.875rem); font-weight: 700;
    color: var(--slds-g-color-error-2, #c23934);
    margin-bottom: 6px;
  }
  .ta-bs-brief-banner-items { list-style: none; display: flex; flex-direction: column; gap: 4px; }
  .ta-bs-brief-banner-items li {
    font-size: var(--slds-g-font-scale-2, 0.875rem); line-height: 1.5;
    overflow-wrap: break-word; word-break: break-word;
  }

  /* ── Defer toggle ── */
  .ta-defer-wrap {
    display: none; flex-wrap: wrap; gap: 6px; align-items: center;
    margin-top: 6px; padding-top: 6px;
    border-top: 1px dashed var(--slds-g-color-border-1, #e5e5e5);
  }
  .ta-defer-wrap.open { display: flex; }
  .ta-btn-defer-toggle {
    background: none; border: 1px solid var(--slds-g-color-border-2, #c9c7c5);
    color: var(--slds-g-color-on-surface-4, #706e6b);
    border-radius: var(--slds-g-radius-border-1, 0.125rem); padding: 2px 8px;
    font-size: 11px; font-weight: 600; cursor: pointer;
  }
  .ta-btn-defer-toggle:hover {
    color: var(--slds-g-color-on-surface-2, #181818);
    border-color: var(--slds-g-color-border-3, #aeacab);
  }

  /* ── Row actions menu (/files) — fixed-positioned by JS so table overflow can't clip it ── */
  .ta-row-actions { white-space: nowrap; text-align: right; width: 1%; }
  .ta-menu-btn { padding: 1px 8px; font-size: 14px; line-height: 1; letter-spacing: .05em; }
  .ta-menu {
    position: fixed; z-index: 200; min-width: 190px; padding: 4px 0;
    background: var(--slds-g-color-surface-1, #fff);
    border: 1px solid var(--slds-g-color-border-1, #e5e5e5);
    border-radius: var(--slds-g-radius-border-2, 0.25rem);
    box-shadow: var(--slds-g-shadow-2, 0 4px 16px rgba(0,0,0,.12));
  }
  .ta-menu[hidden] { display: none; }
  .ta-menu-item {
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    width: 100%; padding: 6px 12px; border: 0; background: none; text-align: left;
    font: inherit; font-size: 12px; color: var(--slds-g-color-on-surface-2, #181818);
    text-decoration: none; cursor: pointer; white-space: nowrap;
  }
  .ta-menu-item:hover:not([disabled]), .ta-menu-item:focus { background: var(--slds-g-color-surface-2, #f3f3f3); outline: none; }
  .ta-menu-item:focus-visible { box-shadow: inset 2px 0 0 var(--slds-g-color-brand-2, #0176d3); }
  .ta-menu-item[disabled] { cursor: default; color: var(--slds-g-color-on-surface-4, #706e6b); }
  .ta-menu-check { font-size: 10px; color: var(--slds-g-color-on-surface-4, #706e6b); }
  .ta-menu-group { border-top: 1px solid var(--slds-g-color-border-1, #e5e5e5); margin-top: 4px; padding-top: 4px; }
  .ta-menu-group:first-child { border-top: 0; margin-top: 0; padding-top: 0; }
  .ta-menu-info { padding-bottom: 4px; margin-bottom: 4px; border-bottom: 1px solid var(--slds-g-color-border-1, #e5e5e5); }
  .ta-menu-info-row { display: flex; justify-content: space-between; gap: 16px; padding: 2px 12px; font-size: 12px; color: var(--slds-g-color-on-surface-4, #706e6b); white-space: nowrap; }
  .ta-menu-heading {
    padding: 4px 12px 2px; font-size: 10px; font-weight: 700; text-transform: uppercase;
    letter-spacing: .06em; color: var(--slds-g-color-on-surface-4, #706e6b);
  }

  /* ── Screen-reader only ── */
  .ta-sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
               overflow: hidden; clip: rect(0,0,0,0); white-space: nowrap; border: 0; }

  /* ── Header quick-run strip ── */
  .ta-header-quick-run {
    display: flex; gap: 6px; align-items: center; margin-left: 8px;
    padding-left: 12px;
    border-left: 1px solid var(--slds-g-color-border-1, #e5e5e5);
  }

  /* ── Synthesis button tiers ── */
  .ta-btn-daily-pulse { background: var(--slds-g-color-brand-2, #0176d3); color: #fff; border: none; }
  .ta-btn-daily-pulse:hover { opacity: .85; }
  .ta-btn-periodic {
    background: var(--slds-g-color-surface-1, #fff);
    color: var(--slds-g-color-on-surface-2, #181818);
    border: 1px solid var(--slds-g-color-border-2, #c9c7c5);
  }
  .ta-btn-periodic:hover { background: var(--slds-g-color-surface-2, #f3f3f3); opacity: 1; }
  .ta-btn-rare {
    background: var(--slds-g-color-surface-1, #fff);
    color: var(--slds-g-color-on-surface-4, #706e6b);
    border: 1px solid var(--slds-g-color-border-2, #c9c7c5);
  }
  .ta-btn-rare:hover { color: var(--slds-g-color-on-surface-2, #181818); background: var(--slds-g-color-surface-2, #f3f3f3); opacity: 1; }

  /* ── Operations drawer ── */
  details.ta-ops-drawer > summary {
    cursor: pointer; list-style: none; display: inline-flex; align-items: center;
    gap: 6px; font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: .07em;
    color: var(--slds-g-color-on-surface-4, #706e6b); padding: 2px 0 14px; user-select: none;
  }
  details.ta-ops-drawer > summary::-webkit-details-marker { display: none; }
  details.ta-ops-drawer > summary .ta-ops-chevron { font-size: 10px; transition: transform 0.15s; }
  details.ta-ops-drawer[open] > summary .ta-ops-chevron { transform: rotate(90deg); }

  /* ── Pulse freshness ── */
  .ta-pulse-freshness { font-size: 11px; white-space: nowrap; }
  .ta-pulse-green  { color: var(--slds-g-color-success-2, #2e844a); }
  .ta-pulse-orange { color: var(--slds-g-color-warning-2, #dd7a01); }
  .ta-pulse-red    { color: var(--slds-g-color-error-2, #c23934); }
  .ta-pulse-gray   { color: var(--slds-g-color-on-surface-4, #706e6b); }

  /* ── Weekly Delta nudge ── */
  .ta-weekly-nudge { font-size: 11px; white-space: nowrap; }
  .ta-weekly-nudge-orange { color: var(--slds-g-color-warning-2, #dd7a01); }
  .ta-weekly-nudge-muted  { color: var(--slds-g-color-on-surface-4, #706e6b); }

  /* ── Career full-reread active hint ── */
  .ta-career-full-active { border-color: var(--slds-g-color-warning-2, #dd7a01); }

  /* ── Meeting Prep ── */
  .ta-prep-controls { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 12px; }
  .ta-prep-controls select, .ta-prep-controls input[type=text] {
    flex: 1; min-width: 180px;
    background: var(--slds-g-color-surface-1, #fff);
    border: 1px solid var(--slds-g-color-border-2, #c9c7c5);
    border-radius: var(--slds-g-radius-border-2, 0.25rem);
    color: var(--slds-g-color-on-surface-2, #181818);
    font-size: var(--slds-g-font-scale-2, 0.875rem); padding: 7px 10px;
  }
  .ta-prep-controls select:focus, .ta-prep-controls input[type=text]:focus {
    outline: none; border-color: var(--slds-g-color-brand-2, #0176d3);
  }
  .ta-prep-bullet {
    padding: 8px 0; border-bottom: 1px solid var(--slds-g-color-border-1, #e5e5e5);
    font-size: var(--slds-g-font-scale-2, 0.875rem); line-height: 1.5;
  }
  .ta-prep-bullet:last-child { border-bottom: none; }

  /* ── Source drawer ── */
  #source-drawer {
    position: fixed; top: 0; right: 0; width: 540px; max-width: 95vw; height: 100vh;
    background: var(--slds-g-color-surface-1, #fff);
    border-left: 1px solid var(--slds-g-color-border-1, #e5e5e5);
    z-index: 100; display: flex; flex-direction: column;
    transform: translateX(100%); transition: transform .2s ease;
    box-shadow: var(--slds-g-shadow-2, -4px 0 16px rgba(0,0,0,.1));
  }
  #source-drawer.open { transform: translateX(0); }
  #source-drawer-header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 14px 20px;
    border-bottom: 1px solid var(--slds-g-color-border-1, #e5e5e5); flex-shrink: 0;
  }
  #source-drawer-title {
    font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: .06em;
    color: var(--slds-g-color-on-surface-4, #706e6b);
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  #source-drawer-body { flex: 1; overflow-y: auto; padding: 16px 20px; }
  #source-drawer-content {
    font: 12px/1.6 "SF Mono", "Menlo", monospace;
    color: var(--slds-g-color-on-surface-2, #181818);
    white-space: pre-wrap; overflow-wrap: break-word;
  }

  /* ── Keyboard focus ring for act items (act items are <tr>, so target td) ── */
  .ta-bs-item-focused td:first-child {
    border-left: 3px solid var(--slds-g-color-brand-2, #0176d3);
  }
  .ta-bs-item-focused td {
    background: rgba(1,118,211,0.05);
  }
  .ta-kb-hint {
    font-size: 11px; color: var(--slds-g-color-on-surface-4, #706e6b);
    padding: 8px 0 2px; border-top: 1px solid var(--slds-g-color-border-1, #e5e5e5); margin-top: 8px;
  }

  /* ── Theme toggle button in header ── */
  /* ── Dark-mode overrides for hardcoded light hex values ── */
  .slds-color-scheme_dark .ta-card-inbox          { background: #2a2100; border-color: #7a5200; }
  .slds-color-scheme_dark .ta-card-inbox h2       { color: #f5a623; }
  .slds-color-scheme_dark .ta-inbox-urgent-header { color: #f87171; border-bottom-color: #5a2e2e; }
  .slds-color-scheme_dark .ta-inbox-normal-header { color: #f5a623; border-bottom-color: #5a3a00; }
  .slds-color-scheme_dark .ta-bs-item-urgent      { background: rgba(200,50,50,0.12); }

  .slds-color-scheme_dark .ta-bs-brief-banner {
    background: #2a1a1a; border-color: #5a2e2e;
    border-left-color: #f87171;
  }
  .slds-color-scheme_dark .ta-bs-brief-banner-title { color: #f87171; }
  .slds-color-scheme_dark .ta-bs-brief-banner-icon svg circle,
  .slds-color-scheme_dark .ta-bs-brief-banner-icon svg line { stroke: #f87171; }
  .slds-color-scheme_dark .ta-bs-brief-banner-icon svg circle:last-child { fill: #f87171; stroke: none; }
  .slds-color-scheme_dark .ta-bs-brief-banner-items li { color: var(--slds-g-color-on-surface-2, #e5e5e5); }

  /* Badges — all tint-on-dark equivalents */
  .slds-color-scheme_dark .ta-badge-exec      { background: #3a1a1a; color: #f87171; }
  .slds-color-scheme_dark .ta-badge-solution  { background: #0e2a45; color: #60b0f4; }
  .slds-color-scheme_dark .ta-badge-daily     { background: #0e2e1a; color: #5acf8a; }
  .slds-color-scheme_dark .ta-badge-standup   { background: #2e1e00; color: #f5a623; }
  .slds-color-scheme_dark .ta-badge-notes     { background: #2a1a3a; color: #c08ef7; }
  .slds-color-scheme_dark .ta-badge-pulse     { background: #0e2e1a; color: #5acf8a; }
  .slds-color-scheme_dark .ta-badge-delta     { background: #0e2a2a; color: #3ecfcf; }
  .slds-color-scheme_dark .ta-badge-synthesis { background: #2a1a3a; color: #c08ef7; }
  .slds-color-scheme_dark .ta-badge-act       { background: #3a1a1a; color: #f87171; }
  .slds-color-scheme_dark .ta-badge-watch     { background: #2e1e00; color: #f5a623; }
  .slds-color-scheme_dark .ta-badge-delegate  { background: #0e2a45; color: #60b0f4; }
  .slds-color-scheme_dark .ta-badge-they-owe  { background: #2a1a3a; color: #c08ef7; }
  .slds-color-scheme_dark .ta-badge-insight   { background: #0e2a2a; color: #3ecfcf; }
  .slds-color-scheme_dark .ta-badge-pending   { background: #0e2e1a; color: #5acf8a; }
  .slds-color-scheme_dark .ta-badge-complete  { background: #0e2e1a; color: #5acf8a; }
  .slds-color-scheme_dark .ta-badge-deferred  { background: #2a2000; color: #cfaf3e; }
  .slds-color-scheme_dark .ta-badge-expired   { background: #3a1a1a; color: #f87171; }
  .slds-color-scheme_dark .ta-badge-dropped   { background: #2a2a2a; color: #888; }
  .slds-color-scheme_dark .ta-badge-archived  { background: #2a2a2a; color: #888; }
  .slds-color-scheme_dark .ta-badge-range       { background: #2a2a2a; color: #888; }
  .slds-color-scheme_dark .ta-badge-check-dates { background: #2e1e00; color: #f5a623; }
  .slds-color-scheme_dark .ta-badge-tag         { background: #16233d; color: #9dbaf5; border-color: #2c3f66; }
  .slds-color-scheme_dark .ta-badge-tag:hover   { background: #1e2f52; }
  .slds-color-scheme_dark #files-tags-dialog    { background: #1e1e1e; color: #e5e5e5; border-color: #3a3a3a; }
  .slds-color-scheme_dark .ta-tags-add input    { background: #2a2a2a; color: #e5e5e5; border-color: #444; }
  .slds-color-scheme_dark .ta-badge-scope-siemens      { background: #0e2a45; color: #60b0f4; }
  .slds-color-scheme_dark .ta-badge-scope-internal     { background: #2a2a2a; color: #888; }
  .slds-color-scheme_dark .ta-badge-scope-other-client { background: #2e1e00; color: #f5a623; }
  .slds-color-scheme_dark .ta-badge-scope-personal     { background: #2a1a3a; color: #c08ef7; border-color: #4a2e66; }
  .slds-color-scheme_dark .ta-badge-overdue   { background: #3a1a1a; color: #f87171; border-color: #5a2e2e; }

  /* Flash messages */
  .slds-color-scheme_dark .ta-flash-ok  { background: #0e2e1a; color: #5acf8a; border-color: #1a5a2a; }
  .slds-color-scheme_dark .ta-flash-err { background: #2a1a1a; color: #f87171; border-color: #5a2e2e; }

  /* Toggle thumb stays white */
  .slds-color-scheme_dark .ta-slider:before { background: #e5e5e5; }

  /* Focus/Today card border when overdue */
  .slds-color-scheme_dark .ta-card[style*="fac9c9"] { border-color: #5a2e2e !important; }

  /* Job running banner */
  .ta-flash-info { background: #eaf1fb; color: var(--slds-g-color-brand-2, #0176d3); border: 1px solid #b8d4f5; }
  .slds-color-scheme_dark .ta-flash-info { background: #0e2a45; color: #60b0f4; border-color: #1a4a70; }

  /* ── Brief State record-page tabs ── */
  .ta-bs-tabs {
    display: flex; gap: 0; border-bottom: 1px solid var(--slds-g-color-border-2, #c9c7c5);
    margin-bottom: 20px; background: var(--slds-g-color-surface-1, #fff);
    position: sticky; top: 53px; z-index: 9;
    padding: 0 0 0 0;
  }
  .ta-bs-tab {
    padding: 12px 20px; font-size: var(--slds-g-font-scale-2, 0.875rem); font-weight: 400;
    color: var(--slds-g-color-on-surface-4, #706e6b);
    border: none; background: none; cursor: pointer;
    border-bottom: 3px solid transparent; margin-bottom: -1px;
    white-space: nowrap; display: flex; align-items: center; gap: 6px;
    transition: color .1s;
  }
  .ta-bs-tab:hover { color: var(--slds-g-color-on-surface-2, #181818); }
  .ta-bs-tab.active {
    color: var(--slds-g-color-brand-2, #0176d3);
    border-bottom-color: var(--slds-g-color-brand-2, #0176d3);
    font-weight: 600;
  }
  .ta-bs-tab-count {
    background: var(--slds-g-color-surface-2, #f3f3f3);
    color: var(--slds-g-color-on-surface-4, #706e6b);
    border-radius: 10px; padding: 1px 7px; font-size: 11px; font-weight: 700;
  }
  .ta-bs-tab.active .ta-bs-tab-count {
    background: #daeaf8; color: var(--slds-g-color-brand-2, #0176d3);
  }
  .ta-bs-tab-count.urgent { background: #fef1f1; color: var(--slds-g-color-error-2, #c23934); }
  .ta-bs-panel { display: none; }
  .ta-bs-panel.active { display: block; }

  /* ── Related-list table inside Brief State ── */
  .ta-rl { width: 100%; border-collapse: collapse; }
  .ta-rl thead tr { background: var(--slds-g-color-surface-2, #f3f3f3); }
  .ta-rl th {
    text-align: left; padding: 6px 12px;
    font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: .05em;
    color: var(--slds-g-color-on-surface-4, #706e6b);
    border-bottom: 1px solid var(--slds-g-color-border-2, #c9c7c5);
    white-space: nowrap;
  }
  .ta-rl td {
    padding: 10px 12px; vertical-align: top;
    border-bottom: 1px solid var(--slds-g-color-border-1, #e5e5e5);
    font-size: var(--slds-g-font-scale-2, 0.875rem); line-height: 1.4;
  }
  .ta-rl tr:last-child td { border-bottom: none; }
  .ta-rl tbody tr:hover { background: rgba(1,118,211,0.03); }
  .ta-rl-overdue td { background: rgba(194,57,52,0.04); }
  .ta-rl-due-soon td { background: rgba(221,122,1,0.04); }
  .ta-rl-item-text { max-width: 520px; overflow-wrap: break-word; word-break: break-word; }
  .ta-rl-item-text .ta-bs-text-toggle { font-size: 11px; color: var(--slds-g-color-brand-2, #0176d3); background: none; border: none; padding: 0; cursor: pointer; margin-left: 4px; }
  .ta-rl-actions { white-space: nowrap; display: flex; gap: 4px; align-items: center; justify-content: flex-end; }
  .ta-rl-meta { font-size: 11px; color: var(--slds-g-color-on-surface-4, #706e6b); margin-top: 2px; }
  .ta-rl-section-header {
    background: var(--slds-g-color-surface-1, #fff);
    padding: 10px 12px 6px;
    font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: .06em;
    color: var(--slds-g-color-on-surface-4, #706e6b);
    border-bottom: 1px solid var(--slds-g-color-border-1, #e5e5e5);
  }
  .ta-rl-view-all {
    display: block; text-align: center; padding: 10px;
    font-size: 12px; color: var(--slds-g-color-brand-2, #0176d3);
    border-top: 1px solid var(--slds-g-color-border-1, #e5e5e5);
    cursor: pointer; background: none; border-left: none; border-right: none; border-bottom: none;
    width: 100%; text-decoration: none;
  }
  .ta-rl-view-all:hover { background: var(--slds-g-color-surface-2, #f3f3f3); text-decoration: none; }
  .ta-rl-empty {
    padding: 20px 12px; text-align: center;
    color: var(--slds-g-color-on-surface-4, #706e6b);
    font-size: var(--slds-g-font-scale-2, 0.875rem);
  }
  .ta-rl-inbox-row td { background: #fffdf0; }
  .ta-rl-inline-accept { display: flex; gap: 4px; align-items: center; flex-wrap: wrap; }

  /* Dark mode for tabs + related-list */
  .slds-color-scheme_dark .ta-bs-tabs { background: var(--slds-g-color-surface-1); border-bottom-color: var(--slds-g-color-border-2); }
  .slds-color-scheme_dark .ta-rl thead tr { background: var(--slds-g-color-surface-2); }
  .slds-color-scheme_dark .ta-rl-inbox-row td { background: #2a2100; }
  .slds-color-scheme_dark .ta-rl tbody tr:hover { background: rgba(100,160,255,0.04); }
  .slds-color-scheme_dark .ta-bs-tab-count.urgent { background: #3a1a1a; color: #f87171; }
</style>
</head>
<body>
<header class="ta-header">
  <h1>Transcript Analyzer</h1>
  <nav class="ta-nav">
    <a href="/brief-state" class="{{ 'active' if page == 'brief-state' else '' }}">Brief State{% if pending_act_count %}<span class="ta-nav-badge" aria-label="{{ pending_act_count }} pending">{{ pending_act_count }}</span>{% endif %}</a>
    <a href="/files" class="{{ 'active' if page == 'home' else '' }}">Analyzed Files</a>
    <a href="/prep" class="{{ 'active' if page == 'prep' else '' }}">Meeting Prep</a>
    <a href="/speakers" class="{{ 'active' if page == 'speakers' else '' }}">Speakers{% if speakers_open_count %}<span class="ta-nav-badge" aria-label="{{ speakers_open_count }} to review">{{ speakers_open_count }}</span>{% endif %}</a>
    <a href="/slack-paste" class="{{ 'active' if page == 'slack-paste' else '' }}">Slack Paste</a>
    <a href="/run" class="{{ 'active' if page == 'run' else '' }}">Run</a>
    <a href="/settings" class="{{ 'active' if page == 'settings' else '' }}">Settings</a>
  </nav>
  {% if page == 'brief-state' %}
  <div class="ta-header-quick-run">
    <form method="post" action="/run-analysis" onsubmit="startPoll('Running transcript analysis…')">
      <button type="submit" class="ta-btn ta-btn-sm" title="Pick up new transcripts from the inbox">⚡ Run Analysis</button>
    </form>
    <form method="post" action="/synthesize" onsubmit="startPoll('Running Daily Pulse synthesis…')" style="display:flex;gap:5px;align-items:center" id="daily-pulse-quick-form">
      <input type="hidden" name="mode" value="daily">
      <button type="submit" class="ta-btn ta-btn-daily-pulse ta-btn-sm" title="Synthesize today's analyses into a Daily Pulse">▶ Daily Pulse</button>
    </form>
    {% if last_pulse %}
      {% if last_pulse.analyses_since > 0 %}
      <span class="ta-pulse-freshness ta-pulse-{{ last_pulse.status }}">
        {{ last_pulse.analyses_since }} new — <a href="#" onclick="document.getElementById('daily-pulse-quick-form').submit();return false;" style="color:inherit;text-decoration:underline">run now?</a>
      </span>
      {% else %}
      <span class="ta-pulse-freshness ta-pulse-{{ last_pulse.status }}">Last pulse: {{ last_pulse.label }}</span>
      {% endif %}
    {% endif %}
  </div>
  {% endif %}
  <div style="flex:1"></div>
  <div style="display:flex;gap:8px;align-items:center">
    {% if render_warnings %}
    <span class="ta-render-warn-chip" tabindex="0" role="button"
          onclick="this.classList.toggle('open')"
          onkeydown="if(event.key==='Enter'||event.key===' ')this.classList.toggle('open')"
          onblur="setTimeout(()=>this.classList.remove('open'),150)">
      ⚠ {{ render_warnings | length }} warning{{ 's' if render_warnings | length != 1 else '' }}
      <span class="ta-render-warn-popover" onclick="event.stopPropagation()">
        <ul>{% for w in render_warnings %}<li>{{ w }}</li>{% endfor %}</ul>
      </span>
    </span>
    {% endif %}
    {% if shared_url %}
    <a class="ta-btn{% if render_warnings %} ta-btn-secondary{% endif %}" href="{{ shared_url }}" target="_blank" rel="noopener">
      ↗ Shared Meeting Files
    </a>
    {% endif %}
  </div>
</header>
<div class="ta-content">
{{ body | safe }}
</div>
<script>
// Brief State tab switching
function bsTab(name) {
  document.querySelectorAll('.ta-bs-tab').forEach(function(t) {
    var active = t.id === 'bs-tab-' + name;
    t.classList.toggle('active', active);
    t.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  document.querySelectorAll('.ta-bs-panel').forEach(function(p) {
    p.classList.toggle('active', p.id === 'bs-panel-' + name);
  });
  try { sessionStorage.setItem('bs-active-tab', name); } catch(_) {}
}
// Restore last-used tab on load
(function() {
  var saved = sessionStorage.getItem('bs-active-tab');
  if (saved && document.getElementById('bs-tab-' + saved)) bsTab(saved);
})();

// Expand/collapse clamped text (inbox uses itext-, acts use atext-)
function toggleText(id) {
  var el = document.getElementById('itext-' + id);
  var btn = el && el.nextElementSibling;
  if (!el) return;
  var expanded = el.classList.toggle('expanded');
  if (btn) btn.textContent = expanded ? 'less' : 'more';
}
function toggleText2(id) {
  var el = document.getElementById('atext-' + id);
  var btn = el && el.nextElementSibling;
  if (!el) return;
  var expanded = el.classList.toggle('expanded');
  if (btn) btn.textContent = expanded ? 'less' : 'more';
}

// Theme toggle (light / dark via slds-color-scheme_dark on <html>)
function toggleTheme() {
  const dark = document.documentElement.classList.toggle('slds-color-scheme_dark');
  localStorage.setItem('slds-ui-color-mode', dark ? 'dark' : 'light');
  var cb = document.getElementById('theme-toggle-input');
  if (cb) cb.checked = dark;
}
// Sync settings toggle to current mode on page load
(function() {
  var cb = document.getElementById('theme-toggle-input');
  if (cb) cb.checked = document.documentElement.classList.contains('slds-color-scheme_dark');
})();

// Quick-defer: daysOffset=0 → next Monday; >0 → N days from today
function deferQuick(itemId, daysOffset) {
  const d = new Date();
  if (daysOffset === 0) {
    const dow = d.getDay(); // 0=Sun,1=Mon…
    const daysToMon = dow === 0 ? 1 : (8 - dow) % 7 || 7;
    d.setDate(d.getDate() + daysToMon);
  } else {
    d.setDate(d.getDate() + daysOffset);
  }
  const iso = d.toISOString().slice(0, 10);
  const form = document.createElement('form');
  form.method = 'post';
  form.action = '/brief-state/defer/' + itemId;
  const inp = document.createElement('input');
  inp.type = 'hidden'; inp.name = 'target'; inp.value = iso;
  form.appendChild(inp);
  document.body.appendChild(form);
  form.submit();
}

// Job polling (synthesis + analysis)
let _pollTimer = null;
function startPoll(label) {
  if (_pollTimer) return;
  const indicator = document.getElementById('job-indicator');
  if (indicator && label) indicator.innerHTML = '<span class="ta-spinner"></span> ' + label;
  const jobStatus = document.getElementById('job-status');
  const jobDone = document.getElementById('job-done');
  const jobOutput = document.getElementById('job-output');
  if (jobStatus) jobStatus.style.display = 'block';
  if (jobDone) jobDone.style.display = 'none';
  if (indicator) indicator.style.display = 'inline';
  _pollTimer = setInterval(async () => {
    let d;
    try {
      const r = await fetch('/job-status');
      d = await r.json();
    } catch (_) { return; } // network blip — retry next tick
    if (jobOutput) { jobOutput.textContent = d.output || ''; jobOutput.scrollTop = jobOutput.scrollHeight; }
    if (d.done) {
      clearInterval(_pollTimer); _pollTimer = null;
      if (indicator) indicator.style.display = 'none';
      const banner = document.getElementById('job-running-banner');
      if (banner) banner.style.display = 'none';
      if (d.returncode && d.returncode !== 0) {
        // Job failed (non-zero exit). Keep the panel up with the captured output
        // so the error is visible — do NOT reload it away. (returncode 2 is a
        // soft warning: synthesis written but archive skipped — still surface it.)
        if (jobDone) { jobDone.style.display = 'inline'; jobDone.style.color = 'var(--slds-g-color-error-2,#c23934)'; jobDone.textContent = 'Failed (exit ' + d.returncode + ') — output below, not refreshing.'; }
        document.title = '⚠ Job failed — Transcript Analyzer';
      } else {
        if (jobDone) jobDone.style.display = 'inline';
        document.title = '✓ Done — Transcript Analyzer';
        // Reload page so new files appear; pass a flash if analysis found new files
        let reloadUrl = location.pathname;
        if (d.new_count && d.new_count > 0) {
          const noun = d.new_count === 1 ? 'file' : 'files';
          reloadUrl += '?flash=' + encodeURIComponent(d.new_count + ' new ' + noun + ' processed') + '&ft=ok';
        }
        setTimeout(() => location.href = reloadUrl, 1500);
      }
    }
  }, 1200);
}
// Keyboard triage for act items (Brief State only)
(function() {
  var _focusedIdx = -1;
  function _actItems() { return Array.from(document.querySelectorAll('[data-act-id]')); }
  function _setFocus(idx) {
    var items = _actItems();
    if (!items.length) return;
    items.forEach(function(el) { el.classList.remove('ta-bs-item-focused'); });
    _focusedIdx = Math.max(0, Math.min(idx, items.length - 1));
    items[_focusedIdx].classList.add('ta-bs-item-focused');
    items[_focusedIdx].scrollIntoView({block:'nearest'});
  }
  function _submitAction(el, selector) {
    var btn = el.querySelector(selector);
    if (btn) btn.closest('form') ? btn.closest('form').submit() : btn.click();
  }
  document.addEventListener('keydown', function(e) {
    if (['INPUT','TEXTAREA','SELECT'].includes(document.activeElement.tagName)) return;
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    var items = _actItems();
    if (!items.length) return;
    if (_focusedIdx < 0) _focusedIdx = 0;
    var el = items[_focusedIdx];
    if (e.key === 'ArrowDown' || e.key === 'j') { e.preventDefault(); _setFocus(_focusedIdx + 1); return; }
    if (e.key === 'ArrowUp'   || e.key === 'i') { e.preventDefault(); _setFocus(_focusedIdx - 1); return; }
    if (e.key === 'k') { e.preventDefault(); _submitAction(el, '[data-act-action="done"]'); return; }
    if (e.key === 'd') {
      e.preventDefault();
      var dropBtn = el.querySelector('[data-act-action="drop"]');
      if (dropBtn) {
        var frm = dropBtn.closest('form');
        if (frm && confirm('Drop this item? It will be marked dropped.')) frm.submit();
      }
      return;
    }
    if (e.key === '1') { e.preventDefault(); var id = el.dataset.actId; if(id) deferQuick(id,1); return; }
    if (e.key === '3') { e.preventDefault(); var id = el.dataset.actId; if(id) deferQuick(id,3); return; }
    if (e.key === 'm') { e.preventDefault(); var id = el.dataset.actId; if(id) deferQuick(id,0); return; }
  });
  // Auto-focus first item on page load unless URL hash targets a specific section
  if (document.querySelector('[data-act-id]') && !window.location.hash) {
    setTimeout(function(){_setFocus(0);}, 50);
  }
})();

// Source drawer
async function openSourceDrawer(itemId, sourcePulse) {
  const drawer = document.getElementById('source-drawer');
  const title = document.getElementById('source-drawer-title');
  const content = document.getElementById('source-drawer-content');
  title.textContent = sourcePulse || 'Source';
  content.textContent = 'Loading…';
  drawer.classList.add('open');
  try {
    const resp = await fetch('/source/' + encodeURIComponent(itemId));
    const data = await resp.json();
    content.textContent = data.text || '(empty)';
  } catch(e) {
    content.textContent = 'Failed to load: ' + e;
  }
}
function closeSourceDrawer() {
  document.getElementById('source-drawer').classList.remove('open');
}
document.addEventListener('keydown', function(e) {
  if (e.key === 'Escape') closeSourceDrawer();
});

// Meeting Prep
async function runMeetingPrep() {
  const program = document.getElementById('prep-program').value;
  if (!program) { alert('Select a program first'); return; }
  const context = document.getElementById('prep-context').value;
  const btn = document.getElementById('prep-submit');
  btn.disabled = true; btn.textContent = 'Prepping…';
  try {
    const resp = await fetch('/meeting-prep', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({program, context})
    });
    const data = await resp.json();
    const out = document.getElementById('prep-output');
    if (data.bullets && data.bullets.length) {
      out.innerHTML = data.bullets.map(b => '<div class="ta-prep-bullet">' + b.replace(/[*][*]([^*]+)[*][*]/g, '<strong>$1</strong>') + '</div>').join('');
    } else {
      out.innerHTML = '<div class="ta-prep-bullet ta-muted">No bullets returned.</div>';
    }
    out.style.display = 'block';
  } catch(e) {
    const out = document.getElementById('prep-output');
    out.innerHTML = '<div class="ta-prep-bullet" style="color:var(--slds-g-color-error-2,#c23934)">Request failed: ' + e + '</div>';
    out.style.display = 'block';
  }
  btn.disabled = false; btn.textContent = 'Prep';
}

// Refresh signals (program pulse sweep)
function refreshSignals() {
  const btn = document.getElementById('prep-refresh-btn');
  const prepBtn = document.getElementById('prep-submit');
  btn.disabled = true; btn.textContent = 'Refreshing…';
  if (prepBtn) prepBtn.disabled = true;
  const form = document.createElement('form');
  form.method = 'post';
  form.action = '/synthesize';
  const modeInput = document.createElement('input');
  modeInput.type = 'hidden'; modeInput.name = 'mode'; modeInput.value = 'program-pulse';
  form.appendChild(modeInput);
  document.body.appendChild(form);
  startPoll('Running Program Pulse sweep…');
  form.submit();
}

// Career full re-read guard
function careerSubmit(form, startPollFn) {
  const full = form.querySelector('#career-full');
  if (full && full.checked) {
    if (!confirm('Full re-read will process all analyzed files through Opus. This may take 10+ minutes and cost $5–15. Proceed?')) return false;
  }
  startPollFn('Running Career Trajectory review…');
  return true;
}

// Prevent double-submission on all brief-state action forms.
// Synthesis forms use startPoll() which reloads the page, so they self-reset.
document.addEventListener('submit', function(e) {
  const form = e.target;
  // Don't lock synthesis/analysis forms — startPoll shows status independently.
  if (form.action && (
      form.action.includes('/synthesize') ||
      form.action.includes('/run-analysis')
  )) return;
  // Defer: a submit button disabled during the event is left out of the form data,
  // which drops its name=value (e.g. the /speakers verdict).
  setTimeout(function() {
    form.querySelectorAll('button[type=submit]').forEach(function(btn) {
      btn.disabled = true;
      btn.style.opacity = '0.5';
    });
  }, 0);
});

// Auto-resume polling if server reports a job in-flight when page loads.
// Also fires on bfcache restore (pageshow persisted=true) so the banner
// doesn't stay stuck after back-navigation to a page with a running job.
(function() {
  function _maybeResume() {
    {% if job_running %}
    if (!_pollTimer) startPoll({{ job_label | tojson }} + '…');
    {% endif %}
  }
  _maybeResume();
  window.addEventListener('pageshow', function(e) {
    if (e.persisted) _maybeResume();
  });
})();

// ── Persist <details> open/closed state across page reloads ──
(function() {
  if (typeof sessionStorage === 'undefined') return;
  var KEY = 'bs-details-state';
  function stateKey(el) {
    // Prefer explicit data-persist-key for stable identity across reloads
    if (el.dataset && el.dataset.persistKey) return KEY + ':' + el.dataset.persistKey;
    var card = el.closest('[id]');
    var cardId = card ? card.id : 'root';
    var all = Array.from(document.querySelectorAll('details'));
    return KEY + ':' + cardId + ':' + all.indexOf(el);
  }
  // Restore on load
  document.querySelectorAll('details').forEach(function(el) {
    var k = stateKey(el);
    var saved = sessionStorage.getItem(k);
    if (saved === 'open') el.open = true;
    else if (saved === 'closed') el.open = false;
  });
  // Save on toggle
  document.addEventListener('toggle', function(e) {
    var el = e.target;
    if (el.tagName !== 'DETAILS') return;
    sessionStorage.setItem(stateKey(el), el.open ? 'open' : 'closed');
  }, true);
})();

// ── Program order drag-to-reorder ──
(function() {
  var list = document.getElementById('prog-order-list');
  if (!list) return;
  var dragItem = null;
  list.addEventListener('dragstart', function(e) {
    dragItem = e.target.closest('.prog-order-item');
    if (dragItem) { dragItem.style.opacity = '0.4'; e.dataTransfer.effectAllowed = 'move'; }
  });
  list.addEventListener('dragend', function() {
    if (dragItem) { dragItem.style.opacity = ''; dragItem = null; }
    list.querySelectorAll('.prog-order-item').forEach(function(el) { el.style.outline = ''; });
  });
  list.addEventListener('dragover', function(e) {
    e.preventDefault();
    var target = e.target.closest('.prog-order-item');
    if (target && target !== dragItem) target.style.outline = '2px dashed var(--slds-g-color-brand-2, #0176d3)';
  });
  list.addEventListener('dragleave', function(e) {
    var target = e.target.closest('.prog-order-item');
    if (target) target.style.outline = '';
  });
  list.addEventListener('drop', function(e) {
    e.preventDefault();
    var target = e.target.closest('.prog-order-item');
    if (!target || target === dragItem || !dragItem) return;
    target.style.outline = '';
    var items = Array.from(list.querySelectorAll('.prog-order-item'));
    var di = items.indexOf(dragItem), ti = items.indexOf(target);
    if (di < ti) list.insertBefore(dragItem, target.nextSibling);
    else list.insertBefore(dragItem, target);
    var order = Array.from(list.querySelectorAll('.prog-order-item')).map(function(el) { return el.dataset.key; });
    fetch('/brief-state/prog-order', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({order: order})
    });
  });
})();

// Always start ops-drawer details closed — browser restore can re-open these
document.querySelectorAll('details.ta-ops-drawer').forEach(function(d) {
  d.removeAttribute('open');
});
</script>
</body>
</html>
"""

_HOME_BODY = """\
{% if flash %}<div class="ta-flash ta-flash-{{ flash_type }}">{{ flash }}</div>{% endif %}
{% if tags_error %}<div class="ta-flash ta-flash-err" role="alert">{{ tags_error }}</div>{% endif %}
{% if job_running %}
<div id="job-running-banner" class="ta-flash ta-flash-info" style="display:flex;align-items:center;gap:8px">
  <span class="ta-spinner"></span>
  <strong>Running {{ job_label }}…</strong> This takes a few minutes. The page will refresh automatically when done.
</div>
{% endif %}

<div class="ta-stats">
  <div class="ta-stat"><div class="val">{{ stat_rows|selectattr("mode","ne","synthesis")|list|length }}</div><div class="lbl">Total analyzed</div></div>
  <div class="ta-stat"><div class="val">{{ stat_rows|selectattr("mode","eq","transcript")|list|length }}</div><div class="lbl">Transcripts</div></div>
  <div class="ta-stat"><div class="val">{{ stat_rows|selectattr("mode","eq","notes")|list|length }}</div><div class="lbl">Notes filed</div></div>
  <div class="ta-stat"><div class="val">{{ stat_rows|selectattr("mode","eq","synthesis")|list|length }}</div><div class="lbl">Syntheses</div></div>
  <div class="ta-stat"><div class="val">${{ "%.2f"|format(total_cost) }}</div><div class="lbl">Total cost</div></div>
  {% if last_analyzed %}
  <div class="ta-stat"><div class="val" style="font-size:13px{% if last_analyzed_stale == 'danger' %};color:var(--slds-g-color-error-2,#c23934){% elif last_analyzed_stale == 'warn' %};color:var(--slds-g-color-warning-2,#dd7a01){% endif %}">{{ last_analyzed }}</div><div class="lbl">Last analyzed</div></div>
  {% endif %}
</div>

<div class="ta-card">
  <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:10px">
    <h2 id="files-heading" style="margin:0" data-total="{{ total_rows }}">Analyzed files — {% if rows|length != total_rows %}{{ rows|length }} of {% endif %}{{ total_rows }} total</h2>
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
      <div id="files-loc" role="group" aria-label="Show analyses by location" data-loc="{{ loc }}" style="display:inline-flex;gap:2px">
        {% for key, label in (("root", "Root"), ("archived", "Archived"), ("all", "All")) %}
        <button type="button" class="ta-btn ta-btn-secondary ta-btn-sm" data-loc="{{ key }}" aria-pressed="{{ 'true' if loc == key else 'false' }}" onclick="filesNav('loc','{{ key }}')">{{ label }}</button>
        {% endfor %}
      </div>
      <div id="files-scope" role="group" aria-label="Show analyses by scope" data-scope="{{ scope }}" style="display:inline-flex;gap:2px">
        {% for key, label in (("all", "All scopes"), ("siemens", "Siemens"), ("nonsiemens", "Non-Siemens"), ("personal", "Personal")) %}
        <button type="button" class="ta-btn ta-btn-secondary ta-btn-sm" data-scope-key="{{ key }}" aria-pressed="{{ 'true' if scope == key else 'false' }}" onclick="filesNav('scope','{{ key }}')">{{ label }}</button>
        {% endfor %}
      </div>
      <input id="files-search" type="search" aria-label="Filter analyzed files by text or tag (e.g. person:alice, type:design-review)" placeholder="Filter text or tag…" oninput="filesFilter()"
             style="padding:3px 8px;font-size:12px;border:1px solid var(--slds-g-color-border-1,#e5e5e5);border-radius:4px;width:180px">
      <button class="ta-btn ta-btn-secondary ta-btn-sm" id="bulk-classify-btn" onclick="bulkClassify()" title="Auto-classify all unassigned files using the keyword classifier">
        Auto-classify unassigned
      </button>
      <span id="bulk-classify-status" style="font-size:11px;color:var(--slds-g-color-on-surface-4,#706e6b)"></span>
    </div>
  </div>
  {% if total_rows and not rows %}
  <div style="padding:24px 0;text-align:center;font-size:13px;color:var(--slds-g-color-on-surface-4,#706e6b)">No analyzed files match the current Location / Scope filters.</div>
  {% elif rows %}
  <table id="files-table">
    <thead>
      <tr>
        <th>Date</th><th>Analysis</th><th>Category</th><th>Project</th><th></th>
      </tr>
    </thead>
    <tbody id="files-tbody">
    {% for r in rows %}
    <tr data-search="{{ r.analyzed_at[:10] }} {{ r.output }} {{ r.source }} {{ r.category }} {{ r.program }} {{ r.scope }} {{ r.tags|join(' ') }} {{ r.derived_tags|join(' ') }}" data-participants="{{ r.participants }}" data-archived="{{ '1' if r.archived else '0' }}" data-scope="{{ r.scope }}" data-aid="{{ r.aid }}">
      <td class="ta-muted" style="white-space:nowrap">{{ r.analyzed_at[:10] }}</td>
      <td class="td-source">
        {% if r.redacted %}
          <span class="ta-muted" title="Personal item — choose the Personal scope filter to see details">(personal item)</span>
          {% if r.scope and r.scope != "siemens" %}<span class="ta-badge ta-badge-scope-{{ r.scope }}" title="Scope source: {{ r.scope_source }}">{{ r.scope }}</span>{% endif %}
        {% elif r.output_path %}
          <a class="ta-quick-link" href="/open-file?back=files&path={{ r.output_path|urlencode }}" title="Open analysis — {{ r.output_path }}">{{ r.output or r.source }}</a>
          {% if r.archived %}<span class="ta-badge ta-badge-archived" title="In Analyzed/_Archive — consumed by a Daily/Weekly synthesis">archived</span>{% endif %}
          {% if r.scope and r.scope != "siemens" %}<span class="ta-badge ta-badge-scope-{{ r.scope }}" title="Scope source: {{ r.scope_source }}">{{ r.scope }}</span>{% endif %}
          {% if r.period_label %}<span class="ta-badge ta-badge-range" title="Covered range ({{ r.period_source or 'unknown' }})">{{ r.period_label }}</span>{% endif %}
          {% if r.period_label and r.period_source == "model" %}<span class="ta-badge ta-badge-check-dates" title="Covered range was inferred by the model — verify">check dates</span>{% endif %}
          {% for t in r.tags %}<button type="button" class="ta-badge ta-badge-tag" data-tag="{{ t }}" aria-label="Filter by tag {{ t }}" title="Filter by tag">{{ t }}</button>{% endfor %}
        {% else %}
          <span title="{{ r.source }} (analysis file not found)">{{ r.output or r.source }}</span>
        {% endif %}
      </td>
      <td>
        {% if r.mode == "notes" %}
          <span class="ta-badge ta-badge-notes">notes</span>
        {% elif r.category %}
          <span class="ta-badge ta-badge-{{ r.category|lower }}">{{ r.category }}</span>
        {% endif %}
      </td>
      <td style="white-space:nowrap">
        {% if r.mode not in ("synthesis",) and r.output and not r.redacted %}
        <form method="post" action="/files/set-program" style="display:inline-flex;gap:4px;align-items:center">
          <input type="hidden" name="output" value="{{ r.output }}">
          <input type="hidden" name="loc" value="{{ loc }}">
          <input type="hidden" name="scope" value="{{ scope }}">
          <select name="program" class="ta-btn ta-btn-secondary ta-btn-sm"
                  style="padding:2px 4px;font-size:11px;max-width:140px{% if r.program_overridden %};font-weight:600{% endif %}"
                  onchange="this.form.submit()" title="{% if r.program_overridden %}Manually overridden{% else %}Auto-classified{% endif %}">
            {% set sel = r.scope if r.scope in synthetic_keys else r.program %}
            <option value="">— {% if r.program_admin %}internal{% elif r.scope == "other-client" %}other-client{% else %}project{% endif %} —</option>
            {% for p in programs %}<option value="{{ p.key }}" {% if sel == p.key %}selected{% endif %}>{{ p.label }}</option>{% endfor %}
          </select>
          {% if r.program_overridden %}<span title="Manually overridden" style="font-size:10px;color:var(--slds-g-color-brand-2,#0176d3)">✎</span>{% endif %}
        </form>
        {% else %}
        <span class="ta-muted">—</span>
        {% endif %}
      </td>
      <td class="ta-row-actions">
        {% if not r.redacted %}
        {# Personal rows (Personal filter) expose only the scope group: downloads are refused server-side anyway. #}
        {% set dl_ok = r.aid and r.output_path and r.scope != "personal" and r.mode != "synthesis" %}
        {% set can_dl_src = dl_ok and r.source_path %}
        {% set can_open_src = r.source_path and r.scope != "personal" %}
        {% set can_dl_out = dl_ok and r.output_path %}
        {% set can_scope = r.scope and r.aid and not tags_error %}
        {# POST /files/set-tags refuses personal items, so the Personal view gets no editor. #}
        {% set can_tags = can_scope and r.output_path and r.scope != "personal" and r.mode != "synthesis" %}
        <button type="button" class="ta-btn ta-btn-secondary ta-btn-sm ta-menu-btn" id="ta-mb-{{ loop.index }}"
                aria-haspopup="menu" aria-expanded="false" aria-controls="ta-menu-{{ loop.index }}"
                aria-label="Actions for {{ r.output or r.source }}" title="Actions">⋯</button>
        <div class="ta-menu" id="ta-menu-{{ loop.index }}" role="menu" aria-labelledby="ta-mb-{{ loop.index }}" hidden>
          <div role="group" aria-label="Details" class="ta-menu-group ta-menu-info">
            <div class="ta-menu-info-row"><span>Model</span><span>{{ r.model or "—" }}</span></div>
            <div class="ta-menu-info-row"><span>Cost</span><span>${{ "%.3f"|format(r.cost) }}</span></div>
            <div class="ta-menu-info-row"><span>Shareable</span><span>{% if r.shareable %}<span style="color:var(--slds-g-color-success-2,#2e844a)">✓ yes</span>{% else %}no{% endif %}</span></div>
          </div>
          {% if can_dl_src %}<a role="menuitem" tabindex="-1" class="ta-menu-item" href="/files/download?aid={{ r.aid }}&kind=transcript" download>Download transcript</a>{% endif %}
          {% if can_open_src %}<a role="menuitem" tabindex="-1" class="ta-menu-item" href="/open-file?back=files&path={{ r.source_path|urlencode }}" title="Open source transcript locally — {{ r.source }}">Open transcript</a>{% endif %}
          {% if can_dl_out %}<a role="menuitem" tabindex="-1" class="ta-menu-item" href="/files/download?aid={{ r.aid }}&kind=analysis" download>Download analysis</a>{% endif %}
          {% if can_tags %}<button type="button" role="menuitem" tabindex="-1" class="ta-menu-item" aria-haspopup="dialog" data-aid="{{ r.aid }}" data-tags-json="{{ r.tags|tojson }}">Edit tags…</button>{% endif %}
          {% if can_scope %}
          <div role="group" aria-label="Change scope" class="ta-menu-group">
            <div class="ta-menu-heading" aria-hidden="true">Change scope</div>
            {% for s in scope_choices %}
            {% if r.scope == s %}
            <button type="button" role="menuitem" tabindex="-1" class="ta-menu-item" data-aid="{{ r.aid }}" data-to="{{ s }}" aria-current="true" disabled>{{ s }} <span class="ta-menu-check">✓ current</span></button>
            {% else %}
            <button type="button" role="menuitem" tabindex="-1" class="ta-menu-item" data-aid="{{ r.aid }}" data-to="{{ s }}"{% if s == "personal" or r.scope == "personal" %} title="Asks for confirmation first"{% endif %}>{{ s }}{% if s == "personal" or r.scope == "personal" %} <span class="ta-menu-check">confirm…</span>{% endif %}</button>
            {% endif %}
            {% endfor %}
          </div>
          {% endif %}
        </div>
        {% endif %}
      </td>
    </tr>
    {% endfor %}
    </tbody>
  </table>
  {% if not tags_error %}
  <form id="files-scope-form" method="post" action="/files/set-scope" hidden>
    <input type="hidden" name="aid" value="">
    <input type="hidden" name="to" value="">
    <input type="hidden" name="loc" value="{{ loc }}">
    <input type="hidden" name="scope" value="{{ scope }}">
  </form>
  <datalist id="files-tag-vocab">{% for t in tag_vocab %}<option value="{{ t }}"></option>{% endfor %}</datalist>
  <dialog id="files-tags-dialog" aria-labelledby="files-tags-title">
    <form method="post" action="/files/set-tags" id="files-tags-form">
      <h3 id="files-tags-title">Edit tags</h3>
      <input type="hidden" name="aid" value="">
      <input type="hidden" name="tags" value="">
      <input type="hidden" name="loc" value="{{ loc }}">
      <input type="hidden" name="scope" value="{{ scope }}">
      <div class="ta-tags-add">
        <label class="ta-sr-only" for="files-tags-input">New tag</label>
        <input id="files-tags-input" type="text" list="files-tag-vocab" maxlength="40" autocomplete="off" placeholder="Add a tag…">
        <button type="button" class="ta-btn ta-btn-secondary ta-btn-sm" id="files-tags-add">Add</button>
      </div>
      <div class="ta-tags-current" id="files-tags-current" role="group" aria-label="Current tags"></div>
      <div class="ta-tags-msg" id="files-tags-msg" role="status" aria-live="polite"></div>
      <div class="ta-tags-actions">
        <button type="button" class="ta-btn ta-btn-secondary ta-btn-sm" id="files-tags-cancel">Cancel</button>
        <button type="submit" class="ta-btn ta-btn-sm">Save</button>
      </div>
    </form>
  </dialog>
  {% endif %}
  <div id="files-pagination" style="display:flex;align-items:center;gap:10px;margin-top:12px;padding-top:10px;border-top:1px solid var(--slds-g-color-border-1,#e5e5e5);font-size:12px;color:var(--slds-g-color-on-surface-4,#706e6b)">
    <button class="ta-btn ta-btn-secondary ta-btn-sm" id="files-prev" onclick="filesPage(-1)">← Prev</button>
    <span id="files-page-info"></span>
    <button class="ta-btn ta-btn-secondary ta-btn-sm" id="files-next" onclick="filesPage(1)">Next →</button>
    <span style="margin-left:auto">
      Show
      <select id="files-per-page" onchange="filesSetPerPage()" style="padding:2px 4px;font-size:11px;border:1px solid var(--slds-g-color-border-1,#e5e5e5);border-radius:4px">
        <option value="25">25</option>
        <option value="50">50</option>
        <option value="100">100</option>
        <option value="0">All</option>
      </select>
      per page
    </span>
  </div>
  {% else %}
  <div style="padding:24px 0;display:flex;flex-direction:column;align-items:center;gap:8px;color:var(--slds-g-color-on-surface-4,#706e6b)">
    <span style="font-size:28px;opacity:0.4">⏳</span>
    <span style="font-size:13px">No analyzed files yet</span>
    <span style="font-size:12px;max-width:340px;text-align:center;opacity:0.7">Drop transcripts into the Call Transcripts inbox and hit <strong style="color:var(--slds-g-color-on-surface-2,#181818)">Run Analysis</strong> on Brief State.</span>
  </div>
  {% endif %}
</div>
<script>
(function() {
  var _rows, _filtered, _page = 0, _perPage = 25;

  function init() {
    _rows = Array.from(document.querySelectorAll('#files-tbody tr'));
    applyFilters();
  }

  // Location and Scope are applied server-side (?loc= / ?scope=); only the text box filters here.
  function applyFilters() {
    var q = ((document.getElementById('files-search') || {}).value || '').toLowerCase();
    _filtered = _rows.filter(function(r) {
      if (!q) return true;
      return ((r.dataset.search || '') + ' ' + (r.dataset.participants || '')).toLowerCase().includes(q);
    });
    var h = document.getElementById('files-heading');
    if (h) {
      var all = parseInt(h.dataset.total, 10);
      h.textContent = 'Analyzed files — ' + (_filtered.length === all ? '' : _filtered.length + ' of ') + all + ' total';
    }
    _page = 0; render();
  }

  function render() {
    var total = _filtered.length;
    var perPage = _perPage === 0 ? total : _perPage;
    var totalPages = perPage === 0 ? 1 : Math.max(1, Math.ceil(total / perPage));
    if (_page >= totalPages) _page = totalPages - 1;
    if (_page < 0) _page = 0;
    var start = _page * perPage;
    var end = perPage === 0 ? total : Math.min(start + perPage, total);

    closeMenu(false);
    _rows.forEach(function(r) { r.style.display = 'none'; });
    _filtered.slice(start, end).forEach(function(r) { r.style.display = ''; });

    var info = document.getElementById('files-page-info');
    if (info) info.textContent = total === 0 ? 'No results' : (start + 1) + '–' + end + ' of ' + total;
    var prev = document.getElementById('files-prev');
    var next = document.getElementById('files-next');
    if (prev) prev.disabled = _page === 0;
    if (next) next.disabled = _page >= totalPages - 1;
    var pg = document.getElementById('files-pagination');
    if (pg) pg.style.display = total <= (_perPage === 0 ? total + 1 : _perPage) && _perPage !== 0 && total <= _perPage ? 'none' : 'flex';
  }

  // Row actions menu: one open at a time, fixed-positioned against the button.
  var _openBtn = null;
  function menuFor(btn) { return document.getElementById(btn.getAttribute('aria-controls')); }
  function menuItems(menu) {
    return Array.from(menu.querySelectorAll('[role="menuitem"]')).filter(function(i) { return !i.disabled; });
  }
  function closeMenu(refocus) {
    if (!_openBtn) return;
    var btn = _openBtn;
    _openBtn = null;
    menuFor(btn).hidden = true;
    btn.setAttribute('aria-expanded', 'false');
    if (refocus) btn.focus();
  }
  function placeMenu(btn, menu) {
    var r = btn.getBoundingClientRect();
    var h = menu.offsetHeight, w = menu.offsetWidth, gap = 4;
    var below = window.innerHeight - r.bottom;
    var top = (below < h + gap && r.top > below) ? Math.max(gap, r.top - h - gap) : r.bottom + gap;
    var left = Math.min(Math.max(gap, r.right - w), window.innerWidth - w - gap);
    menu.style.top = top + 'px';
    menu.style.left = left + 'px';
  }
  function openMenu(btn, focusLast) {
    if (_openBtn === btn) return;
    closeMenu(false);
    var menu = menuFor(btn);
    menu.hidden = false;
    placeMenu(btn, menu);
    btn.setAttribute('aria-expanded', 'true');
    _openBtn = btn;
    var items = menuItems(menu);
    if (items.length) items[focusLast ? items.length - 1 : 0].focus();
  }
  document.addEventListener('click', function(e) {
    var btn = e.target.closest('.ta-menu-btn');
    if (btn) {
      if (_openBtn === btn) closeMenu(true); else openMenu(btn, false);
      return;
    }
    var chip = e.target.closest('#files-tbody .ta-badge-tag');
    if (chip) {
      var box = document.getElementById('files-search');
      if (box) { box.value = chip.dataset.tag; applyFilters(); box.focus(); }
      return;
    }
    var item = e.target.closest('.ta-menu [role="menuitem"]');
    if (item && item.dataset.tagsJson !== undefined) {
      var opener = _openBtn;
      closeMenu(false);
      openTagsDialog(item, opener);
      return;
    }
    if (item && item.dataset.to) {
      var f = document.getElementById('files-scope-form');
      if (!f || item.disabled) return;
      f.elements.aid.value = item.dataset.aid;
      f.elements.to.value = item.dataset.to;
      closeMenu(false);
      f.submit();
      return;
    }
    if (item) { closeMenu(false); return; }  // links: let the navigation/download proceed
    if (_openBtn && !e.target.closest('.ta-menu')) closeMenu(false);
  });
  document.addEventListener('keydown', function(e) {
    var btn = e.target.closest && e.target.closest('.ta-menu-btn');
    if (btn && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
      e.preventDefault();
      openMenu(btn, e.key === 'ArrowUp');
      return;
    }
    if (!_openBtn) return;
    var menu = menuFor(_openBtn);
    if (e.key === 'Escape') { e.preventDefault(); closeMenu(true); return; }
    if (!menu.contains(e.target)) return;
    if (e.key === 'Tab') { closeMenu(false); return; }
    var items = menuItems(menu), i = items.indexOf(document.activeElement);
    if (!items.length) return;
    var next = null;
    if (e.key === 'ArrowDown') next = items[(i + 1) % items.length];
    else if (e.key === 'ArrowUp') next = items[(i - 1 + items.length) % items.length];
    else if (e.key === 'Home') next = items[0];
    else if (e.key === 'End') next = items[items.length - 1];
    else if ((e.key === ' ' || e.key === 'Spacebar') && e.target.tagName === 'A') { e.preventDefault(); e.target.click(); }
    if (next) { e.preventDefault(); next.focus(); }
  });
  // A fixed menu would drift from its button; closing is simpler than tracking.
  window.addEventListener('resize', function() { closeMenu(false); });
  window.addEventListener('scroll', function() { closeMenu(false); }, true);

  // Tag editor: one shared <dialog>; the working list lives here and is
  // serialised to the hidden `tags` field on submit. The server re-normalizes
  // and is the authority; this mirror only gives early feedback.
  var _tags = [], _tagsOpener = null;
  var _RESERVED = ['person', 'type', 'program', 'scope'];
  function tagsEl(id) { return document.getElementById(id); }
  function normTag(raw) {
    var t = raw.trim().toLowerCase().replace(/\s+/g, '-');
    if (!t) return {err: ''};
    if (t.length > 40) return {err: 'Tags are limited to 40 characters.'};
    var ns = t.indexOf(':') >= 0 ? t.split(':')[0] : '';
    if (_RESERVED.indexOf(ns) >= 0) return {err: '"' + ns + ':" is reserved for automatic tags.'};
    return {tag: t};
  }
  function renderTags() {
    var box = tagsEl('files-tags-current');
    box.textContent = '';
    _tags.forEach(function(t, i) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'ta-badge ta-badge-tag ta-tag-remove';
      b.textContent = t;
      b.setAttribute('aria-label', 'Remove tag ' + t);
      b.addEventListener('click', function() {
        _tags.splice(i, 1);
        renderTags();
        var rest = tagsEl('files-tags-current').querySelectorAll('button');
        (rest[Math.min(i, rest.length - 1)] || tagsEl('files-tags-input')).focus();
      });
      box.appendChild(b);
    });
    if (!_tags.length) box.textContent = 'No tags yet.';
  }
  function addPending() {
    var input = tagsEl('files-tags-input'), msg = tagsEl('files-tags-msg');
    var parts = input.value.split(',');
    for (var i = 0; i < parts.length; i++) {
      var n = normTag(parts[i]);
      if (n.err) { msg.textContent = n.err; return false; }
      if (n.tag && _tags.indexOf(n.tag) < 0) {
        if (_tags.length >= 20) { msg.textContent = 'At most 20 tags per file.'; return false; }
        _tags.push(n.tag);
      }
    }
    input.value = '';
    msg.textContent = '';
    renderTags();
    return true;
  }
  function openTagsDialog(item, opener) {
    var dlg = tagsEl('files-tags-dialog');
    if (!dlg) return;
    try { _tags = JSON.parse(item.dataset.tagsJson) || []; } catch (err) { _tags = []; }
    _tagsOpener = opener;
    var f = tagsEl('files-tags-form');
    f.elements.aid.value = item.dataset.aid;
    tagsEl('files-tags-input').value = '';
    tagsEl('files-tags-msg').textContent = '';
    renderTags();
    dlg.showModal();
    tagsEl('files-tags-input').focus();
  }
  (function wireTagsDialog() {
    var dlg = tagsEl('files-tags-dialog');
    if (!dlg) return;
    tagsEl('files-tags-add').addEventListener('click', function() { addPending(); tagsEl('files-tags-input').focus(); });
    tagsEl('files-tags-input').addEventListener('keydown', function(e) {
      if (e.key === 'Enter') { e.preventDefault(); addPending(); }
    });
    tagsEl('files-tags-cancel').addEventListener('click', function() { dlg.close(); });
    tagsEl('files-tags-form').addEventListener('submit', function(e) {
      if (!addPending()) { e.preventDefault(); tagsEl('files-tags-input').focus(); return; }
      this.elements.tags.value = _tags.join(',');
    });
    // Escape fires `cancel` then `close` natively; both paths land here.
    dlg.addEventListener('close', function() {
      if (_tagsOpener) _tagsOpener.focus();
      _tagsOpener = null;
    });
  })();

  window.filesPage = function(delta) { _page += delta; render(); };
  window.filesSetPerPage = function() {
    _perPage = parseInt(document.getElementById('files-per-page').value, 10);
    _page = 0; render();
  };
  window.filesFilter = applyFilters;
  window.filesNav = function(name, value) {
    var u = new URL(window.location.href);
    u.searchParams.delete('flash');
    u.searchParams.delete('ft');
    if (value === 'all') u.searchParams.delete(name); else u.searchParams.set(name, value);
    window.location.href = u.toString();
  };

  window.bulkClassify = function() {
    var btn = document.getElementById('bulk-classify-btn');
    var status = document.getElementById('bulk-classify-status');
    btn.disabled = true;
    status.textContent = 'Running…';
    fetch('/files/bulk-classify', {method: 'POST'})
      .then(function(r) { return r.json(); })
      .then(function(d) {
        status.textContent = d.message || 'Done';
        btn.disabled = false;
        if (d.count > 0) setTimeout(function() { window.location.reload(); }, 800);
      })
      .catch(function() { status.textContent = 'Error'; btn.disabled = false; });
  };

  document.addEventListener('DOMContentLoaded', init);
})();
</script>
"""

_SCOPE_CONFIRM_BODY = """\
<div class="ta-card">
  <h2>{% if plan.kind == "quarantine" %}Mark as personal{% else %}Move out of personal{% endif %} — confirm</h2>
  <p style="font-size:13px">Analysis: <strong>{{ plan.output }}</strong> → scope <strong>{{ plan.to }}</strong>.
     Nothing has changed yet; nothing changes until you press Confirm.</p>
  {% if plan.blockers %}
  <div class="ta-flash ta-flash-err" role="alert">
    <strong>Blocked — nothing will be changed:</strong>
    <ul>{% for b in plan.blockers %}<li>{{ b }}</li>{% endfor %}</ul>
  </div>
  {% endif %}
  <h3 style="font-size:13px;margin:12px 0 4px">What will happen, in this order</h3>
  <ol style="font-size:13px;line-height:1.6">
    <li>Set the manual scope tag to <strong>{{ plan.to }}</strong> in the file-tags sidecar{% if plan.kind == "quarantine" %} (written first, so synthesis excludes it even if a later step fails){% endif %}.</li>
    {% if plan.analyzed_move %}
    <li>Move <code>{{ rel(plan.analyzed_move[0]) }}</code> → <code>{{ rel(plan.analyzed_move[1]) }}</code> (refuses to overwrite).</li>
    {% endif %}
    {% if plan.kind == "quarantine" %}
    <li>{% if plan.shareable %}Delete the shareable sibling <code>{{ plan.shareable.name }}</code> (only if the move above succeeded).{% else %}No shareable sibling found — nothing to delete.{% endif %}</li>
    <li>{% if plan.source_move %}Move raw source <code>{{ plan.source_move[0].name }}</code> from <code>{{ rel(plan.source_move[0].parent) }}</code> → <code>{{ rel(plan.source_move[1].parent) }}</code> (refuses to overwrite); its transcript link is hidden afterwards.{% else %}Raw source: {{ plan.source_note }}.{% endif %}</li>
    <li>Drop {{ plan.items|length }} brief-state item{{ '' if plan.items|length == 1 else 's' }} sourced from this file{% if plan.items %}:
      <ul>{% for i in plan.items %}<li>[{{ i.type }}] {{ i.text }}</li>{% endfor %}</ul>{% else %}.{% endif %}</li>
    <li>{% if plan.alerts_note %}Alerts: {{ plan.alerts_note }}.{% else %}Remove {{ plan.alerts|length }} alert{{ '' if plan.alerts|length == 1 else 's' }} from alerts.json.{% endif %}</li>
    {% else %}
    <li>The shareable copy is <strong>not regenerated</strong>, and brief-state items dropped at quarantine are <strong>not restored</strong>.</li>
    {% endif %}
  </ol>
  {% if plan.kind == "quarantine" %}
  <h3 style="font-size:13px;margin:12px 0 4px">Review manually — not edited</h3>
  {% if plan.mentions %}
  <p style="font-size:12px" class="ta-muted">These synthesis outputs mention this file by title or id and may still contain its content:</p>
  <ul style="font-size:12px">{% for m in plan.mentions %}<li><code>{{ rel(m) }}</code></li>{% endfor %}</ul>
  {% else %}
  <p style="font-size:12px" class="ta-muted">No pulses, deltas, trajectories, or STATUS.md files mention it by title or id.</p>
  {% endif %}
  {% endif %}
  <div style="display:flex;gap:8px;margin-top:14px">
    {% if not plan.blockers %}
    <form method="post" action="/files/scope-apply">
      <input type="hidden" name="aid" value="{{ plan.aid }}">
      <input type="hidden" name="to" value="{{ plan.to }}">
      <input type="hidden" name="loc" value="{{ loc }}">
      <input type="hidden" name="scope" value="{{ scope }}">
      <button type="submit" class="ta-btn {% if plan.kind == 'quarantine' %}ta-btn-destructive{% endif %}">Confirm</button>
    </form>
    {% endif %}
    <a class="ta-btn ta-btn-secondary" href="{{ cancel_url }}">Cancel</a>
  </div>
</div>
"""

_SETTINGS_BODY = """\
{% if flash %}<div class="ta-flash ta-flash-{{ flash_type }}">{{ flash }}</div>{% endif %}

<div style="display:grid;grid-template-columns:1fr 1fr;gap:20px;align-items:start">

<form method="post" action="/settings">
<div class="ta-card" style="height:100%">
  <h2>Configuration</h2>
  <p style="font-size:12px;color:var(--slds-g-color-on-surface-4,#706e6b);margin-bottom:20px;line-height:1.6">
    Saved to <code class="ta-code-inline">~/.config/transcript-analyzer/.env</code>.
    Restart server for changes to take effect.
  </p>

  {% for key, label, kind, desc in fields %}
  <div class="ta-field">
    <label>{{ label }}</label>
    {% if kind == "toggle" %}
    <div class="ta-toggle-row">
      <label class="ta-toggle">
        <input type="checkbox" name="{{ key }}" {% if vals.get(key,'').lower() in ('1','true','yes','on') %}checked{% endif %}>
        <span class="ta-slider"></span>
      </label>
      <span style="font-size:12px;color:var(--slds-g-color-on-surface-4,#706e6b);margin:0">{{ desc }}</span>
    </div>
    {% else %}
    <input type="{{ kind }}" name="{{ key }}" value="{{ vals.get(key,'') }}" placeholder="{{ desc[:60] }}">
    <div class="ta-field .desc">{{ desc }}</div>
    {% endif %}
  </div>
  {% endfor %}

  <div style="padding-top:4px">
    <button type="submit" class="ta-btn">Save settings</button>
  </div>
</div>
</form>

<div style="display:flex;flex-direction:column;gap:20px">

<div class="ta-card">
  <h2>Diagnostics</h2>
  <div style="margin-bottom:16px">
    <a class="ta-quick-link" href="/open-log" style="font-size:13px;font-weight:600">Open run log</a>
    <div style="font-size:11px;color:var(--slds-g-color-on-surface-4,#706e6b);font-family:'SF Mono',monospace;margin-top:3px">{{ log_path }}</div>
  </div>
  <div style="padding-top:14px;border-top:1px solid var(--slds-g-color-border-1,#e5e5e5)">
    <div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.07em;color:var(--slds-g-color-on-surface-4,#706e6b);margin-bottom:10px">Server</div>
    <form method="post" action="/restart" style="display:inline"
          onsubmit="return confirm('Restart the dashboard server? This reloads code and .env changes. Any in-progress job will block the restart.');">
      <button type="submit" class="ta-btn ta-btn-secondary">↻ Restart server</button>
    </form>
    <div style="font-size:12px;color:var(--slds-g-color-on-surface-4,#706e6b);margin-top:8px">Re-execs in place to pick up code or <code class="ta-code-inline">.env</code> changes. Analysis runs fresh each time — this only refreshes the long-lived UI process.</div>
  </div>
</div>

<div class="ta-card">
  <h2>State backup</h2>
  <form method="post" action="/settings/backup-state" style="display:inline">
    <button type="submit" class="ta-btn ta-btn-secondary">Back up state now</button>
  </form>
  <div style="font-size:12px;color:var(--slds-g-color-on-surface-4,#706e6b);margin-top:8px">{{ backup_line }}</div>
</div>

<div class="ta-card">
  <h2>Display</h2>
  <div class="ta-field">
    <label>Color mode</label>
    <div class="ta-toggle-row">
      <label class="ta-toggle">
        <input type="checkbox" id="theme-toggle-input" onchange="toggleTheme()">
        <span class="ta-slider"></span>
      </label>
      <span style="font-size:12px;color:var(--slds-g-color-on-surface-4,#706e6b);margin:0">Dark mode</span>
    </div>
  </div>
</div>

<div class="ta-card">
  <h2>Content files</h2>
  <p style="font-size:12px;color:var(--slds-g-color-on-surface-4,#706e6b);margin-bottom:16px">Drive files — opens in your default editor.</p>
  {% for label, path in drive_files %}
  <div style="margin-bottom:10px;padding-bottom:10px;border-bottom:1px solid var(--slds-g-color-border-1,#e5e5e5)">
    <a class="ta-quick-link" href="/open-file?path={{ path }}" style="display:flex;flex-direction:column;gap:2px">
      <span style="font-weight:600;font-size:13px">{{ label }}</span>
      <span class="ta-muted" style="font-size:11px;font-family:'SF Mono',monospace">{{ path }}</span>
    </a>
  </div>
  {% endfor %}
  <div style="margin-top:-2px;padding-top:0;border-top:none"></div>
</div>

<div class="ta-card">
  <h2>Project order</h2>
  <p style="font-size:12px;color:var(--slds-g-color-on-surface-4,#706e6b);margin-bottom:12px;line-height:1.5">
    Drag to reorder. Controls grouping order across Brief State sections. Takes effect immediately.
  </p>
  <div id="prog-order-list" style="display:flex;flex-direction:column;gap:4px">
    {% for key in prog_order %}
    <div class="prog-order-item" data-key="{{ key }}" draggable="true"
         style="display:flex;align-items:center;gap:8px;padding:6px 10px;background:var(--slds-g-color-surface-2,#f3f3f3);border:1px solid var(--slds-g-color-border-1,#e5e5e5);border-radius:var(--slds-g-radius-border-2,0.25rem);cursor:grab;font-size:12px;user-select:none">
      <span style="color:var(--slds-g-color-border-2,#c9c7c5);font-size:14px">⠿</span>
      <span>{{ key }}</span>
    </div>
    {% endfor %}
  </div>
  <p style="margin-top:10px;font-size:11px;color:var(--slds-g-color-on-surface-4,#706e6b)">New projects not in this list appear at the bottom.</p>
</div>


<div class="ta-card">
  <h2>Re-push to STATUS.md</h2>
  <p style="font-size:12px;color:var(--slds-g-color-on-surface-4,#706e6b);margin-bottom:14px;line-height:1.6">
    Backfill rewrites a project's STATUS.md signal history from scratch using all files classified to it (including any overrides above). Use after correcting misclassified files.
  </p>
  {% for p in programs %}
  <form method="post" action="/files/backfill-program" style="display:inline-block;margin:0 4px 6px 0"
        onsubmit="return confirm('Backfill {{ p.label }}? This will re-write its STATUS.md Open signals section.');">
    <input type="hidden" name="program" value="{{ p.key }}">
    <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">↺ {{ p.label }}</button>
  </form>
  {% endfor %}
</div>

</div><!-- right column -->
</div><!-- grid -->
"""


_RUN_BODY = """\
{% if flash %}<div class="ta-flash ta-flash-{{ flash_type }}">{{ flash }}</div>{% endif %}
{% if job_running %}
<div id="job-running-banner" class="ta-flash ta-flash-info" style="display:flex;align-items:center;gap:8px">
  <span class="ta-spinner"></span>
  <strong>Running {{ job_label }}…</strong> The page will refresh when done.
</div>
{% endif %}

<div class="ta-card">
  <div class="ta-action-tier">
    <span class="ta-action-tier-label">Daily</span>
    <div class="ta-action-group">
      <form method="post" action="/run-analysis" onsubmit="startPoll('Running transcript analysis…')">
        <button type="submit" class="ta-btn">⚡ Run Analysis</button>
      </form>
    </div>
    <div class="ta-action-group">
      <form method="post" action="/synthesize" onsubmit="startPoll('Running Daily Pulse synthesis…')" style="display:flex;gap:6px;align-items:center">
        <input type="hidden" name="mode" value="daily">
        <button type="submit" class="ta-btn ta-btn-daily-pulse">▶ Daily Pulse</button>
        <label class="ta-sr-only" for="daily-date">Back-date (optional)</label>
        <input type="date" id="daily-date" name="date" title="Leave blank for today; pick a past date to back-date">
      </form>
    </div>
  </div>
  <div class="ta-action-tier">
    <span class="ta-action-tier-label">Periodic</span>
    <div class="ta-action-group">
      <form method="post" action="/synthesize" onsubmit="startPoll('Running Weekly Delta synthesis…')" style="display:flex;gap:6px;align-items:center">
        <input type="hidden" name="mode" value="weekly">
        <button type="submit" class="ta-btn ta-btn-periodic">▶ {% if last_weekly and last_weekly.bdays and last_weekly.bdays > 8 %}Weekly Delta ({{ last_weekly.bdays }}d catch-up){% else %}Weekly Delta{% endif %}</button>
        <label class="ta-sr-only" for="weekly-date">Week anchor date (optional)</label>
        <input type="date" id="weekly-date" name="date" title="Leave blank for this week">
        {% if last_weekly %}
          {% if last_weekly.label and last_weekly.bdays and last_weekly.bdays > 5 %}
          <span class="ta-weekly-nudge ta-weekly-nudge-orange" title="Last weekly was {{ last_weekly.label }}">Last: {{ last_weekly.label }}</span>
          {% elif not last_weekly.label %}
          <span class="ta-weekly-nudge ta-weekly-nudge-muted">Not yet run</span>
          {% endif %}
        {% endif %}
      </form>
    </div>
    <div class="ta-action-group">
      <form method="post" action="/synthesize" onsubmit="startPoll('Running catch-up — one pulse per backlog day…')" style="display:flex;gap:6px;align-items:center">
        <input type="hidden" name="mode" value="catch-up">
        <button type="submit" class="ta-btn ta-btn-periodic">▶ Catch Up</button>
        <label class="ta-sr-only" for="catchup-since">Since date (optional)</label>
        <input type="date" id="catchup-since" name="since" title="Start from this date (leave blank for full backlog)">
      </form>
    </div>
  </div>
  <div class="ta-action-tier">
    <span class="ta-action-tier-label">Rare</span>
    <div class="ta-action-group">
      <form method="post" action="/synthesize" id="career-form"
            onsubmit="return careerSubmit(this, startPoll)" style="display:flex;gap:6px;align-items:center">
        <input type="hidden" name="mode" value="career">
        <button type="submit" id="career-btn" class="ta-btn ta-btn-rare">▶ Career</button>
        <label style="font-size:11px;color:var(--slds-g-color-on-surface-4,#706e6b);display:inline-flex;align-items:center;gap:4px"
               title="Re-read ALL analyses to re-baseline. Off = incremental.">
          <input type="checkbox" name="full" value="1" id="career-full"
                 onchange="document.getElementById('career-btn').classList.toggle('ta-career-full-active',this.checked)"> full
        </label>
      </form>
    </div>
    <div class="ta-action-group">
      <form method="post" action="/synthesize" onsubmit="startPoll('Compiling Weekly Timecard…')" style="display:flex;gap:6px;align-items:center">
        <input type="hidden" name="mode" value="timecard">
        <button type="submit" class="ta-btn ta-btn-rare">▶ Timecard</button>
        <label class="ta-sr-only" for="timecard-date">Week date (optional)</label>
        <input type="date" id="timecard-date" name="date" title="Leave blank for current week">
      </form>
    </div>
  </div>
</div>

<div id="job-status" {% if not job_running %}style="display:none"{% endif %}>
  <h3>
    <span id="job-indicator"><span class="ta-spinner"></span> Running {{ job_label or "job" }}…</span>
    <span id="job-done" style="display:none">Done — refreshing…</span>
  </h3>
  <div id="job-output" role="log" aria-live="polite" aria-label="Job output">{{ job_output }}</div>
</div>
"""

_BRIEF_STATE_BODY = """\
{% if flash %}<div class="ta-flash ta-flash-{{ flash_type }}">{{ flash }}</div>{% endif %}
{% if job_running %}
<div id="job-running-banner" class="ta-flash ta-flash-info" style="display:flex;align-items:center;gap:8px">
  <span class="ta-spinner"></span>
  <strong>Running {{ job_label }}…</strong> The page will refresh when done.
</div>
{% endif %}

{# ── OVERDUE BANNER ── #}
{% set overdue_acts = act_items | selectattr('overdue') | list %}
{% if overdue_acts %}
<div class="ta-bs-brief-banner" role="region" aria-label="Overdue obligations">
  <div class="ta-bs-brief-banner-icon">
    <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
      <circle cx="8" cy="8" r="7.5" stroke="#c23934"/>
      <line x1="8" y1="4.5" x2="8" y2="9" stroke="#c23934" stroke-width="1.5" stroke-linecap="round"/>
      <circle cx="8" cy="11.5" r="0.75" fill="#c23934"/>
    </svg>
  </div>
  <div class="ta-bs-brief-banner-body">
    <div class="ta-bs-brief-banner-title">{{ overdue_acts|length }} overdue act{{ 's' if overdue_acts|length != 1 else '' }} — action required</div>
    <ul class="ta-bs-brief-banner-items">
      {% for item in overdue_acts %}
      <li>{{ item.text }}{% if item.days_overdue %} <span class="ta-badge ta-badge-overdue" style="font-size:10px">{{ item.days_overdue }}d overdue</span>{% endif %}</li>
      {% endfor %}
    </ul>
  </div>
</div>
{% endif %}

{# ── COUNT HELPERS ── #}
{% set waiting_count = delegate_items|length + they_owe_items|length %}
{% set inbox_count = candidate_items|length %}
{% set urgent_count = candidate_items | selectattr('urgency', 'equalto', 'high') | list | length %}

{# ── MACRO: inline project reassign select (auto-submits on change) ── #}
{% macro project_select(item, return_to) %}
<form method="post" action="/brief-state/assign-program/{{ item.id }}" style="display:inline">
  <input type="hidden" name="return_to" value="{{ return_to }}">
  <select name="program" class="ta-btn ta-btn-secondary ta-btn-sm" style="padding:2px 4px;font-size:11px;max-width:130px"
          onchange="this.form.submit()" title="Reassign project">
    <option value="">— project —</option>
    {% for p in programs %}<option value="{{ p.key }}" {% if item.program == p.key %}selected{% endif %}>{{ p.label }}</option>{% endfor %}
  </select>
</form>
{% endmacro %}

{# ── TAB BAR ── #}
<div class="ta-bs-tabs" role="tablist">
  <button class="ta-bs-tab active" role="tab" aria-selected="true" aria-controls="bs-panel-act" id="bs-tab-act" onclick="bsTab('act')">
    Act
    {% if act_items %}
    <span class="ta-bs-tab-count{% if overdue_acts %} urgent{% endif %}">{{ act_items|length }}</span>
    {% endif %}
  </button>
  <button class="ta-bs-tab" role="tab" aria-selected="false" aria-controls="bs-panel-watch" id="bs-tab-watch" onclick="bsTab('watch')">
    Watch
    {% if watch_items %}<span class="ta-bs-tab-count">{{ watch_items|length }}</span>{% endif %}
  </button>
  <button class="ta-bs-tab" role="tab" aria-selected="false" aria-controls="bs-panel-waiting" id="bs-tab-waiting" onclick="bsTab('waiting')">
    Waiting
    {% if waiting_count %}<span class="ta-bs-tab-count">{{ waiting_count }}</span>{% endif %}
  </button>
  {% if inbox_count %}
  <button class="ta-bs-tab" role="tab" aria-selected="false" aria-controls="bs-panel-inbox" id="bs-tab-inbox" onclick="bsTab('inbox')">
    Inbox
    <span class="ta-bs-tab-count{% if urgent_count %} urgent{% endif %}">{{ inbox_count }}</span>
  </button>
  {% endif %}
  <button class="ta-bs-tab" role="tab" aria-selected="false" aria-controls="bs-panel-closed" id="bs-tab-closed" onclick="bsTab('closed')">
    Closed
    {% if recent_closed %}<span class="ta-bs-tab-count">{{ recent_closed|length }}</span>{% endif %}
  </button>
</div>

{# ──────────────────────────────────────────── #}
{# ACT TAB                                      #}
{# ──────────────────────────────────────────── #}
<div class="ta-bs-panel active" id="bs-panel-act" role="tabpanel" aria-labelledby="bs-tab-act">

{# Pinned / Today's Focus — always at top of Act tab #}
{% if pinned_acts %}
<div class="ta-card" style="border-color:var(--slds-g-color-brand-2,#0176d3);border-width:2px;margin-bottom:16px">
  <h2 style="display:flex;align-items:center;gap:8px;color:var(--slds-g-color-brand-2,#0176d3)">
    ★ Today's Focus
    <span class="ta-bs-tab-count" style="background:#daeaf8;color:var(--slds-g-color-brand-2,#0176d3)">{{ pinned_acts|length }}</span>
  </h2>
  <table class="ta-rl">
    <thead><tr><th style="width:56%">Item</th><th>Project</th><th>From</th><th>Due</th><th></th></tr></thead>
    <tbody>
    {% for item in pinned_acts %}
    <tr class="{% if item.overdue %}ta-rl-overdue{% elif item.deadline and item.deadline <= today_iso %}ta-rl-due-soon{% endif %}" data-act-id="{{ item.id }}">
      <td class="ta-rl-item-text">
        {% if item.overdue %}<span class="ta-badge ta-badge-overdue" style="margin-right:6px">OVERDUE</span>{% endif %}
        <span id="atext-{{ item.id }}">{{ item.text }}</span>
        {% if item.loe %}<span class="ta-badge" style="background:var(--slds-g-color-surface-2,#f3f3f3);color:var(--slds-g-color-on-surface-4,#706e6b);font-size:10px;margin-left:5px">{{ item.loe }}</span>{% endif %}
        {% if item.source_pulse %}<a href="#" class="ta-quick-link" style="font-size:11px;margin-left:6px" onclick="openSourceDrawer('{{ item.id }}','{{ item.source_pulse }}');return false">↗</a>{% endif %}
      </td>
      <td class="ta-muted">{{ item.program or '—' }}</td>
      {% set _from = item.source_brief or item.source_analyzed or '' %}
      <td class="ta-muted" style="white-space:nowrap">{% if _from %}<a class="ta-quick-link" href="/open-file?path={{ analyzed_path }}/{{ _from }}">{{ _from[:10] }}</a>{% else %}—{% endif %}</td>
      <td class="ta-muted" style="white-space:nowrap">
        {% if item.deadline %}
        <span style="{% if item.overdue %}color:var(--slds-g-color-error-2,#c23934);font-weight:600{% elif item.deadline <= today_iso %}color:var(--slds-g-color-warning-2,#dd7a01){% endif %}">{{ item.deadline }}</span>
        {% else %}—{% endif %}
      </td>
      <td>
        <div class="ta-rl-actions">
          <form method="post" action="/brief-state/close/{{ item.id }}" style="display:inline">
            <input type="hidden" name="status" value="complete">
            <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm" data-act-action="done">Done</button>
          </form>
          <button type="button" class="ta-btn ta-btn-secondary ta-btn-sm" onclick="deferQuick('{{ item.id }}',1)" data-act-action="defer1">+1d</button>
          <button type="button" class="ta-btn ta-btn-secondary ta-btn-sm" onclick="deferQuick('{{ item.id }}',3)" data-act-action="defer3">+3d</button>
          <button type="button" class="ta-btn ta-btn-secondary ta-btn-sm" onclick="deferQuick('{{ item.id }}',0)" data-act-action="defermon">Mon</button>
          <details class="ta-ops-drawer" style="display:inline-block;position:relative">
            <summary class="ta-btn ta-btn-secondary ta-btn-sm" style="list-style:none;cursor:pointer;padding:4px 8px">…</summary>
            <div style="position:absolute;background:var(--slds-g-color-surface-1,#fff);border:1px solid var(--slds-g-color-border-1,#e5e5e5);border-radius:6px;padding:10px;margin-top:4px;z-index:20;min-width:220px;right:0;white-space:nowrap">
              <form method="post" action="/brief-state/close/{{ item.id }}" style="margin-bottom:6px" onsubmit="return confirm('Drop this item?');">
                <input type="hidden" name="status" value="dropped">
                <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm" style="width:100%">Drop</button>
              </form>
              <form method="post" action="/brief-state/defer/{{ item.id }}" style="display:flex;gap:4px;align-items:center;margin-bottom:6px">
                <input type="hidden" name="return_to" value="inbox">
                <input type="date" name="target" required style="width:120px">
                <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Defer to…</button>
              </form>
              <form method="post" action="/brief-state/loe/{{ item.id }}" style="display:flex;gap:4px;align-items:center;margin-bottom:6px">
                <input type="hidden" name="return_to" value="inbox">
                <select name="loe" class="ta-btn ta-btn-secondary ta-btn-sm" style="padding:3px 6px;font-size:11px">
                  <option value="">LoE…</option>
                  <option value="S" {% if item.loe == 'S' %}selected{% endif %}>S (&lt;2h)</option>
                  <option value="M" {% if item.loe == 'M' %}selected{% endif %}>M (half day)</option>
                  <option value="L" {% if item.loe == 'L' %}selected{% endif %}>L (multi-day)</option>
                </select>
                <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Set LoE</button>
              </form>
              <form method="post" action="/brief-state/assign-program/{{ item.id }}" style="display:flex;gap:4px;align-items:center;margin-bottom:6px">
                <input type="hidden" name="return_to" value="inbox">
                <select name="program" class="ta-btn ta-btn-secondary ta-btn-sm" style="padding:3px 6px;font-size:11px">
                  <option value="">Clear project</option>
                  {% for p in programs %}<option value="{{ p.key }}" {% if item.program == p.key %}selected{% endif %}>{{ p.label }}</option>{% endfor %}
                </select>
                <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Assign</button>
              </form>
              <form method="post" action="/brief-state/unpin/{{ item.id }}">
                <input type="hidden" name="return_to" value="inbox">
                <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm" style="width:100%">☆ Unpin</button>
              </form>
            </div>
          </details>
        </div>
      </td>
    </tr>
    {% endfor %}
    </tbody>
  </table>
</div>
{% endif %}

{# All act items grouped by program #}
<div class="ta-card">
  <h2>Act items — Brad owns</h2>
  {% if act_groups %}
  <table class="ta-rl">
    <thead><tr><th style="width:60%">Item</th><th>From</th><th>Due</th><th></th></tr></thead>
    <tbody>
  {% for group in act_groups %}
  {% if act_groups|length > 1 %}
  <tr><td colspan="4" class="ta-rl-section-header" style="padding:6px 12px">{{ group.label }}</td></tr>
  {% endif %}
    {% for item in group.acts %}
    <tr class="{% if item.overdue %}ta-rl-overdue{% elif item.deadline and item.deadline <= today_iso %}ta-rl-due-soon{% endif %}" data-act-id="{{ item.id }}" tabindex="0">
      <td class="ta-rl-item-text">
        {% if item.overdue %}<span class="ta-badge ta-badge-overdue" style="margin-right:6px">OVERDUE</span>{% endif %}
        <span id="atext-{{ item.id }}" class="ta-bs-text">{{ item.text }}</span>
        {% if item.loe %}<span class="ta-badge" style="background:var(--slds-g-color-surface-2,#f3f3f3);color:var(--slds-g-color-on-surface-4,#706e6b);font-size:10px;margin-left:5px">{{ item.loe }}</span>{% endif %}
        {% if item.source_pulse %}<a href="#" class="ta-quick-link" style="font-size:11px;margin-left:6px" onclick="openSourceDrawer('{{ item.id }}','{{ item.source_pulse }}');return false">↗</a>{% endif %}
        {% if item.notes %}<div class="ta-rl-meta">{{ item.notes }}</div>{% endif %}
      </td>
      {% set _from = item.source_brief or item.source_analyzed or '' %}
      <td class="ta-muted" style="white-space:nowrap">{% if _from %}<a class="ta-quick-link" href="/open-file?path={{ analyzed_path }}/{{ _from }}">{{ _from[:10] }}</a>{% else %}—{% endif %}</td>
      <td class="ta-muted" style="white-space:nowrap">
        {% if item.deadline %}<span style="{% if item.overdue %}color:var(--slds-g-color-error-2,#c23934);font-weight:600{% elif item.deadline <= today_iso %}color:var(--slds-g-color-warning-2,#dd7a01){% endif %}">{{ item.deadline }}</span>{% else %}—{% endif %}
      </td>
      <td>
        <div class="ta-rl-actions">
          <form method="post" action="/brief-state/close/{{ item.id }}" style="display:inline">
            <input type="hidden" name="status" value="complete">
            <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm" data-act-action="done">Done</button>
          </form>
          <button type="button" class="ta-btn ta-btn-secondary ta-btn-sm" onclick="deferQuick('{{ item.id }}',1)" data-act-action="defer1">+1d</button>
          <button type="button" class="ta-btn ta-btn-secondary ta-btn-sm" onclick="deferQuick('{{ item.id }}',3)" data-act-action="defer3">+3d</button>
          <button type="button" class="ta-btn ta-btn-secondary ta-btn-sm" onclick="deferQuick('{{ item.id }}',0)" data-act-action="defermon">Mon</button>
          <details class="ta-ops-drawer" style="display:inline-block;position:relative">
            <summary class="ta-btn ta-btn-secondary ta-btn-sm" style="list-style:none;cursor:pointer;padding:4px 8px">…</summary>
            <div style="position:absolute;background:var(--slds-g-color-surface-1,#fff);border:1px solid var(--slds-g-color-border-1,#e5e5e5);border-radius:6px;padding:10px;margin-top:4px;z-index:20;min-width:220px;right:0;white-space:nowrap">
              <form method="post" action="/brief-state/close/{{ item.id }}" style="margin-bottom:6px" onsubmit="return confirm('Drop this item?');">
                <input type="hidden" name="status" value="dropped">
                <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm" style="width:100%">Drop</button>
              </form>
              <form method="post" action="/brief-state/defer/{{ item.id }}" style="display:flex;gap:4px;align-items:center;margin-bottom:6px">
                <input type="hidden" name="return_to" value="inbox">
                <input type="date" name="target" required style="width:120px">
                <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Defer to…</button>
              </form>
              <form method="post" action="/brief-state/loe/{{ item.id }}" style="display:flex;gap:4px;align-items:center;margin-bottom:6px">
                <input type="hidden" name="return_to" value="inbox">
                <select name="loe" class="ta-btn ta-btn-secondary ta-btn-sm" style="padding:3px 6px;font-size:11px">
                  <option value="">LoE…</option>
                  <option value="S" {% if item.loe == 'S' %}selected{% endif %}>S (&lt;2h)</option>
                  <option value="M" {% if item.loe == 'M' %}selected{% endif %}>M (half day)</option>
                  <option value="L" {% if item.loe == 'L' %}selected{% endif %}>L (multi-day)</option>
                </select>
                <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Set LoE</button>
              </form>
              <form method="post" action="/brief-state/assign-program/{{ item.id }}" style="display:flex;gap:4px;align-items:center;margin-bottom:6px">
                <input type="hidden" name="return_to" value="inbox">
                <select name="program" class="ta-btn ta-btn-secondary ta-btn-sm" style="padding:3px 6px;font-size:11px">
                  <option value="">Clear project</option>
                  {% for p in programs %}<option value="{{ p.key }}" {% if item.program == p.key %}selected{% endif %}>{{ p.label }}</option>{% endfor %}
                </select>
                <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Assign</button>
              </form>
              <form method="post" action="/brief-state/pin/{{ item.id }}">
                <input type="hidden" name="return_to" value="inbox">
                <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm" style="width:100%">★ Pin to Focus</button>
              </form>
            </div>
          </details>
        </div>
      </td>
    </tr>
    {% endfor %}
  {% endfor %}
    </tbody>
  </table>
  {% if act_items|length >= 2 %}
  <div class="ta-kb-hint">[k] done &nbsp; [d] drop &nbsp; [1/3/m] defer &nbsp; [↓/j] next &nbsp; [↑/i] prev</div>
  {% endif %}
  {% else %}
  <div class="ta-rl-empty">
    <span style="color:var(--slds-g-color-success-2,#2e844a)">✓</span> All clear — no pending acts.
  </div>
  {% endif %}
</div>

</div>{# /bs-panel-act #}

{# ──────────────────────────────────────────── #}
{# WATCH TAB                                    #}
{# ──────────────────────────────────────────── #}
<div class="ta-bs-panel" id="bs-panel-watch" role="tabpanel" aria-labelledby="bs-tab-watch">
<div class="ta-card">
  <h2>Watch — monitoring items</h2>
  {% if watch_items %}
  {% for group in watch_groups %}
  <details class="ta-bs-program-group" data-persist-key="watch-group-{{ group.key }}" open>
    <summary class="ta-bs-program-header ta-bs-program-header-toggle">
      <span class="ta-bs-program-chevron">▾</span>
      {{ group.label }}
      <span class="ta-muted" style="font-size:11px;font-weight:400">({{ group.rows|length }})</span>
    </summary>
    <table class="ta-rl" style="margin-top:4px">
      <thead><tr><th style="width:72%">Item</th><th>From</th><th></th></tr></thead>
      <tbody>
      {% for item in group.rows %}
      <tr data-act-id="{{ item.id }}">
        <td class="ta-rl-item-text">
          {{ item.text }}
          {% if item.notes %}<div class="ta-rl-meta">{{ item.notes }}</div>{% endif %}
        </td>
        {% set _from = item.source_brief or item.source_analyzed or '' %}
        <td class="ta-muted" style="white-space:nowrap">{% if _from %}<a class="ta-quick-link" href="/open-file?path={{ analyzed_path }}/{{ _from }}">{{ _from[:10] }}</a>{% else %}—{% endif %}</td>
        <td>
          <div class="ta-rl-actions">
            <form method="post" action="/brief-state/close/{{ item.id }}" style="display:inline">
              <input type="hidden" name="status" value="complete">
              <input type="hidden" name="return_to" value="watch-section">
              <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Done</button>
            </form>
            <form method="post" action="/brief-state/close/{{ item.id }}" style="display:inline" onsubmit="return confirm('Drop this watch item?');">
              <input type="hidden" name="status" value="dropped">
              <input type="hidden" name="return_to" value="watch-section">
              <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Drop</button>
            </form>
          </div>
        </td>
      </tr>
      {% endfor %}
      </tbody>
    </table>
  </details>
  {% endfor %}
  {% else %}
  <div class="ta-rl-empty">No active watch items.</div>
  {% endif %}
</div>
</div>{# /bs-panel-watch #}

{# ──────────────────────────────────────────── #}
{# WAITING TAB (Delegate + They Owe)            #}
{# ──────────────────────────────────────────── #}
<div class="ta-bs-panel" id="bs-panel-waiting" role="tabpanel" aria-labelledby="bs-tab-waiting">

{% if delegate_items %}
<div class="ta-card" style="margin-bottom:16px">
  <h2>Delegated — waiting for confirmation</h2>
  <table class="ta-rl">
    <thead><tr><th style="width:52%">Item</th><th>Owner</th><th>From</th><th>Due</th><th></th></tr></thead>
    <tbody>
    {% for item in delegate_items %}
    <tr data-act-id="{{ item.id }}">
      <td class="ta-rl-item-text">
        {{ item.text }}
        {% if item.resurfaced_count %}<div class="ta-rl-meta">Re-surfaced {{ item.resurfaced_count }}×</div>{% endif %}
        {% if item.notes %}<div class="ta-rl-meta">{{ item.notes }}</div>{% endif %}
      </td>
      <td>
        <form method="post" action="/brief-state/set-owner/{{ item.id }}" style="display:inline">
          <input type="hidden" name="return_to" value="delegate-section">
          <input type="text" name="owner" value="{{ item.owner or '' }}" placeholder="owner…"
                 class="ta-btn ta-btn-secondary ta-btn-sm" style="padding:2px 5px;font-size:11px;width:90px"
                 onblur="this.form.submit()" onkeydown="if(event.key==='Enter'){event.preventDefault();this.form.submit();}">
        </form>
      </td>
      {% set _from = item.source_brief or item.source_analyzed or '' %}
      <td class="ta-muted" style="white-space:nowrap">{% if _from %}<a class="ta-quick-link" href="/open-file?path={{ analyzed_path }}/{{ _from }}">{{ _from[:10] }}</a>{% else %}—{% endif %}</td>
      <td class="ta-muted" style="white-space:nowrap">{{ item.deadline or '—' }}</td>
      <td>
        <div class="ta-rl-actions">
          {{ project_select(item, 'delegate-section') }}
          <form method="post" action="/brief-state/close/{{ item.id }}" style="display:inline">
            <input type="hidden" name="status" value="complete">
            <input type="hidden" name="return_to" value="delegate-section">
            <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Confirmed</button>
          </form>
          <form method="post" action="/brief-state/re-own/{{ item.id }}" style="display:inline">
            <input type="hidden" name="return_to" value="delegate-section">
            <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Re-own</button>
          </form>
        </div>
      </td>
    </tr>
    {% endfor %}
    </tbody>
  </table>
</div>
{% endif %}

{% if they_owe_items %}
<div class="ta-card">
  <h2>They owe you</h2>
  <table class="ta-rl">
    <thead><tr><th style="width:52%">Item</th><th>Who</th><th>From</th><th>Due</th><th></th></tr></thead>
    <tbody>
    {% for item in they_owe_items %}
    <tr class="{% if item.they_overdue %}ta-rl-overdue{% endif %}" data-act-id="{{ item.id }}">
      <td class="ta-rl-item-text">
        {{ item.text }}
        {% if item.notes %}<div class="ta-rl-meta">{{ item.notes }}</div>{% endif %}
      </td>
      <td>
        <form method="post" action="/brief-state/set-owner/{{ item.id }}" style="display:inline">
          <input type="hidden" name="return_to" value="they-owe-section">
          <input type="text" name="owner" value="{{ item.owner or '' }}" placeholder="who…"
                 class="ta-btn ta-btn-secondary ta-btn-sm" style="padding:2px 5px;font-size:11px;width:90px"
                 onblur="this.form.submit()" onkeydown="if(event.key==='Enter'){event.preventDefault();this.form.submit();}">
        </form>
      </td>
      {% set _from = item.source_brief or item.source_analyzed or '' %}
      <td class="ta-muted" style="white-space:nowrap">{% if _from %}<a class="ta-quick-link" href="/open-file?path={{ analyzed_path }}/{{ _from }}">{{ _from[:10] }}</a>{% else %}—{% endif %}</td>
      <td class="ta-muted" style="white-space:nowrap">
        {% if item.deadline %}<span style="{% if item.they_overdue %}color:var(--slds-g-color-error-2,#c23934);font-weight:600{% endif %}">{{ item.deadline }}{% if item.they_overdue %} ({{ item.days_overdue }}d){% endif %}</span>
        {% else %}—{% endif %}
      </td>
      <td>
        <div class="ta-rl-actions">
          {{ project_select(item, 'they-owe-section') }}
          <form method="post" action="/brief-state/close/{{ item.id }}" style="display:inline">
            <input type="hidden" name="status" value="complete">
            <input type="hidden" name="return_to" value="they-owe-section">
            <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Received</button>
          </form>
          <form method="post" action="/brief-state/close/{{ item.id }}" style="display:inline" onsubmit="return confirm('Drop?');">
            <input type="hidden" name="status" value="dropped">
            <input type="hidden" name="return_to" value="they-owe-section">
            <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Drop</button>
          </form>
        </div>
      </td>
    </tr>
    {% endfor %}
    </tbody>
  </table>
</div>
{% endif %}

{% if not delegate_items and not they_owe_items %}
<div class="ta-card"><div class="ta-rl-empty">Nothing delegated or owed.</div></div>
{% endif %}

</div>{# /bs-panel-waiting #}

{# ──────────────────────────────────────────── #}
{# INBOX TAB                                    #}
{# ──────────────────────────────────────────── #}
{% if inbox_count %}
<div class="ta-bs-panel" id="bs-panel-inbox" role="tabpanel" aria-labelledby="bs-tab-inbox">
<div class="ta-card ta-card-inbox">
  <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:14px">
    <h2 style="margin-bottom:0">Inbox — {{ candidate_items|length }} pending triage</h2>
    <form method="post" action="/brief-state/dismiss-all-candidates" style="display:inline"
          onsubmit="return confirm('Dismiss all {{ candidate_items|length }} candidate item{{ \'s\' if candidate_items|length != 1 else \'\'}}?');">
      <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Dismiss all</button>
    </form>
  </div>
  {% for group in inbox_groups %}
  {% set group_urgent = group.rows | selectattr('urgency', 'equalto', 'high') | list %}
  {% set group_normal = group.rows | rejectattr('urgency', 'equalto', 'high') | list %}
  <details class="ta-bs-program-group" data-persist-key="inbox-group-{{ group.key }}" open>
    <summary class="ta-bs-program-header ta-bs-program-header-toggle">
      <span class="ta-bs-program-chevron">▾</span>
      {{ group.label }}
      <span class="ta-muted" style="font-size:11px;font-weight:400">({{ group.rows|length }})</span>
    </summary>
    <table class="ta-rl" style="margin-top:4px">
      <thead><tr><th style="width:60%">Signal</th><th>Type</th><th></th></tr></thead>
      <tbody>
      {% for item in group_urgent %}
      <tr class="ta-rl-inbox-row">
        <td class="ta-rl-item-text">
          <span class="ta-badge ta-badge-act" style="margin-right:6px">URGENT</span>
          <span id="itext-{{ item.id }}">{{ item.text }}</span>
          <div class="ta-rl-meta">{{ item.source_analyzed or '—' }}{% if item.deadline %} · Due {{ item.deadline }}{% endif %}</div>
        </td>
        <td>
          <span class="ta-badge ta-badge-{{ item.type }}">{{ item.type }}</span>
          {% if item.owner and item.owner != 'Brad' %}<div class="ta-rl-meta">{{ item.owner }}</div>{% endif %}
        </td>
        <td>
          <div class="ta-rl-actions">
            {{ project_select(item, 'inbox') }}
            <form method="post" action="/brief-state/accept/{{ item.id }}" style="display:flex;gap:4px;align-items:center">
              <select name="type" class="ta-btn ta-btn-secondary ta-btn-sm" style="padding:3px 6px;font-size:11px">
                <option value="act"      {% if item.type == 'act' %}selected{% endif %}>act</option>
                <option value="watch"    {% if item.type == 'watch' %}selected{% endif %}>watch</option>
                <option value="they-owe" {% if item.type == 'they-owe' %}selected{% endif %}>they-owe</option>
                <option value="delegate" {% if item.type == 'delegate' %}selected{% endif %}>delegate</option>
                <option value="insight"  {% if item.type == 'insight' %}selected{% endif %}>insight</option>
              </select>
              <input type="hidden" name="program" value="{{ item.program or '' }}">
              <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm" style="border-color:var(--slds-g-color-error-2,#c23934);color:var(--slds-g-color-error-2,#c23934)">Accept</button>
            </form>
            <form method="post" action="/brief-state/dismiss-candidate/{{ item.id }}" style="display:inline" onsubmit="return confirm('Dismiss?');">
              <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Dismiss</button>
            </form>
          </div>
        </td>
      </tr>
      {% endfor %}
      {% for item in group_normal %}
      <tr>
        <td class="ta-rl-item-text">
          <span id="itext-{{ item.id }}">{{ item.text }}</span>
          <div class="ta-rl-meta">{{ item.source_analyzed or '—' }}{% if item.deadline %} · Due {{ item.deadline }}{% endif %}</div>
        </td>
        <td>
          <span class="ta-badge ta-badge-{{ item.type }}">{{ item.type }}</span>
          {% if item.owner and item.owner != 'Brad' %}<div class="ta-rl-meta">{{ item.owner }}</div>{% endif %}
        </td>
        <td>
          <div class="ta-rl-actions">
            {{ project_select(item, 'inbox') }}
            <form method="post" action="/brief-state/accept/{{ item.id }}" style="display:flex;gap:4px;align-items:center">
              <select name="type" class="ta-btn ta-btn-secondary ta-btn-sm" style="padding:3px 6px;font-size:11px">
                <option value="act"      {% if item.type == 'act' %}selected{% endif %}>act</option>
                <option value="watch"    {% if item.type == 'watch' %}selected{% endif %}>watch</option>
                <option value="they-owe" {% if item.type == 'they-owe' %}selected{% endif %}>they-owe</option>
                <option value="delegate" {% if item.type == 'delegate' %}selected{% endif %}>delegate</option>
                <option value="insight"  {% if item.type == 'insight' %}selected{% endif %}>insight</option>
              </select>
              <input type="hidden" name="program" value="{{ item.program or '' }}">
              <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm" style="border-color:var(--slds-g-color-warning-2,#dd7a01);color:var(--slds-g-color-warning-2,#dd7a01)">Accept</button>
            </form>
            <form method="post" action="/brief-state/dismiss-candidate/{{ item.id }}" style="display:inline" onsubmit="return confirm('Dismiss?');">
              <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Dismiss</button>
            </form>
          </div>
        </td>
      </tr>
      {% endfor %}
      </tbody>
    </table>
  </details>
  {% endfor %}
</div>
</div>
{% endif %}
{# /bs-panel-inbox #}

{# ──────────────────────────────────────────── #}
{# CLOSED TAB                                   #}
{# ──────────────────────────────────────────── #}
<div class="ta-bs-panel" id="bs-panel-closed" role="tabpanel" aria-labelledby="bs-tab-closed">
<div class="ta-card">
  <h2>Closed — last 7 days</h2>
  {% if recent_closed %}
  {% for group in closed_groups %}
  <details class="ta-bs-program-group" data-persist-key="closed-group-{{ group.key }}" open>
    <summary class="ta-bs-program-header ta-bs-program-header-toggle">
      <span class="ta-bs-program-chevron">▾</span>
      {{ group.label }}
      <span class="ta-muted" style="font-size:11px;font-weight:400">({{ group.rows|length }})</span>
    </summary>
    <table class="ta-rl" style="margin-top:4px">
      <thead><tr><th style="width:54%">Item</th><th>Type</th><th>Status</th><th>Closed</th><th></th></tr></thead>
      <tbody>
      {% for item in group.rows %}
      <tr>
        <td class="ta-rl-item-text">{{ item.text }}</td>
        <td><span class="ta-badge ta-badge-{{ item.type }}">{{ item.type }}</span></td>
        <td><span class="ta-badge ta-badge-{{ item.status }}">{{ item.status }}</span></td>
        <td class="ta-muted" style="white-space:nowrap">{{ item.closed_at[:10] if item.closed_at else '—' }}</td>
        <td>
          <form method="post" action="/brief-state/reopen/{{ item.id }}" style="display:inline">
            <button type="submit" class="ta-btn ta-btn-secondary ta-btn-sm">Reopen</button>
          </form>
        </td>
      </tr>
      {% endfor %}
      </tbody>
    </table>
  </details>
  {% endfor %}
  {% else %}
  <div class="ta-rl-empty">Nothing closed in the last 7 days.</div>
  {% endif %}
</div>
</div>{# /bs-panel-closed #}

{# ── SOURCE DRAWER ── #}
<div id="source-drawer">
  <div id="source-drawer-header">
    <span id="source-drawer-title">Source</span>
    <button class="ta-btn ta-btn-secondary ta-btn-sm" onclick="closeSourceDrawer()">✕ Close</button>
  </div>
  <div id="source-drawer-body">
    <pre id="source-drawer-content"></pre>
  </div>
</div>
"""

_PREP_BODY = """\
{% if flash %}<div class="ta-flash ta-flash-{{ flash_type }}">{{ flash }}</div>{% endif %}

<div class="ta-card" id="meeting-prep-card">
  <h2>Meeting Prep</h2>
  <p class="ta-muted" style="font-size:12px;margin-bottom:14px">Select a program to generate a pre-meeting brief from its recent signals and open act items.</p>
  <div class="ta-prep-controls">
    <select id="prep-program" name="program">
      <option value="">Select project…</option>
      {% set ns = namespace(cur_group=None) %}
      {% for p in programs %}
        {% if p.group != ns.cur_group %}
          {% if ns.cur_group is not none %}</optgroup>{% endif %}
          {% set ns.cur_group = p.group %}
          {% if p.group == 'projects' %}<optgroup label="── Projects ──">
          {% elif p.group == 'presales' %}<optgroup label="── Presales ──">
          {% else %}<optgroup label="── Watch ──">
          {% endif %}
        {% endif %}
      <option value="{{ p.key }}">{{ p.label }}{% if p.last_updated %} ({{ p.last_updated }}){% endif %}{% if p.stale_warn %} ⚠{% endif %}</option>
      {% endfor %}
      {% if ns.cur_group is not none %}</optgroup>{% endif %}
    </select>
    <input type="text" id="prep-context" placeholder="Meeting topic or agenda (optional)">
    <button class="ta-btn ta-btn-secondary" id="prep-refresh-btn" onclick="refreshSignals()" title="Refresh project signals from analyzed files">↻ Refresh signals</button>
    <button class="ta-btn ta-btn-secondary" id="prep-submit" onclick="runMeetingPrep()">Prep</button>
  </div>
  <div id="prep-output" style="display:none"></div>
</div>
"""

_SLACK_PASTE_BODY = """\
{% if flash %}<div class="ta-flash ta-flash-{{ flash_type }}" role="{{ 'alert' if flash_type == 'err' else 'status' }}">{{ flash }}</div>{% endif %}

<div class="ta-card">
  <h2>Paste Slack canvas</h2>
  <p class="ta-muted" style="margin-bottom:16px;font-size:12px">
    Paste your Slack canvas (markdown) below. It will be saved as a <code>.md</code>
    file directly into the <strong>Call Transcripts</strong> inbox so the next
    <em>Run Analysis</em> picks it up.
  </p>

  <form method="post" action="/slack-paste" id="slack-paste-form">
    <div style="display:flex;gap:12px;flex-wrap:wrap;margin-bottom:6px">
      <div class="ta-field" id="sp-start-field">
        <label for="sp-start">From</label>
        <input type="date" id="sp-start" name="start" value="{{ start }}" max="{{ max_date }}" required>
      </div>
      <div class="ta-field">
        <label for="sp-end" id="sp-end-label">To</label>
        <input type="date" id="sp-end" name="end" value="{{ end }}" max="{{ max_date }}" required>
      </div>
      <div class="ta-field">
        <label for="sp-title">Title</label>
        <input type="text" id="sp-title" name="title" value="{{ title }}" style="min-width:240px">
      </div>
    </div>
    <p style="font-size:12px;margin:0 0 6px"><label><input type="checkbox" id="sp-multi"> Covers multiple days</label></p>
    <p class="ta-muted" style="font-size:12px;margin:0 0 10px">{{ hint }}</p>
    <p style="font-size:12px;margin:0 0 12px">Will be saved as
      <code id="sp-filename">{{ filename }}</code> in <code>{{ inbox_path }}</code></p>

    <div class="ta-field">
      <label for="sp-content">Canvas content</label>
      <textarea class="ta-paste-area" id="sp-content" name="content" placeholder="Paste your Slack canvas markdown here…">{{ content }}</textarea>
    </div>

    <div style="margin-top:14px">
      <button type="submit" name="action" value="save">Save to inbox</button>
    </div>
  </form>
</div>
<script>
(function () {
  var s = document.getElementById('sp-start'), e = document.getElementById('sp-end'),
      t = document.getElementById('sp-title'), out = document.getElementById('sp-filename'),
      multi = document.getElementById('sp-multi'), sf = document.getElementById('sp-start-field'),
      el = document.getElementById('sp-end-label');
  multi.checked = s.value !== e.value;
  function name() {
    sf.hidden = !multi.checked;
    el.textContent = multi.checked ? 'To' : 'Date';
    if (!multi.checked) s.value = e.value;
    if (!s.value || !e.value) return;
    var title = (t.value.replace(/[/]/g, '_').replace(/[\\\\]/g, '_').trim().slice(0, 80).trim()) || 'Slack Canvas';
    out.textContent = s.value === e.value
      ? e.value + ' ' + title + '.md'
      : e.value + ' ' + title + ' (covers ' + s.value + ' to ' + e.value + ').md';
  }
  [s, e, t, multi].forEach(function (x) { x.addEventListener('input', name); });
  multi.addEventListener('change', name);
  name();
})();
</script>
"""

_SPEAKERS_BODY = """\
{% if flash %}<div id="sp-flash" class="ta-flash ta-flash-{{ flash_type }}" role="{{ 'alert' if flash_type == 'err' else 'status' }}">{{ flash }}</div>{% endif %}
{% if hidden_reason %}<div class="ta-flash ta-flash-err" role="alert">{{ hidden_reason }}</div>{% endif %}

<div class="ta-card">
  <h2>Speaker review</h2>
  <p class="ta-muted" style="font-size:12px;margin:0 0 12px">
    {% if scanned_at %}Last scanned {{ scanned_at }}.{% else %}Never scanned.{% endif %}
    {% if not total_items %}Run a scan to propose names for "Speaker N" labels from your calendar; nothing is written until you mark a proposal Right or assign a name.{% endif %}
  </p>
  <p id="sp-cal-health" {% if cal.level == 'fail' %}class="ta-flash ta-flash-err" role="alert"{% else %}role="status"{% endif %} style="font-size:12px;margin:0 0 12px">
    {{ cal.line }}
    {% if cal.hint %}<br><span class="ta-muted">{{ cal.hint }}</span>{% endif %}
    {% if cal.detail %}<span class="ta-muted"> ({{ cal.detail }})</span>{% endif %}
    {% for pl in cal.probes %}<br><span class="ta-muted">{{ pl }}</span>{% endfor %}
  </p>
  <form method="post" action="/speakers/scan" style="display:flex;gap:12px;align-items:flex-end;flex-wrap:wrap">
    <div class="ta-field" style="margin:0">
      <label for="sp-since">Since</label>
      <input type="date" id="sp-since" name="since" value="{{ default_since }}">
    </div>
    <label style="font-size:12px"><input type="checkbox" name="fetch_missing" value="1"> Ask Plaud for missing start times</label>
    <button type="submit" class="ta-btn">Scan</button>
  </form>
</div>

<div class="ta-card" aria-labelledby="sp-gate-h">
  <h2 id="sp-gate-h">Auto-resolve gate</h2>
  <p style="margin:0 0 6px;font-size:13px">
    Judged <strong>{{ gate.total - gate.unjudged }}</strong> of <strong>{{ gate.total }}</strong> calendar proposals
    &middot; precision <strong>{{ '%.0f' % (gate.precision * 100) }}%</strong>
    &middot; right {{ gate.right }}, wrong {{ gate.wrong }}, unsure {{ gate.unsure }}
    &middot; calendar-2p wrong <strong>{{ gate.two_person_wrong }}</strong>
  </p>
  <p style="margin:0;font-size:13px"><strong>{{ gate.gate }}</strong></p>
  {% if gate.reasons %}<ul style="margin:6px 0 0 18px;font-size:12px" class="ta-muted">{% for r in gate.reasons %}<li>{{ r }}</li>{% endfor %}</ul>{% endif %}
  <p style="margin:8px 0 0;font-size:12px" id="sp-audit-line">
    {% if audit.state == 'done' %}
    Spot check: <strong>{{ audit.agree }} of {{ audit.replays }}</strong> replays agree ({{ '%.0f' % (audit.agreement * 100) }}%)
    &middot; decoys caught <strong>{{ audit.decoys_caught }} of {{ audit.decoys }}</strong>{% if audit.decoys_accepted %}, accepted <strong>{{ audit.decoys_accepted }}</strong>{% endif %}
    &middot; <strong>{{ 'OK' if audit.ok else 'WARNING: verdicts may be inflated' }}</strong>
    <span class="ta-muted">(taken at {{ audit.gate_judged }} judged)</span>
    {% if audit.reasons %}<span class="ta-muted"> &mdash; {{ audit.reasons|join('; ') }}</span>{% endif %}
    {% elif audit_open %}<span class="ta-muted">Spot check in progress.</span>
    {% else %}<span class="ta-muted">Spot check not run. Run one below before enabling auto-resolve.</span>{% endif %}
  </p>
</div>

<div class="ta-card" aria-labelledby="sp-audit-h">
  <h2 id="sp-audit-h">Spot check</h2>
  <p class="ta-muted" style="font-size:12px;margin:0 0 8px">
    Re-judge about 10 rows you already decided, plus a few decoys with a different person's name swapped in. Earlier verdicts are hidden.
    Answers only feed this check; nothing is written to your analyses.
  </p>
  {% if audit_open %}
  <p style="font-size:12px;margin:0 0 6px"><strong>{{ audit_total - audit_rows|length }}</strong> of {{ audit_total }} answered.</p>
  {% for it in audit_rows %}
  <section class="ta-spk-item" aria-label="Spot check row {{ loop.index }}">
    {% if it.snippets %}<pre class="ta-spk-snip">{{ it.snippets }}</pre>{% else %}<p class="ta-muted" style="font-size:12px;margin:4px 0">No transcript snippets available.</p>{% endif %}
    <form method="post" action="/speakers/audit/answer" class="ta-spk-form">
      <input type="hidden" name="rid" value="{{ audit_rid }}">
      <input type="hidden" name="eid" value="{{ it.eid }}">
      <span><strong>{{ it.label }}</strong> &rarr; {{ it.shown }}</span>
      <span class="ta-spk-buttons">
        <button type="submit" name="verdict" value="right" class="ta-btn ta-btn-sm" aria-label="Right for spot check row {{ loop.index }}">Right</button>
        <button type="submit" name="verdict" value="wrong" class="ta-btn ta-btn-sm ta-btn-destructive" aria-label="Wrong for spot check row {{ loop.index }}">Wrong</button>
        <button type="submit" name="verdict" value="unsure" class="ta-btn ta-btn-sm ta-btn-secondary" aria-label="Unsure for spot check row {{ loop.index }}">Unsure</button>
      </span>
    </form>
  </section>
  {% endfor %}
  {% endif %}
  {% if not audit_hidden %}
  <form method="post" action="/speakers/audit/start" style="margin-top:8px">
    <button type="submit" class="ta-btn ta-btn-sm ta-btn-secondary">{{ 'Restart spot check' if audit_open else 'Start spot check' }}</button>
  </form>
  {% endif %}
</div>

<div class="ta-card" aria-labelledby="sp-prop-h">
  <h2 id="sp-prop-h">Proposals to review ({{ proposals|length }})</h2>
  {% if not proposals %}<p class="ta-muted" style="font-size:13px;margin:0">No proposals waiting.</p>{% endif %}
  {% for it in proposals %}
  <section class="ta-spk-item" aria-label="Proposal {{ loop.index }}">
    <div class="ta-spk-head">
      <span class="ta-muted" style="font-size:12px">{{ it.file_label }}</span>
      <span class="ta-badge ta-badge-scope-internal">{{ it.source }}</span>
      {% if it.verdict == 'unsure' %}<span class="ta-badge ta-badge-deferred">Unsure</span>{% endif %}
      {% if it.review %}<span class="ta-badge ta-badge-deferred">Needs review</span>{% endif %}
    </div>
    {% if it.review %}<p class="ta-muted" style="font-size:12px;margin:4px 0">Held back from auto-resolve by earlier decisions{% if it.confused_with %}: previously confused with {{ it.confused_with|join(', ') }}{% endif %}.</p>{% endif %}
    {% if it.snippets %}<pre class="ta-spk-snip">{{ it.snippets }}</pre>{% else %}<p class="ta-muted" style="font-size:12px;margin:4px 0">No transcript snippets available.</p>{% endif %}
    <form method="post" action="/speakers/decide" class="ta-spk-form">
      <input type="hidden" name="aid" value="{{ it.id }}">
      <input type="hidden" name="label" value="{{ it.label }}">
      <label for="p{{ loop.index }}-name"><strong>{{ it.label }}</strong> &rarr; name (used by Right)</label>
      <input type="text" id="p{{ loop.index }}-name" name="name" value="{{ it.proposed }}" autocomplete="off">
      <label for="p{{ loop.index }}-actual">Actual name (used by Wrong; optional)</label>
      <input type="text" id="p{{ loop.index }}-actual" name="actual" autocomplete="off">
      <span class="ta-spk-buttons">
        <button type="submit" name="verdict" value="right" class="ta-btn ta-btn-sm" aria-label="Right for proposal {{ loop.index }}">Right</button>
        <button type="submit" name="verdict" value="wrong" class="ta-btn ta-btn-sm ta-btn-destructive" aria-label="Wrong for proposal {{ loop.index }}">Wrong</button>
        <button type="submit" name="verdict" value="unsure" class="ta-btn ta-btn-sm ta-btn-secondary" aria-label="Unsure for proposal {{ loop.index }}">Unsure</button>
      </span>
    </form>
  </section>
  {% endfor %}
</div>

{% macro manual_rows(rows, pfx) %}
  {% for it in rows %}
  {% set rid = 'm' ~ pfx ~ loop.index0 ~ '-' ~ it.id ~ '-name' %}
  <section class="ta-spk-item" aria-label="Unresolved label {{ pfx }}{{ loop.index }}">
    <div class="ta-spk-head">
      <span class="ta-muted" style="font-size:12px">{{ it.file_label }}</span>
      <span class="ta-badge ta-badge-scope-internal">tier {{ it.tier }}</span>
    </div>
    {% if it.snippets %}<pre class="ta-spk-snip">{{ it.snippets }}</pre>{% else %}<p class="ta-muted" style="font-size:12px;margin:4px 0">No transcript snippets available.</p>{% endif %}
    {% if it.suggestions %}
    <p style="margin:6px 0;font-size:12px">Candidates:
      {% for c in it.suggestions %}<button type="button" class="ta-btn ta-btn-sm ta-btn-secondary ta-spk-chip" data-target="{{ rid }}" data-name="{{ c }}">{{ c }}</button> {% endfor %}
    </p>
    {% endif %}
    <form method="post" action="/speakers/assign" class="ta-spk-form">
      <input type="hidden" name="aid" value="{{ it.id }}">
      <input type="hidden" name="label" value="{{ it.label }}">
      <label for="m{{ pfx }}{{ loop.index0 }}-{{ it.id }}-name"><strong>{{ it.label }}</strong> &rarr; name</label>
      <input type="text" id="{{ rid }}" name="name" autocomplete="off">
      <span class="ta-spk-buttons">
        <button type="submit" name="action" value="assign" class="ta-btn ta-btn-sm" aria-label="Assign name for unresolved label {{ pfx }}{{ loop.index }}">Assign</button>
        <button type="submit" name="action" value="leave" class="ta-btn ta-btn-sm ta-btn-secondary" aria-label="Leave unresolved label {{ pfx }}{{ loop.index }} unresolved">Leave unresolved</button>
      </span>
    </form>
  </section>
  {% endfor %}
{% endmacro %}
<details class="ta-card" aria-labelledby="sp-man-h">
  <summary id="sp-man-h"><strong>Unresolved labels ({{ manual|length }})</strong>
    <span class="ta-muted" style="font-size:12px"> &mdash; optional; not part of the gate. {{ manual_worth|length }} have snippets and candidate names.</span></summary>
  {% if not manual %}<p class="ta-muted" style="font-size:13px;margin:8px 0 0">No unresolved labels waiting.</p>{% endif %}
  {{ manual_rows(manual_worth, 'a') }}
  {% if manual_rest %}
  <details style="margin-top:10px">
    <summary class="ta-muted" style="font-size:12px">{{ manual_rest|length }} more without snippets or candidates</summary>
    {{ manual_rows(manual_rest, 'b') }}
  </details>
  {% endif %}
</details>

<details class="ta-card">
  <summary><strong>Decided ({{ decided|length }})</strong></summary>
  {% if not decided %}<p class="ta-muted" style="font-size:13px">Nothing decided yet.</p>{% endif %}
  {% for it in decided %}
  <div class="ta-spk-decided">
    <span class="ta-muted" style="font-size:12px">{{ it.file_label }}</span>
    <span>{{ it.label }}{% if it.proposed %} &rarr; {{ it.proposed }}{% endif %}{% if it.correct_name %} (actual: {{ it.correct_name }}){% endif %}</span>
    <span class="ta-badge ta-badge-scope-internal">{{ it.verdict }}</span>
    {% if it.applied or it.verdict == 'left' %}
    <form method="post" action="/speakers/undo" style="display:inline">
      <input type="hidden" name="aid" value="{{ it.id }}">
      <input type="hidden" name="label" value="{{ it.label }}">
      <input type="hidden" name="kind" value="{{ it.kind }}">
      <button type="submit" class="ta-btn ta-btn-sm ta-btn-secondary" aria-label="Undo decision for item {{ loop.index }}">Undo</button>
    </form>
    {% endif %}
  </div>
  {% endfor %}
</details>

{% if not hidden_reason %}
<details class="ta-card" aria-labelledby="sp-rolo-h">
  <summary id="sp-rolo-h"><strong>Suggested rolodex additions ({{ rolodex_suggestions|length }})</strong></summary>
  <p class="ta-muted" style="font-size:12px;margin:8px 0">Nothing is written automatically. Copy a line into <code>{{ rolodex_path }}</code> yourself.</p>
  {% if not rolodex_suggestions %}<p class="ta-muted" style="font-size:13px;margin:0">No suggestions yet: names typed for two or more files, or variants heard twice, show up here.</p>{% endif %}
  {% for s in rolodex_suggestions %}
  <div class="ta-spk-decided">
    <pre class="ta-spk-snip" id="rs{{ loop.index }}" style="flex:1;margin:0">{{ s.line }}</pre>
    <button type="button" class="ta-btn ta-btn-sm ta-btn-secondary ta-spk-copy" data-target="rs{{ loop.index }}" aria-label="Copy rolodex suggestion {{ loop.index }}">Copy</button>
  </div>
  {% endfor %}
</details>
{% endif %}

<style>
  .ta-spk-item { border-top: 1px solid var(--slds-g-color-border-1, #e5e5e5); padding: 12px 0; }
  .ta-spk-head { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .ta-spk-snip { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 14em; overflow: auto; font-size: 12px;
    background: var(--slds-g-color-surface-2, #f3f3f3); padding: 8px; margin: 6px 0; border-radius: 2px; }
  .ta-spk-form { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; font-size: 12px; }
  .ta-spk-form input[type=text] { min-width: 180px; padding: 4px 6px; }
  .ta-spk-form input[type=text]:focus-visible { outline: 2px solid var(--slds-g-color-brand-2, #0176d3); outline-offset: 1px; }
  .ta-spk-buttons { display: inline-flex; gap: 6px; }
  .ta-spk-decided { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; padding: 6px 0; font-size: 13px; }
</style>
<script>
document.querySelectorAll('.ta-spk-chip').forEach(function (b) {
  b.addEventListener('click', function () {
    var t = document.getElementById(b.dataset.target);
    if (t) { t.value = b.dataset.name; t.focus(); }
  });
});
document.querySelectorAll('.ta-spk-copy').forEach(function (b) {
  b.addEventListener('click', function () {
    var t = document.getElementById(b.dataset.target);
    if (t && navigator.clipboard) { navigator.clipboard.writeText(t.textContent).then(function () { b.textContent = 'Copied'; }); }
  });
});
</script>
"""

_SLACK_CONFIRM_BODY = """\
{% if flash %}<div class="ta-flash ta-flash-{{ flash_type }}" role="alert">{{ flash }}</div>{% endif %}
<div class="ta-card">
  <h2>Replace analyzed Slack summary — confirm</h2>
  {% for m in plan.matches %}
  <p style="font-size:13px">{{ range_label }} was analyzed on <strong>{{ analyzed_on(m) }}</strong>. Replace it?
     Nothing has changed yet; nothing changes until you press Confirm.</p>
  <h3 style="font-size:13px;margin:12px 0 4px">What will move</h3>
  <ul style="font-size:13px;line-height:1.6">
    {% for src, dst in m.analysis_moves %}
    <li>Analysis <code>{{ rel(src) }}</code> &rarr; <code>{{ rel(dst) }}</code></li>
    {% endfor %}
    {% if m.source_move %}
    <li>Source <code>{{ rel(m.source_move[0]) }}</code> &rarr; <code>{{ rel(m.source_move[1]) }}</code></li>
    {% else %}
    <li class="ta-muted">No processed source file found for <code>{{ m.key }}</code>.</li>
    {% endif %}
    <li>Manifest entry <code>{{ m.key }}</code> renamed to <code>{{ m.key }}#superseded-&lt;timestamp&gt;</code></li>
  </ul>
  {% endfor %}

  {% if plan.mentions %}
  <h3 style="font-size:13px;margin:12px 0 4px">Review manually — not edited</h3>
  <p style="font-size:12px" class="ta-muted">These pulses already used the old analysis — re-run the weekly if the content changed materially.</p>
  <ul style="font-size:12px">{% for m in plan.mentions %}<li><code>{{ rel(m) }}</code></li>{% endfor %}</ul>
  {% endif %}

  {% if plan.warnings %}
  <h3 style="font-size:13px;margin:12px 0 4px">Partial overlaps (kept as they are)</h3>
  <ul style="font-size:12px">{% for key, rng in plan.warnings %}<li>{{ rng }}: <code>{{ key }}</code></li>{% endfor %}</ul>
  {% endif %}

  <p style="font-size:13px;margin-top:12px">The new file will be saved as <code>{{ plan.new_filename }}</code>.</p>
  <div style="display:flex;gap:8px;margin-top:14px">
    <form method="post" action="/slack-paste/supersede">
      <input type="hidden" name="start" value="{{ start }}">
      <input type="hidden" name="end" value="{{ end }}">
      <input type="hidden" name="title" value="{{ title }}">
      <input type="hidden" name="content" value="{{ content }}">
      <button type="submit" class="ta-btn ta-btn-destructive">Confirm</button>
    </form>
    <a class="ta-btn ta-btn-secondary" href="/slack-paste">Cancel</a>
  </div>
  <p class="ta-muted" style="font-size:12px;margin-top:8px">Cancel discards the pasted content; paste it again to retry.</p>
</div>
"""


def _last_pulse_info() -> dict:
    """Return freshness info for the most recent [DAILY PULSE] file.

    Returns dict with keys: label, hours, status (green/orange/red/gray),
    and analyses_since (count of [ANALYZED] files newer than the pulse).
    Business-day-aware coloring: green <1 bday, orange 1-2 bdays, red >2 bdays.
    """
    from datetime import datetime as _dt
    try:
        from .config import CONFIG
        analyzed_dir = CONFIG.analyzed_path
        pulse_mtime = None
        for fname in analyzed_dir.iterdir():
            if "[DAILY PULSE]" in fname.name and fname.is_file():
                mt = fname.stat().st_mtime
                if pulse_mtime is None or mt > pulse_mtime:
                    pulse_mtime = mt
        if pulse_mtime is None:
            return {"label": "Never run", "hours": None, "status": "gray", "analyses_since": 0}
        pulse_dt = _dt.fromtimestamp(pulse_mtime)
        label = pulse_dt.strftime("%b %-d, %-I:%M %p")
        hours_ago = (_dt.now() - pulse_dt).total_seconds() / 3600
        bdays = _business_days_since_dt(pulse_dt)
        if bdays == 0:
            status = "green"
        elif bdays <= 2:
            status = "orange"
        else:
            status = "red"
        analyses_since = 0
        for fname in analyzed_dir.iterdir():
            if "[ANALYZED]" in fname.name and fname.is_file():
                if fname.stat().st_mtime > pulse_mtime:
                    analyses_since += 1
        return {"label": label, "hours": round(hours_ago, 1), "status": status, "analyses_since": analyses_since}
    except Exception:
        return {"label": "Unknown", "hours": None, "status": "gray", "analyses_since": 0}


def _last_weekly_info() -> dict:
    """Return freshness info for the most recent [SLACK DELTA] or [WEEKLY SUMMARY] file."""
    from datetime import datetime as _dt
    try:
        from .config import CONFIG
        analyzed_dir = CONFIG.analyzed_path
        weekly_mtime = None
        for fname in analyzed_dir.iterdir():
            if ("[SLACK DELTA]" in fname.name or "[WEEKLY SUMMARY]" in fname.name) and fname.is_file():
                mt = fname.stat().st_mtime
                if weekly_mtime is None or mt > weekly_mtime:
                    weekly_mtime = mt
        if weekly_mtime is None:
            return {"label": None, "days": None, "bdays": None}
        weekly_dt = _dt.fromtimestamp(weekly_mtime)
        label = weekly_dt.strftime("%a %b %-d")
        days = (_dt.now() - weekly_dt).total_seconds() / 86400
        bdays = _business_days_since_dt(weekly_dt)
        return {"label": label, "days": round(days, 1), "bdays": bdays}
    except Exception:
        return {"label": None, "days": None, "bdays": None}


def _business_days_since_dt(dt) -> int:
    """Count business days (Mon-Fri) between dt and now."""
    from datetime import datetime as _dt, date as _date
    today = _date.today()
    start = dt.date() if hasattr(dt, "date") else dt
    if start >= today:
        return 0
    count = 0
    current = start
    from datetime import timedelta as _td
    while current < today:
        current += _td(days=1)
        if current.weekday() < 5:
            count += 1
    return count


def _get_programs() -> list[dict]:
    """Scan SiemensRCAGov for STATUS.md files, return sorted list of {key, label, last_updated}."""
    import re
    gov_root = Path("~/code/SiemensRCAGov").expanduser()
    programs = []
    for status_path in gov_root.rglob("STATUS.md"):
        try:
            text = status_path.read_text(encoding="utf-8")
            fm = {}
            if text.startswith("---"):
                end = text.find("---", 3)
                if end > 0:
                    for line in text[3:end].splitlines():
                        if ":" in line:
                            k, _, v = line.partition(":")
                            fm[k.strip()] = v.strip().strip('"')
            key = fm.get("program", "")
            label = fm.get("label", key)
            last_updated = fm.get("last_updated", "")
            if key:
                stale_warn = False
                if last_updated:
                    try:
                        from datetime import date as _date2
                        lu = _date2.fromisoformat(last_updated)
                        bdays_old = _business_days_since_dt(lu)
                        stale_warn = bdays_old > 3
                    except Exception:
                        pass
                _WATCH_KEYS = {"siemens-general", "presales", "DISW-Billing", "SI-Agentforce", "SI-CLM", "SX-PRD", "XMP"}
                _PRESALES_PREFIX = "presales-"
                if key in _WATCH_KEYS:
                    group = "watch"
                elif key.startswith(_PRESALES_PREFIX):
                    group = "presales"
                else:
                    group = "projects"
                programs.append({
                    "key": key,
                    "label": label,
                    "last_updated": last_updated,
                    "path": str(status_path),
                    "stale_warn": stale_warn,
                    "group": group,
                })
        except Exception:
            continue
    prog_order = _load_prog_order()
    order_index = {key: i for i, key in enumerate(prog_order)}
    programs.sort(key=lambda p: order_index.get(p["key"], len(prog_order)))
    return programs


# Per-file Program dropdown only: these are scopes, not STATUS.md programs, so
# they must never reach prep, backfill, prog-order or brief-state surfaces.
_SYNTHETIC_PROGRAMS = (
    {"key": "internal", "label": "— Internal (Salesforce) —"},
    {"key": "other-client", "label": "— Other client / non-Siemens —"},
)


def _file_program_choices() -> list[dict]:
    return _get_programs() + [dict(p) for p in _SYNTHETIC_PROGRAMS]


_PROG_ORDER_PATH = Path("~/.config/transcript-analyzer/prog_order.json").expanduser()
_DEFAULT_PROG_ORDER = [
    "SI-RCA", "SI-B-Migration", "DISW-RCA", "DISW-CPQ", "siemens-general",
    "presales-sx-prd", "presales-disw-spm", "presales-siesales-cpqplus",
    "presales-energy", "presales-healthineers", "presales-financial-services",
    "_unassigned",
]


def _merged_prog_order() -> list[str]:
    """Return prog_order pruned to only known programs, with any new ones appended."""
    discovered = {p["key"] for p in _get_programs()}
    saved = [k for k in _load_prog_order() if k in discovered or k == "_unassigned"]
    new = [k for k in discovered if k not in set(saved)]
    return saved + new


def _load_prog_order() -> list[str]:
    try:
        if _PROG_ORDER_PATH.exists():
            return json.loads(_PROG_ORDER_PATH.read_text())
    except Exception:
        pass
    return list(_DEFAULT_PROG_ORDER)


def _save_prog_order(order: list[str]) -> None:
    _PROG_ORDER_PATH.parent.mkdir(parents=True, exist_ok=True)
    _PROG_ORDER_PATH.write_text(json.dumps(order))


def _pending_act_count() -> int:
    try:
        from . import brief_state as _bs
        return len(_bs.pending_acts()) + len(_bs.pending_candidates())
    except Exception:
        return 0


def _speakers_open_count() -> int:
    """Undecided proposals in the /speakers queue (a count only; never raises)."""
    try:
        from . import speaker_queue as _sq
        items, _ = _sq.visible(_sq.load())
        return sum(1 for i in items if i.get("kind") == "proposal" and (_sq._is_open(i) or _sq.is_pending(i)))
    except Exception:
        return 0


def _last_pipeline_run_hours() -> float | None:
    """Return hours since the last pipeline run, parsed from the log's ----- timestamps.

    Returns None if the log is absent or has no timestamp lines.
    """
    from datetime import datetime, timezone
    import re
    if not _LOG_PATH.exists():
        return None
    try:
        # Read the tail of the log efficiently — timestamps are on ----- lines.
        text = _LOG_PATH.read_text(errors="replace")
        # Match lines like: ----- 2026-10-21T10:59:47-04:00 -----
        matches = re.findall(r"^----- (\S+) -----", text, re.MULTILINE)
        if not matches:
            return None
        last_ts = matches[-1]
        dt = datetime.fromisoformat(last_ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 3600
    except Exception:
        return None


def _collect_pipeline_warnings() -> list[str]:
    """Return a list of short warning strings about pipeline health.

    Called once per page render; results cached in _last_render_warnings so
    the chip in the header stays consistent across navigations without
    re-running on each subrequest.
    """
    global _last_render_warnings
    warnings: list[str] = []
    try:
        hours = _last_pipeline_run_hours()
        if hours is None:
            # Can't determine last run — fall back to last-analyzed-file age.
            rows = _analyzed_files()
            _, stale = _last_analyzed_at(rows)
            if stale == "danger":
                warnings.append("pipeline stale (>24 h since last analysis)")
            elif stale == "warn":
                warnings.append("pipeline stale (>8 h since last analysis)")
        elif hours > 24:
            warnings.append(f"pipeline stale — last run {hours:.0f} h ago")
        elif hours > 8:
            warnings.append(f"pipeline stale — last run {hours:.0f} h ago")
        # hours <= 8: pipeline is healthy, no warning
    except Exception:
        pass
    _last_render_warnings = warnings
    return warnings


def _render(template: str, **ctx) -> str:
    import json
    from jinja2 import Environment
    env = Environment(autoescape=True)
    env.filters["tojson"] = json.dumps
    # Cap flash from URL params so a crafted link can't break layout.
    if "flash" in ctx and ctx["flash"]:
        ctx["flash"] = str(ctx["flash"])[:200]
    wrapper = env.from_string(_HTML)
    from markupsafe import Markup
    body_tmpl = env.from_string(template)
    body = Markup(body_tmpl.render(**ctx))
    ctx.setdefault("pending_act_count", _pending_act_count())
    ctx.setdefault("speakers_open_count", _speakers_open_count())
    ctx.setdefault("render_warnings", _collect_pipeline_warnings())
    ctx.setdefault("page_title", _PAGE_TITLES.get(ctx.get("page", ""), "Transcript Analyzer"))
    return wrapper.render(body=body, shared_url=_shared_folder_url(), **ctx)


def _meeting_prep_brief(program_key: str, context_text: str, programs: list[dict]) -> dict:
    """Generate a meeting prep brief for the given program. Returns {bullets, program_label}."""
    try:
        from . import brief_state as _bs
        from . import claude_cli as _cli

        prog = next((p for p in programs if p["key"] == program_key), None)
        if prog is None:
            return {"bullets": ["Program not found."], "program_label": program_key}

        status_path = Path(prog["path"])
        status_text = status_path.read_text(encoding="utf-8")

        # Extract the last 2 "## Open signals" blocks
        open_signals_section = ""
        blocks = status_text.split("## Open signals")
        if len(blocks) > 1:
            last_two = "## Open signals".join(blocks[-2:]) if len(blocks) >= 3 else blocks[-1]
            open_signals_section = "## Open signals" + last_two
        else:
            open_signals_section = status_text[-3000:]

        # Get pending act items for this program
        by_prog = _bs.pending_by_program()
        prog_acts = by_prog.get(program_key, [])
        acts_text = "\n".join(f"- {i['text']}" for i in prog_acts) if prog_acts else "(none)"

        context_line = f"\nMeeting context: {context_text.strip()}" if context_text.strip() else ""

        prompt = f"""You are preparing Brad Gross (Revenue Cloud CTO) for a meeting about {prog['label']}.{context_line}

## Program status (STATUS.md — recent signals):
{open_signals_section[:2000]}

## Open act items for this program:
{acts_text}

Return exactly 3-5 bullet points. Each bullet: one concrete thing Brad should know or do in this meeting. No preamble, no hedging, no padding. Start each bullet with a **bold keyword**."""

        from .config import CONFIG as _cfg
        model = _cfg.models.get("STANDUP", "claude-sonnet-4-6")
        data = _cli.run_claude_p(prompt, model=model)
        raw_text = _cli.result_text(data)
        lines = [l.strip() for l in raw_text.strip().splitlines() if l.strip().startswith(("-", "•", "*"))]
        if not lines:
            lines = [l.strip() for l in raw_text.strip().splitlines() if l.strip()]
        return {"bullets": lines[:5], "program_label": prog["label"]}
    except Exception as exc:
        return {"bullets": [f"Error generating brief: {exc}"], "program_label": program_key}


def create_app():
    from flask import Flask, redirect, request, url_for
    from .config import CONFIG

    app = Flask(__name__)
    app.secret_key = "ta-ui-local-only"

    @app.get("/")
    def home():
        return redirect(url_for("brief_state_page"))

    @app.get("/files")
    def files_page():
        from .config import CONFIG
        from . import file_tags
        all_rows = _annotate_scope(_analyzed_files())
        flash = request.args.get("flash", "")
        flash_type = request.args.get("ft", "ok")
        # Scope badges fall back to defaults when the sidecar can't be read, so a
        # manual `personal` tag may be missing; disable editing and say so.
        try:
            file_tags.load_strict()
            tags_error = ""
        except file_tags.TagStoreUnreadable:
            tags_error = "File-tags sidecar unreadable — manual scope tags are not shown and the Scope menu is disabled."
        loc = _norm_files_loc(request.args.get("loc"))
        scope = _norm_files_scope(request.args.get("scope"))
        rows = [
            _redact_row(r) if r["scope"] == "personal" and scope != "personal" else r
            for r in all_rows
            if _loc_matches(r["archived"], loc) and _scope_matches(r["scope"], scope)
        ]
        with _job_lock:
            job_running = bool(_job and not _job["done"])
            job_label = _MODE_LABELS.get(_job["mode"], "job") if _job else ""
            job_output = _job["output"] if _job else ""
            job_done = _job["done"] if _job else True

        _last_ts, _last_stale = _last_analyzed_at(all_rows)
        return _render(
            _HOME_BODY,
            page="home",
            loc=loc,
            scope=scope,
            scope_choices=_SCOPE_CHOICES,
            tags_error=tags_error,
            tag_vocab=_tag_vocabulary(all_rows),
            rows=rows,
            stat_rows=all_rows,
            total_rows=len(all_rows),
            programs=_file_program_choices(),
            synthetic_keys=_NONSIEMENS_SCOPES,
            total_cost=_total_cost(all_rows),
            last_analyzed=_last_ts,
            last_analyzed_stale=_last_stale,
            analyzed_path=str(CONFIG.analyzed_path),
            analyzed_path_url=_analyzed_path_url(),
            flash=flash,
            flash_type=flash_type,
            job_running=job_running,
            job_label=job_label,
            job_output=job_output,
            job_done=job_done,
        )

    @app.post("/files/set-program")
    def files_set_program():
        output = request.form.get("output", "").strip()
        program = request.form.get("program", "").strip()
        back = _files_filter_args(request.form)
        if not output:
            return redirect(url_for("files_page", **back))

        import unicodedata
        from . import file_tags
        try:
            tags = file_tags.load_strict()
        except file_tags.TagStoreUnreadable as e:
            return redirect(url_for("files_page", flash=f"Project unchanged — {e}", ft="err", **back))
        index = file_tags.load_manifest_index()
        key = index.get(unicodedata.normalize("NFC", output))
        aid = file_tags.analysis_id(key) if key else ""
        path = _index_files(CONFIG.analyzed_path, skip_top=("_Superseded",)).get(
            unicodedata.normalize("NFC", output))
        current = file_tags.scope_resolution(path, tags=tags, manifest_index=index)[0] if path else ""

        # The manual sidecar tag is the single write path for internal/other-client:
        # it outranks the model's frontmatter scope, which an `_admin` override
        # (a rules-tier signal) does not.
        if program in _NONSIEMENS_SCOPES:
            if not aid or not path:
                return redirect(url_for("files_page", flash="Analysis not found", ft="err", **back))
            if current == "personal":
                return redirect(url_for(
                    "files_page", ft="err",
                    flash="Personal item — use the Scope menu (with confirmation) to move it out first",
                    **back,
                ))
            try:
                file_tags.set(aid, scope=program)
            except Exception as e:
                return redirect(url_for("files_page", flash=f"Scope unchanged — {e}", ft="err", **back))
        else:
            if program and aid and current in _NONSIEMENS_SCOPES:
                try:
                    file_tags.set(aid, scope="siemens")
                except Exception as e:
                    return redirect(url_for("files_page", flash=f"Project unchanged — {e}", ft="err", **back))
            _save_program_override(output, program)

        # Cascade: re-assign any brief-state items sourced from this file
        cascaded = 0
        try:
            from . import brief_state as _bs
            items = _bs._load()
            for item in items:
                if item.get("source_analyzed") == output:
                    item["program"] = program or None
                    cascaded += 1
            if cascaded:
                _bs._save(items)
        except Exception:
            pass

        if cascaded:
            flash_msg = f"Project set to '{program}' — {cascaded} action item(s) updated"
        else:
            flash_msg = f"Project set to '{program}'" if program else "Project assignment cleared"
        return redirect(url_for("files_page", flash=flash_msg, ft="ok", **back))

    def _strict_tags_or_error():
        from . import file_tags
        try:
            file_tags.load_strict()
            return None
        except file_tags.TagStoreUnreadable as e:
            return f"Scope unchanged — file-tags sidecar unreadable ({e})"

    def _files_back(flash_msg, ft, source):
        return redirect(url_for("files_page", flash=flash_msg, ft=ft, **_files_filter_args(source)))

    @app.post("/files/set-scope")
    def files_set_scope():
        from . import file_tags, quarantine
        aid = request.form.get("aid", "").strip()
        to = request.form.get("to", "").strip()
        if to not in file_tags.SCOPES:
            return _files_back("Invalid scope", "err", request.form)
        err = _strict_tags_or_error()
        if err:
            return _files_back(err, "err", request.form)
        plan = quarantine.plan(aid, to)
        if plan is None:
            return _files_back("Analysis not found", "err", request.form)
        if plan.kind != "tag":
            # Quarantine / un-quarantine move files: always confirm first.
            return redirect(url_for("files_scope_confirm", aid=aid, to=to, **_files_filter_args(request.form)))
        try:
            file_tags.set(aid, scope=to)
        except Exception as e:
            return _files_back(f"Scope unchanged — {e}", "err", request.form)
        return _files_back(f"Scope set to {to}", "ok", request.form)

    @app.post("/files/set-tags")
    def files_set_tags():
        import unicodedata
        from . import file_tags, quarantine
        from .filesystem import SUPERSEDED_DIR
        aid = request.form.get("aid", "").strip()
        try:
            store = file_tags.load_strict()
        except file_tags.TagStoreUnreadable as e:
            return _files_back(f"Tags unchanged — file-tags sidecar unreadable ({e})", "err", request.form)
        found = quarantine._manifest_entry(aid) if aid else None
        output = found[1].get("output_filename") if found else ""
        path = _index_files(CONFIG.analyzed_path, skip_top=(SUPERSEDED_DIR,)).get(
            unicodedata.normalize("NFC", output)) if output else None
        if path is None:
            return _files_back("Analysis not found", "err", request.form)
        if file_tags.scope_resolution(path, tags=store)[0] == "personal":
            return _files_back(
                "Personal item — tags are not editable; use the Scope menu (with confirmation) to move it out first",
                "err", request.form,
            )
        try:
            tags = file_tags.normalize_tags(request.form.get("tags", ""))
        except ValueError as e:
            return _files_back(f"Tags unchanged — {e}", "err", request.form)
        try:
            file_tags.set(aid, tags=tags)
        except Exception as e:
            return _files_back(f"Tags unchanged — {e}", "err", request.form)
        return _files_back(f"Tags updated ({len(tags)})", "ok", request.form)

    @app.get("/files/scope-confirm")
    def files_scope_confirm():
        from . import file_tags, quarantine
        aid = request.args.get("aid", "").strip()
        to = request.args.get("to", "").strip()
        if to not in file_tags.SCOPES:
            return _files_back("Invalid scope", "err", request.args)
        err = _strict_tags_or_error()
        if err:
            return _files_back(err, "err", request.args)
        plan = quarantine.plan(aid, to)
        if plan is None:
            return _files_back("Analysis not found", "err", request.args)
        if plan.kind == "tag":
            return _files_back("Nothing to confirm — use the Scope menu", "info", request.args)

        def rel(path):
            for base in (CONFIG.analyzed_path.parent, CONFIG.call_transcripts_path.parent):
                try:
                    return str(Path(path).relative_to(base))
                except ValueError:
                    continue
            return str(path)

        back = _files_filter_args(request.args)
        return _render(
            _SCOPE_CONFIRM_BODY,
            page="scope-confirm",
            plan=plan,
            rel=rel,
            loc=back.get("loc", "all"),
            scope=back.get("scope", "all"),
            cancel_url=url_for("files_page", **back),
        )

    @app.post("/files/scope-apply")
    def files_scope_apply():
        from . import file_tags, quarantine
        aid = request.form.get("aid", "").strip()
        to = request.form.get("to", "").strip()
        if to not in file_tags.SCOPES:
            return _files_back("Invalid scope", "err", request.form)
        err = _strict_tags_or_error()
        if err:
            return _files_back(err, "err", request.form)
        # Re-plan from disk: the confirm page may be stale.
        plan = quarantine.plan(aid, to)
        if plan is None:
            return _files_back("Analysis not found", "err", request.form)
        if plan.blockers:
            return _files_back("Nothing changed — " + "; ".join(plan.blockers), "err", request.form)
        result = quarantine.apply(plan)
        if result.failed:
            msg = "Partial: " + "; ".join(result.failed) + (" | done: " + ", ".join(result.done) if result.done else "")
            return _files_back(msg, "err", request.form)
        notes = [n for n in (plan.source_note, plan.alerts_note) if n and plan.kind == "quarantine"]
        msg = ("Marked personal" if plan.kind == "quarantine" else f"Moved out of personal → {to}") + \
            " — " + ", ".join(result.done) + (f" ({'; '.join(notes)})" if notes else "")
        return _files_back(msg, "ok", request.form)

    @app.post("/files/bulk-classify")
    def files_bulk_classify():
        import json as _json
        import os as _os
        from .program_pulse import classify_program as _classify
        from .manifest import is_superseded_key as _is_superseded
        from .manifest import load as _load_manifest

        manifest = _load_manifest()
        overrides = _load_program_overrides()
        count = 0
        for src, entry in manifest.items():
            if src.startswith("plaud:") or _is_superseded(src):
                continue
            output = entry.get("output_filename", "")
            if not output or output in overrides:
                continue
            fpath = CONFIG.analyzed_path / output
            if not fpath.exists():
                archive_root = CONFIG.analyzed_path / "_Archive"
                for _dir, _, _files in _os.walk(archive_root):
                    if output in _files:
                        fpath = Path(_dir) / output
                        break
            if not fpath.exists():
                continue
            try:
                prog = _classify(fpath)
            except Exception:
                continue
            if prog and prog != "_admin":
                overrides[output] = prog
                count += 1

        _PROGRAM_OVERRIDES_PATH.write_text(_json.dumps(overrides, indent=2))
        return {"count": count, "message": f"Classified {count} file(s)"}

    @app.post("/synthesize")
    def synthesize():
        global _job
        from datetime import datetime as _dt
        mode = request.form.get("mode", "daily")
        if mode not in ("daily", "weekly", "career", "catch-up", "timecard", "program-pulse"):
            return redirect(url_for("run_page", flash="Invalid mode", ft="err"))

        # Optional back-date for daily/weekly/timecard (recover a missed run). Ignored for career.
        date_arg = request.form.get("date", "").strip()
        if date_arg and mode in ("daily", "weekly", "timecard"):
            try:
                _dt.strptime(date_arg, "%Y-%m-%d")
            except ValueError:
                return redirect(url_for("run_page", flash=f"Invalid date {date_arg!r} (need YYYY-MM-DD)", ft="err"))
        else:
            date_arg = ""

        # catch-up only: optional lower bound on which backlog days to synthesize.
        since_arg = request.form.get("since", "").strip()
        if since_arg and mode == "catch-up":
            try:
                _dt.strptime(since_arg, "%Y-%m-%d")
            except ValueError:
                return redirect(url_for("run_page", flash=f"Invalid since-date {since_arg!r} (need YYYY-MM-DD)", ft="err"))
        else:
            since_arg = ""

        # career only: re-baseline by re-reading all analyses (default is incremental).
        full = bool(request.form.get("full")) and mode == "career"

        with _job_lock:
            if _job and not _job["done"]:
                return redirect(url_for("run_page", flash="A synthesis job is already running", ft="err"))
            _job = {"mode": mode, "output": "", "done": False, "returncode": None, "new_count": 0}

        cmd = [sys.executable, "-u", "-m", "analyzer", "synthesize", "--mode", mode]
        if date_arg:
            cmd += ["--date", date_arg]
        if since_arg:
            cmd += ["--since", since_arg]
        if full:
            cmd.append("--full")
        threading.Thread(target=_run_job, args=(cmd, mode), daemon=True).start()
        return redirect(url_for("run_page"))

    # ── /speakers: review calendar-derived speaker proposals ─────────────────
    def _speakers_back(msg, ft="ok"):
        return redirect(url_for("speakers_page", flash=msg, ft=ft, _anchor="sp-flash"))

    @app.get("/speakers")
    def speakers_page():
        from . import calendar_health, speaker_queue as sq
        data = sq.load()
        items, hidden_reason = sq.visible(data)
        proposals = [i for i in items if i.get("kind") == "proposal" and (sq._is_open(i) or sq.is_pending(i))]
        manual = [i for i in items if i.get("kind") == "manual" and sq._is_open(i)]
        manual.sort(key=lambda i: i.get("meeting_date") or "", reverse=True)
        manual_worth = [i for i in manual if i.get("snippets") and i.get("suggestions")]
        manual_rest = [i for i in manual if not (i.get("snippets") and i.get("suggestions"))]
        decided = [i for i in items if i not in proposals and i not in manual]
        evidence, _ = sq.countable(data)
        from . import speaker_audit as sa
        audit_data = sa.load()
        avail = sa.avail_of(evidence)
        open_round = None if hidden_reason else sa.current(audit_data, avail)
        audit = sa.summary(None if hidden_reason else sa.latest_done(audit_data, avail), avail)
        audit_rows = []
        if open_round:
            snips = {}
            for i in evidence:
                if i.get("snippets"):
                    snips.setdefault(sa._ref(i), i["snippets"])
            audit_rows = [{**e, "snippets": snips.get(sa._ref(e), "")} for e in sa._live(open_round, avail)
                          if e.get("answer") is None]
        suggestions = []
        if not hidden_reason:                    # names stay hidden whenever the queue is
            from . import prompts, speaker_memory
            try:
                rolodex_text = prompts.load_rolodex()
            except OSError:
                rolodex_text = ""
            suggestions = speaker_memory.rolodex_suggestions(rolodex_text, speaker_memory.variants(), evidence)
        return _render(
            _SPEAKERS_BODY, page="speakers",
            flash=request.args.get("flash", ""), flash_type=request.args.get("ft", "ok"),
            hidden_reason=hidden_reason, scanned_at=data.get("scanned_at"),
            cal=calendar_health.summary(),
            total_items=len(items), proposals=proposals, manual=manual, decided=decided,
            manual_worth=manual_worth, manual_rest=manual_rest,
            gate=sq.summary(evidence), default_since="2026-10-01",
            audit=audit, audit_open=open_round is not None, audit_rows=audit_rows,
            audit_total=len(sa._live(open_round, avail)) if open_round else 0,
            audit_rid=open_round.get("id", "") if open_round else "",
            audit_hidden=bool(hidden_reason),
            rolodex_suggestions=suggestions, rolodex_path=CONFIG.rolodex_path,
        )

    @app.post("/speakers/scan")
    def speakers_scan():
        global _job
        from datetime import datetime as _dt
        since = request.form.get("since", "").strip()
        if since:
            try:
                _dt.strptime(since, "%Y-%m-%d")
            except ValueError:
                return _speakers_back("Invalid since-date (need YYYY-MM-DD)", "err")
        with _job_lock:
            if _job and not _job["done"]:
                return _speakers_back("A job is already running", "err")
            _job = {"mode": "speakers-scan", "output": "", "done": False, "returncode": None, "new_count": 0}
        script = Path(__file__).parent.parent / "bin" / "resolve_speakers.py"
        cmd = [sys.executable, "-u", str(script), "--queue"]
        if since:
            cmd += ["--since", since]
        if request.form.get("fetch_missing"):
            cmd.append("--fetch-missing")
        threading.Thread(target=_run_job, args=(cmd, "speakers-scan"), daemon=True).start()
        return redirect(url_for("run_page"))

    @app.post("/speakers/decide")
    def speakers_decide():
        from . import speaker_queue as sq
        aid, label = request.form.get("aid", ""), request.form.get("label", "")
        verdict = request.form.get("verdict", "")
        # Each verdict reads only its own field: Right never picks up the 'Actual name' box.
        name = request.form.get("actual", "") if verdict == "wrong" else request.form.get("name", "")
        ok, msg = sq.decide(aid, label, verdict, name=name if name.strip() else None)
        return _speakers_back(msg, "ok" if ok else "err")

    @app.post("/speakers/assign")
    def speakers_assign():
        from . import speaker_queue as sq
        aid, label = request.form.get("aid", ""), request.form.get("label", "")
        if request.form.get("action") == "leave":
            ok, msg = sq.leave_unresolved(aid, label)
        else:
            ok, msg = sq.assign(aid, label, request.form.get("name", ""))
        return _speakers_back(msg, "ok" if ok else "err")

    @app.post("/speakers/audit/start")
    def speakers_audit_start():
        from . import speaker_audit as sa, speaker_queue as sq
        items, hidden_reason = sq.countable(sq.load())
        if hidden_reason:
            return _speakers_back(hidden_reason, "err")
        ok, msg = sa.start(items)
        return _speakers_back(msg, "ok" if ok else "err")

    @app.post("/speakers/audit/answer")
    def speakers_audit_answer():
        from . import speaker_audit as sa, speaker_queue as sq
        _, hidden_reason = sq.countable(sq.load())
        if hidden_reason:
            return _speakers_back(hidden_reason, "err")
        ok, msg = sa.answer(request.form.get("eid", ""), request.form.get("verdict", ""),
                           rid=request.form.get("rid", ""))
        return _speakers_back(msg, "ok" if ok else "err")

    @app.post("/speakers/undo")
    def speakers_undo():
        from . import speaker_queue as sq
        kind = request.form.get("kind", "")
        ok, msg = sq.undo(request.form.get("aid", ""), request.form.get("label", ""),
                          kind=kind if kind in ("proposal", "manual") else None)
        return _speakers_back(msg, "ok" if ok else "err")

    @app.post("/run-analysis")
    def run_analysis():
        global _job
        with _job_lock:
            if _job and not _job["done"]:
                return redirect(url_for("run_page", flash="A job is already running", ft="err"))
            _job = {"mode": "analysis", "output": "", "done": False, "returncode": None, "new_count": 0}

        cmd = [sys.executable, "-u", "-m", "analyzer"]
        threading.Thread(target=_run_job, args=(cmd, "analysis"), daemon=True).start()
        return redirect(url_for("run_page"))

    @app.get("/job-status")
    def job_status():
        from flask import jsonify
        with _job_lock:
            if _job is None:
                return jsonify({"done": True, "output": "", "returncode": None})
            return jsonify({
                "done": _job["done"],
                "output": _job["output"],
                "returncode": _job["returncode"],
                "new_count": _job.get("new_count", 0),
                # "proc" intentionally excluded — Popen is not JSON-serializable
            })

    @app.get("/settings")
    def settings():
        vals = _load_env_file()
        try:
            backup_line = _backup_module().describe_last_backup()
        except Exception:
            backup_line = "Last backup: unknown"
        drive_files = [
            ("PromptLibrary.md", str(CONFIG.prompt_library_path)),
            ("Program_Context_Brief.md", str(CONFIG.context_brief_path)),
            ("People Rolodex (04_people_rolodex.md)", str(CONFIG.rolodex_path)),
            ("Term Glossary (05_vocabulary.md)", str(CONFIG.vocabulary_path)),
        ]
        return _render(
            _SETTINGS_BODY,
            page="settings",
            fields=_SETTINGS_FIELDS,
            vals=vals,
            drive_files=drive_files,
            log_path=str(_LOG_PATH),
            prog_order=_merged_prog_order(),
            backup_line=backup_line,
            flash=request.args.get("flash", ""),
            flash_type=request.args.get("ft", "ok"),
        )

    @app.post("/settings/backup-state")
    def backup_state_now():
        try:
            res = _backup_module().run_backup(force=True)
        except Exception as e:
            return redirect(url_for("settings", flash=f"Backup failed ({type(e).__name__})", ft="err"))
        return redirect(url_for("settings", flash=res.message,
                                ft="err" if res.status == "unavailable" else "ok"))

    @app.post("/settings")
    def save_settings():
        for key, _label, kind, _desc in _SETTINGS_FIELDS:
            if kind == "toggle":
                value = "true" if request.form.get(key) else "false"
            else:
                value = request.form.get(key, "").strip()
            if value:
                _save_env_key(key, value)
            elif kind != "toggle":
                # Blank text field: leave the existing line untouched rather
                # than writing an empty value — accidental clear is destructive.
                pass
        return redirect(url_for("settings", flash="Settings saved.", ft="ok"))

    @app.get("/files/download")
    def files_download():
        from flask import Response
        from . import file_tags

        def page(status, msg):
            return Response(f"<!doctype html><title>{status}</title><p>{msg}</p>"
                            '<p><a href="/files">Back to files</a></p>',
                            status=status, mimetype="text/html")

        try:
            path = _download_target(request.args.get("aid", "").strip(), request.args.get("kind", ""))
        except file_tags.TagStoreUnreadable:
            return page(503, "File-tags sidecar unreadable — downloads are disabled until it is fixed.")
        except DownloadRefused:
            return page(404, "File not found.")
        try:
            data = _read_bytes(path)
        except OSError:
            return page(500, "Could not read the file (Drive may still be syncing). Try again shortly.")
        mimetype = "text/markdown" if path.suffix.lower() == ".md" else "text/plain"
        resp = Response(data, mimetype=mimetype)
        resp.charset = "utf-8"
        resp.headers["Content-Disposition"] = _attachment_disposition(path.name)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    @app.get("/open-file")
    def open_file():
        path = request.args.get("path", "")
        if path:
            subprocess.run(["open", path], check=False)
        if request.args.get("back") == "files":
            return ("", 204)
        return redirect(url_for("settings", flash=f"Opened {Path(path).name}", ft="ok"))

    @app.get("/open-log")
    def open_log():
        subprocess.run(["open", str(_LOG_PATH)], check=False)
        return redirect(url_for("settings", flash="Opened run log", ft="ok"))

    def _slack_context() -> dict:
        from datetime import date as _date
        from datetime import datetime as _dt
        from datetime import timedelta
        from . import period
        dirs = [CONFIG.call_transcripts_path, CONFIG.analyzed_path]
        archive = CONFIG.analyzed_path / "_Archive"
        if archive.is_dir():
            dirs += sorted(d for d in archive.iterdir() if d.is_dir())
        if CONFIG.notes_processed_path.is_dir():
            dirs += sorted(d for d in CONFIG.notes_processed_path.iterdir() if d.is_dir())
        latest = period.latest_covered_end(dirs)
        start, end = period.default_range(latest, _dt.now())
        hint = (f"Last covered through {latest:%b} {latest.day} ({latest:%a})"
                if latest else "No Slack summaries found yet")
        return {
            "start": start.isoformat(), "end": end.isoformat(), "title": "Slack Canvas",
            "content": "", "hint": hint,
            "max_date": (_date.today() + timedelta(days=1)).isoformat(),
            "inbox_path": str(CONFIG.call_transcripts_path),
        }

    def _slack_form_page(values: dict, flash: str = "", flash_type: str = "ok"):
        from datetime import date as _date
        from . import period
        ctx = {**_slack_context(), **values}
        try:
            ctx["filename"] = period.canvas_filename(
                _date.fromisoformat(ctx["start"]), _date.fromisoformat(ctx["end"]), ctx["title"] or "Slack Canvas")
        except ValueError:
            ctx["filename"] = "(choose a valid From and To date)"
        return _render(_SLACK_PASTE_BODY, page="slack-paste", flash=flash, flash_type=flash_type, **ctx)

    def _slack_parse(form):
        """-> (values, start, end, name, error). Error is '' when the input is usable."""
        from datetime import date as _date
        from . import period
        values = {
            "start": form.get("start", "").strip(), "end": form.get("end", "").strip(),
            "title": form.get("title", ""), "content": form.get("content", ""),
        }
        try:
            start, end = _date.fromisoformat(values["start"]), _date.fromisoformat(values["end"])
        except ValueError:
            return values, None, None, None, "Enter valid From and To dates (YYYY-MM-DD)."
        if start > end:
            return values, start, end, None, "From must be on or before To."
        err = period.validate(start, end, _date.today())
        if err:
            return values, start, end, None, err
        if not values["content"].strip():
            return values, start, end, None, "Content was empty — nothing saved."
        title = values["title"].strip() or "Slack Canvas"
        return values, start, end, period.canvas_filename(start, end, title), ""

    def _slack_save(name: str, content: str) -> str:
        """Atomic write into the inbox; returns '' or an error message."""
        from . import filesystem
        try:
            filesystem.write_text(CONFIG.call_transcripts_path / name, content)
        except Exception as exc:
            return f"Write failed: {exc}"
        return ""

    @app.get("/slack-paste")
    def slack_paste_form():
        return _slack_form_page(
            {}, flash=request.args.get("flash", ""), flash_type=request.args.get("ft", "ok"))

    @app.post("/slack-paste")
    def slack_paste():
        from . import period, supersede
        values, start, end, name, error = _slack_parse(request.form)
        if error:
            return _slack_form_page(values, error, "err")
        plan = supersede.plan(start, end, name)
        if plan.blockers:
            return _slack_form_page(values, "; ".join(plan.blockers), "err")
        if plan.matches:
            return _slack_confirm_page(plan, values)
        error = _slack_save(name, values["content"])
        if error:
            return _slack_form_page(values, error, "err")
        msg = f"Saved to inbox: {name}"
        if plan.warnings:
            msg += "; overlaps " + ", ".join(rng for _key, rng in plan.warnings)
        return redirect(url_for("slack_paste_form", flash=msg, ft="ok"))

    def _slack_confirm_page(plan, values: dict, flash: str = "", flash_type: str = "err"):
        from . import period

        def rel(path):
            for base in (CONFIG.analyzed_path.parent, CONFIG.call_transcripts_path.parent):
                try:
                    return str(Path(path).relative_to(base))
                except ValueError:
                    continue
            return str(path)

        return _render(
            _SLACK_CONFIRM_BODY,
            page="slack-confirm",
            plan=plan,
            rel=rel,
            range_label=period.format_range(plan.start, plan.end),
            analyzed_on=lambda m: (m.analyzed_at or "an unknown date")[:10],
            flash=flash,
            flash_type=flash_type,
            **values,
        )

    @app.post("/slack-paste/supersede")
    def slack_paste_supersede():
        from . import period, supersede
        values, start, end, name, error = _slack_parse(request.form)
        if error:
            return _slack_form_page(values, error, "err")
        # Re-plan from disk: the confirm page may be stale.
        plan = supersede.plan(start, end, name)
        if plan.blockers:
            return _slack_form_page(values, "Nothing changed — " + "; ".join(plan.blockers), "err")
        result = supersede.apply(plan) if plan.matches else supersede.Result()
        if result.failed:
            msg = "Not replaced, new file not saved — " + "; ".join(result.failed)
            if result.done:
                msg += " | done: " + ", ".join(result.done)
            return _slack_form_page(values, msg, "err")
        error = _slack_save(name, values["content"])
        if error:
            return _slack_form_page(values, error, "err")
        label = period.format_range(start, end)
        detail = ", ".join(result.done) if result.done else "nothing to replace"
        return redirect(url_for(
            "slack_paste_form", flash=f"Replaced {label}: {detail}. Saved to inbox: {name}", ft="ok"))

    @app.post("/files/backfill-program")
    def files_backfill_program():
        global _job
        program = request.form.get("program", "").strip()
        if not program:
            return redirect(url_for("settings", flash="No program specified", ft="err"))
        with _job_lock:
            if _job and not _job["done"]:
                return redirect(url_for("settings", flash="A job is already running", ft="err"))
            _job = {"mode": "program-pulse", "output": "", "done": False, "returncode": None, "new_count": 0}
        cmd = [
            sys.executable, "-u", "-m", "analyzer", "synthesize",
            "--mode", "program-pulse", "--backfill", "--programs", program,
        ]
        threading.Thread(target=_run_job, args=(cmd, "program-pulse"), daemon=True).start()
        return redirect(url_for("run_page", flash=f"Backfill started for {program}", ft="ok"))

    @app.get("/run")
    def run_page():
        with _job_lock:
            job_running = bool(_job and not _job["done"])
            job_label = _MODE_LABELS.get(_job["mode"], "job") if _job else ""
            job_output = _job["output"] if _job else ""
        return _render(
            _RUN_BODY,
            page="run",
            flash=request.args.get("flash", ""),
            flash_type=request.args.get("ft", "ok"),
            job_running=job_running,
            job_label=job_label,
            job_output=job_output,
            last_weekly=_last_weekly_info(),
        )

    @app.get("/brief-state")
    def brief_state_page():
        from . import brief_state as _bs
        from datetime import date as _date
        today = _date.today()

        def _enrich_act(item):
            item = dict(item)
            dl = item.get("deadline")
            if dl:
                d = _date.fromisoformat(dl)
                item["overdue"] = d < today
                item["days_overdue"] = (today - d).days if d < today else 0
            else:
                item["overdue"] = False
                item["days_overdue"] = 0
            return item

        def _enrich_they_owe(item):
            item = dict(item)
            dl = item.get("deadline")
            if dl:
                d = _date.fromisoformat(dl)
                item["they_overdue"] = d < today
                item["days_overdue"] = (today - d).days if d < today else 0
            else:
                item["they_overdue"] = False
                item["days_overdue"] = 0
            return item

        # Auto-dismiss inbox candidates that duplicate already-promoted items
        _bs.dedupe_candidates()

        all_items = _bs.all_items()
        from datetime import timedelta
        week_ago = (today - timedelta(days=7)).isoformat()
        recent_closed = [
            i for i in all_items
            if i.get("status") in ("complete", "dropped", "expired")
            and (i.get("closed_at") or "") >= week_ago
            and not i.get("quarantined")  # dropped by a personal quarantine; text is personal
        ]
        recent_closed.sort(key=lambda i: i.get("closed_at", ""), reverse=True)

        with _job_lock:
            job_running = bool(_job and not _job["done"])
            job_label = _MODE_LABELS.get(_job["mode"], "job") if _job else ""
            job_output = _job["output"] if _job else ""

        def _sort_acts(items):
            def _key(i):
                overdue = i.get("overdue", False)
                dl = i.get("deadline") or ""
                pos = i.get("position") if i.get("position") is not None else 9999
                return (0 if overdue else 1, dl or "9999-99-99", pos)
            return sorted(items, key=_key)

        raw_acts = [_enrich_act(i) for i in _bs.pending_acts()]
        pinned = [_enrich_act(i) for i in _bs.pinned_acts()]
        pinned_ids = {i["id"] for i in pinned}
        unpinned_acts = [i for i in _sort_acts(raw_acts) if i["id"] not in pinned_ids]

        # Group unpinned acts by program; null → "_unassigned"
        prog_order = _load_prog_order()
        _prog_labels = {p["key"]: p["label"] for p in _get_programs()}

        def _group_by_program(items, row_key="rows"):
            by_prog: dict[str, list] = {}
            for item in items:
                k = item.get("program") or "_unassigned"
                by_prog.setdefault(k, []).append(item)

            def _label(k):
                if k == "_unassigned":
                    return "Unassigned"
                return _prog_labels.get(k, k)

            groups = [
                {"key": k, "label": _label(k), row_key: by_prog[k]}
                for k in prog_order if k in by_prog
            ]
            for k, grp_items in by_prog.items():
                if k not in prog_order:
                    groups.append({"key": k, "label": _label(k), row_key: grp_items})
            return groups

        act_groups = _group_by_program(unpinned_acts, "acts")
        watch_groups = _group_by_program(_bs.pending_watches(), "rows")
        delegate_items = [i for i in all_items if i.get("type") == "delegate" and i.get("status") == "pending"]
        delegate_groups = _group_by_program(delegate_items, "rows")
        they_owe_list = [_enrich_they_owe(i) for i in _bs.pending_they_owe()]
        they_owe_groups = _group_by_program(they_owe_list, "rows")
        closed_groups = _group_by_program(recent_closed, "rows")
        inbox_groups = _group_by_program(_bs.pending_candidates(), "rows")

        return _render(
            _BRIEF_STATE_BODY,
            page="brief-state",
            today_iso=today.isoformat(),
            candidate_items=_bs.pending_candidates(),
            act_items=_sort_acts(raw_acts),       # kept for overdue banner
            act_groups=act_groups,
            pinned_acts=pinned,
            watch_items=_bs.pending_watches(),
            watch_groups=watch_groups,
            delegate_items=delegate_items,
            delegate_groups=delegate_groups,
            they_owe_items=they_owe_list,
            they_owe_groups=they_owe_groups,
            recent_closed=recent_closed,
            closed_groups=closed_groups,
            inbox_groups=inbox_groups,
            programs=_get_programs(),
            prog_order=prog_order,
            flash=request.args.get("flash", ""),
            flash_type=request.args.get("ft", "ok"),
            job_running=job_running,
            job_label=job_label,
            job_output=job_output,
            last_pulse=_last_pulse_info(),
            last_weekly=_last_weekly_info(),
            analyzed_path=str(CONFIG.analyzed_path),
        )

    @app.post("/brief-state/accept/<item_id>")
    def brief_state_accept(item_id):
        from . import brief_state as _bs
        item_type = request.form.get("type", "act")
        program = request.form.get("program") or None
        try:
            found = _bs.accept_candidate(item_id, item_type)
        except ValueError as e:
            return redirect(url_for("brief_state_page", flash=str(e), ft="err") + "#inbox")
        if found and program:
            _bs.set_program(item_id, program)
        msg = f"Accepted as {item_type}" if found else "Item not found"
        ft = "ok" if found else "err"
        return redirect(url_for("brief_state_page", flash=msg, ft=ft) + "#inbox")

    @app.post("/brief-state/dismiss-all-candidates")
    def brief_state_dismiss_all_candidates():
        from . import brief_state as _bs
        candidates = _bs.pending_candidates()
        for item in candidates:
            _bs.dismiss_candidate(item["id"])
        n = len(candidates)
        msg = f"Dismissed {n} candidate{'s' if n != 1 else ''}" if n else "No candidates to dismiss"
        return redirect(url_for("brief_state_page", flash=msg, ft="ok") + "#inbox")

    @app.post("/brief-state/dismiss-candidate/<item_id>")
    def brief_state_dismiss_candidate(item_id):
        from . import brief_state as _bs
        found = _bs.dismiss_candidate(item_id)
        msg = "Dismissed" if found else "Item not found"
        ft = "ok" if found else "err"
        return redirect(url_for("brief_state_page", flash=msg, ft=ft) + "#inbox")

    @app.post("/brief-state/close/<item_id>")
    def brief_state_close(item_id):
        from . import brief_state as _bs
        status = request.form.get("status", "complete")
        if status not in ("complete", "dropped", "expired"):
            return redirect(url_for("brief_state_page", flash="Invalid status", ft="err"))
        found = _bs.close(item_id, status)
        msg = "Marked " + status if found else "Item not found"
        ft = "ok" if found else "err"
        anchor = request.form.get("return_to", "")
        dest = url_for("brief_state_page", flash=msg, ft=ft)
        if anchor:
            dest += f"#{anchor}"
        return redirect(dest)

    @app.post("/brief-state/reopen/<item_id>")
    def brief_state_reopen(item_id):
        from . import brief_state as _bs
        found = _bs.reopen(item_id)
        msg = "Reopened" if found else "Item not found"
        ft = "ok" if found else "err"
        return redirect(url_for("brief_state_page", flash=msg, ft=ft))

    @app.post("/brief-state/defer/<item_id>")
    def brief_state_defer(item_id):
        from . import brief_state as _bs
        from datetime import datetime as _dt
        target = request.form.get("target", "").strip()
        try:
            _dt.strptime(target, "%Y-%m-%d")
        except ValueError:
            return redirect(url_for("brief_state_page", flash="Invalid defer date", ft="err"))
        found = _bs.defer(item_id, target)
        msg = f"Deferred to {target}" if found else "Item not found"
        ft = "ok" if found else "err"
        anchor = request.form.get("return_to", "")
        dest = url_for("brief_state_page", flash=msg, ft=ft)
        return redirect(dest + f"#{anchor}" if anchor else dest)

    @app.post("/brief-state/pin/<item_id>")
    def brief_state_pin(item_id):
        from . import brief_state as _bs
        found = _bs.pin(item_id)
        msg = "Pinned to Today's Focus" if found else "Item not found"
        ft = "ok" if found else "err"
        anchor = request.form.get("return_to", "")
        dest = url_for("brief_state_page", flash=msg, ft=ft)
        return redirect(dest + f"#{anchor}" if anchor else dest)

    @app.post("/brief-state/unpin/<item_id>")
    def brief_state_unpin(item_id):
        from . import brief_state as _bs
        found = _bs.unpin(item_id)
        msg = "Unpinned" if found else "Item not found"
        ft = "ok" if found else "err"
        anchor = request.form.get("return_to", "")
        dest = url_for("brief_state_page", flash=msg, ft=ft)
        return redirect(dest + f"#{anchor}" if anchor else dest)

    @app.post("/brief-state/loe/<item_id>")
    def brief_state_loe(item_id):
        from . import brief_state as _bs
        loe = request.form.get("loe") or None
        try:
            found = _bs.set_loe(item_id, loe)
        except ValueError as e:
            return redirect(url_for("brief_state_page", flash=str(e), ft="err"))
        msg = f"LoE set to {loe}" if (found and loe) else ("LoE cleared" if found else "Item not found")
        ft = "ok" if found else "err"
        anchor = request.form.get("return_to", "")
        dest = url_for("brief_state_page", flash=msg, ft=ft)
        return redirect(dest + f"#{anchor}" if anchor else dest)

    @app.post("/brief-state/set-owner/<item_id>")
    def brief_state_set_owner(item_id):
        from . import brief_state as _bs
        owner = (request.form.get("owner") or "").strip() or None
        all_items = _bs.all_items()
        target = next((i for i in all_items if i["id"] == item_id), None)
        if target is None:
            return redirect(url_for("brief_state_page", flash="Item not found", ft="err"))
        updated = dict(target)
        updated["owner"] = owner or "Brad"
        _bs.upsert(updated)
        anchor = request.form.get("return_to", "")
        dest = url_for("brief_state_page", flash=f"Owner set to {updated['owner']}", ft="ok")
        return redirect(dest + f"#{anchor}" if anchor else dest)

    @app.post("/brief-state/re-own/<item_id>")
    def brief_state_re_own(item_id):
        from . import brief_state as _bs
        all_items = _bs.all_items()
        target = next((i for i in all_items if i["id"] == item_id), None)
        if target is None:
            return redirect(url_for("brief_state_page", flash="Item not found", ft="err"))
        updated = dict(target)
        updated["type"] = "act"
        updated["owner"] = "Brad"
        updated["notes"] = ((updated.get("notes") or "") + "; re-owned via UI").lstrip("; ")
        _bs.upsert(updated)
        anchor = request.form.get("return_to", "")
        dest = url_for("brief_state_page", flash="Re-owned", ft="ok")
        return redirect(dest + f"#{anchor}" if anchor else dest)

    @app.post("/brief-state/close-group")
    def brief_state_close_group():
        from . import brief_state as _bs
        from flask import jsonify
        ids = request.form.getlist("ids")
        status = request.form.get("status", "complete")
        if status not in ("complete", "dropped"):
            return redirect(url_for("brief_state_page", flash="Invalid status", ft="err"))
        count = 0
        for item_id in ids:
            if _bs.close(item_id, status):
                count += 1
        anchor = request.form.get("anchor", "")
        msg = f"{count} item{'s' if count != 1 else ''} marked {status}"
        dest = url_for("brief_state_page", flash=msg, ft="ok")
        if anchor:
            dest += f"#{anchor}"
        return redirect(dest)

    @app.post("/brief-state/prog-order")
    def brief_state_prog_order():
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        order = data.get("order", [])
        if not isinstance(order, list):
            return jsonify({"ok": False}), 400
        _save_prog_order(order)
        return jsonify({"ok": True})

    @app.post("/brief-state/assign-program/<item_id>")
    def brief_state_assign_program(item_id):
        from . import brief_state as _bs
        program = request.form.get("program") or None
        found = _bs.set_program(item_id, program)
        msg = f"Program set to {program}" if (found and program) else ("Program cleared" if found else "Item not found")
        ft = "ok" if found else "err"
        anchor = request.form.get("return_to", "")
        dest = url_for("brief_state_page", flash=msg, ft=ft)
        return redirect(dest + f"#{anchor}" if anchor else dest)

    @app.post("/brief-state/reorder")
    def brief_state_reorder():
        from . import brief_state as _bs
        from flask import jsonify
        data = request.get_json(silent=True) or {}
        ordered_ids = data.get("ids", [])
        if not isinstance(ordered_ids, list):
            return jsonify({"ok": False, "error": "ids must be a list"}), 400
        _bs.reorder_acts(ordered_ids)
        return jsonify({"ok": True})

    @app.get("/source/<item_id>")
    def source_view(item_id):
        from flask import jsonify
        from . import brief_state as _bs
        all_items = _bs.all_items()
        item = next((i for i in all_items if i["id"] == item_id), None)
        if item is None:
            return jsonify({"text": "Item not found."}), 404
        source_pulse = item.get("source_pulse", "")
        if not source_pulse:
            return jsonify({"text": "(No source file linked to this item.)"}), 200
        from .filesystem import PERSONAL_DIR
        # Basename only: a crafted source_pulse must not reach into _Personal/ (or ../).
        if Path(source_pulse).name != source_pulse or PERSONAL_DIR in source_pulse:
            return jsonify({"text": f"Source file not found: {source_pulse}"}), 200
        try:
            analyzed_dir = CONFIG.analyzed_path
            source_path = analyzed_dir / source_pulse
            if not source_path.exists():
                # Try partial match
                candidates = [f for f in analyzed_dir.iterdir() if f.is_file() and source_pulse in f.name]
                if candidates:
                    source_path = candidates[0]
                else:
                    return jsonify({"text": f"Source file not found: {source_pulse}"}), 200
            text = source_path.read_text(encoding="utf-8", errors="replace")
            return jsonify({"text": text[:50000]})
        except Exception as exc:
            return jsonify({"text": f"Error reading source: {exc}"}), 200

    @app.get("/prep")
    def prep_page():
        return _render(
            _PREP_BODY,
            page="prep",
            programs=_get_programs(),
            flash=request.args.get("flash", ""),
            flash_type=request.args.get("ft", "ok"),
        )

    @app.post("/meeting-prep")
    def meeting_prep():
        from flask import jsonify, request as _req
        import json as _json
        data = _req.get_json(force=True, silent=True) or {}
        program_key = str(data.get("program", "")).strip()
        context_text = str(data.get("context", "")).strip()[:500]

        programs = _get_programs()
        valid_keys = {p["key"] for p in programs}
        if program_key not in valid_keys:
            return jsonify({"bullets": ["Invalid program key."], "program_label": ""}), 400

        result = _meeting_prep_brief(program_key, context_text, programs)
        return jsonify(result)

    @app.post("/restart")
    def restart():
        # If a job is running, terminate it before re-execing so the subprocess
        # doesn't run orphaned (billing Claude quota with no UI visibility).
        with _job_lock:
            if _job and not _job.get("done"):
                proc = _job.get("proc")
                if proc is not None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=3)
                    except Exception:
                        pass
                else:
                    return redirect(url_for(
                        "settings",
                        flash="A job is running — wait for it to finish before restarting.",
                        ft="err",
                    ))

        # Re-exec this process in place (same interpreter + argv), which reloads
        # all module code and re-reads CONFIG/.env at import. os.execv replaces
        # the process, so the worker job lock above is the only safety needed.
        # Defer slightly so this HTTP response (the redirect + flash) is fully
        # sent before the process is replaced; the browser then reconnects to
        # the fresh server on its next request.
        def _reexec():
            # Spawn a fresh, detached replacement and exit this process. We do
            # NOT os.execv: that inherits the live listening socket FD, so the
            # new image fails to rebind the port ("Address already in use"). A
            # separate process + this one exiting releases the socket cleanly;
            # main() retries the bind to absorb the brief handoff overlap.
            time.sleep(0.5)
            subprocess.Popen(_REEXEC_ARGV, start_new_session=True,
                             cwd=str(Path(__file__).parent.parent))
            os._exit(0)

        threading.Thread(target=_reexec, daemon=True).start()
        return redirect(url_for(
            "settings",
            flash="Restarting server… reload the page in a moment.",
            ft="ok",
        ))

    return app


def main(port: int = 7070) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="python -m analyzer ui")
    parser.add_argument("--port", type=int, default=7070)
    parser.add_argument(
        "--no-open", action="store_true",
        help="Don't open a browser tab (used by the /restart self-relaunch).",
    )
    args = parser.parse_args()

    # Capture the canonical relaunch command for /restart. Rebuild the
    # `-m analyzer ui` form explicitly — sys.argv is unreliable here (see
    # _REEXEC_ARGV). --no-open so a restart doesn't spawn a duplicate browser tab.
    global _REEXEC_ARGV
    _REEXEC_ARGV = [sys.executable, "-m", "analyzer", "ui",
                    "--port", str(args.port), "--no-open"]

    app = create_app()
    threading.Thread(target=_startup_backup, daemon=True).start()
    url = f"http://localhost:{args.port}"
    print(f"Dashboard running at {url}")
    if not args.no_open:
        subprocess.run(["open", url], check=False)

    # Retry the bind briefly: on a /restart relaunch the old process may still
    # be releasing the port for a fraction of a second. Without this the fresh
    # server would die with "Address already in use" and the UI wouldn't return.
    last_err: OSError | None = None
    for attempt in range(10):
        try:
            app.run(host="127.0.0.1", port=args.port, debug=False, use_reloader=False)
            return 0
        except OSError as e:
            last_err = e
            time.sleep(0.5)
    print(f"ERROR: could not bind port {args.port} after retries: {last_err}",
          file=sys.stderr)
    return 1
