<p align="center">
  <a href="./README.md">简体中文</a> · <strong>English</strong>
</p>

<p align="center">
  <img src="./assets/readme/hero.png" width="100%" alt="agy-recall v4.1: Automatic archive snapshots, focused context recovery, and book-style history lookup for Antigravity">
</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-C25934?style=flat-square" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B%20Stdlib-355C8C?style=flat-square" alt="Python 3.10+ Stdlib Only">
  <img src="https://img.shields.io/badge/Antigravity-CLI%20%26%20Desktop%202.0-1E252B?style=flat-square" alt="Antigravity CLI and Desktop 2.0">
  <a href="./.github/workflows/ci.yml"><img src="https://img.shields.io/badge/CI-Linux%20%7C%20macOS%20%7C%20Windows-4A7C59?style=flat-square" alt="Cross-platform CI"></a>
</p>

**agy-recall** is a zero-dependency memory hook and on-demand history lookup tool for Antigravity (`agy` CLI and Desktop 2.0). Whenever a session runs `/compact` or hits automatic 512K compaction, it saves a full local snapshot first, brings back only the active code edits, confirmed decisions, and task list you actually need right now, and lets you flip back to any earlier detail like a book. Tested on a real 861-step coding session, it kept post-compaction context down to **12.1%** of the 512K window (`61.8K tokens`), hit **0 redundant re-reads** across 39 subsequent file reads, and sustained a **96.22%** prompt cache hit rate.

## Why agy-recall?

Out of the box, Antigravity's compaction keeps only the ~10 latest prompts and a rough summary—dropping edited line numbers, command exit codes, confirmed answers, subagent findings, session `task.md` checklists, and context from before a `/fork`. Dumping every old file back in full is no better: stale docs quickly eat up the fresh window.

| What Matters | Native `/compact` / Auto-Compaction | With `agy-recall` (`v4.1.0`) |
| :--- | :--- | :--- |
| **What survives `/compact`** | High-level summary only; edited line ranges, decisions, and background task results vanish | Saves a SHA-256 verified full local archive; active edits, decisions, subagent findings, and finished background tasks carry straight over across multiple compactions and `/fork` branches |
| **Long docs & older edits** | Previously read line ranges are forgotten, triggering repeat full-file reads | Recent edits keep exact line numbers; read-only docs, skills unused for `> 80` steps, and edits older than `80` steps fold into a **compact index & read/unread line map** |
| **Looking up older details** | Folded steps and multi-kilobyte stacktraces cannot be retrieved intact | Flip back like a book: `--list` for the table of contents, `--select` for sections, `--expand` for step ranges, `--step` to page through giant logs intact, and `--search` for errors |
| **Everyday speed & overhead** | Zero extra cost | Checks only newly appended log bytes in **~1 ms** on normal turns—no background daemon, no extra tool definitions crowding your window, and **96%+** live cache hit rates |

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

- **Full backup on disk, focused context in window**: Right after `/compact` or auto-compaction, the next model turn receives a clean recovery card (press `Ctrl+O` to inspect). Code modified within the last 80 steps (with exact line numbers and file hashes), completed or restart-closed background tasks, real subagent findings (with self-sent board notices filtered out), confirmed prompt choices, and `task.md` stay right in view. Read-only references, skills untouched for over 80 steps, and older edits fold into a tidy outline and read/unread line map.
- **Three preset modes via `AGY_RECALL_PROFILE`**:
  - `progressive` (**default**): Leanest single-part handoff—keeps the 3 newest active code edits, 1 active skill read within the last 15 steps, and up to 10 cleaned dialogue turns inline (stripping "please wait" filler and preventing raw headings from breaking layout) while indexing references and older skills;
  - `balanced`: Keeps more recent small files and recent small skills inline, folding only large (`> 400` lines / `> 12 KB`) or long-untouched items into the index;
  - `full`: Classic full-inline mode, ready as a one-variable fallback anytime.
- **One gentle heads-up before the window fills**: Nudges main sessions at most once per cycle past ~88% capacity (`450,000` tokens by default; automatically muted inside subagents). Set `AGY_RECALL_NUDGE=0` to disable or `AGY_RECALL_HIGH_WATER=460000` to adjust.

### 3. Look Up Earlier History Like a Book

Nothing runs in the background or registers persistent tools in your prompt. Instead, the top of every recovery card includes copy-ready lookup commands for the current session (accepting full IDs or 8-char prefixes across `/fork` parents, plus `--format json` when needed):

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

## How It Works

<p align="center">
  <img src="./assets/readme/workflow.svg" width="100%" alt="agy-recall v4.1 three-step workflow: 1. Quiet ~1 ms check on normal turns → 2. Full local snapshot plus focused recovery on compaction → 3. Lossless on-demand lookup by TOC, step range, or keyword">
</p>

1. **Quiet on normal turns**: `agy-recall` remembers where it last stopped in the session log and checks only newly written bytes. When no compaction happened, it returns `{}` in **~1 ms**, keeping responses fast and your prompt cache untouched.
2. **Save everything first, bring back what matters**: When a new compaction point appears, it stitches any `/fork` parent history together and writes a SHA-256 verified snapshot (`recall_capture_cp<N>.json`) to disk first—so even repeated compactions never degrade earlier context. It then builds a focused handoff: tiny recent files stay inline when indexing wouldn't save 1 KB, duplicate long prompts and waiting chatter are cleaned up, and lookup commands stay pinned at the very top of Part 1 (split cleanly at `<= 43 KB` per part with safe nested code fences so the host's 48 KiB limit never clips anything).
3. **Look up any detail on demand**: Reference manuals, older skills, earlier subagent reports, and giant stacktraces stay 100% intact inside the local snapshot, ready to pull up on demand via `--list`, `--select`, `--expand`, `--step`, or `--search`.

## Real-World Results & Benchmarks

### Live 512K Coding Session (861 Steps)

Measured end-to-end on a real multi-agent coding session (861 steps total, `2.33 MB` log, auto-compacted at `step=585` upon reaching `513,436 tokens`):

| What We Measured | Live Session Numbers (861 Steps @ Step 585 Compaction) | Practical Outcome |
| :--- | :--- | :--- |
| **Window space saved** | `513,436 tokens` → **`61,810 tokens` after recovery** (**`12.1%`** of the 512K window); `81,453 B` saved locally, delivered cleanly in 2 parts (`41,034 B` + `20,915 B`) | **`88.0%` of the window freed** with zero truncation |
| **No repeat file re-reads** | Across **39** post-compaction `read_file` calls, **`0` repeat reads** of already-restored line ranges (only read the unmounted middle lines `65–160` once) | **Zero wasted file-read round-trips** |
| **Looking up old details later** | Nearly 200 steps after compaction, one `--search` call pinpointed pre-compaction env definitions from `step=581/584` | **Instant recall across compaction boundaries** |
| **Stability & prompt cache** | Fired once with 0 duplicate triggers or errors across 77 later turns; **`96.22%`** cache hit rate over 77 post-recovery turns (**`96.01%`** across all 78 turns, peaking at **`99.19%`** across 46 straight turns) | **Fires once cleanly without thrashing cache** |

### Reproducible Local Benchmark (v4.1.0)

`benchmarks/replay_bench.py` runs four sanitized scenarios in isolated temp folders without touching your local sessions. Measured on Python 3.14 / Windows (5-run median):

| Scenario | `full` | `balanced` | `progressive` (v4.1 default) | `progressive` vs `full` | Build Time |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **1. Heavy coding + 4,600-line manual + old skill** | 45,797 B (2p) | 34,212 B (1p) | **12,309 B (1p)** | **−73.1%** | 6.2 ms |
| **2. Short session (tiny files kept directly inline)** | 2,561 B (1p) | 2,579 B (1p) | **2,568 B (1p)** | +0.3% | 1.7 ms |
| **3. Subagent auditing `node_modules`** | 5,304 B (1p) | 5,323 B (1p) | **2,616 B (1p)** | **−50.7%** | 1.8 ms |
| **4. 28 KB stacktrace + lossless paged lookup** | 4,585 B (1p) | 4,603 B (1p) | **4,592 B (1p)** | +0.2% | 1.6 ms |

- In Scenario 4, paging with `--step` across **3 pages** reassembled all **28,838 B** of the raw traceback with an exact SHA-256 byte-for-byte match.
- **What these numbers mean**: This benchmark measures injected payload size and local script build time—not total end-to-end model token spend. As Scenario 2 shows, turning tiny files into an index saves nothing on very short chats, so `agy-recall` keeps them directly inline; on heavy multi-turn sessions (Scenarios 1 & 3), default `progressive` trims the handoff into one compact part.

```bash
python -X utf8 benchmarks/replay_bench.py --iterations 5
```

## Limitations & Timing

- **Manual `/compact` vs. mid-turn auto-compaction**: Antigravity does not yet expose a separate post-compaction hook event. After manual `/compact`, your very next message gets full recovery **immediately**; when auto-compaction triggers mid-turn, the host runs hooks before writing the compaction record and calls the model once on the built-in summary, then full recovery lands automatically on the next tool step or follow-up message.
- **Fail-open by design**: If a log file is truncated, unreadable, or times out, `agy-recall` quietly outputs `{}` and exits `0` so it never blocks your chat.

## Acknowledgments

- Log tail scanning, `/fork` branch stitching, and multi-part UTF-8 splitting build on **[Antigravity CLI Post-Compact Rehydration & Cross-`/fork` Lineage](https://agy-rehydrate.pages.dev/)**.
- Snapshot-first storage, book-style lookup (`--list` / `--select` / `--step`), keeping tiny files inline when indexing wouldn't save space, and reporting small-session counterexamples draw from **[LoopX Context Delivery ("Agent 读上下文，也需要一套“查书”的方法")](https://loopx-project.github.io/loopx/blog/zh/context-delivery/)**.
- Handoff instructions that prevent redoing finished work draw from OpenAI Codex CLI's `Compaction / Handoff Prompt`.
- Phase-grouped history outlines, high-water nudges, and step-range expansion draw from **[cortexkit/magic-context](https://github.com/cortexkit/magic-context)**.

## Contributing & License

Profile budget constants, host protocol invariants, test suites, and benchmark details live in [CONTRIBUTING.md](./CONTRIBUTING.md); release history lives in [CHANGELOG.md](./CHANGELOG.md). Released under the [MIT License](./LICENSE).
