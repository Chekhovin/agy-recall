#!/usr/bin/env python3
"""agy-recall — Antigravity PreInvocation hook + on-demand archive recall CLI (v4).

Lossless post-compaction state rehydration, cross-/fork lineage resolution, immutable
checkpoint captures, LoopX-inspired progressive opening + unread file coverage maps,
and zero-overhead on-demand archive recall CLI (--list, --select, batch --expand,
byte-cursor --step pagination, and filtered --search).
"""

from __future__ import annotations

import argparse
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
from typing import Any
from urllib.parse import unquote, urlparse

CAPTURE_SCHEMA_VERSION = "agy_recall_capture_v1"
MARKER_SCAN_PREFIXES = ("[AGY-RECALL", "[POST-COMPACT REHYDRATION")
MARKER_PREFIX = "[AGY-RECALL v4"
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
TOOL_TS_HEADER_RE = re.compile(
    r"\A(?:Created At:\s*[^\n]+\n)?(?:Completed At:\s*[^\n]+\n)?(?:Command exited with code (\d+)\.\n+)?(?:Command output:\n)?",
    re.S,
)
SUBAGENT_MSG_RE = re.compile(
    r"\[Message\]\s+timestamp=[^\s]+\s+sender=([0-9a-fA-F-]{8,64})(?:\s+priority=[^\s]+)?\s+content=(.*)",
    re.S,
)
SUBAGENT_CREATED_RE = re.compile(r'"conversationId"\s*:\s*"([0-9a-fA-F-]{8,64})"')
BG_TASK_DONE_RE = re.compile(
    r'\[Message\]\s+timestamp=[^\s]+\s+sender=([^\s]+/task-\d+)(?:\s+priority=[^\s]+)?\s+content=Task id "([^"]+)" finished with result:\s*(.*)',
    re.S,
)
SERVER_RESTART_RE = re.compile(
    r"All your subagents and background tasks have been stopped due to server restart",
    re.I,
)
WAIT_FILLER_RE = re.compile(
    r"(?:正在等待|正在等[^\n]{0,30}(?:返回|结果|完成)|等待[^\n]{0,30}(?:返回|结果)|waiting for [^\n]{0,40} to finish)",
    re.I,
)
DIALOGUE_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$")
CMD_PATH_TOKEN_RE = re.compile(r"""(?:["']([^"'\r\n]{3,220})["']|([A-Za-z0-9_./\\~:-]{3,180}))""")
BACKTICK_RUN_RE = re.compile(r"`+")
FENCE_LINE_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "last_step": self.last_step,
            "modified": self.modified,
            "is_scratch": self.is_scratch,
            "via_cmd": self.via_cmd,
            "is_dep": self.is_dep,
            "ranges": [list(r) for r in self.ranges[-16:]],
            "edit_anchors": self.edit_anchors[-6:],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> FileTouch:
        return cls(
            path=str(d.get("path", "")),
            last_step=int(d.get("last_step", 0)),
            modified=bool(d.get("modified", False)),
            is_scratch=bool(d.get("is_scratch", False)),
            via_cmd=bool(d.get("via_cmd", False)),
            is_dep=bool(d.get("is_dep", False)),
            ranges=[(int(r[0]), int(r[1])) for r in (d.get("ranges") or []) if isinstance(r, list) and len(r) == 2],
            edit_anchors=[str(a) for a in (d.get("edit_anchors") or [])],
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
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> SubagentRecord:
        return cls(
            cid=str(d.get("cid", "")),
            role=str(d.get("role", "subagent")),
            subagent_type=str(d.get("subagent_type", "agent")),
            spawn_step=int(d.get("spawn_step", 0)),
            last_step=int(d.get("last_step", 0)),
            status=str(d.get("status", "Running")),
            prompt_head=str(d.get("prompt_head", "")),
            reply_excerpt=str(d.get("reply_excerpt", d.get("reply", ""))),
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


def strip_system_wrapper(content: str) -> str:
    """Strip Antigravity host <SYSTEM_MESSAGE> preamble without touching subagent payloads."""
    s = (content or "").lstrip()
    m = SYS_MSG_WRAPPER_RE.match(s)
    if m:
        return s[m.end():].lstrip()
    if s.startswith("<SYSTEM_MESSAGE>"):
        return s[len("<SYSTEM_MESSAGE>"):].lstrip()
    return s


def is_recall_system_msg(content: str) -> bool:
    """Strict header-anchored check for host-injected agy-recall messages; never matches subagent quotes."""
    if not content:
        return False
    if SUBAGENT_MSG_RE.search(content):
        return False
    body = strip_system_wrapper(content)
    return any(body.startswith(p) for p in MARKER_SCAN_PREFIXES)


def is_nudge_system_msg(content: str) -> bool:
    """Strict header-anchored check for agy-recall high-water nudges; never matches subagent quotes."""
    if not content:
        return False
    if SUBAGENT_MSG_RE.search(content):
        return False
    body = strip_system_wrapper(content)
    return any(body.startswith(p) for p in NUDGE_SCAN_PREFIXES)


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
        if os.name == "nt" and len(p) >= 3 and p[0] == "/" and p[2] == ":":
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
        (max(1, min(total_lines, a)), max(1, min(total_lines, b)))
        for a, b in intervals
        if a <= b and total_lines > 0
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


def format_intervals(intervals: list[tuple[int, int]], limit: int = 6) -> str:
    if not intervals:
        return "none"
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
    read_merged = merge_intervals(touch.ranges, total, gap=1) if touch.ranges else ([] if touch.via_cmd else [(1, min(total, 800))])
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
    text: str = meta["text"]
    lines: list[str] = meta["lines"]
    total: int = meta["total_lines"]
    sha12: str = meta["sha256"]

    if total == 0:
        clipped = clip_utf8_head_tail(text, max_bytes, 0.68, "... [truncated in middle; read_file for full content] ...")
        return clipped, {"total_lines": 0, "sha256": sha12, "mounted_ranges": [], "full": True}

    # Try exact numbered full file first so line numbers match read_file consistently.
    full_header = f"// Total lines: {total} (full file, sha256:{sha12})\n"
    numbered_full = full_header + "\n".join(f"{ln}: {line}" for ln, line in enumerate(lines, start=1))
    if utf8_len(numbered_full) <= max_bytes:
        return numbered_full, {"total_lines": total, "sha256": sha12, "mounted_ranges": [(1, total)], "full": True}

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
        if utf8_len(out) <= max_bytes:
            return out, {"total_lines": total, "sha256": sha12, "mounted_ranges": selected, "full": False}
        clipped = clip_utf8_head_tail(
            out,
            max(128, max_bytes),
            0.68,
            "... [excerpt clipped to fit budget; use read_file with StartLine/EndLine] ...",
        )
        return clipped, {"total_lines": total, "sha256": sha12, "mounted_ranges": selected, "full": False}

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
    if utf8_len(out) <= max_bytes:
        return out, {"total_lines": total, "sha256": sha12, "mounted_ranges": selected, "full": False}
    clipped = clip_utf8_head_tail(out, max_bytes, 0.7, "... [excerpt clipped to fit budget] ...")
    return clipped, {"total_lines": total, "sha256": sha12, "mounted_ranges": selected, "full": False}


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
                obj = json.loads(raw.decode("utf-8", "replace"))
                sidx = obj.get("step_index")
                if isinstance(sidx, int):
                    return sidx, parse_iso_epoch(obj.get("created_at"))
    except (OSError, json.JSONDecodeError):
        return None
    return None


def detect_subagent_transcript(jsonl_path: Path) -> bool:
    """Fast heuristic on first ~12 lines: true when session starts as a subagent/worker (no USER_INPUT)."""
    try:
        saw_user = False
        saw_sys_or_ephem = False
        with open(jsonl_path, "rb") as f:
            for _ in range(12):
                raw = f.readline()
                if not raw:
                    break
                if not raw.strip():
                    continue
                obj = json.loads(raw.decode("utf-8", "replace"))
                stype = obj.get("type")
                if stype == "USER_INPUT":
                    saw_user = True
                    break
                if stype in ("SYSTEM_MESSAGE", "EPHEMERAL_MESSAGE"):
                    saw_sys_or_ephem = True
        return (not saw_user) and saw_sys_or_ephem
    except (OSError, json.JSONDecodeError):
        return False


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
            except json.JSONDecodeError:
                continue
            sidx = obj.get("step_index")
            if not isinstance(sidx, int):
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
                if step_pat.search(raw[:160]):
                    try:
                        obj = json.loads(raw.decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        continue
                    if obj.get("step_index") == target_step:
                        return (last_step or target_step), parse_iso_epoch(obj.get("created_at"))
        return None
    except OSError:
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
                except json.JSONDecodeError:
                    continue
                cid = obj.get("conversationId")
                ws = obj.get("workspace")
                if isinstance(cid, str) and cid:
                    if isinstance(ws, str) and ws:
                        norm_ws = normalize_workspace_uri(ws)
                        if norm_ws:
                            cid_workspaces.setdefault(cid, set()).add(norm_ws)
                    if obj.get("display") == "/fork" and isinstance(obj.get("timestamp"), (int, float)):
                        fork_events.append((cid, float(obj["timestamp"]) / 1000.0))
        except OSError:
            pass

    db_path = parent_dir / "conversation_summaries.db"
    if db_path.is_file():
        conn = None
        try:
            conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=0.8)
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
                    except json.JSONDecodeError:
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


def validate_cached_ancestors(cached: Any, cur_first_step: int) -> list[dict[str, Any]] | None:
    if not isinstance(cached, list) or not cached:
        return None
    cleaned: list[dict[str, Any]] = []
    for item in cached:
        if not isinstance(item, dict):
            return None
        p_str, cid, s_min, s_max = item.get("path"), item.get("cid"), item.get("min_step"), item.get("max_step")
        if (
            not isinstance(p_str, str) or not isinstance(cid, str)
            or not isinstance(s_min, int) or not isinstance(s_max, int)
            or s_min > s_max or not Path(p_str).is_file()
        ):
            return None
        cleaned.append({"cid": cid, "path": p_str, "min_step": s_min, "max_step": s_max})
    for idx in range(len(cleaned) - 1):
        if cleaned[idx]["max_step"] + 1 != cleaned[idx + 1]["min_step"]:
            return None
    return cleaned if cleaned[-1]["max_step"] + 1 == cur_first_step else None


def resolve_fork_ancestors(full_path: Path, cached_ancestors: Any = None) -> list[dict[str, Any]]:
    first_info = read_first_step_info(full_path)
    if first_info is None or first_info[0] <= 0:
        return []
    cur_first_step, cur_first_epoch = first_info
    valid_cache = validate_cached_ancestors(cached_ancestors, cur_first_step)
    if valid_cache is not None:
        return valid_cache

    parts = full_path.parts
    if len(parts) < 5 or parts[-2] != "logs" or parts[-3] != ".system_generated":
        return []
    brain_dir = full_path.parents[3]
    if not brain_dir.is_dir():
        return []

    cid_workspaces, fork_events, explicit_parents = load_history_fork_hints(brain_dir)
    cur_cid = infer_cid_from_transcript_path(full_path)
    visited: set[str] = {cur_cid}
    ancestors_rev: list[dict[str, Any]] = []
    child_cid, child_first_step, child_first_epoch = cur_cid, cur_first_step, cur_first_epoch

    for _ in range(MAX_FORK_DEPTH):
        if child_first_step <= 0:
            break
        need_prev = child_first_step - 1
        child_ws = cid_workspaces.get(child_cid, set())
        expected_parent = explicit_parents.get(child_cid, "")
        best_score: tuple[int, int, int, int, float] | None = None
        best_seg: tuple[str, Path, int, float | None] | None = None

        try:
            cand_dirs = list(brain_dir.iterdir())
        except OSError:
            break

        for cand_dir in cand_dirs:
            cand_cid = cand_dir.name
            if cand_cid in visited or not cand_dir.is_dir():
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

            explicit_match = int(bool(expected_parent and cand_cid == expected_parent))
            fork_cmd_match = int(any(
                fcid == cand_cid
                and (prev_epoch is None or fts >= prev_epoch - 5.0)
                and (child_first_epoch is None or fts <= child_first_epoch + 5.0)
                for fcid, fts in fork_events
            ))
            cand_ws = cid_workspaces.get(cand_cid, set())
            same_ws = int(bool(child_ws and cand_ws and (child_ws & cand_ws)))
            exact_tip = int(cand_last_step == need_prev)
            score = (explicit_match, fork_cmd_match, same_ws, exact_tip, -time_delta)
            if best_score is None or score > best_score:
                best_score = score
                best_seg = (cand_cid, cand_full, cand_first[0], cand_first[1])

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
    return compact_path, (full_path if full_path.is_file() else compact_path), logs_dir / "recall_state.json"


def resolve_cid_to_transcript(cid_or_prefix: str) -> Path | None:
    q = (cid_or_prefix or "").strip()
    if not q:
        return None
    for prod in ("antigravity", "antigravity-cli", "antigravity-ide"):
        bdir = Path.home() / ".gemini" / prod / "brain"
        if not bdir.is_dir():
            continue
        exact = bdir / q / ".system_generated" / "logs" / "transcript_full.jsonl"
        if exact.is_file():
            return exact
        exact_c = bdir / q / ".system_generated" / "logs" / "transcript.jsonl"
        if exact_c.is_file():
            return exact_c
        matches = sorted(bdir.glob(f"{q}*"), key=lambda p: p.stat().st_mtime if p.is_dir() else 0, reverse=True)
        for m in matches:
            fp = m / ".system_generated" / "logs" / "transcript_full.jsonl"
            if fp.is_file():
                return fp
            cp = m / ".system_generated" / "logs" / "transcript.jsonl"
            if cp.is_file():
                return cp
    return None


def scan_compact_tail(
    compact_path: Path, prev_offset: int, prev_cp: int | None, prev_ctx_tokens: int = 0
) -> tuple[int | None, int, int, int, bool]:
    st_size = compact_path.stat().st_size
    if st_size == prev_offset and prev_offset > 0:
        return prev_cp, -1, st_size, prev_ctx_tokens, False
    use_incremental = False
    if 0 < prev_offset < st_size:
        with open(compact_path, "rb") as fb_chk:
            fb_chk.seek(prev_offset - 1)
            use_incremental = fb_chk.read(1) == b"\n"
    latest_cp = prev_cp if use_incremental else None
    latest_tokens = prev_ctx_tokens if use_incremental else 0
    has_nudge = False
    max_step = -1
    with open(compact_path, "rb") as fb:
        if use_incremental:
            fb.seek(prev_offset)
        for raw_line in fb:
            if not raw_line.strip():
                continue
            need_parse = (
                b'"CHECKPOINT"' in raw_line
                or b'"input_tokens"' in raw_line
                or b"AGY-RECALL HIGH-WATER NUDGE" in raw_line
                or b"PRE-COMPACT HIGH-WATER NUDGE" in raw_line
            )
            if need_parse:
                try:
                    obj = json.loads(raw_line.decode("utf-8", "replace"))
                    sidx = obj.get("step_index", -1)
                    if isinstance(sidx, int):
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
            else:
                m = re.search(rb'"step_index"\s*:\s*(\d+)', raw_line[:128])
                if m:
                    max_step = max(max_step, int(m.group(1)))
    return latest_cp, max_step, st_size, latest_tokens, has_nudge


def _split_section_fence_safe(sec: str, limit_b: int) -> list[str]:
    """Split an oversized section without leaving unclosed markdown code fences across parts."""
    if utf8_len(sec) <= limit_b:
        return [sec]
    blocks: list[str] = []
    cur_lines: list[str] = []
    cur_b = 0
    open_fence: str | None = None
    open_lang: str = ""

    for ln in sec.splitlines():
        ln_b = utf8_len(ln) + 1
        fm = FENCE_LINE_RE.match(ln.strip())
        # Reserve space to safely close an open fence if we need to flush.
        close_reserve = (utf8_len(open_fence) + 2) if open_fence else 0

        if ln_b > limit_b - close_reserve - 16:
            if cur_lines:
                if open_fence:
                    cur_lines.append(open_fence)
                blocks.append("\n".join(cur_lines))
                cur_lines = [f"{open_fence}{open_lang}"] if open_fence else []
                cur_b = utf8_len(cur_lines[0]) + 1 if cur_lines else 0
            chunk_ln = slice_utf8_head(ln, max(64, limit_b - close_reserve - 32))
            cur_lines.append(chunk_ln)
            cur_b += utf8_len(chunk_ln) + 1
            continue

        if cur_b + ln_b + close_reserve > limit_b and cur_lines:
            if open_fence:
                cur_lines.append(open_fence)
            blocks.append("\n".join(cur_lines))
            cur_lines = [f"{open_fence}{open_lang}"] if open_fence else []
            cur_b = utf8_len(cur_lines[0]) + 1 if cur_lines else 0

        cur_lines.append(ln)
        cur_b += ln_b
        if fm:
            marker = fm.group(1)
            rest = fm.group(2).strip()
            if open_fence is None:
                open_fence = marker
                open_lang = rest
            elif marker[0] == open_fence[0] and len(marker) >= len(open_fence) and not rest:
                open_fence = None
                open_lang = ""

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
        iv = int(str(val).strip().strip('"'))
        return iv if iv > 0 else None
    except (ValueError, TypeError):
        return None


def _clean_tool_output(raw: str, max_bytes: int) -> tuple[str, str]:
    exit_code = ""
    m = TOOL_TS_HEADER_RE.match(raw or "")
    if m and m.group(1) is not None:
        exit_code = m.group(1)
    cleaned = TOOL_TS_HEADER_RE.sub("", raw or "").strip()
    if not cleaned:
        return "", exit_code
    return clip_utf8_head_tail(cleaned, max_bytes, head_ratio=0.35, marker="... [tool output middle omitted] ..."), exit_code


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
    for k, ft in sorted(touch_map.items(), key=lambda item: item[1].last_step, reverse=True):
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
                candidates[pkey] = (cstr, _prio(child.name.lower()), int(child.stat().st_mtime) % 100000)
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
            if not raw.strip():
                continue
            if b'"CHECKPOINT"' not in raw and b"AGY-RECALL" not in raw and b"POST-COMPACT REHYDRATION" not in raw:
                if up_to_checkpoint_step is not None:
                    m = re.search(rb'"step_index"\s*:\s*(\d+)', raw[:128])
                    if m and int(m.group(1)) > up_to_checkpoint_step:
                        break
                continue
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                continue
            step_idx = obj.get("step_index", -1)
            if up_to_checkpoint_step is not None and step_idx > up_to_checkpoint_step:
                break
            stype = obj.get("type")
            if stype == "CHECKPOINT":
                checkpoints.append(step_idx)
                cp_contents[step_idx] = str(obj.get("content") or "")
                last_cp = step_idx
            elif stype == "SYSTEM_MESSAGE" and last_cp is not None:
                if is_recall_system_msg(str(obj.get("content") or "")):
                    already_rehydrated_after.add(last_cp)
    if not checkpoints:
        return [], "", False
    target_cp = checkpoints[-1]
    return checkpoints, cp_contents.get(target_cp, ""), (target_cp in already_rehydrated_after)


def _prefix_digest_up_to(full_path: Path, byte_limit: int) -> str | None:
    try:
        if byte_limit <= 0 or full_path.stat().st_size < byte_limit:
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
        return h.hexdigest()
    except OSError:
        return None


CAPTURE_FILENAME_RE = re.compile(r"^recall_capture_cp(\d+)\.json$")


def _capture_sort_key(path: Path) -> tuple[int, float]:
    m = CAPTURE_FILENAME_RE.match(path.name)
    cp_num = int(m.group(1)) if m else -1
    try:
        mt = path.stat().st_mtime
    except OSError:
        mt = 0.0
    return cp_num, mt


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
        # Keep only the latest MAX_KEPT_CAPTURES capture snapshots per session (ordered by checkpoint number, then mtime).
        existing = sorted(
            full_path.parent.glob("recall_capture_cp*.json"),
            key=_capture_sort_key,
            reverse=True,
        )
        for old_p in existing[MAX_KEPT_CAPTURES:]:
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
    if not isinstance(doc, dict) or doc.get("schema_version") != CAPTURE_SCHEMA_VERSION:
        raise ValueError(f"Unsupported or corrupted capture schema in '{cap_path.name}'")
    return doc, actual


def _load_previous_capture_if_verified(
    full_path: Path,
    sealed_cache: dict[str, Any] | None,
    target_cp: int,
    cur_cid: str,
    lineage_len: int,
) -> dict[str, Any] | None:
    """Verify prior immutable capture (preferred) or legacy sealed_cache before incremental reuse."""
    if not isinstance(sealed_cache, dict):
        return None
    up_to = sealed_cache.get("up_to_step")
    if not isinstance(up_to, int) or not (0 < up_to < target_cp):
        return None
    if sealed_cache.get("lineage_len") != lineage_len:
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
                meta = doc.get("meta") or {}
                if meta.get("conversation_id") != cur_cid:
                    return None
                if isinstance(prefix_bytes, int) and isinstance(prefix_sha, str):
                    if _prefix_digest_up_to(full_path, prefix_bytes) != prefix_sha:
                        return None
                return {"kind": "capture", "up_to_step": up_to, "doc": doc}
            except (OSError, ValueError, json.JSONDecodeError):
                return None

    # Fallback compatibility for legacy v3 recall_state.json sealed_cache (only if prefix intact or absent).
    if "users" in sealed_cache and "episodes" in sealed_cache:
        return {"kind": "legacy", "up_to_step": up_to, "cache": sealed_cache}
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
) -> tuple[str, dict[str, Any]] | None:
    checkpoints, target_cp_content, is_already_done = _locate_checkpoint_and_guard(full_path, up_to_checkpoint_step)
    if not checkpoints:
        return None
    target_cp = checkpoints[-1]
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
    is_subagent = ("# Parent Agent Messages" in target_cp_content) or detect_subagent_transcript(full_path)

    # Lossless multi-checkpoint reuse via verified immutable capture (or safe legacy fallback).
    sealed_step = -1
    user_messages: list[tuple[int, str, bool]] = []  # (step_idx, text, is_fork_ancestor)
    decisions: list[dict[str, Any]] = []
    episodes: list[EpisodeSummary] = []
    file_touches: dict[str, FileTouch] = {}
    skill_touches: dict[str, tuple[str, int]] = {}
    artifact_touches: dict[str, tuple[str, int]] = {}
    subagents: dict[str, SubagentRecord] = {}
    prior_tool_arcs: list[tuple[int, int, str, str, str]] = []

    prior = _load_previous_capture_if_verified(full_path, sealed_cache, target_cp, cur_cid, len(segments))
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
                    subagents[sb_obj.cid] = sb_obj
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
                    subagents[sb_obj.cid] = sb_obj

    dialogue_raw: list[tuple[int, str, str, str]] = []  # (step_idx, role, rendered_entry, raw_text)
    pending_subagent_spawns: list[tuple[int, str, str, str]] = []
    pending_ask_questions: list[tuple[int, str]] = []
    pending_tools: list[str] = []
    recent_tool_arcs: list[tuple[int, int, str, str, str]] = list(prior_tool_arcs)
    last_call_step = -1
    last_call_sig = ""
    last_tool_calls_meta: list[str] = []
    parent_brief_captured = any(True for _ in user_messages) if is_subagent else False

    cur_ep: EpisodeSummary | None = None
    next_ep_id = (episodes[-1].ep_id + 1) if episodes else 1
    seen_basenames: dict[str, dict[str, str]] = {}
    prefix_bytes_at_cp = 0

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

    for seg_idx, seg in enumerate(segments):
        seg_path = Path(seg["path"])
        seg_min = max(int(seg["min_step"]), sealed_step + 1)
        seg_max = min(int(seg["max_step"]), target_cp - 1)
        is_last_seg = seg_idx == len(segments) - 1
        is_ancestor_seg = not is_last_seg
        if seg_min > seg_max or not seg_path.is_file():
            continue
        if seg_idx > 0 and int(seg["min_step"]) > sealed_step:
            _flush_ep(seg_min - 1)
            fork_banner = f"--- [/fork branch {str(segments[seg_idx - 1]['cid'])[:8]} -> {str(seg['cid'])[:8]} @ step {seg['min_step']}] ---"
            user_messages.append((int(seg["min_step"]), fork_banner, True))
            dialogue_raw.append((int(seg["min_step"]), "fork", fork_banner, fork_banner))
            episodes.append(EpisodeSummary(next_ep_id, int(seg["min_step"]), int(seg["min_step"]), "", 60, fork_note=fork_banner))
            next_ep_id += 1

        with open(seg_path, "rb") as fb:
            for raw_line in fb:
                if not raw_line.strip():
                    continue
                line = raw_line.decode("utf-8", errors="replace")
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                step_idx = obj.get("step_index", -1)
                if is_last_seg and step_idx <= seg_max:
                    prefix_bytes_at_cp = fb.tell()
                if step_idx < seg_min:
                    continue
                if step_idx > seg_max:
                    break
                stype = obj.get("type")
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
                    last_tool_calls_meta.clear()
                elif stype == "PLANNER_RESPONSE":
                    _ensure_ep(step_idx)
                    tcs = obj.get("tool_calls") or []
                    last_tool_calls_meta = [str(tc.get("name") or "?") for tc in tcs]
                    if tcs:
                        sig = summarize_tool_calls(tcs)
                        pending_tools.append(sig)
                        last_call_step = step_idx
                        last_call_sig = sig
                        for tc in tcs:
                            tname = str(tc.get("name") or "")
                            args = tc.get("args") or {}
                            if tname == "invoke_subagent":
                                role = str(args.get("Role") or "subagent")
                                stp = str(args.get("TypeName") or "subagent")
                                phead = norm_ws_text(str(args.get("Prompt") or ""))[:140]
                                pending_subagent_spawns.append((step_idx, role, stp, phead))
                                if cur_ep is not None:
                                    cur_ep.importance += 15
                            elif tname == "swarm":
                                act = str(args.get("action") or "")
                                if act == "add":
                                    wname = str(args.get("name") or "worker")
                                    wbrief = norm_ws_text(str(args.get("brief") or ""))[:140]
                                    subagents[f"swarm:{wname}"] = SubagentRecord(
                                        cid=f"swarm:{wname}", role=wname, subagent_type="swarm-worker",
                                        spawn_step=step_idx, last_step=step_idx,
                                        status=f"Added @ step {step_idx}", prompt_head=wbrief,
                                    )
                                    if cur_ep is not None:
                                        cur_ep.importance += 15
                                        cur_ep.subagents.append(f"swarm:{wname}")
                            elif tname == "ask_question":
                                qs = args.get("questions") or []
                                q_texts = [norm_ws_text(str(q.get("question") or "")) for q in qs if isinstance(q, dict) and q.get("question")]
                                if q_texts:
                                    pending_ask_questions.append((step_idx, " | ".join(q_texts)[:240]))
                                    if cur_ep is not None:
                                        cur_ep.importance += 20
                            elif tname == "send_message":
                                rec = str(args.get("Recipient") or "").strip()
                                if rec in subagents:
                                    subagents[rec].last_step = step_idx
                                    subagents[rec].status = f"Messaged @ step {step_idx}"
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
                                elif tname in ("read_file", "edit_file", "write_file"):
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
                                    if tname in ("edit_file", "write_file"):
                                        ft.modified = True
                                        if cur_ep is not None:
                                            cur_ep.importance += 25
                                            if flabel not in cur_ep.mod_files:
                                                cur_ep.mod_files.append(flabel)
                                        anchor_src = str(args.get("Replacement") or args.get("Target") or "")
                                        best_a = select_best_edit_anchor(anchor_src)
                                        if best_a:
                                            ft.edit_anchors.append(best_a)
                                    elif tname == "read_file":
                                        if cur_ep is not None and flabel not in cur_ep.ref_files and flabel not in cur_ep.mod_files:
                                            cur_ep.ref_files.append(flabel)
                                        sl = _parse_pos_int(args.get("StartLine"))
                                        el = _parse_pos_int(args.get("EndLine"))
                                        if sl is not None or el is not None:
                                            s_val = sl or 1
                                            e_val = el or (s_val + 160)
                                            if e_val >= s_val:
                                                ft.ranges.append((s_val, e_val))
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
                    status_str = str(obj.get("status") or "")
                    if status_str == "ERROR" and cur_ep is not None:
                        cur_ep.importance += 20
                        cur_ep.error_steps.append(step_idx)
                    if pending_ask_questions and last_tool_calls_meta and "ask_question" in last_tool_calls_meta:
                        q_step, q_text = pending_ask_questions.pop(0)
                        cleaned_ans, _ = _clean_tool_output(gcontent, 800)
                        if cleaned_ans:
                            decisions.append({
                                "call_step": q_step,
                                "res_step": step_idx,
                                "question": q_text,
                                "answer": cleaned_ans,
                            })
                    if pending_subagent_spawns and '"conversationId"' in gcontent:
                        m_sub = SUBAGENT_CREATED_RE.search(gcontent)
                        if m_sub:
                            scid = m_sub.group(1)
                            sp_step, srole, stp, phead = pending_subagent_spawns.pop(0)
                            subagents[scid] = SubagentRecord(
                                cid=scid, role=srole, subagent_type=stp,
                                spawn_step=sp_step, last_step=step_idx,
                                status="Running", prompt_head=phead,
                            )
                            if cur_ep is not None:
                                cur_ep.subagents.append(f"{srole}({scid[:8]})")
                    if is_last_seg and step_idx >= max(seg_min, target_cp - 10):
                        only_reads = bool(last_tool_calls_meta) and all(n == "read_file" for n in last_tool_calls_meta)
                        if gcontent and (status_str == "ERROR" or not only_reads):
                            recent_tool_arcs.append((last_call_step, step_idx, last_call_sig, status_str, gcontent))
                elif stype == "SYSTEM_MESSAGE":
                    scontent = str(obj.get("content") or "")
                    if is_recall_system_msg(scontent) or is_nudge_system_msg(scontent):
                        continue
                    m_bg = BG_TASK_DONE_RE.search(scontent)
                    if m_bg:
                        tid = m_bg.group(2).strip()
                        res_body = re.sub(r"\s*</SYSTEM_MESSAGE>\s*\Z", "", m_bg.group(3)).strip()
                        res_body = re.sub(r"\n+Log:\s+file://[^\n]+\s*\Z", "", res_body).strip()
                        m_ec = re.search(r"Command exited with code (\d+)\.", res_body)
                        new_status = "ERROR" if (m_ec and m_ec.group(1) != "0") else "DONE"
                        for a_idx in range(len(recent_tool_arcs) - 1, -1, -1):
                            cstep, gstep, csig, gstatus, gtext = recent_tool_arcs[a_idx]
                            if gstatus == "RUNNING" and tid in gtext:
                                recent_tool_arcs[a_idx] = (cstep, step_idx, csig, new_status, res_body)
                                break
                        continue
                    if SERVER_RESTART_RE.search(scontent):
                        for a_idx in range(len(recent_tool_arcs)):
                            cstep, gstep, csig, gstatus, gtext = recent_tool_arcs[a_idx]
                            if gstatus == "RUNNING":
                                recent_tool_arcs[a_idx] = (cstep, gstep, csig, "STOPPED (server restart)", gtext)
                        for srec in subagents.values():
                            if srec.status == "Running":
                                srec.status = f"Stopped (server restart @ step {step_idx})"
                        continue
                    m_msg = SUBAGENT_MSG_RE.search(scontent)
                    if m_msg:
                        sender_id = m_msg.group(1).strip()
                        reply_body = m_msg.group(2).strip()
                        reply_body = re.sub(r"\s*</SYSTEM_MESSAGE>\s*\Z", "", reply_body).strip()
                        if is_subagent and not parent_brief_captured and step_idx <= 4:
                            parent_brief_captured = True
                            _flush_ep(step_idx - 1)
                            title_snip = norm_ws_text(reply_body)[:72]
                            cur_ep = EpisodeSummary(next_ep_id, step_idx, step_idx, f'"{title_snip}"', 70)
                            next_ep_id += 1
                            user_messages.append((step_idx, f"[Parent Agent Brief] {reply_body}", is_ancestor_seg))
                            dialogue_raw.append(
                                (step_idx, "user", f"[Step {step_idx} | Parent Agent]:\n{reply_body}", reply_body)
                            )
                        else:
                            if sender_id in {cur_cid, str(seg["cid"])} or reply_body.startswith("[swarm] new board message"):
                                continue
                            rec = subagents.get(sender_id)
                            if rec is None:
                                rec = SubagentRecord(
                                    cid=sender_id, role="subagent", subagent_type="agent",
                                    spawn_step=step_idx, last_step=step_idx,
                                )
                                subagents[sender_id] = rec
                            rec.last_step = step_idx
                            rec.status = f"Completed/Replied @ step {step_idx}"
                            rec.reply_excerpt = reply_body
                    elif is_subagent and not parent_brief_captured and step_idx <= 4:
                        body_clean = strip_system_wrapper(scontent)
                        body_clean = re.sub(r"\s*</SYSTEM_MESSAGE>\s*\Z", "", body_clean).strip()
                        if body_clean:
                            parent_brief_captured = True
                            _flush_ep(step_idx - 1)
                            title_snip = norm_ws_text(body_clean)[:72]
                            cur_ep = EpisodeSummary(next_ep_id, step_idx, step_idx, f'"{title_snip}"', 70)
                            next_ep_id += 1
                            user_messages.append((step_idx, f"[Parent Agent Brief] {body_clean}", is_ancestor_seg))
                            dialogue_raw.append(
                                (step_idx, "user", f"[Step {step_idx} | Parent Agent]:\n{body_clean}", body_clean)
                            )

    _flush_ep(target_cp - 1)
    _disambiguate_episode_names(episodes, seen_basenames)
    if pending_tools:
        tline = f"[Pre-Compaction In-Progress Tools]: {' -> '.join(pending_tools[:6])}"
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

    capture_tool_arcs: list[dict[str, Any]] = []
    for cstep, gstep, csig, gstatus, gtext in recent_tool_arcs[-8:]:
        cleaned_arc, ec = _clean_tool_output(gtext, 8_000)
        capture_tool_arcs.append({
            "call_step": cstep, "res_step": gstep, "sig": csig,
            "status": gstatus, "exit_code": ec, "output": cleaned_arc,
        })

    prefix_sha = _prefix_digest_up_to(full_path, prefix_bytes_at_cp) if prefix_bytes_at_cp > 0 else None
    capture_doc: dict[str, Any] = {
        "schema_version": CAPTURE_SCHEMA_VERSION,
        "meta": {
            "conversation_id": cur_cid,
            "checkpoint": target_cp,
            "is_subagent": is_subagent,
            "profile": active_profile,
            "fork_lineage": segments,
            "transcript_path": str(full_path),
            "transcript_prefix_bytes": prefix_bytes_at_cp,
            "transcript_prefix_sha256": prefix_sha,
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
    kept_turns: list[str] = []
    verbatim_user_steps_in_sec4: set[int] = set()
    used_turns_b = 0
    for rev_idx, (s_idx, role, entry, raw_t) in enumerate(reversed(dialogue_raw)):
        is_wait_filler = (
            role == "assistant"
            and "(Tools run:" not in entry
            and len(raw_t) <= 260
            and bool(WAIT_FILLER_RE.search(raw_t))
        )
        if is_wait_filler and rev_idx > 0:
            continue
        if len(kept_turns) >= max_dialogue_turns:
            break
        is_recent = len(kept_turns) < recent_verbatim_cap
        if is_recent or role in ("user", "fork", "tools"):
            cap_b = recent_turn_cap_b if is_recent else 1_100
            clipped = clip_utf8_head_tail(entry, cap_b, 0.72, "...[turn clipped]...")
        else:
            clipped = clip_utf8_head_tail(entry, older_turn_cap_b, 0.68, "...[earlier report condensed]...")
        clipped = downgrade_md_headings(clipped)
        c_bytes = utf8_len(clipped) + 2
        if used_turns_b + c_bytes > dialogue_budget and kept_turns:
            break
        kept_turns.append(clipped)
        if role == "user" and "...[turn clipped]..." not in clipped and utf8_len(raw_t) >= IN_VIEW_DEDUP_MIN_BYTES:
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
    for arc_idx, (cstep, gstep, csig, gstatus, gtext) in enumerate(reversed(recent_tool_arcs[-3:])):
        rem_b = BUDGET_TOOL_SNAPSHOT_BYTES - used_snap_b
        if rem_b < 320:
            break
        cleaned, exit_code = _clean_tool_output(gtext, min(BUDGET_SINGLE_TOOL_BYTES, rem_b - 120))
        if cleaned:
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
    mod_touches = [ft for ft in all_mod_touches if (target_cp - ft.last_step) <= STALE_MOD_FILE_STEP_GAP]
    stale_mod_touches = [ft for ft in all_mod_touches if (target_cp - ft.last_step) > STALE_MOD_FILE_STEP_GAP]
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
            f"- [Mod @ step {ft.last_step} | {meta['total_lines']} lines | sha256:{meta['sha256']}] "
            f"`{ft.path}` | read: [{format_intervals(meta['read_ranges'])}] | unread: [{format_intervals(meta['unread_ranges'])}]"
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
        read_s = format_intervals(meta["read_ranges"])
        unread_s = format_intervals(meta["unread_ranges"])
        indexed_ref_lines.append(
            f"- [{role_t} @ step {ft.last_step} | {meta['total_lines']} lines | sha256:{meta['sha256']}] "
            f"`{ft.path}` | read: [{read_s}] | unread: [{unread_s}]"
        )
        if len(indexed_ref_lines) >= 16:
            break

    file_blocks: list[str] = []
    used_files_b = 0
    for role_label, items in (("Modified", mod_touches), ("Referenced", inline_refs)):
        for ft in items:
            rem_b = files_budget - used_files_b
            if rem_b < 800:
                meta = file_meta_cache.get(norm_path_key(ft.path))
                if meta is not None:
                    indexed_ref_lines.append(
                        f"- [{role_label[:3]} @ step {ft.last_step} | {meta['total_lines']} lines | sha256:{meta['sha256']}] "
                        f"`{ft.path}` | read: [{format_intervals(meta['read_ranges'])}] | unread: [{format_intervals(meta['unread_ranges'])}]"
                    )
                continue
            pre = file_meta_cache.get(norm_path_key(ft.path))
            excerpt, emeta = read_file_smart_with_meta(ft, min(single_file_cap, rem_b - 140), preloaded=pre)
            if excerpt and emeta:
                via_tag = " via cmd" if ft.via_cmd else (" dep" if ft.is_dep else "")
                rng_tag = "full" if emeta["full"] else f"lines {format_intervals(emeta['mounted_ranges'])}"
                hdr = f"### [{role_label}{via_tag} @ step {ft.last_step} | sha256:{emeta['sha256']} | {rng_tag} / {emeta['total_lines']}] `{ft.path}`"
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

    # Section 3: Brain Root Artifacts (always inline priority) + Deduplicated Active Skills/Specs (with Shrink Guard)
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

    combined_docs = [("Brain Artifact", p, st, idx) for idx, (p, st) in enumerate(brain_arts)] + [
        ("Skill/Spec", p, st, idx) for idx, (p, st) in enumerate(sorted_skills)
    ]

    for kind_label, spath, sstep, raw_idx in combined_docs:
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
        step_note = f"step {sstep}" if sstep < 90000 else "active"
        outline_headings = int(pcfg.get("skill_outline_headings", 8))
        is_hot_active_skill = False
        # Apply LoopX Shrink Guard + Recency Filter for Skills/Specs (Brain Artifacts stay inline unless over budget)
        if kind_label == "Skill/Spec":
            is_distant = (target_cp - sstep) > 25 if sstep < 90000 else False
            is_stale_skill = (target_cp - sstep) > STALE_SKILL_STEP_GAP if sstep < 90000 else False
            is_hot_active_skill = (
                bool(pcfg["index_all_skills"])
                and max_active_inline_skills > 0
                and active_inline_skills_used < max_active_inline_skills
                and (sstep >= 90000 or (target_cp - sstep) <= active_skill_gap)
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
        if rem_b < 700:
            outline = extract_markdown_outline(raw_doc, max_headings=outline_headings)
            indexed_skill_lines.append(
                f"- [{kind_label} · {step_note} | {doc_bytes:,} B | sha256:{ssha[:12]}] `{spath}`"
                + (f" — {outline}" if outline else "")
            )
            continue
        clipped_doc = clip_utf8_head_tail(
            raw_doc,
            min(single_doc_cap, rem_b - 140),
            0.72,
            "... [document middle omitted; read_file for details] ...",
        )
        blk = f"### [{kind_label} · {step_note} | sha256:{ssha[:12]}] `{spath}`\n{wrap_code_block(clipped_doc)}"
        doc_blocks.append(blk)
        used_docs_b += utf8_len(blk) + 2
        if kind_label == "Skill/Spec" and is_hot_active_skill:
            active_inline_skills_used += 1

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
    if len(dialogue_raw) >= recent_verbatim_cap:
        verbatim_cutoff = dialogue_raw[-recent_verbatim_cap][0]
    elif is_subagent and len(episodes) > 1:
        verbatim_cutoff = target_cp
    else:
        verbatim_cutoff = 0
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
        "1. `<CONTEXT_SUMMARY>` above is a lossy summary; this opening + immutable capture (`"
        + (cap_path.name if cap_path else "in-memory")
        + f"`, `sha256:{cap_sha[:12]}`) and `transcript_full.jsonl` are lossless ground truth.\n"
        "2. Inline file excerpts in §2 show **live disk state with exact line numbers & `sha256`** — **do NOT re-run `read_file` on already-mounted line ranges** unless the file changed.\n"
        "3. Large read-only files appear in the **File Coverage Map** with `read` / `unread` line intervals — continue reading unread ranges directly without re-scanning read prefixes.\n"
        "4. Completed `Tool Arcs`, `Decisions`, and `Subagent` reports in §2 already finished before compaction — build on them directly.\n"
        "5. Never guess folded details: for folded Indexed Skills or unread Coverage Map ranges, run `read_file` or Recall CLI (`--list`, `--select`/`--expand`, `--step N --offset B`).\n\n"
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
            + "\n\n".join(kept_turns)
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
        "lineage_len": len(segments),
        "capture_path": str(cap_path) if cap_path else "",
        "capture_sha256": cap_sha,
        "prefix_bytes": prefix_bytes_at_cp,
        "prefix_sha256": prefix_sha,
    }

    return full_msg, {
        "checkpoint": target_cp,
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
    if captures:
        doc, actual_sha = _load_verified_capture(captures[0], expected_sha256=expected_sha256)
        return doc, actual_sha, captures[0]

    # No saved capture yet (e.g. session without checkpoint or before v4): build in-memory view.
    cur_cid, segs = _iter_full_lineage_steps(full_path)
    user_requests: list[dict[str, Any]] = []
    episodes: list[dict[str, Any]] = []
    files_map: dict[str, FileTouch] = {}
    subagents_map: dict[str, SubagentRecord] = {}
    tool_arcs: list[dict[str, Any]] = []
    cur_ep: EpisodeSummary | None = None
    next_ep = 1
    last_call_step = -1
    last_call_sig = ""

    for seg in segs:
        sp = Path(seg["path"])
        if not sp.is_file():
            continue
        smin, smax = int(seg["min_step"]), int(seg["max_step"])
        is_anc = seg["cid"] != cur_cid
        with open(sp, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sidx = obj.get("step_index", -1)
                if sidx < smin:
                    continue
                if sidx > smax:
                    break
                stype = obj.get("type")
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
                    tcs = obj.get("tool_calls") or []
                    if tcs:
                        last_call_step = sidx
                        last_call_sig = summarize_tool_calls(tcs)
                        for tc in tcs:
                            tname = str(tc.get("name") or "")
                            args = tc.get("args") or {}
                            fp = args.get("Path")
                            if isinstance(fp, str) and is_abs_file_path(fp) and tname in ("read_file", "edit_file", "write_file"):
                                pkey = norm_path_key(fp)
                                ft = files_map.setdefault(pkey, FileTouch(path=fp, last_step=sidx, is_dep=is_dep_path(fp)))
                                ft.last_step = sidx
                                if tname in ("edit_file", "write_file"):
                                    ft.modified = True
                                elif tname == "read_file":
                                    sl = _parse_pos_int(args.get("StartLine"))
                                    el = _parse_pos_int(args.get("EndLine"))
                                    if sl or el:
                                        ft.ranges.append((sl or 1, el or ((sl or 1) + 160)))
                elif stype == "GENERIC":
                    if str(obj.get("status") or "") == "ERROR":
                        cleaned, ec = _clean_tool_output(str(obj.get("content") or ""), 4000)
                        tool_arcs.append({
                            "call_step": last_call_step, "res_step": sidx, "sig": last_call_sig,
                            "status": "ERROR", "exit_code": ec, "output": cleaned,
                        })
                elif stype == "SYSTEM_MESSAGE":
                    sc = str(obj.get("content") or "")
                    if is_recall_system_msg(sc) or is_nudge_system_msg(sc):
                        continue
                    m = SUBAGENT_MSG_RE.search(sc)
                    if m:
                        sid = m.group(1)
                        subagents_map[sid] = SubagentRecord(
                            cid=sid, role="subagent", subagent_type="agent",
                            spawn_step=sidx, last_step=sidx, status=f"Replied @ step {sidx}",
                            reply_excerpt=m.group(2).strip(),
                        )
    if cur_ep is not None:
        episodes.append(cur_ep.to_dict())

    synth_doc: dict[str, Any] = {
        "schema_version": CAPTURE_SCHEMA_VERSION,
        "meta": {"conversation_id": cur_cid, "checkpoint": None, "fork_lineage": segs, "transcript_path": str(full_path)},
        "user_requests": user_requests,
        "decisions": [],
        "subagents": [sb.to_dict() for sb in subagents_map.values()],
        "tool_arcs": tool_arcs[-10:],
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
        trimmed = list(entries)
        while trimmed and utf8_len(json.dumps({**payload, "entries": trimmed, "truncated": True}, ensure_ascii=False, indent=2)) > max_output_bytes:
            trimmed.pop()
        return json.dumps({**payload, "entries": trimmed, "truncated": True, "omitted_entries": len(entries) - len(trimmed)}, ensure_ascii=False, indent=2)

    hdr = f"# Archive TOC `{cur_cid[:8]}` · pointer=`{pointer or '/'}` · depth={depth} · sha256=`{sha[:12]}`"
    lines = [hdr]
    used_b = utf8_len(hdr) + 120
    for e in entries:
        extra = f" ({e['count']} items)" if "count" in e else (f' "{e["preview"]}"' if e.get("preview") else "")
        ln = f"- `{e['pointer']}` [{e['type']} | {e['bytes']:,} B]{extra}"
        if used_b + utf8_len(ln) + 1 > max_output_bytes:
            lines.append("- ... [TOC truncated to fit `--max-output-bytes`; narrow `--list /section`] ...")
            break
        lines.append(ln)
        used_b += utf8_len(ln) + 1
    lines.append(f"\nBatch read: `{render_cli_prefix()} --cid {cur_cid} --select <POINTER_1> --select <POINTER_2>`")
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

    def _render_page(win_bytes: int) -> tuple[str, int, int, bool]:
        chunk_text, next_offset, total_bytes, eof = slice_utf8_window(raw_body, offset, win_bytes)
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
        return rendered, next_offset, total_bytes, eof

    # Enforce serialized UTF-8 ceiling including JSON escaping and navigation metadata.
    win_b = max(256, min(page_bytes, max_output_bytes - 480))
    rendered_out, _, _, _ = _render_page(win_b)
    for _ in range(4):
        cur_len = utf8_len(rendered_out)
        if cur_len <= max_output_bytes or win_b <= 128:
            break
        over = cur_len - max_output_bytes
        win_b = max(128, win_b - over - 128)
        rendered_out, _, _, _ = _render_page(win_b)
    return rendered_out


def _format_archive_step(obj: dict[str, Any], verbose: bool = False) -> str:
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
                parts.append(f"Tool calls: {summarize_tool_calls(tcs)}")
        if content.strip():
            cap = 4500 if verbose else 2400
            parts.append(clip_utf8_head_tail(content.strip(), cap, 0.7, "...[response clipped; use `--step N --offset 0` for lossless read]..."))
        return "\n".join(parts)
    if stype == "GENERIC":
        cap = 5000 if verbose else 2200
        cleaned, exit_c = _clean_tool_output(content, cap)
        if not cleaned:
            return ""
        tag = f" | {status}" if status and status != "DONE" else ""
        ec = f" | exit={exit_c}" if exit_c else ""
        return f"### [Step {sidx} | TOOL_RESULT{tag}{ec}]\n{wrap_code_block(cleaned)}"
    if stype == "SYSTEM_MESSAGE":
        if is_recall_system_msg(content) or is_nudge_system_msg(content):
            return ""
        m = SUBAGENT_MSG_RE.search(content)
        if m:
            cap = 4500 if verbose else 2000
            body = clip_utf8_head_tail(m.group(2).strip(), cap, 0.7, "...[subagent message clipped; use `--step N --offset 0`]...")
            return f"### [Step {sidx} | SUBAGENT `{m.group(1)}`]\n{body}"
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
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sidx = obj.get("step_index", -1)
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

    def _render_step_page(win_bytes: int) -> str:
        chunk_text, next_offset, total_bytes, eof = slice_utf8_window(raw_bytes, offset, win_bytes)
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

    win_b = max(256, min(page_bytes, max_output_bytes - 512))
    rendered_out = _render_step_page(win_b)
    for _ in range(4):
        cur_len = utf8_len(rendered_out)
        if cur_len <= max_output_bytes or win_b <= 128:
            break
        over = cur_len - max_output_bytes
        win_b = max(128, win_b - over - 128)
        rendered_out = _render_step_page(win_b)
    return rendered_out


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
        sp = Path(seg["path"])
        if not sp.is_file():
            continue
        with open(sp, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sidx = obj.get("step_index", -1)
                if sidx < max(smin, global_min):
                    continue
                if sidx > min(smax, global_max):
                    break
                if not _in_ranges(sidx):
                    continue
                rendered = _format_archive_step(obj, verbose=verbose)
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
    type_aliases = {"TOOL": "GENERIC", "TOOL_RESULT": "GENERIC", "SUBAGENT": "SYSTEM_MESSAGE", "USER": "USER_INPUT", "ASSISTANT": "PLANNER_RESPONSE"}
    target_type = type_aliases.get(norm_type, norm_type)

    cur_cid, segs = _iter_full_lineage_steps(full_path)
    hits: list[dict[str, Any]] = []
    for seg in segs:
        smin, smax = int(seg["min_step"]), int(seg["max_step"])
        sp = Path(seg["path"])
        if not sp.is_file():
            continue
        seg_tag = f" (fork:{str(seg['cid'])[:8]})" if seg["cid"] != cur_cid else ""
        with open(sp, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sidx = obj.get("step_index", -1)
                if sidx < smin:
                    continue
                if sidx > smax:
                    break
                stype = str(obj.get("type") or "")
                if stype == "CHECKPOINT":
                    continue
                if target_type and stype != target_type:
                    continue
                status_s = str(obj.get("status") or "")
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
        trimmed_hits = list(clean_hits)
        while trimmed_hits and utf8_len(json.dumps({**payload, "hits": trimmed_hits, "truncated": True}, ensure_ascii=False, indent=2)) > max_bytes:
            trimmed_hits.pop()
        return json.dumps({**payload, "hits": trimmed_hits, "truncated": True, "omitted_hits": len(clean_hits) - len(trimmed_hits)}, ensure_ascii=False, indent=2)

    if not hits:
        return f"# Archive Search `{cur_cid[:8]}` for `{q}`\n*(0 matches across session and `/fork` lineage.)*"

    header = f"# Archive Search `{cur_cid[:8]}` for `{q}` ({len(hits)} total hits, showing {order} {len(selected)})"
    out_lines = [header]
    used_b = utf8_len(header) + 160
    for h in selected:
        hb = utf8_len(h["line"]) + 1
        if used_b + hb > max_bytes:
            break
        out_lines.append(h["line"])
        used_b += hb
    out_lines.append(
        f"\nUse `--cid {cur_cid} --expand STEP` (batch: `10-15,42`) or `--step STEP --offset 0` for lossless context."
    )
    return "\n".join(out_lines)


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
    parser.add_argument("--max-output-bytes", type=int, default=CLI_MAX_OUTPUT_DEFAULT_BYTES, help="Total serialized output UTF-8 ceiling")
    parser.add_argument("--search", default="", help="Keyword or regex to search across lineage")
    parser.add_argument("--type", dest="step_type", default="", help="Filter --search by step type (USER, ASSISTANT, TOOL, SUBAGENT)")
    parser.add_argument("--errors-only", action="store_true", help="Filter --search to ERROR steps only")
    parser.add_argument("--order", choices=("latest", "oldest"), default="latest", help="Sort order for --search hits")
    parser.add_argument("--format", dest="fmt", choices=("md", "json"), default="md", help="Output format")
    parser.add_argument("--verbose", action="store_true", help="Include thinking and full tool args in --expand / --step")
    parser.add_argument("--limit", type=int, default=15, help="Max hits for --search")
    parser.add_argument("--max-bytes", type=int, default=0, help="Override UTF-8 output cap (legacy alias)")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    tpath = Path(args.transcript) if args.transcript else resolve_cid_to_transcript(args.cid)
    if tpath is None or not tpath.is_file():
        print(f"Transcript not found for cid='{args.cid}' transcript='{args.transcript}'")
        return 1

    eff_max_out = args.max_bytes or args.max_output_bytes
    expected_sha = args.capture_sha256.strip() or None

    use_tx_flag = bool(args.transcript)
    if args.list is not None:
        print(cli_list_capture(tpath, pointer=args.list, depth=args.depth, expected_sha256=expected_sha, fmt=args.fmt, max_output_bytes=eff_max_out))
        return 0
    if args.select:
        print(cli_select_capture(
            tpath, pointers=args.select, expected_sha256=expected_sha,
            offset=args.offset, page_bytes=args.page_bytes, max_output_bytes=eff_max_out,
            fmt=args.fmt, use_transcript_flag=use_tx_flag,
        ))
        return 0
    if args.step is not None:
        print(cli_read_step_paged(
            tpath, step_num=args.step, offset=args.offset, page_bytes=args.page_bytes,
            max_output_bytes=eff_max_out, verbose=args.verbose, fmt=args.fmt,
            use_transcript_flag=use_tx_flag,
        ))
        return 0
    if args.expand:
        exp_cap = args.max_bytes or (args.max_output_bytes if args.max_output_bytes != CLI_MAX_OUTPUT_DEFAULT_BYTES else None)
        print(cli_expand_range(tpath, args.expand, verbose=args.verbose, max_bytes=exp_cap, fmt=args.fmt))
        return 0
    if args.search:
        srch_cap = args.max_bytes or (args.max_output_bytes if args.max_output_bytes != CLI_MAX_OUTPUT_DEFAULT_BYTES else CLI_SEARCH_DEFAULT_BYTES)
        print(cli_search_archive(
            tpath, args.search, limit=args.limit, max_bytes=srch_cap,
            step_type=args.step_type, errors_only=args.errors_only, order=args.order, fmt=args.fmt,
        ))
        return 0
    print("Specify --list, --select POINTER, --expand START-END, --step N, or --search QUERY.")
    return 1


def save_state(
    state_path: Path,
    cp: int | None,
    offset: int,
    fork_ancestors: list[dict[str, Any]] | None = None,
    ctx_tokens: int = 0,
    nudge_epoch: int | None = None,
    sealed_cache: dict[str, Any] | None = None,
) -> None:
    try:
        data: dict[str, Any] = {
            "last_rehydrated_checkpoint": cp,
            "checked_offset": offset,
            "last_ctx_tokens": ctx_tokens,
        }
        if nudge_epoch is not None:
            data["last_nudge_epoch"] = nudge_epoch
        if fork_ancestors:
            data["fork_ancestors"] = fork_ancestors
        if sealed_cache:
            data["sealed_cache"] = sealed_cache
        payload_txt = json.dumps(data, indent=2, ensure_ascii=False)
        tmp_path = state_path.with_suffix(".json.tmp")
        try:
            tmp_path.write_text(payload_txt, encoding="utf-8")
            os.replace(tmp_path, state_path)
        except OSError:
            state_path.write_text(payload_txt, encoding="utf-8")
    except OSError:
        pass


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

    legacy_state_path = state_path.parent / "rehydrate_state.json"
    read_state_path = state_path if state_path.is_file() else (legacy_state_path if legacy_state_path.is_file() else None)
    had_state = read_state_path is not None
    state: dict[str, Any] = {}
    if read_state_path is not None:
        try:
            state = json.loads(read_state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            had_state = False

    prev_cp = state.get("last_rehydrated_checkpoint")
    prev_offset = int(state.get("checked_offset") or 0)
    prev_tokens = int(state.get("last_ctx_tokens") or 0)
    nudge_epoch = state.get("last_nudge_epoch")
    cached_ancestors = state.get("fork_ancestors")
    sealed_cache = state.get("sealed_cache")

    latest_cp, max_step, new_offset, latest_tokens, saw_nudge = scan_compact_tail(
        compact_path, prev_offset, prev_cp, prev_tokens
    )
    cur_epoch = latest_cp if latest_cp is not None else -1
    if saw_nudge:
        nudge_epoch = cur_epoch

    if latest_cp is None or latest_cp == prev_cp:
        nudge_enabled = os.environ.get("AGY_RECALL_NUDGE", os.environ.get("AGY_REHYDRATE_NUDGE", "1")).strip() != "0"
        try:
            hw_limit = int(os.environ.get("AGY_RECALL_HIGH_WATER", os.environ.get("AGY_REHYDRATE_HIGH_WATER", str(DEFAULT_HIGH_WATER_TOKENS))))
        except ValueError:
            hw_limit = DEFAULT_HIGH_WATER_TOKENS

        if (
            nudge_enabled
            and event_name == "PreInvocation"
            and latest_tokens >= hw_limit
            and nudge_epoch != cur_epoch
            and not detect_subagent_transcript(full_path)
        ):
            save_state(state_path, latest_cp, new_offset, cached_ancestors, latest_tokens, cur_epoch, sealed_cache)
            nudge_msg = (
                f"{NUDGE_PREFIX} | tokens={latest_tokens}] "
                "Context usage has crossed ~88% of the window and auto-compaction is approaching. "
                "Persist any critical progress/decisions to Brain artifacts (`task.md` or plan doc) at natural boundaries; "
                "if finishing a milestone, manual `/compact` provides zero-lag full state rehydration."
            )
            print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": nudge_msg}}]}, ensure_ascii=False))
            return

        save_state(state_path, latest_cp, new_offset, cached_ancestors, latest_tokens, nudge_epoch, sealed_cache)
        print("{}")
        return

    if not had_state and max_step > latest_cp and (max_step - latest_cp) > FRESH_CHECKPOINT_MAX_GAP:
        ancestors = resolve_fork_ancestors(full_path, cached_ancestors)
        save_state(state_path, latest_cp, new_offset, ancestors, latest_tokens, nudge_epoch, sealed_cache)
        print("{}")
        return

    ws_paths: list[str] = []
    if isinstance(payload.get("workspacePaths"), list):
        ws_paths.extend(str(x) for x in payload["workspacePaths"] if x)
    if payload.get("cwd"):
        ws_paths.append(str(payload["cwd"]))

    ancestors = resolve_fork_ancestors(full_path, cached_ancestors)
    res = build_rehydration(
        full_path, ancestors=ancestors, workspace_paths=ws_paths, sealed_cache=sealed_cache
    )
    new_sealed = res[1].get("sealed_cache") if res is not None else sealed_cache
    save_state(state_path, latest_cp, new_offset, ancestors, latest_tokens, nudge_epoch, new_sealed)
    if res is None:
        print("{}")
        return

    _, stats = res
    chunks: list[str] = stats.get("chunks") or [res[0]]
    inject_steps = [{"systemMessage": {"systemMessage": chunk}} for chunk in chunks if chunk]
    print(json.dumps({"injectSteps": inject_steps}, ensure_ascii=False))


def main() -> None:
    if len(sys.argv) > 1:
        try:
            sys.exit(run_cli(sys.argv[1:]))
        except Exception as exc:
            print(f"Error: {exc}")
            sys.exit(1)
    try:
        run_hook()
    except Exception:
        print("{}")


if __name__ == "__main__":
    main()
