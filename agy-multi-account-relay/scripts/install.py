#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cross-platform installer / uninstaller for agy-multi-account-relay.

Installs:
- Scripts & CLI wrappers (`agy-pool`, optional `agy`, and `agy1`..`agyN`) into ~/.local/bin
- `agy-quota-guard` hook entries into ~/.gemini/config/hooks.json (merges cleanly)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
CORE_FILES = ("agy_pool_core.py", "agy_entry.py", "agy_profile.py", "agy_quota_guard.py")
HOOK_KEY = "agy-quota-guard"


def _home() -> Path:
    override = os.environ.get("AGY_POOL_HOME")
    return Path(override).expanduser() if override else Path.home()


def _write_wrapper(bin_dir: Path, name: str, target_py: Path, extra_args: str = "", *, dry_run: bool = False) -> Path:
    py = sys.executable
    if os.name == "nt":
        path = bin_dir / f"{name}.cmd"
        args_part = f" {extra_args}" if extra_args else ""
        content = f'@echo off\n"{py}" -X utf8 "{target_py}"{args_part} %*\n'
    else:
        path = bin_dir / name
        args_part = f" {extra_args}" if extra_args else ""
        content = f'#!/usr/bin/env sh\nexec "{py}" -X utf8 "{target_py}"{args_part} "$@"\n'
    if dry_run:
        print(f"[dry-run] write {path}")
        return path
    path.write_text(content, encoding="utf-8")
    if os.name != "nt":
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _update_hooks(home: Path, guard_py: Path, *, remove: bool = False, dry_run: bool = False) -> None:
    hooks_path = home / ".gemini" / "config" / "hooks.json"
    data: dict = {}
    if hooks_path.is_file():
        try:
            loaded = json.loads(hooks_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}
    if remove:
        if HOOK_KEY not in data:
            return
        if dry_run:
            print(f"[dry-run] remove {HOOK_KEY} from {hooks_path}")
            return
        data.pop(HOOK_KEY, None)
    else:
        py_cmd = sys.executable.replace("\\", "/")
        guard_cmd = str(guard_py).replace("\\", "/")
        cmd = f'"{py_cmd}" -X utf8 "{guard_cmd}"'
        data[HOOK_KEY] = {
            "SessionStart": [{"type": "command", "command": cmd, "timeout": 8}],
            "PreInvocation": [{"type": "command", "command": cmd, "timeout": 15}],
            "Stop": [{"type": "command", "command": cmd, "timeout": 45}],
        }
        if dry_run:
            print(f"[dry-run] register {HOOK_KEY} in {hooks_path}")
            return
    hooks_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = hooks_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, hooks_path)


def install(profiles: int, *, install_agy_wrapper: bool, install_hooks: bool, dry_run: bool) -> int:
    home = _home()
    bin_dir = home / ".local" / "bin"
    lib_dir = home / ".local" / "share" / "agy-multi-account-relay"

    if not dry_run:
        bin_dir.mkdir(parents=True, exist_ok=True)
        lib_dir.mkdir(parents=True, exist_ok=True)

    for fname in CORE_FILES:
        src = SCRIPT_DIR / fname
        dst = lib_dir / fname
        if dry_run:
            print(f"[dry-run] copy {src} -> {dst}")
        else:
            shutil.copy2(src, dst)

    _write_wrapper(bin_dir, "agy-pool", lib_dir / "agy_pool_core.py", dry_run=dry_run)
    if install_agy_wrapper:
        _write_wrapper(bin_dir, "agy", lib_dir / "agy_entry.py", dry_run=dry_run)
    for i in range(1, profiles + 1):
        _write_wrapper(bin_dir, f"agy{i}", lib_dir / "agy_profile.py", extra_args=str(i), dry_run=dry_run)

    if install_hooks:
        _update_hooks(home, lib_dir / "agy_quota_guard.py", remove=False, dry_run=dry_run)

    print(f"Installed agy-multi-account-relay into {bin_dir} (profiles: {profiles}).")
    return 0


def uninstall(profiles: int, *, dry_run: bool) -> int:
    home = _home()
    bin_dir = home / ".local" / "bin"
    lib_dir = home / ".local" / "share" / "agy-multi-account-relay"
    ext = ".cmd" if os.name == "nt" else ""

    names = ["agy-pool", "agy", *(f"agy{i}" for i in range(1, max(profiles, 9) + 1))]
    for name in names:
        p = bin_dir / f"{name}{ext}"
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if "agy-multi-account-relay" not in text:
            continue
        if dry_run:
            print(f"[dry-run] remove {p}")
        else:
            p.unlink(missing_ok=True)

    if lib_dir.exists():
        if dry_run:
            print(f"[dry-run] remove {lib_dir}")
        else:
            shutil.rmtree(lib_dir, ignore_errors=True)

    _update_hooks(home, lib_dir / "agy_quota_guard.py", remove=True, dry_run=dry_run)
    print("Uninstalled agy-multi-account-relay cleanly.")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Install or uninstall agy-multi-account-relay.")
    parser.add_argument("--profiles", type=int, default=3, help="Number of agy1..agyN concurrent wrappers (default: 3)")
    parser.add_argument("--no-agy-wrapper", action="store_true", help="Do not install the transparent `agy` wrapper")
    parser.add_argument("--no-hooks", action="store_true", help="Do not modify ~/.gemini/config/hooks.json")
    parser.add_argument("--uninstall", action="store_true", help="Remove installed wrappers, scripts, and hook entry")
    parser.add_argument("--dry-run", action="store_true", help="Preview actions without writing files")
    args = parser.parse_args(argv)

    if args.uninstall:
        return uninstall(args.profiles, dry_run=args.dry_run)
    return install(
        max(0, args.profiles),
        install_agy_wrapper=not args.no_agy_wrapper,
        install_hooks=not args.no_hooks,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
