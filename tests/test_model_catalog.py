import itertools
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import config, dashboard, db, engines, guidelines, model_catalog, tick


class CatalogWorkspace(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp)
        self.builtin = self.root / "models.json"
        self.builtin.write_bytes(Path(model_catalog.__file__).with_name("models.json").read_bytes())
        self.enterContext(patch.object(config, "HERMES_HOME", temp))
        self.enterContext(patch.dict(config.CFG, {"custom_dir": "local-settings"}))
        self.enterContext(patch.object(model_catalog, "_BUILTIN_PATH", self.builtin))
        self.custom = self.root / "local-settings" / "models.json"
        self.lkg = self.root / ".lookout-state" / "lkg" / "models.lkg.json"


class ModelCatalogTests(CatalogWorkspace):
    def test_builtin_and_added_models_preserve_order(self):
        initial = model_catalog.load_catalog()
        self.assertEqual(initial["version"], 1)
        self.assertEqual(model_catalog.catalog_source(), "builtin")
        self.assertIsNone(model_catalog.catalog_warning())
        self.assertFalse(self.lkg.exists())
        extra = {"extra_models": {
            "claude": ["claude-local", "claude-opus-5-5", "claude-local"],
            "agy": ["gemini-local-medium"],
        }}
        merged = model_catalog.validate_custom_catalog(extra)
        self.assertFalse(self.custom.exists())
        self.assertEqual(model_catalog.save_custom_catalog(extra), merged)
        self.assertEqual(model_catalog.catalog_source(), "custom")
        self.assertEqual(engines.CLAUDE_MODELS, (*engines.BUILTIN_CLAUDE_MODELS, "claude-local"))
        self.assertEqual(engines.AGY_FALLBACK_MODELS, (*engines.BUILTIN_AGY_FALLBACK_MODELS, "gemini-local-medium"))
        with patch.object(engines, "agy_models_verified", return_value=[]):
            self.assertEqual(engines.agy_models()[-1], "gemini-local-medium")
        self.assertEqual(model_catalog.reset_custom_catalog(), initial)
        self.assertFalse(self.custom.exists())
        self.assertFalse(self.lkg.exists())

    def test_narrowing_preserves_builtins_and_adds_disjoint_contracts(self):
        model_catalog.save_custom_catalog({
            "effort_contracts": {"gpt-6.2-sol": ["xhigh"], "claude-local": ["high", "low", "high"]},
            "agy_family_contracts": {"gemini-4-neon-": ["xhigh"], "gemini-local-": ["low", "high"]},
        })
        self.assertEqual(engines.BUILTIN_MODEL_EFFORT_CONTRACT["gpt-6.2-sol"], ("low", "medium", "high", "xhigh"))
        self.assertEqual(engines.MODEL_EFFORT_CONTRACT["gpt-6.2-sol"], ("xhigh",))
        self.assertEqual(engines.model_efforts("claude", "claude-local"), ("low", "high"))
        self.assertEqual(engines.model_efforts("agy", "gemini-local-high"), ("low", "high"))
        self.assertEqual(engines.BUILTIN_AGY_FAMILY_CONTRACT["gemini-4-neon-"], ("medium", "high", "xhigh"))
        self.assertEqual(engines.enforce_agy_model("gemini-4-neon-high"), "gemini-4-neon-xhigh")
        self.assertFalse(engines.effort_contract_ok("agy", "gemini-4-neon-high", ""))
        self.assertTrue(engines.effort_contract_ok("agy", "gemini-4-neon-xhigh", ""))
        light = {"agy": {"enabled": True, "model": "gemini-local-low", "effort": ""}}
        self.assertIsNotNone(engines.normalize_light_models(light, strict=True))

    def test_override_rejects_invalid_updates_atomically(self):
        model_catalog.save_custom_catalog({"effort_contracts": {"gpt-6.2-sol": ["xhigh"]}})
        before = (self.custom.read_bytes(), self.lkg.read_bytes())
        invalid = [
            {"version": False}, {"version": 2}, {"unrecognized": {}},
            {"advanced_prefix": "new-prefix-"}, {"efforts": ["low"]},
            {"light_fallback": {"model": "other", "effort": "low"}},
            {"engines": {"agy": {"advanced_prefix": "new-prefix-"}}},
            {"extra_models": {"claude": ["--flag"]}},
            {"extra_models": {"agy": ["gemini-local\n"]}},
            {"extra_models": {"claude": "claude-local"}},
            {"effort_contracts": None}, {"agy_family_contracts": None},
            *({"effort_contracts": {"gpt-6.2-sol": value}} for value in
              (None, [], ["max"], ["high", "max"], ["ultra"], "high")),
            *({"agy_family_contracts": {"gemini-4-neon-": value}} for value in
              (None, [], ["low"], ["xhigh", "low"])),
            *({"agy_family_contracts": {prefix: ["high"]}} for prefix in
              ("gemini-4-", "gemini-4-neon", "gemini-4-neon-local-")),
        ]
        for data in invalid:
            with self.subTest(data=data), self.assertRaises(model_catalog.CatalogError):
                model_catalog.save_custom_catalog(data)
        self.assertEqual((self.custom.read_bytes(), self.lkg.read_bytes()), before)

    def test_agy_family_prefixes_must_be_disjoint_and_end_with_dash(self):
        families = {"gemini-5-": ["low"], "gemini-5-pro-": ["high"]}
        for pairs in (families.items(), reversed(tuple(families.items()))):
            with self.assertRaisesRegex(model_catalog.CatalogError, "overlap"):
                model_catalog.validate_custom_catalog({"agy_family_contracts": dict(pairs)})
        with self.assertRaisesRegex(model_catalog.CatalogError, "must end with '-'"):
            model_catalog.validate_custom_catalog({"agy_family_contracts": {"gemini-local": ["high"]}})

    def test_claude_contracts_respect_engine_efforts_and_light_fallback(self):
        for data, message in (
            ({"effort_contracts": {"claude-haiku-5-5": ["ultra"]}}, "claude-haiku-5-5.*subset"),
            ({"extra_models": {"claude": ["claude-local"]},
              "effort_contracts": {"claude-local": ["ultra"]}}, "claude-local.*subset"),
            ({"effort_contracts": {"claude-sonnet-5-5": ["max"]}}, "must include the light fallback effort"),
        ):
            with self.subTest(data=data), self.assertRaisesRegex(model_catalog.CatalogError, message):
                model_catalog.validate_custom_catalog(data)

        model_catalog.save_custom_catalog({"effort_contracts": {"claude-sonnet-5-5": ["low", "max"]}})
        with patch.object(engines, "light_models", return_value={}), \
                patch.object(engines, "review_defaults", return_value={"claude": {"model": "claude-opus-5-5"}}):
            slot = engines.resolve_auto_slot(None, "claude", model_axis="light")
        self.assertEqual((slot["model"], slot["effort"]), ("claude-sonnet-5-5", "low"))

    def test_sol_narrowing_applies_to_both_auto_paths_and_saved_settings(self):
        model_catalog.save_custom_catalog({"effort_contracts": {"gpt-6.2-sol": ["xhigh"]}})
        self.assertEqual(engines.enforce_effort("codex", "gpt-6.2-sol", "high"), "xhigh")
        self.assertFalse(engines.effort_contract_ok("codex", "gpt-6.2-sol", "high"))
        with patch.object(engines, "review_defaults", return_value={
            "codex": {"model": "gpt-6.2-sol", "effort": "high"},
        }), patch.object(engines, "codex_config_default", return_value={"model": "", "effort": ""}):
            self.assertEqual(engines.resolve_auto_slot(None, "codex", model_axis="base")["effort"], "xhigh")
            self.assertEqual(engines.resolve_auto_slot(None, "codex", tier="standard")["effort"], "xhigh")
        light = {"codex": {"enabled": True, "model": "gpt-6.2-sol", "effort": "high"}}
        self.assertIsNone(engines.normalize_light_models(light, strict=True))
        self.assertEqual(engines.normalize_light_models(light)["codex"]["effort"], "xhigh")

    def test_lkg_survives_new_process_and_is_bound_to_builtin_hash(self):
        model_catalog.save_custom_catalog({"effort_contracts": {"gpt-6.2-sol": ["xhigh"]}})
        self.assertTrue(self.lkg.is_file())
        script = """
import json, sys
from pathlib import Path
from src import config, model_catalog
config.HERMES_HOME, config.CFG['custom_dir'] = sys.argv[1:]
model_catalog._BUILTIN_PATH = Path(config.HERMES_HOME) / 'models.json'
effort = model_catalog.load_catalog()['effort_contracts']['gpt-6.2-sol']
print(json.dumps([model_catalog.catalog_source(), model_catalog.catalog_warning(), effort]))
"""
        def fresh_snapshot():
            out = subprocess.check_output([sys.executable, "-c", script, str(self.root), "local-settings"],
                                          cwd=Path(model_catalog.__file__).resolve().parents[1], text=True)
            return json.loads(out)

        self.custom.write_text('{"effort_contracts": {"gpt-6.2-sol": ["ultra"]}}', encoding="utf-8")
        source, warning, contract = fresh_snapshot()
        self.assertEqual((source, contract), ("lkg", ["xhigh"]))
        self.assertTrue(warning)
        self.builtin.write_bytes(self.builtin.read_bytes() + b"\n")
        source, warning, contract = fresh_snapshot()
        self.assertEqual((source, contract), ("builtin_fallback", ["low", "medium", "high", "xhigh"]))
        self.assertTrue(warning)

    def test_malformed_override_and_corrupt_lkg_fall_back(self):
        model_catalog.save_custom_catalog({"effort_contracts": {"gpt-6.2-sol": ["xhigh"]}})
        data = json.loads(self.lkg.read_bytes())
        data["catalog"]["effort_contracts"]["gpt-6.2-sol"] = ["ultra"]
        self.lkg.write_text(json.dumps(data), encoding="utf-8")
        self.custom.write_text('{"version": 1, "version": 1}', encoding="utf-8")
        self.assertEqual(engines.MODEL_EFFORT_CONTRACT["gpt-6.2-sol"], ("low", "medium", "high", "xhigh"))
        self.assertEqual(model_catalog.catalog_source(), "builtin_fallback")
        self.assertIn("duplicate", model_catalog.catalog_warning())

    def test_observing_manual_deletion_discards_previous_lkg(self):
        model_catalog.save_custom_catalog({"effort_contracts": {"gpt-6.2-sol": ["xhigh"]}})
        self.assertTrue(self.lkg.is_file())
        self.custom.unlink()
        self.assertEqual(model_catalog.catalog_source(), "builtin")
        self.assertIsNone(model_catalog.catalog_warning())
        self.assertFalse(self.lkg.exists())

        self.custom.write_text("{", encoding="utf-8")
        self.assertEqual(model_catalog.catalog_source(), "builtin_fallback")
        self.assertIsNotNone(model_catalog.catalog_warning())
        self.assertEqual(engines.MODEL_EFFORT_CONTRACT["gpt-6.2-sol"], ("low", "medium", "high", "xhigh"))

    def test_reload_does_not_rewrite_an_identical_lkg(self):
        data = {"effort_contracts": {"gpt-6.2-sol": ["xhigh"]}}
        model_catalog.save_custom_catalog(data)
        self.custom.write_text(json.dumps(data), encoding="utf-8")
        with patch.object(model_catalog, "_atomic_json", wraps=model_catalog._atomic_json) as write:
            self.assertEqual(model_catalog.catalog_source(), "custom")
        write.assert_not_called()

    def test_catalog_warning_is_exposed_in_defaults_and_logged_at_tick_startup(self):
        with patch.dict(config.CFG, {"db_path": str(self.root / "test.sqlite")}), \
                patch.object(tick, "run_fast_once", return_value=True), \
                patch.object(engines, "agy_models_verified", return_value=[]), \
                patch.object(engines, "codex_config_default", return_value={"model": "", "effort": ""}), \
                patch.object(engines, "codex_models", return_value=[]):
            db.init()
            defaults = dashboard.build_review_defaults()
            self.assertEqual(defaults["catalog_source"], "builtin")
            self.assertIsNone(defaults["catalog_warning"])
            tick.main(["--fast"])

            self.custom.parent.mkdir()
            self.custom.write_text("{", encoding="utf-8")
            defaults = dashboard.build_review_defaults()
            self.assertEqual(defaults["catalog_source"], "builtin_fallback")
            self.assertTrue(defaults["catalog_warning"])
            tick.main(["--fast"])
            with db.connect() as c:
                events = c.execute("SELECT key, detail FROM events WHERE type = 'catalog_warning'").fetchall()

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["key"], "")
        self.assertEqual(json.loads(events[0]["detail"]), {
            "source": defaults["catalog_source"], "warning": defaults["catalog_warning"],
        })

    def test_dynamic_module_attributes_reload_and_honor_monkeypatches(self):
        names = ("CLAUDE_MODELS", "AGY_FALLBACK_MODELS", "MODEL_EFFORT_CONTRACT", "AGY_FAMILY_CONTRACT")
        self.assertTrue(all(name not in vars(engines) for name in names))
        from src.engines import CLAUDE_MODELS, MODEL_EFFORT_CONTRACT

        self.assertEqual(CLAUDE_MODELS, engines.BUILTIN_CLAUDE_MODELS)
        self.assertEqual(MODEL_EFFORT_CONTRACT, engines.BUILTIN_MODEL_EFFORT_CONTRACT)
        self.custom.parent.mkdir()
        self.custom.write_text('{"extra_models": {"claude": ["local-a"]}}', encoding="utf-8")
        self.assertEqual(engines.CLAUDE_MODELS[-1], "local-a")
        self.custom.write_text('{"extra_models": {"claude": ["local-b"]}}', encoding="utf-8")
        self.assertEqual(engines.CLAUDE_MODELS[-1], "local-b")
        with patch.object(engines, "MODEL_EFFORT_CONTRACT", {"claude-local": ("high",)}):
            self.assertEqual(engines.enforce_effort("claude", "claude-local", "low"), "high")
        with patch.dict(engines.MODEL_EFFORT_CONTRACT, {"claude-local": ("medium",)}):
            self.assertEqual(engines.enforce_effort("claude", "claude-local", "low"), "medium")
        self.assertIsNone(engines.model_efforts("claude", "claude-local"))


class ModelAxisTests(CatalogWorkspace):
    def setUp(self):
        super().setUp()
        self.policy_dir = Path(guidelines.__file__).resolve().parents[1] / "guidelines"
        self.policy = guidelines.load_policy(str(self.policy_dir))
        self.enterContext(patch.dict(config.CFG, {"db_path": str(self.root / "routing.sqlite")}))
        self.enterContext(patch.object(engines, "codex_config_default", return_value={"model": "", "effort": ""}))
        self.enterContext(patch.object(engines, "codex_models", return_value=[
            {"slug": "gpt-6.2-sol", "efforts": ["high", "xhigh"]},
            {"slug": "gpt-6.2-astra", "efforts": ["low", "medium", "high"]},
        ]))
        self.enterContext(patch.object(engines, "agy_models_verified", return_value=engines.BUILTIN_AGY_FALLBACK_MODELS))
        db.init()

    def _set_axes(self, c, light, deep, advanced):
        for save, defaults, enabled in (
            (engines.save_light_models, engines.DEFAULT_LIGHT_MODELS, light),
            (engines.save_deep_models, engines.DEFAULT_DEEP_MODELS, deep),
            (engines.save_advanced_models, engines.DEFAULT_ADVANCED_MODELS, advanced),
        ):
            self.assertIsNotNone(save(c, {engine: {**cfg, "enabled": enabled} for engine, cfg in defaults.items()}))

    def test_policy_and_legacy_routing_equivalence_matrix(self):
        legacy_policy = json.loads(json.dumps(self.policy))
        for tier in legacy_policy["tiers"].values():
            for reviewer in tier["reviewers"]:
                del reviewer["model_axis"], reviewer["role"]
        stages = (("", False), ("review_lens", False), ("merge", False), ("closure", False),
                  ("verify", False), ("verify", True), ("relax_infer", False), ("comment_digest", False))
        ready = {engine: {"ready": True} for engine in engines.ENGINES}
        with db.connect() as c:
            engines.save_review_defaults(c, {
                "engine": "auto",
                "claude": {"model": "claude-opus-5-5", "effort": "xhigh"},
                "codex": {"model": "gpt-6.2-sol", "effort": "xhigh"},
                "agy": {"model": "gemini-4-neon-high", "effort": ""},
            })
            engines.save_auto_pool(c, {e: {"weight": 1, "enabled": True} for e in engines.ENGINES})
            for flags in itertools.product((False, True), repeat=3):
                self._set_axes(c, *flags)
                for tier, role, stage_case in itertools.product(self.policy["tiers"], ("primary", "audit"), stages):
                    stage, blocking = stage_case
                    with self.subTest(tier=tier, role=role, stage=stage, blocking=blocking, axes=flags):
                        if not stage and role == "primary":
                            opts = {"commit_state": False, "availability_fn": lambda: ready}
                            self.assertEqual(engines.auto_reviewers_for_tier(c, self.policy, tier, **opts),
                                             engines.auto_reviewers_for_tier(c, legacy_policy, tier, **opts))
                        if stage in self.policy["stages"] and tier == "sync" and role == "primary":
                            opts = {"commit_state": False, "availability_fn": lambda: ready, "has_blocking": blocking}
                            if stage == "verify" and not blocking:
                                # Non-blocking verify explicitly passes model_axis="base" (verifier.py D2)
                                self.assertEqual(
                                    engines.auto_stage_slot(c, stage, policy=self.policy, model_axis="base", **opts),
                                    engines.auto_stage_slot(c, stage, **opts),
                                )
                            else:
                                self.assertEqual(
                                    engines.auto_stage_slot(c, stage, policy=self.policy, **opts),
                                    engines.auto_stage_slot(c, stage, **opts),
                                )
                        if role == "audit":
                            # Audit uses the same axis and effort even when a caller also supplies a stage.
                            axis = "advanced"
                            legacy = {"role": "audit", "use_advanced": True}
                        elif stage in self.policy["stages"]:
                            if stage == "verify" and not blocking:
                                axis = "base"
                            else:
                                axis = self.policy["stages"][stage]["model_axis"]
                            legacy = {
                                "stage": stage,
                                "use_advanced": (stage == "verify" and blocking),
                                "use_deep": (stage == "closure"),
                                "has_blocking": blocking,
                            }
                        elif stage:
                            axis, legacy = "light", {"stage": stage}
                        elif self.policy["tiers"][tier]["reviewers"]:
                            axis = self.policy["tiers"][tier]["reviewers"][0]["model_axis"]
                            legacy = {"tier": tier}
                        else:
                            continue  # The sync tier has no model slot.
                        for engine in engines.ENGINES:
                            actual = engines.resolve_auto_slot(c, engine, tier=tier, stage=stage, role=role,
                                                               model_axis=axis, has_blocking=blocking)
                            self.assertEqual(actual, engines.resolve_auto_slot(c, engine, **legacy), engine)

    def test_stage_and_reviewer_dispatch_use_policy_axis_and_role(self):
        ready = {"claude": {"ready": True}}
        opts = {"commit_state": False, "availability_fn": lambda: ready}
        with db.connect() as c:
            self._set_axes(c, True, True, True)
            engines.save_review_defaults(c, {"engine": "auto", "claude": {"model": "claude-opus-5-5"}})
            stage = {"stages": {"merge": {"model_axis": "advanced", "role": "audit"}}}
            actual = engines.auto_stage_slot(c, "merge", policy=stage, **opts)
            self.assertEqual((actual["model"], actual["effort"]), ("claude-fable-5-2", "high"))
            stage["stages"]["merge"]["model_axis"] = "light"
            self.assertEqual(engines.auto_stage_slot(c, "merge", policy=stage, **opts)["model"], "claude-sonnet-5-5")
            tier = {"tiers": {"light": {"reviewers": [{"slot": "primary", "model_axis": "base"}]}}}
            result = engines.auto_reviewers_for_tier(c, tier, "light", **opts)
            self.assertEqual((result[0]["model"], result[0]["effort"]), ("claude-opus-5-5", "medium"))
            self.assertEqual(engines.resolve_auto_slot(c, "claude", model_axis="standard")["effort"], "medium")

    def test_audit_falls_back_to_deep_then_to_base_at_deep_effort(self):
        with db.connect() as c:
            self._set_axes(c, True, True, False)
            engines.save_review_defaults(c, {
                "engine": "auto", "claude": {"model": "claude-opus-5-5", "effort": "medium"},
            })
            engines.save_deep_models(c, {"claude": {
                "model": "claude-fable-5-2", "effort": "xhigh", "enabled": True,
            }})
            slot = engines.resolve_auto_slot(c, "claude", model_axis="advanced", role="audit")
            self.assertEqual((slot["model"], slot["effort"]), ("claude-fable-5-2", "xhigh"))
            self.assertTrue(slot["require_verified_model"])
            self._set_axes(c, True, False, False)
            slot = engines.resolve_auto_slot(c, "claude", model_axis="advanced", role="audit")
            self.assertEqual((slot["model"], slot["effort"]), ("claude-opus-5-5", "high"))
            self.assertNotIn("require_verified_model", slot)

    def test_validate_axis_only_and_concrete_specs(self):
        for spec in self.policy["stages"].values():
            self.assertIn(spec["model_axis"], ("light", "base", "deep", "advanced"))
        self.policy["tiers"]["standard"]["reviewers"] = [{"slot": "primary", "model_axis": "base"}]
        self.policy["stages"]["merge"] = {"model_axis": "base"}
        self.assertEqual(guidelines._validate_policy(self.policy, str(self.policy_dir)), self.policy)
        with self.assertRaisesRegex(guidelines.GuidelineError, "requires Auto routing"):
            guidelines.resolve_slot_model(self.policy["stages"]["merge"])
        for spec in ({"model_axis": "other"}, {"model_axis": "standard"}, {"model_axis": None},
                     {"model_axis": "base", "role": "operator"}, {"model_axis": "base", "engine": "other"},
                     {"model_axis": "base", "engine": None}, {"model_axis": "base", "effort": "low"}):
            self.policy["stages"]["merge"] = spec
            with self.subTest(spec=spec), self.assertRaises(guidelines.GuidelineError):
                guidelines._validate_policy(self.policy, str(self.policy_dir))
        self.policy["stages"]["merge"] = {"model_axis": "base", "engine": "agy"}
        del self.policy["engine_guidelines"]["agy"]
        with self.assertRaisesRegex(guidelines.GuidelineError, "engine_guidelines"):
            guidelines._validate_policy(self.policy, str(self.policy_dir))

    def test_fallback_requires_a_concrete_engine_even_with_a_model_axis(self):
        stage = self.policy["stages"]["merge"]
        stage["fallback"] = {"model_axis": "base"}
        with self.assertRaisesRegex(guidelines.GuidelineError, r"stages\.merge\.fallback\.engine"):
            guidelines._validate_policy(self.policy, str(self.policy_dir))
        stage["fallback"]["engine"] = "claude"
        self.assertEqual(guidelines._validate_policy(self.policy, str(self.policy_dir)), self.policy)
