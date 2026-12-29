#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Transparent single-entry launcher for `agy`.

- Keeps daily UX identical: run `agy`, `agy -c`, or `agy -r <id>`.
- Always uses file-based OAuth tokens (`AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`),
  completely bypassing single-slot OS keyring stale-auth loops.
- Sticky on the active healthy account; rotates on launch only when token is missing
  or cached remaining quota <= 5%.
- Non-interactive & subcommand calls (`-p`, `--version`, `usage`, `login`, `mcp`,
  `plugin`, `acp`, `server`, etc.) pass through with zero extra stdout output.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import agy_pool_core as core  # noqa: E402

AUTO_PICK_MIN_REMAINING = 5.0


def _detect_model_group(args: list[str]) -> str:
    model = ""
    for i, a in enumerate(args):
        if a == "--model" and i + 1 < len(args):
            model = args[i + 1]
            break
        if a.startswith("--model="):
            model = a.split("=", 1)[1]
            break
    low = model.casefold()
    if any(k in low for k in ("claude", "opus", "sonnet", "haiku", "gpt", "o1", "o3", "o4")):
        return "3p"
    return "gemini"


def _is_interactive_call(args: list[str]) -> tuple[bool, bool]:
    is_sub = bool(args and not args[0].startswith("-") and args[0].casefold() in core.AGY_SUBCOMMANDS)
    if is_sub:
        return False, True
    if any(a in core.NON_INTERACTIVE_FLAGS for a in args):
        return False, False
    return True, False


def choose_healthy_account(accounts: list[dict], group: str, *, allow_switch: bool) -> dict | None:
    if not accounts:
        return None
    with core.file_lock(core.lock_file()):
        core.sync_default_to_accounts(accounts)
        current = core.active_account(accounts)
        if current is not None:
            core.activate_account(current, accounts)
        if current is not None and not allow_switch:
            return current
        usage_map, _ = core.cache_snapshot(accounts)
        cur_rem = core.group_min_remaining(usage_map.get(current["alias"]), group) if current else None
        if current is not None and (cur_rem is None or cur_rem > AUTO_PICK_MIN_REMAINING):
            return current
        best = max(
            accounts,
            key=lambda a: (
                core.group_min_remaining(usage_map.get(a["alias"]), group)
                if core.group_min_remaining(usage_map.get(a["alias"]), group) is not None
                else -1.0,
                1 if (current and a["alias"] == current["alias"]) else 0,
            ),
        )
        core.activate_account(best, accounts)
        return best


def _set_title(title: str) -> None:
    try:
        if sys.stdout.isatty():
            sys.stdout.write(f"\x1b]0;{title}\x07")
            sys.stdout.flush()
    except Exception:
        pass


def main(argv: list[str]) -> int:
    raw_args = list(argv)

    if raw_args and raw_args[0] in ("--version", "-v", "--help", "-h", "help"):
        env = core.agy_env(core.real_home(), disable_guard=True)
        return subprocess.call([str(core.find_native_agy_exe()), *raw_args], env=env)

    if os.environ.get("AGY_PROFILE_SLOT"):
        return subprocess.call([str(core.find_native_agy_exe()), *raw_args])

    is_interactive, is_sub = _is_interactive_call(raw_args)
    group = _detect_model_group(raw_args)

    default_skip = os.environ.get("AGY_DEFAULT_SKIP_PERMISSIONS", "1") != "0"
    skip_perms = default_skip
    args: list[str] = []
    for a in raw_args:
        if a == "--no-dangerously-skip-permissions":
            skip_perms = False
            continue
        args.append(a)

    bypass_pick = is_sub and args[0].casefold() in ("login", "logout", "update", "install", "server", "acp")

    chosen: dict | None = None
    if not bypass_pick:
        try:
            accounts = core.discover_accounts()
            chosen = choose_healthy_account(accounts, group, allow_switch=is_interactive)
        except Exception:
            chosen = None

    enable_guard = is_interactive and os.environ.get("AGY_QUOTA_GUARD_DISABLE") != "1"
    env = core.agy_env(core.real_home(), disable_guard=not enable_guard)
    if chosen:
        env["AGY_ACTIVE_ALIAS"] = chosen["alias"]

    if is_interactive:
        if skip_perms and "--dangerously-skip-permissions" not in args:
            args.insert(0, "--dangerously-skip-permissions")
        if "--no-server" not in args and "--server" not in args:
            args.insert(0, "--no-server")
        if chosen:
            _set_title(f"AGY ({chosen['alias']})")

    proc = subprocess.Popen([str(core.find_native_agy_exe()), *args], env=env)
    rc = 0
    try:
        while True:
            try:
                rc = proc.wait()
                break
            except KeyboardInterrupt:
                continue
    finally:
        try:
            with core.file_lock(core.lock_file()):
                core.sync_default_to_accounts(core.discover_accounts())
        except Exception:
            pass
        if is_interactive and chosen:
            try:
                core.mark_cache_dirty(chosen["alias"])
            except Exception:
                pass
    return rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
