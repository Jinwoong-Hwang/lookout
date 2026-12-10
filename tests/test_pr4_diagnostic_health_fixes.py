"""Regression tests for PR 4/5: B12 pass_gap coverage gate, diagnostic post_pause,
and #15 review follow-ups (settings keys, approver.sanitize_approve_note fail-closed)."""
import json
import os
import tempfile
import unittest
from unittest import mock

from src import (
    approver,
    comment_digest,
    config,
    db,
    diagnostic,
    ghclient,
    health,
    monitor,
    router,
    settings,
    tick,
)

REPO = "acme/web-app"


class PR4DiagnosticHealthFixesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_db = config.CFG.get("db_path")
        self._old_reviews = config.CFG.get("reviews_dir")
        config.CFG["db_path"] = os.path.join(self._tmp.name, "test.sqlite")
        config.CFG["reviews_dir"] = os.path.join(self._tmp.name, "reviews")
        db.init()

    def tearDown(self):
        for k, v in (("db_path", self._old_db), ("reviews_dir", self._old_reviews)):
            if v is None:
                config.CFG.pop(k, None)
            else:
                config.CFG[k] = v
        self._tmp.cleanup()

    def test_b12_pass_gap_needs_review_and_unclassified_prevent_verified_clean(self):
        head = "9" * 40
        with db.connect() as c:
            cid = db.upsert_card(
                c, f"approve:{REPO}#30@{head[:10]}", "approve", REPO, 30, "approve_blocked", head, "main",
                payload={"author": "dev"},
            )
            c.execute(
                """INSERT INTO pr_comment_digests(
                     card_id, repo, pr_number, head_sha, status, engine,
                     group_count, comments_total, reviews_total, result_json, created_at, updated_at
                   ) VALUES (?,?,?,?,'ready','codex',0,2,1,?,?,?)""",
                (
                    cid, REPO, 30, head,
                    json.dumps({
                        "mode": "pass_gap",
                        "pass_gap": {"verdict_counts": {"likely_missed_blocker": 0, "needs_check": 0}},
                        "needs_review": [{"ref_id": "r1"}],
                        "unclassified": [],
                    }),
                    db.now(), db.now(),
                ),
            )
            bulk = comment_digest.bulk_latest_pass_gap_digests(c, {(REPO, 30)})
            self.assertEqual(bulk[(REPO, 30)]["needs_review_count"], 1)
            self.assertEqual(bulk[(REPO, 30)]["unclassified_count"], 0)

            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            health_row = {
                "head_sha": head,
                "dirty": 0,
                "comments_total": 2,
                "reviews_total": 1,
                "refreshed_at": db.now(),
                "metrics_json": json.dumps({
                    "foreign_activity": {
                        "items": [
                            {"author": "bob", "body": "fix this", "created_at": "2026-12-10T00:00:00Z"}
                        ],
                        "changes_requested_reviewers": [],
                    }
                }),
            }
            sig = health.evaluate_foreign_gap_signal(c, card, health_row, latest_pass_gap=bulk[(REPO, 30)])
            self.assertFalse(sig["verified_clean"])
            self.assertTrue(sig["needs_confirm"])
            self.assertEqual(sig["pass_gap_digest"]["needs_review_count"], 1)

    def test_pr15_followup_sanitize_approve_note_is_fail_closed_on_redaction_error(self):
        # Normal redaction works and masks secrets / @mentions
        clean = approver.sanitize_approve_note("Checked @bob token=ghp_123456789012345678901234567890123456")
        self.assertIn("`bob`", clean)
        self.assertNotIn("ghp_123456789012345678901234567890123456", clean)

        # If redaction raises, note MUST be dropped (empty string) rather than leaking unredacted text
        with mock.patch.object(comment_digest, "redact_secrets", side_effect=RuntimeError("boom")):
            self.assertEqual(
                approver.sanitize_approve_note("secret ghp_123456789012345678901234567890123456"),
                "",
            )

    def test_pr15_followup_settings_keys_present_and_health_imports_direct(self):
        with db.connect() as c:
            self.assertFalse(settings.effective(c, "hold_auto_review_stale_conflict"))
            self.assertEqual(settings.effective(c, "stale_pr_days"), 14)
            self.assertEqual(settings.effective(c, "dormant_pr_days"), 30)
        self.assertIs(tick.health, health)
        self.assertIs(router.health, health)
        self.assertIs(monitor.health, health)

    def test_diagnostic_post_blocked_by_post_pause_even_with_force_publish_dryrun(self):
        head = "a" * 40
        with db.connect() as c:
            settings.apply_updates(c, {"ui_post_pause": True})
            cid = db.upsert_card(
                c, f"review:{REPO}#40@{head[:10]}", "review", REPO, 40, "commented", head, "main",
                payload={"review_pipeline": "hybrid", "author": "dev"},
            )
            diag_id = c.execute(
                """INSERT INTO pr_diagnostics(
                     card_id, repo, pr_number, head_sha, engine, model, effort,
                     status, result_json, created_at, updated_at
                   ) VALUES (?,?,?,?,?,?,?,'ready',?,?,?)""",
                (cid, REPO, 40, head, "codex", "", "",
                 json.dumps({"summary": "ok", "comment_draft": "draft body"}), db.now(), db.now()),
            ).lastrowid
            with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": head}), \
                 mock.patch.object(ghclient, "pr_comment") as m_post:
                res = diagnostic.post_diagnostic(
                    c, diag_id, "draft body", confirmed_remote_head=head, force_publish_dryrun=True,
                )
            self.assertFalse(res["ok"])
            self.assertEqual(res.get("error"), "post_paused")
            m_post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
