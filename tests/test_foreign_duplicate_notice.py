import json
import os
import tempfile
import unittest
from unittest import mock

from src import commenter, config, dashboard, db, ghclient, keys, reviewer

REPO = "zigbang/ceo-client"
PR = 1349
HEAD1 = "53854997b74c2e2cff553e2f4671c6f0e969ea02"
HEAD2 = "99999999b74c2e2cff553e2f4671c6f0e969ea02"


class ForeignDuplicateNoticeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = config.CFG["db_path"]
        self._orig_dry = config.CFG.get("dry_run_comments")
        config.CFG["db_path"] = os.path.join(self._tmp.name, "test.db")
        config.CFG["dry_run_comments"] = False
        db.init()
        self._ctx = db.connect()
        self.c = self._ctx.__enter__()

    def tearDown(self):
        self._ctx.__exit__(None, None, None)
        config.CFG["db_path"] = self._orig_db
        config.CFG["dry_run_comments"] = self._orig_dry
        self._tmp.cleanup()

    def _make_card(self, head=HEAD1, *, pipeline="hybrid", profile_type="code", status="commenting"):
        payload = {
            "title": "PR #1349",
            "url": f"https://github.com/{REPO}/pull/{PR}",
            "author": "lilly-house",
            "review_pipeline": pipeline,
            "review_policy": {"profile_type": profile_type, "comment_policy": "post", "approval_allowed": True},
        }
        cid = db.upsert_card(
            self.c, keys.review_key(REPO, PR, head), "review", REPO, PR,
            status, head, "master", payload=payload,
        )
        return self.c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()

    def _add_finding(self, card, rule, *, title="차단 지적", file="src/a.tsx", line="10",
                     blocking_level="blocking", status="confirmed", comment_id=""):
        fp = f"{REPO}#{PR}:{file}:{rule}"
        body = json.dumps({"problem": "문제 설명", "fix": "수정 제안", "exit_criteria": "조건"}, ensure_ascii=False)
        db.upsert_finding(
            self.c, card["id"], REPO, PR, card["head_sha"], fp, title, body,
            file, line, "medium", "high", status, blocking_level=blocking_level,
        )
        row = self.c.execute("SELECT * FROM findings WHERE fp=? ORDER BY id DESC LIMIT 1", (fp,)).fetchone()
        if comment_id and row is not None:
            self.c.execute("UPDATE findings SET comment_id=? WHERE id=?", (comment_id, row["id"]))
            row = self.c.execute("SELECT * FROM findings WHERE id=?", (row["id"],)).fetchone()
        return row

    def test_hybrid_standalone_foreign_blocking_posts_link_once_and_dedups_subset(self):
        card1 = self._make_card(HEAD1)
        f_blk1 = self._add_finding(card1, "r1", title="임시저장 탭 사라짐", file="src/AdMain.tsx", line="105")
        f_blk2 = self._add_finding(card1, "r2", title="0건 목록 재조회 오류", file="src/AdItem.tsx", line="85")
        f_nb = self._add_finding(
            card1, "r3", title="비차단 중복 항목", file="src/Unified.tsx", line="275", blocking_level="non_blocking",
        )
        posted: list[str] = []
        foreign_url = f"https://github.com/{REPO}/pull/{PR}#issuecomment-7512489791"

        def fake_comments(_r, _p):
            cms = [{
                "id": 7512489791,
                "login": "breadceo",
                "body": "\n".join([
                    "타 리뷰어 코멘트",
                    f"<!-- hermes:fp={f_blk1['fp']} -->",
                    f"<!-- hermes:fp={f_blk2['fp']} -->",
                    f"<!-- hermes:fp={f_nb['fp']} -->",
                ]),
            }]
            for idx, b in enumerate(posted, 1):
                cms.append({"id": 7600000 + idx, "login": "lovejaco", "body": b})
            return cms

        with mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
             mock.patch.object(ghclient, "list_review_comments", side_effect=fake_comments), \
             mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": HEAD1}), \
             mock.patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b: posted.append(b) or f"https://github.com/{r}/pull/{p}#issuecomment-7600001"), \
             mock.patch.object(reviewer, "refresh_author_decisions"):
            commenter.process(self.c, card1)

        # 1) Standalone notice posted with @author, backticked reviewer (no @breadceo), blocking links only
        self.assertEqual(len(posted), 1)
        body1 = posted[0]
        self.assertIn("@lilly-house", body1)
        self.assertNotIn("@breadceo", body1)
        self.assertIn("`breadceo` 리뷰", body1)
        self.assertIn(f"[임시저장 탭 사라짐]({foreign_url})", body1)
        self.assertIn(f"[0건 목록 재조회 오류]({foreign_url})", body1)
        self.assertNotIn("비차단 중복 항목", body1)
        self.assertIn("해소되면 승인 가능합니다", body1)
        self.assertIn("<!-- hermes:foreign-block-ack=", body1)
        self.assertNotIn("<!-- hermes:fp=", body1)

        # 2) Foreign origin URL & reviewer persisted on findings.body and exposed in build_board
        saved_det = json.loads(self.c.execute("SELECT body FROM findings WHERE id=?", (f_blk1["id"],)).fetchone()["body"])
        self.assertEqual(saved_det["foreign_comment_url"], foreign_url)
        self.assertEqual(saved_det["foreign_reviewer"], "breadceo")
        board = dashboard.build_board()
        card_out = next(x for x in board if x["id"] == card1["id"])
        f_out = next(x for x in card_out["findings"] if x["id"] == f_blk1["id"])
        self.assertEqual(f_out["foreign_comment_url"], foreign_url)
        self.assertEqual(f_out["foreign_reviewer"], "breadceo")

        # 3) Subset on next head (1 resolved, 1 still open): no duplicate standalone comment!
        self.c.execute("UPDATE findings SET status='resolved' WHERE id=?", (f_blk2["id"],))
        db.set_status(self.c, card1["id"], "archived")
        card2 = self._make_card(HEAD2)
        with mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
             mock.patch.object(ghclient, "list_review_comments", side_effect=fake_comments), \
             mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": HEAD2}), \
             mock.patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b: posted.append(b) or "u"), \
             mock.patch.object(reviewer, "refresh_author_decisions"):
            commenter.process(self.c, card2)
        self.assertEqual(len(posted), 1)

        # 4) When a NEW foreign blocking finding appears on a later turn, post a fresh notice!
        db.set_status(self.c, card2["id"], "archived")
        head3 = "aaaaaaaa" + HEAD2[8:]
        card3 = self._make_card(head3)
        f_blk3 = self._add_finding(card3, "r4", title="신규 타 리뷰어 차단", file="src/New.tsx", line="20")

        def fake_comments_with_new(_r, _p):
            cms = fake_comments(_r, _p)
            cms.append({
                "id": 7512999999,
                "login": "other-rev",
                "body": f"새 차단\n<!-- hermes:fp={f_blk3['fp']} -->",
            })
            return cms

        with mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
             mock.patch.object(ghclient, "list_review_comments", side_effect=fake_comments_with_new), \
             mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": head3}), \
             mock.patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b: posted.append(b) or f"https://github.com/{r}/pull/{p}#issuecomment-7600002"), \
             mock.patch.object(reviewer, "refresh_author_decisions"):
            commenter.process(self.c, card3)
        self.assertEqual(len(posted), 2)
        self.assertIn("신규 타 리뷰어 차단", posted[1])
        self.assertIn("#issuecomment-7512999999", posted[1])
        self.assertIn("`other-rev` 리뷰", posted[1])

    def test_hybrid_fresh_blocking_coexists_with_foreign_blocking_includes_link_block(self):
        card = self._make_card(HEAD1)
        f_mine = self._add_finding(card, "mine-blk", title="내 신규 차단", file="src/Mine.tsx", line="12")
        f_foreign = self._add_finding(card, "for-blk", title="타 리뷰어 중복 차단", file="src/For.tsx", line="44")
        posted: list[str] = []
        foreign_url = f"https://github.com/{REPO}/pull/{PR}#issuecomment-7512489791"

        with mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
             mock.patch.object(ghclient, "list_review_comments", return_value=[{
                 "id": 7512489791, "login": "breadceo", "body": f"<!-- hermes:fp={f_foreign['fp']} -->",
             }]), \
             mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": HEAD1}), \
             mock.patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b: posted.append(b) or f"https://github.com/{r}/pull/{p}#issuecomment-7700001"), \
             mock.patch.object(reviewer, "refresh_author_decisions"):
            commenter.process(self.c, card)

        self.assertEqual(len(posted), 1)
        body = posted[0]
        self.assertIn("내 신규 차단", body)
        self.assertIn("함께 확인이 필요한 타 리뷰어 차단 지적", body)
        self.assertIn(f"[타 리뷰어 중복 차단]({foreign_url})", body)
        self.assertIn("`breadceo` 리뷰", body)
        self.assertIn("<!-- hermes:foreign-block-ack=", body)

    def test_doc_profile_standalone_and_dryrun_publish_foreign_ack(self):
        config.CFG["dry_run_comments"] = True
        card = self._make_card(HEAD1, pipeline="doc", profile_type="doc")
        f_foreign = self._add_finding(card, "doc-dup", title="문서 필수 결정 중복", file="docs/spec.md", line="18")
        foreign_url = f"https://github.com/{REPO}/pull/{PR}#issuecomment-7512489792"
        existing = [{"id": 7512489792, "login": "breadceo", "body": f"<!-- hermes:fp={f_foreign['fp']} -->"}]

        with mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
             mock.patch.object(ghclient, "list_review_comments", return_value=existing), \
             mock.patch.object(reviewer, "refresh_author_decisions"):
            commenter.process(self.c, card)

        # Saved as DRYRUN with foreign_ack_ready -> dashboard shows dryrun_pending=True
        card_after = self.c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
        self.assertEqual(card_after["status"], "commented")
        meta_after = json.loads(card_after["payload"])
        self.assertIn("foreign_ack_ready", meta_after)
        dry_ev = self.c.execute(
            "SELECT detail FROM events WHERE key=? AND type='comment_dryrun' ORDER BY id DESC LIMIT 1",
            (card["key"],),
        ).fetchone()
        self.assertIsNotNone(dry_ev)
        dry_body = json.loads(dry_ev["detail"])["body"]
        self.assertIn(f"[문서 필수 결정 중복]({foreign_url})", dry_body)
        self.assertIn("해소되면 승인 가능합니다", dry_body)

        board = dashboard.build_board()
        card_out = next(x for x in board if x["id"] == card["id"])
        self.assertTrue(card_out["dryrun_pending"])

        # Manual publish_dryrun posts the standalone doc foreign ack and clears foreign_ack_ready
        posted: list[str] = []
        with mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
             mock.patch.object(ghclient, "list_review_comments_strict", return_value=existing), \
             mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": HEAD1}), \
             mock.patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b: posted.append(b) or f"https://github.com/{r}/pull/{p}#issuecomment-7700009"):
            ok = commenter.publish_dryrun(self.c, card_after)
        self.assertTrue(ok)
        self.assertEqual(len(posted), 1)
        self.assertIn(f"[문서 필수 결정 중복]({foreign_url})", posted[0])
        card_final = self.c.execute("SELECT payload FROM cards WHERE id=?", (card["id"],)).fetchone()
        self.assertNotIn("foreign_ack_ready", json.loads(card_final["payload"]))


if __name__ == "__main__":
    unittest.main()
