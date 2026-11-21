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
3. **`PreInvocation` Event Guard**: `run_hook()` explicitly ignores events other than `PreInvocation` so post-turn events can never advance `last_rehydrated_checkpoint` before an injection is persisted.
4. **Header-Anchored Marker Detection**: `is_recall_system_msg()` and `is_nudge_system_msg()` explicitly reject `[Message] ... sender=...` subagent messages and require marker prefixes at the start of the unwrapped system payload—never loose substring matches.
5. **Immutable Capture-First Pipeline**: Before projecting the model opening view, `build_rehydration()` writes an atomic SHA-256 verified `recall_capture_cp<N>.json` (retaining the latest 3 per session). Subsequent compactions verify both the capture SHA-256 and transcript prefix digest before incremental reuse, eliminating lossy multi-compaction drift.
6. **Strict Fail-Open**: Any unhandled exception in hook mode prints `{}` and exits `0` so the CLI or IDE loop is never blocked.

## Delivery Profile Budgets (`AGY_RECALL_PROFILE`)

| Setting | `full` (v3-style) | `balanced` (default) | `progressive` | Role |
| :--- | :---: | :---: | :---: | :--- |
| `max_mod_files` | `4` | `4` | `2` | Inline range-aware modified workspace files |
| `max_ref_files` | `4` | `3` (small only) | `0` (all mapped) | Inline unmodified reference files |
| `files_total_bytes` | `32,000` | `24,000` | `12,000` | Total UTF-8 budget for inline file excerpts |
| `artifacts_skills_bytes` | `16,000` | `12,000` | `7,500` | Brain artifacts + active Skills/Specs budget |
| `dialogue_total_bytes` | `24,500` | `18,500` | `10,500` | Tier 1 verbatim + Tier 2 condensed dialogue |
| `recent_verbatim_turns` | `12` | `10` | `6` | Verbatim pre-compaction turns kept inline |
| Giant Read-Only Files (`>400` lines / `>12 KB`) | Inline clip | **Coverage Map** | **Coverage Map** | Emits `read` / `unread` line intervals + `sha256` |
| Distant Large Skills (`>=4.5 KB`, Shrink Guard) | Inline clip | **Indexed** | **Indexed** | Folded only when saving `>= 1,000` UTF-8 bytes |

Global constants shared across profiles:
- `MAX_STEP_UTF8_BYTES = 43_000`, `MAX_INJECT_STEPS = 4`
- `BUDGET_ALL_USER_BYTES = 14_000`, `BUDGET_DECISION_BYTES = 4_000`, `BUDGET_SUBAGENT_BYTES = 6_000`, `BUDGET_TOOL_SNAPSHOT_BYTES = 6_500`, `BUDGET_FILE_MAP_BYTES = 4_500`, `BUDGET_EPISODE_INDEX_BYTES = 5_500`
- `DEFAULT_HIGH_WATER_TOKENS = 450_000` (`AGY_RECALL_NUDGE=0` disables; automatically suppressed in subagent sessions)

## Documentation Parity Rules

When editing `README.md` or `README.en.md`:
- Keep section headings, table counts, code blocks, and local image references strictly mirrored between both files.
- Ensure zero OS usernames or private paths exist anywhere in tracked files.
- Re-run `python -X utf8 tests/test_docs_parity.py` before opening a pull request.
