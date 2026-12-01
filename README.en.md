<p align="center">
  <a href="./README.md">简体中文</a> · <strong>English</strong>
</p>

<p align="center">
  <img src="./assets/readme/hero.png" width="100%" alt="agy-recall v4: Immutable captures, progressive post-compaction rehydration, /fork lineage tracking, and book-style lossless archive recall for Antigravity">
</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-0EA5E9?style=flat-square" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B%20Stdlib-38BDF8?style=flat-square" alt="Python 3.10+ Stdlib Only">
  <img src="https://img.shields.io/badge/Antigravity-CLI%20%26%20Desktop%202.0-F59E0B?style=flat-square" alt="Antigravity CLI and Desktop 2.0">
  <a href="./.github/workflows/ci.yml"><img src="https://img.shields.io/badge/CI-Linux%20%7C%20macOS%20%7C%20Windows-10B981?style=flat-square" alt="Cross-platform CI"></a>
</p>

**agy-recall** is a zero-dependency global `PreInvocation` hook and book-style on-demand archive recall CLI for Antigravity (`agy` CLI and Desktop 2.0). After manual `/compact` or automatic 512K compaction, it first saves an immutable SHA-256 structured capture, then injects a high-signal opening view with unread file coverage maps alongside zero-overhead `--list` / `--select` / `--expand` / `--step` / `--search` recall commands. Verified in a real 512K auto-compacted 861-step coding session, it compressed active context down to **12.1%** of the window (`61.8K tokens`), achieved **0 redundant blind re-reads** across 39 post-compaction file reads, and sustained a **96.22%** post-rehydration Prompt Cache hit rate.

## What Problem Does It Solve?

When Antigravity compacts a session, the native `CHECKPOINT` retains only the ~10 most recent user prompts plus a high-level summary: modified code line ranges, command exit codes, confirmed `ask_question` decisions, subagent verification reports, session `task.md` checklists, and pre-`/fork` constraints all disappear. Conversely, dumping every historical file and distant reference document inline wastes context budget and crowds out active code.

| Dimension | Native `/compact` / Auto-Compaction | With `agy-recall` v4 (`v4.1.0`) |
| :--- | :--- | :--- |
| **Idle Turn Overhead** | 0 | **~1 ms byte-offset tail scan returning `{}`, zero prefix jitter (96%+ live cache hit rate)** |
| **48 KiB Host Limit & Fences** | Oversized injections truncate; nested code blocks break | **Anchor-first packing pins protocol & CLI in Part 1; default `progressive` stays compact in 1 chunk (`1–4` parts `<= 43 KB`)** |
| **Immutable Capture & Multi-CP** | Repeated summaries erode early constraints | Saves SHA-256 `recall_capture_cp<N>.json` for lossless multi-compaction and `/fork` continuity |
| **Giant / Stale Files, Skills & Recency** | Inspected ranges disappear; stale docs bloat opener | Hot modified code (`≤ 120` steps) carries line numbers + `sha256`; read-only refs, `> 80`-step skills & `> 120`-step edits fold into **coverage maps / index** |
| **Subagents, Bg Tasks, Swarm & Decisions** | Subagent bodies, async exits & decisions go stale | Closes async `Task id ... finished` and `server restart` arcs (zero fake `RUNNING`); filters self `[swarm]` noise & wait filler |
| **Deep & Giant-Step Recall** | Folded steps & >5 KB tracebacks cannot be read intact | **Book-style CLI**: `--list` TOC, batch `--select`/`--expand`, lossless byte-cursor `--step` & `--search` |

## Quick Install

Requires only the Python 3.10+ standard library—no third-party packages—on Windows, macOS, and Linux.

```bash
git clone https://github.com/Chekhovin/agy-recall.git
cd agy-recall
python install.py
```

`install.py` copies `agy_recall.py` to `~/.gemini/config/hooks/agy_recall.py` and non-destructively merges the `agy-recall` entry into `~/.gemini/config/hooks.json` while preserving your existing hooks (automatically migrating any legacy `post-compact-rehydrate` entry, active immediately without restarting Antigravity).

Verify health or uninstall anytime:

```bash
python install.py --check
python install.py --uninstall
```

<details>
<summary>Manual <code>~/.gemini/config/hooks.json</code> setup (without installer)</summary>

Copy `agy_recall.py` to `~/.gemini/config/hooks/agy_recall.py` and merge the following block into `~/.gemini/config/hooks.json` (use `python3` on macOS / Linux if needed):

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

## Usage & On-Demand Archive Recall

### Automatic Rehydration & Delivery Profiles

Once installed, `agy-recall` runs transparently across every workspace:

1. **Progressive Opening Injection**: On the next model invocation after `/compact` or auto-compaction, `agy-recall` injects `[AGY-RECALL v4 | checkpoint=N | profile=progressive | capture_sha256=...]`. Hot modified files (`≤ 120` steps, with exact line numbers and `sha256`), closed tool arcs (backfilling async background task `finished` results and `server restart` states), real subagent conclusions (filtering out self-sender `[swarm] new board message` notices), `ask_question` decisions, and `task.md` stay preserved. Read-only references, stale skills touched `> 80` steps before the checkpoint (`STALE_SKILL_STEP_GAP = 80`), and stale edits `> 120` steps old fold into exact `read / unread` coverage maps and compact outline indices (press `Ctrl+O` to inspect).
2. **Three Delivery Profiles (`AGY_RECALL_PROFILE`)**:
   - `progressive` (v4.1.0 default): High-signal single-chunk book-style opening keeping the 2 newest active edits and up to 10 cleaned dialogue entries inline (stripping toolless wait-status chatter and bare Markdown heading collisions) while indexing read-only refs and distant skills;
   - `balanced`: Wider inline budgets keeping active code, recent small files, and fresh small skills inline while folding giant (`> 400` lines / `> 12 KB`) or stale references/skills;
   - `full`: Classic v3-style eager inline mode for one-variable rollback.
3. **88% High-Water Single-Shot Nudge**: Tracks live tokens on `PLANNER_RESPONSE` and nudges main sessions at most once per cycle above `450,000` tokens (automatically muted in subagent sessions). Disable with `AGY_RECALL_NUDGE=0` or tune with `AGY_RECALL_HIGH_WATER=460000`.

### On-Demand Archive Recall CLI (Zero Resident Schema Tokens)

No persistent MCP server is registered, keeping idle tool-schema token tax at zero. Pinned at the top of Part 1, the Recall CLI card supplies copy-ready commands for the active session (accepting full IDs or 8-char prefixes across `/fork` ancestors, with optional `--format json`):

```bash
# 1. Unknown structure? Inspect the structured TOC (JSON Pointers, types, counts, byte sizes)
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --list --depth 2

# 2. Known pointers? Batch-select multiple sections in one call (optional --capture-sha256 digest pin)
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --select /subagents/0 --select /decisions/0

# 3. Batch-expand multiple step ranges across /fork ancestors
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --expand 10-15,42,60-65

# 4. 100% lossless byte-cursor paging for giant steps (emits next_command & eof; removes legacy 5 KB cap)
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --step 84 --offset 0 --page-bytes 12000

# 5. Filtered archive search (--type USER|ASSISTANT|TOOL|SUBAGENT, --errors-only, --order oldest)
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --search "AssertionError" --errors-only --order oldest
```

## How It Works

<p align="center">
  <img src="./assets/readme/workflow.svg" width="100%" alt="agy-recall v4 pipeline: 1ms tail scan, immutable SHA-256 capture, progressive opening with unread coverage map, anchor-first packing, and book-style CLI">
</p>

1. **Sub-Millisecond Incremental Tail Scan**: `recall_state.json` tracks byte offset and checkpoint state; idle turns `seek` only appended bytes and return `{}` in ~1 ms.
2. **Capture-First, Then Project**: On a new `CHECKPOINT`, `agy-recall` splices `/fork` ancestors (using CLI `history.jsonl` and Desktop read-only `conversation_summaries.db`), filters self-referential `[swarm] new board message` notices, writes an atomic SHA-256 verified `recall_capture_cp<N>.json`, and projects the profile-scoped opening view. Repeated compactions verify and extend the immutable capture without lossy drift.
3. **Recency Decay, Shrink Guard & Two-Layer Denoising**: Combines native `# User Requests` / `# Parent Agent Messages` delta folding with same-response exact references (preventing long prompts from repeating in §1 and §4). Stale skills (`> 80` steps, `STALE_SKILL_STEP_GAP`), stale edits (`> 120` steps, `STALE_MOD_FILE_STEP_GAP`), and stale read-only references (`> 200` steps, `STALE_REF_STEP_GAP`) fold into compact indices or the **Unread / Reference File Coverage Map**, while fresh tiny items stay inline under the `1,000 B` shrink guard; dialogue cleaning also strips toolless wait-status filler and downgrades bare `#`–`###` headings outside fenced code blocks.
4. **Anchor-First Packing & Fence Safety**: Embedded code blocks compute dynamic safe backtick fences so nested `SKILL.md` code blocks never break layout. Handoff rules and the Recall CLI card are pinned in Part 1 across `1–4` chunks (`<= 43 KB` each), trimming middle chunks only on extreme overflow so recovery commands and recent dialogue never drop.

## 512K Live Session Proof & Reproducible Benchmark

### Real-World 512K Auto-Compaction Verification (861 Steps @ CP585)

Evaluated end-to-end on a live 512K multi-agent session (861 steps total, 2.33 MB `transcript_full.jsonl`, auto-compacted at `step=585` upon reaching `513,436 tokens`):

| Verification Dimension | Live Measurement (861-Step Session @ `cp=585`) | Takeaway |
| :--- | :--- | :--- |
| **Immutable Capture & Dual-Chunk Injection** | `recall_capture_cp585.json` saved `81,453 B`; projected into `part=1/2` (`41,034 B`) + `part=2/2` (`20,915 B`, total `61,949 B`) | **Zero truncation** (both chunks `< 43 KB` ceiling) |
| **Context Window Reduction** | `513,436 tokens` → `33,683` cold start → **`61,810 tokens` with rehydration** (**`12.1%`** of 512K window) | **`88.0%` context reduction** with full working state |
| **Zero Redundant File Re-Reads** | Across **39** post-compaction `read_file` calls, **`0` redundant re-reads** of mounted line ranges (only read unmounted gap lines `65–160` on a partially inline file) | **Zero wasted file-read round-trips** |
| **Cross-Compaction CLI Recall** | A single `--search` call nearly 200 steps after compaction pinpointed pre-compaction environment definitions from `step=581/584` | **On-demand archive recall verified in production** |
| **Idempotency & Prompt Cache Hit Rate** | Injected once with 0 duplicate fires or errors across 77 subsequent turns; weighted Prompt Cache hit rate reached **`96.01%`** across all 78 post-compaction turns (**`96.22%`** across 77 post-rehydration turns, peaking at **`99.19%`** over 46 consecutive zero-rebuild turns, and **`97.64%`** excluding a single 48-minute idle TTL expiry) | **Fully idempotent with zero prefix thrashing** |

### Reproducible Synthetic Benchmark (replay_bench.py)

The repository also ships a zero-dependency synthetic benchmark `benchmarks/replay_bench.py` (runs in isolated temp directories without touching live logs). Measured on Python 3.14 / Windows (5-run median build time):

| Synthetic Scenario | `full` (v3-style) | `balanced` | `progressive` (v4.1 default) | `progressive` vs `full` | Build Time |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **1. Heavy Coding + 4.6k-Line Manual + Distant Skill** | 45,797 B (2p) | 34,212 B (1p) | **12,309 B (1p)** | **−73.1%** | 6.2 ms |
| **2. Tiny Session (Small-Payload Counterexample)** | 2,561 B (1p) | 2,579 B (1p) | **2,568 B (1p)** | +0.3% | 1.7 ms |
| **3. Subagent Auditing `node_modules` (Fallback)** | 5,304 B (1p) | 5,323 B (1p) | **2,616 B (1p)** | **−50.7%** | 1.8 ms |
| **4. Giant 28 KB Stacktrace + Lossless Cursor** | 4,585 B (1p) | 4,603 B (1p) | **4,592 B (1p)** | +0.2% | 1.6 ms |

- In Scenario 4, `--step` byte-cursor paging losslessly reconstructed **28,838 B** across **3 pages** with an exact SHA-256 match.
- **Measurement Scope Note**: The synthetic benchmark table measures injected hook payload bytes and local build latency only—not end-to-end model tokens. As Scenario 2 shows, progressive indexing provides no gain on tiny sessions (handled cleanly by the shrink guard), whereas in multi-turn coding sessions default `progressive` with recency decay and dialogue denoising shrinks rehydration to a lean single-chunk view.

```bash
python -X utf8 benchmarks/replay_bench.py --iterations 5
```

## Caveats & Timing Boundaries

- **Manual `/compact` vs. Mid-Turn Auto-Compaction**: Antigravity currently exposes no standalone `PostCompact` hook event. Manual `/compact` writes `CHECKPOINT` first so your next message receives **zero-lag** full rehydration; during mid-turn auto-compaction, the host runs `PreInvocation` before writing `CHECKPOINT` and immediately invokes the model once on the native summary, then full rehydration lands automatically on the next tool iteration or follow-up prompt.
- **Strict Fail-Open**: Any malformed log line, permission restriction, or unexpected exception falls back to `{}` with exit code `0` so your session never stalls.

## Credits & Inspiration

- Built upon **[Antigravity CLI Post-Compact Rehydration & Cross-`/fork` Lineage (AGY压缩后无损回水与跨 /fork 溯源方案)](https://agy-rehydrate.pages.dev/)**, which established the `PreInvocation` byte-offset tail scan, `/fork` ancestor splicing, and multi-step UTF-8 chunking foundation.
- v4 immutable captures, book-style progressive recall (`--list` / batch `--select` / byte-cursor paging), shrink guards, same-response references, and honest counterexample disclosure draw directly from **[LoopX Context Delivery ("Agent 读上下文，也需要一套“查书”的方法")](https://loopx-project.github.io/loopx/blog/zh/context-delivery/)**.
- Anti-duplication handoff framing draws from OpenAI Codex CLI's `Compaction / Handoff Prompt` contract.
- `Episode` compartment decay stubs, high-water nudging, and on-demand step expansion draw from **[cortexkit/magic-context](https://github.com/cortexkit/magic-context)**.

## Contributing

Delivery profile constants, `protojson` host constraints, test suites, and benchmark instructions live in [CONTRIBUTING.md](./CONTRIBUTING.md); release history lives in [CHANGELOG.md](./CHANGELOG.md).

## License

Released under the [MIT License](./LICENSE).
