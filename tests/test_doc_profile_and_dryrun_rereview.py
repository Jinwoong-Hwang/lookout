"""Tests for same-head DRYRUN superseding on re-review and compact doc-profile comments."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import commenter, config, db, ghclient, profiles, router


HEAD = "a" * 40
REPO = "zigbang/product-hub"
PR = 5416


class DocProfileAndDryrunRereviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = str(Path(self.tmp.name, "test.sqlite"))
        self.cfg_patch = patch.dict(config.CFG, {
            "db_path": self.db_path,
            "dry_run_comments": False,
            "dry_run_approve": False,
            "repo_profiles": {
                REPO: {
                    "profile_type": "doc",
                    "mode": "comment_only",
                    "comment_policy": "dry_run",
                    "approval_allowed": False,
                },
            },
        }, clear=False)
        self.cfg_patch.start()
        self.addCleanup(self.cfg_patch.stop)
        db.init()

    def test_rereview_supersedes_unpublished_dryrun_only(self):
        with db.connect() as c:
            src_id = db.upsert_card(
                c, f"pr-auto-review:{REPO}#{PR}:review:{HEAD}", "review",
                REPO, PR, "commented", HEAD,
                payload={"review_policy": profiles.policy_for_repo(REPO)},
            )
            # 1) Unpublished DRYRUN finding -> MUST be superseded on same-head re-review
            db.upsert_finding(c, src_id, REPO, PR, HEAD, f"{REPO}#{PR}:prd.md:dry-1",
                              "dry 1", "{}", "prd.md", "10", "medium", "medium", "posted")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE fp=?", (f"{REPO}#{PR}:prd.md:dry-1",))
            # 2) Real posted GitHub comment -> MUST stay posted
            db.upsert_finding(c, src_id, REPO, PR, HEAD, f"{REPO}#{PR}:prd.md:real-1",
                              "real 1", "{}", "prd.md", "20", "medium", "medium", "posted")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?",
                      (f"https://github.com/{REPO}/pull/{PR}#issuecomment-123", f"{REPO}#{PR}:prd.md:real-1"))
            # 3) Foreign finding (exists) -> MUST stay posted
            db.upsert_finding(c, src_id, REPO, PR, HEAD, f"{REPO}#{PR}:prd.md:foreign-1",
                              "foreign 1", "{}", "prd.md", "30", "medium", "medium", "posted")
            c.execute("UPDATE findings SET comment_id='exists' WHERE fp=?", (f"{REPO}#{PR}:prd.md:foreign-1",))
            # 4) Dismissed DRYRUN decision -> MUST stay dismissed
            db.upsert_finding(c, src_id, REPO, PR, HEAD, f"{REPO}#{PR}:prd.md:dismissed-1",
                              "dismissed 1", "{}", "prd.md", "40", "medium", "medium", "dismissed")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE fp=?", (f"{REPO}#{PR}:prd.md:dismissed-1",))

            info = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD,
                    "title": "Doc PR", "url": f"https://github.com/{REPO}/pull/{PR}",
                    "author": {"login": "writer"}, "assignees": [], "baseRefName": "main", "headRefName": "feat/doc"}
            with patch.object(ghclient, "pr_view", return_value=info):
                new_id = router.create_rereview(c, src_id, "codex")
            self.assertIsNotNone(new_id)

            rows = {r["fp"].split(":")[-1]: r["status"]
                    for r in c.execute("SELECT fp, status FROM findings WHERE pr_number=?", (PR,))}
            self.assertEqual(rows["dry-1"], "superseded")
            self.assertEqual(rows["real-1"], "posted")
            self.assertEqual(rows["foreign-1"], "posted")
            self.assertEqual(rows["dismissed-1"], "dismissed")
            # Re-finding the superseded DRYRUN fp does not look like a previously posted repeat.
            prev = db.revalidate_finding(c, new_id, REPO, PR, HEAD, f"{REPO}#{PR}:prd.md:dry-1",
                                         "dry 1", "{}", "prd.md", "10", "medium", "medium")
            self.assertEqual(prev, "superseded")

    def test_doc_profile_renders_compact_bullet_format(self):
        detail1 = json.dumps({
            "problem": "요구사항 토픽 2개가 배정표에 없습니다.",
            "evidence": "PRD P-NOTI-024는 4개 푸시를 지정하지만 배정표에 누락됨.",
            "fix": "배정표에 토픽 행을 추가하세요.",
            "impact": "검증자가 기대값을 판정할 수 없습니다.",
            "required_decision": "PO·BE가 토픽 식별자를 확정해야 합니다.",
        }, ensure_ascii=False)
        detail2 = json.dumps({
            "problem": "비목표 경로가 시나리오에 포함됐습니다.",
            "fix": "시나리오에서 찜 경로를 제거하세요.",
            "required_decision": "후속 과제 유지 여부를 PO가 확정해야 합니다.",
        }, ensure_ascii=False)
        with db.connect() as c:
            card_id = db.upsert_card(
                c, f"pr-auto-review:{REPO}#{PR}:review:{HEAD}", "review",
                REPO, PR, "commented", HEAD,
                payload={"author": "jejette", "review_policy": profiles.policy_for_repo(REPO)},
            )
            db.upsert_finding(c, card_id, REPO, PR, HEAD, f"{REPO}#{PR}:docs/a.feature:r1",
                              "토픽 누락", detail1, "docs/a.feature", "88-93", "medium", "medium", "posted")
            db.upsert_finding(c, card_id, REPO, PR, HEAD, f"{REPO}#{PR}:docs/b.feature:r2",
                              "비목표 포함", detail2, "docs/b.feature", "95", "medium", "medium", "posted")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE card_id=?", (card_id,))
            card = c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
            posted_bodies = []
            with (patch.object(ghclient, "list_review_comments", return_value=[]),
                  patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b: posted_bodies.append(b) or f"https://github.com/{REPO}/pull/{PR}#issuecomment-999")):
                self.assertTrue(commenter.publish_dryrun(c, card))
        self.assertEqual(len(posted_bodies), 1)
        body = posted_bodies[0]
        self.assertIn(f"`{HEAD[:10]}`", body)
        self.assertIn("1. **[확인] 토픽 누락**", body)
        self.assertIn("2. **[확인] 비목표 포함**", body)
        self.assertIn(f"https://github.com/{REPO}/blob/{HEAD}/docs/a.feature#L88-L93", body)
        for field in ("- **문제**:", "- **근거**:", "- **제안**:", "- **영향**:", "- **결정 필요**:"):
            self.assertIn(field, body)
        self.assertIn(f"<!-- hermes:fp={REPO}#{PR}:docs/a.feature:r1 -->", body)
        self.assertNotIn("```", body)

    def test_commented_review_rereview_defaults_to_dryrun_and_clears_after_publish(self):
        code_repo = "zigbang/ceo-client"
        code_pr = 1299
        info = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD,
                "title": "Code PR", "url": f"https://github.com/{code_repo}/pull/{code_pr}",
                "author": {"login": "dev"}, "assignees": [], "baseRefName": "main", "headRefName": "feat/code"}
        with db.connect() as c:
            src_id = db.upsert_card(
                c, f"pr-auto-review:{code_repo}#{code_pr}:review:{HEAD}", "review",
                code_repo, code_pr, "commented", HEAD,
                payload={"review_policy": profiles.policy_for_repo(code_repo)},
            )
            with patch.object(ghclient, "pr_view", return_value=info):
                new_id = router.create_rereview(c, src_id, "codex")
            self.assertIsNotNone(new_id)
            new_card = c.execute("SELECT * FROM cards WHERE id=?", (new_id,)).fetchone()
            self.assertEqual(profiles.policy_from_card(new_card)["comment_policy"], "dry_run")

            # Simulate commenter.process on the re-review card -> saves DRYRUN, does NOT auto-post
            db.upsert_finding(
                c, new_id, code_repo, code_pr, HEAD, f"{code_repo}#{code_pr}:src/a.ts:bug-1",
                "버그 발견", json.dumps({"problem": "문제", "fix": "수정", "severity": "blocking"}, ensure_ascii=False),
                "src/a.ts", "10", "high", "high", "confirmed",
            )
            with (patch.object(ghclient, "pr_view", return_value=info),
                  patch.object(ghclient, "my_login", return_value="reviewer"),
                  patch.object(ghclient, "list_review_comments", return_value=[]),
                  patch.object(ghclient, "pr_comment", side_effect=AssertionError("must not auto-post"))):
                commenter.process(c, new_card)

            self.assertEqual(db.dryrun_findings_for_card(c, new_id), 1)
            refreshed = c.execute("SELECT * FROM cards WHERE id=?", (new_id,)).fetchone()
            # Manual publish_dryrun posts to GitHub and clears dryrun_pending to 0
            posted = []
            with (patch.object(ghclient, "pr_view", return_value=info),
                  patch.object(ghclient, "my_login", return_value="reviewer"),
                  patch.object(ghclient, "list_review_comments", return_value=[]),
                  patch.object(ghclient, "pr_comment",
                               side_effect=lambda r, p, b: posted.append(b) or f"https://github.com/{code_repo}/pull/{code_pr}#issuecomment-777")):
                self.assertTrue(commenter.publish_dryrun(c, refreshed))
            self.assertEqual(len(posted), 1)
            self.assertEqual(db.dryrun_findings_for_card(c, new_id), 0)

    def test_commented_rereview_preserves_silent_and_non_commented_keeps_global(self):
        silent_repo = "zigbang/silent-repo"
        code_repo = "zigbang/ceo-client"
        with patch.dict(config.CFG["repo_profiles"], {silent_repo: {"comment_policy": "silent"}}, clear=False):
            with db.connect() as c:
                # 1) silent repo + commented review -> stays silent
                s_id = db.upsert_card(
                    c, f"pr-auto-review:{silent_repo}#1:review:{HEAD}", "review",
                    silent_repo, 1, "commented", HEAD,
                )
                info_s = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD,
                          "title": "S", "url": f"https://github.com/{silent_repo}/pull/1",
                          "author": {"login": "dev"}, "assignees": [], "baseRefName": "main", "headRefName": "s"}
                with patch.object(ghclient, "pr_view", return_value=info_s):
                    new_s = router.create_rereview(c, s_id, "codex")
                row_s = c.execute("SELECT * FROM cards WHERE id=?", (new_s,)).fetchone()
                self.assertEqual(profiles.policy_from_card(row_s)["comment_policy"], "silent")

                # 2) approve_blocked / lgtm / done re-reviews keep global comment_policy
                for pr_num, kind, status in ((10, "approve", "approve_blocked"), (11, "review", "lgtm"), (12, "review", "done")):
                    cid = db.upsert_card(
                        c, f"pr-auto-review:{code_repo}#{pr_num}:{kind}:{HEAD}", kind,
                        code_repo, pr_num, status, HEAD,
                    )
                    info_c = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD,
                              "title": "C", "url": f"https://github.com/{code_repo}/pull/{pr_num}",
                              "author": {"login": "dev"}, "assignees": [], "baseRefName": "main", "headRefName": "c"}
                    with patch.object(ghclient, "pr_view", return_value=info_c):
                        nid = router.create_rereview(c, cid, "codex")
                    row_c = c.execute("SELECT * FROM cards WHERE id=?", (nid,)).fetchone()
                    self.assertEqual(
                        profiles.policy_from_card(row_c)["comment_policy"], "global",
                        msg=f"{kind}/{status} should keep global comment_policy",
                    )


if __name__ == "__main__":
    unittest.main()
