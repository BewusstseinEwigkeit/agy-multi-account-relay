# agy-multi-account-relay

Zero-dependency multi-account manager, transparent single-entry launcher, Codex-team-style concurrent profile runner (`agy1`/`agy2`/`agy3`), and low-risk `429` auto-relay hook for **Google Antigravity CLI (`agy`)** — packaged as a reusable **Agent Skill**.

> Works on **Windows**, **macOS**, and **Linux** using Python 3.10+ standard library only. Never modifies the official `agy` binary and never extracts tokens into third-party proxy pools.

## Why This Exists

Unlike Codex (which natively supports `CODEX_HOME`), Antigravity CLI (`agy`) stores login state in a single OS keyring slot (`gemini:antigravity`) by default. Managing multiple paid accounts typically causes:

- Frequent "authentication expired" errors when scripts or native launches hit stale OS keyring credentials.
- Manual logout/login or manual restart after switching accounts.
- High ban/anti-abuse risk when using aggressive periodic quota polling or third-party token-pooling proxies.

This skill solves all three while preserving 100% native `agy` UX:

| Feature | How It Works |
| :--- | :--- |
| **No stale keyring loops** | Uses `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` with isolated per-account token files and automatic token-refresh write-back on exit. |
| **Zero-overhead daily UX (`agy`)** | Just run `agy` / `agy -c` / `agy -r <id>`. Sticky on the current healthy account; auto-rotates only when depleted. Non-interactive (`-p`, `usage`, `login`, `mcp`, `plugin`, `acp`) calls pass through with zero stdout noise. |
| **Low-risk `429` auto-relay** | Zero background polling during chats. Fires on genuine `429` / quota errors (`Stop` hook) or fresh (`<30m`) cache `<= 2%` (`PreInvocation` hook), waits a randomized `4–8s` buffer, switches file token, opens a new terminal tab with `agy --resume <id>`, and rolls back on launch failure. |
| **Concurrent multi-window (`agy1`..`agyN`)** | Codex-team-style isolated `HOME`/`USERPROFILE` + `--no-server` per slot with automatic sharing of `GEMINI.md`, `AGENTS.md`, `skills`, `plugins`, `mcp_config.json`, `hooks.json`, `settings.json`, `.gitconfig`, and `.ssh`. |

## Comparison with Community Approaches

| Approach | Pros | Limitations |
| :--- | :--- | :--- |
| Manual switchers (e.g. `agy-auth`) | Snapshot & switch CLI/Desktop accounts | Requires manual restart; no mid-session `429` resume |
| Patched binaries / custom forks (e.g. `agy-lab`) | Custom UI / third-party model injection | Fragile across official `agy` updates; modifies client behavior |
| Local API proxy / token pool | Transparent forwarding | Highest anti-abuse risk; loses native `agy` plugins/hooks/skills |
| **`agy-multi-account-relay` (this repo)** | Pure official `agy`, native plugins/MCP/hooks intact, low-risk randomized cache, single-entry `agy` + `429` auto-resume + concurrent `agy1..N` | Requires Python 3.10+ and official `agy` CLI installed |

## Quick Start

### 1. Install as an Agent Skill

Copy `agy-multi-account-relay/` into your agent's skills folder:

- Antigravity: `~/.gemini/skills/agy-multi-account-relay`
- Shared Agents / Codex: `~/.agents/skills/agy-multi-account-relay`
- Claude Code: `~/.claude/skills/agy-multi-account-relay`

### 2. Install CLI Wrappers & Low-Risk Relay Hook

```bash
python agy-multi-account-relay/scripts/install.py --profiles 3
```

Make sure `~/.local/bin` is on your `PATH` (placed ahead of the native `agy` binary directory if you want `agy` itself to use the transparent wrapper).

### 3. Sign In Your Accounts (Official Google OAuth)

```bash
agy-pool login acc1
agy-pool login acc2
agy-pool login acc3
```

### 4. Daily Usage

```bash
# Single-entry daily workflow (auto-uses healthy account + 429 auto-relay)
agy
agy -c
agy -r <conversation-id>

# Check cached quotas across accounts (--live forces immediate query)
agy-pool status
agy-pool status --live

# Run 3 accounts concurrently in separate terminals (isolated histories, shared skills/MCP)
agy1
agy2
agy3

# Diagnostics
agy-pool doctor
```

## Configuration

| Environment Variable | Default | Description |
| :--- | :--- | :--- |
| `AGY_BIN` | Auto-detected | Explicit path to official `agy` executable |
| `AGY_POOL_ACCOUNTS_DIR` | `~/.local/state/agy-pool/accounts` | Directory storing per-account isolated homes |
| `AGY_PROXY` | *(unset)* | Optional HTTP/HTTPS/SOCKS proxy URL |
| `AGY_DEFAULT_SKIP_PERMISSIONS` | `1` | Set to `0` to disable default `--dangerously-skip-permissions` |
| `AGY_QUOTA_GUARD_DISABLE` | `0` | Set to `1` to disable auto-relay hook for a session |

## Uninstall

```bash
python agy-multi-account-relay/scripts/install.py --uninstall
```

## Testing

All tests run in a fully isolated temporary home directory with zero changes to your real `agy` setup:

```bash
python -m unittest discover -s tests -v
```

## Disclaimer & Risk Notes

- Unofficial community tooling; not affiliated with Google.
- Intended only for managing your own independently licensed Google Antigravity accounts via the official `agy` CLI.
- Automated multi-account rotation still carries non-zero anti-abuse risk if paired with datacenter proxy IPs or continuous 24/7 parallel saturation. Use responsibly and review Google Antigravity's Terms of Service.
