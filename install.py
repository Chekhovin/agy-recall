#!/usr/bin/env python3
"""Cross-platform installer & uninstaller for agy-recall (~/.gemini/config/hooks.json)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

HOOK_KEY = "agy-recall"
LEGACY_KEYS = ("post-compact-rehydrate",)
SCRIPT_NAME = "agy_recall.py"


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
                "timeout": 10,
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
    dst_script = config_dir / "hooks" / SCRIPT_NAME
    if not dst_script.is_file():
        print(f"MISSING: {dst_script}", file=sys.stderr)
        return 1
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(dst_script)],
        cwd=str(config_dir),
        input="{}",
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=10,
    )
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
