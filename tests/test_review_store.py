import json
import os
import tempfile
import unittest

from src import config, db, review_store


class ReviewStoreAndDbContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_db = config.CFG["db_path"]
        self.orig_reviews = config.CFG.get("reviews_dir")
        config.CFG["db_path"] = os.path.join(self.tmp.name, "test.sqlite")
        config.CFG["reviews_dir"] = os.path.join(self.tmp.name, "reviews")
        db.init()

    def tearDown(self):
        config.CFG["db_path"] = self.orig_db
        if self.orig_reviews is None:
            config.CFG.pop("reviews_dir", None)
        else:
            config.CFG["reviews_dir"] = self.orig_reviews
        self.tmp.cleanup()

    def test_context_md_preserves_manual_notes_across_refreshes(self):
        meta1 = {"title": "v1", "author": "lovejaco", "head_sha": "111", "types": ["text_only"], "tier": "light"}
        ctx_path = review_store.write_context("zigbang/ceo-client", 42, meta1)
        with open(ctx_path, encoding="utf-8") as f:
            raw = f.read()
        edited = raw.replace(
            "(여기에 수동 메모를 적으면 메타 재수집 시 그대로 보존됩니다.)",
            "운영자 메모: 이 PR은 12월 배포 범위",
        )
        with open(ctx_path, "w", encoding="utf-8") as f:
            f.write(edited)

        meta2 = {"title": "v2 updated", "author": "lovejaco", "head_sha": "222", "types": ["security_auth"], "tier": "multi_agent"}
        review_store.write_context("zigbang/ceo-client", 42, meta2)
        with open(ctx_path, encoding="utf-8") as f:
            refreshed = f.read()
        self.assertIn("v2 updated", refreshed)
        self.assertIn("운영자 메모: 이 PR은 12월 배포 범위", refreshed)

    def test_state_md_projection_and_recovery_from_db(self):
        with db.connect() as c:
            cid = db.upsert_card(c, "review:zigbang/ceo-client#7:h1", "review", "zigbang/ceo-client", 7, "commented", "h1")
            db.reserve_attempt(c, "review:zigbang/ceo-client#7:h1", cid, "zigbang/ceo-client", 7, "h1", tier="standard")
            db.upsert_finding(
                c, cid, "zigbang/ceo-client", 7, "h1", "zigbang/ceo-client#7:a.ts:r1",
                "차단 이슈", "{}", "a.ts", "10", "high", "high", "posted", blocking_level="blocking",
            )
            db.complete_attempt(
                c, "review:zigbang/ceo-client#7:h1",
                file_diff_hashes={"a.ts": "hash1"}, blocking_posted=True, status="completed",
            )
            state_path = review_store.project_state_md(c, "zigbang/ceo-client", 7)
            self.assertTrue(os.path.isfile(state_path))
            os.remove(state_path)
            # Re-project cleanly from SQLite after file loss
            state_path2 = review_store.project_state_md(c, "zigbang/ceo-client", 7)
            with open(state_path2, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("차단 이슈", text)
            self.assertIn("last_completed_head" if False else "h1", text)

    def test_slot_cache_reuse_requires_exact_prompt_and_model_match(self):
        review_store.save_slot_result(
            "zigbang/ceo-client", 10, 1, "primary",
            prompt_sha256="p_hash", engine="codex", model="gpt-6.2-sol", effort="high",
            output={"lgtm": True, "findings": []},
        )
        hit = review_store.load_cached_slot_result(
            "zigbang/ceo-client", 10, 1, "primary",
            prompt_sha256="p_hash", engine="codex", model="gpt-6.2-sol", effort="high",
        )
        self.assertEqual(hit, {"lgtm": True, "findings": []})

        miss_prompt = review_store.load_cached_slot_result(
            "zigbang/ceo-client", 10, 1, "primary",
            prompt_sha256="different", engine="codex", model="gpt-6.2-sol", effort="high",
        )
        self.assertIsNone(miss_prompt)

        miss_effort = review_store.load_cached_slot_result(
            "zigbang/ceo-client", 10, 1, "primary",
            prompt_sha256="p_hash", engine="codex", model="gpt-6.2-sol", effort="medium",
        )
        self.assertIsNone(miss_effort)

    def test_lgtm_blockers_unified_contract(self):
        with db.connect() as c:
            cid = db.upsert_card(c, "review:zigbang/ceo-client#9:h1", "review", "zigbang/ceo-client", 9, "commented", "h1")
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            self.assertEqual(db.lgtm_blockers(c, card), [])

            # Non-blocking & nit alone do NOT block LGTM
            db.upsert_finding(
                c, cid, "zigbang/ceo-client", 9, "h1", "fp:nit",
                "nit title", "{}", "a.ts", "1", "low", "medium", "posted", blocking_level="nit",
            )
            db.upsert_finding(
                c, cid, "zigbang/ceo-client", 9, "h1", "fp:nb",
                "nb title", "{}", "a.ts", "2", "medium", "medium", "dismiss_pending", blocking_level="non_blocking",
            )
            self.assertEqual(db.lgtm_blockers(c, card), [])

            # Legacy NULL blocking_level IS treated as blocking
            db.upsert_finding(
                c, cid, "zigbang/ceo-client", 9, "h1", "fp:legacy",
                "legacy title", "{}", "a.ts", "3", "high", "high", "posted", blocking_level=None,
            )
            self.assertIn("open_blocking", db.lgtm_blockers(c, card))

            # partial_review blocks only when partial_review_blocks_lgtm=True until explicit override
            db.merge_payload(c, cid, {"partial_review": True})
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            self.assertNotIn("partial_review", db.lgtm_blockers(c, card))
            old_flag = config.CFG.get("partial_review_blocks_lgtm")
            config.CFG["partial_review_blocks_lgtm"] = True
            try:
                self.assertIn("partial_review", db.lgtm_blockers(c, card))
                db.set_partial_review_override(c, "zigbang/ceo-client", 9, True)
                self.assertNotIn("partial_review", db.lgtm_blockers(c, card))
            finally:
                if old_flag is None:
                    config.CFG.pop("partial_review_blocks_lgtm", None)
                else:
                    config.CFG["partial_review_blocks_lgtm"] = old_flag

            # stale_head blocks
            self.assertIn("stale_head", db.lgtm_blockers(c, card, stale_head=True))

    def test_roundtrip_count_idempotent_and_ignores_unchanged_diff_or_nit_only(self):
        with db.connect() as c:
            # Attempt 1: nit only (blocking_posted=False) -> no roundtrip increment on Attempt 2
            db.reserve_attempt(c, "att1", 1, "zigbang/ceo-client", 50, "h1")
            db.complete_attempt(c, "att1", file_diff_hashes={"a.ts": "h1"}, blocking_posted=False)
            self.assertEqual(db.record_roundtrip_if_due(c, "zigbang/ceo-client", 50, "att2", {"a.ts": "h2"}), 0)

            # Attempt 2: blocking posted -> unchanged diff (pure rebase) still 0
            db.reserve_attempt(c, "att2", 2, "zigbang/ceo-client", 50, "h2")
            db.complete_attempt(c, "att2", file_diff_hashes={"a.ts": "h2"}, blocking_posted=True)
            self.assertEqual(db.record_roundtrip_if_due(c, "zigbang/ceo-client", 50, "att3", {"a.ts": "h2"}), 0)

            # Attempt 3: diff changed -> increments once, duplicate calls stay 1
            self.assertEqual(db.record_roundtrip_if_due(c, "zigbang/ceo-client", 50, "att3", {"a.ts": "h3"}), 1)
            self.assertEqual(db.record_roundtrip_if_due(c, "zigbang/ceo-client", 50, "att3_retry", {"a.ts": "h3"}), 1)

    def test_purge_old_preserves_suppression_history_for_open_pr(self):
        old_ts = db.now() - 30 * 86400
        with db.connect() as c:
            # Open PR (root card monitoring) + old archived review card with dismissed & rejected findings
            db.upsert_card(c, "root:zigbang/ceo-client#88", "root", "zigbang/ceo-client", 88, "monitoring", "h2")
            old_cid = db.upsert_card(c, "review:zigbang/ceo-client#88:h1", "review", "zigbang/ceo-client", 88, "archived", "h1")
            c.execute("UPDATE cards SET updated_at=? WHERE id=?", (old_ts, old_cid))
            db.upsert_finding(c, old_cid, "zigbang/ceo-client", 88, "h1", "fp:dis", "d", "{}", "a.ts", "1", "medium", "medium", "dismissed", blocking_level="blocking")
            db.upsert_finding(c, old_cid, "zigbang/ceo-client", 88, "h1", "fp:rej", "r", "{}", "a.ts", "2", "medium", "medium", "rejected", blocking_level="blocking")

            # Closed PR (root card archived) -> dismissed & rejected SHOULD be purged
            rcid_closed = db.upsert_card(c, "root:zigbang/ceo-client#89", "root", "zigbang/ceo-client", 89, "archived", "h1")
            c.execute("UPDATE cards SET updated_at=? WHERE id=?", (old_ts, rcid_closed))
            old_cid2 = db.upsert_card(c, "review:zigbang/ceo-client#89:h1", "review", "zigbang/ceo-client", 89, "archived", "h1")
            c.execute("UPDATE cards SET updated_at=? WHERE id=?", (old_ts, old_cid2))
            db.upsert_finding(c, old_cid2, "zigbang/ceo-client", 89, "h1", "fp:closed_rej", "r", "{}", "b.ts", "1", "medium", "medium", "rejected", blocking_level="blocking")

            db.purge_old(c, days=14)

            kept_88 = c.execute("SELECT fp FROM findings WHERE pr_number=88").fetchall()
            self.assertEqual({r["fp"] for r in kept_88}, {"fp:dis", "fp:rej"})
            kept_89 = c.execute("SELECT fp FROM findings WHERE pr_number=89").fetchall()
            self.assertEqual(kept_89, [])


if __name__ == "__main__":
    unittest.main()
