#!/usr/bin/env python3
"""Reproducible isolated synthetic benchmark for agy-recall v4 (full vs balanced vs progressive).

Measures injected payload bytes, chunk count, build latency including capture writes,
lossless cursor recall, and user-only search with growing pending tool batches.
"""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import hashlib
import importlib.util
import io
import json
from pathlib import Path
from statistics import median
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
        *[
            {"step_index": idx, "created_at": "2026-11-21T01:00:06Z", "type": "GENERIC", "status": "DONE", "content": content}
            for idx, content in enumerate(("Showing lines 1-800 of 4600", "Showing lines 801-1600 of 4600",
                                           "Showing lines 1-120 of 159", "Showing lines 1-120 of 159"), start=3)
        ],
    ]
    step = len(rows1)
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
    error_step = {
        "step_index": 2, "created_at": "2026-11-21T04:00:08Z", "type": "GENERIC", "status": "ERROR",
        "content": f"Command exited with code 1.\n\nCommand output:\n{giant_log}",
    }
    rows4 = [
        {"step_index": 0, "created_at": "2026-11-21T04:00:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Debug test suite failure</USER_REQUEST>"},
        {"step_index": 1, "created_at": "2026-11-21T04:00:05Z", "type": "PLANNER_RESPONSE", "content": "", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}]},
        error_step,
        {"step_index": 3, "created_at": "2026-11-21T04:00:12Z", "type": "CHECKPOINT", "content": "# Resuming\n<summary>Failure</summary>"},
    ]
    p4 = logs4 / "transcript_full.jsonl"
    _write_jsonl(p4, rows4)
    # Derive the public --step text from fixture data, independently of the reader.
    expected_step = (
        f"### [Step {error_step['step_index']} | {error_step['type']} | {error_step['status']}]\n\n"
        f"{error_step['content']}"
    ).encode("utf-8")
    scenarios.append({
        "name": "4. Giant 28 KB Stacktrace + Cursor Recall", "path": p4, "cp": 3,
        "cursor_step": error_step["step_index"], "expected_step": expected_step,
    })

    return scenarios


def _verify_cursor_recall(path: Path, step: int, expected: bytes) -> dict[str, Any]:
    expected_sha = hashlib.sha256(expected).hexdigest()
    offset = 0
    pages = 0
    rebuilt = bytearray()
    while True:
        out = ar.cli_read_step_paged(
            path, step, offset=offset, page_bytes=10_000, max_output_bytes=14_000,
            fmt="json", use_transcript_flag=True,
        )
        page = json.loads(out)
        if (
            page.get("ok") is not True or page.get("mode") != "step" or page.get("step") != step
            or page.get("offset") != offset or page.get("total_bytes") != len(expected)
            or page.get("sha256") != expected_sha
        ):
            raise RuntimeError(f"Scenario 4: step page metadata mismatch at byte {offset}")

        chunk = page["content"].encode("utf-8")
        end = offset + len(chunk)
        eof = end == len(expected)
        next_offset = page["next_offset"]
        if (
            not chunk or end > len(expected) or page["eof"] is not eof
            or next_offset != (None if eof else end)
        ):
            raise RuntimeError(f"Scenario 4: discontinuous cursor at byte {offset}")
        rebuilt.extend(chunk)
        pages += 1
        if eof:
            break
        offset = next_offset

    if pages < 2 or rebuilt != expected or hashlib.sha256(rebuilt).hexdigest() != expected_sha:
        raise RuntimeError("Scenario 4: paged reconstruction did not match the fixture")
    return {"pages": pages, "rebuilt_bytes": len(rebuilt), "lossless_verified": True}


def _pending_search_benchmark(base: Path, iters: int) -> list[dict[str, Any]]:
    """Time archive search only, not fixture construction or Python startup."""
    log = base / "pending" / "transcript_full.jsonl"
    log.parent.mkdir()
    results = []
    for count, mode in ((500, "pending"), (1000, "pending"), (2000, "pending"), (4000, "pending"),
                        (4000, "immediate"), (4000, "reverse")):
        rows = [{"step_index": 0, "type": "USER_INPUT", "content": "Begin"}]
        for i in range(count):
            call = {"id": str(i), "name": "run_command", "args": {"CommandLine": "test"}}
            rows.append({"step_index": len(rows), "type": "PLANNER_RESPONSE", "tool_calls": [call]})
            if mode == "immediate":
                rows.append({"step_index": len(rows), "type": "GENERIC", "status": "DONE",
                             "tool_call_id": str(i), "content": "ok"})
        if mode == "reverse":
            for i in reversed(range(count)):
                rows.append({"step_index": len(rows), "type": "GENERIC", "status": "DONE",
                             "tool_call_id": str(i), "content": "ok"})
        target = len(rows)
        rows.append({"step_index": target, "type": "USER_INPUT", "content": "NeedleMatch"})
        _write_jsonl(log, rows)
        samples = []
        for _ in range(iters):
            started = time.perf_counter()
            reply = ar.cli_search_archive(log, "NeedleMatch", step_type="USER", fmt="json")
            samples.append((time.perf_counter() - started) * 1000)
            if [item["step"] for item in json.loads(reply)["hits"]] != [target]:
                raise RuntimeError("Tool history interfered with user search")
        results.append({"calls": count, "resolved": mode != "pending", "mode": mode,
                        "median_ms": round(median(samples), 2)})
    return results


def _fork_turn_benchmark(base: Path, iters: int, count: int = 10_000) -> dict[str, Any]:
    """Warm child hook, excluding setup and writes to the independent parent."""
    brain = base / "fork" / "brain"
    child = "aaaaaaaa-1111-2222-3333-444444444444"
    parent = brain / "bbbbbbbb-1111-2222-3333-444444444444" / ".system_generated/logs/transcript_full.jsonl"
    full = brain / child / ".system_generated/logs/transcript_full.jsonl"
    compact = full.with_name("transcript.jsonl")
    state = full.with_name("recall_state.json")
    payload = {"conversationId": child, "transcriptPath": str(compact), "cwd": str(base)}
    for path in (parent, full):
        path.parent.mkdir(parents=True)
    rows = [{"step_index": 0, "type": "USER_INPUT", "content": "InheritedRule"}]
    rows.extend({"step_index": i, "type": "PLANNER_RESPONSE", "content": "x" * 350} for i in range(1, count))
    _write_jsonl(parent, rows)
    _write_jsonl(full, [{"step_index": count, "type": "USER_INPUT", "content": "Child"},
                        {"step_index": count + 1, "type": "CHECKPOINT", "content": "Summary"}])
    compact.write_bytes(full.read_bytes())

    def invoke() -> str:
        with redirect_stdout(io.StringIO()) as out:
            ar._run_locked_hook(payload, compact, full, state)
        return out.getvalue().strip()

    if "InheritedRule" not in invoke():
        raise RuntimeError("Missing inherited context")
    report = {"parent_steps": count, "inherited_bytes": parent.stat().st_size}
    for phase in ("static", "appending", "after_append"):
        samples = []
        for i in range(iters + 1):
            if phase == "appending":
                with parent.open("ab") as stream:
                    tail = {"step_index": count + i, "type": "PLANNER_RESPONSE", "content": "y" * 95_000}
                    stream.write(json.dumps(tail).encode() + b"\n")
            start = time.perf_counter()
            reply = invoke()
            elapsed = (time.perf_counter() - start) * 1000
            if reply != "{}":
                raise RuntimeError("Parent append caused a spurious recovery")
            if i:
                samples.append(elapsed)
        report[phase + "_ms"] = round(median(samples), 2)
    return report


def _legacy_migration_benchmark(base: Path, iters: int, calls: int) -> dict[str, Any]:
    """Measure proof of equivalence on reserialized logs, excluding fixture generation."""
    full = base / "legacy" / "transcript_full.jsonl"
    compact = full.with_name("transcript.jsonl")
    full.parent.mkdir()
    cp = 2 * calls + 1

    def write_log(sorted_keys: bool) -> None:
        with full.open("wb") as stream:
            def emit(index: int, kind: str, content: str, **fields: Any) -> None:
                row = {"step_index": index, "created_at": "2026-12-03T01:00:00Z",
                       "type": kind, "content": content, **fields}
                stream.write(json.dumps(row, sort_keys=sorted_keys).encode() + b"\n")

            emit(0, "USER_INPUT", "First")
            for i in range(calls):
                emit(2 * i + 1, "PLANNER_RESPONSE", "",
                     tool_calls=[{"name": "run_command", "args": {"CommandLine": "echo Hi"}}])
                emit(2 * i + 2, "GENERIC", "x" * 700, status="DONE")
            emit(cp, "CHECKPOINT", "summary")

    write_log(False)
    result = ar.build_rehydration(full, up_to_checkpoint_step=cp)
    if result is None:
        raise RuntimeError("Missing migration fixture")
    cache = result[1]["sealed_cache"]
    capture = Path(cache["capture_path"])
    doc = json.loads(capture.read_bytes())
    expected = doc["meta"].pop("history_sha256")
    cache.pop("history_sha256")
    capture.write_bytes(json.dumps(doc).encode())
    cache["capture_sha256"] = hashlib.sha256(capture.read_bytes()).hexdigest()
    write_log(True)
    compact.write_bytes(full.read_bytes())
    elapsed = []
    for _ in range(iters):
        start = time.perf_counter()
        actual = ar._legacy_history_digest(compact, full, cp, cache)
        elapsed.append((time.perf_counter() - start) * 1000)
        if actual != expected:
            raise RuntimeError("Reordered tool history could not be verified")
    return {"calls": calls, "bytes": full.stat().st_size, "median_ms": round(median(elapsed), 2)}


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
                    for capture_path in sc["path"].parent.glob("recall_capture_cp*.json"):
                        capture_path.unlink()
                    t0 = time.perf_counter()
                    res = ar.build_rehydration(
                        sc["path"], up_to_checkpoint_step=sc["cp"], profile=prof, write_capture=True,
                    )
                    times_ms.append((time.perf_counter() - t0) * 1000.0)
                    if res is None or not res[1]["capture_path"]:
                        raise RuntimeError(f"No rehydration capture for {sc['name']} ({prof})")
                    last_stats = res[1]
                row["profiles"][prof] = {
                    "utf8_bytes": last_stats["utf8_bytes"],
                    "steps": last_stats["inject_steps"],
                    "files_inline": last_stats["files"],
                    "files_indexed": last_stats["indexed_files"],
                    "skills_indexed": last_stats["indexed_skills"],
                    "median_ms": round(median(times_ms), 2),
                }
            if "cursor_step" in sc:
                row["cursor_recall"] = _verify_cursor_recall(sc["path"], sc["cursor_step"], sc["expected_step"])
            results.append(row)
        search = _pending_search_benchmark(Path(td), iters)
        fork = _fork_turn_benchmark(Path(td), iters, 500 if smoke else 10_000)
        migration = _legacy_migration_benchmark(Path(td), iters, 64 if smoke else 32_000)

    return {
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "iterations": iters,
        "scenarios": results,
        "pending_search": search,
        "fork_turn": fork,
        "legacy_migration": migration,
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
    print("| Scenario | `full` | `balanced` | `progressive` (default) | `progressive` vs `full` | `progressive` Build (ms) |")
    print("| :--- | ---: | ---: | ---: | ---: | ---: |")
    for sc in report["scenarios"]:
        pf = sc["profiles"]["full"]
        pb = sc["profiles"]["balanced"]
        pp = sc["profiles"]["progressive"]
        delta_pct = ((pp["utf8_bytes"] - pf["utf8_bytes"]) / pf["utf8_bytes"] * 100.0) if pf["utf8_bytes"] else 0.0
        print(
            f"| {sc['scenario']} | {pf['utf8_bytes']:,} B ({pf['steps']}p) | "
            f"{pb['utf8_bytes']:,} B ({pb['steps']}p) | {pp['utf8_bytes']:,} B ({pp['steps']}p) | "
            f"{delta_pct:+.1f}% | {pp['median_ms']:.1f} ms |"
        )
        if "cursor_recall" in sc:
            cr = sc["cursor_recall"]
            print(
                f"\n> Lossless cursor verification on scenario 4: reconstructed **{cr['rebuilt_bytes']:,} B** "
                f"across **{cr['pages']} pages** with exact SHA-256 match (`lossless_verified={cr['lossless_verified']}`)."
            )
    print("\n> Build time includes capture writes for every profile. Payload byte counts cover injected hook bytes. Total session tokens and task outcomes depend on follow-up `--select`/`read_file` round-trips. On tiny sessions (Scenario 2), progressive indexing yields no size advantage and the shrink guard keeps small content inline.")
    print("\nUser-only archive search (median ms):")
    for row in report["pending_search"]:
        label = row["mode"]
        print(f"- {row['calls']} {label}: {row['median_ms']:.2f}")
    fork = report["fork_turn"]
    print(f"\nWarm child hook ({fork['parent_steps']} parent steps, {fork['inherited_bytes']} B; median ms): "
          f"static {fork['static_ms']}, appending {fork['appending_ms']}, after append {fork['after_append_ms']}")
    legacy = report["legacy_migration"]
    print(f"Legacy reformat verification ({legacy['calls']} calls, {legacy['bytes']} B): {legacy['median_ms']} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
