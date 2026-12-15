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

    def test_foreign_ack_posted_flag_distinguishes_dryrun_vs_published(self):
        card = self._make_card(HEAD1, pipeline="hybrid", profile_type="code", status="commented")
        f_foreign = self._add_finding(card, "dup-ack-flag", title="중복 차단 플래그 확인", file="src/a.ts", line="12")
        self.c.execute(
            "UPDATE findings SET status='posted', comment_id='exists' WHERE id=?",
            (f_foreign["id"],),
        )
        ack_marker = commenter._foreign_ack_marker([f_foreign["fp"]])
        # 1) Only comment_dryrun has the ack marker -> foreign_ack_posted MUST stay False
        db.log_event(self.c, "comment_dryrun", card["key"], {"body": f"🤖 초안\n{ack_marker}"})
        board1 = dashboard.build_board()
        f1 = next(x for x in next(c for c in board1 if c["id"] == card["id"])["findings"] if x["id"] == f_foreign["id"])
        self.assertFalse(f1["foreign_ack_posted"])

        # 2) Published comment_dryrun_published has the ack marker -> foreign_ack_posted becomes True
        db.log_event(self.c, "comment_dryrun_published", card["key"], {
            "body": f"🤖 게시됨\n{ack_marker}",
            "url": f"https://github.com/{REPO}/pull/{PR}#issuecomment-8811",
        })
        board2 = dashboard.build_board()
        f2 = next(x for x in next(c for c in board2 if c["id"] == card["id"])["findings"] if x["id"] == f_foreign["id"])
        self.assertTrue(f2["foreign_ack_posted"])

    def test_foreign_local_release_posts_policy_compliant_share_comment_with_review_summary(self):
        from src import approver

        card = self._make_card(HEAD1, pipeline="hybrid", profile_type="code", status="commented")
        f_foreign = self._add_finding(card, "foreign-share-1", title="타 리뷰어 차단 지적", file="src/view.tsx", line="42")
        foreign_url = f"https://github.com/{REPO}/pull/{PR}#discussion_r12345"
        body_json = json.loads(f_foreign["body"])
        body_json["foreign_reviewer"] = "@breadceo"
        body_json["foreign_comment_url"] = foreign_url
        self.c.execute(
            "UPDATE findings SET status='unresolved', comment_id='exists', body=? WHERE id=?",
            (json.dumps(body_json, ensure_ascii=False), f_foreign["id"]),
        )
        # Seed a ready finding review proposing non-blocking downgrade
        rv_result = {
            "blocking_verdict": "downgrade_non_blocking",
            "repro_status_label": "예외 경로 한정",
            "summary": "기본 흐름은 정상 동작하며 예외 경로 한정이라 제 기준 승인 보류 해제를 제안합니다.",
            "author_context_analysis": "상위 가드에서 정상 분기가 먼저 처리됩니다.",
            "blocking_rationale": "머지를 막을 회귀가 확인되지 않았습니다.",
        }
        self.c.execute(
            """INSERT INTO pr_finding_reviews
               (finding_id, repo, pr_number, head_sha, status, engine, model, effort, result_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'ready', 'codex', 'gpt-6.2-sol', 'high', ?, ?, ?)""",
            (f_foreign["id"], REPO, PR, HEAD1, json.dumps(rv_result, ensure_ascii=False), db.now(), db.now()),
        )
        self.c.commit()

        posted_bodies: list[str] = []
        share_url = f"https://github.com/{REPO}/pull/{PR}#issuecomment-998877"
        with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": HEAD1}), \
             mock.patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b, timeout=30: (posted_bodies.append(b) or share_url)), \
             mock.patch.object(dashboard, "_kick_fast_stages"):
            res = dashboard.do_finding_action_detail(
                "operator_dismiss",
                f_foreign["id"],
                card_id=card["id"],
                head_sha=HEAD1,
                post_comment=True,
                reason="",
                include_review_summary=True,
                force_publish_dryrun=True,
            )

        self.assertTrue(res["ok"], res)
        self.assertTrue(res["transitioned"])
        self.assertTrue(res["comment_posted"])
        self.assertEqual(res["comment_url"], share_url)
        self.assertTrue(res["review_summary_included"])
        self.assertEqual(len(posted_bodies), 1)
        body = posted_bodies[0]
        # Policy compliance: backtick reviewer (no @mention), link to foreign comment, non-overriding tone, markers
        self.assertIn("@lilly-house", body)
        self.assertIn("`breadceo` 의 [지적](", body)
        self.assertNotIn("@breadceo", body)
        self.assertIn(foreign_url, body)
        self.assertIn("제 쪽 승인 보류를 해제(비차단 의견)", body)
        self.assertIn("원 지적의 최종 수정·해소 여부는 원 리뷰어 판단을 따릅니다.", body)
        self.assertIn("코드 흐름 재검토 요약", body)
        self.assertIn("<!-- hermes:foreign-release=", body)
        self.assertTrue(ghclient.is_relax_comment(body))

        row = self.c.execute("SELECT status, decision_evidence, decision_comment_id FROM findings WHERE id=?", (f_foreign["id"],)).fetchone()
        self.assertEqual(row["status"], "dismissed")
        self.assertEqual(row["decision_evidence"], approver.LOCAL_ACCEPT_EVIDENCE)
        self.assertEqual(row["decision_comment_id"], share_url)

        # UI wiring assertions
        html = dashboard.HTML
        self.assertIn("renderForeignReleaseDrawer(", html)
        self.assertIn("submitForeignRelease(", html)
        self.assertIn("참조 댓글 게시됨 · 공유 권장", html)
        self.assertIn("공유 댓글 ↗", html)

    def test_foreign_release_comment_guards_pause_secret_reason_and_idempotency(self):
        from src import relax, settings

        card = self._make_card(HEAD1, pipeline="hybrid", profile_type="code", status="commented")
        f = self._add_finding(card, "foreign-guard-1", title="안전 가드 테스트", file="src/g.ts", line="7")
        self.c.execute("UPDATE findings SET status='dismissed', comment_id='exists' WHERE id=?", (f["id"],))
        self.c.commit()
        f_row = self.c.execute("SELECT * FROM findings WHERE id=?", (f["id"],)).fetchone()

        # 1) Empty reason without review summary -> reason_required
        r_empty = relax.post_foreign_release_comment(self.c, finding=f_row, card=card, reason="", include_review_summary=False)
        self.assertEqual((r_empty["comment_posted"], r_empty["comment_error"]), (False, "reason_required"))

        # 2) Post paused -> post_paused
        with mock.patch.object(settings, "is_post_paused", return_value=True):
            r_pause = relax.post_foreign_release_comment(self.c, finding=f_row, card=card, reason="가드 확인됨")
        self.assertEqual((r_pause["comment_posted"], r_pause["comment_error"]), (False, "post_paused"))

        # 3) Secret detected -> secret_detected
        secret_txt = "token=" + "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz1234"
        r_sec = relax.post_foreign_release_comment(self.c, finding=f_row, card=card, reason=secret_txt, force_publish_dryrun=True)
        self.assertEqual((r_sec["comment_posted"], r_sec["comment_error"]), (False, "secret_detected"))

        # 4) Already posted -> already_posted (0 gh calls)
        existing_url = f"https://github.com/{REPO}/pull/{PR}#issuecomment-55555"
        self.c.execute("UPDATE findings SET decision_comment_id=? WHERE id=?", (existing_url, f["id"]))
        with mock.patch.object(ghclient, "pr_comment", side_effect=AssertionError("must not post twice")):
            r_dup = relax.post_foreign_release_comment(self.c, finding=f_row, card=card, reason="중복 시도", force_publish_dryrun=True)
        self.assertEqual((r_dup["comment_posted"], r_dup["comment_error"], r_dup["comment_url"]), (False, "already_posted", existing_url))

    def test_foreign_needs_check_hold_question_then_deferred_release_comment(self):
        """Option A: needs_check posts hold_question keeping local hold, prevents same-commit dup,
        and still allows a later deferred release share comment without '비차단 의견'."""
        card = self._make_card(HEAD1, pipeline="hybrid", profile_type="code", status="commented")
        f_foreign = self._add_finding(
            card, "foreign-nc-1",
            title="발송 시 마감(E-PP-003) 뒤 상세 재조회가 c175를 중복 전송합니다",
            file="apps/CeoWeb/write/page.tsx", line="207-213",
        )
        foreign_url = f"https://github.com/{REPO}/pull/{PR}#issuecomment-7469166890"
        body_json = json.loads(f_foreign["body"])
        body_json["foreign_reviewer"] = "@jejette"
        body_json["foreign_comment_url"] = foreign_url
        self.c.execute(
            "UPDATE findings SET status='unresolved', comment_id='exists', body=? WHERE id=?",
            (json.dumps(body_json, ensure_ascii=False), f_foreign["id"]),
        )
        rv_result = {
            "blocking_verdict": "needs_check",
            "repro_status_label": "코드 흐름상 재현됨",
            "evidence_downgraded": False,
            "summary": "E-PP-003 분기는 마감 기록이 빠져 있어 재조회 빈도에 따라 판정이 갈립니다.",
            "author_context_analysis": "작성자 회신에는 해당 중복 경로 언급이 없습니다.",
            "blocking_rationale": "refreshList가 detail을 무효화하는지에 따라 차단 여부가 갈립니다.",
            "decision_question": "refreshList(133-181행)가 ceoEstimateRequestDetail 쿼리도 무효화합니까?",
            "verification_method": "write/page.tsx 133-181행의 invalidate 대상 queryKey를 확인합니다.",
        }
        self.c.execute(
            """INSERT INTO pr_finding_reviews
               (finding_id, repo, pr_number, head_sha, status, engine, model, effort, result_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'ready', 'claude', 'claude-opus-5-5', 'medium', ?, ?, ?)""",
            (f_foreign["id"], REPO, PR, HEAD1, json.dumps(rv_result, ensure_ascii=False), db.now(), db.now()),
        )
        self.c.commit()

        posted_bodies: list[str] = []
        q_url = f"https://github.com/{REPO}/pull/{PR}#issuecomment-111222"
        rel_url = f"https://github.com/{REPO}/pull/{PR}#issuecomment-333444"

        # 1) Hold & share question via _finding_action_from_post
        with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": HEAD1}), \
             mock.patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b, timeout=30: (posted_bodies.append(b) or q_url)), \
             mock.patch.object(dashboard, "_kick_fast_stages") as kick_mock:
            res_q = dashboard._finding_action_from_post({
                "action": "foreign_share_question",
                "finding_id": f_foreign["id"],
                "card_id": card["id"],
                "head_sha": HEAD1,
                "post_comment": True,
                "comment_mode": "hold_question",
                "include_review_summary": True,
                "force_publish_dryrun": True,
            })

        self.assertTrue(res_q["ok"], res_q)
        self.assertFalse(res_q["transitioned"])
        self.assertEqual(res_q["remaining_foreign_blocking"], 1)
        self.assertTrue(res_q["comment_posted"])
        self.assertEqual(res_q["comment_url"], q_url)
        self.assertEqual(res_q["comment_mode"], "hold_question")
        self.assertTrue(res_q["review_summary_included"])
        kick_mock.assert_not_called()

        q_body = posted_bodies[0]
        self.assertIn("추가 확인을 요청합니다(판단 유보 · 제 쪽 승인 보류 유지)", q_body)
        self.assertNotIn("비차단 의견", q_body)
        self.assertIn("`jejette` 의 [지적](", q_body)
        self.assertNotIn("@jejette", q_body)
        self.assertIn("- **추가 확인 질문**: refreshList(133-181행)가 ceoEstimateRequestDetail 쿼리도 무효화합니까?", q_body)
        self.assertIn("- **확인 방법**: write/page.tsx 133-181행의 invalidate 대상 queryKey를 확인합니다.", q_body)
        self.assertIn("추가 확인 필요 · 코드 흐름상 재현됨", q_body)
        self.assertIn("<!-- hermes:foreign-question=", q_body)
        self.assertNotIn("<!-- hermes:foreign-release=", q_body)
        self.assertTrue(ghclient.is_relax_comment(q_body))

        row_after_q = self.c.execute("SELECT status, decision_comment_id, body FROM findings WHERE id=?", (f_foreign["id"],)).fetchone()
        self.assertEqual(row_after_q["status"], "unresolved")
        self.assertIsNone(row_after_q["decision_comment_id"])
        saved_meta = json.loads(row_after_q["body"])
        self.assertEqual(saved_meta["foreign_question_comment_url"], q_url)
        self.assertEqual(saved_meta["foreign_question_head_sha"], HEAD1)

        # build_board surfaces question URL/head for open card link
        board = dashboard.build_board()
        bf = next(x for x in next(c for c in board if c["id"] == card["id"])["findings"] if x["id"] == f_foreign["id"])
        self.assertEqual(bf["foreign_question_comment_url"], q_url)
        self.assertEqual(bf["foreign_question_head_sha"], HEAD1)

        # 2) Same-commit duplicate question comment is rejected idempotently (0 gh calls)
        with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": HEAD1}), \
             mock.patch.object(ghclient, "pr_comment", side_effect=AssertionError("must not post duplicate question")):
            res_dup = dashboard.do_finding_action_detail(
                "foreign_share_question", f_foreign["id"], card_id=card["id"], head_sha=HEAD1,
                post_comment=True, include_review_summary=True, force_publish_dryrun=True,
            )
        self.assertTrue(res_dup["ok"])
        self.assertFalse(res_dup["comment_posted"])
        self.assertEqual(res_dup["comment_error"], "already_posted")
        self.assertEqual(res_dup["comment_url"], q_url)

        # 3) Later local release with comment_mode='auto' still posts & resolves to release_needs_check
        with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": HEAD1}), \
             mock.patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b, timeout=30: (posted_bodies.append(b) or rel_url)), \
             mock.patch.object(dashboard, "_kick_fast_stages"):
            res_rel = dashboard.do_finding_action_detail(
                "operator_dismiss", f_foreign["id"], card_id=card["id"], head_sha=HEAD1,
                post_comment=True, include_review_summary=True, force_publish_dryrun=True,
            )
        self.assertTrue(res_rel["ok"], res_rel)
        self.assertTrue(res_rel["transitioned"])
        self.assertTrue(res_rel["comment_posted"])
        self.assertEqual(res_rel["comment_url"], rel_url)
        self.assertEqual(res_rel["comment_mode"], "release_needs_check")
        rel_body = posted_bodies[1]
        self.assertIn("추가 확인이 필요합니다(판단 유보)", rel_body)
        self.assertIn("제 쪽 중복 승인 보류만 해제", rel_body)
        self.assertNotIn("비차단 의견", rel_body)
        self.assertIn("- **추가 확인 질문**: refreshList(133-181행)", rel_body)
        self.assertIn("<!-- hermes:foreign-release=", rel_body)
        self.assertTrue(ghclient.is_relax_comment(rel_body))

        row_after_rel = self.c.execute("SELECT status, decision_comment_id FROM findings WHERE id=?", (f_foreign["id"],)).fetchone()
        self.assertEqual(row_after_rel["status"], "dismissed")
        self.assertEqual(row_after_rel["decision_comment_id"], rel_url)

    def test_foreign_evidence_downgraded_and_keep_blocking_override_guards(self):
        """evidence_downgraded adds conservative caution note; custom question overrides fallback;
        keep_blocking override requires explicit operator reason BEFORE dismissing."""
        from src import relax

        card = self._make_card(HEAD1, pipeline="hybrid", profile_type="code", status="commented")
        f_dg = self._add_finding(card, "foreign-dg-1", title="직접 URL 진입 c175", file="page.tsx", line="207")
        f_kb = self._add_finding(card, "foreign-kb-1", title="실제 재현 차단 결함", file="modal.tsx", line="152")
        f_own = self._add_finding(card, "own-f-1", title="내 지적", file="own.ts", line="10")
        self.c.execute("UPDATE findings SET status='unresolved', comment_id='exists' WHERE id IN (?, ?)", (f_dg["id"], f_kb["id"]))
        self.c.execute("UPDATE findings SET status='posted', comment_id='https://github.com/o/r/pull/1#r1' WHERE id=?", (f_own["id"],))
        self.c.execute(
            """INSERT INTO pr_finding_reviews
               (finding_id, repo, pr_number, head_sha, status, engine, model, effort, result_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'ready', 'claude', 'claude-opus-5-5', 'medium', ?, ?, ?)""",
            (f_dg["id"], REPO, PR, HEAD1, json.dumps({
                "blocking_verdict": "needs_check",
                "repro_status_label": "흐름 단정 불가",
                "evidence_downgraded": True,
                "evidence_downgrade_reason": "unverified_evidence",
                "summary": "초안 요약",
                "decision_question": "미확인(unverified) 기본 질문",
            }, ensure_ascii=False), db.now(), db.now()),
        )
        self.c.execute(
            """INSERT INTO pr_finding_reviews
               (finding_id, repo, pr_number, head_sha, status, engine, model, effort, result_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'ready', 'claude', 'claude-opus-5-5', 'medium', ?, ?, ?)""",
            (f_kb["id"], REPO, PR, HEAD1, json.dumps({
                "blocking_verdict": "keep_blocking",
                "repro_status_label": "코드 흐름상 재현됨",
                "summary": "stale refetch 시 영구 잠금이 재현됩니다.",
            }, ensure_ascii=False), db.now(), db.now()),
        )
        self.c.commit()

        # 1) Downgraded needs_check adds caution & lets caller override generic question
        f_dg_row = self.c.execute("SELECT * FROM findings WHERE id=?", (f_dg["id"],)).fetchone()
        rv_dg = self.c.execute("SELECT * FROM pr_finding_reviews WHERE finding_id=?", (f_dg["id"],)).fetchone()
        dg_body, included = relax.build_foreign_release_comment_body(
            finding=f_dg_row, reason="", author_login="alice", head_sha=HEAD1,
            review_row=rv_dg, nonce="abcd1234efgh", comment_mode="hold_question",
            decision_question="알림톡 딥링크로 기발송+마감 URL에 직접 진입하는 경로가 존재합니까?",
            verification_method="알림톡 템플릿 URL 분기를 확인합니다.",
        )
        self.assertTrue(included)
        self.assertIn("추가 확인 필요 · 자동 확인 전환 · 흐름 단정 불가", dg_body)
        self.assertIn("판정 주의 (자동 확인 전환)", dg_body)
        self.assertIn("미확인 근거가 남아 확인 필요로 조정됨", dg_body)
        self.assertIn("알림톡 딥링크로 기발송+마감 URL에 직접 진입", dg_body)
        self.assertNotIn("미확인(unverified) 기본 질문", dg_body)

        # 2) New commit allows fresh question comment after earlier HEAD1 question
        d_dg = json.loads(f_dg_row["body"])
        d_dg["foreign_question_comment_url"] = f"https://github.com/{REPO}/pull/{PR}#issuecomment-old1"
        d_dg["foreign_question_head_sha"] = HEAD1
        self.c.execute("UPDATE findings SET body=? WHERE id=?", (json.dumps(d_dg, ensure_ascii=False), f_dg["id"]))
        card2 = self._make_card(HEAD2, pipeline="hybrid", profile_type="code", status="commented")
        with mock.patch.object(ghclient, "pr_comment", return_value=f"https://github.com/{REPO}/pull/{PR}#issuecomment-new2"):
            r_new = relax.post_foreign_release_comment(
                self.c, finding=f_dg_row, card=card2, comment_mode="hold_question",
                decision_question="새 커밋 기준 재질문", force_publish_dryrun=True,
            )
        self.assertTrue(r_new["comment_posted"])

        # Remove card2 so card (HEAD1) stays latest active review for the remaining action guard checks
        self.c.execute("DELETE FROM cards WHERE id=?", (card2["id"],))
        self.c.commit()

        # 3) Mismatched action/mode guards
        bad_mode = dashboard.do_finding_action_detail(
            "operator_dismiss", f_kb["id"], card_id=card["id"], head_sha=HEAD1,
            post_comment=True, comment_mode="hold_question",
        )
        self.assertEqual((bad_mode["ok"], bad_mode["reason"]), (False, "bad_comment_mode"))

        not_foreign = dashboard.do_finding_action_detail(
            "foreign_share_question", f_own["id"], card_id=card["id"], head_sha=HEAD1,
            post_comment=True, decision_question="질문",
        )
        self.assertEqual((not_foreign["ok"], not_foreign["reason"]), (False, "not_foreign_finding"))

        # 4) keep_blocking auto/override with empty reason rejected BEFORE dismissing locally
        with mock.patch.object(ghclient, "pr_view", side_effect=AssertionError("must reject before pr_view")), \
             mock.patch.object(ghclient, "pr_comment", side_effect=AssertionError("must not post")):
            kb_empty = dashboard.do_finding_action_detail(
                "operator_dismiss", f_kb["id"], card_id=card["id"], head_sha=HEAD1,
                post_comment=True, reason="", include_review_summary=True, force_publish_dryrun=True,
            )
        self.assertEqual((kb_empty["ok"], kb_empty["reason"]), (False, "reason_required"))
        self.assertEqual(
            self.c.execute("SELECT status FROM findings WHERE id=?", (f_kb["id"],)).fetchone()["status"],
            "unresolved",
        )

        # 5) keep_blocking override with explicit operator reason succeeds with honest override copy
        kb_bodies: list[str] = []
        kb_url = f"https://github.com/{REPO}/pull/{PR}#issuecomment-777888"
        with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": HEAD1}), \
             mock.patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b, timeout=30: (kb_bodies.append(b) or kb_url)), \
             mock.patch.object(dashboard, "_kick_fast_stages"):
            kb_ok = dashboard.do_finding_action_detail(
                "operator_dismiss", f_kb["id"], card_id=card["id"], head_sha=HEAD1,
                post_comment=True, reason="백엔드 플래그 비활성 상태로 금주 배포 영향 없음 확인",
                include_review_summary=True, force_publish_dryrun=True,
            )
        self.assertTrue(kb_ok["ok"], kb_ok)
        self.assertTrue(kb_ok["comment_posted"])
        self.assertEqual(kb_ok["comment_mode"], "release_override")
        self.assertIn("자동 코드 흐름 재검토에서는 **차단 유지** 의견이 제시되었으나", kb_bodies[0])
        self.assertIn("백엔드 플래그 비활성 상태", kb_bodies[0])
        self.assertNotIn("비차단 의견", kb_bodies[0])

        # UI wiring sanity check
        html = dashboard.HTML
        for tok in ("frelMode_", "foreign_share_question", "_effectiveForeignCommentMode", "확인 질문 댓글 ↗", "판정 주의 (자동 확인 전환)"):
            self.assertIn(tok, html)


if __name__ == "__main__":
    unittest.main()
