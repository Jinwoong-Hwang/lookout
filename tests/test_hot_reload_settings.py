"""Tests for hot-reloaded runtime settings (db.meta overrides) and Host allowlist guard."""
import ipaddress
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import config, dashboard, db, diagnostic, health, notify, settings


class HotReloadSettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = str(Path(self.tmp.name, "test.sqlite"))
        self.cfg_patch = patch.dict(config.CFG, {
            "db_path": self.db_path,
            "dry_run_comments": False,
            "dry_run_approve": False,
            "notify_enabled": True,
            "max_concurrent_diagnostics": 3,
            "dashboard_host": "127.0.0.1",
            "repo_profiles": {
                "zigbang/product-hub": {
                    "profile_type": "doc",
                    "comment_policy": "dry_run",
                    "approval_allowed": False,
                },
            },
            "risk_filter_thresholds": dict(config.RISK_FILTER_DEFAULTS),
        }, clear=False)
        self.cfg_patch.start()
        self.addCleanup(self.cfg_patch.stop)
        db.init()

    def test_host_allowlist_blocks_dns_rebinding(self):
        old_nets = dashboard.WRITE_NETWORKS
        dashboard.WRITE_NETWORKS = tuple(
            ipaddress.ip_network(n) for n in ("127.0.0.0/8", "::1/128", "192.168.0.0/16")
        )
        self.addCleanup(setattr, dashboard, "WRITE_NETWORKS", old_nets)
        # Loopback legitimate hosts allowed
        self.assertTrue(dashboard.mutation_allowed("127.0.0.1", "1", "http://127.0.0.1:8788", "127.0.0.1:8788"))
        self.assertTrue(dashboard.mutation_allowed("127.0.0.1", "1", "http://localhost:8799", "localhost:8799"))
        self.assertTrue(dashboard.mutation_allowed("::1", "1", "http://[::1]:8788", "[::1]:8788"))
        # DNS rebinding: external dotted domain resolving to 127.0.0.1 is blocked even when Origin == Host
        self.assertFalse(dashboard.mutation_allowed(
            "127.0.0.1", "1", "http://rebind.evil.example:8788", "rebind.evil.example:8788",
        ))
        self.assertFalse(dashboard.mutation_allowed("127.0.0.1", "1", "", "rebind.evil.example:8788"))
        self.assertFalse(dashboard.mutation_allowed("127.0.0.1", "1", "http://127.0.0.1:8788", ""))
        # LAN client with dotless LAN hostname remains allowed; public dotted domain rejected
        self.assertTrue(dashboard.mutation_allowed("192.168.0.2", "1", "http://host:8788", "host:8788"))
        self.assertFalse(dashboard.mutation_allowed(
            "192.168.0.2", "1", "http://evil.example:8788", "evil.example:8788",
        ))

    def test_override_roundtrip_reset_and_cfg_immutability(self):
        s0 = dashboard.build_settings()
        self.assertFalse(s0["overrides"]["ui_post_pause"])
        self.assertEqual(s0["overrides"]["max_concurrent_diagnostics"], 3)
        self.assertEqual(s0["sources"]["max_concurrent_diagnostics"], "config")
        self.assertEqual(s0["safety"]["repo_exceptions"][0]["repo"], "zigbang/product-hub")
        self.assertTrue(s0["safety"]["repo_exceptions"][0]["effective_dry_run_comments"])

        # Reject invalid types and bounds
        for bad in (
            {"overrides": {"max_concurrent_diagnostics": 0}},
            {"overrides": {"max_concurrent_diagnostics": 4}},
            {"overrides": {"max_concurrent_diagnostics": True}},
            {"overrides": {"ui_post_pause": "yes"}},
            {"overrides": {"diagnostic_default_engine": "unknown"}},
            {"overrides": {"min_review_turns": 0}},
            {"overrides": {"unknown_key": 1}},
        ):
            with self.subTest(bad=bad):
                self.assertFalse(dashboard.do_settings(bad))

        # Apply partial overrides without mutating config.CFG
        ok = dashboard.do_settings({
            "overrides": {
                "ui_post_pause": True,
                "max_concurrent_diagnostics": 1,
                "notify_enabled": False,
                "diagnostic_default_engine": "claude",
                "diagnostic_use_advanced_default": False,
                "min_review_turns": 8,
            },
        })
        self.assertTrue(ok)
        self.assertEqual(config.CFG["max_concurrent_diagnostics"], 3)
        self.assertTrue(config.CFG["notify_enabled"])
        self.assertEqual(config.CFG["risk_filter_thresholds"]["min_review_turns"], 5)

        s1 = dashboard.build_settings()
        self.assertTrue(s1["overrides"]["ui_post_pause"])
        self.assertEqual(s1["sources"]["ui_post_pause"], "override")
        self.assertTrue(s1["safety"]["effective_dry_run_comments"])
        self.assertTrue(s1["safety"]["effective_dry_run_approve"])
        self.assertEqual(s1["overrides"]["max_concurrent_diagnostics"], 1)
        self.assertFalse(s1["overrides"]["notify_enabled"])
        self.assertEqual(s1["overrides"]["diagnostic_default_engine"], "claude")
        self.assertFalse(s1["overrides"]["diagnostic_use_advanced_default"])
        self.assertEqual(s1["overrides"]["min_review_turns"], 8)

        # Reset returns cleanly to config defaults
        self.assertTrue(dashboard.do_settings({"reset": ["ui_post_pause", "max_concurrent_diagnostics", "min_review_turns"]}))
        s2 = dashboard.build_settings()
        self.assertFalse(s2["overrides"]["ui_post_pause"])
        self.assertEqual(s2["sources"]["ui_post_pause"], "config")
        self.assertEqual(s2["overrides"]["max_concurrent_diagnostics"], 3)
        self.assertEqual(s2["overrides"]["min_review_turns"], 5)

    def test_post_pause_fail_safe_and_notify_and_risk_live_recalc(self):
        # Corrupted ui_post_pause value fails safe (paused=True)
        with db.connect() as c:
            db.set_meta(c, settings.META_PREFIX + "ui_post_pause", "{broken-json")
            self.assertTrue(settings.is_post_paused(c))
            db.set_meta(c, settings.META_PREFIX + "ui_post_pause", '"not-a-bool"')
            self.assertTrue(settings.is_post_paused(c))

        # notify.send respects hot-reloaded notify_enabled=False without spawning anything
        self.assertTrue(dashboard.do_settings({"overrides": {"notify_enabled": False}}))
        with patch.object(notify.subprocess, "run") as run_mock:
            self.assertFalse(notify.send("title", "msg"))
            run_mock.assert_not_called()

        # Risk filter threshold override immediately re-evaluates evaluate_card_risks
        head = "a" * 40
        with db.connect() as c:
            cid = db.upsert_card(c, "review:1", "review", "zigbang/ceo-client", 77, "commented", head)
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            c.execute("""
                INSERT INTO pr_health_signals(repo, pr_number, head_sha, non_author_review_turns,
                                              non_merge_commits, distinct_reviewers, max_file_churn,
                                              changed_files, dirty, refreshed_at, metrics_json)
                VALUES (?, ?, ?, 6, 4, 3, 1, 2, 0, ?, '{}')
            """, ("zigbang/ceo-client", 77, head, db.now()))
            hrow = health.get(c, "zigbang/ceo-client", 77)
            # Default min_review_turns=5 & min_distinct_reviewers=3 -> triggers multi_reviewer_churn
            self.assertIn("multi_reviewer_churn", health.evaluate_card_risks(c, card, hrow)["risks"])
        # Raise threshold to 10 via dashboard settings -> immediately clears risk without recomputing signals
        self.assertTrue(dashboard.do_settings({"overrides": {"min_review_turns": 10}}))
        with db.connect() as c:
            card = c.execute("SELECT * FROM cards WHERE pr_number=77").fetchone()
            hrow = health.get(c, "zigbang/ceo-client", 77)
            self.assertNotIn("multi_reviewer_churn", health.evaluate_card_risks(c, card, hrow)["risks"])


if __name__ == "__main__":
    unittest.main()
