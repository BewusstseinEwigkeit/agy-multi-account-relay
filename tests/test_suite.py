#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Isolated end-to-end tests for agy-multi-account-relay (zero writes to real user home)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "agy-multi-account-relay" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import agy_entry  # noqa: E402
import agy_pool_core as core  # noqa: E402
import agy_profile  # noqa: E402
import agy_quota_guard as guard  # noqa: E402


def _make_token(email: str, expiry: str) -> bytes:
    payload = {
        "id_token_email": email,
        "token": {
            "access_token": "dummy-access-token",
            "refresh_token": "dummy-refresh-token",
            "expiry": expiry,
        },
    }
    return json.dumps(payload).encode("utf-8")


class IsolatedRelayTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self._orig_env = dict(os.environ)
        os.environ["AGY_POOL_HOME"] = str(self.home)
        os.environ.pop("AGY_POOL_ACCOUNTS_DIR", None)
        os.environ.pop("AGY_POOL_STATE_DIR", None)
        os.environ.pop("AGY_PROFILE_SLOT", None)
        os.environ.pop("AGY_ACTIVE_ALIAS", None)
        os.environ["AGY_QUOTA_GUARD_DISABLE"] = "0"
        os.environ["AGY_QUOTA_GUARD_FORCE_INTERACTIVE"] = "1"

        # Seed 3 synthetic accounts in isolated home.
        self.accts = {
            "alpha": "alpha@example.com",
            "beta": "beta@example.com",
            "gamma": "gamma@example.com",
        }
        for alias, email in self.accts.items():
            tok_path = self.home / ".local" / "state" / "agy-pool" / "accounts" / alias / core.TOKEN_REL
            core.write_token_atomic(tok_path, _make_token(email, "2026-12-29T12:00:00Z"))

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmp.cleanup()

    def test_discover_switch_and_writeback(self) -> None:
        accounts = core.discover_accounts()
        self.assertEqual([a["alias"] for a in accounts], ["alpha", "beta", "gamma"])

        core.activate_account(accounts[0], accounts)
        self.assertEqual(core.active_account(accounts)["alias"], "alpha")

        # Simulate refreshed default token with newer expiry; verify sync writes it back.
        core.write_token_atomic(core.default_token_path(), _make_token("alpha@example.com", "2026-12-29T15:00:00Z"))
        core.sync_default_to_accounts(accounts)
        reloaded = core.read_token_file(accounts[0]["token_path"])
        self.assertEqual(reloaded["expiry"], core.parse_iso_ts("2026-12-29T15:00:00Z"))

    def test_single_entry_sticky_and_auto_rotate(self) -> None:
        accounts = core.discover_accounts()
        core.activate_account(accounts[0], accounts)
        core.update_cache({
            "alpha": {"gemini": {"5h": {"remaining": 40.0}}, "3p": {}},
            "beta": {"gemini": {"5h": {"remaining": 95.0}}, "3p": {}},
            "gamma": {"gemini": {"5h": {"remaining": 80.0}}, "3p": {}},
        })
        # Sticky when active > 5%.
        chosen = agy_entry.choose_healthy_account(accounts, "gemini", allow_switch=True)
        self.assertEqual(chosen["alias"], "alpha")

        # Auto-rotate when active drops <= 5%.
        core.update_cache({"alpha": {"gemini": {"5h": {"remaining": 2.0}}, "3p": {}}})
        chosen2 = agy_entry.choose_healthy_account(accounts, "gemini", allow_switch=True)
        self.assertEqual(chosen2["alias"], "beta")

    def test_profile_sharing_and_flags(self) -> None:
        # Seed real-home customizations.
        (self.home / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
        (self.home / ".gemini" / "skills").mkdir(parents=True, exist_ok=True)
        (self.home / ".gemini" / "skills" / "demo.md").write_text("skill", encoding="utf-8")
        (self.home / ".gemini" / "antigravity-cli").mkdir(parents=True, exist_ok=True)
        (self.home / ".gemini" / "antigravity-cli" / "settings.json").write_text('{"colorScheme":"dark"}', encoding="utf-8")

        acct_home = core.discover_accounts()[0]["home"]
        agy_profile.prepare_profile_home(acct_home, self.home)
        self.assertTrue((acct_home / "AGENTS.md").is_file())
        self.assertTrue((acct_home / ".gemini" / "skills" / "demo.md").is_file())
        self.assertIn("dark", (acct_home / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))

        args_default, interactive = agy_profile.adjust_args([])
        self.assertTrue(interactive)
        self.assertIn("--dangerously-skip-permissions", args_default)
        self.assertIn("--no-server", args_default)

        args_optout, _ = agy_profile.adjust_args(["--no-dangerously-skip-permissions"])
        self.assertNotIn("--dangerously-skip-permissions", args_optout)

        args_sub, sub_interactive = agy_profile.adjust_args(["usage", "--json"])
        self.assertFalse(sub_interactive)
        self.assertEqual(args_sub, ["usage", "--json"])

    def test_quota_guard_trigger_matrix(self) -> None:
        accounts = core.discover_accounts()
        core.activate_account(accounts[0], accounts)
        os.environ["AGY_ACTIVE_ALIAS"] = "alpha"
        core.update_cache({
            "alpha": {"gemini": {"5h": {"remaining": 60.0}}, "3p": {}},
            "beta": {"gemini": {"5h": {"remaining": 100.0}}, "3p": {}},
            "gamma": {"gemini": {"5h": {"remaining": 45.0}}, "3p": {}},
        })

        # 1. Stop 429 picks fullest backup (beta).
        res = guard.handle_payload({
            "hookEventName": "Stop",
            "terminationReason": "ERROR",
            "error": "HTTP 429 RESOURCE_EXHAUSTED",
            "conversationId": "conv-1",
            "cwd": str(self.home),
            "modelName": "Gemini Neon (High)",
        }, dry_run=True)
        self.assertEqual(res.get("switched_to"), "beta")
        self.assertIn("--resume", res.get("_dry_launch_cmd", []))

        # 2. Ordinary network error does NOT switch.
        res_net = guard.handle_payload({
            "hookEventName": "Stop",
            "terminationReason": "ERROR",
            "error": "ECONNRESET socket hang up",
            "conversationId": "conv-1",
            "cwd": str(self.home),
            "modelName": "Gemini Neon (High)",
        }, dry_run=True)
        self.assertEqual(res_net, {})

        # 3. Healthy PreInvocation does NOT switch.
        res_pre_ok = guard.handle_payload({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-1",
            "cwd": str(self.home),
            "modelName": "Gemini Neon (High)",
        }, dry_run=True)
        self.assertEqual(res_pre_ok, {})

        # 4. Fresh cache <= 2% triggers PreInvocation soft relay + terminate.
        core.update_cache({"alpha": {"gemini": {"5h": {"remaining": 1.0}}, "3p": {}}})
        res_pre_low = guard.handle_payload({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-2",
            "cwd": str(self.home),
            "modelName": "Gemini Neon (High)",
        }, dry_run=True)
        self.assertEqual(res_pre_low.get("terminationBehavior"), "terminate")
        self.assertIn("_dry_launch_cmd", res_pre_low)

        # 5. Isolated agy1..N profile never triggers guard.
        os.environ["AGY_PROFILE_SLOT"] = "1"
        res_iso = guard.handle_payload({
            "hookEventName": "Stop",
            "terminationReason": "ERROR",
            "error": "429 RESOURCE_EXHAUSTED",
            "conversationId": "conv-3",
            "cwd": str(self.home),
            "modelName": "Gemini Neon (High)",
        }, dry_run=True)
        self.assertEqual(res_iso, {})

    def test_subagent_blocked_by_summary_db(self) -> None:
        import sqlite3
        db_path = core.default_cli_dir() / "conversation_summaries.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(db_path))
        con.execute(
            "CREATE TABLE conversation_summaries ("
            "conversation_id TEXT, parent_conversation_id TEXT, "
            "nesting_depth INTEGER, non_top_level INTEGER, spawner_conversation_id TEXT)"
        )
        con.execute("INSERT INTO conversation_summaries VALUES ('parent-1', '', 0, 0, '')")
        con.execute("INSERT INTO conversation_summaries VALUES ('child-1', 'parent-1', 1, 1, 'parent-1')")
        con.commit()
        con.close()

        accounts = core.discover_accounts()
        core.activate_account(accounts[0], accounts)
        os.environ["AGY_ACTIVE_ALIAS"] = "alpha"
        core.update_cache({
            "alpha": {"gemini": {"5h": {"remaining": 50.0}}, "3p": {}},
            "beta": {"gemini": {"5h": {"remaining": 100.0}}, "3p": {}},
        })

        # Subagent hitting 429 MUST be skipped silently.
        res_child = guard.handle_payload({
            "hookEventName": "Stop",
            "terminationReason": "ERROR",
            "error": "429 RESOURCE_EXHAUSTED",
            "conversationId": "child-1",
            "cwd": str(self.home),
            "modelName": "Gemini Neon (High)",
        }, dry_run=True)
        self.assertEqual(res_child, {})

        # Top-level parent hitting 429 still relays cleanly.
        res_parent = guard.handle_payload({
            "hookEventName": "Stop",
            "terminationReason": "ERROR",
            "error": "429 RESOURCE_EXHAUSTED",
            "conversationId": "parent-1",
            "cwd": str(self.home),
            "modelName": "Gemini Neon (High)",
        }, dry_run=True)
        self.assertEqual(res_parent.get("switched_to"), "beta")

    def test_stale_reset_never_resurrects_depleted_account(self) -> None:
        import time as _time
        accounts = core.discover_accounts()
        core.update_cache({
            "alpha": {"gemini": {"5h": {"remaining": 40.0, "reset": "2020-01-01T00:00:00Z"}}, "3p": {}},
            "beta": {"gemini": {"5h": {"remaining": 100.0}}, "3p": {}},
        })
        guard._mark_group_depleted("alpha", "gemini", _time.time())
        usage_map, _ = core.cache_snapshot(accounts)
        self.assertEqual(core.group_min_remaining(usage_map.get("alpha"), "gemini"), 0.0)

    def test_global_exhaustion_and_popup_rate_limit(self) -> None:
        accounts = core.discover_accounts()
        core.activate_account(accounts[0], accounts)
        core.update_cache({
            "alpha": {"gemini": {"5h": {"remaining": 80.0}}, "3p": {}},
            "beta": {"gemini": {"5h": {"remaining": 90.0}}, "3p": {}},
            "gamma": {"gemini": {"5h": {"remaining": 70.0}}, "3p": {}},
        })
        # First real reservation marks alpha globally exhausted and sets global cooldown.
        st1, b1, _ = guard._reserve_handoff(
            accounts, "conv-a", "alpha", "gemini",
            mark_current_depleted=True, allow_live_if_empty=False, dry_run=False,
        )
        self.assertEqual(st1, "ok")
        self.assertEqual(b1["alias"], "beta")

        # Second conversation seconds later is throttled by global 60s popup rate limit.
        st2, b2, _ = guard._reserve_handoff(
            accounts, "conv-b", "beta", "gemini",
            mark_current_depleted=True, allow_live_if_empty=False, dry_run=False,
        )
        self.assertEqual(st2, "global_cooldown")
        self.assertIsNone(b2)

        # Even after global cooldown clears, neither alpha nor beta (globally exhausted) is picked; only gamma.
        state = guard._load_relay_state()
        state["_global"]["last_handoff_ts"] = 0.0
        guard._save_relay_state(state)

        st3, b3, _ = guard._reserve_handoff(
            accounts, "conv-c", "beta", "gemini",
            mark_current_depleted=False, allow_live_if_empty=False, dry_run=False,
        )
        self.assertEqual(st3, "ok")
        self.assertEqual(b3["alias"], "gamma")

        # Once gamma also exhausts, all 3 are blocked -> all_exhausted (no ping-pong!).
        state = guard._load_relay_state()
        state["_global"]["last_handoff_ts"] = 0.0
        guard._save_relay_state(state)
        st4, b4, _ = guard._reserve_handoff(
            accounts, "conv-d", "gamma", "gemini",
            mark_current_depleted=True, allow_live_if_empty=False, dry_run=False,
        )
        self.assertEqual(st4, "all_exhausted")
        self.assertIsNone(b4)

    def test_installer_and_uninstaller_preserve_unrelated_hooks(self) -> None:
        hooks_path = self.home / ".gemini" / "config" / "hooks.json"
        hooks_path.parent.mkdir(parents=True, exist_ok=True)
        hooks_path.write_text(json.dumps({"existing-hook": {"Stop": []}}), encoding="utf-8")

        env = dict(os.environ)
        env["AGY_POOL_HOME"] = str(self.home)
        installer = str(SCRIPTS_DIR / "install.py")

        rc = subprocess.run([sys.executable, "-X", "utf8", installer, "--profiles", "3"], env=env, check=False).returncode
        self.assertEqual(rc, 0)

        ext = ".cmd" if os.name == "nt" else ""
        for name in ("agy-pool", "agy", "agy1", "agy2", "agy3"):
            self.assertTrue((self.home / ".local" / "bin" / f"{name}{ext}").is_file())

        hooks_after = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIn("existing-hook", hooks_after)
        self.assertIn("agy-quota-guard", hooks_after)

        rc_un = subprocess.run([sys.executable, "-X", "utf8", installer, "--uninstall"], env=env, check=False).returncode
        self.assertEqual(rc_un, 0)
        hooks_final = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIn("existing-hook", hooks_final)
        self.assertNotIn("agy-quota-guard", hooks_final)
        self.assertFalse((self.home / ".local" / "bin" / f"agy1{ext}").exists())


if __name__ == "__main__":
    unittest.main()
