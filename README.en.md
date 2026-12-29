<p align="center">
  <a href="./README.md">简体中文</a> · <strong>English</strong>
</p>

<p align="center">
  <img src="./assets/readme/hero.png" width="100%" alt="agy-recall: Automatic archive snapshots, focused context recovery, idle wake-up guard, and book-style history lookup for Antigravity">
</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-C25934?style=flat-square" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B%20Stdlib-355C8C?style=flat-square" alt="Python 3.10+ Stdlib Only">
  <img src="https://img.shields.io/badge/Antigravity-CLI%20%26%20Desktop%202.0-1E252B?style=flat-square" alt="Antigravity CLI and Desktop 2.0">
  <a href="./.github/workflows/ci.yml"><img src="https://img.shields.io/badge/CI-Linux%20%7C%20macOS%20%7C%20Windows-4A7C59?style=flat-square" alt="Cross-platform CI"></a>
</p>

**agy-recall** is a zero-dependency memory hook and on-demand history lookup tool for Antigravity (`agy` CLI and Desktop 2.0). Whenever a session runs `/compact` or hits automatic 512K compaction, it saves a structured local snapshot, brings active code edits, confirmed decisions, and the task list into the new window, and lets you look up earlier details in the original session log. In the reproducible `v4.2.5` synthetic benchmark, the default `progressive` profile cuts heavy-coding handoff payload by **68.6%** (single-part `14.5 KB` delivery, 126 checks); across 3 consecutive compactions (126 turns) of a 3,724-step (`10.7 MB`) live session, every handoff landed in 1 part (`34.5–36.0 KB`) with 0 duplicate triggers, 0 errors, and **95.7%–97.7%** active-streak cache hit rates.

> [**v4.2.5**](CHANGELOG.md#425---2026-12-28) improves worker identity, tool result matching and fork recovery, and speeds up legacy log verification during upgrades. No configuration changes are required.

## Why agy-recall?

Out of the box, Antigravity's compaction keeps only the ~10 latest prompts and a rough summary—dropping edited line numbers, command exit codes, confirmed answers, subagent findings, session `task.md` checklists, and context from before a `/fork`. Dumping every old file back in full is no better: stale docs quickly eat up the fresh window.

| What Matters | Native `/compact` / Auto-Compaction | With `agy-recall` |
| :--- | :--- | :--- |
| **What survives `/compact`** | High-level summary only; edited line ranges, decisions, and background task results vanish | The local snapshot stores structured state, the original transcript retains step-level history, and live disk files supply workspace and skill bodies |
| **Long docs & older edits** | Previously read line ranges are forgotten, triggering repeat full-file reads | Recent edits keep exact line numbers and the latest active skill stays inline; read-only docs, skills unused for `> 80` steps, and edits older than `80` steps fold into a **compact index & read/unread line map** |
| **Looking up older details** | Folded steps and multi-kilobyte stacktraces cannot be retrieved intact | Flip back like a book: `--list` for the table of contents, `--select` for sections, `--expand` for step ranges, `--step` to page through giant logs intact, and `--search` for errors |
| **Idle wake-ups & everyday overhead** | Idle notices can trigger unnecessary rereads | The hook checks both logs and pending messages in-process. Uncertain turns pass through. No daemon or extra tool definitions. |

## 30-Second Install & Quick Start

### 1. Install in Three Lines

Uses only the Python 3.10+ standard library—zero third-party packages—on Windows, macOS, and Linux:

```bash
git clone https://github.com/Chekhovin/agy-recall.git
cd agy-recall
python install.py
```

`install.py` copies `agy_recall.py` to `~/.gemini/config/hooks/agy_recall.py` and merges its entry into `~/.gemini/config/hooks.json` without touching your other hooks (automatically cleaning up any legacy hook entry, live immediately with no restart required).

Run a health check or uninstall anytime:

```bash
python install.py --check
python install.py --uninstall
```

`--check` runs the `PreInvocation` command from the configuration directory with the timeout registered in `hooks.json`. It sends `{}` and expects `{}` with exit code `0`.

<details>
<summary>Manual <code>~/.gemini/config/hooks.json</code> setup (without installer)</summary>

Copy `agy_recall.py` to `~/.gemini/config/hooks/agy_recall.py` and merge this block into `~/.gemini/config/hooks.json` (replace `python` with `python3` on macOS / Linux if needed):

```json
{
  "agy-recall": {
    "enabled": true,
    "PreInvocation": [
      {
        "type": "command",
        "command": "python -X utf8 ./hooks/agy_recall.py",
        "timeout": 10
      }
    ]
  }
}
```
</details>

### 2. What Happens Automatically

Once installed, `agy-recall` works quietly across every workspace with zero setup:

- **Snapshots and focused recovery**. Once the logs agree and the snapshot and state are saved, the card (`Ctrl+O`) highlights recent edits, background results, subagent replies, confirmed decisions and `task.md`. Questions and writes require a matching `DONE` result. Named replies can arrive across turns or checkpoints. Anonymous replies match in order only within one unambiguous batch. Even if both batches lack IDs, late results cannot confirm a later question or write. Damaged records interrupt positional matching. Overlapping calls sharing an ID or conflicting ID fields within a record cannot confirm results. Numeric ID `0` is not anonymous. Parallel subagent launches bind roles to matching successful replies, not to arrival order. Worker UUIDs are case-insensitive. A late creation receipt supplies missing identity details without erasing an earlier report. Message and Swarm membership updates require confirmation. When a member name is retried, stale receipts cannot override the newer request.
- **Read coverage**. Replay checks available read output line by line against the current file, recognizing literal numeric headings such as `2026:` when they match the file and preserving leading blank lines in plain text and empty numbered lines such as `2:`. Inferred ranges outside the requested lines do not count. Failed or pending writes do not clear read ranges. Mismatches do not count as reads, and appends do not extend a historical read. Older logs with only a valid window header retain the reported range but cannot verify its former contents. File and skill excerpts come from live disk, not historical file backups. Oversized line numbers do not interrupt recovery of later steps. Invalid explicit bounds cannot authorize read coverage. Both replay paths accept double-quoted file paths.
- **Three preset modes via `AGY_RECALL_PROFILE`**:
  - `progressive` (**default**): Keeps up to 3 recently edited files and 10 dialogue turns inline. One active skill touched within 15 steps has a reserved inline slot capped at `3,500 B` within the shared `7,500 B` budget for skills and Brain artifacts. Additional tiny recent skills may stay inline when indexing saves less than `1,000 B` and budget remains.
  - `balanced`: Keeps more recent small files and recent small skills inline, folding only large (`> 400` lines / `> 12 KB`) or long-untouched items into the index;
  - `full`: Classic full-inline mode, ready as a one-variable fallback anytime.
- **High-water reminder**. Main conversations get at most one reminder per cycle (default: `450,000` tokens). Explicit roles take priority. Otherwise the hook checks up to 128 KiB of the log head, checkpoint evidence and verified prior snapshots. Worker identity is verified separately from card delivery. A temporary rollback of the compact log alone does not erase identity still verified by the full log. A user turn after a model reply is insufficient by itself. Uncertain roles trigger neither reminders nor termination. Disable with `AGY_RECALL_NUDGE=0` or adjust with `AGY_RECALL_HIGH_WATER=460000`.
- **Idle wake-up guard**. Only main turns with `invocationNum == 0` qualify. Conflicting root IDs in the host and request let the turn through without counting an observation or sending a reminder. A conflict alone does not establish a worker role. The card never treats self-messages or Swarm broadcasts as parent assignments. The hook checks the compact transcript and the Antigravity `2.38+` pending queue, then compares the full transcript tail before blocking or counting an observation. `observe` counts only turns that would be blocked and simulates cooldown without delaying a real block after switching back to `block`. New input, a task completion, inconsistent logs or a failed cooldown write lets the turn through. Configure `AGY_RECALL_IDLE_GUARD=block|observe|off` (default `block`) and `AGY_RECALL_IDLE_COOLDOWN_SEC=300`. Self UUIDs are compared case-insensitively. An explicit parent ID restricts assignments to that sender even after step 5. Conflicting parent IDs do not authorize an assignment. A verified parent ID can carry across checkpoints. A quoted heading does not establish worker identity, and a confirmed checkpoint withdrawal clears the old role.

### 3. Look Up Earlier History Like a Book

The recovery card includes lookup commands for the current conversation, with `/fork` ancestry and optional `--format json`. Replace `7739f9f1` with a full ID or unique prefix. Ambiguous prefixes no longer pick the newest conversation. Use a full ID or replace `--cid` with `--transcript <full-log-path>` if multiple matches remain.

```bash
# 1. Browse the table of contents: see saved sections, file entries, item counts, and sizes
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --list --depth 2

# 2. Read specific sections in one go (add --capture-sha256 to pin an exact snapshot hash)
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --select /subagents/0 --select /decisions/0

# 3. Open exact step ranges across the session and any /fork parent branches
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --expand 10-15,42,60-65

# 4. Page through a giant single step without losing a single byte
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --step 84 --offset 0 --page-bytes 12000

# 5. Search history by keyword or regex (filter with --errors-only or --type USER|ASSISTANT|TOOL|SUBAGENT)
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --search "AssertionError" --errors-only --order oldest
```

`--type TOOL` and `--expand` include background completions whose sender matches the task ID. `--errors-only` finds nonzero exits in command headers with LF, CRLF or no final newline. `--expand` retains failures even with no output body. A line that looks like an exit code stays literal when matched to a file read, question or other non-command tool. Unmatched legacy results still use command headers. Malformed tool fields do not prevent later lookups, and `--step` preserves the raw content. With or without a snapshot, `/tool_arcs` considers ordinary results from the last 10 steps, excluding successful read-only results. It combines them with background completions, keeps the latest 8 closed entries and lists all running jobs separately. `--type SUBAGENT` excludes ordinary notices, task completions, self-messages and Swarm broadcasts. Invalid fields are isolated from valid arguments. Unmatched results retain their output without borrowing a nearby call signature. When every possible match is a read, ambiguous successes neither inject file bodies nor confirm coverage. The in-flight list excludes completed calls. Ambiguity in one batch does not hide later independent calls.

`--page-bytes` limits UTF-8 content per page. `--max-output-bytes` covers the whole response, including metadata, escaping and the final newline. Continue from `next_offset` rather than adding the requested page size. If metadata or the next complete character cannot fit, the command exits nonzero; increase the corresponding limit.

## How It Works

<p align="center">
  <img src="./assets/readme/workflow.svg" width="100%" alt="agy-recall workflow: verify the compact log, save a snapshot after compaction, and look up details on demand">
</p>

1. **Verify history**. The hook uses the top-level `step_index` to check freshness, regardless of field order. It skips malformed history lines but includes their raw bytes in the checkpoint prefix check. Repaired or backfilled steps trigger revalidation. Pinning a stale digest returns an error. If only JSON key order, whitespace, escaping or line endings changed, a matching normalized history digest refreshes the snapshot without resending the card. New snapshots also verify the checkpoint itself and the inherited ranges of `/fork` ancestors. Later appends to the parent do not invalidate the child snapshot. Warm turns check inherited bytes without parsing the appended parent tail. Temporary truncation or loss of the parent preserves the last complete snapshot. A newly available full log takes priority over its compact fallback. The hook and CLI keep the verified parent chain rather than switching to a longer competing log. Explicit parent records can correct earlier inferences. Switching back to the full log does not resend a card if the inherited content is identical.
2. **Save a snapshot, then build the handoff**. `agy-recall` stitches together `/fork` parent history and writes `recall_capture_cp<N>.json` with a SHA-256 digest. It keeps the last 3 snapshots, including the current one even after a rewind. By default, lookups walk the checkpoints in the full log backwards to find the latest available snapshot, regardless of file modification time or a pending state write. Each snapshot stores the user request timeline, decisions, subagent summaries, file and skill metadata and outlines, the episode directory, up to 8 recent closed tool arcs with up to `8,000 B` of output each, and all identifiable running background tasks. The handoff puts lookup commands at the top of Part 1 and keeps each part within `43 KB`.
3. **Look up details at the source**. Use `--list` and `--select` for the structured snapshot. Use `--expand` or `--search` to locate raw history in `transcript_full.jsonl`, and `--step` to read exact steps and page through giant stack traces losslessly. Use `read_file` to read full workspace files and skills from live disk.

## Real-World Results & Benchmarks

### Live Multi-Compaction Session (v4.2.5, 2026-12-28 – 12-29, 1 × 3,724-Step Session / 3 Cycles)

Measured across 3 consecutive `v4.2.5` (`result_matching_revision = 5`) compactions on one real 3,724-step (`10.73 MB`) market-analysis session using the default `progressive` profile (`126` post-recovery turns total). Scope note: this non-coding session had `0` recently edited code files mounted (`mounted_file_count = 0`), so code-range re-read avoidance is not measured here, and no host idle wake-up notices occurred (`idle_guard` unexercised). The few `<80%` turns were post-compaction cold starts and multi-hour idle TTL expirations:

| Compaction Cycle (Date) | Pre → Post Recovery (512K Share / Freed) | Snapshot / Handoff (Parts) | Post Turns | Steady / All Cache Hit (Best `>=80%` Streak) | CLI Lookups | Nudges / Dup / Err |
| :--- | :--- | :--- | ---: | :--- | :--- | :--- |
| **`cp=2984`** (12-28) | `425,542` → **`82,838`** (`15.8%` / `−80.5%`) | `230.9 KB` / **`34,470 B` (1p)** | `46` | **`92.71%`** / `92.14%` (`20` turns `97.47%`) | `0` | `1` / `0` / `0` |
| **`cp=3273`** (12-28) | `473,560` → **`78,517`** (`15.0%` / `−83.4%`) | `251.3 KB` / **`35,381 B` (1p)** | `53` | **`91.90%`** / `91.43%` (`29` turns `97.72%`) | `0` | `1` / `0` / `0` |
| **`cp=3596`** (12-29) | `491,207` → **`72,077`** (`13.7%` / `−85.3%`) | `270.9 KB` / **`36,045 B` (1p)** | `27` | **`90.30%`** / `88.90%` (`25` turns `95.72%`) | **`4`** (`--list`/`--select`/`--expand`) | `0` (at `258K`) / `0` / `0` |

### Historical Live 512K Coding Session Reference (v4.0.2, 2026-11-27, 1 × 861-Step Session)

The figures below come from a single historical **`v4.0.2` (`2026-11-27`, `balanced` profile)** session (multi-agent coding session, 861 steps total, `2.33 MB` log, auto-compacted at `step=585` upon reaching `513,436 tokens`). They are **not** new `v4.2.5` live measurements; fresh `v4.2.5` live results will be added under the same methodology once collected:

| What Was Measured | Historical Reference (v4.0.2 · 2026-11-27 · 861 Steps @ Step 585) | Observed Outcome |
| :--- | :--- | :--- |
| **Window space saved** | `513,436 tokens` → **`61,810 tokens` after recovery** (**`12.1%`** of the 512K window); `81,453 B` saved locally, delivered cleanly in 2 parts (`41,034 B` + `20,915 B`) | **`88.0%` of the window freed** with zero truncation |
| **No repeat file re-reads** | Across **39** post-compaction `read_file` calls, **`0` repeat reads** of already-restored line ranges (only read the unmounted middle lines `65–160` once) | **Zero wasted file-read round-trips** |
| **Looking up old details later** | Nearly 200 steps after compaction, one `--search` call pinpointed pre-compaction env definitions from `step=581/584` | **Instant recall across compaction boundaries** |
| **Stability & prompt cache** | Fired once with 0 duplicate triggers or errors across 77 later turns; **`96.22%`** cache hit rate over 77 post-recovery turns (**`96.01%`** across all 78 turns, peaking at **`99.19%`** across 46 straight turns) | **Fires once cleanly without thrashing cache** |

### Reproducible Local Benchmark (v4.2.5, 2026-12-28)

`benchmarks/replay_bench.py` runs four synthetic scenarios in isolated directories. The table reports median build times from five runs on Python 3.15.3 / Windows. The live sessions above are single-environment observations, not a prediction of cache hit rates.

| Scenario | `full` | `balanced` | `progressive` (default) | `progressive` vs `full` | `progressive` Build (ms) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **1. Heavy coding + 4,600-line manual + old skill** | 46,086 B (2p) | 34,486 B (1p) | **14,474 B (1p)** | **−68.6%** | 8.0 ms |
| **2. Short session (tiny files kept directly inline)** | 2,844 B (1p) | 2,848 B (1p) | **2,851 B (1p)** | +0.2% | 1.5 ms |
| **3. Subagent auditing `node_modules`** | 5,526 B (1p) | 5,530 B (1p) | **2,837 B (1p)** | **−48.7%** | 1.6 ms |
| **4. 28 KB stacktrace + lossless paged lookup** | 4,809 B (1p) | 4,813 B (1p) | **4,816 B (1p)** | +0.1% | 1.5 ms |

- In Scenario 4, `--step` reconstructed the complete **28,838 B** error step across **3 pages** and verified both the bytes and the SHA-256 digest against the fixture.
- Each run starts without a snapshot, and build time includes writing it for every profile. The byte counts measure the UTF-8 text injected into the host. Follow-up lookups and model calls add their own time and token cost. Scenario 2 keeps tiny files inline. In Scenarios 1 and 3, the default `progressive` profile delivers the handoff in one part.
- **Pending calls**: Searching for a user message at the end of the log took 2.32, 4.40, 8.73 and 18.02 ms with 500, 1,000, 2,000 and 4,000 outstanding calls. With 4,000 calls, immediate and reverse-order replies took 26.86 and 29.98 ms respectively.
- **Forked session**: With 10,000 parent steps (4,148,547 B), median warm child turns took 3.60 ms with a static parent, 3.79 ms while appending about 95 KB per turn and 3.71 ms once appends stopped. Checking inherited bytes detects changes even when length and modification time stay the same, so cost still scales with inherited bytes. Timings exclude fixture setup, parent writes and Python startup and vary by machine.
- **Legacy migration**: After reformatting 32,000 calls (31,733,096 B), median legacy prefix verification took 648.34 ms. This measures verification only, not the entire hook.

```bash
python -X utf8 benchmarks/replay_bench.py --iterations 5
```

## Limitations & Timing

- Antigravity has no separate post-compaction hook. After manual `/compact`, the recovery card usually arrives with your next message. During mid-turn auto-compaction, the host runs the hook before writing the checkpoint, so the model initially sees the built-in summary. Once the matching checkpoint appears in the full transcript, the next tool step or follow-up delivers the card.
- **Concurrency and retries**. A busy `recall_state.lock` returns `{}`. Snapshot or state write failures defer delivery. Pending work binds compact history, steps seen only in the full log throughout the wait and inherited history. A previously observed step that temporarily disappears prevents acknowledgement. Numeric and string IDs and equivalent receipt ID aliases compare consistently. A damaged line can explain a missing step, never a missing checkpoint or a conflicting valid step. After a failed initial state commit, retries beyond 8 steps require a saved `recall_state.retry` and verified snapshot, session, checkpoint and history.
- **Upgrades**. Older snapshots remain readable. When a normalized digest is unavailable, the hook tries common legacy JSONL layouts, including mixed field orders within a batch. A single pass checks both LF and CRLF for common formats. Other layouts are filtered by byte count, with a four-second budget for the fallback scan. Only an exact prefix digest match establishes equivalence before refreshing a snapshot. Without proof or a delivery marker, a possible repeat is preferable to silently losing a changed plan. Snapshots using older tool matching rules replay at the next compaction.
- **Fail-open behavior**. If the hook catches an exception it returns `{}` and exits normally. No output or exit status can be guaranteed if the host forcibly stops the process.

## Acknowledgments

- Log tail scanning, `/fork` branch stitching, and multi-part UTF-8 splitting build on **[Antigravity CLI Post-Compact Rehydration & Cross-`/fork` Lineage](https://agy-rehydrate.pages.dev/)**.
- Snapshot-first storage, book-style lookup (`--list` / `--select` / `--step`), keeping tiny files inline when indexing wouldn't save space, and reporting small-session counterexamples draw from **[LoopX Context Delivery ("Agent 读上下文，也需要一套“查书”的方法")](https://loopx-project.github.io/loopx/blog/zh/context-delivery/)**.
- Handoff instructions that prevent redoing finished work draw from OpenAI Codex CLI's `Compaction / Handoff Prompt`.
- Phase-grouped history outlines, high-water nudges, and step-range expansion draw from **[cortexkit/magic-context](https://github.com/cortexkit/magic-context)**.
- In-process host idle wake-up guard (dual-source verification over trailing transcript steps and `messages/undelivered`, spin cooldown, and `terminationBehavior: "terminate"`) was inspired by **[zou172866/Antigravity-agy-dart](https://github.com/zou172866/Antigravity-agy-dart)** (MIT License) and implemented independently in zero-dependency Python stdlib.

## Contributing & License

Profile budget constants, host protocol invariants, test suites, and benchmark details live in [CONTRIBUTING.md](./CONTRIBUTING.md); release history lives in [CHANGELOG.md](./CHANGELOG.md). Released under the [MIT License](./LICENSE).
