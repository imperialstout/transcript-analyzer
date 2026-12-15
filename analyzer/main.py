import fcntl
import shutil
import sys
import time
from pathlib import Path

from . import alerts
from . import anthropic_client as ac
from . import claude_cli
from . import config as cfg_mod
from . import drive_client
from . import filesystem as fs
from . import filing
from . import frontmatter
from . import identity
from . import manifest
from . import notes_intake
from . import period
from . import plaud_intake
from . import prompts
from . import redactor
from . import router

# Floor for a transcript body to be considered real content. A freshly
# (re)downloaded Drive file can read back as "" or a tiny stub before its body
# syncs; anything under this is treated as a failed read (fail closed) rather
# than fed to the model. Real transcripts are KBs — even a one-line note clears
# this comfortably.
_MIN_TRANSCRIPT_CHARS = 50

_REFERENCE_UPDATE_SYSTEM = """\
You are maintaining a program reference document. You will receive:
  1. The current contents of [PROGRAM REFERENCE].md (may be empty on first run).
  2. A "Reference Updates" section extracted from a newly analyzed document.

Your task: produce an updated [PROGRAM REFERENCE].md that incorporates the new
facts. Rules:
- Preserve existing content unless a new fact supersedes or corrects it.
- Only include durable facts — things that will still be true in 30 days.
- Do NOT include status updates, action items, or meeting-specific observations.
- Write in clean markdown with logical section headings (e.g. ## Team Structure,
  ## Milestones, ## Process & Ways of Working, ## Stakeholders). Add or create
  sections as needed.
- Be concise. One bullet per fact. No padding.
- Output ONLY the updated markdown document — no preamble, no explanation.
"""


def _update_program_reference(reference_updates_section: str) -> None:
    """Rewrite [PROGRAM REFERENCE].md by merging in new durable facts.

    Best-effort: if this fails, only the reference file is stale — the document
    analysis itself is already recorded and the source already moved.
    """
    current = fs.read_program_reference()
    payload = (
        f"=== CURRENT [PROGRAM REFERENCE].md ===\n\n{current}\n\n"
        f"=== REFERENCE UPDATES FROM NEW DOCUMENT ===\n\n{reference_updates_section}"
    )
    data = claude_cli.run_claude_p(
        payload,
        model=cfg_mod.model_for("DOCUMENT"),
        system=_REFERENCE_UPDATE_SYSTEM,
    )
    updated = claude_cli.result_text(data)
    if updated.strip():
        fs.write_program_reference(updated)


def _stamp_identity(
    text: str,
    manifest_key: str,
    label: str,
    *,
    reconcile_date: bool = True,
    personal: bool = False,
) -> str:
    """Stamp identity fields into `text`; on any problem return it unchanged.

    Never raises: the analysis is already paid for, so a stamping failure must
    not fail-close the file.
    """
    try:
        result = identity.stamp(text, manifest_key, reconcile_date=reconcile_date)
    except Exception as e:
        # A YAML error message can quote the title line, so personal items get
        # the exception type only.
        if personal or fs.presumed_personal(manifest_key, text):
            who, detail = fs.personal_label(manifest_key), type(e).__name__
        else:
            who, detail = manifest_key, f"{type(e).__name__}: {e}"
        print(
            f"  WARNING: {label} {who}: identity stamp failed ({detail}); writing unstamped",
            file=sys.stderr,
        )
        return text
    if not result.has_block:
        who = (
            fs.personal_label(manifest_key)
            if personal or fs.presumed_personal(manifest_key, text)
            else manifest_key
        )
        print(
            f"  WARNING: {label} {who}: no frontmatter block found; "
            f"writing unstamped",
            file=sys.stderr,
        )
    return result.text


def _never_personal(scope: str, what: str) -> None:
    """Defense in depth: refuse to produce a derived artifact for a personal item.

    The `if personal` branches already skip these steps; this makes a future
    refactor that reorders them fail loudly instead of leaking.
    """
    if scope == "personal":
        raise RuntimeError(f"refusing {what} for a personal-scope item")


def _quarantine_notice(manifest_key: str, source: str, extra: str = "") -> None:
    print(
        f"PERSONAL scope: quarantined {fs.personal_label(manifest_key)} -> {fs.PERSONAL_DIR} "
        f"(no shareable/alerts/signals{extra}) [scope source: {source}]"
    )


def _failed_line(prefix: str, manifest_key: str, personal: bool, e: Exception) -> None:
    # Exception text routinely embeds the source path or quoted content.
    if personal:
        msg = f"{prefix} FAILED: {fs.personal_label(manifest_key)}: {type(e).__name__} (details withheld)"
    else:
        msg = f"{prefix} FAILED: {type(e).__name__}: {e}"
    print(f"  {msg}", file=sys.stderr)


def _move_fuzzy_personal_source(src: Path) -> None:
    """A re-dropped source whose analysis is already quarantined: file it under
    _Processed/_Personal/ so the raw personal transcript doesn't linger in the
    inbox. Best-effort; the title is never logged."""
    try:
        _, meeting_date = filing.build_output_filename(src.name)
        fs.move_to_processed(src, meeting_date, personal=True)
        print("  (skipping personal item — already analyzed; source moved to _Processed/_Personal)")
    except Exception as e:
        # strerror, not str(e): an OSError's str() embeds the (title-bearing) path.
        reason = getattr(e, "strerror", None) or e
        print(
            f"  WARNING: personal item already analyzed but source move failed "
            f"({type(e).__name__}: {reason}); left in inbox",
            file=sys.stderr,
        )


def _shareable_skipped_notice(prefix: str) -> None:
    # A "default" scope means nothing affirmed it (no model/manual/rules/path
    # label), so we can't be sure it isn't personal; don't produce a shareable.
    print(f"  {prefix} shareable skipped: scope not affirmed (no model/manual/rule scope)")


def _extract_reference_updates(analysis_text: str) -> str:
    """Pull the '## Reference Updates' section out of a document analysis.

    Returns the section body (without the heading), or "" if absent.
    """
    import re
    m = re.search(
        r"^##\s+Reference Updates\s*\n(.*?)(?=^##|\Z)",
        analysis_text,
        re.MULTILINE | re.DOTALL,
    )
    return m.group(1).strip() if m else ""


def _resolve_prompt(prompt_library: dict, prompt_key: str, cfg) -> tuple[str, str]:
    """Return (prompt_body, resolved_key), falling back if `prompt_key` is absent.

    A routed category may not be in PromptLibrary.md yet (Drive edit lags the
    code). Rather than fail the transcript, fall back to the FALLBACK category,
    then the legacy default prompt. Raises only if nothing usable exists (caught
    per-transcript → fails closed)."""
    if prompt_key in prompt_library:
        return prompt_library[prompt_key], prompt_key
    for fb in (router.FALLBACK, cfg.default_prompt_key):
        if fb in prompt_library:
            print(
                f"  [router] prompt {prompt_key!r} not in library; using {fb!r}",
                file=sys.stderr,
            )
            return prompt_library[fb], fb
    raise KeyError(
        f"no prompt body for {prompt_key!r} and no fallback "
        f"({router.FALLBACK!r}/{cfg.default_prompt_key!r}) in library"
    )


def main(force: bool = False) -> int:
    cfg = cfg_mod.CONFIG

    # Prevent concurrent runs (UI-triggered vs launchd) from racing on the
    # same inbox files. flock is non-blocking: a second invocation prints a
    # message and exits 0 so launchd doesn't count it as a failure.
    lock_path = Path("/tmp/transcript-analyzer.lock")
    lock_fh = open(lock_path, "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another run is already in progress — skipping this invocation.")
        lock_fh.close()
        return 0

    try:
        return _main_locked(cfg, force)
    finally:
        lock_fh.close()


def _main_locked(cfg, force: bool) -> int:
    # Credential gate is backend-specific. The claude-cli backend uses the work
    # Claude Code seat (no personal key) — so it must NOT require ANTHROPIC_API_KEY;
    # it requires the `claude` binary instead. This is what makes "zero personal-key
    # usage" structural rather than incidental.
    if cfg.backend == "api":
        if not cfg.anthropic_api_key:
            print("ERROR: ANTHROPIC_API_KEY not set in .env or environment", file=sys.stderr)
            return 1
    elif cfg.backend == "claude-cli":
        if shutil.which(cfg.claude_bin) is None:
            print(
                f"ERROR: claude CLI not found ({cfg.claude_bin!r}). Install the "
                f"Claude Code seat or set CLAUDE_BIN to an absolute path.",
                file=sys.stderr,
            )
            return 1
    else:
        print(
            f"ERROR: unknown BACKEND {cfg.backend!r} (expected 'claude-cli' or 'api')",
            file=sys.stderr,
        )
        return 1

    try:
        prompt_library = prompts.load_prompts()
    except FileNotFoundError as e:
        print(f"ERROR: prompt library not found — {e}", file=sys.stderr)
        return 1

    if cfg.backend == "api":
        # Legacy single-prompt path needs exactly the configured default key.
        if cfg.default_prompt_key not in prompt_library:
            print(
                f"ERROR: prompt key {cfg.default_prompt_key!r} not found in {cfg.prompt_library_path}",
                file=sys.stderr,
            )
            return 1
    else:
        # Routing path: need at least one usable prompt (fallback category or the
        # legacy default) to analyze anything; warn on any missing categories.
        if (
            router.FALLBACK not in prompt_library
            and cfg.default_prompt_key not in prompt_library
        ):
            wanted = "/".join(f"### {c}." for c in router.CATEGORIES)
            print(
                f"ERROR: no usable prompt in {cfg.prompt_library_path} — add the "
                f"routed category prompts ({wanted}) "
                f"or a {cfg.default_prompt_key!r} fallback.",
                file=sys.stderr,
            )
            return 1
        missing = [c for c in router.CATEGORIES if c not in prompt_library]
        if missing:
            print(
                f"WARNING: missing category prompt(s) {', '.join(missing)} in "
                f"{cfg.prompt_library_path}; transcripts routed there fall back.",
                file=sys.stderr,
            )

    try:
        context_brief = prompts.load_context_brief()
    except FileNotFoundError as e:
        print(f"ERROR: context brief not found — {e}", file=sys.stderr)
        return 1

    # Rolodex + term glossary are optional — best-effort, "" if absent (neither
    # loader raises). The glossary normalizes mangled names/terms in non-Plaud
    # transcripts (Gemini/Teams/Slack), which never got Plaud's device-level fix.
    rolodex = prompts.load_rolodex()
    if not rolodex:
        print(f"No people rolodex at {cfg.rolodex_path} — proceeding without it.")
    vocabulary = prompts.load_vocabulary()
    if not vocabulary:
        print(f"No term glossary at {cfg.vocabulary_path} — proceeding without it.")

    frontmatter_instr = prompts.frontmatter_instruction()

    existing_manifest = manifest.load()

    # Notes intake first — fast, no LLM, fails closed (file stays in place).
    # Drive service is used by two pipelines:
    #   - notes intake (.gdoc body export)
    #   - transcript reads, as the last-resort EDEADLK fallback in fs.read_text
    # Initialize once, eagerly, so both pipelines share the same handle.
    # Failure is non-fatal: notes pipeline skips .gdocs, transcript pipeline
    # loses its Drive fallback but local reads still work for healthy files.
    drive_service = None
    try:
        drive_service = drive_client.get_drive_service()
    except Exception as e:
        print(f"Drive service unavailable — {e}", file=sys.stderr)

    # Plaud sync — download new recordings into the inbox before the transcript
    # pipeline runs so they're processed in the same invocation.
    if cfg.plaud_enabled:
        plaud_intake.sync(days=cfg.plaud_days, plaud_bin=cfg.plaud_bin)

    notes = notes_intake.list_pending_notes()
    notes_pending = [n for n in notes if not manifest.is_recorded(n.name, existing_manifest)]
    notes_filed = 0
    notes_skipped = 0
    if notes_pending:
        print(f"Found {len(notes_pending)} pending note(s) in {cfg.notes_path}.")
        for note in notes_pending:
            entry = notes_intake.process_note(note, drive_service=drive_service)
            if entry:
                notes_filed += 1
            else:
                notes_skipped += 1
        existing_manifest = manifest.load()

    # Document pipeline — PDFs/decks dropped in Call Transcripts/docs/.
    # Analyzed with the DOCUMENT prompt, then a reference update pass rewrites
    # [PROGRAM REFERENCE].md with the durable facts extracted from each doc.
    doc_prompt_body = prompt_library.get("DOCUMENT") or prompts.default_document_prompt()
    doc_model = cfg_mod.model_for("DOCUMENT")
    # Move unprocessable file types to docs/_Unsupported/ so they don't sit
    # silently in the inbox giving the impression they were never seen.
    unsupported_docs = fs.list_unsupported_documents()
    if unsupported_docs:
        print(f"Moving {len(unsupported_docs)} unsupported file(s) to docs/_Unsupported/.")
        for u in unsupported_docs:
            try:
                fs.move_to_unsupported(u)
                print(f"  [unsupported] {u.name} (extension not supported)")
            except Exception as e:
                print(f"  [unsupported] WARNING: could not move {u.name}: {e}", file=sys.stderr)

    pending_docs = fs.list_pending_documents()
    pending_docs = [d for d in pending_docs if not manifest.is_recorded(d.name, existing_manifest)]
    docs_succeeded = 0
    docs_failed = 0
    total_cost = 0.0

    if pending_docs:
        print(f"Found {len(pending_docs)} pending document(s) in {cfg.docs_path}.")
        for i, doc in enumerate(pending_docs, 1):
            # Manual-sidecar pre-check; refined once the analysis' scope resolves.
            log_personal = fs.presumed_personal(doc.name)
            try:
                # Image files go straight to vision; PDFs try text first.
                if fs.is_image_document(doc):
                    use_vision = True
                    page_images = fs.read_image_as_pages(doc)
                else:
                    try:
                        doc_text = fs.read_document(doc)
                        use_vision = False
                    except RuntimeError as read_err:
                        if "no extractable text" in str(read_err) and doc.suffix.lower() == ".pdf":
                            print(
                                f"  [doc {i}/{len(pending_docs)}] no text layer — "
                                f"falling back to vision (image PDF)"
                            )
                            use_vision = True
                        else:
                            raise

                t0 = time.monotonic()
                system = ac.system_prompt_text(
                    context_brief,
                    doc_prompt_body,
                    prompts.frontmatter_instruction(),
                    rolodex,
                    vocabulary,
                )
                if use_vision:
                    if not fs.is_image_document(doc):
                        page_images = fs.read_pdf_as_images(doc)
                    data = claude_cli.run_claude_p_images(
                        page_images,
                        f"Document to analyze ({doc.name}) — {len(page_images)} page(s) shown above.",
                        model=doc_model,
                        system=system,
                    )
                    analysis_text = data.get("result", "")
                else:
                    data = claude_cli.run_claude_p(
                        f"Document to analyze:\n\n{doc_text}",
                        model=doc_model,
                        system=system,
                    )
                    analysis_text = claude_cli.result_text(data)
                duration = time.monotonic() - t0
                if not analysis_text.strip():
                    raise RuntimeError("empty result for document")

                output_filename, doc_date = filing.build_output_filename(
                    doc.name, extension=".md"
                )
                stamped_text = _stamp_identity(
                    analysis_text, doc.name, "doc analysis", reconcile_date=False
                )
                # Resolve scope BEFORE anything is written so a personal item is
                # never filed outside _Personal, even briefly.
                scope, scope_source = fs.resolve_scope(stamped_text, doc.name)
                personal = scope == "personal"
                log_personal = personal
                output_path = (
                    cfg.analyzed_path / fs.PERSONAL_DIR / output_filename
                    if personal
                    else cfg.analyzed_path / output_filename
                )
                fs.write_text(output_path, stamped_text)
                if personal:
                    print(f"  [doc {i}/{len(pending_docs)}] analyzed ({duration:.1f}s)")
                    _quarantine_notice(doc.name, scope_source, extra="/program-reference")
                else:
                    print(
                        f"  [doc {i}/{len(pending_docs)}] {doc.name} → {output_filename} "
                        f"({duration:.1f}s)"
                    )

                # Reference update pass — extract durable facts and rewrite
                # [PROGRAM REFERENCE].md. Best-effort: failure here does NOT
                # prevent recording the document analysis.
                ref_updates = _extract_reference_updates(analysis_text)
                if personal:
                    pass  # personal facts must never reach the shared program reference
                elif ref_updates and ref_updates.lower() != "none.":
                    try:
                        _never_personal(scope, "program-reference update")
                        _update_program_reference(ref_updates)
                        print(f"  [doc {i}/{len(pending_docs)}] program reference updated")
                    except Exception as e:
                        print(
                            f"  [doc {i}/{len(pending_docs)}] reference update failed "
                            f"({type(e).__name__}: {e}); analysis still recorded",
                            file=sys.stderr,
                        )
                else:
                    print(f"  [doc {i}/{len(pending_docs)}] no reference updates extracted")

                # Shareable pass — same best-effort pattern as transcripts.
                shareable_name = None
                share = cfg.shareable_enabled and not personal
                if share and scope_source == "default":
                    share = False
                    _shareable_skipped_notice(f"[doc {i}/{len(pending_docs)}]")
                if share:
                    try:
                        _never_personal(scope, "shareable pass")
                        shareable_text = redactor.redact(
                            stamped_text,
                            model=cfg.redaction_model,
                            instruction=prompt_library.get("REDACT"),
                        )
                        shareable_text = _stamp_identity(
                            shareable_text, doc.name, "shareable", reconcile_date=False
                        )
                        shareable_name = filing.shareable_filename(output_filename)
                        fs.write_text(cfg.analyzed_path / shareable_name, shareable_text)
                    except Exception as e:
                        print(
                            f"  [doc {i}/{len(pending_docs)}] shareable pass failed "
                            f"({type(e).__name__}: {e}); kept internal analysis only",
                            file=sys.stderr,
                        )

                manifest.record(
                    doc.name,
                    output_filename=output_filename,
                    prompt_key="DOCUMENT",
                    model=doc_model,
                    usage=claude_cli._usage_from_json(data),
                    duration_seconds=duration,
                    category="DOCUMENT",
                    shareable_filename=shareable_name,
                )

                # Move processed doc to docs/_Processed/<YYYY-MM>/
                processed_root = (
                    cfg.docs_processed_path / fs.PERSONAL_DIR
                    if personal
                    else cfg.docs_processed_path
                )
                target_dir = processed_root / f"{doc_date.year:04d}-{doc_date.month:02d}"
                target_dir.mkdir(parents=True, exist_ok=True)
                target = target_dir / doc.name
                if not target.exists():
                    doc.rename(target)
                else:
                    print(
                        f"  [doc {i}/{len(pending_docs)}] WARNING: "
                        f"{fs.personal_label(doc.name) if personal else doc.name} already in "
                        f"_Processed — source left in place",
                        file=sys.stderr,
                    )

                docs_succeeded += 1
                total_cost += manifest.load().get(doc.name, {}).get("cost_usd", 0.0)

            except Exception as e:
                _failed_line(f"[doc {i}/{len(pending_docs)}]", doc.name, log_personal, e)
                docs_failed += 1

        existing_manifest = manifest.load()

    try:
        txts, gdoc_count = fs.list_unanalyzed_transcripts()
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    candidates: list = []
    fuzzy_skipped: list[str] = []
    fuzzy_personal: list = []
    for txt in txts:
        if manifest.is_recorded(txt.name, existing_manifest):
            continue
        match = None if force else fs.fuzzy_match(txt)
        if match is not None:
            if fs.is_personal_output(match):
                fuzzy_personal.append(txt)
            else:
                fuzzy_skipped.append(txt.name)
            continue
        candidates.append(txt)

    if gdoc_count:
        print(f"Skipped {gdoc_count} .gdoc file(s) (waiting on Zap update to .txt).")
    for name in fuzzy_skipped:
        print(f"  (skipping {name} — fuzzy-matched against an existing Analyzed/ file)")
    for txt in fuzzy_personal:
        _move_fuzzy_personal_source(txt)

    n = len(candidates)
    print(f"Found {n} unanalyzed transcript{'s' if n != 1 else ''}.")

    succeeded = 0
    failed = 0

    # claude-cli backend → run on the work seat, auto-route, and emit a shareable
    # sibling. api backend → legacy behaviour: single default prompt, no routing,
    # no shareable pass (the regression guard / fallback path).
    analyze_backend = claude_cli if cfg.backend == "claude-cli" else ac
    use_routing = cfg.backend == "claude-cli"
    redact_instruction = prompt_library.get("REDACT")

    for i, src in enumerate(candidates, 1):
        # Manual-sidecar pre-check; refined once the analysis' scope resolves.
        log_personal = fs.presumed_personal(src.name)
        try:
            transcript = fs.read_text(src, drive_service=drive_service)

            # Fail closed on an empty/stub read. Drive's File Provider can serve a
            # 0-byte placeholder for a freshly (re)downloaded file before the body
            # finishes syncing — read_text succeeds with "" and, left unguarded,
            # the model replies "no transcript provided", which passes the
            # empty-OUTPUT guard and gets recorded as success, poisoning dedup.
            # Raising here keeps the source in place to retry next run.
            if len(transcript.strip()) < _MIN_TRANSCRIPT_CHARS:
                raise ValueError(
                    f"transcript body is {len(transcript.strip())} chars after read "
                    f"(< {_MIN_TRANSCRIPT_CHARS} floor) — likely an unsynced Drive "
                    f"placeholder; leaving in place to retry next run"
                )

            router_personal = False
            if use_routing:
                prompt_key = router.classify(transcript, model=cfg.classifier_model)
                router_personal = router.looks_personal(
                    transcript, model=cfg.classifier_model
                )
                log_personal = log_personal or router_personal
            else:
                prompt_key = cfg.default_prompt_key
            prompt_body, prompt_key = _resolve_prompt(prompt_library, prompt_key, cfg)
            model = cfg_mod.model_for(prompt_key)
            category = prompt_key if use_routing else None
            # The source name waits for the done line: a model-only `personal`
            # label isn't known until the analysis comes back.
            print(f"  [{i}/{n}] → {prompt_key} ({model})")

            t0 = time.monotonic()
            result = analyze_backend.analyze(
                transcript_text=transcript,
                prompt_body=prompt_body,
                context_brief=context_brief,
                frontmatter_instruction=frontmatter_instr,
                model=model,
                rolodex=rolodex,
                vocabulary=vocabulary,
            )
            duration = time.monotonic() - t0

            covered = period.covered_range(src.name)
            output_filename, meeting_date = filing.build_output_filename(
                src.name, meeting_date_override=covered[1] if covered else None
            )
            analysis_text = _stamp_identity(
                result.text, src.name, "analysis", personal=router_personal
            )
            # Resolve scope BEFORE anything is written so a personal item is
            # never filed outside _Personal, even briefly. A model-only `personal`
            # label quarantines too (fail closed); a manual sidecar scope wins.
            scope, scope_source = fs.resolve_scope(analysis_text, src.name)
            # Either the router screen or the model saying personal quarantines;
            # only a manual sidecar scope overrides the router. Stamped as a
            # model scope so a later scope_resolution of the file agrees.
            if router_personal and scope_source != "manual":
                analysis_text = frontmatter.set_fields(analysis_text, scope="personal")
                scope, scope_source = "personal", "model"
                print(f"  [{i}/{n}] router screen flagged personal; scope forced to personal")
            personal = scope == "personal"
            log_personal = personal
            output_path = (
                cfg.analyzed_path / fs.PERSONAL_DIR / output_filename
                if personal
                else cfg.analyzed_path / output_filename
            )
            fs.write_text(output_path, analysis_text)
            if personal:
                _quarantine_notice(src.name, scope_source)

            # Shareable redaction pass — BEST-EFFORT by design. The internal
            # analysis is the primary artifact and already paid for, so a
            # redaction failure drops only the shareable file; it does not fail
            # the record or re-queue the (expensive) internal analysis.
            shareable_name = None
            share = cfg.shareable_enabled and not personal
            if share and scope_source == "default":
                share = False
                _shareable_skipped_notice(f"[{i}/{n}]")
            if share:
                try:
                    _never_personal(scope, "shareable pass")
                    shareable_text = redactor.redact(
                        analysis_text,
                        model=cfg.redaction_model,
                        instruction=redact_instruction,
                    )
                    shareable_text = _stamp_identity(shareable_text, src.name, "shareable")
                    shareable_name = filing.shareable_filename(output_filename)
                    fs.write_text(cfg.analyzed_path / shareable_name, shareable_text)
                except Exception as e:
                    print(
                        f"  [{i}/{n}] shareable pass failed "
                        f"({type(e).__name__}: {e}); kept internal analysis only",
                        file=sys.stderr,
                    )
                    shareable_name = None

            entry = manifest.record(
                src.name,
                output_filename=output_filename,
                prompt_key=prompt_key,
                model=model,
                usage=result.usage,
                duration_seconds=duration,
                category=category,
                shareable_filename=shareable_name,
            )
            cost = entry["cost_usd"]
            total_cost += cost

            # Urgent signal extraction — BEST-EFFORT. Regex-scans the analysis for
            # Brad-directed action items and writes them to brief-state as urgent
            # inbox candidates so the UI can surface them without waiting for the pulse.
            urgent_count = 0
            if not personal:
                _never_personal(scope, "alert extraction")
                urgent_count = alerts.extract_from_file(analysis_text, output_filename)
            if urgent_count:
                print(f"  [{i}/{n}] {urgent_count} urgent candidate(s) extracted")

            # Signal extraction — BEST-EFFORT. Extracts 1–5 Brad-relevant
            # candidates into brief-state inbox for triage in the UI.
            # Skipped entirely for personal. Admin-classified files stay skipped
            # whatever their scope; otherwise a non-siemens scope tags the
            # candidates with the scope itself instead of a program key.
            if not personal:
                try:
                    _never_personal(scope, "signal extraction")
                    from .signal_extract import extract_signals_from_file
                    from .program_pulse import classify_program
                    prog_key = classify_program(output_path)
                    if prog_key != "_admin":
                        extract_signals_from_file(
                            output_path,
                            program_key=prog_key if scope == "siemens" else scope,
                            model=model,
                        )
                except Exception as _sig_err:
                    print(f"  [{i}/{n}] signal extraction failed (non-fatal): {_sig_err}", file=sys.stderr)

            fs.move_to_processed(src, meeting_date, personal=personal)
            shareable_note = ", +shareable" if shareable_name else ""
            urgent_note = f", {urgent_count} urgent" if urgent_count else ""
            print(
                f"  [{i}/{n}] done — filed as "
                f"{fs.personal_label(src.name) if personal else output_filename} "
                f"(${cost:.2f}, {duration:.1f}s, "
                f"cache_read={result.usage.cache_read_input_tokens}{shareable_note}{urgent_note})"
            )
            succeeded += 1
        except Exception as e:
            if log_personal:
                _failed_line(f"[{i}/{n}]", src.name, True, e)
            else:
                # The routing line no longer names the source, so name it here.
                print(f"  [{i}/{n}] source: {src.name}", file=sys.stderr)
                print(f"  [{i}/{n}] FAILED: {type(e).__name__}: {e}", file=sys.stderr)
            failed += 1

    total_succeeded = succeeded + notes_filed + docs_succeeded
    total_failed = failed + notes_skipped + docs_failed
    detail_parts = []
    detail_parts.append(f"transcripts: {succeeded}/{succeeded + failed}")
    if notes_pending:
        detail_parts.append(f"notes: {notes_filed}/{notes_filed + notes_skipped}")
    if pending_docs:
        detail_parts.append(f"docs: {docs_succeeded}/{docs_succeeded + docs_failed}")
    detail = f" ({'; '.join(detail_parts)})" if len(detail_parts) > 1 else ""
    print(
        f"All done. {total_succeeded} succeeded, {total_failed} failed. "
        f"Total cost: ${total_cost:.2f}.{detail}"
    )
    return 0 if total_failed == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
