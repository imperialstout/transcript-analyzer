# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

Setup (venv lives outside the repo because the launchd wrapper expects it there):

```bash
python3 -m venv ~/.venvs/transcript-analyzer
source ~/.venvs/transcript-analyzer/bin/activate
pip install -r requirements.txt
```

Run the analyzer once (processes transcripts, notes, and any documents in `docs/`):

```bash
source ~/.venvs/transcript-analyzer/bin/activate
python -m analyzer
```

Run synthesis after transcripts are analyzed:

```bash
python -m analyzer synthesize --mode daily    # D1 Daily Pulse — today's files
python -m analyzer synthesize --mode weekly   # D2 Slack Delta — this week's files
python -m analyzer synthesize --mode career   # D3 Career Trajectory — all current files (personal machine)
python -m analyzer synthesize --mode catch-up # one Daily Pulse per backlog day (vacation recovery)
python -m analyzer synthesize --mode catch-up --since 2026-06-16  # only backlog days on/after a date
python -m analyzer synthesize --mode program-pulse          # sweep Analyzed/ → SiemensRCAGov STATUS.md files
python -m analyzer synthesize --mode program-pulse --dry-run  # print what would be written, no writes
```

Launch the web dashboard (opens browser automatically at http://localhost:7070):

```bash
python -m analyzer ui              # default port 7070
python -m analyzer ui --port 7071  # custom port
```

Shell alias shortcut (add to `~/.zshrc`):

```bash
alias ta="cd /Users/brad.gross/code/transcript-analyzer && source ~/.venvs/transcript-analyzer/bin/activate && python -m analyzer ui"
```

One-off model override (wins over per-prompt defaults):

```bash
MODEL_OVERRIDE=claude-opus-4-7 python -m analyzer
```

Interactive Drive OAuth bootstrap (run once before launchd can fetch `.gdoc` bodies):

```bash
python -m analyzer.drive_client
```

Scheduled-run wrapper (the script launchd invokes; reproduces a single cron tick):

```bash
./bin/analyze.sh
```

Force a launchd-scheduled run immediately:

```bash
launchctl start com.transcript-analyzer
```

Cost dashboard (totals across `.processed.json`):

```bash
jq '[.[] | .cost_usd] | add' .processed.json
```

Run the test suite (pytest, ~900 tests; includes pinned-behavior tests and a stubbed pipeline harness):

```bash
python -m pytest -q
```

Corpus regression snapshot (read-only; records per-file date/scope/selection into `~/.cache/transcript-analyzer/corpus-snapshot-<label>.json`; `--diff` takes a label, not a path):

```bash
python bin/corpus_snapshot.py --label post-phaseN
python bin/corpus_snapshot.py --diff post-phaseN    # compares in-memory current state to a saved label
```

Frontmatter backfill (dry-run by default; `--apply` writes; take an `Analyzed/` backup first; `--scope-report` prints the scope proposal + review list):

```bash
python bin/backfill_frontmatter.py [--scope-report] [--apply]
```

There is no linter config or build step.

## Configuration locations

- **`.env` lives at `~/.config/transcript-analyzer/.env`, NOT in the repo.** `analyzer/config.py` actively warns if `.env` is found at the repo root. **Each machine's `.env` is what makes it "work" or "personal"** (`DRIVE_BASE`, `ROUTING_PROFILE`, `SHAREABLE_PASS`, model overrides) — see the two-deployment section above.
- **OAuth credentials** (`google-credentials.json`, `google-token.json`) also live in `~/.config/transcript-analyzer/`.
- **`STATE_DIR`** (optional; `analyzer/paths.py`) relocates the machine-local state (`brief-state.json`, `speaker-queue.json`, `speaker-memory.json`, `program-overrides.json`, `alerts.json`) from the default `~/.cache/transcript-analyzer`. Env var wins over a `STATE_DIR=` line in `.env`. **`STATE_DIR` is read once at process start** (the UI and analyzer bind their state paths at import), so after editing it in `.env` restart the UI (and any running analyzer). The `.env` value takes `$VAR`/`~` expansion and an unquoted trailing ` #comment` is stripped, like python-dotenv. **`BACKUP_DIR`** / **`BACKUP_MACHINE_ID`** steer `bin/backup_state.py` (defaults: `$DRIVE_BASE/_state-backup`, short hostname). See "Backup & restore" at the end of this file.
- **Do not put the working tree inside iCloud Drive.** macOS TCC blocks launchd-spawned processes from executing files in iCloud paths, so the LaunchAgent fails with `Operation not permitted`. The `~/code/` location is load-bearing for scheduled runs.
- **The personal machine's launchd agent is intentionally disabled** (plist renamed `…transcript-analyzer.plist.disabled`); it's UI-driven on demand. Re-enable with `launchctl bootstrap gui/$(id -u) <plist>` after moving the name back. The work machine remains on the 30-min schedule.

## Architecture

### Two deployments, one codebase (work + personal)

This repo runs on **two machines with two different Google Drives**, differentiated entirely by `.env` — **not** a fork. The engine is identical; reliability fixes land once and serve both. Two env knobs do the splitting:

- **`DRIVE_BASE`** — the Drive root for all content paths. **Must not be hardcoded** (the default in `config.py` keeps the work layout so an unconfigured work checkout still works; the personal machine overrides it). Individual `*_PATH` vars still win if set.
  - Work: `~/Library/CloudStorage/GoogleDrive-brad.gross@salesforce.com/My Drive/Workcall`
  - Personal: `~/Library/CloudStorage/GoogleDrive-brad@bradgross.org/My Drive/Workcall`
- **`ROUTING_PROFILE`** (`router.PROFILES`) — which classifier taxonomy the `claude-cli` backend routes into:
  - `work` (default): operational meeting set — `DAILY` / `STANDUP` / `SOLUTION` / `EXEC`.
  - `personal`: the career+political lens — **`B4` (Political Read)** vs **`A3` (1:1/Career)**, with `SHAREABLE_PASS=false` (it keeps sensitive content rather than sharing it).

Division of labor: **work** machine does per-meeting `analyze` + daily/weekly `synthesize`, shareable on (sharing with leads). **Personal** machine does the bigger-picture career read — primarily `synthesize --mode career` over summaries — shareable off, and is **UI-driven, not scheduled** (its launchd agent is disabled; runs are triggered on demand via `python -m analyzer ui`). Both seats now expose `claude-opus-4-8` and `claude-sonnet-5` (verified 2026-07-01 via the gateway `/v1/models` catalog + a live invoke — the work seat is **no longer** opus-4-7-only). **Caveat:** `claude-sonnet-5` rejects the CLI's legacy `thinking.type.enabled` param (400) unless `MAX_THINKING_TOKENS=0` is set, which disables extended thinking — so Sonnet 5 is not wired into the pipeline. A CLI newer than 2.1.191 (which emits `thinking.type.adaptive`) would fix it, but the date-pinned npm mirror caps at 2.1.191. `claude-opus-4-8` works cleanly on `claude -p` as of CLI 2.1.191 (it 400'd on 2.1.150).

**Important for analysis quality:** The `_FRAMING` in `anthropic_client.py` is now generic (repo is public). The personal posture line ("The reader is Brad Gross, Revenue Cloud CTO. Posture: attributed, specific, non-neutralized.") has been moved to `Program_Context_Brief.md` in Drive — add it there if not present so the SherpaX/Siemens context and posture are preserved in analyses.

### Entry point dispatch (`__main__.py`)

`python -m analyzer` → `main.main()` (transcript + notes intake pipeline)
`python -m analyzer synthesize --mode daily|weekly|career|catch-up|program-pulse` → `synthesize.main()`
`python -m analyzer ui [--port N]` → `ui.main()` (Flask dashboard)

### Three-pipeline flow (main.py)

`analyzer/main.py` orchestrates three independent pipelines in sequence per invocation:

1. **Notes intake** (`notes_intake.py`): Gemini-summarized meeting notes dropped into `Call Transcripts/notes/`. **No LLM call** — Gemini's summary is already lossy compression; re-summarizing would dilute nuggets. Pure file plumbing: parse metadata, file into `Analyzed/` with canonical naming, move source to `notes/_Processed/<YYYY-MM>/`.
2. **Document pipeline**: Documents dropped into `Call Transcripts/docs/`. Supported formats: `.pdf` (pypdf text extraction), `.docx` (python-docx), `.md` / `.txt` (plain read). Each is analyzed with the `DOCUMENT` prompt (Opus) and written to `Analyzed/` as `[ANALYZED].md`. After each analysis, a second Claude call extracts the `## Reference Updates` section and rewrites `Analyzed/[PROGRAM REFERENCE].md` with the durable facts — the pipeline-maintained program knowledge base. Source moves to `docs/_Processed/<YYYY-MM>/`.
3. **Transcript pass**: `.txt` and `.md` files at the root of `Call Transcripts/` (subfolders intentionally ignored). Each is auto-routed to a category prompt, analyzed (via the configured backend), and lands in `Analyzed/`. Output is always `.txt` regardless of source extension. With the shareable pass on, each transcript yields **two** outputs: the internal `[ANALYZED].txt` and a redacted `[SHAREABLE].txt` sibling.

A summary line `All done. N succeeded, M failed. Total cost: $X.` is printed at the end. `bin/analyze.sh` parses this exact line to decide whether to fire a macOS notification — keep the format stable.

### Synthesis pipeline (synthesize.py)

`synthesize.run()` is invoked manually (not by launchd) at end-of-day, end-of-week, or for a career check-in. Modes are keyed to a prompt in `Workcall/dailyAndWeeklyPrompts.md` (same `### KEY.` + fenced-block convention as `PromptLibrary.md`):

| Mode | Key | Window | Model | Archives inputs? |
|---|---|---|---|---|
| `daily` | `D1` Daily Pulse | today | Sonnet | yes |
| `weekly` | `D2` Slack Delta | this ISO week (Mon–today) | Sonnet | yes |
| `career` | `D3` Career & Position Trajectory | **analyses filed since the last `[CAREER TRAJECTORY]`** (incremental; `--full` re-reads all) | **B4 model (Opus on personal)** | **no** |
| `catch-up` | (reuses `D1`) | one daily pulse **per backlog day** (`--since` lower-bounds it) | Sonnet | yes |
| `program-pulse` | n/a | files newer than each STATUS.md watermark | Sonnet | **no** (writes to SiemensRCAGov, not Analyzed/) |

**Selection keys on the *meeting date*, not the processing date.** `_meeting_date(path)` reads the authoritative frontmatter `meeting_date:` first, then the *trailing* filename token (`… - DATE [TAG]`), and only falls back to the first non-run-stamp date token as a last resort — never the leading run-stamp (files with only a run-stamp archive to `_Archive/unknown`). This matters because a late/bulk download (a vacation backlog) stamps every file's leading run-stamp with the download day; keying on that would collapse the whole backlog into one bucket with no `--date` able to separate it. (`filing._extract_meeting_date` also parses underscore source dates `2026_06_22` so new files' trailing token is correct too.) Note the **career incremental** cutoff is unrelated — it still uses the *leading* run-stamp (`_filed_timestamp`) deliberately, to mean "filed since the last review."

Common flow: collect the in-window `[ANALYZED]` files (skipping `[SHAREABLE]`/`[DAILY PULSE]`/`[WEEKLY SUMMARY]`/`[SLACK DELTA]`/`[CAREER TRAJECTORY]`/`[PROGRAM REFERENCE]`), prepend the most recent prior synthesis **of the same type** as continuity context, bundle into one `claude -p` call, write to `Analyzed/` with the mode's tag (`.md`). The **program reference** (`[PROGRAM REFERENCE].md`) is injected as system context, not bundled as an input file.

- **daily/weekly** then **archive** the bundled inputs to `Analyzed/_Archive/YYYY-MM/` (keyed on the meeting date; refuses to overwrite; an archive failure after a successful write logs a warning but doesn't fail the synthesis — nothing is lost).
- **career is deliberately different**: it runs on the higher tier (strategic reasoning, not a recap) and **does not archive** — the trajectory is cumulative, so inputs stay put and each review chains off the prior `[CAREER TRAJECTORY]`. This is the personal machine's primary tool. Because it never archives, the full set grows without bound (~97 files / 1.2M chars after one month), so career is **incremental**: it feeds the prior trajectory as continuity + only the analyses *filed since* it (matched on the leading ISO run-stamp in the filename, so back-dated meetings still get caught). The first run (no prior) reads everything to bootstrap; **`--full`** (CLI flag, or the "full re-read" checkbox in the dashboard) forces a complete re-read to re-baseline.
- **catch-up** (`run_catch_up`) is the **vacation-recovery** workflow: it scans the un-synthesized backlog (un-archived `[ANALYZED]` files in the `Analyzed/` root, via `_files_for_mode(..., root_only=True)` which skips `_Archive/`), buckets them by meeting date, and runs a `daily` pulse for each day **in chronological order**. Since daily archives its inputs and chains off the most recent prior pulse, each day is consumed before the next — the pulses come out dated and in order, exactly like running them live across the week. `--since YYYY-MM-DD` (CLI, or the date picker on the dashboard "Catch Up" button) lower-bounds which backlog days to process. The straggler `[ANALYZED]` files that predate the feature live in the root too, so use `--since` to skip them.
- **Bundle overflow → map-reduce**: when the bundled inputs would exceed a single `claude -p` call (`_SINGLE_PASS_BUDGET_CHARS`, 480K) — a busy weekly, or a career `--full`/bootstrap over a large history — `run()` digests the files in budget-sized batches (`_BUNDLE_BUDGET_CHARS`, 380K) with a detail-preserving extract pass, then synthesizes over the concatenated digests. This keeps the "read every file" value without blowing `claude_cli._MAX_PROMPT_CHARS` (525K). Single-pass is unchanged when it fits.

Synthesis files themselves are **never** archived — they stay in `Analyzed/` as context for future runs.

UI-triggered synthesis/analysis (the dashboard buttons) streams output to the live job panel **and** tees it into `~/Library/Logs/transcript-analyzer.log` in the same `----- <iso> ----- … exit=N` frame `bin/analyze.sh` writes, so UI runs are forensically visible alongside scheduled runs (`ui._run_job`). Children run under `python -u` so the panel streams line-by-line; a failed job (non-zero exit) stays on screen instead of reloading the error away.

### Content lives in Drive, not the repo

Drive base: **`$DRIVE_BASE`** (env-driven — set per machine in `.env`; see the two-deployment section).

- **`PromptLibrary.md`** — prompt library parsed by `prompts.load_prompts()` looking for `### KEY.` headings followed by fenced code blocks. The **work** profile uses `DAILY` / `STANDUP` / `SOLUTION` / `EXEC` + `REDACT` + `DOCUMENT`; the **personal** profile routes into `B4` (Political Read) / `A3` (1:1/Career) from the legacy A/B set. The Drive copy must contain whichever keys the active `ROUTING_PROFILE` needs. A built-in default is used for `DOCUMENT` if the key is absent. C-series prompts are cross-transcript and run in Claude.ai chat, not here.
- **`dailyAndWeeklyPrompts.md`** — synthesis prompts D1 (Daily Pulse), D2 (Weekly Slack Delta), **D3 (Career & Position Trajectory)**. Parsed by `synthesize._load_synthesis_prompts()` (`### D\d.` headings + fenced blocks). **`synthesize.py` reads this Drive copy, not the repo `docs/dailyAndWeeklyPrompts.md`** — the repo file is gitignored reference material only. Each machine's Drive needs the keys for the modes it runs (personal needs D3).
- **`Program_Context_Brief.md`** — program-wide context injected as the system prefix on every run.
- **`04_people_rolodex.md`** (**optional**) — named-individual index that complements the brief, incl. Plaud-mangled name variants. `prompts.load_rolodex()` reads best-effort (`""` if absent).
- **`05_vocabulary.md`** (**optional**) — canonical spellings of names/acronyms/product terms. Fed to the model to normalize mangled terms in Gemini/Teams/Slack transcripts.

Paths are configurable via `PROMPT_LIBRARY_PATH` / `CONTEXT_BRIEF_PATH` / `ROLODEX_PATH` / `VOCABULARY_PATH`. **Editing prompts is a Drive operation, not a code change.**

### Execution backends (`BACKEND`)

Analysis runs through one of two interchangeable backends, both producing the same `AnalysisResult`:

- **`claude-cli`** (`claude_cli.py`, the default): shells out to `claude -p` (headless Claude Code), billing to a **Claude Code seat** instead of a personal `ANTHROPIC_API_KEY`. The seat covers token cost, so `cost_usd` is effectively informational. Requires the `claude` binary (`CLAUDE_BIN`, absolute path under launchd). The transcript is passed on **stdin** (never argv — the system prefix can be tens of KB); tool use is disabled via `CLAUDE_EXTRA_ARGS`. Caching is handled internally by Claude Code.
- **`api`** (`anthropic_client.py`, legacy/fallback): the original direct Anthropic API path with explicit `cache_control`. Requires `ANTHROPIC_API_KEY`. Selecting `api` reproduces the pre-routing behavior exactly (single default prompt, no shareable pass) — the regression guard.

Both compose the **identical** system prefix via `anthropic_client.system_prompt_text()` so output is backend-independent.

### Routing → profile-selected category prompts (`claude-cli` only)

`router.classify()` runs a cheap Haiku-tier `claude -p` call to put each transcript into one of the **active profile's** categories, then runs the matching prompt (the category name IS the `PromptLibrary.md` key). The taxonomy is **not hardcoded** — it comes from `router.PROFILES[CONFIG.routing_profile]` (selected by `ROUTING_PROFILE`):

- **`work`** (default): `DAILY` / `STANDUP` / `SOLUTION` / `EXEC`, fallback `STANDUP`.
- **`personal`**: `B4` (Political Read) / `A3` (1:1/Career), fallback `B4`.

`router.CATEGORIES` / `router.FALLBACK` and the classifier system prompt all derive from the active profile (an unknown `ROUTING_PROFILE` warns and falls back to `work`). Classification **never raises** — any error/ambiguity collapses to `FALLBACK`. If a routed prompt is missing from the Drive library, `main._resolve_prompt()` falls back to `FALLBACK` then `DEFAULT_PROMPT_KEY`.

Model tiering (`config.models`, each overridable via `MODEL_<KEY>`):
- `EXEC` → `claude-opus-4-7` default; **the work `.env` now sets `MODEL_EXEC=claude-opus-4-8`**. `SOLUTION` / `STANDUP` / `DAILY` → `claude-sonnet-4-6`
- `DOCUMENT` → `claude-opus-4-7` default; **the work `.env` now sets `MODEL_DOCUMENT=claude-opus-4-8`** (dense strategic content). Override with `MODEL_DOCUMENT`.
- `B4` → `claude-opus-4-7` by default; **both the personal and work `.env` set `MODEL_B4=claude-opus-4-8`** (the latest Opus, now on both seats). `A3` → `claude-sonnet-4-6`.
- Classifier → `claude-haiku-4-5-20251001` (bare alias rejected by the seat — use dated id); Redaction → `claude-sonnet-4-6`; Synthesis → Sonnet for D1/D2, the **B4 model** for D3.
- `supports_thinking()` (api backend only) recognizes `opus-4-8` / `opus-4-7` / `opus-4-6` / `sonnet-4-6`.

All work-seat ids confirmed via `bin/phase0_check.sh`. A different seat may expose different ids — re-run the probe. `model_for(key)` honors `MODEL_OVERRIDE`.

### Shareable redaction pass (`SHAREABLE_PASS`)

After the internal `[ANALYZED]` file is written, `redactor.redact()` runs a second `claude -p` pass over the analysis text to strip internal politics / career-path notes, writing a `[SHAREABLE]` sibling. The instruction comes from a `### REDACT.` block in `PromptLibrary.md` (a built-in default is used if absent). **Best-effort by design**: if it fails, only the shareable file is dropped — the internal analysis is still recorded and the source moved. Every internal prompt ends with a `## Private read — internal only` section that REDACT targets — keep that heading verbatim across all prompts.

### Prompt caching (`api` backend)

The `api` backend packs the entire stable prefix — framing + Program Context Brief + frontmatter spec + prompt body — into a single system block with `cache_control: {type: ephemeral, ttl: "1h"}`. The **1-hour TTL is deliberate**: each analysis takes 3+ minutes, so the default 5-minute TTL expires mid-batch. (`claude-cli` backend lets Claude Code cache internally.)

If you change the prefix composition (add/remove a section, reorder), every existing cache entry invalidates — expect a one-time cost bump on the next batch.

### Dedup: manifest + fuzzy backstop

`.processed.json` (at the repo root) is the source of truth for what's been analyzed — keyed by source filename. `filesystem.fuzzy_is_analyzed()` is a secondary safety net: it requires **both** a date-token match AND the transcript's core title as a substring of an `Analyzed/` filename.

### Failure semantics

Both pipelines **fail closed**: on any error the source file stays in place and no manifest entry is written, so the next run picks it up again. `filesystem.move_to_processed()` refuses to overwrite an existing target. `filesystem.write_text()` writes to `.tmp` and renames atomically.

### Transcript read fallback (Drive × launchd EDEADLK)

`filesystem.read_text()` reads each transcript through a layered fallback because Drive's File Provider returns **EDEADLK** to launchd-spawned processes for freshly-synced files: (1) `open()` + retry, (2) `/bin/cat` + retry (different syscall path), (3) `drive_client.fetch_text_file_by_name()` — the Drive API, bypassing the FUSE mount entirely.

The Drive-API layer matches by filename, and **macOS stores filenames NFD-decomposed (`R` + combining U+0301) while Drive stores them NFC-composed (`é` = U+00E9), and Drive's `name =` query is byte-sensitive** — so a naive exact match silently returns 0 results for any accented name (a `…Réunion hebdomadaire…` transcript sat unprocessed for 6 days because of this). `fetch_text_file_by_name` now (a) tries exact `name =` across NFC/NFD/raw forms, then (b) falls back to `name contains '<leading ASCII prefix>'` and disambiguates candidates in Python via NFC-normalized casefold (exact match preferred, else newest `modifiedTime`). Don't revert to a single exact-match query.

(Known still-open gap: the retry predicate only fires on errno 11/EDEADLK — errno 60 timeouts and Drive-API `BrokenPipeError` bypass the chain.)

### `.gdoc` body fetching (notes intake)

A `.gdoc` in the local Drive cache is a JSON shortcut, not the body. `_process_gdoc` resolves the Drive document id through a three-step fallback chain:

1. Read the local `.gdoc` JSON for `doc_id` / `resource_id`.
2. Read the `com.google.drivefs.item-id#S` xattr via `/usr/bin/xattr -p`.
3. Search Drive by exact filename match.

This chain exists because **launchd-spawned processes hit EDEADLK** from Drive's File Provider for freshly-synced `.gdoc` bodies. Don't simplify without reproducing the failure on a clean launchd run.

The Gemini-export response starts with a UTF-8 BOM — `_fetch_gdoc_text` strips it so `parse_gemini_header` can read line 1 as `MMM DD, YYYY`.

### Frontmatter contract

`prompts.frontmatter_instruction()` defines the YAML frontmatter the LLM must emit: `meeting_date`, `participants`, `workstream`, `meeting_type`, **`scope`** (`siemens` | `internal` | `other-client` | `personal`), plus optional `tags`/`decisions_count`/`risks_surfaced`/`key_stakeholders_absent`. The `workstream`, `meeting_type` and `scope` enums are fixed vocabularies — changes ripple into downstream consumers outside this repo.

The pipeline also **stamps** fields the model doesn't write (`identity.stamp`, via `main._stamp_identity` / `notes_intake._stamp_note`): `source_file` (manifest key), `analysis_id` (`sha1(NFC(key))[:12]`, the stable identity used by the tag sidecar), and a reconciled `meeting_date` (filename date wins for transcripts; the model's value is kept as `meeting_date_model`; documents/notes and names with 2+ different dates are not reconciled). `scope_source: rules` is written only by `bin/backfill_frontmatter.py --apply`.

**Participants and speaker resolution (Phase 5):** `participants` lists only people the transcript identifies (named, addressed, self-introduced) or a mistranscription that clearly resolves to one person via the brief/rolodex; never guesses, hedges, alternatives, generic labels (`Speaker 1`) or surname-less first names. The model reports anyone it could not identify separately in the optional `participants_unresolved` (label or name as heard), and keeps using the label in the body (any tentative identification goes in the Private read section only). If a `Calendar context` block precedes the transcript it lists people *invited*, not attendees: the model may use it to spell names and to identify a speaker only when the transcript supports it, never to add an invitee to `participants`. Pipeline/resolver-written fields (**reserved — written by the Phase 5 resolver; nothing writes them yet**): `participants_model` (the model's original `participants` list, written once, same pattern as `meeting_date_model`), `speakers` (`{label: name}` as applied), `speakers_source` (`{label: calendar-2p | calendar-llm | manual}`), and `calendar_event` / `calendar_start` / `calendar_attendees` (tier-A calendar match only; attendees are names with declined invitees and self excluded, capped at 25; all three are dropped from the `[SHAREABLE]` copy). Recompute rule: `participants = participants_model ∪ non-empty values of speakers`. Body text is never rewritten. The sidecar `file-tags.json` `speakers` map wins over resolver output, and an empty-string value means "leave this label unresolved".

**Backfill resolver (`bin/resolve_speakers.py [--since D] [--apply] [--no-llm] [--limit N] [--fetch-missing] [--backup-dir DIR | --yes-backed-up] [--verbose]`):** dry-run by default. Scans `[ANALYZED]` files in `Analyzed/` root + `_Archive/**` (never `_Personal/`, `_Superseded/`, synthesis files) and their `[SHAREABLE]` siblings; skips `personal`-scope files (sidecar read via fail-closed `load_strict`; unreadable aborts, exit 2). Recording time = Plaud manifest `start_at`/`duration_secs` (`--fetch-missing` lets it call the Plaud CLI) or the Gemini filename time; date-only files are never auto-resolved. The calendar is fetched once for the whole range; non-`ok` status exits 3 with no writes. Only a tier-A match resolves and stamps `calendar_*` (internal file only; the shareable copy gets speakers/participants but no `calendar_*`); B/C/none write nothing and are reported as candidate names under `--verbose`. Each file's body is verified byte-identical after the edit or the file is aborted; a second `--apply` is a no-op. Output carries counts and `analysis_id`s only (names only under `--verbose`; never event titles, emails or transcript text). `--apply` requires a non-empty `--backup-dir` or `--yes-backed-up`. New env knobs (both in `~/.config/transcript-analyzer/.env`): **`SELF_NAME`** (reader's own name, default empty; the script refuses to run without it) and **`PERSONAL_CALENDARS`** (comma-separated calendar titles/accounts; a tier match against one skips the file, counted as `calendar_personal`).

**Speaker learning loop (P7b, `analyzer/speaker_memory.py`):** `/speakers` decisions are remembered in **`<STATE_DIR>/speaker-memory.json`** (default `~/.cache/transcript-analyzer/`; never the repo; Drive only per machine via `STATE_DIR`, see Backup & restore): extra (non-invited) attendees and proposed→actual confusion pairs per series, plus heard→canonical name variants. A series is `series_id` = a hash of the normalized event title; titles are never stored, logged or written anywhere. Each decision stores the effects it applied (`learned`) so undo / quarantine `drop` reverse exactly that (forget runs first; a failure leaves the queue untouched, a later failure re-records). Readers load leniently; writers load strictly and move an unparseable file aside to `speaker-memory.json.corrupt-<n>` (never deleted). Learning only routes work to a human: a pick that lands on a learned extra or a confused name, or any 2-person match in a series with a recorded confusion, becomes a **review-routed proposal** (`review: true` queue row, "Needs review" badge) — never auto-applied and excluded from `gate_items`. **`SPEAKER_FEWSHOT`** (default on) feeds the picker up to 6 confirmed non-personal decisions as examples (same series first; the label is replaced by `[SPEAKER]`, lines quoted with `> `; pool computed once per run). The **rolodex suggestions card** on `/speakers` is read-only: paste-ready lines for names typed for 2+ analyses or variants heard 2+ times that the rolodex lacks; it writes nothing and is hidden whenever the queue is hidden.

**Gate-inflation spot check (R2, `analyzer/speaker_audit.py`):** judging hundreds of rows invites rubber-stamping, so `/speakers` has a "Spot check" card. A round re-shows ~10 already-judged calendar rows (at most 3 previously Wrong) with the earlier verdict, source and review flag hidden, plus 1-3 **decoys**: a Right-judged row with a different person's name swapped in (never an invitee, never a name in the snippets, never the row's own). A decoy is known-wrong, so accepting one is direct evidence of rubber-stamping. Result: agreement on replays (>= 90% needed; Unsure is neither agree nor flip) and decoys caught/accepted; `ok` needs a complete round, agreement >= 90% and **0 decoys accepted**. The result is **advisory**: it prints under the gate on `/speakers` and after `bin/eval_speakers.py --score <queue file>` (read from `speaker-audit.json` beside it) but never changes PASS/FAIL, so read it before enabling auto-resolve. Answers write only **`<STATE_DIR>/speaker-audit.json`** (`{version, rounds[]}`; entries hold names and ids, snippets are read from the queue at render time; newest 5 completed rounds kept; restarting drops an unfinished round) and never the queue, sidecar, speaker memory or any analysis. A finished round's result is frozen on the round; answer forms carry the round id so a stale page can't answer a restarted round. Rows that turn personal (or whose decoy-name donor row does) leave the round instead of blocking it (an archived analysis still counts: only personal excludes); the card is hidden with the queue when the sidecar is unreadable. The audit file is picked up by `bin/backup_state.py`'s `state/*.json` glob.

**Calendar health (R4, `analyzer/calendar_health.py`):** EventKit under launchd is unverified, so every speaker-resolution calendar query records its outcome in **`<STATE_DIR>/calendar-health.json`** (statuses and counts only, no titles or names; last 10 runs kept; picked up by the `state/*.json` backup glob). `query` = the last real fetch (`ok|denied|no_binary|timeout|error`, event count, files skipped because of it, consecutive-failure streak, last-ok time); `run` = the last resolver run including **`idle`** (nothing needed the calendar, so it was not queried). An idle run never overwrites a recorded failure, so "broken" and "nothing to do" stay distinguishable. Sources: `resolver` (`bin/resolve_speakers.py`, which also prints `N files skipped` in its ABORTED line and "not queried (no file needed it)" when idle) and standalone probes (`python -m analyzer calendar-probe [--days N] [--source S] [--quiet-ok]`), which are kept in a separate `probes` slot per source (`probe` = manual, `launchd`) and never touch `query`/`run`/the streak, so a healthy probe cannot mask a failed resolver run. `bin/analyze.sh` runs the probe with `--source launchd --days 0 --quiet-ok` after each tick (logs only when not ok; never changes the script's exit status), which is how the launchd verdict becomes visible before P8 exists. `/speakers` shows the line (red with a fix hint on failure) at the top of the review card. **P8 inline resolve must call `calendar_health.record(..., source="inline")`**: it runs under launchd. A UI-triggered scan or a Terminal probe only proves the Terminal context; the `launchd` probe line is the one that matters.

**Covered range (Slack canvases, `analyzer/period.py`):** a multi-day summary carries `period_start` / `period_end` (ISO dates) and `period_source` (`explicit` | `model`), with `meeting_date == period_end` always. Order of authority, applied by `identity.stamp` on transcripts (and re-applied to the `[SHAREABLE]` copy): **explicit range** in the source filename (`period.covered_range`: canonical `2026-12-05 Slack Canvas (covers 2026-12-01 to 2026-12-05).md` or legacy `2026-11-20 to 2026-11-30 Slack Canvas.md`; `period_source: explicit`, `meeting_date` forced to the end, the model's differing value kept as `meeting_date_model`) > **filename single date** (the Phase 1 reconcile above) > **model**. The model's optional `period_start`/`period_end` are kept (`period_source: model`) only for a Slack summary name (`period.is_slack_summary`) with no explicit range, when both parse, start < end, the range passes `period.validate`, and `period_end` equals the reconciled `meeting_date`; otherwise they're stripped (a mismatched end logs a WARNING). An invalid explicit range (inverted, future, > `MAX_SPAN_DAYS`) is ignored and the file falls back to the Phase 1 path. Files without an accepted range carry **no** `period_*` fields (readers use `period.period_of`, single-day fallback). For a range source the output filename's trailing date token is the range end. Documents/notes (`reconcile_date=False`) are untouched.

Use `analyzer/frontmatter.py` (`find_block`/`parse`/`set_fields`) for any frontmatter edit — never hand-roll regexes or f-string YAML.

### Scope (`file_tags.py`, `quarantine.py`)

`file_tags.scope_resolution(path, *, text=None, tags=None) -> (scope, source)`; first match wins: path under `_Personal` (`path`) > manual sidecar `file-tags.json` in Drive, keyed by `analysis_id` (`manual`) > model frontmatter `scope` (`model`; a regex fallback recovers it if the YAML won't parse, and `personal` wins) > `rules_scope` (`rules`) > default `siemens` (`default`). `scope_of(path)` is the one-liner. `rules_scope` only ever returns `internal`: `_admin` program override, admin title keywords, Tayo title/filename, or a 1:1 with a Tayo participant (unquoted `1:1` parses as int 61 in YAML — handled).

**Fail closed:** `file_tags.load_strict()` raises `TagStoreUnreadable` on any read/parse error (a missing file is an empty store). Every scope *gate* uses it (intake `filesystem.resolve_scope` — source stays in place, retried next run; `synthesize._files_for_mode`; `program_pulse._siemens_scoped` — abort). Display callers (UI, backfill, snapshot, timecard) use lenient `load()`.

Consumers: daily / weekly / catch-up / program-pulse = `siemens` only (`synthesize._MODE_SCOPES`); career = siemens + internal + other-client; `personal` is never bundled anywhere. `_files_for_mode(..., scopes=None, tags=None)` — `scopes=None` keeps internal/other-client (the timecard relies on it) but always drops personal; pass a preloaded `tags` dict to avoid reloading the sidecar per call. Timecard: internal → `ROW_ADMIN`, other-client → `Other Client / Non-Siemens Presales` (not a client row), personal dropped (and matching calendar events are consumed, never listed).

**Personal quarantine:** files with scope `personal` are written to `Analyzed/_Personal/` with no `[SHAREABLE]`, alerts, signal extraction or program-reference update; the manifest is still recorded (dedup works; `fuzzy_is_analyzed` scans `_Personal`); the source moves to `Call Transcripts/_Processed/_Personal/<YYYY-MM>/`. A `[SHAREABLE]` is only produced when something affirmed the scope (`scope_source != "default"`). Logs and notifications show `personal item <analysis_id>`, never titles. `mcp_server.read_analysis` refuses traversal and personal files. On `/files`, the Scope dropdown routes `personal` (and un-quarantine) through a confirm page (`analyzer/quarantine.py` `plan()` reads, `apply()` writes; order: tag → move analysis → delete shareable → move source → drop brief-state items → remove alerts); nothing touches disk before Confirm. Open Brad decision: the model prompt still says "if unsure, use siemens" and the router has no personal category.

### Output filename convention

`filing.build_output_filename()` produces `[ISO-timestamp] - [Title] - [Date] [ANALYZED]<ext>`. The `extension` parameter defaults to `.txt` for transcripts; document analyses use `.md`. `LEADING_PREFIX` strips both date+time prefix blocks that Plaud/Zap source filenames carry. Path separators in the title are sanitized. The same `LEADING_PREFIX` is reused by `filesystem._core_title()` for fuzzy matching — keep them coupled.

Synthesis outputs use `.md` extension and `[DAILY PULSE]` / `[SLACK DELTA]` / `[CAREER TRAJECTORY]` tags instead of `[ANALYZED]`. The program reference file uses `[PROGRAM REFERENCE].md` and lives permanently in `Analyzed/` root — never archived, never bundled into synthesis inputs, but injected as system context.

### Program reference (`[PROGRAM REFERENCE].md`)

Pipeline-maintained file in `Analyzed/`. Created and updated automatically when documents are processed. Contains durable program facts (team structure, milestones, process decisions, capability ownership) that survive across synthesis windows. Injected into all three synthesis modes (D1/D2/D3) between the context brief and the rolodex in the system prefix. The DOCUMENT prompt instructs the model to emit a `## Reference Updates` section; `main._extract_reference_updates()` splits on that heading and feeds the content to a second Claude call that merges it into the reference file. Override the document prompt via `### DOCUMENT.` in `PromptLibrary.md`.

### Triage alerts (`alerts.py`)

After each transcript is analyzed, `alerts.extract_from_file()` scans the output for Brad-directed items using regex against structured sections the prompts already emit (`## Needs your attention`, `## Commitments & action items`, `## Suggested dispositions`). Matching lines are filtered by a Brad-directed keyword list (`brad`, `you`, `urgent`, `blocked`, `waiting on`, etc.) and appended to `~/.cache/transcript-analyzer/alerts.json`. IDs are deterministic hashes so re-runs never duplicate. The UI shows a red banner on the home page with per-item dismiss buttons; `bin/analyze.sh` fires a separate "⚠ Triage Alert" macOS notification when new alerts land. **Best-effort**: extraction failure does not affect transcript recording. **Not connected to brief-state** — alerts are separate from brief-state act items and are not auto-promoted; promotion is manual via the UI.

### Morning brief state (`brief_state.py`)

Persistent triage item store at `~/.cache/transcript-analyzer/brief-state.json`. The `/morning-brief` slash command writes items here after each triage session; the UI's "Brief State" tab lets you close, defer, or re-own them.

Item schema: `id` (SHA-1[:12] of source_brief + text), `text`, `type` (act/watch/delegate/they-owe/insight), `owner`, `deadline` (ISO date or null), `source_brief`, `source_pulse`, `status` (pending/complete/deferred/expired/dropped), `created_at`, `closed_at`, `deferred_to`, `notes`, `resurfaced_count`, `program` (optional — program key matching a STATUS.md, e.g. `SI-RCA`, `DISW-CPQ`, `presales-energy`; `None` = unassigned).

Expiry rules (applied at the top of each synthesis run via `expire_stale()` + `resurface_deferred()`):
- **act**: expired if deadline passed, or if no deadline and age > 1 business day
- **watch**: expired if age > 5 business days
- **delegate**: resurfaced (counter++) after 7 days — not expired
- **they-owe**: stays pending past deadline; the session hook lists it under "They owe you — past deadline" (no longer auto-promoted to an act)
- **insight**: expired after 1 business day
- **deferred**: flipped back to pending on or after `deferred_to` date

A session-start hook (`bin/brief-state-hook.py`) injects pending act items and overdue items into every Claude Code session automatically. The "Open from morning brief" block at the top of a session is this hook's output.

Key API: `upsert(item)`, `pending_acts()`, `pending_they_owe()`, `pending_watches()`, `pending_by_program()`, `close(id, status)`, `defer(id, date)`.

### Program Pulse (`program_pulse.py`)

Cross-repo sweep that keeps governance STATUS.md files in `~/code/SiemensRCAGov` current with signals from new `[ANALYZED]` files. Invoked via `synthesize --mode program-pulse [--dry-run]`.

**Flow:** for each STATUS.md found under `~/code/SiemensRCAGov`, read its YAML frontmatter `last_analyzed_file` watermark, find `[ANALYZED]` files newer than that watermark that classify to the same program, call Claude for a 3–5 bullet signal summary, append a dated block under `## Open signals`, and update the watermark. `--dry-run` prints the would-be output without writing.

**Classification** (`classify_program(path)`; non-`siemens` scope files are skipped first and reported as "Scope-skipped (non-siemens) files: N") reads frontmatter from the analyzed file and applies a priority-ordered keyword map:

| Program key | Signals on |
|---|---|
| `presales-energy` | workstream/title: Energy, SE, Siemens Energy |
| `presales-healthineers` | workstream/title: Healthineers, SHS |
| `presales-financial-services` | workstream/title: Financial Services, SFS |
| `SI-B-Migration` | workstream/title: SI-B, Germany, country readiness/rollout, readiness pre-check |
| `DISW-RCA` | workstream: DI-SW RCA/DISW RCA/RCA PoC; participants: Chandan, Sanjay |
| `DISW-CPQ` | workstream prefix DI-SW/DISW; title: Digital Industries, Neeraj, Tequila, Kortney |
| `siemens-general` | workstream: Siemens All, cross-stream, executive; title/participants: Hana, Eike, Tara, Gunnar |
| `SI-RCA` | catch-all for remaining Siemens files |
| `_admin` | workstream: internal, internal-salesforce; title: Tune-In, Practice Team — **not written to any STATUS.md** |

The `program` field on brief-state items uses these same keys so `pending_by_program()` can group open act items alongside their governance STATUS.md.

See `docs/cross-repo-ops.md` for the full STATUS.md anatomy and cross-repo ops guide.

## Backup & restore (new laptop)

`bin/backup_state.py` writes one-way snapshots to `<BACKUP_DIR or $DRIVE_BASE/_state-backup>/<machine>/<YYYYMMDDTHHMMSSZ>/`. It runs after every `bin/analyze.sh` tick (bounded to 2 min, never changes the script's exit status), once at `python -m analyzer ui` start (background thread), and on demand from the Settings page ("Back up state now", forced) or the CLI. Unforced runs are throttled: skipped when the latest snapshot is under 6h old (`--min-interval-hours`) or the content hashes are unchanged. Retention: everything from the last 24h plus the newest snapshot per UTC day for 30 days (`--keep-daily`). A missing Drive mount is a skip (exit 0), not an error. Stdout is one counts-only line.

**Backed up** (each only if present): `state/*.json` from `STATE_DIR` (brief-state, speaker-queue, speaker-memory, program-overrides, alerts; not `corpus-snapshot-*`, `speaker-eval-*`, `*.bak*`, `*backup*`, `*.corrupt-*`), `manifest/.processed.json`, `config/prog_order.json`, `config/env.redacted` (the `.env`, read as utf-8-sig, with values blanked for any key whose name contains `API_KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `CREDENTIAL`, `HEADERS`, `PRIVATE`, `AUTH` or `URL`, or ends in `_KEY` but not `_PROMPT_KEY`; `export` and quoted keys are handled, multi-line quoted values are dropped, and a comment line loses everything after a secret-named `KEY=`/`KEY:`), `claude/CLAUDE.md` + `claude/commands/*.md` (the morning-brief workflow lives only there), `launchd/com.bradgross.*.plist` and `*.plist.disabled` (parsed with `plistlib`; secret-named `EnvironmentVariables` values blanked, `PATH`/`CLAUDE_BIN` etc. kept; a plist that won't parse is skipped and counted as unreadable, never copied verbatim). Each snapshot carries a `MANIFEST.json` (path, bytes, sha256, json_ok). The snapshots contain names and transcript snippets (speaker queue/memory): keep the folder private to Brad.

**Deliberately not backed up** (secrets, cheap to re-create):
- `ANTHROPIC_API_KEY` value (blanked in `env.redacted`): re-enter it in `.env`. The same goes for `SHARED_FOLDER_URL` and any other `*_URL` / `*_HEADERS` / `*AUTH*` value: all are blanked in `env.redacted` (and in the plists' `EnvironmentVariables`) and must be re-entered on restore.
- Google OAuth (`google-credentials.json`, `google-token.json`): re-run `python -m analyzer.drive_client`; only needed for `.gdoc` intake.
- Plaud token (`~/.plaud/tokens.json`): log in with the Plaud CLI again.

**Restore order on the new machine:**
1. Clone the repo, create the venv (`~/.venvs/transcript-analyzer`), `pip install -r requirements.txt`, install Drive and let `Workcall` sync.
2. Create `~/.config/transcript-analyzer/.env` with at least `DRIVE_BASE` (and `BACKUP_MACHINE_ID` if the hostname changed), so the tool can find the backups.
3. `python bin/backup_state.py --list`, then `python bin/backup_state.py --restore latest` (dry run: `would restore` / `exists (differs)` / `exists (identical)` per file), then add `--apply`. Existing differing files are skipped unless `--force-overwrite`, which first moves the old file to `<name>.pre-restore-<stamp>`. The dry run lists `launchd/` and `claude/` files in a separate "review before apply" group (they replace launchd config and your Claude instructions); they are still restored by `--apply`. Restore only writes `com.bradgross.*.plist(.disabled)`, `claude/CLAUDE.md` and `claude/commands/*.md`; anything else in a manifest aborts the restore. Use `--machine <old-id>` to restore another machine's snapshot. The manifest is restored to `CONFIG.manifest_path`, so set `MANIFEST_PATH` first if it isn't the repo default.
4. `config/env.redacted` is written to `~/.config/transcript-analyzer/.env.restored`, never over `.env`: fill in the blanked secrets, compare with your `.env`, then move it into place.
5. Re-run `python -m analyzer.drive_client` (if `.gdoc` intake is used) and log in to Plaud.
6. Re-bootstrap launchd: `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.bradgross.transcript-analyzer.plist` (and `…morning-brief.plist`). The plists hard-code absolute paths: check they match the new home/repo location first.

**`STATE_DIR` in Drive is optional and risky; recommended default is to leave it unset** and rely on the snapshots. Two machines writing one JSON through Drive produce conflict copies; Drive's File Provider returns EDEADLK to launchd-spawned readers for freshly synced files; and `bin/brief-state-hook.py` reads `brief-state.json` at every Claude Code session start. If you do use it, one folder per machine (`Workcall/_state/<machine>/`), never shared, and still never the repo.
