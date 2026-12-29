#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-dependency multi-account file-token core for Google Antigravity CLI (`agy`).

Stores each account's official OAuth token inside its own isolated directory under:
  ~/.local/state/agy-pool/accounts/<alias>/.gemini/antigravity-cli/antigravity-oauth-token
(Also auto-detects existing ~/.local/state/agy-tui/accounts/ if already populated.)

Uses AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 so accounts never collide in the single OS keyring slot.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TOKEN_REL = Path(".gemini") / "antigravity-cli" / "antigravity-oauth-token"

FRESH_TTL_MIN = 3600.0
FRESH_TTL_MAX = 7200.0
ERROR_TTL_MIN = 900.0
ERROR_TTL_MAX = 1800.0
NEEDS_LOGIN_TTL_MIN = 3 * 3600.0
NEEDS_LOGIN_TTL_MAX = 6 * 3600.0
DIRTY_COOLDOWN_MIN = 1800.0
DIRTY_COOLDOWN_MAX = 3600.0
CACHE_VERSION = 3

AGY_SUBCOMMANDS = {
    "acp", "agent", "agents", "agentview", "changelog", "conversations",
    "help", "install", "login", "logout", "mcp", "mic-serve", "models",
    "plugin", "plugins", "remote-control", "server", "update", "usage",
}
NON_INTERACTIVE_FLAGS = {
    "-p", "--print", "--prompt", "--output-format", "--input-format",
    "--help", "-h", "--version", "--hub", "--hub-port",
}


class UserError(Exception):
    pass


def real_home() -> Path:
    override = os.environ.get("AGY_POOL_HOME") or os.environ.get("AGY_REAL_USERPROFILE")
    if override:
        return Path(override).expanduser()
    return Path.home()


def default_cli_dir() -> Path:
    return real_home() / ".gemini" / "antigravity-cli"


def default_token_path() -> Path:
    return default_cli_dir() / "antigravity-oauth-token"


def state_dir() -> Path:
    override = os.environ.get("AGY_POOL_STATE_DIR")
    if override:
        return Path(override).expanduser()
    return real_home() / ".config" / "agy-pool"


def cache_file() -> Path:
    return state_dir() / "usage-cache.json"


def lock_file(name: str = "switch.lock") -> Path:
    return state_dir() / name


def accounts_root() -> Path:
    override = os.environ.get("AGY_POOL_ACCOUNTS_DIR")
    if override:
        return Path(override).expanduser()
    primary = real_home() / ".local" / "state" / "agy-pool" / "accounts"
    legacy = real_home() / ".local" / "state" / "agy-tui" / "accounts"
    if primary.is_dir() and any((d / TOKEN_REL).is_file() for d in primary.iterdir() if d.is_dir()):
        return primary
    if legacy.is_dir() and any((d / TOKEN_REL).is_file() for d in legacy.iterdir() if d.is_dir()):
        return legacy
    return primary


def find_native_agy_exe() -> Path:
    env_bin = os.environ.get("AGY_BIN")
    if env_bin:
        return Path(env_bin).expanduser()
    candidates: list[Path] = []
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "agy" / "bin" / "agy.exe")
        candidates.append(real_home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe")
    else:
        candidates.extend([
            Path("/usr/local/bin/agy"),
            Path("/opt/homebrew/bin/agy"),
            real_home() / ".agy" / "bin" / "agy",
        ])
    for cand in candidates:
        if cand.is_file():
            return cand
    found = shutil.which("agy")
    if found:
        p = Path(found).resolve()
        # Avoid recursing into our own ~/.local/bin wrapper.
        if p.parent != (real_home() / ".local" / "bin").resolve():
            return p
    return Path("agy.exe" if os.name == "nt" else "agy")


def parse_iso_ts(value) -> float | None:
    if not value:
        return None
    try:
        s = str(value).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        s = re.sub(r"\.(\d{6})\d+", r".\1", s)
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


def fmt_local_ts(ts: float | None) -> str:
    if ts is None:
        return "unknown"
    return dt.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


def mask_email(email: str) -> str:
    if "@" not in email:
        return email or "(unknown)"
    local, domain = email.split("@", 1)
    head = local[:2] if len(local) >= 2 else local[:1]
    return f"{head}***@{domain}"


def is_fresher(a: dict | None, b: dict | None) -> bool:
    if a is None:
        return False
    if b is None:
        return True
    ea, eb = a.get("expiry"), b.get("expiry")
    if ea is not None and eb is not None:
        if ea > eb + 5:
            return True
        if eb > ea + 5:
            return False
    elif ea is not None:
        return True
    elif eb is not None:
        return False
    return float(a.get("mtime") or 0.0) > float(b.get("mtime") or 0.0) + 5


def _decode_wrapped_text(text: str) -> str:
    t = text.strip()
    if t.startswith("go-keyring-base64:"):
        try:
            return base64.b64decode(t[len("go-keyring-base64:"):]).decode("utf-8", errors="replace")
        except Exception:
            return text
    if t.startswith("go-keyring-encoded:"):
        try:
            return bytes.fromhex(t[len("go-keyring-encoded:"):]).decode("utf-8", errors="replace")
        except Exception:
            return text
    return t


def read_token_file(path: Path) -> dict | None:
    try:
        raw = path.read_bytes()
        mtime = path.stat().st_mtime
    except OSError:
        return None
    text = raw.decode("utf-8", errors="replace")
    unwrapped = _decode_wrapped_text(text)
    email = ""
    expiry = None
    has_refresh = False
    try:
        obj = json.loads(unwrapped)
    except Exception:
        obj = None
    if isinstance(obj, dict):
        email = str(obj.get("id_token_email") or "").strip().casefold()
        if not email:
            idt = obj.get("id_token")
            if isinstance(idt, str) and "." in idt:
                parts = idt.split(".")
                if len(parts) >= 2:
                    try:
                        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
                        email = str(payload.get("email") or "").strip().casefold()
                    except Exception:
                        pass
        tok = obj.get("token") or {}
        if isinstance(tok, dict):
            expiry = parse_iso_ts(tok.get("expiry"))
            has_refresh = bool(tok.get("refresh_token"))
    return {
        "path": path,
        "raw": raw,
        "email": email,
        "expiry": expiry,
        "has_refresh": has_refresh,
        "mtime": mtime,
    }


def write_token_atomic(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp")
    tmp.write_bytes(raw)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


@contextmanager
def file_lock(path: Path, timeout: float = 15.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
        except OSError:
            pass
        deadline = time.time() + timeout
        if os.name == "nt":
            import msvcrt
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.time() >= deadline:
                        raise TimeoutError(f"Lock timeout: {path}")
                    time.sleep(0.1)
        else:
            import fcntl
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.time() >= deadline:
                        raise TimeoutError(f"Lock timeout: {path}")
                    time.sleep(0.1)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def validate_alias(alias: str) -> str:
    clean = alias.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", clean):
        raise UserError("Alias must be 1-32 lowercase letters, digits, '-' or '_'.")
    return clean


def discover_accounts() -> list[dict]:
    root = accounts_root()
    if not root.is_dir():
        return []
    found: list[dict] = []
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        token_path = d / TOKEN_REL
        tok = read_token_file(token_path)
        if not tok or not tok.get("email"):
            continue
        meta_alias = ""
        meta_file = d / ".agy-pool-alias"
        if meta_file.is_file():
            try:
                meta_alias = meta_file.read_text(encoding="utf-8").strip()
            except OSError:
                meta_alias = ""
        if meta_alias:
            alias = meta_alias
        elif not re.fullmatch(r"[0-9a-f]{12,}", d.name.lower()):
            alias = d.name
        else:
            local = tok["email"].split("@", 1)[0]
            alias = re.sub(r"[^a-z0-9]+", "", local.lower())[:12] or d.name[:8]
        found.append({
            "id": d.name,
            "home": d,
            "email": tok["email"],
            "alias": alias,
            "token_path": token_path,
            "token": tok,
        })
    by_email: dict[str, dict] = {}
    for acct in found:
        prev = by_email.get(acct["email"])
        if prev is None or is_fresher(acct["token"], prev["token"]):
            by_email[acct["email"]] = acct
    accounts = sorted(by_email.values(), key=lambda a: (a["alias"].casefold(), a["email"]))
    seen: dict[str, int] = {}
    for a in accounts:
        n = seen.get(a["alias"], 0) + 1
        seen[a["alias"]] = n
        if n > 1:
            a["alias"] = f"{a['alias']}{n}"
    for i, a in enumerate(accounts, 1):
        a["number"] = i
    return accounts


def find_account(query: str, accounts: list[dict]) -> dict:
    key = str(query).strip().casefold()
    if key.isdigit():
        num = int(key)
        for a in accounts:
            if a["number"] == num:
                return a
    for a in accounts:
        if key in (a["alias"].casefold(), a["email"], a["id"].casefold()):
            return a
    matches = [
        a for a in accounts
        if a["alias"].casefold().startswith(key) or a["id"].casefold().startswith(key)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise UserError("Ambiguous account query: " + ", ".join(a["alias"] for a in matches))
    available = ", ".join(f"{a['number']}={a['alias']}" for a in accounts) or "(none)"
    raise UserError(f"Unknown account {query!r}; available: {available}")


def active_account(accounts: list[dict]) -> dict | None:
    tok = read_token_file(default_token_path())
    if not tok or not tok.get("email"):
        return None
    for a in accounts:
        if a["email"] == tok["email"]:
            return a
    return None


def sync_default_to_accounts(accounts: list[dict]) -> dict | None:
    default_tok = read_token_file(default_token_path())
    if not default_tok or not default_tok.get("email"):
        return None
    for a in accounts:
        if a["email"] != default_tok["email"]:
            continue
        acct_tok = read_token_file(a["token_path"])
        if acct_tok is None or is_fresher(default_tok, acct_tok):
            write_token_atomic(a["token_path"], default_tok["raw"])
            a["token"] = read_token_file(a["token_path"]) or a["token"]
        return a
    return None


def activate_account(account: dict, accounts: list[dict]) -> None:
    acct_tok = read_token_file(account["token_path"])
    if not acct_tok or not acct_tok.get("email"):
        raise UserError(
            f"Missing or unreadable token for {account['alias']}. "
            f"Run: agy-pool login {account['alias']}"
        )
    def_path = default_token_path()
    default_tok = read_token_file(def_path)
    if default_tok and default_tok.get("email") == account["email"]:
        if is_fresher(acct_tok, default_tok):
            write_token_atomic(def_path, acct_tok["raw"])
        elif is_fresher(default_tok, acct_tok):
            write_token_atomic(account["token_path"], default_tok["raw"])
            account["token"] = read_token_file(account["token_path"]) or account["token"]
    else:
        write_token_atomic(def_path, acct_tok["raw"])


def agy_env(home: Path, *, disable_guard: bool = True) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    if os.name == "nt":
        env["USERPROFILE"] = str(home)
    env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    env["SSH_CONNECTION"] = "127.0.0.1 0 127.0.0.1 0"
    proxy = os.environ.get("AGY_PROXY", "").strip()
    if proxy:
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env[k] = proxy
        env.setdefault("NO_PROXY", "127.0.0.1,localhost,::1")
        env.setdefault("no_proxy", "127.0.0.1,localhost,::1")
    env["AGY_QUOTA_GUARD_DISABLE"] = "1" if disable_guard else "0"
    env.setdefault("AGY_CLI_DISABLE_AUTO_UPDATE", "true")
    return env


def parse_usage_output(stdout: str) -> dict:
    result: dict = {"gemini": {}, "3p": {}, "error": None}
    try:
        obj = json.loads(stdout)
    except Exception:
        result["error"] = (stdout or "").strip()[:200] or "Invalid JSON from agy usage"
        return result
    groups = ((obj.get("command") or {}).get("data") or {}).get("groups")
    if isinstance(groups, list) and groups:
        for g in groups:
            if not isinstance(g, dict):
                continue
            gname = str(g.get("name") or "").casefold()
            key = "gemini" if "gemini" in gname else ("3p" if ("claude" in gname or "gpt" in gname) else None)
            if not key:
                continue
            for b in g.get("buckets") or []:
                if not isinstance(b, dict) or b.get("remaining_fraction") is None:
                    continue
                win = str(b.get("window") or "").casefold()
                wkey = "weekly" if "week" in win else ("5h" if ("5" in win or "hour" in win) else (win or "other"))
                try:
                    pct = round(float(b["remaining_fraction"]) * 100.0, 1)
                except (TypeError, ValueError):
                    continue
                result[key][wkey] = {"remaining": pct, "reset": b.get("reset_time")}
    if not result["gemini"] and not result["3p"]:
        msg = obj.get("error") or obj.get("response") or ""
        if isinstance(msg, dict):
            msg = json.dumps(msg, ensure_ascii=False)
        result["error"] = str(msg).strip()[:200] or "No quota buckets found"
    return result


def fetch_usage(account: dict, timeout: int = 45) -> dict:
    env = agy_env(account["home"], disable_guard=True)
    try:
        proc = subprocess.run(
            [str(find_native_agy_exe()), "usage", "--json"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=NO_WINDOW,
        )
    except Exception as exc:
        return {"gemini": {}, "3p": {}, "error": f"{type(exc).__name__}: {exc}"}
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = lines[-1] if lines else f"exit {proc.returncode}"
        return {"gemini": {}, "3p": {}, "error": msg[:200]}
    res = parse_usage_output(proc.stdout)
    if res.get("error") and any(k in res["error"].casefold() for k in ("login", "sign in", "invalid_grant", "expired")):
        res["needs_login"] = True
    return res


def fetch_all_usage(accounts: list[dict]) -> dict[str, dict]:
    if not accounts:
        return {}
    with ThreadPoolExecutor(max_workers=min(4, len(accounts))) as pool:
        results = list(pool.map(fetch_usage, accounts))
    return {a["alias"]: r for a, r in zip(accounts, results)}


def group_min_remaining(usage: dict | None, group: str) -> float | None:
    g = (usage or {}).get(group) or {}
    vals = [
        float(v["remaining"])
        for v in g.values()
        if isinstance(v, dict) and isinstance(v.get("remaining"), (int, float))
    ]
    return min(vals) if vals else None


def load_cache() -> dict:
    try:
        data = json.loads(cache_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _normalized_entries(raw: dict) -> dict[str, dict]:
    accounts = raw.get("accounts") if isinstance(raw, dict) else None
    if not isinstance(accounts, dict):
        return {}
    legacy_at = raw.get("checked_at")
    entries: dict[str, dict] = {}
    for alias, item in accounts.items():
        if not isinstance(item, dict):
            continue
        if "usage" in item and isinstance(item.get("usage"), dict):
            entries[alias] = {
                "usage": item["usage"],
                "checked_at": item.get("checked_at") or legacy_at,
                "ttl_seconds": item.get("ttl_seconds"),
                "dirty": bool(item.get("dirty")),
                "dirty_at": item.get("dirty_at"),
                "dirty_not_before": item.get("dirty_not_before"),
            }
        else:
            entries[alias] = {
                "usage": item,
                "checked_at": legacy_at,
                "ttl_seconds": None,
                "dirty": False,
                "dirty_at": None,
                "dirty_not_before": None,
            }
    return entries


def _write_cache_payload(payload: dict) -> None:
    cf = cache_file()
    cf.parent.mkdir(parents=True, exist_ok=True)
    tmp = cf.with_name(f"{cf.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, cf)


def _new_ttl(usage: dict | None) -> float:
    if isinstance(usage, dict) and usage.get("needs_login"):
        lo, hi = NEEDS_LOGIN_TTL_MIN, NEEDS_LOGIN_TTL_MAX
    elif isinstance(usage, dict) and usage.get("error"):
        lo, hi = ERROR_TTL_MIN, ERROR_TTL_MAX
    else:
        lo, hi = FRESH_TTL_MIN, FRESH_TTL_MAX
    return round(random.uniform(lo, hi), 1)


def update_cache(usage_map: dict[str, dict], fetch_started_at: float | None = None) -> None:
    if not usage_map:
        return
    now_iso = dt.datetime.now().isoformat(timespec="seconds")
    with file_lock(lock_file("cache.lock")):
        raw = load_cache()
        entries = _normalized_entries(raw)
        for alias, usage in usage_map.items():
            prev = entries.get(alias) or {}
            dirty_at = prev.get("dirty_at")
            keep_dirty = (
                bool(prev.get("dirty"))
                and fetch_started_at is not None
                and isinstance(dirty_at, (int, float))
                and float(dirty_at) > fetch_started_at
            )
            entries[alias] = {
                "usage": usage,
                "checked_at": now_iso,
                "ttl_seconds": _new_ttl(usage),
                "dirty": keep_dirty,
                "dirty_at": dirty_at if keep_dirty else None,
                "dirty_not_before": prev.get("dirty_not_before") if keep_dirty else None,
            }
        _write_cache_payload({
            "version": CACHE_VERSION,
            "checked_at": now_iso,
            "accounts": entries,
        })


def mark_cache_dirty(alias: str) -> None:
    with file_lock(lock_file("cache.lock")):
        raw = load_cache()
        entries = _normalized_entries(raw)
        entry = entries.get(alias)
        if not entry:
            return
        now_ts = time.time()
        entry["dirty"] = True
        entry["dirty_at"] = now_ts
        entry["dirty_not_before"] = now_ts + random.uniform(DIRTY_COOLDOWN_MIN, DIRTY_COOLDOWN_MAX)
        _write_cache_payload({
            "version": CACHE_VERSION,
            "checked_at": raw.get("checked_at") or dt.datetime.now().isoformat(timespec="seconds"),
            "accounts": entries,
        })


def _entry_age(entry: dict, now_ts: float) -> float | None:
    at = entry.get("checked_at")
    if not at:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(at))
        if parsed.tzinfo is not None:
            now_dt = dt.datetime.fromtimestamp(now_ts, dt.timezone.utc)
            return max(0.0, (now_dt - parsed.astimezone(dt.timezone.utc)).total_seconds())
        return max(0.0, (dt.datetime.fromtimestamp(now_ts) - parsed).total_seconds())
    except Exception:
        return None


def _apply_reset_floor(usage: dict, now_ts: float) -> tuple[dict, bool]:
    changed = False
    out: dict = {}
    for key, val in usage.items():
        if key in ("gemini", "3p") and isinstance(val, dict):
            group: dict = {}
            for wkey, winfo in val.items():
                if not isinstance(winfo, dict):
                    group[wkey] = winfo
                    continue
                winfo = dict(winfo)
                reset_ts = parse_iso_ts(winfo.get("reset"))
                if reset_ts is not None and reset_ts <= now_ts and winfo.get("remaining") != 100.0:
                    winfo["remaining"] = 100.0
                    changed = True
                group[wkey] = winfo
            out[key] = group
        else:
            out[key] = val
    return out, changed


def cache_snapshot(accounts: list[dict]) -> tuple[dict[str, dict], dict]:
    raw = load_cache()
    entries = _normalized_entries(raw)
    now_ts = time.time()
    usage_map: dict[str, dict] = {}
    meta: dict = {"has_any": False, "stale": [], "missing": [], "ages": {}, "fresh": True}
    for a in accounts:
        alias = a["alias"]
        entry = entries.get(alias)
        if not entry or not isinstance(entry.get("usage"), dict):
            meta["missing"].append(alias)
            meta["fresh"] = False
            continue
        meta["has_any"] = True
        effective, reset_passed = _apply_reset_floor(entry["usage"], now_ts)
        age = _entry_age(entry, now_ts)
        meta["ages"][alias] = age
        usage_map[alias] = effective
        ttl = float(entry.get("ttl_seconds") or FRESH_TTL_MIN)
        dirty_cooling = bool(entry.get("dirty")) and isinstance(entry.get("dirty_not_before"), (int, float)) and now_ts < float(entry["dirty_not_before"])
        is_fresh = (not entry.get("dirty") or dirty_cooling) and not reset_passed and age is not None and age <= ttl
        if not is_fresh:
            meta["stale"].append(alias)
            meta["fresh"] = False
    if not meta["has_any"]:
        meta["fresh"] = False
    return usage_map, meta


def _fmt_group(usage: dict | None, group: str) -> str:
    g = (usage or {}).get(group) or {}
    parts = []
    if isinstance(g.get("5h"), dict) and "remaining" in g["5h"]:
        parts.append(f"5h {g['5h']['remaining']:g}%")
    if isinstance(g.get("weekly"), dict) and "remaining" in g["weekly"]:
        parts.append(f"wk {g['weekly']['remaining']:g}%")
    return " / ".join(parts) if parts else "-"


def cmd_status(argv: list[str]) -> int:
    live = any(x in ("--live", "--refresh", "-l") for x in argv)
    json_mode = "--json" in argv
    accounts = discover_accounts()
    if not accounts:
        print(f"No accounts registered under {accounts_root()}. Run: agy-pool login acc1")
        return 1
    if live:
        started = time.time()
        res = fetch_all_usage(accounts)
        update_cache(res, fetch_started_at=started)
    usage_map, meta = cache_snapshot(accounts)
    active = active_account(accounts)
    if json_mode:
        print(json.dumps({
            "active": active["alias"] if active else None,
            "accounts": {
                a["alias"]: {
                    "number": a["number"],
                    "account": mask_email(a["email"]),
                    "usage": usage_map.get(a["alias"]),
                    "age_seconds": meta["ages"].get(a["alias"]),
                }
                for a in accounts
            },
        }, ensure_ascii=False, indent=2))
        return 0
    print(f"AGY Pool ({accounts_root()})")
    print("   #  Alias        Account               Gemini (5h / wk)     3P (5h / wk)         Token")
    for a in accounts:
        mark = "*" if active and active["alias"] == a["alias"] else " "
        u = usage_map.get(a["alias"])
        tok = read_token_file(a["token_path"]) or a["token"]
        exp = fmt_local_ts(tok.get("expiry"))
        err = (u or {}).get("error") or ""
        status_txt = f"ERR: {err[:28]}" if err else f"exp {exp}"
        print(
            f" {mark} {a['number']}  {a['alias']:<12} {mask_email(a['email']):<21} "
            f"{_fmt_group(u, 'gemini'):<20} {_fmt_group(u, '3p'):<20} {status_txt}"
        )
    return 0


def cmd_login(argv: list[str]) -> int:
    if not argv:
        raise UserError("Usage: agy-pool login <alias> [--no-browser]")
    alias = validate_alias(argv[0])
    extra = argv[1:]
    accounts = discover_accounts()
    existing = next((a for a in accounts if a["alias"] == alias), None)
    acct_home = existing["home"] if existing else (accounts_root() / alias)
    acct_home.mkdir(parents=True, exist_ok=True)
    (acct_home / ".agy-pool-alias").write_text(alias, encoding="utf-8")
    env = agy_env(acct_home, disable_guard=True)
    proc = subprocess.Popen([str(find_native_agy_exe()), "login", *extra], env=env)
    rc = proc.wait()
    if rc != 0:
        return rc
    tok = read_token_file(acct_home / TOKEN_REL)
    if tok and tok.get("email"):
        print(f"Saved file token for {alias} ({mask_email(tok['email'])}) -> {acct_home / TOKEN_REL}")
        with file_lock(lock_file()):
            updated = discover_accounts()
            target = next((a for a in updated if a["alias"] == alias), None)
            if target and (active_account(updated) is None or active_account(updated)["alias"] == alias):
                activate_account(target, updated)
    return 0


def cmd_switch(argv: list[str]) -> int:
    if not argv:
        raise UserError("Usage: agy-pool switch <number|alias>")
    accounts = discover_accounts()
    target = find_account(argv[0], accounts)
    with file_lock(lock_file()):
        sync_default_to_accounts(accounts)
        activate_account(target, accounts)
    print(f"Active account -> {target['number']} {target['alias']} ({mask_email(target['email'])})")
    return 0


def cmd_doctor() -> int:
    print("== agy-pool doctor ==")
    exe = find_native_agy_exe()
    print(f"Native agy binary : {exe} ({'OK' if exe.is_file() else 'NOT FOUND'})")
    print(f"Default token file: {default_token_path()} ({'OK' if default_token_path().is_file() else 'MISSING'})")
    print(f"Accounts root     : {accounts_root()} ({'OK' if accounts_root().is_dir() else 'MISSING'})")
    print(f"AGY_PROXY         : {os.environ.get('AGY_PROXY') or '(not set)'}")
    accounts = discover_accounts()
    print(f"Registered logins : {len(accounts)}")
    for a in accounts:
        tok = read_token_file(a["token_path"]) or a["token"]
        print(f"  {a['number']} {a['alias']:<12} {mask_email(a['email']):<22} refresh={'yes' if tok.get('has_refresh') else 'no'} exp={fmt_local_ts(tok.get('expiry'))}")
    return 0


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print("Usage: agy-pool <status [--live|--json] | login <alias> | switch <target> | doctor>")
        return 0
    cmd = argv[0].casefold()
    if cmd in ("status", "list", "ls"):
        return cmd_status(argv[1:])
    if cmd in ("login", "add", "relogin"):
        return cmd_login(argv[1:])
    if cmd in ("switch", "use"):
        return cmd_switch(argv[1:])
    if cmd in ("doctor", "check"):
        return cmd_doctor()
    raise UserError(f"Unknown command: {argv[0]}")


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except UserError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(2)
