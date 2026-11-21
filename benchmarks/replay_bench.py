#!/usr/bin/env python3
"""Reproducible isolated synthetic benchmark for agy-recall v4 (full vs balanced vs progressive).

Measures mechanical delivery bytes, chunk count, build latency, and lossless recall CLI cost
across 6 realistic synthetic scenarios without touching ~/.gemini/ or calling any LLM.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "agy_recall.py"

spec = importlib.util.spec_from_file_location("agy_recall", str(SCRIPT_PATH))
ar = importlib.util.module_from_spec(spec)
sys.modules["agy_recall"] = ar
spec.loader.exec_module(ar)


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _build_scenarios(base: Path) -> list[dict[str, Any]]:
    ws = base / "workspace"
    ws.mkdir()
    brain = base / "antigravity" / "brain"

    # Shared synthetic workspace files
    code_files: list[Path] = []
    for i in range(5):
        p = ws / f"service_{i}.py"
        p.write_text(
            "\n".join(f"def handle_{i}_{ln}(payload): return payload.get('k_{ln}', {ln})" for ln in range(1, 160)),
            encoding="utf-8",
        )
        code_files.append(p)

    giant_ref = ws / "architecture_manual.md"
    giant_ref.write_text(
        "\n".join(f"Line {ln:04d}: Reference architecture specification paragraph for subsystem {ln % 17}." for ln in range(1, 4601)),
        encoding="utf-8",
    )

    large_skill = ws / "skills" / "deep-ops" / "SKILL.md"
    large_skill.parent.mkdir(parents=True)
    large_skill.write_text(
        "---\nname: deep-ops\n---\n# Deep Ops SOP\n"
        + "\n".join(f"## Rule {i}\n```bash\necho check_{i}\n```\nAlways verify step {i} before release." for i in range(1, 70)),
        encoding="utf-8",
    )

    scenarios: list[dict[str, Any]] = []

    # 1. Heavy active coding + large read-only doc + distant skill
    cid1 = "11111111-aaaa-bbbb-cccc-000000000001"
    logs1 = brain / cid1 / ".system_generated" / "logs"
    logs1.mkdir(parents=True)
    (brain / cid1 / "task.md").write_text("# Task\n- [x] Audit\n- [ ] Ship v4\n", encoding="utf-8")
    rows1: list[dict[str, Any]] = [
        {"step_index": 0, "created_at": "2026-11-21T01:00:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Refactor context delivery and keep zero external deps.</USER_REQUEST>"},
        {"step_index": 1, "created_at": "2026-11-21T01:00:05Z", "type": "PLANNER_RESPONSE", "content": "Reading SOP and manual.", "tool_calls": [
            {"name": "read_file", "args": {"Path": str(large_skill)}},
            {"name": "read_file", "args": {"Path": str(giant_ref), "StartLine": 1, "EndLine": 800}},
            {"name": "read_file", "args": {"Path": str(giant_ref), "StartLine": 801, "EndLine": 1600}},
            {"name": "read_file", "args": {"Path": str(code_files[3]), "StartLine": 1, "EndLine": 120}},
            {"name": "read_file", "args": {"Path": str(code_files[4]), "StartLine": 1, "EndLine": 120}},
        ]},
        {"step_index": 2, "created_at": "2026-11-21T01:00:06Z", "type": "GENERIC", "status": "DONE", "content": "Read complete"},
    ]
    step = 3
    for u in range(1, 14):
        rows1.append({"step_index": step, "created_at": f"2026-11-21T01:{u:02d}:00Z", "type": "USER_INPUT", "content": f"<USER_REQUEST>Turn {u}: update service_{u % 3}.py and verify edge cases for batch {u}.</USER_REQUEST>"})
        step += 1
        rows1.append({"step_index": step, "created_at": f"2026-11-21T01:{u:02d}:10Z", "type": "PLANNER_RESPONSE", "content": f"Completed iteration {u} checks and updated implementation details." * 4, "tool_calls": [
            {"name": "edit_file", "args": {"Path": str(code_files[u % 3]), "Replacement": f"def handle_{u % 3}_{20 + u}(payload): return payload.get('k_{20 + u}', {20 + u})"}},
        ]})
        step += 1
        rows1.append({"step_index": step, "created_at": f"2026-11-21T01:{u:02d}:15Z", "type": "GENERIC", "status": "DONE", "content": "Edited"})
        step += 1
    rows1.append({"step_index": step, "created_at": "2026-11-21T01:40:00Z", "type": "CHECKPOINT", "content": "# Resuming\n# User Requests\n1. Turn 12\n2. Turn 13\n<summary>Summary</summary>"})
    p1 = logs1 / "transcript_full.jsonl"
    _write_jsonl(p1, rows1)
    scenarios.append({"name": "1. Heavy Coding + 4.6k-Line Manual + Skill", "path": p1, "cp": step})

    # 2. Small short session (Counterexample: progressive overhead vs small payload)
    cid2 = "22222222-aaaa-bbbb-cccc-000000000002"
    logs2 = brain / cid2 / ".system_generated" / "logs"
    logs2.mkdir(parents=True)
    tiny_f = ws / "tiny.py"
    tiny_f.write_text("X = 42\nprint(X)\n", encoding="utf-8")
    rows2 = [
        {"step_index": 0, "created_at": "2026-11-21T02:00:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Fix typo in tiny.py</USER_REQUEST>"},
        {"step_index": 1, "created_at": "2026-11-21T02:00:05Z", "type": "PLANNER_RESPONSE", "content": "Done.", "tool_calls": [{"name": "edit_file", "args": {"Path": str(tiny_f), "Replacement": "X = 43"}}]},
        {"step_index": 2, "created_at": "2026-11-21T02:00:06Z", "type": "GENERIC", "status": "DONE", "content": "OK"},
        {"step_index": 3, "created_at": "2026-11-21T02:00:10Z", "type": "CHECKPOINT", "content": "# Resuming\n<summary>Small</summary>"},
    ]
    p2 = logs2 / "transcript_full.jsonl"
    _write_jsonl(p2, rows2)
    scenarios.append({"name": "2. Tiny Session (Small-Payload Counterexample)", "path": p2, "cp": 3})

    # 3. Read-only Subagent auditing node_modules
    cid3 = "33333333-aaaa-bbbb-cccc-000000000003"
    logs3 = brain / cid3 / ".system_generated" / "logs"
    logs3.mkdir(parents=True)
    nm_pkg = ws / "node_modules" / "demo-lib" / "index.js"
    nm_pkg.parent.mkdir(parents=True)
    nm_pkg.write_text("\n".join(f"export const item_{i} = {i};" for i in range(1, 90)), encoding="utf-8")
    rows3 = [
        {"step_index": 0, "created_at": "2026-11-21T03:00:00Z", "type": "EPHEMERAL_MESSAGE", "content": "Env"},
        {"step_index": 1, "created_at": "2026-11-21T03:00:01Z", "type": "SYSTEM_MESSAGE", "content": "Audit demo-lib exports and report discrepancies."},
        {"step_index": 2, "created_at": "2026-11-21T03:00:03Z", "type": "PLANNER_RESPONSE", "content": "", "tool_calls": [{"name": "read_file", "args": {"Path": str(nm_pkg), "StartLine": 1, "EndLine": 80}}]},
        {"step_index": 3, "created_at": "2026-11-21T03:00:04Z", "type": "GENERIC", "status": "DONE", "content": "Read ok"},
        {"step_index": 26, "created_at": "2026-11-21T03:01:00Z", "type": "CHECKPOINT", "content": "# Resuming\n# Parent Agent Messages\n1. Audit demo-lib\n"},
    ]
    p3 = logs3 / "transcript_full.jsonl"
    _write_jsonl(p3, rows3)
    scenarios.append({"name": "3. Subagent Auditing node_modules", "path": p3, "cp": 26})

    # 4. Giant 28 KB stacktrace lossless step cursor recall benchmark
    cid4 = "44444444-aaaa-bbbb-cccc-000000000004"
    logs4 = brain / cid4 / ".system_generated" / "logs"
    logs4.mkdir(parents=True)
    giant_log = "\n".join(f"ERR_LINE_{i:04d}: value mismatch at module_{i % 9} (expected={i}, actual={i + 1})" for i in range(420))
    rows4 = [
        {"step_index": 0, "created_at": "2026-11-21T04:00:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Debug test suite failure</USER_REQUEST>"},
        {"step_index": 1, "created_at": "2026-11-21T04:00:05Z", "type": "PLANNER_RESPONSE", "content": "", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}]},
        {"step_index": 2, "created_at": "2026-11-21T04:00:08Z", "type": "GENERIC", "status": "ERROR", "content": f"Command exited with code 1.\n\nCommand output:\n{giant_log}"},
        {"step_index": 3, "created_at": "2026-11-21T04:00:12Z", "type": "CHECKPOINT", "content": "# Resuming\n<summary>Failure</summary>"},
    ]
    p4 = logs4 / "transcript_full.jsonl"
    _write_jsonl(p4, rows4)
    scenarios.append({"name": "4. Giant 28 KB Stacktrace + Cursor Recall", "path": p4, "cp": 3, "cursor_step": 2})

    return scenarios


def run_benchmark(iterations: int = 3, smoke: bool = False) -> dict[str, Any]:
    iters = 1 if smoke else max(1, iterations)
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        scenarios = _build_scenarios(Path(td))
        for sc in scenarios:
            row: dict[str, Any] = {"scenario": sc["name"], "profiles": {}}
            for prof in ("full", "balanced", "progressive"):
                times_ms: list[float] = []
                last_stats: dict[str, Any] = {}
                for _ in range(iters):
                    t0 = time.perf_counter()
                    res = ar.build_rehydration(sc["path"], up_to_checkpoint_step=sc["cp"], profile=prof, write_capture=(prof == "balanced"))
                    times_ms.append((time.perf_counter() - t0) * 1000.0)
                    assert res is not None
                    last_stats = res[1]
                row["profiles"][prof] = {
                    "utf8_bytes": last_stats["utf8_bytes"],
                    "steps": last_stats["inject_steps"],
                    "files_inline": last_stats["files"],
                    "files_indexed": last_stats["indexed_files"],
                    "skills_indexed": last_stats["indexed_skills"],
                    "median_ms": round(sorted(times_ms)[len(times_ms) // 2], 2),
                }
            if "cursor_step" in sc:
                # Verify 100% lossless byte-cursor reconstruction across pages.
                pages = 0
                offset = 0
                chunks: list[str] = []
                sha_seen = ""
                while True:
                    out = ar.cli_read_step_paged(
                        sc["path"], sc["cursor_step"], offset=offset,
                        page_bytes=10_000, max_output_bytes=14_000, fmt="json", use_transcript_flag=True,
                    )
                    obj = json.loads(out)
                    pages += 1
                    chunks.append(obj["content"])
                    sha_seen = obj["sha256"]
                    if obj["eof"]:
                        break
                    offset = obj["next_offset"]
                rebuilt = "".join(chunks).encode("utf-8")
                assert hashlib.sha256(rebuilt).hexdigest() == sha_seen
                row["cursor_recall"] = {
                    "pages": pages,
                    "rebuilt_bytes": len(rebuilt),
                    "lossless_verified": True,
                }
            results.append(row)

    return {
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "iterations": iters,
        "scenarios": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Synthetic reproducible benchmark for agy-recall v4")
    parser.add_argument("--iterations", type=int, default=3, help="Runs per profile for median latency")
    parser.add_argument("--smoke", action="store_true", help="Fast single-iteration smoke run for CI")
    parser.add_argument("--json", action="store_true", help="Output raw JSON")
    args = parser.parse_args()

    report = run_benchmark(iterations=args.iterations, smoke=args.smoke)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(f"# agy-recall v4 Synthetic Replay Benchmark (Python {report['python']} on {report['platform']}, n={report['iterations']})\n")
    print("| Scenario | `full` (v3-style) | `balanced` (default) | `progressive` | `balanced` vs `full` | Build (ms) |")
    print("| :--- | ---: | ---: | ---: | ---: | ---: |")
    for sc in report["scenarios"]:
        pf = sc["profiles"]["full"]
        pb = sc["profiles"]["balanced"]
        pp = sc["profiles"]["progressive"]
        delta_pct = ((pb["utf8_bytes"] - pf["utf8_bytes"]) / pf["utf8_bytes"] * 100.0) if pf["utf8_bytes"] else 0.0
        print(
            f"| {sc['scenario']} | {pf['utf8_bytes']:,} B ({pf['steps']}p) | "
            f"{pb['utf8_bytes']:,} B ({pb['steps']}p) | {pp['utf8_bytes']:,} B ({pp['steps']}p) | "
            f"{delta_pct:+.1f}% | {pb['median_ms']:.1f} ms |"
        )
        if "cursor_recall" in sc:
            cr = sc["cursor_recall"]
            print(
                f"\n> Lossless cursor verification on scenario 4: reconstructed **{cr['rebuilt_bytes']:,} B** "
                f"across **{cr['pages']} pages** with exact SHA-256 match (`lossless_verified={cr['lossless_verified']}`)."
            )
    print("\n> Note: Payload byte reduction measures injected hook bytes only; total session tokens and task outcomes depend on follow-up `--select`/`read_file` round-trips. On tiny sessions (Scenario 2), progressive indexing yields no size advantage and the shrink guard keeps small content inline.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
