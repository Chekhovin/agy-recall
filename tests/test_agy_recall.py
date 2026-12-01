#!/usr/bin/env python3
"""Isolated unit & integration tests for agy_recall.py (v4) and install.py."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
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
            # Subagent reply intentionally quotes [AGY-RECALL to prove P0-1 bug stays fixed!
            {"step_index": 6, "created_at": "2026-11-21T01:00:20Z", "type": "SYSTEM_MESSAGE", "content": f"[Message] timestamp=2026-11-21T01:00:20Z sender={sub_cid} priority=HIGH content=Subagent finding: [AGY-RECALL marker audit passed at line 42"},
            {"step_index": 7, "created_at": "2026-11-21T01:00:23Z", "type": "PLANNER_RESPONSE", "content": "", "tool_calls": [
                {"name": "ask_question", "args": {"questions": [{"question": "Choose rollout profile?"}]}},
            ]},
            {"step_index": 8, "created_at": "2026-11-21T01:00:25Z", "type": "GENERIC", "status": "DONE", "content": "User selected: balanced"},
            {"step_index": 9, "created_at": "2026-11-21T01:00:28Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Middle covered prompt</USER_REQUEST>"},
            {"step_index": 10, "created_at": "2026-11-21T01:00:30Z", "type": "USER_INPUT", "content": f"<USER_REQUEST>{long_prompt}</USER_REQUEST>"},
            {"step_index": 11, "created_at": "2026-11-21T01:00:32Z", "type": "PLANNER_RESPONSE", "content": "", "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "bash -lc 'pytest -q'"}},
                {"name": "edit_file", "args": {"Path": str(src_files[1]), "Replacement": "def fn_1_20(): return 20"}},
                {"name": "read_file", "args": {"Path": str(src_files[2]), "StartLine": 25, "EndLine": 45}},
            ]},
            {"step_index": 12, "created_at": "2026-11-21T01:00:35Z", "type": "GENERIC", "status": "ERROR", "content": f"Command exited with code 2.\n\nCommand output:\n{giant_err_body}"},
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
            ln = json.dumps({"step_index": 13, "created_at": "2026-11-21T01:00:40Z", "type": "CHECKPOINT", "content": cp_text}, ensure_ascii=False) + "\n"
            fa.write(ln)
            fc.write(ln)

        assert run_hook_subproc({**payload, "hookEventName": "PostInvocation"}) == {}
        rehyd = run_hook_subproc(payload)
        joined = "\n\n".join(s["systemMessage"]["systemMessage"] for s in rehyd["injectSteps"])
        assert "[AGY-RECALL v4 | checkpoint=13 | profile=progressive" in joined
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
        assert "verbatim in §4 Dialogue @ Step 10" in joined
        # Skill with embedded ``` must use 4-backtick fence!
        assert "````\n---\nname: demo-skill" in joined
        # Immutable capture file must exist on disk!
        cap_file = logs_b / "recall_capture_cp13.json"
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
        p_exp = run_cli_subproc(["--transcript", str(full_b), "--expand", "0-1,6,12"])
        assert p_exp.returncode == 0
        assert "Parent constraint: stdlib only" in p_exp.stdout
        assert "line 42" in p_exp.stdout and "TRACEBACK_START" in p_exp.stdout

        # CLI lossless byte-cursor --step pagination: reconstruct entire 22 KB step 12 byte-for-byte!
        pages: list[str] = []
        offset = 0
        step_sha_seen = None
        for _ in range(12):
            p_st = run_cli_subproc([
                "--transcript", str(full_b), "--step", "12",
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
        assert p_srch.returncode == 0 and "Step 12" in p_srch.stdout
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
            {"step_index": 5, "created_at": "2026-11-21T03:01:05Z", "type": "CHECKPOINT", "content": "# Resuming\n<summary>CP2</summary>"},
        ]
        with full_p.open("a", encoding="utf-8") as f1, comp_p.open("a", encoding="utf-8") as f2:
            for r in rows2:
                s = json.dumps(r, ensure_ascii=False) + "\n"
                f1.write(s)
                f2.write(s)

        r2 = run_hook_subproc(payload)
        joined2 = "\n\n".join(s["systemMessage"]["systemMessage"] for s in r2["injectSteps"])
        assert "checkpoint=5" in joined2
        assert "Early invariant: never drop schema v1" in joined2
        assert "Second phase: finalize tests" in joined2
        assert (logs / "recall_capture_cp5.json").is_file()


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
            {"step_index": 3, "created_at": "2026-12-01T01:00:06Z", "type": "GENERIC", "status": "DONE", "content": "Edited"},
            {"step_index": 135, "created_at": "2026-12-01T01:10:00Z", "type": "USER_INPUT", "content": "<USER_REQUEST>Run verification and update active module</USER_REQUEST>"},
            {"step_index": 136, "created_at": "2026-12-01T01:10:02Z", "type": "PLANNER_RESPONSE", "content": "Editing active file and launching background tests.", "tool_calls": [
                {"name": "edit_file", "args": {"Path": str(recent_mod), "Replacement": "def active_fn(): return 'ready'"}},
                {"name": "invoke_subagent", "args": {"Role": "Verifier", "TypeName": "research", "Prompt": "Check repo"}},
            ]},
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
            {"step_index": 95, "created_at": "2026-12-01T02:07:00Z", "type": "PLANNER_RESPONSE", "content": "Read newest hot skill at gap 5 and edit 2 & 3.", "tool_calls": [
                {"name": "read_file", "args": {"Path": str(sk_hot_new)}},
                {"name": "edit_file", "args": {"Path": str(mod2), "Replacement": "def mod_two_marker(): return 2"}},
                {"name": "edit_file", "args": {"Path": str(mod3), "Replacement": "def mod_three_marker(): return 3"}},
            ]},
            {"step_index": 96, "created_at": "2026-12-01T02:07:02Z", "type": "GENERIC", "status": "DONE", "content": "OK"},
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
        assert "for folded Indexed Skills or unread Coverage Map ranges, run `read_file`" in msg_prog

        msg_bal, _ = ar.build_rehydration(full_p, up_to_checkpoint_step=100, profile="balanced", write_capture=False)
        assert "def mod_gap90_body_marker():" not in msg_bal and "mod_gap90.py" in msg_bal


if __name__ == "__main__":
    test_utf8_and_anchor_first_packing()
    test_safe_markdown_fence_no_breakout()
    test_strict_marker_guard_ignores_subagent_quotes()
    test_installer_lifecycle()
    test_end_to_end_rehydration_fork_capture_and_book_cli()
    test_subagent_session_and_node_modules_fallback()
    test_multi_compaction_lossless_capture_continuity()
    test_profile_modes_shrink_progressively()
    test_self_swarm_notice_ignored_and_stale_ref_indexed()
    test_v41_bg_task_closure_stale_skill_wait_filler_and_headings()
    test_v411_active_skill_exemption_and_three_mod_files()
    print("OK: all agy-recall v4.1.1 functional & regression tests passed (11 suites).")
