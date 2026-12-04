import json
import os
import tempfile
import unittest
from unittest import mock

from src import (approver, commenter, config, dashboard, db, engines, ghclient,
                 guidelines, prdiff, review_store, reviewer, tick, verifier, worktree)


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
                     # Reviewer (light sonnet) returns 1 nit
                     {"lgtm": True, "summary": "텍스트 변경", "findings": [{
                         "file": "packages/app/locale/ko/common.json", "line": "2",
                         "rule": "minor-copy", "blocking_level": "nit",
                         "severity": "low", "confidence": "medium",
                         "title": "공백 정리", "evidence": '"email": "cs@zigbang.com"',
                         "problem": "사소한 포맷", "fix": "정리하면 좋겠습니다",
                     }]},
                     # Verifier confirms the nit
                     {"confirmed": True, "reason": "valid nit"},
                 ]):
                reviewer.process(c, card1)
                card1 = c.execute("SELECT * FROM cards WHERE id=?", (card1["id"],)).fetchone()
                self.assertEqual(card1["status"], "verifying")

                verifier.process(c, card1)
                card1 = c.execute("SELECT * FROM cards WHERE id=?", (card1["id"],)).fetchone()
                self.assertEqual(card1["status"], "commenting")

                commenter.process(c, card1)
                card1 = c.execute("SELECT * FROM cards WHERE id=?", (card1["id"],)).fetchone()
                # LGTM with comments: nit alone does NOT block lgtm!
                self.assertEqual(card1["status"], "lgtm")
                m_comment.assert_not_called()  # dry_run_comments=True -> 0 external writes

                # Draft file exists and carries [nit] label
                draft_path = os.path.join(review_store.turn_dir(repo, pr, 1), "comment-draft.md")
                self.assertTrue(os.path.isfile(draft_path))
                with open(draft_path, encoding="utf-8") as f:
                    draft_body = f.read()
                self.assertIn("[nit]", draft_body)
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
