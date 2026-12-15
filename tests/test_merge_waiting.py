import json
import sqlite3
import unittest
from unittest import mock

from src import approver, dashboard, db, ghclient, monitor


def _mem_db():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(db.SCHEMA)
    # Apply migrations normally done by db.init()
    for sql in (
        "ALTER TABLE cards ADD COLUMN engine TEXT",
        "ALTER TABLE cards ADD COLUMN model TEXT",
        "ALTER TABLE cards ADD COLUMN effort TEXT",
        "ALTER TABLE findings ADD COLUMN decision_file_hash TEXT",
        "ALTER TABLE findings ADD COLUMN decision_kind TEXT",
        "ALTER TABLE findings ADD COLUMN blocking_level TEXT",
    ):
        try:
            c.execute(sql)
        except sqlite3.OperationalError:
            pass
    return c


class MergeWaitingTest(unittest.TestCase):
    def test_merge_status_from_pr_info_graphql_and_pr_view(self):
        # Minimal stub without merge/check fields returns None
        self.assertIsNone(ghclient.merge_status_from_pr_info({"state": "OPEN", "headRefOid": "abc"}))

        # GraphQL ready
        ms_ready = ghclient.merge_status_from_pr_info({
            "state": "OPEN", "headRefOid": "abc", "isDraft": False, "baseRefName": "main",
            "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED",
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
        })
        self.assertEqual(ms_ready["readiness"], "ready")
        self.assertEqual(ms_ready["checks_state"], "SUCCESS")
        self.assertEqual(ms_ready["reasons"], [])
        self.assertEqual(ms_ready["base_ref"], "main")

        # GraphQL CI pending
        ms_pend = ghclient.merge_status_from_pr_info({
            "state": "OPEN", "isDraft": False, "baseRefName": "master",
            "mergeable": "MERGEABLE", "mergeStateStatus": "UNSTABLE", "reviewDecision": "APPROVED",
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "PENDING"}}}]},
        })
        self.assertEqual(ms_pend["readiness"], "ci_pending")
        self.assertEqual(ms_pend["reasons"], ["ci_pending"])

        # Conflict + CI failure + additional review required
        ms_multi = ghclient.merge_status_from_pr_info({
            "state": "OPEN", "isDraft": False, "baseRefName": "main",
            "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY", "reviewDecision": "REVIEW_REQUIRED",
            "statusCheckRollup": [
                {"status": "COMPLETED", "conclusion": "FAILURE"},
                {"status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        })
        self.assertEqual(ms_multi["readiness"], "conflict")
        self.assertEqual(ms_multi["reasons"], ["conflict", "ci_failed", "review_required"])
        self.assertEqual(ms_multi["checks_state"], "FAILURE")

    def test_monitor_process_done_syncs_merge_status_and_archives_stale_or_closed(self):
        c = _mem_db()
        try:
            # 1. Open current-head done card -> updates merge_status without changing updated_at
            cid1 = db.upsert_card(c, "approve:owner/repo#1:h1", "approve", "owner/repo", 1,
                                  "done", "h1", payload={"title": "PR 1"})
            orig_ts = 1700000000.0
            c.execute("UPDATE cards SET updated_at=? WHERE id=?", (orig_ts, cid1))
            card1 = c.execute("SELECT * FROM cards WHERE id=?", (cid1,)).fetchone()
            monitor.process_done(c, card1, info={
                "state": "OPEN", "headRefOid": "h1", "isDraft": False, "baseRefName": "main",
                "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED",
                "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
            })
            after1 = c.execute("SELECT status, updated_at, payload FROM cards WHERE id=?", (cid1,)).fetchone()
            self.assertEqual(after1["status"], "done")
            self.assertEqual(after1["updated_at"], orig_ts)
            self.assertEqual(json.loads(after1["payload"])["merge_status"]["readiness"], "ready")

            # 2. Stale-head done card -> archived as done_superseded
            cid2 = db.upsert_card(c, "approve:owner/repo#2:old", "approve", "owner/repo", 2,
                                  "done", "old", payload={"title": "PR 2"})
            card2 = c.execute("SELECT * FROM cards WHERE id=?", (cid2,)).fetchone()
            monitor.process_done(c, card2, info={"state": "OPEN", "headRefOid": "new"})
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (cid2,)).fetchone()["status"], "archived")

            # 3. Merged PR done card -> archived
            cid3 = db.upsert_card(c, "approve:owner/repo#3:h3", "approve", "owner/repo", 3,
                                  "done", "h3", payload={"title": "PR 3"})
            card3 = c.execute("SELECT * FROM cards WHERE id=?", (cid3,)).fetchone()
            with mock.patch.object(monitor.feedback, "snapshot_pr"):
                monitor.process_done(c, card3, info={"state": "MERGED", "headRefOid": "h3"})
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (cid3,)).fetchone()["status"], "archived")
        finally:
            c.close()

    def test_build_board_dedupes_done_cards_and_exposes_done_mode_and_merge_status(self):
        c = _mem_db()
        try:
            old_id = db.upsert_card(c, "approve:owner/repo#10:h1", "approve", "owner/repo", 10,
                                    "done", "h1", payload={"title": "old"})
            new_id = db.upsert_card(c, "approve:owner/repo#10:h2", "approve", "owner/repo", 10,
                                    "done", "h2", payload={
                                        "title": "new",
                                        "merge_status": {"readiness": "ready", "reasons": [], "checks_state": "SUCCESS", "base_ref": "main"},
                                    })
            c.execute("UPDATE cards SET updated_at=? WHERE id=?", (1000.0, old_id))
            c.execute("UPDATE cards SET updated_at=? WHERE id=?", (2000.0, new_id))
            db.log_event(c, "approve_done", "approve:owner/repo#10:h2", {"body": "🤖 LGTM"})

            own_id = db.upsert_card(c, "review:owner/repo#11:h1", "review", "owner/repo", 11,
                                    "done", "h1", payload={"title": "own"})
            db.log_event(c, "lgtm_own_pr", "review:owner/repo#11:h1", {"note": "own"})

            # Also verify approver helper archives older done cards directly
            approver._archive_older_done_cards(c, "owner/repo", 10, new_id)
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (old_id,)).fetchone()["status"], "archived")
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (new_id,)).fetchone()["status"], "done")
        finally:
            c.close()

        # Verify build_board via context-managed temp sqlite file
        import tempfile, os
        fd, path = tempfile.mkstemp(suffix=".sqlite")
        os.close(fd)
        try:
            with mock.patch.dict(db.config.CFG, {"db_path": path}):
                db.init()
                with db.connect() as conn:
                    old_id = db.upsert_card(conn, "approve:owner/repo#10:h1", "approve", "owner/repo", 10,
                                            "done", "h1", payload={"title": "old"})
                    new_id = db.upsert_card(conn, "approve:owner/repo#10:h2", "approve", "owner/repo", 10,
                                            "done", "h2", payload={
                                                "title": "new",
                                                "merge_status": {"readiness": "ci_pending", "reasons": ["ci_pending"], "checks_state": "PENDING", "base_ref": "master"},
                                            })
                    conn.execute("UPDATE cards SET updated_at=? WHERE id=?", (1000.0, old_id))
                    conn.execute("UPDATE cards SET updated_at=? WHERE id=?", (2000.0, new_id))
                    db.log_event(conn, "approve_done", "approve:owner/repo#10:h2", {"body": "🤖 LGTM"})

                    own_id = db.upsert_card(conn, "review:owner/repo#11:h1", "review", "owner/repo", 11,
                                            "done", "h1", payload={"title": "own"})
                    db.log_event(conn, "lgtm_own_pr", "review:owner/repo#11:h1", {"note": "own"})

                cards = dashboard.build_board()
                done_cards = [x for x in cards if x["status"] == "done"]
                self.assertEqual([x["id"] for x in done_cards], [own_id, new_id] if done_cards[0]["id"] == own_id else [new_id, own_id])
                self.assertEqual(len([x for x in done_cards if x["pr"] == 10]), 1)
                c10 = next(x for x in done_cards if x["pr"] == 10)
                c11 = next(x for x in done_cards if x["pr"] == 11)
                self.assertEqual(c10["done_mode"], "approved")
                self.assertGreater(c10["approved_at"], 0)
                self.assertEqual(c10["merge_status"]["readiness"], "ci_pending")
                self.assertEqual(c11["done_mode"], "own_pr")
        finally:
            if os.path.exists(path):
                os.unlink(path)


if __name__ == "__main__":
    unittest.main()
