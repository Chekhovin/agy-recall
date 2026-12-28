#!/usr/bin/env python3
"""agy-recall — Antigravity PreInvocation hook + on-demand archive recall CLI (v4.2.4).

Lossless post-compaction state rehydration, cross-/fork lineage resolution, immutable
checkpoint captures, LoopX-inspired progressive opening + unread file coverage maps,
in-process host idle wake-up guard (0 extra hook process), and zero-overhead on-demand
archive recall CLI (--list, --select, batch --expand, byte-cursor --step pagination,
and filtered --search).
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import sys
import time
from typing import Any
from urllib.parse import unquote, urlparse

LEGACY_CAPTURE_SCHEMA_VERSION = "agy_recall_capture_v1"
CAPTURE_SCHEMA_VERSION = "agy_recall_capture_v2"
MARKER_SCAN_PREFIXES = ("[AGY-RECALL v", "[POST-COMPACT REHYDRATION")
MARKER_PREFIX = "[AGY-RECALL v4"
RECALL_HEADER_V4_RE = re.compile(
    r"\A\[AGY-RECALL v\d+(?:\.\d+)*\s*\|\s*checkpoint=([0-9]{1,20})(?=\s*(?:\||\]))[^\]]*\]\s*\Z"
)
RECALL_HEADER_LEGACY_RE = re.compile(
    r"\A\[POST-COMPACT REHYDRATION(?:\s+v\d+(?:\.\d+)*)?(?:\s*\|[^\]]*)?\]\s*\Z"
)
NUDGE_SCAN_PREFIXES = ("[AGY-RECALL HIGH-WATER NUDGE", "[PRE-COMPACT HIGH-WATER NUDGE")
NUDGE_PREFIX = "[AGY-RECALL HIGH-WATER NUDGE"

# Host truncates any single systemMessage step at 49,152 UTF-8 bytes (48 KiB, ~48,925 payload bytes).
MAX_STEP_UTF8_BYTES = 43_000
MAX_INJECT_STEPS = 4

BUDGET_ALL_USER_BYTES = 14_000
BUDGET_DECISION_BYTES = 4_000
BUDGET_SUBAGENT_BYTES = 6_000
BUDGET_SINGLE_SUBAGENT_BYTES = 1_600
BUDGET_TOOL_SNAPSHOT_BYTES = 6_500
BUDGET_SINGLE_TOOL_BYTES = 2_200
BUDGET_FILES_TOTAL_BYTES = 32_000
BUDGET_SINGLE_FILE_BYTES = 8_500
BUDGET_FILE_MAP_BYTES = 4_500
BUDGET_ARTIFACTS_SKILLS_BYTES = 16_000
BUDGET_SINGLE_SKILL_BYTES = 6_500
BUDGET_DIALOGUE_TOTAL_BYTES = 24_500
BUDGET_EPISODE_INDEX_BYTES = 5_500

RECENT_VERBATIM_TURNS = 12
RECENT_TURN_MAX_BYTES = 3_800
OLDER_TURN_MAX_BYTES = 720

MAX_MODIFIED_FILES = 4
MAX_REFERENCED_FILES = 4
MAX_BRAIN_ARTIFACTS = 3
MAX_SUBAGENTS = 4
MAX_DECISIONS = 6
MAX_FORK_DEPTH = 8
MAX_KEPT_CAPTURES = 3
FRESH_CHECKPOINT_MAX_GAP = 8

# Progressive/Balanced thresholds (shrink-guard informed by LoopX Context Delivery)
LARGE_REF_FILE_LINES = 400
LARGE_REF_FILE_BYTES = 12_000
STALE_REF_STEP_GAP = 200
STALE_SKILL_STEP_GAP = 80
STALE_MOD_FILE_STEP_GAP = 80
BUDGET_SKILL_INDEX_BYTES = 2_400
SKILL_INDEX_MIN_BYTES = 4_500
SKILL_SHRINK_MIN_SAVINGS = 1_000
IN_VIEW_DEDUP_MIN_BYTES = 180

DEFAULT_HIGH_WATER_TOKENS = 450_000
DEFAULT_PROFILE = "progressive"
VALID_PROFILES = ("balanced", "progressive", "full")

# Idle wake-up guard (PreInvocation, 0 extra hook process, fail-open)
DEFAULT_IDLE_GUARD_MODE = "block"  # "block" | "observe" | "off"
DEFAULT_IDLE_COOLDOWN_SEC = 300
IDLE_COOLDOWN_MIN_SEC = 60
IDLE_COOLDOWN_MAX_SEC = 1800
IDLE_TAIL_WINDOW_BYTES = 131_072
IDLE_FLUSH_RECHECK_DELAYS_SEC = (0.04, 0.08)
IDLE_PENDING_MAX_FILES = 32
IDLE_PENDING_MAX_BYTES = 16_384
IDLE_PREAMBLE = (
    "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
    "It is provided by the system as important information to pay attention to."
)
IDLE_MSG_HEADER_RE = re.compile(
    r"^\[Message\]\s+timestamp=\S+\s+sender=system\s+(?:priority=\S+\s+)?content="
)
IDLE_NOTICE_RE = re.compile(
    r"^\[Notice\]\s+The conversation has been idle for (\d+)m with background tasks or subagents still running\."
    r"(?: You can check their status or stop anything that is stuck or no longer needed\.)?$"
)
IDLE_UUID_FILE_RE = re.compile(
    r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.IGNORECASE
)
USER_REQUEST_TAG_RE = re.compile(r"<USER_REQUEST>([\s\S]*?)</USER_REQUEST>", re.IGNORECASE)

CLI_EXPAND_DEFAULT_BYTES = 12_000
CLI_EXPAND_VERBOSE_BYTES = 24_000
CLI_SEARCH_DEFAULT_BYTES = 10_000
CLI_STEP_PAGE_DEFAULT_BYTES = 12_000
CLI_MAX_OUTPUT_DEFAULT_BYTES = 16_000

PROFILE_CONFIGS: dict[str, dict[str, Any]] = {
    "full": {
        "max_mod_files": 4,
        "max_ref_files": 4,
        "files_total_bytes": 32_000,
        "single_file_bytes": 8_500,
        "artifacts_skills_bytes": 16_000,
        "single_skill_bytes": 6_500,
        "dialogue_total_bytes": 24_500,
        "recent_verbatim_turns": 12,
        "index_large_ref_files": False,
        "index_all_ref_files": False,
        "index_older_large_skills": False,
        "index_all_skills": False,
    },
    "balanced": {
        "max_mod_files": 4,
        "max_ref_files": 3,
        "files_total_bytes": 24_000,
        "single_file_bytes": 7_500,
        "artifacts_skills_bytes": 12_000,
        "single_skill_bytes": 5_000,
        "dialogue_total_bytes": 18_500,
        "recent_verbatim_turns": 10,
        "index_large_ref_files": True,
        "index_all_ref_files": False,
        "index_older_large_skills": True,
        "index_all_skills": False,
    },
    "progressive": {
        "max_mod_files": 3,
        "max_ref_files": 0,
        "files_total_bytes": 8_500,
        "single_file_bytes": 3_000,
        "artifacts_skills_bytes": 7_500,
        "single_skill_bytes": 3_500,
        "active_skill_step_gap": 15,
        "max_active_inline_skills": 1,
        "skill_index_bytes": 1_600,
        "skill_outline_headings": 4,
        "dialogue_total_bytes": 5_500,
        "recent_verbatim_turns": 4,
        "recent_turn_max_bytes": 1_600,
        "older_turn_max_bytes": 420,
        "max_dialogue_turns": 10,
        "episode_index_bytes": 2_600,
        "index_large_ref_files": True,
        "index_all_ref_files": True,
        "index_older_large_skills": True,
        "index_all_skills": True,
    },
}

SKIP_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico",
    ".pdf", ".pptx", ".docx", ".xlsx", ".zip", ".tar", ".gz", ".tgz", ".7z",
    ".mp4", ".mov", ".avi", ".mp3", ".wav", ".ogg",
    ".so", ".dylib", ".dll", ".exe", ".bin", ".o", ".a",
    ".pt", ".pth", ".ckpt", ".safetensors", ".onnx", ".npy", ".npz", ".ply",
    ".db", ".sqlite", ".sqlite3", ".wal", ".shm", ".pb", ".pyc",
}

CMD_SNIFF_EXTS = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java",
    ".c", ".cc", ".cpp", ".h", ".hpp", ".cs", ".swift", ".kt", ".rb", ".php",
    ".json", ".jsonc", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".sh", ".bash", ".zsh", ".ps1", ".cmd", ".bat", ".sql", ".html", ".css", ".scss",
    ".vue", ".svelte", ".md", ".txt",
}

HARD_SKIP_PATH_SUBSTRINGS = (
    "/.system_generated/",
    "/.git/",
    "/__pycache__/",
    "/dev/shm/",
    "/tmp/",
    "/appdata/local/temp/",
    "/antigravity-cli/log/",
    "/antigravity-cli/history.jsonl",
    "/antigravity-cli/builtin/skills/",
    "/antigravity/builtin/skills/",
    "/.gemini/gemini.md",
    "/browser_sandbox/",
)

NOISY_DEP_SUBSTRINGS = (
    "/node_modules/",
)

# Retained for backward compatibility with callers inspecting SKIP_PATH_SUBSTRINGS.
SKIP_PATH_SUBSTRINGS = HARD_SKIP_PATH_SUBSTRINGS + NOISY_DEP_SUBSTRINGS

BOILERPLATE_ANCHOR_LINES = {
    "return", "return none", "return true", "return false", "return {}", "return []",
    "pass", "break", "continue", "else:", "try:", "finally:", "default:", "{", "}", ");", "];",
}

USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n", re.S)
ALWAYS_ON_RE = re.compile(r"^\s*trigger\s*:\s*always_on\s*$", re.M)
SKILL_NAME_RE = re.compile(r"^\s*name\s*:\s*([^\r\n#]+)", re.M)
TOOL_TS_HEADER_RE = re.compile(r"\A(?:Created At:[^\r\n]*\r?\n)?(?:Completed At:[^\r\n]*\r?\n)?")
COMMAND_HEADER_RE = re.compile(
    TOOL_TS_HEADER_RE.pattern +
    r"(?:Command exited with code (-?\d+)\.[ \t]*(?:(?:\r?\n)+|\Z))?"
    r"(?:Command output:[ \t]*(?:\r?\n|\Z))?"
)
OUTER_SYSTEM_MSG_RE = re.compile(
    r"\A\[Message\][ \t]+timestamp=\S+[ \t]+sender=(\S+)(?:[ \t]+priority=\S+)?[ \t]+content=(.*)",
    re.S,
)
SUBAGENT_ID_RE = re.compile(r"[0-9a-fA-F-]{8,64}")
SUBAGENT_CREATED_RE = re.compile(r'"conversationId"\s*:\s*"([0-9a-fA-F-]{8,64})"')
BG_TASK_ID_RE = re.compile(r"""background task with task id:\s*([^\s"'<>]+)""")
BG_TASK_DONE_RE = re.compile(r'\ATask id "([^"]+)" finished with result:\s*(.*)', re.S)
SERVER_RESTART_RE = re.compile(
    r"\A(?:\[Notice\]\s*)?All your subagents and background tasks have been stopped due to server restart\."
    r"(?:\s+If you want a subagent to continue working, (?:please |you (?:must|can|will need to|need to) )?"
    r"send (?:(?:it|them) (?:a|another|a new) message|a message to (?:it|them))\.)?\Z",
)
WAIT_FILLER_RE = re.compile(
    r"(?:(?:正在等(?:待)?|仍在等待)(?:[^，,：:。；;！？!?\n]{0,24}(?:返回|结果|完成|复核|回复|结束))?"
    r"|(?:still )?waiting for [\w /'-]{1,40} to (?:finish|complete|return|reply))",
    re.I,
)
WAIT_JUDGMENT_RE = re.compile(
    r"不代表|不是|并非|不能|不可|禁止|不要|必须|如果|若|但是|但|因为|所以|意味着|失败|报错|回滚|损坏"
    r"|并不|不等于|等于|需要|必需|要求|条件|前提|才能|才算|代表|说明"
    r"|并且|以及|否则|已发现|已确认"
    r"|\b(?:does not mean|doesn['’]t mean|not|never|if|unless|do not|don['’]t|failed|error|corrupt\w*"
    r"|is|are|was|were|be|required|needed|must|should|means|before|after)\b",
    re.I,
)
READ_WINDOW_PREFIX_RE = re.compile(r"^Showing lines\b", re.I)
READ_WINDOW_RE = re.compile(
    r"^Showing lines (\d+)-(\d+) of (\d+)(?:\s*(?:\([^)\r\n]*\)|\[[^\]\r\n]*\]))?$",
    re.I,
)
READ_NUMBERED_LINE_RE = re.compile(r"^\d+:(?:[ \t]|$)")
READ_FAILURE_RE = re.compile(
    r"^(?:\[Errno\s+-?\d+\]\s*|Encountered error\b|Error:|Error reading\b|OSError:|IOError:|PermissionError:|IsADirectoryError(?::|\s*$)|"
    r"FileNotFoundError(?::|\s*$)|Traceback \(most recent call last\):|tool call denied\b|"
    r"Permission denied\b|Access is denied\b|No such file\b|is a directory(?::|\s*$)|cannot open\b|"
    r"failed to (?:read|open)\b|Read result unavailable\b|Cancelled\b|Canceled\b)"
    r"|(?::\s*(?:Permission denied|Access is denied|No such file|is a directory|cannot open|failed to (?:read|open))\b)"
    r"|\bis a directory\s*$",
    re.I,
)
DIALOGUE_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$")
CMD_PATH_TOKEN_RE = re.compile(r"""(?:["']([^"'\r\n]{3,220})["']|([A-Za-z0-9_./\\~:-]{3,180}))""")
BACKTICK_RUN_RE = re.compile(r"`+")
FENCE_LINE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
SYS_MSG_WRAPPER_RE = re.compile(
    r"\A\s*The following is a <SYSTEM_MESSAGE>[^\n]*\n+(?:<SYSTEM_MESSAGE>\s*\n*)?",
    re.S,
)


@dataclass
class FileTouch:
    path: str
    last_step: int
    modified: bool = False
    is_scratch: bool = False
    via_cmd: bool = False
    is_dep: bool = False
    ranges: list[tuple[int, int]] = field(default_factory=list)
    edit_anchors: list[str] = field(default_factory=list)
    has_full_read: bool = False
    last_modified_step: int = -1
    read_file_sha256: str = ""
    read_file_bytes: int = 0
    # Replay-local ordering for late write receipts; unresolved calls force replay.
    read_steps: dict[tuple[int, int], int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "last_step": self.last_step,
            "modified": self.modified,
            "is_scratch": self.is_scratch,
            "via_cmd": self.via_cmd,
            "is_dep": self.is_dep,
            "ranges": [list(r) for r in merge_intervals(self.ranges, 10**9, gap=1)],
            "edit_anchors": self.edit_anchors[-6:],
            "has_full_read": self.has_full_read,
            "last_modified_step": self.last_modified_step,
            "read_file_sha256": self.read_file_sha256,
            "read_file_bytes": self.read_file_bytes,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> FileTouch:
        last_step = int(d.get("last_step", 0))
        modified = bool(d.get("modified"))
        via_cmd = bool(d.get("via_cmd"))
        ranges = [(int(r[0]), int(r[1])) for r in (d.get("ranges") or d.get("read_ranges") or [])
                  if isinstance(r, (list, tuple)) and len(r) == 2]
        return cls(
            path=str(d.get("path", "")),
            last_step=last_step,
            modified=modified,
            is_scratch=bool(d.get("is_scratch", False)),
            via_cmd=via_cmd,
            is_dep=bool(d.get("is_dep", False)),
            ranges=ranges,
            edit_anchors=[str(a) for a in (d.get("edit_anchors") or [])],
            has_full_read=bool(d.get("has_full_read", not (modified or via_cmd or ranges))),
            last_modified_step=int(d.get("last_modified_step", last_step if modified else -1)),
            read_file_sha256=str(d.get("read_file_sha256") or ""),
            read_file_bytes=int(d.get("read_file_bytes") or 0),
        )


@dataclass
class SubagentRecord:
    cid: str
    role: str
    subagent_type: str
    spawn_step: int
    last_step: int
    status: str = "Running"
    prompt_head: str = ""
    reply_excerpt: str = ""
    is_running: bool = True
    # Replay-only ownership: two adds with the same name can share one planner step.
    pending_add: dict[str, Any] | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cid": self.cid,
            "role": self.role,
            "subagent_type": self.subagent_type,
            "spawn_step": self.spawn_step,
            "last_step": self.last_step,
            "status": self.status,
            "prompt_head": self.prompt_head,
            "reply_excerpt": slice_utf8_head(self.reply_excerpt, 8000),
            "is_running": self.is_running,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> SubagentRecord:
        status = str(d.get("status", "Running"))
        return cls(
            cid=str(d.get("cid", "")),
            role=str(d.get("role", "subagent")),
            subagent_type=str(d.get("subagent_type", "agent")),
            spawn_step=int(d.get("spawn_step", 0)),
            last_step=int(d.get("last_step", 0)),
            status=status,
            prompt_head=str(d.get("prompt_head", "")),
            reply_excerpt=str(d.get("reply_excerpt", d.get("reply", ""))),
            is_running=bool(d.get("is_running", status.startswith(("Running", "Added", "Messaged")))),
        )


@dataclass
class EpisodeSummary:
    ep_id: int
    start_step: int
    end_step: int
    title: str
    importance: int
    mod_files: list[str] = field(default_factory=list)
    ref_files: list[str] = field(default_factory=list)
    error_steps: list[int] = field(default_factory=list)
    subagents: list[str] = field(default_factory=list)
    fork_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ep_id": self.ep_id,
            "start_step": self.start_step,
            "end_step": self.end_step,
            "title": self.title,
            "importance": self.importance,
            "mod_files": self.mod_files[:8],
            "ref_files": self.ref_files[:8],
            "error_steps": self.error_steps[:6],
            "subagents": self.subagents[:4],
            "fork_note": self.fork_note,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> EpisodeSummary:
        return cls(
            ep_id=int(d.get("ep_id", 0)),
            start_step=int(d.get("start_step", 0)),
            end_step=int(d.get("end_step", 0)),
            title=str(d.get("title", "")),
            importance=int(d.get("importance", 50)),
            mod_files=list(d.get("mod_files") or []),
            ref_files=list(d.get("ref_files") or []),
            error_steps=list(d.get("error_steps") or []),
            subagents=list(d.get("subagents") or []),
            fork_note=str(d.get("fork_note") or ""),
        )

    def render_stub(self) -> str:
        if self.fork_note:
            return f"- {self.fork_note}"
        tags: list[str] = []
        if self.mod_files:
            tags.append("edit:" + ",".join(self.mod_files[:3]))
        elif self.ref_files:
            tags.append("read:" + ",".join(self.ref_files[:3]))
        if self.error_steps:
            tags.append("err@" + ",".join(str(s) for s in self.error_steps[:3]))
        if self.subagents:
            tags.append("sub:" + ",".join(self.subagents[:2]))
        meta = (" | " + " | ".join(tags)) if tags else ""
        return f"- [Ep#{self.ep_id} | Steps {self.start_step}..{self.end_step} | imp={self.importance}] {self.title}{meta}"


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def slice_utf8_head(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def slice_utf8_tail(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    chunk = raw[-max_bytes:]
    idx = 0
    while idx < len(chunk) and (chunk[idx] & 0xC0) == 0x80:
        idx += 1
    return chunk[idx:].decode("utf-8", errors="ignore")


def slice_utf8_window(raw: bytes, offset: int, max_bytes: int) -> tuple[str, int, int, bool]:
    """Slice exact UTF-8 safe byte window [start, next_offset) from raw bytes without mid-codepoint splits."""
    total = len(raw)
    if offset < 0:
        offset = 0
    if offset >= total or max_bytes <= 0:
        return "", min(offset, total), total, True
    # Advance start if caller somehow passed a mid-codepoint continuation byte.
    start = offset
    while start < total and (raw[start] & 0xC0) == 0x80:
        start += 1
    if start >= total:
        return "", total, total, True
    end = min(total, start + max_bytes)
    if end < total:
        # Step back over incomplete trailing UTF-8 sequence so bytes concatenate losslessly.
        while end > start and (raw[end] & 0xC0) == 0x80:
            end -= 1
        if end == start:
            # Single multibyte character larger than max_bytes: include the whole codepoint.
            end = start + 1
            while end < total and (raw[end] & 0xC0) == 0x80:
                end += 1
    text = raw[start:end].decode("utf-8", errors="replace")
    return text, end, total, (end >= total)


def clip_utf8_head_tail(text: str, max_bytes: int, head_ratio: float = 0.68, marker: str = "...[clipped]...") -> str:
    if utf8_len(text) <= max_bytes:
        return text
    marker_block = f"\n{marker}\n"
    m_bytes = utf8_len(marker_block)
    if max_bytes <= m_bytes + 32:
        return slice_utf8_head(text, max_bytes)
    avail = max_bytes - m_bytes
    head_b = int(avail * head_ratio)
    tail_b = max(0, avail - head_b)
    head_s = slice_utf8_head(text, head_b)
    tail_s = slice_utf8_tail(text, tail_b) if tail_b > 0 else ""
    return f"{head_s}{marker_block}{tail_s}" if tail_s else head_s


def safe_fence(text: str, min_len: int = 3) -> str:
    """Return a backtick fence strictly longer than any backtick run inside text."""
    max_run = 0
    for m in BACKTICK_RUN_RE.finditer(text or ""):
        run_len = len(m.group(0))
        if run_len > max_run:
            max_run = run_len
    return "`" * max(min_len, max_run + 1)


def wrap_code_block(body: str, lang: str = "") -> str:
    fence = safe_fence(body, 3)
    return f"{fence}{lang}\n{body}\n{fence}"


def downgrade_md_headings(text: str) -> str:
    """Downgrade Markdown headings outside fenced code blocks so dialogue preserves §1-§4 outline."""
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    for ln in text.splitlines():
        m_f = FENCE_LINE_RE.match(ln)
        if m_f:
            mk = m_f.group(1)
            if not fence_char:
                fence_char, fence_len = mk[0], len(mk)
            elif mk[0] == fence_char and len(mk) >= fence_len and not m_f.group(2).strip():
                fence_char, fence_len = "", 0
            out.append(ln)
            continue
        if not fence_char:
            ln = DIALOGUE_HEADING_RE.sub(r"**\2**", ln)
        out.append(ln)
    return "\n".join(out)


def close_unbalanced_fences(text: str) -> str:
    open_fence = ""
    for line in text.splitlines():
        match = FENCE_LINE_RE.match(line)
        if match:
            marker, rest = match.groups()
            if not open_fence:
                open_fence = marker
            elif marker[0] == open_fence[0] and len(marker) >= len(open_fence) and not rest.strip():
                open_fence = ""
    return text + ("\n" + open_fence if open_fence else "")


def _clip_dialogue_turn(text: str, max_bytes: int, head_ratio: float, marker: str) -> str:
    if utf8_len(text) <= max_bytes:
        return text
    lines = text.splitlines(keepends=True)
    if not any(FENCE_LINE_RE.match(line) for line in lines):
        return clip_utf8_head_tail(text, max_bytes, head_ratio, marker)

    def render(budget: int) -> str:
        head = slice_utf8_head(text, int(budget * head_ratio))
        tail = slice_utf8_tail(text, budget - int(budget * head_ratio))
        head_end = len(head)
        tail_start = len(text) - len(tail)
        offset = 0
        open_fence = ""
        tail_fence = ""
        for line in lines:
            line_end = offset + len(line)
            if tail_start == offset:
                tail_fence = open_fence
                break
            fence = FENCE_LINE_RE.match(line.rstrip("\r\n"))
            next_fence = open_fence
            if fence:
                run, info = fence.groups()
                if not open_fence:
                    next_fence = run
                elif run[0] == open_fence[0] and len(run) >= len(open_fence) and not info.strip():
                    next_fence = ""
                if offset < head_end < line_end:
                    head = text[:offset]
            if offset < tail_start < line_end:
                tail_fence = next_fence if fence else open_fence
                if fence:
                    tail = text[line_end:]
                break
            open_fence = next_fence
            offset = line_end

        if tail and tail_fence:
            first, _, rest = tail.partition("\n")
            closing = FENCE_LINE_RE.match(first.rstrip("\r"))
            if closing and closing[1].startswith(tail_fence) and not closing[2].strip():
                tail = rest  # The retained tail starts with a closing delimiter; there is no code to reopen.
            else:
                tail = tail_fence + "\n" + tail
        return close_unbalanced_fences(head.rstrip("\r\n")) + "\n" + marker + "\n" + close_unbalanced_fences(tail)

    budget = max_bytes - utf8_len(marker) - 2
    if budget <= 0:
        return slice_utf8_head(marker, max_bytes)
    for _ in range(3):
        rendered = render(budget)
        overflow = utf8_len(rendered) - max_bytes
        if overflow <= 0:
            return rendered
        budget = max(0, budget - overflow)
    return marker


def strip_wait_filler(text: str) -> str:
    """Remove only standalone wait clauses while preserving substantive text and punctuation."""
    clauses = re.split(r"([，,。；;！？!?\n]+|\.(?=\s|$))", text)
    kept = []
    for idx in range(0, len(clauses), 2):
        clause = clauses[idx]
        if WAIT_JUDGMENT_RE.search(clause) or not WAIT_FILLER_RE.fullmatch(clause.strip()):
            kept.append(clause + (clauses[idx + 1] if idx + 1 < len(clauses) else ""))
    return "".join(kept).strip()


def strip_system_wrapper(content: str) -> str:
    """Strip Antigravity host <SYSTEM_MESSAGE> preamble without touching subagent payloads."""
    s = (content or "").lstrip()
    m = SYS_MSG_WRAPPER_RE.match(s)
    if m:
        return s[m.end():].lstrip()
    if s.startswith("<SYSTEM_MESSAGE>"):
        return s[len("<SYSTEM_MESSAGE>"):].lstrip()
    return s


def parse_outer_system_message(scontent: str) -> tuple[str, str] | None:
    body = re.sub(r"\s*</SYSTEM_MESSAGE>\s*\Z", "", strip_system_wrapper(scontent))
    match = OUTER_SYSTEM_MSG_RE.match(body)
    return (match.group(1), match.group(2)) if match else None


def _tool_status(content: str, status: str, *, command: bool = True) -> str:
    """Only trust an exit code in the leading command envelope, never the output."""
    header = COMMAND_HEADER_RE.match(content) if command else None
    if header and header.group(1) not in (None, "0"):
        return "ERROR"
    return status


def _task_completion(sender: str, body: str, status: str = "") -> tuple[str, str] | None:
    """Use the same task identity and exit status in captures, search and expansion."""
    match = BG_TASK_DONE_RE.match(body.strip()) if re.search(r"/task-\d+\Z", sender) else None
    if not match or sender != match.group(1):
        return None
    result = re.sub(r"\n+Log:\s+file://[^\n]+\s*\Z", "", match.group(2)).strip()
    return result, _tool_status(result, "ERROR" if status == "ERROR" else "DONE")


def _system_message_first_line(content: str) -> str:
    return strip_system_wrapper(content).partition("\n")[0]


def is_recall_system_msg(content: str) -> bool:
    """Strict header-anchored check for host-injected agy-recall messages; never matches subagent quotes."""
    first_line = _system_message_first_line(content)
    if first_line.startswith("[Message] "):
        return False
    return bool(RECALL_HEADER_V4_RE.match(first_line) or RECALL_HEADER_LEGACY_RE.match(first_line))


def is_nudge_system_msg(content: str) -> bool:
    """Strict header-anchored check for agy-recall high-water nudges; never matches subagent quotes."""
    first_line = _system_message_first_line(content)
    return not first_line.startswith("[Message] ") and first_line.startswith(NUDGE_SCAN_PREFIXES)


def is_abs_file_path(path_str: str) -> bool:
    return bool(path_str) and (path_str.startswith("/") or os.path.isabs(path_str))


def norm_path_key(path_str: str) -> str:
    return os.path.normcase(os.path.normpath(path_str)) if os.name == "nt" else os.path.normpath(path_str)


def is_scratch_path(path_str: str) -> bool:
    norm_lower = path_str.replace("\\", "/").lower()
    return "/brain/" in norm_lower and "/scratch/" in norm_lower


def is_dep_path(path_str: str) -> bool:
    norm_lower = path_str.replace("\\", "/").lower()
    return any(sub in norm_lower for sub in NOISY_DEP_SUBSTRINGS)


def is_brain_root_artifact(path_str: str) -> bool:
    """True for top-level markdown artifacts under .../brain/<cid>/<name>.md (not scratch/ or .system_generated/)."""
    norm = path_str.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if len(parts) < 3 or not parts[-1].lower().endswith(".md"):
        return False
    return parts[-3].lower() == "brain" and not parts[-2].startswith(".")


def short_display_name(path_str: str, include_parent: bool = False) -> str:
    p = Path(path_str)
    if include_parent and p.parent.name:
        return f"{p.parent.name}/{p.name}"
    return p.name or path_str


def normalize_workspace_uri(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith("file://"):
        parsed = urlparse(s)
        p = unquote(parsed.path or "")
        if os.name == "nt":
            if parsed.netloc and parsed.netloc.lower() != "localhost":
                p = f"//{parsed.netloc}{p}"
            elif len(p) >= 3 and p[0] == "/" and p[2] == ":":
                p = p[1:]
        s = p
    return norm_path_key(s)


def msys_to_win_path(raw: str) -> str:
    if os.name == "nt" and len(raw) >= 3 and raw[0] == "/" and raw[1].isalpha() and raw[2] == "/":
        return f"{raw[1].upper()}:{raw[2:]}"
    if raw.startswith("~/") or raw.startswith("~\\"):
        return str(Path.home() / raw[2:])
    return raw


def extract_user_text(raw: str) -> str:
    if not raw:
        return ""
    matches = USER_REQ_RE.findall(raw)
    if matches:
        return "\n".join(m.strip() for m in matches if m.strip())
    cleaned = re.sub(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", raw, flags=re.S)
    cleaned = re.sub(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", "", cleaned, flags=re.S)
    return cleaned.strip()


def norm_ws_text(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()


def resolve_profile(explicit: str | None = None) -> str:
    raw = (explicit or os.environ.get("AGY_RECALL_PROFILE") or DEFAULT_PROFILE).strip().lower()
    return raw if raw in VALID_PROFILES else DEFAULT_PROFILE


def render_cli_prefix(script_path: Path | None = None) -> str:
    """Render a cross-platform runnable Python CLI prefix without assuming bash -lc."""
    sp = (script_path or Path(__file__)).resolve()
    if os.name == "nt":
        path_s = sp.as_posix()
        py_cmd = "python"
        return f'{py_cmd} -X utf8 "{path_s}"'
    py_cmd = "python3"
    return f"{py_cmd} -X utf8 {shlex.quote(str(sp))}"


def _parent_checkpoint(content: str) -> bool:
    """Only a native request heading is role evidence, never a quoted example."""
    for line in content.splitlines():
        if line.startswith(("# User Requests", "<summary>", "```", "~~~")):
            break
        if line.rstrip() == "# Parent Agent Messages":
            return True
    return False


def parse_native_checkpoint_users(cp_content: str) -> list[str]:
    """Extract normalized user or parent-agent request snippets preserved verbatim in native CHECKPOINT."""
    if not cp_content:
        return []
    if "# User Requests" not in cp_content and "# Parent Agent Messages" not in cp_content:
        return []
    lines = cp_content.splitlines()
    in_sec = False
    items: list[str] = []
    cur_buf: list[str] = []
    num_re = re.compile(r"^\s*\d+\.\s+(.*)$")
    for ln in lines:
        if ln.startswith("# User Requests") or ln.startswith("# Parent Agent Messages"):
            in_sec = True
            continue
        if in_sec and (ln.startswith("<summary>") or ln.startswith("# ")):
            break
        if not in_sec:
            continue
        if ln.strip().startswith("The following were "):
            continue
        m = num_re.match(ln)
        if m:
            if cur_buf:
                items.append(norm_ws_text(" ".join(cur_buf)))
            cur_buf = [m.group(1)]
        elif cur_buf and ln.strip():
            cur_buf.append(ln.strip())
    if cur_buf:
        items.append(norm_ws_text(" ".join(cur_buf)))
    return [it for it in items if it]


def is_covered_by_native_cp(utext: str, native_items: list[str]) -> bool:
    if not native_items:
        return False
    nu = norm_ws_text(utext)
    if not nu:
        return True
    probe = nu[:160]
    for item in native_items:
        if nu == item or (len(nu) >= 16 and nu in item) or (len(probe) >= 40 and probe in item and len(item) >= int(len(nu) * 0.85)):
            return True
    return False


def is_eligible_text_file(path_str: str, allow_dep: bool = False) -> bool:
    if not is_abs_file_path(path_str):
        return False
    norm_lower = path_str.replace("\\", "/").lower()
    for sub in HARD_SKIP_PATH_SUBSTRINGS:
        if sub in norm_lower:
            return False
    if not allow_dep:
        for sub in NOISY_DEP_SUBSTRINGS:
            if sub in norm_lower:
                return False
    if Path(path_str).suffix.lower() in SKIP_EXTS:
        return False
    p = Path(path_str)
    try:
        if not p.is_file():
            return False
        st = p.stat()
        if st.st_size <= 0 or st.st_size > 2 * 1024 * 1024:
            return False
        with open(p, "r", encoding="utf-8") as f:
            head = f.read(1024)
        fm = FRONTMATTER_RE.match(head)
        if fm and ALWAYS_ON_RE.search(fm.group(1)):
            return False
        return True
    except (OSError, UnicodeDecodeError):
        return False


def is_skill_or_spec(path_str: str) -> bool:
    name = os.path.basename(path_str)
    upper = name.upper()
    return name == "SKILL.md" or (
        upper.endswith(".MD") and any(k in upper for k in ("SPEC", "PLAN", "TEMPLATE", "HANDOFF", "方案", "设计"))
    )


def extract_cmd_file_paths(cmd: str, workspace_dirs: list[Path]) -> list[str]:
    """Lightweight sniffer for workspace text files referenced inside bash -lc / run_command."""
    if not cmd or len(cmd) > 8000:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for m in CMD_PATH_TOKEN_RE.finditer(cmd):
        tok = (m.group(1) or m.group(2) or "").strip()
        if not tok or "://" in tok or tok.startswith("-"):
            continue
        ext = Path(tok).suffix.lower()
        if ext not in CMD_SNIFF_EXTS:
            continue
        cand_str = msys_to_win_path(tok)
        cand_paths: list[Path] = []
        if is_abs_file_path(cand_str):
            cand_paths.append(Path(cand_str))
        else:
            for wd in workspace_dirs[:3]:
                cand_paths.append(wd / cand_str)
        for cp in cand_paths:
            try:
                resolved = str(cp.resolve())
            except OSError:
                continue
            pkey = norm_path_key(resolved)
            if pkey not in seen and is_eligible_text_file(resolved, allow_dep=False):
                seen.add(pkey)
                found.append(resolved)
                break
        if len(found) >= 6:
            break
    return found


def select_best_edit_anchor(anchor_src: str) -> str:
    """Pick the most distinctive non-boilerplate line from Target/Replacement for window localization."""
    best_line = ""
    best_score = -1
    for raw_ln in (anchor_src or "").splitlines():
        s = raw_ln.strip()
        if len(s) < 8:
            continue
        sl = s.lower()
        if sl in BOILERPLATE_ANCHOR_LINES or s.startswith(("#", "//", "/*", "*")):
            continue
        # Prefer lines with identifiers/operators and length 16..100.
        uniq_chars = len(set(s))
        score = min(len(s), 90) + uniq_chars * 2
        if any(k in s for k in ("def ", "class ", "function ", "export ", "const ", "async ", "=>")):
            score += 40
        if score > best_score:
            best_score = score
            best_line = s[:120]
    if best_line:
        return best_line
    for raw_ln in (anchor_src or "").splitlines():
        s = raw_ln.strip()
        if len(s) >= 8:
            return s[:120]
    return ""


def summarize_tool_calls(tool_calls: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for tc in tool_calls[:8]:
        name = tc.get("name", "?")
        args = tc.get("args") or {}
        if name in ("read_file", "edit_file", "write_file"):
            p = args.get("Path", "")
            base = os.path.basename(p) or p
            if name == "read_file" and (args.get("StartLine") or args.get("EndLine")):
                sl = args.get("StartLine") or 1
                el = args.get("EndLine") or "end"
                parts.append(f"read_file({base}:{sl}-{el})")
            else:
                parts.append(f"{name}({base})")
        elif name == "run_command":
            cmd = (args.get("CommandLine") or "").strip().replace("\n", " ")
            if len(cmd) > 56:
                cmd = cmd[:53] + "..."
            parts.append(f"run_command(`{cmd}`)")
        elif name == "invoke_subagent":
            role = str(args.get("Role") or args.get("TypeName") or "subagent")[:36]
            parts.append(f"invoke_subagent({role})")
        elif name == "send_message":
            rec = str(args.get("Recipient") or "?")[:8]
            parts.append(f"send_message({rec})")
        elif name == "swarm":
            act = str(args.get("action") or "?")
            nm = str(args.get("name") or "")
            parts.append(f"swarm({act}{':' + nm if nm else ''})")
        elif name == "manage_task":
            act = str(args.get("Action") or "?")
            tid = str(args.get("TaskId") or "")[:12]
            parts.append(f"manage_task({act}{':' + tid if tid else ''})")
        elif name == "call_mcp_tool":
            srv = str(args.get("ServerName") or "?")
            tnm = str(args.get("ToolName") or "?")
            parts.append(f"mcp({srv}.{tnm})")
        elif name == "ask_question":
            qs = args.get("questions") or []
            q0 = norm_ws_text(str((qs[0] or {}).get("question") or ""))[:36] if qs and isinstance(qs[0], dict) else ""
            parts.append(f"ask_question({q0 or len(qs)})")
        elif name in ("read_board", "post_message", "swarm_wait"):
            parts.append(name)
        else:
            parts.append(name)
    if len(tool_calls) > 8:
        parts.append(f"+{len(tool_calls) - 8} more")
    return ", ".join(parts)


def extract_skill_identity(path_str: str, text: str) -> tuple[str, str]:
    content_sha = hashlib.sha256(re.sub(r"\s+", " ", text).strip().encode("utf-8")).hexdigest()
    fm = FRONTMATTER_RE.match(text[:2048])
    if fm:
        m = SKILL_NAME_RE.search(fm.group(1))
        if m:
            sname = m.group(1).strip().strip("\"'").lower()
            if sname:
                return f"skill:{sname}", content_sha
    p = Path(path_str)
    if p.name.upper() == "SKILL.MD":
        return f"skill_dir:{p.parent.name.lower()}", content_sha
    return f"doc:{p.name.lower()}", content_sha


def extract_markdown_outline(text: str, max_headings: int = 8) -> str:
    headings: list[str] = []
    in_fence = False
    for ln in (text or "").splitlines():
        if ln.strip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{1,3})\s+(.+)$", ln.strip())
        if m:
            headings.append(norm_ws_text(m.group(2))[:48])
            if len(headings) >= max_headings:
                break
    return " / ".join(headings)


def merge_intervals(intervals: list[tuple[int, int]], total_lines: int, gap: int = 10) -> list[tuple[int, int]]:
    valid = [
        (max(1, a), min(total_lines, b))
        for a, b in intervals
        if a <= b and total_lines > 0 and b >= 1 and a <= total_lines
    ]
    if not valid:
        return []
    valid.sort(key=lambda x: (x[0], x[1]))
    merged: list[tuple[int, int]] = [valid[0]]
    for s, e in valid[1:]:
        ps, pe = merged[-1]
        if s <= pe + gap:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def compute_unread_intervals(read_ranges: list[tuple[int, int]], total_lines: int) -> list[tuple[int, int]]:
    if total_lines <= 0:
        return []
    if not read_ranges:
        return [(1, total_lines)]
    covered = merge_intervals(read_ranges, total_lines, gap=1)
    unread: list[tuple[int, int]] = []
    cursor = 1
    for s, e in covered:
        if s > cursor:
            unread.append((cursor, s - 1))
        cursor = max(cursor, e + 1)
    if cursor <= total_lines:
        unread.append((cursor, total_lines))
    return unread


def format_intervals(intervals: list[tuple[int, int]], limit: int = 6, *, empty: str = "none") -> str:
    if not intervals:
        return empty
    parts = [f"{a}-{b}" if a != b else str(a) for a, b in intervals[:limit]]
    if len(intervals) > limit:
        parts.append(f"+{len(intervals) - limit} more")
    return ", ".join(parts)


def _render_line_windows(lines: list[str], windows: list[tuple[int, int]], total: int, header: str) -> str:
    chunks: list[str] = [header.rstrip("\n")]
    prev_end = 0
    for s, e in windows:
        if prev_end > 0 and s > prev_end + 1:
            chunks.append(f"... [lines {prev_end + 1}..{s - 1} omitted] ...")
        for ln in range(s, e + 1):
            chunks.append(f"{ln}: {lines[ln - 1]}")
        prev_end = e
    if prev_end < total:
        chunks.append(f"... [lines {prev_end + 1}..{total} omitted] ...")
    return "\n".join(chunks)


def _fit_numbered_excerpt(text: str, max_bytes: int) -> str:
    if utf8_len(text) <= max_bytes:
        return text
    header, *body = text.split("\n")
    marker = "... [excerpt clipped; use read_file with StartLine/EndLine] ..."
    available = max_bytes - utf8_len(header) - utf8_len(marker) - 1
    if available < 0:
        return header if utf8_len(header) <= max_bytes else ""
    head: list[str] = []
    tail: list[str] = []
    head_bytes = 0
    for line in body:
        size = utf8_len(line) + 1
        if head_bytes + size > (available * 2) // 3:
            break
        head.append(line)
        head_bytes += size
    for line in reversed(body[len(head):]):
        available -= utf8_len(line) + 1
        if available < head_bytes:
            break
        tail.append(line)
    return "\n".join((header, *head, marker, *reversed(tail)))


def inspect_file_meta(touch: FileTouch) -> dict[str, Any] | None:
    """Read live file metadata (line count, UTF-8 size, short SHA-256, read/unread coverage)."""
    try:
        raw = Path(touch.path).read_bytes()
        text = raw.decode("utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        return None
    if not text:
        return None
    lines = text.splitlines()
    total = len(lines)
    sha12 = hashlib.sha256(raw).hexdigest()[:12]
    read_merged = []
    if _read_snapshot_matches(touch, raw):
        read_merged = merge_intervals(touch.ranges, total, gap=1)
    unread_merged = compute_unread_intervals(read_merged, total)
    return {
        "path": touch.path,
        "text": text,
        "lines": lines,
        "total_lines": total,
        "bytes": len(raw),
        "sha256": sha12,
        "read_ranges": read_merged,
        "unread_ranges": unread_merged,
    }


def read_file_smart_with_meta(
    touch: FileTouch, max_bytes: int, preloaded: dict[str, Any] | None = None
) -> tuple[str | None, dict[str, Any] | None]:
    meta = preloaded if preloaded is not None else inspect_file_meta(touch)
    if meta is None:
        return None, None
    lines: list[str] = meta["lines"]
    total: int = meta["total_lines"]
    sha12: str = meta["sha256"]

    if total == 0:
        return None, None

    def with_mounted_ranges(rendered: str) -> tuple[str | None, dict[str, Any]]:
        numbers = [int(n) for n in re.findall(r"^(\d+):[ \t]", rendered, re.M)]
        mounted = merge_intervals([(n, n) for n in numbers], total, gap=1)
        return rendered or None, {
            "total_lines": total, "sha256": sha12, "mounted_ranges": mounted, "full": mounted == [(1, total)],
        }

    # Try exact numbered full file first so line numbers match read_file consistently.
    full_header = f"// Total lines: {total} (full file, sha256:{sha12})\n"
    numbered_full = full_header + "\n".join(f"{ln}: {line}" for ln, line in enumerate(lines, start=1))
    if utf8_len(numbered_full) <= max_bytes:
        return with_mounted_ranges(numbered_full)

    focus_windows: list[tuple[int, int]] = []
    for anchor in reversed(touch.edit_anchors[-6:]):
        needle = anchor.strip()
        if not needle:
            continue
        matched_ln = 0
        for idx, line in enumerate(lines, start=1):
            if needle in line:
                matched_ln = idx
                break
        if matched_ln:
            focus_windows.append((max(1, matched_ln - 20), min(total, matched_ln + 35)))
    for sl, el in reversed(touch.ranges[-8:]):
        focus_windows.append((max(1, sl - 15), min(total, el + 20)))

    if not focus_windows:
        # Head + tail line-numbered excerpt instead of raw unnumbered clipping.
        selected: list[tuple[int, int]] = [(1, min(total, 60))]
        if total > 80:
            selected = merge_intervals(selected + [(max(1, total - 35), total)], total, gap=5)
        header_note = f"// Total lines: {total} (head/tail numbered excerpt, sha256:{sha12})\n"
        out = _render_line_windows(lines, selected, total, header_note)
        return with_mounted_ranges(_fit_numbered_excerpt(out, max_bytes))

    selected = [(1, min(total, 30))]
    header_note = f"// Total lines: {total} (range-aware excerpt, sha256:{sha12})\n"
    for win in focus_windows:
        trial = merge_intervals(selected + [win], total, gap=10)
        rendered = _render_line_windows(lines, trial, total, header_note)
        if utf8_len(rendered) <= max_bytes:
            selected = trial
        elif len(selected) == 1:
            mid = (win[0] + win[1]) // 2
            shrunk = (max(1, mid - 25), min(total, mid + 25))
            trial2 = merge_intervals(selected + [shrunk], total, gap=10)
            rendered2 = _render_line_windows(lines, trial2, total, header_note)
            if utf8_len(rendered2) <= max_bytes:
                selected = trial2
            break

    out = _render_line_windows(lines, selected, total, header_note)
    return with_mounted_ranges(_fit_numbered_excerpt(out, max_bytes))


def read_file_smart(touch: FileTouch, max_bytes: int) -> str | None:
    out, _ = read_file_smart_with_meta(touch, max_bytes)
    return out


def parse_iso_epoch(ts_str: Any) -> float | None:
    if not isinstance(ts_str, str) or not ts_str:
        return None
    try:
        norm = ts_str[:-1] + "+00:00" if ts_str.endswith("Z") else ts_str
        return datetime.fromisoformat(norm).timestamp()
    except ValueError:
        return None


def infer_cid_from_transcript_path(tpath: Path) -> str:
    parts = tpath.parts
    if len(parts) >= 4 and parts[-2] == "logs" and parts[-3] == ".system_generated":
        return parts[-4]
    return tpath.parent.name


def infer_brain_root_from_transcript(tpath: Path) -> Path | None:
    parts = tpath.parts
    if len(parts) >= 4 and parts[-2] == "logs" and parts[-3] == ".system_generated":
        return tpath.parents[2]
    return None


def read_first_step_info(jsonl_path: Path) -> tuple[int, float | None] | None:
    try:
        with open(jsonl_path, "rb") as f:
            for _ in range(16):
                raw = f.readline()
                if not raw:
                    return None
                if not raw.strip():
                    continue
                obj = _parse_archive_step(raw.decode("utf-8", "replace"))
                if obj is None:
                    continue
                sidx = obj.get("step_index")
                if type(sidx) is int:
                    return sidx, parse_iso_epoch(obj.get("created_at"))
    except (OSError, ValueError):
        return None
    return None


def _clipped_step_type(raw: bytes) -> str | None:
    """Read only complete top-level fields before a clipped JSON value."""
    text = raw.decode("utf-8", "replace").lstrip()
    decoder = json.JSONDecoder()
    whitespace = re.compile(r"\s*")
    pos = 0
    while text.startswith("{" if pos == 0 else ",", pos):
        pos = whitespace.match(text, pos + 1).end()
        key, pos = decoder.raw_decode(text, pos)
        pos = whitespace.match(text, pos).end()
        if not text.startswith(":", pos):
            break
        pos = whitespace.match(text, pos + 1).end()
        value, pos = decoder.raw_decode(text, pos)
        if key == "type":
            return value if isinstance(value, str) else None
        pos = whitespace.match(text, pos).end()
    return None


def detect_subagent_transcript(jsonl_path: Path) -> bool | None:
    """Fallback for hosts without role metadata. Bound I/O, not the number of startup notices."""
    try:
        saw_sys_or_ephem = False
        saw_response = False
        remaining = 128 * 1024
        with open(jsonl_path, "rb") as f:
            while True:
                raw = f.readline(remaining + 1)
                if not raw:
                    return True if saw_sys_or_ephem else None
                if len(raw) > remaining:
                    # A long prompt and a long model reply must not be treated alike.
                    clipped = _clipped_step_type(raw)
                    if clipped == "USER_INPUT":
                        return None if saw_response else False
                    return True if saw_sys_or_ephem and (saw_response or clipped == "PLANNER_RESPONSE") else None
                remaining -= len(raw)
                if not raw.strip():
                    continue
                obj = json.loads(raw.decode("utf-8", "replace"))
                stype = obj.get("type") if isinstance(obj, dict) else None
                if stype == "USER_INPUT":
                    # A later user turn does not establish who started the
                    # session. A worker may have already answered its parent.
                    return None if saw_response else False
                if stype in ("SYSTEM_MESSAGE", "EPHEMERAL_MESSAGE"):
                    saw_sys_or_ephem = True
                elif stype == "PLANNER_RESPONSE":
                    saw_response = True
    except (OSError, ValueError, RecursionError):
        return None


def find_step_epoch_in_transcript(jsonl_path: Path, target_step: int) -> tuple[int, float | None] | None:
    try:
        st_size = jsonl_path.stat().st_size
        if st_size <= 0:
            return None
        tail_window = 65536
        with open(jsonl_path, "rb") as fb:
            seek_pos = max(0, st_size - tail_window)
            fb.seek(seek_pos)
            chunk = fb.read()
        raw_lines = chunk.splitlines()
        if seek_pos > 0 and raw_lines:
            raw_lines = raw_lines[1:]

        last_step: int | None = None
        for raw in reversed(raw_lines):
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            sidx = obj.get("step_index")
            if type(sidx) is not int:
                continue
            if last_step is None:
                last_step = sidx
                if last_step < target_step:
                    return None
            if sidx == target_step:
                return last_step, parse_iso_epoch(obj.get("created_at"))
            if sidx < target_step:
                return None

        step_pat = re.compile(rb'"step_index"\s*:\s*' + str(target_step).encode("ascii") + rb"\b")
        with open(jsonl_path, "rb") as fb:
            for raw in fb:
                # A long content field may precede the top-level step_index.
                if step_pat.search(raw):
                    try:
                        obj = json.loads(raw.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and obj.get("step_index") == target_step:
                        return (last_step or target_step), parse_iso_epoch(obj.get("created_at"))
        return None
    except (OSError, ValueError):
        return None


def load_history_fork_hints(brain_dir: Path) -> tuple[dict[str, set[str]], list[tuple[str, float]], dict[str, str]]:
    cid_workspaces: dict[str, set[str]] = {}
    fork_events: list[tuple[str, float]] = []
    explicit_parents: dict[str, str] = {}
    parent_dir = brain_dir.parent

    hist_path = parent_dir / "history.jsonl"
    if hist_path.is_file():
        try:
            st_size = hist_path.stat().st_size
            with open(hist_path, "rb") as fb:
                seek_pos = max(0, st_size - 524288)
                fb.seek(seek_pos)
                lines = fb.read().splitlines()
            if seek_pos > 0 and lines:
                lines = lines[1:]
            for raw in lines:
                if not raw.strip():
                    continue
                try:
                    obj = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                cid = obj.get("conversationId")
                ws = obj.get("workspace")
                if isinstance(cid, str) and cid:
                    if isinstance(ws, str) and ws:
                        norm_ws = normalize_workspace_uri(ws)
                        if norm_ws:
                            cid_workspaces.setdefault(cid, set()).add(norm_ws)
                    if obj.get("display") == "/fork" and type(obj.get("timestamp")) in (int, float):
                        try:
                            fork_events.append((cid, float(obj["timestamp"]) / 1000.0))
                        except OverflowError:
                            continue
        except OSError:
            pass

    db_path = parent_dir / "conversation_summaries.db"
    if db_path.is_file():
        conn = None
        try:
            conn = sqlite3.connect(f"{db_path.absolute().as_uri()}?mode=ro", uri=True, timeout=0.8)
            for cid, ws_json, pcid in conn.execute(
                "SELECT conversation_id, workspace_uris, parent_conversation_id FROM conversation_summaries"
            ):
                if not isinstance(cid, str) or not cid:
                    continue
                if isinstance(pcid, str) and pcid:
                    explicit_parents[cid] = pcid
                if isinstance(ws_json, str) and ws_json:
                    try:
                        uris = json.loads(ws_json)
                        if isinstance(uris, list):
                            for u in uris:
                                if isinstance(u, str):
                                    nu = normalize_workspace_uri(u)
                                    if nu:
                                        cid_workspaces.setdefault(cid, set()).add(nu)
                    except ValueError:
                        pass
            try:
                for cid, pid in conn.execute("SELECT conversation_id, parent_id FROM conversation_parents"):
                    if isinstance(cid, str) and cid and isinstance(pid, str) and pid:
                        explicit_parents.setdefault(cid, pid)
            except sqlite3.Error:
                pass
        except (sqlite3.Error, OSError):
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    return cid_workspaces, fork_events, explicit_parents


def validate_cached_ancestors(
    cached: Any, cur_first_step: int, *, brain_dir: Path | None = None,
    cur_cid: str = "", explicit_parents: dict[str, str] | None = None,
    cur_first_epoch: float | None = None,
) -> list[dict[str, Any]] | None:
    if not isinstance(cached, list) or not cached:
        return None
    cleaned: list[dict[str, Any]] = []
    seg_epochs: list[tuple[float | None, float | None]] = []
    seen = {cur_cid}
    for item in cached:
        if not isinstance(item, dict):
            return None
        p_str, cid, s_min, s_max = item.get("path"), item.get("cid"), item.get("min_step"), item.get("max_step")
        if (
            not isinstance(p_str, str) or not isinstance(cid, str)
            or type(s_min) is not int or type(s_max) is not int
            or not 0 <= s_min <= s_max or cid in seen
        ):
            return None
        path = Path(p_str)
        if path.name == "transcript.jsonl" and path.with_name("transcript_full.jsonl").is_file():
            # A fallback must not shadow a full transcript that has caught up.
            return None
        if (path.name not in {"transcript_full.jsonl", "transcript.jsonl"}
                or path.parent.name != "logs" or path.parent.parent.name != ".system_generated"
                or infer_cid_from_transcript_path(path) != cid):
            return None
        if brain_dir is not None:
            try:
                if path.resolve(strict=True).parents[3] != brain_dir.resolve():
                    return None
            except (OSError, RuntimeError, IndexError, ValueError):
                return None
        first_info = read_first_step_info(path)
        if first_info is None or first_info[0] != s_min:
            return None
        hit = find_step_epoch_in_transcript(path, s_max)
        if hit is None:
            return None
        seen.add(cid)
        cleaned.append({"cid": cid, "path": p_str, "min_step": s_min, "max_step": s_max})
        seg_epochs.append((first_info[1], hit[1]))
    for idx in range(len(cleaned) - 1):
        if cleaned[idx]["max_step"] + 1 != cleaned[idx + 1]["min_step"]:
            return None
    if cleaned[-1]["max_step"] + 1 != cur_first_step:
        return None
    if cur_first_epoch is not None:
        next_child_epoch: float | None = cur_first_epoch
        for first_ep, prev_ep in reversed(seg_epochs):
            if next_child_epoch is not None and prev_ep is not None and prev_ep > next_child_epoch + 5.0:
                return None
            next_child_epoch = first_ep
    if explicit_parents:
        child = cur_cid
        for segment in reversed(cleaned):
            parent = segment["cid"]
            if explicit_parents.get(child, parent) != parent:
                return None
            child = parent
        if cleaned[0]["min_step"] > 0 and explicit_parents.get(child):
            return None
    return cleaned


def _local_fork_hint(full_path: Path) -> list[dict[str, Any]] | None:
    """Prefer committed lineage, or a published snapshot if state is not available."""
    state, _ = _read_hook_state(full_path.with_name("recall_state.json"))
    if state.get("fork_ancestors"):
        return state["fork_ancestors"]
    if not any(full_path.parent.glob("recall_capture_cp*.json")):
        return None
    checkpoints, _, _ = _locate_checkpoint_and_guard(full_path, None)
    for cp in reversed(checkpoints):
        try:
            doc, _ = _load_verified_capture(_capture_path_for_cp(full_path, cp))
        except (OSError, ValueError):
            continue
        meta = doc.get("meta")
        if (isinstance(meta, dict) and meta.get("checkpoint") == cp
                and meta.get("conversation_id") == infer_cid_from_transcript_path(full_path)
                and isinstance(meta.get("fork_lineage"), list)):
            return meta["fork_lineage"][:-1]
    return None


def _fork_parent_hints(ancestors: Any, brain: Path, child: str, first: int) -> dict[str, str]:
    """Extract only contiguous local edges. Never open a path from a hint."""
    hints = {}
    if not isinstance(ancestors, list) or len(ancestors) > MAX_FORK_DEPTH:
        return hints
    for seg in reversed(ancestors):
        if not isinstance(seg, dict):
            break
        cid = seg.get("cid")
        if (not isinstance(cid, str) or cid in ("", ".", "..", child) or cid in hints
                or Path(cid).name != cid or type(seg.get("min_step")) is not int
                or type(seg.get("max_step")) is not int or seg["max_step"] != first - 1
                or not 0 <= seg["min_step"] < first):
            break
        logs = brain / cid / ".system_generated" / "logs"
        if seg.get("path") not in (str(logs / "transcript_full.jsonl"), str(logs / "transcript.jsonl")):
            break
        hints[child] = cid
        child, first = cid, seg["min_step"]
    return hints


def resolve_fork_ancestors(full_path: Path, cached_ancestors: Any = None) -> list[dict[str, Any]]:
    first_info = read_first_step_info(full_path)
    if first_info is None or first_info[0] <= 0:
        return []
    cur_first_step, cur_first_epoch = first_info
    parts = full_path.parts
    if len(parts) < 5 or parts[-2] != "logs" or parts[-3] != ".system_generated":
        return []
    brain_dir = full_path.parents[3]
    if not brain_dir.is_dir():
        return []

    cid_workspaces, fork_events, explicit_parents = load_history_fork_hints(brain_dir)
    cur_cid = infer_cid_from_transcript_path(full_path)
    if cached_ancestors is None:
        cached_ancestors = _local_fork_hint(full_path)
    hints = _fork_parent_hints(cached_ancestors, brain_dir, cur_cid, cur_first_step)
    if not hints or len(hints) != len(cached_ancestors):
        cached_ancestors = None
    valid_cache = validate_cached_ancestors(
        cached_ancestors, cur_first_step, brain_dir=brain_dir, cur_cid=cur_cid,
        explicit_parents=explicit_parents, cur_first_epoch=cur_first_epoch,
    )
    if valid_cache is not None:
        child = cur_cid
        for segment in reversed(valid_cache):
            parent = segment["cid"]
            expected = explicit_parents.get(child)
            child_ws = cid_workspaces.get(child, set())
            parent_ws = cid_workspaces.get(parent, set())
            if not expected and child_ws and parent_ws and child_ws.isdisjoint(parent_ws):
                break
            child = parent
        else:
            # A previously incomplete chain may now have earlier ancestors.
            if valid_cache[0]["min_step"] == 0:
                return valid_cache
    visited: set[str] = {cur_cid}
    ancestors_rev: list[dict[str, Any]] = []
    child_cid, child_first_step, child_first_epoch = cur_cid, cur_first_step, cur_first_epoch

    for _ in range(MAX_FORK_DEPTH):
        if child_first_step <= 0:
            break
        need_prev = child_first_step - 1
        child_ws = cid_workspaces.get(child_cid, set())
        expected_parent = explicit_parents.get(child_cid, "")
        preferred = expected_parent or hints.get(child_cid, "")
        best_score: tuple[int, int, int, float] | None = None
        best_seg: tuple[str, Path, int, float | None] | None = None

        try:
            cand_dirs = list(brain_dir.iterdir())
        except OSError:
            break

        for cand_dir in cand_dirs:
            cand_cid = cand_dir.name
            if cand_cid in visited or not cand_dir.is_dir():
                continue
            if preferred and cand_cid != preferred:
                continue
            cand_ws = cid_workspaces.get(cand_cid, set())
            if not expected_parent and child_ws and cand_ws and child_ws.isdisjoint(cand_ws):
                continue
            cand_logs = cand_dir / ".system_generated" / "logs"
            cand_full = cand_logs / "transcript_full.jsonl"
            if not cand_full.is_file():
                cand_full = cand_logs / "transcript.jsonl"
                if not cand_full.is_file():
                    continue
            cand_first = read_first_step_info(cand_full)
            if cand_first is None or cand_first[0] < 0 or cand_first[0] > need_prev:
                continue
            hit = find_step_epoch_in_transcript(cand_full, need_prev)
            if hit is None:
                continue
            cand_last_step, prev_epoch = hit
            if child_first_epoch is not None and prev_epoch is not None:
                if prev_epoch > child_first_epoch + 5.0:
                    continue
                time_delta = max(0.0, child_first_epoch - prev_epoch)
            else:
                time_delta = 1e9

            fork_cmd_match = int(any(
                fcid == cand_cid
                and (prev_epoch is None or fts >= prev_epoch - 5.0)
                and (child_first_epoch is None or fts <= child_first_epoch + 5.0)
                for fcid, fts in fork_events
            ))
            same_ws = int(bool(child_ws and cand_ws and (child_ws & cand_ws)))
            exact_tip = int(cand_last_step == need_prev)
            score = (fork_cmd_match, same_ws, exact_tip, -time_delta)
            if best_score is None or score > best_score:
                best_score = score
                best_seg = (cand_cid, cand_full, cand_first[0], cand_first[1])
            elif score == best_score:
                # Filesystem enumeration order is not proof of parentage.
                best_seg = None

        if best_seg is None:
            break
        p_cid, p_path, p_first_step, p_first_epoch = best_seg
        ancestors_rev.append({"cid": p_cid, "path": str(p_path), "min_step": p_first_step, "max_step": need_prev})
        visited.add(p_cid)
        child_cid, child_first_step, child_first_epoch = p_cid, p_first_step, p_first_epoch
        if p_first_step <= 0:
            break

    ancestors_rev.reverse()
    return ancestors_rev


def find_transcript_files(payload: dict[str, Any]) -> tuple[Path | None, Path | None, Path | None]:
    tp = payload.get("transcriptPath") or ""
    ad = payload.get("artifactDirectoryPath") or ""
    cid = payload.get("conversationId") or ""
    candidates: list[Path] = []
    if tp:
        candidates.append(Path(tp))
    if ad:
        candidates.append(Path(ad) / ".system_generated" / "logs" / "transcript.jsonl")
    if cid:
        for prod in ("antigravity", "antigravity-cli", "antigravity-ide"):
            candidates.append(
                Path.home() / ".gemini" / prod / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            )
    compact_path = next((c for c in candidates if c.is_file()), None)
    if compact_path is None:
        return None, None, None
    logs_dir = compact_path.parent
    full_path = logs_dir / "transcript_full.jsonl"
    return compact_path, full_path, logs_dir / "recall_state.json"


def resolve_cid_to_transcript(cid_or_prefix: str) -> Path | None:
    q = (cid_or_prefix or "").strip().casefold()
    if not q:
        return None
    exact: list[Path] = []
    matches: list[Path] = []
    for prod in ("antigravity", "antigravity-cli", "antigravity-ide"):
        bdir = Path.home() / ".gemini" / prod / "brain"
        if not bdir.is_dir():
            continue
        for entry in bdir.iterdir():
            name = entry.name.casefold()
            if not name.startswith(q):
                continue
            for filename in ("transcript_full.jsonl", "transcript.jsonl"):
                path = entry / ".system_generated" / "logs" / filename
                if path.is_file():
                    (exact if name == q else matches).append(path)
                    break
    candidates = exact or matches
    if len(candidates) > 1:
        raise ValueError("Ambiguous --cid; specify the full conversation ID or --transcript.")
    return candidates[0] if candidates else None


def scan_compact_tail(
    compact_path: Path, prev_offset: int, prev_cp: int | None, prev_ctx_tokens: int = 0,
    prev_prefix_sha: str = "",
    *, snapshot: os.stat_result | None = None, return_prefix_sha: bool = False,
) -> tuple[Any, ...]:
    observed = snapshot if snapshot is not None else compact_path.stat()
    st_size = observed.st_size
    latest_cp: int | None = None
    latest_tokens = 0
    has_nudge = False
    max_step = -1
    bytes_read = 0
    scanned_sha = ""
    with open(compact_path, "rb") as fb:
        hasher = hashlib.sha256()
        prefix_matches = False
        last_prev_byte = b""
        if 0 < prev_offset <= st_size and isinstance(prev_prefix_sha, str) and prev_prefix_sha:
            rem = prev_offset
            while rem > 0:
                chunk = fb.read(min(65536, rem))
                if not chunk:
                    break
                hasher.update(chunk)
                last_prev_byte = chunk[-1:]
                rem -= len(chunk)
            if rem == 0 and hasher.hexdigest() == prev_prefix_sha:
                prefix_matches = True

        if st_size == prev_offset and prefix_matches:
            out5 = (prev_cp, -1, prev_offset, prev_ctx_tokens, False)
            return (*out5, prev_prefix_sha) if return_prefix_sha else out5

        use_incremental = prefix_matches and 0 < prev_offset < st_size and last_prev_byte == b"\n"
        if use_incremental:
            latest_cp = prev_cp
            latest_tokens = prev_ctx_tokens
            bytes_read = prev_offset
        else:
            fb.seek(0)
            hasher = hashlib.sha256()

        while True:
            raw_line = fb.readline()
            if not raw_line:
                break
            hasher.update(raw_line)
            bytes_read += len(raw_line)
            if not raw_line.strip():
                continue
            # Only the top-level index counts, even after a long body or nested metadata.
            try:
                obj = json.loads(raw_line.decode("utf-8", "replace"))
                if not isinstance(obj, dict):
                    continue
                sidx = obj.get("step_index", -1)
                if type(sidx) is not int or sidx < 0:
                    continue
                max_step = max(max_step, sidx)
                stype = obj.get("type")
                if stype == "CHECKPOINT":
                    latest_cp = sidx
                    latest_tokens = 0
                    has_nudge = False
                elif stype == "PLANNER_RESPONSE" and "input_tokens" in obj:
                    it = int(obj.get("input_tokens") or 0)
                    ct = int(obj.get("cache_read_tokens") or 0)
                    ot = int(obj.get("output_tokens") or 0)
                    if it + ct + ot > 0:
                        latest_tokens = it + ct + ot
                elif stype == "SYSTEM_MESSAGE" and is_nudge_system_msg(str(obj.get("content") or "")):
                    has_nudge = True
            except (json.JSONDecodeError, ValueError, TypeError):
                pass
        scanned_sha = hasher.hexdigest() if bytes_read > 0 else ""

    out5 = (latest_cp, max_step, bytes_read, latest_tokens, has_nudge)
    return (*out5, scanned_sha) if return_prefix_sha else out5


def _split_section_fence_safe(sec: str, limit_b: int) -> list[str]:
    """Split an oversized section without leaving unclosed markdown code fences across parts."""
    if utf8_len(sec) <= limit_b:
        return [sec]
    blocks: list[str] = []
    cur_lines: list[str] = []
    cur_b = 0
    open_fence: str | None = None
    open_lang: str = ""

    def flush() -> None:
        nonlocal cur_lines, cur_b
        if cur_lines:
            if open_fence:
                cur_lines.append(open_fence)
            blocks.append("\n".join(cur_lines))
        cur_lines = [open_fence + open_lang] if open_fence else []
        cur_b = utf8_len(cur_lines[0]) + 1 if cur_lines else 0

    for ln in sec.splitlines():
        fm = FENCE_LINE_RE.match(ln)
        next_fence, next_lang = open_fence, open_lang
        if fm:
            marker, rest = fm.groups()
            if open_fence is None:
                # Bound the opening metadata so reopening this fence leaves space for code and a closer.
                info_cap = max(0, limit_b // 2 - 2 * utf8_len(marker) - 2)
                if utf8_len(rest) > info_cap:
                    rest = slice_utf8_head(rest, info_cap).rstrip()
                    ln = ln[:fm.start(2)] + rest
                next_fence, next_lang = marker, rest
            elif marker[0] == open_fence[0] and len(marker) >= len(open_fence) and not rest.strip():
                next_fence, next_lang = None, ""
                if utf8_len(ln) + 1 > limit_b // 2:
                    ln = open_fence

        ln_b = utf8_len(ln) + 1
        close_reserve = utf8_len(next_fence) if next_fence else 0
        reopen_bytes = utf8_len(open_fence + open_lang) + 1 if open_fence else 0
        fits_fresh = reopen_bytes + ln_b + close_reserve <= limit_b
        if fits_fresh and cur_b + ln_b + close_reserve > limit_b:
            flush()
        if cur_b + ln_b + close_reserve <= limit_b:
            cur_lines.append(ln)
            cur_b += ln_b
            open_fence, open_lang = next_fence, next_lang
            continue

        # Long content lines may span parts. Reopen the surrounding fence on every part.
        raw = ln.encode("utf-8")
        offset = 0
        close_reserve = utf8_len(open_fence) if open_fence else 0
        while offset < len(raw):
            if cur_b > reopen_bytes and limit_b - cur_b - close_reserve - 1 < 4:
                flush()
            window = max(4, limit_b - cur_b - close_reserve - 1)
            piece, offset, _, done = slice_utf8_window(raw, offset, window)
            cur_lines.append(piece)
            cur_b += utf8_len(piece) + 1
            if not done:
                flush()

    if cur_lines:
        if open_fence:
            cur_lines.append(open_fence)
        blocks.append("\n".join(cur_lines))
    return blocks


def pack_inject_steps(
    header_tag: str,
    sections: list[str],
    max_step_bytes: int = MAX_STEP_UTF8_BYTES,
    pinned_opening: str = "",
) -> list[str]:
    """Pack sections into 1..MAX_INJECT_STEPS UTF-8 chunks while always preserving pinned_opening & tail."""
    reserve_hdr = utf8_len(header_tag) + 72
    limit_b = max(512, max_step_bytes - reserve_hdr - 64)

    ordered_inputs: list[str] = []
    if pinned_opening.strip():
        ordered_inputs.append(pinned_opening.strip())
    ordered_inputs.extend(sec for sec in sections if sec.strip())

    blocks: list[str] = []
    for sec in ordered_inputs:
        if utf8_len(sec) <= limit_b:
            blocks.append(sec)
        else:
            blocks.extend(_split_section_fence_safe(sec, limit_b))

    raw_chunks: list[str] = []
    cur_parts: list[str] = []
    cur_bytes = 0

    for blk in blocks:
        blk_b = utf8_len(blk)
        sep_b = 2 if cur_parts else 0
        if cur_parts and (cur_bytes + sep_b + blk_b + reserve_hdr > max_step_bytes):
            raw_chunks.append("\n\n".join(cur_parts))
            cur_parts = [blk]
            cur_bytes = blk_b
        else:
            cur_parts.append(blk)
            cur_bytes += sep_b + blk_b
    if cur_parts:
        raw_chunks.append("\n\n".join(cur_parts))

    if len(raw_chunks) > MAX_INJECT_STEPS:
        # Anchor-First + Tail-Preserve: never silently drop opening controls or latest dialogue/recall commands.
        dropped = len(raw_chunks) - MAX_INJECT_STEPS
        kept_head = raw_chunks[: MAX_INJECT_STEPS - 1]
        tail_chunk = (
            f"*[{dropped} middle chunk(s) omitted to stay within {MAX_INJECT_STEPS}-step host ceiling; "
            f"use `--list` / `--select` / `--expand` above for full details]*\n\n"
            + raw_chunks[-1]
        )
        raw_chunks = [*kept_head, tail_chunk]

    total_parts = len(raw_chunks)
    final_steps: list[str] = []
    for idx, body in enumerate(raw_chunks, start=1):
        part_suffix = f" | part={idx}/{total_parts}]" if total_parts > 1 else "]"
        full_step = f"{header_tag}{part_suffix}\n\n{body}"
        if utf8_len(full_step) > max_step_bytes:
            full_step = clip_utf8_head_tail(
                full_step, max_step_bytes, 0.85, "... [part clipped to stay below 48 KiB host limit] ..."
            )
        final_steps.append(full_step)
    return final_steps


def _parse_pos_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        raw = str(val).strip().strip('"')
        if len(raw) > 20:  # No real file has line indices this wide, including on pre-limit Python.
            return None
        iv = int(raw)
        return iv if iv > 0 else None
    except (ValueError, TypeError):
        return None


def _read_snapshot_matches(touch: FileTouch, raw: bytes) -> bool:
    if not touch.read_file_sha256:
        return True
    size = touch.read_file_bytes
    if len(raw) < size or hashlib.sha256(raw[:size]).hexdigest() != touch.read_file_sha256:
        return False
    # An append can extend a previously read final line instead of adding a new one.
    return len(raw) == size or raw[size - 1:size] in (b"\n", b"\r") or raw[size:size + 1] in (b"\n", b"\r")


def _clear_read_coverage(touch: FileTouch) -> None:
    touch.ranges.clear()
    touch.read_steps.clear()
    touch.has_full_read = False
    touch.read_file_sha256 = ""
    touch.read_file_bytes = 0


def _read_payload_lines(content: str) -> list[str]:
    lines = (content or "").splitlines()
    idx = 0
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith(("Created At:", "Completed At:")):
            idx += 1
            continue
        break
    return lines[idx:]


def _parse_read_result_window(content: str) -> tuple[str, tuple[int, int, int] | None]:
    payload = _read_payload_lines(content)
    if not payload:
        return "empty", None
    first_line = payload[0].strip()
    if READ_WINDOW_PREFIX_RE.match(first_line):
        m = READ_WINDOW_RE.match(first_line)
        if m:
            first, last, reported_total = map(_parse_pos_int, m.groups())
            if first and last and reported_total and first <= last <= reported_total:
                return "valid", (first, last, reported_total)
        return "invalid", None
    return "none", None


def _is_successful_read_result(status: str, content: str) -> bool:
    if status not in {"DONE", ""}:
        return False
    kind, _ = _parse_read_result_window(content)
    if kind == "valid":
        return True
    if kind in {"empty", "invalid"}:
        return False
    first_line = _read_payload_lines(content)[0].strip()
    if READ_NUMBERED_LINE_RE.match(first_line):
        return True
    return not READ_FAILURE_RE.search(first_line)


def _record_read(touch: FileTouch, start: int | None, end: int | None, content: str, call_step: int) -> None:
    try:
        raw = Path(touch.path).read_bytes()
        lines = raw.decode("utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return

    kind, window = _parse_read_result_window(content)
    body = _read_payload_lines(content)
    if kind == "valid" and window is not None:
        first, last, reported_total = window
        body = body[1:]
    elif kind in {"empty", "invalid"}:
        return
    else:
        first = start or 1
        last = end or len(lines)
        reported_total = len(lines)
        # In raw output, leading blank lines can belong to the file.
        # The trimmed view is only for recognizing host headers and errors.
        original = content.splitlines()
        prefix = original[:len(original) - len(body)]
        header_end = max((i + 1 for i, line in enumerate(prefix) if line.strip()), default=0)
        plain = original[header_end:]
        if not READ_NUMBERED_LINE_RE.match(body[0].lstrip()) or plain == lines[first - 1:first - 1 + len(plain)]:
            body = plain

    # A live file may have changed *before* the first replay. Never use its
    # current length to fill in content absent from the historical response.
    if body:
        # A literal heading such as "2026:" is not necessarily a host line
        # number. Prefer an exact body match at the requested position.
        if READ_NUMBERED_LINE_RE.match(body[0].lstrip()) and body != lines[first - 1:first - 1 + len(body)]:
            numbered = [re.fullmatch(r"\s*(\d+):(?:[ \t](.*))?", line) for line in body]
            if not all(numbered):
                return
            if window is None:
                first_number = _parse_pos_int(numbered[0].group(1))
                if first_number is None:
                    return
                first = first_number
            if any(_parse_pos_int(match.group(1)) != first + i for i, match in enumerate(numbered)):
                return
            body = [match.group(2) or "" for match in numbered]
        actual_last = first + len(body) - 1
        if actual_last > last or first < 1 or body != lines[first - 1:actual_last]:
            return
        last = actual_last
    # Older host logs sometimes contain only the explicit window header.
    if last > len(lines) or (start is not None and first < start) or (end is not None and last > end):
        return

    if not _read_snapshot_matches(touch, raw):
        _clear_read_coverage(touch)
    touch.ranges.append((first, last))
    touch.read_steps[(first, last)] = max(call_step, touch.read_steps.get((first, last), -1))
    touch.has_full_read = (first == 1 and last == reported_total == len(lines))
    if raw:
        touch.read_file_sha256 = hashlib.sha256(raw).hexdigest()
        touch.read_file_bytes = len(raw)


def _tool_id(obj: dict[str, Any], *, call: bool = False) -> str | None:
    """Return a normalized ID, '' for anonymous, None for contradictory or invalid aliases."""
    # Numeric zero is a real ID. A result's own step ID is not a tool ID.
    ident = ""
    for key in (("id", "tool_call_id", "toolCallId") if call else ("tool_call_id", "toolCallId")):
        value = obj.get(key)
        if value is None or value == "":
            continue
        if not isinstance(value, str) and type(value) is not int:
            return None
        value = str(value)
        if ident and value != ident:
            return None
        ident = value
    return ident


def _generic_tool_index(obj: dict[str, Any], pending: deque[tuple[int, str]], ident: str | None = None) -> int | None:
    """Consume one slot from a single-ID bucket, never a foreign receipt."""
    if ident is None:
        ident = _tool_id(obj)
    return pending.popleft()[0] if pending and pending[0][1] == ident else None


def _tool_result_slots(tool_calls: list[dict[str, Any]]) -> deque[tuple[int, str | None]]:
    return deque((i, _tool_id(call, call=True))
                 for i, call in enumerate(tool_calls))


class _PendingTools:
    """Track unmatched calls within one fork segment, including earlier turns."""

    def __init__(self) -> None:
        self.calls: dict[int, tuple[int, dict[str, Any]]] = {}
        self.slots: dict[str, deque[tuple[int, str]]] = {}
        self.next_slot = 0
        self.unassigned = 0
        self.collisions: set[str] = set()
        self.non_reads: dict[str, int] = {}
        # Slots predating an ambiguous reply cannot safely be shown as pending.
        # An ID collision only invalidates its bucket, not unrelated later work.
        self.uncertain_before = 0
        self.uncertain_ids: dict[str, int] = {}
        self.read_only = False
        self.anonymous_gap = False

    def break_alignment(self) -> None:
        """A damaged row can hide a receipt. Never shift positional matches across it."""
        self.anonymous_gap = True
        if "" in self.slots:
            self.collisions.add("")
        self.uncertain_before = self.next_slot

    def outstanding(self) -> list[dict[str, Any]]:
        """Summarize at most six proven live calls, only when rendering a card."""
        known = []
        for slot, (_, call) in self.calls.items():
            if slot < self.uncertain_before:
                continue
            ident = _tool_id(call, call=True)
            if ident is not None and slot >= self.uncertain_ids.get(ident, 0):
                known.append(call)
                if len(known) == 6:
                    break
        return known

    def start(self, step: int, calls: list[dict[str, Any]]) -> None:
        # Anonymous slots are positional only within a single batch. If one
        # survives into another turn, drain it rather than shifting its result
        # onto a later question or edit.
        if "" in self.slots:
            self.collisions.add("")
        for i, ident in _tool_result_slots(calls):
            if ident is None:
                # Preserve an inert slot rather than guessing an alias or
                # sliding an anonymous result onto the next question.
                for field in ("id", "tool_call_id", "toolCallId"):
                    alias = calls[i].get(field)
                    if isinstance(alias, str) or type(alias) is int:
                        self.collisions.add(str(alias))
                ident = ""
                self.collisions.add(ident)
            if not ident and self.anonymous_gap:
                self.collisions.add("")
            if ident and ident in self.slots:
                self.collisions.add(ident)
            if calls[i].get("name") != "read_file":
                self.non_reads[ident] = self.non_reads.get(ident, 0) + 1
            self.calls[self.next_slot] = (step, calls[i])
            self.slots.setdefault(ident, deque()).append((self.next_slot, ident))
            self.next_slot += 1

    def take(self, obj: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
        self.read_only = False
        if not self.slots:
            return None
        ident = _tool_id(obj)
        if ident is None:
            self.break_alignment()
            return None
        bucket = self.slots.get(ident)
        match = None
        if not ident and (self.unassigned or not bucket or len(self.slots) > 1):
            self.read_only = not self.non_reads
            self.unassigned += 1
            self.uncertain_before = self.next_slot
        elif bucket:
            # Even a collision can prove the result is a read, without proving
            # which path it read. Retain mixed kinds until the whole bucket drains.
            self.read_only = ident not in self.non_reads
            idx = _generic_tool_index(obj, bucket, ident)
            if idx is None:
                return None
            match = self.calls.pop(idx)
            if ident in self.collisions:
                self.uncertain_ids[ident] = self.next_slot
                match = None
            else:
                # A positional match in a mixed batch has stronger evidence
                # than the conservative classification of its entire bucket.
                self.read_only = match[1].get("name") == "read_file"
                if not self.read_only:
                    self.non_reads[ident] -= 1
                    if not self.non_reads[ident]:
                        del self.non_reads[ident]
            if not bucket:
                del self.slots[ident]
                self.collisions.discard(ident)
                self.non_reads.pop(ident, None)
                self.uncertain_ids.pop(ident, None)
        if self.unassigned and self.unassigned == len(self.calls):
            # All remaining calls received results but their pairing is
            # unknowable. Do not let them taint subsequent clean batches.
            self.clear()
        return match

    def requires_replay(self) -> bool:
        # Even a missing anonymous command reply can affect later matching.
        return bool(self.calls)

    def clear(self) -> None:
        self.calls.clear()
        self.slots.clear()
        self.collisions.clear()
        self.non_reads.clear()
        self.uncertain_ids.clear()
        self.unassigned = 0
        self.anonymous_gap = False


def _record_confirmed_result(
    call: dict[str, Any], call_step: int, res_step: int, content: str,
    decisions: list[dict[str, Any]], files: dict[str, FileTouch], status: str,
) -> str | None:
    """Apply a matched result; return the path of a confirmed write."""
    name = call.get("name")
    args = call.get("args") or {}
    if name == "read_file":
        path = str(args.get("Path") or "").strip().strip('"')
        ft = files.get(norm_path_key(path))
        if ft and ft.last_modified_step <= call_step and _is_successful_read_result(status, content):
            start, end = (_parse_pos_int(args.get(key)) for key in ("StartLine", "EndLine"))
            if ((args.get("StartLine") not in (None, "") and start is None)
                    or (args.get("EndLine") not in (None, "") and end is None)):
                return None
            _record_read(ft, start, end, content, call_step)
        return None
    if status != "DONE":
        return None
    if name == "ask_question":
        questions = [norm_ws_text(str(q["question"])) for q in args.get("questions") or []
                     if isinstance(q, dict) and q.get("question")]
        answer, _ = _clean_tool_output(content, 800, command=False)
        if questions and answer:
            decisions.append({"call_step": call_step, "res_step": res_step,
                              "question": " | ".join(questions)[:240], "answer": answer})
    if name not in ("edit_file", "write_file"):
        return None
    path = str(args.get("Path") or "").strip().strip('"')
    if not is_abs_file_path(path):
        return None
    path = os.path.normpath(path)
    if not is_brain_root_artifact(path) and not is_skill_or_spec(path):
        ft = files.setdefault(norm_path_key(path), FileTouch(
            path=path, last_step=call_step, is_dep=is_dep_path(path), is_scratch=is_scratch_path(path)))
        if ft.last_modified_step > call_step:
            return None
        ft.ranges = [r for r in ft.ranges if ft.read_steps.get(r, -1) > call_step]
        if not ft.ranges:
            _clear_read_coverage(ft)
        ft.modified = True
        ft.last_step = max(ft.last_step, call_step)
        ft.last_modified_step = call_step
        ft.via_cmd = False
        anchor = select_best_edit_anchor(str(args.get("Replacement") or args.get("Target") or ""))
        if anchor:
            ft.edit_anchors.append(anchor)
    return path


def _agent_key(cid: str) -> str:
    return cid.lower() if SUBAGENT_ID_RE.fullmatch(cid) else cid


def _pending_swarm_add(agents: dict[str, SubagentRecord], args: dict[str, Any], step: int) -> str:
    name = str(args.get("name") or "worker")
    cid = f"swarm:{name}"
    agents[cid] = SubagentRecord(
        cid=cid, role=name, subagent_type="swarm-worker", spawn_step=step, last_step=step,
        status=f"Pending add @ step {step}", is_running=False,
        prompt_head=norm_ws_text(str(args.get("brief") or ""))[:140], pending_add=args,
    )
    return cid


def _apply_agent_result(agents: dict[str, SubagentRecord], call: dict[str, Any], call_step: int,
                        res_step: int, content: str, status: str) -> SubagentRecord | None:
    args = call.get("args") or {}
    if call.get("name") == "swarm" and args.get("action") == "add":
        worker = agents.get("swarm:" + str(args.get("name") or "worker"))
        if worker and worker.pending_add is args and worker.last_step <= call_step:
            worker.pending_add = None
            if status == "DONE":
                worker.status = f"Added @ step {call_step}"
                worker.is_running = True
                worker.last_step = res_step
            elif worker.spawn_step == call_step and status:
                worker.status = f"Add {status} @ step {res_step}"
                worker.last_step = res_step
        return None
    if status == "DONE" and call.get("name") == "send_message":
        recipient = str(args.get("Recipient") or "").strip()
        agent = agents.get(_agent_key(recipient))
        if agent and agent.last_step <= call_step:
            agent.last_step = call_step
            agent.status = f"Messaged @ step {call_step}"
            agent.is_running = True
        return None
    if status != "DONE" or call.get("name") != "invoke_subagent":
        return None
    match = SUBAGENT_CREATED_RE.search(content)
    if not match:
        return None
    cid = match.group(1)
    key = _agent_key(cid)
    agent = agents.get(key)
    if agent is not None and agent.last_step > call_step:
        # The worker may have replied before its creation receipt arrived.
        agent.spawn_step = call_step
        agent.role = str(args.get("Role") or "subagent")
        agent.subagent_type = str(args.get("TypeName") or "subagent")
        agent.prompt_head = norm_ws_text(str(args.get("Prompt") or ""))[:140]
        return agent
    agents[key] = SubagentRecord(
        cid=cid, role=str(args.get("Role") or "subagent"),
        subagent_type=str(args.get("TypeName") or "subagent"),
        spawn_step=call_step, last_step=res_step, status="Running",
        prompt_head=norm_ws_text(str(args.get("Prompt") or ""))[:140],
    )
    return agents[key]


def _planner_calls(raw: Any) -> list[dict[str, Any]]:
    """Keep corrupt slots inert, not removed: dropping one shifts anonymous replies."""
    if not isinstance(raw, list):
        return []
    calls = []
    for call in raw:
        if not isinstance(call, dict):
            calls.append({})
            continue
        args = call.get("args", {})
        if not isinstance(call.get("name"), str) or not isinstance(args, dict):
            call = {**call, "name": "?", "args": {}}
        else:
            for key, kind in (("Path", str), ("CommandLine", str), ("questions", list)):
                if key in args and not isinstance(args[key], kind):
                    args = args.copy()
                    args.pop(key)
                    call = {**call, "args": args}
            if "Path" in args:
                path = args["Path"].strip().strip('"')
                if path != args["Path"]:
                    call = {**call, "args": {**args, "Path": path}}
        calls.append(call)
    return calls


def _observe_tool_step(results: _PendingTools, obj: dict[str, Any],
                       calls: list[dict[str, Any]] | None = None) -> tuple[int, dict[str, Any]] | None:
    """Track receipts even outside the requested archive range or search filter."""
    results.read_only = False
    kind = obj.get("type")
    if kind == "USER_INPUT":
        results.anonymous_gap = False
        results.start(obj["step_index"], [])
    elif kind == "SYSTEM_MESSAGE" and results.requires_replay():
        outer = parse_outer_system_message(str(obj.get("content") or ""))
        if outer and outer[0].lower() == "system" and SERVER_RESTART_RE.match(outer[1].strip()):
            # Missing pre-restart receipts cannot belong to a later batch.
            results.clear()
    elif kind == "PLANNER_RESPONSE" and obj.get("tool_calls"):
        # Preserve the original JSON for search, verbose expansion and lossless paging.
        results.start(obj["step_index"], calls if calls is not None else _planner_calls(obj["tool_calls"]))
    elif kind == "GENERIC" and (obj.get("status") != "RUNNING" or BG_TASK_ID_RE.search(str(obj.get("content") or ""))):
        return results.take(obj)
    return None


def _uses_command_header(matched: tuple[int, dict[str, Any]] | None) -> bool:
    # Legacy transcripts can contain bare command results with no corresponding call.
    return not matched or matched[1].get("name") in (None, "", "run_command")


def _clean_tool_output(raw: str, max_bytes: int, *, command: bool = True) -> tuple[str, str]:
    m = (COMMAND_HEADER_RE if command else TOOL_TS_HEADER_RE).match(raw or "")
    exit_code = m.group(1) if command and m and m.group(1) is not None else ""
    cleaned = (raw or "")[m.end() if m else 0:].strip()
    if not cleaned:
        return "", exit_code
    return clip_utf8_head_tail(cleaned, max_bytes, head_ratio=0.35, marker="... [tool output middle omitted] ..."), exit_code


def _make_tool_arc(call: int, result: int, sig: str, status: str, raw: str, task_id: str = "",
                   *, command: bool = True) -> dict[str, Any]:
    output, exit_code = _clean_tool_output(raw, 8_000, command=command)
    return {
        "call_step": call, "res_step": result, "sig": sig, "status": status,
        "exit_code": exit_code, "output": output, "task_id": task_id,
    }


def _record_tool_arc(
    call: int, step: int, sig: str, status: str, content: str, command: bool,
    running: dict[str, dict[str, Any]], closed: list[dict[str, Any]] | deque[dict[str, Any]],
    *, include_result: bool, read_only: bool,
) -> None:
    if status == "RUNNING":
        match = BG_TASK_ID_RE.search(content)
        if match:
            tid = match.group(1)
            running[tid] = _make_tool_arc(call, step, sig, status, content, tid, command=command)
    elif include_result:
        if status == "ERROR" or (content and not read_only):
            closed.append(_make_tool_arc(call, step, sig, status, content, command=command))


def _close_background_tasks(
    sender: str, body: str, status: str, step: int, running: dict[str, dict[str, Any]],
    closed: list[dict[str, Any]], subagents: dict[str, SubagentRecord],
) -> bool:
    """Apply exact-ID task completions and restart notices in both archive paths."""
    completion = _task_completion(sender, body, status)
    if completion:
        output, final = completion
        arc = running.pop(sender, None)
        if arc:
            closed.append(_make_tool_arc(arc["call_step"], step, arc["sig"], final, output, sender))
        return True
    if sender.lower() != "system" or not SERVER_RESTART_RE.match(body):
        return False
    for arc in running.values():
        closed.append({**arc, "res_step": step, "status": "STOPPED (server restart)"})
    running.clear()
    for agent in subagents.values():
        if agent.is_running or agent.status.startswith("Pending add @"):
            agent.last_step = step
            agent.status = f"Stopped (server restart @ step {step})"
            agent.is_running = False
    return True


def _recent_closed_arcs(closed: list[dict[str, Any]], boundary: int) -> list[dict[str, Any]]:
    # Ordinary results have a ten-step window; background completions can be older.
    # A restart can close several tasks at one step. Keep each independently.
    unique = {(a["call_step"], a["res_step"], a["task_id"]): a for a in closed
              if a["task_id"] or a["res_step"] >= boundary - 10}
    return sorted(unique.values(), key=lambda a: a["res_step"])


def _capture_arcs(closed: list[dict[str, Any]], running: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted([*closed[-8:], *running.values()], key=lambda arc: arc["res_step"])


def _select_file_touches(
    touch_map: dict[str, FileTouch],
    exclude_keys: set[str],
    limit: int,
    modified_only: bool,
) -> list[FileTouch]:
    if limit <= 0:
        return []
    explicit_ws: list[FileTouch] = []
    cmd_ws: list[FileTouch] = []
    scratch_fallback: list[FileTouch] = []
    dep_fallback: list[FileTouch] = []
    for k, ft in sorted(touch_map.items(), key=lambda item: (
        item[1].last_modified_step if modified_only else item[1].last_step
    ), reverse=True):
        if k in exclude_keys:
            continue
        if modified_only and not ft.modified:
            continue
        if not modified_only and ft.modified:
            continue
        if not is_eligible_text_file(ft.path, allow_dep=ft.is_dep and not ft.via_cmd):
            continue
        if ft.is_dep:
            dep_fallback.append(ft)
        elif ft.is_scratch:
            scratch_fallback.append(ft)
        elif ft.via_cmd:
            cmd_ws.append(ft)
        else:
            explicit_ws.append(ft)
    chosen = (explicit_ws + cmd_ws)[:limit]
    if len(chosen) < limit and scratch_fallback:
        chosen.extend(scratch_fallback[: limit - len(chosen)])
    if len(chosen) < limit and dep_fallback:
        chosen.extend(dep_fallback[: limit - len(chosen)])
    return chosen


def discover_brain_artifacts(segments: list[dict[str, Any]], touched_artifacts: dict[str, tuple[str, int]]) -> list[tuple[str, int]]:
    """Collect active Brain root markdown artifacts (task.md, plans, reports) without stealing source-code slots."""
    candidates: dict[str, tuple[str, int, int]] = {}

    def _prio(name_lower: str) -> int:
        if name_lower == "task.md":
            return 3
        if "plan" in name_lower or "方案" in name_lower or "spec" in name_lower:
            return 2
        return 1

    for pkey, (apath, step_idx) in touched_artifacts.items():
        if is_eligible_text_file(apath):
            candidates[pkey] = (apath, _prio(os.path.basename(apath).lower()), step_idx)

    for seg in reversed(segments[-2:]):
        broot = infer_brain_root_from_transcript(Path(seg["path"]))
        if broot is None or not broot.is_dir():
            continue
        try:
            for child in broot.iterdir():
                if not child.is_file() or child.suffix.lower() != ".md":
                    continue
                cstr = str(child)
                pkey = norm_path_key(cstr)
                if pkey in candidates or not is_eligible_text_file(cstr):
                    continue
                candidates[pkey] = (cstr, _prio(child.name.lower()), -1)
        except OSError:
            continue

    ranked = sorted(candidates.values(), key=lambda x: (x[1], x[2]), reverse=True)
    return [(p, sc) for p, _, sc in ranked[:MAX_BRAIN_ARTIFACTS]]


def _resolve_workspace_dirs(full_path: Path, explicit_ws: list[str] | None = None) -> list[Path]:
    dirs: list[Path] = []
    seen: set[str] = set()
    for raw in explicit_ws or []:
        if not raw:
            continue
        p = Path(msys_to_win_path(raw))
        if p.is_dir():
            k = norm_path_key(str(p))
            if k not in seen:
                seen.add(k)
                dirs.append(p)
    if dirs:
        return dirs
    parts = full_path.parts
    if len(parts) >= 5 and parts[-2] == "logs" and parts[-3] == ".system_generated":
        brain_dir = full_path.parents[3]
        cur_cid = infer_cid_from_transcript_path(full_path)
        cid_ws, _, _ = load_history_fork_hints(brain_dir)
        for ws_norm in cid_ws.get(cur_cid, set()):
            p = Path(ws_norm)
            if p.is_dir():
                k = norm_path_key(str(p))
                if k not in seen:
                    seen.add(k)
                    dirs.append(p)
    return dirs


def _locate_checkpoint_and_guard(full_path: Path, up_to_checkpoint_step: int | None) -> tuple[list[int], str, bool]:
    """Fast binary scan of full_path to find checkpoints, native CP content, and whether already rehydrated."""
    checkpoints: list[int] = []
    cp_contents: dict[int, str] = {}
    already_rehydrated_after: set[int] = set()
    last_cp: int | None = None
    with open(full_path, "rb") as fb:
        for raw in fb:
            if b'"CHECKPOINT"' not in raw and b"AGY-RECALL" not in raw and b"POST-COMPACT REHYDRATION" not in raw:
                continue
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            step_idx = obj.get("step_index")
            stype = obj.get("type")
            if stype == "CHECKPOINT" and type(step_idx) is int:
                last_cp = step_idx
                if up_to_checkpoint_step is None or step_idx <= up_to_checkpoint_step:
                    checkpoints.append(step_idx)
                    cp_contents[step_idx] = str(obj.get("content") or "")
            elif stype == "SYSTEM_MESSAGE":
                content = str(obj.get("content") or "")
                if type(step_idx) is not int or not is_recall_system_msg(content):
                    continue
                header = _system_message_first_line(content)
                m_v4 = RECALL_HEADER_V4_RE.match(header)
                if m_v4:
                    cp_num = int(m_v4.group(1))
                    if cp_num in cp_contents and step_idx > cp_num:
                        already_rehydrated_after.add(cp_num)
                elif RECALL_HEADER_LEGACY_RE.match(header) and last_cp is not None and step_idx > last_cp:
                    already_rehydrated_after.add(last_cp)
    if not checkpoints:
        return [], "", False
    target_cp = checkpoints[-1]
    return checkpoints, cp_contents.get(target_cp, ""), (target_cp in already_rehydrated_after)


def _canonical_step(record: dict[str, Any]) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"


def _prefix_digest_up_to(full_path: Path, byte_limit: int, checkpoint: int,
                         checkpoint_sha: str | None = None) -> str | None:
    """Verify the boundary too: late rows can follow an unchanged saved prefix."""
    try:
        if byte_limit < 0 or full_path.stat().st_size <= byte_limit:
            return None
        h = hashlib.sha256()
        rem = byte_limit
        with open(full_path, "rb") as fb:
            while rem > 0:
                chunk = fb.read(min(65536, rem))
                if not chunk:
                    return None
                h.update(chunk)
                rem -= len(chunk)
            for raw in fb:
                if not raw.strip():
                    continue
                record = json.loads(raw)
                if (isinstance(record, dict) and record.get("type") == "CHECKPOINT"
                        and record.get("step_index") == checkpoint
                        and (not checkpoint_sha or hashlib.sha256(_canonical_step(record)).hexdigest() == checkpoint_sha)):
                    return h.hexdigest()
                break
    except (OSError, ValueError):
        return None
    return None


CAPTURE_FILENAME_RE = re.compile(r"^recall_capture_cp(\d+)\.json$")


def _capture_sort_key(path: Path) -> tuple[int, int]:
    m = CAPTURE_FILENAME_RE.match(path.name)
    cp_num = int(m.group(1)) if m else -1
    try:
        mt = path.stat().st_mtime_ns
    except OSError:
        mt = 0
    return mt, cp_num


def _capture_path_for_cp(full_path: Path, target_cp: int) -> Path:
    return full_path.parent / f"recall_capture_cp{target_cp}.json"


def _write_immutable_capture(full_path: Path, target_cp: int, capture_doc: dict[str, Any]) -> tuple[Path | None, str]:
    """Atomically publish structured checkpoint capture and return (path, sha256)."""
    raw = (json.dumps(capture_doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    cap_path = _capture_path_for_cp(full_path, target_cp)
    try:
        tmp_path = cap_path.with_suffix(".json.tmp")
        tmp_path.write_bytes(raw)
        os.replace(tmp_path, cap_path)
        # A rewind can publish a lower checkpoint than every retained snapshot.
        # Never include the current publication among cleanup candidates.
        existing = sorted(
            (p for p in full_path.parent.glob("recall_capture_cp*.json")
             if p != cap_path and CAPTURE_FILENAME_RE.fullmatch(p.name)),
            key=_capture_sort_key,
            reverse=True,
        )
        for old_p in existing[MAX_KEPT_CAPTURES - 1:]:
            try:
                old_p.unlink()
            except OSError:
                pass
        return cap_path, digest
    except OSError:
        return None, digest


def _load_verified_capture(cap_path: Path, expected_sha256: str | None = None) -> tuple[dict[str, Any], str]:
    raw = cap_path.read_bytes()
    actual = hashlib.sha256(raw).hexdigest()
    if expected_sha256 and actual != expected_sha256.strip().lower():
        raise ValueError(
            f"Capture digest mismatch for '{cap_path.name}': expected {expected_sha256[:12]}..., got {actual[:12]}..."
        )
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict) or doc.get("schema_version") not in (LEGACY_CAPTURE_SCHEMA_VERSION, CAPTURE_SCHEMA_VERSION):
        raise ValueError(f"Unsupported or corrupted capture schema in '{cap_path.name}'")
    return doc, actual


def _fork_segment_key(seg: dict[str, Any]) -> bytes:
    # The compact and full files can contain identical inherited history.
    # Physical source selection belongs to prefix checks, not delivery identity.
    return _canonical_step({key: seg[key] for key in ("cid", "min_step", "max_step")})


def _fork_digest(ancestors: list[dict[str, Any]], stamps: list | None = None, *,
                 legacy_segments: list | None = None) -> str:
    """Hash only the inherited rows. Require the actual end of every segment."""
    if not ancestors:
        return ""
    digest = hashlib.sha256()
    for i, seg in enumerate(ancestors):
        key = _fork_segment_key(seg)
        if legacy_segments is not None:
            # Older digests included the physical path. Hash that metadata only;
            # always read the independently resolved local segment below.
            old = legacy_segments[i]
            if not isinstance(old, dict) or any(old.get(k) != seg[k] for k in ("cid", "min_step", "max_step")):
                raise ValueError("Different fork lineage")
            key = _canonical_step(old)
        digest.update(key)
        prefix = hashlib.sha256()
        with Path(seg["path"]).open("rb") as source:
            for raw in source:
                prefix.update(raw)
                obj = _parse_archive_step(raw.decode("utf-8", "replace"))
                if obj is None or obj["step_index"] < seg["min_step"]:
                    continue
                if obj["step_index"] > seg["max_step"]:
                    raise ValueError("Missing inherited boundary")
                digest.update(_canonical_step(obj))
                if obj["step_index"] == seg["max_step"]:
                    if stamps is not None:
                        stamps.append([seg, source.tell(), prefix.hexdigest()])
                    break
            else:
                raise ValueError("Incomplete fork segment")
    return digest.hexdigest()


def _fork_hints_stamp(full_path: Path) -> list:
    root = full_path.parents[4]
    stamp = []
    for name in ("history.jsonl", "conversation_summaries.db", "conversation_summaries.db-wal"):
        try:
            st = (root / name).stat()
            stamp.append([st.st_size, st.st_mtime_ns])
        except FileNotFoundError:
            stamp.append(None)
    return stamp


def _unchanged_fork_prefixes(full_path: Path, record: dict, ancestors: list) -> bool:
    """Fast path: verify exact inherited bytes, not mtime or the growing tail."""
    stamps = record.get("fork_stamps")
    if (not isinstance(stamps, list) or len(stamps) != len(ancestors)
            or len(full_path.parts) < 5 or record.get("fork_hints") != _fork_hints_stamp(full_path)):
        return False
    brain = full_path.parents[3]
    for seg, evidence in zip(ancestors, stamps):
        if (not isinstance(seg, dict) or not isinstance(evidence, list) or len(evidence) != 3
                or evidence[0] != seg or type(evidence[1]) is not int or evidence[1] <= 0):
            return False
        cid = seg.get("cid")
        if not isinstance(cid, str) or Path(cid).name != cid or cid in ("", ".", ".."):
            return False
        path = brain / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
        if not path.is_file():
            path = path.with_name("transcript.jsonl")
        if str(path) != seg.get("path") or path.resolve(strict=True).parents[3] != brain.resolve():
            return False
        digest = hashlib.sha256()
        left = evidence[1]
        with path.open("rb") as source:
            while left:
                data = source.read(min(left, 256 * 1024))
                if not data:
                    return False
                digest.update(data)
                left -= len(data)
            if not data.endswith(b"\n") and source.read(1) not in (b"", b"\n", b"\r"):
                return False
        if digest.hexdigest() != evidence[2]:
            return False
    return True


def _fork_matches(
    full_path: Path, record: dict[str, Any], ancestors: list[dict[str, Any]] | None = None,
    *, cached_ancestors: Any = None,
) -> bool:
    """Verify only the inherited ranges, never paths supplied by a capture."""
    try:
        if ancestors is None:
            if (cached_ancestors and not record.get("fork_incomplete")
                    and _unchanged_fork_prefixes(full_path, record, cached_ancestors)):
                return True
            ancestors = resolve_fork_ancestors(full_path, cached_ancestors)
        stamps: list = []
        digest = _fork_digest(ancestors, stamps)
        expected = record.get("fork_sha256", "")
        if digest != expected:
            legacy = record.get("fork_lineage")
            previous = legacy[:-1] if isinstance(legacy, list) else cached_ancestors
            if (not expected or not previous or len(previous) != len(ancestors)
                    or _fork_digest(ancestors, legacy_segments=previous) != expected):
                return False
        if cached_ancestors:
            record["fork_sha256"] = digest
            record["fork_stamps"] = stamps
            record["fork_hints"] = _fork_hints_stamp(full_path)
            if isinstance(cached_ancestors, list):
                cached_ancestors[:] = ancestors
        return True
    except (OSError, ValueError, IndexError):
        return False


def _load_previous_capture_if_verified(
    full_path: Path,
    sealed_cache: dict[str, Any] | None,
    target_cp: int,
    cur_cid: str,
    segments: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Verify a v2 capture before skipping transcript history."""
    if not isinstance(sealed_cache, dict):
        return None
    up_to = sealed_cache.get("up_to_step")
    if type(up_to) is not int or not (0 < up_to < target_cp):
        return None
    if sealed_cache.get("lineage_len") != len(segments):
        return None

    cap_path_s = sealed_cache.get("capture_path")
    cap_sha = sealed_cache.get("capture_sha256")
    prefix_bytes = sealed_cache.get("prefix_bytes")
    prefix_sha = sealed_cache.get("prefix_sha256")
    if isinstance(cap_path_s, str) and isinstance(cap_sha, str) and cap_path_s:
        cpath = Path(cap_path_s)
        if cpath.is_file():
            try:
                doc, _ = _load_verified_capture(cpath, expected_sha256=cap_sha)
                if doc.get("schema_version") != CAPTURE_SCHEMA_VERSION:
                    return None
                meta = doc.get("meta") or {}
                # Pre-fix v2 snapshots may contain unconfirmed writes/answers.
                # An unfinished call also needs its original result slots replayed.
                if (meta.get("pending_results") is not False or not meta.get("history_sha256")
                        or meta.get("result_matching_revision") != 5 or meta.get("replay_background")):
                    return None
                if meta.get("conversation_id") != cur_cid:
                    return None
                saved_lineage = meta.get("fork_lineage")
                if isinstance(saved_lineage, list) and saved_lineage[:-1] != segments[:-1]:
                    return None
                stamps: list = []
                if len(segments) > 1 and _fork_digest(segments[:-1], stamps) != meta.get("fork_sha256"):
                    return None
                if (type(prefix_bytes) is not int or not isinstance(prefix_sha, str) or not prefix_sha
                        or meta.get("checkpoint") != up_to + 1
                        or _prefix_digest_up_to(full_path, prefix_bytes, up_to + 1,
                                                meta.get("checkpoint_sha256")) != prefix_sha):
                    return None
                return {"kind": "capture", "up_to_step": up_to, "doc": doc, "fork_stamps": stamps}
            except (OSError, ValueError, AttributeError):
                return None

    # Unversioned inline legacy sealed_cache lacks v2 tool-arc & modified-step metadata; force full replay once.
    return None


def _disambiguate_episode_names(episodes: list[EpisodeSummary], seen_basenames: dict[str, dict[str, str]]) -> None:
    """Retroactively upgrade colliding basenames (e.g. two index.js) to parent/basename across all episodes."""
    colliding_map: dict[str, str] = {}
    for base_lower, pkey_to_path in seen_basenames.items():
        if len(pkey_to_path) > 1:
            # First recorded path might have been added as bare basename before collision occurred.
            first_path = next(iter(pkey_to_path.values()))
            colliding_map[os.path.basename(first_path)] = short_display_name(first_path, include_parent=True)
    if not colliding_map:
        return
    for ep in episodes:
        ep.mod_files = [colliding_map.get(f, f) for f in ep.mod_files]
        ep.ref_files = [colliding_map.get(f, f) for f in ep.ref_files]


def build_rehydration(
    full_path: Path,
    up_to_checkpoint_step: int | None = None,
    ancestors: list[dict[str, Any]] | None = None,
    workspace_paths: list[str] | None = None,
    sealed_cache: dict[str, Any] | None = None,
    profile: str | None = None,
    write_capture: bool = True,
    *,
    require_exact_checkpoint: bool = False,
    explicit_subagent: bool | None = None,
    parent_ids: tuple[str, ...] = (),
    role_cache: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]] | None:
    checkpoints, target_cp_content, is_already_done = _locate_checkpoint_and_guard(full_path, up_to_checkpoint_step)
    if not checkpoints:
        return None
    target_cp = checkpoints[-1]
    if require_exact_checkpoint and up_to_checkpoint_step is not None and target_cp != up_to_checkpoint_step:
        return None
    if up_to_checkpoint_step is None and is_already_done:
        return None

    active_profile = resolve_profile(profile)
    pcfg = PROFILE_CONFIGS[active_profile]

    cur_cid = infer_cid_from_transcript_path(full_path)
    cur_first_info = read_first_step_info(full_path)
    cur_first_step = cur_first_info[0] if cur_first_info is not None else 0
    resolved_ancestors = ancestors if ancestors is not None else resolve_fork_ancestors(full_path)
    segments: list[dict[str, Any]] = [
        *resolved_ancestors,
        {"cid": cur_cid, "path": str(full_path), "min_step": cur_first_step, "max_step": target_cp - 1},
    ]
    ws_dirs = _resolve_workspace_dirs(full_path, workspace_paths)
    native_cp_users = parse_native_checkpoint_users(target_cp_content)
    is_subagent = explicit_subagent
    inherited = None
    if is_subagent is not False:
        inherited = _verified_worker_context(full_path, role_cache or sealed_cache, target_cp)
        if inherited is not None and parent_ids and parent_ids != tuple(inherited["parent_ids"]):
            inherited = None  # A new explicit parent supersedes any old binding.
        if inherited is not None:
            is_subagent, parent_ids = True, tuple(inherited["parent_ids"])
    if is_subagent is None:
        is_subagent = _parent_checkpoint(target_cp_content) or detect_subagent_transcript(full_path) is True

    # Lossless multi-checkpoint reuse via verified immutable capture (or safe legacy fallback).
    sealed_step = -1
    user_messages: list[tuple[int, str, bool]] = []  # (step_idx, text, is_fork_ancestor)
    decisions: list[dict[str, Any]] = []
    episodes: list[EpisodeSummary] = []
    file_touches: dict[str, FileTouch] = {}
    skill_touches: dict[str, tuple[str, int]] = {}
    artifact_touches: dict[str, tuple[str, int]] = {}
    subagents: dict[str, SubagentRecord] = {}
    recent_tool_arcs: list[dict[str, Any]] = []
    open_bg_tasks: dict[str, dict[str, Any]] = {}

    prior = _load_previous_capture_if_verified(full_path, sealed_cache, target_cp, cur_cid, segments)
    if prior is not None and (prior["doc"]["meta"].get("is_subagent") != is_subagent
                              or prior["doc"]["meta"].get("parent_ids") != list(parent_ids)):
        # A stale worker snapshot may contain a synthetic parent brief instead of a user request.
        prior = None
    if prior is not None:
        sealed_step = int(prior["up_to_step"])
        if prior["kind"] == "capture":
            pdoc = prior["doc"]
            for u in pdoc.get("user_requests") or []:
                if isinstance(u, dict) and isinstance(u.get("step"), int):
                    user_messages.append((int(u["step"]), str(u.get("text") or ""), bool(u.get("is_ancestor"))))
            for dec in pdoc.get("decisions") or []:
                if isinstance(dec, dict):
                    decisions.append(dict(dec))
            for ep_d in pdoc.get("episodes") or []:
                if isinstance(ep_d, dict):
                    episodes.append(EpisodeSummary.from_dict(ep_d))
            for ft_d in pdoc.get("files") or []:
                if isinstance(ft_d, dict) and ft_d.get("path"):
                    ft_obj = FileTouch.from_dict(ft_d)
                    file_touches[norm_path_key(ft_obj.path)] = ft_obj
            for sk_d in pdoc.get("skills") or []:
                if isinstance(sk_d, dict) and sk_d.get("path"):
                    sp, st = str(sk_d["path"]), int(sk_d.get("last_step", 0))
                    skill_touches[norm_path_key(sp)] = (sp, st)
            for ar_d in pdoc.get("artifacts") or []:
                if isinstance(ar_d, dict) and ar_d.get("path"):
                    ap, st = str(ar_d["path"]), int(ar_d.get("last_step", 0))
                    artifact_touches[norm_path_key(ap)] = (ap, st)
            for sb_d in pdoc.get("subagents") or []:
                if isinstance(sb_d, dict) and sb_d.get("cid"):
                    sb_obj = SubagentRecord.from_dict(sb_d)
                    subagents[_agent_key(sb_obj.cid)] = sb_obj
            for saved_arc in pdoc.get("tool_arcs") or []:
                if not isinstance(saved_arc, dict) or type(saved_arc.get("res_step")) is not int:
                    continue
                arc = dict(saved_arc)
                tid = str(arc.get("task_id") or "")
                if arc.get("status") == "RUNNING" and not tid:
                    match = BG_TASK_ID_RE.search(str(arc.get("output") or ""))
                    tid = match.group(1) if match else ""
                arc["task_id"] = tid
                if arc.get("status") == "RUNNING" and tid:
                    open_bg_tasks[tid] = arc
                elif arc.get("status") != "RUNNING":
                    recent_tool_arcs.append(arc)
        else:
            sc = prior["cache"]
            for u_item in sc.get("users") or []:
                if isinstance(u_item, list) and len(u_item) == 3:
                    user_messages.append((int(u_item[0]), str(u_item[1]), bool(u_item[2])))
            for ep_d in sc.get("episodes") or []:
                if isinstance(ep_d, dict):
                    episodes.append(EpisodeSummary.from_dict(ep_d))
            for ft_d in sc.get("files") or []:
                if isinstance(ft_d, dict) and ft_d.get("path"):
                    ft_obj = FileTouch.from_dict(ft_d)
                    file_touches[norm_path_key(ft_obj.path)] = ft_obj
            for sk_item in sc.get("skills") or []:
                if isinstance(sk_item, list) and len(sk_item) == 2:
                    sp, st = str(sk_item[0]), int(sk_item[1])
                    skill_touches[norm_path_key(sp)] = (sp, st)
            for ar_item in sc.get("artifacts") or []:
                if isinstance(ar_item, list) and len(ar_item) == 2:
                    ap, st = str(ar_item[0]), int(ar_item[1])
                    artifact_touches[norm_path_key(ap)] = (ap, st)
            for sb_d in sc.get("subagents") or []:
                if isinstance(sb_d, dict) and sb_d.get("cid"):
                    sb_obj = SubagentRecord.from_dict(sb_d)
                    subagents[_agent_key(sb_obj.cid)] = sb_obj

    dialogue_raw: list[tuple[int, str, str, str]] = []  # (step_idx, role, rendered_entry, raw_text)
    pending_tools: list[str] = []
    parent_brief_captured = any(not anc and text.startswith("[Parent Agent Brief] ")
                                for _, text, anc in user_messages)

    cur_ep: EpisodeSummary | None = None
    next_ep_id = (episodes[-1].ep_id + 1) if episodes else 1
    seen_basenames: dict[str, dict[str, str]] = {}
    prefix_bytes_at_cp = 0
    checkpoint_sha = ""
    history = hashlib.sha256()

    def _ep_file_label(path_str: str) -> str:
        base = os.path.basename(path_str)
        pkey = norm_path_key(path_str)
        s = seen_basenames.setdefault(base.lower(), {})
        s[pkey] = path_str
        return short_display_name(path_str, include_parent=(len(s) > 1))

    def _ensure_ep(step_s: int, default_title: str = '"[Post-Checkpoint Continuation]"') -> EpisodeSummary:
        nonlocal cur_ep, next_ep_id
        if cur_ep is None:
            cur_ep = EpisodeSummary(next_ep_id, step_s, step_s, default_title, 55)
            next_ep_id += 1
        elif is_subagent and (step_s - cur_ep.start_step) >= 20:
            _flush_ep(step_s - 1)
            cur_ep = EpisodeSummary(next_ep_id, step_s, step_s, f'"[Worker Phase · Steps {step_s}+]"', 55)
            next_ep_id += 1
        cur_ep.end_step = max(cur_ep.end_step, step_s)
        return cur_ep

    def _flush_ep(end_s: int) -> None:
        nonlocal cur_ep
        if cur_ep is not None:
            cur_ep.end_step = max(cur_ep.start_step, end_s)
            cur_ep.importance = min(100, cur_ep.importance)
            episodes.append(cur_ep)
            cur_ep = None

    fork_stamps = prior["fork_stamps"] if prior else []
    fork_incomplete = segments[0]["min_step"] > 0
    fork_history = hashlib.sha256()
    for seg_idx, seg in enumerate(segments):
        results = _PendingTools()
        seg_path = Path(seg["path"])
        seg_min = max(int(seg["min_step"]), sealed_step + 1)
        seg_max = min(int(seg["max_step"]), target_cp - 1)
        is_last_seg = seg_idx == len(segments) - 1
        is_ancestor_seg = not is_last_seg
        if (seg_min > seg_max and not is_last_seg) or not seg_path.is_file():
            continue
        if is_ancestor_seg:
            fork_history.update(_fork_segment_key(seg))
            inherited_prefix = hashlib.sha256()
        if seg_idx > 0 and int(seg["min_step"]) > sealed_step:
            _flush_ep(seg_min - 1)
            fork_banner = f"--- [/fork branch {str(segments[seg_idx - 1]['cid'])[:8]} -> {str(seg['cid'])[:8]} @ step {seg['min_step']}] ---"
            user_messages.append((int(seg["min_step"]), fork_banner, True))
            dialogue_raw.append((int(seg["min_step"]), "fork", fork_banner, fork_banner))
            episodes.append(EpisodeSummary(next_ep_id, int(seg["min_step"]), int(seg["min_step"]), "", 60, fork_note=fork_banner))
            next_ep_id += 1

        with open(seg_path, "rb") as fb:
            for raw_line in fb:
                if is_ancestor_seg:
                    inherited_prefix.update(raw_line)
                if not raw_line.strip():
                    continue
                line = raw_line.decode("utf-8", errors="replace")
                obj = _parse_archive_step(line, results)
                if obj is None:
                    continue
                step_idx = obj["step_index"]
                if is_last_seg and step_idx == target_cp and obj.get("type") == "CHECKPOINT":
                    # Include skipped malformed lines in the raw prefix so that repairing
                    # one invalidates the snapshot, without losing the valid checkpoint.
                    prefix_bytes_at_cp = fb.tell() - len(raw_line)
                    checkpoint_sha = hashlib.sha256(_canonical_step(obj)).hexdigest()
                    break
                if is_last_seg and step_idx <= seg_max:
                    history.update(_canonical_step(obj))
                if step_idx < seg_min:
                    continue
                if step_idx > seg_max:
                    break
                if is_ancestor_seg:
                    fork_history.update(_canonical_step(obj))
                    if step_idx == seg_max:
                        fork_stamps.append([seg, fb.tell(), inherited_prefix.hexdigest()])
                stype = obj.get("type")
                tcs = _planner_calls(obj.get("tool_calls")) if stype == "PLANNER_RESPONSE" else None
                matched = _observe_tool_step(results, obj, tcs)
                if stype == "USER_INPUT":
                    utext = extract_user_text(str(obj.get("content") or ""))
                    if utext:
                        _flush_ep(step_idx - 1)
                        title_snip = norm_ws_text(utext)[:72]
                        cur_ep = EpisodeSummary(next_ep_id, step_idx, step_idx, f'"{title_snip}"', 50)
                        next_ep_id += 1
                        user_messages.append((step_idx, utext, is_ancestor_seg))
                        dialogue_raw.append((step_idx, "user", f"[Step {step_idx} | User]:\n{utext}", utext))
                    pending_tools.clear()
                elif stype == "PLANNER_RESPONSE":
                    _ensure_ep(step_idx)
                    if tcs:
                        sig = summarize_tool_calls(tcs)
                        pending_tools.append(sig)
                        for tc in tcs:
                            tname = str(tc.get("name") or "")
                            args = tc.get("args") or {}
                            if tname == "invoke_subagent":
                                if cur_ep is not None:
                                    cur_ep.importance += 15
                            elif tname == "swarm":
                                act = str(args.get("action") or "")
                                if act == "add":
                                    worker_id = _pending_swarm_add(subagents, args, step_idx)
                                    if cur_ep is not None:
                                        cur_ep.importance += 15
                                        cur_ep.subagents.append(worker_id)
                            elif tname in ("ask_question", "edit_file", "write_file", "send_message"):
                                continue  # update decisions and file metadata only after success
                            elif tname == "run_command":
                                cmd_str = str(args.get("CommandLine") or "")
                                if "git commit" in cmd_str and cur_ep is not None:
                                    cur_ep.importance += 20
                                for cpath in extract_cmd_file_paths(cmd_str, ws_dirs):
                                    pkey = norm_path_key(cpath)
                                    if is_brain_root_artifact(cpath):
                                        artifact_touches[pkey] = (cpath, step_idx)
                                    elif is_skill_or_spec(cpath):
                                        skill_touches[pkey] = (cpath, step_idx)
                                    elif pkey not in file_touches:
                                        file_touches[pkey] = FileTouch(
                                            path=cpath,
                                            last_step=step_idx,
                                            is_scratch=is_scratch_path(cpath),
                                            via_cmd=True,
                                            is_dep=is_dep_path(cpath),
                                        )
                            fpath = args.get("Path")
                            if isinstance(fpath, str):
                                fpath = fpath.strip().strip('"')
                            if isinstance(fpath, str) and is_abs_file_path(fpath):
                                norm_fpath = os.path.normpath(fpath) if os.name == "nt" else fpath
                                pkey = norm_path_key(norm_fpath)
                                flabel = _ep_file_label(norm_fpath)
                                if is_brain_root_artifact(norm_fpath):
                                    artifact_touches[pkey] = (norm_fpath, step_idx)
                                    if cur_ep is not None:
                                        cur_ep.importance += 15
                                elif is_skill_or_spec(norm_fpath):
                                    skill_touches[pkey] = (norm_fpath, step_idx)
                                elif tname == "read_file":
                                    ft = file_touches.get(pkey)
                                    if ft is None:
                                        ft = FileTouch(
                                            path=norm_fpath,
                                            last_step=step_idx,
                                            is_scratch=is_scratch_path(norm_fpath),
                                            is_dep=is_dep_path(norm_fpath),
                                        )
                                        file_touches[pkey] = ft
                                    ft.path = norm_fpath
                                    ft.last_step = step_idx
                                    ft.via_cmd = False
                                    if cur_ep is not None and flabel not in cur_ep.ref_files and flabel not in cur_ep.mod_files:
                                        cur_ep.ref_files.append(flabel)
                    mcontent = str(obj.get("content") or "").strip()
                    if mcontent:
                        tool_prefix = ""
                        if pending_tools:
                            joined_tools = " -> ".join(pending_tools[:6])
                            if len(pending_tools) > 6:
                                joined_tools += f" (+{len(pending_tools) - 6} steps)"
                            tool_prefix = f"  (Tools run: {joined_tools})\n"
                            pending_tools.clear()
                        dialogue_raw.append(
                            (step_idx, "assistant", f"[Step {step_idx} | Assistant]:\n{tool_prefix}{mcontent}", mcontent)
                        )
                elif stype == "GENERIC":
                    _ensure_ep(step_idx)
                    gcontent = str(obj.get("content") or "")
                    command = not results.read_only and _uses_command_header(matched)
                    status_str = _tool_status(gcontent, str(obj.get("status") or ""), command=command)
                    call_step, call_sig = -1, ""
                    if matched:
                        call_step, call = matched
                        call_sig = summarize_tool_calls([call])
                        before = len(decisions)
                        written = _record_confirmed_result(
                            call, call_step, step_idx, gcontent, decisions, file_touches, status_str)
                        if written:
                            key = norm_path_key(written)
                            if is_brain_root_artifact(written) or is_skill_or_spec(written):
                                touches = artifact_touches if is_brain_root_artifact(written) else skill_touches
                                if key not in touches or touches[key][1] <= call_step:
                                    touches[key] = (written, call_step)
                            elif cur_ep is not None:
                                cur_ep.importance += 25
                                label = _ep_file_label(written)
                                if label not in cur_ep.mod_files:
                                    cur_ep.mod_files.append(label)
                        if len(decisions) > before and cur_ep is not None:
                            cur_ep.importance += 20
                        spawn = _apply_agent_result(subagents, call, call_step, step_idx, gcontent, status_str)
                        if spawn and cur_ep is not None:
                            cur_ep.subagents.append(f"{spawn.role}({spawn.cid[:8]})")
                    if status_str == "ERROR" and cur_ep is not None:
                        cur_ep.importance += 20
                        cur_ep.error_steps.append(step_idx)
                    recent = is_last_seg and step_idx >= max(seg_min, target_cp - 10)
                    _record_tool_arc(
                        call_step, step_idx, call_sig, status_str, gcontent, command, open_bg_tasks, recent_tool_arcs,
                        include_result=recent, read_only=results.read_only,
                    )
                elif stype == "SYSTEM_MESSAGE":
                    scontent = str(obj.get("content") or "")
                    if is_recall_system_msg(scontent) or is_nudge_system_msg(scontent):
                        continue
                    outer = parse_outer_system_message(scontent)
                    sender_id, reply_body = outer if outer else ("", "")
                    reply_body = reply_body.strip()
                    if _close_background_tasks(sender_id, reply_body, str(obj.get("status") or ""), step_idx,
                                               open_bg_tasks, recent_tool_arcs, subagents):
                        continue
                    sender_key = sender_id.lower()
                    if (sender_key in {cur_cid.lower(), str(seg["cid"]).lower(), "system"}
                            or reply_body.startswith("[swarm] new board message")):
                        continue
                    # Explicit parent evidence applies only to this branch.
                    # Never guess between conflicting senders. Older hosts may
                    # provide only an unwrapped assignment near startup.
                    brief = ""
                    if is_subagent and is_last_seg:
                        if parent_ids:
                            if parent_ids == (sender_key,):
                                brief = reply_body
                        elif not parent_brief_captured and step_idx <= 4:
                            if SUBAGENT_ID_RE.fullmatch(sender_id):
                                brief = reply_body
                            elif not outer and obj.get("source") != "SYSTEM":
                                brief = re.sub(r"\s*</SYSTEM_MESSAGE>\s*\Z", "", strip_system_wrapper(scontent)).strip()
                    if brief and not brief.startswith(("[Notice]", "[Message]", "[swarm] new board message")):
                        parent_brief_captured = True
                        _flush_ep(step_idx - 1)
                        title_snip = norm_ws_text(brief)[:72]
                        cur_ep = EpisodeSummary(next_ep_id, step_idx, step_idx, f'"{title_snip}"', 70)
                        next_ep_id += 1
                        user_messages.append((step_idx, f"[Parent Agent Brief] {brief}", False))
                        dialogue_raw.append((step_idx, "user", f"[Step {step_idx} | Parent Agent]:\n{brief}", brief))
                    elif SUBAGENT_ID_RE.fullmatch(sender_id) and sender_key not in parent_ids:
                        rec = subagents.get(sender_key)
                        if rec is None:
                            rec = SubagentRecord(
                                cid=sender_id, role="subagent", subagent_type="agent",
                                spawn_step=step_idx, last_step=step_idx,
                            )
                            subagents[sender_key] = rec
                        rec.last_step = step_idx
                        rec.status = f"Completed/Replied @ step {step_idx}"
                        rec.reply_excerpt = reply_body
                        rec.is_running = False

    _flush_ep(target_cp - 1)
    _disambiguate_episode_names(episodes, seen_basenames)
    outstanding = results.outstanding()
    if outstanding:
        # Dialogue summaries include closed calls. Only unmatched slots are in flight.
        tline = f"[Pre-Compaction In-Progress Tools]: {summarize_tool_calls(outstanding)}"
        dialogue_raw.append((target_cp - 1, "tools", tline, tline))

    # Build immutable structured checkpoint capture BEFORE formatting model view (LoopX Capture-First rule).
    file_meta_cache: dict[str, dict[str, Any]] = {}
    capture_files: list[dict[str, Any]] = []
    for fkey, ft in sorted(file_touches.items(), key=lambda kv: (kv[1].modified, kv[1].last_step), reverse=True):
        meta = inspect_file_meta(ft) if is_eligible_text_file(ft.path, allow_dep=ft.is_dep and not ft.via_cmd) else None
        if meta is not None:
            file_meta_cache[fkey] = meta
        rec_f = ft.to_dict()
        if meta is not None:
            rec_f["total_lines"] = meta["total_lines"]
            rec_f["bytes"] = meta["bytes"]
            rec_f["sha256"] = meta["sha256"]
            rec_f["read_ranges"] = [list(r) for r in meta["read_ranges"]]
            rec_f["unread_ranges"] = [list(r) for r in meta["unread_ranges"]]
        capture_files.append(rec_f)

    brain_arts = discover_brain_artifacts(segments, artifact_touches)
    sorted_skills = sorted(skill_touches.values(), key=lambda x: x[1], reverse=True)

    capture_artifacts: list[dict[str, Any]] = []
    for apath, astep in brain_arts:
        try:
            raw_a = Path(apath).read_bytes()
            capture_artifacts.append({
                "path": apath, "last_step": astep, "bytes": len(raw_a),
                "sha256": hashlib.sha256(raw_a).hexdigest()[:12],
            })
        except OSError:
            continue

    capture_skills: list[dict[str, Any]] = []
    seen_cap_skills: set[str] = set()
    for spath, sstep in sorted_skills:
        if not is_eligible_text_file(spath):
            continue
        try:
            raw_b = Path(spath).read_bytes()
            raw_s = raw_b.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        sid, ssha = extract_skill_identity(spath, raw_s)
        if sid in seen_cap_skills or ssha in seen_cap_skills:
            continue
        seen_cap_skills.add(sid)
        seen_cap_skills.add(ssha)
        capture_skills.append({
            "path": spath, "skill_id": sid, "last_step": sstep, "bytes": len(raw_b),
            "sha256": ssha[:12], "outline": extract_markdown_outline(raw_s),
        })

    recent_tool_arcs = _recent_closed_arcs(recent_tool_arcs, target_cp)
    capture_tool_arcs = _capture_arcs(recent_tool_arcs, open_bg_tasks)
    # Expiring ordinary results can expose a background completion that did
    # not fit in this snapshot. Replay instead of silently dropping it later.
    replay_background = (any(a["task_id"] for a in recent_tool_arcs[:-8])
                         and any(not a["task_id"] for a in recent_tool_arcs[-8:]))

    prefix_sha = _prefix_digest_up_to(full_path, prefix_bytes_at_cp, target_cp, checkpoint_sha)
    if not prefix_sha or len(fork_stamps) != len(resolved_ancestors):
        return None
    fork_sha = (prior["doc"]["meta"]["fork_sha256"] if prior and resolved_ancestors
                else fork_history.hexdigest())
    capture_doc: dict[str, Any] = {
        "schema_version": CAPTURE_SCHEMA_VERSION,
        "meta": {
            "conversation_id": cur_cid,
            "checkpoint": target_cp,
            "is_subagent": is_subagent,
            "parent_ids": list(parent_ids),
            "profile": active_profile,
            "fork_lineage": segments,
            **({"fork_sha256": fork_sha} if resolved_ancestors else {}),
            **({"fork_incomplete": True} if fork_incomplete else {}),
            "transcript_path": str(full_path),
            "transcript_prefix_bytes": prefix_bytes_at_cp,
            "transcript_prefix_sha256": prefix_sha,
            "history_sha256": history.hexdigest(),
            "checkpoint_sha256": checkpoint_sha,
            "result_matching_revision": 5,
            "replay_background": replay_background,
            "pending_results": results.requires_replay(),
            "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        },
        "user_requests": [
            {
                "index": idx + 1, "step": s, "is_ancestor": is_anc,
                "native_covered": is_covered_by_native_cp(txt, native_cp_users),
                "text": txt,
            }
            for idx, (s, txt, is_anc) in enumerate(user_messages)
        ],
        "decisions": decisions[-12:],
        "subagents": [sb.to_dict() for sb in sorted(subagents.values(), key=lambda r: r.last_step, reverse=True)],
        "tool_arcs": capture_tool_arcs,
        "files": capture_files,
        "artifacts": capture_artifacts,
        "skills": capture_skills,
        "episodes": [ep.to_dict() for ep in episodes],
    }

    cap_path: Path | None = None
    cap_sha = hashlib.sha256(
        (json.dumps(capture_doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    ).hexdigest()
    if write_capture:
        cap_path, cap_sha = _write_immutable_capture(full_path, target_cp, capture_doc)

    # Pre-compute Section 4 kept_turns FIRST so Section 1 can apply same-response exact dedup (context_ref)!
    recent_verbatim_cap = int(pcfg["recent_verbatim_turns"])
    dialogue_budget = int(pcfg["dialogue_total_bytes"])
    recent_turn_cap_b = int(pcfg.get("recent_turn_max_bytes", RECENT_TURN_MAX_BYTES))
    older_turn_cap_b = int(pcfg.get("older_turn_max_bytes", OLDER_TURN_MAX_BYTES))
    max_dialogue_turns = int(pcfg.get("max_dialogue_turns", 40))
    kept_turns: list[tuple[int, str]] = []
    verbatim_user_steps_in_sec4: set[int] = set()
    used_turns_b = 0
    for rev_idx, (s_idx, role, entry, raw_t) in enumerate(reversed(dialogue_raw)):
        if (rev_idx > 0 and role == "assistant" and "(Tools run:" not in entry
                and len(raw_t) <= 260 and not any(FENCE_LINE_RE.match(ln) for ln in raw_t.splitlines())):
            substantive = strip_wait_filler(raw_t)
            if not substantive:
                continue
            if substantive != raw_t:
                entry = f"[Step {s_idx} | Assistant]:\n{substantive}"
        if len(kept_turns) >= max_dialogue_turns:
            break
        is_recent = len(kept_turns) < recent_verbatim_cap
        if is_recent or role in ("user", "fork", "tools"):
            cap_b = recent_turn_cap_b if is_recent else 1_100
            clipped = _clip_dialogue_turn(entry, cap_b, 0.72, "...[turn clipped]...")
        else:
            clipped = _clip_dialogue_turn(entry, older_turn_cap_b, 0.68, "...[earlier report condensed]...")
        clipped = close_unbalanced_fences(downgrade_md_headings(clipped))
        c_bytes = utf8_len(clipped) + 2
        if used_turns_b + c_bytes > dialogue_budget and kept_turns:
            break
        kept_turns.append((s_idx, clipped))
        if role == "user" and clipped == entry and utf8_len(raw_t) >= IN_VIEW_DEDUP_MIN_BYTES:
            verbatim_user_steps_in_sec4.add(s_idx)
        used_turns_b += c_bytes
    kept_turns.reverse()

    # Section 1: Delta + Same-Response Deduplicated User Request (or Parent Assignment) Timeline
    real_user_indices = [idx for idx, (_, t, _) in enumerate(user_messages) if not t.startswith("--- [/fork branch ")]
    first_real_idx = real_user_indices[0] if real_user_indices else -1
    last_real_idx = real_user_indices[-1] if real_user_indices else -1

    real_user_count = 0
    user_lines: list[str] = []
    omitted_native_span: list[tuple[int, int]] = []
    in_view_dedup_count = 0

    def _flush_native_span() -> None:
        if not omitted_native_span:
            return
        native_hdr = "# Parent Agent Messages" if is_subagent else "# User Requests"
        if len(omitted_native_span) == 1:
            pnum, sidx = omitted_native_span[0]
            user_lines.append(f"- [#{pnum} @ step {sidx}]: *(verbatim in native `{native_hdr}` above)*")
        else:
            p1, s1 = omitted_native_span[0]
            p2, s2 = omitted_native_span[-1]
            user_lines.append(
                f"- [Prompts #{p1}..#{p2} @ steps {s1}..{s2}]: "
                f"*({len(omitted_native_span)} requests already preserved verbatim in native `{native_hdr}` above)*"
            )
        omitted_native_span.clear()

    for idx, (s, txt, is_anc) in enumerate(user_messages):
        if txt.startswith("--- [/fork branch "):
            _flush_native_span()
            user_lines.append(f"- {txt}")
            continue
        real_user_count += 1
        must_keep = is_anc or (idx == first_real_idx) or (idx == last_real_idx)
        if not must_keep and is_covered_by_native_cp(txt, native_cp_users):
            omitted_native_span.append((real_user_count, s))
        elif s in verbatim_user_steps_in_sec4 and not is_anc and idx != first_real_idx:
            # Same-response exact reference (LoopX context_ref): avoid repeating long prompt verbatim twice.
            _flush_native_span()
            in_view_dedup_count += 1
            head_hint = norm_ws_text(txt)[:72]
            user_lines.append(f'- [#{real_user_count} @ step {s}]: "{head_hint}..." *(verbatim in §4 Dialogue @ Step {s})*')
        else:
            _flush_native_span()
            user_lines.append(f"- [#{real_user_count} @ step {s}]: {txt}")
    _flush_native_span()

    sec1_title = "Parent Agent Assignment & Timeline" if is_subagent else "User Request Timeline"
    all_user_block = "\n".join(user_lines) if user_lines else "- *(No user prompts recorded before checkpoint)*"
    if utf8_len(all_user_block) > BUDGET_ALL_USER_BYTES and len(user_lines) > 6:
        head_part = "\n".join(user_lines[:4])
        tail_lines: list[str] = []
        used_b = utf8_len(head_part) + 120
        for ul in reversed(user_lines[4:]):
            ul_b = utf8_len(ul) + 1
            if used_b + ul_b > BUDGET_ALL_USER_BYTES and tail_lines:
                break
            if ul_b > BUDGET_ALL_USER_BYTES // 2:
                ul = clip_utf8_head_tail(ul, BUDGET_ALL_USER_BYTES // 2, 0.7, "...[prompt clipped]...")
                ul_b = utf8_len(ul) + 1
            tail_lines.append(ul)
            used_b += ul_b
        tail_lines.reverse()
        all_user_block = f"{head_part}\n- [... middle prompts condensed; use `--select /user_requests` for full list ...]\n" + "\n".join(tail_lines)

    # Optional Decisions sub-block (ask_question outcomes)
    decision_lines: list[str] = []
    used_dec_b = 0
    for dec in decisions[-MAX_DECISIONS:]:
        dline = f"- [Step {dec['call_step']}->{dec['res_step']}] Q: {dec['question']} -> A: {norm_ws_text(dec['answer'])[:260]}"
        db = utf8_len(dline) + 1
        if used_dec_b + db > BUDGET_DECISION_BYTES:
            break
        decision_lines.append(dline)
        used_dec_b += db

    # Section 2A: Active Subagents & Returned Conclusions
    subagent_blocks: list[str] = []
    used_sub_b = 0
    sorted_subs = sorted(subagents.values(), key=lambda r: r.last_step, reverse=True)[:MAX_SUBAGENTS]
    for sub_idx, srec in enumerate(sorted_subs):
        rem_b = BUDGET_SUBAGENT_BYTES - used_sub_b
        if rem_b < 280:
            break
        cap_b = min(BUDGET_SINGLE_SUBAGENT_BYTES, rem_b - 100)
        body = srec.reply_excerpt if srec.reply_excerpt else f"Task brief: {srec.prompt_head}"
        clipped_body = clip_utf8_head_tail(body, cap_b, 0.65, "... [subagent report middle omitted; use `--select /subagents/{idx}`] ...".replace("{idx}", str(sub_idx)))
        blk = (
            f"#### [Subagent `{srec.cid}` | {srec.role} ({srec.subagent_type}) | {srec.status} | ref `/subagents/{sub_idx}`]\n"
            f"{clipped_body}"
        )
        subagent_blocks.append(blk)
        used_sub_b += utf8_len(blk) + 2

    # Section 2B: Immediate Pre-Compaction Closed Tool Arcs (call signature + exit code + output)
    tool_snap_blocks: list[str] = []
    used_snap_b = 0
    for arc in reversed(recent_tool_arcs[-3:]):
        rem_b = BUDGET_TOOL_SNAPSHOT_BYTES - used_snap_b
        if rem_b < 320:
            break
        cstep, gstep, csig, gstatus = arc["call_step"], arc["res_step"], arc["sig"], arc["status"]
        exit_code = arc["exit_code"]
        cleaned = clip_utf8_head_tail(
            arc["output"], min(BUDGET_SINGLE_TOOL_BYTES, rem_b - 120),
            head_ratio=0.35, marker="... [tool output middle omitted] ...",
        )
        if cleaned or gstatus == "ERROR":
            st_parts = []
            if gstatus and gstatus != "DONE":
                st_parts.append(gstatus)
            if exit_code:
                st_parts.append(f"exit={exit_code}")
            st_tag = f" ({', '.join(st_parts)})" if st_parts else ""
            step_span = f"{cstep}->{gstep}" if cstep >= 0 else str(gstep)
            sig_note = f" `{csig}`" if csig else ""
            blk = f"#### [Tool Arc @ steps {step_span}{st_tag}]{sig_note}\n{wrap_code_block(cleaned)}"
            tool_snap_blocks.append(blk)
            used_snap_b += utf8_len(blk) + 2
    tool_snap_blocks.reverse()

    # Section 2C: Range-Aware Active Workspace Files + Unread File Coverage Map (LoopX Progressive + Shrink Guard)
    exclude_non_code = set(skill_touches.keys()) | set(artifact_touches.keys())
    all_mod_touches = _select_file_touches(file_touches, exclude_non_code, int(pcfg["max_mod_files"]), modified_only=True)
    mod_touches = [ft for ft in all_mod_touches if (target_cp - ft.last_modified_step) <= STALE_MOD_FILE_STEP_GAP]
    stale_mod_touches = [ft for ft in all_mod_touches if (target_cp - ft.last_modified_step) > STALE_MOD_FILE_STEP_GAP]
    used_file_keys = exclude_non_code | {norm_path_key(ft.path) for ft in all_mod_touches}
    ref_candidates = _select_file_touches(file_touches, used_file_keys, max(8, int(pcfg["max_ref_files"]) + 4), modified_only=False)

    inline_refs: list[FileTouch] = []
    indexed_ref_lines: list[str] = []
    files_budget = int(pcfg["files_total_bytes"])
    single_file_cap = int(pcfg["single_file_bytes"])

    for ft in stale_mod_touches:
        fkey = norm_path_key(ft.path)
        meta = file_meta_cache.get(fkey) or inspect_file_meta(ft)
        if meta is None:
            continue
        file_meta_cache[fkey] = meta
        indexed_ref_lines.append(
            f"- [Mod @ step {ft.last_modified_step} | {meta['total_lines']} lines | sha256:{meta['sha256']}] "
            f"`{ft.path}` | read: [{format_intervals(meta['read_ranges'], empty='')}] | unread: [{format_intervals(meta['unread_ranges'])}]"
        )

    for ft in ref_candidates:
        fkey = norm_path_key(ft.path)
        meta = file_meta_cache.get(fkey) or inspect_file_meta(ft)
        if meta is None:
            continue
        file_meta_cache[fkey] = meta
        is_large_ref = (meta["total_lines"] > LARGE_REF_FILE_LINES) or (meta["bytes"] > LARGE_REF_FILE_BYTES)
        is_stale_ref = (target_cp - ft.last_step) > STALE_REF_STEP_GAP
        should_index = (
            bool(pcfg["index_all_ref_files"])
            or (bool(pcfg["index_large_ref_files"]) and (is_large_ref or is_stale_ref))
            or len(inline_refs) >= int(pcfg["max_ref_files"])
        )
        if should_index:
            read_s = format_intervals(meta["read_ranges"])
            unread_s = format_intervals(meta["unread_ranges"])
            dep_tag = " · dep" if ft.is_dep else (" · cmd" if ft.via_cmd else "")
            indexed_ref_lines.append(
                f"- [Ref{dep_tag} @ step {ft.last_step} | {meta['total_lines']} lines | sha256:{meta['sha256']}] "
                f"`{ft.path}` | read: [{read_s}] | unread: [{unread_s}]"
            )
        else:
            inline_refs.append(ft)

    # Also add any remaining touched files not already shown inline into the Coverage Map (up to budget).
    shown_keys = {norm_path_key(ft.path) for ft in (*all_mod_touches, *inline_refs)} | {
        norm_path_key(ft.path) for ft in ref_candidates
    }
    for fkey, ft in sorted(file_touches.items(), key=lambda kv: kv[1].last_step, reverse=True):
        if fkey in exclude_non_code or fkey in shown_keys:
            continue
        meta = file_meta_cache.get(fkey)
        if meta is None:
            continue
        role_t = "Mod" if ft.modified else "Ref"
        touch_step = ft.last_modified_step if ft.modified else ft.last_step
        read_s = format_intervals(meta["read_ranges"], empty="" if ft.modified else "none")
        unread_s = format_intervals(meta["unread_ranges"])
        indexed_ref_lines.append(
            f"- [{role_t} @ step {touch_step} | {meta['total_lines']} lines | sha256:{meta['sha256']}] "
            f"`{ft.path}` | read: [{read_s}] | unread: [{unread_s}]"
        )
        if len(indexed_ref_lines) >= 16:
            break

    file_blocks: list[str] = []
    used_files_b = 0
    for role_label, items in (("Modified", mod_touches), ("Referenced", inline_refs)):
        for ft in items:
            touch_step = ft.last_modified_step if ft.modified else ft.last_step
            rem_b = files_budget - used_files_b
            if rem_b < 800:
                meta = file_meta_cache.get(norm_path_key(ft.path))
                if meta is not None:
                    indexed_ref_lines.append(
                        f"- [{role_label[:3]} @ step {touch_step} | {meta['total_lines']} lines | sha256:{meta['sha256']}] "
                        f"`{ft.path}` | read: [{format_intervals(meta['read_ranges'], empty='' if ft.modified else 'none')}] | unread: [{format_intervals(meta['unread_ranges'])}]"
                    )
                continue
            pre = file_meta_cache.get(norm_path_key(ft.path))
            excerpt, emeta = read_file_smart_with_meta(ft, min(single_file_cap, rem_b - 140), preloaded=pre)
            if excerpt and emeta:
                via_tag = " via cmd" if ft.via_cmd else (" dep" if ft.is_dep else "")
                rng_tag = "full" if emeta["full"] else f"lines {format_intervals(emeta['mounted_ranges'])}"
                hdr = f"### [{role_label}{via_tag} @ step {touch_step} | sha256:{emeta['sha256']} | {rng_tag} / {emeta['total_lines']}] `{ft.path}`"
                blk = f"{hdr}\n{wrap_code_block(excerpt)}"
                file_blocks.append(blk)
                used_files_b += utf8_len(blk) + 2

    # Trim file coverage map to budget
    kept_map_lines: list[str] = []
    used_map_b = 0
    for ml in indexed_ref_lines:
        mb = utf8_len(ml) + 1
        if used_map_b + mb > BUDGET_FILE_MAP_BYTES:
            kept_map_lines.append("- ... [additional files indexed in capture `/files`; run `--list /files`] ...")
            break
        kept_map_lines.append(ml)
        used_map_b += mb

    # Section 3: Reserve the active-skill slot before spending the rest of the shared budget.
    seen_doc_ids: set[str] = set()
    seen_doc_shas: set[str] = set()
    doc_blocks: list[str] = []
    indexed_skill_lines: list[str] = []
    used_docs_b = 0
    docs_budget = int(pcfg["artifacts_skills_bytes"])
    single_doc_cap = int(pcfg["single_skill_bytes"])
    active_skill_gap = int(pcfg.get("active_skill_step_gap", 0))
    max_active_inline_skills = int(pcfg.get("max_active_inline_skills", 0))
    active_inline_skills_used = 0

    def is_recent_skill(step: int) -> bool:
        return step >= 0 and 0 <= target_cp - step <= active_skill_gap

    recent_skills = []
    other_skills = []
    for path, step in sorted_skills:
        group = recent_skills if max_active_inline_skills and is_recent_skill(step) else other_skills
        group.append(("Skill/Spec", path, step))
    # Keep Brain artifacts ahead of other skills in the displayed section.
    brain_docs = [("Brain Artifact", path, step) for path, step in brain_arts]
    inline_artifacts: list[str] = []
    for kind_label, spath, sstep in (*recent_skills, *brain_docs, *other_skills):
        if not is_eligible_text_file(spath):
            continue
        try:
            raw_b = Path(spath).read_bytes()
            raw_doc = raw_b.decode("utf-8").replace("\r\n", "\n")
        except (OSError, UnicodeDecodeError):
            continue
        sid, ssha = extract_skill_identity(spath, raw_doc)
        if sid in seen_doc_ids or ssha in seen_doc_shas:
            continue
        seen_doc_ids.add(sid)
        seen_doc_shas.add(ssha)

        doc_bytes = len(raw_b)
        step_note = "active" if sstep < 0 else f"step {sstep}"
        outline_headings = int(pcfg.get("skill_outline_headings", 8))
        is_hot_active_skill = False
        # Apply LoopX Shrink Guard + Recency Filter for Skills/Specs (Brain Artifacts stay inline unless over budget)
        if kind_label == "Skill/Spec":
            skill_gap = target_cp - sstep
            is_distant = sstep >= 0 and skill_gap > 25
            is_stale_skill = sstep >= 0 and skill_gap > STALE_SKILL_STEP_GAP
            is_hot_active_skill = (
                bool(pcfg["index_all_skills"])
                and max_active_inline_skills > 0
                and active_inline_skills_used < max_active_inline_skills
                and is_recent_skill(sstep)
            )
            want_fold = (
                (bool(pcfg["index_all_skills"]) and not is_hot_active_skill)
                or is_stale_skill
                or (bool(pcfg["index_older_large_skills"]) and doc_bytes >= SKILL_INDEX_MIN_BYTES and is_distant)
            )
            outline = extract_markdown_outline(raw_doc, max_headings=outline_headings)
            idx_line = (
                f"- [Skill/Spec · {step_note} | {doc_bytes:,} B | sha256:{ssha[:12]}] `{spath}`"
                + (f" — {outline}" if outline else "")
            )
            # Shrink guard: stale skills fold whenever indexing saves any bytes; fresh skills obey SKILL_SHRINK_MIN_SAVINGS.
            if (is_stale_skill and doc_bytes > utf8_len(idx_line)) or (
                want_fold and (doc_bytes - utf8_len(idx_line) >= SKILL_SHRINK_MIN_SAVINGS)
            ):
                indexed_skill_lines.append(idx_line)
                continue

        rem_b = docs_budget - used_docs_b
        header = f"### [{kind_label} · {step_note} | sha256:{ssha[:12]}] `{spath}`"
        body_budget = min(single_doc_cap, rem_b - utf8_len(header) - 11)
        if rem_b < 700:
            outline = extract_markdown_outline(raw_doc, max_headings=outline_headings)
            indexed_skill_lines.append(
                f"- [{kind_label} · {step_note} | {doc_bytes:,} B | sha256:{ssha[:12]}] `{spath}`"
                + (f" — {outline}" if outline else "")
            )
            continue
        clipped_doc = clip_utf8_head_tail(
            raw_doc,
            body_budget,
            0.72,
            "... [document middle omitted; read_file for details] ...",
        )
        blk = f"{header}\n{wrap_code_block(clipped_doc)}"
        if utf8_len(blk) + 2 > rem_b:
            outline = extract_markdown_outline(raw_doc, max_headings=outline_headings)
            indexed_skill_lines.append(
                f"- [{kind_label} · {step_note} | {doc_bytes:,} B | sha256:{ssha[:12]}] `{spath}`"
                + (f" — {outline}" if outline else "")
            )
            continue
        (inline_artifacts if kind_label == "Brain Artifact" else doc_blocks).append(blk)
        used_docs_b += utf8_len(blk) + 2
        if kind_label == "Skill/Spec" and is_hot_active_skill:
            active_inline_skills_used += 1
    doc_blocks = inline_artifacts + doc_blocks

    # Trim skill index lines to profile budget (sorted_skills is already newest-first)
    skill_idx_budget = int(pcfg.get("skill_index_bytes", 4_800))
    kept_skill_idx: list[str] = []
    used_skill_idx_b = 0
    for sl in indexed_skill_lines:
        sb = utf8_len(sl) + 1
        if used_skill_idx_b + sb > skill_idx_budget and kept_skill_idx:
            kept_skill_idx.append("- ... [additional skills indexed in capture `/skills`; run `--list /skills`] ...")
            break
        kept_skill_idx.append(sl)
        used_skill_idx_b += sb
    indexed_skill_lines = kept_skill_idx

    # Tier 3 Episode Directory Stubs for earlier episodes not fully covered by verbatim Tier 1
    if len(kept_turns) < recent_verbatim_cap and is_subagent and len(episodes) > 1:
        # Sparse worker dialogue does not describe the intervening tool-only phases.
        verbatim_cutoff = target_cp
    elif kept_turns:
        verbatim_cutoff = kept_turns[-min(len(kept_turns), recent_verbatim_cap)][0]
    else:
        verbatim_cutoff = target_cp
    ep_budget = int(pcfg.get("episode_index_bytes", BUDGET_EPISODE_INDEX_BYTES))
    stub_lines: list[str] = []
    used_stub_b = 0
    trimmed_early_eps = False
    for ep in reversed(episodes):
        if ep.start_step >= verbatim_cutoff and not ep.fork_note:
            continue
        stub = ep.render_stub()
        sb = utf8_len(stub) + 1
        if used_stub_b + sb > ep_budget - 200 and stub_lines:
            trimmed_early_eps = True
            break
        stub_lines.append(stub)
        used_stub_b += sb
    stub_lines.reverse()
    if trimmed_early_eps:
        stub_lines.insert(0, "- ... [earliest episode stubs trimmed; run `--list /episodes` for complete TOC] ...")

    cli_prefix = render_cli_prefix()
    cap_tag = f" | capture_sha256={cap_sha[:12]}"
    recall_cli_card = (
        "**ON-DEMAND LOSSLESS RECALL CLI (Zero Resident Schema Overhead · Spans `/fork` Ancestors)**:\n"
        f"- Inspect TOC / directory: `{cli_prefix} --cid {cur_cid} --list --depth 2`\n"
        f"- Batch select capture fields: `{cli_prefix} --cid {cur_cid} --select /subagents/0 --select /files`\n"
        f"- Batch expand step ranges: `{cli_prefix} --cid {cur_cid} --expand START-END,STEP2`\n"
        f"- Lossless byte-cursor step read: `{cli_prefix} --cid {cur_cid} --step N --offset 0 --page-bytes 12000`\n"
        f"- Filtered archive search: `{cli_prefix} --cid {cur_cid} --search \"KEYWORD\"`"
    )

    lineage_tag = ""
    if resolved_ancestors:
        chain_parts = [
            f"{str(seg['cid'])[:8]}({seg['min_step']}..{min(int(seg['max_step']), target_cp - 1)})"
            for seg in segments
            if int(seg["min_step"]) <= min(int(seg["max_step"]), target_cp - 1)
        ]
        lineage_tag = f" | fork_lineage={'->'.join(chain_parts)}"

    header_tag = f"{MARKER_PREFIX} | checkpoint={target_cp} | profile={active_profile}{cap_tag}{lineage_tag}"
    pinned_opening = (
        "**HANDOFF & PROGRESSIVE READING PROTOCOL**:\n"
        "1. `<CONTEXT_SUMMARY>` above is a lossy summary. The structured checkpoint snapshot (`"
        + (cap_path.name if cap_path else "in-memory")
        + f"`, `sha256:{cap_sha[:12]}`) holds the request timeline, decisions, subagent summaries, up to 8 recent closed tool arcs with 8,000 B of output each, open background tasks, file/skill metadata and outlines, and the episode directory.\n"
        "2. Inline file excerpts in §2 show **live disk state with exact line numbers & `sha256`** — **do NOT re-run `read_file` on already-mounted line ranges** unless the file changed.\n"
        "3. Large read-only files appear in the **File Coverage Map** with `read` / `unread` line intervals — continue reading unread ranges directly without re-scanning read prefixes.\n"
        "4. Completed `Tool Arcs`, `Decisions`, and `Subagent` reports in §2 already finished before compaction — build on them directly.\n"
        "5. Use `--list` / `--select` for the structured snapshot, and `--step` / `--expand` / `--search` for `transcript_full.jsonl` raw history (use `--step N --offset B` to page through a multi-KB stack trace losslessly). Use `read_file` on live disk for workspace file or skill bodies.\n\n"
        + recall_cli_card
    )

    ordered_sections: list[str] = [
        f"## 1. {sec1_title} ({real_user_count} total; native-covered & in-view duplicates folded)\n{all_user_block}",
    ]
    if decision_lines:
        ordered_sections.append("### Confirmed User Decisions (`ask_question`)\n" + "\n".join(decision_lines))

    if subagent_blocks or tool_snap_blocks or file_blocks or kept_map_lines:
        sec2_parts = ["## 2. Live Tool State, Subagent Conclusions & Active Workspace Files"]
        if subagent_blocks:
            sec2_parts.append("### Active / Recently Completed Subagents\n" + "\n\n".join(subagent_blocks))
        if tool_snap_blocks:
            sec2_parts.append("### Pre-Compaction Closed Tool Arcs\n" + "\n\n".join(tool_snap_blocks))
        if file_blocks:
            sec2_parts.append("\n\n".join(file_blocks))
        if kept_map_lines:
            sec2_parts.append(
                "### Unread / Reference File Coverage Map (Read Directly by Line Range)\n"
                + "\n".join(kept_map_lines)
            )
        ordered_sections.append("\n\n".join(sec2_parts))

    if doc_blocks or indexed_skill_lines:
        sec3_parts = ["## 3. Brain Artifacts & Active Skills/Specs (Deduplicated)"]
        if doc_blocks:
            sec3_parts.append("\n\n".join(doc_blocks))
        if indexed_skill_lines:
            sec3_parts.append(
                "### Indexed Skills/Specs (Unread Tail — `read_file` on Demand)\n"
                + "\n".join(indexed_skill_lines)
            )
        ordered_sections.append("\n\n".join(sec3_parts))

    sec4_parts = ["## 4. Episode Index & Pre-Compaction Dialogue"]
    if stub_lines:
        sec4_parts.append(f"### Earlier Episode Compartments ({len(stub_lines)} indexed)\n" + "\n".join(stub_lines))
    if kept_turns:
        sec4_parts.append(
            f"### Pre-Compaction Dialogue ({len(kept_turns)} entries: recent verbatim, mid-term condensed)\n\n"
            + "\n\n".join(text for _, text in kept_turns)
        )
    ordered_sections.append("\n\n".join(sec4_parts))

    step_chunks = pack_inject_steps(
        header_tag, ordered_sections, MAX_STEP_UTF8_BYTES, pinned_opening=pinned_opening
    )
    full_msg = "\n\n".join(step_chunks)
    total_utf8 = sum(utf8_len(c) for c in step_chunks)

    # Immutable capture reference replaces lossy sealed_cache truncation for future compactions.
    new_sealed_cache: dict[str, Any] = {
        "up_to_step": target_cp - 1,
        "is_subagent": is_subagent,
        "lineage_len": len(segments),
        **({"fork_sha256": fork_sha, "fork_stamps": fork_stamps,
            "fork_hints": _fork_hints_stamp(full_path)} if resolved_ancestors else {}),
        **({"fork_incomplete": True} if fork_incomplete else {}),
        "capture_path": str(cap_path) if cap_path else "",
        "capture_sha256": cap_sha,
        "prefix_bytes": prefix_bytes_at_cp,
        "prefix_sha256": prefix_sha,
        "checkpoint_sha256": checkpoint_sha,
        "history_sha256": history.hexdigest(),
    }

    if is_subagent:
        # The role has its own lifetime: later cards can be replaced, pruned or
        # unreadable without revoking the original, still-verifiable assignment.
        source = inherited if inherited and inherited.get("checkpoint_sha256") else capture_doc["meta"]
        new_sealed_cache["worker_anchor"] = {k: source[k] for k in (
            "conversation_id", "checkpoint", "parent_ids", "history_sha256", "checkpoint_sha256",
            "transcript_prefix_bytes", "transcript_prefix_sha256",
        )}

    return full_msg, {
        "checkpoint": target_cp,
        "already_delivered": is_already_done,
        "profile": active_profile,
        "is_subagent": is_subagent,
        "fork_hops": len(resolved_ancestors),
        "user_msgs": real_user_count,
        "native_cp_users": len(native_cp_users),
        "in_view_dedup": in_view_dedup_count,
        "decisions": len(decision_lines),
        "subagents": len(subagent_blocks),
        "tool_snaps": len(tool_snap_blocks),
        "brain_artifacts": len(brain_arts),
        "docs_and_skills": len(doc_blocks),
        "indexed_skills": len(indexed_skill_lines),
        "files": len(file_blocks),
        "indexed_files": len(kept_map_lines),
        "episodes": len(episodes),
        "kept_turns": len(kept_turns),
        "inject_steps": len(step_chunks),
        "step_bytes": [utf8_len(c) for c in step_chunks],
        "chunks": step_chunks,
        "capture_path": str(cap_path) if cap_path else "",
        "capture_sha256": cap_sha,
        "sealed_cache": new_sealed_cache,
        "chars": len(full_msg),
        "utf8_bytes": total_utf8,
        "est_tokens": total_utf8 // 4,
    }


def _parse_archive_step(line: str, pending: _PendingTools | None = None) -> dict[str, Any] | None:
    try:
        obj = json.loads(line)
    except (ValueError, RecursionError):  # Includes the interpreter's integer conversion limit.
        obj = None
    index = obj.get("step_index") if isinstance(obj, dict) else None
    if type(index) is int and index >= 0:
        return obj
    if pending is not None and line.strip():
        pending.break_alignment()
    return None


def _iter_full_lineage_steps(full_path: Path) -> tuple[str, list[dict[str, Any]]]:
    cur_cid = infer_cid_from_transcript_path(full_path)
    first_info = read_first_step_info(full_path)
    cur_first = first_info[0] if first_info is not None else 0
    anc = resolve_fork_ancestors(full_path)
    segs = [*anc, {"cid": cur_cid, "path": str(full_path), "min_step": cur_first, "max_step": 10**9}]
    return cur_cid, segs


def _find_or_synthesize_capture(full_path: Path, expected_sha256: str | None = None) -> tuple[dict[str, Any], str, Path | None]:
    """Load latest verified immutable capture next to transcript, or synthesize an in-memory view."""
    captures = sorted(
        full_path.parent.glob("recall_capture_cp*.json"),
        key=_capture_sort_key,
        reverse=True,
    )
    if not expected_sha256 and len(captures) > 1:
        # Publication can precede the state commit, and numbering can rewind.
        if full_path.name == "transcript_full.jsonl":
            checkpoints, _, _ = _locate_checkpoint_and_guard(full_path, None)
            # A newer checkpoint may not have a snapshot yet. Publication order
            # in the transcript, not file mtime or checkpoint magnitude, wins.
            retained = set(captures)
            current = next((cp for cp in reversed(checkpoints)
                            if _capture_path_for_cp(full_path, cp) in retained), None)
        else:
            state, _ = _read_hook_state(full_path.with_name("recall_state.json"))
            current = state.get("last_rehydrated_checkpoint")
        if current is not None:
            active = _capture_path_for_cp(full_path, current)
            if active in captures:
                captures = [active]
    for capture in captures if expected_sha256 else captures[:1]:
        try:
            doc, actual_sha = _load_verified_capture(capture, expected_sha256=expected_sha256)
        except (OSError, ValueError):
            if not expected_sha256:
                raise
            continue
        meta = doc.get("meta") or {}
        prefix_bytes = meta.get("transcript_prefix_bytes")
        # A legacy capture without fork evidence remains readable, but is
        # never trusted to skip replay of ancestors on a later compaction.
        if (meta.get("fork_sha256") or meta.get("fork_incomplete")) and not _fork_matches(full_path, meta):
            if expected_sha256:
                raise ValueError("Pinned capture belongs to a different fork revision")
            break
        # Only compare against the full log, not a compact-only CLI fallback.
        if (full_path.name == "transcript_full.jsonl" and type(prefix_bytes) is int
                and meta.get("transcript_prefix_sha256")
                and _prefix_digest_up_to(full_path, prefix_bytes, meta.get("checkpoint"),
                                         meta.get("checkpoint_sha256")) != meta["transcript_prefix_sha256"]):
            if expected_sha256:
                raise ValueError("Pinned capture belongs to a different transcript revision")
            break  # No valid current snapshot: synthesize from the rewritten history.
        return doc, actual_sha, capture
    if captures and expected_sha256:
        raise ValueError(f"Capture digest mismatch: no retained capture matches {expected_sha256[:12]}...")

    # No saved capture yet (e.g. session without checkpoint or before v4): build in-memory view.
    cur_cid, segs = _iter_full_lineage_steps(full_path)
    user_requests: list[dict[str, Any]] = []
    episodes: list[dict[str, Any]] = []
    files_map: dict[str, FileTouch] = {}
    decisions: list[dict[str, Any]] = []
    subagents_map: dict[str, SubagentRecord] = {}
    tool_arcs: list[dict[str, Any]] = []
    ordinary: deque[dict[str, Any]] = deque(maxlen=8)
    boundary = 0
    open_bg_tasks: dict[str, dict[str, Any]] = {}
    cur_ep: EpisodeSummary | None = None
    next_ep = 1

    for seg in segs:
        sp = Path(seg["path"])
        if not sp.is_file():
            continue
        results = _PendingTools()
        smin, smax = int(seg["min_step"]), int(seg["max_step"])
        is_anc = seg["cid"] != cur_cid
        with open(sp, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                obj = _parse_archive_step(line, results)
                if obj is None:
                    continue
                sidx = obj["step_index"]
                if sidx < smin:
                    continue
                if sidx > smax:
                    break
                stype = obj.get("type")
                boundary = sidx if stype == "CHECKPOINT" else sidx + 1
                tcs = _planner_calls(obj.get("tool_calls")) if stype == "PLANNER_RESPONSE" else None
                matched = _observe_tool_step(results, obj, tcs)
                if stype == "USER_INPUT":
                    ut = extract_user_text(str(obj.get("content") or ""))
                    if ut:
                        if cur_ep is not None:
                            cur_ep.end_step = max(cur_ep.start_step, sidx - 1)
                            episodes.append(cur_ep.to_dict())
                        cur_ep = EpisodeSummary(next_ep, sidx, sidx, f'"{norm_ws_text(ut)[:72]}"', 50)
                        next_ep += 1
                        user_requests.append({
                            "index": len(user_requests) + 1, "step": sidx,
                            "is_ancestor": is_anc, "native_covered": False, "text": ut,
                        })
                elif stype == "PLANNER_RESPONSE":
                    if tcs:
                        for tc in tcs:
                            tname = str(tc.get("name") or "")
                            args = tc.get("args") or {}
                            fp = args.get("Path")
                            if tname == "swarm" and args.get("action") == "add":
                                _pending_swarm_add(subagents_map, args, sidx)
                            if isinstance(fp, str) and is_abs_file_path(fp) and tname == "read_file":
                                pkey = norm_path_key(fp)
                                ft = files_map.setdefault(pkey, FileTouch(path=fp, last_step=sidx, is_dep=is_dep_path(fp)))
                                ft.last_step = sidx
                elif stype == "GENERIC":
                    content = str(obj.get("content") or "")
                    command = not results.read_only and _uses_command_header(matched)
                    status = _tool_status(content, str(obj.get("status") or ""), command=command)
                    call_step, call_sig = -1, ""
                    if matched:
                        call_step, call = matched
                        call_sig = summarize_tool_calls([call])
                        _record_confirmed_result(call, call_step, sidx, content, decisions, files_map, status)
                        _apply_agent_result(subagents_map, call, call_step, sidx, content, status)
                    _record_tool_arc(call_step, sidx, call_sig, status, content, command, open_bg_tasks,
                                     ordinary, include_result=not is_anc, read_only=results.read_only)
                elif stype == "SYSTEM_MESSAGE":
                    sc = str(obj.get("content") or "")
                    if is_recall_system_msg(sc) or is_nudge_system_msg(sc):
                        continue
                    outer = parse_outer_system_message(sc)
                    if outer and _close_background_tasks(outer[0], outer[1].strip(), str(obj.get("status") or ""),
                                                        sidx, open_bg_tasks, tool_arcs, subagents_map):
                        continue
                    if outer and SUBAGENT_ID_RE.fullmatch(outer[0]):
                        sid, body = outer
                        if (sid.lower() in {cur_cid.lower(), str(seg["cid"]).lower()}
                                or body.strip().startswith("[swarm] new board message")):
                            continue
                        rec = subagents_map.get(sid.lower())
                        if rec is None:
                            rec = SubagentRecord(cid=sid, role="subagent", subagent_type="agent",
                                                 spawn_step=sidx, last_step=sidx)
                            subagents_map[sid.lower()] = rec
                        rec.last_step = sidx
                        rec.status = f"Completed/Replied @ step {sidx}"
                        rec.reply_excerpt = body.strip()
                        rec.is_running = False
    if cur_ep is not None:
        episodes.append(cur_ep.to_dict())

    tool_arcs.extend(ordinary)
    tool_arcs = _recent_closed_arcs(tool_arcs, boundary)
    synth_doc: dict[str, Any] = {
        "schema_version": CAPTURE_SCHEMA_VERSION,
        "meta": {"conversation_id": cur_cid, "checkpoint": None, "fork_lineage": segs, "transcript_path": str(full_path)},
        "user_requests": user_requests,
        "decisions": decisions[-12:],
        "subagents": [sb.to_dict() for sb in subagents_map.values()],
        "tool_arcs": _capture_arcs(tool_arcs, open_bg_tasks),
        "files": [ft.to_dict() for ft in sorted(files_map.values(), key=lambda x: x.last_step, reverse=True)],
        "artifacts": [],
        "skills": [],
        "episodes": episodes,
    }
    raw = (json.dumps(synth_doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    actual = hashlib.sha256(raw).hexdigest()
    if expected_sha256 and actual != expected_sha256.strip().lower():
        raise ValueError(f"Synthesized capture digest mismatch: expected {expected_sha256[:12]}..., got {actual[:12]}...")
    return synth_doc, actual, None


def _decode_json_pointer(pointer: str) -> list[str]:
    p = (pointer or "").strip()
    if not p:
        return []
    if not p.startswith("/"):
        raise ValueError(f"JSON Pointer must be empty or start with '/': got '{pointer}'")
    return [tok.replace("~1", "/").replace("~0", "~") for tok in p.split("/")[1:]]


def _encode_json_pointer(tokens: list[str | int]) -> str:
    if not tokens:
        return ""
    return "/" + "/".join(str(t).replace("~", "~0").replace("/", "~1") for t in tokens)


def _resolve_json_pointer(doc: Any, pointer: str) -> Any:
    tokens = _decode_json_pointer(pointer)
    cur = doc
    for tok in tokens:
        if isinstance(cur, dict):
            if tok not in cur:
                parent_ptr = _encode_json_pointer(tokens[: tokens.index(tok)])
                list_hint = f"--list {parent_ptr}" if parent_ptr else "--list"
                raise KeyError(f"Pointer '{pointer}' not found (missing key '{tok}'; try `{list_hint}`)")
            cur = cur[tok]
        elif isinstance(cur, list):
            if not tok.isdigit():
                raise KeyError(f"Pointer '{pointer}' invalid array index '{tok}'")
            idx = int(tok)
            if idx < 0 or idx >= len(cur):
                raise KeyError(f"Pointer '{pointer}' index {idx} out of range (len={len(cur)})")
            cur = cur[idx]
        else:
            raise KeyError(f"Pointer '{pointer}' cannot traverse scalar value")
    return cur


def _list_pointer_entries(val: Any, base_tokens: list[str | int], depth: int) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if depth <= 0:
        return entries
    if isinstance(val, dict):
        items = list(val.items())
    elif isinstance(val, list):
        items = list(enumerate(val))
    else:
        return entries
    for k, v in items:
        toks = [*base_tokens, k]
        ptr = _encode_json_pointer(toks)
        v_bytes = len(json.dumps(v, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        v_type = (
            "object" if isinstance(v, dict) else
            "array" if isinstance(v, list) else
            "null" if v is None else
            "boolean" if isinstance(v, bool) else
            "number" if isinstance(v, (int, float)) else "string"
        )
        entry: dict[str, Any] = {"pointer": ptr, "type": v_type, "bytes": v_bytes}
        if isinstance(v, (dict, list)):
            entry["count"] = len(v)
        elif isinstance(v, str):
            entry["preview"] = norm_ws_text(v)[:72]
        entries.append(entry)
        if depth > 1 and isinstance(v, (dict, list)) and len(v) <= 40:
            entries.extend(_list_pointer_entries(v, toks, depth - 1))
    return entries


class _OutputBudgetError(ValueError):
    pass


def _trim_json_rows(payload: dict[str, Any], key: str, budget: int) -> str:
    rows = payload[key]
    low, high = 0, len(rows) - 1
    best = None
    while low <= high:
        count = (low + high) // 2
        kept = rows[len(rows) - count:] if payload.get("order") == "latest" else rows[:count]
        candidate = {**payload, key: kept, "truncated": True, f"omitted_{key}": len(rows) - count}
        out = json.dumps(candidate, ensure_ascii=False, indent=2)
        if utf8_len(out) <= budget:
            best, low = out, count + 1
        else:
            high = count - 1
    if best is None:
        raise _OutputBudgetError("Increase --max-output-bytes to fit JSON metadata.")
    return best


def _fit_cli_page(raw: bytes, offset: int, page_bytes: int, budget: int, render: Any) -> str:
    """Fit the serialized envelope too, without cutting a UTF-8 character or a cursor."""
    if page_bytes < 1:
        raise _OutputBudgetError("--page-bytes must be positive.")
    if not 0 <= offset <= len(raw) or (offset < len(raw) and raw[offset] & 0xC0 == 0x80):
        raise ValueError("--offset must be a valid UTF-8 byte boundary.")
    budget -= 1  # final LF written by run_cli; keep the original budget in next_command
    window = min(page_bytes, budget)
    while window > 0:
        text, next_offset, total, eof = slice_utf8_window(raw, offset, window)
        consumed = next_offset - offset
        if consumed > page_bytes:
            raise _OutputBudgetError("Increase --page-bytes to fit the next UTF-8 character.")
        rendered = render(text, next_offset, total, eof)
        excess = utf8_len(rendered) - budget
        if excess <= 0:
            return rendered
        # Escaping can expand the serialized body much more than the raw payload.
        window = min(window - 1, max(1, consumed - excess, consumed // 2))
    raise _OutputBudgetError("Increase --max-output-bytes to fit page metadata and content.")


def cli_list_capture(
    full_path: Path,
    pointer: str = "",
    depth: int = 1,
    expected_sha256: str | None = None,
    fmt: str = "md",
    max_output_bytes: int = CLI_MAX_OUTPUT_DEFAULT_BYTES,
) -> str:
    doc, sha, cap_path = _find_or_synthesize_capture(full_path, expected_sha256=expected_sha256)
    target_val = _resolve_json_pointer(doc, pointer) if pointer else doc
    base_tokens: list[str | int] = _decode_json_pointer(pointer) if pointer else []
    entries = _list_pointer_entries(target_val, base_tokens, max(1, min(3, depth)))
    cur_cid = infer_cid_from_transcript_path(full_path)

    if fmt == "json":
        payload = {
            "ok": True,
            "mode": "list",
            "conversation_id": cur_cid,
            "capture_file": str(cap_path) if cap_path else None,
            "capture_sha256": sha,
            "pointer": pointer,
            "depth": depth,
            "entries": entries,
        }
        raw = json.dumps(payload, ensure_ascii=False, indent=2)
        if utf8_len(raw) <= max_output_bytes:
            return raw
        # Trim entries cleanly to stay strictly inside max_output_bytes.
        return _trim_json_rows(payload, "entries", max_output_bytes)

    hdr = f"# Archive TOC `{cur_cid[:8]}` · pointer=`{pointer or '/'}` · depth={depth} · sha256=`{sha[:12]}`"
    lines = [hdr]
    footer = f"\nBatch read: `{render_cli_prefix()} --cid {cur_cid} --select <POINTER_1> --select <POINTER_2>`"
    omitted = "- ... [TOC truncated; narrow `--list /section`] ..."
    used_b = utf8_len(hdr) + utf8_len(footer) + 1
    for e in entries:
        extra = f" ({e['count']} items)" if "count" in e else (f' "{e["preview"]}"' if e.get("preview") else "")
        ln = f"- `{e['pointer']}` [{e['type']} | {e['bytes']:,} B]{extra}"
        if used_b + utf8_len(ln) + 1 > max_output_bytes:
            while len(lines) > 1 and used_b + utf8_len(omitted) + 1 > max_output_bytes:
                used_b -= utf8_len(lines.pop()) + 1
            lines.append(omitted)
            break
        lines.append(ln)
        used_b += utf8_len(ln) + 1
    lines.append(footer)
    return "\n".join(lines)


def _target_cli_flag(full_path: Path, cur_cid: str, use_transcript_flag: bool) -> str:
    if use_transcript_flag:
        p_s = full_path.resolve().as_posix() if os.name == "nt" else str(full_path.resolve())
        return f'--transcript "{p_s}"' if os.name == "nt" else f"--transcript {shlex.quote(p_s)}"
    return f"--cid {cur_cid}"


def cli_select_capture(
    full_path: Path,
    pointers: list[str],
    expected_sha256: str | None = None,
    offset: int = 0,
    page_bytes: int = CLI_STEP_PAGE_DEFAULT_BYTES,
    max_output_bytes: int = CLI_MAX_OUTPUT_DEFAULT_BYTES,
    fmt: str = "md",
    use_transcript_flag: bool = False,
) -> str:
    doc, sha, cap_path = _find_or_synthesize_capture(full_path, expected_sha256=expected_sha256)
    cur_cid = infer_cid_from_transcript_path(full_path)
    target_flag = _target_cli_flag(full_path, cur_cid, use_transcript_flag)
    selections: list[dict[str, Any]] = []
    # Validate ALL pointers up-front (LoopX batch fail-closed semantics).
    for ptr in pointers:
        val = _resolve_json_pointer(doc, ptr)
        selections.append({"pointer": ptr, "value": val})

    serialized_body = json.dumps({"selections": selections}, ensure_ascii=False, indent=2)
    raw_body = serialized_body.encode("utf-8")
    sel_flags = " ".join(f"--select {shlex.quote(p)}" for p in pointers)

    def _render_page(chunk_text: str, next_offset: int, total_bytes: int, eof: bool) -> str:
        next_cmd = (
            None if eof else
            f"{render_cli_prefix()} {target_flag} {sel_flags} --capture-sha256 {sha} "
            f"--offset {next_offset} --page-bytes {page_bytes} --max-output-bytes {max_output_bytes}"
            + (f" --format {fmt}" if fmt != "md" else "")
        )
        if fmt == "json":
            rendered = json.dumps({
                "ok": True,
                "mode": "select",
                "conversation_id": cur_cid,
                "capture_file": str(cap_path) if cap_path else None,
                "capture_sha256": sha,
                "selected_pointers": pointers,
                "offset": offset,
                "next_offset": None if eof else next_offset,
                "total_bytes": total_bytes,
                "eof": eof,
                "next_command": next_cmd,
                "content": chunk_text,
            }, ensure_ascii=False, indent=2)
        else:
            hdr = f"# Archive Select `{cur_cid[:8]}` · sha256=`{sha[:12]}` · bytes={offset}..{next_offset}/{total_bytes} · eof={eof}"
            out_parts = [hdr, wrap_code_block(chunk_text, "json")]
            if next_cmd:
                out_parts.append(f"Continue next page:\n`{next_cmd}`")
            rendered = "\n\n".join(out_parts)
        return rendered

    # Enforce serialized UTF-8 ceiling including JSON escaping and navigation metadata.
    return _fit_cli_page(raw_body, offset, page_bytes, max_output_bytes, _render_page)


def _archive_role(obj: dict[str, Any], cid: str, *, command: bool = True) -> tuple[str, str]:
    """Classify the outer message, never reports or notices quoted in its body."""
    kind = str(obj.get("type") or "")
    status = str(obj.get("status") or "")
    content = str(obj.get("content") or "")
    if kind == "GENERIC":
        return "TOOL", _tool_status(content, status, command=command)
    if kind == "SYSTEM_MESSAGE":
        outer = parse_outer_system_message(content)
        if outer:
            sender, body = outer
            completion = _task_completion(sender, body, status)
            if completion:
                return "TOOL", completion[1]
            if (sender.lower() != cid.lower() and SUBAGENT_ID_RE.fullmatch(sender)
                    and not body.strip().startswith("[swarm] new board message")):
                return "SUBAGENT", status
    return kind, status


def _format_archive_step(obj: dict[str, Any], verbose: bool = False, cid: str = "", *, command: bool = True) -> str:
    sidx = obj.get("step_index", -1)
    stype = str(obj.get("type") or "?")
    status = str(obj.get("status") or "")
    content = str(obj.get("content") or "")
    if stype == "USER_INPUT":
        ut = extract_user_text(content)
        return f"### [Step {sidx} | USER_INPUT]\n{ut}" if ut else ""
    if stype == "PLANNER_RESPONSE":
        parts: list[str] = [f"### [Step {sidx} | PLANNER_RESPONSE]"]
        if verbose and obj.get("thinking"):
            th = clip_utf8_head_tail(str(obj.get("thinking")).strip(), 1600, 0.5, "...[thinking omitted]...")
            parts.append(f"<thinking>\n{th}\n</thinking>")
        tcs = obj.get("tool_calls") or []
        if tcs:
            if verbose:
                tc_json = json.dumps(tcs, ensure_ascii=False)
                parts.append("Tool calls: " + clip_utf8_head_tail(tc_json, 2400, 0.65, "...[args omitted]..."))
            else:
                parts.append(f"Tool calls: {summarize_tool_calls(_planner_calls(tcs))}")
        if content.strip():
            cap = 4500 if verbose else 2400
            parts.append(clip_utf8_head_tail(content.strip(), cap, 0.7, "...[response clipped; use `--step N --offset 0` for lossless read]..."))
        return "\n".join(parts)
    if stype == "GENERIC":
        _, status = _archive_role(obj, cid, command=command)
        cap = 5000 if verbose else 2200
        cleaned, exit_c = _clean_tool_output(content, cap, command=command)
        if not cleaned and status != "ERROR":
            return ""
        tag = f" | {status}" if status and status != "DONE" else ""
        ec = f" | exit={exit_c}" if exit_c else ""
        return f"### [Step {sidx} | TOOL_RESULT{tag}{ec}]\n{wrap_code_block(cleaned)}"
    if stype == "SYSTEM_MESSAGE":
        if is_recall_system_msg(content) or is_nudge_system_msg(content):
            return ""
        role, status = _archive_role(obj, cid)
        outer = parse_outer_system_message(content)
        if outer and role == "TOOL":
            body = clip_utf8_head_tail(outer[1], 5000 if verbose else 2200, 0.7, "...[task output clipped; use --step]...")
            return f"### [Step {sidx} | BACKGROUND_TASK | {status}]\n{wrap_code_block(body)}"
        if outer and role == "SUBAGENT":
            sender, reply = outer
            cap = 4500 if verbose else 2000
            body = clip_utf8_head_tail(reply.strip(), cap, 0.7, "...[subagent message clipped; use `--step N --offset 0`]...")
            return f"### [Step {sidx} | SUBAGENT `{sender}`]\n{body}"
    return ""


def _render_lossless_step_raw(obj: dict[str, Any], verbose: bool = False) -> str:
    """Build 100% lossless text for a single transcript step (never clipped)."""
    sidx = obj.get("step_index", -1)
    stype = str(obj.get("type") or "?")
    status = str(obj.get("status") or "")
    content = str(obj.get("content") or "")
    parts: list[str] = [f"### [Step {sidx} | {stype}" + (f" | {status}" if status else "") + "]"]
    if stype == "USER_INPUT":
        parts.append(extract_user_text(content))
    elif stype == "PLANNER_RESPONSE":
        if verbose and obj.get("thinking"):
            parts.append(f"<thinking>\n{str(obj.get('thinking')).strip()}\n</thinking>")
        tcs = obj.get("tool_calls") or []
        if tcs:
            parts.append("Tool calls:\n" + json.dumps(tcs, ensure_ascii=False, indent=2))
        if content.strip():
            parts.append(content.strip())
    else:
        if content:
            parts.append(content)
    return "\n\n".join(p for p in parts if p)


def cli_read_step_paged(
    full_path: Path,
    step_num: int,
    offset: int = 0,
    page_bytes: int = CLI_STEP_PAGE_DEFAULT_BYTES,
    max_output_bytes: int = CLI_MAX_OUTPUT_DEFAULT_BYTES,
    verbose: bool = False,
    fmt: str = "md",
    use_transcript_flag: bool = False,
) -> str:
    """Lossless byte-cursor reader for any single step across /fork lineage (zero hidden truncation)."""
    cur_cid, segs = _iter_full_lineage_steps(full_path)
    target_flag = _target_cli_flag(full_path, cur_cid, use_transcript_flag)
    target_obj: dict[str, Any] | None = None
    source_cid = cur_cid
    for seg in segs:
        smin, smax = int(seg["min_step"]), int(seg["max_step"])
        if step_num < smin or step_num > smax:
            continue
        sp = Path(seg["path"])
        if not sp.is_file():
            continue
        with open(sp, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                obj = _parse_archive_step(line)
                if obj is None:
                    continue
                sidx = obj["step_index"]
                if sidx == step_num:
                    target_obj = obj
                    source_cid = str(seg["cid"])
                    break
                if sidx > step_num:
                    break
        if target_obj is not None:
            break

    if target_obj is None:
        msg = f"Step {step_num} not found in conversation `{cur_cid[:8]}` or its `/fork` lineage."
        if fmt == "json":
            return json.dumps({"ok": False, "error": msg, "step": step_num}, ensure_ascii=False, indent=2)
        return msg

    full_text = _render_lossless_step_raw(target_obj, verbose=verbose)
    raw_bytes = full_text.encode("utf-8")
    step_sha = hashlib.sha256(raw_bytes).hexdigest()

    def _render_step_page(chunk_text: str, next_offset: int, total_bytes: int, eof: bool) -> str:
        next_cmd = (
            None if eof else
            f"{render_cli_prefix()} {target_flag} --step {step_num} --offset {next_offset} "
            f"--page-bytes {page_bytes} --max-output-bytes {max_output_bytes}"
            + (" --verbose" if verbose else "")
            + (f" --format {fmt}" if fmt != "md" else "")
        )
        if fmt == "json":
            return json.dumps({
                "ok": True,
                "mode": "step",
                "conversation_id": cur_cid,
                "source_cid": source_cid,
                "step": step_num,
                "sha256": step_sha,
                "offset": offset,
                "next_offset": None if eof else next_offset,
                "total_bytes": total_bytes,
                "eof": eof,
                "next_command": next_cmd,
                "content": chunk_text,
            }, ensure_ascii=False, indent=2)
        hdr = (
            f"# Lossless Step Read `{cur_cid[:8]}` · step={step_num} · sha256=`{step_sha[:12]}` "
            f"· bytes={offset}..{next_offset}/{total_bytes} · eof={eof}"
        )
        out_parts = [hdr, chunk_text]
        if next_cmd:
            out_parts.append(f"\nContinue reading next page:\n`{next_cmd}`")
        return "\n\n".join(out_parts)

    return _fit_cli_page(raw_bytes, offset, page_bytes, max_output_bytes, _render_step_page)


def _parse_expand_ranges(spec: str) -> list[tuple[int, int]] | None:
    ranges: list[tuple[int, int]] = []
    for part in (spec or "").split(","):
        tok = part.strip()
        if not tok:
            continue
        m = re.match(r"^(\d+)(?:\s*(?:-|:|\.\.)\s*(\d+))?$", tok)
        if not m:
            return None
        s = int(m.group(1))
        e = int(m.group(2)) if m.group(2) is not None else s
        if e < s:
            s, e = e, s
        ranges.append((s, e))
    if not ranges:
        return None
    ranges.sort()
    merged: list[tuple[int, int]] = [ranges[0]]
    for s, e in ranges[1:]:
        ps, pe = merged[-1]
        if s <= pe + 1:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def cli_expand_range(
    full_path: Path,
    spec: str,
    verbose: bool = False,
    max_bytes: int | None = None,
    fmt: str = "md",
) -> str:
    ranges = _parse_expand_ranges(spec)
    if not ranges:
        return f"Invalid --expand range '{spec}'. Expected N, START-END, or comma-separated ranges (e.g. 10-15,42,60-65)."

    budget = max_bytes or (CLI_EXPAND_VERBOSE_BYTES if verbose else CLI_EXPAND_DEFAULT_BYTES)
    cur_cid, segs = _iter_full_lineage_steps(full_path)
    range_label = ", ".join(f"{a}..{b}" if a != b else str(a) for a, b in ranges)
    header = f"# Archive Expand `{cur_cid[:8]}` · Steps {range_label}"
    out_blocks: list[str] = [header]
    json_steps: list[dict[str, Any]] = []
    used_b = utf8_len(header) + 120
    truncated_at: int | None = None
    global_min = ranges[0][0]
    global_max = ranges[-1][1]

    def _in_ranges(step_i: int) -> bool:
        return any(a <= step_i <= b for a, b in ranges)

    for seg in segs:
        smin, smax = int(seg["min_step"]), int(seg["max_step"])
        if smax < global_min or smin > global_max:
            continue
        results = _PendingTools()
        sp = Path(seg["path"])
        if not sp.is_file():
            continue
        with open(sp, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                obj = _parse_archive_step(line, results)
                if obj is None:
                    continue
                sidx = obj["step_index"]
                if sidx < smin:
                    continue
                if sidx > min(smax, global_max):
                    break
                matched = _observe_tool_step(results, obj)
                if not _in_ranges(sidx):
                    continue
                rendered = _format_archive_step(obj, verbose=verbose, cid=str(seg["cid"]),
                                                command=not results.read_only and _uses_command_header(matched))
                if not rendered:
                    continue
                rb = utf8_len(rendered) + 2
                if used_b + rb > budget and len(out_blocks) > 1:
                    truncated_at = sidx
                    break
                out_blocks.append(rendered)
                json_steps.append({"step": sidx, "type": obj.get("type"), "text": rendered})
                used_b += rb
        if truncated_at is not None:
            break

    if fmt == "json":
        payload = {
            "ok": True,
            "mode": "expand",
            "conversation_id": cur_cid,
            "ranges": [list(r) for r in ranges],
            "truncated_at_step": truncated_at,
            "steps": json_steps,
        }
        raw_j = json.dumps(payload, ensure_ascii=False, indent=2)
        if utf8_len(raw_j) <= budget:
            return raw_j
        trimmed = list(json_steps)
        last_dropped = truncated_at
        while trimmed and utf8_len(json.dumps({**payload, "steps": trimmed, "truncated_at_step": last_dropped}, ensure_ascii=False, indent=2)) > budget:
            last_dropped = trimmed.pop()["step"]
        return json.dumps({**payload, "steps": trimmed, "truncated_at_step": last_dropped}, ensure_ascii=False, indent=2)

    if len(out_blocks) == 1:
        out_blocks.append("*(No matching steps found in requested range.)*")
    elif truncated_at is not None:
        out_blocks.append(
            f"\n... [Output capped at {budget} bytes before step {truncated_at}; "
            f"re-run with `--expand {truncated_at}-{global_max}` or `--step {truncated_at} --offset 0`] ..."
        )
    return "\n\n".join(out_blocks)


def cli_search_archive(
    full_path: Path,
    query: str,
    limit: int = 15,
    max_bytes: int = CLI_SEARCH_DEFAULT_BYTES,
    step_type: str = "",
    errors_only: bool = False,
    order: str = "latest",
    fmt: str = "md",
) -> str:
    q = (query or "").strip()
    if not q:
        return "Empty --search query."
    try:
        pat = re.compile(q, re.I)
    except re.error:
        pat = re.compile(re.escape(q), re.I)

    norm_type = (step_type or "").strip().upper()
    type_aliases = {"TOOL_RESULT": "TOOL", "USER": "USER_INPUT", "ASSISTANT": "PLANNER_RESPONSE"}
    target_type = type_aliases.get(norm_type, norm_type)

    cur_cid, segs = _iter_full_lineage_steps(full_path)
    hits: list[dict[str, Any]] = []
    for seg in segs:
        results = _PendingTools()
        smin, smax = int(seg["min_step"]), int(seg["max_step"])
        sp = Path(seg["path"])
        if not sp.is_file():
            continue
        seg_tag = f" (fork:{str(seg['cid'])[:8]})" if seg["cid"] != cur_cid else ""
        with open(sp, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                obj = _parse_archive_step(line, results)
                if obj is None:
                    continue
                sidx = obj["step_index"]
                if sidx < smin:
                    continue
                if sidx > smax:
                    break
                stype = str(obj.get("type") or "")
                if stype == "CHECKPOINT":
                    continue
                matched = _observe_tool_step(results, obj)
                role, status_s = _archive_role(obj, str(seg["cid"]), command=not results.read_only and _uses_command_header(matched))
                if target_type and target_type not in (role, stype):
                    continue
                if errors_only and status_s != "ERROR":
                    continue
                raw_c = str(obj.get("content") or "")
                if stype == "SYSTEM_MESSAGE" and (is_recall_system_msg(raw_c) or is_nudge_system_msg(raw_c)):
                    continue
                tcs_str = json.dumps(obj.get("tool_calls") or [], ensure_ascii=False) if obj.get("tool_calls") else ""
                hay = f"{extract_user_text(raw_c) if stype == 'USER_INPUT' else raw_c}\n{tcs_str}"
                m = pat.search(hay)
                if not m:
                    continue
                start_c = max(0, m.start() - 80)
                end_c = min(len(hay), m.end() + 140)
                snip = norm_ws_text(hay[start_c:end_c])
                hits.append({
                    "step": sidx, "type": stype, "status": status_s,
                    "fork": str(seg["cid"])[:8] if seg["cid"] != cur_cid else "",
                    "snippet": snip,
                    "line": f"- **[Step {sidx} | {stype}{seg_tag}]**: {snip}",
                })

    selected = [] if limit <= 0 else (hits[:limit] if order == "oldest" else hits[-limit:])
    if fmt == "json":
        clean_hits = [{k: v for k, v in h.items() if k != "line"} for h in selected]
        payload = {
            "ok": True,
            "mode": "search",
            "conversation_id": cur_cid,
            "query": q,
            "total_hits": len(hits),
            "order": order,
            "hits": clean_hits,
        }
        raw_j = json.dumps(payload, ensure_ascii=False, indent=2)
        if utf8_len(raw_j) <= max_bytes:
            return raw_j
        return _trim_json_rows(payload, "hits", max_bytes)

    if not hits:
        return f"# Archive Search `{cur_cid[:8]}` for `{q}`\n*(0 matches across session and `/fork` lineage.)*"

    prefix = f"# Archive Search `{cur_cid[:8]}` for `{q}` ({len(hits)} total hits, showing {order} "
    footer = f"\nUse `--cid {cur_cid} --expand STEP` (batch: `10-15,42`) or `--step STEP --offset 0` for lossless context."
    out_lines: list[str] = []
    used_b = utf8_len(prefix + str(len(selected)) + ")" + "\n" + footer)
    for h in (reversed(selected) if order == "latest" else selected):
        hb = utf8_len(h["line"]) + 1
        if used_b + hb > max_bytes:
            break
        out_lines.append(h["line"])
        used_b += hb
    if order == "latest":
        out_lines.reverse()
    return "\n".join([f"{prefix}{len(out_lines)})", *out_lines, footer])


def run_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="agy-recall v4: On-Demand Lossless Post-Compaction Archive Recall CLI")
    parser.add_argument("--cid", default="", help="Conversation ID or prefix")
    parser.add_argument("--transcript", default="", help="Explicit path to transcript_full.jsonl")
    parser.add_argument("--list", nargs="?", const="", default=None, help="Inspect structured capture TOC (optional JSON pointer, e.g. /files)")
    parser.add_argument("--depth", type=int, default=1, help="Directory listing depth for --list (1..3)")
    parser.add_argument("--select", action="append", default=[], help="Batch-select capture JSON Pointer (repeatable, e.g. --select /subagents/0)")
    parser.add_argument("--capture-sha256", default="", help="Pin expected capture SHA-256 digest (fail-closed on mismatch)")
    parser.add_argument("--expand", default="", help="Step, range, or comma-separated batch ranges (e.g. 42 or 10-15,42,60-65)")
    parser.add_argument("--step", type=int, default=None, help="Lossless byte-cursor read for a single step number")
    parser.add_argument("--offset", type=int, default=0, help="UTF-8 byte offset cursor for --step or --select")
    parser.add_argument("--page-bytes", type=int, default=CLI_STEP_PAGE_DEFAULT_BYTES, help="Max UTF-8 content bytes per page")
    parser.add_argument("--max-output-bytes", type=int, help="Total serialized UTF-8 output ceiling, including final LF")
    parser.add_argument("--search", default="", help="Keyword or regex to search across lineage")
    parser.add_argument("--type", dest="step_type", default="", help="Filter --search by step type (USER, ASSISTANT, TOOL, SUBAGENT)")
    parser.add_argument("--errors-only", action="store_true", help="Filter --search to ERROR steps only")
    parser.add_argument("--order", choices=("latest", "oldest"), default="latest", help="Sort order for --search hits")
    parser.add_argument("--format", dest="fmt", choices=("md", "json"), default="md", help="Output format")
    parser.add_argument("--verbose", action="store_true", help="Include thinking and full tool args in --expand / --step")
    parser.add_argument("--limit", type=int, default=15, help="Max hits for --search")
    parser.add_argument("--max-bytes", type=int, help="Override UTF-8 output cap (legacy alias)")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", newline="\n")

    explicit_cap = args.max_bytes if args.max_bytes is not None else args.max_output_bytes
    if explicit_cap is not None and explicit_cap < 2:
        raise _OutputBudgetError("Increase --max-output-bytes to fit a response.")
    default_cap = CLI_MAX_OUTPUT_DEFAULT_BYTES
    if args.expand:
        default_cap = CLI_EXPAND_VERBOSE_BYTES if args.verbose else CLI_EXPAND_DEFAULT_BYTES
    elif args.search:
        default_cap = CLI_SEARCH_DEFAULT_BYTES
    eff_max_out = explicit_cap or default_cap

    def emit(result: str) -> None:
        if utf8_len(result) + 1 > eff_max_out:
            raise _OutputBudgetError("Increase --max-output-bytes to fit the response.")
        print(result)

    tpath = Path(args.transcript) if args.transcript else resolve_cid_to_transcript(args.cid)
    if tpath is None or not tpath.is_file():
        print(f"Transcript not found for cid='{args.cid}' transcript='{args.transcript}'", file=sys.stderr)
        return 1

    expected_sha = args.capture_sha256.strip() or None

    use_tx_flag = bool(args.transcript)
    if args.list is not None:
        emit(cli_list_capture(tpath, pointer=args.list, depth=args.depth, expected_sha256=expected_sha, fmt=args.fmt, max_output_bytes=eff_max_out - 1))
        return 0
    if args.select:
        emit(cli_select_capture(
            tpath, pointers=args.select, expected_sha256=expected_sha,
            offset=args.offset, page_bytes=args.page_bytes, max_output_bytes=eff_max_out,
            fmt=args.fmt, use_transcript_flag=use_tx_flag,
        ))
        return 0
    if args.step is not None:
        emit(cli_read_step_paged(
            tpath, step_num=args.step, offset=args.offset, page_bytes=args.page_bytes,
            max_output_bytes=eff_max_out, verbose=args.verbose, fmt=args.fmt,
            use_transcript_flag=use_tx_flag,
        ))
        return 0
    if args.expand:
        emit(cli_expand_range(tpath, args.expand, verbose=args.verbose, max_bytes=eff_max_out - 1, fmt=args.fmt))
        return 0
    if args.search:
        emit(cli_search_archive(
            tpath, args.search, limit=args.limit, max_bytes=eff_max_out - 1,
            step_type=args.step_type, errors_only=args.errors_only, order=args.order, fmt=args.fmt,
        ))
        return 0
    print("Specify --list, --select POINTER, --expand START-END, --step N, or --search QUERY.", file=sys.stderr)
    return 1


def save_state(
    state_path: Path,
    cp: int | None,
    offset: int,
    fork_ancestors: list[dict[str, Any]] | None = None,
    ctx_tokens: int = 0,
    nudge_epoch: int | None = None,
    sealed_cache: dict[str, Any] | None = None,
    *,
    checked_prefix_sha256: str | None = None,
    pending_checkpoint: int | None = None,
    pending_sha256: str | None = None,
    pending_until: int = 0,
    idle_guard: dict[str, Any] | None = None,
) -> bool:
    try:
        data: dict[str, Any] = {
            "last_rehydrated_checkpoint": cp,
            "checked_offset": offset,
            "last_ctx_tokens": ctx_tokens,
        }
        if checked_prefix_sha256:
            data["checked_prefix_sha256"] = checked_prefix_sha256
        if pending_checkpoint is not None:
            data["pending_checkpoint"] = pending_checkpoint
            if pending_sha256:
                data["pending_sha256"] = pending_sha256
                if pending_until:
                    data["pending_until"] = pending_until
        if nudge_epoch is not None:
            data["last_nudge_epoch"] = nudge_epoch
        if fork_ancestors:
            data["fork_ancestors"] = fork_ancestors
        if sealed_cache:
            data["sealed_cache"] = sealed_cache
        if idle_guard:
            data["idle_guard"] = idle_guard
        payload_txt = json.dumps(data, indent=2, ensure_ascii=False)
        tmp_path = state_path.with_suffix(".json.tmp")
        tmp_path.write_text(payload_txt, encoding="utf-8")
        os.replace(tmp_path, state_path)
        return True
    except OSError:
        return False


def _read_hook_state(path: Path | None) -> tuple[dict[str, Any], bool]:
    if path is None:
        return {}, False
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}, False
    if not isinstance(state, dict):
        return {}, False
    for key, floor in (("last_rehydrated_checkpoint", 0), ("checked_offset", 0),
                       ("last_ctx_tokens", 0), ("last_nudge_epoch", -1), ("pending_checkpoint", 0)):
        value = state.get(key)
        if value is not None and (type(value) is not int or value < floor):
            if key in ("last_rehydrated_checkpoint", "checked_offset"):
                return {}, False
            state.pop(key)
    for key, expected_type in (("fork_ancestors", list), ("sealed_cache", dict),
                               ("checked_prefix_sha256", str), ("idle_guard", dict)):
        if not isinstance(state.get(key), expected_type):
            state.pop(key, None)
    return state, True


def _resolve_idle_guard_mode(env: dict[str, str] | None = None) -> str:
    e = env if env is not None else os.environ
    raw = str(e.get("AGY_RECALL_IDLE_GUARD", DEFAULT_IDLE_GUARD_MODE)).strip().lower()
    if raw in ("off", "0", "false", "no", "disabled"):
        return "off"
    if raw in ("observe", "log", "dry-run", "dry_run"):
        return "observe"
    if raw in ("block", "1", "true", "yes", "on", ""):
        return "block"
    return DEFAULT_IDLE_GUARD_MODE


def _resolve_idle_cooldown_sec(env: dict[str, str] | None = None) -> int:
    e = env if env is not None else os.environ
    raw = str(e.get("AGY_RECALL_IDLE_COOLDOWN_SEC", str(DEFAULT_IDLE_COOLDOWN_SEC))).strip()
    try:
        val = int(raw)
    except ValueError:
        return DEFAULT_IDLE_COOLDOWN_SEC
    return max(IDLE_COOLDOWN_MIN_SEC, min(IDLE_COOLDOWN_MAX_SEC, val))


def _parse_non_neg_int(val: Any) -> int | None:
    if type(val) is int and val >= 0:
        return val
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return None


def _role_bags(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [bag for bag in (payload, payload.get("common"), payload.get("metadata")) if isinstance(bag, dict)]


def _parent_ids(payload: dict[str, Any], env: dict[str, str]) -> tuple[str, ...]:
    keys = ("parentConversationId", "parent_conversation_id", "parentSessionId", "parent_session_id")
    ids = {str(bag.get(key) or "").strip().lower() for bag in _role_bags(payload) for key in keys}
    ids.add(env.get("ANTIGRAVITY_PARENT_CONVERSATION_ID", "").strip().lower())
    return tuple(sorted(ids - {""}))


def _explicit_subagent_role(
    payload: dict[str, Any], env: dict[str, str] | None = None, *, for_guard: bool = False,
) -> bool | None:
    """Return an explicit host role, or None when transcript inference is needed."""
    e = env if env is not None else os.environ
    if _parent_ids(payload, e):
        return True
    for flag_key in ("ANTIGRAVITY_SUBAGENT", "ANTIGRAVITY_SWARM_WORKER"):
        if str(e.get(flag_key, "")).strip().lower() in ("1", "true"):
            return True
    # Positive worker evidence in any bag takes precedence over primary defaults.
    primary = False
    roots: set[str] = set()
    for bag in _role_bags(payload):
        for key in ("rootConversationId", "root_conversation_id"):
            root = str(bag.get(key) or "").strip()
            if root:
                roots.add(root.lower())
        for bkey in ("subagent", "isSubagent", "is_subagent", "swarmWorker", "isSwarmWorker", "is_swarm_worker"):
            if bag.get(bkey) is True:
                return True
        for skey in ("subagentId", "subagent_id"):
            if str(bag.get(skey) or "").strip():
                return True
        depth = _parse_non_neg_int(bag.get("nestingDepth") if "nestingDepth" in bag else bag.get("nesting_depth"))
        if depth is not None and depth > 0:
            return True
        if depth == 0 or any(bag.get(k) is False for k in ("subagent", "isSubagent", "is_subagent")):
            primary = True
        swarm_obj = bag.get("swarm")
        if isinstance(swarm_obj, dict) and (swarm_obj.get("isWorker") is True or swarm_obj.get("is_worker") is True):
            return True
    env_root = str(e.get("ANTIGRAVITY_ROOT_CONVERSATION_ID") or "").strip()
    if env_root:
        roots.add(env_root.lower())
    conv_id = str(
        payload.get("conversationId")
        or payload.get("conversation_id")
        or payload.get("sessionId")
        or payload.get("session_id")
        or e.get("ANTIGRAVITY_CONVERSATION_ID")
        or ""
    ).strip().lower()
    if roots:
        # Suppress main-only actions on conflicts, without inventing a worker role
        # that could promote a system notice to a parent instruction.
        if not conv_id or len(roots) > 1 or (primary and roots != {conv_id}):
            if for_guard:
                return True
            return False if primary else None
        return roots != {conv_id}
    return False if primary else None


def _verified_worker_context(
    path: Path, cache: dict[str, Any] | None, checkpoint: int | None,
) -> dict[str, Any] | None:
    """Validate a session-scoped role independently of the latest delivery proof."""
    if not isinstance(cache, dict) or cache.get("is_subagent") is False:
        return None
    anchor = cache.get("worker_anchor")
    try:
        if isinstance(anchor, dict) and cache.get("is_subagent") is True:
            meta = anchor
        else:
            step = cache.get("up_to_step")
            digest = cache.get("capture_sha256")
            if type(step) is not int or not isinstance(digest, str) or not digest.strip():
                return None
            doc, _ = _load_verified_capture(_capture_path_for_cp(path, step + 1), digest)
            meta = doc["meta"]
            if meta.get("is_subagent") is not True or meta.get("checkpoint") != step + 1:
                return None
        cp = meta["checkpoint"]
        if (type(cp) is not int or cp < 0 or (checkpoint is not None and cp > checkpoint)
                or meta.get("conversation_id") != infer_cid_from_transcript_path(path)
                or not meta.get("transcript_prefix_sha256")):
            return None
        cp_sha = meta.get("checkpoint_sha256")
        if _prefix_digest_up_to(path, meta["transcript_prefix_bytes"], cp, cp_sha) != meta["transcript_prefix_sha256"]:
            # Older snapshots can prove the preceding assignment history, not
            # the checkpoint body. This only vetoes primary actions, never grants a retry.
            if not meta.get("history_sha256") or _history_digest_before(path, cp) != meta["history_sha256"]:
                return None
            if cp_sha and _history_digest_before(path, cp, checkpoint_sha=cp_sha) is None:
                # A revised worker summary can retain the verified assignment,
                # but must not inherit the old checkpoint's delivery evidence.
                _, text, _ = _locate_checkpoint_and_guard(path, cp)
                if not _parent_checkpoint(text):
                    return None
                cp_sha = None
        ids = meta.get("parent_ids", [])
        if not ids and meta is not anchor and meta.get("result_matching_revision") not in (4, 5):
            # Old releases matched a substring even in a user's quoted example.
            _, text, _ = _locate_checkpoint_and_guard(path, cp)
            if "# Parent Agent Messages" in text and not _parent_checkpoint(text):
                return None
        if isinstance(ids, list) and all(isinstance(x, str) and x for x in ids):
            # An old snapshot has no checkpoint digest: bind it to the new card on migration.
            return meta if cp_sha and "parent_ids" in meta else {"parent_ids": ids}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def _is_subagent_payload(
    payload: dict[str, Any], env: dict[str, str] | None = None, *, transcript: Path | None = None,
    sealed_cache: dict[str, Any] | None = None, checkpoint: int | None = None,
) -> bool:
    role = _explicit_subagent_role(payload, env, for_guard=True)
    if role is None and transcript is not None:
        role = detect_subagent_transcript(transcript)
        if role is False:
            if _verified_worker_context(transcript, sealed_cache, checkpoint) is not None:
                return True
            # The first idle turn can arrive before a checkpoint is cached.
            checkpoints, content, _ = _locate_checkpoint_and_guard(transcript, checkpoint)
            if checkpoint is not None and (not checkpoints or checkpoints[-1] != checkpoint):
                return True
            return _parent_checkpoint(content)
    return role is not False


def _idle_notice_minutes_from_text(text: Any) -> int | None:
    if not isinstance(text, str):
        return None
    body = text.strip()
    if body.startswith(IDLE_PREAMBLE):
        body = body[len(IDLE_PREAMBLE):].strip()
    if body.startswith("<SYSTEM_MESSAGE>") and body.endswith("</SYSTEM_MESSAGE>"):
        body = body[len("<SYSTEM_MESSAGE>"):-len("</SYSTEM_MESSAGE>")].strip()
    body = IDLE_MSG_HEADER_RE.sub("", body, count=1).strip()
    m = IDLE_NOTICE_RE.match(body)
    return int(m.group(1)) if m else None


def _idle_wakeup_minutes_from_step(step: Any) -> int | None:
    if not isinstance(step, dict):
        return None
    if step.get("type") != "SYSTEM_MESSAGE":
        return None
    src = step.get("source")
    if src and src != "SYSTEM":
        return None
    text = step.get("content") if step.get("content") is not None else step.get("text")
    return _idle_notice_minutes_from_text(text)


def _step_explicit_index(step: Any) -> int | None:
    if not isinstance(step, dict):
        return None
    for key in ("step_index", "stepIndex", "index"):
        val = step.get(key)
        if type(val) is int and val >= 0:
            return val
    return None


def _extract_user_input_text(step: dict[str, Any]) -> str:
    raw = step.get("user_input")
    if raw is None:
        raw = step.get("content")
    if raw is None:
        raw = step.get("text")
    if isinstance(raw, str):
        text = raw.strip()
    elif isinstance(raw, dict):
        text = str(raw.get("text") or raw.get("content") or "").strip()
    elif isinstance(raw, list):
        parts = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        text = "\n".join(parts).strip()
    else:
        return ""
    m = USER_REQUEST_TAG_RE.search(text)
    return m.group(1).strip() if m else text


def _read_tail_steps_for_idle(compact_path: Path, max_bytes: int = IDLE_TAIL_WINDOW_BYTES) -> list[dict[str, Any]]:
    try:
        st_size = compact_path.stat().st_size
    except OSError:
        return []
    if st_size <= 0:
        return []
    try:
        with open(compact_path, "rb") as fb:
            seek_pos = max(0, st_size - max_bytes)
            fb.seek(seek_pos)
            chunk = fb.read()
    except OSError:
        return []
    lines = chunk.splitlines()
    if seek_pos > 0 and lines:
        lines = lines[1:]
    out: list[dict[str, Any]] = []
    for raw in lines:
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
            if isinstance(obj, dict):
                out.append(obj)
            else:
                out.append({"type": "__MALFORMED__"})
        except ValueError:
            out.append({"type": "__MALFORMED__"})
    return out


def _inspect_trailing_steps_for_idle(steps: list[dict[str, Any]]) -> dict[str, Any]:
    boundary = -1
    for i in range(len(steps) - 1, -1, -1):
        if steps[i].get("type") == "PLANNER_RESPONSE":
            boundary = i
            break
    has_other_traffic = False
    has_user_input = False
    idle_minutes: int | None = None
    prev_index = _step_explicit_index(steps[boundary]) if boundary >= 0 else None
    for i in range(boundary + 1, len(steps)):
        st = steps[i]
        idx = _step_explicit_index(st)
        mins = _idle_wakeup_minutes_from_step(st)
        if prev_index is not None and idx is not None and idx != prev_index + 1:
            has_other_traffic = True
        prev_index = idx
        if mins is None:
            has_other_traffic = True
            if st.get("type") == "USER_INPUT":
                has_user_input = True
        else:
            idle_minutes = mins
    known_start = boundary >= 0 or (bool(steps) and _step_explicit_index(steps[0]) == 0)
    last_step_index = _step_explicit_index(steps[-1]) if steps else None
    return {
        "matched": known_start and idle_minutes is not None and not has_other_traffic,
        "boundary": boundary,
        "idle_minutes": idle_minutes,
        "has_other_traffic": has_other_traffic,
        "has_user_input": has_user_input,
        "last_step_index": last_step_index,
    }


def _full_tail_confirms_idle(full_path: Path, suffix: list[dict[str, Any]]) -> bool:
    """Compare only the current planner/idle suffix; pre-compaction history may differ."""
    first = _step_explicit_index(suffix[0])
    if first is None:
        return False
    full = _read_tail_steps_for_idle(full_path)
    if len(full) < len(suffix):
        return False
    for idx, (short, long) in enumerate(zip(suffix, full[-len(suffix):]), first):
        if _step_explicit_index(short) != idx or _step_explicit_index(long) != idx:
            return False
        if short.get("type") != long.get("type") or short.get("created_at") != long.get("created_at"):
            return False
        if short.get("type") != "PLANNER_RESPONSE" and (
            _idle_wakeup_minutes_from_step(short) != _idle_wakeup_minutes_from_step(long)
        ):
            return False
    return True


def _pending_idle_message_ids(directory: Path) -> list[str] | None:
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return None
    ids: list[str] = []
    for entry in entries:
        if len(ids) >= IDLE_PENDING_MAX_FILES:
            return None
        try:
            if not entry.is_file(follow_symlinks=False):
                return None
            if not IDLE_UUID_FILE_RE.match(entry.name):
                return None
            if entry.stat(follow_symlinks=False).st_size != 0:
                return None
        except OSError:
            return None
        ids.append(entry.name)
    ids.sort()
    return ids


def _inspect_pending_idle_messages(
    compact_path: Path, conversation_id: str, planner_created_at: Any
) -> tuple[str, int | None]:
    """Return ('empty'|'idle'|'unknown', idle_minutes) for Antigravity 2.38+/2.39 undelivered queue."""
    try:
        resolved = compact_path.resolve()
    except OSError:
        return "unknown", None
    logs_dir = resolved.parent
    gen_dir = logs_dir.parent
    conv_dir = gen_dir.parent
    if (
        resolved.name not in ("transcript.jsonl", "transcript_full.jsonl")
        or logs_dir.name != "logs"
        or gen_dir.name != ".system_generated"
    ):
        return "empty", None
    if not conversation_id or conv_dir.name != conversation_id:
        return "unknown", None

    messages_dir = gen_dir / "messages"
    pending_dir = messages_dir / "undelivered"
    try:
        for d in (messages_dir, pending_dir):
            if not d.exists():
                return "empty", None
            if d.is_symlink() or not d.is_dir():
                return "unknown", None
        ids = _pending_idle_message_ids(pending_dir)
        if ids is None:
            return "unknown", None
        if not ids:
            return "empty", None
        planner_ts = parse_iso_epoch(planner_created_at)
        if planner_ts is None:
            return "unknown", None
        idle_minutes: int | None = None
        for msg_id in ids:
            msg_file = messages_dir / f"{msg_id}.json"
            st = os.lstat(msg_file)
            if msg_file.is_symlink() or not msg_file.is_file() or st.st_size <= 0 or st.st_size > IDLE_PENDING_MAX_BYTES:
                return "unknown", None
            msg = json.loads(msg_file.read_text(encoding="utf-8"))
            if not isinstance(msg, dict):
                return "unknown", None
            msg_ts = parse_iso_epoch(msg.get("timestamp"))
            if (
                msg.get("id") != msg_id
                or msg.get("recipient") != conversation_id
                or msg.get("sender") != "system"
                or msg_ts is None
                or not (msg_ts > planner_ts)
                or not isinstance(msg.get("content"), str)
            ):
                return "unknown", None
            mins = _idle_notice_minutes_from_text(msg["content"])
            if mins is None:
                return "unknown", None
            idle_minutes = mins
        ids_after = _pending_idle_message_ids(pending_dir)
        if ids_after != ids:
            return "unknown", None
        return "idle", idle_minutes
    except (OSError, ValueError, TypeError):
        return "unknown", None


def _maybe_guard_idle_wakeup(
    payload: dict[str, Any],
    compact_path: Path,
    full_path: Path,
    state: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    now_ts: float | None = None,
    sleep_fn: Any = time.sleep,
    checkpoint: int | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Check whether this PreInvocation turn is a pure host idle wake-up.

    Returns (action, updated_idle_guard_state) where action is 'allow', 'observe', or 'block'.
    Strictly fail-open: any ambiguity, new user prompt, or non-idle traffic returns ('allow', None).
    """
    mode = _resolve_idle_guard_mode(env)
    if mode == "off":
        return "allow", None

    inv_raw = payload.get("invocationNum") if "invocationNum" in payload else payload.get("invocation_num")
    if _parse_non_neg_int(inv_raw) != 0:
        return "allow", None

    # Require explicit string lastUserInput (may be ""); missing/non-str fails open so new prompts are never clipped.
    if "lastUserInput" in payload:
        raw_last_user = payload.get("lastUserInput")
    elif "last_user_input" in payload:
        raw_last_user = payload.get("last_user_input")
    else:
        return "allow", None
    if not isinstance(raw_last_user, str):
        return "allow", None

    conv_id = str(
        payload.get("conversationId")
        or payload.get("conversation_id")
        or payload.get("sessionId")
        or payload.get("session_id")
        or ""
    ).strip()
    if not conv_id:
        try:
            res_p = compact_path.resolve()
            if res_p.parent.name == "logs" and res_p.parent.parent.name == ".system_generated":
                conv_id = res_p.parent.parent.parent.name
        except OSError:
            conv_id = ""
    if not conv_id or conv_id == "default":
        return "allow", None

    init_raw = payload.get("initialNumSteps") if "initialNumSteps" in payload else payload.get("initial_num_steps")
    initial_num_steps = _parse_non_neg_int(init_raw)

    steps = _read_tail_steps_for_idle(compact_path)
    if not steps:
        return "allow", None

    tail = _inspect_trailing_steps_for_idle(steps)
    for delay in IDLE_FLUSH_RECHECK_DELAYS_SEC:
        last_idx = tail["last_step_index"]
        if tail["has_user_input"] or last_idx is None or initial_num_steps is None or not (initial_num_steps > last_idx + 1):
            break
        sleep_fn(delay)
        steps = _read_tail_steps_for_idle(compact_path)
        if not steps:
            return "allow", None
        tail = _inspect_trailing_steps_for_idle(steps)

    incomplete = (
        initial_num_steps is not None
        and (tail["last_step_index"] is None or initial_num_steps > tail["last_step_index"] + 1)
    )
    matched_transcript = bool(tail["matched"]) and not incomplete

    last_step = steps[-1]
    last_idx = _step_explicit_index(last_step)
    at_planner = (
        last_step.get("type") == "PLANNER_RESPONSE"
        and last_idx is not None
        and initial_num_steps is not None
        and initial_num_steps == last_idx + 1
    )
    if not matched_transcript and not at_planner:
        return "allow", None

    planner_step = last_step if at_planner else (steps[tail["boundary"]] if tail["boundary"] >= 0 else None)
    pending_status, pending_mins = _inspect_pending_idle_messages(
        compact_path, conv_id, planner_step.get("created_at") if isinstance(planner_step, dict) else None
    )
    if pending_status == "unknown":
        return "allow", None
    if not matched_transcript and pending_status != "idle":
        return "allow", None
    if _is_subagent_payload(payload, env, transcript=full_path if full_path.is_file() else compact_path,
                            sealed_cache=state.get("sealed_cache"), checkpoint=checkpoint):
        return "allow", None

    # Carry-over user prompt guard: a new or non-matching user prompt always wins.
    raw_input = raw_last_user.strip()
    if raw_input:
        prior_user: dict[str, Any] | None = None
        for st in reversed(steps):
            if st.get("type") == "USER_INPUT":
                prior_user = st
                break
        prior_text = _extract_user_input_text(prior_user) if prior_user is not None else ""
        if not prior_text or prior_text != raw_input:
            return "allow", None

    idle_minutes = tail["idle_minutes"] if tail["idle_minutes"] is not None else pending_mins
    now = time.time() if now_ts is None else float(now_ts)
    cooldown_sec = _resolve_idle_cooldown_sec(env)

    prev_ig = state.get("idle_guard") if isinstance(state.get("idle_guard"), dict) else {}
    ig: dict[str, Any] = {
        "blocked_count": prev_ig.get("blocked_count", 0) if type(prev_ig.get("blocked_count")) is int else 0,
        "observed_count": prev_ig.get("observed_count", 0) if type(prev_ig.get("observed_count")) is int else 0,
        "cooldown_bypass_count": prev_ig.get("cooldown_bypass_count", 0) if type(prev_ig.get("cooldown_bypass_count")) is int else 0,
        "last_block_ts": prev_ig.get("last_block_ts", 0.0) if isinstance(prev_ig.get("last_block_ts"), (int, float)) else 0.0,
        "last_observe_ts": prev_ig.get("last_observe_ts", 0.0) if isinstance(prev_ig.get("last_observe_ts"), (int, float)) else 0.0,
    }
    if idle_minutes is not None:
        ig["last_idle_minutes"] = idle_minutes

    # Observations simulate cooldown but must never suppress a later real block.
    # A future timestamp after a clock rollback is also inside the cooldown.
    last_block_ts = float(ig["last_block_ts"])
    if mode == "observe":
        last_block_ts = max(last_block_ts, float(ig["last_observe_ts"]))
    if last_block_ts > 0 and now - last_block_ts < cooldown_sec:
        if mode == "observe":
            return "allow", None
        ig["cooldown_bypass_count"] += 1
        return "allow", ig

    # A finished task or user message may reach the full log before the compact log
    # and initialNumSteps. Both modes must pass the same final confirmation.
    if not _full_tail_confirms_idle(full_path, steps[max(0, tail["boundary"]):]):
        return "allow", None

    if mode == "observe":
        ig["observed_count"] += 1
        ig["last_observe_ts"] = round(now, 3)
        return "observe", ig

    ig["blocked_count"] += 1
    ig["last_block_ts"] = round(now, 3)
    return "block", ig


def run_hook() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raw_in = sys.stdin.read()
    if not raw_in.strip():
        print("{}")
        return
    payload = json.loads(raw_in)
    event_name = str(payload.get("hookEventName") or "PreInvocation")
    if event_name != "PreInvocation":
        print("{}")
        return
    compact_path, full_path, state_path = find_transcript_files(payload)
    if compact_path is None or full_path is None or state_path is None:
        print("{}")
        return

    # One writer per conversation. Closing the descriptor releases the OS lock
    # even on process exit. Never unlink it: another process may own that inode.
    with state_path.with_suffix(".lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("{}")
            return
        _run_locked_hook(payload, compact_path, full_path, state_path)


def _legacy_tool_order(row: dict[str, Any], orders: tuple[tuple[str, ...], ...],
                       reorder_args: bool) -> dict[str, Any]:
    """Restore common host key orders without changing values or dropping unknown fields."""
    raw = row.get("tool_calls")
    if not isinstance(raw, list) or not raw:
        return row
    calls = []
    for call in raw:
        if not isinstance(call, dict):
            calls.append(call)
            continue
        keys = orders[min(len(calls), len(orders) - 1)]
        restored = {k: call[k] for k in keys if k in call}
        restored.update(call)
        args = call.get("args")
        if reorder_args and isinstance(args, dict):
            fields = ("Path", "StartLine", "EndLine", "Target", "Replacement", "CommandLine", "Cwd",
                      "Role", "TypeName", "Prompt", "Recipient", "Message", "questions")
            restored["args"] = {k: args[k] for k in fields if k in args}
            restored["args"].update(args)
        calls.append(restored)
    return {**row, "tool_calls": calls}


def _legacy_history_digest(
    compact_path: Path, full_path: Path, checkpoint: int, cache: dict[str, Any],
) -> str | None:
    """Recover missing history evidence without comparing mutable files or card profiles."""
    digest = cache.get("capture_sha256")
    if not isinstance(digest, str) or not digest or cache.get("up_to_step") != checkpoint - 1:
        return None
    try:
        doc, _ = _load_verified_capture(_capture_path_for_cp(full_path, checkpoint), digest)
    except (OSError, ValueError):
        return None
    meta = doc.get("meta")
    if (not isinstance(meta, dict) or meta.get("checkpoint") != checkpoint
            or meta.get("conversation_id") != infer_cid_from_transcript_path(full_path)
            or meta.get("transcript_prefix_sha256") != cache.get("prefix_sha256")):
        return None
    if meta.get("history_sha256"):
        return meta["history_sha256"]
    size = cache.get("prefix_bytes")
    expected = cache.get("prefix_sha256")
    if type(size) is not int or not expected or meta.get("transcript_prefix_bytes") != size:
        return None
    if _prefix_digest_up_to(compact_path, size, checkpoint) == expected:
        return _history_digest_before(compact_path, checkpoint)

# A v2 snapshot without a normalized digest can prove equivalence only by
    # reproducing its original bytes. Verify the usual host layout while measuring
    # the possible framing lengths. Key order never changes encoded length.
    keys = (("id", "name", "args"), ("name", "args", "id"), ("name", "id", "args"))
    preferred = (keys[1], keys[2], keys[0])
    history = hashlib.sha256()
    common = (hashlib.sha256(), hashlib.sha256())
    lengths = [0, 0]
    rows = extra_ascii = width = 0

    def envelope(row: dict[str, Any]) -> dict[str, Any]:
        ordered = {k: row[k] for k in ("step_index", "created_at", "type", "content") if k in row}
        ordered.update(row)
        return ordered

    try:
        with full_path.open("rb") as stream:
            for raw in stream:
                if not raw.strip():
                    continue
                row = json.loads(raw)
                index = row.get("step_index") if isinstance(row, dict) else None
                if type(index) is not int or index < 0:
                    return None
                if index >= checkpoint:
                    if index != checkpoint or row.get("type") != "CHECKPOINT":
                        return None
                    break
                canonical = _canonical_step(row)
                history.update(canonical)
                batch = row.get("tool_calls")
                if isinstance(batch, list):
                    width = max(width, min(3, len(batch)))
                restored = _legacy_tool_order(envelope(row), preferred, True)
                spaced = json.dumps(restored, ensure_ascii=False).encode("utf-8")
                for h, newline in zip(common, (b"\n", b"\r\n")):
                    h.update(spaced)
                    h.update(newline)
                rows += 1
                if not spaced.isascii():
                    extra_ascii += len(json.dumps(restored)) - len(spaced)
                lengths[0] += len(spaced)
                lengths[1] += len(canonical) - 1
            else:
                return None
        if any(h.hexdigest() == expected for h in common):
            return history.hexdigest()

        formats = [(compact, escaped, newline) for compact in (False, True)
                   for escaped in ((False, True) if extra_ascii else (False,))
                   for newline in (b"\n", b"\r\n")
                   if lengths[compact] + (int(escaped) - int(compact)) * extra_ascii + rows * len(newline) == size]
        if not formats:
            return None

        # Only the first three positions have distinct known encoders. Keep a
        # bounded set of whole-stream formats, never per-record combinations.
        patterns = {(a, b, c)[:width] for a in keys for b in keys for c in keys} if width else set()
        orders = [((),)] + sorted(patterns)
        variants = [((), False)] + [(order, reorder) for order in orders for reorder in (False, True)]
        hashes = [[hashlib.sha256() for _ in range(len(variants) + 1)] for fmt in formats]
        check = hashlib.sha256()
        # Leave at least half the default 10s hook budget for actual recovery.
        # Exhaustion means unknown, not equivalent. Never suppress a real edit.
        deadline = time.monotonic() + 4.0
        with full_path.open("rb") as stream:
            for raw in stream:
                if not raw.strip():
                    continue
                if time.monotonic() > deadline:
                    return None
                row = json.loads(raw)
                if not isinstance(row, dict) or type(row.get("step_index")) is not int:
                    return None
                if row["step_index"] >= checkpoint:
                    if (row["step_index"] == checkpoint and row.get("type") == "CHECKPOINT"
                            and check.digest() == history.digest()
                            and any(h.hexdigest() == expected for group in hashes for h in group)):
                        return history.hexdigest()
                    return None
                check.update(_canonical_step(row))
                ordered = envelope(row)
                for (compact, escaped, newline), group in zip(formats, hashes):
                    def encode(item: dict[str, Any]) -> bytes:
                        return json.dumps(item, ensure_ascii=escaped,
                                          separators=(",", ":") if compact else None).encode("utf-8") + newline
                    group[0].update(encode(row))
                    regular = encode(ordered)
                    for h, (order, reorder) in zip(group[1:], variants):
                        if order and row.get("tool_calls"):
                            h.update(encode(_legacy_tool_order(ordered, order, reorder)))
                        else:
                            h.update(regular)
    except (OSError, ValueError):
        return None
    return None


def _history_digest_before(path: Path, checkpoint: int, *, include_checkpoint: bool = False,
                           checkpoint_sha: str | None = None, visible: set[int] | None = None) -> str | None:
    """Recompute canonical history only on recovery paths with no usable byte match."""
    history = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for raw in stream:
                if not raw.strip():
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    record = None
                index = record.get("step_index") if isinstance(record, dict) else None
                if type(index) is not int or index < 0:
                    if not include_checkpoint:
                        return None
                    # Bind damaged pending rows byte-for-byte, separate from canonical JSON.
                    history.update(b"\xff" + hashlib.sha256(raw).digest())
                    continue
                if index >= checkpoint:
                    if index == checkpoint and record.get("type") == "CHECKPOINT":
                        if checkpoint_sha and hashlib.sha256(_canonical_step(record)).hexdigest() != checkpoint_sha:
                            return None
                        if include_checkpoint:
                            history.update(_canonical_step(record))
                        return history.hexdigest()
                    return None
                if visible is not None:
                    visible.add(index)
                    record = _comparison_step(record)
                history.update(_canonical_step(record))
    except (OSError, ValueError):
        return None
    return None


def _comparison_step(record: dict[str, Any]) -> dict[str, Any]:
    """Normalize equivalent transcript spellings only for cross-log comparison."""
    normalized = record.copy()
    calls = record.get("tool_calls")
    if calls is None or calls == []:
        normalized.pop("tool_calls", None)
    elif isinstance(calls, list):
        result = []
        for call in calls:
            if isinstance(call, dict):
                call = _comparison_id(call, call=True)
            result.append(call)
        normalized["tool_calls"] = result
    return _comparison_id(normalized)


def _comparison_id(obj: dict[str, Any], *, call: bool = False) -> dict[str, Any]:
    keys = ("id", "tool_call_id", "toolCallId") if call else ("tool_call_id", "toolCallId")
    ident = _tool_id(obj, call=call)
    if ident is None:
        # Preserve contradictory fields as evidence. They can match identical
        # history, but _PendingTools must never use them to confirm a result.
        return obj
    out = {k: v for k, v in obj.items() if k not in keys}
    if ident:
        out[keys[0]] = ident
    return out


@dataclass(frozen=True)
class _PendingProof:
    digest: str
    until: int
    extends_previous: bool


def _pending_proof(compact: Path, full: Path, checkpoint: int,
                   previous: str | None, until: int, ancestors: Any = None) -> _PendingProof | None:
    """Verify the saved portion and extend it in one pass, without storing transcript text."""
    visible: set[int] = set()
    compact_sha = _history_digest_before(compact, checkpoint, include_checkpoint=True, visible=visible)
    if not compact_sha:
        return None
    try:
        lineage = resolve_fork_ancestors(full if read_first_step_info(full) else compact, ancestors)
        fork = _fork_digest(lineage)
        history = hashlib.sha256()
        covered = 0

        def seal() -> str:
            if not fork and not covered:
                return compact_sha
            proof = history.copy()
            proof.update(fork.encode("ascii"))
            proof.update(compact_sha.encode("ascii"))
            return proof.hexdigest()

        prior = seal() if until == 0 else None
        if full.is_file():
            with full.open("r", encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    row = _parse_archive_step(line)
                    if row is None:
                        continue
                    index = row["step_index"]
                    if index >= checkpoint:
                        break
                    if index not in visible:
                        if index < covered:
                            return None
                        history.update(_canonical_step(_comparison_step(row)))
                        covered = index + 1
                        if covered == until:
                            prior = seal()
        # An absent or truncated witness can never replace stronger evidence.
        if prior is None and until - 1 not in visible:
            return None
        return _PendingProof(seal(), covered, bool(previous) and prior == previous)
    except (OSError, ValueError):
        return None


def _checkpoint_agrees(compact_path: Path, full_path: Path, checkpoint: int) -> bool:
    """Match a compact subset in one pass. A damaged row can explain a gap,
    never a conflicting valid step or the checkpoint itself.
    """
    try:
        with compact_path.open("r", encoding="utf-8", errors="replace") as compact, \
                full_path.open("r", encoding="utf-8", errors="replace") as full:
            right = None
            gaps = 0
            previous = -1
            for line in compact:
                left = _parse_archive_step(line)
                if left is None:
                    continue
                index = left["step_index"]
                while right is None or right["step_index"] < index:
                    raw = full.readline()
                    if not raw:
                        return False
                    right = _parse_archive_step(raw)
                    if right is None:
                        gaps += bool(raw.strip())
                    else:
                        if right["step_index"] <= previous:
                            return False
                        previous = right["step_index"]
                        if previous < index:
                            gaps = 0
                if right["step_index"] > index:
                    if gaps and index < checkpoint:
                        gaps -= 1
                        continue
                    return False
                if left != right:
                    a, b = _comparison_step(left), _comparison_step(right)
                    if (any(a.get(k) != b.get(k) for k in ("type", "tool_calls", "tool_call_id", "toolCallId"))
                            or any((a.get(k) or "") != (b.get(k) or "") for k in ("content", "status"))):
                        return False
                if index >= checkpoint:
                    return index == checkpoint and right.get("type") == "CHECKPOINT"
                right = None
                gaps = 0
    except (OSError, ValueError):
        return False
    return False


def _retry_matches_capture(retry: Path, full_path: Path, checkpoint: int) -> bool:
    """Only retry an aged first checkpoint when the failed delivery still matches."""
    try:
        digest = retry.read_text(encoding="ascii")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            return False
        doc, _ = _load_verified_capture(_capture_path_for_cp(full_path, checkpoint), digest)
        meta = doc["meta"]
        if meta["checkpoint"] != checkpoint or meta["conversation_id"] != infer_cid_from_transcript_path(full_path):
            return False
        checkpoint_sha = meta.get("checkpoint_sha256")
        if not checkpoint_sha or ((meta.get("fork_sha256") or meta.get("fork_incomplete"))
                                 and not _fork_matches(full_path, meta)):
            return False
        if (meta["transcript_prefix_sha256"] and _prefix_digest_up_to(
                full_path, meta["transcript_prefix_bytes"], checkpoint, checkpoint_sha) == meta["transcript_prefix_sha256"]):
            return True
        # Permit a JSON rewrite only against the verified capture's normalized
        # history. Do not guess across a damaged row or a different checkpoint.
        digest = meta.get("history_sha256")
        return bool(digest) and digest == _history_digest_before(full_path, checkpoint, checkpoint_sha=checkpoint_sha)
    except (OSError, ValueError, TypeError, KeyError):
        return False


def _run_locked_hook(payload: dict[str, Any], compact_path: Path, full_path: Path, state_path: Path) -> None:
    legacy_state_path = state_path.parent / "rehydrate_state.json"
    read_state_path = state_path if state_path.is_file() else (legacy_state_path if legacy_state_path.is_file() else None)
    state, had_state = _read_hook_state(read_state_path)
    prev_cp = state.get("last_rehydrated_checkpoint")
    prev_offset = state.get("checked_offset") or 0
    prev_tokens = state.get("last_ctx_tokens") or 0
    nudge_epoch = state.get("last_nudge_epoch")
    cached_ancestors = state.get("fork_ancestors")
    sealed_cache = state.get("sealed_cache")
    pending_checkpoint = state.get("pending_checkpoint")
    pending_sha = state.get("pending_sha256")
    pending_until = state.get("pending_until", 0)
    if type(pending_until) is not int or pending_until < 0:
        pending_sha, pending_until = None, 0
    idle_guard_state = state.get("idle_guard")

    prev_prefix_sha = state.get("checked_prefix_sha256", "")

    latest_cp, max_step, new_offset, latest_tokens, saw_nudge, scanned_prefix_sha = scan_compact_tail(
        compact_path, prev_offset, prev_cp, prev_tokens, prev_prefix_sha, return_prefix_sha=True,
    )
    if prev_cp is not None and (latest_cp is None or latest_cp < prev_cp):
        # A rewind in only one log cannot revoke an established worker identity
        # or justify issuing a card for an earlier checkpoint.
        if full_path.is_file() and _verified_worker_context(full_path, sealed_cache, None) is not None:
            complete, _, _ = _locate_checkpoint_and_guard(full_path, prev_cp)
            if complete and complete[-1] == prev_cp:
                print("{}")
                return
        if latest_cp is None:
            sealed_cache = None
    idle_action, updated_ig = _maybe_guard_idle_wakeup(payload, compact_path, full_path, state, checkpoint=latest_cp)
    if updated_ig is not None:
        idle_guard_state = updated_ig
        if idle_action == "block":
            saved = save_state(
                state_path, prev_cp, prev_offset, cached_ancestors, prev_tokens,
                nudge_epoch, sealed_cache,
                checked_prefix_sha256=prev_prefix_sha,
                pending_checkpoint=pending_checkpoint,
                pending_sha256=pending_sha,
                pending_until=pending_until,
                idle_guard=idle_guard_state,
            )
            # Do not block if we cannot persist the cooldown.
            print(json.dumps({"terminationBehavior": "terminate"} if saved else {}))
            return

    cur_epoch = latest_cp if latest_cp is not None else -1
    if saw_nudge:
        nudge_epoch = cur_epoch

    retry = state_path.with_suffix(".retry")

    def commit(ancestors: list[dict[str, Any]] | None, cache: dict[str, Any] | None) -> bool:
        # A temporary rewind cannot acknowledge or forget an outstanding checkpoint.
        retain = pending_checkpoint is not None and (latest_cp is None or latest_cp < pending_checkpoint)
        saved = save_state(state_path, latest_cp, new_offset, ancestors, latest_tokens, nudge_epoch, cache,
                           checked_prefix_sha256=scanned_prefix_sha, idle_guard=idle_guard_state,
                           pending_checkpoint=pending_checkpoint if retain else None,
                           pending_sha256=pending_sha, pending_until=pending_until)
        if saved and not retain and latest_cp is not None and retry.is_file():
            try:
                retry.unlink()
            except OSError:
                pass
        return saved

    def defer_checkpoint(proof: _PendingProof | None = None) -> None:
        if proof is None:
            proof = _pending_proof(compact_path, full_path, latest_cp, None, 0, cached_ancestors)
        if not proof or (pending_checkpoint == latest_cp and proof.digest == pending_sha
                         and proof.until == pending_until):
            return
        save_state(state_path, prev_cp, prev_offset, cached_ancestors, prev_tokens,
                   state.get("last_nudge_epoch"), sealed_cache,
                   checked_prefix_sha256=prev_prefix_sha, pending_checkpoint=latest_cp,
                   pending_sha256=proof.digest, pending_until=proof.until,
                   idle_guard=idle_guard_state)

    # A checkpoint number alone does not identify a revision.
    refresh = repair_only = False
    if latest_cp is not None and latest_cp == prev_cp and sealed_cache:
        # Older hooks could acknowledge an in-memory result after a write error.
        # Backfill that snapshot, but do not resend the already delivered card.
        repair_only = (sealed_cache.get("up_to_step") == latest_cp - 1
                       and sealed_cache.get("capture_path") == "")
        refresh = repair_only
        size = sealed_cache.get("prefix_bytes")
        digest = sealed_cache.get("prefix_sha256")
        if (sealed_cache.get("up_to_step") == latest_cp - 1 and type(size) is int
                and size >= 0 and digest and full_path.is_file()):
            st = full_path.stat()
            stamp = [st.st_size, st.st_mtime_ns]
            if (sealed_cache.get("full_stamp") != stamp or new_offset < prev_offset
                    or (new_offset == prev_offset and scanned_prefix_sha != prev_prefix_sha)):
                refresh = repair_only or _prefix_digest_up_to(
                    full_path, size, latest_cp, sealed_cache.get("checkpoint_sha256")) != digest
                if not refresh:
                    sealed_cache["full_stamp"] = stamp
        if (sealed_cache.get("fork_sha256") or sealed_cache.get("fork_incomplete")) and not _fork_matches(
                full_path, sealed_cache, cached_ancestors=cached_ancestors):
            refresh = True

    if latest_cp is None or (latest_cp == prev_cp and not refresh):
        nudge_enabled = os.environ.get("AGY_RECALL_NUDGE", os.environ.get("AGY_REHYDRATE_NUDGE", "1")).strip() != "0"
        try:
            hw_limit = int(os.environ.get("AGY_RECALL_HIGH_WATER", os.environ.get("AGY_REHYDRATE_HIGH_WATER", str(DEFAULT_HIGH_WATER_TOKENS))))
        except ValueError:
            hw_limit = DEFAULT_HIGH_WATER_TOKENS

        if (
            nudge_enabled
            and latest_tokens >= hw_limit
            and nudge_epoch != cur_epoch
            and not _is_subagent_payload(payload, transcript=full_path if full_path.is_file() else compact_path,
                                         sealed_cache=sealed_cache, checkpoint=latest_cp)
        ):
            nudge_epoch = cur_epoch
            if not commit(cached_ancestors, sealed_cache):
                print("{}")
                return
            nudge_msg = (
                f"{NUDGE_PREFIX} | tokens={latest_tokens}] "
                "Context usage has crossed ~88% of the window and auto-compaction is approaching. "
                "Persist any critical progress/decisions to Brain artifacts (`task.md` or plan doc) at natural boundaries; "
                "if finishing a milestone, manual `/compact` provides zero-lag full state rehydration."
            )
            print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": nudge_msg}}]}, ensure_ascii=False))
            return

        commit(cached_ancestors, sealed_cache)
        print("{}")
        return

    checkpoints, _, already_done = _locate_checkpoint_and_guard(full_path, latest_cp) if full_path.is_file() else ([], "", False)
    fresh = max_step - latest_cp <= FRESH_CHECKPOINT_MAX_GAP
    first_observation = not had_state or (prev_cp is None and prev_offset == 0 and pending_checkpoint is not None)
    # Appends and serialization changes preserve the pending grant. A rewind,
    # replaced history or legacy bare step number must not bypass the age limit.
    proof = None
    if pending_checkpoint == latest_cp and pending_sha:
        proof = _pending_proof(compact_path, full_path, latest_cp, pending_sha, pending_until, cached_ancestors)
        if not proof or (not proof.extends_previous and not fresh):
            # Incomplete or conflicting evidence: neither consume nor transfer the grant.
            print("{}")
            return
    same_pending = proof is not None and proof.extends_previous
    if not checkpoints or checkpoints[-1] != latest_cp:
        if fresh or same_pending:
            defer_checkpoint(proof)
        print("{}")
        return

    expired = not fresh and not same_pending and (first_observation or pending_checkpoint == latest_cp)
    skip_expired = expired and not _retry_matches_capture(retry, full_path, latest_cp)
    # A retained compact grant must never authorize a different full history.
    # Check before trusting a delivery marker that could belong to that other history.
    if not refresh and not skip_expired and not _checkpoint_agrees(compact_path, full_path, latest_cp):
        if fresh or same_pending:
            defer_checkpoint(proof)
        print("{}")
        return

    if (already_done and not refresh) or skip_expired:
        ancestors = resolve_fork_ancestors(full_path, cached_ancestors)
        commit(ancestors, sealed_cache)
        print("{}")
        return

    ws_paths: list[str] = []
    if isinstance(payload.get("workspacePaths"), list):
        ws_paths.extend(str(x) for x in payload["workspacePaths"] if x)
    if payload.get("cwd"):
        ws_paths.append(str(payload["cwd"]))

    ancestors = resolve_fork_ancestors(full_path, cached_ancestors)
    if sealed_cache and sealed_cache.get("fork_sha256") and cached_ancestors:
        # A temporary truncation or unavailable ancestor is not evidence of a
        # changed assignment. Keep the last complete card until the chain returns.
        previous = [seg for seg in cached_ancestors if isinstance(seg, dict)]
        child = infer_cid_from_transcript_path(full_path)
        # A promoted full log can subsume an older grandparent segment.
        unavailable = not ancestors or (len(ancestors) < len(previous) and ancestors[0]["min_step"] != 0)
        for old, new in zip(reversed(previous), reversed(ancestors)):
            if old.get("cid") != new["cid"]:
                # Only authoritative evidence may replace a delivered branch.
                # A correction may also shorten or lengthen the complete chain.
                _, _, explicit = load_history_fork_hints(full_path.parents[3])
                unavailable = explicit.get(child) != new["cid"] or ancestors[0]["min_step"] != 0
                break
            if (Path(str(old.get("path"))).name == "transcript_full.jsonl"
                    and Path(new["path"]).name != "transcript_full.jsonl"):
                unavailable = True
                break
            child = new["cid"]
        first = read_first_step_info(full_path)
        if unavailable and first and first[0] > 0:
            print("{}")
            return
    if refresh and sealed_cache and not sealed_cache.get("history_sha256") and not already_done:
        previous_history = _legacy_history_digest(compact_path, full_path, latest_cp, sealed_cache)
        if previous_history:
            # Preserve the old delivery proof before replacing its only snapshot.
            # A failed migration must leave both the old cursor and capture usable.
            sealed_cache = {**sealed_cache, "history_sha256": previous_history}
            if not save_state(state_path, prev_cp, prev_offset, cached_ancestors, prev_tokens,
                              state.get("last_nudge_epoch"), sealed_cache, checked_prefix_sha256=prev_prefix_sha,
                              pending_checkpoint=pending_checkpoint, pending_sha256=pending_sha, pending_until=pending_until,
                              idle_guard=idle_guard_state):
                print("{}")
                return
    before = full_path.stat()
    role = _explicit_subagent_role(payload)
    parents = _parent_ids(payload, os.environ)
    res = build_rehydration(
        full_path, up_to_checkpoint_step=latest_cp, ancestors=ancestors, workspace_paths=ws_paths,
        sealed_cache=None if refresh else sealed_cache, require_exact_checkpoint=True,
        explicit_subagent=role, parent_ids=parents, role_cache=sealed_cache,
    )
    if res is None:
        print("{}")
        return

    _, stats = res
    if not stats["capture_path"]:
        # Never acknowledge or inject an opening backed only by in-memory data.
        defer_checkpoint(proof)
        print("{}")
        return
    cache = stats["sealed_cache"]
    cache["full_stamp"] = [before.st_size, before.st_mtime_ns]
    if (refresh and sealed_cache and sealed_cache.get("history_sha256") == cache["history_sha256"]
            and sealed_cache.get("fork_sha256") == cache.get("fork_sha256")):
        repair_only = True
    deliver = not (repair_only or already_done or stats["already_delivered"])
    saved = commit(ancestors, cache)
    if not saved and deliver and first_observation:
        # The primary state path may be unwritable. A partial digest is never trusted.
        try:
            retry.write_text(cache["capture_sha256"], encoding="ascii")
        except OSError:
            pass
    if not saved or not deliver:
        print("{}")
        return
    chunks: list[str] = stats.get("chunks") or [res[0]]
    inject_steps = [{"systemMessage": {"systemMessage": chunk}} for chunk in chunks if chunk]
    print(json.dumps({"injectSteps": inject_steps}, ensure_ascii=False))


def main() -> None:
    if len(sys.argv) > 1:
        try:
            sys.exit(run_cli(sys.argv[1:]))
        except Exception as exc:
            capped = any(arg.partition("=")[0] in ("--max-bytes", "--max-output-bytes") for arg in sys.argv[1:])
            print(f"Error: {exc}", file=sys.stderr if capped or isinstance(exc, _OutputBudgetError) else sys.stdout)
            sys.exit(1)
    try:
        run_hook()
    except Exception:
        print("{}")


if __name__ == "__main__":
    main()
