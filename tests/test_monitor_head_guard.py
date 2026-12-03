"""guard_current_head stops an irreversible downstream step when the reviewed
head is no longer the PR's current head (force-push) or the PR has closed."""
import sqlite3
import unittest
from unittest import mock

from src import db, monitor


def _card(c, head="abc", status="commenting"):
    cid = db.upsert_card(c, "review:owner/repo#1", "review", "owner/repo", 1, status, head)
    return c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()


class HeadGuardTest(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row
        self.c.executescript(db.SCHEMA)

    def _run(self, card):
        return monitor.guard_current_head(
            self.c, card, "comment_stale_skipped", "comment-stale")

    def _status(self, card):
        return self.c.execute(
            "SELECT status FROM cards WHERE id=?", (card["id"],)).fetchone()["status"]

    def test_current_head_passes_and_leaves_card_untouched(self):
        card = _card(self.c, head="abc")
        with mock.patch.object(monitor.ghclient, "pr_view",
                               return_value={"state": "OPEN", "headRefOid": "abc"}):
            self.assertTrue(self._run(card))
        self.assertEqual(self._status(card), "commenting")

    def test_moved_head_archives_and_requeues(self):
        card = _card(self.c, head="abc")
        with mock.patch.object(monitor.ghclient, "pr_view",
                               return_value={"state": "OPEN", "headRefOid": "def"}), \
                mock.patch.object(monitor.router, "ensure_pr_cards") as ensure:
            self.assertFalse(self._run(card))
        self.assertEqual(self._status(card), "archived")
        ensure.assert_called_once()

    def test_closed_pr_archives_without_requeue(self):
        card = _card(self.c, head="abc")
        with mock.patch.object(monitor.ghclient, "pr_view",
                               return_value={"state": "CLOSED", "headRefOid": "abc"}), \
                mock.patch.object(monitor.router, "ensure_pr_cards") as ensure:
            self.assertFalse(self._run(card))
        self.assertEqual(self._status(card), "archived")
        ensure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
