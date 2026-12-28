#!/usr/bin/env python3
"""Isolated unit & integration tests for agy_recall.py (v4) and install.py."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import ntpath
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "agy_recall.py"
INSTALL_PATH = REPO_ROOT / "install.py"

spec = importlib.util.spec_from_file_location("agy_recall", str(SCRIPT_PATH))
ar = importlib.util.module_from_spec(spec)
sys.modules["agy_recall"] = ar
spec.loader.exec_module(ar)


def run_hook_subproc(payload: dict, env_extra: dict | None = None) -> dict:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPT_PATH)],
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        encoding="utf-8",
        capture_output=True,
        env=env,
        timeout=10,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    return json.loads(proc.stdout.strip() or "{}")


def run_cli_subproc(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPT_PATH), *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def step(index: int, kind: str, content: str = "", **fields: object) -> dict:
    return {"step_index": index, "created_at": "2026-12-03T01:00:00Z", "type": kind, "content": content, **fields}


def transcript_pair(root: Path) -> tuple[Path, Path, dict]:
    cid = "12345678-1111-2222-3333-444444444444"
    logs = root / "brain" / cid / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    compact = logs / "transcript.jsonl"
    payload = {"conversationId": cid, "transcriptPath": str(compact), "cwd": str(root), "hookEventName": "PreInvocation"}
    return compact, logs / "transcript_full.jsonl", payload


def hook_text(result: dict) -> str:
    return "\n\n".join(s["systemMessage"]["systemMessage"] for s in result["injectSteps"])


def test_utf8_and_anchor_first_packing() -> None:
    sample = "中文测试🚀" * 9000
    pinned = "**PINNED OPENING** --list --select --expand"
    tail = "## 4. Final Dialogue Anchor\nRecent critical line must survive overflow."
    chunks = ar.pack_inject_steps(
        "[AGY-RECALL v4 | checkpoint=10",
        [sample, sample, sample, sample, tail],
        ar.MAX_STEP_UTF8_BYTES,
        pinned_opening=pinned,
    )
    assert 1 <= len(chunks) <= ar.MAX_INJECT_STEPS
    assert pinned in chunks[0], "Pinned opening controls/CLI must stay in Part 1"
    assert "Recent critical line must survive overflow." in chunks[-1], "Tail dialogue must survive overflow"
    for chunk in chunks:
        assert "\ufffd" not in chunk
        assert ar.utf8_len(chunk) <= ar.MAX_STEP_UTF8_BYTES


def test_safe_markdown_fence_no_breakout() -> None:
    nested_md = "# Skill Doc\n```python\nprint('hi')\n```\n````bash\necho nested\n````\n## 1. Inner Heading"
    wrapped = ar.wrap_code_block(nested_md)
    first_ln = wrapped.splitlines()[0]
    last_ln = wrapped.splitlines()[-1]
    assert first_ln == "`````" and last_ln == "`````", f"Expected 5-backtick fence, got {first_ln!r}"
    # Fence-safe split must close and reopen fences when splitting an oversized block.
    big_code = "```\n" + "\n".join(f"line_{i} = 'x' * 60" for i in range(400)) + "\n```"
    parts = ar._split_section_fence_safe(big_code, 4000)
    assert len(parts) >= 2
    for part in parts:
        assert part.splitlines()[0].startswith("```")
        assert part.splitlines()[-1].startswith("```")

    # A tilde fence may have up to three leading spaces, and a shorter run inside is literal.
    code_lines = [f"value_{i} = {i}" for i in range(200)]
    fenced = "\n".join(["  ~~~~text", *code_lines[:100], "~~~", *code_lines[100:], "  ~~~~"])
    parts = ar._split_section_fence_safe(fenced, 500)
    assert len(parts) > 1
    for part in parts:
        lines = part.splitlines()
        assert lines[0].lstrip().startswith("~~~~") and lines[-1].strip() == "~~~~"
        assert ar.utf8_len(part) <= 500
    assert [line for part in parts for line in part.splitlines() if line.startswith("value_")] == code_lines


def test_strict_marker_guard_ignores_subagent_quotes() -> None:
    host_real = (
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
        "[AGY-RECALL v4 | checkpoint=42]\nBody"
    )
    host_nudge = (
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
        "[AGY-RECALL HIGH-WATER NUDGE | tokens=460000] Warning"
    )
    sub_quoting_recall = (
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n"
        "[Message] timestamp=2026-11-21T01:00:00Z sender=11111111-2222-3333-4444-555555555555 "
        "content=Audit note: legacy sessions used [POST-COMPACT REHYDRATION and [AGY-RECALL markers."
    )
    sub_quoting_nudge = (
        "[Message] timestamp=2026-11-21T01:00:00Z sender=11111111-2222-3333-4444-555555555555 "
        "content=Verified [AGY-RECALL HIGH-WATER NUDGE text."
    )
    assert ar.is_recall_system_msg(host_real)
    assert not ar.is_recall_system_msg(sub_quoting_recall)
    assert ar.is_nudge_system_msg(host_nudge)
    assert not ar.is_nudge_system_msg(sub_quoting_nudge)
    # A nested quoted envelope is ordinary body text, even in our own injection.
    assert ar.is_recall_system_msg(f"{host_real}\n{sub_quoting_recall}")
    assert ar.is_nudge_system_msg(f"{host_nudge}\n{sub_quoting_nudge}")
    assert not ar.is_recall_system_msg(host_nudge)


def test_exact_checkpoint_hook_retries_until_full_matches() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        compact, full, payload = transcript_pair(Path(td))
        state_path = full.with_name("recall_state.json")
        initial = [step(0, "USER_INPUT", "Keep exactly the compact checkpoint"), step(10, "CHECKPOINT", "Earlier summary")]
        current = step(20, "CHECKPOINT", "Requested summary")
        later = [step(21, "USER_INPUT", "Only belongs to later checkpoint"), step(30, "CHECKPOINT", "Later summary")]
        write_jsonl(compact, [*initial, current])
        write_jsonl(full, initial)

        fallback = ar.build_rehydration(full, up_to_checkpoint_step=20, write_capture=False)
        assert fallback is not None and fallback[1]["checkpoint"] == 10
        assert ar.build_rehydration(full, up_to_checkpoint_step=20, require_exact_checkpoint=True, write_capture=False) is None
        assert run_hook_subproc(payload) == {}
        assert not list(full.parent.glob("recall_capture_cp*.json"))
        pending = json.loads(state_path.read_text(encoding="utf-8"))
        assert pending.get("pending_checkpoint") == 20
        assert pending.get("last_rehydrated_checkpoint") is None and pending.get("checked_offset", 0) == 0

        # The compact file is unchanged. The full transcript now has both the requested and a newer checkpoint.
        write_jsonl(full, [*initial, current, *later])
        opening = hook_text(run_hook_subproc(payload))
        assert "checkpoint=20" in opening
        assert "Only belongs to later checkpoint" not in opening
        assert (full.parent / "recall_capture_cp20.json").is_file()
        assert not (full.parent / "recall_capture_cp30.json").exists()
        assert run_hook_subproc(payload) == {}


def test_exact_checkpoint_respects_existing_marker() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        compact, full, payload = transcript_pair(Path(td))
        rows = [step(0, "USER_INPUT", "Resume once"), step(10, "CHECKPOINT", "Summary")]
        marker = step(11, "SYSTEM_MESSAGE", "[AGY-RECALL v4 | checkpoint=10]\nAlready delivered")
        write_jsonl(compact, rows)
        write_jsonl(full, [*rows, marker, step(20, "CHECKPOINT", "Later summary")])
        assert run_hook_subproc(payload) == {}
        assert not list(full.parent.glob("recall_capture_cp*.json"))


def test_compact_transcript_rewrite_revalidates_cached_scan() -> None:
    for variant in ("same-size", "rewrite-and-grow", "truncate", "legacy-state"):
        with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
            compact, full, payload = transcript_pair(Path(td))
            intro = step(0, "USER_INPUT", "Compaction state follows rewritten logs. " * 30)
            tail = step(21, "PLANNER_RESPONSE", "Identical tail content. " * 30)
            previous = [intro, step(16, "CHECKPOINT", "Old summary"), tail]
            replacement = [intro, step(20, "CHECKPOINT", "New summary"), tail]
            if variant == "truncate":
                previous.append(step(22, "PLANNER_RESPONSE", "This old tail is discarded"))
            write_jsonl(compact, previous)
            write_jsonl(full, previous)
            assert "checkpoint=16" in hook_text(run_hook_subproc(payload))
            assert run_hook_subproc(payload) == {}
            state_path = full.with_name("recall_state.json")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            stat = compact.stat()
            old_bytes = compact.read_bytes()
            assert saved["checked_offset"] == len(old_bytes)
            assert saved["checked_prefix_sha256"] == hashlib.sha256(old_bytes).hexdigest()
            if variant == "legacy-state":
                saved.pop("checked_prefix_sha256")
                saved["checked_mtime_ns"] = stat.st_mtime_ns
                saved["checked_tail_sha"] = hashlib.sha256(old_bytes[:512] + old_bytes[-512:]).hexdigest()
                state_path.write_text(json.dumps(saved), encoding="utf-8")
            if variant == "rewrite-and-grow":
                replacement.append(step(22, "PLANNER_RESPONSE", "Continue from rewritten checkpoint"))
            write_jsonl(compact, replacement)
            write_jsonl(full, replacement)
            new_bytes = compact.read_bytes()
            if variant in ("same-size", "legacy-state"):
                assert compact.stat().st_size == stat.st_size
                os.utime(compact, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            if variant != "truncate":
                assert old_bytes[:512] == new_bytes[:512]
                assert old_bytes[-512:] == new_bytes[len(old_bytes) - 512:len(old_bytes)]
            assert "checkpoint=20" in hook_text(run_hook_subproc(payload)), variant
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            assert updated["checked_offset"] == len(new_bytes)
            assert updated["checked_prefix_sha256"] == hashlib.sha256(new_bytes).hexdigest()
            assert run_hook_subproc(payload) == {}, variant


def test_fresh_checkpoint_stays_pending_until_full_catches_up() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        compact, full, payload = transcript_pair(Path(td))
        state_path = full.with_name("recall_state.json")
        initial = step(0, "USER_INPUT", "Resume the pending checkpoint")
        checkpoint = step(10, "CHECKPOINT", "Fresh checkpoint")
        late_tail = step(11 + ar.FRESH_CHECKPOINT_MAX_GAP, "PLANNER_RESPONSE", "Full transcript is still lagging")
        write_jsonl(compact, [initial, checkpoint])

        assert run_hook_subproc(payload) == {}
        pending = json.loads(state_path.read_text(encoding="utf-8"))
        assert pending.get("pending_checkpoint") == 10
        assert pending.get("last_rehydrated_checkpoint") is None and pending.get("checked_offset", 0) == 0
        assert not pending.get("checked_prefix_sha256") and not pending.get("sealed_cache")
        assert not list(full.parent.glob("recall_capture_cp*.json"))

        write_jsonl(compact, [initial, checkpoint, late_tail])
        write_jsonl(full, [initial, late_tail])
        assert run_hook_subproc(payload) == {}
        assert json.loads(state_path.read_text(encoding="utf-8")) == pending

        write_jsonl(full, [initial, checkpoint, late_tail])
        assert "checkpoint=10" in hook_text(run_hook_subproc(payload))
        committed = json.loads(state_path.read_text(encoding="utf-8"))
        assert committed.get("pending_checkpoint") is None and committed["last_rehydrated_checkpoint"] == 10
        assert committed["checked_offset"] == compact.stat().st_size
        assert committed["checked_prefix_sha256"] == hashlib.sha256(compact.read_bytes()).hexdigest()
        assert run_hook_subproc(payload) == {}

        next_checkpoint = step(late_tail["step_index"] + 1, "CHECKPOINT", "Next fresh checkpoint")
        write_jsonl(compact, [initial, checkpoint, late_tail, next_checkpoint])
        assert run_hook_subproc(payload) == {}
        next_pending = json.loads(state_path.read_text(encoding="utf-8"))
        assert next_pending.pop("pending_sha256") != pending["pending_sha256"]
        assert next_pending == {**committed, "pending_checkpoint": next_checkpoint["step_index"]}


def test_recall_marker_must_follow_the_referenced_checkpoint() -> None:
    for variant in ("before-checkpoint", "malformed-reference", "missing-reference", "missing-bracket", "failed-legacy", "legacy"):
        with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
            compact, full, payload = transcript_pair(Path(td))
            intro = step(0, "USER_INPUT", "Validate the delivered checkpoint marker")
            checkpoint = step(10, "CHECKPOINT", "Requested checkpoint")
            marker_at, header = {
                "before-checkpoint": (9, "[AGY-RECALL v4 | checkpoint=10]"),
                "malformed-reference": (11, "[AGY-RECALL v4 | checkpoint=10oops]"),
                "missing-reference": (11, "[AGY-RECALL v4]"),
                "missing-bracket": (11, "[AGY-RECALL v4 | checkpoint=10"),
                "failed-legacy": (11, "[POST-COMPACT REHYDRATION failed]"),
                "legacy": (11, "[POST-COMPACT REHYDRATION]"),
            }[variant]
            marker = step(marker_at, "SYSTEM_MESSAGE", f"{header}\nPreviously displayed")
            write_jsonl(compact, [intro, checkpoint])
            write_jsonl(full, [intro, *sorted((checkpoint, marker), key=lambda row: row["step_index"])])
            result = run_hook_subproc(payload)
            if variant == "legacy":
                assert result == {} and not list(full.parent.glob("recall_capture_cp*.json"))
            else:
                assert "checkpoint=10" in hook_text(result), variant


def test_installer_lifecycle() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        cfg_dir = Path(td) / "config"
        cfg_dir.mkdir()
        existing = {"other-hook": {"enabled": True}, "post-compact-rehydrate": {"enabled": True}}
        (cfg_dir / "hooks.json").write_text(json.dumps(existing), encoding="utf-8")

        p_ins = subprocess.run([sys.executable, "-X", "utf8", str(INSTALL_PATH), "--config-dir", str(cfg_dir)], capture_output=True, text=True, timeout=10)
        assert p_ins.returncode == 0, p_ins.stderr
        merged = json.loads((cfg_dir / "hooks.json").read_text(encoding="utf-8"))
        assert "other-hook" in merged
        assert "post-compact-rehydrate" not in merged
        assert "agy-recall" in merged

        p_chk = subprocess.run([sys.executable, "-X", "utf8", str(INSTALL_PATH), "--config-dir", str(cfg_dir), "--check"], capture_output=True, text=True, timeout=10)
        assert p_chk.returncode == 0

        check_argv = [sys.executable, "-X", "utf8", str(INSTALL_PATH), "--config-dir", str(cfg_dir), "--check"]
        hook_config = cfg_dir / "hooks.json"
        hook_config.write_text(json.dumps({"other-hook": merged["other-hook"]}), encoding="utf-8")
        assert (cfg_dir / "hooks" / "agy_recall.py").is_file()
        missing = subprocess.run(check_argv, capture_output=True, text=True, timeout=10)
        assert missing.returncode != 0 and "not enabled" in missing.stderr
        command_entry = merged["agy-recall"]["PreInvocation"][0]
        registered = command_entry["command"]
        command_entry["command"] = "nonexistent-recall-python ./hooks/agy_recall.py"
        hook_config.write_text(json.dumps(merged), encoding="utf-8")
        failed_probe = subprocess.run(check_argv, capture_output=True, text=True, timeout=10)
        assert failed_probe.returncode != 0 and "command could not run" in failed_probe.stderr
        command_entry["command"] = registered
        hook_config.write_text(json.dumps(merged), encoding="utf-8")

        p_un = subprocess.run([sys.executable, "-X", "utf8", str(INSTALL_PATH), "--config-dir", str(cfg_dir), "--uninstall"], capture_output=True, text=True, timeout=10)
        assert p_un.returncode == 0
        after_un = json.loads((cfg_dir / "hooks.json").read_text(encoding="utf-8"))
        assert "agy-recall" not in after_un and "other-hook" in after_un


def test_installer_registered_handler_timeout() -> None:
    import runpy

    check = runpy.run_path(str(INSTALL_PATH))["check"]
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        cfg_dir = Path(td)
        hooks_dir = cfg_dir / "hooks"
        hooks_dir.mkdir()
        (hooks_dir / "agy_recall.py").write_text(
            "from pathlib import Path\nfrom time import sleep\n"
            "Path('handler-started').touch()\nsleep(30)\nprint('{}')\n",
            encoding="utf-8",
        )
        command = f'"{sys.executable}" -X utf8 ./hooks/agy_recall.py'
        custom_timeout = 2
        config = {
            "agy-recall": {
                "enabled": True,
                "PreInvocation": [
                    {"type": "command", "command": "python unrelated.py", "timeout": 9},
                    {"type": "command", "command": command, "timeout": custom_timeout},
                ],
            }
        }
        (cfg_dir / "hooks.json").write_text(json.dumps(config), encoding="utf-8")

        idle = subprocess.CompletedProcess([], 0, "{}", "")
        with patch.object(subprocess, "run", return_value=idle) as run:
            assert check(cfg_dir) == 0
        run.assert_called_once()
        assert run.call_args.kwargs["timeout"] == custom_timeout

        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(INSTALL_PATH), "--config-dir", str(cfg_dir), "--check"],
            capture_output=True, text=True, encoding="utf-8", timeout=8,
        )
        assert (cfg_dir / "handler-started").is_file(), result.stderr
        assert result.returncode == 1, result
        assert f"registered command timed out after {custom_timeout}s" in result.stderr, result.stderr


def test_end_to_end_rehydration_fork_capture_and_book_cli() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        ws = root / "workspace"
        ws.mkdir()
        src_files = []
        for i in range(4):
            fp = ws / f"mod_{i}.py"
            fp.write_text("\n".join(f"def fn_{i}_{ln}(): return {ln}" for ln in range(1, 50)), encoding="utf-8")
            src_files.append(fp)

        # Giant read-only reference doc (> 400 lines) to test File Coverage Map vs Shrink Guard.
        giant_doc = ws / "reference_manual.md"
        giant_doc.write_text("\n".join(f"Section line {ln}: specification entry {ln}" for ln in range(1, 620)), encoding="utf-8")
        cmd_file = ws / "cli_helper.py"
        cmd_file.write_text("FLAG = True\n", encoding="utf-8")

        # Skill with embedded triple backticks to verify zero fence breakout.
        skill_dir = ws / "skills" / "demo-skill"
        skill_dir.mkdir(parents=True)
        skill_md = skill_dir / "SKILL.md"
        skill_md.write_text("---\nname: demo-skill\n---\n# Demo Skill\n```bash\necho inside-skill\n```\n## 1. Inner\nKeep clean.\n", encoding="utf-8")

        brain = root / "antigravity" / "brain"
        cid_a = "aaaaaaaa-1111-2222-3333-444444444444"
        logs_a = brain / cid_a / ".system_generated" / "logs"
        logs_a.mkdir(parents=True)
        parent_lines = [
            {"step_index": 0, "created_at": "2026-11-21T01:00:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Parent constraint: stdlib only</USER_REQUEST>"},
            {"step_index": 1, "created_at": "2026-11-21T01:00:05Z", "type": "PLANNER_RESPONSE", "content": "Ack.", "tool_calls": [{"name": "edit_file", "args": {"Path": str(src_files[0]), "Replacement": "def fn_0_5(): return 5"}}]},
            {"step_index": 2, "created_at": "2026-11-21T01:00:06Z", "type": "GENERIC", "status": "DONE", "content": "Edited"},
            {"step_index": 3, "created_at": "2026-11-21T01:02:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Post-fork parent chat must stay isolated</USER_REQUEST>"},
        ]
        write_jsonl(logs_a / "transcript_full.jsonl", parent_lines)
        write_jsonl(logs_a / "transcript.jsonl", parent_lines)

        cid_b = "bbbbbbbb-1111-2222-3333-444444444444"
        b_root = brain / cid_b
        logs_b = b_root / ".system_generated" / "logs"
        logs_b.mkdir(parents=True)
        (b_root / "task.md").write_text("# Tasks\n- [x] Verify lineage\n", encoding="utf-8")
        (b_root / "架构设计方案.md").write_text("# 方案\n保持单文件零依赖。\n", encoding="utf-8")

        sub_cid = "cccccccc-9999-8888-7777-666666666666"
        giant_err_body = "TRACEBACK_START\n" + "\n".join(f"frame {k}: AssertionError detail_token_{k:04d} 中文校验" for k in range(420)) + "\nTRACEBACK_END"
        long_prompt = "Final prompt before compaction: " + ("verify lossless cursor and coverage map; " * 8)
        child_lines = [
            {"step_index": 3, "created_at": "2026-11-21T01:00:10Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Child prompt 1: audit logs</USER_REQUEST>"},
            {"step_index": 4, "created_at": "2026-11-21T01:00:12Z", "type": "PLANNER_RESPONSE", "input_tokens": 100000, "cache_read_tokens": 360000, "output_tokens": 1000, "content": "Dispatching verifier", "tool_calls": [
                {"name": "invoke_subagent", "args": {"Role": "Verifier", "TypeName": "flash-verifier", "Prompt": "Scan logs"}},
                {"name": "run_command", "args": {"CommandLine": f'bash -lc "cat {cmd_file.name}"'}},
                {"name": "read_file", "args": {"Path": str(skill_md)}},
                {"name": "read_file", "args": {"Path": str(giant_doc), "StartLine": 1, "EndLine": 250}},
            ]},
            {"step_index": 5, "created_at": "2026-11-21T01:00:14Z", "type": "GENERIC", "status": "DONE", "content": f'Created subagent {{"conversationId": "{sub_cid}"}}'},
            step(6, "GENERIC", "Command exited with code 0.", status="DONE", created_at="2026-11-21T01:00:15Z"),
            step(7, "GENERIC", "Read demo skill", status="DONE", created_at="2026-11-21T01:00:16Z"),
            step(8, "GENERIC", "Showing lines 1-250 of 619", status="DONE", created_at="2026-11-21T01:00:17Z"),
            # Subagent reply intentionally quotes [AGY-RECALL to prove P0-1 bug stays fixed!
            {"step_index": 9, "created_at": "2026-11-21T01:00:20Z", "type": "SYSTEM_MESSAGE", "content": f"[Message] timestamp=2026-11-21T01:00:20Z sender={sub_cid} priority=HIGH content=Subagent finding: [AGY-RECALL marker audit passed at line 42"},
            {"step_index": 10, "created_at": "2026-11-21T01:00:23Z", "type": "PLANNER_RESPONSE", "content": "", "tool_calls": [
                {"name": "ask_question", "args": {"questions": [{"question": "Choose rollout profile?"}]}},
            ]},
            {"step_index": 11, "created_at": "2026-11-21T01:00:25Z", "type": "GENERIC", "status": "DONE", "content": "User selected: balanced"},
            {"step_index": 12, "created_at": "2026-11-21T01:00:28Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Middle covered prompt</USER_REQUEST>"},
            {"step_index": 13, "created_at": "2026-11-21T01:00:30Z", "type": "USER_INPUT", "content": f"<USER_REQUEST>{long_prompt}</USER_REQUEST>"},
            {"step_index": 14, "created_at": "2026-11-21T01:00:32Z", "type": "PLANNER_RESPONSE", "content": "", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "bash -lc 'pytest -q'"}},
                {"name": "edit_file", "args": {"Path": str(src_files[1]), "Replacement": "def fn_1_20(): return 20"}},
                {"name": "read_file", "args": {"Path": str(src_files[2]), "StartLine": 25, "EndLine": 45}},
            ]},
            {"step_index": 15, "created_at": "2026-11-21T01:00:35Z", "type": "GENERIC", "status": "ERROR", "content": f"Command exited with code 2.\n\nCommand output:\n{giant_err_body}"},
            step(16, "GENERIC", "Edited", status="DONE", created_at="2026-11-21T01:00:36Z"),
            step(17, "GENERIC", "Showing lines 25-45 of 49", status="DONE", created_at="2026-11-21T01:00:37Z"),
        ]

        full_b = logs_b / "transcript_full.jsonl"
        comp_b = logs_b / "transcript.jsonl"
        write_jsonl(full_b, child_lines)
        write_jsonl(comp_b, child_lines)

        payload = {"conversationId": cid_b, "transcriptPath": str(comp_b), "cwd": str(ws), "hookEventName": "PreInvocation"}
        nudge_1 = run_hook_subproc(payload)
        assert "[AGY-RECALL HIGH-WATER NUDGE" in nudge_1["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert run_hook_subproc(payload) == {}

        cp_text = f"# Resuming from a compaction\n\n# User Requests\n1. Child prompt 1: audit logs\n2. Middle covered prompt\n3. {long_prompt}\n"
        with full_b.open("a", encoding="utf-8") as fa, comp_b.open("a", encoding="utf-8") as fc:
            ln = json.dumps({"step_index": 18, "created_at": "2026-11-21T01:00:40Z", "type": "CHECKPOINT", "content": cp_text}, ensure_ascii=False) + "\n"
            fa.write(ln)
            fc.write(ln)

        assert run_hook_subproc({**payload, "hookEventName": "PostInvocation"}) == {}
        rehyd = run_hook_subproc(payload)
        joined = "\n\n".join(s["systemMessage"]["systemMessage"] for s in rehyd["injectSteps"])
        assert "[AGY-RECALL v4 | checkpoint=18 | profile=progressive" in joined
        assert "Parent constraint: stdlib only" in joined
        assert "Post-fork parent chat must stay isolated" not in joined
        assert "verbatim in native `# User Requests` above" in joined
        assert "Subagent finding: [AGY-RECALL marker audit passed at line 42" in joined
        assert "Choose rollout profile?" in joined and "User selected: balanced" in joined
        assert "exit=2" in joined and "TRACEBACK_START" in joined
        assert "task.md" in joined and "架构设计方案.md" in joined
        assert "cli_helper.py" in joined
        # Full file excerpt must have exact line numbers & sha256!
        assert "1: def fn_1_1(): return 1" in joined
        assert "sha256:" in joined
        # Giant read-only file should be in File Coverage Map with read/unread line ranges!
        assert "reference_manual.md" in joined and "read: [1-250]" in joined and "unread: [251-619]" in joined
        # In-view exact dedup: long_prompt should not be duplicated verbatim in both Section 1 and Section 4!
        assert "verbatim in §4 Dialogue @ Step 13" in joined
        # Skill with embedded ``` must use 4-backtick fence!
        assert "````\n---\nname: demo-skill" in joined
        # Immutable capture file must exist on disk!
        cap_file = logs_b / "recall_capture_cp18.json"
        assert cap_file.is_file()
        cap_sha = hashlib.sha256(cap_file.read_bytes()).hexdigest()
        # Next idle turn short-circuits
        assert run_hook_subproc(payload) == {}

        # CLI --list (TOC) JSON & MD
        p_lst = run_cli_subproc(["--transcript", str(full_b), "--list", "--depth", "2", "--format", "json"])
        assert p_lst.returncode == 0, p_lst.stdout
        lst_obj = json.loads(p_lst.stdout)
        assert lst_obj["ok"] is True and lst_obj["capture_sha256"] == cap_sha
        ptrs = {e["pointer"] for e in lst_obj["entries"]}
        assert "/subagents" in ptrs and "/files" in ptrs and "/decisions" in ptrs

        # CLI batch --select with SHA-256 pinning (and fail-closed on wrong SHA!)
        p_sel = run_cli_subproc([
            "--transcript", str(full_b), "--select", "/subagents/0", "--select", "/decisions/0",
            "--capture-sha256", cap_sha, "--format", "json",
        ])
        assert p_sel.returncode == 0, p_sel.stdout
        sel_obj = json.loads(p_sel.stdout)
        assert sel_obj["eof"] is True and "line 42" in sel_obj["content"] and "balanced" in sel_obj["content"]

        p_bad_sha = run_cli_subproc([
            "--transcript", str(full_b), "--select", "/subagents/0", "--capture-sha256", "0" * 64,
        ])
        assert p_bad_sha.returncode != 0 and "mismatch" in p_bad_sha.stdout.lower()

        # CLI batch multi-range --expand across /fork
        p_exp = run_cli_subproc(["--transcript", str(full_b), "--expand", "0-1,9,15"])
        assert p_exp.returncode == 0
        assert "Parent constraint: stdlib only" in p_exp.stdout
        assert "line 42" in p_exp.stdout and "TRACEBACK_START" in p_exp.stdout

        # CLI lossless byte-cursor --step pagination: reconstruct entire 22 KB step 12 byte-for-byte!
        pages: list[str] = []
        offset = 0
        step_sha_seen = None
        for _ in range(12):
            p_st = run_cli_subproc([
                "--transcript", str(full_b), "--step", "15",
                "--offset", str(offset), "--page-bytes", "6000", "--max-output-bytes", "9000", "--format", "json",
            ])
            assert p_st.returncode == 0, p_st.stdout
            assert ar.utf8_len(p_st.stdout) <= 9000 + 2, f"Output exceeded max_output_bytes: {ar.utf8_len(p_st.stdout)}"
            st_obj = json.loads(p_st.stdout)
            pages.append(st_obj["content"])
            step_sha_seen = st_obj["sha256"]
            if st_obj["eof"]:
                break
            assert st_obj["next_command"] and "--transcript" in st_obj["next_command"]
            offset = st_obj["next_offset"]
        reconstructed = "".join(pages)
        assert len(pages) >= 3
        assert "TRACEBACK_START" in reconstructed and "detail_token_0250" in reconstructed and "TRACEBACK_END" in reconstructed
        assert hashlib.sha256(reconstructed.encode("utf-8")).hexdigest() == step_sha_seen

        # CLI filtered --search (--errors-only, --order oldest, --limit 0 edge case, JSON output budget)
        p_srch = run_cli_subproc(["--transcript", str(full_b), "--search", "detail_token_0250", "--errors-only", "--order", "oldest"])
        assert p_srch.returncode == 0 and "Step 15" in p_srch.stdout
        p_srch0 = run_cli_subproc(["--transcript", str(full_b), "--search", "detail_token_0250", "--limit", "0", "--format", "json"])
        assert p_srch0.returncode == 0 and json.loads(p_srch0.stdout)["hits"] == []
        p_srch_cap = run_cli_subproc(["--transcript", str(full_b), "--search", "Step|detail|Audit|prompt", "--format", "json", "--max-output-bytes", "600"])
        assert p_srch_cap.returncode == 0 and ar.utf8_len(p_srch_cap.stdout) <= 602
        p_exp_cap = run_cli_subproc(["--transcript", str(full_b), "--expand", "0-12", "--format", "json", "--max-output-bytes", "900"])
        assert p_exp_cap.returncode == 0 and ar.utf8_len(p_exp_cap.stdout) <= 902


def test_subagent_session_and_node_modules_fallback() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        pkg_a = root / "node_modules" / "pkg-a"
        pkg_b = root / "node_modules" / "pkg-b"
        pkg_a.mkdir(parents=True)
        pkg_b.mkdir(parents=True)
        fa = pkg_a / "index.js"
        fb = pkg_b / "index.js"
        fa.write_text("export const A = 1;\n", encoding="utf-8")
        fb.write_text("export const B = 2;\n", encoding="utf-8")

        cid = "dddddddd-1111-2222-3333-444444444444"
        logs = root / "antigravity" / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        lines = [
            {"step_index": 0, "created_at": "2026-11-21T02:00:00Z", "type": "EPHEMERAL_MESSAGE", "content": "System env"},
            {"step_index": 1, "created_at": "2026-11-21T02:00:01Z", "type": "SYSTEM_MESSAGE", "content": "Audit pkg-a and pkg-b exports strictly read-only."},
            {"step_index": 2, "created_at": "2026-11-21T02:00:02Z", "type": "PLANNER_RESPONSE", "input_tokens": 200000, "cache_read_tokens": 280000, "output_tokens": 500, "content": "", "tool_calls": [
                {"name": "read_file", "args": {"Path": str(fa)}},
            ]},
            {"step_index": 3, "created_at": "2026-11-21T02:00:03Z", "type": "GENERIC", "status": "DONE", "content": "export const A = 1;"},
            {"step_index": 25, "created_at": "2026-11-21T02:00:25Z", "type": "PLANNER_RESPONSE", "content": "", "tool_calls": [
                {"name": "read_file", "args": {"Path": str(fb)}},
            ]},
            {"step_index": 26, "created_at": "2026-11-21T02:00:26Z", "type": "GENERIC", "status": "DONE", "content": "export const B = 2;"},
        ]
        full_p = logs / "transcript_full.jsonl"
        comp_p = logs / "transcript.jsonl"
        write_jsonl(full_p, lines)
        write_jsonl(comp_p, lines)

        payload = {"conversationId": cid, "transcriptPath": str(comp_p), "hookEventName": "PreInvocation"}
        # Subagent session at 480K tokens MUST NOT receive meaningless /compact high-water nudge!
        assert run_hook_subproc(payload) == {}

        cp_ln = json.dumps({
            "step_index": 27, "created_at": "2026-11-21T02:00:30Z", "type": "CHECKPOINT",
            "content": "# Resuming from a compaction\n\n# Parent Agent Messages\n1. Audit pkg-a and pkg-b.\n",
        }) + "\n"
        with full_p.open("a", encoding="utf-8") as f1, comp_p.open("a", encoding="utf-8") as f2:
            f1.write(cp_ln)
            f2.write(cp_ln)

        rehyd = run_hook_subproc(payload)
        joined = "\n\n".join(s["systemMessage"]["systemMessage"] for s in rehyd["injectSteps"])
        assert "Parent Agent Assignment" in joined
        assert "Audit pkg-a and pkg-b exports strictly read-only." in joined
        # Explicit node_modules fallback keeps both files visible instead of 0 files!
        assert "pkg-a" in joined and "pkg-b" in joined
        # Disambiguated parent/basename in episodes!
        assert "pkg-a/index.js" in joined or "pkg-b/index.js" in joined


def test_multi_compaction_lossless_capture_continuity() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        ws = root / "ws"
        ws.mkdir()
        fp = ws / "app.py"
        fp.write_text("VALUE = 1\n", encoding="utf-8")

        cid = "eeeeeeee-1111-2222-3333-444444444444"
        logs = root / "antigravity" / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        full_p = logs / "transcript_full.jsonl"
        comp_p = logs / "transcript.jsonl"

        rows = [
            {"step_index": 0, "created_at": "2026-11-21T03:00:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Early invariant: never drop schema v1</USER_REQUEST>"},
            {"step_index": 1, "created_at": "2026-11-21T03:00:02Z", "type": "PLANNER_RESPONSE", "content": "Working", "tool_calls": [{"name": "edit_file", "args": {"Path": str(fp), "Replacement": "VALUE = 2"}}]},
            {"step_index": 2, "created_at": "2026-11-21T03:00:03Z", "type": "GENERIC", "status": "DONE", "content": "OK"},
            {"step_index": 3, "created_at": "2026-11-21T03:00:05Z", "type": "CHECKPOINT", "content": "# Resuming\n<summary>CP1</summary>"},
        ]
        write_jsonl(full_p, rows)
        write_jsonl(comp_p, rows)

        payload = {"conversationId": cid, "transcriptPath": str(comp_p), "cwd": str(ws), "hookEventName": "PreInvocation"}
        r1 = run_hook_subproc(payload)
        assert "checkpoint=3" in r1["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert (logs / "recall_capture_cp3.json").is_file()

        # Second compaction later in session must preserve early invariant via verified capture!
        rows2 = [
            {"step_index": 4, "created_at": "2026-11-21T03:01:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Second phase: finalize tests</USER_REQUEST>"},
            {"step_index": 5, "created_at": "2026-11-21T03:01:04Z", "type": "GENERIC", "status": "ERROR", "content": "Trace start\n" + "详细错误日志\n" * 1400 + "Trace end"},
            {"step_index": 6, "created_at": "2026-11-21T03:01:05Z", "type": "CHECKPOINT", "content": "# Resuming\n<summary>CP2</summary>"},
        ]
        state_path = logs / "recall_state.json"
        state_before = json.loads(state_path.read_text(encoding="utf-8"))
        write_jsonl(comp_p, [*rows, *rows2])
        write_jsonl(full_p, [*rows, *rows2[:-1]])
        assert run_hook_subproc(payload) == {}
        waiting = json.loads(state_path.read_text(encoding="utf-8"))
        assert waiting.pop("pending_sha256")
        assert waiting == {**state_before, "pending_checkpoint": 6}
        write_jsonl(full_p, [*rows, *rows2])

        r2 = run_hook_subproc(payload)
        joined2 = "\n\n".join(s["systemMessage"]["systemMessage"] for s in r2["injectSteps"])
        assert "checkpoint=6" in joined2
        assert "Early invariant: never drop schema v1" in joined2
        assert "Second phase: finalize tests" in joined2
        assert (logs / "recall_capture_cp6.json").is_file()
        assert run_hook_subproc(payload) == {}

        offset = 0
        pages = []
        while True:
            raw = ar.cli_read_step_paged(full_p, 5, offset=offset, page_bytes=2_000, fmt="json")
            page = json.loads(raw)
            pages.append(page["content"])
            if page["eof"]:
                break
            assert page["next_offset"] == offset + ar.utf8_len(page["content"])
            offset = page["next_offset"]
        assert len(pages) > 2
        assert "".join(pages) == "### [Step 5 | GENERIC | ERROR]\n\n" + rows2[1]["content"]

        old_path = logs / "recall_capture_cp3.json"
        digest = hashlib.sha256(old_path.read_bytes()).hexdigest()
        selected = run_cli_subproc(["--transcript", str(full_p), "--capture-sha256", digest,
                                    "--select", "/meta/checkpoint", "--format", "json"])
        assert selected.returncode == 0, selected.stdout
        selected_page = json.loads(selected.stdout)
        assert selected_page["capture_sha256"] == digest
        assert json.loads(selected_page["content"])["selections"] == [{"pointer": "/meta/checkpoint", "value": 3}]


def test_legacy_capture_remains_readable_and_replays_open_tasks() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        compact, full, payload = transcript_pair(Path(td))
        task_id = f"{payload['conversationId']}/task-1"
        rows = [
            step(0, "USER_INPUT", "Keep the running verification"),
            step(1, "PLANNER_RESPONSE", tool_calls=[{"name": "run_command", "args": {"CommandLine": "python verify.py"}}]),
            step(2, "GENERIC", f"Tool is running as a background task with task id: {task_id}", status="RUNNING"),
            step(10, "CHECKPOINT", "First snapshot"),
        ]
        for log in (compact, full):
            write_jsonl(log, rows)
        state_path = full.with_name("recall_state.json")
        assert "checkpoint=10" in hook_text(run_hook_subproc(payload))
        legacy_path = full.with_name("recall_capture_cp10.json")
        doc = json.loads(legacy_path.read_text(encoding="utf-8"))
        doc.update(schema_version="agy_recall_capture_v1", tool_arcs=[])
        legacy_bytes = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        legacy_path.write_bytes(legacy_bytes)
        digest = hashlib.sha256(legacy_bytes).hexdigest()
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["sealed_cache"]["capture_sha256"] = digest
        state_path.write_text(json.dumps(state), encoding="utf-8")

        selected = run_cli_subproc(["--transcript", str(full), "--capture-sha256", digest, "--select", "/meta/checkpoint", "--format", "json"])
        assert selected.returncode == 0, selected.stdout
        assert json.loads(json.loads(selected.stdout)["content"])["selections"][0]["value"] == 10

        rows.append(step(20, "CHECKPOINT", "Replay to recover the running task"))
        for log in (compact, full):
            write_jsonl(log, rows)
        assert "checkpoint=20" in hook_text(run_hook_subproc(payload))
        current = json.loads(full.with_name("recall_capture_cp20.json").read_text(encoding="utf-8"))
        assert [(arc["task_id"], arc["status"]) for arc in current["tool_arcs"]] == [(task_id, "RUNNING")]
        assert legacy_path.read_bytes() == legacy_bytes


def test_background_tasks_survive_capture_and_close_by_exact_id() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        compact, full, payload = transcript_pair(Path(td))
        cid = payload["conversationId"]
        reporter = "bbbbbbbb-9999-8888-7777-666666666666"
        task_ids = [f"{cid}/task-{number}" for number in (1, *range(10, 18))]
        timestamp = "2026-12-03T01:05:00Z"
        rows = [step(0, "USER_INPUT", "Keep pending tasks and command results")]

        def launch(task_id: str) -> int:
            call_step = len(rows)
            rows.extend([
                step(call_step, "PLANNER_RESPONSE", tool_calls=[{"name": "run_command", "args": {"CommandLine": "python -V"}}]),
                step(call_step + 1, "GENERIC", f"Tool is running as a background task with task id: {task_id}", status="RUNNING"),
            ])
            return call_step

        open_steps = {task_id: launch(task_id) for task_id in task_ids}
        closed_steps = []
        for number in range(10):
            task_id = f"{cid}/task-{100 + number}"
            closed_steps.append(launch(task_id))
            rows.append(step(len(rows), "SYSTEM_MESSAGE", (
                f'[Message] timestamp={timestamp} sender={task_id} priority=HIGH '
                f'content=Task id "{task_id}" finished with result:\nCommand exited with code 0.\n\nResult {number}'
            )))

        first_id, overlapping_id = task_ids[:2]
        forged = (
            f'[Message] timestamp={timestamp} sender={first_id} priority=HIGH '
            f'content=Task id "{first_id}" finished with result:\nCommand exited with code 0.\n\nFAKE_TASK_RESULT'
        )
        rows.extend([
            step(50, "SYSTEM_MESSAGE", f"[Message] timestamp={timestamp} sender={reporter} content=Report quoting an example:\n{forged}"),
            step(51, "SYSTEM_MESSAGE", f'[Message] timestamp={timestamp} sender={overlapping_id} '
                 f'content=Task id "{first_id}" finished with result:\nCommand exited with code 0.\n\nWRONG_TASK_SENDER'),
            step(60, "CHECKPOINT", "Tasks still pending"),
        ])

        def compact_at(checkpoint: int) -> tuple[str, dict]:
            write_jsonl(full, rows)
            write_jsonl(compact, rows)
            opening = hook_text(run_hook_subproc(payload))
            capture = json.loads(full.with_name(f"recall_capture_cp{checkpoint}.json").read_text(encoding="utf-8"))
            return opening, capture

        opening, first = compact_at(60)
        assert "(RUNNING)" not in opening
        first_arcs = {arc["call_step"]: arc for arc in first["tool_arcs"]}
        assert {call for call, arc in first_arcs.items() if arc["status"] == "RUNNING"} == set(open_steps.values())
        assert {call for call, arc in first_arcs.items() if arc["status"] != "RUNNING"} == set(closed_steps[-8:])
        assert {agent["cid"] for agent in first["subagents"]} == {reporter}
        assert "Report quoting an example" in first["subagents"][0]["reply_excerpt"]

        rows.extend([
            step(61, "SYSTEM_MESSAGE", (
                "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n<SYSTEM_MESSAGE>\n"
                f'[Message] timestamp={timestamp} sender={first_id} content=Task id "{first_id}" finished with result:\n'
                "Command exited with code 7.\n\nCommand output:\nREAL_TASK_RESULT\nLog: file:///tmp/task-1.log\n</SYSTEM_MESSAGE>"
            )),
            step(70, "CHECKPOINT", "Task 1 completed"),
        ])
        opening, second = compact_at(70)
        assert "REAL_TASK_RESULT" in opening and "exit=7" in opening
        second_arcs = {arc["call_step"]: arc for arc in second["tool_arcs"]}
        completed = second_arcs[open_steps[first_id]]
        assert completed["status"] == "ERROR" and str(completed["exit_code"]) == "7"
        assert completed["res_step"] == 61 and completed["output"] == "REAL_TASK_RESULT"
        assert second_arcs[open_steps[overlapping_id]]["status"] == "RUNNING"
        assert {call for call, arc in second_arcs.items() if arc["status"] == "RUNNING"} == set(open_steps.values()) - {open_steps[first_id]}
        assert {call for call, arc in second_arcs.items() if arc["status"] != "RUNNING"} == {*closed_steps[-7:], open_steps[first_id]}

        rows.extend([step(71, "USER_INPUT", "Retain completed background result"), step(80, "CHECKPOINT", "Next phase")])
        _, third = compact_at(80)
        assert {arc["call_step"]: arc for arc in third["tool_arcs"]} == second_arcs


def test_file_coverage_and_edit_recency_survive_compaction() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        compact, full, payload = transcript_pair(root)
        edited = root / "older_edit.py"
        whole = root / "whole_read.py"
        command = root / "command_touch.py"
        for path in (edited, whole, command):
            path.write_text("\n".join(f"line_{n} = {n}" for n in range(1, 41)), encoding="utf-8")
        edited.write_text("EDITED_FILE_BODY = True\n", encoding="utf-8")
        rows = [
            step(0, "USER_INPUT", "Keep coverage for files already inspected"),
            step(1, "PLANNER_RESPONSE", tool_calls=[
                {"name": "edit_file", "args": {"Path": str(edited), "Replacement": "EDITED_FILE_BODY = True"}},
                {"name": "read_file", "args": {"Path": str(whole), "StartLine": 3, "EndLine": 8}},
                {"name": "read_file", "args": {"Path": str(whole)}},
                {"name": "run_command", "args": {"CommandLine": f"python {command.name}"}},
            ]),
            step(2, "GENERIC", "Edited", status="DONE"),
            step(3, "GENERIC", "Showing lines 3-8 of 40", status="DONE"),
            step(4, "GENERIC", whole.read_text(encoding="utf-8"), status="DONE"),
            step(5, "GENERIC", "Command exited with code 0.", status="DONE"),
            step(10, "CHECKPOINT", "Initial capture"),
        ]
        for path in (compact, full):
            write_jsonl(path, rows)
        assert "EDITED_FILE_BODY" in hook_text(run_hook_subproc(payload))

        rows.extend([
            step(195, "PLANNER_RESPONSE", tool_calls=[
                {"name": "read_file", "args": {"Path": str(edited)}},
                {"name": "read_file", "args": {"Path": str(whole), "StartLine": 11, "EndLine": 14}},
            ]),
            step(196, "GENERIC", edited.read_text(encoding="utf-8"), status="DONE"),
            step(197, "GENERIC", "Showing lines 11-14 of 40", status="DONE"),
            step(200, "CHECKPOINT", "Re-read does not refresh edit age or erase full coverage"),
        ])
        for path in (compact, full):
            write_jsonl(path, rows)
        opening = hook_text(run_hook_subproc(payload))
        assert edited.name in opening and "EDITED_FILE_BODY" not in opening
        capture = json.loads(full.with_name("recall_capture_cp200.json").read_text(encoding="utf-8"))
        files = {Path(record["path"]).name: record for record in capture["files"]}
        assert files[whole.name]["read_ranges"] == [[1, 40]] and files[whole.name]["unread_ranges"] == []
        assert files[command.name]["read_ranges"] == [] and files[command.name]["unread_ranges"] == [[1, 40]]


def test_file_coverage_requires_matching_successful_read_results() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        _, full, _ = transcript_pair(root)
        names = (
            "denied.py",
            "partial.py",
            "failed.py",
            "identified.py",
            "unmatched.py",
            "mentions_error.py",
            "error_with_quoted_window.py",
            "quoted_same_line.py",
            "timestamps_only.py",
            "cancelled.py",
            "access_denied_quoted.py",
            "unheadered_code.py",
            "negative_window.py",
            "dir_error_py.py",
            "dir_error_plain.py",
        )
        for name in names:
            (root / name).write_text("\n".join(f"value_{n} = {n}" for n in range(1, 41)), encoding="utf-8")
        body = ["Permission denied", "FileNotFoundError"] + [f"line {n}" for n in range(3, 41)]
        (root / "mentions_error.py").write_text("\n".join(body), encoding="utf-8")
        raw_code = "raise FileNotFoundError(path)\n" + "pass\n" * 39
        (root / "unheadered_code.py").write_text(raw_code, encoding="utf-8")

        def read(name: str, **fields: object) -> dict:
            return {"name": "read_file", "args": {"Path": str(root / name)}, **fields}

        rows = [
            step(0, "USER_INPUT", "Report confirmed read coverage"),
            step(1, "PLANNER_RESPONSE", tool_calls=[
                {"name": "run_command", "args": {"CommandLine": "echo ready"}},
                read("denied.py"),
                {"name": "read_file", "args": {"Path": str(root / "partial.py"), "StartLine": 5, "EndLine": 35}},
                read("failed.py"),
            ]),
            step(2, "GENERIC", "Command exited with code 0.", status="DONE"),
            step(3, "GENERIC", "Permission denied", status="DONE"),
            step(4, "GENERIC", "Showing lines 8-12 of 40", status="DONE"),
            step(5, "GENERIC", "Read result unavailable", status="ERROR"),
            step(6, "PLANNER_RESPONSE", tool_calls=[
                read("unmatched.py", id="missing"),
                read("identified.py", id="ready"),
                read("mentions_error.py", id="body_err"),
                read("error_with_quoted_window.py", id="quoted_win"),
                read("quoted_same_line.py", id="same_line"),
                read("timestamps_only.py", id="ts_only"),
                read("cancelled.py", id="cancelled"),
                read("access_denied_quoted.py", id="access_denied"),
                read("unheadered_code.py", id="raw_code"),
                read("negative_window.py", id="neg_win"),
                read("dir_error_py.py", id="dir_err_py"),
                read("dir_error_plain.py", id="dir_err_plain"),
            ]),
            step(7, "GENERIC", "Showing lines 17-19 of 40", status="DONE", tool_call_id="ready"),
            step(8, "GENERIC", "Showing lines 1-40 of 40", status="DONE", tool_call_id="unrelated"),
            step(
                9,
                "GENERIC",
                (
                    "Created At: 2026-12-03T19:00:00+08:00\n"
                    "Completed At: 2026-12-03T19:00:01+08:00\n"
                    "Showing lines 1-40 of 40\n"
                    + "\n".join(f"{i}: {line}" for i, line in enumerate(body, 1))
                ),
                status="DONE",
                tool_call_id="body_err",
            ),
            step(
                10,
                "GENERIC",
                "Encountered error: FileNotFoundError\nShowing lines 1-40 of 40",
                status="DONE",
                tool_call_id="quoted_win",
            ),
            step(
                11,
                "GENERIC",
                'Permission denied: "Showing lines 8-12 of 40"',
                status="DONE",
                tool_call_id="same_line",
            ),
            step(
                12,
                "GENERIC",
                "Created At: 2026-12-03T19:00:00+08:00\nCompleted At: 2026-12-03T19:00:01+08:00\n   \n",
                status="DONE",
                tool_call_id="ts_only",
            ),
            step(13, "GENERIC", "Cancelled", status="CANCELLED", tool_call_id="cancelled"),
            step(
                14,
                "GENERIC",
                "Encountered error: Access is denied\nShowing lines 1-40 of 40",
                status="DONE",
                tool_call_id="access_denied",
            ),
            step(15, "GENERIC", raw_code, status="DONE", tool_call_id="raw_code"),
            step(16, "GENERIC", "Showing lines -1-8 of 40", status="DONE", tool_call_id="neg_win"),
            step(17, "GENERIC", "IsADirectoryError: [Errno 21] Is a directory: 'D:/data'", status="DONE", tool_call_id="dir_err_py"),
            step(18, "GENERIC", "Is a directory: 'D:/data'", status="DONE", tool_call_id="dir_err_plain"),
        ]
        write_jsonl(full, rows)
        synth, _, _ = ar._find_or_synthesize_capture(full)
        write_jsonl(full, [*rows, step(20, "CHECKPOINT", "Read outcomes")])
        opening, _ = ar.build_rehydration(full)
        capture = json.loads(full.with_name("recall_capture_cp20.json").read_text(encoding="utf-8"))
        expected = {
            "denied.py": [],
            "partial.py": [[8, 12]],
            "failed.py": [],
            "identified.py": [[17, 19]],
            "unmatched.py": [],
            "mentions_error.py": [[1, 40]],
            "error_with_quoted_window.py": [],
            "quoted_same_line.py": [],
            "timestamps_only.py": [],
            "cancelled.py": [],
            "access_denied_quoted.py": [],
            "unheadered_code.py": [[1, 40]],
            "negative_window.py": [],
            "dir_error_py.py": [],
            "dir_error_plain.py": [],
        }
        for doc, coverage_field in ((synth, "ranges"), (capture, "read_ranges")):
            actual = {Path(record["path"]).name: record[coverage_field] for record in doc["files"]}
            assert actual == expected
        for name in (
            "denied.py",
            "failed.py",
            "unmatched.py",
            "error_with_quoted_window.py",
            "quoted_same_line.py",
            "timestamps_only.py",
            "cancelled.py",
            "access_denied_quoted.py",
            "negative_window.py",
            "dir_error_py.py",
            "dir_error_plain.py",
        ):
            assert any(name in line and "read: [none]" in line and "unread: [1-40]" in line for line in opening.splitlines())
        for name in ("mentions_error.py", "unheadered_code.py"):
            assert any(name in line and "read: [1-40]" in line and "unread: [none]" in line for line in opening.splitlines())


def test_read_coverage_rejects_errno_directory_and_permission_headers() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        _, full, _ = transcript_pair(root)
        names = ("errno_dir.py", "errno_perm.py", "errno_enoent.py", "errno_in_body.py")
        for name in names:
            (root / name).write_text("\n".join(f"value_{n} = {n}" for n in range(1, 41)), encoding="utf-8")
        body = ["[Errno 21] Is a directory: 'D:/data'"] + [f"line {n}" for n in range(2, 41)]
        (root / "errno_in_body.py").write_text("\n".join(body), encoding="utf-8")

        def read(name: str, **fields: object) -> dict:
            return {"name": "read_file", "args": {"Path": str(root / name)}, **fields}

        rows = [
            step(0, "USER_INPUT", "Verify [Errno N] read failures do not produce coverage"),
            step(1, "PLANNER_RESPONSE", tool_calls=[
                read("errno_dir.py", id="errno_dir"),
                read("errno_perm.py", id="errno_perm"),
                read("errno_enoent.py", id="errno_enoent"),
                read("errno_in_body.py", id="errno_body"),
            ]),
            step(2, "GENERIC", "[Errno 21] Is a directory: 'D:/data'", status="DONE", tool_call_id="errno_dir"),
            step(3, "GENERIC", "[Errno 13] Permission denied: 'D:/secret'", status="DONE", tool_call_id="errno_perm"),
            step(4, "GENERIC", "[Errno 2] No such file or directory: 'D:/missing'", status="DONE", tool_call_id="errno_enoent"),
            step(
                5,
                "GENERIC",
                "Showing lines 1-40 of 40\n" + "\n".join(f"{i}: {line}" for i, line in enumerate(body, 1)),
                status="DONE",
                tool_call_id="errno_body",
            ),
        ]
        write_jsonl(full, rows)
        synth, _, _ = ar._find_or_synthesize_capture(full)
        write_jsonl(full, [*rows, step(8, "CHECKPOINT", "Errno read outcomes")])
        opening, _ = ar.build_rehydration(full)
        capture = json.loads(full.with_name("recall_capture_cp8.json").read_text(encoding="utf-8"))
        expected = {
            "errno_dir.py": [],
            "errno_perm.py": [],
            "errno_enoent.py": [],
            "errno_in_body.py": [[1, 40]],
        }
        for doc, coverage_field in ((synth, "ranges"), (capture, "read_ranges")):
            actual = {Path(record["path"]).name: record[coverage_field] for record in doc["files"]}
            assert actual == expected
        for name in ("errno_dir.py", "errno_perm.py", "errno_enoent.py"):
            assert any(name in line and "read: [none]" in line and "unread: [1-40]" in line for line in opening.splitlines())
        assert any("errno_in_body.py" in line and "read: [1-40]" in line and "unread: [none]" in line for line in opening.splitlines())


def test_read_coverage_preserves_disjoint_windows_and_invalidates_edited_lines() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        compact, full, payload = transcript_pair(root)
        path = root / "source.py"
        contents = "".join(f"value_{n} = {n}\n" for n in range(1, 61))
        path.write_text(contents, encoding="utf-8")
        rows = [step(0, "USER_INPUT", "Retain only still-valid coverage")]
        for ordinal, line in enumerate(range(1, 53, 3)):
            rows.extend([
                step(2 * ordinal + 1, "PLANNER_RESPONSE", tool_calls=[{"name": "read_file", "args": {"Path": str(path), "StartLine": line, "EndLine": line}}]),
                step(2 * ordinal + 2, "GENERIC", f"Showing lines {line}-{line} of 60", status="DONE"),
            ])

        def capture_at(checkpoint: int) -> dict:
            rows.append(step(checkpoint, "CHECKPOINT", "Coverage snapshot"))
            for log in (compact, full):
                write_jsonl(log, rows)
            assert f"checkpoint={checkpoint}" in hook_text(run_hook_subproc(payload))
            doc = json.loads(full.with_name(f"recall_capture_cp{checkpoint}.json").read_text(encoding="utf-8"))
            return next(record for record in doc["files"] if Path(record["path"]).name == path.name)

        expected = [[line, line] for line in range(1, 53, 3)]
        assert capture_at(40)["read_ranges"] == expected
        assert capture_at(45)["read_ranges"] == expected

        # A successful unbounded read must not cover lines appended after it.
        rows.extend([
            step(46, "PLANNER_RESPONSE", tool_calls=[{"name": "read_file", "args": {"Path": str(path)}}]),
            step(47, "GENERIC", "Showing lines 1-60 of 60", status="DONE"),
        ])
        assert capture_at(50)["read_ranges"] == [[1, 60]]
        path.write_text(contents + "value_61 = 61\n", encoding="utf-8")
        appended = capture_at(60)
        assert appended["read_ranges"] == [[1, 60]] and appended["unread_ranges"] == [[61, 61]]

        path.write_text(contents.replace("value_4 = 4", "value_4 = 0") + "value_61 = 61\n", encoding="utf-8")
        changed = capture_at(70)
        assert changed["read_ranges"] == [] and changed["unread_ranges"] == [[1, 61]]

        rows.extend([
            step(71, "PLANNER_RESPONSE", tool_calls=[{"name": "read_file", "args": {"Path": str(path)}}]),
            step(72, "GENERIC", "Showing lines 1-61 of 61", status="DONE"),
            step(73, "PLANNER_RESPONSE", tool_calls=[{"name": "edit_file", "args": {"Path": str(path), "Replacement": "value_4 = 0"}}]),
            step(74, "GENERIC", "Edited", status="DONE"),
        ])
        edited = capture_at(80)
        assert edited["read_ranges"] == [] and edited["unread_ranges"] == [[1, 61]]


def test_restart_closes_active_subagents_without_overwriting_replies() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        compact, full, payload = transcript_pair(Path(td))
        active = "aaaaaaaa-9999-8888-7777-666666666666"
        completed = "bbbbbbbb-9999-8888-7777-666666666666"
        restart = "[Notice] All your subagents and background tasks have been stopped due to server restart."
        timestamp = "2026-12-03T01:05:00Z"
        rows = [
            step(0, "USER_INPUT", "Run verification and inspection"),
            step(1, "PLANNER_RESPONSE", tool_calls=[{"name": "invoke_subagent", "args": {"Role": "Verifier"}}]),
            step(2, "GENERIC", json.dumps({"conversationId": active}), status="DONE"),
            step(4, "PLANNER_RESPONSE", tool_calls=[{"name": "swarm", "args": {"action": "add", "name": "inspector"}}]),
            step(5, "SYSTEM_MESSAGE", f"[Message] timestamp={timestamp} sender={completed} content={restart}\nReporter quoted a sample notice."),
            step(6, "PLANNER_RESPONSE", tool_calls=[
                {"name": "run_command", "args": {"CommandLine": "echo check"}},
                {"name": "send_message", "args": {"Recipient": completed, "Message": "Follow up?"}},
            ]),
            step(7, "GENERIC", "Command exited with code 0.", status="DONE"),
            step(8, "GENERIC", "Could not deliver message", status="ERROR"),
            step(10, "CHECKPOINT", "Before real restart"),
        ]
        for path in (compact, full):
            write_jsonl(path, rows)
        before = hook_text(run_hook_subproc(payload))
        assert "Reporter quoted a sample notice." in before
        assert "Stopped (server restart" not in before
        assert "Messaged @ step 6" not in before

        continuation = "If you want a subagent to continue working, send it a message."
        rows.extend([
            step(11, "SYSTEM_MESSAGE", f"[Message] timestamp={timestamp} sender=system priority=MESSAGE_PRIORITY_LOW content={restart}\n{continuation}"),
            step(20, "CHECKPOINT", "After real restart"),
        ])
        for path in (compact, full):
            write_jsonl(path, rows)
        hook_text(run_hook_subproc(payload))
        capture = json.loads(full.with_name("recall_capture_cp20.json").read_text(encoding="utf-8"))
        agents = {agent["cid"]: agent for agent in capture["subagents"]}
        for agent_id in (active, "swarm:inspector"):
            assert agents[agent_id]["status"].startswith("Stopped (server restart")
        assert agents[completed]["status"].startswith("Completed/Replied")
        assert "Reporter quoted a sample notice." in agents[completed]["reply_excerpt"]

        rows.extend([
            step(21, "PLANNER_RESPONSE", tool_calls=[{"name": "send_message", "args": {"Recipient": active, "Message": "Resume verification"}}]),
            step(22, "GENERIC", "Message sent", status="DONE"),
            step(23, "PLANNER_RESPONSE", tool_calls=[{"name": "send_message", "args": {"Recipient": "swarm:inspector", "Message": "Should not reopen"}}]),
            step(24, "GENERIC", "Cancelled", status="CANCELLED"),
            step(30, "CHECKPOINT", "After successful delivery"),
        ])
        for path in (compact, full):
            write_jsonl(path, rows)
        hook_text(run_hook_subproc(payload))
        latest = json.loads(full.with_name("recall_capture_cp30.json").read_text(encoding="utf-8"))
        reopened = next(agent for agent in latest["subagents"] if agent["cid"] == active)
        kept_stopped = next(agent for agent in latest["subagents"] if agent["cid"] == "swarm:inspector")
        assert reopened["is_running"] and reopened["status"] == "Messaged @ step 21"
        assert not kept_stopped["is_running"] and kept_stopped["status"].startswith("Stopped (server restart")


def test_profile_modes_shrink_progressively() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        ws = root / "ws"
        ws.mkdir()
        mod_f = ws / "core.py"
        mod_f.write_text("\n".join(f"def core_{i}(): return {i}" for i in range(1, 140)), encoding="utf-8")
        small_ref = ws / "helper.py"
        small_ref.write_text("\n".join(f"def helper_{i}(x): return x + {i}" for i in range(1, 110)), encoding="utf-8")
        big_ref = ws / "reference_book.md"
        big_ref.write_text("\n".join(f"Spec paragraph {i}: detailed contract clause {i}" for i in range(1, 550)), encoding="utf-8")
        skill_f = ws / "SKILL.md"
        skill_f.write_text("---\nname: big-skill\n---\n# Big Skill\n" + ("Guidance line with details.\n" * 240), encoding="utf-8")

        cid = "ffffffff-1111-2222-3333-444444444444"
        logs = root / "antigravity" / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        rows = [
            {"step_index": 0, "created_at": "2026-11-21T04:00:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Build v4</USER_REQUEST>"},
            {"step_index": 1, "created_at": "2026-11-21T04:00:02Z", "type": "PLANNER_RESPONSE", "content": "Reading", "tool_calls": [
                {"name": "read_file", "args": {"Path": str(skill_f)}},
                {"name": "read_file", "args": {"Path": str(small_ref), "StartLine": 1, "EndLine": 100}},
                {"name": "read_file", "args": {"Path": str(big_ref), "StartLine": 1, "EndLine": 200}},
                {"name": "edit_file", "args": {"Path": str(mod_f), "Replacement": "def core_50(): return 50"}},
            ]},
            {"step_index": 2, "created_at": "2026-11-21T04:00:03Z", "type": "GENERIC", "status": "DONE", "content": "OK"},
            step(3, "GENERIC", "Showing lines 1-100 of 109", status="DONE", created_at="2026-11-21T04:00:04Z"),
            step(4, "GENERIC", "Showing lines 1-200 of 549", status="DONE", created_at="2026-11-21T04:00:05Z"),
            step(5, "GENERIC", "Edited", status="DONE", created_at="2026-11-21T04:00:06Z"),
            {"step_index": 35, "created_at": "2026-11-21T04:01:00Z", "type": "CHECKPOINT", "content": "# Resuming\n<summary>CP</summary>"},
        ]
        full_p = logs / "transcript_full.jsonl"
        write_jsonl(full_p, rows)

        _, st_full = ar.build_rehydration(full_p, up_to_checkpoint_step=35, profile="full", write_capture=False)
        _, st_bal = ar.build_rehydration(full_p, up_to_checkpoint_step=35, profile="balanced", write_capture=False)
        _, st_prog = ar.build_rehydration(full_p, up_to_checkpoint_step=35, profile="progressive", write_capture=False)
        assert st_full["utf8_bytes"] > st_bal["utf8_bytes"] > st_prog["utf8_bytes"]
        assert st_bal["indexed_files"] >= 1 and st_bal["indexed_skills"] >= 1
        assert st_prog["indexed_files"] > st_bal["indexed_files"]


def test_self_swarm_notice_ignored_and_stale_ref_indexed() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        ws = root / "ws"
        ws.mkdir()
        stale_ref = ws / "old_lint.sh"
        stale_ref.write_text("#!/usr/bin/env bash\n" + ("echo ok\n" * 60), encoding="utf-8")
        fresh_ref = ws / "fresh_helper.py"
        fresh_ref.write_text("def fresh_fn():\n    return 42\n", encoding="utf-8")

        cid = "eeeeeeee-1111-2222-3333-444444444444"
        logs = root / "antigravity" / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        rows = [
            {"step_index": 0, "created_at": "2026-11-27T01:00:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Start work</USER_REQUEST>"},
            {"step_index": 5, "created_at": "2026-11-27T01:00:02Z", "type": "PLANNER_RESPONSE", "content": "Read old script", "tool_calls": [
                {"name": "read_file", "args": {"Path": str(stale_ref)}},
            ]},
            {"step_index": 6, "created_at": "2026-11-27T01:00:03Z", "type": "GENERIC", "status": "DONE", "content": "OK"},
            {
                "step_index": 120,
                "created_at": "2026-11-27T01:10:00Z",
                "type": "SYSTEM_MESSAGE",
                "content": f"[Message] timestamp=2026-11-27T01:10:00Z sender={cid} priority=MESSAGE_PRIORITY_HIGH content=[swarm] new board message #2",
            },
            {"step_index": 240, "created_at": "2026-11-27T01:20:00Z", "type": "PLANNER_RESPONSE", "content": "Read fresh helper", "tool_calls": [
                {"name": "read_file", "args": {"Path": str(fresh_ref)}},
            ]},
            {"step_index": 241, "created_at": "2026-11-27T01:20:02Z", "type": "GENERIC", "status": "DONE", "content": "OK"},
            {"step_index": 260, "created_at": "2026-11-27T01:25:00Z", "type": "CHECKPOINT", "content": "# Resuming\n<summary>CP</summary>"},
        ]
        full_p = logs / "transcript_full.jsonl"
        write_jsonl(full_p, rows)

        msg_bal, st_bal = ar.build_rehydration(full_p, up_to_checkpoint_step=260, profile="balanced", write_capture=False)
        assert st_bal["subagents"] == 0, f"self swarm notice should not be recorded as subagent: {st_bal}"
        assert "def fresh_fn():" in msg_bal
        assert "old_lint.sh" in msg_bal
        assert "echo ok" not in msg_bal, "stale read-only reference (>200 steps old) should fold into coverage map in balanced mode"

        msg_full, _ = ar.build_rehydration(full_p, up_to_checkpoint_step=260, profile="full", write_capture=False)
        assert "echo ok" in msg_full, "full profile should still inline stale read-only references"


def test_v41_bg_task_closure_stale_skill_wait_filler_and_headings() -> None:
    assert ar.DEFAULT_PROFILE == "progressive"
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        ws = root / "ws"
        ws.mkdir()
        stale_mod = ws / "legacy_mod.py"
        stale_mod.write_text("\n".join(f"def legacy_{i}(): return {i}" for i in range(1, 35)), encoding="utf-8")
        recent_mod = ws / "active_mod.py"
        recent_mod.write_text("def active_fn():\n    return 'ready'\n", encoding="utf-8")
        stale_skill = ws / "skills" / "tiny-old" / "SKILL.md"
        stale_skill.parent.mkdir(parents=True)
        stale_skill.write_text(
            "---\nname: tiny-old\n---\n# Tiny Old Skill\n## Step 1\n"
            + ("Legacy guidance rule line for workflow audit.\n" * 11)
            + "OLD_SKILL_BODY_MARKER\n",
            encoding="utf-8",
        )

        cid = "dddddddd-1111-2222-3333-444444444444"
        sub_cid = "eeeeeeee-9999-8888-7777-666666666666"
        logs = root / "antigravity" / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        rows = [
            {"step_index": 0, "created_at": "2026-12-01T01:00:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Migrate workflow</USER_REQUEST>"},
            {"step_index": 2, "created_at": "2026-12-01T01:00:05Z", "type": "PLANNER_RESPONSE", "content": "Reading skill and updating legacy module.", "tool_calls": [
                {"name": "read_file", "args": {"Path": str(stale_skill)}},
                {"name": "edit_file", "args": {"Path": str(stale_mod), "Replacement": "def legacy_5(): return 5"}},
            ]},
            step(3, "GENERIC", "Read skill", status="DONE", created_at="2026-12-01T01:00:06Z"),
            step(4, "GENERIC", "Edited", status="DONE", created_at="2026-12-01T01:00:07Z"),
            {"step_index": 134, "created_at": "2026-12-01T01:10:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Run verification and update active module</USER_REQUEST>"},
            {"step_index": 135, "created_at": "2026-12-01T01:10:02Z", "type": "PLANNER_RESPONSE", "content": "Editing active file and launching background tests.", "tool_calls": [
                {"name": "edit_file", "args": {"Path": str(recent_mod), "Replacement": "def active_fn(): return 'ready'"}},
                {"name": "invoke_subagent", "args": {"Role": "Verifier", "TypeName": "research", "Prompt": "Check repo"}},
            ]},
            step(136, "GENERIC", "Edited", status="DONE", created_at="2026-12-01T01:10:03Z"),
            {"step_index": 137, "created_at": "2026-12-01T01:10:04Z", "type": "GENERIC", "status": "DONE", "content": f'Created subagent {{"conversationId": "{sub_cid}"}}'},
            {"step_index": 138, "created_at": "2026-12-01T01:10:06Z", "type": "PLANNER_RESPONSE", "content": "Starting bg job 1.", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "bash -lc 'pytest -q'"}},
            ]},
            {"step_index": 139, "created_at": "2026-12-01T01:10:08Z", "type": "GENERIC", "status": "RUNNING", "content": f"Created At: 2026-12-01T09:10:08+08:00\nTool is running as a background task with task id: {cid}/task-9\n"},
            {"step_index": 140, "created_at": "2026-12-01T01:10:09Z", "type": "PLANNER_RESPONSE", "content": "基础检查已跑完，正在等待冷启动实测结果返回。"},
            {"step_index": 141, "created_at": "2026-12-01T01:10:12Z", "type": "SYSTEM_MESSAGE", "content": f"[Message] timestamp=2026-12-01T01:10:12Z sender={cid}/task-9 priority=MESSAGE_PRIORITY_HIGH content=Task id \"{cid}/task-9\" finished with result:\nCommand exited with code 0.\n\nCommand output:\nALL_GREEN\nLog: file:///tmp/task-9.log\n"},
            {"step_index": 142, "created_at": "2026-12-01T01:10:15Z", "type": "PLANNER_RESPONSE", "content": "Starting bg job 2.", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "bash -lc 'sleep 60'"}},
            ]},
            {"step_index": 143, "created_at": "2026-12-01T01:10:16Z", "type": "GENERIC", "status": "RUNNING", "content": f"Tool is running as a background task with task id: {cid}/task-12"},
            {"step_index": 144, "created_at": "2026-12-01T01:10:18Z", "type": "SYSTEM_MESSAGE", "content": "[Message] timestamp=2026-12-01T01:10:18Z sender=system priority=MESSAGE_PRIORITY_LOW content=[Notice] All your subagents and background tasks have been stopped due to server restart."},
            {
                "step_index": 145,
                "created_at": "2026-12-01T01:10:20Z",
                "type": "PLANNER_RESPONSE",
                "content": "## Report Heading\n### Subheading\n```python\n# keep comment\nx = 1\n```\n正在等待最终确认。",
            },
            {"step_index": 146, "created_at": "2026-12-01T01:10:30Z", "type": "CHECKPOINT", "content": "# Resuming\n<summary>CP</summary>"},
        ]
        full_p = logs / "transcript_full.jsonl"
        write_jsonl(full_p, rows)

        msg_prog, st_prog = ar.build_rehydration(full_p, up_to_checkpoint_step=146, write_capture=False)
        assert st_prog["profile"] == "progressive"
        assert "(RUNNING)" not in msg_prog
        assert "exit=0" in msg_prog and "ALL_GREEN" in msg_prog
        assert "STOPPED (server restart)" in msg_prog
        assert "Stopped (server restart @ step 144)" in msg_prog
        assert "def active_fn():" in msg_prog
        assert "def legacy_1():" not in msg_prog and "legacy_mod.py" in msg_prog
        assert "OLD_SKILL_BODY_MARKER" not in msg_prog and "tiny-old" in msg_prog
        assert "正在等待冷启动实测结果返回" not in msg_prog
        assert "基础检查已跑完" in msg_prog
        assert "正在等待最终确认" in msg_prog
        assert "**Report Heading**" in msg_prog and "**Subheading**" in msg_prog
        assert "# keep comment" in msg_prog
        dial_section = msg_prog.split("### Pre-Compaction Dialogue", 1)[1]
        assert not any(re.match(r"^#{1,3}\s+", ln) for ln in dial_section.splitlines()[1:] if not ln.startswith("# keep comment"))

        msg_bal, _ = ar.build_rehydration(full_p, up_to_checkpoint_step=146, profile="balanced", write_capture=False)
        assert "OLD_SKILL_BODY_MARKER" not in msg_bal, "stale skill (>80 steps) must fold even in balanced mode"
        assert "def legacy_1():" not in msg_bal, "stale modified file (>80 steps) must fold even in balanced mode"


def test_v411_active_skill_exemption_and_three_mod_files() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        ws = root / "ws"
        ws.mkdir()

        # 3 hot modified files (gap <= 10) + 1 modified file with gap = 90 (> 80 and <= 120)
        mod1 = ws / "mod_one.py"
        mod2 = ws / "mod_two.py"
        mod3 = ws / "mod_three.py"
        mod_gap90 = ws / "mod_gap90.py"
        mod1.write_text("def mod_one_marker():\n    return 1\n", encoding="utf-8")
        mod2.write_text("def mod_two_marker():\n    return 2\n", encoding="utf-8")
        mod3.write_text("def mod_three_marker():\n    return 3\n", encoding="utf-8")
        mod_gap90.write_text("def mod_gap90_body_marker():\n    return 90\n", encoding="utf-8")

        # 2 hot skills (> 1,500 B each) within <= 15 steps + 1 mid-age skill at gap = 20 (> 15 and <= 80)
        s_dir = ws / "skills"
        sk_hot_new = s_dir / "hot-newest" / "SKILL.md"
        sk_hot_second = s_dir / "hot-second" / "SKILL.md"
        sk_mid = s_dir / "mid-age" / "SKILL.md"
        for p in (sk_hot_new, sk_hot_second, sk_mid):
            p.parent.mkdir(parents=True, exist_ok=True)
        sk_hot_new.write_text(
            "---\nname: hot-newest\n---\n# Hot Newest Skill\n## Rules\n"
            + ("Active workflow guidance detail line for newest skill.\n" * 35)
            + "HOT_NEWEST_SKILL_BODY\n",
            encoding="utf-8",
        )
        sk_hot_second.write_text(
            "---\nname: hot-second\n---\n# Hot Second Skill\n## Rules\n"
            + ("Second hot skill guidance detail line that should fold.\n" * 35)
            + "HOT_SECOND_SKILL_BODY\n",
            encoding="utf-8",
        )
        sk_mid.write_text(
            "---\nname: mid-age\n---\n# Mid Age Skill\n## Rules\n"
            + ("Mid age skill guidance detail line beyond 15 steps.\n" * 35)
            + "MID_AGE_SKILL_BODY\n",
            encoding="utf-8",
        )

        cid = "abababab-1111-2222-3333-444444444444"
        logs = root / "antigravity" / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        rows = [
            {"step_index": 0, "created_at": "2026-12-01T02:00:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Refactor 3 files with active skill</USER_REQUEST>"},
            {"step_index": 10, "created_at": "2026-12-01T02:01:00Z", "type": "PLANNER_RESPONSE", "content": "Old edit at gap 90.", "tool_calls": [
                {"name": "edit_file", "args": {"Path": str(mod_gap90), "Replacement": "def mod_gap90_body_marker(): return 90"}},
            ]},
            {"step_index": 11, "created_at": "2026-12-01T02:01:02Z", "type": "GENERIC", "status": "DONE", "content": "OK"},
            {"step_index": 80, "created_at": "2026-12-01T02:05:00Z", "type": "PLANNER_RESPONSE", "content": "Read mid-age skill at gap 20.", "tool_calls": [
                {"name": "read_file", "args": {"Path": str(sk_mid)}},
            ]},
            {"step_index": 81, "created_at": "2026-12-01T02:05:02Z", "type": "GENERIC", "status": "DONE", "content": "OK"},
            {"step_index": 90, "created_at": "2026-12-01T02:06:00Z", "type": "PLANNER_RESPONSE", "content": "Read second hot skill at gap 10 and edit 1.", "tool_calls": [
                {"name": "read_file", "args": {"Path": str(sk_hot_second)}},
                {"name": "edit_file", "args": {"Path": str(mod1), "Replacement": "def mod_one_marker(): return 1"}},
            ]},
            {"step_index": 91, "created_at": "2026-12-01T02:06:02Z", "type": "GENERIC", "status": "DONE", "content": "OK"},
            step(92, "GENERIC", "Edited", status="DONE", created_at="2026-12-01T02:06:03Z"),
            {"step_index": 95, "created_at": "2026-12-01T02:07:00Z", "type": "PLANNER_RESPONSE", "content": "Read newest hot skill at gap 5 and edit 2 & 3.", "tool_calls": [
                {"name": "read_file", "args": {"Path": str(sk_hot_new)}},
                {"name": "edit_file", "args": {"Path": str(mod2), "Replacement": "def mod_two_marker(): return 2"}},
                {"name": "edit_file", "args": {"Path": str(mod3), "Replacement": "def mod_three_marker(): return 3"}},
            ]},
            {"step_index": 96, "created_at": "2026-12-01T02:07:02Z", "type": "GENERIC", "status": "DONE", "content": "OK"},
            step(97, "GENERIC", "Edited", status="DONE", created_at="2026-12-01T02:07:03Z"),
            step(98, "GENERIC", "Edited", status="DONE", created_at="2026-12-01T02:07:04Z"),
            {"step_index": 100, "created_at": "2026-12-01T02:08:00Z", "type": "CHECKPOINT", "content": "# Resuming\n<summary>CP</summary>"},
        ]
        full_p = logs / "transcript_full.jsonl"
        write_jsonl(full_p, rows)

        msg_prog, st_prog = ar.build_rehydration(full_p, up_to_checkpoint_step=100, profile="progressive", write_capture=False)
        assert st_prog["profile"] == "progressive"
        assert "def mod_one_marker():" in msg_prog
        assert "def mod_two_marker():" in msg_prog
        assert "def mod_three_marker():" in msg_prog
        assert "def mod_gap90_body_marker():" not in msg_prog and "mod_gap90.py" in msg_prog

        assert "HOT_NEWEST_SKILL_BODY" in msg_prog
        assert "HOT_SECOND_SKILL_BODY" not in msg_prog and "hot-second" in msg_prog
        assert "MID_AGE_SKILL_BODY" not in msg_prog and "mid-age" in msg_prog
        assert "Indexed Skills/Specs" in msg_prog
        first_chunk = st_prog["chunks"][0]
        heading, protocol_marker, guidance = first_chunk.partition("**HANDOFF & PROGRESSIVE READING PROTOCOL**")
        assert protocol_marker and "checkpoint=100" in heading
        guidance = guidance.split("\n\n", 1)[0]
        assert "File Coverage Map" in guidance and "`unread`" in guidance
        assert any(all(term in line for term in ("structured snapshot", "`--list`", "`--select`")) for line in guidance.splitlines())
        assert any(all(term in line for term in ("`transcript_full.jsonl`", "`--step`", "`--expand`", "`--search`")) for line in guidance.splitlines())
        assert re.search(r"`read_file`[^.\n]*live disk[^.\n]*workspace file or skill", guidance)

        msg_bal, _ = ar.build_rehydration(full_p, up_to_checkpoint_step=100, profile="balanced", write_capture=False)
        assert "def mod_gap90_body_marker():" not in msg_bal and "mod_gap90.py" in msg_bal

        (logs.parents[1] / "task.md").write_text("# Disk-only task\nDISK_ARTIFACT_BODY\n", encoding="utf-8")
        write_jsonl(full_p, [{**row, "step_index": 90_000 + row["step_index"]} for row in rows])
        high_step_view, _ = ar.build_rehydration(full_p, profile="progressive", write_capture=False)
        assert "Skill/Spec · step 90095" in high_step_view and "HOT_NEWEST_SKILL_BODY" in high_step_view
        assert "HOT_SECOND_SKILL_BODY" not in high_step_view and "MID_AGE_SKILL_BODY" not in high_step_view
        assert "Brain Artifact · active" in high_step_view and "DISK_ARTIFACT_BODY" in high_step_view


def test_v412_review_hardening_regressions() -> None:
    # An explicit parent is authoritative even when the only plausible candidate has the right boundary.
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        _, full, payload = transcript_pair(root)
        child = payload["conversationId"]
        other = "aaaaaaaa-1111-2222-3333-444444444444"
        candidate = full.parents[3] / other / ".system_generated" / "logs" / full.name
        candidate.parent.mkdir(parents=True)
        write_jsonl(full, [step(10, "USER_INPUT", "Fork child")])
        write_jsonl(candidate, [step(0, "USER_INPUT", "Unrelated prompt"), step(9, "PLANNER_RESPONSE", "Boundary")])
        candidate_ws = str(root / "other")
        hints = {child: {str(root / "child")}, other: {candidate_ws}}
        cached = [{"cid": other, "path": str(candidate), "min_step": 0, "max_step": 9}]
        outside = root / "another-brain" / other / ".system_generated" / "logs" / full.name
        outside.parent.mkdir(parents=True)
        outside.write_bytes(candidate.read_bytes())
        with patch.object(ar, "load_history_fork_hints", return_value=({child: {candidate_ws}, other: {candidate_ws}}, [], {child: "missing-parent"})):
            assert ar.resolve_fork_ancestors(full, cached) == []
        with patch.object(ar, "load_history_fork_hints", return_value=(hints, [], {})):
            assert ar.resolve_fork_ancestors(full, cached) == []
        with patch.object(ar, "load_history_fork_hints", return_value=(hints, [], {child: other})):
            assert ar.resolve_fork_ancestors(full, cached) == cached
            assert ar.validate_cached_ancestors([{**cached[0], "min_step": 8}], 10, brain_dir=full.parents[3], cur_cid=child) is None
            assert ar.validate_cached_ancestors(cached, 10, brain_dir=full.parents[3], cur_cid=child, cur_first_epoch=1.0) is None
            assert ar.resolve_fork_ancestors(full, [{**cached[0], "path": str(outside)}]) == cached
            assert ar.resolve_fork_ancestors(full, [{**cached[0], "cid": child}]) == cached
            write_jsonl(candidate, [step(0, "USER_INPUT", "Missing boundary"), step(8, "PLANNER_RESPONSE", "Too early")])
            assert ar.resolve_fork_ancestors(full, cached) == []

    with patch.object(ar, "os", SimpleNamespace(name="nt", path=ntpath)):
        assert ar.normalize_workspace_uri("file://server/share/myrepo") == r"\\server\share\myrepo"
        assert ar.normalize_workspace_uri("file:///D:/repo") == ntpath.normcase(r"D:\repo")

    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        compact, full, payload = transcript_pair(root)
        rows = [step(0, "USER_INPUT", "Recover from invalid state")]
        checkpoint = step(10, "CHECKPOINT", "Latest summary")
        tail = step(11 + ar.FRESH_CHECKPOINT_MAX_GAP, "PLANNER_RESPONSE", "Old checkpoint")
        state_path = full.with_name("recall_state.json")
        state_path.write_text("[]", encoding="utf-8")
        write_jsonl(compact, [*rows, checkpoint, tail])
        assert run_hook_subproc(payload) == {}  # Full file is missing, including its checkpoint.
        assert state_path.read_text(encoding="utf-8") == "[]"
        write_jsonl(full, [*rows, tail])  # Advancing past the checkpoint is insufficient.
        assert run_hook_subproc(payload) == {}
        assert state_path.read_text(encoding="utf-8") == "[]"
        write_jsonl(full, [*rows, checkpoint, tail])
        assert run_hook_subproc(payload) == {}
        healed = json.loads(state_path.read_text(encoding="utf-8"))
        assert healed["last_rehydrated_checkpoint"] == 10
        assert healed["checked_offset"] == compact.stat().st_size
        assert not list(full.parent.glob("recall_capture_cp*.json"))  # Stale on first valid state.

        edited = root / "edited.py"
        lines = [f"value_{num} = '{'块' * 38}'" for num in range(1, 121)]
        edited.write_text("\n".join(lines), encoding="utf-8")
        touch = ar.FileTouch(str(edited), last_step=12, modified=True, last_modified_step=12)
        meta = ar.inspect_file_meta(touch)
        assert meta["read_ranges"] == [] and meta["unread_ranges"] == [(1, 120)]
        for excerpt_touch in (touch, ar.FileTouch(str(edited), last_step=12, ranges=[(10, 24)])):
            excerpt, mounted = ar.read_file_smart_with_meta(excerpt_touch, 3_000)
            assert excerpt and ar.utf8_len(excerpt) <= 3_000 and not mounted["full"]
            rendered = [(int(num), body) for num, body in re.findall(r"(?m)^(\d+): (.*)$", excerpt)]
            assert rendered and all(lines[num - 1] == body for num, body in rendered)
            actually_mounted = [num for start, end in mounted["mounted_ranges"] for num in range(start, end + 1)]
            assert actually_mounted == [num for num, _ in rendered]

    giant = "START" + "中abc" * 7_500 + "END"
    blocks = ar._split_section_fence_safe(f"  ```text\n{giant}\n  ```", 43_000)
    assert len(blocks) == 2 and all(ar.utf8_len(block) <= 43_000 for block in blocks)
    assert all(ar.close_unbalanced_fences(block) == block for block in blocks)
    assert "".join(line for block in blocks for line in block.splitlines()[1:-1]) == giant

    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        _, full, _ = transcript_pair(Path(td))
        edited = Path(td) / "old.py"
        edited.write_text("EDIT_BODY = 1\n", encoding="utf-8")
        directive = "## Deployment gate\n" + "Keep exact wording for this release condition. " * 6
        rows = [
            step(0, "USER_INPUT", "Earlier scope"),
            step(1, "PLANNER_RESPONSE", tool_calls=[{"name": "edit_file", "args": {"Path": str(edited)}}]),
            step(2, "GENERIC", "Edited", status="DONE"),
            step(3, "PLANNER_RESPONSE", "正在等待并不等于复核完成。"),
            step(4, "PLANNER_RESPONSE", "Waiting for approval is required for deployment to complete."),
            step(5, "USER_INPUT", directive),
            step(6, "PLANNER_RESPONSE", "正在等待复核。"),
            step(7, "PLANNER_RESPONSE", "已发现数据损坏，禁止发布。正在等待复核。"),
            step(8, "PLANNER_RESPONSE", "Waiting for CI to finish."),
            step(9, "PLANNER_RESPONSE", "The DB rollback has finished. Waiting for CI to finish."),
            step(10, "PLANNER_RESPONSE", "正在等待结果。"),
            step(11, "PLANNER_RESPONSE", "正在等待最终确认。"),
            step(81, "CHECKPOINT", "Exactly 80 steps after the edit"),
            step(82, "CHECKPOINT", "81 steps after the edit"),
        ]
        write_jsonl(full, rows)
        recent, _ = ar.build_rehydration(full, up_to_checkpoint_step=81, write_capture=False)
        stale, _ = ar.build_rehydration(full, up_to_checkpoint_step=82, write_capture=False)
        assert "[Modified @ step 1" in recent and "EDIT_BODY" in recent
        assert "[Mod @ step 1" in stale and "EDIT_BODY" not in stale
        assert "read: [] | unread: [1]" in stale
        dialogue = stale.split("### Pre-Compaction Dialogue", 1)[1]
        assert "已发现数据损坏，禁止发布。" in dialogue and "The DB rollback has finished." in dialogue
        assert "正在等待并不等于复核完成。" in dialogue
        assert "Waiting for approval is required for deployment to complete." in dialogue
        assert "正在等待复核" not in dialogue and "Waiting for CI to finish" not in dialogue
        assert "正在等待最终确认。" in dialogue
        assert "**Deployment gate**" in dialogue and "verbatim in §4 Dialogue @ Step 5" not in stale
        stubs = stale.split("## 4.", 1)[1].split("### Pre-Compaction Dialogue", 1)[0]
        assert "Earlier scope" in stubs and "Deployment gate" not in stubs

        # Round-3 hardening checks: merge_intervals bounds, tool_call_id strict matching, empty read rejection, inline sealed_cache forced replay, scan SHA.
        assert ar.merge_intervals([(7, 8)], 4) == []
        from collections import deque as _dq
        slots = _dq([(0, "call_A"), (1, "")])
        assert ar._generic_tool_index({"tool_call_id": "foreign"}, slots) is None and len(slots) == 2
        assert ar._load_previous_capture_if_verified(full, {"up_to_step": 10, "lineage_len": 1, "users": [], "episodes": []}, 20, "cid", [{"cid": "cid"}]) is None
        _, _, _, _, _, scan_sha = ar.scan_compact_tail(full, 0, None, 0, return_prefix_sha=True)
        assert scan_sha == hashlib.sha256(full.read_bytes()).hexdigest()
        empty_read_log = Path(td) / "empty_read.jsonl"
        write_jsonl(empty_read_log, [
            step(0, "USER_INPUT", "Empty read check"),
            step(1, "PLANNER_RESPONSE", tool_calls=[{"name": "read_file", "args": {"Path": str(edited)}}]),
            step(2, "GENERIC", "   ", status="DONE"),
            step(3, "CHECKPOINT", "Check coverage"),
        ])
        empty_view, _ = ar.build_rehydration(empty_read_log, write_capture=False)
        assert "read: [none] | unread: [1]" in empty_view

        huge = "  ```python\n" + ("a" * 2_000) + "\n  ```\n" + ("b" * 2_000)
        write_jsonl(full, [step(0, "USER_INPUT", "Inspect fenced output"), step(1, "PLANNER_RESPONSE", huge),
                           step(2, "PLANNER_RESPONSE", "Next dialogue remains outside the code block."),
                           step(3, "CHECKPOINT", "Fence clipped out")])
        opening, _ = ar.build_rehydration(full, write_capture=False)
        dialogue = opening.split("### Pre-Compaction Dialogue", 1)[1]
        assert "[turn clipped]" in dialogue and "\n```\n...[turn clipped]...\n" in dialogue
        assert "[Step 2 | Assistant]:\nNext dialogue remains outside the code block." in dialogue
        assert ar.close_unbalanced_fences(dialogue) == dialogue


def test_idle_wakeup_guard_blocking_queue_and_fail_open() -> None:
    idle_msg_text = (
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
        "It is provided by the system as important information to pay attention to.\n\n"
        "<SYSTEM_MESSAGE>\n"
        "[Message] timestamp=2026-12-11T09:15:00Z sender=system priority=MESSAGE_PRIORITY_NORMAL "
        "content=[Notice] The conversation has been idle for 15m with background tasks or subagents still running. "
        "You can check their status or stop anything that is stuck or no longer needed.\n"
        "</SYSTEM_MESSAGE>"
    )
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        compact, full, base_payload = transcript_pair(root)
        cid = base_payload["conversationId"]
        state_path = compact.parent / "recall_state.json"

        # Seed pre-existing recall_state.json to verify idle guard preserves compaction cursor.
        ar.save_state(state_path, cp=12, offset=100, ctx_tokens=50_000, checked_prefix_sha256="abc123")

        # 1. Transcript-tail idle notice with carry-over prompt -> blocks & preserves state.
        rows = [
            step(0, "USER_INPUT", "<USER_REQUEST>\nRun long build\n</USER_REQUEST>", created_at="2026-12-11T09:00:00Z"),
            step(1, "PLANNER_RESPONSE", "Started background build.", created_at="2026-12-11T09:00:05Z"),
            step(2, "SYSTEM_MESSAGE", idle_msg_text, source="SYSTEM", created_at="2026-12-11T09:15:00Z"),
        ]
        write_jsonl(compact, rows)
        write_jsonl(full, rows)

        p_idle = {**base_payload, "invocationNum": 0, "initialNumSteps": 3, "lastUserInput": "Run long build"}
        out1 = run_hook_subproc(p_idle)
        assert out1 == {"terminationBehavior": "terminate"}, f"expected terminate, got {out1}"
        st1 = json.loads(state_path.read_text(encoding="utf-8"))
        assert st1["last_rehydrated_checkpoint"] == 12
        assert st1["checked_offset"] == 100
        assert st1["idle_guard"]["blocked_count"] == 1
        assert st1["idle_guard"]["last_idle_minutes"] == 15

        # 2. Spin-cooldown bypass within cooldown window -> allows and counts bypass.
        out2 = run_hook_subproc(p_idle, env_extra={"AGY_RECALL_IDLE_COOLDOWN_SEC": "300"})
        assert out2 == {}, f"expected cooldown bypass allow, got {out2}"
        st2 = json.loads(state_path.read_text(encoding="utf-8"))
        assert st2["idle_guard"]["cooldown_bypass_count"] == 1

        # 3. Reset last_block_ts in the past -> verify new user prompt ALWAYS wins over idle notice.
        st2["idle_guard"]["last_block_ts"] = 1.0
        state_path.write_text(json.dumps(st2), encoding="utf-8")
        out_new_user = run_hook_subproc({**p_idle, "lastUserInput": "Check status now"})
        assert out_new_user == {}, f"new user prompt must never be blocked, got {out_new_user}"

        # 4. Non-zero invocationNum, missing lastUserInput, subagent flag, and off/observe modes.
        assert run_hook_subproc({**p_idle, "invocationNum": 1}) == {}
        p_no_input = {k: v for k, v in p_idle.items() if k != "lastUserInput"}
        assert run_hook_subproc(p_no_input) == {}
        assert run_hook_subproc({**p_idle, "isSubagent": True}) == {}
        assert run_hook_subproc(p_idle, env_extra={"AGY_RECALL_IDLE_GUARD": "off"}) == {}
        out_obs = run_hook_subproc(p_idle, env_extra={"AGY_RECALL_IDLE_GUARD": "observe"})
        assert out_obs == {}
        st_obs = json.loads(state_path.read_text(encoding="utf-8"))
        assert st_obs["idle_guard"]["observed_count"] == 1

        # 5. Mixed traffic (background task finished alongside idle notice) -> fail-open allow.
        mixed_rows = rows + [
            step(3, "SYSTEM_MESSAGE", "[Message] timestamp=2026-12-11T09:15:01Z sender=task-1 content=Task finished",
                 source="SYSTEM", created_at="2026-12-11T09:15:01Z"),
        ]
        write_jsonl(compact, mixed_rows)
        assert run_hook_subproc({**base_payload, "invocationNum": 0, "initialNumSteps": 4, "lastUserInput": ""}) == {}

        # 6. Antigravity 2.38+/2.39 undelivered queue: transcript sits at PLANNER_RESPONSE, queue has pure idle notice.
        planner_rows = [
            step(0, "USER_INPUT", "Monitor task", created_at="2026-12-11T09:00:00Z"),
            step(1, "PLANNER_RESPONSE", "Waiting for background task.", created_at="2026-12-11T09:00:10Z"),
        ]
        write_jsonl(compact, planner_rows)
        write_jsonl(full, planner_rows)
        msg_dir = compact.parent.parent / "messages"
        undel_dir = msg_dir / "undelivered"
        undel_dir.mkdir(parents=True, exist_ok=True)
        idle_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        (undel_dir / idle_uuid).write_bytes(b"")
        (msg_dir / f"{idle_uuid}.json").write_text(json.dumps({
            "id": idle_uuid,
            "recipient": cid,
            "sender": "system",
            "timestamp": "2026-12-11T09:15:00Z",
            "content": "[Notice] The conversation has been idle for 15m with background tasks or subagents still running.",
        }), encoding="utf-8")
        # Clear cooldown first
        st_q = json.loads(state_path.read_text(encoding="utf-8"))
        st_q["idle_guard"]["last_block_ts"] = 1.0
        state_path.write_text(json.dumps(st_q), encoding="utf-8")

        p_queue = {**base_payload, "invocationNum": 0, "initialNumSteps": 2, "lastUserInput": ""}
        out_q = run_hook_subproc(p_queue)
        assert out_q == {"terminationBehavior": "terminate"}, f"expected undelivered queue terminate, got {out_q}"

        # 7. Adding a real task completion message to undelivered queue -> must NOT block.
        task_uuid = "11111111-2222-3333-4444-555555555555"
        (undel_dir / task_uuid).write_bytes(b"")
        (msg_dir / f"{task_uuid}.json").write_text(json.dumps({
            "id": task_uuid,
            "recipient": cid,
            "sender": f"{cid}/task-31",
            "timestamp": "2026-12-11T09:15:02Z",
            "content": "Task finished with result: OK",
        }), encoding="utf-8")
        st_q2 = json.loads(state_path.read_text(encoding="utf-8"))
        st_q2["idle_guard"]["last_block_ts"] = 1.0
        state_path.write_text(json.dumps(st_q2), encoding="utf-8")
        assert run_hook_subproc(p_queue) == {}, "queue containing task completion must never be blocked"

        # 8. Incomplete flush gap (initialNumSteps > last_step_index + 1) -> fail-open allow.
        (undel_dir / task_uuid).unlink()
        assert run_hook_subproc({**base_payload, "invocationNum": 0, "initialNumSteps": 3, "lastUserInput": ""}) == {}


def test_decisions_match_successful_questions_by_id() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        _, full, _ = transcript_pair(Path(td))
        ask = {"name": "ask_question", "args": {"questions": [{"question": "Which environment?"}]}}
        cmd = {"name": "run_command", "args": {"CommandLine": "python -V"}}
        rows = [
            step(0, "USER_INPUT", "Choose a target"),
            step(1, "PLANNER_RESPONSE", tool_calls=[dict(ask, id="q"), dict(cmd, id="cmd")]),
            step(2, "GENERIC", "Python 3", status="DONE", tool_call_id="cmd"),
            step(3, "GENERIC", "Unmatched", status="DONE", tool_call_id="unknown"),
            step(4, "GENERIC", "User selected: staging", status="DONE", toolCallId="q"),
            step(5, "PLANNER_RESPONSE", tool_calls=[ask]),
            step(6, "GENERIC", "Question cancelled", status="ERROR"),
            step(7, "PLANNER_RESPONSE", tool_calls=[cmd, ask]),
            step(8, "GENERIC", "Python 3", status="DONE"),
            step(9, "GENERIC", "Confirmed", status="DONE"),
            step(10, "CHECKPOINT", "Decisions"),
        ]
        write_jsonl(full, rows)
        synth, _, _ = ar._find_or_synthesize_capture(full)
        opening, _ = ar.build_rehydration(full)
        snapshot = json.loads(full.with_name("recall_capture_cp10.json").read_bytes())
        for doc in (synth, snapshot):
            assert [(r["res_step"], r["answer"]) for r in doc["decisions"]] == [
                (4, "User selected: staging"), (9, "Confirmed")
            ]
        assert "Which environment? -> A: User selected: staging" in opening


def test_unconfirmed_writes_preserve_reads_and_late_results_replay() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        compact, full, payload = transcript_pair(Path(td))
        file = Path(td) / "demo.py"
        file.write_text("n = 0\n", encoding="utf-8")
        args = {"Path": str(file)}
        rows = [
            step(0, "USER_INPUT", "Inspect a value"),
            step(1, "PLANNER_RESPONSE", tool_calls=[{"name": "read_file", "args": args}]),
            step(2, "GENERIC", "1: n = 0", status="DONE"),
            step(3, "PLANNER_RESPONSE", tool_calls=[
                {"name": "edit_file", "id": "e", "args": args},
                {"name": "write_file", "id": "w", "args": args},
                {"name": "write_file", "id": "late", "args": args},
            ]),
            step(4, "GENERIC", "Denied", status="ERROR", tool_call_id="w"),
            step(5, "GENERIC", "No match", status="ERROR", tool_call_id="e"),
            step(6, "CHECKPOINT", "Still pending"),
        ]
        for path in (compact, full):
            write_jsonl(path, rows)
        synth, _, _ = ar._find_or_synthesize_capture(full)
        assert "checkpoint=6" in hook_text(run_hook_subproc(payload))
        first = json.loads(full.with_name("recall_capture_cp6.json").read_bytes())
        for doc in (first, synth):
            record = doc["files"][0]
            assert not record["modified"] and record["last_modified_step"] == -1
            assert record["ranges"] == [[1, 1]]
        assert first["meta"]["pending_results"]
        file.write_text("n = 1\n", encoding="utf-8")
        rows.extend([step(7, "GENERIC", "Saved", status="DONE", tool_call_id="late"),
                     step(8, "CHECKPOINT", "Confirmed")])
        for path in (compact, full):
            write_jsonl(path, rows)
        assert "checkpoint=8" in hook_text(run_hook_subproc(payload))
        second = json.loads(full.with_name("recall_capture_cp8.json").read_bytes())
        assert not second["meta"]["pending_results"]
        assert second["files"][0]["last_modified_step"] == 3
        assert second["files"][0]["read_ranges"] == []


def test_first_replay_uses_historical_read_body() -> None:
    for prefix in ("", "Showing lines 1-3 of 3\n"):
        for original in ("1: x\n2: y\n3: z", "x\ny\nz"):
            for current, expected in (("a\ny\nz", []), ("x\ny\nz\nextra", [[1, 3]])):
                with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
                    _, full, _ = transcript_pair(Path(td))
                    path = Path(td) / "example.py"
                    path.write_text(current, encoding="utf-8")
                    write_jsonl(full, [
                        step(0, "USER_INPUT", "Read the file"),
                        step(1, "PLANNER_RESPONSE", tool_calls=[{"name": "read_file", "args": {"Path": str(path)}}]),
                        step(2, "GENERIC", prefix + original, status="DONE"),
                        step(3, "CHECKPOINT", "First capture"),
                    ])
                    synth, _, _ = ar._find_or_synthesize_capture(full)
                    assert synth["files"][0]["ranges"] == expected
                    ar.build_rehydration(full)
                    record = json.loads(full.with_name("recall_capture_cp3.json").read_bytes())["files"][0]
                    assert record["read_ranges"] == expected
                    assert record["unread_ranges"] == ([[4, 4]] if expected else [[1, 3]])


def test_idle_guard_requires_current_full_log_and_durable_cooldown() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        compact, full, base = transcript_pair(Path(td))
        payload = {**base, "invocationNum": 0, "initialNumSteps": 3, "lastUserInput": "Monitor"}
        idle = "[Notice] The conversation has been idle for 15m with background tasks or subagents still running."
        rows = [step(0, "USER_INPUT", "Monitor"), step(1, "PLANNER_RESPONSE", "Waiting"),
                step(2, "SYSTEM_MESSAGE", idle, source="SYSTEM")]
        completed = step(3, "SYSTEM_MESSAGE", "[Message] timestamp=2026-12-03T01:16:00Z sender=task-1 content=Task finished")
        write_jsonl(compact, rows)
        for other in (rows + [completed], rows + [step(3, "USER_INPUT", "Monitor")], rows[:2],
                      rows[:2] + [{**completed, "step_index": 2}], []):
            write_jsonl(full, other)
            assert run_hook_subproc(payload) == {}, "conflicting or incomplete full log must allow"
        write_jsonl(full, rows + [completed])
        assert run_hook_subproc({k: v for k, v in payload.items() if k != "initialNumSteps"}) == {}

        # Queue-only idle notice; completion is already in the full log, but not the compact log.
        write_jsonl(compact, rows[:2])
        write_jsonl(full, rows[:2] + [{**completed, "step_index": 2}])
        messages = compact.parent.parent / "messages"
        pending = messages / "undelivered"
        pending.mkdir(parents=True)
        item = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        (pending / item).touch()
        (messages / f"{item}.json").write_text(json.dumps({
            "id": item, "recipient": base["conversationId"], "sender": "system",
            "timestamp": "2026-12-03T01:15:00Z", "content": idle,
        }), encoding="utf-8")
        assert run_hook_subproc({**payload, "initialNumSteps": 2}) == {}
        (pending / item).unlink()

        # Only older history differs. The latest planner/idle pair still agrees.
        write_jsonl(compact, rows)
        write_jsonl(full, [step(0, "USER_INPUT", "Original prompt"), *rows[1:]])
        state = compact.parent / "recall_state.json"
        state.unlink(missing_ok=True)
        state.mkdir()  # Reliably force a failed state write even when run as root.
        assert run_hook_subproc(payload) == {}
        assert run_hook_subproc(payload) == {}
        state.rmdir()
        assert run_hook_subproc(payload) == {"terminationBehavior": "terminate"}
        assert run_hook_subproc(payload) == {}


def test_high_water_nudge_honors_explicit_worker_identity() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        compact, full, payload = transcript_pair(Path(td))
        rows = [step(0, "USER_INPUT", "Inherited prompt"), step(1, "PLANNER_RESPONSE", input_tokens=460_000)]
        write_jsonl(compact, rows)
        write_jsonl(full, rows)
        for extra in ({"isSubagent": True}, {"parentConversationId": "parent"}, {"metadata": {"isSwarmWorker": True}}):
            assert run_hook_subproc({**payload, **extra}) == {}
        assert run_hook_subproc(payload, {"ANTIGRAVITY_SUBAGENT": "1"}) == {}
        write_jsonl(full, [])
        assert run_hook_subproc({**payload, "isSubagent": True}) == {}
        write_jsonl(full, rows)
        assert ar.NUDGE_PREFIX in hook_text(run_hook_subproc(payload))
        assert run_hook_subproc(payload) == {}


def test_unpublished_capture_retries_without_acknowledging() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        path = full.with_name("recall_state.json")
        cap = full.with_name("recall_capture_cp1.json")
        rows = [step(0, "USER_INPUT", "retry this checkpoint"), step(1, "CHECKPOINT", "summary")]
        for log in (compact, full):
            write_jsonl(log, rows)
        blocked = cap.with_suffix(".json.tmp")
        blocked.mkdir()
        assert run_hook_subproc(payload) == {} and not cap.exists()
        pending = json.loads(path.read_bytes())
        assert pending["pending_checkpoint"] == 1 and pending["last_rehydrated_checkpoint"] is None
        assert pending["checked_offset"] == 0
        blocked.rmdir()
        blocked = path.with_suffix(".json.tmp")
        blocked.mkdir()
        assert run_hook_subproc(payload) == {}
        assert json.loads(path.read_bytes()) == pending
        blocked.rmdir()
        rows.append(step(15, "PLANNER_RESPONSE", "the checkpoint has aged"))
        for log in (compact, full):
            write_jsonl(log, rows)
        assert "checkpoint=1" in hook_text(run_hook_subproc(payload))
        assert run_hook_subproc(payload) == {}
        state = json.loads(path.read_bytes())
        assert state["last_rehydrated_checkpoint"] == 1 and "pending_checkpoint" not in state
        assert state["sealed_cache"]["capture_sha256"] == hashlib.sha256(cap.read_bytes()).hexdigest()
        # A previous version could have sent the card with an empty capture path.
        state["sealed_cache"]["capture_path"] = ""
        path.write_text(json.dumps(state), encoding="utf-8")
        cap.unlink()
        assert run_hook_subproc(payload) == {} and cap.is_file()
        assert json.loads(path.read_bytes())["sealed_cache"]["capture_path"] == str(cap)


def test_same_step_rewrite_refreshes_snapshot_not_append() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        cap = full.with_name("recall_capture_cp1.json")
        args = ["--transcript", str(full), "--select", "/user_requests", "--format", "json"]
        rows = [step(0, "USER_INPUT", "FirstMemo"), step(1, "CHECKPOINT", "summary")]
        for log in (compact, full):
            write_jsonl(log, rows)
        assert "checkpoint=1" in hook_text(run_hook_subproc(payload))
        old = cap.read_bytes()
        rows.append(step(2, "PLANNER_RESPONSE", "append"))
        for log in (compact, full):
            write_jsonl(log, rows)
        assert run_hook_subproc(payload) == {} and cap.read_bytes() == old
        rows[0]["content"] = "OtherMemo"
        for log in (compact, full):
            stat = log.stat()
            write_jsonl(log, rows)
            os.utime(log, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        current = run_cli_subproc(args)
        assert current.returncode == 0 and "OtherMemo" in current.stdout and "FirstMemo" not in current.stdout
        assert run_cli_subproc([*args, "--capture-sha256", hashlib.sha256(old).hexdigest()]).returncode != 0
        assert "checkpoint=1" in hook_text(run_hook_subproc(payload))
        assert b"OtherMemo" in cap.read_bytes() and b"FirstMemo" not in cap.read_bytes()
        assert "OtherMemo" in run_cli_subproc(args).stdout
        assert "OtherMemo" in run_cli_subproc(["--transcript", str(full), "--step", "0"]).stdout
        assert run_hook_subproc(payload) == {}
        rows[0]["content"] = "ThirdMemo"
        rows.append(step(3, "SYSTEM_MESSAGE", "[AGY-RECALL v4 | checkpoint=1]\nAlready delivered"))
        for log in (compact, full):
            write_jsonl(log, rows)
        assert run_hook_subproc(payload) == {}
        assert b"ThirdMemo" in cap.read_bytes()


def test_concurrent_hooks_deliver_one_card() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        rows = [step(0, "USER_INPUT", "one delivery")]
        rows.extend(step(i, "GENERIC", "earlier tool output " * 50, status="DONE") for i in range(1, 800))
        rows.append(step(800, "CHECKPOINT", "summary"))
        for log in (compact, full):
            write_jsonl(log, rows)
        start = Barrier(2, timeout=10)

        def invoke():
            start.wait()
            return run_hook_subproc(payload)

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(invoke) for _ in range(2)]
            results = [call.result() for call in calls]
        assert results.count({}) == 1
        assert "checkpoint=800" in hook_text(next(result for result in results if result))
        state = json.loads(full.with_name("recall_state.json").read_bytes())
        cap = full.with_name("recall_capture_cp800.json").read_bytes()
        assert state["sealed_cache"]["capture_sha256"] == hashlib.sha256(cap).hexdigest()
        assert run_hook_subproc(payload) == {}


def test_archive_search_roles_background_and_errors() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        _, full, payload = transcript_pair(Path(td))
        cid = payload["conversationId"]
        worker = "bbbbbbbb-9999-8888-7777-666666666666"

        def message(i: int, sender: str, text: str) -> dict:
            return step(i, "SYSTEM_MESSAGE", f"[Message] timestamp=2026-12-03T01:05:00Z sender={sender} content={text}")

        task = f"{cid}/task-7"
        done = f'Task id "{task}" finished with result:\nCommand exited with code 7.\n\nTraceMark build'
        write_jsonl(full, [
            step(0, "USER_INPUT", "Inspect task"), message(1, task, done),
            message(2, worker, "TraceMark reply"), message(3, "system", "TraceMark notice"),
            step(4, "GENERIC", "TraceMark error", status="ERROR"),
            message(5, task + "0", done), message(6, cid, "TraceMark self"),
            message(7, worker, "[swarm] new board message TraceMark"),
            message(8, task, done.replace("code 7.", "code 0.")),
        ])

        def hits(**kwargs: object) -> list[int]:
            data = ar.cli_search_archive(full, "TraceMark", fmt="json", **kwargs)
            return [h["step"] for h in json.loads(data)["hits"]]

        assert hits(step_type="SUBAGENT") == [2]
        assert hits(step_type="TOOL") == [1, 4, 8]
        assert hits(errors_only=True) == [1, 4]
        details = json.loads(ar.cli_expand_range(full, "1-8", fmt="json"))["steps"]
        assert [row["step"] for row in details] == [1, 2, 4, 8]
        assert "TraceMark build" in details[0]["text"] and "ERROR" in details[0]["text"]


def test_archive_cli_serialized_limits_and_utf8_pages() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        _, full, _ = transcript_pair(Path(td))
        body = '页📖\t"\\\n' * 120
        write_jsonl(full, [step(0, "USER_INPUT", "Read"), step(1, "GENERIC", body, status="ERROR")])
        doc = {"schema_version": ar.CAPTURE_SCHEMA_VERSION, "items": [body] * 8}
        (full.parent / "recall_capture_cp2.json").write_text(json.dumps(doc), encoding="utf-8")
        for mode, arg in (("--step", "1"), ("--select", "/items/0")):
            parts = []
            offset = 0
            while True:
                raw = (ar.cli_read_step_paged(full, 1, offset, 64, 1600, fmt="json") if mode == "--step"
                       else ar.cli_select_capture(full, [arg], offset=offset, page_bytes=64, max_output_bytes=1600, fmt="json"))
                page = json.loads(raw)
                size = len(page["content"].encode())
                assert 0 < size <= 64 and len(raw.encode()) + 1 <= 1600
                parts.append(page["content"])
                if page["eof"]:
                    break
                assert page["next_offset"] == offset + size
                offset = page["next_offset"]
            reconstructed = "".join(parts)
            if mode == "--step":
                assert reconstructed.endswith(body)
            else:
                assert json.loads(reconstructed)["selections"][0]["value"] == body

        # Read raw stdout: text-mode pipes hide extra CR bytes on Windows.
        for mode, arg in (("--step", "1"), ("--select", "/items"), ("--expand", "0-1"),
                          ("--search", "页"), ("--list", "/items")):
            for fmt in ("json", "md"):
                args = [sys.executable, "-X", "utf8", str(SCRIPT_PATH), "--transcript", str(full),
                        mode, arg, "--format", fmt, "--max-output-bytes"]
                proc = subprocess.run([*args, "1600"], capture_output=True, timeout=10)
                assert proc.returncode == 0 and 0 < len(proc.stdout) <= 1600, (mode, fmt, proc.stderr)
                if fmt == "json":
                    assert json.loads(proc.stdout)["ok"]
                tiny = subprocess.run([*args, "24"], capture_output=True, timeout=10)
                assert tiny.returncode != 0 and not tiny.stdout and b"--max-output-bytes" in tiny.stderr


def test_cid_prefix_conflict_across_products() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td, patch.object(Path, "home", return_value=Path(td)):
        first = "abcdef01-1111-2222-3333-444444444444"
        second = "abcdef01-2222-2222-3333-444444444444"

        def transcript(product: str, cid: str) -> Path:
            logs = Path(td) / ".gemini" / product / "brain" / cid / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            path = logs / "transcript_full.jsonl"
            write_jsonl(path, [step(0, "USER_INPUT", cid)])
            return path

        a = transcript("antigravity", first)
        assert ar.resolve_cid_to_transcript(first[:8]) == a
        b = transcript("antigravity-cli", second)
        assert ar.resolve_cid_to_transcript(second) == b
        try:
            ar.resolve_cid_to_transcript(first[:8])
        except ValueError:
            pass
        else:
            raise AssertionError("Ambiguous prefix must not silently select a conversation")


def test_ambiguous_anonymous_receipts_are_not_confirmations() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        _, full, _ = transcript_pair(Path(td))
        path = Path(td) / "module.py"
        path.write_text("A\nB\nC\n", encoding="utf-8")
        args = {"Path": str(path)}
        cmd = {"name": "run_command", "id": "c", "args": {"CommandLine": "python -V"}}
        ask = {"name": "ask_question", "args": {"questions": [{"question": "Which target?"}]}}
        rows = [
            step(0, "USER_INPUT", "Choose environment"),
            step(1, "PLANNER_RESPONSE", tool_calls=[{"name": "read_file", "args": args}]),
            step(2, "GENERIC", "1: A\n2: B\n3: C", status="DONE"),
            step(3, "PLANNER_RESPONSE", tool_calls=[cmd, ask]),
            step(4, "GENERIC", "Python 3.15", status="DONE"),
            step(5, "GENERIC", "User selected: prod", status="DONE"),
            step(6, "PLANNER_RESPONSE", tool_calls=[dict(cmd, id="c2"), {"name": "edit_file", "args": args}]),
            step(7, "GENERIC", "Python 3.15", status="DONE"),
            step(8, "GENERIC", "Cannot write", status="ERROR"),
            step(9, "PLANNER_RESPONSE", tool_calls=[dict(cmd, id="c3"), ask]),
            step(10, "GENERIC", "Python 3.15", status="DONE", tool_call_id="c3"),
            step(11, "GENERIC", "User selected: staging", status="DONE"),
            step(12, "CHECKPOINT", "Summarize"),
        ]
        write_jsonl(full, rows)
        synth, _, _ = ar._find_or_synthesize_capture(full)
        ar.build_rehydration(full)
        capture = json.loads(full.with_name("recall_capture_cp12.json").read_bytes())
        for doc in (synth, capture):
            assert [dec["answer"] for dec in doc["decisions"]] == ["User selected: staging"]
            record = doc["files"][0]
            assert not record["modified"] and record["ranges"] == [[1, 3]]


def test_named_results_survive_turns_and_preserve_file_order() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        compact, full, payload = transcript_pair(Path(td))
        path = Path(td) / "module.py"
        path.write_text("before\n", encoding="utf-8")
        args = {"Path": str(path)}
        edit = {"name": "edit_file", "args": args, "id": "edit"}
        read = {"name": "read_file", "args": args, "id": "read"}
        ask = {"name": "ask_question", "id": "ask", "args": {"questions": [{"question": "Deploy?"}]}}
        rows = [
            step(0, "USER_INPUT", "Proceed"),
            step(1, "PLANNER_RESPONSE", tool_calls=[edit, ask]),
            step(2, "USER_INPUT", "Also check logs"),
            step(3, "PLANNER_RESPONSE", tool_calls=[{"name": "run_command", "id": "cmd", "args": {}}]),
            step(4, "GENERIC", "done", status="DONE", tool_call_id="cmd"),
            step(5, "CHECKPOINT", "Waiting"),
        ]
        for log in compact, full:
            write_jsonl(log, rows)
        assert "checkpoint=5" in hook_text(run_hook_subproc(payload))
        assert json.loads(full.with_name("recall_capture_cp5.json").read_bytes())["meta"]["pending_results"]
        path.write_text("after\n", encoding="utf-8")
        rows.extend([
            step(6, "PLANNER_RESPONSE", tool_calls=[read]),
            step(7, "GENERIC", "1: after", status="DONE", tool_call_id="read"),
            step(8, "GENERIC", "Edited", status="DONE", toolCallId="edit"),
            step(9, "GENERIC", "User selected: no", status="DONE", tool_call_id="ask"),
            step(10, "CHECKPOINT", "Confirmed"),
        ])
        for log in compact, full:
            write_jsonl(log, rows)
        assert "checkpoint=10" in hook_text(run_hook_subproc(payload))
        capture = json.loads(full.with_name("recall_capture_cp10.json").read_bytes())
        assert not capture["meta"]["pending_results"]
        _, replay, _ = transcript_pair(Path(td) / "replay")
        write_jsonl(replay, rows)
        synth, _, _ = ar._find_or_synthesize_capture(replay)
        for doc in synth, capture:
            assert [(d["call_step"], d["res_step"]) for d in doc["decisions"]] == [(1, 9)]
            file = doc["files"][0]
            assert file["modified"] and file["last_modified_step"] == 1
            assert file["last_step"] == 6 and file["ranges"] == [[1, 1]]


def test_read_coverage_preserves_empty_lines() -> None:
    for disk, response in (
        ("A\n\nC\n", "Showing lines 1-3 of 3\n1: A\n2:\n3: C"),
        ("\nA\nB\n", "1:\n2: A\n3: B"),
        ("\nA\nB\n", "\nA\nB\n"),
        ("\nA\nB\n", "Completed At: 2026-12-03T19:00:00+08:00\n\nA\nB\n"),
    ):
        with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
            _, full, _ = transcript_pair(Path(td))
            path = Path(td) / "module.py"
            path.write_text(disk, encoding="utf-8")
            read = {"name": "read_file", "args": {"Path": str(path)}}
            write_jsonl(full, [
                step(0, "USER_INPUT", "Read"),
                step(1, "PLANNER_RESPONSE", tool_calls=[read]),
                step(2, "GENERIC", response, status="DONE"),
                step(3, "CHECKPOINT", "Done"),
            ])
            assert ar._find_or_synthesize_capture(full)[0]["files"][0]["ranges"] == [[1, 3]]
            ar.build_rehydration(full)
            record = json.loads(full.with_name("recall_capture_cp3.json").read_bytes())["files"][0]
            assert record["read_ranges"] == [[1, 3]] and not record["unread_ranges"]


def test_background_exit_status_preserves_line_endings() -> None:
    for newline in ("\n", "\r\n"):
        with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
            _, full, payload = transcript_pair(Path(td))
            rows = [step(0, "USER_INPUT", "Check background jobs")]
            for number, code in enumerate((7, 0), 1):
                task = f"{payload['conversationId']}/task-{number}"
                body = newline.join([
                    f'Task id "{task}" finished with result:', "Created At: start", "Completed At: end",
                    f"Command exited with code {code}.", "", "Command output:",
                    "Trace: example", "Command exited with code 99.", "Log: file:///tmp/test.log",
                ])
                message = f"[Message] timestamp=2026-12-03T01:05:00Z sender={task} content={body}"
                rows.append(step(len(rows), "PLANNER_RESPONSE", tool_calls=[{"name": "run_command", "args": {}}]))
                rows.append(step(len(rows), "GENERIC", f"Tool is running as a background task with task id: {task}", status="RUNNING"))
                rows.append(step(len(rows), "SYSTEM_MESSAGE", message))
            write_jsonl(full, [*rows, step(7, "CHECKPOINT", "Summary")])
            ar.build_rehydration(full)
            arcs = json.loads(full.with_name("recall_capture_cp7.json").read_bytes())["tool_arcs"]
            assert [(a["status"], a["exit_code"]) for a in arcs] == [("ERROR", "7"), ("DONE", "0")]
            hits = json.loads(ar.cli_search_archive(full, "Trace", step_type="TOOL", errors_only=True, fmt="json"))
            assert [h["step"] for h in hits["hits"]] == [3]
            expanded = json.loads(ar.cli_expand_range(full, "3,6", fmt="json"))["steps"]
            assert "ERROR" in expanded[0]["text"] and "DONE" in expanded[1]["text"]
            raw = json.loads(ar.cli_read_step_paged(full, 3, fmt="json"))
            assert raw["content"].endswith(rows[3]["content"])


def test_empty_command_failures_remain_visible() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        _, full, _ = transcript_pair(Path(td))
        header = "Command exited with code 7."
        rows = [
            step(0, "USER_INPUT", "Inspect errors"),
            step(1, "GENERIC", header + "\n\nCommand output:\n", status="ERROR"),
            step(2, "GENERIC", header, status="DONE"),
            step(3, "GENERIC", header + "\r\n\r\nCommand output:\r\n", status="DONE"),
            step(4, "GENERIC", "Command output:\r\n" + header, status="DONE"),
            step(5, "GENERIC", "", status="ERROR"),
            step(6, "CHECKPOINT", "Summary"),
        ]
        write_jsonl(full, rows)
        synth, _, _ = ar._find_or_synthesize_capture(full)
        opening, _ = ar.build_rehydration(full)
        capture = json.loads(full.with_name("recall_capture_cp6.json").read_bytes())
        for doc in (synth, capture):
            failures = [(a["res_step"], a["exit_code"]) for a in doc["tool_arcs"] if a["status"] == "ERROR"]
            assert failures == [(1, "7"), (2, "7"), (3, "7"), (5, "")]
        assert "exit=7" in opening
        hits = json.loads(ar.cli_search_archive(full, "Command exited", errors_only=True, fmt="json"))
        assert [h["step"] for h in hits["hits"]] == [1, 2, 3]
        expanded = json.loads(ar.cli_expand_range(full, "1-5", fmt="json"))["steps"]
        assert [e["step"] for e in expanded if "ERROR" in e["text"]] == [1, 2, 3, 5]
        assert all("exit=7" in e["text"] for e in expanded[:3])


def test_primary_identity_survives_system_warmup_and_nested_worker_markers() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        primary = {**payload, "isSubagent": False, "rootConversationId": payload["conversationId"], "nestingDepth": 0}
        for count in (11, 12, 37):
            rows = [step(i, "SYSTEM_MESSAGE", "startup") for i in range(count)]
            rows.extend([step(count, "USER_INPUT", "Monitor"), step(count + 1, "PLANNER_RESPONSE", input_tokens=450_001)])
            write_jsonl(full, rows)
            assert not ar.detect_subagent_transcript(full)
        write_jsonl(compact, rows)
        nested = {"common": {"rootConversationId": "parent"}}
        assert run_hook_subproc({**primary, **nested}) == {}
        assert run_hook_subproc({**primary, "metadata": {"root_conversation_id": "parent"}}) == {}
        assert ar.NUDGE_PREFIX in hook_text(run_hook_subproc(primary))

        rows.append(step(len(rows), "SYSTEM_MESSAGE",
                         "[Notice] The conversation has been idle for 15m with background tasks or subagents still running.",
                         source="SYSTEM"))
        for log in (compact, full):
            write_jsonl(log, rows)
        idle = {**primary, "invocationNum": 0, "initialNumSteps": len(rows), "lastUserInput": "Monitor"}
        assert run_hook_subproc({**idle, **nested}) == {}
        assert run_hook_subproc({**idle, "metadata": {"isSubagent": True}}) == {}
        assert run_hook_subproc(idle) == {"terminationBehavior": "terminate"}


def test_observe_requires_full_confirmation_and_separate_cooldown() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        rows = [step(0, "USER_INPUT", "Monitor"), step(1, "PLANNER_RESPONSE", "Waiting"),
                step(2, "SYSTEM_MESSAGE",
                     "[Notice] The conversation has been idle for 15m with background tasks or subagents still running.",
                     source="SYSTEM")]
        payload.update(invocationNum=0, initialNumSteps=3, lastUserInput="Monitor")
        write_jsonl(compact, rows)
        write_jsonl(full, rows + [step(3, "SYSTEM_MESSAGE", "Task finished")])
        observe = {"AGY_RECALL_IDLE_GUARD": "observe"}
        state = full.with_name("recall_state.json")
        assert run_hook_subproc(payload, observe) == {}
        assert not json.loads(state.read_bytes()).get("idle_guard", {}).get("observed_count")

        write_jsonl(full, rows)
        for _ in range(2):
            assert run_hook_subproc(payload, observe) == {}
        ig = json.loads(state.read_bytes())["idle_guard"]
        assert ig["observed_count"] == 1 and ig["blocked_count"] == ig["last_block_ts"] == 0
        assert run_hook_subproc(payload) == {"terminationBehavior": "terminate"}
        blocked = json.loads(state.read_bytes())["idle_guard"]
        assert blocked["blocked_count"] == 1 and blocked["observed_count"] == 1
        for mode in ("block", "observe"):
            for now in (997, 1001, 1299):
                action, update = ar._maybe_guard_idle_wakeup(
                    payload, compact, full, {"idle_guard": {"last_block_ts": 1000}},
                    now_ts=now, env={"AGY_RECALL_IDLE_GUARD": mode},
                )
                assert action == "allow" and not (update or {}).get("observed_count")
            action, _ = ar._maybe_guard_idle_wakeup(
                payload, compact, full, {"idle_guard": {"last_block_ts": 1000}},
                now_ts=1300, env={"AGY_RECALL_IDLE_GUARD": mode},
            )
            assert action == mode


def test_backfilled_steps_invalidate_prefix_and_incremental_reuse() -> None:
    for advance in (False, True):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            first, cp = step(0, "USER_INPUT", "Alpha"), step(2, "CHECKPOINT", "Summary")
            for log in (compact, full):
                write_jsonl(log, [first, cp])
            assert "checkpoint=2" in hook_text(run_hook_subproc(payload))
            old = full.with_name("recall_capture_cp2.json")
            pin = hashlib.sha256(old.read_bytes()).hexdigest()
            rows = [first, step(1, "USER_INPUT", "late-before-cp"), cp]
            if advance:
                rows.append(step(4, "CHECKPOINT", "Next"))
            for log in (compact, full):
                write_jsonl(log, rows)
            args = ["--transcript", str(full), "--select", "/user_requests", "--format", "json"]
            assert "late-before-cp" in run_cli_subproc(args).stdout
            assert run_cli_subproc([*args, "--capture-sha256", pin]).returncode != 0
            current = 4 if advance else 2
            assert f"checkpoint={current}" in hook_text(run_hook_subproc(payload))
            snapshot = json.loads(full.with_name(f"recall_capture_cp{current}.json").read_bytes())
            assert [v["text"] for v in snapshot["user_requests"]] == ["Alpha", "late-before-cp"]
            assert run_hook_subproc(payload) == {}


def test_rewind_keeps_current_capture_and_cli_target() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        rows = [step(0, "USER_INPUT", "Past")]
        for n in (3, 5, 7):
            rows.append(step(n, "CHECKPOINT", "Old history"))
            for log in (compact, full):
                write_jsonl(log, rows)
            assert "injectSteps" in run_hook_subproc(payload)
            os.utime(full.with_name(f"recall_capture_cp{n}.json"), (2000000000, 2000000000))
        for log in (compact, full):
            write_jsonl(log, [step(0, "USER_INPUT", "Rewound"), step(1, "CHECKPOINT", "New history")])
        assert "checkpoint=1" in hook_text(run_hook_subproc(payload))
        cap = full.with_name("recall_capture_cp1.json")
        assert cap.is_file() and len(list(full.parent.glob("recall_capture_cp*.json"))) == 3
        cache = json.loads(full.with_name("recall_state.json").read_bytes())["sealed_cache"]
        assert cache["capture_sha256"] == hashlib.sha256(cap.read_bytes()).hexdigest()
        page = json.loads(ar.cli_select_capture(full, ["/user_requests"], fmt="json"))
        assert page["capture_file"] == str(cap) and "Rewound" in page["content"]
        assert run_hook_subproc(payload) == {}


def test_first_state_write_failure_retries_after_freshness_window() -> None:
    for changed in (False, True):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            path = full.with_name("recall_state.json")
            blocked = path.with_suffix(".json.tmp")
            rows = [step(0, "USER_INPUT", "Original"), step(1, "CHECKPOINT", "Summary")]
            for log in (compact, full):
                write_jsonl(log, rows)
            blocked.mkdir()
            assert run_hook_subproc(payload) == {} and not path.exists()
            assert full.with_name("recall_capture_cp1.json").is_file()
            blocked.rmdir()
            if changed:
                rows[0]["content"] = "Different"
            rows.extend(step(i, "PLANNER_RESPONSE", "later") for i in range(2, 11))
            for log in (compact, full):
                write_jsonl(log, rows)
            response = run_hook_subproc(payload)
            if changed:
                assert response == {}  # Never transfer a retry to unrelated history.
            else:
                assert "injectSteps" in response and "checkpoint=1" in hook_text(response)
                assert json.loads(path.read_bytes())["sealed_cache"]["capture_path"]
            assert not path.with_suffix(".retry").exists() and run_hook_subproc(payload) == {}


def test_jsonl_reserialization_repairs_without_duplicate_delivery() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        rows = [step(0, "USER_INPUT", "原始内容"), step(1, "CHECKPOINT", "Summary")]
        for log in (compact, full):
            write_jsonl(log, rows)
        assert "checkpoint=1" in hook_text(run_hook_subproc(payload))
        full.write_bytes(b"".join(json.dumps(row, sort_keys=True, separators=(",", ":")).encode() + b"\n"
                                  for row in rows))
        assert run_hook_subproc(payload) == {}
        assert json.loads(ar.cli_list_capture(full, fmt="json"))["capture_file"]
        assert run_hook_subproc(payload) == {}
        rows[0]["content"] = "原始 内容"
        write_jsonl(full, rows)
        assert "checkpoint=1" in hook_text(run_hook_subproc(payload))
        assert run_hook_subproc(payload) == {}


def test_anonymous_receipts_do_not_confirm_late_named_calls() -> None:
    for identified in (False, True):
        with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
            compact, full, payload = transcript_pair(Path(td))
            cmd = {"name": "run_command", "id": "cmd", "args": {"CommandLine": "python -V"}}
            ask = {"name": "ask_question", "args": {"questions": [{"question": "Target?"}]}}
            rows = [step(0, "USER_INPUT", "Choose"), step(1, "PLANNER_RESPONSE", tool_calls=[cmd]),
                    step(2, "CHECKPOINT", "Waiting for version")]
            for log in (compact, full):
                write_jsonl(log, rows)
            assert "checkpoint=2" in hook_text(run_hook_subproc(payload))
            rows.extend([
                step(3, "USER_INPUT", "Also check the target"),
                step(4, "PLANNER_RESPONSE", tool_calls=[ask]),
                step(5, "GENERIC", "Python 3.15", status="DONE", **({"toolCallId": "cmd"} if identified else {})),
                step(6, "GENERIC", "User selected: staging", status="DONE"),
                step(7, "PLANNER_RESPONSE", tool_calls=[ask]),
                step(8, "GENERIC", "User selected: final", status="DONE"),
                step(9, "CHECKPOINT", "Summary"),
            ])
            for log in (compact, full):
                write_jsonl(log, rows)
            assert "checkpoint=9" in hook_text(run_hook_subproc(payload))
            capture = json.loads(full.with_name("recall_capture_cp9.json").read_bytes())
            _, replay, _ = transcript_pair(Path(td) / "replay")
            write_jsonl(replay, rows)
            expected = (["User selected: staging"] if identified else []) + ["User selected: final"]
            for doc in (capture, ar._find_or_synthesize_capture(replay)[0]):
                assert [d["answer"] for d in doc["decisions"]] == expected
            assert not capture["meta"]["pending_results"]
            if not identified:
                # A v4.2.2 capture could be structurally valid yet contain a
                # command reply as an answer. Reconstruct it from the source.
                capture["meta"].pop("result_matching_revision", None)
                capture["decisions"][0]["answer"] = "Python 3.15"
                path = full.with_name("recall_capture_cp9.json")
                path.write_bytes(json.dumps(capture).encode())
                state = full.with_name("recall_state.json")
                data = json.loads(state.read_bytes())
                data["sealed_cache"]["capture_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
                state.write_bytes(json.dumps(data).encode())
                rows.append(step(10, "CHECKPOINT", "Upgrade"))
                for log in compact, full:
                    write_jsonl(log, rows)
                assert "checkpoint=10" in hook_text(run_hook_subproc(payload))
                upgraded = json.loads(full.with_name("recall_capture_cp10.json").read_bytes())
                assert [d["answer"] for d in upgraded["decisions"]] == expected


def test_reused_call_id_cannot_confirm_ambiguous_answers() -> None:
    for same_batch in (False, True):
        with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
            _, full, _ = transcript_pair(Path(td))
            ask = {"id": "same", "name": "ask_question", "args": {"questions": [{"question": "Target?"}]}}
            cmd = {"id": "same", "name": "run_command", "args": {"CommandLine": "python -V"}}
            rows = [step(0, "USER_INPUT", "Choose"),
                    step(1, "PLANNER_RESPONSE", tool_calls=[ask, cmd] if same_batch else [ask])]
            if not same_batch:
                rows.append(step(2, "PLANNER_RESPONSE", tool_calls=[cmd]))
            rows.extend([
                step(3, "GENERIC", "Python 3.15", status="DONE", tool_call_id="same"),
                step(4, "GENERIC", "Ambiguous", status="DONE", toolCallId="same"),
                step(5, "PLANNER_RESPONSE", tool_calls=[ask]),
                step(6, "GENERIC", "Confirmed", status="DONE", tool_call_id="same"),
                step(7, "CHECKPOINT", "Summary"),
            ])
            write_jsonl(full, rows)
            synth = ar._find_or_synthesize_capture(full)[0]
            ar.build_rehydration(full)
            capture = json.loads(full.with_name("recall_capture_cp7.json").read_bytes())
            for doc in (capture, synth):
                assert [(d["call_step"], d["answer"]) for d in doc["decisions"]] == [(5, "Confirmed")]
            assert not capture["meta"]["pending_results"]


def test_read_coverage_distinguishes_literal_numeric_titles() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        _, full, _ = transcript_pair(Path(td))
        rows = [step(0, "USER_INPUT", "Check reports")]
        expected = {}
        for index, (disk, response, ranges) in enumerate([
            ("2026:\nProject report\n", "2026:\nProject report\n", [[1, 2]]),
            ("\n2026:\nReport\n", "Completed At: now\n\n2026:\nReport\n", [[1, 3]]),
            ("2026:\nReport\n", "Showing lines 1-2 of 2\n2026:\nReport", [[1, 2]]),
            ("2026:\nReport\n", "2026:\nDifferent", []),
            ("\nReport\n", "1:\n2: Report", [[1, 2]]),
            ("\nReport\n", "1:\n3: Report", []),
        ]):
            path = Path(td) / f"report{index}.txt"
            path.write_text(disk, encoding="utf-8")
            expected[path.name] = ranges
            call = {"name": "read_file", "args": {"Path": str(path)}}
            rows.append(step(len(rows), "PLANNER_RESPONSE", tool_calls=[call]))
            rows.append(step(len(rows), "GENERIC", response, status="DONE"))
        rows.append(step(len(rows), "CHECKPOINT", "Summary"))
        write_jsonl(full, rows)
        synth = ar._find_or_synthesize_capture(full)[0]
        ar.build_rehydration(full)
        capture = json.loads(full.with_name(f"recall_capture_cp{len(rows) - 1}.json").read_bytes())
        for doc, field in ((capture, "read_ranges"), (synth, "ranges")):
            assert {Path(file["path"]).name: file[field] for file in doc["files"]} == expected


def test_conflicting_host_and_nested_roots_fail_open() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        rows = [step(0, "USER_INPUT", "Monitor"),
                step(1, "PLANNER_RESPONSE", "Waiting", input_tokens=450_001),
                step(2, "SYSTEM_MESSAGE",
                     "[Notice] The conversation has been idle for 15m with background tasks or subagents still running.",
                     source="SYSTEM")]
        for log in compact, full:
            write_jsonl(log, rows)
        current = payload["conversationId"]
        payload.update(invocationNum=0, initialNumSteps=3, lastUserInput="Monitor",
                       metadata={"rootConversationId": current})
        host = {"ANTIGRAVITY_ROOT_CONVERSATION_ID": "aaaaaaaa-1111-2222-3333-444444444444"}
        assert run_hook_subproc(payload, {**host, "AGY_RECALL_IDLE_GUARD": "observe"}) == {}
        assert run_hook_subproc(payload, host) == {}
        state = json.loads(full.with_name("recall_state.json").read_bytes())
        assert not state.get("idle_guard", {}).get("observed_count")
        assert not state.get("idle_guard", {}).get("blocked_count")
        # The conflict neither spends the reminder nor starts a cooldown.
        host["ANTIGRAVITY_ROOT_CONVERSATION_ID"] = current
        assert ar.NUDGE_PREFIX in hook_text(run_hook_subproc({**payload, "invocationNum": 1}, host))
        assert run_hook_subproc(payload, host) == {"terminationBehavior": "terminate"}


def test_long_initial_prompt_and_explicit_roles_agree_on_recovery() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        rows = [step(0, "SYSTEM_MESSAGE", "startup"), step(1, "USER_INPUT", "A" * 140_000),
                step(2, "PLANNER_RESPONSE", input_tokens=450_001)]
        for log in compact, full:
            write_jsonl(log, rows)
        assert not ar.detect_subagent_transcript(full)
        assert run_hook_subproc({**payload, "isSubagent": True}) == {}
        assert ar.NUDGE_PREFIX in hook_text(run_hook_subproc(payload))
        rows.append(step(3, "CHECKPOINT", "Summary"))
        for log in compact, full:
            write_jsonl(log, rows)
        assert "User Request Timeline" in hook_text(run_hook_subproc(payload))
        doc = json.loads(full.with_name("recall_capture_cp3.json").read_bytes())
        assert doc["meta"]["is_subagent"] is False

    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        rows = [step(0, "SYSTEM_MESSAGE", "instructions"), step(1, "PLANNER_RESPONSE", "Working"),
                step(2, "GENERIC", "output" * 25_000, status="DONE")]
        write_jsonl(full, rows)
        assert ar.detect_subagent_transcript(full)
        for checkpoint, worker in ((3, True), (4, False)):
            rows.append(step(checkpoint, "CHECKPOINT", "Summary"))
            for log in compact, full:
                write_jsonl(log, rows)
            card = hook_text(run_hook_subproc({**payload, "isSubagent": worker}))
            doc = json.loads(full.with_name(f"recall_capture_cp{checkpoint}.json").read_bytes())
            assert doc["meta"]["is_subagent"] is worker
            assert ("Parent Agent Assignment" in card) is worker
            assert ("[Parent Agent Brief]" in str(doc["user_requests"])) is worker


def test_command_like_noncommand_bodies_remain_literal() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        _, full, _ = transcript_pair(Path(td))
        failed, ok = "Command exited with code 7.", "Command exited with code 0."
        paths = [Path(td) / f"example{i}.txt" for i in range(2)]
        for path, body in zip(paths, (failed, ok)):
            path.write_text(body, encoding="utf-8")
        rows = [
            step(0, "USER_INPUT", "Read examples"),
            step(1, "PLANNER_RESPONSE", tool_calls=[
                {"id": "read", "name": "read_file", "args": {"Path": str(paths[0])}},
                {"id": "cmd", "name": "run_command", "args": {"CommandLine": "test"}},
            ]),
            step(2, "GENERIC", failed, status="DONE", tool_call_id="cmd"),
            step(3, "GENERIC", failed, status="DONE", toolCallId="read"),
            step(4, "PLANNER_RESPONSE", tool_calls=[{"name": "read_file", "args": {"Path": str(paths[1])}}]),
            step(5, "GENERIC", ok, status="DONE"),
            step(6, "PLANNER_RESPONSE", tool_calls=[
                {"name": "ask_question", "args": {"questions": [{"question": "What was printed?"}]}},
            ]),
            step(7, "GENERIC", failed, status="DONE"),
            step(8, "CHECKPOINT", "Summary"),
        ]
        write_jsonl(full, rows)
        synth, _, _ = ar._find_or_synthesize_capture(full)
        ar.build_rehydration(full)
        capture = json.loads(full.with_name("recall_capture_cp8.json").read_bytes())
        for doc, field in ((synth, "ranges"), (capture, "read_ranges")):
            assert [rec[field] for rec in doc["files"]] == [[[1, 1]], [[1, 1]]]
            assert [d["answer"] for d in doc["decisions"]] == [failed]
            assert [a["res_step"] for a in doc["tool_arcs"] if a["status"] == "ERROR"] == [2]
        hits = json.loads(ar.cli_search_archive(full, "Command exited", errors_only=True, fmt="json"))["hits"]
        assert [h["step"] for h in hits] == [2]
        # The range omits both the calls and the first result of a mixed batch.
        expanded = json.loads(ar.cli_expand_range(full, "3,5,7", fmt="json"))["steps"]
        assert [r["step"] for r in expanded] == [3, 5, 7]
        for r, body in zip(expanded, (failed, ok, failed)):
            assert body in r["text"] and "ERROR" not in r["text"] and "exit=" not in r["text"]


def test_synthesized_background_arcs_match_saved_capture() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        _, full, payload = transcript_pair(Path(td))
        task, other = (f"{payload['conversationId']}/task-{i}" for i in (1, 10))
        rows = [step(0, "USER_INPUT", "Check tasks")]
        for tid in (task, other):
            rows.append(step(len(rows), "PLANNER_RESPONSE", tool_calls=[{"name": "run_command", "args": {}}]))
            rows.append(step(len(rows), "GENERIC", f"Tool is running as a background task with task id: {tid}",
                             status="RUNNING"))
        prefix = "[Message] timestamp=2026-12-03T01:05:00Z sender="
        result = f'Task id "{task}" finished with result:\r\nCommand exited with code 7.\r\nCommand output:\r\nTrace'
        rows += [
            step(5, "SYSTEM_MESSAGE", f"{prefix}{other} content={result}"),
            step(6, "SYSTEM_MESSAGE", f"{prefix}{task} content={result}"),
            step(7, "SYSTEM_MESSAGE", f"{prefix}{task} content={result}"),
        ]

        def select_arcs() -> list[dict]:
            page = json.loads(ar.cli_select_capture(full, ["/tool_arcs"], fmt="json"))
            return json.loads(page["content"])["selections"][0]["value"]

        write_jsonl(full, rows)
        arcs = {a["task_id"]: a for a in select_arcs()}
        assert set(arcs) == {task, other}
        assert arcs[other]["status"] == "RUNNING"
        assert (arcs[task]["res_step"], arcs[task]["status"], arcs[task]["exit_code"]) == (6, "ERROR", "7")
        assert arcs[task]["output"] == "Trace"
        restart = "[Notice] All your subagents and background tasks have been stopped due to server restart."
        rows += [step(8, "SYSTEM_MESSAGE", f"{prefix}system content={restart}"), step(9, "CHECKPOINT", "Summary")]
        write_jsonl(full, rows)
        synth = select_arcs()
        assert [a["status"] for a in synth] == ["ERROR", "STOPPED (server restart)"]
        ar.build_rehydration(full)
        assert full.with_name("recall_capture_cp9.json").is_file()
        assert select_arcs() == synth


def test_retry_reformatted_history_checks_content_and_capture() -> None:
    for variant in ("format", "edit", "corrupt"):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            state = full.with_name("recall_state.json")
            blocked = state.with_suffix(".json.tmp")
            rows = [step(0, "USER_INPUT", "目标 A"), step(1, "CHECKPOINT", "summary")]
            for log in compact, full:
                write_jsonl(log, rows)
            blocked.mkdir()
            assert run_hook_subproc(payload) == {} and state.with_suffix(".retry").is_file()
            blocked.rmdir()
            if variant == "corrupt":
                full.with_name("recall_capture_cp1.json").write_bytes(b"{}")
            if variant == "edit":
                rows[0]["content"] = "目标 B"
            rows.extend(step(i, "PLANNER_RESPONSE", "after") for i in range(2, 11))
            write_jsonl(compact, rows)
            full.write_bytes(b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in rows))
            answer = run_hook_subproc(payload)
            if variant in ("edit", "corrupt"):
                assert answer == {}
            else:
                assert "injectSteps" in answer and "目标 A" in hook_text(answer)
            assert not state.with_suffix(".retry").exists() and run_hook_subproc(payload) == {}


def test_freshness_uses_top_level_index_after_long_body() -> None:
    for last, nested in ((10, 1), (9, 999)):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            rows = [step(0, "USER_INPUT", "test"), step(1, "CHECKPOINT", "summary")]
            rows.extend({"meta": {"step_index": nested}, "content": "z" * 1024,
                         "type": "PLANNER_RESPONSE", "step_index": i} for i in range(2, last + 1))
            for log in compact, full:
                write_jsonl(log, rows)
            assert ar.scan_compact_tail(compact, 0, None)[1] == last
            assert ("injectSteps" in run_hook_subproc(payload)) == (last == 9)
            assert run_hook_subproc(payload) == {}


def test_malformed_line_before_checkpoint_recovers_then_invalidates() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        rows = [step(0, "USER_INPUT", "Start"), step(2, "CHECKPOINT", "summary")]
        write_jsonl(compact, rows)
        first, cp = compact.read_bytes().splitlines(keepends=True)
        full.write_bytes(first + b'{"step_index":1,\n' + cp)
        answer = run_hook_subproc(payload)
        assert "injectSteps" in answer and "Start" in hook_text(answer)
        assert run_hook_subproc(payload) == {}
        path = full.with_name("recall_capture_cp2.json")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert json.loads(ar.cli_list_capture(full, fmt="json"))["capture_file"] == str(path)
        rows.insert(1, step(1, "USER_INPUT", "Repaired"))
        write_jsonl(full, rows)
        args = ["--transcript", str(full), "--select", "/user_requests"]
        assert run_cli_subproc([*args, "--capture-sha256", digest]).returncode != 0
        assert "Repaired" in hook_text(run_hook_subproc(payload))
        assert run_hook_subproc(payload) == {}


def test_cli_prefers_published_snapshot_while_state_write_pending() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        rows = [step(0, "USER_INPUT", "Alpha"), step(1, "CHECKPOINT", "first")]
        for log in compact, full:
            write_jsonl(log, rows)
        assert "checkpoint=1" in hook_text(run_hook_subproc(payload))
        old = full.with_name("recall_capture_cp1.json")
        pin = hashlib.sha256(old.read_bytes()).hexdigest()
        os.utime(old, (2000000000, 2000000000))
        state = full.with_name("recall_state.json")
        before = state.read_bytes()
        blocked = state.with_suffix(".json.tmp")
        blocked.mkdir()
        rows.extend([step(2, "USER_INPUT", "Beta"), step(3, "CHECKPOINT", "second")])
        for log in compact, full:
            write_jsonl(log, rows)
        assert run_hook_subproc(payload) == {}
        assert full.with_name("recall_capture_cp3.json").is_file()
        args = ["--transcript", str(full), "--select", "/user_requests", "--format", "json"]
        page = json.loads(run_cli_subproc(args).stdout)
        assert "Beta" in page["content"] and page["capture_file"].endswith("cp3.json")
        assert json.loads(ar.cli_list_capture(full, fmt="json"))["capture_file"] == page["capture_file"]
        pinned = json.loads(run_cli_subproc([*args, "--capture-sha256", pin]).stdout)
        assert "Beta" not in pinned["content"] and "Alpha" in pinned["content"]
        assert state.read_bytes() == before
        blocked.rmdir()
        assert "checkpoint=3" in hook_text(run_hook_subproc(payload))
        assert run_hook_subproc(payload) == {}


def test_upgrade_legacy_snapshot_deduplicates_only_verified_equivalent_views() -> None:
    for variant in ("format", "format_both", "edit", "planner", "bad_digest"):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            rows = [step(0, "USER_INPUT", "原始请求"), step(1, "PLANNER_RESPONSE", "Initial plan"),
                    step(2, "CHECKPOINT", "summary")]
            for log in compact, full:
                write_jsonl(log, rows)
            assert "checkpoint=2" in hook_text(run_hook_subproc(payload))
            state = full.with_name("recall_state.json")
            cap = full.with_name("recall_capture_cp2.json")
            data = json.loads(state.read_bytes())
            cache = data["sealed_cache"]
            doc = json.loads(cap.read_bytes())
            # A pre-history-digest v2 snapshot, with no delivery marker in the log.
            cache.pop("history_sha256")
            doc["meta"].pop("history_sha256")
            doc["meta"].pop("result_matching_revision", None)
            cap.write_bytes(json.dumps(doc).encode())
            if variant != "bad_digest":
                cache["capture_sha256"] = hashlib.sha256(cap.read_bytes()).hexdigest()
            state.write_bytes(json.dumps(data).encode())
            if variant == "edit":
                rows[0]["content"] = "Different"
            if variant == "planner":
                rows[1]["content"] = "Updated plan"
            full.write_bytes(b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in rows))
            if variant == "format_both":
                compact.write_bytes(full.read_bytes())
            answer = run_hook_subproc(payload)
            assert ("injectSteps" in answer) == (variant not in ("format", "format_both"))
            assert json.loads(state.read_bytes())["sealed_cache"]["history_sha256"]
            assert run_hook_subproc(payload) == {}
            rows[0]["content"] = "Final edit"
            write_jsonl(full, rows)
            assert "Final edit" in hook_text(run_hook_subproc(payload))


def test_long_model_reply_never_authorizes_primary_actions() -> None:
    for first in (step(1, "PLANNER_RESPONSE", "A" * 140_000),
                  {"step_index": 1, "metadata": {"type": "USER_INPUT"},
                   "content": "B" * 140_000, "type": "PLANNER_RESPONSE"}):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            rows = [step(0, "SYSTEM_MESSAGE", "Task assignment"), first,
                    step(2, "CHECKPOINT", "# Parent Agent Messages")]
            for log in compact, full:
                write_jsonl(log, rows)
            assert "Parent Agent Assignment" in hook_text(run_hook_subproc(payload))
            rows.append(step(3, "PLANNER_RESPONSE", "Waiting", input_tokens=450_001))
            for log in compact, full:
                write_jsonl(log, rows)
            assert run_hook_subproc(payload) == {}
            rows.append(step(4, "SYSTEM_MESSAGE",
                             "[Notice] The conversation has been idle for 15m with background tasks or subagents still running.",
                             source="SYSTEM"))
            idle = {**payload, "invocationNum": 0, "initialNumSteps": 5, "lastUserInput": ""}
            for log in compact, full:
                write_jsonl(log, rows)
            assert run_hook_subproc(idle) == {}
            assert run_hook_subproc(idle, {"AGY_RECALL_IDLE_GUARD": "observe"}) == {}
            state = json.loads(full.with_name("recall_state.json").read_bytes())
            assert not state.get("idle_guard", {}).get("observed_count")
            assert not state.get("idle_guard", {}).get("blocked_count")


def test_root_conflicts_and_broadcasts_never_create_parent_instructions() -> None:
    for worker in False, True:
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            cid = payload["conversationId"]
            other = "aaaaaaaa-1111-2222-3333-444444444444"
            prefix = "[Message] timestamp=2026-12-03T01:05:00Z sender="
            payload.update(isSubagent=worker, nestingDepth=int(worker), metadata={"rootConversationId": cid})
            env = {"ANTIGRAVITY_ROOT_CONVERSATION_ID": other}
            rows = [step(0, "USER_INPUT", "Monitor"),
                    step(1, "SYSTEM_MESSAGE", f"{prefix}{cid} content=[swarm] new board message: SELF"),
                    step(2, "SYSTEM_MESSAGE", f"{prefix}{other} content=[swarm] new board message: BOARD"),
                    step(3, "SYSTEM_MESSAGE", f"{prefix}{cid} content=Own notification"),
                    step(4, "SYSTEM_MESSAGE", f"{prefix}{other} content=Check packages"),
                    step(5, "CHECKPOINT", "# Parent Agent Messages" if worker else "# User Requests")]
            for log in compact, full:
                write_jsonl(log, rows)
            synth = ar._find_or_synthesize_capture(full)[0]
            card = hook_text(run_hook_subproc(payload, env))
            doc = json.loads(full.with_name("recall_capture_cp5.json").read_bytes())
            assert doc["meta"]["is_subagent"] is worker
            expected = ["Monitor"] + (["[Parent Agent Brief] Check packages"] if worker else [])
            assert [r["text"] for r in doc["user_requests"]] == expected
            assert "Check packages" in card
            for bad in ("[swarm] new board message", "Own notification"):
                assert all(bad not in str(view) for view in (synth, card, doc))


def test_cross_batch_anonymous_results_cannot_confirm_answers_or_edits() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        compact, full, payload = transcript_pair(Path(td))
        path = Path(td) / "module.py"
        path.write_text("example\n", encoding="utf-8")
        cmd = {"name": "run_command", "args": {"CommandLine": "python -V"}}
        ask = {"name": "ask_question", "args": {"questions": [{"question": "Target?"}]}}
        rows = [step(0, "USER_INPUT", "Review"), step(1, "PLANNER_RESPONSE", tool_calls=[cmd]),
                step(2, "CHECKPOINT", "Pending command")]
        for log in compact, full:
            write_jsonl(log, rows)
        assert "checkpoint=2" in hook_text(run_hook_subproc(payload))
        rows.extend([
            step(3, "PLANNER_RESPONSE", tool_calls=[ask]),
            step(4, "GENERIC", "Python 3.15", status="DONE"),
            step(5, "GENERIC", "User selected: staging", status="DONE"),
            step(6, "PLANNER_RESPONSE", tool_calls=[cmd]),
            step(7, "USER_INPUT", "Check the file"),
            step(8, "PLANNER_RESPONSE", tool_calls=[{"name": "edit_file", "args": {"Path": str(path)}}]),
            step(9, "GENERIC", "Python 3.15", status="DONE"),
            step(10, "GENERIC", "Denied", status="ERROR"),
            step(11, "PLANNER_RESPONSE", tool_calls=[cmd, ask]),
            step(12, "GENERIC", "Python 3.15", status="DONE"),
            step(13, "GENERIC", "Confirmed target", status="DONE"),
            step(14, "CHECKPOINT", "Summary"),
        ])
        for log in compact, full:
            write_jsonl(log, rows)
        assert "checkpoint=14" in hook_text(run_hook_subproc(payload))
        _, replay, _ = transcript_pair(Path(td) / "replay")
        write_jsonl(replay, rows)
        capture = json.loads(full.with_name("recall_capture_cp14.json").read_bytes())
        for doc in capture, ar._find_or_synthesize_capture(replay)[0]:
            assert [d["answer"] for d in doc["decisions"]] == ["Confirmed target"]
            assert not any(f["modified"] for f in doc["files"])
        assert not capture["meta"]["pending_results"]


def test_numbered_read_never_expands_requested_range() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        _, full, _ = transcript_pair(Path(td))
        rows = [step(0, "USER_INPUT", "Read only line 3")]
        expected = {}
        for i, (third, response, ranges) in enumerate([
            ("C", "1: A", []),
            ("C", "Showing lines 1-1 of 4\n1: A", []),
            ("C", "Showing lines 4-4 of 4", []),
            ("1: A", "1: A", [[3, 3]]),
            ("C", "3: C", [[3, 3]]),
        ]):
            path = Path(td) / f"example{i}.txt"
            path.write_text(f"A\nB\n{third}\nD\n", encoding="utf-8")
            expected[path.name] = ranges
            read = {"name": "read_file", "args": {"Path": str(path), "StartLine": 3, "EndLine": 3}}
            rows.append(step(len(rows), "PLANNER_RESPONSE", tool_calls=[read]))
            rows.append(step(len(rows), "GENERIC", response, status="DONE"))
        rows.append(step(len(rows), "CHECKPOINT", "Summary"))
        write_jsonl(full, rows)
        synth = ar._find_or_synthesize_capture(full)[0]
        ar.build_rehydration(full)
        capture = json.loads(full.with_name(f"recall_capture_cp{len(rows) - 1}.json").read_bytes())
        for doc, key in ((synth, "ranges"), (capture, "read_ranges")):
            assert {Path(f["path"]).name: f[key] for f in doc["files"]} == expected


def test_pending_receipt_work_scales_with_calls_not_backlog() -> None:
    # Count ID comparisons and hashes so host load cannot skew the assertion.
    class MeteredID(str):
        operations = 0

        def __str__(self):
            return self

        def __hash__(self):
            MeteredID.operations += 1
            return super().__hash__()

        def __eq__(self, other):
            MeteredID.operations += 1
            return super().__eq__(other)

    def work(count: int) -> int:
        MeteredID.operations = 0
        pending = ar._PendingTools()
        for i in range(count):
            pending.start(i, [{"id": MeteredID(f"task-{i}"), "name": "run_command"}])
        assert pending.requires_replay()
        for i in reversed(range(count)):
            match = pending.take({"tool_call_id": MeteredID(f"task-{i}")})
            assert match is not None and match[0] == i
        assert not pending.requires_replay()
        return MeteredID.operations

    # Eight times the work must not approach the 64x cost of repeated rescans.
    small, large = work(64), work(512)
    assert 0 < small < large <= 16 * small, (small, large)


def test_invalid_tool_fields_do_not_hide_later_steps() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        compact, full, payload = transcript_pair(Path(td))
        ask = {"name": "ask_question", "args": {"questions": [{"question": "Target?"}]}}
        rows = [
            step(0, "USER_INPUT", "Start"),
            step(1, "PLANNER_RESPONSE", tool_calls=[None, ask]),
            step(2, "GENERIC", "Not an answer", status="DONE"),
            step(3, "GENERIC", "Staging", status="DONE"),
            step(4, "PLANNER_RESPONSE", "Keep this text", tool_calls="[]"),
            step(5, "PLANNER_RESPONSE", tool_calls=[{"name": "run_command", "args": "bad"}]),
            step(6, "GENERIC", "Done", status="DONE"),
            step(7, "USER_INPUT", "IndependentNeedle"),
            step(8, "CHECKPOINT", "Summary"),
        ]
        for log in compact, full:
            write_jsonl(log, rows)
        args = ["--transcript", str(full), "--format", "json"]
        for flags in (["--expand", "7"], ["--search", "IndependentNeedle", "--type", "USER"]):
            result = run_cli_subproc([*args, *flags])
            assert result.returncode == 0 and "IndependentNeedle" in result.stdout
        # Structural corruption is not a JSON parse error. Keep valid siblings
        # and the original --step body even when non-record rows are present.
        full.write_bytes(b'null\n[]\n{"step_index":"bad"}\n' + full.read_bytes())
        assert "IndependentNeedle" in ar.cli_expand_range(full, "1-7")
        assert "IndependentNeedle" in ar.cli_search_archive(full, "IndependentNeedle")
        raw = json.loads(ar.cli_read_step_paged(full, 1, fmt="json"))
        assert "null" in raw["content"] and "ask_question" in raw["content"]
        synth = ar._find_or_synthesize_capture(full)[0]
        assert "injectSteps" in run_hook_subproc(payload)
        saved = json.loads(full.with_name("recall_capture_cp8.json").read_bytes())
        for doc in synth, saved:
            assert [d["answer"] for d in doc["decisions"]] == ["Staging"]
            assert doc["user_requests"][-1]["text"] == "IndependentNeedle"


def test_ordinary_and_background_arc_selection_agree_before_and_after_capture() -> None:
    for successes, gap in ((1, 0), (8, 0), (2, 12)):
        with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
            _, full, payload = transcript_pair(Path(td))
            task = f"{payload['conversationId']}/task-1"
            cmd = {"name": "run_command", "args": {"CommandLine": "test"}}
            read = {"name": "read_file", "args": {"Path": str(Path(td) / "test.txt")}}
            done = (f"[Message] timestamp=2026-12-03T01:05:00Z sender={task} "
                    f'content=Task id "{task}" finished with result:\nCommand exited with code 7.\nTrace')
            rows = [
                step(0, "USER_INPUT", "Verify results"),
                step(1, "PLANNER_RESPONSE", tool_calls=[cmd]),
                step(2, "GENERIC", f"Tool is running as a background task with task id: {task}", status="RUNNING"),
                step(3, "SYSTEM_MESSAGE", done),
                step(4, "PLANNER_RESPONSE", tool_calls=[read, read] + [cmd] * successes),
                step(5, "GENERIC", "Read OK", status="DONE"),
                step(6, "GENERIC", "Read failed", status="ERROR"),
            ]
            for i in range(successes):
                rows.append(step(len(rows), "GENERIC", f"Result {i}", status="DONE"))
            cp = len(rows) + gap
            rows.append(step(cp, "CHECKPOINT", "Summary"))
            write_jsonl(full, rows)

            def select() -> list[dict]:
                page = json.loads(ar.cli_select_capture(full, ["/tool_arcs"], fmt="json"))
                return json.loads(page["content"])["selections"][0]["value"]

            replay = select()
            expected = [3] if gap else [3, 6, *range(7, 7 + successes)][-8:]
            assert [a["res_step"] for a in replay] == expected
            ar.build_rehydration(full)
            assert full.with_name(f"recall_capture_cp{cp}.json").is_file()
            assert select() == replay
            if successes == 8:
                # When ordinary results age out, an earlier background failure
                # can re-enter the last eight. Incremental and cold replay must agree.
                compact = Path(payload["transcriptPath"])
                write_jsonl(compact, rows)
                assert "injectSteps" in run_hook_subproc(payload)
                rows.append(step(cp + 12, "CHECKPOINT", "Later"))
                for log in compact, full:
                    write_jsonl(log, rows)
                assert "injectSteps" in run_hook_subproc(payload)
                _, cold, _ = transcript_pair(Path(td) / "cold")
                write_jsonl(cold, rows)
                expected = ar._find_or_synthesize_capture(cold)[0]["tool_arcs"]
                assert [a["res_step"] for a in expected] == [3]
                assert select() == expected


def test_pending_checkpoint_cannot_follow_a_replaced_history() -> None:
    for variant in ("user", "summary", "legacy", "same", "fresh_again"):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            rows = [step(0, "USER_INPUT", "Alpha"), step(1, "CHECKPOINT", "Summary")]
            write_jsonl(compact, rows)
            write_jsonl(full, rows[:1])
            assert run_hook_subproc(payload) == {}
            state = full.with_name("recall_state.json")
            waiting = json.loads(state.read_bytes())
            assert waiting["pending_checkpoint"] == 1
            if variant == "legacy":
                waiting.pop("pending_sha256", None)
                state.write_bytes(json.dumps(waiting).encode())
            if variant in ("user", "fresh_again"):
                rows[0]["content"] = "Beta"
            if variant == "summary":
                rows[1]["content"] = "Different"
            if variant == "fresh_again":
                write_jsonl(compact, rows)
                assert run_hook_subproc(payload) == {}
            rows.extend(step(i, "PLANNER_RESPONSE", "tail") for i in range(2, 11))
            compact.write_bytes(b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in rows))
            write_jsonl(full, rows)
            reply = run_hook_subproc(payload)
            if variant in ("same", "fresh_again"):
                assert rows[0]["content"] in hook_text(reply)
            else:
                assert reply == {} and not full.with_name("recall_capture_cp1.json").exists()
            assert run_hook_subproc(payload) == {}


def test_cli_uses_latest_available_checkpoint_not_file_time() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        rows = []
        for i, label in enumerate(("Alpha", "Beta", "Gamma")):
            rows.extend([step(2 * i, "USER_INPUT", label), step(2 * i + 1, "CHECKPOINT", "Summary")])
            for log in compact, full:
                write_jsonl(log, rows)
            if i < 2:
                assert label in hook_text(run_hook_subproc(payload))
        cp1 = full.with_name("recall_capture_cp1.json")
        os.utime(cp1, (2000000000, 2000000000))
        pin = hashlib.sha256(cp1.read_bytes()).hexdigest()
        blocked = full.with_name("recall_capture_cp5.json.tmp")
        blocked.mkdir()
        assert run_hook_subproc(payload) == {}
        args = ["--transcript", str(full), "--select", "/user_requests", "--format", "json"]
        page = json.loads(run_cli_subproc(args).stdout)
        assert page["capture_file"].endswith("cp3.json") and "Beta" in page["content"]
        assert json.loads(ar.cli_list_capture(full, fmt="json"))["capture_file"] == page["capture_file"]
        assert "Beta" not in json.loads(run_cli_subproc([*args, "--capture-sha256", pin]).stdout)["content"]
        blocked.rmdir()
        assert "Gamma" in hook_text(run_hook_subproc(payload))
        assert "Gamma" in run_cli_subproc(args).stdout


def _seed_pre_digest_snapshot(full: Path, checkpoint: int) -> None:
    state = full.with_name("recall_state.json")
    cap = full.with_name(f"recall_capture_cp{checkpoint}.json")
    data, doc = json.loads(state.read_bytes()), json.loads(cap.read_bytes())
    data["sealed_cache"].pop("history_sha256")
    doc["meta"].pop("history_sha256")
    doc["meta"].pop("result_matching_revision", None)
    cap.write_bytes(json.dumps(doc).encode())
    data["sealed_cache"]["capture_sha256"] = hashlib.sha256(cap.read_bytes()).hexdigest()
    state.write_bytes(json.dumps(data).encode())


def test_legacy_rewrite_of_both_logs_preserves_real_plan_changes() -> None:
    for changed, escaped in ((True, False), (False, False), (False, True)):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            rows = [step(0, "USER_INPUT", "开始"), step(1, "PLANNER_RESPONSE", "Plan A"),
                    step(2, "CHECKPOINT", "Summary")]
            for log in compact, full:
                if escaped:
                    log.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows))
                else:
                    write_jsonl(log, rows)
            assert "Plan A" in hook_text(run_hook_subproc(payload))
            _seed_pre_digest_snapshot(full, 2)
            if changed:
                rows[1]["content"] = "Plan B"
            for log in compact, full:
                log.write_bytes(b"".join(json.dumps(row, sort_keys=True).encode() + b"\n" for row in rows))
            reply = run_hook_subproc(payload)
            if changed:
                assert "injectSteps" in reply and "Plan B" in hook_text(reply)
            else:
                assert reply == {}
            assert run_hook_subproc(payload) == {}


def test_legacy_migration_does_not_resend_for_disk_profile_or_failed_commit() -> None:
    for variant in ("disk", "profile", "state"):
        with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
            compact, full, payload = transcript_pair(Path(td))
            path = Path(td) / "report.txt"
            path.write_text("Before\n", encoding="utf-8")
            rows = [step(0, "USER_INPUT", "Inspect"),
                    step(1, "PLANNER_RESPONSE", tool_calls=[{"name": "read_file", "args": {"Path": str(path)}}]),
                    step(2, "GENERIC", "1: Before", status="DONE"), step(3, "CHECKPOINT", "Summary")]
            for log in compact, full:
                write_jsonl(log, rows)
            assert "checkpoint=3" in hook_text(run_hook_subproc(payload))
            _seed_pre_digest_snapshot(full, 3)
            cap = full.with_name("recall_capture_cp3.json")
            old = cap.read_bytes()
            full.write_bytes(b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in rows))
            if variant == "disk":
                path.write_text("After\n", encoding="utf-8")
            env = {"AGY_RECALL_PROFILE": "full"} if variant == "profile" else {}
            if variant == "state":
                blocked = full.with_name("recall_state.json.tmp")
                blocked.mkdir()
                assert run_hook_subproc(payload) == {} and cap.read_bytes() == old
                blocked.rmdir()
            assert run_hook_subproc(payload, env) == {}
            assert run_hook_subproc(payload, env) == {}
            doc = json.loads(cap.read_bytes())
            assert doc["meta"]["history_sha256"]
            if variant == "disk":
                assert doc["files"][0]["read_ranges"] == []
            if variant == "profile":
                assert doc["meta"]["profile"] == "full"


def test_worker_checkpoint_vetoes_primary_actions_after_user_turn() -> None:
    for user_first, length in ((False, 140_000), (False, 8), (True, 8)):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            start = [step(0, "SYSTEM_MESSAGE", "Check packages"), step(1, "PLANNER_RESPONSE", "Working")]
            rows = ([step(0, "USER_INPUT", "Monitor")] if user_first else
                    start + [step(2, "USER_INPUT", "R" * length)])
            rows.append(step(len(rows), "CHECKPOINT", "# Parent Agent Messages"))
            for log in compact, full:
                write_jsonl(log, rows)
            assert "Parent Agent Assignment" in hook_text(run_hook_subproc(payload))
            rows.append(step(len(rows), "PLANNER_RESPONSE", "Waiting", input_tokens=450_001))
            for log in compact, full:
                write_jsonl(log, rows)
            assert run_hook_subproc(payload) == {}
            rows.append(step(len(rows), "SYSTEM_MESSAGE",
                             "[Notice] The conversation has been idle for 15m with background tasks or subagents still running.",
                             source="SYSTEM"))
            for log in compact, full:
                write_jsonl(log, rows)
            idle = {**payload, "invocationNum": 0, "lastUserInput": "", "initialNumSteps": len(rows)}
            assert run_hook_subproc(idle) == {}
            assert run_hook_subproc(idle, {"AGY_RECALL_IDLE_GUARD": "observe"}) == {}
            assert not json.loads(full.with_name("recall_state.json").read_bytes()).get("idle_guard")


def test_parent_sender_survives_siblings_notices_and_late_delivery() -> None:
    parent = "aaaaaaaa-1111-2222-3333-444444444444"
    sibling = "bbbbbbbb-1111-2222-3333-444444444444"

    def message(i: int, sender: str, body: str) -> dict:
        return step(i, "SYSTEM_MESSAGE", f"[Message] timestamp=2026-12-03T01:05:00Z sender={sender} content={body}")

    for via_env in False, True:
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            env = {"ANTIGRAVITY_PARENT_CONVERSATION_ID": parent} if via_env else {}
            if not via_env:
                payload["metadata"] = {"parentConversationId": parent}
            rows = [message(0, "system", "[Notice] Wake"), message(1, sibling, "Other report"),
                    step(2, "USER_INPUT", "Monitor"), step(3, "CHECKPOINT", "Summary")]
            for log in compact, full:
                write_jsonl(log, rows)
            assert run_hook_subproc(payload, env)
            rows += [message(4, parent, "[swarm] new board message: hello"),
                     message(5, parent.upper(), "Actual assignment"), step(6, "CHECKPOINT", "Summary")]
            for log in compact, full:
                write_jsonl(log, rows)
            assert "Actual assignment" in hook_text(run_hook_subproc(payload, env))
            doc = json.loads(full.with_name("recall_capture_cp6.json").read_bytes())
            assert [u["text"] for u in doc["user_requests"]] == ["Monitor", "[Parent Agent Brief] Actual assignment"]
            assert [s["cid"] for s in doc["subagents"]] == [sibling]


def test_mixed_case_self_messages_are_not_assignments_or_replies() -> None:
    with tempfile.TemporaryDirectory() as td:
        cid = "cccccccc-1111-2222-3333-444444444444"
        parent = "aaaaaaaa-1111-2222-3333-444444444444"
        logs = Path(td) / "brain" / cid / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        full = logs / "transcript_full.jsonl"
        prefix = "[Message] timestamp=2026-12-03T01:05:00Z sender="
        write_jsonl(full, [step(0, "SYSTEM_MESSAGE", f"{prefix}{cid.upper()} content=OwnUpdate"),
                           step(1, "SYSTEM_MESSAGE", f"{prefix}{parent} content=Actual task"),
                           step(2, "CHECKPOINT", "# Parent Agent Messages")])
        assert not json.loads(ar.cli_search_archive(full, "OwnUpdate", step_type="SUBAGENT", fmt="json"))["hits"]
        assert "OwnUpdate" not in str(ar._find_or_synthesize_capture(full)[0]["subagents"])
        assert ar.build_rehydration(full)
        doc = json.loads(full.with_name("recall_capture_cp2.json").read_bytes())
        assert [u["text"] for u in doc["user_requests"]] == ["[Parent Agent Brief] Actual task"]
        assert not doc["subagents"]


def _tool_replays(full: Path, rows: list[dict]) -> tuple[dict, dict]:
    write_jsonl(full, rows)
    cold, _, _ = ar._find_or_synthesize_capture(full)
    assert ar.build_rehydration(full)
    capture = full.with_name(f"recall_capture_cp{rows[-1]['step_index']}.json")
    return cold, json.loads(capture.read_bytes())


def test_malformed_sibling_parameters_preserve_raw_queries_and_valid_arguments() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        _, full, _ = transcript_pair(Path(td))
        path = Path(td) / "input.txt"
        path.write_text("hello\n", encoding="utf-8")
        calls = [
            {"name": "run_command", "args": {"CommandLine": "echo KnownNeedle", "Path": None}},
            {"name": "ask_question", "args": {"questions": [{"question": "Where?"}], "CommandLine": None}},
            {"name": "read_file", "args": {"Path": str(path), "questions": "RawMarker"}},
        ]
        rows = [step(0, "USER_INPUT", "Choose"), step(1, "PLANNER_RESPONSE", tool_calls=calls),
                step(2, "GENERIC", "ok", status="DONE"), step(3, "GENERIC", "Staging", status="DONE"),
                step(4, "GENERIC", "1: hello", status="DONE"), step(5, "CHECKPOINT", "Summary")]
        cold, saved = _tool_replays(full, rows)
        for view, key in ((cold, "ranges"), (saved, "read_ranges")):
            assert [d["answer"] for d in view["decisions"]] == ["Staging"]
            assert "KnownNeedle" in view["tool_arcs"][0]["sig"]
            assert view["files"][0][key] == [[1, 1]]
        for token in ("RawMarker", "KnownNeedle"):
            hits = json.loads(ar.cli_search_archive(full, token, fmt="json"))["hits"]
            assert [h["step"] for h in hits] == [1]
            assert token in ar.cli_expand_range(full, "1", verbose=True)
        assert "KnownNeedle" in ar.cli_expand_range(full, "1")


def test_unmatched_results_keep_output_but_never_borrow_call_signatures() -> None:
    with tempfile.TemporaryDirectory() as td:
        _, full, _ = transcript_pair(Path(td))
        cmd = {"name": "run_command", "args": {"CommandLine": "python -V"}}
        ask = {"name": "ask_question", "args": {"questions": [{"question": "Target?"}]}}
        rows = [step(0, "USER_INPUT", "Inspect"),
                step(1, "PLANNER_RESPONSE", tool_calls=[cmd]),
                step(2, "PLANNER_RESPONSE", tool_calls=[ask]),
                step(3, "GENERIC", "Python 3.15", status="DONE"),
                step(4, "GENERIC", "Staging", status="DONE"),
                step(5, "PLANNER_RESPONSE", tool_calls=[dict(cmd, id="current")]),
                step(6, "GENERIC", "Command exited with code 7.\nOld error", tool_call_id="foreign", status="DONE"),
                step(7, "GENERIC", "Success", tool_call_id="current", status="DONE"),
                step(8, "CHECKPOINT", "Summary")]
        for view in _tool_replays(full, rows):
            arcs = view["tool_arcs"]
            assert not view["decisions"]
            assert [a["res_step"] for a in arcs] == [3, 4, 6, 7]
            assert all(a["call_step"] == -1 and not a["sig"] for a in arcs[:3])
            assert arcs[2]["status"] == "ERROR" and "Old error" in arcs[2]["output"]
            assert arcs[3]["call_step"] == 5 and "python -V" in arcs[3]["sig"]


def test_subagent_creation_uses_successful_matched_call_not_fifo() -> None:
    with tempfile.TemporaryDirectory() as td:
        _, full, _ = transcript_pair(Path(td))
        build = "aaaaaaaa-1111-2222-3333-444444444444"
        deploy = "bbbbbbbb-1111-2222-3333-444444444444"
        extra = "cccccccc-1111-2222-3333-444444444444"
        calls = [{"name": "invoke_subagent", "id": role, "args": {"Role": role, "Prompt": role + " now"}}
                 for role in ("build", "deploy", "failed")]

        def result(index: int, ident: str, cid: str, status: str = "DONE") -> dict:
            return step(index, "GENERIC", json.dumps({"conversationId": cid}), tool_call_id=ident, status=status)

        rows = [step(0, "USER_INPUT", "Dispatch"), step(1, "PLANNER_RESPONSE", tool_calls=calls),
                result(2, "foreign", extra), result(3, "deploy", deploy), result(4, "failed", extra, "ERROR"),
                result(5, "build", build),
                step(6, "SYSTEM_MESSAGE", f"[Message] timestamp=2026-12-03T01:05:00Z sender={deploy} content=Ready"),
                step(7, "CHECKPOINT", "Summary")]
        for view in _tool_replays(full, rows):
            agents = {agent["cid"]: agent for agent in view["subagents"]}
            assert {k: a["role"] for k, a in agents.items()} == {build: "build", deploy: "deploy"}
            assert agents[build]["prompt_head"] == "build now" and agents[build]["is_running"]
            assert agents[deploy]["reply_excerpt"] == "Ready" and not agents[deploy]["is_running"]


def test_zero_tool_id_never_collapses_into_anonymous_slot() -> None:
    with tempfile.TemporaryDirectory() as td:
        _, full, _ = transcript_pair(Path(td))
        cmd = {"id": 0, "name": "run_command", "args": {"CommandLine": "python -V"}}
        ask = {"name": "ask_question", "args": {"questions": [{"question": "Target?"}]}}
        rows = [step(0, "USER_INPUT", "Choose"), step(1, "PLANNER_RESPONSE", tool_calls=[cmd, ask]),
                step(2, "GENERIC", "Staging", status="DONE"),
                step(3, "GENERIC", "Python 3.15", status="DONE", tool_call_id=0),
                step(4, "PLANNER_RESPONSE", tool_calls=[dict(ask, toolCallId=0)]),
                step(5, "GENERIC", "Verified", status="DONE", toolCallId="0"),
                step(6, "CHECKPOINT", "Summary")]
        for view in _tool_replays(full, rows):
            assert [d["answer"] for d in view["decisions"]] == ["Verified"]
            assert "python -V" in next(a["sig"] for a in view["tool_arcs"] if a["res_step"] == 3)


def test_extreme_read_numbers_do_not_abort_later_recovery() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        _, full, _ = transcript_pair(Path(td))
        path = Path(td) / "source.txt"
        path.write_text("One\nTwo\n", encoding="utf-8")
        read = {"name": "read_file", "args": {"Path": str(path)}}
        big = "9" * 4500
        rows = [step(0, "USER_INPUT", "Check"),
                step(1, "PLANNER_RESPONSE", tool_calls=[read, read, read]),
                step(2, "GENERIC", f"1: One\n{big}: Two", status="DONE"),
                step(3, "GENERIC", f"{big}: One", status="DONE"),
                step(4, "GENERIC", f"Showing lines 1-{big} of {big}", status="DONE"),
                step(5, "USER_INPUT", "Continue"), step(6, "CHECKPOINT", "Summary")]
        cold, saved = _tool_replays(full, rows)
        for view, key in ((cold, "ranges"), (saved, "read_ranges")):
            assert not view["files"][0][key]
            assert view["user_requests"][-1]["text"] == "Continue"


def test_fork_inherited_revision_controls_cli_and_incremental_replay() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        compact, full, payload = transcript_pair(Path(td))
        parent = full.parents[3] / "aaaaaaaa-1111-2222-3333-444444444444" / ".system_generated/logs" / full.name
        parent.parent.mkdir(parents=True)
        source = [step(0, "USER_INPUT", "OldRule"), step(1, "PLANNER_RESPONSE", "Boundary")]
        child = [step(2, "USER_INPUT", "Child"), step(3, "CHECKPOINT", "Summary")]
        write_jsonl(parent, source)
        for log in compact, full:
            write_jsonl(log, child)
        assert "OldRule" in hook_text(run_hook_subproc(payload))
        cap = full.with_name("recall_capture_cp3.json")
        digest = hashlib.sha256(cap.read_bytes()).hexdigest()
        args = ["--transcript", str(full), "--select", "/user_requests"]
        pin = [*args, "--capture-sha256", digest]

        # Later parent activity is outside the inherited segment.
        source.append(step(2, "USER_INPUT", "ParentOnly"))
        write_jsonl(parent, source)
        assert run_hook_subproc(payload) == {}
        result = run_cli_subproc(pin)
        assert result.returncode == 0 and "OldRule" in result.stdout and "ParentOnly" not in result.stdout

        # Even identical size and mtime cannot authorize skipping revalidation on compaction.
        stamp = parent.stat()
        source[0]["content"] = "NewRule"
        write_jsonl(parent, source)
        os.utime(parent, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert run_cli_subproc(pin).returncode != 0
        result = run_cli_subproc(args)
        assert result.returncode == 0 and "NewRule" in result.stdout and "OldRule" not in result.stdout
        child.extend([step(4, "USER_INPUT", "Continue"), step(5, "CHECKPOINT", "Summary")])
        for log in compact, full:
            write_jsonl(log, child)
        card = hook_text(run_hook_subproc(payload))
        assert "NewRule" in card and "OldRule" not in card and "ParentOnly" not in card
        cap = full.with_name("recall_capture_cp5.json")
        incremental = json.loads(cap.read_bytes())["user_requests"]
        ar.build_rehydration(full)
        assert incremental == json.loads(cap.read_bytes())["user_requests"]


def test_fork_refresh_at_same_checkpoint_and_legacy_replay() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        compact, full, payload = transcript_pair(Path(td))
        parent = full.parents[3] / "aaaaaaaa-1111-2222-3333-444444444444" / ".system_generated/logs" / full.name
        parent.parent.mkdir(parents=True)
        source = [step(0, "USER_INPUT", "Old"), step(1, "PLANNER_RESPONSE", "Boundary")]
        rows = [step(2, "USER_INPUT", "Child"), step(3, "CHECKPOINT", "Summary")]
        write_jsonl(parent, source)
        for log in compact, full:
            write_jsonl(log, rows)
        assert "Old" in hook_text(run_hook_subproc(payload))
        source[0]["content"] = "RepairedRule"
        write_jsonl(parent, source)
        assert "RepairedRule" in hook_text(run_hook_subproc(payload))
        assert run_hook_subproc(payload) == {}

        # Legacy forks are readable but cannot prove the inherited content is current.
        cap = full.with_name("recall_capture_cp3.json")
        doc = json.loads(cap.read_bytes())
        doc["meta"].pop("fork_sha256")
        cap.write_bytes(json.dumps(doc).encode())
        state_path = full.with_name("recall_state.json")
        state = json.loads(state_path.read_bytes())
        cache = state["sealed_cache"]
        cache.pop("fork_sha256")
        cache.pop("fork_stamps")
        cache["capture_sha256"] = hashlib.sha256(cap.read_bytes()).hexdigest()
        state_path.write_bytes(json.dumps(state).encode())
        assert ar._find_or_synthesize_capture(full, cache["capture_sha256"])[2] == cap
        source[0]["content"] = "LatestRule"
        write_jsonl(parent, source)
        rows.extend([step(4, "USER_INPUT", "Continue"), step(5, "CHECKPOINT", "Summary")])
        for log in compact, full:
            write_jsonl(log, rows)
        card = hook_text(run_hook_subproc(payload))
        assert "LatestRule" in card and "RepairedRule" not in card


def test_pending_full_history_conflict_waits_for_matching_steps() -> None:
    for changed in ("user", "checkpoint", "plan", "marker"):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            rows = [step(0, "USER_INPUT", "Alpha"), step(2, "PLANNER_RESPONSE", "Plan A"),
                    step(3, "CHECKPOINT", "Summary")]
            write_jsonl(compact, rows)
            write_jsonl(full, rows[:1])
            assert run_hook_subproc(payload) == {}
            tail = [step(14, "PLANNER_RESPONSE", "later")]
            write_jsonl(compact, rows + tail)
            other = [dict(r) for r in rows]
            other[{"user": 0, "plan": 1, "checkpoint": 2, "marker": 0}[changed]]["content"] = "Beta"
            if changed == "marker":
                other.append(step(4, "SYSTEM_MESSAGE", "[AGY-RECALL v4 | checkpoint=3]\nAlready delivered"))
            write_jsonl(full, other + tail)
            assert run_hook_subproc(payload) == {}
            assert not full.with_name("recall_capture_cp3.json").exists()
            # The full log may have steps omitted from the compact log.
            write_jsonl(full, [rows[0], step(1, "GENERIC", "Details"), *rows[1:], *tail])
            assert "Alpha" in hook_text(run_hook_subproc(payload))
            assert run_hook_subproc(payload) == {}


def test_pending_damaged_line_preserves_only_the_same_grant() -> None:
    for replace in (False, True):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            rows = [step(0, "USER_INPUT", "RestoreMe"), step(2, "CHECKPOINT", "Summary")]
            write_jsonl(compact, rows)
            first, last = compact.read_bytes().splitlines(keepends=True)
            compact.write_bytes(first + b'{"step_index":1,\n' + last)
            write_jsonl(full, rows[:1])
            assert not run_hook_subproc(payload)
            rows.append(step(12, "PLANNER_RESPONSE", "expired"))
            write_jsonl(full, rows)
            damage = b'{"changed":\n' if replace else b'{"step_index":1,\n'
            compact.write_bytes(first + damage + last + json.dumps(rows[-1]).encode() + b"\n")
            reply = run_hook_subproc(payload)
            if replace:
                assert not reply
            else:
                assert "RestoreMe" in hook_text(reply)
            assert not run_hook_subproc(payload)


def test_failed_commit_binds_checkpoint_body_even_after_reformat() -> None:
    for rewrite in (False, True):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            rows = [step(0, "USER_INPUT", "Alpha"), step(1, "CHECKPOINT", "Original")]
            for log in compact, full:
                write_jsonl(log, rows)
            blocked = full.with_name("recall_state.json.tmp")
            blocked.mkdir()
            assert not run_hook_subproc(payload)
            blocked.rmdir()
            rows[1]["content"] = "# Parent Agent Messages"
            rows.append(step(11, "PLANNER_RESPONSE", "expired"))
            for log in compact, full:
                log.write_bytes(b"".join(json.dumps(r, sort_keys=rewrite).encode() + b"\n" for r in rows))
            assert run_hook_subproc(payload) == {}
            assert not full.with_name("recall_state.retry").exists()


def test_legacy_nested_tool_reordering_is_verified_not_guessed() -> None:
    for changed, args_first in ((False, False), (False, True), (True, False)):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            args = {"CommandLine": "echo A", "Cwd": str(td), "A": "kept"}
            call = {"args": args, "name": "run_command"} if args_first else {"name": "run_command", "args": args}
            rows = [step(0, "USER_INPUT", "检查"),
                    step(1, "PLANNER_RESPONSE", "Plan", tool_calls=[call]),
                    step(2, "GENERIC", "ok", status="DONE"), step(3, "CHECKPOINT", "Summary")]
            for log in compact, full:
                write_jsonl(log, rows)
            assert run_hook_subproc(payload)
            _seed_pre_digest_snapshot(full, 3)
            if changed:
                args["CommandLine"] = "echo B"
            for log in compact, full:
                log.write_bytes(b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in rows))
            blocked = full.with_name("recall_state.json.tmp")
            blocked.mkdir()
            assert not run_hook_subproc(payload)
            blocked.rmdir()
            reply = run_hook_subproc(payload, {"AGY_RECALL_PROFILE": "balanced"})
            assert bool(reply) == changed
            if changed:
                assert "echo B" in hook_text(reply)
            assert not run_hook_subproc(payload)


def test_checkpoint_alignment_scans_sparse_logs_once_and_stops_at_boundary() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, _ = transcript_pair(Path(td))
        rows = [step(i, "PLANNER_RESPONSE", f"Plan {i}") for i in range(1024)]
        cp = step(len(rows), "CHECKPOINT", "Summary")
        visible = rows[::4] + [cp]
        write_jsonl(compact, visible)
        write_jsonl(full, [*rows, cp, step(1025, "USER_INPUT", "Not inherited")])
        parsed = 0
        decode = json.loads

        def counted(raw, *args, **kwargs):
            nonlocal parsed
            parsed += 1
            assert "Not inherited" not in str(raw)
            return decode(raw, *args, **kwargs)

        with patch.object(ar.json, "loads", side_effect=counted):
            assert ar._checkpoint_agrees(compact, full, 1024)
        assert parsed <= len(visible) + len(rows) + 1


def _role_turn(compact: Path, full: Path, payload: dict, rows: list[dict], idle: bool = False) -> dict:
    if idle:
        rows.append(step(len(rows), "SYSTEM_MESSAGE",
                         "[Notice] The conversation has been idle for 15m with background tasks or subagents still running.",
                         source="SYSTEM"))
        payload = {**payload, "invocationNum": 0, "initialNumSteps": len(rows), "lastUserInput": ""}
    for log in compact, full:
        write_jsonl(log, rows)
    return run_hook_subproc(payload)


def test_worker_guard_before_capture_and_after_state_upgrade() -> None:
    for legacy in (False, True):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            rows = [step(0, "USER_INPUT", "Monitor"), step(1, "CHECKPOINT", "# Parent Agent Messages")]
            if legacy:
                assert _role_turn(compact, full, payload, rows)
                state_path = full.with_name("recall_state.json")
                cap = full.with_name("recall_capture_cp1.json")
                state, doc = json.loads(state_path.read_bytes()), json.loads(cap.read_bytes())
                cache = state["sealed_cache"]
                cache.pop("is_subagent")
                cache.pop("checkpoint_sha256")
                doc["meta"].pop("checkpoint_sha256")
                doc["meta"].pop("parent_ids")
                doc["meta"]["result_matching_revision"] = 2
                cap.write_bytes(json.dumps(doc).encode())
                cache["capture_sha256"] = hashlib.sha256(cap.read_bytes()).hexdigest()
                state_path.write_bytes(json.dumps(state).encode())
            rows.append(step(2, "PLANNER_RESPONSE", "Waiting", input_tokens=450_001))
            if legacy:
                assert not _role_turn(compact, full, payload, rows)
            reply = _role_turn(compact, full, payload, rows, idle=True)
            assert "terminationBehavior" not in reply
            if not legacy:
                assert "Parent Agent Assignment" in hook_text(reply)
            assert not _role_turn(compact, full, payload, rows)


def test_worker_and_parent_survive_missing_role_fields_on_next_checkpoint() -> None:
    for explicit in ({}, {"isSubagent": True}, {"isSubagent": False}):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            parent = "aaaaaaaa-1111-2222-3333-444444444444"
            peer = "bbbbbbbb-1111-2222-3333-444444444444"
            header = "[Message] timestamp=2026-12-03T01:05:00Z sender="
            rows = [step(0, "USER_INPUT", "Monitor"),
                    step(1, "SYSTEM_MESSAGE", f"{header}{peer} content=Peer report"),
                    step(2, "SYSTEM_MESSAGE", f"{header}{parent} content=Real task"),
                    step(3, "CHECKPOINT", "# Parent Agent Messages")]
            assert _role_turn(compact, full, {**payload, "parentConversationId": parent}, rows)
            if not explicit:
                # A rewrite may force a cold tool replay but must not lose verified identity.
                for log in compact, full:
                    log.write_bytes(b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in rows))
                assert not run_hook_subproc(payload)
                migrated = json.loads(full.with_name("recall_capture_cp3.json").read_bytes())
                assert [u["text"] for u in migrated["user_requests"]] == ["Monitor", "[Parent Agent Brief] Real task"]
            rows.extend([step(4, "PLANNER_RESPONSE", "Working"), step(5, "CHECKPOINT", "Summary")])
            assert _role_turn(compact, full, {**payload, **explicit}, rows)
            doc = json.loads(full.with_name("recall_capture_cp5.json").read_bytes())
            worker = explicit.get("isSubagent", True)
            assert doc["meta"]["is_subagent"] is worker
            expected = ["Monitor"] + (["[Parent Agent Brief] Real task"] if worker else [])
            assert [u["text"] for u in doc["user_requests"]] == expected
            rows.append(step(6, "PLANNER_RESPONSE", "Waiting", input_tokens=450_001))
            assert bool(_role_turn(compact, full, payload, rows)) != worker
            idle = _role_turn(compact, full, payload, rows, idle=True)
            assert ("terminationBehavior" in idle) != worker


def test_quoted_parent_heading_and_rewound_worker_do_not_disable_primary_actions() -> None:
    for rewind in (False, True):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            content = "# Parent Agent Messages" if rewind else '# User Requests\n1. Recognize "# Parent Agent Messages"'
            rows = [step(0, "USER_INPUT", "Edit parser"), step(1, "CHECKPOINT", content)]
            first = _role_turn(compact, full, payload, rows)
            assert ("Parent Agent Assignment" in hook_text(first)) == rewind
            if rewind:
                rows = [step(0, "USER_INPUT", "Main session")]
                assert not _role_turn(compact, full, payload, rows)
            rows.append(step(len(rows), "PLANNER_RESPONSE", "Waiting", input_tokens=450_001))
            assert ar.NUDGE_PREFIX in hook_text(_role_turn(compact, full, payload, rows))
            assert _role_turn(compact, full, payload, rows, idle=True) == {"terminationBehavior": "terminate"}


def test_late_spawn_receipt_preserves_report_and_case_insensitive_identity() -> None:
    cid = "abcdefab-1111-2222-3333-444444444444"
    for late in (True, False):
        with tempfile.TemporaryDirectory() as td:
            _, full, _ = transcript_pair(Path(td))
            spawn = {"id": "sp", "name": "invoke_subagent", "args": {"Role": "Builder", "Prompt": "Build"}}
            report = step(2 if late else 3, "SYSTEM_MESSAGE",
                          f"[Message] timestamp=2026-12-03T01:05:00Z sender={cid.upper()} content=Build verified")
            receipt = step(3 if late else 2, "GENERIC", json.dumps({"conversationId": cid}),
                           status="DONE", tool_call_id="sp")
            rows = [step(0, "USER_INPUT", "Start"), step(1, "PLANNER_RESPONSE", tool_calls=[spawn]),
                    *([report, receipt] if late else [receipt, report]), step(4, "CHECKPOINT", "Summary")]
            for view in _tool_replays(full, rows):
                agent, = view["subagents"]
                assert agent["cid"].lower() == cid and agent["role"] == "Builder"
                assert agent["prompt_head"] == "Build" and agent["spawn_step"] == 1
                assert agent["reply_excerpt"] == "Build verified" and not agent["is_running"]
                assert agent["last_step"] == report["step_index"]
            card, _ = ar.build_rehydration(full, write_capture=False)
            assert "Build verified" in card


def test_swarm_receipts_and_followup_messages_match_both_views() -> None:
    with tempfile.TemporaryDirectory() as td:
        _, full, _ = transcript_pair(Path(td))
        cid = "abcdefab-1111-2222-3333-444444444444"
        calls = [{"id": name, "name": "swarm", "args": {"action": "add", "name": name}}
                 for name in ("failed", "active", "waiting")]
        calls.append({"name": "send_message", "id": "follow", "args": {"Recipient": cid.upper()}})
        rows = [step(0, "USER_INPUT", "Start"),
                step(1, "SYSTEM_MESSAGE", f"[Message] timestamp=2026-12-03T01:05:00Z sender={cid} content=Ready"),
                step(2, "PLANNER_RESPONSE", tool_calls=calls),
                step(3, "GENERIC", "Ok", status="DONE", tool_call_id="follow"),
                step(4, "GENERIC", "Denied", status="ERROR", tool_call_id="failed"),
                step(5, "GENERIC", "Added", status="DONE", tool_call_id="active"),
                step(6, "CHECKPOINT", "Summary")]
        for view in _tool_replays(full, rows):
            agents = {a["cid"]: a for a in view["subagents"]}
            assert agents[cid]["is_running"] and agents[cid]["status"].startswith("Messaged")
            assert agents["swarm:active"]["is_running"]
            for name in ("swarm:failed", "swarm:waiting"):
                assert not agents[name]["is_running"] and not agents[name]["status"].startswith("Added")


def test_ambiguous_read_only_results_neither_inject_nor_confirm_coverage() -> None:
    for ident in (None, "reused"):
        with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
            _, full, _ = transcript_pair(Path(td))
            path = Path(td) / "source.txt"
            content = "Command exited with code 7.\nOnly text"
            path.write_text(content, encoding="utf-8")
            read = {"id": ident, "name": "read_file", "args": {"Path": str(path)}}
            rows = [step(0, "USER_INPUT", "Review"), step(1, "PLANNER_RESPONSE", tool_calls=[read]),
                    step(2, "PLANNER_RESPONSE", tool_calls=[read]),
                    step(3, "GENERIC", content, status="DONE", tool_call_id=ident),
                    step(4, "GENERIC", content, status="DONE", tool_call_id=ident),
                    step(5, "CHECKPOINT", "Summary")]
            for view in _tool_replays(full, rows):
                assert not view["tool_arcs"] and not view["files"][0]["ranges"]
            assert not json.loads(ar.cli_search_archive(full, "Only text", fmt="json", errors_only=True))["hits"]
            assert "Only text" in ar.cli_expand_range(full, "3")


def test_inflight_summary_tracks_remaining_slots_not_completed_calls() -> None:
    with tempfile.TemporaryDirectory() as td:
        _, full, _ = transcript_pair(Path(td))
        calls = [{"id": name, "name": "run_command", "args": {"CommandLine": f"echo {name}"}}
                 for name in ("closed", "waiting")]
        rows = [step(0, "USER_INPUT", "Test"), step(1, "PLANNER_RESPONSE", tool_calls=calls),
                step(2, "GENERIC", "ok", status="DONE", tool_call_id="closed")]
        for pending in True, False:
            write_jsonl(full, rows + [step(len(rows), "CHECKPOINT", "Summary")])
            card, _ = ar.build_rehydration(full, write_capture=False)
            progress = [line for line in card.splitlines() if "In-Progress Tools" in line]
            assert bool(progress) == pending
            if pending:
                assert "waiting" in progress[0] and "closed" not in progress[0]
            rows.append(step(3, "GENERIC", "failed", status="ERROR", tool_call_id="waiting"))


def test_quoted_read_path_and_invalid_explicit_bounds() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        _, full, _ = transcript_pair(Path(td))
        path = Path(td) / "file with spaces.txt"
        path.write_text("One\nTwo\nThree\n", encoding="utf-8")
        calls = [{"name": "read_file", "args": {"Path": f'"{path}"', **bounds}}
                 for bounds in ({"StartLine": "9" * 4500}, {"EndLine": "bad"}, {"StartLine": "3"})]
        rows = [step(0, "USER_INPUT", "Review"), step(1, "PLANNER_RESPONSE", tool_calls=calls),
                step(2, "GENERIC", "1: One", status="DONE"), step(3, "GENERIC", "2: Two", status="DONE"),
                step(4, "GENERIC", "3: Three", status="DONE"), step(5, "CHECKPOINT", "Summary")]
        for view in _tool_replays(full, rows):
            file, = view["files"]
            assert Path(file["path"]) == path and file["ranges"] == [[3, 3]]


def _fork_fixture(root: Path):
    compact, full, payload = transcript_pair(root)
    parent = full.parents[3] / "aaaaaaaa-1111-2222-3333-444444444444" / ".system_generated/logs" / full.name
    parent.parent.mkdir(parents=True)
    for log in compact, full:
        write_jsonl(log, [step(2, "USER_INPUT", "Child"), step(3, "CHECKPOINT", "Summary")])
    return compact, full, payload, parent, full.with_name("recall_capture_cp3.json")


def test_fork_tail_append_preserves_long_boundary_and_pinned_capture() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload, parent, cap = _fork_fixture(Path(td))
        boundary = {"content": "X" * 512, "meta": {"step_index": 5},
                    **step(1, "PLANNER_RESPONSE", "X" * 512)}
        source = [step(0, "USER_INPUT", "Alpha"), boundary]
        write_jsonl(parent, source)
        assert "Alpha" in hook_text(run_hook_subproc(payload))
        original = cap.read_bytes()
        write_jsonl(parent, [*source, step(2, "USER_INPUT", "AfterFork" * 11000)])
        pin = ["--transcript", str(full), "--select", "/user_requests",
               "--capture-sha256", hashlib.sha256(original).hexdigest()]
        result = run_cli_subproc(pin)
        assert result.returncode == 0 and "Alpha" in result.stdout and "AfterFork" not in result.stdout
        assert run_hook_subproc(payload) == {} and cap.read_bytes() == original


def test_fork_missing_or_late_parent_does_not_erase_or_freeze_a_checkpoint() -> None:
    for initially_missing in (False, True):
        with tempfile.TemporaryDirectory() as td:
            _, full, payload, parent, cap = _fork_fixture(Path(td))
            source = [step(0, "USER_INPUT", "Alpha"), step(1, "PLANNER_RESPONSE", "Boundary")]
            if not initially_missing:
                write_jsonl(parent, source)
            first = hook_text(run_hook_subproc(payload))
            assert ("Alpha" in first) != initially_missing
            original = cap.read_bytes()
            if not initially_missing:
                write_jsonl(parent, source[:1])
                assert not run_hook_subproc(payload)
                assert cap.read_bytes() == original
            source[0]["content"] = "Bravo"
            write_jsonl(parent, source)
            pin = ["--transcript", str(full), "--select", "/user_requests",
                   "--capture-sha256", hashlib.sha256(original).hexdigest()]
            assert run_cli_subproc(pin).returncode != 0
            assert "Bravo" in hook_text(run_hook_subproc(payload))
            assert b"Bravo" in cap.read_bytes() and not run_hook_subproc(payload)


def test_fork_full_log_supersedes_compact_and_equal_stamp_changes_refresh() -> None:
    for fallback in (False, True):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload, parent, cap = _fork_fixture(Path(td))
            source = [step(0, "USER_INPUT", "Alpha"), step(1, "PLANNER_RESPONSE", "Boundary")]
            saved = parent.with_name(compact.name) if fallback else parent
            write_jsonl(saved, source)
            assert "Alpha" in hook_text(run_hook_subproc(payload))
            stamp = saved.stat()
            source[0]["content"] = "Bravo"
            write_jsonl(parent, source)
            os.utime(parent, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            assert "Bravo" in hook_text(run_hook_subproc(payload))
            assert not run_hook_subproc(payload)
            for log in compact, full:
                with log.open("a", encoding="utf-8") as out:
                    out.write(json.dumps(step(4, "CHECKPOINT", "Next")) + "\n")
            current = hook_text(run_hook_subproc(payload))
            assert "Bravo" in current and "Alpha" not in current
            updated = cap.with_name("recall_capture_cp4.json")
            pin = run_cli_subproc(["--transcript", str(full), "--select", "/user_requests",
                                   "--capture-sha256", hashlib.sha256(updated.read_bytes()).hexdigest()])
            assert pin.returncode == 0 and "Bravo" in pin.stdout


def test_fork_steady_turns_do_not_rescan_parent_boundaries_or_append_tail() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload, parent, _ = _fork_fixture(Path(td))
        source = [step(0, "USER_INPUT", "Alpha"), step(1, "PLANNER_RESPONSE", "Boundary")]
        write_jsonl(parent, source)
        assert run_hook_subproc(payload)
        state = full.with_name("recall_state.json")
        # Warm invocations verify inherited bytes without rediscovering ancestors or parsing tail JSON.
        with patch.object(ar, "find_step_epoch_in_transcript", wraps=ar.find_step_epoch_in_transcript) as lookups, \
             patch.object(ar, "load_history_fork_hints", wraps=ar.load_history_fork_hints) as hints, \
             patch("builtins.print") as output:
            for size in (0, 100000, 200000):
                if size:
                    write_jsonl(parent, [*source, step(2, "PLANNER_RESPONSE", "X" * size)])
                ar._run_locked_hook(payload, compact, full, state)
                output.assert_called_once_with("{}")
                output.reset_mock()
            assert not lookups.called and not hints.called


def test_checkpoint_equivalent_tool_fields_and_conflicting_reply_ids() -> None:
    for ident in ("0", "wrong"):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            ask = {"id": 0, "name": "ask_question", "args": {"questions": [{"question": "Target?"}]}}
            rows = [step(0, "USER_INPUT", "Select", tool_calls=[]),
                    step(1, "PLANNER_RESPONSE", tool_calls=[ask]),
                    step(2, "GENERIC", "Staging", status="DONE", tool_call_id=0),
                    step(3, "CHECKPOINT", "Summary")]
            write_jsonl(compact, rows)
            rows[0].pop("tool_calls")
            ask["id"] = "0"
            rows[2].pop("tool_call_id")
            rows[2]["toolCallId"] = ident
            write_jsonl(full, rows)
            reply = run_hook_subproc(payload)
            if ident == "0":
                assert "Staging" in hook_text(reply)
            else:
                assert not reply and not full.with_name("recall_capture_cp3.json").exists()
            assert not run_hook_subproc(payload)


def test_pending_proof_includes_full_only_prefix_and_fork() -> None:
    for variant in ("extra", "fork", "append"):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            parent = full.parents[3] / "aaaaaaaa-1111-2222-3333-444444444444" / ".system_generated/logs" / full.name
            parent.parent.mkdir(parents=True)
            prior = [step(0, "USER_INPUT", "OldRule"), step(1, "PLANNER_RESPONSE", "Before fork")]
            write_jsonl(parent, prior)
            cp = step(3, "CHECKPOINT", "Summary")
            request = step(2, "USER_INPUT", "Original")
            write_jsonl(compact, [cp])
            write_jsonl(full, [request])
            assert not run_hook_subproc(payload)
            if variant == "extra":
                request["content"] = "Replacement"
            elif variant == "fork":
                prior[0]["content"] = "NewRule"
            write_jsonl(parent, [*prior, step(2, "USER_INPUT", "Parent later")])
            tail = step(15, "PLANNER_RESPONSE", "Late")
            write_jsonl(compact, [cp, tail])
            write_jsonl(full, [request, cp, tail])
            reply = run_hook_subproc(payload)
            if variant == "append":
                assert "OldRule" in hook_text(reply) and "Original" in hook_text(reply)
            else:
                assert not reply and not full.with_name("recall_capture_cp3.json").exists()
            assert not run_hook_subproc(payload)


def test_large_json_integer_does_not_hide_later_steps() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        rows = [step(0, "USER_INPUT", "Start"),
                step(1, "PLANNER_RESPONSE", tool_calls=[{"name": "read_file", "args": {"StartLine": "HUGE"}}]),
                step(2, "USER_INPUT", "IndependentNeedle"), step(3, "CHECKPOINT", "Summary")]
        write_jsonl(compact, rows)
        data = compact.read_bytes().replace(b'"HUGE"', b"9" * 4500)
        for log in compact, full:
            log.write_bytes(data)
        for flags in (["--step", "2"], ["--expand", "2"], ["--search", "IndependentNeedle", "--type", "USER"]):
            reply = run_cli_subproc(["--transcript", str(full), *flags])
            assert reply.returncode == 0 and "IndependentNeedle" in reply.stdout
        assert "IndependentNeedle" in hook_text(run_hook_subproc(payload))


def test_full_only_damage_does_not_mask_conflicting_steps() -> None:
    for conflict in (False, True):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            rows = [step(0, "USER_INPUT", "Start"), step(1, "PLANNER_RESPONSE", "Plan"),
                    step(2, "USER_INPUT", "Continue"), step(3, "CHECKPOINT", "Summary")]
            write_jsonl(compact, rows)
            lines = compact.read_bytes().splitlines(keepends=True)
            lines[1] = b'{"step_index":1,\n'
            if conflict:
                lines[2] = lines[2].replace(b"Continue", b"Different")
            full.write_bytes(b"".join(lines))
            reply = run_hook_subproc(payload)
            if conflict:
                assert not reply and not full.with_name("recall_capture_cp3.json").exists()
            else:
                assert "Continue" in hook_text(reply)
                assert not run_hook_subproc(payload)
                write_jsonl(full, rows)
                assert "Plan" in hook_text(run_hook_subproc(payload))
                assert not run_hook_subproc(payload)


def test_legacy_mixed_batch_layout_verifies_every_tool() -> None:
    for change in (False, True):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            calls = [{"name": "read_file", "args": {"Path": str(Path(td) / "test"), "StartLine": 1, "EndLine": 2}, "id": "c1"},
                     {"name": "run_command", "id": "c2", "args": {"CommandLine": "echo A"}}]
            rows = [step(0, "USER_INPUT", "Check"), step(1, "PLANNER_RESPONSE", tool_calls=calls),
                    step(2, "GENERIC", "done", status="DONE", tool_call_id="c1"), step(3, "CHECKPOINT", "Summary")]
            for log in compact, full:
                write_jsonl(log, rows)
            assert run_hook_subproc(payload)
            _seed_pre_digest_snapshot(full, 3)
            if change:
                calls[1]["args"]["CommandLine"] = "echo B"
            for log in compact, full:
                log.write_bytes(b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in rows))
            assert bool(run_hook_subproc(payload)) == change
            assert not run_hook_subproc(payload)


def test_worker_compact_checkpoint_loss_requires_full_withdrawal() -> None:
    for damaged in (False, True):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            rows = [step(0, "USER_INPUT", "Monitor"), step(1, "CHECKPOINT", "# Parent Agent Messages")]
            assert _role_turn(compact, full, payload, rows)
            for item in (step(2, "PLANNER_RESPONSE", "Waiting", input_tokens=450_001),
                         step(3, "SYSTEM_MESSAGE",
                              "[Notice] The conversation has been idle for 15m with background tasks or subagents still running.",
                              source="SYSTEM")):
                rows.append(item)
                write_jsonl(full, rows)
                lines = full.read_bytes().splitlines(keepends=True)
                lines[1] = b'{"step_index":1,\n' if damaged else b""
                compact.write_bytes(b"".join(lines))
                if item["step_index"] == 3:
                    payload.update(invocationNum=0, initialNumSteps=4, lastUserInput="")
                assert not run_hook_subproc(payload)
            # A real rollback on both logs, in contrast, must release the old role.
            write_jsonl(full, [rows[0], *rows[2:]])
            write_jsonl(compact, [rows[0], *rows[2:]])
            assert run_hook_subproc(payload) == {"terminationBehavior": "terminate"}


def test_legacy_worker_neutral_checkpoint_survives_reserialization() -> None:
    for only_format in (True, False):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            rows = [step(0, "USER_INPUT", "Monitor"), step(1, "CHECKPOINT", "Summary")]
            assert _role_turn(compact, full, {**payload, "isSubagent": True}, rows)
            state_path = full.with_name("recall_state.json")
            cap = full.with_name("recall_capture_cp1.json")
            state, doc = json.loads(state_path.read_bytes()), json.loads(cap.read_bytes())
            cache = state["sealed_cache"]
            for k in ("worker_anchor", "is_subagent", "checkpoint_sha256"):
                cache.pop(k, None)
            doc["meta"].pop("checkpoint_sha256")
            doc["meta"].pop("parent_ids")
            doc["meta"]["result_matching_revision"] = 2
            cap.write_bytes(json.dumps(doc).encode())
            cache["capture_sha256"] = hashlib.sha256(cap.read_bytes()).hexdigest()
            state_path.write_bytes(json.dumps(state).encode())
            if not only_format:
                rows[0]["content"] = "Different user history"
            for log in compact, full:
                log.write_bytes(b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in rows))
            assert bool(run_hook_subproc(payload)) != only_format
            assert json.loads(cap.read_bytes())["meta"]["is_subagent"] is only_format
            rows.append(step(2, "PLANNER_RESPONSE", "Waiting", input_tokens=450_001))
            assert not _role_turn(compact, full, payload, rows)
            assert ("terminationBehavior" in _role_turn(compact, full, payload, rows, idle=True)) != only_format


def test_worker_binding_survives_replaced_or_unreadable_later_card() -> None:
    for damage in ("summary", "snapshot"):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            parent = "aaaaaaaa-1111-2222-3333-444444444444"
            peer = "bbbbbbbb-1111-2222-3333-444444444444"
            header = "[Message] timestamp=2026-12-03T01:05:00Z sender="
            rows = [step(0, "USER_INPUT", "Monitor"),
                    step(1, "SYSTEM_MESSAGE", f"{header}{peer} content=Peer report"),
                    step(2, "SYSTEM_MESSAGE", f"{header}{parent} content=Real task"),
                    step(3, "CHECKPOINT", "# Parent Agent Messages")]
            assert _role_turn(compact, full, {**payload, "parentConversationId": parent}, rows)
            rows.extend([step(4, "PLANNER_RESPONSE", "Working"), step(5, "CHECKPOINT", "Summary")])
            assert _role_turn(compact, full, payload, rows)
            if damage == "summary":
                rows[5]["content"] = "Updated summary"
                assert not _role_turn(compact, full, payload, rows)
            else:
                full.with_name("recall_capture_cp5.json").write_bytes(b"{")
            rows.append(step(6, "PLANNER_RESPONSE", "Waiting", input_tokens=450_001))
            assert not _role_turn(compact, full, payload, rows)
            assert not _role_turn(compact, full, payload, rows, idle=True)
            rows.append(step(8, "CHECKPOINT", "Next"))
            assert _role_turn(compact, full, payload, rows)
            doc = json.loads(full.with_name("recall_capture_cp8.json").read_bytes())
            assert doc["meta"]["is_subagent"] and doc["meta"]["parent_ids"] == [parent]
            assert [u["text"] for u in doc["user_requests"]] == ["Monitor", "[Parent Agent Brief] Real task"]


def test_swarm_same_name_retries_follow_latest_call_across_receipt_orders() -> None:
    import random

    rng = random.Random(425)
    for same_batch in (False, True):
        with tempfile.TemporaryDirectory() as td:
            _, full, _ = transcript_pair(Path(td))
            rows = [step(0, "USER_INPUT", "Dispatch")]
            replies = []
            expected = {}
            for i in range(12):
                name = f"worker-{i}"
                batch = []
                for attempt in ("old", "new"):
                    ident = f"{name}-{attempt}"
                    call = {"id": ident, "name": "swarm", "args": {"action": "add", "name": name, "brief": ident}}
                    if same_batch:
                        batch.append(call)
                    else:
                        rows.append(step(len(rows), "PLANNER_RESPONSE", tool_calls=[call]))
                    success = (i % 2 == 0) == (attempt == "new")
                    replies.append((ident, "DONE" if success else "ERROR"))
                if batch:
                    rows.append(step(len(rows), "PLANNER_RESPONSE", tool_calls=batch))
                expected[f"swarm:{name}"] = (f"{name}-new", i % 2 == 0)
            rows.append(step(len(rows), "CHECKPOINT", "Pending retries"))
            rng.shuffle(replies)
            for ident, status in replies:
                rows.append(step(len(rows), "GENERIC", ident, status=status, tool_call_id=ident))
            rows.append(step(len(rows), "CHECKPOINT", "Complete"))
            for view in _tool_replays(full, rows):
                assert {a["cid"]: (a["prompt_head"], a["is_running"]) for a in view["subagents"]} == expected


def test_mixed_anonymous_batch_stops_treating_reads_as_command_output() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        _, full, _ = transcript_pair(Path(td))
        path = Path(td) / "manual.txt"
        body = "Command exited with code 7.\nLiteralRead"
        path.write_text(body, encoding="utf-8")
        cmd = {"name": "run_command", "args": {"CommandLine": "python -V"}}
        read = {"name": "read_file", "args": {"Path": str(path)}}
        rows = [step(0, "USER_INPUT", "Review"), step(1, "PLANNER_RESPONSE", tool_calls=[cmd, read]),
                step(2, "GENERIC", "Python", status="DONE"), step(3, "PLANNER_RESPONSE", tool_calls=[read]),
                step(4, "GENERIC", body, status="DONE"), step(5, "GENERIC", body, status="DONE"),
                step(6, "CHECKPOINT", "Summary")]
        for view in _tool_replays(full, rows):
            assert [a["res_step"] for a in view["tool_arcs"]] == [2]
            assert not view["files"][0]["ranges"]
        assert not json.loads(ar.cli_search_archive(full, "LiteralRead", fmt="json", errors_only=True))["hits"]
        assert "LiteralRead" in ar.cli_expand_range(full, "4-5")


def test_inflight_ambiguity_does_not_hide_new_independent_work() -> None:
    for duplicate in (True, False):
        with tempfile.TemporaryDirectory() as td:
            _, full, _ = transcript_pair(Path(td))
            def cmd(ident: str, text: str) -> dict:
                return {"id": ident, "name": "run_command", "args": {"CommandLine": text}}
            rows = [step(0, "USER_INPUT", "Start"), step(1, "PLANNER_RESPONSE",
                    tool_calls=[cmd("a", "old_one"), cmd("a" if duplicate else "b", "old_two")]),
                    step(2, "GENERIC", "unknown", status="DONE", tool_call_id="a" if duplicate else None),
                    step(3, "PLANNER_RESPONSE", tool_calls=[cmd("deploy", "new_work")]),
                    step(4, "CHECKPOINT", "Summary")]
            write_jsonl(full, rows)
            card, _ = ar.build_rehydration(full, write_capture=False)
            progress = [line for line in card.splitlines() if "In-Progress Tools" in line]
            assert len(progress) == 1 and "new_work" in progress[0] and "old_" not in progress[0]


def test_damaged_rows_interrupt_positional_but_not_named_results() -> None:
    for bad in (b'{"step_index":2,\n', b'{"step_index":2,"type":"GENERIC","value":' + b"9" * 4500 + b'}\n'):
        with tempfile.TemporaryDirectory() as td:
            _, full, _ = transcript_pair(Path(td))
            ask = {"name": "ask_question", "args": {"questions": [{"question": "Target?"}]}}
            rows = [step(0, "USER_INPUT", "Start"), step(1, "PLANNER_RESPONSE", tool_calls=[ask]),
                    step(3, "GENERIC", "Command exited with code 7.\nNot an answer", status="DONE"),
                    step(4, "PLANNER_RESPONSE", tool_calls=[dict(ask, id="named")]),
                    step(5, "GENERIC", "Confirmed", status="DONE", tool_call_id="named"),
                    step(6, "CHECKPOINT", "Summary")]
            write_jsonl(full, rows)
            lines = full.read_bytes().splitlines(keepends=True)
            lines.insert(2, bad)
            full.write_bytes(b"".join(lines))
            cold = ar._find_or_synthesize_capture(full)[0]
            assert ar.build_rehydration(full)
            saved = json.loads(full.with_name("recall_capture_cp6.json").read_bytes())
            for view in cold, saved:
                assert [d["answer"] for d in view["decisions"]] == ["Confirmed"]
                arc = next(a for a in view["tool_arcs"] if a["res_step"] == 3)
                assert arc["call_step"] == -1 and arc["status"] == "ERROR"
            assert json.loads(ar.cli_search_archive(full, "Not an answer", fmt="json", errors_only=True))["hits"]


def test_conflicting_call_and_result_aliases_never_confirm_decisions() -> None:
    for bad_call in (False, True):
        with tempfile.TemporaryDirectory() as td:
            _, full, _ = transcript_pair(Path(td))
            ask = {"name": "ask_question", "args": {"questions": [{"question": "Proceed?"}]}}
            first = dict(ask, id="question")
            reply = step(2, "GENERIC", "Untrusted", status="DONE", tool_call_id="question")
            (first if bad_call else reply)["toolCallId"] = "other"
            rows = [step(0, "USER_INPUT", "Start"), step(1, "PLANNER_RESPONSE", tool_calls=[first]),
                    reply, step(3, "PLANNER_RESPONSE", tool_calls=[dict(ask, id=0, toolCallId="0")]),
                    step(4, "GENERIC", "Verified", status="DONE", tool_call_id=0, toolCallId="0"),
                    step(5, "CHECKPOINT", "Summary")]
            for view in _tool_replays(full, rows):
                assert [d["answer"] for d in view["decisions"]] == ["Verified"]


def _fork_peer(full: Path, cid: str) -> Path:
    peer = full.parents[3] / cid / ".system_generated" / "logs" / full.name
    peer.parent.mkdir(parents=True)
    return peer


def _set_fork_parents(root: Path, links: list[tuple[str, str]]) -> None:
    import sqlite3

    db = sqlite3.connect(root / "conversation_summaries.db")
    try:
        db.execute("CREATE TABLE IF NOT EXISTS conversation_summaries ("
                   "conversation_id TEXT PRIMARY KEY, workspace_uris TEXT, parent_conversation_id TEXT)")
        db.executemany("INSERT OR REPLACE INTO conversation_summaries VALUES (?, '[]', ?)", links)
        db.commit()
    finally:
        db.close()


def test_fork_authoritative_correction_unblocks_same_and_next_checkpoint() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        compact, full, payload, parent, cap = _fork_fixture(root)
        other = "bbbbbbbb-1111-2222-3333-444444444444"
        write_jsonl(parent, [step(0, "USER_INPUT", "OldRule"), step(1, "PLANNER_RESPONSE", "Boundary")])
        assert "OldRule" in hook_text(run_hook_subproc(payload))
        saved = cap.read_bytes()
        _set_fork_parents(root, [(payload["conversationId"], other)])
        # A corrected link can arrive before its log. The old card must survive the wait.
        assert not run_hook_subproc(payload) and cap.read_bytes() == saved
        peer = _fork_peer(full, other)
        write_jsonl(peer, [step(0, "USER_INPUT", "NewRule"), step(1, "PLANNER_RESPONSE", "Boundary")])
        pin = ["--transcript", str(full), "--select", "/user_requests",
               "--capture-sha256", hashlib.sha256(saved).hexdigest()]
        assert run_cli_subproc(pin).returncode != 0
        card = hook_text(run_hook_subproc(payload))
        assert "NewRule" in card and "OldRule" not in card and not run_hook_subproc(payload)
        for log in compact, full:
            write_jsonl(log, [step(2, "USER_INPUT", "Child"), step(3, "CHECKPOINT", "Summary"),
                              step(4, "USER_INPUT", "NextGoal"), step(5, "CHECKPOINT", "Summary2")])
        card = hook_text(run_hook_subproc(payload))
        assert "NextGoal" in card and "NewRule" in card and "OldRule" not in card


def test_fork_competitor_never_replaces_delivered_lineage_by_tip_alone() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload, parent, cap = _fork_fixture(Path(td))
        rows = [step(0, "USER_INPUT", "OldRule"), step(1, "PLANNER_RESPONSE", "Boundary")]
        write_jsonl(parent, rows)
        assert "OldRule" in hook_text(run_hook_subproc(payload))
        saved = cap.read_bytes()
        write_jsonl(parent, [*rows, step(2, "USER_INPUT", "AfterFork")])
        peer = _fork_peer(full, "bbbbbbbb-1111-2222-3333-444444444444")
        write_jsonl(peer, [step(0, "USER_INPUT", "UnrelatedRule"), rows[1]])
        pin = ["--transcript", str(full), "--select", "/user_requests",
               "--capture-sha256", hashlib.sha256(saved).hexdigest()]
        assert not run_hook_subproc(payload)
        state = full.with_name("recall_state.json")
        for without_state in False, True:
            if without_state:
                state.rename(state.with_suffix(".saved"))
            page = run_cli_subproc(pin)
            assert page.returncode == 0 and "OldRule" in page.stdout
            assert "OldRule" in ar.cli_expand_range(full, "0")
            assert not json.loads(ar.cli_search_archive(full, "UnrelatedRule", fmt="json"))["hits"]
        state.with_suffix(".saved").rename(state)
        # Even when A is briefly unavailable, B's matching step number is not authority.
        write_jsonl(parent, rows[:1])
        assert run_cli_subproc(pin).returncode != 0
        assert not json.loads(ar.cli_search_archive(full, "UnrelatedRule", fmt="json"))["hits"]
        assert not run_hook_subproc(payload) and cap.read_bytes() == saved
        write_jsonl(parent, rows)
        assert run_cli_subproc(pin).returncode == 0 and not run_hook_subproc(payload)


def test_fork_identical_full_source_changes_only_physical_evidence() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload, parent, cap = _fork_fixture(Path(td))
        rows = [step(0, "USER_INPUT", "SameRule"), step(1, "PLANNER_RESPONSE", "Boundary")]
        write_jsonl(parent.with_name(compact.name), rows)
        assert "SameRule" in hook_text(run_hook_subproc(payload))
        pin = ["--transcript", str(full), "--select", "/user_requests",
               "--capture-sha256", hashlib.sha256(cap.read_bytes()).hexdigest()]
        parent.write_bytes(b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in rows))
        assert not run_hook_subproc(payload) and run_cli_subproc(pin).returncode == 0
        state = json.loads(full.with_name("recall_state.json").read_bytes())
        assert state["fork_ancestors"][0]["path"] == str(parent)
        write_jsonl(parent, [step(0, "USER_INPUT", "ChangedRule"), rows[1]])
        assert run_cli_subproc(pin).returncode != 0
        assert "ChangedRule" in hook_text(run_hook_subproc(payload))


def test_fork_ambiguous_candidates_wait_for_explicit_hint_after_damaged_history() -> None:
    with tempfile.TemporaryDirectory(prefix="fork#") as td:
        root = Path(td)
        _, full, payload, parent, _ = _fork_fixture(root)
        other = "bbbbbbbb-1111-2222-3333-444444444444"
        peer = _fork_peer(full, other)
        for log, marker in ((parent, "FirstRule"), (peer, "SecondRule")):
            write_jsonl(log, [step(0, "USER_INPUT", marker), step(1, "PLANNER_RESPONSE", "Boundary")])
        assert ar.resolve_fork_ancestors(full) == []
        first = hook_text(run_hook_subproc(payload))
        assert "Child" in first and "FirstRule" not in first and "SecondRule" not in first
        (root / "history.jsonl").write_bytes(b'null\n[]\n"noise"\n{"broken":\n')
        _set_fork_parents(root, [(payload["conversationId"], other)])
        card = hook_text(run_hook_subproc(payload))
        assert "SecondRule" in card and "FirstRule" not in card and not run_hook_subproc(payload)


def test_fork_multilevel_authoritative_link_can_shorten_complete_chain() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        _, full, payload, parent, cap = _fork_fixture(root)
        p_cid = parent.parents[2].name
        grand = "bbbbbbbb-1111-2222-3333-444444444444"
        direct = "cccccccc-1111-2222-3333-444444444444"
        write_jsonl(_fork_peer(full, grand), [step(0, "USER_INPUT", "GrandRule")])
        write_jsonl(parent, [step(1, "USER_INPUT", "MidRule")])
        _set_fork_parents(root, [(payload["conversationId"], p_cid), (p_cid, grand)])
        first = hook_text(run_hook_subproc(payload))
        assert "GrandRule" in first and "MidRule" in first
        write_jsonl(_fork_peer(full, direct), [step(0, "USER_INPUT", "NewParent"), step(1, "PLANNER_RESPONSE")])
        _set_fork_parents(root, [(payload["conversationId"], direct)])
        second = hook_text(run_hook_subproc(payload))
        assert "NewParent" in second and "GrandRule" not in second and "MidRule" not in second
        assert len(json.loads(cap.read_bytes())["meta"]["fork_lineage"]) == 2
        assert not run_hook_subproc(payload)


def test_fork_legacy_path_digest_remains_pinned_only_for_verified_rows() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload, parent, cap = _fork_fixture(Path(td))
        rows = [step(0, "USER_INPUT", "Original"), step(1, "PLANNER_RESPONSE", "Boundary")]
        write_jsonl(parent.with_name(compact.name), rows)
        assert run_hook_subproc(payload)
        doc = json.loads(cap.read_bytes())
        legacy = hashlib.sha256(ar._canonical_step(doc["meta"]["fork_lineage"][0]))
        for row in rows:
            legacy.update(ar._canonical_step(row))
        doc["meta"]["fork_sha256"] = legacy.hexdigest()
        cap.write_bytes(json.dumps(doc).encode())
        pin = ["--transcript", str(full), "--select", "/user_requests",
               "--capture-sha256", hashlib.sha256(cap.read_bytes()).hexdigest()]
        write_jsonl(parent, rows)
        assert run_cli_subproc(pin).returncode == 0
        rows[0]["content"] = "Revision"
        write_jsonl(parent, rows)
        assert run_cli_subproc(pin).returncode != 0


def test_pending_history_tracks_late_steps_even_after_transient_loss() -> None:
    for variant in ("late", "short", "rewind", "restored", "append"):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            initial = step(0, "USER_INPUT", "Original")
            cp = step(4, "CHECKPOINT", "Summary")
            tail = step(15, "PLANNER_RESPONSE", "Late")
            write_jsonl(compact, [cp])
            write_jsonl(full, [] if variant == "late" else [initial])
            assert not run_hook_subproc(payload)
            if variant == "late":
                write_jsonl(full, [initial])
            elif variant == "short":
                write_jsonl(full, [])
            elif variant == "rewind":
                write_jsonl(compact, [initial])
            elif variant == "restored":
                write_jsonl(compact, [cp, tail])
                write_jsonl(full, [cp, tail])
            if variant != "append":
                assert not run_hook_subproc(payload)
            write_jsonl(compact, [cp, tail])
            history = [initial, step(2, "PLANNER_RESPONSE", "Progress"), cp, tail]
            if variant in ("late", "short", "rewind"):
                write_jsonl(full, [step(0, "USER_INPUT", "Different"), *history[1:]])
                assert not run_hook_subproc(payload), variant
            write_jsonl(full, history)
            card = hook_text(run_hook_subproc(payload))
            assert "Original" in card and "Different" not in card, variant
            assert not run_hook_subproc(payload)


def test_pending_history_combinations_preserve_observed_prefix() -> None:
    from contextlib import redirect_stdout
    import io
    import random

    for seed in range(16):
        rng = random.Random(425000 + seed)
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))

            def turn():
                with redirect_stdout(io.StringIO()) as out:
                    ar._run_locked_hook(payload, compact, full, full.with_name("recall_state.json"))
                return json.loads(out.getvalue())

            history = [step(i, "USER_INPUT", f"Request {i}") for i in range(9)]
            cp = step(10, "CHECKPOINT", "Summary")
            tail = step(24, "PLANNER_RESPONSE", "Late")
            write_jsonl(compact, [cp])
            write_jsonl(full, [])
            assert not turn()
            for end in sorted(rng.sample(range(1, 10), 3)):
                write_jsonl(full, history[:end])
                assert not turn()
            write_jsonl(compact, [cp, tail])
            changed = rng.randrange(end)
            other = list(history)
            other[changed] = step(changed, "USER_INPUT", "Different")
            write_jsonl(full, [*other, cp, tail])
            assert not turn(), seed
            write_jsonl(full, [*history, cp, tail])
            assert "injectSteps" in turn(), seed
            assert not turn()


def test_legacy_three_tool_layout_retains_actual_edits() -> None:
    for changed in (False, True):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            calls = [
                {"name": "read_file", "args": {"Path": str(Path(td) / "demo"), "StartLine": 1, "EndLine": 2}, "id": "a"},
                {"name": "run_command", "id": "b", "args": {"CommandLine": "echo First"}},
                {"id": "c", "name": "run_command", "args": {"CommandLine": "echo Last"}},
            ]
            rows = [step(0, "USER_INPUT", "Check"), step(1, "PLANNER_RESPONSE", tool_calls=calls),
                    step(2, "GENERIC", "OK", status="DONE", tool_call_id="a"), step(3, "CHECKPOINT", "Summary")]
            for log in compact, full:
                write_jsonl(log, rows)
            assert run_hook_subproc(payload)
            _seed_pre_digest_snapshot(full, 3)
            if changed:
                calls[-1]["args"]["CommandLine"] = "echo Edit"
            for log in compact, full:
                log.write_bytes(b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in rows))
            assert bool(run_hook_subproc(payload)) == changed
            assert not run_hook_subproc(payload)


def test_legacy_common_layout_work_does_not_multiply_by_layout_count() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        rows = [step(0, "USER_INPUT", "Start")]
        for _ in range(128):
            rows.append(step(len(rows), "PLANNER_RESPONSE",
                             tool_calls=[{"name": "run_command", "args": {"CommandLine": "echo Hi"}}]))
            rows.append(step(len(rows), "GENERIC", "x" * 700, status="DONE"))
        cp = len(rows)
        rows.append(step(cp, "CHECKPOINT", "Summary"))
        for log in compact, full:
            write_jsonl(log, rows)
        assert run_hook_subproc(payload)
        _seed_pre_digest_snapshot(full, cp)
        state = json.loads(full.with_name("recall_state.json").read_bytes())
        for log in compact, full:
            log.write_bytes(b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in rows))
        expected = ar._history_digest_before(full, cp)
        with patch.object(ar.json, "dumps", wraps=json.dumps) as encode:
            assert ar._legacy_history_digest(compact, full, cp, state["sealed_cache"]) == expected
            # One normalized and one host encoding per ASCII record, with room for framing.
            assert encode.call_count <= cp * 3


def test_incomplete_compact_rewind_and_worker_anchor_rewording() -> None:
    for case in ("rewind", "reword"):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            rows = [step(0, "USER_INPUT", "Monitor"), step(1, "CHECKPOINT", "Old"),
                    step(2, "PLANNER_RESPONSE", "Working"), step(3, "CHECKPOINT", "# Parent Agent Messages")]
            worker = dict(payload, isSubagent=True, parentConversationId="aaaaaaaa-1111-2222-3333-444444444444")
            assert _role_turn(compact, full, worker, rows)
            if case == "reword":
                rows += [step(4, "PLANNER_RESPONSE", "Next"), step(5, "CHECKPOINT", "Neutral")]
                assert _role_turn(compact, full, payload, rows)
                rows[3]["content"] += "\n1. Revised"
            rows.append(step(len(rows), "PLANNER_RESPONSE", "Waiting", input_tokens=450001))
            for idle in (False, True):
                if idle:
                    rows.append(step(len(rows), "SYSTEM_MESSAGE",
                                     "[Notice] The conversation has been idle for 15m with background tasks or subagents still running.",
                                     source="SYSTEM"))
                    payload.update(invocationNum=0, initialNumSteps=len(rows), lastUserInput="")
                write_jsonl(full, rows)
                write_jsonl(compact, [r for r in rows if case != "rewind" or r["step_index"] != 3])
                result = run_hook_subproc(payload)
                # Rewording an earlier step can legitimately refresh the later card.
                if case == "reword" and not idle:
                    assert "Parent Agent Assignment" in hook_text(result)
                    assert ar.NUDGE_PREFIX not in hook_text(result)
                else:
                    assert not result, case
            state = json.loads(full.with_name("recall_state.json").read_bytes())
            assert state["sealed_cache"]["is_subagent"] and state["last_rehydrated_checkpoint"] >= 3


def test_full_parent_backfill_can_subsume_grandparent_without_switching_identity() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload, parent, cap = _fork_fixture(Path(td))
        grand = _fork_peer(full, "bbbbbbbb-1111-2222-3333-444444444444")
        boundary = step(1, "PLANNER_RESPONSE", "Boundary")
        write_jsonl(grand, [step(0, "USER_INPUT", "GrandRule")])
        write_jsonl(parent.with_name(compact.name), [boundary])
        assert "GrandRule" in hook_text(run_hook_subproc(payload))
        write_jsonl(parent, [step(0, "USER_INPUT", "RealRule"), boundary])
        assert "RealRule" in hook_text(run_hook_subproc(payload))
        assert b"GrandRule" not in cap.read_bytes()
        assert not run_hook_subproc(payload)


def test_pending_full_step_becomes_visible_in_both_logs() -> None:
    with tempfile.TemporaryDirectory() as td:
        compact, full, payload = transcript_pair(Path(td))
        cp = step(4, "CHECKPOINT", "Summary")
        intro = step(0, "USER_INPUT", "Recovered")
        write_jsonl(compact, [cp])
        write_jsonl(full, [intro])
        assert not run_hook_subproc(payload)
        for log in compact, full:
            write_jsonl(log, [intro, cp])
        assert "Recovered" in hook_text(run_hook_subproc(payload))
        assert not run_hook_subproc(payload)


def test_damaged_preceding_call_and_conflicting_sibling_never_authorize_answer() -> None:
    for case in ("lost", "first", "last"):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            ask = {"name": "ask_question", "args": {"questions": [{"question": "Deploy?"}]}}
            cmd = {"name": "run_command", "args": {"CommandLine": "python -V"}}
            reply = step(3, "GENERIC", "Python 3.15", status="DONE")
            if case == "lost":
                first, second = cmd, ask
            else:
                first = dict(ask, id="q")
                second = dict(cmd, id="q" if case == "first" else "b", toolCallId="b" if case == "first" else "q")
                reply["tool_call_id"] = "q"
            rows = [step(0, "USER_INPUT", "Plan"), step(1, "PLANNER_RESPONSE", tool_calls=[first]),
                    step(2, "PLANNER_RESPONSE", tool_calls=[second]), reply, step(4, "CHECKPOINT", "Summary")]
            for log in compact, full:
                write_jsonl(log, rows)
            if case == "lost":
                lines = full.read_bytes().splitlines(keepends=True)
                lines[1] = b'{"step_index":1,\n'
                full.write_bytes(b"".join(lines))
            assert not ar._find_or_synthesize_capture(full)[0]["decisions"]
            assert "injectSteps" in run_hook_subproc(payload)
            assert not json.loads(full.with_name("recall_capture_cp4.json").read_bytes())["decisions"]


def test_conflicting_alias_preserves_pending_user_history_but_not_tool_authority() -> None:
    for changed in (False, True):
        with tempfile.TemporaryDirectory() as td:
            compact, full, payload = transcript_pair(Path(td))
            question = {"id": "a", "toolCallId": "b", "name": "ask_question",
                        "args": {"questions": [{"question": "Deploy?"}]}}
            rows = [step(0, "USER_INPUT", "Keep original"),
                    step(1, "PLANNER_RESPONSE", tool_calls=[question]),
                    step(2, "GENERIC", "Uncertain", status="DONE", tool_call_id="a"),
                    step(3, "CHECKPOINT", "Summary")]
            write_jsonl(compact, rows)
            write_jsonl(full, rows[:-1])
            assert not run_hook_subproc(payload)
            rows.append(step(14, "PLANNER_RESPONSE", "Late"))
            if changed:
                question["toolCallId"] = "other"
            for log in compact, full:
                write_jsonl(log, rows)
            result = run_hook_subproc(payload)
            if changed:
                assert not result
            else:
                assert "Keep original" in hook_text(result)
                assert not json.loads(full.with_name("recall_capture_cp3.json").read_bytes())["decisions"]
            assert not run_hook_subproc(payload)


if __name__ == "__main__":
    test_utf8_and_anchor_first_packing()
    test_safe_markdown_fence_no_breakout()
    test_strict_marker_guard_ignores_subagent_quotes()
    test_exact_checkpoint_hook_retries_until_full_matches()
    test_exact_checkpoint_respects_existing_marker()
    test_compact_transcript_rewrite_revalidates_cached_scan()
    test_fresh_checkpoint_stays_pending_until_full_catches_up()
    test_recall_marker_must_follow_the_referenced_checkpoint()
    test_installer_lifecycle()
    test_installer_registered_handler_timeout()
    test_end_to_end_rehydration_fork_capture_and_book_cli()
    test_subagent_session_and_node_modules_fallback()
    test_multi_compaction_lossless_capture_continuity()
    test_legacy_capture_remains_readable_and_replays_open_tasks()
    test_background_tasks_survive_capture_and_close_by_exact_id()
    test_file_coverage_and_edit_recency_survive_compaction()
    test_file_coverage_requires_matching_successful_read_results()
    test_read_coverage_rejects_errno_directory_and_permission_headers()
    test_read_coverage_preserves_disjoint_windows_and_invalidates_edited_lines()
    test_restart_closes_active_subagents_without_overwriting_replies()
    test_profile_modes_shrink_progressively()
    test_self_swarm_notice_ignored_and_stale_ref_indexed()
    test_v41_bg_task_closure_stale_skill_wait_filler_and_headings()
    test_v411_active_skill_exemption_and_three_mod_files()
    test_v412_review_hardening_regressions()
    test_idle_wakeup_guard_blocking_queue_and_fail_open()
    test_decisions_match_successful_questions_by_id()
    test_unconfirmed_writes_preserve_reads_and_late_results_replay()
    test_first_replay_uses_historical_read_body()
    test_idle_guard_requires_current_full_log_and_durable_cooldown()
    test_high_water_nudge_honors_explicit_worker_identity()
    test_unpublished_capture_retries_without_acknowledging()
    test_same_step_rewrite_refreshes_snapshot_not_append()
    test_concurrent_hooks_deliver_one_card()
    test_archive_search_roles_background_and_errors()
    test_archive_cli_serialized_limits_and_utf8_pages()
    test_cid_prefix_conflict_across_products()
    test_ambiguous_anonymous_receipts_are_not_confirmations()
    test_named_results_survive_turns_and_preserve_file_order()
    test_read_coverage_preserves_empty_lines()
    test_background_exit_status_preserves_line_endings()
    test_empty_command_failures_remain_visible()
    test_primary_identity_survives_system_warmup_and_nested_worker_markers()
    test_observe_requires_full_confirmation_and_separate_cooldown()
    test_backfilled_steps_invalidate_prefix_and_incremental_reuse()
    test_rewind_keeps_current_capture_and_cli_target()
    test_first_state_write_failure_retries_after_freshness_window()
    test_jsonl_reserialization_repairs_without_duplicate_delivery()
    test_anonymous_receipts_do_not_confirm_late_named_calls()
    test_reused_call_id_cannot_confirm_ambiguous_answers()
    test_read_coverage_distinguishes_literal_numeric_titles()
    test_conflicting_host_and_nested_roots_fail_open()
    test_long_initial_prompt_and_explicit_roles_agree_on_recovery()
    test_command_like_noncommand_bodies_remain_literal()
    test_synthesized_background_arcs_match_saved_capture()
    test_retry_reformatted_history_checks_content_and_capture()
    test_freshness_uses_top_level_index_after_long_body()
    test_malformed_line_before_checkpoint_recovers_then_invalidates()
    test_cli_prefers_published_snapshot_while_state_write_pending()
    test_upgrade_legacy_snapshot_deduplicates_only_verified_equivalent_views()
    test_long_model_reply_never_authorizes_primary_actions()
    test_root_conflicts_and_broadcasts_never_create_parent_instructions()
    test_cross_batch_anonymous_results_cannot_confirm_answers_or_edits()
    test_numbered_read_never_expands_requested_range()
    test_pending_receipt_work_scales_with_calls_not_backlog()
    test_invalid_tool_fields_do_not_hide_later_steps()
    test_ordinary_and_background_arc_selection_agree_before_and_after_capture()
    test_pending_checkpoint_cannot_follow_a_replaced_history()
    test_cli_uses_latest_available_checkpoint_not_file_time()
    test_legacy_rewrite_of_both_logs_preserves_real_plan_changes()
    test_legacy_migration_does_not_resend_for_disk_profile_or_failed_commit()
    test_worker_checkpoint_vetoes_primary_actions_after_user_turn()
    test_parent_sender_survives_siblings_notices_and_late_delivery()
    test_mixed_case_self_messages_are_not_assignments_or_replies()
    test_malformed_sibling_parameters_preserve_raw_queries_and_valid_arguments()
    test_unmatched_results_keep_output_but_never_borrow_call_signatures()
    test_subagent_creation_uses_successful_matched_call_not_fifo()
    test_zero_tool_id_never_collapses_into_anonymous_slot()
    test_extreme_read_numbers_do_not_abort_later_recovery()
    test_fork_inherited_revision_controls_cli_and_incremental_replay()
    test_fork_refresh_at_same_checkpoint_and_legacy_replay()
    test_pending_full_history_conflict_waits_for_matching_steps()
    test_pending_damaged_line_preserves_only_the_same_grant()
    test_failed_commit_binds_checkpoint_body_even_after_reformat()
    test_legacy_nested_tool_reordering_is_verified_not_guessed()
    test_checkpoint_alignment_scans_sparse_logs_once_and_stops_at_boundary()
    test_worker_guard_before_capture_and_after_state_upgrade()
    test_worker_and_parent_survive_missing_role_fields_on_next_checkpoint()
    test_quoted_parent_heading_and_rewound_worker_do_not_disable_primary_actions()
    test_late_spawn_receipt_preserves_report_and_case_insensitive_identity()
    test_swarm_receipts_and_followup_messages_match_both_views()
    test_ambiguous_read_only_results_neither_inject_nor_confirm_coverage()
    test_inflight_summary_tracks_remaining_slots_not_completed_calls()
    test_quoted_read_path_and_invalid_explicit_bounds()
    test_fork_tail_append_preserves_long_boundary_and_pinned_capture()
    test_fork_missing_or_late_parent_does_not_erase_or_freeze_a_checkpoint()
    test_fork_full_log_supersedes_compact_and_equal_stamp_changes_refresh()
    test_fork_steady_turns_do_not_rescan_parent_boundaries_or_append_tail()
    test_checkpoint_equivalent_tool_fields_and_conflicting_reply_ids()
    test_pending_proof_includes_full_only_prefix_and_fork()
    test_large_json_integer_does_not_hide_later_steps()
    test_full_only_damage_does_not_mask_conflicting_steps()
    test_legacy_mixed_batch_layout_verifies_every_tool()
    test_worker_compact_checkpoint_loss_requires_full_withdrawal()
    test_legacy_worker_neutral_checkpoint_survives_reserialization()
    test_worker_binding_survives_replaced_or_unreadable_later_card()
    test_swarm_same_name_retries_follow_latest_call_across_receipt_orders()
    test_mixed_anonymous_batch_stops_treating_reads_as_command_output()
    test_inflight_ambiguity_does_not_hide_new_independent_work()
    test_damaged_rows_interrupt_positional_but_not_named_results()
    test_conflicting_call_and_result_aliases_never_confirm_decisions()
    test_fork_authoritative_correction_unblocks_same_and_next_checkpoint()
    test_fork_competitor_never_replaces_delivered_lineage_by_tip_alone()
    test_fork_identical_full_source_changes_only_physical_evidence()
    test_fork_ambiguous_candidates_wait_for_explicit_hint_after_damaged_history()
    test_fork_multilevel_authoritative_link_can_shorten_complete_chain()
    test_fork_legacy_path_digest_remains_pinned_only_for_verified_rows()
    test_pending_history_tracks_late_steps_even_after_transient_loss()
    test_pending_history_combinations_preserve_observed_prefix()
    test_legacy_three_tool_layout_retains_actual_edits()
    test_legacy_common_layout_work_does_not_multiply_by_layout_count()
    test_incomplete_compact_rewind_and_worker_anchor_rewording()
    test_full_parent_backfill_can_subsume_grandparent_without_switching_identity()
    test_pending_full_step_becomes_visible_in_both_logs()
    test_damaged_preceding_call_and_conflicting_sibling_never_authorize_answer()
    test_conflicting_alias_preserves_pending_user_history_but_not_tool_authority()
    print("OK: all agy-recall functional & regression tests passed (126 checks).")
