# Contributing & Maintainer Reference

Thanks for looking under the hood of **agy-recall**. Consumer setup and daily usage live in [README.md](README.md) (中文) and [README.en.md](README.en.md) (English). This document covers internal invariants, profile budgets, host protocol constraints, benchmarks, and the test suite.

## Running Tests & Benchmarks

`agy-recall` uses only the Python 3.10+ standard library. Run the functional contract suite, documentation parity/hygiene checks, and synthetic replay benchmark from the repository root:

```bash
python -X utf8 tests/test_agy_recall.py
python -X utf8 tests/test_docs_parity.py
python -X utf8 benchmarks/replay_bench.py --iterations 5
```

All tests and benchmarks create isolated temporary directories and never touch your live `~/.gemini/` configuration.

## Host Protocol & Architecture Invariants

1. **48 KiB Single-Step Ceiling**: Antigravity truncates any single `injectSteps[].systemMessage` payload at `49,152` UTF-8 bytes (`48 KiB`, including ~227 bytes of host wrapper). `pack_inject_steps()` enforces `MAX_STEP_UTF8_BYTES = 43_000` across at most `MAX_INJECT_STEPS = 4` chunks, pins the handoff protocol and Recall CLI card at the top of Part 1, closes/reopens split code fences cleanly, and slices UTF-8 without splitting multi-byte characters (`\ufffd`).
2. **Protojson Schema Strictness**: Return `{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}` only. Passing raw strings to nested protobuf message fields such as `StepMetadata.user_markdown` causes `protojson` deserialization failures in the host.
3. **`PreInvocation` Event and Checkpoint Guards**. `run_hook()` ignores other events and waits for the exact checkpoint from the compact transcript to appear in the full transcript before injecting or advancing `last_rehydrated_checkpoint`.
4. **Header-Anchored Marker Detection**: `is_recall_system_msg()` and `is_nudge_system_msg()` explicitly reject `[Message] ... sender=...` subagent messages and require marker prefixes at the start of the unwrapped system payload—never loose substring matches.
5. **Immutable Capture-First Pipeline**: Before projecting the model opening view, `build_rehydration()` writes an atomic `recall_capture_cp<N>.json` with a SHA-256 digest (retaining the latest 3 per session). Subsequent compactions verify both the capture SHA-256 and transcript prefix digest before incremental reuse. The capture keeps up to 8 recent closed tool arcs with up to 8,000 B of output each, plus all open identifiable background tasks. Raw step history and full command output are read from the original transcript with `--step`.
6. **Strict Fail-Open**: Any unhandled exception in hook mode prints `{}` and exits `0` so the CLI or IDE loop is never blocked.

## Delivery Profile Budgets (`AGY_RECALL_PROFILE`)

| Setting | `full` (v3-style) | `balanced` | `progressive` (default) | Role |
| :--- | :---: | :---: | :---: | :--- |
| `max_mod_files` | `4` | `4` | `3` | Inline range-aware modified workspace files |
| `max_ref_files` | `4` | `3` (small only) | `0` (all mapped) | Inline unmodified reference files |
| `files_total_bytes` | `32,000` | `24,000` | `8,500` | Total UTF-8 budget for inline file excerpts |
| `single_file_bytes` | `8,500` | `7,500` | `3,000` | Per-file excerpt ceiling before clipping |
| `artifacts_skills_bytes` | `16,000` | `12,000` | `7,500` | Brain artifacts + active Skills/Specs budget |
| `single_skill_bytes` | `6,500` | `5,000` | `3,500` | Per-skill / Brain artifact excerpt ceiling |
| `active_skill_step_gap` / `max_active_inline_skills` | `—` | `—` | `15` / `1` | Exempts latest 1 active Skill read within 15 steps from `index_all_skills` |
| `dialogue_total_bytes` | `24,500` | `18,500` | `5,500` | Tier 1 verbatim + Tier 2 condensed dialogue |
| `recent_verbatim_turns` | `12` | `10` | `4` (`max_dialogue_turns = 10`) | Verbatim pre-compaction turns kept inline |
| `episode_index_bytes` | `5,500` | `5,500` | `2,600` (newest-first) | Earlier Episode directory stub budget |
| Giant Read-Only Files (`>400` lines / `>12 KB`) | Inline clip | **Coverage Map** | **Coverage Map** | Emits `read` / `unread` line intervals + `sha256` |
| Distant Large Skills (`>=4.5 KB`, Shrink Guard) | Inline clip | **Indexed** | **Indexed** | Folded when saving `>= 1,000` B (stale skills `>80` steps fold in all profiles whenever shorter) |

Global constants shared across profiles:
- `MAX_STEP_UTF8_BYTES = 43_000`, `MAX_INJECT_STEPS = 4`
- `BUDGET_ALL_USER_BYTES = 14_000`, `BUDGET_DECISION_BYTES = 4_000`, `BUDGET_SUBAGENT_BYTES = 6_000`, `BUDGET_TOOL_SNAPSHOT_BYTES = 6_500`, `BUDGET_FILE_MAP_BYTES = 4_500`, `BUDGET_EPISODE_INDEX_BYTES = 5_500`
- `STALE_SKILL_STEP_GAP = 80`, `STALE_MOD_FILE_STEP_GAP = 80`, `STALE_REF_STEP_GAP = 200`
- `DEFAULT_HIGH_WATER_TOKENS = 450_000` (`AGY_RECALL_NUDGE=0` disables; automatically suppressed in subagent sessions)

## Benchmark Methodology

In `progressive`, one active skill touched within 15 steps has a reserved inline slot. Its excerpt is capped at 3,500 B within the shared 7,500 B skills and Brain artifacts budget. Additional tiny recent skills may stay inline when indexing saves less than 1,000 B and the budget permits it.

The synthetic replay builds each profile from a clean checkpoint state and times capture writes along with the handoff build. The summary table compares `progressive` injected UTF-8 bytes with `full` and reports the `progressive` median build time. Use `--json` for measurements for each profile. The paged `--step` scenario verifies cursor continuity, reconstructed bytes, and the SHA-256 digest against the fixture.

## Documentation Parity Rules

When editing `README.md` or `README.en.md`:
- Keep section headings, table counts, code blocks, and local image references strictly mirrored between both files.
- Update both synthetic benchmark tables together after a replay. Keep the scenario and metric order aligned, including bytes, part counts, signed percentage changes, and build times. Scenario labels and unit wording may be translated.
- Ensure zero OS usernames or private paths exist anywhere in tracked files.
- Re-run `python -X utf8 tests/test_docs_parity.py` before opening a pull request.
