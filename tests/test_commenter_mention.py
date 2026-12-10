"""PR 리뷰 댓글 멘션은 assignee가 있으면 원작성자(author) 대신 assignee를 호출한다."""
import json
import sqlite3
import unittest
from unittest import mock

from src import commenter, db, ghclient, reviewer, router


FP = "owner/repo#1:src/app.ts:10:rule"


def _conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(db.SCHEMA)
    c.execute("ALTER TABLE cards ADD COLUMN engine TEXT")
    return c


def _card(c, author="designer", assignees=None, force_post=False):
    payload = {"author": author, "review_policy": {"profile_type": "code"}}
    if assignees is not None:
        payload["assignees"] = assignees
    if force_post:
        payload["force_post"] = True
    return db.upsert_card(
        c, "review:head", "review", "owner/repo", 1, "commenting",
        "head", payload=payload,
    )


def _finding(c, card_id, status="confirmed", fp=FP, comment_id=None):
    db.upsert_finding(
        c, card_id, "owner/repo", 1, "head", fp, "제목",
        json.dumps({"problem": "문제"}, ensure_ascii=False),
        "src/app.ts", 10, "medium", "high", status,
    )
    if comment_id is not None:
        c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (comment_id, fp))


def _row(c, card_id):
    return c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()


class CommenterMentionTest(unittest.TestCase):
    def setUp(self):
        self._orig = (
            reviewer.refresh_author_decisions,
            ghclient.pr_comment,
            ghclient.list_review_comments,
            ghclient.list_review_comments_strict,
            ghclient.pr_view,
            ghclient.my_login,
            commenter.CFG["dry_run_comments"],
        )
        self.posted = []
        reviewer.refresh_author_decisions = lambda *_: None
        ghclient.pr_comment = lambda repo, pr, body: self.posted.append(body) or "url"
        ghclient.list_review_comments = lambda repo, pr: []
        ghclient.list_review_comments_strict = lambda repo, pr, **kw: []
        ghclient.pr_view = lambda repo, pr: {"author": {"login": "designer"}, "assignees": []}
        ghclient.my_login = lambda: "bot-reviewer"
        commenter.CFG["dry_run_comments"] = False

    def tearDown(self):
        (
            reviewer.refresh_author_decisions,
            ghclient.pr_comment,
            ghclient.list_review_comments,
            ghclient.list_review_comments_strict,
            ghclient.pr_view,
            ghclient.my_login,
            commenter.CFG["dry_run_comments"],
        ) = self._orig

    def test_render_bundle_supports_string_and_multiple_assignees(self):
        finding = {
            "body": json.dumps({"problem": "문제"}, ensure_ascii=False),
            "file": "src/app.ts",
            "line": "10",
            "title": "제목",
            "fp": FP,
        }
        single = commenter.render_bundle("author", [finding])
        self.assertTrue(single.startswith("🤖 @author "))

        multi = commenter.render_bundle(["fe-dev1", " @fe-dev2 ", "fe-dev1", ""], [finding])
        self.assertTrue(multi.startswith("🤖 @fe-dev1 @fe-dev2 "))

        no_mention = commenter.render_bundle(["fe-dev1"], [finding], mention=False)
        self.assertFalse(no_mention.startswith("🤖 @"))

    def test_mentions_pr_assignee_instead_of_author(self):
        c = _conn()
        card_id = _card(c, author="designer")
        _finding(c, card_id)
        ghclient.pr_view = lambda repo, pr: {
            "author": {"login": "designer"},
            "assignees": [{"login": "fe-dev"}],
        }

        commenter.process(c, _row(c, card_id))

        self.assertEqual(len(self.posted), 1)
        self.assertTrue(self.posted[0].startswith("🤖 @fe-dev "))
        self.assertNotIn("@designer", self.posted[0])

    def test_mentions_all_assignees_when_multiple_exist(self):
        c = _conn()
        card_id = _card(c, author="designer")
        _finding(c, card_id)
        ghclient.pr_view = lambda repo, pr: {
            "author": {"login": "designer"},
            "assignees": [{"login": "fe-dev1"}, {"login": "fe-dev2"}],
        }

        commenter.process(c, _row(c, card_id))

        self.assertEqual(len(self.posted), 1)
        self.assertTrue(self.posted[0].startswith("🤖 @fe-dev1 @fe-dev2 "))
        self.assertNotIn("@designer", self.posted[0])

    def test_falls_back_to_author_when_no_assignee(self):
        c = _conn()
        card_id = _card(c, author="designer", assignees=["old-assignee"])
        _finding(c, card_id)
        ghclient.pr_view = lambda repo, pr: {
            "author": {"login": "designer"},
            "assignees": [],
        }

        commenter.process(c, _row(c, card_id))

        self.assertEqual(len(self.posted), 1)
        self.assertTrue(self.posted[0].startswith("🤖 @designer "))
        self.assertNotIn("@old-assignee", self.posted[0])

    def test_falls_back_to_stored_assignees_when_pr_view_fails(self):
        c = _conn()
        card_id = _card(c, author="designer", assignees=["fe-dev"])
        _finding(c, card_id)

        def fail(*_):
            raise ghclient.GhError("network error")

        ghclient.pr_view = fail

        commenter.process(c, _row(c, card_id))

        self.assertEqual(len(self.posted), 1)
        self.assertTrue(self.posted[0].startswith("🤖 @fe-dev "))

    def test_skips_pr_view_when_mention_is_disabled(self):
        c = _conn()
        card_id = _card(c, author="designer", force_post=False)
        _finding(c, card_id)
        ghclient.list_review_comments = lambda repo, pr: [
            {"body": "🤖 이전 묶음\n<!-- hermes:fp=owner/repo#1:src/other.ts:1:old -->"}
        ]
        called = []
        ghclient.pr_view = lambda repo, pr: called.append((repo, pr)) or {}

        commenter.process(c, _row(c, card_id))

        self.assertEqual(called, [])
        self.assertEqual(len(self.posted), 1)
        self.assertFalse(self.posted[0].startswith("🤖 @"))

    def test_publish_dryrun_mentions_latest_assignee(self):
        c = _conn()
        card_id = _card(c, author="designer", assignees=["old-fe"])
        db.set_status(c, card_id, "commented")
        _finding(c, card_id, status="posted", comment_id="DRYRUN")
        ghclient.pr_view = lambda repo, pr: {
            "author": {"login": "designer"},
            "assignees": [{"login": "new-fe"}],
        }

        ok = commenter.publish_dryrun(c, _row(c, card_id))

        self.assertTrue(ok)
        self.assertEqual(len(self.posted), 1)
        self.assertTrue(self.posted[0].startswith("🤖 @new-fe "))
        self.assertNotIn("@designer", self.posted[0])

    def test_excludes_bot_self_assignee_and_falls_back_to_author(self):
        c = _conn()
        card_id = _card(c, author="gr8woo")
        _finding(c, card_id)
        ghclient.my_login = lambda: "breadceo"
        ghclient.pr_view = lambda repo, pr: {
            "author": {"login": "gr8woo"},
            "assignees": [{"login": "breadceo"}],
        }

        commenter.process(c, _row(c, card_id))

        self.assertEqual(len(self.posted), 1)
        self.assertTrue(self.posted[0].startswith("🤖 @gr8woo "))
        self.assertNotIn("@breadceo", self.posted[0])

    def test_excludes_bot_self_from_multiple_assignees(self):
        c = _conn()
        card_id = _card(c, author="designer")
        _finding(c, card_id)
        ghclient.my_login = lambda: "breadceo"
        ghclient.pr_view = lambda repo, pr: {
            "author": {"login": "designer"},
            "assignees": [{"login": "BreadCeo"}, {"login": "fe-dev"}],
        }

        commenter.process(c, _row(c, card_id))

        self.assertEqual(len(self.posted), 1)
        self.assertTrue(self.posted[0].startswith("🤖 @fe-dev "))
        self.assertNotIn("@BreadCeo", self.posted[0])
        self.assertNotIn("@designer", self.posted[0])

    def test_omits_mention_when_both_assignee_and_author_are_self(self):
        c = _conn()
        card_id = _card(c, author="breadceo")
        _finding(c, card_id)
        ghclient.my_login = lambda: "breadceo"
        ghclient.pr_view = lambda repo, pr: {
            "author": {"login": "breadceo"},
            "assignees": [{"login": "breadceo"}],
        }

        commenter.process(c, _row(c, card_id))

        self.assertEqual(len(self.posted), 1)
        self.assertFalse(self.posted[0].startswith("🤖 @"))

    def test_router_stores_assignees_on_pr_cards(self):
        c = _conn()
        info = {
            "state": "OPEN",
            "isDraft": False,
            "headRefOid": "head123",
            "baseRefName": "main",
            "title": "Design handoff PR",
            "url": "https://github.com/owner/repo/pull/1",
            "author": {"login": "designer"},
            "assignees": [{"login": "fe-dev"}],
        }
        with mock.patch.object(router, "WATCH_AUTHORS", set()), \
             mock.patch.object(ghclient, "pr_view", return_value=info):
            router.ensure_pr_cards(c, "owner/repo", 1, source="poller")

        rows = c.execute("SELECT kind, payload FROM cards ORDER BY kind").fetchall()
        self.assertEqual([r["kind"] for r in rows], ["review", "root"])
        for row in rows:
            payload = json.loads(row["payload"])
            self.assertEqual(payload["author"], "designer")
            self.assertEqual(payload["assignees"], ["fe-dev"])


if __name__ == "__main__":
    unittest.main()
