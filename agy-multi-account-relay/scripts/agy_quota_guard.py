#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Low-risk Antigravity CLI (`agy`) automatic account relay hook.

Register in ~/.gemini/config/hooks.json under SessionStart, PreInvocation, and Stop.
- Zero periodic polling (reads local low-frequency randomized cache only).
- Stop hook: triggers on genuine 429 / quota / rate-limit errors, marks current group
  depleted, waits a 4-8s random buffer, switches default file token to fullest backup,
  launches a new terminal tab resuming the exact conversation, and rolls back on failure.
- PreInvocation hook: cache-only; preempts only if fresh (<30 min) cache shows <= 2% left.
- Never triggers for `-p`/`--print`, `acp`, swarm workers, or isolated `agy1..N` profiles.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import agy_pool_core as core  # noqa: E402

SOFT_PREEMPT_REMAINING_MAX = 2.0
FRESH_CACHE_MAX_AGE_SECONDS = 30 * 60
BACKUP_MIN_REMAINING = 10.0
COOLDOWN_SECONDS = 300
EXHAUSTED_WINDOW_SECONDS = 4 * 3600
HUMAN_BUFFER_MIN = 4.0
HUMAN_BUFFER_MAX = 8.0
LAUNCH_VERIFY_DELAY = 1.5
LAUNCH_VERIFY_RETRIES = 4
SKIP_PERMS_FLAG = "--dangerously-skip-permissions"

QUOTA_ERROR_RE = re.compile(
    r"(429|resource_exhausted|quota|rate[\s_-]*limit|limit[\s_-]*exceeded|too many requests|capacity|额度|配额|限流)",
    re.IGNORECASE,
)


def _relay_state_path() -> Path:
    return core.state_dir() / "relay-state.json"


def _log_path() -> Path:
    return core.state_dir() / "relay.log"


def _log(msg: str) -> None:
    try:
        lp = _log_path()
        lp.parent.mkdir(parents=True, exist_ok=True)
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(lp, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def _emit(obj: dict) -> int:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def _read_json(path: Path, default):
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return default


def _write_json(path: Path, data) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def _model_group(model_name: str | None) -> str:
    low = (model_name or "").lower()
    if any(k in low for k in ("claude", "opus", "sonnet", "haiku", "gpt", "o1", "o3", "o4")):
        return "3p"
    return "gemini"


def _is_interactive_cli_session(payload: dict) -> bool:
    if os.environ.get("AGY_QUOTA_GUARD_DISABLE") == "1":
        return False
    if os.environ.get("AGY_PROFILE_SLOT"):
        return False
    if os.environ.get("AGY_QUOTA_GUARD_FORCE_INTERACTIVE") == "1":
        return True
    tp = str(payload.get("transcriptPath") or "")
    if tp and "antigravity-cli" not in tp.lower():
        return False
    if any(k.startswith("MA_SWARM") for k in os.environ):
        return False
    return True


def _load_relay_state() -> dict:
    data = _read_json(_relay_state_path(), {})
    return data if isinstance(data, dict) else {}


def _save_relay_state(data: dict) -> None:
    now = time.time()
    cleaned = {
        cid: entry for cid, entry in data.items()
        if isinstance(entry, dict) and (now - float(entry.get("ts", 0))) < 86400
    }
    _write_json(_relay_state_path(), cleaned)


def _conv_exhausted(state: dict, conv_id: str) -> set[str]:
    entry = state.get(conv_id)
    if not isinstance(entry, dict):
        return set()
    now = time.time()
    return {
        str(alias)
        for alias, ts in (entry.get("exhausted") or {}).items()
        if isinstance(ts, (int, float)) and (now - float(ts)) < EXHAUSTED_WINDOW_SECONDS
    }


def _in_cooldown(state: dict, conv_id: str) -> bool:
    entry = state.get(conv_id)
    if not isinstance(entry, dict):
        return False
    return (time.time() - float(entry.get("last_handoff_ts", 0))) < COOLDOWN_SECONDS


def _record_handoff(state: dict, conv_id: str, old_alias: str, new_alias: str, *, dry_run: bool) -> None:
    if dry_run or not conv_id:
        return
    now = time.time()
    entry = state.get(conv_id) if isinstance(state.get(conv_id), dict) else {}
    exhausted = dict(entry.get("exhausted") or {})
    if old_alias:
        exhausted[old_alias] = now
    entry["exhausted"] = exhausted
    entry["last_handoff_ts"] = now
    entry["switched_to"] = new_alias
    entry["ts"] = now
    state[conv_id] = entry
    _save_relay_state(state)


def _mark_group_depleted(alias: str, group: str) -> None:
    if not alias:
        return
    try:
        raw = core.load_cache()
        entries = core._normalized_entries(raw)
        entry = entries.get(alias)
        usage = dict((entry or {}).get("usage") or {"gemini": {}, "3p": {}, "error": None})
        grp = dict(usage.get(group) or {})
        w5 = dict(grp.get("5h") or {})
        w5["remaining"] = 0.0
        grp["5h"] = w5
        usage[group] = grp
        core.update_cache({alias: usage}, fetch_started_at=time.time())
    except Exception:
        pass


def _pick_backup(accounts: list[dict], exclude: set[str], group: str, *, allow_live_if_empty: bool) -> tuple[dict | None, float | None]:
    candidates = [a for a in accounts if a["alias"] not in exclude]
    if not candidates:
        return None, None
    usage_map, _ = core.cache_snapshot(accounts)
    scored = [(core.group_min_remaining(usage_map.get(a["alias"]), group), a) for a in candidates]

    if allow_live_if_empty and all(rem is None for rem, _ in scored):
        try:
            live = {a["alias"]: core.fetch_usage(a, timeout=25) for a in candidates}
            core.update_cache(live, fetch_started_at=time.time())
            usage_map, _ = core.cache_snapshot(accounts)
            scored = [(core.group_min_remaining(usage_map.get(a["alias"]), group), a) for a in candidates]
        except Exception as exc:
            _log(f"ON-DEMAND PROBE FAILED: {type(exc).__name__}: {exc}")

    healthy = [(rem, a) for rem, a in scored if rem is not None and rem > BACKUP_MIN_REMAINING]
    if healthy:
        healthy.sort(key=lambda item: item[0], reverse=True)
        return healthy[0][1], healthy[0][0]
    unknown = [(rem, a) for rem, a in scored if rem is None]
    if unknown:
        return unknown[0][1], None
    return None, None


def _build_launch_command(new_alias: str, conv_id: str, cwd: str, model_name: str, reason_text: str) -> tuple[list[str], bool]:
    resume_prompt = (
        f"Auto-relayed from previous account due to {reason_text} to {new_alias}. "
        f"Continue the unfinished step directly without repeating the handoff."
    )
    local_bin = core.real_home() / ".local" / "bin"
    if os.name == "nt":
        wrapper = local_bin / "agy.cmd"
        agy_cmd = ["cmd.exe", "/c", str(wrapper)] if wrapper.is_file() else [str(core.find_native_agy_exe())]
    else:
        wrapper = local_bin / "agy"
        agy_cmd = [str(wrapper)] if wrapper.is_file() else [str(core.find_native_agy_exe())]

    agy_cmd.extend(["--resume", conv_id])
    if model_name and model_name.lower() not in ("auto", "none", ""):
        agy_cmd.extend(["--model", model_name])
    agy_cmd.extend(["-i", resume_prompt])

    work_dir = cwd if (cwd and os.path.isdir(cwd)) else str(core.real_home())
    if os.name == "nt":
        wt = shutil.which("wt.exe")
        if wt:
            return [wt, "-w", "0", "new-tab", "--title", f"AGY ({new_alias})", "-d", work_dir, "--", *agy_cmd], True
        return agy_cmd, False

    if os.environ.get("TMUX") and shutil.which("tmux"):
        return ["tmux", "new-window", "-n", f"AGY-{new_alias}", "-c", work_dir, *agy_cmd], True
    if sys.platform == "darwin" and shutil.which("osascript"):
        joined = " ".join(shlex.quote(x) for x in agy_cmd)
        script = f'tell application "Terminal" to do script "cd {shlex.quote(work_dir)} && {joined}"'
        return ["osascript", "-e", script], True
    return agy_cmd, False


def _resumed_agy_alive(conv_id: str) -> bool:
    try:
        if os.name == "nt":
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process -Filter \"Name='agy.exe'\" | ForEach-Object { $_.CommandLine }"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
                creationflags=core.NO_WINDOW,
            )
            return any(("--resume" in line or " -r " in line) and conv_id in line for line in (proc.stdout or "").splitlines())
        proc = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True, timeout=5)
        return any("agy" in line and conv_id in line for line in (proc.stdout or "").splitlines())
    except Exception:
        return False


def _verify_launch(child, conv_id: str, via_launcher: bool) -> bool:
    time.sleep(LAUNCH_VERIFY_DELAY)
    if not via_launcher:
        return child.poll() is None
    for _ in range(LAUNCH_VERIFY_RETRIES + 1):
        if _resumed_agy_alive(conv_id):
            return True
        time.sleep(0.75)
    return False


def _switch_and_launch(
    accounts: list[dict],
    old_alias: str,
    target_account: dict,
    conv_id: str,
    cwd: str,
    model_name: str,
    reason_text: str,
    *,
    dry_run: bool = False,
) -> tuple[bool, list[str]]:
    new_alias = target_account["alias"]
    prev_account = None

    if not dry_run:
        time.sleep(random.uniform(HUMAN_BUFFER_MIN, HUMAN_BUFFER_MAX))
        try:
            with core.file_lock(core.lock_file()):
                core.sync_default_to_accounts(accounts)
                prev_account = core.active_account(accounts)
                core.activate_account(target_account, accounts)
        except Exception as exc:
            _log(f"SWITCH FAILED {old_alias}->{new_alias}: {type(exc).__name__}: {exc}")
            return False, []

    launch_cmd, via_launcher = _build_launch_command(new_alias, conv_id, cwd, model_name, reason_text)
    work_dir = cwd if (cwd and os.path.isdir(cwd)) else str(core.real_home())

    if not dry_run:
        env = os.environ.copy()
        env["AGY_QUOTA_GUARD_DISABLE"] = "0"
        env.pop("AGY_PROFILE_SLOT", None)
        try:
            child = subprocess.Popen(
                launch_cmd, cwd=work_dir, env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
            )
            alive = _verify_launch(child, conv_id, via_launcher)
        except Exception as exc:
            _log(f"LAUNCH ERROR: {type(exc).__name__}: {exc}")
            alive = False
        if not alive:
            _log(f"HANDOFF ABORTED conv={conv_id}; rolling back")
            if prev_account:
                try:
                    with core.file_lock(core.lock_file()):
                        core.activate_account(prev_account, accounts)
                except Exception as exc:
                    _log(f"ROLLBACK FAILED: {type(exc).__name__}: {exc}")
            return False, launch_cmd

    _log(f"HANDOFF ({'dry' if dry_run else 'live'}): {old_alias}->{new_alias} conv={conv_id} reason={reason_text}")
    return True, launch_cmd


def _resolve_active_alias(accounts: list[dict]) -> str | None:
    env_alias = os.environ.get("AGY_ACTIVE_ALIAS", "").strip()
    if env_alias:
        return env_alias
    active = core.active_account(accounts)
    return active["alias"] if active else None


def handle_payload(payload: dict, *, dry_run: bool = False) -> dict:
    if os.environ.get("AGY_QUOTA_GUARD_DISABLE") == "1" or os.environ.get("AGY_PROFILE_SLOT"):
        return {}

    event = str(payload.get("hookEventName") or "")
    if event not in ("PreInvocation", "Stop"):
        return {}

    conv_id = str(payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "")
    cwd = str(payload.get("cwd") or "")
    model_name = str(payload.get("modelName") or "")
    group = _model_group(model_name)

    accounts = core.discover_accounts()
    if len(accounts) < 2:
        return {}

    current_alias = _resolve_active_alias(accounts)
    if not current_alias:
        return {}

    if event == "PreInvocation":
        usage_map, meta = core.cache_snapshot(accounts)
        age = (meta.get("ages") or {}).get(current_alias)
        cur_rem = core.group_min_remaining(usage_map.get(current_alias), group)
        if cur_rem is None or age is None or age > FRESH_CACHE_MAX_AGE_SECONDS:
            return {}
        if cur_rem > SOFT_PREEMPT_REMAINING_MAX or not _is_interactive_cli_session(payload):
            return {}

        state = _load_relay_state()
        if not conv_id or _in_cooldown(state, conv_id):
            return {}

        exclude = _conv_exhausted(state, conv_id) | {current_alias}
        backup, backup_rem = _pick_backup(accounts, exclude, group, allow_live_if_empty=False)
        if not backup:
            warn = (
                f"All configured AGY accounts are near/at limit for `{group}` "
                f"(current `{current_alias}` remaining: {cur_rem:g}%). Switch model group or channel."
            )
            return {"injectSteps": [{"systemMessage": {"systemMessage": "", "metadata": {"user_markdown": warn}}}]}

        ok, cmd = _switch_and_launch(
            accounts, current_alias, backup, conv_id, cwd, model_name,
            f"{current_alias} {group} remaining {cur_rem:g}%", dry_run=dry_run,
        )
        if not ok:
            return {}
        _record_handoff(state, conv_id, current_alias, backup["alias"], dry_run=dry_run)
        rem_txt = "unknown" if backup_rem is None else f"~{backup_rem:g}%"
        notice = (
            f"Auto-relayed session: `{current_alias}` ({group} {cur_rem:g}% left) -> "
            f"`{backup['alias']}` ({rem_txt} left). Resumed in a new terminal tab."
        )
        resp = {
            "terminationBehavior": "terminate",
            "injectSteps": [{"systemMessage": {"systemMessage": "", "metadata": {"user_markdown": notice}}}],
        }
        if dry_run:
            resp["_dry_launch_cmd"] = cmd
        return resp

    if event == "Stop":
        term_reason = str(payload.get("terminationReason") or "")
        err_text = str(payload.get("error") or "")
        if term_reason != "ERROR" or not QUOTA_ERROR_RE.search(err_text):
            return {}
        if not _is_interactive_cli_session(payload) or not conv_id:
            return {}

        state = _load_relay_state()
        if _in_cooldown(state, conv_id):
            return {}

        if not dry_run:
            _mark_group_depleted(current_alias, group)

        exclude = _conv_exhausted(state, conv_id) | {current_alias}
        backup, backup_rem = _pick_backup(accounts, exclude, group, allow_live_if_empty=not dry_run)
        if not backup:
            return {}

        ok, cmd = _switch_and_launch(
            accounts, current_alias, backup, conv_id, cwd, model_name,
            f"{current_alias} hit 429/quota limit", dry_run=dry_run,
        )
        if not ok:
            return {}
        _record_handoff(state, conv_id, current_alias, backup["alias"], dry_run=dry_run)
        if dry_run:
            return {"_dry_launch_cmd": cmd, "switched_to": backup["alias"], "backup_remaining": backup_rem}
        return {}

    return {}


def main() -> int:
    dry_run = "--dry-run" in sys.argv
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else "{}"
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}
    try:
        return _emit(handle_payload(payload, dry_run=dry_run))
    except Exception as exc:
        _log(f"UNHANDLED ERR: {type(exc).__name__}: {exc}")
        return _emit({})


if __name__ == "__main__":
    raise SystemExit(main())
