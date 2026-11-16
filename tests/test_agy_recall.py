#!/usr/bin/env python3
"""Isolated unit & integration tests for agy_recall.py and install.py."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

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


def test_utf8_and_step_packing() -> None:
    sample = "中文测试🚀" * 9000
    chunks = ar.pack_inject_steps("[AGY-RECALL v3 | checkpoint=10", [sample, sample], ar.MAX_STEP_UTF8_BYTES)
    assert 1 <= len(chunks) <= ar.MAX_INJECT_STEPS
    for chunk in chunks:
        assert "\ufffd" not in chunk
        assert ar.utf8_len(chunk) <= ar.MAX_STEP_UTF8_BYTES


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

        p_un = subprocess.run([sys.executable, "-X", "utf8", str(INSTALL_PATH), "--config-dir", str(cfg_dir), "--uninstall"], capture_output=True, text=True, timeout=10)
        assert p_un.returncode == 0
        after_un = json.loads((cfg_dir / "hooks.json").read_text(encoding="utf-8"))
        assert "agy-recall" not in after_un and "other-hook" in after_un


def test_end_to_end_rehydration_and_cli() -> None:
    with tempfile.TemporaryDirectory(dir=str(REPO_ROOT)) as td:
        root = Path(td)
        ws = root / "workspace"
        ws.mkdir()
        src_files = []
        for i in range(6):
            fp = ws / f"mod_{i}.py"
            fp.write_text("\n".join(f"def fn_{i}_{ln}(): return {ln}" for ln in range(1, 70)), encoding="utf-8")
            src_files.append(fp)
        cmd_file = ws / "cli_helper.py"
        cmd_file.write_text("FLAG = True\n", encoding="utf-8")

        brain = root / "antigravity" / "brain"
        cid_a = "aaaaaaaa-1111-2222-3333-444444444444"
        logs_a = brain / cid_a / ".system_generated" / "logs"
        logs_a.mkdir(parents=True)
        parent_lines = [
            {"step_index": 0, "created_at": "2026-11-16T01:00:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Parent constraint: stdlib only</USER_REQUEST>"},
            {"step_index": 1, "created_at": "2026-11-16T01:00:05Z", "type": "PLANNER_RESPONSE", "content": "Ack.", "tool_calls": [{"name": "edit_file", "args": {"Path": str(src_files[0]), "Replacement": "def fn_0_5(): return 5"}}]},
            {"step_index": 2, "created_at": "2026-11-16T01:00:06Z", "type": "GENERIC", "status": "DONE", "content": "Edited"},
            {"step_index": 3, "created_at": "2026-11-16T01:02:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Post-fork parent chat must stay isolated</USER_REQUEST>"},
        ]
        (logs_a / "transcript_full.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in parent_lines) + "\n", encoding="utf-8")
        (logs_a / "transcript.jsonl").write_text((logs_a / "transcript_full.jsonl").read_text(encoding="utf-8"), encoding="utf-8")

        cid_b = "bbbbbbbb-1111-2222-3333-444444444444"
        b_root = brain / cid_b
        logs_b = b_root / ".system_generated" / "logs"
        logs_b.mkdir(parents=True)
        (b_root / "task.md").write_text("# Tasks\n- [x] Verify lineage\n", encoding="utf-8")
        (b_root / "架构设计方案.md").write_text("# 方案\n保持单文件零依赖。\n", encoding="utf-8")

        sub_cid = "cccccccc-9999-8888-7777-666666666666"
        child_lines = [
            {"step_index": 3, "created_at": "2026-11-16T01:00:10Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Child prompt 1: audit logs</USER_REQUEST>"},
            {"step_index": 4, "created_at": "2026-11-16T01:00:12Z", "type": "PLANNER_RESPONSE", "input_tokens": 100000, "cache_read_tokens": 360000, "output_tokens": 1000, "content": "Dispatching verifier", "tool_calls": [
                {"name": "invoke_subagent", "args": {"Role": "Verifier", "TypeName": "flash-verifier", "Prompt": "Scan logs"}},
                {"name": "run_command", "args": {"CommandLine": f'bash -lc "cat {cmd_file.name}"'}},
            ]},
            {"step_index": 5, "created_at": "2026-11-16T01:00:14Z", "type": "GENERIC", "status": "DONE", "content": f'Created subagent {{"conversationId": "{sub_cid}"}}'},
            {"step_index": 6, "created_at": "2026-11-16T01:00:20Z", "type": "SYSTEM_MESSAGE", "content": f"[Message] timestamp=2026-11-16T01:00:20Z sender={sub_cid} priority=HIGH content=Subagent finding: UTF-8 boundary verified at line 42"},
            {"step_index": 7, "created_at": "2026-11-16T01:00:25Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Middle covered prompt</USER_REQUEST>"},
            {"step_index": 8, "created_at": "2026-11-16T01:00:30Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Final prompt before compaction</USER_REQUEST>"},
            {"step_index": 9, "created_at": "2026-11-16T01:00:32Z", "type": "PLANNER_RESPONSE", "content": "", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "bash -lc 'pytest -q'"}},
                {"name": "edit_file", "args": {"Path": str(src_files[1]), "Replacement": "def fn_1_20(): return 20"}},
                {"name": "read_file", "args": {"Path": str(src_files[2]), "StartLine": 25, "EndLine": 45}},
            ]},
            {"step_index": 10, "created_at": "2026-11-16T01:00:35Z", "type": "GENERIC", "status": "ERROR", "content": "Command exited with code 2.\n\nCommand output:\nAssertionError: line 42 mismatch"},
        ]

        full_b = logs_b / "transcript_full.jsonl"
        comp_b = logs_b / "transcript.jsonl"
        full_b.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in child_lines) + "\n", encoding="utf-8")
        comp_b.write_text(full_b.read_text(encoding="utf-8"), encoding="utf-8")

        payload = {"conversationId": cid_b, "transcriptPath": str(comp_b), "cwd": str(ws), "hookEventName": "PreInvocation"}
        nudge_1 = run_hook_subproc(payload)
        assert "[AGY-RECALL HIGH-WATER NUDGE" in nudge_1["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert run_hook_subproc(payload) == {}

        cp_text = "# Resuming from a compaction\n\n# User Requests\n1. Child prompt 1: audit logs\n2. Middle covered prompt\n3. Final prompt before compaction\n"
        with full_b.open("a", encoding="utf-8") as fa, comp_b.open("a", encoding="utf-8") as fc:
            ln = json.dumps({"step_index": 11, "created_at": "2026-11-16T01:00:40Z", "type": "CHECKPOINT", "content": cp_text}, ensure_ascii=False) + "\n"
            fa.write(ln)
            fc.write(ln)

        assert run_hook_subproc({**payload, "hookEventName": "PostInvocation"}) == {}
        rehyd = run_hook_subproc(payload)
        joined = "\n\n".join(s["systemMessage"]["systemMessage"] for s in rehyd["injectSteps"])
        assert "[AGY-RECALL v3 | checkpoint=11" in joined
        assert "Parent constraint: stdlib only" in joined
        assert "Post-fork parent chat must stay isolated" not in joined
        assert "verbatim in native `# User Requests` above" in joined
        assert "Subagent finding: UTF-8 boundary verified at line 42" in joined
        assert "exit=2" in joined and "AssertionError: line 42 mismatch" in joined
        assert "task.md" in joined and "架构设计方案.md" in joined
        assert "cli_helper.py" in joined
        assert run_hook_subproc(payload) == {}

        # CLI --expand across /fork + --search
        p_exp = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPT_PATH), "--transcript", str(full_b), "--expand", "0-6"], capture_output=True, text=True, encoding="utf-8", timeout=10)
        assert p_exp.returncode == 0 and "Parent constraint: stdlib only" in p_exp.stdout
        p_srch = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPT_PATH), "--transcript", str(full_b), "--search", "line 42 mismatch"], capture_output=True, text=True, encoding="utf-8", timeout=10)
        assert p_srch.returncode == 0 and "Step 10" in p_srch.stdout


if __name__ == "__main__":
    test_utf8_and_step_packing()
    test_installer_lifecycle()
    test_end_to_end_rehydration_and_cli()
    print("OK: all agy-recall functional tests passed.")
