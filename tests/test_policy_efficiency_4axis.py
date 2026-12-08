import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import config, db, engines, guidelines, handler, pr_classifier, prdiff, relax_review, verifier


READY = {e: {"installed": True, "logged_in": True, "ready": True} for e in engines.ENGINES}
CODEX_MODELS = [
    {"slug": "gpt-6.2-sol", "efforts": ["medium", "high", "xhigh"]},
    {"slug": "gpt-6.1-terra", "efforts": ["low", "medium", "high"]},
    {"slug": "gpt-6.2-astra", "efforts": ["low", "medium", "high"]},
]
AGY_MODELS = [
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-high",
    "gemini-4-neon-medium",
    "gemini-4-neon-high",
    "gemini-4-carbon-high",
]


def _make_diff(entries: list[tuple[str, list[str]]]) -> str:
    parts = []
    for path, lines in entries:
        body = "".join(f"+{ln}\n" for ln in lines)
        parts.append(
            f"diff --git a/{path} b/{path}\n"
            f"--- a/{path}\n+++ b/{path}\n"
            f"@@ -1,0 +1,{len(lines)} @@\n"
            f"{body}"
        )
    return "".join(parts)


class PolicyEfficiency4AxisTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(config.CFG, {
            "db_path": str(self.tmp / "test.sqlite"),
            "reviews_dir": str(self.tmp / "reviews"),
            "worktree_dir": str(self.tmp / "worktrees"),
            "repo_cache_dir": str(self.tmp / "repos"),
            "review_pipeline": "hybrid",
        }))
        for obj, attr, result in (
            (engines, "availability", READY),
            (engines, "codex_models", CODEX_MODELS),
            (engines, "agy_models", AGY_MODELS),
            (engines, "agy_models_verified", AGY_MODELS),
        ):
            self.enterContext(mock.patch.object(obj, attr, return_value=result))
        db.init()
        self.c = self.enterContext(db.connect())
        self.policy = guidelines.load_policy()

    def _configure_4axis(self):
        self.assertIsNotNone(engines.save_auto_pool(self.c, {
            "claude": {"enabled": True, "weight": 3},
            "codex": {"enabled": True, "weight": 6},
            "agy": {"enabled": True, "weight": 1},
        }))
        self.assertIsNotNone(engines.save_review_defaults(self.c, {
            "engine": "auto",
            "claude": {"model": "claude-sonnet-5-5", "effort": "medium"},
            "codex": {"model": "gpt-6.2-sol", "effort": "medium"},
            "agy": {"model": "gemini-4-neon-medium", "effort": ""},
        }))
        self.assertIsNotNone(engines.save_light_models(self.c, {
            "claude": {"enabled": True, "model": "claude-haiku-5-5", "effort": "medium"},
            "codex": {"enabled": True, "model": "gpt-6.1-terra", "effort": "medium"},
            "agy": {"enabled": True, "model": "gemini-4-hydrogen-medium", "effort": ""},
        }))
        self.assertIsNotNone(engines.save_deep_models(self.c, {
            "claude": {"enabled": True, "model": "claude-opus-5-5", "effort": "medium"},
            "codex": {"enabled": True, "model": "gpt-6.2-sol", "effort": "high"},
            "agy": {"enabled": True, "model": "gemini-4-neon-medium", "effort": ""},
        }))
        self.assertIsNotNone(engines.save_advanced_models(self.c, {
            "claude": {"enabled": True, "model": "claude-fable-5-2", "effort": "high"},
            "codex": {"enabled": True, "model": "gpt-6.2-astra", "effort": "high"},
            "agy": {"enabled": True, "model": "gemini-4-carbon-high", "effort": ""},
        }))

    def test_d2_two_slot_tiers_use_base_primary_and_advanced_audit(self):
        self._configure_4axis()
        base_models = {"claude": "claude-sonnet-5-5", "codex": "gpt-6.2-sol", "agy": "gemini-4-neon-medium"}
        adv_models = {"claude": "claude-fable-5-2", "codex": "gpt-6.2-astra", "agy": "gemini-4-carbon-high"}
        for tier in ("multi_agent", "large_security"):
            with self.subTest(tier=tier):
                self.assertEqual(self.policy["tiers"][tier]["reviewers"][0]["model_axis"], "base")
                self.assertEqual(self.policy["tiers"][tier]["reviewers"][1]["model_axis"], "advanced")
                revs = engines.auto_reviewers_for_tier(self.c, self.policy, tier, commit_state=False)
                self.assertEqual(len(revs), 2)
                p, a = revs
                self.assertEqual(p["model"], base_models[p["engine"]])
                if p["engine"] != "agy":
                    self.assertEqual(p["effort"], "medium")
                self.assertEqual(a["model"], adv_models[a["engine"]])
                if a["engine"] != "agy":
                    self.assertEqual(a["effort"], "high")

    def test_d3_stage_axes_closure_deep_merge_light_relax_review_deep(self):
        self._configure_4axis()
        self.assertEqual(self.policy["stages"]["closure"]["model_axis"], "deep")
        self.assertEqual(self.policy["stages"]["merge"]["model_axis"], "light")

        # closure prefers deep-enabled engine (only claude deep enabled here)
        self.assertIsNotNone(engines.save_deep_models(self.c, {
            "claude": {"enabled": True, "model": "claude-opus-5-5", "effort": "medium"},
            "codex": {"enabled": False, "model": "gpt-6.2-sol", "effort": "high"},
            "agy": {"enabled": False, "model": "gemini-4-neon-medium", "effort": ""},
        }))
        cl = engines.auto_stage_slot(self.c, "closure", policy=self.policy, commit_state=False)
        self.assertEqual((cl["engine"], cl["model"], cl["effort"]), ("claude", "claude-opus-5-5", "medium"))

        # merge uses light model
        mg = engines.auto_stage_slot(self.c, "merge", policy=self.policy, commit_state=False)
        light_models = {"claude": "claude-haiku-5-5", "codex": "gpt-6.1-terra", "agy": "gemini-4-hydrogen-medium"}
        self.assertEqual(mg["model"], light_models[mg["engine"]])

        # relax_review resolves explicitly via model_axis="deep"
        rr = relax_review._resolve_engine_slot(self.c, None, "zigbang/ceo-client", requested_engine="claude")
        self.assertEqual(rr, ("claude", "claude-opus-5-5", "medium"))

    def test_d4_deep_single_uses_prod_lines_and_scaled_structure_refactor(self):
        # Plain UI component with `export interface` + 400 lines of unit tests -> no structure_refactor, standard
        small_ui_with_tests = _make_diff([
            ("src/components/Menu.tsx", ["export interface MenuProps { open: boolean; }"] + [f"const x{i} = {i};" for i in range(39)]),
            ("src/components/__tests__/Menu.test.tsx", [f"it('case {i}', () => expect({i}).toBe({i}));" for i in range(400)]),
        ])
        meta_small = pr_classifier.classify_pr(
            self.policy, repo="zigbang/ceo-client", pr_number=1341, title="ui: menu tweak",
            author="dev", base_ref="main", head_ref="feat/menu", head_sha="a" * 40, raw_diff=small_ui_with_tests,
        )
        self.assertNotIn("structure_refactor", meta_small["types"])
        self.assertEqual(meta_small["prod_changed_lines"], 40)
        self.assertEqual(meta_small["prod_changed_files_count"], 1)
        self.assertEqual(meta_small["tier"], "standard")

        # Small types file matches structure_refactor, but under 150 prod lines & <5 prod files -> standard
        small_types = _make_diff([("src/types/menu.ts", ["export interface MenuItem { id: string; }"] + [f"const t{i} = {i};" for i in range(39)])])
        meta_types = pr_classifier.classify_pr(
            self.policy, repo="zigbang/ceo-client", pr_number=1346, title="feat: menu type",
            author="dev", base_ref="main", head_ref="feat/menu-type", head_sha="f" * 40, raw_diff=small_types,
        )
        self.assertIn("structure_refactor", meta_types["types"])
        self.assertEqual(meta_types["tier"], "standard")

        # Larger refactor (150+ prod lines with structure_refactor) -> deep_single
        big_refactor = _make_diff([
            ("src/types/contract.ts", ["export interface Contract { id: string; }"] + [f"const a{i} = {i};" for i in range(155)]),
        ])
        meta_refactor = pr_classifier.classify_pr(
            self.policy, repo="zigbang/ceo-client", pr_number=1342, title="refactor: contract",
            author="dev", base_ref="main", head_ref="refactor/contract", head_sha="b" * 40, raw_diff=big_refactor,
        )
        self.assertEqual(meta_refactor["tier"], "deep_single")

        # 5+ prod files with structure_refactor -> deep_single even under 150 lines
        five_files = _make_diff([
            (f"src/shared/f{i}.ts", ["export type Id = string;", f"export const v{i} = {i};"])
            for i in range(5)
        ])
        meta_five = pr_classifier.classify_pr(
            self.policy, repo="zigbang/ceo-client", pr_number=1343, title="refactor: shared",
            author="dev", base_ref="main", head_ref="refactor/shared", head_sha="c" * 40, raw_diff=five_files,
        )
        self.assertEqual(meta_five["tier"], "deep_single")

        # 300+ prod lines without structure_refactor -> deep_single
        prod_300 = _make_diff([("src/utils/calc.ts", [f"const v{i} = {i};" for i in range(300)])])
        meta_300 = pr_classifier.classify_pr(
            self.policy, repo="zigbang/ceo-client", pr_number=1344, title="feat: calc",
            author="dev", base_ref="main", head_ref="feat/calc", head_sha="d" * 40, raw_diff=prod_300,
        )
        self.assertEqual(meta_300["tier"], "deep_single")

        # domain_spec (even small) stays deep_single
        small_spec = _make_diff([("src/pricing/rule.ts", ["const fee = 100;"])])
        meta_spec = pr_classifier.classify_pr(
            self.policy, repo="zigbang/ceo-client", pr_number=1345, title="spec: fee",
            author="dev", base_ref="main", head_ref="feat/fee", head_sha="e" * 40, raw_diff=small_spec,
        )
        self.assertEqual(meta_spec["tier"], "deep_single")

    def test_d5_followup_incremental_turn_downgrades_non_risk_delta_and_preserves_guards(self):
        # Full PR has 21 files + 1 auth risk file -> 1st turn is large_security (2 slots)
        base_entries = [(f"src/components/C{i}.tsx", [f"const c{i} = {i};"]) for i in range(21)]
        auth_entry = ("src/auth/session.ts", ["const tok = refreshToken();"])
        diff_turn1 = _make_diff([*base_entries, auth_entry])
        hashes_turn1 = prdiff.file_diff_hashes(diff_turn1)

        # Turn 2: author only edits 1 non-risk UI component; all other files already reviewed
        diff_turn2_ui = _make_diff([
            ("src/components/C0.tsx", ["const c0 = 999;"]),
            *base_entries[1:],
            auth_entry,
        ])
        plan_ui, prompts_ui = handler.plan_review(
            self.policy, repo="zigbang/ceo-client", pr_number=10530, title="feat: large ui+auth",
            author="dev", base_ref="main", head_ref="feat/big", head_sha="2" * 40,
            raw_diff=diff_turn2_ui, previous_file_hashes=hashes_turn1, reviewed_file_hashes=hashes_turn1,
            availability_fn=lambda: READY, codex_models_fn=lambda: CODEX_MODELS,
        )
        self.assertEqual(plan_ui["tier"], "standard")
        self.assertEqual(len(prompts_ui), 1)

        # Turn 2 touching the auth file -> stays 2-slot multi_agent
        diff_turn2_auth = _make_diff([
            *base_entries,
            ("src/auth/session.ts", ["const tok = refreshToken();", "const next = accessToken;"]),
        ])
        plan_auth, prompts_auth = handler.plan_review(
            self.policy, repo="zigbang/ceo-client", pr_number=10530, title="feat: large ui+auth",
            author="dev", base_ref="main", head_ref="feat/big", head_sha="3" * 40,
            raw_diff=diff_turn2_auth, previous_file_hashes=hashes_turn1, reviewed_file_hashes=hashes_turn1,
            availability_fn=lambda: READY, codex_models_fn=lambda: CODEX_MODELS,
        )
        self.assertEqual(plan_auth["tier"], "multi_agent")
        self.assertEqual(len(prompts_auth), 2)

        # converge_deep (roundtrip=3, open_blocking=1) preserves 2-slot large_security
        plan_conv, prompts_conv = handler.plan_review(
            self.policy, repo="zigbang/ceo-client", pr_number=10530, title="feat: large ui+auth",
            author="dev", base_ref="main", head_ref="feat/big", head_sha="4" * 40,
            raw_diff=diff_turn2_ui, previous_file_hashes=hashes_turn1, reviewed_file_hashes=hashes_turn1,
            roundtrip_count=3, open_blocking_count=1,
            open_blocking_findings=[{"fp": "fp-1", "file": "src/components/C0.tsx", "line": "1", "title": "bug"}],
            availability_fn=lambda: READY, codex_models_fn=lambda: CODEX_MODELS,
        )
        self.assertEqual(plan_conv["tier"], "large_security")
        self.assertTrue(plan_conv["converge_deep"])
        self.assertEqual(len(prompts_conv), 2)

        # force_full_scan preserves full-PR large_security
        plan_full, prompts_full = handler.plan_review(
            self.policy, repo="zigbang/ceo-client", pr_number=10530, title="feat: large ui+auth",
            author="dev", base_ref="main", head_ref="feat/big", head_sha="5" * 40,
            raw_diff=diff_turn2_ui, previous_file_hashes=hashes_turn1, reviewed_file_hashes=hashes_turn1,
            force_full_scan=True,
            availability_fn=lambda: READY, codex_models_fn=lambda: CODEX_MODELS,
        )
        self.assertEqual(plan_full["tier"], "large_security")
        self.assertEqual(len(prompts_full), 2)

    def test_d6_advanced_fallback_passes_through_deep_and_honors_configured_effort(self):
        self._configure_4axis()
        # Disable advanced on claude while keeping deep enabled -> primary verify falls back to deep (NOT base)
        self.assertIsNotNone(engines.save_advanced_models(self.c, {
            "claude": {"enabled": False, "model": "claude-fable-5-2", "effort": "high"},
            "codex": {"enabled": False, "model": "gpt-6.2-astra", "effort": "high"},
            "agy": {"enabled": False, "model": "gemini-4-carbon-high", "effort": ""},
        }))
        slot_deep = engines.resolve_auto_slot(
            self.c, "claude", stage="verify", role="primary", model_axis="advanced", has_blocking=True,
        )
        self.assertEqual((slot_deep["model"], slot_deep["effort"]), ("claude-opus-5-5", "medium"))
        self.assertTrue(slot_deep.get("require_verified_model"))

        # Disable deep as well -> falls back to base (claude-sonnet-5-5, high for blocking verify)
        self.assertIsNotNone(engines.save_deep_models(self.c, {
            "claude": {"enabled": False, "model": "claude-opus-5-5", "effort": "medium"},
            "codex": {"enabled": False, "model": "gpt-6.2-sol", "effort": "high"},
            "agy": {"enabled": False, "model": "gemini-4-neon-medium", "effort": ""},
        }))
        slot_base = engines.resolve_auto_slot(
            self.c, "claude", stage="verify", role="primary", model_axis="advanced", has_blocking=True,
        )
        self.assertEqual((slot_base["model"], slot_base["effort"]), ("claude-sonnet-5-5", "high"))
        self.assertNotIn("require_verified_model", slot_base)

        # Re-enable advanced (high) -> no legacy mid_stage downgrade when model_axis="advanced" is requested
        self.assertIsNotNone(engines.save_advanced_models(self.c, {
            "claude": {"enabled": True, "model": "claude-fable-5-2", "effort": "high"},
            "codex": {"enabled": True, "model": "gpt-6.2-astra", "effort": "high"},
            "agy": {"enabled": True, "model": "gemini-4-carbon-high", "effort": ""},
        }))
        slot_adv = engines.resolve_auto_slot(
            self.c, "claude", stage="closure", role="primary", model_axis="advanced",
        )
        self.assertEqual((slot_adv["model"], slot_adv["effort"]), ("claude-fable-5-2", "high"))

    def test_d7_light_tier_caps_verify_and_closure_to_base_axis(self):
        self._configure_4axis()
        # With model_axis="base", blocking verify and closure both stay on base (standard) instead of advanced/deep
        v_light = engines.auto_stage_slot(
            self.c, "verify", has_blocking=True, model_axis="base", policy=self.policy, commit_state=False,
        )
        cl_light = engines.auto_stage_slot(
            self.c, "closure", model_axis="base", policy=self.policy, commit_state=False,
        )
        base_models = {"claude": "claude-sonnet-5-5", "codex": "gpt-6.2-sol", "agy": "gemini-4-hydrogen-high"}
        self.assertEqual(v_light["model"], base_models[v_light["engine"]])
        self.assertEqual(cl_light["model"], base_models[cl_light["engine"]])
        if v_light["engine"] != "agy":
            self.assertEqual(v_light["effort"], "medium")
        if cl_light["engine"] != "agy":
            self.assertEqual(cl_light["effort"], "medium")

        # verifier.process passes model_axis="base" for blocking findings when card hybrid_tier == "light"
        card_id = db.upsert_card(
            self.c,
            "fixture:zigbang/ceo-client#9998:a",
            "review",
            "zigbang/ceo-client",
            9998,
            "verifying",
            head_sha="a" * 40,
            payload={
                "review_pipeline": "hybrid",
                "hybrid_tier": "light",
                "hybrid_reviewer_engines": ["codex"],
            },
        )
        db.set_engine(self.c, card_id, "auto")
        db.upsert_finding(
            self.c, card_id, "zigbang/ceo-client", 9998, "a" * 40, "fp-light", "bug",
            '{"file":"tests/a.test.ts","line":"1","title":"bug","blocking_level":"blocking"}',
            "tests/a.test.ts", "1", "high", "high", "pending_verify", blocking_level="blocking",
        )
        card_row = db.get_card(self.c, "fixture:zigbang/ceo-client#9998:a")
        called = {}

        def _fake_run_json(prompt, engine="claude", **kw):
            called["engine"] = engine
            called["model"] = kw.get("model")
            called["effort"] = kw.get("effort")
            return {"confirmed": True, "reason": "ok"}

        with mock.patch.object(verifier.prdiff, "fetch", return_value="diff --git a/tests/a.test.ts b/tests/a.test.ts\n--- a/tests/a.test.ts\n+++ b/tests/a.test.ts\n@@ -1 +1 @@\n+x\n"), \
             mock.patch.object(verifier.ghclient, "pr_author_identity", return_value={"login": "dev"}), \
             mock.patch.object(verifier.ghclient, "collect_author_replies", return_value=[]), \
             mock.patch.object(verifier.ledger, "build", return_value=([], "")), \
             mock.patch.object(verifier.worktree, "make_worktree", return_value=str(self.tmp)), \
             mock.patch.object(verifier.worktree, "remove_worktree", return_value=None), \
             mock.patch.object(verifier.engines, "run_json", side_effect=_fake_run_json), \
             mock.patch.object(verifier.engines, "auto_stage_slot", wraps=engines.auto_stage_slot) as spy_slot:
            verifier.process(self.c, card_row)
        blk_calls = [k for _, k in spy_slot.call_args_list if k.get("has_blocking") is True]
        self.assertTrue(blk_calls)
        self.assertEqual(blk_calls[0].get("model_axis"), "base")
        self.assertEqual(called["model"], base_models[called["engine"]])


if __name__ == "__main__":
    unittest.main()
