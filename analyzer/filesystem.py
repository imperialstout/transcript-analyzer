import errno
import io
import re
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

from . import drive_client
from .config import CONFIG
from .filing import LEADING_PREFIX

# Quarantine folder name for personal-scope items (under both Analyzed/ and the
# _Processed roots). file_tags imports this module, so it can't be imported here;
# a test pins this equal to file_tags._PERSONAL_DIR.
PERSONAL_DIR = "_Personal"

# Holding folder (under Analyzed/ and each _Processed root) for artifacts replaced
# by a re-pasted Slack summary of the same range. Nothing reads it back in.
SUPERSEDED_DIR = "_Superseded"


def resolve_scope(text: str, manifest_key: str) -> tuple[str, str]:
    """Return (scope, source) for a freshly produced analysis.

    Same precedence as `file_tags.scope_resolution`, except the manual sidecar is
    looked up by the manifest key itself: an analysis whose frontmatter couldn't
    be stamped (no `analysis_id` in `text`) must still honor a manual override.

    Raises `file_tags.TagStoreUnreadable` if the sidecar can't be read: callers
    run this inside their fail-closed try, so the source stays in place with no
    outputs or manifest record and is retried next run.
    """
    from . import file_tags  # lazy: file_tags imports this module

    tags = file_tags.load_strict()
    manual = file_tags.manual_scope(tags.get(file_tags.analysis_id(manifest_key)))
    if manual is not None:
        return manual, "manual"
    return file_tags.scope_resolution(None, text=text, tags=tags)


def personal_label(manifest_key: str) -> str:
    """Log-safe stand-in for a personal item's title/filename."""
    from . import file_tags

    return f"personal item {file_tags.analysis_id(manifest_key)}"


def presumed_personal(manifest_key: str, text: str = "") -> bool:
    """Whether log lines about this item must withhold its title. Never raises.

    Used before (or around) the authoritative `resolve_scope` call, so any
    error -- notably an unreadable sidecar that may hold a manual `personal`
    tag -- counts as personal.
    """
    try:
        return resolve_scope(text, manifest_key)[0] == "personal"
    except Exception:
        return True

# Optional imports — graceful degradation so uninstalled packages only break
# the specific format, not the whole pipeline.
try:
    import pypdf
    _PYPDF_AVAILABLE = True
except ImportError:
    _PYPDF_AVAILABLE = False

try:
    import docx as _docx
    _DOCX_AVAILABLE = True
except ImportError:
    _DOCX_AVAILABLE = False

try:
    import pptx as _pptx
    _PPTX_AVAILABLE = True
except ImportError:
    _PPTX_AVAILABLE = False

try:
    import pymupdf as _fitz
    _PYMUPDF_AVAILABLE = True
except ImportError:
    try:
        import fitz as _fitz  # pymupdf legacy import name
        _PYMUPDF_AVAILABLE = True
    except ImportError:
        _PYMUPDF_AVAILABLE = False

_PROGRAM_REFERENCE_FILENAME = "[PROGRAM REFERENCE].md"
_DOCUMENT_EXTENSIONS = {".pdf", ".docx", ".md", ".txt", ".pptx", ".html", ".htm", ".png", ".jpg", ".jpeg"}
_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg"}
_UNSUPPORTED_EXTENSIONS = {".xlsx", ".xls", ".gif", ".svg", ".zip", ".csv"}

_DATE_TOKEN = re.compile(r"\d{4}-\d{2}-\d{2}")

# Gemini/Plaud markdown exports inline screen-share frames as base64 data URIs
# (`![alt](data:image/png;base64,iVBOR…)`). A single meeting's images can balloon
# the file to multiple MB — one ARM-kickoff export was 3.3MB (~826K tokens) of
# which only ~15KB was actual notes — which blows past the model's context window
# and makes `claude -p` exit 1 with no stderr. Since the pipeline fails closed,
# that one file then retries on every scheduled run. Strip the blobs at read time;
# the image bytes are never analyzable content anyway.
_DATA_URI = re.compile(r"data:[^;,\s]+;base64,[A-Za-z0-9+/=\s]+")


def strip_data_uris(text: str) -> str:
    """Replace inline base64 data URIs with a short placeholder.

    Targets the markdown-image form `![alt](data:image/...;base64,...)`. We
    swap the whole `data:` payload for `[embedded image removed]` so the
    surrounding markdown (and any alt text before it) stays intact.
    """
    return _DATA_URI.sub("[embedded image removed]", text)


def list_unanalyzed_transcripts() -> tuple[list[Path], int]:
    """Return (.txt/.md files at root, count of .gdoc files seen).

    Subfolders (including _Processed/) are skipped — only the root counts.
    The .gdoc count is surfaced so the caller can warn Brad if the Zap
    update hasn't landed yet.
    """
    root = CONFIG.call_transcripts_path
    if not root.exists():
        raise FileNotFoundError(f"Call Transcripts path does not exist: {root}")
    txts: list[Path] = []
    gdocs = 0
    for entry in root.iterdir():
        if entry.is_dir():
            continue
        if entry.suffix in (".txt", ".md"):
            # [SHAREABLE] and [ANALYZED] files are output artifacts that can
            # land back in the inbox via Drive sync. Never re-analyze them.
            if "[SHAREABLE]" in entry.name or "[ANALYZED]" in entry.name:
                continue
            txts.append(entry)
        elif entry.suffix == ".gdoc":
            gdocs += 1
    return sorted(txts), gdocs


def move_to_processed(
    transcript_path: Path,
    meeting_date: date,
    processed_root: Path | None = None,
    personal: bool = False,
) -> Path:
    root = processed_root or CONFIG.processed_path
    if personal:
        root = root / PERSONAL_DIR
    target_dir = root / f"{meeting_date.year:04d}-{meeting_date.month:02d}"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / transcript_path.name
    if target.exists():
        # Drive sync lag can leave a stale copy in the inbox after a successful
        # move. The target is authoritative — just remove the stale source.
        print(
            f"  move_to_processed: {transcript_path.name} already in _Processed "
            f"— removing stale inbox copy",
            file=sys.stderr,
        )
        transcript_path.unlink()
        return target
    transcript_path.rename(target)
    return target


def _normalize(s: str) -> str:
    return re.sub(r"\s+", " ", s.lower()).strip()


def _core_title(filename: str) -> str:
    stem = Path(filename).stem
    stem = LEADING_PREFIX.sub("", stem)
    return _normalize(stem)


def _dates_in(name: str) -> set[str]:
    return set(_DATE_TOKEN.findall(name))


def fuzzy_is_analyzed(transcript_path: Path) -> bool:
    return fuzzy_match(transcript_path) is not None


def is_personal_output(path: Path) -> bool:
    """True if `path` sits under Analyzed/_Personal/."""
    try:
        return PERSONAL_DIR in path.relative_to(CONFIG.analyzed_path).parts
    except ValueError:
        return False


def fuzzy_match(transcript_path: Path) -> Path | None:
    """Backstop for when the manifest is missing or out of sync; returns the match.

    Primary path: source filename has a 4-digit year date token — requires
    both a date-token overlap AND the core title as a substring. Date overlap
    prevents short common titles ("Sync") from collapsing distinct meetings.

    Fallback path: source filename has NO 4-digit year (e.g. Slack exports
    like "06-02 Title.txt") — does a title-only match with a higher confidence
    bar (needle >= 15 chars) so short generic titles still can't false-positive.

    Both paths search Analyzed/, Analyzed/_Archive/ AND Analyzed/_Personal/ so a
    file that was archived after a prior synthesis run, or quarantined as
    personal, is still detected as already done (a re-dropped personal source
    must not be re-analyzed).
    """
    analyzed_root = CONFIG.analyzed_path
    if not analyzed_root.exists():
        return None
    needle = _core_title(transcript_path.name)
    if len(needle) < 5:
        return None
    transcript_dates = _dates_in(transcript_path.name)
    no_date_source = not transcript_dates

    # Higher confidence bar when source has no date to anchor the match.
    if no_date_source and len(needle) < 15:
        return None

    def _all_analyzed():
        for f in analyzed_root.iterdir():
            if not f.is_dir():
                yield f
        for sub in ("_Archive", PERSONAL_DIR):
            folder = analyzed_root / sub
            if folder.exists():
                for f in folder.rglob("*"):
                    if not f.is_dir():
                        yield f

    for analyzed in _all_analyzed():
        if not no_date_source:
            if not transcript_dates & _dates_in(analyzed.stem):
                continue
        if needle in _normalize(analyzed.stem):
            return analyzed
    return None


def read_text(path: Path, drive_service=None) -> str:
    """Read a transcript/notes file, then strip inline base64 image blobs.

    Thin wrapper over `_read_text_raw()` (which owns the EDEADLK fallback
    chain) so that every read path — local, /bin/cat, and the Drive API —
    has its data URIs stripped before the text reaches the model. See
    `strip_data_uris()` for why.
    """
    return strip_data_uris(_read_text_raw(path, drive_service=drive_service))


def _read_text_raw(path: Path, drive_service=None) -> str:
    """Read a local file, with layered fallbacks for the Drive × launchd quirk.

    Drive's File Provider returns EDEADLK to launchd-spawned processes for
    freshly-synced files. We've observed this hit both `open()` and `/bin/cat`
    in the same process — so retries on local reads aren't enough on their own,
    and the Drive API is the only reliable escape hatch.

    Defense layers (each only runs if the previous failed with EDEADLK):
      1. `open()` + retry (3 attempts, 0.5s/1.0s backoff) — absorbs short locks.
      2. `/bin/cat` + retry — uses a different syscall path than `open()`.
      3. Drive API `files.get_media` by name — bypasses the FUSE mount entirely.

    Non-EDEADLK errors propagate immediately (no point retrying a real
    permission denied / not found). Fails closed if all layers exhaust.
    """
    open_err: OSError | None = None
    for attempt in range(3):
        try:
            try:
                return path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                return path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            if e.errno != errno.EDEADLK:
                raise
            open_err = e
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))

    cat_stderr = "<no stderr>"
    for attempt in range(3):
        result = subprocess.run(
            ["/bin/cat", str(path)],
            capture_output=True,
            timeout=30,
        )
        if result.returncode == 0:
            return result.stdout.decode("utf-8", errors="replace")
        cat_stderr = result.stderr.decode("utf-8", errors="replace").strip() or "<no stderr>"
        if attempt < 2:
            time.sleep(0.5 * (attempt + 1))

    if drive_service is not None:
        print(
            f"  read_text: local read failed for {path.name} "
            f"(open: {open_err}; cat: {cat_stderr}); trying Drive API",
            file=sys.stderr,
        )
        try:
            return drive_client.fetch_text_file_by_name(path.name, drive_service)
        except Exception as e:
            raise OSError(
                f"all read fallbacks failed for {path}: "
                f"open EDEADLK ×3; cat {cat_stderr!r} ×3; "
                f"Drive API {type(e).__name__}: {e}"
            ) from e

    raise OSError(
        f"local read failed for {path} (no Drive fallback configured): "
        f"open EDEADLK ×3; cat {cat_stderr!r} ×3"
    )


def write_text(path: Path, content: str) -> None:
    """Atomic write: tmp file then rename, so a crash mid-write never leaves
    a partial analysis at the destination path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def list_pending_documents() -> list[Path]:
    """Return processable document files in the docs/ subfolder, sorted by name.

    Only files with supported extensions are returned. Subfolders (including
    _Processed/ and _Unsupported/) are skipped — only the root of docs/ is scanned.
    Returns [] if the docs/ folder doesn't exist yet (not an error — the
    folder is optional and created on first drop).
    """
    docs_root = CONFIG.docs_path
    if not docs_root.exists():
        return []
    files = []
    for entry in docs_root.iterdir():
        if entry.is_dir():
            continue
        if entry.suffix.lower() in _DOCUMENT_EXTENSIONS:
            files.append(entry)
    return sorted(files)


def list_unsupported_documents() -> list[Path]:
    """Return files in docs/ whose extension the pipeline cannot process.

    Hidden files and subfolders are skipped. Returns [] if docs/ doesn't exist.
    """
    docs_root = CONFIG.docs_path
    if not docs_root.exists():
        return []
    files = []
    for entry in docs_root.iterdir():
        if entry.is_dir() or entry.name.startswith("."):
            continue
        ext = entry.suffix.lower()
        if ext not in _DOCUMENT_EXTENSIONS:
            files.append(entry)
    return sorted(files)


def move_to_unsupported(path: Path) -> None:
    """Move a file from docs/ to docs/_Unsupported/, creating the folder if needed."""
    target_dir = CONFIG.docs_unsupported_path
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / path.name
    if target.exists():
        print(f"  WARNING: {path.name} already in _Unsupported/ — skipping move", file=sys.stderr)
        return
    path.rename(target)


def is_image_document(path: Path) -> bool:
    """True for file types that must go through the vision path (no text layer)."""
    return path.suffix.lower() in _IMAGE_EXTENSIONS


def read_image_as_pages(path: Path) -> list[bytes]:
    """Return a single-element list with the raw image bytes for a PNG/JPEG.

    Wraps a standalone image in the same list[bytes] interface as
    read_pdf_as_images() so main.py can use one code path for both.
    """
    data = path.read_bytes()
    if not data:
        raise RuntimeError(f"empty image file: {path.name}")
    return [data]


def read_document(path: Path) -> str:
    """Extract text from a document file in docs/.

    Dispatches by extension:
      .pdf        — pypdf text layer extraction
      .docx       — python-docx paragraph extraction
      .pptx       — python-pptx slide text extraction
      .html/.htm  — tag-stripped plain text
      .md / .txt  — plain read_text() (same EDEADLK-safe path as transcripts)

    Raises ImportError if a required package is missing, RuntimeError if the
    file can't be read or yields no text.
    """
    ext = path.suffix.lower()
    if ext == ".pdf":
        return _read_pdf(path)
    if ext == ".docx":
        return _read_docx(path)
    if ext == ".pptx":
        return _read_pptx(path)
    if ext in (".html", ".htm"):
        return _read_html(path)
    if ext in (".md", ".txt"):
        text = read_text(path)
        # Same empty-stub guard as PDF/DOCX (which raise on no extractable text):
        # an unsynced Drive placeholder reads back as "" and would otherwise be
        # analyzed as a real (empty) document. Fail closed.
        if not text.strip():
            raise RuntimeError(
                f"no content in {path.name} — likely an unsynced Drive placeholder"
            )
        return text
    raise ValueError(f"unsupported document extension: {ext!r}")


def _read_pdf(path: Path) -> str:
    if not _PYPDF_AVAILABLE:
        raise ImportError("pypdf is not installed — run: pip install pypdf>=4.0.0")
    try:
        reader = pypdf.PdfReader(str(path))
    except Exception as e:
        raise RuntimeError(f"could not open PDF {path.name}: {e}") from e
    pages = []
    for page in reader.pages:
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        if text.strip():
            pages.append(text.strip())
    if not pages:
        raise RuntimeError(
            f"no extractable text in {path.name} — may be a scanned/image-only PDF"
        )
    raw = "\n\n".join(pages)
    # pypdf can yield lone surrogates from malformed PDF encodings; strip them
    # so the text can be passed to subprocess (text=True / UTF-8).
    return raw.encode("utf-8", errors="replace").decode("utf-8")


def read_pdf_as_images(path: Path, dpi: int = 150) -> list[bytes]:
    """Rasterize each PDF page to a PNG and return the raw bytes list.

    Used as a fallback when _read_pdf() finds no text layer (scanned /
    image-only PDFs). Requires pymupdf (`pip install pymupdf`).
    150 DPI is sufficient for Claude to read slide text; higher costs more tokens.
    """
    if not _PYMUPDF_AVAILABLE:
        raise ImportError(
            "pymupdf is not installed — run: pip install pymupdf  "
            "(needed for image-only PDFs)"
        )
    try:
        doc = _fitz.open(str(path))
    except Exception as e:
        raise RuntimeError(f"pymupdf could not open {path.name}: {e}") from e
    matrix = _fitz.Matrix(dpi / 72, dpi / 72)
    pages = []
    for page in doc:
        pix = page.get_pixmap(matrix=matrix, alpha=False)
        pages.append(pix.tobytes("png"))
    doc.close()
    if not pages:
        raise RuntimeError(f"PDF has no pages: {path.name}")
    return pages


def _read_docx(path: Path) -> str:
    if not _DOCX_AVAILABLE:
        raise ImportError("python-docx is not installed — run: pip install python-docx>=1.0.0")
    try:
        doc = _docx.Document(str(path))
    except Exception as e:
        raise RuntimeError(f"could not open DOCX {path.name}: {e}") from e
    paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
    if not paragraphs:
        raise RuntimeError(f"no extractable text in {path.name}")
    return "\n\n".join(paragraphs)


def _read_pptx(path: Path) -> str:
    if not _PPTX_AVAILABLE:
        raise ImportError("python-pptx is not installed — run: pip install python-pptx>=1.0.0")
    try:
        prs = _pptx.Presentation(str(path))
    except Exception as e:
        raise RuntimeError(f"could not open PPTX {path.name}: {e}") from e
    slides = []
    for i, slide in enumerate(prs.slides, 1):
        parts = []
        for shape in slide.shapes:
            if not shape.has_text_frame:
                continue
            for para in shape.text_frame.paragraphs:
                text = "".join(run.text for run in para.runs).strip()
                if text:
                    parts.append(text)
        if parts:
            slides.append(f"[Slide {i}]\n" + "\n".join(parts))
    if not slides:
        raise RuntimeError(f"no extractable text in {path.name}")
    return "\n\n".join(slides)


def _read_html(path: Path) -> str:
    raw = path.read_text(encoding="utf-8", errors="replace")
    # Strip tags with a simple regex — good enough for typical HTML docs;
    # avoids a BeautifulSoup dependency for this narrow use case.
    text = re.sub(r"<style[^>]*>.*?</style>", " ", raw, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<script[^>]*>.*?</script>", " ", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"&lt;", "<", text)
    text = re.sub(r"&gt;", ">", text)
    text = re.sub(r"&quot;", '"', text)
    text = re.sub(r"&#?\w+;", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = text.strip()
    if not text:
        raise RuntimeError(f"no extractable text in {path.name}")
    return text


def read_program_reference() -> str:
    """Read the current [PROGRAM REFERENCE].md, or '' if it doesn't exist yet."""
    path = CONFIG.analyzed_path / _PROGRAM_REFERENCE_FILENAME
    return path.read_text(encoding="utf-8") if path.exists() else ""


def write_program_reference(content: str) -> None:
    """Atomically overwrite [PROGRAM REFERENCE].md in Analyzed/."""
    path = CONFIG.analyzed_path / _PROGRAM_REFERENCE_FILENAME
    write_text(path, content)
