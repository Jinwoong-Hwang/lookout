"""Regression tests for PR #1: upgrade isolation, post pause, GET/POST Host guard,
live config reload, and scoped LLM quota cooldown."""
import http.client
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from src import (
    approver,
    claude_runner,
    commenter,
    config,
    dashboard,
    db,
    engines,
    ghclient,
    notify,
    settings,
    tick,
)

REPO = "acme/web-app"


class PR1SafetySecurityTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_db = config.CFG.get("db_path")
        self._old_dry_c = config.CFG.get("dry_run_comments")
        self._old_dry_a = config.CFG.get("dry_run_approve")
        config.CFG["db_path"] = os.path.join(self._tmp.name, "test.sqlite")
        db.init()

    def tearDown(self):
        for k, v in (
            ("db_path", self._old_db),
            ("dry_run_comments", self._old_dry_c),
            ("dry_run_approve", self._old_dry_a),
        ):
            if v is None:
                config.CFG.pop(k, None)
            else:
                config.CFG[k] = v
        self._tmp.cleanup()

    def test_update_sh_protects_private_paths_and_preserves_directory_defaults(self):
        update_sh = os.path.join(config.HERMES_HOME, "update.sh")
        with open(update_sh, encoding="utf-8") as f:
            script = f.read()
        self.assertIn("/custom/", script)
        self.assertIn("/.lookout-state/", script)
        self.assertIn('"custom_dir"', script)
        self.assertIn('"reviews_dir"', script)

    def test_post_pause_blocks_comment_publish_dryrun_and_approve(self):
        head = "a" * 40
        config.CFG["dry_run_comments"] = False
        config.CFG["dry_run_approve"] = False
        with db.connect() as c:
            settings.apply_updates(c, {"ui_post_pause": True})
            self.assertTrue(settings.is_post_paused(c))

            # 1) commenter.process falls back to DRYRUN instead of posting
            cid = db.upsert_card(c, f"rev:{REPO}#1:{head[:10]}", "review", REPO, 1, "commenting", head, "main")
            db.upsert_finding(
                c, cid, REPO, 1, head, f"{REPO}#1:src/a.ts:r1",
                "title", json.dumps({"problem": "p", "fix": "f"}), "src/a.ts", "10",
                "high", "high", "confirmed",
            )
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            with mock.patch.object(ghclient, "list_review_comments", return_value=[]), \
                 mock.patch.object(ghclient, "pr_comment") as m_post, \
                 mock.patch.object(commenter.reviewer, "refresh_author_decisions"):
                commenter.process(c, card)
            m_post.assert_not_called()
            self.assertEqual(
                c.execute("SELECT comment_id FROM findings WHERE card_id=?", (cid,)).fetchone()["comment_id"],
                "DRYRUN",
            )

            # 2) commenter.publish_dryrun refuses while post_paused
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            with mock.patch.object(ghclient, "pr_comment") as m_post:
                ok = commenter.publish_dryrun(c, card)
            self.assertFalse(ok)
            m_post.assert_not_called()

            # 3) approver.process_gate holds card in approve_blocked while post_paused
            aid = db.upsert_card(c, f"app:{REPO}#1:{head[:10]}", "approve", REPO, 1, "approving", head, "main")
            acard = c.execute("SELECT * FROM cards WHERE id=?", (aid,)).fetchone()
            pr_info = {"state": "OPEN", "headRefOid": head, "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]}
            with mock.patch.object(ghclient, "pr_view", return_value=pr_info), \
                 mock.patch.object(ghclient, "my_approved", return_value=False), \
                 mock.patch.object(ghclient, "pr_approve") as m_app:
                approver.process_gate(c, acard)
            m_app.assert_not_called()
            self.assertEqual(
                c.execute("SELECT status FROM cards WHERE id=?", (aid,)).fetchone()["status"],
                "approve_blocked",
            )

    def test_config_reload_if_changed_and_superset_path_stripping(self):
        cleaned = config._clean_path("/Users/demo/.superset/bin:/usr/local/bin")
        self.assertNotIn(".superset/bin", cleaned)

        cfg_file = os.path.join(self._tmp.name, "config.json")
        with open(cfg_file, "w", encoding="utf-8") as f:
            json.dump({"dry_run_comments": True, "dry_run_approve": True}, f)

        old_path = config.CONFIG_PATH
        old_stat = config._LOADED_STAT
        old_snapshot = dict(config.CFG)
        try:
            config.CONFIG_PATH = cfg_file
            config._LOADED_STAT = None
            self.assertTrue(config.reload_if_changed())
            self.assertTrue(config.CFG["dry_run_comments"])
            self.assertFalse(config.reload_if_changed())

            with open(cfg_file, "w", encoding="utf-8") as f:
                json.dump({"dry_run_comments": False, "dry_run_approve": True, "x": 1}, f)
            self.assertTrue(config.reload_if_changed())
            self.assertFalse(config.CFG["dry_run_comments"])
        finally:
            config.CONFIG_PATH = old_path
            config._LOADED_STAT = old_stat
            config.CFG.clear()
            config.CFG.update(old_snapshot)

    def test_dashboard_dns_rebinding_guard_on_get_and_post_and_settings_api(self):
        self.assertTrue(dashboard.mutation_allowed("127.0.0.1", "1", "http://127.0.0.1:8788", "127.0.0.1:8788"))
        self.assertFalse(dashboard.mutation_allowed("127.0.0.1", "1", "", "rebind.evil.example:8788"))
        self.assertFalse(dashboard._api_host_allowed("127.0.0.1", "", "rebind.evil.example:8788"))

        # Dashboard HTML stays 100% local with zero external CDN dependencies
        self.assertNotIn("cdn.jsdelivr.net", dashboard.HTML)
        self.assertNotIn("fonts.googleapis.com", dashboard.HTML)

        server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            # Spoofed Host rejected on GET /api/board and GET /api/settings
            conn.request("GET", "/api/board", headers={"Host": "rebind.evil.example:8788"})
            r1 = conn.getresponse()
            r1.read()
            self.assertEqual(r1.status, 403)

            conn.request("GET", "/api/settings", headers={"Host": f"127.0.0.1:{port}"})
            r2 = conn.getresponse()
            body2 = json.loads(r2.read().decode())
            self.assertEqual(r2.status, 200)
            self.assertFalse(body2["effective"]["ui_post_pause"])

            # POST /api/settings toggles ui_post_pause cleanly
            payload = json.dumps({"ui_post_pause": True})
            conn.request(
                "POST", "/api/settings", body=payload,
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": f"http://127.0.0.1:{port}",
                    "X-Lookout-Action": "1",
                    "Content-Type": "application/json",
                },
            )
            r3 = conn.getresponse()
            body3 = json.loads(r3.read().decode())
            self.assertEqual(r3.status, 200)
            self.assertTrue(body3["effective"]["ui_post_pause"])
            conn.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_quota_cooldown_scoped_to_llm_stages_and_genuine_llm_errors(self):
        head = "b" * 40
        with db.connect() as c:
            cid_c = db.upsert_card(c, f"rev:{REPO}#2:{head[:10]}", "review", REPO, 2, "commenting", head, "main")
            card_c = c.execute("SELECT * FROM cards WHERE id=?", (cid_c,)).fetchone()
            cid_r = db.upsert_card(c, f"rev:{REPO}#3:{head[:10]}", "review", REPO, 3, "reviewing", head, "main")
            card_r = c.execute("SELECT * FROM cards WHERE id=?", (cid_r,)).fetchone()

        # 1) GitHub API rate limit in commenter stage must NOT cool down LLM engine or bounce to triage
        with mock.patch.object(engines, "mark_engine_cooldown") as m_cool:
            tick._process_one(
                lambda _c, _card: (_ for _ in ()).throw(ghclient.GhError("API rate limit exceeded")),
                card_c, "commenter",
            )
        m_cool.assert_not_called()
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (cid_c,)).fetchone()["status"], "commenting")

        # 2) ClaudeParseError quoting 'rate limit' in reviewer stage must NOT trigger cooldown
        with mock.patch.object(engines, "mark_engine_cooldown") as m_cool:
            tick._process_one(
                lambda _c, _card: (_ for _ in ()).throw(
                    claude_runner.ClaudeParseError("could not parse JSON from claude reply: rate limit check")
                ),
                card_r, "reviewer",
            )
        m_cool.assert_not_called()

        # 3) GhError in reviewer stage must NOT trigger LLM cooldown
        with mock.patch.object(engines, "mark_engine_cooldown") as m_cool:
            tick._process_one(
                lambda _c, _card: (_ for _ in ()).throw(ghclient.GhError("gh api rate limit exceeded")),
                card_r, "reviewer",
            )
        m_cool.assert_not_called()

        # 4) Real LLM quota error in reviewer stage DOES cool down engine and requeue to triage
        with mock.patch.object(tick.notify, "send"):
            tick._process_one(
                lambda _c, _card: (_ for _ in ()).throw(
                    claude_runner.ClaudeError("claude failed (rc=1): Claude usage limit reached")
                ),
                card_r, "reviewer",
            )
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (cid_r,)).fetchone()["status"], "triage")
            self.assertTrue(engines.is_engine_cooling(c, "claude"))

    def test_notify_respects_runtime_settings_override(self):
        with db.connect() as c:
            settings.apply_updates(c, {"notify_enabled": False})
        with mock.patch.object(notify.subprocess, "run") as m_run:
            self.assertFalse(notify.send("Title", "Body"))
        m_run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
