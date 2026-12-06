"""Tests for same-head DRYRUN superseding on re-review and compact doc-profile comments."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import commenter, config, db, doc_planner, ghclient, profiles, prompt_tpl, router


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

    def test_doc_profile_renders_option_a_format_and_feedback_schema_marker(self):
        detail1 = json.dumps({
            "category": "cross-doc-drift",
            "problem": "요구사항 토픽 2개가 배정표에 없습니다.",
            "evidence": "PRD P-NOTI-024는 4개 푸시를 지정하지만 배정표에 누락됨.",
            "fix": "배정표에 토픽 행을 추가하세요.",
            "impact": "검증자가 기대값을 판정할 수 없습니다.",
            "required_decision": "PO·BE가 토픽 식별자를 확정해야 합니다.",
            "related": [{"file": "docs/prd.md", "line": "90-96"}],
        }, ensure_ascii=False)
        detail2 = json.dumps({
            "category": "missing-contract",
            "problem": "비목표 경로가 시나리오에 포함됐습니다.",
            "fix": "시나리오에서 찜 경로를 제거하세요.",
            "required_decision": "후속 과제 유지 여부를 PO가 확정해야 합니다.",
        }, ensure_ascii=False)
        detail3 = json.dumps({
            "category": "ambiguity",
            "problem": "토글 기본값이 비어 있습니다.",
            "evidence": "PRD §3.1에 기본값 미기재.",
            "fix": "기본값 ON/OFF를 명시하세요.",
        }, ensure_ascii=False)
        plan = {
            "review_mode": "artifact_consistency",
            "image_present": True,
            "binary_present": False,
            "changed_files": ["docs/a.feature", "docs/b.feature", "docs/c.feature", "docs/prd.md"],
        }
        with db.connect() as c:
            card_id = db.upsert_card(
                c, f"pr-auto-review:{REPO}#{PR}:review:{HEAD}", "review",
                REPO, PR, "commented", HEAD,
                payload={"author": "jejette", "intro": "PRD와 Feature 간 정합성을 중심으로 검토했습니다.",
                         "doc_review_plan": plan, "review_policy": profiles.policy_for_repo(REPO)},
            )
            db.upsert_finding(c, card_id, REPO, PR, HEAD, f"{REPO}#{PR}:docs/a.feature:r1",
                              "토픽 누락 | 배정표 불일치", detail1, "docs/a.feature", "88-93", "blocking", "high", "posted")
            db.upsert_finding(c, card_id, REPO, PR, HEAD, f"{REPO}#{PR}:docs/b.feature:r2",
                              "비목표 포함", detail2, "docs/b.feature", "95", "should-fix", "high", "posted")
            db.upsert_finding(c, card_id, REPO, PR, HEAD, f"{REPO}#{PR}:docs/c.feature:r3",
                              "기본값 누락", detail3, "docs/c.feature", "12", "medium", "medium", "posted")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE card_id=?", (card_id,))
            card = c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
            posted_bodies = []
            with (patch.object(ghclient, "list_review_comments", return_value=[]),
                  patch.object(ghclient, "my_login", return_value="bot-reviewer"),
                  patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b: posted_bodies.append(b) or f"https://github.com/{REPO}/pull/{PR}#issuecomment-999")):
                self.assertTrue(commenter.publish_dryrun(c, card))
        self.assertEqual(len(posted_bodies), 1)
        body = posted_bodies[0]
        # M6: summary counts computed from severity (1 blocking + 2 should-fix/legacy-medium)
        self.assertIn(f"`{HEAD[:10]}` 기준 문서 리뷰 결과 3건 — 🔴 필수 결정 1 · 🟡 권장 보완 2", body)
        self.assertIn("PRD와 Feature 간 정합성을 중심으로 검토했습니다.", body)
        # S7 + M5: 3+ findings -> 4-column summary table without location col, pipe sanitized to fullwidth
        self.assertIn("| # | 구분 | 유형 | 핵심 이슈 |", body)
        self.assertIn("토픽 누락 ｜ 배정표 불일치", body)
        # M2 + S1: full-line bold header + 📍 next line + ↔ related link
        self.assertIn("**1. 🔴 [필수 결정 · 문서 간 불일치] 토픽 누락 | 배정표 불일치**", body)
        self.assertIn(f"📍 [`a.feature:88-93`](https://github.com/{REPO}/blob/{HEAD}/docs/a.feature#L88-L93) ↔ [`prd.md:90-96`](https://github.com/{REPO}/blob/{HEAD}/docs/prd.md#L90-L96)", body)
        self.assertIn("**2. 🟡 [권장 보완 · 계약 누락] 비목표 포함**", body)
        # M7: blocking shows 결정, should-fix shows 수정 visibly; secondary inside <details>
        self.assertIn("- **결정**: PO·BE가 토픽 식별자를 확정해야 합니다.", body)
        self.assertIn("- **수정 방향**: 배정표에 토픽 행을 추가하세요.", body)
        self.assertIn("- **수정**: 시나리오에서 찜 경로를 제거하세요.", body)
        # M1 + M9: standalone <details> / <summary> with blank lines and marker right after </details>
        self.assertIn("\n<details>\n<summary>근거·영향·수정 방향 보기</summary>\n\n", body)
        self.assertIn(f"\n</details>\n<!-- hermes:fp={REPO}#{PR}:docs/a.feature:r1 -->", body)
        # S3 + S4 + hidden feedback schema marker (NO visible "도움이 되었나요?" footer)
        self.assertIn("검토 범위: 문서 간 정합성 · 이미지·Figma·외부 링크 내용은 보지 않았습니다.", body)
        self.assertIn("반영하지 않을 항목은 번호와 제목을 적고", body)
        self.assertIn('<!-- hermes:feedback-schema reviewer="bot-reviewer"', body)
        self.assertNotIn("도움이 되었나요?", body)
        self.assertNotIn("```", body)
        # M2 + S6: parse_findings roundtrip recovers clean Korean titles (not rule slugs)
        parsed = ghclient.parse_findings(body)
        self.assertEqual([t for _, t, _, _ in parsed], ["토픽 누락 | 배정표 불일치", "비목표 포함", "기본값 누락"])

    def test_doc_format_edge_cases_sanitization_links_and_sticky_related(self):
        # M4: <cross-artifact> -> plain text (no 404 blob URL); §3.1 -> no false #L3 anchor
        self.assertEqual(commenter._github_loc_link(REPO, HEAD, "<cross-artifact>", "PRD §2"), "교차 문서 (PRD §2)")
        sec_link = commenter._github_loc_link(REPO, HEAD, "docs/prd.md", "§3.1")
        self.assertIn(f"https://github.com/{REPO}/blob/{HEAD}/docs/prd.md)", sec_link)
        self.assertNotIn("#L3", sec_link)
        # 2 findings omit summary table (S7); M3 strips </details>, <summary>, hermes:fp=
        f1 = {
            "fp": f"{REPO}#{PR}:<cross-artifact>:inj",
            "title": "주입 </details> 테스트",
            "file": "<cross-artifact>",
            "line": "§2",
            "severity": "blocking",
            "body": json.dumps({
                "problem": "문제 <!-- hermes:fp=fake --> 내용",
                "evidence": "근거 </details><summary>위조</summary> 텍스트",
                "required_decision": "결정 필요",
            }, ensure_ascii=False),
        }
        f2 = {
            "fp": f"{REPO}#{PR}:docs/empty.md:empty",
            "title": "빈 바디 호환",
            "file": "docs/empty.md",
            "line": "",
            "severity": None,
            "body": "{}",
        }
        body = commenter.render_doc_bundle("jejette", [f1, f2], repo=REPO, head_sha=HEAD, reviewer_login="bot")
        self.assertNotIn("| # | 구분 |", body)
        self.assertNotIn("hermes:fp=fake", body)
        self.assertNotIn("<summary>위조</summary>", body)
        self.assertIn("📍 교차 문서 (§2)", body)
        self.assertIn("**2. 🟡 [권장 보완] 빈 바디 호환**", body)
        # S1 / F14: adding `related` in body preserves sticky dismissed decision in db.revalidate_finding
        with db.connect() as c:
            cid = db.upsert_card(c, f"pr-auto-review:{REPO}#{PR}:review:{HEAD}", "review", REPO, PR, "commented", HEAD)
            base_body = json.dumps({"problem": "p", "fix": "f"}, ensure_ascii=False)
            db.upsert_finding(c, cid, REPO, PR, HEAD, f"{REPO}#{PR}:docs/a.md:stick",
                              "t", base_body, "docs/a.md", "10", "blocking", "high", "dismissed")
            c.execute("UPDATE findings SET decision_head=? WHERE fp=?", (HEAD, f"{REPO}#{PR}:docs/a.md:stick"))
            with_rel = json.dumps({"problem": "p", "fix": "f", "related": [{"file": "docs/b.md", "line": "20"}]}, ensure_ascii=False)
            prev = db.revalidate_finding(c, cid, REPO, PR, HEAD, f"{REPO}#{PR}:docs/a.md:stick",
                                         "t", with_rel, "docs/a.md", "10", "blocking", "high")
            self.assertEqual(prev, "sticky")
            st = c.execute("SELECT status FROM findings WHERE fp=?", (f"{REPO}#{PR}:docs/a.md:stick",)).fetchone()["status"]
            self.assertEqual(st, "dismissed")

    def test_doc_verify_context_and_prompt_placeholders(self):
        epic_dir = Path(self.tmp.name, "epics", "E1")
        (epic_dir / "docs").mkdir(parents=True)
        (epic_dir / "artifacts").mkdir(parents=True)
        (epic_dir / "docs" / "prd.md").write_text("# PRD\n비목표: 찜 알림 제외\n", encoding="utf-8")
        (epic_dir / "artifacts" / "a.feature").write_text("Scenario: 찜 알림\n", encoding="utf-8")
        ctx = doc_planner.build_verify_context(
            self.tmp.name,
            {"epic_roots": ["epics/E1"]},
            primary_file="epics/E1/artifacts/a.feature",
            related=[{"file": "epics/E1/docs/prd.md", "line": "2"}, {"file": "../etc/passwd", "line": "1"}],
        )
        self.assertIn("비목표: 찜 알림 제외", ctx)
        self.assertIn("Scenario: 찜 알림", ctx)
        self.assertNotIn("passwd", ctx)
        rendered = prompt_tpl.render(
            "doc_verify.md",
            REPO=REPO, PR=PR, HEAD=HEAD, FILE="epics/E1/artifacts/a.feature", LINE="1",
            TITLE="t", CATEGORY="cross-doc-drift", PROBLEM="p", EVIDENCE="e", IMPACT="i",
            REQUIRED_DECISION="d", FIX="f", DIFF="diff", DOC_CONTEXT=ctx, CONVERSATION="conv",
        )
        self.assertNotIn("{EVIDENCE}", rendered)
        self.assertNotIn("{DOC_CONTEXT}", rendered)
        self.assertIn("Same-epic document context", rendered)
        self.assertIn("비목표: 찜 알림 제외", rendered)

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
