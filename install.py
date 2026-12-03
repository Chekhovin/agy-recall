#!/usr/bin/env python3
"""Cross-platform installer & uninstaller for agy-recall (~/.gemini/config/hooks.json)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

HOOK_KEY = "agy-recall"
LEGACY_KEYS = ("post-compact-rehydrate",)
SCRIPT_NAME = "agy_recall.py"
HOOK_TIMEOUT = 10


def resolve_python_cmd() -> str:
    if os.name == "nt":
        return f"python -X utf8 ./hooks/{SCRIPT_NAME}"
    return f"python3 -X utf8 ./hooks/{SCRIPT_NAME}"


def install(config_dir: Path) -> int:
    src_script = Path(__file__).resolve().parent / SCRIPT_NAME
    if not src_script.is_file():
        print(f"ERROR: {SCRIPT_NAME} not found next to install.py", file=sys.stderr)
        return 1

    hooks_dir = config_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    dst_script = hooks_dir / SCRIPT_NAME
    shutil.copy2(src_script, dst_script)
    if os.name != "nt":
        dst_script.chmod(0o755)

    hooks_json = config_dir / "hooks.json"
    cfg: dict = {}
    if hooks_json.is_file():
        cfg = json.loads(hooks_json.read_text(encoding="utf-8"))

    for lk in LEGACY_KEYS:
        cfg.pop(lk, None)

    cfg[HOOK_KEY] = {
        "enabled": True,
        "PreInvocation": [
            {
                "type": "command",
                "command": resolve_python_cmd(),
                "timeout": HOOK_TIMEOUT,
            }
        ],
    }
    hooks_json.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(f"Installed {SCRIPT_NAME} -> {dst_script}")
    print(f"Registered '{HOOK_KEY}' in {hooks_json}")
    return check(config_dir)


def uninstall(config_dir: Path) -> int:
    hooks_json = config_dir / "hooks.json"
    if hooks_json.is_file():
        cfg = json.loads(hooks_json.read_text(encoding="utf-8"))
        if HOOK_KEY in cfg:
            cfg.pop(HOOK_KEY, None)
            hooks_json.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
            print(f"Removed '{HOOK_KEY}' from {hooks_json}")
    dst_script = config_dir / "hooks" / SCRIPT_NAME
    if dst_script.is_file():
        dst_script.unlink()
        print(f"Removed {dst_script}")
    return 0


def check(config_dir: Path) -> int:
    hooks_json = config_dir / "hooks.json"
    try:
        cfg = json.loads(hooks_json.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"MISSING: {hooks_json}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"SELF-CHECK FAILED: cannot read {hooks_json}: {exc}", file=sys.stderr)
        return 1

    hook = cfg.get(HOOK_KEY) if isinstance(cfg, dict) else None
    if not isinstance(hook, dict) or hook.get("enabled") is not True:
        print(f"SELF-CHECK FAILED: '{HOOK_KEY}' is missing or not enabled in {hooks_json}", file=sys.stderr)
        return 1

    dst_script = config_dir / "hooks" / SCRIPT_NAME
    if not dst_script.is_file():
        print(f"MISSING: {dst_script}", file=sys.stderr)
        return 1

    script_path = dst_script.resolve()
    handlers = hook.get("PreInvocation")
    args: list[str] = []
    timeout = HOOK_TIMEOUT
    for handler in handlers if isinstance(handlers, list) else ():
        if not isinstance(handler, dict) or handler.get("type") != "command":
            continue
        command = handler.get("command")
        if not isinstance(command, str):
            continue
        try:
            tokens = shlex.split(command, posix=os.name != "nt")
            if os.name == "nt":
                tokens = [token[1:-1] if token[:1] in ('"', "'") and token[-1:] == token[:1] else token for token in tokens]
            if any(Path(token).name == SCRIPT_NAME and (config_dir / token).resolve() == script_path for token in tokens):
                args = tokens
                registered_timeout = handler.get("timeout")
                if type(registered_timeout) in (int, float) and 0 < registered_timeout < float("inf"):
                    timeout = registered_timeout
                break
        except (OSError, ValueError, RuntimeError):
            continue
    if not args:
        print(f"SELF-CHECK FAILED: no PreInvocation command for {SCRIPT_NAME} in '{HOOK_KEY}'", file=sys.stderr)
        return 1

    try:
        proc = subprocess.run(
            args,
            cwd=str(config_dir),
            input="{}",
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        print(f"SELF-CHECK FAILED: registered command timed out after {timeout}s", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"SELF-CHECK FAILED: registered command could not run: {exc}", file=sys.stderr)
        return 1
    if proc.returncode != 0 or proc.stdout.strip() != "{}":
        print(f"SELF-CHECK FAILED: rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}", file=sys.stderr)
        return 1
    print("Self-check OK: hook responds '{}' cleanly on idle turn.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Install, verify, or uninstall agy-recall.")
    parser.add_argument("--config-dir", default=str(Path.home() / ".gemini" / "config"), help="Target ~/.gemini/config path")
    parser.add_argument("--uninstall", action="store_true", help="Remove agy-recall hook registration and script")
    parser.add_argument("--check", action="store_true", help="Run non-destructive health check only")
    args = parser.parse_args()
    cdir = Path(args.config_dir).expanduser().resolve()
    if args.uninstall:
        return uninstall(cdir)
    if args.check:
        return check(cdir)
    return install(cdir)


if __name__ == "__main__":
    raise SystemExit(main())
