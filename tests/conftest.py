"""Shared test harness: hermetic HOME/CONFIG isolation + a stubbed `claude -p` backend.

Isolation strategy (nothing here may touch the real machine):

1. At import time of this module -- BEFORE any `analyzer` import -- HOME is pointed
   at a throwaway directory and the env vars that shape `analyzer.config` are
   scrubbed. `config.py` loads `~/.config/transcript-analyzer/.env` and several
   modules compute `Path("~/.cache/...").expanduser()` at import, so this must
   happen first. It makes every module-level `~` path resolve under the temp HOME.
2. The `workcall` fixture then builds a per-test Workcall layout under `tmp_path`,
   swaps the (frozen) `CONFIG` fields over to it, re-points the module-level state
   paths (brief-state, overrides, ui log/env/prog-order) at `tmp_path`, and
   restores everything afterwards.
3. The `stub_claude` fixture replaces `claude_cli.run_claude_p` -- the single choke
   point the analysis, router, redactor, signal-extraction and reference-update
   code all call -- with a canned dispatcher. Any call it can't classify raises,
   so a new LLM call site added by a later phase fails loudly instead of shelling out.
"""

import atexit
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import pytest

# --- 1. hermetic environment (must run before importing `analyzer`) ----------
_SESSION_HOME = Path(tempfile.mkdtemp(prefix="ta-test-home-"))
atexit.register(shutil.rmtree, _SESSION_HOME, True)
os.environ["HOME"] = str(_SESSION_HOME)

for _name in list(os.environ):
    if _name.startswith("MODEL_") or _name in {
        "DRIVE_BASE", "CALL_TRANSCRIPTS_PATH", "PROCESSED_PATH", "ANALYZED_PATH",
        "NOTES_PATH", "NOTES_PROCESSED_PATH", "DOCS_PATH", "DOCS_PROCESSED_PATH",
        "DOCS_UNSUPPORTED_PATH", "PROMPT_LIBRARY_PATH", "CONTEXT_BRIEF_PATH",
        "ROLODEX_PATH", "VOCABULARY_PATH", "FILE_TAGS_PATH", "MANIFEST_PATH", "ANTHROPIC_API_KEY",
        "STATE_DIR", "BACKUP_DIR", "BACKUP_MACHINE_ID", "SHARED_FOLDER_URL", "PLAUD_ENABLED", "PERSONAL_CALENDARS", "SELF_NAME", "CLAUDE_EXTRA_ARGS", "CLAUDE_BIN",
    }:
        del os.environ[_name]
os.environ["BACKEND"] = "claude-cli"
os.environ["ROUTING_PROFILE"] = "work"
os.environ["SHAREABLE_PASS"] = "true"

from analyzer import brief_state  # noqa: E402
from analyzer import calendar_health  # noqa: E402
from analyzer import claude_cli  # noqa: E402
from analyzer import config as cfg_mod  # noqa: E402
from analyzer import drive_client  # noqa: E402
from analyzer import main as main_mod  # noqa: E402
from analyzer import program_pulse  # noqa: E402
from analyzer import router  # noqa: E402
from analyzer import signal_extract  # noqa: E402
from analyzer import speaker_memory, speaker_queue  # noqa: E402
from analyzer import ui  # noqa: E402

# --- canned model output -----------------------------------------------------

CANNED_ANALYSIS = """\
---
meeting_date: 2026-05-04
participants: [Alice Example, Bob Sample]
workstream: SI RCA
meeting_type: internal-sync
tags: [governance]
decisions_count: 1
risks_surfaced: 0
---

## Summary
Synthetic weekly design sync used only by the test suite.

## Needs your attention
- Brad to confirm the cutover plan ASAP

## Private read -- internal only
Synthetic politics note that the shareable pass must drop.
"""

CANNED_SHAREABLE = """\
---
meeting_date: 2026-05-04
participants: [Alice Example, Bob Sample]
workstream: SI RCA
meeting_type: internal-sync
---

## Summary
Synthetic weekly design sync used only by the test suite.
"""

CANNED_SIGNALS = "act|Brad|Send the revised estimate to the finance partner|2026-05-20"

CANNED_DOCUMENT = """\
---
meeting_date: 2026-05-06
participants: []
workstream: cross-stream
meeting_type: other
---

## Document Summary
Synthetic roadmap document.

## Reference Updates
- The synthetic program ships in three waves.

## Private read -- internal only
Synthetic note.
"""

CANNED_REFERENCE = "# Program Reference\n\n- The synthetic program ships in three waves.\n"

CANNED_USAGE = {
    "input_tokens": 1000,
    "output_tokens": 500,
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 0,
}

PROMPT_LIBRARY = """\
# Synthetic prompt library

### DAILY.
```
DAILY PROMPT BODY
```

### STANDUP.
```
STANDUP PROMPT BODY
```

### SOLUTION.
```
SOLUTION PROMPT BODY
```

### EXEC.
```
EXEC PROMPT BODY
```

### REDACT.
```
REDACT INSTRUCTION BODY
```
"""

CONTEXT_BRIEF = "SYNTHETIC CONTEXT BRIEF -- program background lives here."


@dataclass
class Call:
    kind: str
    model: str
    prompt: str
    system: str | None


class StubClaude:
    """Canned replacement for `claude_cli.run_claude_p`.

    Dispatches on the call shape (system prompt / prompt prefix) so the real
    `analyze()`, `router.classify()`, `redactor.redact()`, signal extraction and
    program-reference code all still run -- only the subprocess is faked.

    Set `fail[kind] = Exception(...)` to make a call kind raise.
    Kinds: classify, personal_check, analyze, document, redact, reference, signals.
    """

    def __init__(self):
        self.calls: list[Call] = []
        self.classification = "STANDUP"
        self.personal_reply = "WORK"
        self.texts = {
            "analyze": CANNED_ANALYSIS,
            "document": CANNED_DOCUMENT,
            "redact": CANNED_SHAREABLE,
            "reference": CANNED_REFERENCE,
            "signals": CANNED_SIGNALS,
        }
        self.usage = dict(CANNED_USAGE)
        self.fail: dict[str, Exception] = {}

    def kinds(self) -> list[str]:
        return [c.kind for c in self.calls]

    def calls_of(self, kind: str) -> list[Call]:
        return [c for c in self.calls if c.kind == kind]

    def _kind(self, prompt: str, system: str | None) -> str:
        if system is not None and system == router._ACTIVE.system:
            return "classify"
        if system is not None and system == router._PERSONAL_SYSTEM:
            return "personal_check"
        if system is not None and system == main_mod._REFERENCE_UPDATE_SYSTEM:
            return "reference"
        if system is not None and system == signal_extract._EXTRACT_SYSTEM:
            return "signals"
        if prompt.startswith("Internal analysis to convert"):
            return "redact"
        if prompt.startswith("Document to analyze"):
            return "document"
        if prompt.startswith("Transcript:"):
            return "analyze"
        raise AssertionError(f"StubClaude: unrecognized claude -p call: {prompt[:80]!r}")

    def run_claude_p(self, prompt, *, model, system=None, timeout=None):
        kind = self._kind(prompt, system)
        self.calls.append(Call(kind, model, prompt, system))
        if kind in self.fail:
            raise self.fail[kind]
        if kind == "classify":
            text = self.classification
        elif kind == "personal_check":
            text = self.personal_reply
        else:
            text = self.texts[kind]
        return {"result": text, "usage": dict(self.usage)}


@pytest.fixture
def stub_claude(monkeypatch):
    stub = StubClaude()
    monkeypatch.setattr(claude_cli, "run_claude_p", stub.run_claude_p)

    def _no_images(*a, **k):
        raise AssertionError("run_claude_p_images called under test")

    def _no_subprocess(*a, **k):
        raise AssertionError("subprocess.run called under test")

    monkeypatch.setattr(claude_cli, "run_claude_p_images", _no_images)
    # Defense in depth: even if a new code path bypasses run_claude_p, it cannot
    # shell out to the real CLI. Restored automatically at teardown.
    monkeypatch.setattr(claude_cli.subprocess, "run", _no_subprocess)
    return stub


# --- 2. per-test Workcall layout + CONFIG redirection ------------------------

@dataclass
class Workcall:
    root: Path
    home: Path
    inbox: Path          # "Call Transcripts"
    processed: Path
    analyzed: Path
    notes: Path
    notes_processed: Path
    docs: Path
    docs_processed: Path
    docs_unsupported: Path
    manifest_path: Path
    state_path: Path     # brief-state.json
    config: object = field(default=None)

    def set_config(self, **kw):
        for k, v in kw.items():
            object.__setattr__(self.config, k, v)

    def add_transcript(
        self,
        name="2026-05-04T09-00-00 - Weekly Design Sync.txt",
        body=None,
    ) -> Path:
        body = body if body is not None else (
            "Alice: let's walk through the cutover plan.\n"
            "Bob: we still need the revised estimate from finance.\n"
            "Alice: agreed, Brad should confirm the plan this week.\n"
        )
        p = self.inbox / name
        p.write_text(body, encoding="utf-8")
        return p

    def add_doc(self, name="Roadmap Overview 2026-05-06.md", body=None) -> Path:
        body = body if body is not None else "# Roadmap\n\nWave one ships in May. Wave two in July.\n"
        p = self.docs / name
        p.write_text(body, encoding="utf-8")
        return p

    def manifest(self) -> dict:
        import json
        if not self.manifest_path.exists():
            return {}
        return json.loads(self.manifest_path.read_text(encoding="utf-8"))

    def analyzed_files(self, tag: str = "[ANALYZED]") -> list[Path]:
        return sorted(p for p in self.analyzed.iterdir() if tag in p.name and p.is_file())

    def brief_items(self) -> list[dict]:
        return brief_state._load()


_CONFIG_FIELDS = (
    "call_transcripts_path", "processed_path", "analyzed_path", "notes_path",
    "notes_processed_path", "docs_path", "docs_processed_path", "docs_unsupported_path",
    "prompt_library_path", "context_brief_path", "rolodex_path", "vocabulary_path",
    "file_tags_path", "manifest_path", "backend", "claude_bin", "routing_profile", "shareable_enabled",
    "plaud_enabled", "personal_calendars", "self_name", "speaker_fewshot", "model_override", "models", "default_prompt_key", "anthropic_api_key",
)


@pytest.fixture
def workcall(tmp_path, monkeypatch):
    """A complete synthetic Workcall tree under tmp_path with CONFIG pointed at it."""
    root = tmp_path / "Workcall"
    home = tmp_path / "home"
    inbox = root / "Call Transcripts"
    w = Workcall(
        root=root,
        home=home,
        inbox=inbox,
        processed=inbox / "_Processed",
        analyzed=root / "Analyzed",
        notes=inbox / "notes",
        notes_processed=inbox / "notes" / "_Processed",
        docs=inbox / "docs",
        docs_processed=inbox / "docs" / "_Processed",
        docs_unsupported=inbox / "docs" / "_Unsupported",
        manifest_path=tmp_path / "state" / ".processed.json",
        state_path=tmp_path / "state" / "brief-state.json",
        config=cfg_mod.CONFIG,
    )
    for d in (home, w.inbox, w.analyzed, w.notes, w.docs):
        d.mkdir(parents=True)
    (w.root / "PromptLibrary.md").write_text(PROMPT_LIBRARY, encoding="utf-8")
    (w.root / "Program_Context_Brief.md").write_text(CONTEXT_BRIEF, encoding="utf-8")

    originals = {k: getattr(cfg_mod.CONFIG, k) for k in _CONFIG_FIELDS}
    w.set_config(
        call_transcripts_path=w.inbox,
        processed_path=w.processed,
        analyzed_path=w.analyzed,
        notes_path=w.notes,
        notes_processed_path=w.notes_processed,
        docs_path=w.docs,
        docs_processed_path=w.docs_processed,
        docs_unsupported_path=w.docs_unsupported,
        prompt_library_path=w.root / "PromptLibrary.md",
        context_brief_path=w.root / "Program_Context_Brief.md",
        rolodex_path=w.root / "04_people_rolodex.md",       # absent on purpose
        vocabulary_path=w.root / "05_vocabulary.md",         # absent on purpose
        file_tags_path=w.root / "file-tags.json",             # absent on purpose
        manifest_path=w.manifest_path,
        backend="claude-cli",
        claude_bin=sys.executable,      # any real executable satisfies shutil.which()
        routing_profile="work",
        shareable_enabled=True,
        plaud_enabled=False,
        model_override=None,
        anthropic_api_key="",
        default_prompt_key="A2",
        models={
            "DAILY": "claude-sonnet-4-6", "STANDUP": "claude-sonnet-4-6",
            "SOLUTION": "claude-sonnet-4-6", "EXEC": "claude-opus-4-7",
            "DOCUMENT": "claude-opus-4-7",
        },
    )

    # Per-test HOME so call-time `Path("~/...").expanduser()` (gov repo, calendar)
    # lands in tmp_path, plus the import-time module constants.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(brief_state, "_STATE_PATH", w.state_path)
    monkeypatch.setattr(speaker_memory, "_MEMORY_PATH", tmp_path / "state" / "speaker-memory.json")
    monkeypatch.setattr(speaker_queue, "_QUEUE_PATH", tmp_path / "state" / "speaker-queue.json")
    monkeypatch.setattr(calendar_health, "_HEALTH_PATH", tmp_path / "state" / "calendar-health.json")
    monkeypatch.setattr(program_pulse, "_OVERRIDES_PATH", tmp_path / "state" / "program-overrides.json")
    monkeypatch.setattr(ui, "_PROGRAM_OVERRIDES_PATH", tmp_path / "state" / "program-overrides.json")
    monkeypatch.setattr(ui, "_ENV_PATH", tmp_path / "state" / "ui.env")
    monkeypatch.setattr(ui, "_LOG_PATH", tmp_path / "state" / "analyzer.log")
    monkeypatch.setattr(ui, "_PROG_ORDER_PATH", tmp_path / "state" / "prog_order.json")
    monkeypatch.setattr(drive_client, "TOKEN_PATH", tmp_path / "state" / "google-token.json")
    monkeypatch.setattr(drive_client, "CREDENTIALS_PATH", tmp_path / "state" / "google-credentials.json")

    def _no_drive():
        raise FileNotFoundError("no Drive token under test")

    monkeypatch.setattr(drive_client, "get_drive_service", _no_drive)

    yield w

    for k, v in originals.items():
        object.__setattr__(cfg_mod.CONFIG, k, v)


@pytest.fixture
def run_pipeline(workcall):
    """Run one full `python -m analyzer` pass (notes, docs, transcripts).

    Calls `main._main_locked` rather than `main.main` because `main` takes a
    flock on the fixed path /tmp/transcript-analyzer.lock, which is outside
    tmp_path. Returns the exit code (0 ok, 2 some failed, 1 setup error).
    """
    def _run(force: bool = False) -> int:
        return main_mod._main_locked(cfg_mod.CONFIG, force)
    return _run
