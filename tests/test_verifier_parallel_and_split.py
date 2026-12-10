import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from src import config, db, engines, ghclient, prdiff, verifier, worktree


REPO = "example/lookout-fixture"
PR = 10530
HEAD = "a" * 40
ANCHOR = "src/service/handler.ts"
READY = {"claude": {"ready": True}, "codex": {"ready": True}}
CODEX_MODELS = [
    {"slug": "gpt-6.2-sol", "efforts": ["low", "medium", "high"]},
    {"slug": "gpt-5.3-codex", "efforts": ["low", "medium", "high"]},
]


def _diff_for(path: str) -> str:
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n+++ b/{path}\n"
        f"@@ -1 +1,2 @@\n const original = true;\n+check();\n"
    )


class VerifierParallelAndSplitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(config.CFG, {
            "db_path": str(self.tmp / "test.sqlite"),
            "reviews_dir": str(self.tmp / "reviews"),
            "worktree_dir": str(self.tmp / "worktrees"),
            "repo_cache_dir": str(self.tmp / "repos"),
            "review_pipeline": "hybrid",
            "dry_run_comments": True,
            "verify_concurrency": 3,
            "max_concurrent_llm_calls": 4,
        }))
        for obj, attr, result in (
            (engines, "availability", READY),
            (engines, "codex_models", CODEX_MODELS),
            (ghclient, "my_login", "lookout-fixture"),
            (ghclient, "pr_author_identity", {"login": "dev"}),
            (ghclient, "collect_author_replies", []),
            (worktree, "make_worktree", str(self.tmp)),
            (worktree, "remove_worktree", None),
            (worktree, "local_file_diff", None),
            (prdiff, "fetch", _diff_for(ANCHOR)),
        ):
            self.enterContext(mock.patch.object(obj, attr, return_value=result))
        self.enterContext(mock.patch.object(ghclient, "_run", side_effect=AssertionError("Unexpected gh call")))
        db.init()
        self.c = self.enterContext(db.connect())

    def _card(self, *, engine: str = "auto", payload_extra: dict | None = None):
        key = f"fixture:{REPO}#{PR}:{HEAD}"
        payload = {
            "title": "feat: parallel verify test",
            "author": "dev",
            "head_ref": "feat/verify",
            "approval_state": {},
            "review_pipeline": "hybrid",
            **(payload_extra or {}),
        }
        db.upsert_card(self.c, key, "review", REPO, PR, "verifying", HEAD, "main", payload=payload)
        card = db.get_card(self.c, key)
        if engine:
            db.set_engine(self.c, card["id"], engine)
            card = db.get_card(self.c, key)
        return card

    def _add_finding(self, card, fp: str, *, level: str = "blocking", title: str | None = None):
        body = {
            "file": ANCHOR,
            "line": "2",
            "rule": fp,
            "blocking_level": level,
            "severity": "high" if level == "blocking" else "low",
            "confidence": "high",
            "evidence_level": "code_verified",
            "title": title or f"Finding {fp}",
            "evidence": "check();",
            "problem": f"Problem for {fp}",
            "fix": f"Fix for {fp}",
            "exit_criteria": f"Exit criteria for {fp}",
        }
        ok = db.upsert_finding(
            self.c, card["id"], REPO, PR, HEAD, fp, title or f"Finding {fp}",
            json.dumps(body, ensure_ascii=False), ANCHOR, "2",
            body["severity"], "high", "pending_verify", blocking_level=level,
        )
        self.assertTrue(ok, fp)
        return self.c.execute("SELECT * FROM findings WHERE card_id=? AND fp=?", (card["id"], fp)).fetchone()

    def test_hybrid_auto_splits_blocking_and_non_blocking_models(self):
        engines.save_auto_pool(self.c, {
            "claude": {"enabled": False, "weight": 0},
            "codex": {"enabled": True, "weight": 6},
            "agy": {"enabled": False, "weight": 0},
        })
        self.assertIsNotNone(engines.save_review_defaults(self.c, {
            "engine": "auto",
            "codex": {"model": "gpt-5.3-codex", "effort": "medium"},
        }))
        self.assertIsNotNone(engines.save_advanced_models(self.c, {
            "codex": {"enabled": True, "model": "gpt-6.2-sol", "effort": "high"},
        }))
        card = self._card(engine="auto")
        self._add_finding(card, "blk-1", level="blocking", title="BLK-ITEM-1")
        self._add_finding(card, "nb-1", level="non_blocking", title="NB-ITEM-1")
        self._add_finding(card, "nit-1", level="nit", title="NIT-ITEM-1")

        recorded = {}
        lock = threading.Lock()
        orig_auto_stage_slot = engines.auto_stage_slot
        commit_flags: list[bool] = []

        def _spy_auto_stage_slot(*args, **kwargs):
            commit_flags.append(bool(kwargs.get("commit_state", True)))
            return orig_auto_stage_slot(*args, **kwargs)

        def _run_json(prompt, engine="claude", **kw):
            for fp in ("blk-1", "nb-1", "nit-1"):
                if f"Problem for {fp}" in prompt:
                    with lock:
                        recorded[fp] = (engine, kw.get("model"), kw.get("effort"))
                    break
            return {"confirmed": True, "reason": "verified"}

        with mock.patch.object(engines, "auto_stage_slot", side_effect=_spy_auto_stage_slot), \
             mock.patch.object(engines, "run_json", side_effect=_run_json):
            verifier.process(self.c, card)

        # SWRR state is committed only once (for blocking_spec; non_blocking_spec uses commit_state=False)
        self.assertEqual(commit_flags, [True, False])
        self.assertEqual(recorded["blk-1"], ("codex", "gpt-6.2-sol", "high"))
        for fp in ("nb-1", "nit-1"):
            self.assertEqual(recorded[fp][0], "codex")
            self.assertEqual(recorded[fp][1], "gpt-5.3-codex")
            self.assertNotEqual(recorded[fp][2], "high")

        updated_card = db.get_card(self.c, card["key"])
        self.assertEqual(updated_card["status"], "commenting")
        meta = json.loads(updated_card["payload"])
        self.assertEqual(meta["verify_model"]["model"], "gpt-6.2-sol")
        self.assertEqual(meta["verify_model"]["effort"], "high")
        self.assertEqual(meta["verify_non_blocking_model"]["model"], "gpt-5.3-codex")
        self.assertNotEqual(meta["verify_non_blocking_model"]["effort"], "high")

    def test_hybrid_verify_runs_items_in_parallel_up_to_concurrency(self):
        card = self._card(engine="codex")
        for idx in range(1, 4):
            self._add_finding(card, f"par-{idx}", level="blocking", title=f"PAR-ITEM-{idx}")

        barrier = threading.Barrier(3, timeout=3.0)
        active = 0
        max_active = 0
        lock = threading.Lock()

        def _parallel_run(prompt, engine="claude", **kw):
            nonlocal active, max_active
            with lock:
                active += 1
                if active > max_active:
                    max_active = active
            try:
                barrier.wait()
                return {"confirmed": True, "reason": "ok"}
            finally:
                with lock:
                    active -= 1

        with mock.patch.object(engines, "run_json", side_effect=_parallel_run):
            verifier.process(self.c, card)

        self.assertEqual(max_active, 3)
        rows = db.findings_for_card(self.c, card["id"])
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["status"] == "confirmed" for r in rows))
        self.assertEqual(db.get_card(self.c, card["key"])["status"], "commenting")

    def test_partial_failure_persists_completed_and_cancels_unstarted(self):
        config.CFG["verify_concurrency"] = 2
        card = self._card(engine="codex")
        for idx in range(1, 5):
            self._add_finding(card, f"pf-{idx}", level="blocking", title=f"PF-ITEM-{idx}")

        started_both = threading.Barrier(2, timeout=3.0)
        fail_sent = threading.Event()
        called_tags: list[str] = []
        lock = threading.Lock()

        def _partial_fail_run(prompt, engine="claude", **kw):
            fp = next(f for f in ("pf-1", "pf-2", "pf-3", "pf-4") if f"Problem for {f}" in prompt)
            with lock:
                called_tags.append(fp)
            if fp == "pf-1":
                started_both.wait()
                # Wait until pf-2 raises and the main thread cancels unstarted futures
                fail_sent.wait(timeout=3.0)
                time.sleep(0.08)
                return {"confirmed": True, "reason": "completed before abort"}
            if fp == "pf-2":
                started_both.wait()
                fail_sent.set()
                raise engines.StageEngineError("quota exceeded", engine="codex", stage="verify")
            return {"confirmed": True, "reason": "should not run"}

        with mock.patch.object(engines, "run_json", side_effect=_partial_fail_run):
            with self.assertRaises(engines.StageEngineError):
                verifier.process(self.c, card)

        # Unstarted items 3 and 4 must not invoke run_json
        self.assertNotIn("pf-3", called_tags)
        self.assertNotIn("pf-4", called_tags)
        self.assertCountEqual(called_tags, ["pf-1", "pf-2"])

        by_fp = {r["fp"]: r["status"] for r in db.findings_for_card(self.c, card["id"])}
        self.assertEqual(by_fp["pf-1"], "confirmed")
        self.assertEqual(by_fp["pf-2"], "pending_verify")
        self.assertEqual(by_fp["pf-3"], "pending_verify")
        self.assertEqual(by_fp["pf-4"], "pending_verify")

    def test_single_engine_mode_keeps_uniform_model_for_all_levels(self):
        card = self._card(engine="codex")
        self._add_finding(card, "se-blk", level="blocking", title="SE-BLK")
        self._add_finding(card, "se-nb", level="non_blocking", title="SE-NB")

        seen = {}
        lock = threading.Lock()

        def _run_json(prompt, engine="claude", **kw):
            fp = "se-blk" if "Problem for se-blk" in prompt else "se-nb"
            with lock:
                seen[fp] = (engine, kw.get("model"), kw.get("effort"))
            return {"confirmed": True}

        with mock.patch.object(
            engines, "single_engine_spec",
            return_value=("codex", {"model": "gpt-6.2-sol", "effort": "high"}),
        ), mock.patch.object(engines, "run_json", side_effect=_run_json):
            verifier.process(self.c, card)

        self.assertEqual(seen["se-blk"], ("codex", "gpt-6.2-sol", "high"))
        self.assertEqual(seen["se-nb"], ("codex", "gpt-6.2-sol", "high"))
        meta = json.loads(db.get_card(self.c, card["key"])["payload"])
        self.assertNotIn("verify_non_blocking_model", meta)


if __name__ == "__main__":
    unittest.main()
