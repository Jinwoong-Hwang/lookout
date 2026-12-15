"""Tests for Focused Gap-Lens Rereview (`gap-lens-rereview`) loop termination."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from src import approver, commenter, config, dashboard, db, engines, ghclient, guidelines, handler, health, keys, router

REPO = "zigbang/zigbang-client"
PR = 9965
HEAD1 = "76aa63a03c8a7674f8754c0b2db8bb4236438078"
HEAD2 = "9999999999999999999999999999999999999999"


def _sample_pass_gap_result(*, missed: int = 1, needs: int = 1, non_blocking: int = 1) -> dict:
    groups = []
    if missed:
        groups.append({
            "group_id": "g1",
            "lens_key": "example-key",
            "gap_verdict": "likely_missed_blocker",
            "plain_title": "온라인 인증 서버 연결 장애가 오프라인으로 오분류되어 Sentry 보고 누락",
            "plain_problem": "CONNECTION_FAILURE가 isInternetReachable 확인 없이 즉시 true 반환",
            "plain_done_criteria": "온라인 상태에서는 보고하도록 분기 수정",
            "affected_files": ["packages/app/src/loginNetworkFailure.ts"],
            "gap_reason": "신규 도입 코드에서 온라인 장애 신호가 누락되는 회귀",
            "gap_code_evidence": "loginNetworkFailure.ts:25-27",
            "next_check_point": "호출자 app.tsx와 단위 테스트 의도 확인",
            "code_citations": [{
                "path": "packages/app/src/loginNetworkFailure.ts",
                "start_line": 24,
                "end_line": 29,
                "role": "CONNECTION_FAILURE 즉시 true 분기",
            }],
            "sources": [{
                "author_login": "breadceo (Lookout)",
                "url": f"https://github.com/{REPO}/pull/{PR}#issuecomment-7539734989",
                "path": "packages/app/src/loginNetworkFailure.ts",
                "line": "25",
            }],
        })
    if needs:
        groups.append({
            "group_id": "g2",
            "gap_verdict": "needs_check",
            "plain_title": "NetInfo reject 전파 여부 확인 필요",
            "plain_problem": "isInternetReachable() 예외 시 logger 크래시 가능성",
            "plain_done_criteria": "try/catch 보호 확인",
            "affected_files": ["packages/app/src/app.tsx"],
            "gap_reason": "상위 호출자 catch 여부 미확인",
            "gap_code_evidence": "app.tsx:125-128",
            "next_check_point": "app.tsx 상위 try/catch 확인",
            "code_citations": [],
            "sources": [],
        })
    if non_blocking:
        groups.append({
            "group_id": "g3",
            "gap_verdict": "contract_non_blocking",
            "plain_title": "단순 로깅 포맷 개선",
            "plain_problem": "참고 의견",
            "affected_files": ["packages/app/src/unrelated.ts"],
            "sources": [],
        })
    return {
        "mode": "pass_gap",
        "headline": "통과 간극 대조 결과",
        "groups": groups,
        "pass_gap": {
            "verdict_counts": {
                "likely_missed_blocker": missed,
                "needs_check": needs,
                "contract_non_blocking": non_blocking,
                "already_in_ledger": 0,
            },
            "recommended_action": {
                "action": "hold_and_recheck" if missed else ("verify_before_approve" if needs else "keep_pass"),
                "label": "승인 보류 · 차단 재검토 권장",
                "summary": "요약",
            },
        },
    }


class GapLensRereviewTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._db_path = os.path.join(self._tmp.name, "test.sqlite")
        self._orig_db = config.CFG["db_path"]
        self._orig_pipe = config.CFG.get("review_pipeline")
        config.CFG["db_path"] = self._db_path
        config.CFG["review_pipeline"] = "hybrid"
        db.init()
        self.c = self.enterContext(db.connect())

    def tearDown(self):
        config.CFG["db_path"] = self._orig_db
        if self._orig_pipe is not None:
            config.CFG["review_pipeline"] = self._orig_pipe
        self._tmp.cleanup()

    def _seed_approve_and_digest(self, *, missed=1, needs=1, non_blocking=1, head=HEAD1, prior_engine="agy"):
        rev_id = db.upsert_card(
            self.c, keys.review_key(REPO, PR, head), "review", REPO, PR, "archived",
            head_sha=head, base_sha="master",
            payload={
                "title": "fix: offline login sentry filter",
                "author": "alice",
                "review_pipeline": "hybrid",
                "hybrid_reviewer_engines": [prior_engine],
                "hybrid_reviewer_models": [{"slot": "primary", "engine": prior_engine, "model": "gemini-4-hydrogen-high", "effort": ""}],
            },
        )
        db.set_engine(self.c, rev_id, "auto")
        app_id = db.upsert_card(
            self.c, keys.approve_key(REPO, PR, head), "approve", REPO, PR, "approve_blocked",
            head_sha=head, blocked=1,
            payload={
                "title": "fix: offline login sentry filter",
                "author": "alice",
                "review_pipeline": "hybrid",
                "review_card_id": rev_id,
            },
        )
        res_json = json.dumps(_sample_pass_gap_result(missed=missed, needs=needs, non_blocking=non_blocking), ensure_ascii=False)
        cur = self.c.execute(
            """INSERT INTO pr_comment_digests
               (repo, pr_number, head_sha, status, engine, model, effort,
                comments_total, reviews_total, group_count, result_json, created_at, updated_at)
               VALUES (?, ?, ?, 'ready', 'claude', 'claude-opus-5-5', 'high', 5, 2, ?, ?, ?, ?)""",
            (REPO, PR, head, missed + needs + non_blocking, res_json, db.now(), db.now()),
        )
        digest_id = cur.lastrowid
        self.c.execute(
            """INSERT OR REPLACE INTO pr_health_signals
               (repo, pr_number, head_sha, dirty, refreshed_at, comments_total, reviews_total, metrics_json)
               VALUES (?, ?, ?, 0, ?, 5, 2, ?)""",
            (
                REPO, PR, head, db.now(),
                json.dumps({
                    "foreign_activity": {
                        "items": [{"author": "breadceo", "created_at": "2026-12-09T03:53:37Z", "updated_at": "2026-12-09T03:53:37Z"}],
                        "changes_requested_reviewers": [],
                    }
                }, ensure_ascii=False),
            ),
        )
        self.c.commit()
        return rev_id, app_id, digest_id

    def test_extract_gap_lens_and_create_rereview_includes_missed_and_needs_only(self):
        _, app_id, digest_id = self._seed_approve_and_digest(missed=1, needs=1, non_blocking=1, prior_engine="agy")
        spec = router.extract_gap_lens_spec(self.c, REPO, PR, HEAD1, digest_id=digest_id)
        self.assertIsNotNone(spec)
        self.assertEqual(spec["digest_id"], digest_id)
        self.assertEqual(spec["target_count"], 2)
        self.assertEqual(spec["missed_count"], 1)
        self.assertEqual(spec["needs_check_count"], 1)
        self.assertEqual(spec["exclude_engines"], ["agy"])
        self.assertEqual(
            spec["affected_files"],
            ["packages/app/src/loginNetworkFailure.ts", "packages/app/src/app.tsx"],
        )

        pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD1, "baseRefName": "master",
                   "title": "fix: offline login", "url": f"https://github.com/{REPO}/pull/{PR}",
                   "author": {"login": "alice"}, "headRefName": "feat/x"}
        with mock.patch.object(ghclient, "pr_view", return_value=pr_info):
            new_id = router.create_rereview(self.c, app_id, engines.AUTO_ENGINE, gap_lens_digest_id=digest_id)
        self.assertIsNotNone(new_id)
        new_card = self.c.execute("SELECT * FROM cards WHERE id=?", (new_id,)).fetchone()
        self.assertEqual(new_card["status"], "intake")
        p = json.loads(new_card["payload"])
        self.assertEqual(p["source"], "gap-lens-rereview")
        self.assertEqual(p["gap_lens"]["digest_id"], digest_id)
        self.assertEqual(p["gap_lens"]["target_count"], 2)
        self.assertEqual(p["review_policy"]["comment_policy"], "global")
        # Original approve_blocked card archived
        old_app = self.c.execute("SELECT status FROM cards WHERE id=?", (app_id,)).fetchone()
        self.assertEqual(old_app["status"], "archived")

        # Stopping a gap-lens-rereview card restores the archived approve_blocked card cleanly
        with mock.patch.object(dashboard, "worktree"):
            ok_stop = dashboard.do_action("stop", new_id)
        self.assertTrue(ok_stop)
        restored = self.c.execute("SELECT status, blocked FROM cards WHERE id=?", (app_id,)).fetchone()
        self.assertEqual((restored["status"], restored["blocked"]), ("approve_blocked", 1))

    def test_reused_result_external_only_and_stale_digest(self):
        _, _, original = self._seed_approve_and_digest(missed=1, needs=1, non_blocking=0)
        row = self.c.execute("SELECT * FROM pr_comment_digests WHERE id=?", (original,)).fetchone()
        result = json.loads(row["result_json"])
        result["groups"][1]["external_only"] = True
        self.c.execute("UPDATE pr_comment_digests SET result_json=? WHERE id=?", (json.dumps(result), original))
        reused = self.c.execute(
            """INSERT INTO pr_comment_digests
               (repo, pr_number, head_sha, status, engine, comments_total, reviews_total, reused_from_id, created_at, updated_at)
               VALUES (?, ?, ?, 'ready', 'agy', 5, 2, ?, ?, ?)""",
            (REPO, PR, HEAD1, original, db.now(), db.now())).lastrowid
        self.assertIsNone(router.extract_gap_lens_spec(self.c, REPO, PR, HEAD1, original))
        spec = router.extract_gap_lens_spec(self.c, REPO, PR, HEAD1, reused)
        self.assertEqual(spec["target_count"], 1)
        self.assertEqual(spec["digest_id"], reused)
        self.c.execute("UPDATE pr_health_signals SET comments_total=6")
        self.assertIsNone(router.extract_gap_lens_spec(self.c, REPO, PR, HEAD1, reused))

    def test_create_rereview_refuses_when_pass_gap_has_no_actionable_targets(self):
        _, app_id, digest_id = self._seed_approve_and_digest(missed=0, needs=0, non_blocking=2)
        pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD1, "baseRefName": "master",
                   "title": "t", "url": "https://github.com/o/r/pull/1", "author": {"login": "alice"}}
        with mock.patch.object(ghclient, "pr_view", return_value=pr_info):
            new_id = router.create_rereview(self.c, app_id, engines.AUTO_ENGINE, gap_lens_digest_id=digest_id)
        self.assertIsNone(new_id)
        still = self.c.execute("SELECT status FROM cards WHERE id=?", (app_id,)).fetchone()
        self.assertEqual(still["status"], "approve_blocked")

    def test_plan_review_gap_lens_scopes_files_injects_lens_and_picks_cross_family_deep(self):
        gpolicy = guidelines.load_policy()
        raw_diff = (
            "diff --git a/packages/app/src/loginNetworkFailure.ts b/packages/app/src/loginNetworkFailure.ts\n"
            "--- a/packages/app/src/loginNetworkFailure.ts\n+++ b/packages/app/src/loginNetworkFailure.ts\n"
            "@@ -1,3 +1,5 @@\n+export const check = () => true;\n"
            "diff --git a/packages/app/src/unrelated.ts b/packages/app/src/unrelated.ts\n"
            "--- a/packages/app/src/unrelated.ts\n+++ b/packages/app/src/unrelated.ts\n"
            "@@ -1,2 +1,3 @@\n+export const noise = 1;\n"
        )
        _, _, digest_id = self._seed_approve_and_digest(missed=1, needs=0, non_blocking=1, prior_engine="agy")
        spec = router.extract_gap_lens_spec(self.c, REPO, PR, HEAD1, digest_id=digest_id)
        self.assertIsNotNone(spec)

        # Register agy + claude with deep enabled on claude; exclude agy -> must pick claude on deep axis
        db.set_meta(self.c, db.AUTO_POOL, json.dumps({"agy": 80, "claude": 20}))
        db.set_meta(self.c, db.DEEP_MODELS, json.dumps({
            "claude": {"enabled": True, "model": "claude-opus-5-5", "effort": "high"},
            "agy": {"enabled": True, "model": "gemini-4-neon-high", "effort": ""},
        }))
        avail = {
            "agy": {"ready": True, "reason": ""},
            "claude": {"ready": True, "reason": ""},
            "codex": {"ready": False, "reason": "not installed"},
        }
        with mock.patch.object(engines, "availability", return_value=avail), \
             mock.patch.object(engines, "registered_engines", return_value=["agy", "claude"]):
            picked = engines.auto_reviewers_for_tier(
                self.c, gpolicy, "standard",
                commit_state=False,
                availability_fn=lambda: avail,
                prefer_exclude=set(spec["exclude_engines"]),
                force_model_axis="deep",
            )
            self.assertEqual(len(picked), 1)
            self.assertEqual(picked[0]["engine"], "claude")
            self.assertEqual(picked[0]["model"], "claude-opus-5-5")

            plan, slot_prompts = handler.plan_review(
                gpolicy,
                repo=REPO, pr_number=PR, title="fix", author="alice",
                base_ref="master", head_ref="feat/x", head_sha=HEAD1,
                raw_diff=raw_diff,
                previous_file_hashes={"packages/app/src/loginNetworkFailure.ts": "same", "packages/app/src/unrelated.ts": "same"},
                gap_lens=spec,
                auto_reviewers_fn=lambda _t: picked,
                availability_fn=lambda: avail,
            )

        self.assertTrue(plan["gap_lens_mode"])
        self.assertEqual(plan["tier"], "standard")
        self.assertEqual(plan["tier_reason"], "gap_lens_focus")
        self.assertFalse(plan["skip_new_exploration"])
        self.assertFalse(plan["partial_review"])
        self.assertEqual(plan["included_files"], ["packages/app/src/loginNetworkFailure.ts"])
        prompt_txt = next(iter(slot_prompts.values()))
        self.assertIn("집중 렌즈 재리뷰 모드 — 범위 고정", prompt_txt)
        self.assertIn("차단 여부 정면 판정", prompt_txt)
        self.assertIn("온라인 인증 서버 연결 장애", prompt_txt)
        self.assertNotIn("packages/app/src/unrelated.ts\n+++", prompt_txt)

    def test_gap_lens_cleared_terminates_approve_blocked_loop_and_invalidates_on_new_comment(self):
        """Q4: 0 blockers on gap-lens-rereview records gap_lens_resolution -> approver carries it
        to approve_blocked -> evaluate_foreign_gap_signal marks verified_clean=True & needs_confirm=False
        until a new foreign comment or new commit arrives."""
        _, app_id, digest_id = self._seed_approve_and_digest(missed=1, needs=1, non_blocking=0, prior_engine="agy")
        spec = router.extract_gap_lens_spec(self.c, REPO, PR, HEAD1, digest_id=digest_id)
        rev_key = keys.rereview_key(REPO, PR, HEAD1, app_id)
        rev_id = db.upsert_card(
            self.c, rev_key, "review", REPO, PR, "commenting",
            head_sha=HEAD1, base_sha="master",
            payload={
                "title": "fix: offline login",
                "author": "alice",
                "source": "gap-lens-rereview",
                "gap_lens": spec,
                "review_pipeline": "hybrid",
                "hybrid_reviewer_models": [{"slot": "primary", "engine": "claude", "model": "claude-opus-5-5", "effort": "high"}],
                "review_policy": {"profile_type": "code", "no_finding_terminal": "lgtm", "comment_policy": "global"},
            },
        )
        # Seed a non-blocking finding produced by gap-lens-rereview with explicit rationale
        fp_nb = keys.finding_fp(REPO, PR, "packages/app/src/loginNetworkFailure.ts", "25", "online-outage-nb")
        db.upsert_finding(
            self.c, rev_id, REPO, PR, HEAD1, fp_nb,
            "온라인 상태 연결 장애 집계 누락 가능성",
            json.dumps({
                "problem": "요약 설명\n- 비차단으로 판정한 이유: 5초 대기 구간 내 왕복 시 노출 지표만 덜 집계되는 의도적 트레이드오프임",
                "unverified_assumptions": ["내정보 요청 타임아웃 상한은 미확인"],
                "foreign_reviewer": "breadceo",
            }, ensure_ascii=False),
            "packages/app/src/loginNetworkFailure.ts", "25", "medium", "high",
            status="posted", blocking_level="non_blocking",
        )
        self.c.execute("UPDATE findings SET comment_id='exists' WHERE fp=?", (fp_nb,))
        db.set_status(self.c, app_id, "archived")
        self.c.commit()
        rev_card = self.c.execute("SELECT * FROM cards WHERE id=?", (rev_id,)).fetchone()
        pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD1, "author": {"login": "alice"}}

        # 1) _hybrid_terminal with 0 blockers clears gap_lens and moves review to lgtm
        with mock.patch.object(ghclient, "pr_view", return_value=pr_info), \
             mock.patch.object(commenter.review_store, "project_state_md"):
            commenter._hybrid_terminal(
                self.c, rev_card, {"profile_type": "code", "no_finding_terminal": "lgtm"},
                blocking_posted=False, pr_info=pr_info,
            )
        rev_after = self.c.execute("SELECT * FROM cards WHERE id=?", (rev_id,)).fetchone()
        self.assertEqual(rev_after["status"], "lgtm")
        rev_meta = json.loads(rev_after["payload"])
        self.assertEqual(rev_meta["gap_lens_resolution"]["status"], "cleared")
        self.assertEqual(rev_meta["gap_lens_resolution"]["digest_id"], digest_id)
        self.assertEqual(rev_meta["gap_lens_resolution"]["target_count"], 2)
        self.assertEqual(rev_meta["gap_lens_resolution"]["lens_keys"], ["example-key"])
        outcomes = rev_meta["gap_lens_resolution"]["outcomes"]
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0]["outcome"], "non_blocking")
        self.assertIn("5초 대기 구간 내 왕복", outcomes[0]["rationale"])
        self.assertIn("내정보 요청 타임아웃", outcomes[0]["residual_check"])

        # 2) approver.create_gate reactivates approve_blocked carrying gap_lens_resolution
        with mock.patch.object(ghclient, "pr_view", return_value=pr_info), \
             mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
             mock.patch.object(approver, "_notify_gate"):
            approver.create_gate(self.c, rev_after)
        gate = self.c.execute("SELECT * FROM cards WHERE id=?", (app_id,)).fetchone()
        self.assertEqual(gate["status"], "approve_blocked")

        # 3) evaluate_foreign_gap_signal recognizes cleared gap_lens_resolution + retroactive backfill
        hrow = self.c.execute("SELECT * FROM pr_health_signals WHERE repo=? AND pr_number=?", (REPO, PR)).fetchone()
        latest_pg = {
            "id": digest_id, "status": "ready", "head_sha": HEAD1,
            "comments_total": 5, "reviews_total": 2, "group_count": 2,
            "verdict_counts": {"likely_missed_blocker": 1, "needs_check": 1},
        }
        fg = health.evaluate_foreign_gap_signal(self.c, gate, hrow, latest_pass_gap=latest_pg)
        self.assertTrue(fg["has_signal"])
        self.assertTrue(fg["verified_clean"])
        self.assertFalse(fg["needs_confirm"])
        self.assertTrue(fg["gap_lens_resolution"]["active"])
        self.assertIn("5초 대기 구간 내 왕복", fg["gap_lens_resolution"]["outcomes"][0]["rationale"])

        legacy = dict(latest_pg, legacy=True)
        exact = health.evaluate_foreign_gap_signal(self.c, gate, hrow, latest_pass_gap=legacy)
        self.assertTrue(exact["gap_lens_resolution"]["active"])
        self.assertTrue(exact["verified_clean"])
        for delta in ({"id": digest_id+1}, {"pending_count": 1}, {"focus_remaining": 1},
                      {"external_count": 1}, {"verdict_counts": {"likely_missed_blocker": 1}}):
            invalid = health.evaluate_foreign_gap_signal(self.c, gate, hrow, latest_pass_gap={**legacy, **delta})
            self.assertFalse(invalid["gap_lens_resolution"]["active"])
            self.assertTrue(invalid["needs_confirm"])
        matched_pg = dict(latest_pg, id=digest_id+1, cleared_by_digest=digest_id,
                          verdict_counts={"contract_non_blocking": 2})
        retained = health.evaluate_foreign_gap_signal(self.c, gate, hrow, latest_pass_gap=matched_pg)
        self.assertTrue(retained["gap_lens_resolution"]["active"])
        self.assertTrue(retained["verified_clean"])
        changed = dict(latest_pg, id=digest_id+1)
        reopened = health.evaluate_foreign_gap_signal(self.c, gate, hrow, latest_pass_gap=changed)
        self.assertFalse(reopened["gap_lens_resolution"]["active"])
        self.assertTrue(reopened["needs_confirm"])

        # Simulate legacy card without saved `outcomes` -> retroactively backfilled from review_card_id
        legacy_payload = json.loads(gate["payload"])
        legacy_payload["gap_lens_resolution"].pop("outcomes", None)
        legacy_gate = {**dict(gate), "payload": json.dumps(legacy_payload, ensure_ascii=False)}
        fg_legacy = health.evaluate_foreign_gap_signal(self.c, legacy_gate, hrow, latest_pass_gap=latest_pg)
        self.assertEqual(len(fg_legacy["gap_lens_resolution"]["outcomes"]), 1)
        self.assertIn("5초 대기 구간 내 왕복", fg_legacy["gap_lens_resolution"]["outcomes"][0]["rationale"])

        # 4) New foreign comment invalidates gap_lens_resolution -> re-opens attention
        self.c.execute(
            "UPDATE pr_health_signals SET comments_total=6 WHERE repo=? AND pr_number=?",
            (REPO, PR),
        )
        hrow2 = self.c.execute("SELECT * FROM pr_health_signals WHERE repo=? AND pr_number=?", (REPO, PR)).fetchone()
        fg2 = health.evaluate_foreign_gap_signal(self.c, gate, hrow2, latest_pass_gap=latest_pg)
        self.assertFalse(fg2["gap_lens_resolution"]["active"])
        self.assertTrue(fg2["gap_lens_resolution"]["stale_activity"])
        self.assertFalse(fg2["verified_clean"])
        self.assertTrue(fg2["needs_confirm"])

    def test_gap_lens_blocked_outcome_and_dashboard_ui_wiring(self):
        _, app_id, digest_id = self._seed_approve_and_digest(missed=1, needs=0, non_blocking=0, prior_engine="agy")
        spec = router.extract_gap_lens_spec(self.c, REPO, PR, HEAD1, digest_id=digest_id)
        rev_key = keys.rereview_key(REPO, PR, HEAD1, app_id)
        rev_id = db.upsert_card(
            self.c, rev_key, "review", REPO, PR, "commenting",
            head_sha=HEAD1, base_sha="master",
            payload={
                "title": "fix: offline login",
                "author": "alice",
                "source": "gap-lens-rereview",
                "gap_lens": spec,
                "review_pipeline": "hybrid",
                "review_policy": {"profile_type": "code", "no_finding_terminal": "lgtm", "comment_policy": "global"},
            },
        )
        # Confirmed foreign blocking finding -> blocks LGTM -> moves to commented
        fp = keys.finding_fp(REPO, PR, "packages/app/src/loginNetworkFailure.ts", "25", "online-outage-suppressed")
        db.upsert_finding(
            self.c, rev_id, REPO, PR, HEAD1, fp, "온라인 장애 누락",
            json.dumps({"problem": "p"}), "packages/app/src/loginNetworkFailure.ts", "25",
            "high", "high", status="posted", blocking_level="blocking",
        )
        self.c.execute("UPDATE findings SET comment_id='exists' WHERE fp=?", (fp,))
        self.c.commit()
        rev_card = self.c.execute("SELECT * FROM cards WHERE id=?", (rev_id,)).fetchone()
        pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD1, "author": {"login": "alice"}}

        with mock.patch.object(ghclient, "pr_view", return_value=pr_info), \
             mock.patch.object(commenter.review_store, "project_state_md"):
            commenter._hybrid_terminal(
                self.c, rev_card, {"profile_type": "code", "no_finding_terminal": "lgtm"},
                blocking_posted=True, pr_info=pr_info,
            )
        rev_after = self.c.execute("SELECT * FROM cards WHERE id=?", (rev_id,)).fetchone()
        self.assertEqual(rev_after["status"], "commented")
        self.assertEqual(json.loads(rev_after["payload"])["gap_lens_resolution"]["status"], "blocked")

        # UI wiring assertions
        html = dashboard.HTML
        for tok in (
            "gap_lens_rereview",
            "startGapLensRereview(",
            "대상 쟁점만 집중 재리뷰",
            "집중 렌즈 재검토 완료",
            "집중 렌즈",
            "apNoteChk_",
            "buildApprovePerspectiveDraft(",
            "mergeApproveBodyWithNote(",
            "updateApprovePreview(",
        ):
            self.assertIn(tok, html)

    def test_optional_approve_perspective_note_opt_in_and_sanitization(self):
        from src import approver

        # 1) sanitize_approve_note strips @mentions and preserves collaborative wording
        raw_note = (
            "- **참고 검증 관점** (이슈 여부 확인 참고):\n"
            "  - `page.tsx:124` — @foreign_rev 지적 경로는 상위 가드에서 먼저 차단됩니다.\n"
            "  - 최종 판단은 작성자·@foreign_rev 확인에 맡깁니다."
        )
        cleaned = approver.sanitize_approve_note(raw_note)
        self.assertNotIn("@foreign_rev", cleaned)
        self.assertIn("`foreign_rev`", cleaned)
        self.assertIn("참고 검증 관점", cleaned)

        # 2) preview_approve_body leaves body unchanged by default, and inserts note above model signature when opted in
        rev_id = db.upsert_card(
            self.c,
            keys.review_key(REPO, PR, HEAD1),
            "review",
            REPO,
            PR,
            "archived",
            HEAD1,
            payload={
                "review_pipeline": "hybrid",
                "hybrid_reviewer_models": ["codex/gpt-6.2-sol (high)"],
                "review_policy": {"profile_type": "code", "approval_allowed": True},
            },
        )
        gate_id = db.upsert_card(
            self.c,
            keys.approve_key(REPO, PR, HEAD1),
            "approve",
            REPO,
            PR,
            "approve_blocked",
            HEAD1,
            blocked=1,
            payload={
                "review_pipeline": "hybrid",
                "review_card_id": rev_id,
                "hybrid_reviewer_models": ["codex/gpt-6.2-sol (high)"],
                "review_policy": {"profile_type": "code", "approval_allowed": True},
            },
        )
        self.c.commit()
        gate = self.c.execute("SELECT * FROM cards WHERE id=?", (gate_id,)).fetchone()
        base_body = approver.preview_approve_body(self.c, gate)
        self.assertNotIn("참고 검증 관점", base_body)
        self.assertIn("<sub>", base_body)

        with mock.patch.object(dashboard, "kick_approve_async"):
            ok = dashboard.do_action("unblock", gate_id, approve_note=raw_note)
        self.assertTrue(ok)
        gate_after = self.c.execute("SELECT * FROM cards WHERE id=?", (gate_id,)).fetchone()
        body_with_note = approver.preview_approve_body(self.c, gate_after)
        self.assertIn("참고 검증 관점", body_with_note)
        self.assertNotIn("@foreign_rev", body_with_note)
        self.assertLess(body_with_note.index("참고 검증 관점"), body_with_note.index("<sub>"))


if __name__ == "__main__":
    unittest.main()
