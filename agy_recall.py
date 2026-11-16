#!/usr/bin/env python3
"""agy-recall — Antigravity PreInvocation hook + on-demand archive recall CLI (v3).
Lossless post-compaction state rehydration, /fork lineage resolution, episode compartments, and step recall (Codex handoff contract + magic-context episode compartments,
native CHECKPOINT dedup, Brain Artifacts, Subagent reports, bash -lc path sniffing, and --expand/--search CLI).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any
from urllib.parse import unquote, urlparse

MARKER_SCAN_PREFIXES = ("[AGY-RECALL", "[POST-COMPACT REHYDRATION")
MARKER_PREFIX = "[AGY-RECALL v3"
NUDGE_SCAN_PREFIXES = ("[AGY-RECALL HIGH-WATER NUDGE", "[PRE-COMPACT HIGH-WATER NUDGE")
NUDGE_PREFIX = "[AGY-RECALL HIGH-WATER NUDGE"

# Host truncates any single systemMessage step at 49,152 UTF-8 bytes (48 KiB, ~48,925 payload bytes).
MAX_STEP_UTF8_BYTES = 43_000
MAX_INJECT_STEPS = 4

BUDGET_ALL_USER_BYTES = 14_000
BUDGET_SUBAGENT_BYTES = 6_000
BUDGET_SINGLE_SUBAGENT_BYTES = 1_600
BUDGET_TOOL_SNAPSHOT_BYTES = 6_500
BUDGET_SINGLE_TOOL_BYTES = 2_200
BUDGET_FILES_TOTAL_BYTES = 32_000
BUDGET_SINGLE_FILE_BYTES = 8_500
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
MAX_FORK_DEPTH = 8
FRESH_CHECKPOINT_MAX_GAP = 8

DEFAULT_HIGH_WATER_TOKENS = 450_000
CLI_EXPAND_DEFAULT_BYTES = 12_000
CLI_EXPAND_VERBOSE_BYTES = 24_000
CLI_SEARCH_DEFAULT_BYTES = 10_000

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

SKIP_PATH_SUBSTRINGS = (
    "/.system_generated/",
    "/node_modules/",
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
CMD_PATH_TOKEN_RE = re.compile(r"""(?:["']([^"'\r\n]{3,220})["']|([A-Za-z0-9_./\\~:-]{3,180}))""")


@dataclass
class FileTouch:
    path: str
    last_step: int
    modified: bool = False
    is_scratch: bool = False
    via_cmd: bool = False
    ranges: list[tuple[int, int]] = field(default_factory=list)
    edit_anchors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "last_step": self.last_step,
            "modified": self.modified,
            "is_scratch": self.is_scratch,
            "via_cmd": self.via_cmd,
            "ranges": [list(r) for r in self.ranges[-6:]],
            "edit_anchors": self.edit_anchors[-4:],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> FileTouch:
        return cls(
            path=str(d.get("path", "")),
            last_step=int(d.get("last_step", 0)),
            modified=bool(d.get("modified", False)),
            is_scratch=bool(d.get("is_scratch", False)),
            via_cmd=bool(d.get("via_cmd", False)),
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
            "reply_excerpt": slice_utf8_head(self.reply_excerpt, 2000),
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
            reply_excerpt=str(d.get("reply_excerpt", "")),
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
            "mod_files": self.mod_files[:5],
            "ref_files": self.ref_files[:5],
            "error_steps": self.error_steps[:4],
            "subagents": self.subagents[:3],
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


def is_abs_file_path(path_str: str) -> bool:
    return bool(path_str) and (path_str.startswith("/") or os.path.isabs(path_str))


def norm_path_key(path_str: str) -> str:
    return os.path.normcase(os.path.normpath(path_str)) if os.name == "nt" else os.path.normpath(path_str)


def is_scratch_path(path_str: str) -> bool:
    norm_lower = path_str.replace("\\", "/").lower()
    return "/brain/" in norm_lower and "/scratch/" in norm_lower


def is_brain_root_artifact(path_str: str) -> bool:
    """True for top-level markdown artifacts under .../brain/<cid>/<name>.md (not scratch/ or .system_generated/)."""
    norm = path_str.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if len(parts) < 3 or not parts[-1].lower().endswith(".md"):
        return False
    return parts[-3].lower() == "brain" and not parts[-2].startswith(".")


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


def parse_native_checkpoint_users(cp_content: str) -> list[str]:
    """Extract normalized user request snippets already preserved verbatim in native # User Requests."""
    if not cp_content or "# User Requests" not in cp_content:
        return []
    lines = cp_content.splitlines()
    in_sec = False
    items: list[str] = []
    cur_buf: list[str] = []
    num_re = re.compile(r"^\s*\d+\.\s+(.*)$")
    for ln in lines:
        if ln.startswith("# User Requests"):
            in_sec = True
            continue
        if in_sec and (ln.startswith("<summary>") or ln.startswith("# ")):
            break
        if not in_sec:
            continue
        if ln.strip().startswith("The following were user requests"):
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


def is_eligible_text_file(path_str: str) -> bool:
    if not is_abs_file_path(path_str):
        return False
    norm_lower = path_str.replace("\\", "/").lower()
    for sub in SKIP_PATH_SUBSTRINGS:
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
            if pkey not in seen and is_eligible_text_file(resolved):
                seen.add(pkey)
                found.append(resolved)
                break
        if len(found) >= 6:
            break
    return found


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


def read_file_smart(touch: FileTouch, max_bytes: int) -> str | None:
    try:
        with open(touch.path, "r", encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return None
    if not text:
        return None
    lines = text.splitlines()
    total = len(lines)
    if utf8_len(text) <= max_bytes:
        return f"// Total lines: {total} (full file)\n{text}"
    if total == 0:
        return clip_utf8_head_tail(text, max_bytes, 0.68, "... [truncated in middle; read_file for full content] ...")

    focus_windows: list[tuple[int, int]] = []
    for anchor in reversed(touch.edit_anchors[-4:]):
        needle = anchor.strip()
        if not needle:
            continue
        for idx, line in enumerate(lines, start=1):
            if needle in line:
                focus_windows.append((max(1, idx - 20), min(total, idx + 35)))
                break
    for sl, el in reversed(touch.ranges[-6:]):
        focus_windows.append((max(1, sl - 15), min(total, el + 20)))

    if not focus_windows:
        omitted_est = max(0, utf8_len(text) - max_bytes)
        return f"// Total lines: {total}\n" + clip_utf8_head_tail(
            text,
            max(128, max_bytes - 32),
            0.68,
            f"... [truncated ~{omitted_est} UTF-8 bytes in middle; read_file with StartLine/EndLine] ...",
        )

    selected: list[tuple[int, int]] = [(1, min(total, 30))]
    header_note = f"// Total lines: {total} (range-aware excerpt)\n"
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
        return out
    return clip_utf8_head_tail(out, max_bytes, 0.7, "... [excerpt clipped to fit budget] ...")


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
                or (b"AGY-RECALL HIGH-WATER NUDGE" in raw_line or b"PRE-COMPACT HIGH-WATER NUDGE" in raw_line)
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
                    elif stype == "SYSTEM_MESSAGE" and any(p in str(obj.get("content") or "") for p in NUDGE_SCAN_PREFIXES):
                        has_nudge = True
                except (json.JSONDecodeError, ValueError, TypeError):
                    pass
            else:
                m = re.search(rb'"step_index"\s*:\s*(\d+)', raw_line[:128])
                if m:
                    max_step = max(max_step, int(m.group(1)))
    return latest_cp, max_step, st_size, latest_tokens, has_nudge


def pack_inject_steps(header_tag: str, sections: list[str], max_step_bytes: int = MAX_STEP_UTF8_BYTES) -> list[str]:
    blocks: list[str] = []
    for sec in sections:
        if not sec.strip():
            continue
        if utf8_len(sec) <= max_step_bytes - 256:
            blocks.append(sec)
        else:
            cur_lines: list[str] = []
            cur_b = 0
            limit_b = max_step_bytes - 512
            for ln in sec.splitlines():
                ln_b = utf8_len(ln) + 1
                if ln_b > limit_b:
                    if cur_lines:
                        blocks.append("\n".join(cur_lines))
                        cur_lines, cur_b = [], 0
                    blocks.append(slice_utf8_head(ln, limit_b))
                    continue
                if cur_b + ln_b > limit_b and cur_lines:
                    blocks.append("\n".join(cur_lines))
                    cur_lines, cur_b = [ln], ln_b
                else:
                    cur_lines.append(ln)
                    cur_b += ln_b
            if cur_lines:
                blocks.append("\n".join(cur_lines))

    raw_chunks: list[str] = []
    cur_parts: list[str] = []
    cur_bytes = 0
    reserve_hdr = utf8_len(header_tag) + 64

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
        raw_chunks = raw_chunks[:MAX_INJECT_STEPS]

    total_parts = len(raw_chunks)
    final_steps: list[str] = []
    for idx, body in enumerate(raw_chunks, start=1):
        part_suffix = f" | part={idx}/{total_parts}]" if total_parts > 1 else "]"
        full_step = f"{header_tag}{part_suffix}\n\n{body}"
        if utf8_len(full_step) > max_step_bytes:
            full_step = clip_utf8_head_tail(full_step, max_step_bytes, 0.85, "... [part clipped to stay below 48 KiB host limit] ...")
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
    explicit_ws: list[FileTouch] = []
    cmd_ws: list[FileTouch] = []
    scratch_fallback: list[FileTouch] = []
    for k, ft in sorted(touch_map.items(), key=lambda item: item[1].last_step, reverse=True):
        if k in exclude_keys:
            continue
        if modified_only and not ft.modified:
            continue
        if not modified_only and ft.modified:
            continue
        if not is_eligible_text_file(ft.path):
            continue
        if ft.is_scratch:
            scratch_fallback.append(ft)
        elif ft.via_cmd:
            cmd_ws.append(ft)
        else:
            explicit_ws.append(ft)
    chosen = (explicit_ws + cmd_ws)[:limit]
    if len(chosen) < limit and scratch_fallback:
        chosen.extend(scratch_fallback[: limit - len(chosen)])
    return chosen


def discover_brain_artifacts(segments: list[dict[str, Any]], touched_artifacts: dict[str, tuple[str, int]]) -> list[tuple[str, int]]:
    """Collect active Brain root markdown artifacts (task.md, plans, reports) without stealing source-code slots."""
    candidates: dict[str, tuple[str, int, int]] = {}  # pkey -> (path, priority_tier, sort_score)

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
            if b'"CHECKPOINT"' not in raw and (b"AGY-RECALL" not in raw and b"POST-COMPACT REHYDRATION" not in raw):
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
                if any(p in str(obj.get("content") or "") for p in MARKER_SCAN_PREFIXES):
                    already_rehydrated_after.add(last_cp)
    if not checkpoints:
        return [], "", False
    target_cp = checkpoints[-1]
    return checkpoints, cp_contents.get(target_cp, ""), (target_cp in already_rehydrated_after)


def build_rehydration(
    full_path: Path,
    up_to_checkpoint_step: int | None = None,
    ancestors: list[dict[str, Any]] | None = None,
    workspace_paths: list[str] | None = None,
    sealed_cache: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]] | None:
    checkpoints, target_cp_content, is_already_done = _locate_checkpoint_and_guard(full_path, up_to_checkpoint_step)
    if not checkpoints:
        return None
    target_cp = checkpoints[-1]
    if up_to_checkpoint_step is None and is_already_done:
        return None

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

    # Incremental multi-checkpoint reuse: if sealed_cache covers steps <= sealed_step (< target_cp - 40),
    # load pre-computed early user messages and Episode summaries without re-parsing early JSONL lines.
    sealed_step = -1
    user_messages: list[tuple[int, str, bool]] = []  # (step_idx, text, is_fork_ancestor)
    episodes: list[EpisodeSummary] = []
    file_touches: dict[str, FileTouch] = {}
    skill_touches: dict[str, tuple[str, int]] = {}
    artifact_touches: dict[str, tuple[str, int]] = {}
    subagents: dict[str, SubagentRecord] = {}

    if (
        isinstance(sealed_cache, dict)
        and isinstance(sealed_cache.get("up_to_step"), int)
        and 0 < sealed_cache["up_to_step"] < target_cp
        and sealed_cache.get("lineage_len") == len(segments)
    ):
        sealed_step = int(sealed_cache["up_to_step"])
        for u_item in sealed_cache.get("users") or []:
            if isinstance(u_item, list) and len(u_item) == 3:
                user_messages.append((int(u_item[0]), str(u_item[1]), bool(u_item[2])))
        for ep_d in sealed_cache.get("episodes") or []:
            if isinstance(ep_d, dict):
                episodes.append(EpisodeSummary.from_dict(ep_d))
        for ft_d in sealed_cache.get("files") or []:
            if isinstance(ft_d, dict) and ft_d.get("path"):
                ft_obj = FileTouch.from_dict(ft_d)
                file_touches[norm_path_key(ft_obj.path)] = ft_obj
        for sk_item in sealed_cache.get("skills") or []:
            if isinstance(sk_item, list) and len(sk_item) == 2:
                sp, st = str(sk_item[0]), int(sk_item[1])
                skill_touches[norm_path_key(sp)] = (sp, st)
        for ar_item in sealed_cache.get("artifacts") or []:
            if isinstance(ar_item, list) and len(ar_item) == 2:
                ap, st = str(ar_item[0]), int(ar_item[1])
                artifact_touches[norm_path_key(ap)] = (ap, st)
        for sb_d in sealed_cache.get("subagents") or []:
            if isinstance(sb_d, dict) and sb_d.get("cid"):
                sb_obj = SubagentRecord.from_dict(sb_d)
                subagents[sb_obj.cid] = sb_obj

    dialogue_raw: list[tuple[int, str, str]] = []
    pending_subagent_spawns: list[tuple[int, str, str, str]] = []
    pending_tools: list[str] = []
    recent_tool_arcs: list[tuple[int, int, str, str, str]] = []  # (call_step, res_step, call_sig, status, content)
    last_call_step = -1
    last_call_sig = ""
    last_tool_calls_meta: list[str] = []

    cur_ep: EpisodeSummary | None = None
    next_ep_id = (episodes[-1].ep_id + 1) if episodes else 1

    def _ensure_ep(step_s: int) -> EpisodeSummary:
        nonlocal cur_ep, next_ep_id
        if cur_ep is None:
            cur_ep = EpisodeSummary(next_ep_id, step_s, step_s, '"[Post-Checkpoint Continuation]"', 55)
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
            dialogue_raw.append((int(seg["min_step"]), "fork", fork_banner))
            episodes.append(EpisodeSummary(next_ep_id, int(seg["min_step"]), int(seg["min_step"]), "", 60, fork_note=fork_banner))
            next_ep_id += 1

        with open(seg_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                step_idx = obj.get("step_index", -1)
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
                        dialogue_raw.append((step_idx, "user", f"[Step {step_idx} | User]:\n{utext}"))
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
                                        )
                            fpath = args.get("Path")
                            if isinstance(fpath, str):
                                fpath = fpath.strip().strip('"')
                            if isinstance(fpath, str) and is_abs_file_path(fpath):
                                norm_fpath = os.path.normpath(fpath) if os.name == "nt" else fpath
                                pkey = norm_path_key(norm_fpath)
                                bname = os.path.basename(norm_fpath)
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
                                        )
                                        file_touches[pkey] = ft
                                    ft.path = norm_fpath
                                    ft.last_step = step_idx
                                    ft.via_cmd = False
                                    if tname in ("edit_file", "write_file"):
                                        ft.modified = True
                                        if cur_ep is not None:
                                            cur_ep.importance += 25
                                            if bname not in cur_ep.mod_files:
                                                cur_ep.mod_files.append(bname)
                                        anchor_src = str(args.get("Replacement") or args.get("Target") or "")
                                        for aln in anchor_src.splitlines():
                                            if len(aln.strip()) >= 8:
                                                ft.edit_anchors.append(aln.strip()[:120])
                                                break
                                    elif tname == "read_file":
                                        if cur_ep is not None and bname not in cur_ep.ref_files and bname not in cur_ep.mod_files:
                                            cur_ep.ref_files.append(bname)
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
                        dialogue_raw.append((step_idx, "assistant", f"[Step {step_idx} | Assistant]:\n{tool_prefix}{mcontent}"))
                elif stype == "GENERIC":
                    _ensure_ep(step_idx)
                    gcontent = str(obj.get("content") or "")
                    status_str = str(obj.get("status") or "")
                    if status_str == "ERROR" and cur_ep is not None:
                        cur_ep.importance += 20
                        cur_ep.error_steps.append(step_idx)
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
                    if any(p in scontent for p in (*MARKER_SCAN_PREFIXES, *NUDGE_SCAN_PREFIXES)):
                        continue
                    m_msg = SUBAGENT_MSG_RE.search(scontent)
                    if m_msg:
                        sender_id = m_msg.group(1).strip()
                        reply_body = m_msg.group(2).strip()
                        reply_body = re.sub(r"\s*</SYSTEM_MESSAGE>\s*\Z", "", reply_body).strip()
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

    _flush_ep(target_cp - 1)
    if pending_tools:
        dialogue_raw.append((target_cp - 1, "tools", f"[Pre-Compaction In-Progress Tools]: {' -> '.join(pending_tools[:6])}"))

    # Section 1: Delta-Deduplicated User Request Timeline (complementing native # User Requests)
    real_user_indices = [idx for idx, (_, t, _) in enumerate(user_messages) if not t.startswith("--- [/fork branch ")]
    first_real_idx = real_user_indices[0] if real_user_indices else -1
    last_real_idx = real_user_indices[-1] if real_user_indices else -1

    real_user_count = 0
    user_lines: list[str] = []
    omitted_native_span: list[tuple[int, int]] = []  # (prompt_num, step_idx)

    def _flush_native_span() -> None:
        if not omitted_native_span:
            return
        if len(omitted_native_span) == 1:
            pnum, sidx = omitted_native_span[0]
            user_lines.append(f"- [#{pnum} @ step {sidx}]: *(verbatim in native `# User Requests` above)*")
        else:
            p1, s1 = omitted_native_span[0]
            p2, s2 = omitted_native_span[-1]
            user_lines.append(
                f"- [Prompts #{p1}..#{p2} @ steps {s1}..{s2}]: "
                f"*({len(omitted_native_span)} requests already preserved verbatim in native `# User Requests` above)*"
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
        else:
            _flush_native_span()
            user_lines.append(f"- [#{real_user_count} @ step {s}]: {txt}")
    _flush_native_span()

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
        all_user_block = f"{head_part}\n- [... middle prompts condensed for byte budget ...]\n" + "\n".join(tail_lines)

    # Section 2A: Active Subagents & Returned Conclusions
    subagent_blocks: list[str] = []
    used_sub_b = 0
    sorted_subs = sorted(subagents.values(), key=lambda r: r.last_step, reverse=True)[:MAX_SUBAGENTS]
    for srec in sorted_subs:
        rem_b = BUDGET_SUBAGENT_BYTES - used_sub_b
        if rem_b < 280:
            break
        cap_b = min(BUDGET_SINGLE_SUBAGENT_BYTES, rem_b - 100)
        body = srec.reply_excerpt if srec.reply_excerpt else f"Task brief: {srec.prompt_head}"
        clipped_body = clip_utf8_head_tail(body, cap_b, 0.65, "... [subagent report middle omitted] ...")
        blk = (
            f"#### [Subagent `{srec.cid}` | {srec.role} ({srec.subagent_type}) | {srec.status}]\n"
            f"{clipped_body}"
        )
        subagent_blocks.append(blk)
        used_sub_b += utf8_len(blk) + 2

    # Section 2B: Immediate Pre-Compaction Closed Tool Arcs (call signature + exit code + output)
    tool_snap_blocks: list[str] = []
    used_snap_b = 0
    for cstep, gstep, csig, gstatus, gtext in reversed(recent_tool_arcs[-3:]):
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
            blk = f"#### [Tool Arc @ steps {step_span}{st_tag}]{sig_note}\n```\n{cleaned}\n```"
            tool_snap_blocks.append(blk)
            used_snap_b += utf8_len(blk) + 2
    tool_snap_blocks.reverse()

    # Section 2C: Range-Aware Active Workspace Files (workspace explicit > bash -lc sniffed > scratch/)
    exclude_non_code = set(skill_touches.keys()) | set(artifact_touches.keys())
    mod_touches = _select_file_touches(file_touches, exclude_non_code, MAX_MODIFIED_FILES, modified_only=True)
    used_file_keys = exclude_non_code | {norm_path_key(ft.path) for ft in mod_touches}
    ref_touches = _select_file_touches(file_touches, used_file_keys, MAX_REFERENCED_FILES, modified_only=False)

    file_blocks: list[str] = []
    used_files_b = 0
    for role_label, items in (("Modified", mod_touches), ("Referenced", ref_touches)):
        for ft in items:
            rem_b = BUDGET_FILES_TOTAL_BYTES - used_files_b
            if rem_b < 800:
                break
            excerpt = read_file_smart(ft, min(BUDGET_SINGLE_FILE_BYTES, rem_b - 120))
            if excerpt:
                via_tag = " via cmd" if ft.via_cmd else ""
                blk = f"### [{role_label}{via_tag} @ step {ft.last_step}] `{ft.path}`\n```\n{excerpt}\n```"
                file_blocks.append(blk)
                used_files_b += utf8_len(blk) + 2

    # Section 3: Brain Root Artifacts (task.md / plans / reports) + Deduplicated Active Skills & Specs
    seen_doc_ids: set[str] = set()
    seen_doc_shas: set[str] = set()
    doc_blocks: list[str] = []
    used_docs_b = 0

    brain_arts = discover_brain_artifacts(segments, artifact_touches)
    sorted_skills = sorted(skill_touches.values(), key=lambda x: x[1], reverse=True)
    combined_docs = [("Brain Artifact", p, st) for p, st in brain_arts] + [("Skill/Spec", p, st) for p, st in sorted_skills]

    for kind_label, spath, sstep in combined_docs:
        if not is_eligible_text_file(spath):
            continue
        rem_b = BUDGET_ARTIFACTS_SKILLS_BYTES - used_docs_b
        if rem_b < 700:
            break
        try:
            raw_doc = Path(spath).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        sid, ssha = extract_skill_identity(spath, raw_doc)
        if sid in seen_doc_ids or ssha in seen_doc_shas:
            continue
        seen_doc_ids.add(sid)
        seen_doc_shas.add(ssha)
        clipped_doc = clip_utf8_head_tail(
            raw_doc,
            min(BUDGET_SINGLE_SKILL_BYTES, rem_b - 120),
            0.72,
            "... [document middle omitted; read_file for details] ...",
        )
        step_note = f"step {sstep}" if sstep < 90000 else "active"
        blk = f"### [{kind_label} · {step_note}] `{spath}`\n```\n{clipped_doc}\n```"
        doc_blocks.append(blk)
        used_docs_b += utf8_len(blk) + 2

    # Section 4: Tiered Pre-Compaction Dialogue (Tier 1 verbatim, Tier 2 condensed) + Tier 3 Episode Index & Recall CLI
    kept_turns: list[str] = []
    kept_min_step = target_cp
    used_turns_b = 0
    for rev_idx, (s_idx, role, entry) in enumerate(reversed(dialogue_raw)):
        is_recent = rev_idx < RECENT_VERBATIM_TURNS
        if is_recent or role in ("user", "fork", "tools"):
            cap_b = RECENT_TURN_MAX_BYTES if is_recent else 1_100
            clipped = clip_utf8_head_tail(entry, cap_b, 0.72, "...[turn clipped]...")
        else:
            clipped = clip_utf8_head_tail(entry, OLDER_TURN_MAX_BYTES, 0.68, "...[earlier report condensed]...")
        c_bytes = utf8_len(clipped) + 2
        if used_turns_b + c_bytes > BUDGET_DIALOGUE_TOTAL_BYTES and kept_turns:
            break
        kept_turns.append(clipped)
        kept_min_step = min(kept_min_step, s_idx)
        used_turns_b += c_bytes
    kept_turns.reverse()

    # Tier 3 Episode Directory Stubs for earlier episodes not fully covered by verbatim Tier 1
    verbatim_cutoff = dialogue_raw[-RECENT_VERBATIM_TURNS][0] if len(dialogue_raw) >= RECENT_VERBATIM_TURNS else 0
    stub_lines: list[str] = []
    used_stub_b = 0
    for ep in episodes:
        if ep.start_step >= verbatim_cutoff and not ep.fork_note:
            continue
        stub = ep.render_stub()
        sb = utf8_len(stub) + 1
        if used_stub_b + sb > BUDGET_EPISODE_INDEX_BYTES - 420:
            stub_lines.append("- ... [earliest episode stubs trimmed to fit index budget] ...")
            break
        stub_lines.append(stub)
        used_stub_b += sb

    recall_cli_block = (
        "### On-Demand Lossless Archive Recall (Zero Resident Overhead)\n"
        "If you need exact lines, diffs, or command logs from any folded step range above (including `/fork` ancestors), run:\n"
        f"- Expand step range: `bash -lc 'python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid {cur_cid} --expand START-END'`\n"
        f"- Search full archive: `bash -lc 'python -X utf8 ~/.gemini/config/hooks/agy_recall.py --cid {cur_cid} --search \"KEYWORD\"'`"
    )

    lineage_tag = ""
    if resolved_ancestors:
        chain_parts = [
            f"{str(seg['cid'])[:8]}({seg['min_step']}..{min(int(seg['max_step']), target_cp - 1)})"
            for seg in segments
            if int(seg["min_step"]) <= min(int(seg["max_step"]), target_cp - 1)
        ]
        lineage_tag = f" | fork_lineage={'->'.join(chain_parts)}"

    header_tag = f"{MARKER_PREFIX} | checkpoint={target_cp}{lineage_tag}"
    intro = (
        "**HANDOFF & ANTI-DUPLICATION PROTOCOL**:\n"
        "1. `<CONTEXT_SUMMARY>` above is a lossy summary; the records below are lossless ground truth from `transcript_full.jsonl` and live disk.\n"
        "2. Workspace file excerpts in Section 2 reflect **current live disk state** with exact line numbers — **do NOT re-run `read_file` on line ranges already shown below**.\n"
        "3. `Tool Arcs` and `Subagent` reports in Section 2 already completed before compaction — **build on them directly and avoid duplicating finished commands or subagents**.\n"
        "4. For older steps folded into the Episode Index, use the `--expand` / `--search` one-liners at the end of Section 4 instead of guessing."
    )

    ordered_sections: list[str] = [
        intro,
        f"## 1. User Request Timeline ({real_user_count} total; native-covered tail deduplicated)\n{all_user_block}",
    ]
    if subagent_blocks or tool_snap_blocks or file_blocks:
        sec2_parts = ["## 2. Live Tool State, Subagent Conclusions & Active Workspace Files"]
        if subagent_blocks:
            sec2_parts.append("### Active / Recently Completed Subagents\n" + "\n\n".join(subagent_blocks))
        if tool_snap_blocks:
            sec2_parts.append("### Pre-Compaction Closed Tool Arcs\n" + "\n\n".join(tool_snap_blocks))
        if file_blocks:
            sec2_parts.append("\n\n".join(file_blocks))
        ordered_sections.append("\n\n".join(sec2_parts))
    if doc_blocks:
        ordered_sections.append("## 3. Brain Artifacts & Active Skills/Specs (Deduplicated)\n" + "\n\n".join(doc_blocks))

    sec4_parts = ["## 4. Episode Index, Pre-Compaction Dialogue & Archive Recall"]
    if stub_lines:
        sec4_parts.append(f"### Earlier Episode Compartments ({len(stub_lines)} indexed)\n" + "\n".join(stub_lines))
    if kept_turns:
        sec4_parts.append(
            f"### Pre-Compaction Dialogue ({len(kept_turns)} entries: recent verbatim, mid-term condensed)\n\n"
            + "\n\n".join(kept_turns)
        )
    sec4_parts.append(recall_cli_block)
    ordered_sections.append("\n\n".join(sec4_parts))

    step_chunks = pack_inject_steps(header_tag, ordered_sections, MAX_STEP_UTF8_BYTES)
    full_msg = "\n\n".join(step_chunks)
    total_utf8 = sum(utf8_len(c) for c in step_chunks)

    if len(user_messages) <= 80:
        kept_cache_users = user_messages
    else:
        kept_cache_users = user_messages[:5] + user_messages[-75:]

    if len(episodes) <= 60:
        kept_cache_eps = episodes
    else:
        kept_cache_eps = episodes[:3] + episodes[-57:]

    top_cached_files = sorted(file_touches.values(), key=lambda x: (x.modified, x.last_step), reverse=True)[:12]
    top_cached_skills = sorted(skill_touches.values(), key=lambda x: x[1], reverse=True)[:8]
    top_cached_arts = sorted(artifact_touches.values(), key=lambda x: x[1], reverse=True)[:6]
    top_cached_subs = sorted(subagents.values(), key=lambda x: x.last_step, reverse=True)[:MAX_SUBAGENTS]

    new_sealed_cache = {
        "up_to_step": target_cp - 1,
        "lineage_len": len(segments),
        "users": [[s, t, anc] for s, t, anc in kept_cache_users],
        "episodes": [ep.to_dict() for ep in kept_cache_eps],
        "files": [ft.to_dict() for ft in top_cached_files],
        "skills": [[p, st] for p, st in top_cached_skills],
        "artifacts": [[p, st] for p, st in top_cached_arts],
        "subagents": [sb.to_dict() for sb in top_cached_subs],
    }

    return full_msg, {
        "checkpoint": target_cp,
        "fork_hops": len(resolved_ancestors),
        "user_msgs": real_user_count,
        "native_cp_users": len(native_cp_users),
        "subagents": len(subagent_blocks),
        "tool_snaps": len(tool_snap_blocks),
        "brain_artifacts": len(brain_arts),
        "docs_and_skills": len(doc_blocks),
        "files": len(file_blocks),
        "episodes": len(episodes),
        "kept_turns": len(kept_turns),
        "inject_steps": len(step_chunks),
        "step_bytes": [utf8_len(c) for c in step_chunks],
        "chunks": step_chunks,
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
            parts.append(clip_utf8_head_tail(content.strip(), cap, 0.7, "...[response clipped]..."))
        return "\n".join(parts)
    if stype == "GENERIC":
        cap = 5000 if verbose else 2200
        cleaned, exit_c = _clean_tool_output(content, cap)
        if not cleaned:
            return ""
        tag = f" | {status}" if status and status != "DONE" else ""
        ec = f" | exit={exit_c}" if exit_c else ""
        return f"### [Step {sidx} | TOOL_RESULT{tag}{ec}]\n```\n{cleaned}\n```"
    if stype == "SYSTEM_MESSAGE":
        if any(p in content for p in (*MARKER_SCAN_PREFIXES, *NUDGE_SCAN_PREFIXES)):
            return ""
        m = SUBAGENT_MSG_RE.search(content)
        if m:
            cap = 4500 if verbose else 2000
            body = clip_utf8_head_tail(m.group(2).strip(), cap, 0.7, "...[subagent message clipped]...")
            return f"### [Step {sidx} | SUBAGENT `{m.group(1)}`]\n{body}"
    return ""


def cli_expand_range(full_path: Path, spec: str, verbose: bool = False, max_bytes: int | None = None) -> str:
    m = re.match(r"^\s*(\d+)(?:\s*[-:..]+\s*(\d+))?\s*$", spec or "")
    if not m:
        return f"Invalid --expand range '{spec}'. Expected N or START-END (e.g. 35-48)."
    s_start = int(m.group(1))
    s_end = int(m.group(2)) if m.group(2) is not None else s_start
    if s_end < s_start:
        s_start, s_end = s_end, s_start

    budget = max_bytes or (CLI_EXPAND_VERBOSE_BYTES if verbose else CLI_EXPAND_DEFAULT_BYTES)
    cur_cid, segs = _iter_full_lineage_steps(full_path)
    out_blocks: list[str] = [f"# Archive Expand `{cur_cid[:8]}` · Steps {s_start}..{s_end}"]
    used_b = utf8_len(out_blocks[0]) + 4
    truncated_at: int | None = None

    for seg in segs:
        smin, smax = int(seg["min_step"]), int(seg["max_step"])
        if smax < s_start or smin > s_end:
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
                if sidx < max(smin, s_start):
                    continue
                if sidx > min(smax, s_end):
                    break
                rendered = _format_archive_step(obj, verbose=verbose)
                if not rendered:
                    continue
                rb = utf8_len(rendered) + 2
                if used_b + rb > budget and len(out_blocks) > 1:
                    truncated_at = sidx
                    break
                out_blocks.append(rendered)
                used_b += rb
        if truncated_at is not None:
            break

    if len(out_blocks) == 1:
        out_blocks.append("*(No matching steps found in requested range.)*")
    elif truncated_at is not None:
        out_blocks.append(
            f"\n... [Output capped at {budget} bytes before step {truncated_at}; re-run with `--expand {truncated_at}-{s_end}`] ..."
        )
    return "\n\n".join(out_blocks)


def cli_search_archive(full_path: Path, query: str, limit: int = 15, max_bytes: int = CLI_SEARCH_DEFAULT_BYTES) -> str:
    q = (query or "").strip()
    if not q:
        return "Empty --search query."
    try:
        pat = re.compile(q, re.I)
    except re.error:
        pat = re.compile(re.escape(q), re.I)

    cur_cid, segs = _iter_full_lineage_steps(full_path)
    hits: list[str] = []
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
                raw_c = str(obj.get("content") or "")
                if stype == "SYSTEM_MESSAGE" and any(p in raw_c for p in (*MARKER_SCAN_PREFIXES, *NUDGE_SCAN_PREFIXES)):
                    continue
                tcs_str = json.dumps(obj.get("tool_calls") or [], ensure_ascii=False) if obj.get("tool_calls") else ""
                hay = f"{extract_user_text(raw_c) if stype == 'USER_INPUT' else raw_c}\n{tcs_str}"
                m = pat.search(hay)
                if not m:
                    continue
                start_c = max(0, m.start() - 80)
                end_c = min(len(hay), m.end() + 140)
                snip = norm_ws_text(hay[start_c:end_c])
                hits.append(f"- **[Step {sidx} | {stype}{seg_tag}]**: {snip}")

    if not hits:
        return f"# Archive Search `{cur_cid[:8]}` for `{q}`\n*(0 matches across session and `/fork` lineage.)*"

    selected = hits[-limit:]
    header = f"# Archive Search `{cur_cid[:8]}` for `{q}` ({len(hits)} total hits, showing latest {len(selected)})"
    out_lines = [header]
    used_b = utf8_len(header) + 120
    for h in selected:
        hb = utf8_len(h) + 1
        if used_b + hb > max_bytes:
            break
        out_lines.append(h)
        used_b += hb
    out_lines.append(f"\nUse `--cid {cur_cid} --expand STEP` (e.g. `START-END`) to inspect full step context.")
    return "\n".join(out_lines)


def run_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="agy-recall: On-Demand Post-Compaction Archive Recall CLI")
    parser.add_argument("--cid", default="", help="Conversation ID or prefix")
    parser.add_argument("--transcript", default="", help="Explicit path to transcript_full.jsonl")
    parser.add_argument("--expand", default="", help="Step or range to expand, e.g. 42 or 35-48")
    parser.add_argument("--search", default="", help="Keyword or regex to search across lineage")
    parser.add_argument("--verbose", action="store_true", help="Include thinking and full tool args in --expand")
    parser.add_argument("--limit", type=int, default=15, help="Max hits for --search")
    parser.add_argument("--max-bytes", type=int, default=0, help="Override UTF-8 output cap")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    tpath = Path(args.transcript) if args.transcript else resolve_cid_to_transcript(args.cid)
    if tpath is None or not tpath.is_file():
        print(f"Transcript not found for cid='{args.cid}' transcript='{args.transcript}'")
        return 1
    if args.expand:
        print(cli_expand_range(tpath, args.expand, verbose=args.verbose, max_bytes=(args.max_bytes or None)))
        return 0
    if args.search:
        cap = args.max_bytes or CLI_SEARCH_DEFAULT_BYTES
        print(cli_search_archive(tpath, args.search, limit=args.limit, max_bytes=cap))
        return 0
    print("Specify --expand START-END or --search QUERY.")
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
    event_name = str(payload.get("hookEventName") or "PreInvocation")

    latest_cp, max_step, new_offset, latest_tokens, saw_nudge = scan_compact_tail(
        compact_path, prev_offset, prev_cp, prev_tokens
    )
    cur_epoch = latest_cp if latest_cp is not None else -1
    if saw_nudge:
        nudge_epoch = cur_epoch

    if latest_cp is None or latest_cp == prev_cp:
        # Optional single-shot High-Water Nudge before auto-compaction hits (only on PreInvocation)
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
