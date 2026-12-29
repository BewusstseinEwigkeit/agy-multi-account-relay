#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Codex-team-style isolated concurrent profile launcher (`agy1`, `agy2`, `agy3`, ...).

Runs each account inside its own HOME/USERPROFILE with:
- Dedicated file OAuth token, conversation history, SQLite summaries, and `--no-server`
- Shared rules, skills, plugins, MCP, hooks, settings, `.gitconfig`, and `.ssh`
  via NTFS junctions/hardlinks (Windows) or symlinks (macOS/Linux).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import agy_pool_core as core  # noqa: E402


def _is_link_or_reparse(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if os.name == "nt":
            st = os.lstat(path)
            return bool(getattr(st, "st_file_attributes", 0) & 0x400)
    except OSError:
        pass
    return False


def ensure_dir_link(link_path: Path, target_path: Path) -> None:
    if not target_path.exists() or _is_link_or_reparse(link_path):
        return
    if link_path.exists():
        if link_path.is_dir():
            try:
                if any(link_path.iterdir()):
                    return
                link_path.rmdir()
            except OSError:
                return
        else:
            return
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=core.NO_WINDOW,
            check=False,
        )
    else:
        try:
            os.symlink(target_path, link_path, target_is_directory=True)
        except FileExistsError:
            return


def ensure_file_link(link_path: Path, target_path: Path) -> None:
    if not target_path.is_file() or link_path.exists() or _is_link_or_reparse(link_path):
        return
    link_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            os.link(target_path, link_path)
        else:
            os.symlink(target_path, link_path)
    except FileExistsError:
        return
    except OSError:
        if link_path.exists():
            return
        tmp = link_path.with_name(f"{link_path.name}.{os.getpid()}.tmp")
        try:
            shutil.copy2(target_path, tmp)
            os.replace(tmp, link_path)
        except OSError:
            tmp.unlink(missing_ok=True)


def sync_config_file(dst: Path, src: Path, *, overwrite_if_tiny: int = 128) -> None:
    if not src.is_file():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    need_copy = False
    if not dst.exists():
        need_copy = True
    else:
        try:
            dst_st, src_st = dst.stat(), src.stat()
            if dst_st.st_size <= overwrite_if_tiny and src_st.st_size > dst_st.st_size:
                need_copy = True
            elif src_st.st_mtime > dst_st.st_mtime + 2:
                need_copy = True
        except OSError:
            need_copy = False
    if need_copy:
        tmp = dst.with_name(f"{dst.name}.{os.getpid()}.tmp")
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)
        except OSError:
            tmp.unlink(missing_ok=True)


def prepare_profile_home(acct_home: Path, real_home: Path | None = None) -> None:
    rh = real_home or core.real_home()
    acct_home.mkdir(parents=True, exist_ok=True)

    dir_links = [
        (acct_home / ".gemini" / "skills", rh / ".gemini" / "skills"),
        (acct_home / ".gemini" / "antigravity", rh / ".gemini" / "antigravity"),
        (acct_home / ".gemini" / "config" / "plugins", rh / ".gemini" / "config" / "plugins"),
        (acct_home / ".gemini" / "config" / "skills", rh / ".gemini" / "config" / "skills"),
        (acct_home / ".gemini" / "config" / "sidecars", rh / ".gemini" / "config" / "sidecars"),
        (acct_home / ".gemini" / "config" / "node_modules", rh / ".gemini" / "config" / "node_modules"),
        (acct_home / ".agents", rh / ".agents"),
        (acct_home / ".ssh", rh / ".ssh"),
        (acct_home / ".claude", rh / ".claude"),
        (acct_home / ".codex", rh / ".codex"),
    ]
    for dst, src in dir_links:
        ensure_dir_link(dst, src)

    file_links = [
        (acct_home / "AGENTS.md", rh / "AGENTS.md"),
        (acct_home / ".gitconfig", rh / ".gitconfig"),
        (acct_home / ".gemini" / "GEMINI.md", rh / ".gemini" / "GEMINI.md"),
    ]
    for dst, src in file_links:
        ensure_file_link(dst, src)

    configs = [
        (acct_home / ".gemini" / "antigravity-cli" / "settings.json", rh / ".gemini" / "antigravity-cli" / "settings.json"),
        (acct_home / ".gemini" / "config" / "config.json", rh / ".gemini" / "config" / "config.json"),
        (acct_home / ".gemini" / "config" / "hooks.json", rh / ".gemini" / "config" / "hooks.json"),
        (acct_home / ".gemini" / "config" / "mcp_config.json", rh / ".gemini" / "config" / "mcp_config.json"),
    ]
    for dst, src in configs:
        sync_config_file(dst, src)


def adjust_args(args: list[str]) -> tuple[list[str], bool]:
    out = list(args)
    default_skip = os.environ.get("AGY_DEFAULT_SKIP_PERMISSIONS", "1") != "0"
    skip_perms = default_skip
    if "--no-dangerously-skip-permissions" in out:
        skip_perms = False
        out = [a for a in out if a != "--no-dangerously-skip-permissions"]

    is_sub = bool(out and not out[0].startswith("-") and out[0].casefold() in core.AGY_SUBCOMMANDS)
    is_non_interactive = is_sub or any(a in core.NON_INTERACTIVE_FLAGS for a in out)

    if not is_non_interactive and skip_perms and "--dangerously-skip-permissions" not in out:
        out.insert(0, "--dangerously-skip-permissions")
    if not is_sub and "--no-server" not in out and "--server" not in out and "--help" not in out and "-h" not in out:
        out.insert(0, "--no-server")
    return out, (not is_non_interactive)


def _set_title(title: str) -> None:
    try:
        if sys.stdout.isatty():
            sys.stdout.write(f"\x1b]0;{title}\x07")
            sys.stdout.flush()
    except Exception:
        pass


def main(argv: list[str]) -> int:
    if not argv:
        print("Usage: agy_profile.py <slot-or-alias> [agy args...]", file=sys.stderr)
        return 2
    selector = argv[0]
    agy_args = argv[1:]

    accounts = core.discover_accounts()
    try:
        target = core.find_account(selector, accounts)
        acct_home = target["home"]
        alias = target["alias"]
        slot_label = str(target["number"])
    except core.UserError:
        # Allow `agy1 login` before the slot has a token yet.
        if agy_args and agy_args[0].casefold() == "login":
            alias = f"acc{selector}" if selector.isdigit() else core.validate_alias(selector)
            acct_home = core.accounts_root() / alias
            acct_home.mkdir(parents=True, exist_ok=True)
            (acct_home / ".agy-pool-alias").write_text(alias, encoding="utf-8")
            slot_label = selector
        else:
            print(f"No account registered for slot {selector!r}. Run: agy-pool login acc{selector}", file=sys.stderr)
            return 2

    prepare_profile_home(acct_home)
    env = core.agy_env(acct_home, disable_guard=True)
    env["AGY_PROFILE_SLOT"] = slot_label
    env["AGY_ACTIVE_ALIAS"] = alias
    env["AGY_REAL_USERPROFILE"] = str(core.real_home())

    final_args, is_interactive = adjust_args(agy_args)
    if is_interactive:
        _set_title(f"AGY-{slot_label} ({alias})")

    proc = subprocess.Popen([str(core.find_native_agy_exe()), *final_args], env=env)
    while True:
        try:
            return proc.wait()
        except KeyboardInterrupt:
            continue


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
