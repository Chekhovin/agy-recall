<p align="center">
  <a href="./README.md">简体中文</a> · <strong>English</strong>
</p>

<p align="center">
  <img src="./assets/readme/hero.png" width="100%" alt="agy-recall: Lossless post-compaction state rehydration, /fork lineage tracking, and on-demand step recall for Antigravity">
</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-0EA5E9?style=flat-square" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B%20Stdlib-38BDF8?style=flat-square" alt="Python 3.10+ Stdlib Only">
  <img src="https://img.shields.io/badge/Antigravity-CLI%20%26%20Desktop%202.0-F59E0B?style=flat-square" alt="Antigravity CLI and Desktop 2.0">
</p>

**agy-recall** is a zero-dependency global `PreInvocation` hook and on-demand archive recall CLI for Antigravity (`agy` CLI and Desktop 2.0). Right after manual `/compact` or automatic 512K context compaction, it reconstructs live working state from `transcript_full.jsonl` and workspace files on disk, while giving the agent zero-overhead CLI commands to expand or search any earlier folded turn—eliminating post-compaction amnesia, redundant file reads, and broken `/fork` history.

## What Problem Does It Solve?

When Antigravity compacts a session, the harness writes a `CHECKPOINT` entry and replaces earlier turns with a single summary block. Native compaction keeps only the ~10 most recent user prompts plus a high-level summary: exact line windows you just inspected, command exit codes, subagent verification reports, session `task.md` / plan artifacts, and pre-`/fork` constraints all vanish from active context.

| Dimension | Native `/compact` / Auto-Compaction | With `agy-recall` v3 |
| :--- | :--- | :--- |
| **Idle Turn Overhead** | 0 | **~1 ms byte-offset tail scan returning `{}`, 100% Prompt Cache hit** |
| **48 KiB Host Truncation Guard** | Oversized single messages are hard-clipped by the host | Packs UTF-8 payloads into `1–4` chunks `<= 43 KB` each, zero truncation |
| **User Prompts & `/fork` Lineage** | Keeps only ~10 recent local prompts; `/fork` starts blank | Deduplicates prompts already in native summary; splices `/fork` ancestors |
| **Live Code & Command State** | Read code ranges and recent command errors disappear | Restores Top 4+4 range-aware code excerpts (plus `bash -lc` files) & closed tool arcs |
| **Subagents & Brain Artifacts** | Subagent reply bodies vanish; non-English plans miss slots | Restores up to 4 subagent conclusions; mounts `brain/<cid>/*.md` in a dedicated lane |
| **Deep History Recall** | Folded early turns cannot be targeted on demand | Emits single-line `Episode` stubs plus `--expand` / `--search` across `/fork` |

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

## Usage & On-Demand Recall

### Automatic Post-Compaction Rehydration

Once installed, `agy-recall` works transparently in every workspace:

1. **Zero-Touch Rehydration**: On the next model invocation after `/compact` or auto-compaction, `agy-recall` injects `[AGY-RECALL v3 | checkpoint=N]` framed by an anti-duplication handoff protocol (instructing the model not to re-read line ranges already mounted from live disk or re-run completed diagnostics). Press `Ctrl+O` in the UI to inspect the injected block.
2. **88% High-Water Single-Shot Nudge**: Reading live token counts recorded on `PLANNER_RESPONSE` steps, `agy-recall` sends at most one lightweight reminder per compaction cycle once context crosses `450,000` tokens so the agent can sync critical progress to `task.md` or suggest a clean manual `/compact`. Set `AGY_RECALL_NUDGE=0` to disable (or `AGY_RECALL_HIGH_WATER=460000` to tune the threshold).

### On-Demand Archive Expand & Search CLI (Zero Resident Schema Tokens)

Instead of registering a persistent MCP server whose tool schemas burn tokens on every turn, `agy-recall` exposes a read-only CLI mode printed at the bottom of the rehydrated state. Pass a full conversation ID or an 8-character prefix—ancestor `/fork` segments are resolved automatically:

```bash
# Losslessly expand raw prompts, tool outputs, and subagent replies (add --verbose for thinking & full args)
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --expand 35-48

# Search across the full session and /fork ancestor chain by keyword or regex
python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid 7739f9f1 --search "AssertionError"
```

## How It Works

<p align="center">
  <img src="./assets/readme/workflow.svg" width="100%" alt="agy-recall pipeline: 1ms incremental tail scan, 4-layer delta extraction, multi-step chunking, and on-demand archive recall">
</p>

1. **Sub-Millisecond Incremental Tail Scan**: `recall_state.json` tracks the last checked byte offset and checkpoint index. Normal turns `seek` only newly appended bytes and exit with `{}` in ~1 ms.
2. **Cross-Client `/fork` Ancestor Resolution**: When a forked branch starts at `step_index > 0`, `agy-recall` queries CLI `history.jsonl` and Desktop `conversation_summaries.db` (read-only URI mode) to score candidate parents and slices `< K` strictly—preventing post-fork messages in the parent window from leaking into the child branch.
3. **Range-Aware Code Excerpts & Multi-Lane Deduplication**: Historical `read_file(StartLine, EndLine)` windows and `edit_file` anchors are merged into line-numbered excerpts; `SKILL.md` files are deduplicated by frontmatter name and normalized SHA-256 while skipping `trigger: always_on` global rules.
4. **Episode Compartments & Multi-Compaction Cache**: History is segmented into scored `Episode` compartments around user shifts, `git commit` calls, and subagent handoffs. Recent turns stay verbatim while older turns decay into one-line directory stubs cached in `sealed_cache`, keeping repeated compactions under `30 ms`.

## Caveats & Timing Boundaries

- **Manual `/compact` vs. Mid-Turn Auto-Compaction**: Antigravity currently exposes no standalone `PostCompact` hook event. Manual `/compact` writes the `CHECKPOINT` first, so your next message receives full rehydration with **zero lag**. During mid-turn auto-compaction, the host runs `PreInvocation` before generating the `CHECKPOINT` and immediately invokes the model once on the native summary; full rehydration lands automatically on the very next tool iteration or follow-up prompt.
- **Strict Fail-Open**: Any malformed log line, lock contention, or unexpected exception falls back to `{}` with exit code `0` so your session never stalls.

## Credits & Inspiration

- Directly inspired by and evolved from **[Antigravity CLI Post-Compact Rehydration & Cross-`/fork` Lineage (AGY压缩后无损回水与跨 /fork 溯源方案)](https://agy-rehydrate.pages.dev/)**, which established the `PreInvocation` byte-offset tail scanner, `/fork` ancestor splicing, and multi-step UTF-8 chunking foundation.
- Anti-duplication handoff framing draws from OpenAI Codex CLI's checkpoint `Compaction / Handoff Prompt` design.
- `Episode` compartment decay stubs, high-water nudging, and on-demand `--expand` / `--search` recall draw from **[cortexkit/magic-context](https://github.com/cortexkit/magic-context)** (`Compartments` and `ctx_expand`).

## Contributing

Maintainer guidelines, internal byte-budget constants, `protojson` host constraints, and test instructions live in [CONTRIBUTING.md](./CONTRIBUTING.md).

## License

Released under the [MIT License](./LICENSE).
