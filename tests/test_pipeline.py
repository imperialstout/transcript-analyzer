"""End-to-end characterization of the intake pipeline (`main._main_locked`).

Runs the real notes -> documents -> transcripts passes against a synthetic Workcall
tree in tmp_path with `claude -p` stubbed (see conftest.StubClaude). Everything above
the subprocess boundary is real: router, `claude_cli.analyze`, prompt composition,
redactor, filing, manifest, alerts, signal extraction, brief-state.

These pin today's behaviour so later changes to main.py can be diffed against it.
"""

import re
from pathlib import Path

import pytest

from analyzer import brief_state, claude_cli, file_tags, frontmatter, notes_intake
from analyzer import config as cfg_mod

from conftest import CANNED_ANALYSIS, CANNED_DOCUMENT, CANNED_REFERENCE, CANNED_SHAREABLE

SRC_NAME = "2026-05-04T09-00-00 - Weekly Design Sync.txt"


def with_identity(text: str, key: str) -> str:
    """`text` with the two identity lines the pipeline now appends to frontmatter.

    Plain string insertion before the closing `---` (the first `\\n---\\n`), so the
    expectation is independent of `identity.stamp`.
    """
    lines = f"\nsource_file: {key}\nanalysis_id: {file_tags.analysis_id(key)}\n---\n"
    return text.replace("\n---\n", lines, 1)


ANALYZED_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2} - Weekly Design Sync - 2026-05-04 \[ANALYZED\]\.txt$"
)
SHAREABLE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2} - Weekly Design Sync - 2026-05-04 \[SHAREABLE\]\.txt$"
)


# ---------------------------------------------------------------------------
# Harness sanity: prove nothing can leak to the real machine
# ---------------------------------------------------------------------------

class TestIsolation:
    def test_config_paths_point_into_tmp(self, workcall, tmp_path):
        cfg = cfg_mod.CONFIG
        for p in (
            cfg.call_transcripts_path, cfg.processed_path, cfg.analyzed_path, cfg.notes_path,
            cfg.docs_path, cfg.manifest_path, cfg.prompt_library_path, cfg.context_brief_path,
        ):
            assert tmp_path in Path(p).parents, p
        assert tmp_path in brief_state._STATE_PATH.parents

    def test_config_restored_after_test(self):
        # Runs after other tests use `workcall`; the real defaults must be back
        # (and in particular never the previous test's tmp_path).
        assert "pytest" not in str(cfg_mod.CONFIG.analyzed_path)

    def test_real_cache_dir_untouched_by_full_run(self, workcall, stub_claude, run_pipeline):
        workcall.add_transcript()
        assert run_pipeline() == 0
        # HOME is a throwaway dir for the whole session; nothing may create
        # ~/.cache/transcript-analyzer under it either.
        import os
        assert not (Path(os.environ["HOME"]) / ".cache" / "transcript-analyzer").exists()

    def test_subprocess_is_blocked(self, stub_claude):
        with pytest.raises(AssertionError):
            claude_cli.subprocess.run(["true"])

    def test_unrecognised_llm_call_fails_loudly(self, stub_claude):
        with pytest.raises(AssertionError, match="unrecognized"):
            claude_cli.run_claude_p("something new", model="m", system="s")


# ---------------------------------------------------------------------------
# Transcript pass -- happy path
# ---------------------------------------------------------------------------

class TestTranscriptHappyPath:
    def test_exit_code_and_summary_line(self, workcall, stub_claude, run_pipeline, capsys):
        workcall.add_transcript()
        assert run_pipeline() == 0
        out = capsys.readouterr().out
        assert "Found 1 unanalyzed transcript." in out
        assert "All done. 1 succeeded, 0 failed. Total cost: $0.01." in out

    def test_analyzed_file_written_with_canned_frontmatter(self, workcall, stub_claude, run_pipeline):
        workcall.add_transcript()
        run_pipeline()
        files = workcall.analyzed_files()
        assert len(files) == 1
        assert ANALYZED_RE.match(files[0].name), files[0].name
        text = files[0].read_text(encoding="utf-8")
        assert text == with_identity(CANNED_ANALYSIS, SRC_NAME)
        meta, _ = notes_intake.parse_frontmatter(text)
        assert str(meta["meeting_date"]) == "2026-05-04"
        assert meta["participants"] == ["Alice Example", "Bob Sample"]
        assert meta["workstream"] == "SI RCA"
        assert meta["meeting_type"] == "internal-sync"

    def test_shareable_sibling_written_when_enabled(self, workcall, stub_claude, run_pipeline):
        workcall.add_transcript()
        run_pipeline()
        shareables = workcall.analyzed_files("[SHAREABLE]")
        assert len(shareables) == 1
        assert SHAREABLE_RE.match(shareables[0].name), shareables[0].name
        assert shareables[0].read_text(encoding="utf-8") == with_identity(CANNED_SHAREABLE, SRC_NAME)
        # shares the exact stem of the internal file
        internal = workcall.analyzed_files()[0]
        assert shareables[0].name == internal.name.replace("[ANALYZED]", "[SHAREABLE]")

    def test_redactor_receives_internal_analysis_and_library_instruction(
        self, workcall, stub_claude, run_pipeline
    ):
        workcall.add_transcript()
        run_pipeline()
        (call,) = stub_claude.calls_of("redact")
        assert with_identity(CANNED_ANALYSIS, SRC_NAME) in call.prompt
        assert call.system == "REDACT INSTRUCTION BODY"
        assert call.model == "claude-sonnet-4-6"

    def test_no_shareable_when_disabled(self, workcall, stub_claude, run_pipeline):
        workcall.set_config(shareable_enabled=False)
        workcall.add_transcript()
        assert run_pipeline() == 0
        assert workcall.analyzed_files("[SHAREABLE]") == []
        assert "redact" not in stub_claude.kinds()
        (entry,) = workcall.manifest().values()
        assert entry["shareable_filename"] is None

    def test_manifest_entry_recorded(self, workcall, stub_claude, run_pipeline):
        workcall.add_transcript()
        run_pipeline()
        manifest = workcall.manifest()
        assert list(manifest) == [SRC_NAME]
        entry = manifest[SRC_NAME]
        assert entry["mode"] == "transcript"
        assert entry["output_filename"] == workcall.analyzed_files()[0].name
        assert entry["shareable_filename"] == workcall.analyzed_files("[SHAREABLE]")[0].name
        assert entry["prompt_key"] == "STANDUP"
        assert entry["category"] == "STANDUP"
        assert entry["model"] == "claude-sonnet-4-6"
        assert entry["input_tokens"] == 1000
        assert entry["output_tokens"] == 500
        assert entry["cost_usd"] == pytest.approx(0.0105)
        assert "analyzed_at" in entry and "duration_seconds" in entry

    def test_manifest_lives_at_tmp_path_not_repo(self, workcall, stub_claude, run_pipeline):
        repo_manifest = Path(__file__).resolve().parent.parent / ".processed.json"
        before = repo_manifest.stat().st_mtime_ns if repo_manifest.exists() else None
        workcall.add_transcript()
        run_pipeline()
        assert workcall.manifest_path.exists()
        after = repo_manifest.stat().st_mtime_ns if repo_manifest.exists() else None
        assert before == after

    def test_source_moved_to_processed_by_meeting_month(self, workcall, stub_claude, run_pipeline):
        src = workcall.add_transcript()
        run_pipeline()
        assert not src.exists()
        assert (workcall.processed / "2026-05" / SRC_NAME).exists()

    def test_no_tmp_files_left_behind(self, workcall, stub_claude, run_pipeline):
        workcall.add_transcript()
        run_pipeline()
        assert [p for p in workcall.analyzed.rglob("*.tmp")] == []

    def test_second_run_is_a_noop(self, workcall, stub_claude, run_pipeline, capsys):
        workcall.add_transcript()
        run_pipeline()
        n_calls = len(stub_claude.calls)
        capsys.readouterr()
        assert run_pipeline() == 0
        assert len(stub_claude.calls) == n_calls
        assert "Found 0 unanalyzed transcripts." in capsys.readouterr().out

    def test_manifest_dedup_skips_resurfaced_source(self, workcall, stub_claude, run_pipeline):
        workcall.add_transcript()
        run_pipeline()
        n_calls = len(stub_claude.calls)
        workcall.add_transcript()  # same name re-appears in the inbox (Drive sync lag)
        assert run_pipeline() == 0
        assert len(stub_claude.calls) == n_calls
        assert len(workcall.analyzed_files()) == 1

    def test_fuzzy_backstop_skips_when_manifest_missing(self, workcall, stub_claude, run_pipeline):
        workcall.add_transcript()
        run_pipeline()
        workcall.manifest_path.unlink()
        workcall.add_transcript()
        n_calls = len(stub_claude.calls)
        run_pipeline()
        assert len(stub_claude.calls) == n_calls  # fuzzy-matched against Analyzed/

    def test_force_bypasses_fuzzy_backstop(self, workcall, stub_claude, run_pipeline):
        workcall.add_transcript()
        run_pipeline()
        workcall.manifest_path.unlink()
        workcall.add_transcript()
        assert run_pipeline(force=True) == 0
        assert len(workcall.manifest()) == 1

    def test_inbox_subfolders_and_output_artifacts_are_ignored(self, workcall, stub_claude, run_pipeline):
        (workcall.inbox / "_Processed").mkdir()
        (workcall.inbox / "_Processed" / "old.txt").write_text("x" * 200)
        workcall.add_transcript(name="Leftover [ANALYZED].txt", body="y" * 200)
        workcall.add_transcript(name="Leftover [SHAREABLE].txt", body="y" * 200)
        run_pipeline()
        assert stub_claude.calls == []

    def test_md_transcripts_are_picked_up_and_output_is_txt(self, workcall, stub_claude, run_pipeline):
        workcall.add_transcript(name="2026-05-05T09-00-00 - Standup Notes.md")
        assert run_pipeline() == 0
        (out,) = workcall.analyzed_files()
        assert out.suffix == ".txt"
        assert "Standup Notes - 2026-05-05 [ANALYZED]" in out.name

    def test_multiple_transcripts_all_processed_in_name_order(self, workcall, stub_claude, run_pipeline):
        workcall.add_transcript(name="2026-05-04T09-00-00 - Alpha Sync.txt")
        workcall.add_transcript(name="2026-05-04T10-00-00 - Beta Sync.txt")
        assert run_pipeline() == 0
        assert len(workcall.manifest()) == 2
        analyze_prompts = [c.prompt for c in stub_claude.calls_of("analyze")]
        assert len(analyze_prompts) == 2

    def test_base64_images_stripped_before_reaching_model(self, workcall, stub_claude, run_pipeline):
        body = (
            "Alice: see the diagram below and the plan.\n"
            "![x](data:image/png;base64," + "A" * 500 + ")\n"
            "Bob: noted, will follow up on the estimate.\n"
        )
        workcall.add_transcript(body=body)
        run_pipeline()
        (call,) = stub_claude.calls_of("analyze")
        assert "base64" not in call.prompt
        assert "[embedded image removed]" in call.prompt


# ---------------------------------------------------------------------------
# Routing + prompt composition
# ---------------------------------------------------------------------------

class TestRouting:
    def test_call_sequence_for_one_transcript(self, workcall, stub_claude, run_pipeline):
        workcall.add_transcript()
        run_pipeline()
        assert stub_claude.kinds() == ["classify", "analyze", "redact", "signals"]

    def test_classifier_uses_classifier_model_and_transcript_snippet(self, workcall, stub_claude, run_pipeline):
        workcall.add_transcript()
        run_pipeline()
        (call,) = stub_claude.calls_of("classify")
        assert call.model == cfg_mod.CONFIG.classifier_model
        assert "cutover plan" in call.prompt

    def test_exec_category_selects_exec_prompt_and_model(self, workcall, stub_claude, run_pipeline):
        stub_claude.classification = "EXEC"
        workcall.add_transcript()
        run_pipeline()
        (call,) = stub_claude.calls_of("analyze")
        assert call.model == "claude-opus-4-7"
        assert "EXEC PROMPT BODY" in call.system
        entry = workcall.manifest()[SRC_NAME]
        assert (entry["prompt_key"], entry["category"], entry["model"]) == ("EXEC", "EXEC", "claude-opus-4-7")

    def test_system_prefix_composition(self, workcall, stub_claude, run_pipeline):
        workcall.add_transcript()
        run_pipeline()
        (call,) = stub_claude.calls_of("analyze")
        assert "SYNTHETIC CONTEXT BRIEF" in call.system
        assert "STANDUP PROMPT BODY" in call.system
        assert "=== OUTPUT FORMAT ===" in call.system      # frontmatter contract
        assert call.prompt.startswith("Transcript:\n\n")
        assert "cutover plan" in call.prompt

    def test_unrecognised_classification_falls_back_to_standup(self, workcall, stub_claude, run_pipeline):
        stub_claude.classification = "BANANA"
        workcall.add_transcript()
        run_pipeline()
        assert workcall.manifest()[SRC_NAME]["prompt_key"] == "STANDUP"

    def test_classifier_failure_falls_back_and_does_not_fail_transcript(
        self, workcall, stub_claude, run_pipeline
    ):
        stub_claude.fail["classify"] = claude_cli.ClaudeCliError("boom")
        workcall.add_transcript()
        assert run_pipeline() == 0
        assert workcall.manifest()[SRC_NAME]["prompt_key"] == "STANDUP"

    def test_category_missing_from_library_falls_back(self, workcall, stub_claude, run_pipeline):
        (workcall.root / "PromptLibrary.md").write_text(
            "### STANDUP.\n```\nSTANDUP PROMPT BODY\n```\n", encoding="utf-8"
        )
        stub_claude.classification = "EXEC"
        workcall.add_transcript()
        assert run_pipeline() == 0
        assert workcall.manifest()[SRC_NAME]["prompt_key"] == "STANDUP"

    def test_model_override_wins(self, workcall, stub_claude, run_pipeline):
        workcall.set_config(model_override="claude-test-override")
        workcall.add_transcript()
        run_pipeline()
        (call,) = stub_claude.calls_of("analyze")
        assert call.model == "claude-test-override"
        assert workcall.manifest()[SRC_NAME]["model"] == "claude-test-override"


# ---------------------------------------------------------------------------
# Fail-closed semantics
# ---------------------------------------------------------------------------

class TestFailClosed:
    def _assert_untouched(self, workcall, src):
        assert src.exists(), "source must stay in the inbox"
        assert workcall.manifest() == {}, "no manifest entry on failure"
        assert workcall.analyzed_files() == []
        assert workcall.analyzed_files("[SHAREABLE]") == []
        assert not workcall.processed.exists()

    def test_analysis_error_leaves_source_and_no_manifest(
        self, workcall, stub_claude, run_pipeline, capsys
    ):
        stub_claude.fail["analyze"] = claude_cli.ClaudeCliError("claude -p exited 1: rate limited")
        src = workcall.add_transcript()
        assert run_pipeline() == 2
        self._assert_untouched(workcall, src)
        captured = capsys.readouterr()
        assert "FAILED: ClaudeCliError" in captured.err
        assert "All done. 0 succeeded, 1 failed." in captured.out
        assert "redact" not in stub_claude.kinds()

    def test_empty_model_result_fails_closed(self, workcall, stub_claude, run_pipeline):
        stub_claude.texts["analyze"] = "   "
        src = workcall.add_transcript()
        assert run_pipeline() == 2
        self._assert_untouched(workcall, src)

    def test_retry_after_failure_succeeds(self, workcall, stub_claude, run_pipeline):
        stub_claude.fail["analyze"] = claude_cli.ClaudeCliError("transient")
        src = workcall.add_transcript()
        assert run_pipeline() == 2
        del stub_claude.fail["analyze"]
        assert run_pipeline() == 0
        assert not src.exists()
        assert list(workcall.manifest()) == [SRC_NAME]

    def test_tiny_transcript_fails_closed_without_any_llm_call(
        self, workcall, stub_claude, run_pipeline, capsys
    ):
        src = workcall.add_transcript(body="too short")
        assert run_pipeline() == 2
        self._assert_untouched(workcall, src)
        assert stub_claude.calls == []
        assert "< 50 floor" in capsys.readouterr().err

    def test_empty_transcript_fails_closed(self, workcall, stub_claude, run_pipeline):
        src = workcall.add_transcript(body="")
        assert run_pipeline() == 2
        self._assert_untouched(workcall, src)

    def test_one_failure_does_not_block_the_next_file(self, workcall, stub_claude, run_pipeline):
        bad = workcall.add_transcript(name="2026-05-04T09-00-00 - Alpha Sync.txt", body="tiny")
        good = workcall.add_transcript(name="2026-05-04T10-00-00 - Beta Sync.txt")
        assert run_pipeline() == 2
        assert bad.exists() and not good.exists()
        assert list(workcall.manifest()) == [good.name]

    def test_redaction_failure_is_best_effort(self, workcall, stub_claude, run_pipeline, capsys):
        stub_claude.fail["redact"] = claude_cli.ClaudeCliError("redaction down")
        src = workcall.add_transcript()
        assert run_pipeline() == 0
        assert len(workcall.analyzed_files()) == 1
        assert workcall.analyzed_files("[SHAREABLE]") == []
        assert not src.exists()
        assert workcall.manifest()[SRC_NAME]["shareable_filename"] is None
        assert "shareable pass failed" in capsys.readouterr().err

    def test_empty_redaction_result_drops_only_shareable(self, workcall, stub_claude, run_pipeline):
        stub_claude.texts["redact"] = "  "
        workcall.add_transcript()
        assert run_pipeline() == 0
        assert workcall.analyzed_files("[SHAREABLE]") == []
        assert workcall.manifest()[SRC_NAME]["shareable_filename"] is None

    def test_signal_extraction_failure_is_non_fatal(self, workcall, stub_claude, run_pipeline):
        stub_claude.fail["signals"] = claude_cli.ClaudeCliError("signals down")
        src = workcall.add_transcript()
        assert run_pipeline() == 0
        assert not src.exists()
        assert SRC_NAME in workcall.manifest()


# ---------------------------------------------------------------------------
# Startup validation
# ---------------------------------------------------------------------------

class TestStartup:
    def test_missing_prompt_library_is_exit_1(self, workcall, stub_claude, run_pipeline, capsys):
        (workcall.root / "PromptLibrary.md").unlink()
        src = workcall.add_transcript()
        assert run_pipeline() == 1
        assert "prompt library not found" in capsys.readouterr().err
        assert src.exists() and stub_claude.calls == []

    def test_missing_context_brief_is_exit_1(self, workcall, stub_claude, run_pipeline, capsys):
        (workcall.root / "Program_Context_Brief.md").unlink()
        assert run_pipeline() == 1
        assert "context brief not found" in capsys.readouterr().err

    def test_library_without_any_usable_prompt_is_exit_1(self, workcall, stub_claude, run_pipeline, capsys):
        (workcall.root / "PromptLibrary.md").write_text(
            "### EXEC.\n```\nEXEC PROMPT BODY\n```\n", encoding="utf-8"
        )
        assert run_pipeline() == 1
        assert "no usable prompt" in capsys.readouterr().err

    def test_missing_claude_binary_is_exit_1(self, workcall, stub_claude, run_pipeline, capsys):
        workcall.set_config(claude_bin="/nonexistent/claude-binary")
        assert run_pipeline() == 1
        assert "claude CLI not found" in capsys.readouterr().err

    def test_unknown_backend_is_exit_1(self, workcall, stub_claude, run_pipeline, capsys):
        workcall.set_config(backend="carrier-pigeon")
        assert run_pipeline() == 1
        assert "unknown BACKEND" in capsys.readouterr().err

    def test_api_backend_requires_key(self, workcall, stub_claude, run_pipeline, capsys):
        workcall.set_config(backend="api", anthropic_api_key="")
        assert run_pipeline() == 1
        assert "ANTHROPIC_API_KEY not set" in capsys.readouterr().err

    def test_missing_inbox_is_exit_1(self, workcall, stub_claude, run_pipeline, capsys):
        import shutil
        shutil.rmtree(workcall.inbox)
        assert run_pipeline() == 1
        assert "Call Transcripts path does not exist" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Side effects: alerts + signal extraction land in (tmp) brief-state
# ---------------------------------------------------------------------------

class TestBriefStateSideEffects:
    def test_urgent_alert_and_signal_candidates_written_to_tmp_state(
        self, workcall, stub_claude, run_pipeline
    ):
        workcall.add_transcript()
        run_pipeline()
        assert workcall.state_path.exists()
        items = workcall.brief_items()
        by_text = {i["text"]: i for i in items}

        urgent = by_text["Brad to confirm the cutover plan ASAP"]
        assert urgent["urgency"] == "high"
        assert urgent["type"] == "act" and urgent["status"] == "pending"
        assert urgent["source_analyzed"]        # candidate (inbox) item

        signal = by_text["Send the revised estimate to the finance partner"]
        assert signal["type"] == "act"
        assert signal["deadline"] == "2026-05-20"
        assert signal["program"] == "SI-RCA"      # classify_program on the SI RCA workstream
        assert signal["source_analyzed"] == workcall.analyzed_files()[0].name

    def test_admin_program_files_skip_signal_extraction(self, workcall, stub_claude, run_pipeline):
        stub_claude.texts["analyze"] = CANNED_ANALYSIS.replace("workstream: SI RCA", "workstream: internal")
        workcall.add_transcript()
        run_pipeline()
        assert "signals" not in stub_claude.kinds()

    def test_noop_rerun_leaves_brief_state_unchanged(self, workcall, stub_claude, run_pipeline):
        workcall.add_transcript()
        run_pipeline()
        first = workcall.brief_items()
        assert len(first) == 2
        run_pipeline()
        assert workcall.brief_items() == first


# ---------------------------------------------------------------------------
# Document pass
# ---------------------------------------------------------------------------

class TestDocumentPass:
    def test_document_analyzed_filed_and_reference_updated(self, workcall, stub_claude, run_pipeline, capsys):
        doc = workcall.add_doc()
        assert run_pipeline() == 0

        (out,) = workcall.analyzed_files()
        assert re.match(r".* - Roadmap Overview - 2026-05-06 \[ANALYZED\]\.md$", out.name), out.name
        assert out.read_text(encoding="utf-8") == with_identity(CANNED_DOCUMENT, doc.name)

        assert stub_claude.kinds() == ["document", "reference", "redact"]
        (ref_call,) = stub_claude.calls_of("reference")
        assert "The synthetic program ships in three waves." in ref_call.prompt
        reference = workcall.analyzed / "[PROGRAM REFERENCE].md"
        assert reference.read_text(encoding="utf-8") == CANNED_REFERENCE

        entry = workcall.manifest()[doc.name]
        assert entry["prompt_key"] == "DOCUMENT" and entry["category"] == "DOCUMENT"
        assert entry["model"] == "claude-opus-4-7"
        assert not doc.exists()
        assert (workcall.docs_processed / "2026-05" / doc.name).exists()
        assert "All done. 1 succeeded, 0 failed." in capsys.readouterr().out

    def test_document_uses_built_in_prompt_when_library_has_no_document_key(
        self, workcall, stub_claude, run_pipeline
    ):
        workcall.add_doc()
        run_pipeline()
        (call,) = stub_claude.calls_of("document")
        assert "## Reference Updates" in call.system   # built-in default document prompt

    def test_document_failure_fails_closed(self, workcall, stub_claude, run_pipeline):
        stub_claude.fail["document"] = claude_cli.ClaudeCliError("boom")
        doc = workcall.add_doc()
        assert run_pipeline() == 2
        assert doc.exists()
        assert workcall.manifest() == {}
        assert workcall.analyzed_files() == []

    def test_reference_update_failure_is_best_effort(self, workcall, stub_claude, run_pipeline):
        stub_claude.fail["reference"] = claude_cli.ClaudeCliError("boom")
        doc = workcall.add_doc()
        assert run_pipeline() == 0
        assert not doc.exists()
        assert doc.name in workcall.manifest()
        assert not (workcall.analyzed / "[PROGRAM REFERENCE].md").exists()

    def test_none_reference_updates_skip_the_reference_call(self, workcall, stub_claude, run_pipeline):
        stub_claude.texts["document"] = CANNED_DOCUMENT.replace(
            "- The synthetic program ships in three waves.", "None."
        )
        workcall.add_doc()
        assert run_pipeline() == 0
        assert "reference" not in stub_claude.kinds()

    def test_unsupported_document_types_are_moved_aside(self, workcall, stub_claude, run_pipeline):
        (workcall.docs / "budget.xlsx").write_bytes(b"not really a spreadsheet")
        run_pipeline()
        assert not (workcall.docs / "budget.xlsx").exists()
        assert (workcall.docs_unsupported / "budget.xlsx").exists()
        assert stub_claude.calls == []

    def test_empty_document_fails_closed(self, workcall, stub_claude, run_pipeline):
        doc = workcall.add_doc(body="   \n")
        assert run_pipeline() == 2
        assert doc.exists() and workcall.manifest() == {}


# ---------------------------------------------------------------------------
# Notes intake (no LLM)
# ---------------------------------------------------------------------------

NOTE_TXT = """\
---
meeting_date: 2026-05-07
workstream: SI RCA
meeting_type: internal-sync
---

Gemini summary body for a synthetic meeting.
"""


class TestNotesIntake:
    def test_txt_note_is_filed_without_any_llm_call(self, workcall, stub_claude, run_pipeline):
        note = workcall.notes / "Design Notes.txt"
        note.write_text(NOTE_TXT, encoding="utf-8")
        assert run_pipeline() == 0
        assert stub_claude.calls == []
        (out,) = workcall.analyzed_files()
        assert out.name.endswith("Design Notes - 2026-05-07 [ANALYZED].txt")
        assert out.read_text(encoding="utf-8") == with_identity(NOTE_TXT, "Design Notes.txt")
        assert not note.exists()
        assert (workcall.notes_processed / "2026-05" / "Design Notes.txt").exists()
        entry = workcall.manifest()["Design Notes.txt"]
        assert entry["mode"] == "notes"
        assert entry["output_filename"] == out.name

    def test_note_with_missing_frontmatter_fields_stays_in_place(
        self, workcall, stub_claude, run_pipeline, capsys
    ):
        note = workcall.notes / "Bad Notes.txt"
        note.write_text("---\nmeeting_date: 2026-05-07\n---\nbody\n", encoding="utf-8")
        assert run_pipeline() == 2
        assert note.exists()
        assert workcall.manifest() == {}
        assert "missing required field(s)" in capsys.readouterr().err

    def test_note_without_frontmatter_stays_in_place(self, workcall, stub_claude, run_pipeline):
        note = workcall.notes / "Plain.txt"
        note.write_text("just text", encoding="utf-8")
        assert run_pipeline() == 2
        assert note.exists() and workcall.manifest() == {}


# ---------------------------------------------------------------------------
# Identity stamping (source_file / analysis_id / filename-date reconcile)
# ---------------------------------------------------------------------------

class TestIdentityStamping:
    DRIFT_NAME = "2026-05-11T09-00-00 - Example 1on1 - 2026-05-11.txt"  # canned model date: 05-04

    def test_transcript_outputs_carry_identity_and_corrected_date(
        self, workcall, stub_claude, run_pipeline, capsys
    ):
        src = workcall.add_transcript(name=self.DRIFT_NAME)
        assert run_pipeline() == 0
        for tag in ("[ANALYZED]", "[SHAREABLE]"):
            (out,) = workcall.analyzed_files(tag)
            meta, _ = frontmatter.parse(out.read_text(encoding="utf-8"))
            assert str(meta["meeting_date"]) == "2026-05-11", tag
            assert str(meta["meeting_date_model"]) == "2026-05-04", tag
            assert meta["source_file"] == src.name, tag
            assert meta["analysis_id"] == file_tags.analysis_id(src.name), tag
        assert "WARNING" in capsys.readouterr().err

    def test_downstream_steps_see_the_stamped_text(self, workcall, stub_claude, run_pipeline):
        src = workcall.add_transcript(name=self.DRIFT_NAME)
        run_pipeline()
        (call,) = stub_claude.calls_of("redact")
        assert f"source_file: {src.name}" in call.prompt
        assert "meeting_date: 2026-05-11" in call.prompt

    def test_redactor_dropping_frontmatter_still_writes_shareable_with_warning(
        self, workcall, stub_claude, run_pipeline, capsys
    ):
        stub_claude.texts["redact"] = "## Summary\nRedacted body with no frontmatter at all.\n"
        workcall.add_transcript()
        assert run_pipeline() == 0
        (out,) = workcall.analyzed_files("[SHAREABLE]")
        assert out.read_text(encoding="utf-8") == stub_claude.texts["redact"]
        assert "no frontmatter" in capsys.readouterr().err

    def test_redactor_garbling_identity_is_restored(self, workcall, stub_claude, run_pipeline):
        src = workcall.add_transcript(name=self.DRIFT_NAME)
        run_pipeline()
        (out,) = workcall.analyzed_files("[SHAREABLE]")
        meta, _ = frontmatter.parse(out.read_text(encoding="utf-8"))
        # CANNED_SHAREABLE has no identity fields and the model's 05-04 date.
        assert meta["source_file"] == src.name
        assert str(meta["meeting_date"]) == "2026-05-11"

    def test_transcript_without_frontmatter_is_written_unstamped_with_warning(
        self, workcall, stub_claude, run_pipeline, capsys
    ):
        stub_claude.texts["analyze"] = "## Summary\nThe model forgot the frontmatter entirely.\n"
        workcall.add_transcript()
        assert run_pipeline() == 0
        (out,) = workcall.analyzed_files()
        assert out.read_text(encoding="utf-8") == stub_claude.texts["analyze"]
        assert "no frontmatter" in capsys.readouterr().err

    def test_document_analysis_is_stamped_without_date_override(self, workcall, stub_claude, run_pipeline):
        doc = workcall.add_doc(name="Roadmap Overview 2026-05-09.md")  # canned doc date: 05-06
        assert run_pipeline() == 0
        (out,) = workcall.analyzed_files()
        meta, _ = frontmatter.parse(out.read_text(encoding="utf-8"))
        assert meta["source_file"] == doc.name
        assert meta["analysis_id"] == file_tags.analysis_id(doc.name)
        assert str(meta["meeting_date"]) == "2026-05-06"  # docs keep the model date
        assert "meeting_date_model" not in meta
        (shareable,) = workcall.analyzed_files("[SHAREABLE]")
        smeta, _ = frontmatter.parse(shareable.read_text(encoding="utf-8"))
        assert smeta["source_file"] == doc.name
        assert str(smeta["meeting_date"]) == "2026-05-04"  # fixture's own date, untouched
        assert "meeting_date_model" not in smeta

    def test_reference_update_still_reads_the_reference_section(
        self, workcall, stub_claude, run_pipeline
    ):
        workcall.add_doc()
        run_pipeline()
        (ref_call,) = stub_claude.calls_of("reference")
        assert "The synthetic program ships in three waves." in ref_call.prompt

    def test_note_is_stamped_and_header_date_unchanged(self, workcall, stub_claude, run_pipeline):
        (workcall.notes / "Design Notes 2026-05-20.txt").write_text(NOTE_TXT, encoding="utf-8")
        assert run_pipeline() == 0
        (out,) = workcall.analyzed_files()
        meta, _ = frontmatter.parse(out.read_text(encoding="utf-8"))
        assert str(meta["meeting_date"]) == "2026-05-07"      # user's date, NOT the filename's
        assert "meeting_date_model" not in meta
        assert meta["source_file"] == "Design Notes 2026-05-20.txt"
        assert meta["analysis_id"] == file_tags.analysis_id("Design Notes 2026-05-20.txt")

    def test_gemini_note_is_stamped(self, workcall, stub_claude, run_pipeline, monkeypatch):
        body = "Jun 01, 2026\nExample Sync\n\nWorkstream: SI RCA\nMeeting Type: internal-sync\nSummary text.\n"
        src = workcall.notes / "Example Sync.md"
        src.write_text(body, encoding="utf-8")
        entry = notes_intake._file_summary_body(src, body)
        assert entry is not None
        (out,) = workcall.analyzed_files()
        meta, _ = frontmatter.parse(out.read_text(encoding="utf-8"))
        assert str(meta["meeting_date"]) == "2026-06-01"
        assert meta["source_file"] == "Example Sync.md"
        assert meta["analysis_id"] == file_tags.analysis_id("Example Sync.md")


# ---------------------------------------------------------------------------
# Mixed run
# ---------------------------------------------------------------------------

def test_notes_docs_and_transcripts_in_one_run(workcall, stub_claude, run_pipeline, capsys):
    (workcall.notes / "Design Notes.txt").write_text(NOTE_TXT, encoding="utf-8")
    workcall.add_doc()
    workcall.add_transcript()
    assert run_pipeline() == 0
    out = capsys.readouterr().out
    assert "All done. 3 succeeded, 0 failed." in out
    assert "(transcripts: 1/1; notes: 1/1; docs: 1/1)" in out
    assert len(workcall.manifest()) == 3
