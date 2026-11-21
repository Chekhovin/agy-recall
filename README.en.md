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

**agy-recall** is a zero-dependency global `PreInvocation` hook and book-style on-demand archive recall CLI for Antigravity (`agy` CLI and Desktop 2.0). After manual `/compact` or automatic 512K compaction, it first publishes an immutable SHA-256 structured capture, then delivers a compact required opening view with unread file coverage maps and zero-overhead `--list` / `--select` / batch `--expand` / byte-cursor `--step` recall commands.

## What Problem Does It Solve?

When Antigravity compacts a session, the native `CHECKPOINT` keeps only the ~10 most recent user prompts plus a high-level summary: active code ranges, command exit codes, confirmed `ask_question` decisions, subagent verification reports, session `task.md` artifacts, and pre-`/fork` constraints all vanish. Conversely, blindly dumping every touched file and long reference doc inline wastes context budget and still forces repeated reads.

| Dimension | Native `/compact` / Auto-Compaction | With `agy-recall` v4 |
| :--- | :--- | :--- |
| **Idle Turn Overhead** | 0 | **~1 ms byte-offset tail scan returning `{}`, 100% Prompt Cache hit** |
| **48 KiB Host Limit & Fences** | Oversized injections truncate; nested code blocks break | **Anchor-first packing pins protocol & CLI in Part 1; dynamic safe fences (`<= 43 KB`)** |
| **Immutable Capture & Multi-CP** | Repeated summaries erode early constraints | Saves SHA-256 `recall_capture_cp<N>.json` for lossless multi-compaction continuity |
| **Giant Docs & Active Code** | Inspected ranges disappear; large docs get re-scanned | Modified code carries exact line numbers + `sha256`; giant refs use **read/unread maps** |
| **Subagents, Swarm & Decisions** | Subagent bodies & Q&A decisions drop; worker blind spots | Restores subagents, `ask_question` decisions & parent briefs; mutes invalid nudges |
| **Deep & Giant-Step Recall** | Folded steps & >5 KB tracebacks cannot be read intact | **Book-style CLI**: `--list` TOC, batch `--select`/`--expand`, lossless byte-cursor `--step` |

## Quick Install

Requires only the Python 3.10+ standard library—no third-party packages—on Windows, macOS, and Linux.

```bash
git clone https://github.com/Chekhovin/agy-recall.git
cd agy-recall
python install.py
```

`install.py` copies `agy_recall.py` to `~/.gemini/config/hooks/agy_recall.py` and merges the `agy-recall` entry into `~/.gemini/config/hooks.json` without touching your other hooks (automatically migrating any legacy `post-compact-rehydrate` entry, active immediately without restarting Antigravity).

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

Once installed, `agy-recall` works transparently in every workspace:

1. **Progressive Opening Injection**: On the next model invocation after `/compact` or auto-compaction, `agy-recall` injects `[AGY-RECALL v4 | checkpoint=N | profile=balanced | capture_sha256=...]`. Hot modified files (with exact line numbers and `sha256`), closed error tool arcs, subagent conclusions, `ask_question` decisions, and `task.md` appear inline; giant read-only docs (`> 400` lines) degrade to exact `read / unread` line coverage maps (press `Ctrl+O` to inspect).
2. **Three Delivery Profiles (`AGY_RECALL_PROFILE`)**:
   - `balanced` (default): Keeps active working state inline while indexing giant read-only docs and distant large skills under a byte shrink guard;
   - `progressive`: Lean book-style opening for ultra-long multi-compaction sessions;
   - `full`: Classic v3-style eager inline mode for one-env rollback.
3. **88% High-Water Single-Shot Nudge**: Tracks live tokens on `PLANNER_RESPONSE` and nudges main sessions at most once per cycle above `450,000` tokens (automatically muted in subagent sessions). Disable with `AGY_RECALL_NUDGE=0` or tune with `AGY_RECALL_HIGH_WATER=460000`.

### On-Demand Archive Recall CLI (Zero Resident Schema Tokens)

No persistent MCP server is registered, keeping idle tool-schema overhead at zero. Inspired by LoopX's book-style context reading, the pinned Part 1 header supplies copy-ready commands (accepting full IDs or 8-char prefixes across `/fork` ancestors, with optional `--format json`):

```bash
# 1. Unknown structure? Inspect the structured TOC (pointers, types, byte sizes)
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --list --depth 2

# 2. Known pointers? Batch-select multiple sections in one call (optional --capture-sha256 pin)
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --select /subagents/0 --select /decisions/0

# 3. Batch-expand multiple step ranges across /fork ancestors
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --expand 10-15,42,60-65

# 4. 100% lossless byte-cursor paging for giant steps (emits next_command & eof; no 5 KB cap)
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --step 84 --offset 0 --page-bytes 12000

# 5. Filtered archive search (--type USER|ASSISTANT|TOOL|SUBAGENT, --errors-only, --order oldest)
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --search "AssertionError" --errors-only --order oldest
```

## How It Works

<p align="center">
  <img src="./assets/readme/workflow.svg" width="100%" alt="agy-recall v4 pipeline: 1ms tail scan, immutable SHA-256 capture, progressive opening with unread coverage map, anchor-first packing, and book-style CLI">
</p>

1. **Sub-Millisecond Incremental Tail Scan**: `recall_state.json` tracks byte offset and checkpoint state; idle turns `seek` only appended bytes and return `{}` in ~1 ms.
2. **Capture-First, Then Project**: On a new `CHECKPOINT`, `agy-recall` splices `/fork` ancestors (using CLI `history.jsonl` and Desktop read-only `conversation_summaries.db`), writes an atomic SHA-256 verified `recall_capture_cp<N>.json`, and derives the profile-scoped opening view. Repeated compactions verify and extend the immutable capture without lossy drift.
3. **Shrink Guard & Two-Layer Deduplication**: Combines native `# User Requests` / `# Parent Agent Messages` delta folding with same-response exact references (preventing long prompts from repeating in §1 and §4). Giant read-only docs become line coverage maps, while small files/skills stay inline whenever indexing would not meaningfully save bytes.
4. **Anchor-First Packing & Fence Safety**: Embedded code blocks compute dynamic safe backtick fences so nested `SKILL.md` code blocks never break layout. Handoff rules and the Recall CLI card are pinned in Part 1, and overflow trims middle chunks rather than dropping the recovery entry or recent dialogue.

## Reproducible Benchmark & Boundaries

The repository ships a zero-dependency synthetic benchmark `benchmarks/replay_bench.py` (runs in isolated temp directories without touching live logs). Measured on Python 3.14 / Windows (5-run median build time):

| Synthetic Scenario | `full` (v3-style) | `balanced` (v4 default) | `progressive` | `balanced` vs `full` | Build Time |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **1. Heavy Coding + 4.6k-Line Manual + Distant Skill** | 45,798 B (2p) | **34,213 B (1p)** | 20,313 B (1p) | **−25.3%** | 5.8 ms |
| **2. Tiny Session (Small-Payload Counterexample)** | 2,561 B (1p) | 2,579 B (1p) | 2,568 B (1p) | +0.7% | 1.4 ms |
| **3. Subagent Auditing `node_modules` (Fallback)** | 5,304 B (1p) | 5,323 B (1p) | 2,616 B (1p) | +0.4% | 1.4 ms |
| **4. Giant 28 KB Stacktrace + Lossless Cursor** | 4,585 B (1p) | 4,603 B (1p) | 4,592 B (1p) | +0.4% | 1.4 ms |

- In Scenario 4, `--step` byte-cursor paging losslessly reconstructed **28,838 B** across **3 pages** with an exact SHA-256 match.
- **Measurement Scope Note**: The table measures injected hook payload bytes and local build latency only—not end-to-end model tokens or task scores. As Scenario 2 shows, progressive indexing provides no gain on tiny sessions, which is why the default `balanced` profile applies a shrink guard to keep small items inline and avoid unnecessary tool round-trips.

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
