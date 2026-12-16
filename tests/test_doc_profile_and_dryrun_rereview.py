"""Tests for same-head DRYRUN superseding on re-review and compact doc-profile comments."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src import (
    approver, commenter, config, dashboard, db, doc_planner, engines, ghclient,
    ledger, prdiff, profiles, prompt_tpl, reviewer, router, verifier, worktree,
)


HEAD = "a" * 40
REPO = "zigbang/product-hub"
PR = 5416


class DocProfileAndDryrunRereviewTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(ghclient, "_run", side_effect=ghclient.GhError("offline fixture")))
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
            pr_open = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD,
                       "author": {"login": "jejette"}, "assignees": []}
            with (patch.object(ghclient, "pr_view", return_value=pr_open),
                  patch.object(ghclient, "list_review_comments_strict", return_value=[]),
                  patch.object(ghclient, "my_login", return_value="bot-reviewer"),
                  patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b: posted_bodies.append(b) or f"https://github.com/{REPO}/pull/{PR}#issuecomment-999")):
                self.assertTrue(commenter.publish_dryrun(c, card))
        self.assertEqual(len(posted_bodies), 1)
        body = posted_bodies[0]
        # M6 + review-purpose guide + counts computed from severity (1 blocking + 2 should-fix/legacy-medium)
        self.assertIn(f"`{HEAD[:10]}` 기준 **자동 문서 리뷰**입니다.", body)
        self.assertIn("구현·테스트 결과가 달라질 수 있는 지점만 점검", body)
        self.assertIn("검토 결과 **3건** — 🔴 **필수 결정 1** · 🟡 **권장 보완 2** · PRD와 Feature 간 정합성을 중심으로 검토했습니다.", body)
        # Summary table: 4 columns, bold title + problem summary, pipe sanitized to fullwidth
        self.assertIn("| # | 구분 | 유형 | 핵심 이슈 |", body)
        self.assertIn("**토픽 누락 ｜ 배정표 불일치** — 요구사항 토픽 2개가 배정표에 없습니다.", body)
        # Per-item collapsible <details><summary> without repeating [grade · category] from table
        self.assertIn("<details>\n<summary>1. 🔴 토픽 누락 | 배정표 불일치 — 상세 보기</summary>\n\n", body)
        self.assertIn(f"📍 [`a.feature:88-93`](https://github.com/{REPO}/blob/{HEAD}/docs/a.feature#L88-L93) ↔ [`prd.md:90-96`](https://github.com/{REPO}/blob/{HEAD}/docs/prd.md#L90-L96)", body)
        self.assertIn("<summary>2. 🟡 비목표 포함 — 상세 보기</summary>", body)
        # Problem already shown in full in the summary table is NOT repeated verbatim inside <details>
        self.assertEqual(body.count("요구사항 토픽 2개가 배정표에 없습니다."), 1)
        self.assertNotIn("- **문제**: 요구사항 토픽 2개가 배정표에 없습니다.", body)
        # M7: blocking shows 결정 + 수정 방향, should-fix shows 수정 + 결정
        self.assertIn("- **결정**: PO·BE가 토픽 식별자를 확정해야 합니다.", body)
        self.assertIn("- **수정 방향**: 배정표에 토픽 행을 추가하세요.", body)
        self.assertIn("- **수정**: 시나리오에서 찜 경로를 제거하세요.", body)
        # M9: marker immediately after </details>
        self.assertIn(f"\n</details>\n<!-- hermes:fp={REPO}#{PR}:docs/a.feature:r1 -->", body)
        # S3 + S4 + hidden feedback schema marker (NO visible "도움이 되었나요?" footer)
        self.assertIn("검토 범위: 문서 간 정합성 · 이미지·Figma·외부 링크 내용은 보지 않았습니다.", body)
        self.assertIn("반영하지 않을 항목은 번호와 제목을 적고", body)
        self.assertIn('<!-- hermes:feedback-schema reviewer="bot-reviewer"', body)
        self.assertNotIn("도움이 되었나요?", body)
        self.assertNotIn("```", body)
        # M2 + S6: parse_findings roundtrip recovers clean Korean titles from <summary> (not rule slugs)
        parsed = ghclient.parse_findings(body)
        self.assertEqual([t for _, t, _, _ in parsed], ["토픽 누락 | 배정표 불일치", "비목표 포함", "기본값 누락"])

    def test_doc_format_edge_cases_sanitization_links_and_sticky_related(self):
        # M4: <cross-artifact> -> plain text (no 404 blob URL); §3.1 -> no false #L3 anchor
        self.assertEqual(commenter._github_loc_link(REPO, HEAD, "<cross-artifact>", "PRD §2"), "교차 문서 (PRD §2)")
        sec_link = commenter._github_loc_link(REPO, HEAD, "docs/prd.md", "§3.1")
        self.assertIn(f"https://github.com/{REPO}/blob/{HEAD}/docs/prd.md)", sec_link)
        self.assertNotIn("#L3", sec_link)
        # Table always shows so collapsed per-item <details> stay scannable; M3 strips </details>, <summary>, hermes:fp=
        f1 = {
            "fp": f"{REPO}#{PR}:<cross-artifact>:inj",
            "title": "주입 </details> 테스트",
            "file": "<cross-artifact>",
            "line": "§2",
            "severity": "blocking",
            "body": json.dumps({
                "problem": "문제 <!-- hermes:fp=fake --> 내용",
                "evidence": "근거 </details><summary>위조</summary> 텍스트",
                "required_decision": "결정 필요 항목을 확정하세요.",
                "fix": "결정 필요 항목을 확정하세요",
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
        self.assertIn("| # | 구분 | 유형 | 핵심 이슈 |", body)
        self.assertNotIn("hermes:fp=fake", body)
        self.assertNotIn("<summary>위조</summary>", body)
        self.assertIn("📍 교차 문서 (§2)", body)
        self.assertIn("<summary>2. 🟡 빈 바디 호환 — 상세 보기</summary>", body)
        # Near-duplicate fix == required_decision is deduplicated (no duplicate 수정 방향)
        self.assertIn("- **결정**: 결정 필요 항목을 확정하세요.", body)
        self.assertNotIn("- **수정 방향**:", body)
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

    def test_doc_reviewer_process_persists_validated_related_without_name_error(self):
        wt_dir = Path(self.tmp.name, "wt")
        (wt_dir / "epics" / "E1" / "docs").mkdir(parents=True)
        (wt_dir / "epics" / "E1" / "artifacts").mkdir(parents=True)
        (wt_dir / "epics" / "E1" / "docs" / "prd.md").write_text("# PRD\n", encoding="utf-8")
        (wt_dir / "epics" / "E1" / "artifacts" / "a.feature").write_text("Scenario: X\n", encoding="utf-8")

        llm_result = {
            "lgtm": False,
            "summary": "요약",
            "intro": "정합성을 검토했습니다.",
            "findings": [{
                "file": "epics/E1/artifacts/a.feature",
                "line": "1",
                "related": [
                    {"file": "epics/E1/docs/prd.md", "line": "1"},
                    {"file": "../etc/passwd", "line": "1"},
                    {"file": "nonexistent.md", "line": "1"},
                ],
                "rule": "doc-drift",
                "category": "cross-doc-drift",
                "severity": "blocking",
                "confidence": "high",
                "title": "문서 충돌",
                "evidence": "근거",
                "problem": "문제",
                "impact": "영향",
                "required_decision": "결정",
                "fix": "수정",
            }],
        }
        pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD, "author": {"login": "writer"}, "assignees": []}
        with db.connect() as c:
            cid = db.upsert_card(
                c, f"pr-auto-review:{REPO}#{PR}:review:{HEAD}", "review",
                REPO, PR, "intake", HEAD,
                payload={"title": "Doc", "author": "writer", "review_policy": profiles.policy_for_repo(REPO)},
            )
            db.set_engine(c, cid, "codex")
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            with (patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "pr_author_identity", return_value={"login": "writer", "assignees": []}),
                  patch.object(ghclient, "collect_author_replies", return_value=[]),
                  patch.object(ghclient, "pr_conversation", return_value=""),
                  patch.object(ghclient, "pr_changed_files", return_value=["epics/E1/artifacts/a.feature"]),
                  patch.object(prdiff, "fetch", return_value="diff --git a/epics/E1/artifacts/a.feature b/epics/E1/artifacts/a.feature\n+Scenario: X\n"),
                  patch.object(worktree, "make_worktree", return_value=str(wt_dir)),
                  patch.object(worktree, "remove_worktree", side_effect=lambda _r, p: __import__("shutil").rmtree(p, ignore_errors=True)),
                  patch.object(engines, "stamp", return_value={"model": "gpt-6.2-sol", "effort": ""}),
                  patch.object(engines, "run_json", return_value=llm_result)):
                reviewer.process(c, card)
            row = c.execute("SELECT body FROM findings WHERE card_id=?", (cid,)).fetchone()
            self.assertIsNotNone(row)
            body = json.loads(row["body"])
            self.assertEqual(body.get("related"), [{"file": "epics/E1/docs/prd.md", "line": "1"}])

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
                  patch.object(ghclient, "list_review_comments_strict", return_value=[]),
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

    def test_m1_dryrun_silent_preserve_published_url_and_self_heal_my_marker(self):
        code_repo = "zigbang/ceo-client"
        code_pr = 901
        orig_url = f"https://github.com/{code_repo}/pull/{code_pr}#issuecomment-100"
        fp_mine = f"{code_repo}#{code_pr}:src/a.ts:own-rule"
        fp_new = f"{code_repo}#{code_pr}:src/b.ts:new-rule"
        with db.connect() as c:
            cid = db.upsert_card(
                c, f"pr-auto-review:{code_repo}#{code_pr}:review:{HEAD}", "review",
                code_repo, code_pr, "commenting", HEAD,
                payload={"force_post": True, "review_policy": {"profile_type": "code", "comment_policy": "dry_run"}},
            )
            db.upsert_finding(c, cid, code_repo, code_pr, HEAD, fp_mine, "기존 지적",
                              json.dumps({"problem": "p", "fix": "f"}), "src/a.ts", "10", "blocking", "high", "confirmed")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (orig_url, fp_mine))
            db.upsert_finding(c, cid, code_repo, code_pr, HEAD, fp_new, "신규 지적",
                              json.dumps({"problem": "p2", "fix": "f2"}), "src/b.ts", "20", "blocking", "high", "confirmed")
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            with (patch.object(reviewer, "refresh_author_decisions"),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "pr_view", return_value={"author": {"login": "dev"}, "assignees": []}),
                  patch.object(ghclient, "list_review_comments", return_value=[])):
                commenter.process(c, card)
            r_mine = c.execute("SELECT status, comment_id FROM findings WHERE fp=?", (fp_mine,)).fetchone()
            r_new = c.execute("SELECT status, comment_id FROM findings WHERE fp=?", (fp_new,)).fetchone()
            # M1: DRYRUN must NEVER overwrite an already-published URL; only new row gets DRYRUN
            self.assertEqual(r_mine["comment_id"], orig_url)
            self.assertEqual(r_mine["status"], "unresolved")
            self.assertEqual(r_new["comment_id"], "DRYRUN")

            # M1-3: polluted DRYRUN row whose marker appears in my own comment self-heals to original URL (not 'exists')
            c.execute("UPDATE findings SET status='posted', comment_id='DRYRUN' WHERE fp=?", (fp_mine,))
            existing_com = [{
                "id": 100, "login": "bot-me", "html_url": orig_url,
                "body": f"기존 본문\n<!-- hermes:fp={fp_mine} -->",
            }]
            posted = []
            card2 = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            with (patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=existing_com),
                  patch.object(ghclient, "pr_comment",
                               side_effect=lambda r, p, b: posted.append(b) or f"https://github.com/{code_repo}/pull/{code_pr}#issuecomment-200")):
                self.assertTrue(commenter.publish_dryrun(c, card2))
            healed = c.execute("SELECT comment_id FROM findings WHERE fp=?", (fp_mine,)).fetchone()
            self.assertEqual(healed["comment_id"], orig_url)
            self.assertEqual(len(posted), 1)

    def test_m2_m3_doc_blocking_level_backfill_and_u_count(self):
        with db.connect() as c:
            cid = db.upsert_card(
                c, f"pr-auto-review:{REPO}#{PR}:review:{HEAD}", "review", REPO, PR, "commented", HEAD,
                payload={"review_policy": profiles.policy_for_repo(REPO)},
            )
            rows_spec = [
                ("b-posted", "blocking", "posted", f"https://github.com/{REPO}/pull/{PR}#issuecomment-1"),
                ("b-unres", "blocking", "unresolved", f"https://github.com/{REPO}/pull/{PR}#issuecomment-2"),
                ("s-posted", "should-fix", "posted", f"https://github.com/{REPO}/pull/{PR}#issuecomment-3"),
                ("b-dryrun", "blocking", "posted", "DRYRUN"),
                ("b-foreign", "blocking", "posted", "exists"),
                ("b-pending", "blocking", "dismiss_pending", f"https://github.com/{REPO}/pull/{PR}#issuecomment-4"),
                ("b-resolved", "blocking", "resolved", f"https://github.com/{REPO}/pull/{PR}#issuecomment-5"),
            ]
            for slug, sev, st, cid_val in rows_spec:
                fp = f"{REPO}#{PR}:docs/a.md:{slug}"
                db.upsert_finding(c, cid, REPO, PR, HEAD, fp, slug, "{}", "docs/a.md", "1", sev, "high", st)
                c.execute("UPDATE findings SET comment_id=?, blocking_level=NULL WHERE fp=?", (cid_val, fp))
            db._backfill_doc_blocking_levels(c)
            sf_bl = c.execute("SELECT blocking_level FROM findings WHERE fp=?", (f"{REPO}#{PR}:docs/a.md:s-posted",)).fetchone()["blocking_level"]
            blk_bl = c.execute("SELECT blocking_level FROM findings WHERE fp=?", (f"{REPO}#{PR}:docs/a.md:b-posted",)).fetchone()["blocking_level"]
            self.assertEqual(sf_bl, "non_blocking")
            self.assertEqual(blk_bl, "blocking")
            # M3: U counts ONLY my posted/confirmed/unresolved blocking rows (b-posted + b-unres = 2)
            self.assertEqual(db.open_my_blocking_count(c, REPO, PR), 2)
            self.assertEqual(
                {r["title"] for r in db.open_my_blocking_findings(c, REPO, PR)},
                {"b-posted", "b-unres"},
            )

    def test_m4_same_head_doc_closure_skipped_and_should_fix_f2_parity(self):
        replies = [{"id": "body:pr", "source": "body", "author": "writer", "created_at": "", "url": "", "body": "PR body"}]
        digest = ghclient.replies_digest(replies)
        with db.connect() as c:
            c1 = db.upsert_card(c, f"pr-auto-review:{REPO}#{PR}:review:{HEAD}", "review", REPO, PR, "commented", HEAD,
                                payload={"review_policy": profiles.policy_for_repo(REPO)})
            c2 = db.upsert_card(c, f"pr-auto-review:{REPO}#{PR}:review:{HEAD}:rereview:{c1}", "review", REPO, PR, "reviewing", HEAD,
                                payload={"review_policy": profiles.policy_for_repo(REPO)})
            fp_b = f"{REPO}#{PR}:docs/prd.md:blk"
            fp_s = f"{REPO}#{PR}:docs/prd.md:sf"
            db.upsert_finding(c, c1, REPO, PR, HEAD, fp_b, "차단", "{}", "docs/prd.md", "1",
                              "blocking", "high", "posted", blocking_level="blocking")
            db.upsert_finding(c, c1, REPO, PR, HEAD, fp_s, "권장", "{}", "docs/prd.md", "2",
                              "should-fix", "high", "posted", blocking_level="non_blocking")
            url = f"https://github.com/{REPO}/pull/{PR}#issuecomment-10"
            c.execute("UPDATE findings SET comment_id=?, last_judged_head=?, last_seen_reply=? WHERE repo=? AND pr_number=?",
                      (url, HEAD, digest, REPO, PR))
            card2 = c.execute("SELECT * FROM cards WHERE id=?", (c2,)).fetchone()
            priors = db.prior_open_findings(c, REPO, PR, c2)
            with patch.object(engines, "run_json", side_effect=AssertionError("closure LLM must be skipped on same head + same replies")):
                judged = reviewer._run_closure(
                    c, card2, priors, "diff", "codex", None, profiles.policy_for_repo(REPO),
                    {"login": "writer", "assignees": []}, replies,
                )
            self.assertEqual(judged, set())

            # New reply triggers closure for both blocking and non-blocking (F2 parity)
            new_replies = replies + [{"id": "issue:99", "source": "issue", "author": "writer", "created_at": "2026-12-06T12:00:00Z", "url": "", "body": "수정했습니다"}]
            calls = []
            with patch.object(engines, "run_json",
                              side_effect=lambda *a, **kw: calls.append(1) or {"status": "unresolved", "evidence": ""}):
                judged2 = reviewer._run_closure(
                    c, card2, priors, "diff", "codex", None, profiles.policy_for_repo(REPO),
                    {"login": "writer", "assignees": []}, new_replies,
                )
            self.assertEqual(len(calls), 2)
            self.assertEqual(judged2, {fp_b, fp_s})

    def test_m5_m9_doc_slot_selection_priority_open_fp_filter_and_new_commit_exception(self):
        def mk(rule, sev="blocking", file="docs/a.md", related=None, evidence=""):
            return {
                "file": file, "line": "1", "rule": rule, "severity": sev, "confidence": "high",
                "title": rule, "problem": "p", "fix": "f", "evidence": evidence,
                "_validated_related": related or [],
            }
        # 1) Open published fp filtered out; blocking prioritized ahead of should-fix; should-fix <= 2; total <= remaining
        open_fps = {f"{REPO}#{PR}:docs/a.md:already-open"}
        raw = [
            mk("already-open", "blocking"),
            mk("sf1", "should-fix"), mk("sf2", "should-fix"), mk("sf3", "should-fix"),
            mk("b1", "blocking"), mk("b2", "blocking"), mk("b3", "blocking"),
        ]
        picked = reviewer._select_doc_findings(
            raw, repo=REPO, pr=PR, open_my_fps=open_fps,
            remaining=5, should_fix_budget=2, extra_blocking_slots=0, changed_since_pub=None,
        )
        self.assertEqual([f["rule"] for f in picked], ["b1", "b2", "b3", "sf1", "sf2"])

        # 2) New-commit exception: U=6 -> remaining=0, extra_blocking=2; primary/related/evidence touch passes, cross-artifact without path fails
        exc_raw = [
            mk("untouched", "blocking", file="docs/other.md", evidence="docs/other.md:10"),
            mk("cross-empty", "blocking", file="<cross-artifact>", evidence="no path"),
            mk("touch-primary", "blocking", file="docs/prd.md"),
            mk("touch-related", "blocking", file="docs/feat.feature", related=[{"file": "docs/prd.md", "line": "5"}]),
            mk("touch-third", "blocking", file="docs/prd.md"),
            mk("touch-sf", "should-fix", file="docs/prd.md"),
        ]
        exc_picked = reviewer._select_doc_findings(
            exc_raw, repo=REPO, pr=PR, open_my_fps=set(),
            remaining=0, should_fix_budget=0, extra_blocking_slots=2,
            changed_since_pub={"docs/prd.md"},
        )
        self.assertEqual([f["rule"] for f in exc_picked], ["touch-primary", "touch-related"])

        # 3) Force-push fallback (changed_since_pub=None) allows up to 2 blocking
        fb_picked = reviewer._select_doc_findings(
            [mk("x1", "blocking"), mk("x2", "blocking"), mk("x3", "blocking")],
            repo=REPO, pr=PR, open_my_fps=set(),
            remaining=0, should_fix_budget=0, extra_blocking_slots=2,
            changed_since_pub=None,
        )
        self.assertEqual([f["rule"] for f in fb_picked], ["x1", "x2"])

    def test_m11_parse_name_status_z_handles_korean_paths_and_renames(self):
        raw = (
            "M\0epics/PH-2887-직방-알림/docs/prd.md\0"
            "R100\0epics/PH-2887-직방-알림/구버전.md\0epics/PH-2887-직방-알림/신버전.md\0"
            "A\0epics/PH-2887-직방-알림/신규.feature\0"
        )
        parsed = worktree._parse_name_status_z(raw)
        self.assertEqual(parsed, {
            "epics/PH-2887-직방-알림/docs/prd.md",
            "epics/PH-2887-직방-알림/구버전.md",
            "epics/PH-2887-직방-알림/신버전.md",
            "epics/PH-2887-직방-알림/신규.feature",
        })

    def test_m8_m10_m12_s2_top_block_reminder_publish_and_zero_llm_short_circuit(self):
        # 1) M10: Top block formatting (no **...**, no <summary>, no hermes:fp=, carries prior-open sentinel)
        prior_rows = [{
            "fp": f"{REPO}#{PR}:docs/prd.md:old-1",
            "title": "기존 미해결 항목",
            "comment_id": f"https://github.com/{REPO}/pull/{PR}#issuecomment-501",
        }]
        new_row = {
            "fp": f"{REPO}#{PR}:docs/a.feature:new-1",
            "title": "신규 문서 충돌",
            "file": "docs/a.feature",
            "line": "10",
            "severity": "blocking",
            "body": json.dumps({"problem": "신규 문제", "required_decision": "결정 필요", "category": "cross-doc-drift"}, ensure_ascii=False),
        }
        combo = commenter.render_doc_bundle(
            "jejette", [new_row], repo=REPO, head_sha=HEAD, reviewer_login="bot",
            prior_open=prior_rows, pending_decisions=1,
        )
        self.assertIn("> 이전 미해결 🔴 1건", combo)
        self.assertIn("> - 기존 미해결 항목 — [원 댓글](https://github.com/zigbang/product-hub/pull/5416#issuecomment-501)", combo)
        self.assertIn("> - 결정 확인 대기 1건", combo)
        self.assertIn("<!-- hermes:prior-open n=1 -->", combo)
        self.assertNotIn(prior_rows[0]["fp"], combo)
        # ghclient.parse_findings recovers ONLY the new finding with exact title (top block does NOT hijack title)
        parsed = ghclient.parse_findings(combo)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0][1], "신규 문서 충돌")

        # Reminder-only comment is recognized as a bot body (never collected as author reply)
        rem_body = commenter.render_doc_reminder("jejette", prior_rows, repo=REPO, head_sha=HEAD)
        self.assertTrue(ghclient.is_bot_body(rem_body))
        self.assertNotIn(ghclient.FP_MARKER, rem_body)
        self.assertIn("<!-- hermes:prior-open n=1 -->", rem_body)

        # 2) M8 + M12 + S2 + F12: U=6 on same head -> true 0-LLM short-circuit (closure + review both 0 calls)
        head2 = "b" * 40
        empty_digest = ghclient.replies_digest([])
        with db.connect() as c:
            old_c = db.upsert_card(c, f"pr-auto-review:{REPO}#{PR}:review:{HEAD}", "review", REPO, PR, "commented", HEAD,
                                   payload={"review_policy": profiles.policy_for_repo(REPO)})
            for idx in range(6):
                fp = f"{REPO}#{PR}:docs/p{idx}.md:r{idx}"
                db.upsert_finding(c, old_c, REPO, PR, HEAD, fp, f"차단 {idx}", "{}", f"docs/p{idx}.md", "1",
                                  "blocking", "high", "posted", blocking_level="blocking")
                c.execute("UPDATE findings SET comment_id=?, last_judged_head=?, last_seen_reply=? WHERE fp=?",
                          (f"https://github.com/{REPO}/pull/{PR}#issuecomment-{600 + idx}", HEAD, empty_digest, fp))
            # Stale DRYRUN finding on old head (M12)
            db.upsert_finding(c, old_c, REPO, PR, HEAD, f"{REPO}#{PR}:docs/stale.md:stale", "낡은 DRYRUN", "{}",
                              "docs/stale.md", "1", "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE fp=?", (f"{REPO}#{PR}:docs/stale.md:stale",))
            db.set_last_published_head(c, REPO, PR, HEAD)

            # Same-head card with U=6 -> 0-LLM short-circuit (S2 + F12 verified with MagicMock + 0 closure errors)
            same_c = db.upsert_card(c, f"pr-auto-review:{REPO}#{PR}:review:{HEAD}:rereview:{old_c}", "review", REPO, PR, "intake", HEAD,
                                    payload={"title": "Doc", "author": "writer", "review_policy": profiles.policy_for_repo(REPO)})
            db.set_engine(c, same_c, "codex")
            same_card = c.execute("SELECT * FROM cards WHERE id=?", (same_c,)).fetchone()
            pr_info_same = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD, "author": {"login": "writer"}, "assignees": []}
            m_llm = MagicMock(side_effect=AssertionError("LLM must not be called when remaining=0 on same head"))
            with (patch.object(ghclient, "pr_view", return_value=pr_info_same),
                  patch.object(ghclient, "pr_author_identity", return_value={"login": "writer", "assignees": []}),
                  patch.object(ghclient, "collect_author_replies", return_value=[]),
                  patch.object(ghclient, "pr_conversation", return_value=""),
                  patch.object(ghclient, "pr_changed_files", return_value=["docs/p0.md"]),
                  patch.object(prdiff, "fetch", return_value="diff --git a/docs/p0.md b/docs/p0.md\n+x\n"),
                  patch.object(worktree, "make_worktree", return_value=self.tmp.name),
                  patch.object(worktree, "remove_worktree", return_value=None),
                  patch.object(engines, "stamp", return_value={"model": "gpt-6.2-sol", "effort": ""}),
                  patch.object(engines, "run_json", m_llm)):
                reviewer.process(c, same_card)
            m_llm.assert_not_called()
            cl_errs = c.execute("SELECT COUNT(*) n FROM events WHERE type='finding_closure_error'").fetchone()["n"]
            self.assertEqual(cl_errs, 0)
            same_after = c.execute("SELECT status, payload FROM cards WHERE id=?", (same_c,)).fetchone()
            self.assertEqual(same_after["status"], "commented")
            self.assertTrue(json.loads(same_after["payload"])["doc_slot"]["skipped_llm"])

            # New-head card with 0 new findings + U=6 -> M12 supersedes old DRYRUN, sets doc_reminder_ready after DRYRUN, publish_dryrun posts reminder
            new_c = db.upsert_card(c, f"pr-auto-review:{REPO}#{PR}:review:{head2}", "review", REPO, PR, "intake", head2,
                                   payload={"title": "Doc", "author": "writer", "review_policy": profiles.policy_for_repo(REPO)})
            db.set_engine(c, new_c, "codex")
            new_card = c.execute("SELECT * FROM cards WHERE id=?", (new_c,)).fetchone()
            pr_info_new = {"state": "OPEN", "isDraft": False, "headRefOid": head2, "author": {"login": "writer"}, "assignees": []}
            with (patch.object(ghclient, "pr_view", return_value=pr_info_new),
                  patch.object(ghclient, "pr_author_identity", return_value={"login": "writer", "assignees": []}),
                  patch.object(ghclient, "collect_author_replies", return_value=[]),
                  patch.object(ghclient, "pr_conversation", return_value=""),
                  patch.object(ghclient, "pr_changed_files", return_value=["docs/other.md"]),
                  patch.object(prdiff, "fetch", return_value="diff --git a/docs/other.md b/docs/other.md\n+x\n"),
                  patch.object(worktree, "make_worktree", return_value=self.tmp.name),
                  patch.object(worktree, "remove_worktree", return_value=None),
                  patch.object(worktree, "changed_files_between", return_value={"docs/other.md"}),
                  patch.object(engines, "stamp", return_value={"model": "gpt-6.2-sol", "effort": ""}),
                  patch.object(engines, "run_json", return_value={"lgtm": True, "findings": []})):
                reviewer.process(c, new_card)
            stale_st = c.execute("SELECT status FROM findings WHERE fp=?", (f"{REPO}#{PR}:docs/stale.md:stale",)).fetchone()["status"]
            self.assertEqual(stale_st, "superseded")
            nc_mid = c.execute("SELECT * FROM cards WHERE id=?", (new_c,)).fetchone()
            self.assertEqual(nc_mid["status"], "commenting")
            # F1: before commenter runs, card is commenting with doc_reminder_plan only -> publish_dryrun MUST refuse
            self.assertFalse(commenter.publish_dryrun(c, nc_mid))
            with (patch.object(reviewer, "refresh_author_decisions"),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "pr_view", return_value=pr_info_new),
                  patch.object(ghclient, "list_review_comments", return_value=[]),
                  patch.object(ghclient, "pr_comment", side_effect=AssertionError("must stay DRYRUN"))):
                commenter.process(c, nc_mid)
            nc_dry = c.execute("SELECT * FROM cards WHERE id=?", (new_c,)).fetchone()
            self.assertIn("doc_reminder_ready", json.loads(nc_dry["payload"]))
            posted_rem = []
            with (patch.object(ghclient, "pr_view", return_value=pr_info_new),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=[]),
                  patch.object(ghclient, "pr_comment",
                               side_effect=lambda r, p, b: posted_rem.append(b) or f"https://github.com/{REPO}/pull/{PR}#issuecomment-999")):
                self.assertTrue(commenter.publish_dryrun(c, nc_dry))
            self.assertEqual(len(posted_rem), 1)
            self.assertIn("이전 미해결 🔴 6건", posted_rem[0])
            self.assertIn("<!-- hermes:prior-open n=6 -->", posted_rem[0])
            self.assertEqual(db.get_last_published_head(c, REPO, PR), head2)
            self.assertNotIn("doc_reminder_ready", json.loads(c.execute("SELECT payload FROM cards WHERE id=?", (new_c,)).fetchone()["payload"]))

    def test_f1_f2_f3_f4_reminder_gates_nonce_recovery_pre_supersede_heal_and_url_preservation(self):
        head2 = "c" * 40
        orig_url = f"https://github.com/{REPO}/pull/{PR}#issuecomment-701"
        pr_open = {"state": "OPEN", "isDraft": False, "headRefOid": head2,
                   "author": {"login": "writer"}, "assignees": [], "baseRefName": "master", "headRefName": "feat/doc"}
        with db.connect() as c:
            c1 = db.upsert_card(c, f"pr-auto-review:{REPO}#{PR}:review:{HEAD}", "review", REPO, PR, "commented", HEAD,
                                payload={"review_policy": profiles.policy_for_repo(REPO)})
            fp1 = f"{REPO}#{PR}:docs/prd.md:r1"
            db.upsert_finding(c, c1, REPO, PR, HEAD, fp1, "필수 1", "{}", "docs/prd.md", "1",
                              "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (orig_url, fp1))
            db.log_event(c, "comment_dryrun_published",
                         f"pr-auto-review:{REPO}#{PR}:review:{HEAD}",
                         {"fps": [fp1], "url": orig_url, "body": "x"})

            # F1: verifying/silent/archived cards cannot publish_dryrun
            c_silent = db.upsert_card(
                c, f"pr-auto-review:{REPO}#{PR}:review:{head2}:silent", "review", REPO, PR, "verifying", head2,
                payload={"review_policy": {**profiles.policy_for_repo(REPO), "comment_policy": "silent"},
                         "doc_reminder_plan": {"head": head2, "fps": [fp1], "count": 1}},
            )
            c_arch = db.upsert_card(
                c, f"pr-auto-review:{REPO}#{PR}:review:{head2}:arch", "review", REPO, PR, "archived", head2,
                payload={"review_policy": profiles.policy_for_repo(REPO),
                         "doc_reminder_ready": {"head": head2, "fps": [fp1], "count": 1}},
            )
            with patch.object(ghclient, "pr_comment", side_effect=AssertionError("must never post")):
                self.assertFalse(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (c_silent,)).fetchone()))
                self.assertFalse(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (c_arch,)).fetchone()))

            # F2: publish_dryrun lost response -> retry recovers via nonce with 0 duplicate POSTs
            c_rem = db.upsert_card(
                c, f"pr-auto-review:{REPO}#{PR}:review:{head2}", "review", REPO, PR, "commented", head2,
                payload={"author": "writer", "review_policy": profiles.policy_for_repo(REPO),
                         "doc_reminder_ready": {"head": head2, "fps": [fp1], "count": 1}},
            )
            sent_bodies = []

            def fail_after_send(_r, _p, b):
                sent_bodies.append(b)
                raise ghclient.GhError("network timeout after send")

            with (patch.object(ghclient, "pr_view", return_value=pr_open),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=[]),
                  patch.object(ghclient, "pr_comment", side_effect=fail_after_send)):
                with self.assertRaises(ghclient.GhError):
                    commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (c_rem,)).fetchone())
            self.assertEqual(len(sent_bodies), 1)
            # Retry sees the landed comment with nonce -> recovers without second POST
            landed_list = [{"id": 888, "login": "bot-me", "html_url": f"https://github.com/{REPO}/pull/{PR}#issuecomment-888",
                            "body": sent_bodies[0]}]
            with (patch.object(ghclient, "pr_view", return_value=pr_open),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=landed_list),
                  patch.object(ghclient, "pr_comment", side_effect=AssertionError("duplicate POST forbidden"))):
                self.assertTrue(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (c_rem,)).fetchone()))
            self.assertEqual(db.get_last_published_head(c, REPO, PR), head2)
            self.assertNotIn("doc_reminder_ready", json.loads(c.execute("SELECT payload FROM cards WHERE id=?", (c_rem,)).fetchone()["payload"]))
            # Original finding URL preserved (F4)
            self.assertEqual(c.execute("SELECT comment_id FROM findings WHERE fp=?", (fp1,)).fetchone()["comment_id"], orig_url)

            # F3: polluted DRYRUN row with prior publish event is healed before supersede (not dropped!)
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE fp=?", (fp1,))
            sup = db.supersede_stale_dryrun_findings(c, REPO, PR, "d" * 40)
            self.assertEqual(sup, 0)
            healed = c.execute("SELECT status, comment_id FROM findings WHERE fp=?", (fp1,)).fetchone()
            self.assertEqual(healed["status"], "posted")
            self.assertEqual(healed["comment_id"], orig_url)

            # F3: my_login() failure must NOT downgrade marker match to foreign 'exists'
            com_list = [{"id": 701, "login": "bot-me", "html_url": orig_url, "body": f"x\n<!-- hermes:fp={fp1} -->"}]
            _, ownership = commenter._find_marker_owner_comment(fp1, com_list, "")
            self.assertEqual(ownership, "unknown")

    def test_f5_f6_f7_f8_f9_f10_f11_hard_ceiling_lineage_related_closure_decisions_and_backfill(self):
        head1, head2 = "1" * 40, "2" * 40
        with db.connect() as c:
            # F11: code-snapshotted card in a repo now configured as doc must NOT be downgraded to non_blocking
            code_card = db.upsert_card(
                c, f"pr-auto-review:{REPO}#999:review:{head1}", "review", REPO, 999, "commented", head1,
                payload={"review_policy": {"profile_type": "code"}},
            )
            db.upsert_finding(c, code_card, REPO, 999, head1, f"{REPO}#999:src/a.py:bug", "코드 버그", "{}",
                              "src/a.py", "10", "high", "high", "posted", blocking_level=None)
            db._backfill_doc_blocking_levels(c)
            code_bl = c.execute("SELECT blocking_level FROM findings WHERE fp=?", (f"{REPO}#999:src/a.py:bug",)).fetchone()["blocking_level"]
            self.assertIsNone(code_bl)

            # F6: legacy PR last_published_head comes from publish event card head, NOT mutable findings.head_sha
            doc_c1 = db.upsert_card(c, f"pr-auto-review:{REPO}#500:review:{head1}", "review", REPO, 500, "commented", head1,
                                    payload={"review_policy": profiles.policy_for_repo(REPO)})
            fp_old = f"{REPO}#500:docs/prd.md:r1"
            db.upsert_finding(c, doc_c1, REPO, 500, head1, fp_old, "기존", "{}", "docs/prd.md", "1",
                              "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (f"https://github.com/{REPO}/pull/500#issuecomment-1", fp_old))
            db.log_event(c, "comment_posted", f"pr-auto-review:{REPO}#500:review:{head1}",
                         {"fps": [fp_old], "url": f"https://github.com/{REPO}/pull/500#issuecomment-1"})
            # Even if finding.head_sha mutates to head2 via revalidate, last_published_head stays head1
            c.execute("UPDATE findings SET head_sha=? WHERE fp=?", (head2, fp_old))
            self.assertEqual(db.get_last_published_head(c, REPO, 500), head1)

            # F7: editing only a validated `related` doc makes _nothing_changed return False (triggers closure)
            body_rel = json.dumps({"problem": "p", "evidence": "e", "related": [{"file": "docs/prd.md", "line": "5"}]})
            pf_rel = {"file": "docs/feat.feature", "body": body_rel, "last_judged_head": head1, "last_seen_reply": "d"}
            with patch.object(worktree, "changed_files_between", return_value={"docs/prd.md"}):
                self.assertFalse(reviewer._nothing_changed({"repo": REPO}, pf_rel, head2, "d", {}))
            # F7: unchanged same-epic related doc is still linked in render_doc_bundle
            rel_item = {
                "fp": f"{REPO}#500:docs/feat.feature:r-rel", "title": "충돌", "file": "docs/feat.feature", "line": "10",
                "severity": "blocking", "body": body_rel,
            }
            rendered_rel = commenter.render_doc_bundle(
                "writer", [rel_item], repo=REPO, head_sha=head2,
                meta={"doc_review_plan": {"review_mode": "artifact_consistency", "changed_files": ["docs/feat.feature"]}},
            )
            self.assertIn(f"https://github.com/{REPO}/blob/{head2}/docs/prd.md#L5", rendered_rel)

            # F8: doc should-fix verified reply commits immediately as 'deferred' (not 'defer_pending')
            fp_sf = f"{REPO}#500:docs/prd.md:sf1"
            db.upsert_finding(c, doc_c1, REPO, 500, head1, fp_sf, "권장", "{}", "docs/prd.md", "2",
                              "should-fix", "high", "posted", blocking_level="non_blocking")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (f"https://github.com/{REPO}/pull/500#issuecomment-1", fp_sf))
            reply_row = {"id": "issue:55", "source": "issue", "author": "writer", "created_at": "2026-12-06T12:00:00Z",
                         "url": "", "body": "후속 티켓 PH-999로 처리합니다"}
            doc_c2 = db.upsert_card(c, f"pr-auto-review:{REPO}#500:review:{head2}", "review", REPO, 500, "commented", head2,
                                    payload={"review_policy": profiles.policy_for_repo(REPO)})
            priors_sf = [c.execute("SELECT * FROM findings WHERE fp=?", (fp_sf,)).fetchone()]
            with patch.object(engines, "run_json", return_value={
                "status": "deferred", "reply_comment_id": "issue:55",
                "reply_evidence": "후속 티켓 PH-999로 처리합니다", "follow_up": "PH-999",
            }):
                reviewer._run_closure(
                    c, c.execute("SELECT * FROM cards WHERE id=?", (doc_c2,)).fetchone(),
                    priors_sf, "diff", "codex", None, profiles.policy_for_repo(REPO),
                    {"login": "writer", "assignees": []}, [reply_row],
                )
            self.assertEqual(c.execute("SELECT status FROM findings WHERE fp=?", (fp_sf,)).fetchone()["status"], "deferred")

            # F8: operator_dismiss on latest doc card succeeds for my published blocking finding owned by archived prior card
            db.set_status(c, doc_c1, "archived")
            f_old_id = c.execute("SELECT id FROM findings WHERE fp=?", (fp_old,)).fetchone()["id"]
            with (patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": head2}),
                  patch.object(dashboard, "_kick_fast_stages")):
                res_act = dashboard.do_finding_action_detail("operator_dismiss", f_old_id, card_id=doc_c2)
            self.assertTrue(res_act["ok"], msg=res_act)
            self.assertEqual(c.execute("SELECT status FROM findings WHERE id=?", (f_old_id,)).fetchone()["status"], "dismissed")

            # F9: verifier resume with pending=0 and confirmed>0 routes to 'commenting' (not 'done')
            v_card = db.upsert_card(c, f"pr-auto-review:{REPO}#501:review:{head1}", "review", REPO, 501, "verifying", head1,
                                    payload={"review_policy": profiles.policy_for_repo(REPO)})
            db.upsert_finding(c, v_card, REPO, 501, head1, f"{REPO}#501:docs/a.md:c1", "확정", "{}",
                              "docs/a.md", "1", "blocking", "high", "confirmed", blocking_level="blocking")
            verifier.process(c, c.execute("SELECT * FROM cards WHERE id=?", (v_card,)).fetchone())
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (v_card,)).fetchone()["status"], "commenting")

            # F10: ledger.rows_active_for_doc excludes superseded/resolved; revalidating resolved clears stale comment_id
            l_card = db.upsert_card(c, f"pr-auto-review:{REPO}#502:review:{head1}", "review", REPO, 502, "commented", head1,
                                    payload={"review_policy": profiles.policy_for_repo(REPO)})
            db.upsert_finding(c, l_card, REPO, 502, head1, f"{REPO}#502:docs/a.md:sup", "폐기", "{}", "docs/a.md", "1", "blocking", "high", "superseded")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE fp=?", (f"{REPO}#502:docs/a.md:sup",))
            db.upsert_finding(c, l_card, REPO, 502, head1, f"{REPO}#502:docs/a.md:res", "해결", "{}", "docs/a.md", "2", "blocking", "high", "resolved")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (f"https://github.com/{REPO}/pull/502#issuecomment-9", f"{REPO}#502:docs/a.md:res"))
            db.upsert_finding(c, l_card, REPO, 502, head1, f"{REPO}#502:docs/a.md:act", "열림", "{}", "docs/a.md", "3", "blocking", "high", "posted")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (f"https://github.com/{REPO}/pull/502#issuecomment-9", f"{REPO}#502:docs/a.md:act"))
            active_rules = [r["rule"] for r in ledger.rows_active_for_doc(c, REPO, 502)]
            self.assertEqual(active_rules, ["act"])
            db.revalidate_finding(c, l_card, REPO, 502, head2, f"{REPO}#502:docs/a.md:res",
                                  "재발", "{}", "docs/a.md", "2", "blocking", "high", blocking_level="blocking")
            self.assertIsNone(c.execute("SELECT comment_id FROM findings WHERE fp=?", (f"{REPO}#502:docs/a.md:res",)).fetchone()["comment_id"])

            # F5 + Should-Fix 1: U=9 + new commit respects hard_ceiling=10 (max 1 new blocking);
            # non-touch blocking takes general slot so touch blocking can use exception slot; duplicate fp keeps blocking.
            sel = reviewer._select_doc_findings(
                [
                    {"file": "docs/prd.md", "line": "1", "rule": "dup", "severity": "should-fix"},
                    {"file": "docs/prd.md", "line": "1", "rule": "dup", "severity": "blocking"},
                    {"file": "docs/other.md", "line": "1", "rule": "other-b", "severity": "blocking"},
                ],
                repo=REPO, pr=503, open_my_fps=set(),
                remaining=1, should_fix_budget=1, extra_blocking_slots=1,
                changed_since_pub={"docs/prd.md"},
            )
            self.assertEqual({f["rule"] for f in sel}, {"dup", "other-b"})
            self.assertTrue(all(f["severity"] == "blocking" for f in sel))

            # Should-Fix 2: _is_near_duplicate preserves longer sentence carrying extra detail
            self.assertFalse(commenter._is_near_duplicate(
                "신규 광고 그룹 충돌",
                "신규 광고 그룹 충돌로 P-NOTI-023 저장 단계에서 2개 그룹만 허용되어 운영자 등록이 실패합니다.",
            ))

    def test_f5_e2e_unified_budget_caps_recoverable_and_hard_ceiling(self):
        head1, head2 = "1" * 40, "2" * 40
        empty_digest = ghclient.replies_digest([])
        with db.connect() as c:
            # Case A: U=0 + 2 recoverable should-fix + 2 new should-fix -> total should-fix capped at 2 & head_sha updated
            pr_a = 601
            old_a = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_a}:review:{head1}", "review", REPO, pr_a, "archived", head1,
                                   payload={"review_policy": profiles.policy_for_repo(REPO)})
            for i in range(2):
                db.upsert_finding(c, old_a, REPO, pr_a, head1, f"{REPO}#{pr_a}:docs/a.md:rec-sf-{i}", f"복구 {i}", "{}",
                                  "docs/a.md", "1", "should-fix", "high", "pending_verify", blocking_level="non_blocking")
            new_a = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_a}:review:{head2}", "review", REPO, pr_a, "intake", head2,
                                   payload={"title": "Doc", "author": "w", "review_policy": profiles.policy_for_repo(REPO)})
            db.set_engine(c, new_a, "codex")
            llm_sf = {"lgtm": False, "findings": [
                {"file": "docs/a.md", "line": "2", "rule": f"new-sf-{i}", "severity": "should-fix", "confidence": "high",
                 "title": f"신규 {i}", "problem": "p", "fix": "f", "evidence": "e"} for i in range(2)
            ]}
            pr_info_a = {"state": "OPEN", "isDraft": False, "headRefOid": head2, "author": {"login": "w"}, "assignees": []}
            with (patch.object(ghclient, "pr_view", return_value=pr_info_a),
                  patch.object(ghclient, "pr_author_identity", return_value={"login": "w", "assignees": []}),
                  patch.object(ghclient, "collect_author_replies", return_value=[]),
                  patch.object(ghclient, "pr_conversation", return_value=""),
                  patch.object(ghclient, "pr_changed_files", return_value=["docs/a.md"]),
                  patch.object(prdiff, "fetch", return_value="diff --git a/docs/a.md b/docs/a.md\n+x\n"),
                  patch.object(worktree, "make_worktree", return_value=self.tmp.name),
                  patch.object(worktree, "remove_worktree", return_value=None),
                  patch.object(engines, "stamp", return_value={"model": "gpt-6.2-sol", "effort": ""}),
                  patch.object(engines, "run_json", return_value=llm_sf)):
                reviewer.process(c, c.execute("SELECT * FROM cards WHERE id=?", (new_a,)).fetchone())
            pv_a = c.execute("SELECT fp, head_sha FROM findings WHERE card_id=? AND status='pending_verify'", (new_a,)).fetchall()
            self.assertEqual(len(pv_a), 2)
            self.assertTrue(all(r["head_sha"] == head2 for r in pv_a))

            # Case B: U=9 + new commit with 2 touching blocking findings -> hard_ceiling(10) - 9 = 1 max!
            pr_b = 602
            old_b = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_b}:review:{head1}", "review", REPO, pr_b, "commented", head1,
                                   payload={"review_policy": profiles.policy_for_repo(REPO)})
            for i in range(9):
                fp = f"{REPO}#{pr_b}:docs/p{i}.md:b{i}"
                db.upsert_finding(c, old_b, REPO, pr_b, head1, fp, f"기존 {i}", "{}", f"docs/p{i}.md", "1",
                                  "blocking", "high", "posted", blocking_level="blocking")
                c.execute("UPDATE findings SET comment_id=?, last_judged_head=?, last_seen_reply=? WHERE fp=?",
                          (f"https://github.com/{REPO}/pull/{pr_b}#issuecomment-{100+i}", head1, empty_digest, fp))
            db.set_last_published_head(c, REPO, pr_b, head1)
            new_b = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_b}:review:{head2}", "review", REPO, pr_b, "intake", head2,
                                   payload={"title": "Doc", "author": "w", "review_policy": profiles.policy_for_repo(REPO)})
            db.set_engine(c, new_b, "codex")
            llm_b = {"lgtm": False, "findings": [
                {"file": "docs/new.md", "line": str(i+1), "rule": f"nb-{i}", "severity": "blocking", "confidence": "high",
                 "title": f"신규차단 {i}", "problem": "p", "fix": "f", "evidence": "docs/new.md:1"} for i in range(2)
            ]}
            with (patch.object(ghclient, "pr_view", return_value=pr_info_a),
                  patch.object(ghclient, "pr_author_identity", return_value={"login": "w", "assignees": []}),
                  patch.object(ghclient, "collect_author_replies", return_value=[]),
                  patch.object(ghclient, "pr_conversation", return_value=""),
                  patch.object(ghclient, "pr_changed_files", return_value=["docs/new.md"]),
                  patch.object(prdiff, "fetch", return_value="diff --git a/docs/new.md b/docs/new.md\n+x\n"),
                  patch.object(worktree, "make_worktree", return_value=self.tmp.name),
                  patch.object(worktree, "remove_worktree", return_value=None),
                  patch.object(worktree, "changed_files_between", return_value={"docs/new.md"}),
                  patch.object(engines, "stamp", return_value={"model": "gpt-6.2-sol", "effort": ""}),
                  patch.object(engines, "run_json", return_value=llm_b)):
                reviewer.process(c, c.execute("SELECT * FROM cards WHERE id=?", (new_b,)).fetchone())
            pv_b = c.execute("SELECT fp FROM findings WHERE card_id=? AND status='pending_verify'", (new_b,)).fetchall()
            self.assertEqual(len(pv_b), 1)

    def test_r2_1_publish_dryrun_atomic_race_archive_pr_view_reminder_and_hybrid_recovery(self):
        head1, head2 = "1" * 40, "2" * 40
        pr_num = 701
        pr_open2 = {"state": "OPEN", "isDraft": False, "headRefOid": head2,
                    "author": {"login": "writer"}, "assignees": [], "baseRefName": "master", "headRefName": "feat/doc"}
        with db.connect() as c:
            c1 = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{head1}", "review", REPO, pr_num, "commented", head1,
                                payload={"review_policy": profiles.policy_for_repo(REPO)})
            fp1 = f"{REPO}#{pr_num}:docs/prd.md:r1"
            db.upsert_finding(c, c1, REPO, pr_num, head1, fp1, "필수 1", "{}", "docs/prd.md", "1",
                              "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?",
                      (f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-701", fp1))
            db.set_last_published_head(c, REPO, pr_num, head1)
            c2 = db.upsert_card(
                c, f"pr-auto-review:{REPO}#{pr_num}:review:{head2}", "review", REPO, pr_num, "commented", head2,
                payload={"author": "writer", "review_policy": profiles.policy_for_repo(REPO),
                         "doc_reminder_ready": {"head": head2, "fps": [fp1], "count": 1}},
            )

        # (a) Strict pr_view: missing isDraft or missing headRefOid -> refused (POST 0)
        with db.connect() as c:
            card2 = c.execute("SELECT * FROM cards WHERE id=?", (c2,)).fetchone()
            for bad_view in ({"state": "OPEN", "headRefOid": head2}, {"state": "OPEN", "isDraft": False}):
                with (patch.object(ghclient, "pr_view", return_value=bad_view),
                      patch.object(ghclient, "my_login", return_value="bot-me"),
                      patch.object(ghclient, "list_review_comments_strict", return_value=[]),
                      patch.object(ghclient, "pr_comment", side_effect=AssertionError("must refuse"))):
                    self.assertFalse(commenter.publish_dryrun(c, card2))

        # (b) Two independent connections racing publish_dryrun on same doc_reminder_ready -> total POST == 1
        started = threading.Event()
        release = threading.Event()
        posted = []
        results = {}

        def slow_post(_r, _p, b):
            posted.append(b)
            started.set()
            release.wait(timeout=5)
            return f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-801"

        def run_a():
            with db.connect() as ca:
                row = ca.execute("SELECT * FROM cards WHERE id=?", (c2,)).fetchone()
                results["a"] = commenter.publish_dryrun(ca, row)

        def run_b():
            started.wait(timeout=5)
            with db.connect() as cb:
                row = cb.execute("SELECT * FROM cards WHERE id=?", (c2,)).fetchone()
                results["b"] = commenter.publish_dryrun(cb, row)
            release.set()

        with (patch.object(ghclient, "pr_view", return_value=pr_open2),
              patch.object(ghclient, "my_login", return_value="bot-me"),
              patch.object(ghclient, "list_review_comments_strict", return_value=[]),
              patch.object(ghclient, "pr_comment", side_effect=slow_post)):
            ta = threading.Thread(target=run_a)
            tb = threading.Thread(target=run_b)
            ta.start()
            tb.start()
            ta.join(timeout=10)
            tb.join(timeout=10)
        self.assertEqual(len(posted), 1)
        self.assertTrue(results.get("a"))
        self.assertFalse(results.get("b"))

        # (c) Reminder validity checks: same head / newer card / closed fps -> refused & dryrun_pending == 0
        with db.connect() as c:
            head3 = "3" * 40
            c3 = db.upsert_card(
                c, f"pr-auto-review:{REPO}#{pr_num}:review:{head3}", "review", REPO, pr_num, "commented", head3,
                payload={"author": "writer", "review_policy": profiles.policy_for_repo(REPO),
                         "doc_reminder_ready": {"head": head3, "fps": [fp1], "count": 1}},
            )
            # Same last_published_head == head3 -> invalid
            db.set_last_published_head(c, REPO, pr_num, head3)
            card3 = c.execute("SELECT * FROM cards WHERE id=?", (c3,)).fetchone()
            self.assertIsNone(commenter._valid_doc_reminder_ready(c, card3, json.loads(card3["payload"]), db.open_my_blocking_findings(c, REPO, pr_num)))
            # Restore head2 so head3 is newer, but add a newer review card -> invalid
            db.set_last_published_head(c, REPO, pr_num, head2)
            c4 = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{head3}:v2", "review", REPO, pr_num, "intake", head3,
                                payload={"review_policy": profiles.policy_for_repo(REPO)})
            self.assertIsNone(commenter._valid_doc_reminder_ready(c, card3, json.loads(card3["payload"]), db.open_my_blocking_findings(c, REPO, pr_num)))
            # Archive c4 so c3 is latest again, then close fp1 -> invalid
            db.set_status(c, c4, "archived")
            c.execute("UPDATE findings SET status='resolved' WHERE fp=?", (fp1,))
            self.assertIsNone(commenter._valid_doc_reminder_ready(c, card3, json.loads(card3["payload"]), db.open_my_blocking_findings(c, REPO, pr_num)))

        # (d) Card archived mid-POST is NEVER revived to commented
        pr_arch = 702
        with db.connect() as c:
            ca = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_arch}:review:{head1}", "review", REPO, pr_arch, "commented", head1,
                                payload={"author": "writer", "review_policy": profiles.policy_for_repo(REPO)})
            db.upsert_finding(c, ca, REPO, pr_arch, head1, f"{REPO}#{pr_arch}:docs/a.md:r1", "제목", "{}",
                              "docs/a.md", "1", "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE card_id=?", (ca,))

            def post_while_archiving(_r, _p, _b):
                with db.connect() as c_other:
                    db.set_status(c_other, ca, "archived")
                return f"https://github.com/{REPO}/pull/{pr_arch}#issuecomment-901"

            pr_open1 = {"state": "OPEN", "isDraft": False, "headRefOid": head1, "author": {"login": "writer"}, "assignees": []}
            with (patch.object(ghclient, "pr_view", return_value=pr_open1),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=[]),
                  patch.object(ghclient, "pr_comment", side_effect=post_while_archiving)):
                self.assertTrue(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (ca,)).fetchone()))
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (ca,)).fetchone()["status"], "archived")

        # (e) Hybrid nonce recovery updates review_attempts.blocking_posted=1
        code_repo, code_pr = "zigbang/ceo-client", 703
        with db.connect() as c:
            nonce = "deadbeef01234567"
            ch = db.upsert_card(
                c, f"pr-auto-review:{code_repo}#{code_pr}:review:{head1}", "review", code_repo, code_pr, "commented", head1,
                payload={"review_pipeline": "hybrid", "review_policy": {"profile_type": "code", "comment_policy": "dry_run"},
                         "pending_post": {"nonce": nonce, "ids": [], "head": head1, "blocking_posted": True, "in_flight": False, "at": 1}},
            )
            db.reserve_attempt(c, f"pr-auto-review:{code_repo}#{code_pr}:review:{head1}", ch, code_repo, code_pr, head1)
            fp_h = f"{code_repo}#{code_pr}:src/a.ts:b1"
            db.upsert_finding(c, ch, code_repo, code_pr, head1, fp_h, "차단", "{}",
                              "src/a.ts", "1", "high", "high", "posted", blocking_level="blocking")
            fid = c.execute("SELECT id FROM findings WHERE fp=?", (fp_h,)).fetchone()["id"]
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE id=?", (fid,))
            db.merge_payload(c, ch, {"pending_post": {"nonce": nonce, "ids": [fid], "blocking_ids": [fid],
                                                      "head": head1, "blocking_posted": True, "in_flight": False, "at": 1}})
            landed_url = f"https://github.com/{code_repo}/pull/{code_pr}#issuecomment-990"
            landed = [{"id": 990, "login": "bot-me",
                       "html_url": landed_url,
                       "body": f"posted\n<!-- hermes:post={nonce} -->"}]
            with (patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=landed),
                  patch.object(ghclient, "pr_comment", side_effect=AssertionError("must recover"))):
                self.assertTrue(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (ch,)).fetchone()))
            att = c.execute("SELECT blocking_posted FROM review_attempts WHERE attempt_id=?",
                            (f"pr-auto-review:{code_repo}#{code_pr}:review:{head1}",)).fetchone()
            self.assertEqual(att["blocking_posted"], 1)
            f_rec = c.execute("SELECT status, comment_id FROM findings WHERE id=?", (fid,)).fetchone()
            self.assertEqual((f_rec["status"], f_rec["comment_id"]), ("posted", landed_url))

    def test_r2_2_heal_legacy_fp_hold_url_less_strict_comments_and_unknown_owner_gate(self):
        pr_num = 704
        orig_url = f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-704"
        with db.connect() as c:
            c1 = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}", "review", REPO, pr_num, "commented", HEAD,
                                payload={"review_policy": profiles.policy_for_repo(REPO)})
            fp_modern = f"{REPO}#{pr_num}:docs/a.md:r1"
            fp_legacy = f"{REPO}#{pr_num}:docs/a.md:12:r1"
            fp_ambig = f"{REPO}#{pr_num}:docs/b.md:r2"
            db.upsert_finding(c, c1, REPO, pr_num, HEAD, fp_modern, "제목1", "{}", "docs/a.md", "12",
                              "blocking", "high", "posted", blocking_level="blocking")
            db.upsert_finding(c, c1, REPO, pr_num, HEAD, fp_ambig, "제목2", "{}", "docs/b.md", "20",
                              "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE card_id=?", (c1,))
            # Legacy line-numbered fp in event heals modern line-less row; URL-less event holds fp_ambig
            db.log_event(c, "comment_dryrun_published", f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}",
                         {"fps": [fp_legacy], "url": orig_url, "body": "x"})
            db.log_event(c, "comment_dryrun_published", f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}",
                         {"fps": [fp_ambig], "url": "", "body": "y"})
            sup = db.supersede_stale_dryrun_findings(c, REPO, pr_num, "b" * 40)
            self.assertEqual(sup, 0)
            r1 = c.execute("SELECT status, comment_id FROM findings WHERE fp=?", (fp_modern,)).fetchone()
            r2 = c.execute("SELECT status, comment_id FROM findings WHERE fp=?", (fp_ambig,)).fetchone()
            self.assertEqual((r1["status"], r1["comment_id"]), ("posted", orig_url))
            self.assertEqual((r2["status"], r2["comment_id"]), ("posted", "DRYRUN"))

            # router.create_rereview also holds fp_ambig instead of superseding
            info = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD,
                    "title": "Doc", "url": f"https://github.com/{REPO}/pull/{pr_num}",
                    "author": {"login": "w"}, "assignees": [], "baseRefName": "master", "headRefName": "feat/doc"}
            with patch.object(ghclient, "pr_view", return_value=info):
                router.create_rereview(c, c1, "codex")
            self.assertEqual(c.execute("SELECT status FROM findings WHERE fp=?", (fp_ambig,)).fetchone()["status"], "posted")

            # list_review_comments_strict failure on first publish_dryrun -> refuses (POST 0)
            c2 = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}:strict", "review", REPO, pr_num, "commented", HEAD,
                                payload={"review_policy": profiles.policy_for_repo(REPO)})
            db.upsert_finding(c, c2, REPO, pr_num, HEAD, f"{REPO}#{pr_num}:docs/c.md:r3", "제목3", "{}", "docs/c.md", "1",
                              "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE card_id=?", (c2,))
            with (patch.object(ghclient, "list_review_comments_strict", side_effect=ghclient.GhError("rate limit")),
                  patch.object(ghclient, "pr_comment", side_effect=AssertionError("must not post"))):
                self.assertFalse(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (c2,)).fetchone()))

            # unknown_owner in commenter.process keeps doc card commenting for tick retry (never stranded or done)
            c3 = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}:unk", "review", REPO, pr_num, "commenting", HEAD,
                                payload={"review_policy": profiles.policy_for_repo(REPO)})
            fp_unk = f"{REPO}#{pr_num}:docs/d.md:r4"
            db.upsert_finding(c, c3, REPO, pr_num, HEAD, fp_unk, "제목4", "{}", "docs/d.md", "1",
                              "blocking", "high", "confirmed", blocking_level="blocking")
            with (patch.object(reviewer, "refresh_author_decisions"),
                  patch.object(ghclient, "my_login", return_value=""),
                  patch.object(ghclient, "list_review_comments",
                               return_value=[{"id": 1, "login": "some-bot", "body": f"<!-- hermes:fp={fp_unk} -->"}])):
                commenter.process(c, c.execute("SELECT * FROM cards WHERE id=?", (c3,)).fetchone())
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (c3,)).fetchone()["status"], "commenting")
            self.assertEqual(c.execute("SELECT status FROM findings WHERE fp=?", (fp_unk,)).fetchone()["status"], "confirmed")

    def test_r2_3_approver_preserves_published_url_for_legacy_cards(self):
        code_repo, code_pr = "zigbang/ceo-client", 705
        orig_url = f"https://github.com/{code_repo}/pull/{code_pr}#issuecomment-555"
        with db.connect() as c:
            rev_id = db.upsert_card(
                c, f"pr-auto-review:{code_repo}#{code_pr}:review:{HEAD}", "review", code_repo, code_pr, "archived", HEAD,
                payload={"review_pipeline": "hybrid", "review_policy": {"profile_type": "code", "comment_policy": "dry_run", "approval_allowed": True}},
            )
            db.reserve_attempt(c, f"pr-auto-review:{code_repo}#{code_pr}:review:{HEAD}", rev_id, code_repo, code_pr, HEAD)
            db.complete_attempt(c, f"pr-auto-review:{code_repo}#{code_pr}:review:{HEAD}",
                                file_diff_hashes={"src/a.ts": "h1"}, included_file_hashes={"src/a.ts": "h1"}, status="completed")
            fp_nb = f"{code_repo}#{code_pr}:src/a.ts:nb-1"
            db.upsert_finding(c, rev_id, code_repo, code_pr, HEAD, fp_nb, "비차단", "{}", "src/a.ts", "5",
                              "low", "high", "confirmed", blocking_level="non_blocking")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (orig_url, fp_nb))
            # Legacy approve card without deferred_finding_ids
            gate_id = db.upsert_card(
                c, f"pr-auto-review:{code_repo}#{code_pr}:approve:{HEAD}", "approve", code_repo, code_pr, "approving", HEAD,
                payload={"review_pipeline": "hybrid", "review_card_id": rev_id,
                         "review_policy": {"profile_type": "code", "comment_policy": "dry_run", "approval_allowed": True}},
            )
            gate = c.execute("SELECT * FROM cards WHERE id=?", (gate_id,)).fetchone()
            nb_row = c.execute("SELECT * FROM findings WHERE fp=?", (fp_nb,)).fetchone()
            # (a) _flush_deferred_as_comment in SILENT, DRYRUN, and real comment preserves orig_url
            for pol in ({"comment_policy": "silent"}, {"comment_policy": "dry_run"}, {"comment_policy": "global"}):
                c.execute("UPDATE findings SET status='confirmed', comment_id=? WHERE fp=?", (orig_url, fp_nb))
                nb_row = c.execute("SELECT * FROM findings WHERE fp=?", (fp_nb,)).fetchone()
                with patch.object(ghclient, "pr_comment", return_value="https://gh/new-url"), \
                     patch.object(commenter, "_resolve_mention_targets", return_value=["dev"]):
                    approver._flush_deferred_as_comment(c, gate, pol, [nb_row], "already_approved")
                cur = c.execute("SELECT status, comment_id FROM findings WHERE fp=?", (fp_nb,)).fetchone()
                self.assertEqual(cur["status"], "posted")
                self.assertEqual(cur["comment_id"], orig_url)
            # (b) approver.process_gate (DRYRUN & APPROVED) preserves orig_url
            pr_ok = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD,
                     "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                     "author": {"login": "dev"}, "assignees": []}
            for dry_flag in (True, False):
                c.execute("UPDATE findings SET status='confirmed', comment_id=? WHERE fp=?", (orig_url, fp_nb))
                db.set_status(c, gate_id, "approving")
                with patch.dict(config.CFG, {"dry_run_approve": dry_flag}, clear=False), \
                     patch.object(ghclient, "pr_view", return_value=pr_ok), \
                     patch.object(ghclient, "my_approved", return_value=False), \
                     patch.object(ghclient, "pr_approve", return_value="ok"), \
                     patch.object(ghclient, "list_review_comments", return_value=[]):
                    approver.process_gate(c, c.execute("SELECT * FROM cards WHERE id=?", (gate_id,)).fetchone())
                cur = c.execute("SELECT status, comment_id FROM findings WHERE fp=?", (fp_nb,)).fetchone()
                self.assertEqual(cur["status"], "posted")
                self.assertEqual(cur["comment_id"], orig_url)

    def test_r2_4_same_card_resume_supersedes_unselected_and_publish_dryrun_hard_ceiling(self):
        pr_num = 706
        with db.connect() as c:
            # (a) Same-card resume with 1 existing pending_verify should-fix + max_findings=1 returning 1 blocking
            pol_cap1 = {**profiles.policy_for_repo(REPO), "max_findings": 1}
            cid = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}", "review", REPO, pr_num, "intake", HEAD,
                                 payload={"title": "Doc", "author": "w", "review_policy": pol_cap1})
            db.set_engine(c, cid, "codex")
            fp_sf = f"{REPO}#{pr_num}:docs/a.md:old-sf"
            db.upsert_finding(c, cid, REPO, pr_num, HEAD, fp_sf, "이전 권장", "{}", "docs/a.md", "1",
                              "should-fix", "high", "pending_verify", blocking_level="non_blocking")
            llm_out = {"lgtm": False, "findings": [
                {"file": "docs/a.md", "line": "2", "rule": "new-blk", "severity": "blocking", "confidence": "high",
                 "title": "신규 차단", "problem": "p", "fix": "f", "evidence": "e"},
            ]}
            pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD, "author": {"login": "w"}, "assignees": []}
            with (patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "pr_author_identity", return_value={"login": "w", "assignees": []}),
                  patch.object(ghclient, "collect_author_replies", return_value=[]),
                  patch.object(ghclient, "pr_conversation", return_value=""),
                  patch.object(ghclient, "pr_changed_files", return_value=["docs/a.md"]),
                  patch.object(prdiff, "fetch", return_value="diff --git a/docs/a.md b/docs/a.md\n+x\n"),
                  patch.object(worktree, "make_worktree", return_value=self.tmp.name),
                  patch.object(worktree, "remove_worktree", return_value=None),
                  patch.object(engines, "stamp", return_value={"model": "gpt-6.2-sol", "effort": ""}),
                  patch.object(engines, "run_json", return_value=llm_out)):
                reviewer.process(c, c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone())
            pv = c.execute("SELECT fp FROM findings WHERE card_id=? AND status='pending_verify'", (cid,)).fetchall()
            self.assertEqual([r["fp"] for r in pv], [f"{REPO}#{pr_num}:docs/a.md:new-blk"])
            self.assertEqual(c.execute("SELECT status FROM findings WHERE fp=?", (fp_sf,)).fetchone()["status"], "superseded")

            # (b) publish_dryrun hard ceiling: U=10 + 1 pending DRYRUN blocking -> deferred, POST 0, U stays 10
            pr_ceil = 707
            c_old = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_ceil}:review:{HEAD}", "review", REPO, pr_ceil, "commented", HEAD,
                                   payload={"review_policy": profiles.policy_for_repo(REPO)})
            for i in range(10):
                fp = f"{REPO}#{pr_ceil}:docs/p{i}.md:b{i}"
                db.upsert_finding(c, c_old, REPO, pr_ceil, HEAD, fp, f"기존 {i}", "{}", f"docs/p{i}.md", "1",
                                  "blocking", "high", "posted", blocking_level="blocking")
                c.execute("UPDATE findings SET comment_id=? WHERE fp=?",
                          (f"https://github.com/{REPO}/pull/{pr_ceil}#issuecomment-{i+1}", fp))
            c_new = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_ceil}:review:{HEAD}:2", "review", REPO, pr_ceil, "commented", HEAD,
                                   payload={"author": "w", "review_policy": profiles.policy_for_repo(REPO)})
            db.upsert_finding(c, c_new, REPO, pr_ceil, HEAD, f"{REPO}#{pr_ceil}:docs/extra.md:b11", "초과", "{}",
                              "docs/extra.md", "1", "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE card_id=?", (c_new,))
            with (patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=[]),
                  patch.object(ghclient, "pr_comment", side_effect=AssertionError("hard ceiling must block"))):
                self.assertFalse(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (c_new,)).fetchone()))
            self.assertEqual(len(db.open_my_blocking_findings(c, REPO, pr_ceil)), 10)
            ev = c.execute("SELECT 1 FROM events WHERE type='publish_dryrun_ceiling_deferred'").fetchone()
            self.assertIsNotNone(ev)

    def test_r2_5_exact_repo_join_prevents_like_wildcard_leak(self):
        head_a = "e" * 40
        with db.connect() as c:
            c1 = db.upsert_card(c, f"pr-auto-review:example/foo-bar#42:review:{head_a}", "review",
                                "example/foo-bar", 42, "commented", head_a)
            db.log_event(c, "comment_dryrun_published", f"pr-auto-review:example/foo-bar#42:review:{head_a}",
                         {"fps": ["example/foo-bar#42:docs/a.md:r1"], "url": "https://github.com/example/foo-bar/pull/42#issuecomment-1"})
            self.assertEqual(db.get_last_published_head(c, "example/foo-bar", 42), head_a)
            self.assertEqual(db.get_last_published_head(c, "example/foo_bar", 42), "")
            self.assertEqual(c1 > 0, True)

    def test_r2_6_epic_root_boundary_and_unified_path_normalization(self):
        wt = Path(self.tmp.name)
        (wt / "epics/mine").mkdir(parents=True, exist_ok=True)
        (wt / "epics/other").mkdir(parents=True, exist_ok=True)
        (wt / "docs").mkdir(parents=True, exist_ok=True)
        (wt / "epics/mine/prd.md").write_text("mine\n", encoding="utf-8")
        (wt / "epics/other/prd.md").write_text("other\n", encoding="utf-8")
        (wt / "docs/changed.md").write_text("changed\n", encoding="utf-8")
        rel = reviewer._validate_doc_related(
            {
                "file": "epics/mine/spec.md",
                "related": [
                    {"file": "epics/mine/prd.md", "line": "1"},
                    {"file": "epics/other/prd.md", "line": "1"},
                    {"file": "docs/changed.md", "line": "1"},
                ],
            },
            {"changed_files": ["docs/changed.md"], "epic_roots": ["epics/mine"]},
            str(wt),
        )
        self.assertEqual([r["file"] for r in rel], ["epics/mine/prd.md", "docs/changed.md"])
        # Unified path normalization between closure and reviewer exception slot
        f_dot = {"file": "./docs/constraints.md:8", "body": json.dumps({"related": [{"file": "./docs/ref.md:12"}]})}
        f_plain = {"file": "docs/constraints.md", "body": json.dumps({"related": [{"file": "docs/ref.md"}]})}
        self.assertEqual(commenter._blocking_target_paths(f_dot), commenter._blocking_target_paths(f_plain))
        self.assertTrue(reviewer._doc_finding_touches_changed(f_dot, {"docs/constraints.md"}))
        self.assertTrue(reviewer._doc_finding_touches_changed(f_plain, {"docs/constraints.md"}))
        self.assertEqual(commenter._path_hits(f_dot["file"], {"docs/constraints.md"}),
                         commenter._path_hits(f_plain["file"], {"docs/constraints.md"}))

    def test_r2_7_archived_legacy_non_blocking_pending_decision_actionable_in_dashboard(self):
        pr_num = 708
        head2 = "2" * 40
        with db.connect() as c:
            c_old = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}", "review", REPO, pr_num, "archived", HEAD,
                                   payload={"review_policy": profiles.policy_for_repo(REPO)})
            fp_leg = f"{REPO}#{pr_num}:docs/a.md:legacy-sf"
            db.upsert_finding(c, c_old, REPO, pr_num, HEAD, fp_leg, "구 비차단 보류", "{}", "docs/a.md", "1",
                              "should-fix", "high", "defer_pending", blocking_level="non_blocking")
            fid = c.execute("SELECT id FROM findings WHERE fp=?", (fp_leg,)).fetchone()["id"]
            c.execute("UPDATE findings SET comment_id=? WHERE id=?",
                      (f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-708", fid))
            c_latest = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{head2}", "review", REPO, pr_num, "commented", head2,
                                      payload={"review_policy": profiles.policy_for_repo(REPO)})
        pr_ok = {"state": "OPEN", "isDraft": False, "headRefOid": head2}
        with patch.object(ghclient, "pr_view", return_value=pr_ok), \
             patch.object(dashboard, "_kick_fast_stages"):
            res = dashboard.do_finding_action_detail("accept_author_decision", fid, card_id=c_latest, head_sha=head2)
        self.assertTrue(res["ok"], res)
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM findings WHERE id=?", (fid,)).fetchone()["status"], "deferred")

    def test_r2_8_reopened_resolved_finding_posts_fresh_and_strips_flag_plus_polarity_dedup(self):
        pr_num = 709
        orig_url = f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-709"
        fp = f"{REPO}#{pr_num}:docs/a.md:reopen-rule"
        pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD,
                   "author": {"login": "writer"}, "assignees": []}
        with db.connect() as c:
            c1 = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}", "review", REPO, pr_num, "commented", HEAD,
                                payload={"author": "writer", "review_policy": profiles.policy_for_repo(REPO)})
            db.upsert_finding(c, c1, REPO, pr_num, HEAD, fp, "재발 지적",
                              json.dumps({"problem": "p", "fix": "f"}), "docs/a.md", "10",
                              "blocking", "high", "resolved", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (orig_url, fp))
            # Revalidate reopened finding -> records reopened_from_resolved and clears comment_id
            prev = db.revalidate_finding(c, c1, REPO, pr_num, HEAD, fp, "재발 지적",
                                         json.dumps({"problem": "p", "fix": "f"}), "docs/a.md", "10",
                                         "blocking", "high", blocking_level="blocking")
            self.assertEqual(prev, "resolved")
            row = c.execute("SELECT status, comment_id, body FROM findings WHERE fp=?", (fp,)).fetchone()
            self.assertIsNone(row["comment_id"])
            self.assertEqual(json.loads(row["body"]).get("reopened_from_resolved"), HEAD)
            c.execute("UPDATE findings SET status='confirmed' WHERE fp=?", (fp,))
            db.set_status(c, c1, "commenting")
            old_bot_com = [{"id": 709, "login": "bot-me", "html_url": orig_url, "body": f"old\n<!-- hermes:fp={fp} -->"}]
            # commenter.process (DRYRUN) must NOT swallow it into mine_restored
            with (patch.object(reviewer, "refresh_author_decisions"),
                  patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments", return_value=old_bot_com)):
                commenter.process(c, c.execute("SELECT * FROM cards WHERE id=?", (c1,)).fetchone())
            after_dry = c.execute("SELECT status, comment_id FROM findings WHERE fp=?", (fp,)).fetchone()
            self.assertEqual((after_dry["status"], after_dry["comment_id"]), ("posted", "DRYRUN"))
            # publish_dryrun posts fresh comment and strips reopened_from_resolved
            posted = []
            with (patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=old_bot_com),
                  patch.object(ghclient, "pr_comment",
                               side_effect=lambda r, p, b: posted.append(b) or f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-710")):
                self.assertTrue(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (c1,)).fetchone()))
            self.assertEqual(len(posted), 1)
            self.assertIn(fp, posted[0])
            after_pub = c.execute("SELECT comment_id, body FROM findings WHERE fp=?", (fp,)).fetchone()
            self.assertTrue(after_pub["comment_id"].endswith("#issuecomment-710"))
            self.assertNotIn("reopened_from_resolved", json.loads(after_pub["body"]))

        # Polarity-aware near-duplicate guard (Korean + English negation)
        self.assertFalse(commenter._is_near_duplicate(
            "신규 그룹 3개 이상 저장 가능",
            "신규 그룹 3개 이상 저장 가능 여부 미확인",
        ))
        self.assertFalse(commenter._is_near_duplicate(
            "The client can save the new group",
            "The client can not save the new group",
        ))
        self.assertFalse(commenter._is_near_duplicate(
            "The client can save the new group",
            "The client can't save the new group",
        ))
        self.assertTrue(commenter._is_near_duplicate(
            "신규 그룹 3개 이상 저장 불가",
            "신규 그룹 3개 이상 저장 불가.",
        ))

    def test_r3_1_long_post_clock_jump_mid_rereview_archived_recovery_and_null_draft(self):
        pr_num = 801
        pr_open = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD,
                   "title": "Doc", "url": f"https://github.com/{REPO}/pull/{pr_num}",
                   "author": {"login": "writer"}, "assignees": [], "baseRefName": "master", "headRefName": "feat/doc"}
        with db.connect() as c:
            cid = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}", "review", REPO, pr_num, "commented", HEAD,
                                 payload={"author": "writer", "review_policy": profiles.policy_for_repo(REPO)})
            fp1 = f"{REPO}#{pr_num}:docs/a.md:b1"
            db.upsert_finding(c, cid, REPO, pr_num, HEAD, fp1, "차단 1", "{}", "docs/a.md", "1",
                              "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE fp=?", (fp1,))

            # (a) isDraft=None MUST be refused (explicit boolean False required)
            with (patch.object(ghclient, "pr_view", return_value={**pr_open, "isDraft": None}),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=[]),
                  patch.object(ghclient, "pr_comment", side_effect=AssertionError("isDraft=None must refuse"))):
                self.assertFalse(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()))

        # (b) Long POST + 61s clock jump while first POST is still in-flight -> total POST == 1
        clock = [1000.0]
        started = threading.Event()
        release = threading.Event()
        posted = []
        res = {}

        def slow_post(_r, _p, b):
            posted.append(b)
            started.set()
            release.wait(timeout=5)
            return f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-801"

        def worker_a():
            with db.connect() as ca:
                res["a"] = commenter.publish_dryrun(ca, ca.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone())

        def worker_b():
            started.wait(timeout=5)
            clock[0] += 61.0  # Jump past old 60s threshold while worker_a is still inside pr_comment
            with db.connect() as cb:
                res["b"] = commenter.publish_dryrun(cb, cb.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone())
            release.set()

        with (patch.object(db, "now", side_effect=lambda: clock[0]),
              patch.object(ghclient, "pr_view", return_value=pr_open),
              patch.object(ghclient, "my_login", return_value="bot-me"),
              patch.object(ghclient, "list_review_comments_strict", return_value=[]),
              patch.object(ghclient, "pr_comment", side_effect=slow_post)):
            ta = threading.Thread(target=worker_a)
            tb = threading.Thread(target=worker_b)
            ta.start()
            tb.start()
            ta.join(timeout=10)
            tb.join(timeout=10)
        self.assertEqual(len(posted), 1)
        self.assertTrue(res.get("a"))
        self.assertFalse(res.get("b"))

        # (c) Real router.create_rereview called DURING pr_comment -> source stays archived, finding gets URL & U=1!
        pr_rr = 802
        pr_rr_info = {**pr_open, "url": f"https://github.com/{REPO}/pull/{pr_rr}"}
        posted_url = f"https://github.com/{REPO}/pull/{pr_rr}#issuecomment-802"
        with db.connect() as c:
            cid2 = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_rr}:review:{HEAD}", "review", REPO, pr_rr, "commented", HEAD,
                                  payload={"author": "writer", "review_policy": profiles.policy_for_repo(REPO)})
            fp2 = f"{REPO}#{pr_rr}:docs/a.md:b2"
            db.upsert_finding(c, cid2, REPO, pr_rr, HEAD, fp2, "차단 2", "{}", "docs/a.md", "1",
                              "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE fp=?", (fp2,))

            def post_with_real_rereview(_r, _p, _b):
                with db.connect() as c_other:
                    router.create_rereview(c_other, cid2, "codex")
                return posted_url

            with (patch.object(ghclient, "pr_view", return_value=pr_rr_info),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=[]),
                  patch.object(ghclient, "pr_comment", side_effect=post_with_real_rereview)):
                self.assertTrue(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (cid2,)).fetchone()))
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (cid2,)).fetchone()["status"], "archived")
            f2 = c.execute("SELECT status, comment_id FROM findings WHERE fp=?", (fp2,)).fetchone()
            self.assertEqual((f2["status"], f2["comment_id"]), ("posted", posted_url))
            self.assertEqual(db.open_my_blocking_count(c, REPO, pr_rr), 1)

        # (d) Lost response + card archived before retry -> archived card settles landed nonce without reviving status!
        pr_arc = 803
        arc_url = f"https://github.com/{REPO}/pull/{pr_arc}#issuecomment-803"
        with db.connect() as c:
            nonce = "archrecover12345"
            c_arc = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_arc}:review:{HEAD}", "review", REPO, pr_arc, "archived", HEAD,
                                   payload={"author": "writer", "review_policy": profiles.policy_for_repo(REPO)})
            fp3 = f"{REPO}#{pr_arc}:docs/a.md:b3"
            db.upsert_finding(c, c_arc, REPO, pr_arc, HEAD, fp3, "차단 3", "{}", "docs/a.md", "1",
                              "blocking", "high", "posted", blocking_level="blocking")
            fid3 = c.execute("SELECT id FROM findings WHERE fp=?", (fp3,)).fetchone()["id"]
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE id=?", (fid3,))
            db.merge_payload(c, c_arc, {"pending_post": {
                "nonce": nonce, "ids": [fid3], "blocking_ids": [fid3], "head": HEAD, "in_flight": False, "at": 1,
            }})
            landed = [{"id": 803, "login": "bot-me", "html_url": arc_url,
                       "body": f"posted\n<!-- hermes:post={nonce} -->"}]
            with (patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=landed),
                  patch.object(ghclient, "pr_comment", side_effect=AssertionError("must settle without new POST"))):
                self.assertTrue(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (c_arc,)).fetchone()))
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (c_arc,)).fetchone()["status"], "archived")
            f3 = c.execute("SELECT status, comment_id FROM findings WHERE id=?", (fid3,)).fetchone()
            self.assertEqual((f3["status"], f3["comment_id"]), ("posted", arc_url))
            self.assertEqual(db.open_my_blocking_count(c, REPO, pr_arc), 1)
            self.assertNotIn("pending_post", json.loads(c.execute("SELECT payload FROM cards WHERE id=?", (c_arc,)).fetchone()["payload"]))

    def test_r3_2_unknown_owner_recovers_on_retry_and_mine_restored_does_not_move_head(self):
        pr_num = 804
        head_a, head_b = "a" * 40, "b" * 40
        url_a = f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-804"
        fp = f"{REPO}#{pr_num}:docs/a.md:r1"
        pr_b = {"state": "OPEN", "isDraft": False, "headRefOid": head_b, "author": {"login": "writer"}, "assignees": []}
        with db.connect() as c:
            db.set_last_published_head(c, REPO, pr_num, head_a)
            cid = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{head_b}", "review", REPO, pr_num, "commenting", head_b,
                                 payload={"author": "writer", "review_policy": profiles.policy_for_repo(REPO)})
            db.upsert_finding(c, cid, REPO, pr_num, head_b, fp, "제목", "{}", "docs/a.md", "1",
                              "blocking", "high", "confirmed", blocking_level="blocking")
            old_com = [{"id": 804, "login": "bot-me", "html_url": url_a, "body": f"old\n<!-- hermes:fp={fp} -->"}]
            # (a) my_login fails -> stays commenting; once my_login recovers, retry heals cleanly
            with (patch.object(reviewer, "refresh_author_decisions"),
                  patch.object(ghclient, "my_login", return_value=""),
                  patch.object(ghclient, "list_review_comments", return_value=old_com)):
                commenter.process(c, c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone())
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (cid,)).fetchone()["status"], "commenting")
            with (patch.object(reviewer, "refresh_author_decisions"),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=old_com)):
                commenter.process(c, c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone())
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (cid,)).fetchone()["status"], "commented")
            self.assertEqual(c.execute("SELECT comment_id FROM findings WHERE fp=?", (fp,)).fetchone()["comment_id"], url_a)
            # (b) publish_dryrun restoring old head A marker on head B (POST 0) must NOT advance last_published_head to B
            c.execute("UPDATE findings SET status='posted', comment_id='DRYRUN' WHERE fp=?", (fp,))
            with (patch.object(ghclient, "pr_view", return_value=pr_b),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=old_com),
                  patch.object(ghclient, "pr_comment", side_effect=AssertionError("0 POST expected"))):
                self.assertTrue(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()))
            self.assertEqual(db.get_last_published_head(c, REPO, pr_num), head_a)

    def test_r3_3_approver_preserves_mid_post_operator_dismissal(self):
        code_repo, code_pr = "zigbang/ceo-client", 805
        orig_url = f"https://github.com/{code_repo}/pull/{code_pr}#issuecomment-805"
        with db.connect() as c:
            rev_id = db.upsert_card(
                c, f"pr-auto-review:{code_repo}#{code_pr}:review:{HEAD}", "review", code_repo, code_pr, "archived", HEAD,
                payload={"review_pipeline": "hybrid", "review_policy": {"profile_type": "code", "comment_policy": "global", "approval_allowed": True}},
            )
            db.reserve_attempt(c, f"pr-auto-review:{code_repo}#{code_pr}:review:{HEAD}", rev_id, code_repo, code_pr, HEAD)
            db.complete_attempt(c, f"pr-auto-review:{code_repo}#{code_pr}:review:{HEAD}",
                                file_diff_hashes={"src/a.ts": "h1"}, included_file_hashes={"src/a.ts": "h1"}, status="completed")
            fp_nb = f"{code_repo}#{code_pr}:src/a.ts:nb-mid"
            db.upsert_finding(c, rev_id, code_repo, code_pr, HEAD, fp_nb, "비차단", "{}", "src/a.ts", "5",
                              "low", "high", "confirmed", blocking_level="non_blocking")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (orig_url, fp_nb))
            gate_id = db.upsert_card(
                c, f"pr-auto-review:{code_repo}#{code_pr}:approve:{HEAD}", "approve", code_repo, code_pr, "approving", HEAD,
                payload={"review_pipeline": "hybrid", "review_card_id": rev_id,
                         "review_policy": {"profile_type": "code", "comment_policy": "global", "approval_allowed": True}},
            )
            gate = c.execute("SELECT * FROM cards WHERE id=?", (gate_id,)).fetchone()
            nb_row = c.execute("SELECT * FROM findings WHERE fp=?", (fp_nb,)).fetchone()

            def comment_with_mid_dismiss(_r, _p, _b):
                with db.connect() as c2:
                    c2.execute("UPDATE findings SET status='dismissed', updated_at=updated_at+1 WHERE fp=?", (fp_nb,))
                return f"https://github.com/{code_repo}/pull/{code_pr}#issuecomment-806"

            with patch.object(ghclient, "pr_comment", side_effect=comment_with_mid_dismiss), \
                 patch.object(commenter, "_resolve_mention_targets", return_value=["dev"]):
                approver._flush_deferred_as_comment(c, gate, {"comment_policy": "global"}, [nb_row], "already_approved")
            cur = c.execute("SELECT status, comment_id FROM findings WHERE fp=?", (fp_nb,)).fetchone()
            self.assertEqual(cur["status"], "dismissed")
            self.assertEqual(cur["comment_id"], orig_url)
            self.assertIsNotNone(c.execute("SELECT 1 FROM events WHERE type='deferred_row_changed_during_send'").fetchone())

    def test_r3_4_same_fp_promotion_cross_card_inflight_ceiling_and_autopost_ceiling(self):
        pr_a = 806
        pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD, "author": {"login": "w"}, "assignees": []}
        with db.connect() as c:
            # (a) Same-fp promotion: pending_verify should-fix promoted to blocking under max_findings=1
            pol1 = {**profiles.policy_for_repo(REPO), "max_findings": 1}
            cid = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_a}:review:{HEAD}", "review", REPO, pr_a, "intake", HEAD,
                                 payload={"title": "Doc", "author": "w", "review_policy": pol1})
            db.set_engine(c, cid, "codex")
            fp_same = f"{REPO}#{pr_a}:docs/a.md:same-rule"
            db.upsert_finding(c, cid, REPO, pr_a, HEAD, fp_same, "권장", "{}", "docs/a.md", "1",
                              "should-fix", "high", "pending_verify", blocking_level="non_blocking")
            llm_prom = {"lgtm": False, "findings": [
                {"file": "docs/a.md", "line": "1", "rule": "same-rule", "severity": "blocking", "confidence": "high",
                 "title": "차단 승격", "problem": "p", "fix": "f", "evidence": "e"},
            ]}
            with (patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "pr_author_identity", return_value={"login": "w", "assignees": []}),
                  patch.object(ghclient, "collect_author_replies", return_value=[]),
                  patch.object(ghclient, "pr_conversation", return_value=""),
                  patch.object(ghclient, "pr_changed_files", return_value=["docs/a.md"]),
                  patch.object(prdiff, "fetch", return_value="diff --git a/docs/a.md b/docs/a.md\n+x\n"),
                  patch.object(worktree, "make_worktree", return_value=self.tmp.name),
                  patch.object(worktree, "remove_worktree", return_value=None),
                  patch.object(engines, "stamp", return_value={"model": "gpt-6.2-sol", "effort": ""}),
                  patch.object(engines, "run_json", return_value=llm_prom)):
                reviewer.process(c, c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone())
            row = c.execute("SELECT status, severity, blocking_level FROM findings WHERE fp=?", (fp_same,)).fetchone()
            self.assertEqual((row["status"], row["severity"], row["blocking_level"]), ("pending_verify", "blocking", "blocking"))
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (cid,)).fetchone()["status"], "verifying")

        # (b) Cross-card PR-wide in-flight ceiling: ceiling=1, U=0, two DRYRUN cards racing -> total POST == 1, U == 1
        pr_b = 807
        pol_c1 = {**profiles.policy_for_repo(REPO), "hard_open_blocking_ceiling": 1}
        with db.connect() as c:
            ca_id = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_b}:review:{HEAD}:a", "review", REPO, pr_b, "commented", HEAD,
                                   payload={"author": "w", "review_policy": pol_c1})
            cb_id = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_b}:review:{HEAD}:b", "review", REPO, pr_b, "commented", HEAD,
                                   payload={"author": "w", "review_policy": pol_c1})
            db.upsert_finding(c, ca_id, REPO, pr_b, HEAD, f"{REPO}#{pr_b}:docs/a.md:b1", "A", "{}", "docs/a.md", "1",
                              "blocking", "high", "posted", blocking_level="blocking")
            db.upsert_finding(c, cb_id, REPO, pr_b, HEAD, f"{REPO}#{pr_b}:docs/b.md:b2", "B", "{}", "docs/b.md", "1",
                              "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE pr_number=?", (pr_b,))

        started = threading.Event()
        release = threading.Event()
        posted = []
        race_res = {}

        def slow_post_b(_r, _p, b):
            posted.append(b)
            started.set()
            release.wait(timeout=5)
            return f"https://github.com/{REPO}/pull/{pr_b}#issuecomment-{len(posted)}"

        def run_ca():
            with db.connect() as c1:
                race_res["a"] = commenter.publish_dryrun(c1, c1.execute("SELECT * FROM cards WHERE id=?", (ca_id,)).fetchone())

        def run_cb():
            started.wait(timeout=5)
            with db.connect() as c2:
                race_res["b"] = commenter.publish_dryrun(c2, c2.execute("SELECT * FROM cards WHERE id=?", (cb_id,)).fetchone())
            release.set()

        with (patch.object(ghclient, "pr_view", return_value=pr_info),
              patch.object(ghclient, "my_login", return_value="bot-me"),
              patch.object(ghclient, "list_review_comments_strict", return_value=[]),
              patch.object(ghclient, "pr_comment", side_effect=slow_post_b)):
            ta = threading.Thread(target=run_ca)
            tb = threading.Thread(target=run_cb)
            ta.start()
            tb.start()
            ta.join(timeout=10)
            tb.join(timeout=10)
        self.assertEqual(len(posted), 1)
        self.assertTrue(race_res.get("a"))
        self.assertFalse(race_res.get("b"))
        with db.connect() as c:
            self.assertEqual(db.open_my_blocking_count(c, REPO, pr_b), 1)

        # (c) Auto-post (commenter.process, global live mode) enforces hard ceiling=1 when U=1 -> POST 0, U=1
        pr_c = 808
        pol_auto = {**profiles.policy_for_repo(REPO), "comment_policy": "global", "hard_open_blocking_ceiling": 1}
        with db.connect() as c:
            c_old = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_c}:review:{HEAD}:old", "review", REPO, pr_c, "commented", HEAD,
                                   payload={"author": "w", "review_policy": pol_auto})
            db.upsert_finding(c, c_old, REPO, pr_c, HEAD, f"{REPO}#{pr_c}:docs/a.md:open1", "기존", "{}", "docs/a.md", "1",
                              "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id=? WHERE card_id=?",
                      (f"https://github.com/{REPO}/pull/{pr_c}#issuecomment-1", c_old))
            c_new = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_c}:review:{HEAD}:new", "review", REPO, pr_c, "commenting", HEAD,
                                   payload={"author": "w", "review_policy": pol_auto})
            db.upsert_finding(c, c_new, REPO, pr_c, HEAD, f"{REPO}#{pr_c}:docs/b.md:new1", "초과", "{}", "docs/b.md", "1",
                              "blocking", "high", "confirmed", blocking_level="blocking")
            with (patch.object(reviewer, "refresh_author_decisions"),
                  patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments", return_value=[]),
                  patch.object(ghclient, "pr_comment", side_effect=AssertionError("auto-post must honor ceiling"))):
                commenter.process(c, c.execute("SELECT * FROM cards WHERE id=?", (c_new,)).fetchone())
            self.assertEqual(db.open_my_blocking_count(c, REPO, pr_c), 1)
            self.assertIsNotNone(c.execute("SELECT 1 FROM events WHERE type='comment_ceiling_deferred'").fetchone())

    def test_r3_5_empty_epic_roots_rejects_unchanged_other_epic_files(self):
        wt = Path(self.tmp.name)
        (wt / "docs").mkdir(parents=True, exist_ok=True)
        (wt / "epics/other").mkdir(parents=True, exist_ok=True)
        (wt / "docs/a.md").write_text("# Doc A\n", encoding="utf-8")
        (wt / "epics/other/prd.md").write_text("# Other Epic\n", encoding="utf-8")
        plan = doc_planner.build_plan(REPO, 808, str(wt), "diff --git a/docs/a.md b/docs/a.md\n+x\n", ["docs/a.md"], {})
        self.assertEqual(plan["epic_roots"], [])
        rel = reviewer._validate_doc_related(
            {
                "file": "docs/a.md",
                "related": [
                    {"file": "epics/other/prd.md", "line": "1"},
                    {"file": "docs/a.md", "line": "1"},
                ],
            },
            plan,
            str(wt),
        )
        self.assertEqual(rel, [])

    def test_r3_6_two_archived_non_blocking_decisions_stay_commented_until_both_resolved(self):
        pr_num = 809
        head2 = "2" * 40
        with db.connect() as c:
            c_old = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}", "review", REPO, pr_num, "archived", HEAD,
                                   payload={"review_policy": profiles.policy_for_repo(REPO)})
            fp1 = f"{REPO}#{pr_num}:docs/a.md:sf1"
            fp2 = f"{REPO}#{pr_num}:docs/b.md:sf2"
            db.upsert_finding(c, c_old, REPO, pr_num, HEAD, fp1, "권장1", "{}", "docs/a.md", "1",
                              "should-fix", "high", "defer_pending", blocking_level="non_blocking")
            db.upsert_finding(c, c_old, REPO, pr_num, HEAD, fp2, "권장2", "{}", "docs/b.md", "1",
                              "should-fix", "high", "dismiss_pending", blocking_level="non_blocking")
            fid1 = c.execute("SELECT id FROM findings WHERE fp=?", (fp1,)).fetchone()["id"]
            fid2 = c.execute("SELECT id FROM findings WHERE fp=?", (fp2,)).fetchone()["id"]
            c.execute("UPDATE findings SET comment_id=? WHERE id=?", (f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-1", fid1))
            c.execute("UPDATE findings SET comment_id=? WHERE id=?", (f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-2", fid2))
            c_latest = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{head2}", "review", REPO, pr_num, "commented", head2,
                                      payload={"review_policy": profiles.policy_for_repo(REPO)})
        pr_ok = {"state": "OPEN", "isDraft": False, "headRefOid": head2}
        with patch.object(ghclient, "pr_view", return_value=pr_ok), \
             patch.object(dashboard, "_kick_fast_stages"):
            r1 = dashboard.do_finding_action_detail("accept_author_decision", fid1, card_id=c_latest, head_sha=head2)
            self.assertTrue(r1["ok"], r1)
            self.assertFalse(r1["transitioned"])
            with db.connect() as c:
                self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (c_latest,)).fetchone()["status"], "commented")
            r2 = dashboard.do_finding_action_detail("accept_author_decision", fid2, card_id=c_latest, head_sha=head2)
            self.assertTrue(r2["ok"], r2)
            self.assertTrue(r2["transitioned"])
            with db.connect() as c:
                self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (c_latest,)).fetchone()["status"], "done")
                self.assertEqual(c.execute("SELECT status FROM findings WHERE id=?", (fid1,)).fetchone()["status"], "deferred")
                self.assertEqual(c.execute("SELECT status FROM findings WHERE id=?", (fid2,)).fetchone()["status"], "dismissed")

    def test_r3_7_rereview_does_not_heal_reopened_dryrun_with_prior_round_url(self):
        pr_num = 810
        head2 = "2" * 40
        old_url = f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-810"
        fp = f"{REPO}#{pr_num}:docs/a.md:reopen-heal"
        pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": head2,
                   "title": "Doc", "url": f"https://github.com/{REPO}/pull/{pr_num}",
                   "author": {"login": "writer"}, "assignees": [], "baseRefName": "master", "headRefName": "feat/doc"}
        with db.connect() as c:
            c1 = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}", "review", REPO, pr_num, "commented", HEAD,
                                payload={"author": "writer", "review_policy": profiles.policy_for_repo(REPO)})
            db.upsert_finding(c, c1, REPO, pr_num, HEAD, fp, "재발", json.dumps({"problem": "p", "fix": "f"}),
                              "docs/a.md", "1", "blocking", "high", "resolved", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (old_url, fp))
            db.log_event(c, "comment_dryrun_published", f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}",
                         {"fps": [fp], "url": old_url, "body": "old"})
            c2 = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{head2}", "review", REPO, pr_num, "commenting", head2,
                                payload={"author": "writer", "review_policy": profiles.policy_for_repo(REPO)})
            db.revalidate_finding(c, c2, REPO, pr_num, head2, fp, "재발", json.dumps({"problem": "p", "fix": "f"}),
                                  "docs/a.md", "1", "blocking", "high", blocking_level="blocking")
            c.execute("UPDATE findings SET status='confirmed' WHERE fp=?", (fp,))
            with (patch.object(reviewer, "refresh_author_decisions"),
                  patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments", return_value=[])):
                commenter.process(c, c.execute("SELECT * FROM cards WHERE id=?", (c2,)).fetchone())
            # Now run router.create_rereview BEFORE manual publish -> MUST NOT heal to old_url!
            with patch.object(ghclient, "pr_view", return_value=pr_info):
                router.create_rereview(c, c2, "codex")
            row = c.execute("SELECT status, comment_id FROM findings WHERE fp=?", (fp,)).fetchone()
            self.assertEqual(row["status"], "superseded")
            self.assertEqual(row["comment_id"], "DRYRUN")
            self.assertEqual(db.open_my_blocking_count(c, REPO, pr_num), 0)

    def test_r4_1_cross_process_long_post_blocks_duplicate_even_after_301s(self):
        pr_num = 901
        pr_open = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD, "author": {"login": "writer"}, "assignees": []}
        with db.connect() as c:
            cid = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}", "review", REPO, pr_num, "commented", HEAD,
                                 payload={"author": "writer", "review_policy": profiles.policy_for_repo(REPO)})
            db.upsert_finding(c, cid, REPO, pr_num, HEAD, f"{REPO}#{pr_num}:docs/a.md:b1", "차단", "{}",
                              "docs/a.md", "1", "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE card_id=?", (cid,))

        ready_flag = Path(self.tmp.name, "proc_a_ready")
        release_flag = Path(self.tmp.name, "proc_a_release")
        child_code = f"""
import time, json
from pathlib import Path
from unittest.mock import patch
from src import commenter, config, db, ghclient
config.CFG["db_path"] = {self.db_path!r}
pr_open = {pr_open!r}
def slow_post(_r, _p, _b):
    Path({str(ready_flag)!r}).write_text("ready")
    deadline = time.time() + 15
    while not Path({str(release_flag)!r}).exists() and time.time() < deadline:
        time.sleep(0.05)
    return "https://github.com/{REPO}/pull/{pr_num}#issuecomment-901"
with db.connect() as c, \\
     patch.object(db, "now", return_value=1000.0), \\
     patch.object(ghclient, "pr_view", return_value=pr_open), \\
     patch.object(ghclient, "my_login", return_value="bot-me"), \\
     patch.object(ghclient, "list_review_comments_strict", return_value=[]), \\
     patch.object(ghclient, "pr_comment", side_effect=slow_post):
    ok = commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", ({cid},)).fetchone())
    assert ok, "child publish_dryrun must succeed"
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", child_code],
            cwd=str(Path(__file__).resolve().parents[1]),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = __import__("time").time() + 10
            while not ready_flag.exists() and __import__("time").time() < deadline:
                __import__("time").sleep(0.05)
            self.assertTrue(ready_flag.exists(), "child process did not reach pr_comment")
            # Separate OS process (parent) jumps clock +301s while child is still inside pr_comment -> MUST return False!
            with db.connect() as c, \
                 patch.object(db, "now", return_value=1301.0), \
                 patch.object(ghclient, "pr_view", return_value=pr_open), \
                 patch.object(ghclient, "my_login", return_value="bot-me"), \
                 patch.object(ghclient, "list_review_comments_strict", return_value=[]), \
                 patch.object(ghclient, "pr_comment", side_effect=AssertionError("second OS process must not duplicate POST")):
                self.assertFalse(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()))
        finally:
            release_flag.write_text("go")
            out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, f"child failed: {out}\n{err}")
        with db.connect() as c:
            self.assertEqual(db.open_my_blocking_count(c, REPO, pr_num), 1)

    def test_r4_2_rereview_does_not_steal_in_flight_finding_or_break_pr_ceiling(self):
        pr_num = 902
        pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD,
                   "title": "Doc", "url": f"https://github.com/{REPO}/pull/{pr_num}",
                   "author": {"login": "w"}, "assignees": [], "baseRefName": "master", "headRefName": "feat/doc"}
        posted_url = f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-902"
        with patch.dict(config.CFG["repo_profiles"][REPO], {"hard_open_blocking_ceiling": 1}, clear=False), \
             db.connect() as c:
            pol1 = profiles.policy_for_repo(REPO)
            ca = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}", "review", REPO, pr_num, "commented", HEAD,
                                payload={"author": "w", "review_policy": pol1})
            fp1 = f"{REPO}#{pr_num}:docs/a.md:b1"
            db.upsert_finding(c, ca, REPO, pr_num, HEAD, fp1, "차단 1", "{}", "docs/a.md", "1",
                              "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE fp=?", (fp1,))

            def post_while_rereview_and_reviewer_run(_r, _p, _b):
                with db.connect() as c2:
                    cb = router.create_rereview(c2, ca, "codex")
                    self.assertEqual(db.in_flight_blocking_count(c2, REPO, pr_num, exclude_card_id=cb), 1)
                    # Even direct revalidate_finding on same fp must refuse to steal in-flight row
                    self.assertEqual(
                        db.revalidate_finding(c2, cb, REPO, pr_num, HEAD, fp1, "변경", "{}", "docs/a.md", "1",
                                              "blocking", "high", blocking_level="blocking"),
                        "in_flight",
                    )
                    # reviewer.process on cb sees U=1 (from in-flight reservation) >= ceiling=1 -> skips LLM!
                    with (patch.object(ghclient, "pr_view", return_value=pr_info),
                          patch.object(ghclient, "pr_author_identity", return_value={"login": "w", "assignees": []}),
                          patch.object(ghclient, "collect_author_replies", return_value=[]),
                          patch.object(ghclient, "pr_conversation", return_value=""),
                          patch.object(ghclient, "pr_changed_files", return_value=["docs/a.md"]),
                          patch.object(prdiff, "fetch", return_value="diff --git a/docs/a.md b/docs/a.md\n+x\n"),
                          patch.object(worktree, "make_worktree", return_value=self.tmp.name),
                          patch.object(worktree, "remove_worktree", return_value=None),
                          patch.object(engines, "run_json", side_effect=AssertionError("ceiling reached via in-flight"))):
                        reviewer.process(c2, c2.execute("SELECT * FROM cards WHERE id=?", (cb,)).fetchone())
                return posted_url

            with (patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=[]),
                  patch.object(ghclient, "pr_comment", side_effect=post_while_rereview_and_reviewer_run)):
                self.assertTrue(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (ca,)).fetchone()))
            f1 = c.execute("SELECT card_id, status, comment_id FROM findings WHERE fp=?", (fp1,)).fetchone()
            self.assertEqual((f1["card_id"], f1["status"], f1["comment_id"]), (ca, "posted", posted_url))
            self.assertEqual(db.open_my_blocking_count(c, REPO, pr_num), 1)
            # R5 #3: latest card skipped due to in-flight reservation stays commented (never done!)
            latest_cb = c.execute(
                "SELECT status FROM cards WHERE repo=? AND pr_number=? AND kind='review' AND id>? ORDER BY id DESC LIMIT 1",
                (REPO, pr_num, ca),
            ).fetchone()
            self.assertEqual(latest_cb["status"], "commented")

    def test_r4_3_lost_response_recovery_rejects_mid_post_mutated_row(self):
        pr_num = 903
        pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD, "author": {"login": "w"}, "assignees": []}
        landed_url = f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-903"
        sent = []
        with db.connect() as c:
            cid = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}", "review", REPO, pr_num, "commented", HEAD,
                                 payload={"author": "w", "review_policy": profiles.policy_for_repo(REPO)})
            fp1 = f"{REPO}#{pr_num}:docs/a.md:mut"
            db.upsert_finding(c, cid, REPO, pr_num, HEAD, fp1, "원본 제목", json.dumps({"problem": "old", "fix": "old-fix"}),
                              "docs/a.md", "1", "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE fp=?", (fp1,))

            def mutate_and_lose_response(_r, _p, b):
                sent.append(b)
                with db.connect() as c2:
                    c2.execute(
                        "UPDATE findings SET title='새 제목', body=?, updated_at=updated_at+5 WHERE fp=?",
                        (json.dumps({"problem": "new", "fix": "new-fix"}), fp1),
                    )
                raise ghclient.GhError("lost response")

            with (patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=[]),
                  patch.object(ghclient, "pr_comment", side_effect=mutate_and_lose_response)):
                with self.assertRaises(ghclient.GhError):
                    commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone())
            landed = [{"id": 903, "login": "bot-me", "html_url": landed_url, "body": sent[0]}]
            with (patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=landed),
                  patch.object(ghclient, "pr_comment", side_effect=AssertionError("must not repost"))):
                self.assertTrue(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()))
            row = c.execute("SELECT title, comment_id FROM findings WHERE fp=?", (fp1,)).fetchone()
            self.assertEqual(row["title"], "새 제목")
            self.assertEqual(row["comment_id"], "DRYRUN")
            self.assertIsNotNone(c.execute("SELECT 1 FROM events WHERE type='comment_post_recovered_row_changed'").fetchone())

    def test_r4_4_late_nonce_settlement_does_not_rewind_last_published_head(self):
        pr_num = 904
        head_a, head_b = "a" * 40, "b" * 40
        url_a = f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-9041"
        url_b = f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-9042"
        with db.connect() as c:
            nonce_a = "oldnonce12345678"
            ca = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{head_a}", "review", REPO, pr_num, "archived", head_a,
                                payload={"author": "w", "review_policy": profiles.policy_for_repo(REPO)})
            fp_a = f"{REPO}#{pr_num}:docs/a.md:ra"
            db.upsert_finding(c, ca, REPO, pr_num, head_a, fp_a, "A", "{}", "docs/a.md", "1",
                              "blocking", "high", "posted", blocking_level="blocking")
            fid_a = c.execute("SELECT id FROM findings WHERE fp=?", (fp_a,)).fetchone()["id"]
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE id=?", (fid_a,))
            db.merge_payload(c, ca, {"pending_post": {"nonce": nonce_a, "ids": [fid_a], "head": head_a, "in_flight": False, "at": 1}})

            cb = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{head_b}", "review", REPO, pr_num, "commented", head_b,
                                payload={"author": "w", "review_policy": profiles.policy_for_repo(REPO)})
            fp_b = f"{REPO}#{pr_num}:docs/b.md:rb"
            db.upsert_finding(c, cb, REPO, pr_num, head_b, fp_b, "B", "{}", "docs/b.md", "1",
                              "blocking", "high", "posted", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (url_b, fp_b))
            db.set_last_published_head(c, REPO, pr_num, head_b, card_id=cb)
            self.assertEqual(db.get_last_published_head(c, REPO, pr_num), head_b)

            landed_a = [{"id": 9041, "login": "bot-me", "html_url": url_a, "body": f"old\n<!-- hermes:post={nonce_a} -->"}]
            with (patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=landed_a),
                  patch.object(ghclient, "pr_comment", side_effect=AssertionError("0 POST expected"))):
                self.assertTrue(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (ca,)).fetchone()))
            self.assertEqual(c.execute("SELECT comment_id FROM findings WHERE id=?", (fid_a,)).fetchone()["comment_id"], url_a)
            self.assertEqual(db.get_last_published_head(c, REPO, pr_num), head_b)

    def test_r4_5_owner_retry_uses_strict_comments_and_never_duplicates_on_fetch_error(self):
        pr_num = 905
        pol_live = {**profiles.policy_for_repo(REPO), "comment_policy": "global"}
        fp = f"{REPO}#{pr_num}:docs/a.md:own-strict"
        old_url = f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-905"
        old_com = [{"id": 905, "login": "bot-me", "html_url": old_url, "body": f"old\n<!-- hermes:fp={fp} -->"}]
        with db.connect() as c:
            cid = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}", "review", REPO, pr_num, "commenting", HEAD,
                                 payload={"author": "w", "review_policy": pol_live})
            db.upsert_finding(c, cid, REPO, pr_num, HEAD, fp, "제목", "{}", "docs/a.md", "1",
                              "blocking", "high", "confirmed", blocking_level="blocking")
            # Attempt 1: my_login fails -> sets owner_check_pending & stays commenting
            with (patch.object(reviewer, "refresh_author_decisions"),
                  patch.object(ghclient, "my_login", return_value=""),
                  patch.object(ghclient, "list_review_comments", return_value=old_com),
                  patch.object(ghclient, "pr_comment", side_effect=AssertionError("must not post"))):
                commenter.process(c, c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone())
            self.assertTrue(json.loads(c.execute("SELECT payload FROM cards WHERE id=?", (cid,)).fetchone()["payload"]).get("owner_check_pending"))
            # Attempt 2: my_login recovers, but strict list fails -> stays commenting, POST 0!
            with (patch.object(reviewer, "refresh_author_decisions"),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", side_effect=ghclient.GhError("gh exit 1")),
                  patch.object(ghclient, "pr_comment", side_effect=AssertionError("must not duplicate on fetch error"))):
                commenter.process(c, c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone())
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (cid,)).fetchone()["status"], "commenting")
            self.assertIsNotNone(c.execute("SELECT 1 FROM events WHERE type='comment_comments_fetch_deferred'").fetchone())

    def test_r4_6_autopost_does_not_revive_mid_post_archived_card(self):
        pr_num = 906
        pol_live = {**profiles.policy_for_repo(REPO), "comment_policy": "global"}
        pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD, "author": {"login": "w"}, "assignees": []}
        posted_url = f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-906"
        fp = f"{REPO}#{pr_num}:docs/a.md:auto-arc"
        with db.connect() as c:
            cid = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}", "review", REPO, pr_num, "commenting", HEAD,
                                 payload={"author": "w", "review_policy": pol_live})
            db.upsert_finding(c, cid, REPO, pr_num, HEAD, fp, "제목", "{}", "docs/a.md", "1",
                              "blocking", "high", "confirmed", blocking_level="blocking")

            def post_while_operator_ignores(_r, _p, _b):
                dashboard.do_action("ignore", cid)
                return posted_url

            with (patch.object(reviewer, "refresh_author_decisions"),
                  patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments", return_value=[]),
                  patch.object(ghclient, "pr_comment", side_effect=post_while_operator_ignores)):
                commenter.process(c, c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone())
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (cid,)).fetchone()["status"], "archived")
            self.assertEqual(c.execute("SELECT comment_id FROM findings WHERE fp=?", (fp,)).fetchone()["comment_id"], posted_url)

    def test_r4_7_reopened_flag_survives_superseded_rereview_and_approver_records_review_loc(self):
        pr_num = 907
        head2 = "2" * 40
        old_url = f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-9070"
        new_url = f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-9071"
        fp = f"{REPO}#{pr_num}:docs/a.md:reopen-chain"
        pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": head2,
                   "title": "Doc", "url": f"https://github.com/{REPO}/pull/{pr_num}",
                   "author": {"login": "w"}, "assignees": [], "baseRefName": "master", "headRefName": "feat/doc"}
        old_com = [{"id": 9070, "login": "bot-me", "html_url": old_url, "body": f"old\n<!-- hermes:fp={fp} -->"}]
        with db.connect() as c:
            c1 = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}", "review", REPO, pr_num, "commented", HEAD,
                                payload={"author": "w", "review_policy": profiles.policy_for_repo(REPO)})
            db.upsert_finding(c, c1, REPO, pr_num, HEAD, fp, "재발", json.dumps({"problem": "p", "fix": "f"}),
                              "docs/a.md", "1", "blocking", "high", "resolved", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (old_url, fp))
            db.log_event(c, "comment_dryrun_published", f"pr-auto-review:{REPO}#{pr_num}:review:{HEAD}",
                         {"fps": [fp], "url": old_url, "body": "old"})
            # Round 2 reopens -> DRYRUN -> re-review supersedes it (still unpublished!)
            c2 = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{head2}", "review", REPO, pr_num, "commenting", head2,
                                payload={"author": "w", "review_policy": profiles.policy_for_repo(REPO)})
            db.revalidate_finding(c, c2, REPO, pr_num, head2, fp, "재발", json.dumps({"problem": "p", "fix": "f"}),
                                  "docs/a.md", "1", "blocking", "high", blocking_level="blocking")
            c.execute("UPDATE findings SET status='confirmed' WHERE fp=?", (fp,))
            with (patch.object(reviewer, "refresh_author_decisions"),
                  patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments", return_value=old_com)):
                commenter.process(c, c.execute("SELECT * FROM cards WHERE id=?", (c2,)).fetchone())
            with patch.object(ghclient, "pr_view", return_value=pr_info):
                c3 = router.create_rereview(c, c2, "codex")
            self.assertEqual(c.execute("SELECT status FROM findings WHERE fp=?", (fp,)).fetchone()["status"], "superseded")
            # Round 3 re-discovers same fp on c3 -> MUST preserve reopened_from_resolved across superseded!
            db.revalidate_finding(c, c3, REPO, pr_num, head2, fp, "재발", json.dumps({"problem": "p2", "fix": "f2"}),
                                  "docs/a.md", "1", "blocking", "high", blocking_level="blocking")
            self.assertEqual(json.loads(c.execute("SELECT body FROM findings WHERE fp=?", (fp,)).fetchone()["body"]).get("reopened_from_resolved"), head2)
            c.execute("UPDATE findings SET status='confirmed' WHERE fp=?", (fp,))
            db.set_status(c, c3, "commenting")
            with (patch.object(reviewer, "refresh_author_decisions"),
                  patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments", return_value=old_com)):
                commenter.process(c, c.execute("SELECT * FROM cards WHERE id=?", (c3,)).fetchone())
            r3 = c.execute("SELECT status, comment_id FROM findings WHERE fp=?", (fp,)).fetchone()
            self.assertEqual((r3["status"], r3["comment_id"]), ("posted", "DRYRUN"))
            self.assertEqual(db.open_my_blocking_count(c, REPO, pr_num), 0)
            posted = []
            with (patch.object(ghclient, "pr_view", return_value=pr_info),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=old_com),
                  patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b: posted.append(b) or new_url)):
                self.assertTrue(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (c3,)).fetchone()))
            self.assertEqual(len(posted), 1)
            self.assertEqual(c.execute("SELECT comment_id FROM findings WHERE fp=?", (fp,)).fetchone()["comment_id"], new_url)

        # R4 Should-Fix: approver records REST review_id and review_url on both approve_done and conflict event
        code_repo, code_pr = "zigbang/ceo-client", 908
        orig_url = f"https://github.com/{code_repo}/pull/{code_pr}#issuecomment-908"
        rev_url = f"https://github.com/{code_repo}/pull/{code_pr}#pullrequestreview-9991"
        with db.connect() as c:
            rev_id = db.upsert_card(
                c, f"pr-auto-review:{code_repo}#{code_pr}:review:{HEAD}", "review", code_repo, code_pr, "archived", HEAD,
                payload={"review_pipeline": "hybrid", "review_policy": {"profile_type": "code", "comment_policy": "global", "approval_allowed": True}},
            )
            db.reserve_attempt(c, f"pr-auto-review:{code_repo}#{code_pr}:review:{HEAD}", rev_id, code_repo, code_pr, HEAD)
            db.complete_attempt(c, f"pr-auto-review:{code_repo}#{code_pr}:review:{HEAD}",
                                file_diff_hashes={"src/a.ts": "h1"}, included_file_hashes={"src/a.ts": "h1"}, status="completed")
            fp_nb = f"{code_repo}#{code_pr}:src/a.ts:nb-revloc"
            db.upsert_finding(c, rev_id, code_repo, code_pr, HEAD, fp_nb, "비차단", "{}", "src/a.ts", "5",
                              "low", "high", "confirmed", blocking_level="non_blocking")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (orig_url, fp_nb))
            gate_id = db.upsert_card(
                c, f"pr-auto-review:{code_repo}#{code_pr}:approve:{HEAD}", "approve", code_repo, code_pr, "approving", HEAD,
                payload={"review_pipeline": "hybrid", "review_card_id": rev_id,
                         "review_policy": {"profile_type": "code", "comment_policy": "global", "approval_allowed": True}},
            )
            pr_ok = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD,
                     "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                     "author": {"login": "dev"}, "assignees": []}

            def approve_with_mid_dismiss(_r, _p, _b, commit_id=None):
                with db.connect() as c2:
                    c2.execute("UPDATE findings SET status='dismissed', updated_at=updated_at+1 WHERE fp=?", (fp_nb,))
                return json.dumps({"id": 9991, "html_url": rev_url, "commit_id": commit_id})

            with patch.dict(config.CFG, {"dry_run_approve": False}, clear=False), \
                 patch.object(ghclient, "pr_view", return_value=pr_ok), \
                 patch.object(ghclient, "my_approved", return_value=False), \
                 patch.object(ghclient, "pr_approve", side_effect=approve_with_mid_dismiss), \
                 patch.object(ghclient, "list_review_comments", return_value=[]):
                approver.process_gate(c, c.execute("SELECT * FROM cards WHERE id=?", (gate_id,)).fetchone())
            ev_chg = json.loads(c.execute("SELECT detail FROM events WHERE type='deferred_row_changed_during_send' ORDER BY id DESC LIMIT 1").fetchone()["detail"])
            ev_done = json.loads(c.execute("SELECT detail FROM events WHERE type='approve_done' ORDER BY id DESC LIMIT 1").fetchone()["detail"])
            self.assertEqual((ev_chg.get("review_id"), ev_chg.get("review_url")), (9991, rev_url))
            self.assertEqual((ev_done.get("review_id"), ev_done.get("review_url")), (9991, rev_url))

    def test_r5_should_fixes_db_adjacent_lock_and_reattach_reopened_head(self):
        # R5 #1: lock path sits beside DB file and is invariant across different TMPDIR values
        with db.connect() as c:
            pk = commenter._publish_key(c, 42)
            with patch.dict(os.environ, {"TMPDIR": "/tmp/tmpdir-alpha"}, clear=False):
                lp1 = commenter._publish_lock_path(pk)
            with patch.dict(os.environ, {"TMPDIR": "/tmp/tmpdir-beta"}, clear=False):
                lp2 = commenter._publish_lock_path(pk)
            self.assertEqual(lp1, lp2)
            self.assertTrue(lp1.startswith(os.path.join(os.path.realpath(self.tmp.name), ".publish-locks")))

        # R5 #8: resolved -> reopened on head B -> archived pending_verify -> reattached to head C -> posts fresh!
        pr_num = 909
        head_a, head_b, head_c = "a" * 40, "b" * 40, "c" * 40
        old_url = f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-9090"
        new_url = f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-9091"
        fp = f"{REPO}#{pr_num}:docs/a.md:reattach-reopen"
        pr_c = {"state": "OPEN", "isDraft": False, "headRefOid": head_c, "author": {"login": "w"}, "assignees": []}
        old_com = [{"id": 9090, "login": "bot-me", "html_url": old_url, "body": f"old\n<!-- hermes:fp={fp} -->"}]
        with db.connect() as c:
            ca = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{head_a}", "review", REPO, pr_num, "archived", head_a,
                                payload={"author": "w", "review_policy": profiles.policy_for_repo(REPO)})
            db.upsert_finding(c, ca, REPO, pr_num, head_a, fp, "재발", json.dumps({"problem": "p", "fix": "f"}),
                              "docs/a.md", "1", "blocking", "high", "resolved", blocking_level="blocking")
            c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (old_url, fp))
            cb = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{head_b}", "review", REPO, pr_num, "archived", head_b,
                                payload={"author": "w", "review_policy": profiles.policy_for_repo(REPO)})
            db.revalidate_finding(c, cb, REPO, pr_num, head_b, fp, "재발", json.dumps({"problem": "p2", "fix": "f2"}),
                                  "docs/a.md", "1", "blocking", "high", blocking_level="blocking")
            fid = c.execute("SELECT id FROM findings WHERE fp=?", (fp,)).fetchone()["id"]
            # Card C reattaches interrupted pending_verify finding to head_c
            cc = db.upsert_card(c, f"pr-auto-review:{REPO}#{pr_num}:review:{head_c}", "review", REPO, pr_num, "commenting", head_c,
                                payload={"author": "w", "review_policy": profiles.policy_for_repo(REPO)})
            self.assertTrue(db.reattach_finding(c, fid, cc, "pending_verify", head_sha=head_c))
            self.assertEqual(json.loads(c.execute("SELECT body FROM findings WHERE id=?", (fid,)).fetchone()["body"]).get("reopened_from_resolved"), head_c)
            c.execute("UPDATE findings SET status='confirmed' WHERE id=?", (fid,))
            with (patch.object(reviewer, "refresh_author_decisions"),
                  patch.object(ghclient, "pr_view", return_value=pr_c),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments", return_value=old_com)):
                commenter.process(c, c.execute("SELECT * FROM cards WHERE id=?", (cc,)).fetchone())
            after_dry = c.execute("SELECT status, comment_id FROM findings WHERE id=?", (fid,)).fetchone()
            self.assertEqual((after_dry["status"], after_dry["comment_id"]), ("posted", "DRYRUN"))
            posted = []
            with (patch.object(ghclient, "pr_view", return_value=pr_c),
                  patch.object(ghclient, "my_login", return_value="bot-me"),
                  patch.object(ghclient, "list_review_comments_strict", return_value=old_com),
                  patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b: posted.append(b) or new_url)):
                self.assertTrue(commenter.publish_dryrun(c, c.execute("SELECT * FROM cards WHERE id=?", (cc,)).fetchone()))
            self.assertEqual(len(posted), 1)
            self.assertEqual(c.execute("SELECT comment_id FROM findings WHERE id=?", (fid,)).fetchone()["comment_id"], new_url)

    def test_doc_planner_recognizes_formal_artifacts_and_excludes_mutation_from_same_epic(self):
        self.assertEqual(doc_planner.artifact_type("epics/PH-1234/formal/refund.lean"), "formal")
        self.assertEqual(doc_planner.artifact_type("epics/PH-1234/formal/gate.tla"), "formal")
        self.assertEqual(doc_planner.artifact_type("epics/PH-1234/formal/MC_v1.cfg"), "formal")
        self.assertEqual(doc_planner.artifact_type("epics/PH-1234/formal/oracle.json"), "formal")
        self.assertEqual(doc_planner.artifact_type("epics/PH-1234/formal/findings.md"), "formal")
        self.assertEqual(doc_planner.artifact_type("epics/PH-1234/formal/mutation/bad.lean"), "formal")
        self.assertTrue(doc_planner._is_text("epics/PH-1234/formal/refund.lean"))
        self.assertTrue(doc_planner._is_text("epics/PH-1234/formal/gate.tla"))
        self.assertTrue(doc_planner._is_text("epics/PH-1234/formal/MC_v1.cfg"))

        wt_dir = Path(self.tmp.name, "wt-formal")
        (wt_dir / "epics/PH-1234/docs/prd").mkdir(parents=True)
        (wt_dir / "epics/PH-1234/formal/mutation").mkdir(parents=True)
        (wt_dir / "epics/PH-1234/docs/prd/prd.md").write_text("# PRD\nrule >= 50\n", encoding="utf-8")
        (wt_dir / "epics/PH-1234/formal/findings.md").write_text("# 정형 검증\n어긋남 없음\n", encoding="utf-8")
        (wt_dir / "epics/PH-1234/formal/oracle.json").write_text('[{"input": {"x": 50}, "expect": true}]\n', encoding="utf-8")
        (wt_dir / "epics/PH-1234/formal/refund.lean").write_text("theorem ok : True := trivial\n", encoding="utf-8")
        (wt_dir / "epics/PH-1234/formal/mutation/bad.lean").write_text("theorem bad : False := by decide\n", encoding="utf-8")

        changed = ["epics/PH-1234/docs/prd/prd.md"]
        plan = doc_planner.build_plan(REPO, 7001, str(wt_dir), "+rule >= 50", changed, profiles.DOC_POLICY)
        ctx = doc_planner.build_context(str(wt_dir), "+rule >= 50", changed, plan)
        self.assertIn("Same-epic artifact: epics/PH-1234/formal/findings.md", ctx)
        self.assertIn("Same-epic artifact: epics/PH-1234/formal/oracle.json", ctx)
        self.assertIn("Same-epic artifact: epics/PH-1234/formal/refund.lean", ctx)
        self.assertNotIn("formal/mutation/bad.lean", ctx)

    def test_doc_rereview_injects_rereview_metadata_into_plan_json(self):
        pr_num = 7002
        head_old = "1" * 40
        head_new = "2" * 40
        captured_prompts = []
        with db.connect() as c:
            old_card = db.upsert_card(
                c, f"pr-auto-review:{REPO}#{pr_num}:review:{head_old}", "review",
                REPO, pr_num, "commented", head_old,
                payload={"author": "writer", "review_policy": profiles.policy_for_repo(REPO)},
            )
            db.upsert_finding(
                c, old_card, REPO, pr_num, head_old, f"{REPO}#{pr_num}:epics/PH-1/docs/prd/prd.md:old-1",
                "기존 지적", json.dumps({"problem": "p", "fix": "f"}),
                "epics/PH-1/docs/prd/prd.md", "10", "blocking", "high", "posted",
                blocking_level="blocking",
            )
            c.execute(
                "UPDATE findings SET comment_id=? WHERE card_id=?",
                (f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-7002", old_card),
            )
            db.set_last_published_head(c, REPO, pr_num, head_old)
            new_card_id = db.upsert_card(
                c, f"pr-auto-review:{REPO}#{pr_num}:review:{head_new}", "review",
                REPO, pr_num, "intake", head_new,
                payload={"author": "writer", "title": "docs: update", "review_policy": profiles.policy_for_repo(REPO)},
            )
            db.set_engine(c, new_card_id, "codex")
            new_card = c.execute("SELECT * FROM cards WHERE id=?", (new_card_id,)).fetchone()
            wt_dir = Path(self.tmp.name, "wt-rereview")
            (wt_dir / "epics/PH-1/docs/prd").mkdir(parents=True)
            (wt_dir / "epics/PH-1/docs/prd/prd.md").write_text("# PRD\nupdated\n", encoding="utf-8")

            def _fake_run_json(prompt, *args, **kwargs):
                captured_prompts.append(prompt)
                if "judging the current state" in prompt:
                    return {"status": "resolved", "evidence": "", "reply_comment_id": "", "reply_evidence": "", "follow_up": ""}
                return {"lgtm": True, "summary": "ok", "intro": "", "needs_human_review": False, "human_review_reason": "", "findings": []}

            pr_info_new = {"state": "OPEN", "isDraft": False, "headRefOid": head_new, "author": {"login": "writer"}, "assignees": []}
            with (
                patch.object(ghclient, "pr_view", return_value=pr_info_new),
                patch.object(ghclient, "pr_author_identity", return_value={"login": "writer", "assignees": []}),
                patch.object(ghclient, "collect_author_replies", return_value=[]),
                patch.object(ghclient, "pr_conversation", return_value=""),
                patch.object(ghclient, "pr_changed_files", return_value=["epics/PH-1/docs/prd/prd.md"]),
                patch.object(prdiff, "fetch", return_value="diff --git a/epics/PH-1/docs/prd/prd.md b/epics/PH-1/docs/prd/prd.md\n+updated\n"),
                patch.object(worktree, "make_worktree", return_value=str(wt_dir)),
                patch.object(worktree, "remove_worktree", return_value=None),
                patch.object(worktree, "changed_files_between", return_value={"epics/PH-1/docs/prd/prd.md"}),
                patch.object(worktree, "changed_hunks_between", return_value={"epics/PH-1/docs/prd/prd.md": [(1, 2)]}),
                patch.object(engines, "stamp", return_value={"model": "gpt-6.2-sol", "effort": ""}),
                patch.object(engines, "run_json", side_effect=_fake_run_json),
            ):
                reviewer.process(c, new_card)

        review_prompts = [p for p in captured_prompts if "review mode:" in p]
        self.assertEqual(len(review_prompts), 1)
        self.assertIn('"is_rereview": true', review_prompts[0])
        self.assertIn('"changed_since_last_review"', review_prompts[0])
        self.assertIn('"rereview_convergence_exempt": false', review_prompts[0])
        self.assertIn("epics/PH-1/docs/prd/prd.md", review_prompts[0])

    def test_doc_prompts_include_formal_boundary_domain_and_rereview_convergence_rules(self):
        doc_review = Path(config.path("prompts/doc_review.md")).read_text(encoding="utf-8")
        doc_verify = Path(config.path("prompts/doc_verify.md")).read_text(encoding="utf-8")
        self.assertIn("formal/mutation", doc_review)
        self.assertIn("oracle.json", doc_review)
        self.assertIn("is_rereview", doc_review)
        self.assertIn("cross-doc-drift", doc_review)
        self.assertIn(">=", doc_review)
        self.assertIn("formal/mutation", doc_verify)

    def test_doc_verify_preserves_open_po_contradiction_exception(self):
        doc_verify = Path(config.path("prompts/doc_verify.md")).read_text(encoding="utf-8")
        clause = doc_verify.split("or flags open PO decision items", 1)[1].splitlines()[0]
        self.assertIn("contradict", clause)

    def test_doc_planner_preserves_review_mode_when_formal_accompanies_primary_artifact(self):
        wt_dir = Path(self.tmp.name, "wt-formal-modes")
        (wt_dir / "epics/PH-6546/docs/prd").mkdir(parents=True)
        (wt_dir / "epics/PH-6546/spec").mkdir(parents=True)
        (wt_dir / "epics/PH-6546/AC").mkdir(parents=True)
        (wt_dir / "epics/PH-6546/formal").mkdir(parents=True)
        (wt_dir / "epics/PH-6546/docs/prd/prd.md").write_text("# PRD\n", encoding="utf-8")
        (wt_dir / "epics/PH-6546/spec/api.md").write_text("# Spec\n", encoding="utf-8")
        (wt_dir / "epics/PH-6546/AC/feature.feature").write_text("Feature: test\n", encoding="utf-8")
        (wt_dir / "epics/PH-6546/formal/findings.md").write_text("# Formal\n", encoding="utf-8")

        prd_plan = doc_planner.build_plan(
            REPO, 6546, str(wt_dir), "+prd",
            ["epics/PH-6546/docs/prd/prd.md", "epics/PH-6546/formal/findings.md"],
            profiles.DOC_POLICY,
        )
        self.assertEqual(prd_plan["shape"], "prd_only")
        self.assertEqual(prd_plan["review_mode"], "prd_quality")

        spec_plan = doc_planner.build_plan(
            REPO, 6547, str(wt_dir), "+spec",
            ["epics/PH-6546/spec/api.md", "epics/PH-6546/formal/findings.md"],
            profiles.DOC_POLICY,
        )
        self.assertEqual(spec_plan["review_mode"], "implementation_readiness")

        ac_plan = doc_planner.build_plan(
            REPO, 6548, str(wt_dir), "+ac",
            ["epics/PH-6546/AC/feature.feature", "epics/PH-6546/formal/findings.md"],
            profiles.DOC_POLICY,
        )
        self.assertEqual(ac_plan["review_mode"], "testability")

    def test_doc_rereview_intersects_changed_files_includes_hunks_and_flags_convergence_exempt(self):
        pr_num = 7003
        head_old = "3" * 40
        head_new = "4" * 40
        captured_prompts = []
        pol_cap1 = {**profiles.policy_for_repo(REPO), "max_findings": 1}
        with db.connect() as c:
            old_card = db.upsert_card(
                c, f"pr-auto-review:{REPO}#{pr_num}:review:{head_old}", "review",
                REPO, pr_num, "commented", head_old,
                payload={"author": "writer", "review_policy": pol_cap1},
            )
            db.upsert_finding(
                c, old_card, REPO, pr_num, head_old, f"{REPO}#{pr_num}:epics/PH-1/docs/prd/prd.md:cap-1",
                "기존 지적", json.dumps({"problem": "p", "fix": "f"}),
                "epics/PH-1/docs/prd/prd.md", "10", "blocking", "high", "posted",
                blocking_level="blocking",
            )
            c.execute(
                "UPDATE findings SET comment_id=? WHERE card_id=?",
                (f"https://github.com/{REPO}/pull/{pr_num}#issuecomment-7003", old_card),
            )
            db.set_last_published_head(c, REPO, pr_num, head_old)
            new_card_id = db.upsert_card(
                c, f"pr-auto-review:{REPO}#{pr_num}:review:{head_new}", "review",
                REPO, pr_num, "intake", head_new,
                payload={"author": "writer", "title": "docs: update", "review_policy": pol_cap1},
            )
            db.set_engine(c, new_card_id, "codex")
            new_card = c.execute("SELECT * FROM cards WHERE id=?", (new_card_id,)).fetchone()
            wt_dir = Path(self.tmp.name, "wt-rereview-2")
            (wt_dir / "epics/PH-1/docs/prd").mkdir(parents=True)
            (wt_dir / "epics/PH-1/docs/prd/prd.md").write_text("# PRD\nupdated\n", encoding="utf-8")

            def _fake_run_json(prompt, *args, **kwargs):
                captured_prompts.append(prompt)
                if "judging the current state" in prompt:
                    return {"status": "resolved", "evidence": "", "reply_comment_id": "", "reply_evidence": "", "follow_up": ""}
                return {"lgtm": True, "summary": "ok", "intro": "", "needs_human_review": False, "human_review_reason": "", "findings": []}

            pr_info_new = {"state": "OPEN", "isDraft": False, "headRefOid": head_new, "author": {"login": "writer"}, "assignees": []}
            with (
                patch.object(ghclient, "pr_view", return_value=pr_info_new),
                patch.object(ghclient, "pr_author_identity", return_value={"login": "writer", "assignees": []}),
                patch.object(ghclient, "collect_author_replies", return_value=[]),
                patch.object(ghclient, "pr_conversation", return_value=""),
                patch.object(ghclient, "pr_changed_files", return_value=["epics/PH-1/docs/prd/prd.md"]),
                patch.object(prdiff, "fetch", return_value="diff --git a/epics/PH-1/docs/prd/prd.md b/epics/PH-1/docs/prd/prd.md\n+updated\n"),
                patch.object(worktree, "make_worktree", return_value=str(wt_dir)),
                patch.object(worktree, "remove_worktree", return_value=None),
                patch.object(worktree, "changed_files_between", return_value={"epics/PH-1/docs/prd/prd.md", "epics/OTHER/unrelated.md"}),
                patch.object(
                    worktree,
                    "changed_hunks_between",
                    return_value={
                        "epics/PH-1/docs/prd/prd.md": [(10, 14)],
                        "epics/OTHER/unrelated.md": [(1, 5)],
                    },
                ),
                patch.object(engines, "stamp", return_value={"model": "gpt-6.2-sol", "effort": ""}),
                patch.object(engines, "run_json", side_effect=_fake_run_json),
            ):
                reviewer.process(c, new_card)

        review_prompts = [p for p in captured_prompts if "review mode:" in p]
        self.assertEqual(len(review_prompts), 1)
        plan_block = review_prompts[0].split("```json\n", 1)[1].split("\n```", 1)[0]
        plan_json = json.loads(plan_block)
        self.assertEqual(plan_json.get("changed_since_last_review"), ["epics/PH-1/docs/prd/prd.md"])
        self.assertEqual(plan_json.get("changed_hunks_since_last_review"), {"epics/PH-1/docs/prd/prd.md": [[10, 14]]})
        self.assertTrue(plan_json.get("rereview_convergence_exempt"))
        doc_review = Path(config.path("prompts/doc_review.md")).read_text(encoding="utf-8")
        self.assertIn("changed_hunks_since_last_review", doc_review)
        self.assertIn("rereview_convergence_exempt", doc_review)


if __name__ == "__main__":
    unittest.main()
