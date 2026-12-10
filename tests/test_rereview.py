import json
import sqlite3
import unittest
from contextlib import contextmanager, nullcontext
from unittest import mock

from src import dashboard, db, ghclient, router


class RereviewTest(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(":memory:", isolation_level=None)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(db.SCHEMA)
        self.c.execute("ALTER TABLE cards ADD COLUMN engine TEXT")
        self.source_id = db.upsert_card(
            self.c, "review:source", "review", "owner/repo", 1, "commented", "head",
            payload={"title": "old", "intro": "do not copy"},
        )
        db.set_engine(self.c, self.source_id, "codex")
        self.old_pr_view = ghclient.pr_view
        ghclient.pr_view = lambda *_: {
            "state": "OPEN", "isDraft": False, "headRefOid": "head",
            "baseRefName": "main", "title": "title", "url": "https://example/pr/1",
            "author": {"login": "author"},
        }

    def tearDown(self):
        ghclient.pr_view = self.old_pr_view
        self.c.close()

    def test_same_source_is_idempotent_and_archives_blocked_gate(self):
        gate_id = db.upsert_card(
            self.c, "approve:head", "approve", "owner/repo", 1,
            "approve_blocked", "head", blocked=1,
        )
        first = router.create_rereview(self.c, self.source_id, "codex")
        second = router.create_rereview(self.c, self.source_id, "codex")

        self.assertEqual(first, second)
        self.assertEqual(
            self.c.execute("SELECT COUNT(*) n FROM cards WHERE kind='review'").fetchone()["n"], 2,
        )
        target = self.c.execute("SELECT * FROM cards WHERE id=?", (first,)).fetchone()
        self.assertEqual(target["status"], "intake")
        self.assertEqual(target["engine"], "codex")
        self.assertNotIn("intro", target["payload"])
        self.assertEqual(
            self.c.execute("SELECT status FROM cards WHERE id=?", (self.source_id,)).fetchone()["status"],
            "archived",
        )
        self.assertEqual(
            self.c.execute("SELECT status FROM cards WHERE id=?", (gate_id,)).fetchone()["status"],
            "archived",
        )

    def test_stale_or_closed_pr_is_rejected(self):
        for state, head in (("OPEN", "new-head"), ("CLOSED", "head")):
            with self.subTest(state=state, head=head):
                ghclient.pr_view = lambda *_, state=state, head=head: {
                    "state": state, "isDraft": False, "headRefOid": head,
                }
                self.assertIsNone(router.create_rereview(self.c, self.source_id, "codex"))
        self.assertEqual(
            self.c.execute("SELECT status FROM cards WHERE id=?", (self.source_id,)).fetchone()["status"],
            "commented",
        )

    def test_refusal_is_logged_with_reason(self):
        """토스트만 뜨고 로그가 없으면 왜 안 눌리는지 못 찾는다."""
        def last_refusal():
            row = self.c.execute(
                """SELECT * FROM events WHERE type='operator_rereview_refused'
                   ORDER BY id DESC LIMIT 1""",
            ).fetchone()
            return json.loads(row["detail"]) if row else None

        # 새 커밋이 올라온 뒤 낡은 카드에서 누른 경우
        ghclient.pr_view = lambda *_: {
            "state": "OPEN", "isDraft": False, "headRefOid": "new-head",
        }
        self.assertIsNone(router.create_rereview(self.c, self.source_id, "codex"))
        detail = last_refusal()
        self.assertEqual(detail["reason"], "head_moved")
        self.assertEqual(detail["card_head"], "head")
        self.assertEqual(detail["pr_head"], "new-head")

        # 리뷰가 아직 진행 중인 카드
        db.set_status(self.c, self.source_id, "reviewing")
        self.assertIsNone(router.create_rereview(self.c, self.source_id, "codex"))
        detail = last_refusal()
        self.assertEqual(detail["reason"], "status_not_eligible")
        self.assertEqual(detail["source_status"], "reviewing")

    def test_dashboard_action_starts_rereview(self):
        old_connect = db.connect
        old_ready, old_kick = dashboard.engines.is_ready, dashboard.kick_tick

        @contextmanager
        def connect():
            yield self.c

        try:
            db.connect = connect
            dashboard.engines.is_ready = lambda engine: engine == "codex"
            dashboard.kick_tick = lambda: None
            self.assertTrue(dashboard.do_action("rereview", self.source_id))
        finally:
            db.connect = old_connect
            dashboard.engines.is_ready, dashboard.kick_tick = old_ready, old_kick

        target = self.c.execute(
            "SELECT * FROM cards WHERE kind='review' AND id!=?", (self.source_id,),
        ).fetchone()
        self.assertIsNotNone(target)
        self.assertEqual(target["status"], "intake")

    def test_operator_acceptance_is_required_before_lgtm(self):
        finding_id = db.upsert_finding(
            self.c, self.source_id, "owner/repo", 1, "head", "fp", "security finding",
            "{}", "src/a.ts", 1, "high", "high", "dismiss_pending",
        )
        self.assertTrue(finding_id)
        finding = self.c.execute("SELECT id FROM findings WHERE fp='fp'").fetchone()
        db.set_finding_decision(
            self.c, finding["id"], "dismiss_pending", "head", "123",
            "의도적으로 미반영",
        )
        old_connect = db.connect
        old_view, old_kick = dashboard.ghclient.pr_view, dashboard.kick_tick

        @contextmanager
        def connect():
            yield self.c

        try:
            db.connect = connect
            dashboard.ghclient.pr_view = lambda *_: {
                "state": "OPEN", "isDraft": False, "headRefOid": "head",
            }
            dashboard.kick_tick = lambda: None
            self.assertEqual(
                self.c.execute("SELECT status FROM cards WHERE id=?", (self.source_id,)).fetchone()["status"],
                "commented",
            )
            self.assertTrue(dashboard.do_finding_action(
                "accept_author_decision", finding["id"],
            ))
        finally:
            db.connect = old_connect
            dashboard.ghclient.pr_view, dashboard.kick_tick = old_view, old_kick

        self.assertEqual(
            self.c.execute("SELECT status FROM findings WHERE id=?", (finding["id"],)).fetchone()["status"],
            "dismissed",
        )
        self.assertEqual(
            self.c.execute("SELECT status FROM cards WHERE id=?", (self.source_id,)).fetchone()["status"],
            "lgtm",
        )

    def test_operator_can_directly_accept_existing_posted_finding(self):
        db.upsert_finding(
            self.c, self.source_id, "owner/repo", 1, "head", "existing-fp",
            "existing security finding", "{}", "src/a.ts", 1, "high", "high", "posted",
        )
        finding_id = self.c.execute(
            "SELECT id FROM findings WHERE fp='existing-fp'",
        ).fetchone()["id"]
        old_connect = db.connect
        old_view, old_kick = dashboard.ghclient.pr_view, dashboard.kick_tick

        @contextmanager
        def connect():
            yield self.c

        try:
            db.connect = connect
            dashboard.ghclient.pr_view = lambda *_: {
                "state": "OPEN", "isDraft": False, "headRefOid": "head",
            }
            dashboard.kick_tick = lambda: None
            self.assertTrue(dashboard.do_finding_action("operator_dismiss", finding_id))
        finally:
            db.connect = old_connect
            dashboard.ghclient.pr_view, dashboard.kick_tick = old_view, old_kick

        finding = self.c.execute("SELECT * FROM findings WHERE id=?", (finding_id,)).fetchone()
        self.assertEqual(finding["status"], "dismissed")
        self.assertEqual(finding["decision_head"], "head")
        self.assertEqual(
            self.c.execute("SELECT status FROM cards WHERE id=?", (self.source_id,)).fetchone()["status"],
            "lgtm",
        )

    def test_operator_decisions_cannot_bypass_failed_audit(self):
        for action, status in (("operator_dismiss", "posted"),
                               ("accept_author_decision", "defer_pending")):
            with self.subTest(action=action):
                self.c.execute("DELETE FROM findings")
                db.merge_payload(self.c, self.source_id, {"pathway_audit_invalid": True})
                db.upsert_finding(self.c, self.source_id, "owner/repo", 1, "head", "bug",
                                  "bug", "{}", "src/a.ts", "1", "high", "high", status)
                finding_id = self.c.execute("SELECT id FROM findings").fetchone()[0]
                with mock.patch.object(db, "connect", side_effect=lambda: nullcontext(self.c)), \
                        mock.patch.object(dashboard, "kick_tick") as kick:
                    self.assertTrue(dashboard.do_finding_action(action, finding_id))
                kick.assert_not_called()
                self.assertEqual(self.c.execute("SELECT status FROM cards WHERE id=?",
                                               (self.source_id,)).fetchone()[0], "commented")

    def test_operator_dismiss_clears_deferred_follow_up(self):
        db.upsert_finding(
            self.c, self.source_id, "owner/repo", 1, "head", "defer-fp",
            "deferred finding", "{}", "src/a.ts", 1, "high", "high", "defer_pending",
        )
        finding_id = self.c.execute("SELECT id FROM findings WHERE fp='defer-fp'").fetchone()["id"]
        db.set_finding_decision(self.c, finding_id, "defer_pending", "head", "123",
                                "후속 LOOK-123", "LOOK-123")
        old_connect, old_kick = db.connect, dashboard.kick_tick

        @contextmanager
        def connect():
            yield self.c

        try:
            db.connect = connect
            dashboard.kick_tick = lambda: None
            self.assertTrue(dashboard.do_finding_action("operator_dismiss", finding_id))
        finally:
            db.connect, dashboard.kick_tick = old_connect, old_kick

        finding = self.c.execute("SELECT * FROM findings WHERE id=?", (finding_id,)).fetchone()
        self.assertEqual(finding["status"], "dismissed")
        self.assertIsNone(finding["decision_follow_up"])

    def test_stop_rereview_restores_commented_and_allows_second_rereview(self):
        # 1) commented -> rereview (intake) -> stop restores source card to commented (not triage)
        rr1 = router.create_rereview(self.c, self.source_id, "codex")
        self.assertEqual(
            self.c.execute("SELECT status FROM cards WHERE id=?", (self.source_id,)).fetchone()["status"],
            "archived",
        )
        with mock.patch.object(db, "connect", side_effect=lambda: nullcontext(self.c)), \
                mock.patch.object(dashboard.worktree, "kill_review_process", return_value=None):
            self.assertTrue(dashboard.do_action("stop", rr1))
        self.assertEqual(
            self.c.execute("SELECT status FROM cards WHERE id=?", (rr1,)).fetchone()["status"],
            "archived",
        )
        self.assertEqual(
            self.c.execute("SELECT status FROM cards WHERE id=?", (self.source_id,)).fetchone()["status"],
            "commented",
        )
        self.assertEqual(
            self.c.execute("SELECT COUNT(*) FROM cards WHERE status='triage'").fetchone()[0], 0,
        )

        # 2) Second rereview on restored source card succeeds with a fresh key, then stop during reviewing
        rr2 = router.create_rereview(self.c, self.source_id, "codex")
        self.assertNotEqual(rr2, rr1)
        db.set_status(self.c, rr2, "reviewing")
        db.upsert_finding(
            self.c, rr2, "owner/repo", 1, "head", "pv-fp",
            "pending verify item", "{}", "src/a.ts", 5, "high", "high", "pending_verify",
        )
        with mock.patch.object(db, "connect", side_effect=lambda: nullcontext(self.c)), \
                mock.patch.object(dashboard.worktree, "kill_review_process", return_value=None):
            self.assertTrue(dashboard.do_action("stop", rr2))
        self.assertEqual(
            self.c.execute("SELECT status FROM cards WHERE id=?", (rr2,)).fetchone()["status"],
            "archived",
        )
        self.assertEqual(
            self.c.execute("SELECT status FROM cards WHERE id=?", (self.source_id,)).fetchone()["status"],
            "commented",
        )
        self.assertEqual(
            self.c.execute("SELECT status FROM findings WHERE fp='pv-fp'").fetchone()["status"],
            "superseded",
        )
        self.assertEqual(
            self.c.execute("SELECT COUNT(*) FROM cards WHERE status='triage'").fetchone()[0], 0,
        )

    def test_stop_rereview_from_approve_blocked_restores_approve_blocked(self):
        db.set_status(self.c, self.source_id, "archived")
        gate_id = db.upsert_card(
            self.c, "approve:head", "approve", "owner/repo", 1,
            "approve_blocked", "head", blocked=1,
        )
        rr = router.create_rereview(self.c, gate_id, "codex")
        self.assertIsNotNone(rr)
        self.assertEqual(
            self.c.execute("SELECT status FROM cards WHERE id=?", (gate_id,)).fetchone()["status"],
            "archived",
        )
        with mock.patch.object(db, "connect", side_effect=lambda: nullcontext(self.c)), \
                mock.patch.object(dashboard.worktree, "kill_review_process", return_value=None):
            self.assertTrue(dashboard.do_action("stop", rr))
        restored = self.c.execute("SELECT status, blocked FROM cards WHERE id=?", (gate_id,)).fetchone()
        self.assertEqual((restored["status"], restored["blocked"]), ("approve_blocked", 1))
        self.assertEqual(
            self.c.execute("SELECT COUNT(*) FROM cards WHERE status='triage'").fetchone()[0], 0,
        )

    def test_dryrun_non_blocking_from_rereview_folds_into_lgtm_with_comments_approve(self):
        from src import approver, config

        # Hybrid manual-rereview card (comment_policy=dry_run) with 1 blocking + 1 DRYRUN non_blocking
        rereview_id = router.create_rereview(self.c, self.source_id, "codex")
        db.merge_payload(self.c, rereview_id, {"review_pipeline": "hybrid"})
        db.set_status(self.c, rereview_id, "commented")
        db.upsert_finding(
            self.c, rereview_id, "owner/repo", 1, "head", "blk-1",
            "blocking bug", json.dumps({"problem": "blk"}), "src/a.ts", "10",
            "high", "high", "posted", blocking_level="blocking",
        )
        db.upsert_finding(
            self.c, rereview_id, "owner/repo", 1, "head", "nb-dry-1",
            "non-blocking dryrun note", json.dumps({"problem": "minor note", "fix": "optional fix"}),
            "src/b.ts", "20", "low", "high", "posted", blocking_level="non_blocking",
        )
        self.c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE fp='nb-dry-1'")
        blk_id = self.c.execute("SELECT id FROM findings WHERE fp='blk-1'").fetchone()["id"]
        nb_id = self.c.execute("SELECT id FROM findings WHERE fp='nb-dry-1'").fetchone()["id"]

        pr_info = {
            "state": "OPEN", "isDraft": False, "headRefOid": "head",
            "author": {"login": "writer"}, "statusCheckRollup": [],
        }
        with mock.patch.object(db, "connect", side_effect=lambda: nullcontext(self.c)), \
                mock.patch.object(dashboard.ghclient, "pr_view", return_value=pr_info), \
                mock.patch.object(dashboard, "kick_tick"):
            self.assertTrue(dashboard.do_finding_action("operator_dismiss", blk_id, card_id=rereview_id))

        rev_card = self.c.execute("SELECT * FROM cards WHERE id=?", (rereview_id,)).fetchone()
        self.assertEqual(rev_card["status"], "lgtm")

        with mock.patch.object(approver.ghclient, "pr_view", return_value=pr_info), \
                mock.patch.object(approver.ghclient, "my_login", return_value="reviewer"), \
                mock.patch.object(approver, "_notify_gate"):
            approver.create_gate(self.c, rev_card)

        gate = self.c.execute(
            "SELECT * FROM cards WHERE kind='approve' AND repo='owner/repo' AND pr_number=1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(gate)
        self.assertEqual(gate["status"], "approve_blocked")
        gmeta = json.loads(gate["payload"])
        self.assertIn(nb_id, gmeta.get("deferred_finding_ids") or [])
        self.assertEqual(approver.gate_dryrun_findings_count(self.c, gate), 0)

        preview = approver.preview_approve_body(self.c, gate)
        self.assertTrue(preview.startswith("🤖 head 기준 LGTM with comments"))
        self.assertIn("non-blocking dryrun note", preview)

        # Unblock + process_gate posts LGTM with comments + Approve and marks finding APPROVED
        with mock.patch.dict(config.CFG, {"dry_run_approve": False}), \
                mock.patch.object(db, "connect", side_effect=lambda: nullcontext(self.c)), \
                mock.patch.object(approver.ghclient, "pr_view", return_value=pr_info), \
                mock.patch.object(approver.ghclient, "my_approved", return_value=False), \
                mock.patch.object(approver.ghclient, "pr_approve", return_value='{"id":99,"commit_id":"head"}') as m_app, \
                mock.patch.object(dashboard, "kick_tick"):
            self.assertTrue(dashboard.do_action("unblock", gate["id"]))
            approver.process_gate(self.c, self.c.execute("SELECT * FROM cards WHERE id=?", (gate["id"],)).fetchone())

        m_app.assert_called_once()
        self.assertIn("non-blocking dryrun note", m_app.call_args.args[2])
        self.assertEqual(
            self.c.execute("SELECT status FROM cards WHERE id=?", (gate["id"],)).fetchone()["status"],
            "done",
        )
        nb_after = self.c.execute("SELECT status, comment_id FROM findings WHERE id=?", (nb_id,)).fetchone()
        self.assertEqual((nb_after["status"], nb_after["comment_id"]), ("posted", "APPROVED"))


if __name__ == "__main__":
    unittest.main()
