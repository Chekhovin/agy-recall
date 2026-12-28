# Changelog

All notable changes to **agy-recall** are documented in this file.

## [4.2.5] - 2026-12-28

### Fixed
- **Session identity**: Preserve verified worker assignments through temporary log rollbacks and snapshot rewrites. A quoted assignment heading cannot establish worker identity.
- **Tool results**: Do not treat command output as a user's answer when a batch is damaged or IDs conflict. Keep independent calls visible and prevent late receipts from overriding newer Swarm requests.
- **Checkpoint recovery**: Track newly observed steps while waiting for both logs. Recheck missing or changed history before acknowledging delivery.
- **Forks**: The hook and CLI now agree on parent selection. Explicit lineage can correct an earlier inference. Switching from compact to full history no longer resends a card for identical inherited content.
- **Upgrades**: Recognize more legacy batches with mixed tool field orders. If history cannot be verified, prefer a possible repeat over silently dropping an edit.

### Performance
- Verify common legacy LF and CRLF layouts in one pass. Filter alternative layouts by byte count and limit the fallback scan. Warm fork checks verify inherited bytes without parsing new parent steps.

### Verification and compatibility
- Added 55 regression, compatibility and performance checks since v4.2.4, bringing the suite to 126. Benchmarks now cover forked sessions and migration of 32,000 calls.
- Python 3.10+ standard library only. No configuration changes required. Older snapshots remain readable; older result-matching metadata triggers replay at the next compaction.

## [4.2.4] - 2026-12-28

### Fixed
- **Session identity**: Long model replies no longer authorize main-session reminders or idle termination. Conflicting root IDs no longer promote self-messages or Swarm broadcasts to parent instructions.
- **Tool replies and reads**: Avoid assigning overlapping anonymous replies to later questions or edits. Reject read ranges outside the requested lines.
- **Checkpoint recovery**: Bind pending checkpoints to the history that produced them. Preserve genuine plan changes when both logs are rewritten, and save verified migration evidence before replacing a legacy snapshot.
- **Archive queries**: Follow transcript order when the newest snapshot is missing, isolate malformed tool fields, and apply the same tool history selection rules with or without a snapshot.

### Performance
- Index outstanding calls by ID instead of rescanning the backlog on each batch. The replay benchmark now measures user-only searches with 500 to 4,000 outstanding calls and a 4,000-call completed control.

### Verification and compatibility
- Added 10 functional and compatibility regression tests and one performance regression test, bringing the suite to 71 checks.
- Python 3.10+ standard library only. Existing snapshots remain readable. Older result-matching metadata triggers a replay on the next compaction. No configuration changes required.

## [4.2.3] - 2026-12-27

### Fixed
- **Tool replies**: Do not confirm answers or writes from ambiguous replies across batches or from overlapping calls that reuse an ID.
- **Delivery**: Verify normalized history before retrying a failed first state write after 8 steps. Read the top-level step index regardless of JSON field order or body length.
- **Session identity**: Let conflicting root IDs pass through the idle guard without blocking or counting. Keep long initial prompts from misclassifying main sessions as workers.
- **Read coverage and archive queries**: Preserve literal numeric headings and command-like text from identified non-command tools. Track background task completions and restarts in archive lookups even without saved snapshots.

### Recovery and compatibility
- Skip malformed history rows while keeping their bytes in the checkpoint prefix check so repaired rows invalidate stale snapshots.
- Prefer the snapshot for the latest full-log checkpoint when a state write lags behind snapshot publication.
- Compare verified legacy captures during upgrades to avoid duplicate cards after JSON reformatting. Replay snapshots missing current tool-matching metadata at the next compaction.

### Verification
- Added 9 regression and 3 recovery compatibility tests, bringing the functional suite to 60 checks. Python 3.10+ standard library only. No configuration changes required.

## [4.2.2] - 2026-12-27

### Fixed
- **Tool results**: Reject ambiguous anonymous replies in mixed batches. Match delayed named replies across turns and checkpoints without discarding newer edits or reads.
- **Read coverage**: Preserve leading blank lines and empty numbered lines when comparing read output with disk.
- **Checkpoint history**: Check the actual checkpoint boundary to detect backfilled steps. Keep the current snapshot after a rewind and prefer it in archive lookups.
- **Delivery**: Retry a failed first state write beyond the freshness window when the saved retry digest still matches. Refresh snapshots without resending cards for equivalent JSON rewrites.
- **Reminders and idle guard**: Recognize main sessions after long startup sequences. Confirm the full transcript and simulate cooldown before counting observations, without delaying real blocks.
- **Archive CLI**: Detect nonzero exits with CRLF, LF or no final newline. Keep failed commands visible in `--expand` even when they produce no output.

### Verification and compatibility
- Added 11 regression tests for 11 fixes, bringing the functional suite to 48 checks.
- Python 3.10+ standard library only. Existing captures remain readable. At the next compaction, snapshots missing the new history digest or awaiting relevant tool replies are replayed from the original log.

## [4.2.1] - 2026-12-27

### Fixed
- **Decisions and edits**: Match tool results by call ID and only record confirmed answers and successful writes. Failed or pending edits no longer clear read coverage.
- **Read coverage**: Compare historical bodies with current lines so a rewrite or append before first replay does not silently mark new content as read.
- **Idle guard and reminders**: Check the full transcript tail before terminating an idle wake-up. Allow the turn if the cooldown cannot be saved. Honor explicit worker identity when deciding whether to send a high-water reminder.
- **Checkpoint recovery**: Defer delivery on write failure, retry incomplete captures, and rebuild snapshots after history changes at the same checkpoint. A nonblocking per-conversation lock prevents concurrent duplicate delivery.
- **Archive CLI**: Classify background completions and errors consistently, enforce UTF-8 page and output budgets, and reject ambiguous conversation prefixes instead of choosing a session silently.

### Verification and compatibility
- Added 11 regression groups covering 12 defects, bringing the functional suite to 37 checks.
- Python 3.10+ standard library only. Existing captures remain readable. Snapshots without result-confirmation metadata are replayed from the original logs at the next compaction.
- For ambiguous IDs, use the full conversation ID or `--transcript`. If a page cannot fit its metadata or next UTF-8 character, increase the reported byte limit.

## [4.2.0] - 2026-12-11

### Added
- **In-Process Host Idle Wake-Up Guard (`PreInvocation`, 0 extra hook process, 0 cold-start tokens)**:
  - Detects pure host idle wake-up notices (`[Notice] The conversation has been idle for Xm with background tasks or subagents still running...`) on `invocationNum == 0` turns in primary sessions and short-circuits them with `{"terminationBehavior": "terminate"}` to avoid wasting full-context reads while background commands or subagents wait.
  - Dual-source verification across both the trailing `transcript.jsonl` window (with `40ms` / `80ms` flush-gap rechecks) and the Antigravity `2.38+` `.system_generated/messages/undelivered/` queue (with double-snapshot TOCTOU validation).
  - Strictly fail-open: new user prompts (`lastUserInput` mismatch or missing), mixed traffic (background task completion or subagent messages), subagent/Swarm sessions, non-zero `invocationNum`, malformed/gapped steps, and incomplete flushes always pass through untouched.
  - Built-in spin-cooldown protection (`300s` default) and persistent `idle_guard` counters in `recall_state.json` without overwriting existing compaction cursors (`last_rehydrated_checkpoint`, `checked_offset`, `sealed_cache`).
  - Configurable via `AGY_RECALL_IDLE_GUARD=block|observe|off` (default `block`) and `AGY_RECALL_IDLE_COOLDOWN_SEC=60..1800` (default `300`).
- **Expanded Regression Suite (26 checks)**: Added `test_idle_wakeup_guard_blocking_queue_and_fail_open` covering transcript-tail blocking, `messages/undelivered` queue blocking, cooldown bypass, carry-over vs new user prompt precedence, mixed task-completion pass-through, subagent exemption, `observe`/`off` modes, and compaction-state preservation.

## [4.1.4] - 2026-12-03

### Fixed
- Require `Showing lines X-Y of Z` headers to match the full first non-timestamp metadata line (with optional trailing parenthesized/bracketed notes), rejecting inline quoted headers and malformed or negative ranges instead of falling back to whole-file estimation.
- Reject `read_file` responses that contain only `Created At:` / `Completed At:` timestamps and whitespace.
- Unify `status in {"DONE", ""}` gating across both `build_rehydration` and `_find_or_synthesize_capture` so `CANCELLED` or non-complete tool outputs never record read coverage.
- Scope headerless `READ_FAILURE_RE` checks to the first non-timestamp payload line and recognize `Encountered error`, `Access is denied`, `IsADirectoryError:`, `Is a directory:`, and `[Errno N]` error prefixes while preserving unheadered numbered or source-code lines (e.g. `raise FileNotFoundError(path)`).

## [4.1.3] - 2026-12-03

### Fixed
- Match `read_file` window headers (`Showing lines X-Y of Z`) only on the first non-timestamp metadata line before checking `READ_FAILURE_RE`, preventing successful file reads whose body mentions phrases like `Permission denied` or `FileNotFoundError` from being discarded as failed reads (while still rejecting error results that quote a `Showing lines` line after an error header).

## [4.1.2] - 2026-12-03

### Fixed
- Wait for the matching checkpoint in the full transcript before sending the recovery card. Recheck cached offsets when the compact transcript is rewritten.
- Verify the entire checked compact-log prefix in a single pass before scanning appended rows. Remember fresh checkpoints while waiting for the full log and validate strictly bracketed recall markers against their referenced steps.
- Recover from malformed hook state and distinguish checkpoint recall markers from high-water nudges and quoted messages.
- Honor explicit `/fork` parents, validate cached ancestor paths, step boundaries, and timestamps, exclude disjoint workspaces, and preserve Windows UNC workspace URIs.
- Preserve background task state across compactions and match completion notices by exact task ID. Checkpoint captures keep up to 8 recent closed tool arcs with up to 8,000 B of output each, plus all open identifiable background tasks.
- Require a host restart notice to close active tasks and subagents. Update message and file-read state after successful tool results.
- Preserve all confirmed read ranges across compactions and keep appended or edited lines eligible for rereading. Use the most recent edit to determine modified-file recency.
- Report only complete numbered lines in mounted ranges. Preserve substantive replies when filtering wait clauses, balance clipped Markdown fences, and derive the episode cutoff from dialogue that survived filtering and budgeting.
- Find older retained captures by SHA-256 and preserve oversized lines when splitting the handoff into parts.
- Run the command and timeout registered in `hooks.json` during `install.py --check` and report configuration or execution failures.

### Changed
- Write capture schema v2. The next compaction automatically replays the transcript when the previous capture is v1 or an unversioned legacy inline `sealed_cache`, recovering task state and file coverage. Historical v1 captures remain readable with `--list` and `--select`.
- In `progressive`, reserve an inline slot for one active skill touched within 15 steps. Its excerpt is capped at 3,500 B within the shared 7,500 B budget. Additional tiny recent skills may stay inline when indexing saves less than 1,000 B.
- Distinguish the structured snapshot, original transcript, and live workspace files in the handoff and both READMEs.
- Include capture writes for every profile in the synthetic replay. The summary reports the default `progressive` profile's payload change versus `full` and its median build time. Paged recall is verified against the fixture bytes and SHA-256 digest.
- Check the synthetic benchmark results cell by cell across the two READMEs.

## [4.1.1] - 2026-12-01

### Changed
- **Hot Active Skill Exemption (`active_skill_step_gap = 15`, `max_active_inline_skills = 1`)**: In default `progressive` mode, the single most recently read `SKILL.md` / spec within 15 steps of the checkpoint now stays inline (capped by `single_skill_bytes = 3_500`), while older (`> 15` steps) or additional skills still fold into the compact outline index.
- **3 Active Modified-File Slots & Tighter Recency (`STALE_MOD_FILE_STEP_GAP = 80`)**: Expanded `progressive` modified-file capacity to handle 3-file edits (`max_mod_files: 2 -> 3`, `files_total_bytes: 6_500 -> 8_500`, `single_file_bytes: 3_500 -> 3_000`) while tightening modified-file staleness from `120` to `80` steps (matching skills).
- **Explicit Anti-Guessing Opening Protocol**: Updated `pinned_opening` rule #5 to explicitly instruct calling `read_file` or Recall CLI (`--list`, `--select`/`--expand`, `--step N --offset B`) for folded `Indexed Skills` or unread `Coverage Map` ranges.
- **Expanded Regression Suite**: Added the 11th isolated suite (`test_v411_active_skill_exemption_and_three_mod_files`) covering active-skill exemption, 3-file inline edits, `> 80`-step modified-file folding, and the updated opening protocol.

## [4.1.0] - 2026-12-01

### Changed
- **Default Profile Switched to Lean `progressive` (`DEFAULT_PROFILE = "progressive"`)**: Compacted sessions now default to single-chunk high-signal rehydration (`files_total_bytes = 6_500`, `single_file_bytes = 3_500`, `skill_index_bytes = 1_600`, `dialogue_total_bytes = 5_500`, `recent_verbatim_turns = 4`, `max_dialogue_turns = 10`, `episode_index_bytes = 2_600`). Set `AGY_RECALL_PROFILE=balanced` or `full` anytime to restore wider inline context.
- **Newest-First Episode Directory Trimming**: Episode index budget overflow now keeps the most recent episode compartments (`reversed(episodes)`) and inserts a leading truncation pointer instead of dropping recent history.

### Added
- **Skill & Modified-File Recency Windows (`STALE_SKILL_STEP_GAP = 80`, `STALE_MOD_FILE_STEP_GAP = 120`)**: Skills touched more than 80 steps before the checkpoint always fold into the capped skill outline index (even when `< 1 KB` or in `balanced` mode), and modified files older than 120 steps move into the **File Coverage Map** instead of consuming inline file budget.
- **Expanded Regression Suite**: Added the 10th isolated suite covering default `progressive` profile, background task completion & server restart closure, stale skill/modified-file recency folding, wait-filler filtering, and fence-safe heading downgrade.

### Fixed
- **False `(RUNNING)` Tool Arcs & Stale Subagents**: Parses `SYSTEM_MESSAGE` background task completion notices (`Task id "..." finished with result:`) to backfill exit codes and output onto open `RUNNING` tool arcs, and closes remaining `RUNNING` arcs / `Running` subagents on `server restart` notices.
- **Dialogue Filler & Heading Collision Cleanup**: Drops non-final toolless waiting-status chatter in Section 4 Dialogue (`WAIT_FILLER_RE`) and downgrades raw `#`–`###` Markdown headings outside fenced code blocks (`downgrade_md_headings`) so historical replies cannot hijack the `§1–§4` rehydration outline.

## [4.0.2] - 2026-11-27

### Fixed
- **Self-Sender Swarm Notice Filtering**: Skips `[Message]` system notices where `sender` equals the current session ID or carries `[swarm] new board message`, preventing self-referential pseudo-subagent entries in captures and projections.
- **Stale Read-Only Reference Folding (`STALE_REF_STEP_GAP = 200`)**: In `balanced` mode, read-only reference files touched more than 200 steps before the checkpoint automatically fold into the **Unread / Reference File Coverage Map** instead of consuming inline code budget (`full` mode keeps classic inline behavior).

## [4.0.1] - 2026-11-21

### Fixed
- **Python 3.10 Compatibility**: Removed a PEP 701 backslash-in-f-string expression in `_resolve_json_pointer()` so all 9 CI matrix jobs (Linux / macOS / Windows × Python 3.10 / 3.12 / 3.13) pass cleanly.

## [4.0.0] - 2026-11-21

### Added
- **Immutable Checkpoint Captures (`recall_capture_cp<N>.json` + SHA-256)**: Writes complete structured state snapshots before projecting the model view, replacing lossy multi-compaction `sealed_cache` truncation with digest-verified lossless continuity.
- **LoopX-Inspired Progressive Delivery Profiles (`AGY_RECALL_PROFILE=balanced|progressive|full`)**:
  - Default `balanced` profile keeps hot modified code, closed tool arcs, subagent conclusions, `ask_question` decisions, and `task.md` inline while folding giant read-only files (`> 400` lines / `> 12 KB`) into a compact **Unread / Reference File Coverage Map** (`read: [...] | unread: [...] | sha256:...`).
  - Shrink Guard keeps small files and small skills inline whenever indexing would not meaningfully reduce payload bytes.
  - Same-response exact deduplication folds long prompts already shown verbatim in Section 4 Dialogue.
- **Book-Style Lossless Recall CLI**:
  - `--list [POINTER] --depth N`: Structured TOC inspection (Markdown or `--format json`) with pointer types, counts, and UTF-8 sizes.
  - `--select POINTER` (repeatable) + `--capture-sha256`: Batch multi-pointer reads in a single CLI call with fail-closed digest verification.
  - Batch multi-range `--expand 10-15,42,60-65` across `/fork` ancestors.
  - True lossless byte-cursor pagination via `--step N --offset B --page-bytes P --max-output-bytes M` (eliminating the legacy 5 KB single-step clipping ceiling; enforces serialized UTF-8 output ceilings and emits runnable `next_command`).
  - Filtered `--search` supporting `--type`, `--errors-only`, `--order latest|oldest`, and `--format json`.
- **Subagent / Swarm & Tooling Awareness**: Detects subagent sessions (`0 USER_INPUT` / `# Parent Agent Messages`), suppresses invalid `/compact` nudges for subagents, restores Parent Agent briefs, segments worker episodes by phase, extracts `ask_question` user decisions and `swarm` worker additions, falls back to explicit `/node_modules/` reads when workspace slots are empty, and disambiguates colliding basenames (`pkg/index.js`).
- **Reproducible Synthetic Benchmark & CI**: Added `benchmarks/replay_bench.py`, expanded `tests/test_agy_recall.py` to 8 isolated suites, and added cross-platform GitHub Actions CI (`.github/workflows/ci.yml`).

### Fixed
- **Strict Marker Header Anchoring**: Eliminated false-positive marker matching when subagent replies quote `[AGY-RECALL` or `[POST-COMPACT REHYDRATION` (which previously dropped subagent reports or falsely marked checkpoints as already rehydrated).
- **Dynamic Safe Markdown Fences & Anchor-First Packing**: Prevents nested ```` ``` ```` blocks inside `SKILL.md` / Markdown files from breaking outer code fences; pins the handoff protocol and Recall CLI card in Part 1 while preserving the tail chunk if input exceeds `MAX_INJECT_STEPS`.
- **Line Number & Provenance Consistency**: Full-file excerpts now include exact `1:` line numbers and 12-char `sha256` digests, with improved non-boilerplate edit anchor localization and cross-platform CLI command rendering.

## [3.0.0] - 2026-11-16

### Added
- Initial public release of `agy-recall` v3: 1 ms incremental tail scan, 48 KiB multi-step UTF-8 packing, native `CHECKPOINT` user-request deduplication, cross-`/fork` lineage resolution (CLI `history.jsonl` + Desktop `conversation_summaries.db`), subagent report recovery, Brain root artifacts lane, `Episode` compartments, 450K high-water single-shot nudge, and `--expand` / `--search` CLI.
