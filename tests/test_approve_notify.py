"""리뷰가 승인 대기(approve_blocked)로 들어가면 macOS 알림을 한 번 띄운다."""
import sqlite3
import unittest
from unittest import mock

from src import approver, db, ghclient

POLICY = {"profile_type": "code", "mode": "review", "approval_allowed": True}
PR_OPEN = {"state": "OPEN", "headRefOid": "head", "author": {"login": "other"}}


class ApproveGateNotifyTest(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row
        self.c.executescript(db.SCHEMA)
        self.c.execute("ALTER TABLE cards ADD COLUMN engine TEXT")
        self.addCleanup(self.c.close)
        for target, value in ((ghclient, "pr_view"), (ghclient, "my_login"),
                              (approver.notify, "send")):
            p = mock.patch.object(target, value)
            setattr(self, value, p.start())
            self.addCleanup(p.stop)
        self.pr_view.return_value = dict(PR_OPEN)
        self.my_login.return_value = "me"

    def _lgtm(self, payload=None, key="review:1"):
        payload = payload if payload is not None else {
            "title": "fix: 무언가", "author": "alice", "review_policy": POLICY}
        cid = db.upsert_card(self.c, key, "review", "o/r", 7, "lgtm", "head", payload=payload)
        approver.create_gate(self.c, self.c.execute("SELECT * FROM cards WHERE id=?",
                                                    (cid,)).fetchone())

    def _gate_status(self):
        row = self.c.execute("SELECT status FROM cards WHERE kind='approve'").fetchone()
        return row and row["status"]

    def test_new_gate_notifies_once(self):
        self._lgtm()
        self.assertEqual(self._gate_status(), "approve_blocked")
        self.send.assert_called_once()
        args, kw = self.send.call_args
        self.assertEqual(args[0], "Lookout — 승인 대기")
        self.assertEqual(args[1], "o/r#7 fix: 무언가")
        self.assertEqual(kw["subtitle"], "alice · LGTM — 대시보드에서 승인")
        self.assertEqual(kw["group"], "lookout-approve-o/r#7")
        self.assertTrue(kw["open_url"].startswith("http://127.0.0.1:"))

    def test_reactivated_gate_notifies(self):
        db.upsert_card(self.c, "pr-auto-review:o/r#7:approve:head", "approve", "o/r", 7,
                       "archived", "head", blocked=1, payload={"review_policy": POLICY})
        self._lgtm()
        self.assertEqual(self._gate_status(), "approve_blocked")
        self.send.assert_called_once()

    def test_gate_already_waiting_does_not_notify_again(self):
        self._lgtm()
        self._lgtm(key="review:2")          # 같은 head 로 또 LGTM — 게이트는 이미 대기 중
        self.send.assert_called_once()

    def test_no_gate_no_notification(self):
        cases = {
            "own_pr": lambda: setattr(self.my_login, "return_value", "other"),
            "stale_head": lambda: self.pr_view.return_value.update(headRefOid="new"),
            "merged": lambda: self.pr_view.return_value.update(state="MERGED"),
        }
        for name, arrange in cases.items():
            with self.subTest(name):
                self.c.execute("DELETE FROM cards")
                self.pr_view.return_value = dict(PR_OPEN)
                self.my_login.return_value = "me"
                self.send.reset_mock()
                arrange()
                self._lgtm()
                self.assertIsNone(self._gate_status())
                self.send.assert_not_called()

    def test_policy_without_approval_does_not_notify(self):
        self._lgtm(payload={"title": "docs", "review_policy": {**POLICY, "approval_allowed": False}})
        self.assertIsNone(self._gate_status())
        self.send.assert_not_called()

    def test_missing_or_legacy_payload_still_notifies(self):
        self._lgtm(payload={"review_policy": POLICY})   # 제목·작성자 없음
        args, kw = self.send.call_args
        self.assertEqual(args[1], "o/r#7")
        self.assertEqual(kw["subtitle"], "LGTM — 대시보드에서 승인")

    def test_notification_failure_keeps_gate(self):
        self.send.return_value = False                # notify.send 는 실패를 False 로 돌려준다
        self._lgtm()
        self.assertEqual(self._gate_status(), "approve_blocked")
        self.assertEqual(self.c.execute("SELECT status FROM cards WHERE kind='review'")
                         .fetchone()["status"], "archived")


if __name__ == "__main__":
    unittest.main()
