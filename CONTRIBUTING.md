# Contributing & Maintainer Reference

Thanks for looking under the hood of **agy-recall**. Consumer setup and daily usage live in [README.md](README.md) (中文) and [README.en.md](README.en.md) (English). This document covers internal invariants, budget constants, host protocol constraints, and the test suite.

## Running Tests

`agy-recall` uses only the Python 3.10+ standard library. Run both the functional contract tests and the documentation parity checks from the repository root:

```bash
python -X utf8 tests/test_agy_recall.py
python -X utf8 tests/test_docs_parity.py
```

All tests create isolated sandboxes and never touch your live `~/.gemini/` configuration.

## Host Protocol Constraints

1. **48 KiB Single-Step Ceiling**: Antigravity truncates any single `injectSteps[].systemMessage` payload at `49,152` UTF-8 bytes (`48 KiB`, including ~227 bytes of host wrapper). `pack_inject_steps()` enforces `MAX_STEP_UTF8_BYTES = 43_000` across at most `MAX_INJECT_STEPS = 4` chunks and slices UTF-8 safely without splitting multi-byte characters (`\ufffd`).
2. **Protojson Schema Strictness**: Return `{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}` only. Passing raw strings to nested protobuf message fields such as `StepMetadata.user_markdown` causes `protojson` deserialization failures in the host.
3. **`PreInvocation` Event Guard**: `run_hook()` explicitly ignores events other than `PreInvocation` so post-turn events can never advance `last_rehydrated_checkpoint` before an injection is persisted.
4. **Strict Fail-Open**: Any unhandled exception in hook mode prints `{}` and exits `0` so the CLI or IDE loop is never blocked.

## Default UTF-8 Byte Budgets (512K Window Profile)

| Constant | Default (Bytes) | Role |
| :--- | ---: | :--- |
| `MAX_STEP_UTF8_BYTES` | `43,000` | Per-chunk ceiling safely below the 48 KiB host limit |
| `BUDGET_ALL_USER_BYTES` | `14,000` | Delta user request timeline (native-covered tail deduplicated) |
| `BUDGET_SUBAGENT_BYTES` | `6,000` | Recently active/completed subagent conclusions (up to 4) |
| `BUDGET_TOOL_SNAPSHOT_BYTES` | `6,500` | Last 3 non-read closed `(ToolCall -> ToolResult)` arcs |
| `BUDGET_FILES_TOTAL_BYTES` | `32,000` | Top 4 modified + Top 4 referenced workspace files (range-aware) |
| `BUDGET_ARTIFACTS_SKILLS_BYTES` | `16,000` | Active `brain/<cid>/*.md` artifacts + deduplicated `SKILL.md`/specs |
| `BUDGET_DIALOGUE_TOTAL_BYTES` | `24,500` | Tier 1 verbatim recent turns + Tier 2 condensed mid-term turns |
| `BUDGET_EPISODE_INDEX_BYTES` | `5,500` | Tier 3 single-line episode stubs + recall CLI footer |
| `DEFAULT_HIGH_WATER_TOKENS` | `450,000` | Single-shot pre-compaction nudge threshold (`AGY_RECALL_NUDGE=0` disables) |

## Documentation Parity Rules

When editing `README.md` or `README.en.md`:
- Keep section headings, table counts, code blocks, and local image references strictly mirrored between both files.
- Re-run `python -X utf8 tests/test_docs_parity.py` before opening a pull request.
