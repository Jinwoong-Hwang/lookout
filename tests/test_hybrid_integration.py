import json
import os
import tempfile
import unittest
from unittest import mock

from src import (approver, commenter, config, dashboard, db, engines, ghclient,
                 guidelines, keys, prdiff, review_store, reviewer, tick, verifier, worktree)


LOCALE_DIFF = (
    "diff --git a/packages/app/locale/ko/common.json b/packages/app/locale/ko/common.json\n"
    "--- a/packages/app/locale/ko/common.json\n"
    "+++ b/packages/app/locale/ko/common.json\n"
    "@@ -1,2 +1,3 @@\n"
    " {\n"
    '+  "email": "cs@zigbang.com"\n'
    " }\n"
)

CODE_DIFF_H1 = (
    "diff --git a/src/hooks/useCart.ts b/src/hooks/useCart.ts\n"
    "--- a/src/hooks/useCart.ts\n"
    "+++ b/src/hooks/useCart.ts\n"
    "@@ -10,2 +10,5 @@\n"
    " export function useCart() {\n"
    "+  useEffect(() => {\n"
    "+    fetchCart();\n"
    "+  }, []);\n"
    " }\n"
)

CODE_DIFF_H2 = (
    "diff --git a/src/hooks/useCart.ts b/src/hooks/useCart.ts\n"
    "--- a/src/hooks/useCart.ts\n"
    "+++ b/src/hooks/useCart.ts\n"
    "@@ -10,2 +10,6 @@\n"
    " export function useCart() {\n"
    "+  useEffect(() => {\n"
    "+    const ac = new AbortController();\n"
    "+    fetchCart(ac.signal);\n"
    "+  }, []);\n"
    " }\n"
)


class HybridIntegrationTest(unittest.TestCase):
    def setUp(self):
        # S1: 외부 네트워크(gh) 없이 결정적으로 돈다 — 모킹되지 않은 gh 호출은 실패, 로그인은 고정값.
        for _p in (mock.patch.object(ghclient, "_run", side_effect=ghclient.GhError("network disabled in tests")),
                   mock.patch.object(ghclient, "my_login", return_value="lookout-test")):
            _p.start()
            self.addCleanup(_p.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.saved_cfg = dict(config.CFG)
        config.CFG["db_path"] = os.path.join(self.tmp.name, "test.sqlite")
        config.CFG["reviews_dir"] = os.path.join(self.tmp.name, "reviews")
        config.CFG["worktree_dir"] = os.path.join(self.tmp.name, "worktrees")
        config.CFG["review_pipeline"] = "hybrid"
        config.CFG["dry_run_comments"] = True
        config.CFG["dry_run_approve"] = True
        db.init()

        self.avail_patch = mock.patch.object(
            engines, "availability",
            return_value={"claude": {"ready": True}, "codex": {"ready": True}, "agy": {"ready": False}},
        )
        self.codex_patch = mock.patch.object(
            engines, "codex_models",
            return_value=[{"slug": "gpt-6.2-sol", "efforts": ["low", "medium", "high"]}],
        )
        self.avail_patch.start()
        self.codex_patch.start()

    def tearDown(self):
        self.avail_patch.stop()
        self.codex_patch.stop()
        config.CFG.clear()
        config.CFG.update(self.saved_cfg)
        self.tmp.cleanup()

    def _make_wt(self, repo, pr, head, engine="", *, attempt_id="", slot=""):
        wt = os.path.join(self.tmp.name, f"wt_{pr}_{head[:6]}_{slot or 'legacy'}")
        os.makedirs(wt, exist_ok=True)
        return wt

    def _create_hybrid_card(self, c, repo, pr, head, *, title="feat: cart", author="teammate",
                            head_ref="feat/cart", extra_payload=None):
        payload = {
            "title": title,
            "author": author,
            "head_ref": head_ref,
            "review_pipeline": "hybrid",
        }
        if extra_payload:
            payload.update(extra_payload)
        key = f"pr-auto-review:{repo}#{pr}:review:{head}"
        cid = db.upsert_card(c, key, "review", repo, pr, "intake", head, "main", payload=payload)
        return c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()

    def test_nit_only_lgtm_with_comments_and_next_head_unblocked(self):
        repo, pr, h1, h2 = "zigbang/ceo-client", 501, "1" * 40, "2" * 40
        with db.connect() as c:
            card1 = self._create_hybrid_card(c, repo, pr, h1, title="copy: email")
            with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": h1, "author": {"login": "teammate"}}), \
                 mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
                 mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "teammate", "assignees": []}), \
                 mock.patch.object(ghclient, "collect_author_replies", return_value=[]), \
                 mock.patch.object(ghclient, "list_review_comments", return_value=[]), \
                 mock.patch.object(ghclient, "other_bot_findings", return_value=[]), \
                 mock.patch.object(ghclient, "pr_comment") as m_comment, \
                 mock.patch.object(prdiff, "fetch", return_value=LOCALE_DIFF), \
                 mock.patch.object(worktree, "make_worktree", side_effect=self._make_wt), \
                 mock.patch.object(worktree, "remove_worktree"), \
                 mock.patch.object(engines, "run_json", side_effect=[
                     # Reviewer returns 1 actionable non_blocking (medium/high)
                     {"lgtm": True, "summary": "텍스트 변경", "findings": [{
                         "file": "packages/app/locale/ko/common.json", "line": "2",
                         "rule": "minor-copy", "blocking_level": "non_blocking",
                         "severity": "medium", "confidence": "high",
                         "title": "치환 키 불일치", "evidence": '"email": "cs@zigbang.com"',
                         "problem": "다국어 키 확인 필요", "fix": "키를 일치시키세요",
                     }]},
                     # Verifier confirms the non_blocking finding
                     {"confirmed": True, "reason": "valid non_blocking"},
                 ]):
                reviewer.process(c, card1)
                card1 = c.execute("SELECT * FROM cards WHERE id=?", (card1["id"],)).fetchone()
                self.assertEqual(card1["status"], "verifying")

                verifier.process(c, card1)
                card1 = c.execute("SELECT * FROM cards WHERE id=?", (card1["id"],)).fetchone()
                self.assertEqual(card1["status"], "commenting")

                commenter.process(c, card1)
                card1 = c.execute("SELECT * FROM cards WHERE id=?", (card1["id"],)).fetchone()
                # LGTM with comments: non_blocking alone does NOT block lgtm!
                self.assertEqual(card1["status"], "lgtm")
                m_comment.assert_not_called()  # dry_run_comments=True -> 0 external writes

                # Draft file exists and carries [비차단] label
                draft_path = os.path.join(review_store.turn_dir(repo, pr, 1), "comment-draft.md")
                self.assertTrue(os.path.isfile(draft_path))
                with open(draft_path, encoding="utf-8") as f:
                    draft_body = f.read()
                self.assertIn("[비차단]", draft_body)
                self.assertIn("LGTM with comments", draft_body)
                self.assertIn("머지를 막는 차단 결함은 없고", draft_body)

                # approver.create_gate opens approve_blocked gate
                with mock.patch("src.approver._notify_gate"):
                    approver.create_gate(c, card1)
                gate = c.execute("SELECT * FROM cards WHERE kind='approve' AND pr_number=?", (pr,)).fetchone()
                self.assertIsNotNone(gate)
                self.assertEqual(gate["status"], "approve_blocked")

            # Next head (H2): posted nit does NOT trigger closure LLM or block LGTM!
            card2 = self._create_hybrid_card(c, repo, pr, h2, title="copy: email")
            with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": h2, "author": {"login": "teammate"}}), \
                 mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "teammate", "assignees": []}), \
                 mock.patch.object(ghclient, "collect_author_replies", return_value=[]), \
                 mock.patch.object(ghclient, "other_bot_findings", return_value=[]), \
                 mock.patch.object(prdiff, "fetch", return_value=LOCALE_DIFF), \
                 mock.patch.object(engines, "run_json") as m_llm:
                reviewer.process(c, card2)
                card2 = c.execute("SELECT * FROM cards WHERE id=?", (card2["id"],)).fetchone()
                self.assertEqual(card2["status"], "lgtm")
                m_llm.assert_not_called()  # unchanged diff + nit skipped closure = 0 LLM calls!

    def test_first_marker_signal_gate(self):
        repo, head = "team/app", "a" * 40
        cases = [
            ("foreign", 60), ("foreign", 75), ("mine", 60), ("mine", 75),
            ("diagnostic", 60), ("relax", 60), ("reopened", 60), ("silent", 60), ("refuted", 60),
        ]
        for pr, (case, score) in enumerate(cases, 701):
            with self.subTest(case=case, score=score), db.connect() as c:
                config.CFG["allow_verifier_demote"] = score == 75
                policy = {"comment_policy": "silent"} if case == "silent" else {}
                card = self._create_hybrid_card(c, repo, pr, head, extra_payload={"review_policy": policy})
                db.set_status(c, card["id"], "verifying")
                fp = keys.finding_fp(repo, pr, "src/hooks/useCart.ts", "11", "cart")
                detail = {"rule": "cart", "problem": "stale cart", "blocking_level": "blocking"}
                if case == "reopened":
                    detail["reopened_from_resolved"] = head
                db.upsert_finding(c, card["id"], repo, pr, head, fp, "stale cart", json.dumps(detail),
                                  "src/hooks/useCart.ts", "11", "high", "high", "pending_verify",
                                  blocking_level="blocking")
                self.assertIsNone(db.findings_for_card(c, card["id"])[0]["comment_id"])
                login = "lookout-test" if case == "mine" else "other"
                body = f"<!-- hermes:fp={fp} -->"
                if case == "diagnostic":
                    body += "\n<!-- hermes:diagnostic test -->"
                if case == "relax":
                    body += "\n<!-- hermes:relax-post=abcdefgh -->"
                remote = {"id": 99001, "login": login, "body": body}
                verdict = {"confirmed": case != "refuted", "signal_score": score, "harm_class": "functional"}
                with (
                    mock.patch.object(ghclient, "pr_view", return_value={
                        "state": "OPEN", "isDraft": False, "headRefOid": head, "author": {"login": "teammate"}}),
                    mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "teammate"}),
                    mock.patch.object(ghclient, "collect_author_replies", return_value=[]),
                    mock.patch.object(ghclient, "list_review_comments", return_value=[remote]),
                    mock.patch.object(ghclient, "list_review_comments_strict", return_value=[remote]) as comments,
                    mock.patch.object(prdiff, "fetch", return_value=CODE_DIFF_H1),
                    mock.patch.object(worktree, "make_worktree", side_effect=self._make_wt),
                    mock.patch.object(worktree, "remove_worktree"),
                    mock.patch.object(engines, "run_json", return_value=verdict),
                    mock.patch.object(reviewer, "refresh_author_decisions"),
                ):
                    if case == "foreign":
                        comments.side_effect = ghclient.GhError("lookup failed")
                        with mock.patch.object(tick, "run_fast_stages_locked") as fast:
                            tick._drive_review_card(card["id"])
                            fast.assert_not_called()
                        current = db.get_card(c, card["key"])
                        self.assertEqual(current["status"], "verifying")
                        self.assertTrue(tick._cooling(c, current))
                        row = db.findings_for_card(c, card["id"])[0]
                        self.assertEqual((row["status"], row["blocking_level"]), ("pending_verify", "blocking"))
                        self.assertIsNone(row["comment_id"])
                        comments.assert_called_once_with(repo, pr)
                        comments.reset_mock(side_effect=True)
                    verifier.process(c, db.get_card(c, card["key"]))
                    if case in ("silent", "reopened", "refuted"):
                        comments.assert_not_called()
                    else:
                        comments.assert_called_once_with(repo, pr)
                    row = db.findings_for_card(c, card["id"])[0]
                    if case not in ("foreign", "mine"):
                        self.assertEqual(row["status"], "rejected")
                        continue
                    self.assertEqual((row["status"], row["blocking_level"]), ("confirmed", "blocking"))
                    commenter.process(c, db.get_card(c, card["key"]))
                result = db.get_card(c, card["key"])
                self.assertEqual(result["status"], "commented")
                finding = db.findings_for_card(c, card["id"])[0]
                url = f"https://github.com/{repo}/pull/{pr}#issuecomment-99001"
                if login == "other":
                    self.assertEqual(finding["comment_id"], "exists")
                    self.assertEqual(db.lgtm_blockers(c, result), ["foreign_blocking_open"])
                    ack = c.execute("SELECT detail FROM events WHERE key=? AND type='comment_dryrun'",
                                    (card["key"],)).fetchone()
                    self.assertIn(url, json.loads(ack["detail"])["body"])
                else:
                    self.assertEqual(finding["comment_id"], url)
                    self.assertEqual(db.lgtm_blockers(c, result), ["open_blocking"])

    def test_marker_lookup_failure_preserves_completed_verdicts(self):
        repo, pr, head = "team/app", 720, "a" * 40
        low = {"confirmed": True, "signal_score": 60, "harm_class": "functional"}
        with (
            db.connect() as c,
            mock.patch.object(prdiff, "fetch", return_value=CODE_DIFF_H1),
            mock.patch.object(worktree, "make_worktree", side_effect=self._make_wt),
            mock.patch.object(worktree, "remove_worktree"),
            mock.patch.object(engines, "run_json", side_effect=[{"confirmed": True}, low]) as llm,
            mock.patch.object(ghclient, "list_review_comments_strict", side_effect=ghclient.GhError("lookup failed")) as lookup,
        ):
            card = self._create_hybrid_card(c, repo, pr, head)
            db.set_status(c, card["id"], "verifying")
            for rule in ("cart", "items", "price"):
                fp = keys.finding_fp(repo, pr, "src/hooks/useCart.ts", "11", rule)
                detail = {"rule": rule, "problem": rule, "blocking_level": "blocking"}
                db.upsert_finding(c, card["id"], repo, pr, head, fp, rule, json.dumps(detail),
                                  "src/hooks/useCart.ts", "11", "high", "high", "pending_verify",
                                  blocking_level="blocking")

            config.CFG["verify_concurrency"] = 1
            tick._process_one(verifier.process, db.get_card(c, card["key"]), "verifier")
            lookup.assert_called_once_with(repo, pr)
            completed, = db.findings_for_card(c, card["id"], "confirmed")
            self.assertEqual(len(db.findings_for_card(c, card["id"], "pending_verify")), 2)

            # Retry the two pending findings in parallel. A successful empty lookup permits rejection.
            config.CFG["verify_concurrency"] = 2
            llm.reset_mock(side_effect=True)
            llm.return_value = low
            lookup.reset_mock(side_effect=True)
            lookup.return_value = []
            verifier.process(c, db.get_card(c, card["key"]))
            self.assertEqual(llm.call_count, 2)
            lookup.assert_called_once_with(repo, pr)
            retained, = db.findings_for_card(c, card["id"], "confirmed")
            self.assertEqual(retained["fp"], completed["fp"])
            self.assertEqual(len(db.findings_for_card(c, card["id"], "rejected")), 2)
            self.assertEqual(db.get_card(c, card["key"])["status"], "commenting")

    def test_foreign_duplicate_blocking_holds_lgtm_until_local_accept_then_gate_opens(self):
        """Slice A (F128 형): 내 차단 지적이 남의 마커와 겹치면 게시하지 않고(exists) LGTM·승인을 막는다.
        새 head 에서도 foreign 소유를 유지(리마인드·반복 차단 집계 0)하고, 운영자 로컬 해제 후에만 게이트가 열린다."""
        repo, pr, h1, h2 = "zigbang/ceo-client", 520, "1" * 40, "2" * 40
        blocking = {
            "file": "packages/app/locale/ko/common.json", "line": "2", "rule": "pii-email",
            "blocking_level": "blocking", "evidence_level": "code_verified", "unverified_assumptions": [],
            "exit_criteria": "이메일 제거", "severity": "high", "confidence": "high",
            "title": "고객 이메일 노출", "evidence": '"email": "cs@zigbang.com"',
            "problem": "공개 번들에 이메일 노출", "fix": "환경 설정으로 이동",
        }

        def fake_llm(prompt, *a, **kw):
            if "3갈래 검증 기준" in prompt:
                return {"confirmed": True, "harm_class": "security_privacy", "demote_to": "", "reason": "ok"}
            if "decision_kind" in prompt or "작성자" in prompt and "status" in prompt:
                return {"status": "unresolved", "evidence": "그대로", "decision_kind": ""}
            return {"lgtm": False, "summary": "s", "findings": [dict(blocking)]}

        posted = []
        with db.connect() as c:
            def other_reviewer_comments(_r, _p):
                fps = [r["fp"] for r in c.execute("SELECT fp FROM findings WHERE pr_number=?", (pr,)).fetchall()]
                cms = [{
                    "id": 99001,
                    "login": "breadceo",
                    "body": "타 리뷰어 지적\n" + "".join(f"<!-- hermes:fp={fp} -->" for fp in fps),
                }]
                for idx, (_repo, _pr, body) in enumerate(posted, 1):
                    cms.append({"id": 99100 + idx, "login": "lovejaco", "body": body})
                return cms

            base_patches = dict(
                my_login=mock.patch.object(ghclient, "my_login", return_value="lovejaco"),
                ident=mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "teammate", "assignees": []}),
                replies=mock.patch.object(ghclient, "collect_author_replies", return_value=[]),
                comments=mock.patch.object(ghclient, "list_review_comments", side_effect=other_reviewer_comments),
                bots=mock.patch.object(ghclient, "other_bot_findings", return_value=[]),
                post=mock.patch.object(ghclient, "pr_comment", side_effect=lambda *a: posted.append(a) or "u"),
                diff=mock.patch.object(prdiff, "fetch", return_value=LOCALE_DIFF),
                mk=mock.patch.object(worktree, "make_worktree", side_effect=self._make_wt),
                rm=mock.patch.object(worktree, "remove_worktree"),
                changed=mock.patch.object(worktree, "changed_files_between", return_value=set()),
                llm=mock.patch.object(engines, "run_json", side_effect=fake_llm),
                refresh=mock.patch.object(reviewer, "refresh_author_decisions"),
            )
            for p in base_patches.values():
                p.start()
            try:
                card1 = self._create_hybrid_card(c, repo, pr, h1, title="copy: email")
                with mock.patch.object(ghclient, "pr_view", return_value={
                        "state": "OPEN", "isDraft": False, "headRefOid": h1, "author": {"login": "teammate"}}):
                    reviewer.process(c, card1)
                    verifier.process(c, c.execute("SELECT * FROM cards WHERE id=?", (card1["id"],)).fetchone())
                    commenter.process(c, c.execute("SELECT * FROM cards WHERE id=?", (card1["id"],)).fetchone())
                card1 = c.execute("SELECT * FROM cards WHERE id=?", (card1["id"],)).fetchone()
                # dry_run_comments=True 이므로 실제 POST 는 0회이고, 타 리뷰어 차단 링크 안내가 DRYRUN 초안으로 저장된다.
                self.assertEqual(posted, [])
                dry_ev = c.execute(
                    "SELECT detail FROM events WHERE key=? AND type='comment_dryrun' ORDER BY id DESC LIMIT 1",
                    (card1["key"],),
                ).fetchone()
                self.assertIsNotNone(dry_ev)
                dry_det = json.loads(dry_ev["detail"])
                self.assertTrue(dry_det.get("foreign_ack_only"))
                ack_body = dry_det.get("body") or ""
                self.assertIn("@teammate", ack_body)
                self.assertIn(f"https://github.com/{repo}/pull/{pr}#issuecomment-99001", ack_body)
                self.assertIn("`breadceo` 리뷰", ack_body)
                self.assertNotIn("@breadceo", ack_body)
                self.assertIn("해소되면 승인 가능합니다", ack_body)
                self.assertIn("hermes:foreign-block-ack=", ack_body)
                self.assertNotIn("hermes:fp=", ack_body)
                self.assertEqual(card1["status"], "commented")
                f = c.execute("SELECT * FROM findings WHERE pr_number=?", (pr,)).fetchone()
                self.assertEqual((f["status"], f["comment_id"]), ("posted", "exists"))
                self.assertEqual(db.lgtm_blockers(c, card1), ["foreign_blocking_open"])
                self.assertEqual(c.execute("SELECT COUNT(*) FROM cards WHERE kind='approve'").fetchone()[0], 0)

                # 새 head: foreign 소유를 유지(리마인드·반복 차단 집계 0)하고 내 이름으로 게시되지 않는다.
                db.set_status(c, card1["id"], "archived")
                card2 = self._create_hybrid_card(c, repo, pr, h2, title="copy: email")
                with mock.patch.object(ghclient, "pr_view", return_value={
                        "state": "OPEN", "isDraft": False, "headRefOid": h2, "author": {"login": "teammate"}}):
                    reviewer.process(c, card2)
                    for _ in range(3):
                        cur = c.execute("SELECT * FROM cards WHERE id=?", (card2["id"],)).fetchone()
                        if cur["status"] == "verifying":
                            verifier.process(c, cur)
                        elif cur["status"] == "commenting":
                            commenter.process(c, cur)
                card2 = c.execute("SELECT * FROM cards WHERE id=?", (card2["id"],)).fetchone()
                self.assertEqual(posted, [])
                self.assertEqual(card2["status"], "commented")
                rows = c.execute("SELECT status, comment_id FROM findings WHERE pr_number=?", (pr,)).fetchall()
                self.assertTrue(all(r["comment_id"] == "exists" for r in rows), [tuple(r) for r in rows])
                meta2 = json.loads(card2["payload"])
                self.assertEqual(meta2.get("circuit_breaker_files") or [], [])
                self.assertFalse(meta2.get("force_post"))
                self.assertIn("foreign_blocking_open", db.lgtm_blockers(c, card2))
            finally:
                for p in reversed(list(base_patches.values())):
                    p.stop()

        # 운영자 로컬 해제(수용) → lgtm 1회 → 게이트 생성 → unblock 승인(DRYRUN).
        foreign_ids = []
        with db.connect() as c:
            foreign_ids = [r["id"] for r in c.execute(
                "SELECT id FROM findings WHERE pr_number=? AND status IN ('posted','confirmed','unresolved')", (pr,))]
        pr_open = {"state": "OPEN", "isDraft": False, "headRefOid": h2, "author": {"login": "teammate"},
                   "statusCheckRollup": []}
        with mock.patch.object(ghclient, "pr_view", return_value=pr_open), \
             mock.patch.object(dashboard, "_kick_fast_stages"):
            results = [dashboard.do_finding_action_detail("operator_dismiss", fid, card_id=card2["id"])
                       for fid in foreign_ids]
        self.assertTrue(all(r["ok"] for r in results), results)
        self.assertEqual(sum(1 for r in results if r["transitioned"]), 1)
        with db.connect() as c:
            card2 = c.execute("SELECT * FROM cards WHERE id=?", (card2["id"],)).fetchone()
            self.assertEqual(card2["status"], "lgtm")
            with mock.patch.object(ghclient, "pr_view", return_value=pr_open), \
                 mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
                 mock.patch("src.approver._notify_gate"):
                approver.create_gate(c, card2)
            gate = c.execute("SELECT * FROM cards WHERE kind='approve' AND pr_number=?", (pr,)).fetchone()
            self.assertEqual(gate["status"], "approve_blocked")
            body = approver.preview_approve_body(c, gate)
            self.assertIn("타 리뷰어 차단 로컬 해제(수용)", body)
            self.assertNotIn("승인 보류", body)

    def test_dashboard_dismiss_respects_partial_review_and_override_unlocks_lgtm(self):
        config.CFG["partial_review_blocks_lgtm"] = True
        repo, pr, h1 = "zigbang/ceo-client", 502, "3" * 40
        with db.connect() as c:
            card = self._create_hybrid_card(
                c, repo, pr, h1,
                extra_payload={"partial_review": True, "omitted_code_files": ["src/big.ts"]},
            )
            db.set_status(c, card["id"], "commented")
            db.upsert_finding(
                c, card["id"], repo, pr, h1, f"{repo}#{pr}:a.ts:b1",
                "차단 결함", "{}", "a.ts", "11", "high", "high", "posted", blocking_level="blocking",
            )
            db.upsert_finding(
                c, card["id"], repo, pr, h1, f"{repo}#{pr}:a.ts:n1",
                "사소한 의견", "{}", "a.ts", "12", "low", "medium", "posted", blocking_level="nit",
            )
            b_row = c.execute("SELECT id FROM findings WHERE fp=?", (f"{repo}#{pr}:a.ts:b1",)).fetchone()

        with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": h1}), \
             mock.patch.object(dashboard, "kick_tick"):
            # Dismissing the blocking finding does NOT bypass partial_review!
            self.assertTrue(dashboard.do_finding_action("operator_dismiss", b_row["id"]))
            with db.connect() as c:
                cur = c.execute("SELECT status FROM cards WHERE id=?", (card["id"],)).fetchone()
                self.assertEqual(cur["status"], "commented")

            # Explicit override_partial_review unlocks LGTM (even though nit is still posted)
            self.assertTrue(dashboard.do_action("override_partial_review", card["id"]))
            with db.connect() as c:
                cur = c.execute("SELECT status FROM cards WHERE id=?", (card["id"],)).fetchone()
                self.assertEqual(cur["status"], "lgtm")

    def test_verifier_error_and_quota_preserve_pending_verify_and_block_lgtm(self):
        repo, pr, h1 = "zigbang/ceo-client", 503, "4" * 40
        with db.connect() as c:
            card = self._create_hybrid_card(c, repo, pr, h1)
            db.set_status(c, card["id"], "verifying")
            card = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
            db.upsert_finding(
                c, card["id"], repo, pr, h1, f"{repo}#{pr}:a.ts:r1",
                "bug", "{}", "a.ts", "10", "high", "high", "pending_verify", blocking_level="blocking",
            )

        # Case 1: non-quota verifier timeout -> stays pending_verify, card does NOT reach lgtm
        with mock.patch.object(prdiff, "fetch", return_value=CODE_DIFF_H1), \
             mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "teammate", "assignees": []}), \
             mock.patch.object(ghclient, "collect_author_replies", return_value=[]), \
             mock.patch.object(ghclient, "other_bot_findings", return_value=[]), \
             mock.patch.object(worktree, "make_worktree", side_effect=self._make_wt), \
             mock.patch.object(worktree, "remove_worktree"), \
             mock.patch.object(engines, "run_json", side_effect=TimeoutError("verify timed out")):
            tick._process_one(verifier.process, card, "verifier")
            with db.connect() as c:
                f = c.execute("SELECT status FROM findings WHERE pr_number=?", (pr,)).fetchone()
                cur = c.execute("SELECT status FROM cards WHERE id=?", (card["id"],)).fetchone()
                self.assertEqual(f["status"], "pending_verify")
                self.assertEqual(cur["status"], "verifying")

        # Case 2: quota error -> stays pending_verify, card requeues to triage
        with mock.patch.object(prdiff, "fetch", return_value=CODE_DIFF_H1), \
             mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "teammate", "assignees": []}), \
             mock.patch.object(ghclient, "collect_author_replies", return_value=[]), \
             mock.patch.object(ghclient, "other_bot_findings", return_value=[]), \
             mock.patch.object(worktree, "make_worktree", side_effect=self._make_wt), \
             mock.patch.object(worktree, "remove_worktree"), \
             mock.patch.object(engines, "run_json", side_effect=RuntimeError("Claude usage limit reached")), \
             mock.patch("src.tick.notify.send"):
            tick._process_one(verifier.process, card, "verifier")
            with db.connect() as c:
                f = c.execute("SELECT status FROM findings WHERE pr_number=?", (pr,)).fetchone()
                cur = c.execute("SELECT status FROM cards WHERE id=?", (card["id"],)).fetchone()
                self.assertEqual(f["status"], "pending_verify")
                self.assertEqual(cur["status"], "triage")

    def test_tick_recovers_orphan_reviewing_card_and_sync_pr_uses_zero_llm(self):
        repo, pr, h1 = "zigbang/ceo-client", 504, "5" * 40
        with db.connect() as c:
            card = self._create_hybrid_card(c, repo, pr, h1, title="Merge branch 'main' into feat", head_ref="release/v1")
            db.set_status(c, card["id"], "reviewing")

        tick._recover_orphan_reviewing()
        with db.connect() as c:
            cur = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
            self.assertEqual(cur["status"], "intake")

            with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": h1}), \
                 mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "teammate", "assignees": []}), \
                 mock.patch.object(ghclient, "collect_author_replies", return_value=[]), \
                 mock.patch.object(ghclient, "other_bot_findings", return_value=[]), \
                 mock.patch.object(prdiff, "fetch", return_value=CODE_DIFF_H1), \
                 mock.patch.object(engines, "run_json") as m_llm:
                reviewer.process(c, cur)
                cur = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
                self.assertEqual(cur["status"], "commented")
                m_llm.assert_not_called()

    def test_multi_head_roundtrip_increments_and_state_md_projects(self):
        repo, pr, h1, h2 = "zigbang/ceo-client", 505, "6" * 40, "7" * 40
        config.CFG["count_dryrun_roundtrip"] = True
        with db.connect() as c:
            # Turn 1: blocking finding posted (dry-run)
            card1 = self._create_hybrid_card(c, repo, pr, h1)
            with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": h1, "author": {"login": "teammate"}}), \
                 mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
                 mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "teammate", "assignees": []}), \
                 mock.patch.object(ghclient, "collect_author_replies", return_value=[]), \
                 mock.patch.object(ghclient, "list_review_comments", return_value=[]), \
                 mock.patch.object(ghclient, "other_bot_findings", return_value=[]), \
                 mock.patch.object(prdiff, "fetch", return_value=CODE_DIFF_H1), \
                 mock.patch.object(worktree, "make_worktree", side_effect=self._make_wt), \
                 mock.patch.object(worktree, "remove_worktree"), \
                 mock.patch.object(engines, "run_json", side_effect=[
                     {"lgtm": False, "summary": "hook", "findings": [{
                         "file": "src/hooks/useCart.ts", "line": "12",
                         "rule": "missing-abort", "blocking_level": "blocking",
                         "evidence_level": "code_verified", "unverified_assumptions": [],
                         "exit_criteria": "언마운트 cleanup에서 AbortController.abort() 호출",
                         "severity": "high", "confidence": "high",
                         "title": "언마운트 취소 누락", "evidence": "fetchCart();",
                         "problem": "이탈 후 응답 -> 메모리 누수", "fix": "AbortController 사용",
                     }]},
                     {"confirmed": True, "reason": "confirmed bug"},
                 ]):
                reviewer.process(c, card1)
                card1 = c.execute("SELECT * FROM cards WHERE id=?", (card1["id"],)).fetchone()
                verifier.process(c, card1)
                card1 = c.execute("SELECT * FROM cards WHERE id=?", (card1["id"],)).fetchone()
                commenter.process(c, card1)
                card1 = c.execute("SELECT * FROM cards WHERE id=?", (card1["id"],)).fetchone()
                self.assertEqual(card1["status"], "commented")

            # Turn 2: H2 with changed diff -> roundtrip_count increments to 1, closure resolves bug -> lgtm!
            card2 = self._create_hybrid_card(c, repo, pr, h2)
            with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": h2, "author": {"login": "teammate"}}), \
                 mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "teammate", "assignees": []}), \
                 mock.patch.object(ghclient, "collect_author_replies", return_value=[]), \
                 mock.patch.object(ghclient, "other_bot_findings", return_value=[]), \
                 mock.patch.object(prdiff, "fetch", return_value=CODE_DIFF_H2), \
                 mock.patch.object(worktree, "make_worktree", side_effect=self._make_wt), \
                 mock.patch.object(worktree, "remove_worktree"), \
                 mock.patch.object(worktree, "changed_files_between", return_value={"src/hooks/useCart.ts"}), \
                 mock.patch.object(engines, "run_json", side_effect=[
                     # Closure confirms fixed
                     {"status": "resolved", "evidence": "AbortController 추가됨"},
                     # Reviewer finds 0 new issues
                     {"lgtm": True, "summary": "clean", "findings": []},
                 ]):
                reviewer.process(c, card2)
                card2 = c.execute("SELECT * FROM cards WHERE id=?", (card2["id"],)).fetchone()
                self.assertEqual(card2["status"], "lgtm")
                st = db.get_pr_review_state(c, repo, pr)
                self.assertEqual(st["roundtrip_count"], 1)
                self.assertEqual(st["last_completed_head"], h2)
                self.assertTrue(os.path.isfile(os.path.join(review_store.pr_dir(repo, pr), "state.md")))


if __name__ == "__main__":
    unittest.main()
