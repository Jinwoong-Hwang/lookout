import json
import sqlite3
import unittest
from unittest import mock

from src import commenter, config, db, ghclient, reviewer


class Finding(dict):
    def __getitem__(self, key):
        return self.get(key)


def finding():
    return Finding(
        body=json.dumps({"problem": "문제", "fix": "제안"}, ensure_ascii=False),
        file="src/app.ts",
        line="10",
        title="제목",
        fp="repo#1:src/app.ts:10:rule",
    )


class CommenterFeedbackTest(unittest.TestCase):
    def test_code_footer_uses_code_reasons(self):
        body = commenter.render_bundle(
            "author", [finding()], subject="코드", feedback_subject="코드"
        )
        self.assertIn("이 코드 리뷰가 도움이 되었나요?", body)
        self.assertIn("오탐 / 맥락 부족 / 영향 과장 / 중복 / 톤", body)
        self.assertNotIn("사실 오류 / 맥락 부족 / 불명확", body)

    def test_doc_footer_uses_doc_reasons(self):
        body = commenter.render_bundle(
            "author", [finding()], subject="문서", feedback_subject="문서"
        )
        self.assertIn("이 문서 리뷰가 도움이 되었나요?", body)
        self.assertIn("사실 오류 / 맥락 부족 / 불명확 / 중복 / 톤", body)
        self.assertNotIn("오탐 / 맥락 부족 / 영향 과장", body)

    def test_feedback_subject_suppresses_existing_footer(self):
        posted = ["이 문서 리뷰가 도움이 되었나요? 이 댓글에 👍 / 👎 반응을 남겨주세요."]
        self.assertEqual(commenter._feedback_subject({"profile_type": "code"}, posted), "")
        self.assertEqual(commenter._feedback_subject({"profile_type": "doc"}, posted), "")

    def test_feedback_subject_defaults_by_profile(self):
        self.assertEqual(commenter._feedback_subject({"profile_type": "code"}, []), "코드")
        self.assertEqual(commenter._feedback_subject({"profile_type": "doc"}, []), "문서")

    def test_author_decision_holds_bundle_before_posting(self):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        c.executescript(db.SCHEMA)
        c.execute("ALTER TABLE cards ADD COLUMN engine TEXT")
        card_id = db.upsert_card(
            c, "review:new", "review", "owner/repo", 1, "commenting", "head",
            payload={"author": "author", "review_policy": {"profile_type": "code"}},
        )
        db.upsert_finding(c, card_id, "owner/repo", 1, "head", "new-fp", "new finding",
                          json.dumps({"problem": "problem"}), "src/app.ts", 10,
                          "medium", "high", "confirmed")
        db.upsert_finding(c, card_id, "owner/repo", 1, "head", "old-fp", "old finding",
                          json.dumps({"problem": "problem"}), "src/app.ts", 5,
                          "medium", "high", "defer_pending")
        posted = []
        # 현재 계약(0cf8abe 이후): 작성자 결정 대기(defer_pending) 지적만 번들에서 빼고, 새 지적은 게시한다.
        # 네트워크 호출(마커 조회·로그인·PR 상태 가드)은 모두 mock 으로 막는다.
        with mock.patch.object(reviewer, "refresh_author_decisions", lambda *_: None), \
             mock.patch.object(ghclient, "list_review_comments", return_value=[]), \
             mock.patch.object(ghclient, "my_login", return_value="bot"), \
             mock.patch.object(ghclient, "pr_view",
                               return_value={"state": "OPEN", "headRefOid": "head", "isDraft": False}), \
             mock.patch.object(ghclient, "pr_comment", side_effect=lambda *args: posted.append(args) or "url"), \
             mock.patch.dict(config.CFG, {"dry_run_comments": False}):
            commenter.process(c, c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone())
        self.assertEqual(len(posted), 1)
        self.assertIn("new finding", posted[0][2])
        self.assertNotIn("old finding", posted[0][2])
        self.assertEqual(c.execute("SELECT status FROM findings WHERE fp='old-fp'").fetchone()["status"],
                         "defer_pending")
        self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (card_id,)).fetchone()["status"],
                         "commented")

if __name__ == "__main__":
    unittest.main()
