---
name: agy-multi-account-relay
description: >-
  Manage multiple official Google Antigravity CLI (`agy`) logins with zero-dependency
  file-based OAuth storage, transparent single-entry `agy` launching, Codex-team-style
  concurrent isolated profiles (`agy1`/`agy2`/`agy3`), and low-risk 429 auto-relay hooks.
  Use when setting up, switching, isolating, troubleshooting stale keyring logins, or
  configuring quota-exhaustion session handoff for Antigravity CLI (`agy`).
---

# Antigravity Multi-Account Relay (`agy-multi-account-relay`)

Keep multiple paid Google Antigravity CLI (`agy`) logins healthy on one machine without modifying the official binary, extracting tokens into third-party proxies, or fighting OS keyring single-slot overwrites.

## Architecture Overview

1. **File-based OAuth isolation (`AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`)**:
   - Each account authenticates natively through official `agy login` inside its own account home under `~/.local/state/agy-pool/accounts/<alias>/` (also auto-detects existing `~/.local/state/agy-tui/accounts/`).
   - Bypasses the single OS Credential Manager / Keyring slot (`gemini:antigravity`) that commonly causes stale-auth loops.
2. **Single-entry zero-overhead mode (`agy`)**:
   - Daily workflow stays identical: just run `agy`, `agy -c`, or `agy -r <id>`.
   - Reuses the current healthy account (sticky, human-like). Only switches automatically on launch if the token is missing or local low-frequency cache shows `<= 5%` remaining.
   - Syncs refreshed access tokens back to the account store on exit.
   - Non-interactive and subcommand invocations (`-p`, `--version`, `usage`, `login`, `mcp`, `plugin`, `acp`, `server`) pass straight through with zero stdout noise.
3. **Low-risk auto-relay hook (`agy_quota_guard.py`)**:
   - **Zero periodic background polling** (reads local randomized-TTL cache only).
   - **Primary trigger (`Stop`)**: fires only on genuine quota/429 errors (`429`, `RESOURCE_EXHAUSTED`, `quota`, `rate limit`). Ignores ordinary network disconnects. Waits a short randomized buffer (`4–8s`), atomically switches the default file token to the fullest non-exhausted backup, opens a new terminal tab with `agy --resume <conversationId> -i ...`, and rolls back automatically if the resumed process fails to start.
   - **Secondary trigger (`PreInvocation`)**: cache-only; preempts only if fresh (`< 30 min`) cache proves remaining quota `<= 2%`.
   - **Loop guards**: 5-minute per-conversation cooldown + 4-hour exhausted-account memory. Stops cleanly and notifies the user if every account is exhausted.
4. **Concurrent isolated profiles (`agy1`, `agy2`, `agy3`, ...)**:
   - Works like Codex `CODEX_HOME` profiles: runs each account in its own `HOME`/`USERPROFILE` with `--no-server` and separate conversation SQLite DBs so multiple windows can run in parallel without lock contention.
   - Shares rules (`GEMINI.md`, `AGENTS.md`), `skills`, `plugins`, `mcp_config.json`, `hooks.json`, `settings.json`, `.gitconfig`, and `.ssh` via junctions/symlinks.

## Quick Setup Procedure

Run the zero-dependency installer from this skill's `scripts/` directory:

```bash
python scripts/install.py --profiles 3
```

What `install.py` configures:
- Installs `agy-pool`, `agy`, and `agy1`..`agyN` wrappers into `~/.local/bin` (ensure `~/.local/bin` precedes the native `agy` directory in `PATH` if you want transparent single-entry `agy`).
- Registers `agy-quota-guard` (`SessionStart`, `PreInvocation`, `Stop`) in `~/.gemini/config/hooks.json` without overwriting unrelated hooks.
- Supports `--no-agy-wrapper` (skip overriding `agy`), `--no-hooks` (skip `hooks.json`), `--dry-run`, and `--uninstall`.

## Account Onboarding & Daily Commands

```bash
# 1. Register accounts via official `agy login`
agy-pool login acc1
agy-pool login acc2
agy-pool login acc3

# 2. Check status & cached quota (add --live to refresh immediately)
agy-pool status
agy-pool status --live

# 3. Daily single-entry usage (sticky + auto-relay on 429)
agy
agy -c
agy -r <conversation-id>

# 4. Concurrent multi-window usage (isolated histories, shared rules/skills/MCP)
agy1
agy2
agy3

# 5. Diagnose paths, tokens, hooks, and optional proxy
agy-pool doctor
```

## Optional Environment Variables

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `AGY_BIN` | Auto-detected | Path to official `agy` binary |
| `AGY_POOL_ACCOUNTS_DIR` | `~/.local/state/agy-pool/accounts` (falls back to `~/.local/state/agy-tui/accounts` if populated) | Root directory for per-account homes |
| `AGY_PROXY` | Unset | Optional HTTP/HTTPS/SOCKS proxy URL passed to `agy` |
| `AGY_DEFAULT_SKIP_PERMISSIONS` | `1` | Set `0` to disable default `--dangerously-skip-permissions` on interactive launches |
| `AGY_QUOTA_GUARD_DISABLE` | `0` (`1` inside `agy1..N`) | Set `1` to disable auto-relay for a session |

## Safety & Policy Guardrails

- **Official client only**: Always authenticate through official `agy login`. Never extract OAuth tokens into third-party API proxy pools or share credentials across multiple users.
- **No aggressive polling**: Keep cache TTLs randomized (1–2h) and avoid cron/loop polling against quota endpoints.
- **Clean network**: Avoid low-reputation shared datacenter exit IPs when operating multiple accounts.
- **Opt-out anytime**: Pass `--no-dangerously-skip-permissions` to keep interactive tool confirmation prompts, or run `python scripts/install.py --uninstall` to cleanly remove all wrappers and hook entries.
