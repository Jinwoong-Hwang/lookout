"""Regression tests for PR 2/5: hybrid pipeline safety fixes (B6-B11) and non-blocking precision."""
import json
import os
import tempfile
import unittest
from unittest import mock

from src import (
    commenter,
    config,
    db,
    engines,
    ghclient,
    guidelines,
    handler,
    review_store,
    verifier,
    worktree,
)

REPO = "acme/web-app"


class PR2HybridFixesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_db = config.CFG.get("db_path")
        self._old_reviews = config.CFG.get("reviews_dir")
        self._old_dry_c = config.CFG.get("dry_run_comments")
        self._old_dry_a = config.CFG.get("dry_run_approve")
        self._old_partial = config.CFG.get("partial_review_blocks_lgtm")
        self._old_demote = config.CFG.get("allow_verifier_demote")
        config.CFG["db_path"] = os.path.join(self._tmp.name, "test.sqlite")
        config.CFG["reviews_dir"] = os.path.join(self._tmp.name, "reviews")
        db.init()

    def tearDown(self):
        for k, v in (
            ("db_path", self._old_db),
            ("reviews_dir", self._old_reviews),
            ("dry_run_comments", self._old_dry_c),
            ("dry_run_approve", self._old_dry_a),
            ("partial_review_blocks_lgtm", self._old_partial),
            ("allow_verifier_demote", self._old_demote),
        ):
            if v is None:
                config.CFG.pop(k, None)
            else:
                config.CFG[k] = v
        self._tmp.cleanup()

    def test_reviews_root_empty_fallback(self):
        config.CFG["reviews_dir"] = ""
        self.assertEqual(review_store.reviews_root(), config.path("reviews"))
        config.CFG["reviews_dir"] = "   "
        self.assertEqual(review_store.reviews_root(), config.path("reviews"))

    def test_b6_run_review_slots_rejects_missing_findings_key_or_malformed_items(self):
        plan = {
            "repo": REPO, "pr_number": 20, "head_sha": "c" * 40,
            "reviewers": [{"slot": "primary", "resolved": {"engine": "codex", "model": "gpt-test", "effort": "high"}, "prompt_sha256": "p1"}],
        }
        prompts = {"primary": "review prompt"}
        for bad_payload in (
            {},
            {"findings": "not-a-list"},
            {"findings": ["not-an-object"]},
            {"findings": [{"title": "missing sev/conf"}]},
            {"findings": [], "blocking_verdicts": "not-a-list"},
        ):
            with self.assertRaises(handler.SlotExecutionError) as ctx:
                handler.run_review_slots(
                    plan, prompts, attempt_id="att-b6", seq=1,
                    reviews_root=config.CFG["reviews_dir"],
                    make_worktree_fn=lambda *a, **kw: self._tmp.name,
                    remove_worktree_fn=lambda *a, **kw: None,
                    run_json_fn=lambda *a, **kw: bad_payload,
                )
            self.assertFalse(ctx.exception.is_quota)

    def test_b7_partial_review_default_and_zero_files_oversize_always_block_lgtm(self):
        head = "d" * 40
        with db.connect() as c:
            cid = db.upsert_card(
                c, f"review:{REPO}#21@{head[:10]}", "review", REPO, 21, "commenting", head, "main",
                payload={
                    "review_pipeline": "hybrid",
                    "partial_review": True,
                    "skip_new_exploration": True,
                    "oversize_files": ["src/huge.ts"],
                    "included_files_count": 0,
                },
            )
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            config.CFG.pop("partial_review_blocks_lgtm", None)
            self.assertIn("partial_review", db.lgtm_blockers(c, card))
            config.CFG["partial_review_blocks_lgtm"] = False
            self.assertIn("partial_review", db.lgtm_blockers(c, card))

    def test_b8_commenter_does_not_defer_non_blocking_when_dry_run_approve_true(self):
        head = "e" * 40
        config.CFG["dry_run_comments"] = False
        config.CFG["dry_run_approve"] = True
        with db.connect() as c:
            cid = db.upsert_card(
                c, f"review:{REPO}#22@{head[:10]}", "review", REPO, 22, "commenting", head, "main",
                payload={"review_pipeline": "hybrid", "author": "dev", "hybrid_tier": "standard"},
            )
            db.upsert_finding(
                c, cid, REPO, 22, head, f"{REPO}#22:src/a.ts:nb1",
                "non-blocking note", json.dumps({"problem": "p", "fix": "f"}), "src/a.ts", "10",
                "medium", "high", "confirmed", blocking_level="non_blocking",
            )
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": head, "author": {"login": "dev"}}
            posted = []
            with mock.patch.object(ghclient, "pr_view", return_value=pr_info), \
                 mock.patch.object(ghclient, "my_login", return_value="reviewer1"), \
                 mock.patch.object(ghclient, "list_review_comments", return_value=[]), \
                 mock.patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b: posted.append(b) or "https://github.com/acme/web-app/pull/22#issuecomment-99"):
                commenter.process(c, card)
            self.assertEqual(len(posted), 1)
            row = c.execute("SELECT comment_id FROM findings WHERE card_id=?", (cid,)).fetchone()
            self.assertIn("issuecomment-99", row["comment_id"])

    def test_b9_changes_requested_from_other_reviewer_sets_revoked_without_branch_protection(self):
        info = {
            "reviewDecision": "",
            "reviews": [
                {"state": "APPROVED", "author": {"login": "alice"}, "commit": {"oid": "1" * 40}},
                {"state": "CHANGES_REQUESTED", "author": {"login": "bob"}, "commit": {"oid": "1" * 40}},
            ],
        }
        st = ghclient.approval_state_from_pr_view(info, my_login_fn=lambda: "me")
        self.assertTrue(st["other_approved"])
        self.assertTrue(st["revoked"])

    def test_b10_verifier_demote_disabled_by_default_and_high_harm_vetoed_all_categories(self):
        config.CFG.pop("allow_verifier_demote", None)
        vetoed, rule = verifier._evaluate_r6b_demote_veto({
            "demote_to": "non_blocking",
            "demote_category": "base_unexpanded",
            "harm_class": "functional",
            "demote_evidence": "src/a.ts:12",
        })
        self.assertTrue(vetoed)
        self.assertEqual(rule, "R6b_veto_demote_disabled")

        for cat in verifier.VALID_DEMOTE_CATEGORIES:
            for harm in verifier.HIGH_HARM_CLASSES:
                v, r = verifier._evaluate_r6b_demote_veto({
                    "demote_to": "non_blocking",
                    "demote_category": cat,
                    "harm_class": harm,
                    "demote_evidence": "src/a.ts:12",
                }, allow_demote=True)
                self.assertTrue(v, f"expected veto for {cat}/{harm}")
                self.assertIn("high_harm", r)

    def test_b11_verifier_sanitizes_shared_worktree_when_non_blocking_engine_is_agy(self):
        head = "f" * 40
        with db.connect() as c:
            cid = db.upsert_card(
                c, f"review:{REPO}#25@{head[:10]}", "review", REPO, 25, "verifying", head, "main",
                payload={"review_pipeline": "hybrid", "review_mode": "auto", "author": "dev", "hybrid_tier": "standard"},
            )
            db.set_engine(c, cid, "auto")
            db.upsert_finding(
                c, cid, REPO, 25, head, f"{REPO}#25:src/a.ts:blk1",
                "blk", json.dumps({"problem": "p", "fix": "f"}), "src/a.ts", "4",
                "high", "high", "pending_verify", blocking_level="blocking",
            )
            db.upsert_finding(
                c, cid, REPO, 25, head, f"{REPO}#25:src/a.ts:nb1",
                "nb", json.dumps({"problem": "p", "fix": "f"}), "src/a.ts", "5",
                "medium", "high", "pending_verify", blocking_level="non_blocking",
            )
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            wt_engines = []

            def fake_make_wt(repo, pr, h, engine="", **kw):
                wt_engines.append(engine)
                return self._tmp.name

            def fake_auto_stage_slot(_c, _stage, *, has_blocking=True, **_kw):
                if has_blocking:
                    return {"engine": "claude", "model": "claude-opus-5", "effort": "medium"}
                return {"engine": "agy", "model": "gemini-4-hydrogen", "effort": "medium"}

            def fake_resolve(spec, **_kw):
                return {"resolved": dict(spec)}

            with mock.patch.object(engines, "auto_stage_slot", side_effect=fake_auto_stage_slot), \
                 mock.patch.object(guidelines, "resolve_slot_model", side_effect=fake_resolve), \
                 mock.patch.object(worktree, "make_worktree", side_effect=fake_make_wt), \
                 mock.patch.object(worktree, "remove_worktree"), \
                 mock.patch.object(verifier.prdiff, "fetch", return_value="diff --git a/src/a.ts b/src/a.ts\n"), \
                 mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "dev", "assignees": []}), \
                 mock.patch.object(ghclient, "collect_author_replies", return_value=[]), \
                 mock.patch.object(engines, "run_json", return_value={"confirmed": True, "reason": "ok"}):
                verifier.process(c, card)
            self.assertEqual(wt_engines, ["agy"])

    def test_non_blocking_precision_defaults_in_policy(self):
        pol = guidelines.load_policy()
        self.assertEqual(pol["budgets"]["max_non_blocking_findings"], 3)
        self.assertEqual(pol["budgets"]["max_nit_findings"], 0)


if __name__ == "__main__":
    unittest.main()
