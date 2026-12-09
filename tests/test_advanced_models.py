"""Base + Advanced(2-Tier) 모델 라우팅 · 역할별 effort · 분리된 SWRR · Fail-Closed · 대시보드 ⚙.

외부 호출 없음: codex 모델 목록 · config.toml · agy 모델 목록 · 엔진 가용성을 모두 고정값으로 둔다.
"""
import itertools
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from src import (agy_runner, claude_runner, codex_runner, comment_digest, config, dashboard, db, engines, ghclient,
                 guidelines, handler, ledger, prdiff, profiles, prompt_tpl, reviewer, router, tick, verifier, worktree)

CODEX_LIST = [
    {"slug": "gpt-6.2-sol", "efforts": ["low", "medium", "high", "xhigh"]},
    {"slug": "gpt-6.2-astra", "efforts": ["low", "medium", "high"]},
]
AGY_LIST = [
    "gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-neon-xhigh", "gemini-4-neon-low",
    "gemini-4-carbon-high", "gemini-4-carbon-medium",
]
ALL_READY = {e: {"installed": True, "logged_in": True, "ready": True} for e in engines.ENGINES}

COMBOS = {
    "claude_only": {"claude": 3},
    "claude_codex": {"claude": 3, "codex": 6},
    "claude_agy": {"claude": 3, "agy": 1},
    "all_three": {"claude": 3, "codex": 6, "agy": 1},
}
TIERS = ("standard", "deep_single", "multi_agent", "large_security", "light")
ADV_ON = {
    "claude": {"enabled": True, "model": "claude-fable-5-2", "effort": "high"},
    "codex": {"enabled": True, "model": "gpt-6.2-astra", "effort": "high"},
    "agy": {"enabled": True, "model": "gemini-4-carbon-high", "effort": ""},
}
BASE_DEFAULTS = {
    "engine": "auto",
    "claude": {"model": "claude-opus-5-5", "effort": "high"},
    "codex": {"model": "gpt-6.2-sol", "effort": "high"},
    "agy": {"model": "gemini-4-neon-high", "effort": ""},
}


def _pool(weights: dict) -> dict:
    return {e: {"enabled": e in weights, "weight": int(weights.get(e) or engines.DEFAULT_AUTO_POOL[e]["weight"])}
            for e in engines.ENGINES}


class _DbMixin:
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        for p in (
            mock.patch.dict(config.CFG, {"db_path": os.path.join(tmp, "t.sqlite"), "claude_model": None}),
            mock.patch.object(engines, "codex_models", return_value=CODEX_LIST),
            mock.patch.object(engines, "codex_config_default", return_value={"model": "", "effort": ""}),
            mock.patch.object(engines, "agy_models_verified", return_value=list(AGY_LIST)),
            mock.patch.object(engines, "availability", return_value=ALL_READY),
        ):
            p.start()
            self.addCleanup(p.stop)
        db.init()
        self.policy = guidelines.load_policy()

    def _configure(self, c, weights, adv_on, defaults=None):
        self.assertIsNotNone(engines.save_review_defaults(c, defaults or BASE_DEFAULTS))
        self.assertIsNotNone(engines.save_auto_pool(c, _pool(weights)))
        adv = ADV_ON if adv_on else engines.DEFAULT_ADVANCED_MODELS
        self.assertIsNotNone(engines.save_advanced_models(c, adv))


class CombinationMatrixTest(_DbMixin, unittest.TestCase):
    def _assert_sol_never_low(self, slot):
        if slot["engine"] == "codex" and slot["model"] == "gpt-6.2-sol":
            self.assertNotIn(slot["effort"], ("low",), slot)

    def _assert_resolvable(self, slot):
        # 실제 실행 직전 검증(Fail-Closed 게이트)을 통과하는 스펙이어야 한다
        res = guidelines.resolve_slot_model(slot, explicit_engine=slot["engine"])
        self.assertFalse(res["fallback_used"])

    def test_all_four_combinations_tiers_and_stages_with_and_without_advanced(self):
        for (name, weights), adv_on in itertools.product(COMBOS.items(), (False, True)):
            with self.subTest(combo=name, advanced=adv_on), db.connect() as c:
                self._configure(c, weights, adv_on)
                for tier in TIERS:
                    revs = engines.auto_reviewers_for_tier(c, self.policy, tier, commit_state=False)
                    base_slots = self.policy["tiers"][tier]["reviewers"]
                    self.assertTrue(revs, (name, tier))
                    for r in revs:
                        self.assertIn(r["engine"], weights)
                        self._assert_sol_never_low(r)
                        self._assert_resolvable(r)
                    primary = revs[0]
                    # 1차 리뷰는 언제나 Base 모델
                    self.assertNotIn(primary["model"], ("claude-fable-5-2", "gpt-6.2-astra",
                                                         "gemini-4-carbon-high", "gemini-4-carbon-medium"))
                    if len(base_slots) < 2:
                        self.assertEqual(len(revs), 1, (name, tier))
                        continue
                    if len(weights) >= 2:
                        self.assertEqual(len(revs), 2)
                        self.assertNotEqual(revs[0]["engine"], revs[1]["engine"])
                    elif adv_on:
                        # Claude 단독 + 고급: Opus(Base) + Fable(Advanced) 2 슬롯
                        self.assertEqual([r["engine"] for r in revs], ["claude", "claude"])
                        self.assertEqual(revs[0]["model"], "claude-opus-5-5")
                        self.assertEqual(revs[1], {"slot": base_slots[1]["slot"], "engine": "claude",
                                                   "model": "claude-fable-5-2", "effort": "high",
                                                   "require_verified_model": True})
                    else:
                        self.assertEqual(len(revs), 1)
                    audit = revs[1] if len(revs) > 1 else None
                    if audit and adv_on:
                        self.assertEqual(audit["model"], ADV_ON[audit["engine"]]["model"])
                        if audit["engine"] != "agy":
                            self.assertEqual(audit["effort"], "high")
                    elif audit:
                        self.assertIn(audit["model"], ("claude-opus-5-5", "gpt-6.2-sol", "gemini-4-neon-high"))
                        if audit["engine"] != "agy":
                            self.assertIn(audit["effort"], ("high", "xhigh"))

                for stage, blocking in (("verify", True), ("verify", False), ("closure", True),
                                        ("merge", True), ("review_lens", True)):
                    s = engines.auto_stage_slot(c, stage, commit_state=False, has_blocking=blocking)
                    self.assertIsNotNone(s)
                    self._assert_sol_never_low(s)
                    self._assert_resolvable(s)
                    want_adv = adv_on and stage == "verify" and blocking
                    if want_adv:
                        self.assertEqual(s["model"][:len("gemini-4-carbon")] if s["engine"] == "agy"
                                         else s["model"],
                                         "gemini-4-carbon" if s["engine"] == "agy" else ADV_ON[s["engine"]]["model"])
                        if s["engine"] != "agy":
                            self.assertEqual(s["effort"], "high")
                    elif stage in ("review_lens", "merge") and s["engine"] == "claude":
                        self.assertEqual((s["model"], s["effort"]), ("claude-sonnet-5-5", "low"))

    def test_base_role_efforts_per_engine(self):
        with db.connect() as c:
            self._configure(c, COMBOS["all_three"], False)
            R = lambda e, **kw: engines.resolve_auto_slot(c, e, **kw)
            # claude
            self.assertEqual(R("claude", tier="light")["model"], "claude-sonnet-5-5")
            self.assertEqual(R("claude", tier="standard")["effort"], "medium")
            self.assertEqual(R("claude", stage="verify", has_blocking=True)["effort"], "high")
            self.assertEqual(R("claude", stage="verify", has_blocking=False)["effort"], "medium")
            self.assertEqual(R("claude", stage="closure")["effort"], "high")
            self.assertEqual(R("claude", stage="merge")["model"], "claude-sonnet-5-5")
            self.assertEqual(R("claude", tier="deep_single")["effort"], "high")
            # codex gpt-6.2-sol: medium/high/xhigh (low 금지, 가벼운 단계 medium · 차단/심층 high/xhigh)
            for kw in ({"tier": "light"}, {"tier": "standard"}, {"tier": "multi_agent"},
                       {"stage": "verify", "has_blocking": False}, {"stage": "merge"}, {"stage": "review_lens"}):
                got = R("codex", **kw)
                self.assertEqual(got["model"], "gpt-6.2-sol")
                self.assertEqual(got["effort"], "medium", kw)
            for kw in ({"tier": "deep_single"}, {"tier": "large"}, {"tier": "multi_agent", "role": "audit"},
                       {"stage": "verify", "has_blocking": True}, {"stage": "closure"}):
                got = R("codex", **kw)
                self.assertEqual(got["model"], "gpt-6.2-sol")
                self.assertIn(got["effort"], ("high", "xhigh"), kw)
            # agy neon
            self.assertEqual(R("agy", tier="standard")["model"], "gemini-4-neon-medium")
            self.assertEqual(R("agy", stage="verify", has_blocking=False)["model"], "gemini-4-neon-medium")
            self.assertEqual(R("agy", stage="verify", has_blocking=True)["model"], "gemini-4-neon-high")
            self.assertEqual(R("agy", tier="deep_single")["model"], "gemini-4-neon-high")
            self.assertEqual(R("agy", tier="deep_single")["effort"], "")

    def test_base_xhigh_preserved_on_high_tiers(self):
        with db.connect() as c:
            self._configure(c, COMBOS["all_three"], False, defaults={
                "engine": "auto",
                "claude": {"model": "claude-opus-5-5", "effort": "xhigh"},
                "codex": {"model": "gpt-6.2-sol", "effort": "xhigh"},
                "agy": {"model": "gemini-4-neon-xhigh", "effort": ""},
            })
            for tier in ("deep_single", "large"):
                self.assertEqual(engines.resolve_auto_slot(c, "claude", tier=tier)["effort"], "xhigh")
                self.assertEqual(engines.resolve_auto_slot(c, "codex", tier=tier)["effort"], "xhigh")
                self.assertEqual(engines.resolve_auto_slot(c, "agy", tier=tier)["model"], "gemini-4-neon-xhigh")
            # 2슬롯 티어의 primary는 base(medium), audit 슬롯은 deep(xhigh)
            for tier in ("multi_agent", "large_security"):
                self.assertEqual(engines.resolve_auto_slot(c, "claude", tier=tier)["effort"], "medium")
                self.assertEqual(engines.resolve_auto_slot(c, "claude", tier=tier, role="audit")["effort"], "xhigh")
            # 가벼운 단계는 여전히 medium으로 내려간다
            self.assertEqual(engines.resolve_auto_slot(c, "claude", tier="standard")["effort"], "medium")
            self.assertEqual(engines.resolve_auto_slot(c, "codex", tier="standard")["effort"], "medium")

    def test_single_engine_pinned_two_slot_tier_runs_exactly_one_model(self):
        # 단일 엔진 선택은 2-slot 티어여도 고른 모델 1개만 쓴다 (고급 모델 감사 슬롯 자동 추가 없음)
        from tests.test_handler import AUTH_DIFF
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        for opts in ({"model": "claude-opus-5-5", "effort": "high"},
                     {"model": "claude-fable-5-2", "effort": "high", "require_verified_model": True}):
            with self.subTest(model=opts["model"]), \
                    mock.patch.dict(config.CFG, {"reviews_dir": os.path.join(tmp, "reviews")}):
                plan, prompts = handler.plan_review(
                    self.policy, repo="o/r", pr_number=1, title="feat: auth", author="a",
                    base_ref="main", head_ref="feat/auth", head_sha="a" * 40, raw_diff=AUTH_DIFF,
                    single_engine="claude", single_engine_opts=opts,
                )
                self.assertEqual(plan["tier"], "multi_agent")
                self.assertEqual([r["resolved"]["model"] for r in plan["reviewers"]], [opts["model"]])
                self.assertEqual(set(prompts), {"primary"})
                self.assertFalse(plan["slot_reduced"])

    def _single_card(self, c, engine, tier):
        cid = db.upsert_card(c, f"k-{engine}-{tier}", "review", "o/r", 1, status="intake", head_sha="a" * 40,
                             payload={"review_mode": "single", "single_model_tier": tier})
        db.set_engine(c, cid, engine)
        return c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()

    def test_single_engine_tier_stamps_base_or_advanced_and_stages_follow(self):
        with db.connect() as c:
            self._configure(c, {"claude": 3, "agy": 1}, adv_on=True)
            base = self._single_card(c, "claude", "base")
            self.assertEqual(engines.stamp(c, base)["model"], "claude-opus-5-5")
            base = c.execute("SELECT * FROM cards WHERE id=?", (base["id"],)).fetchone()
            eng, opts = engines.single_engine_spec(c, base)
            self.assertEqual((eng, opts["model"]), ("claude", "claude-opus-5-5"))
            self.assertNotIn("require_verified_model", opts)

            adv = self._single_card(c, "agy", "advanced")
            stamped = engines.stamp(c, adv)
            self.assertEqual(stamped["model"], "gemini-4-carbon-high")
            self.assertTrue(stamped["require_verified_model"])
            adv = c.execute("SELECT * FROM cards WHERE id=?", (adv["id"],)).fetchone()
            eng, opts = engines.single_engine_spec(c, adv)
            self.assertEqual((eng, opts["model"]), ("agy", "gemini-4-carbon-high"))
            self.assertTrue(opts["require_verified_model"])

    def test_single_engine_advanced_tier_fails_closed_when_disabled(self):
        with db.connect() as c:
            self._configure(c, {"claude": 3}, adv_on=False)
            card = self._single_card(c, "claude", "advanced")
            with self.assertRaises(guidelines.ModelUnavailableError):
                engines.stamp(c, card)

    def test_dashboard_start_records_model_tier_and_blocks_disabled_advanced(self):
        with db.connect() as c:
            self._configure(c, {"claude": 3, "codex": 6}, adv_on=False)
            self.assertIsNotNone(engines.save_advanced_models(c, {**engines.DEFAULT_ADVANCED_MODELS,
                                                                  "codex": ADV_ON["codex"]}))
            ids = {}
            for name in ("a", "b", "c"):
                ids[name] = db.upsert_card(c, f"start-{name}", "review", "o/r", 1, status="triage",
                                           head_sha="a" * 40, payload={})
        with mock.patch.object(engines, "is_review_mode_ready", return_value=True), \
                mock.patch.object(dashboard, "kick_tick"):
            self.assertFalse(dashboard.do_action("start", ids["a"], "claude", model_tier="advanced"))
            self.assertTrue(dashboard.do_action("start", ids["b"], "codex", model_tier="advanced"))
            self.assertTrue(dashboard.do_action("start", ids["c"], "claude"))
        with db.connect() as c:
            rows = {k: c.execute("SELECT status, payload FROM cards WHERE id=?", (v,)).fetchone()
                    for k, v in ids.items()}
        self.assertEqual(rows["a"]["status"], "triage")
        self.assertEqual(json.loads(rows["b"]["payload"])["single_model_tier"], "advanced")
        self.assertEqual(json.loads(rows["c"]["payload"])["single_model_tier"], "base")


class SolContractTest(_DbMixin, unittest.TestCase):
    def test_policy_json_never_pairs_sol_with_low_or_medium(self):
        specs = list(self.policy["stages"].values())
        for t in self.policy["tiers"].values():
            specs += t.get("reviewers") or []
        for s in specs:
            if s.get("model") == "gpt-6.2-sol":
                self.assertNotIn(s.get("effort"), ("low", "medium"), s)

    def test_strict_save_rejects_sol_low_and_allows_medium(self):
        data_max = {**BASE_DEFAULTS, "codex": {"model": "gpt-6.2-sol", "effort": "max"}}
        self.assertIsNone(engines.normalize_defaults(data_max, strict=True))
        # 읽기(비엄격)에서는 high 로 올린다
        self.assertEqual(engines.normalize_defaults(data_max)["codex"]["effort"], "high")
        for eff in ("low", "medium", "high", "xhigh"):
            self.assertIsNotNone(engines.normalize_defaults(
                {**BASE_DEFAULTS, "codex": {"model": "gpt-6.2-sol", "effort": eff}}, strict=True))
        # 다른 codex 모델은 영향 없음
        self.assertIsNotNone(engines.normalize_defaults(
            {**BASE_DEFAULTS, "codex": {"model": "gpt-a", "effort": "medium"}}, strict=True))

    def test_resolve_and_guideline_gate_allow_sol_medium_and_reject_low(self):
        # 빈 effort 는 config.toml 기본이 없으면 high 를 명시한다
        self.assertEqual(engines.resolve({"codex": {"model": "gpt-6.2-sol", "effort": ""}}, "codex")["effort"], "high")
        for allowed_eff in ("low", "medium"):
            with mock.patch.object(engines, "codex_config_default", return_value={"model": "gpt-6.2-sol", "effort": allowed_eff}):
                self.assertEqual(engines.resolve({"codex": {"model": "", "effort": ""}}, "codex"),
                                 {"model": "gpt-6.2-sol", "effort": allowed_eff})
        with mock.patch.object(engines, "codex_config_default", return_value={"model": "gpt-6.2-sol", "effort": "max"}):
            self.assertEqual(engines.resolve({"codex": {"model": "", "effort": ""}}, "codex"),
                             {"model": "gpt-6.2-sol", "effort": "high"})
        for allowed_eff in ("low", "medium"):
            res_ok = guidelines.resolve_slot_model({"engine": "codex", "model": "gpt-6.2-sol", "effort": allowed_eff})
            self.assertEqual(res_ok["resolved"]["effort"], allowed_eff)
        with self.assertRaises(guidelines.ModelUnavailableError) as ctx:
            guidelines.resolve_slot_model(
                {"engine": "codex", "model": "gpt-6.2-sol", "effort": "max"},
                codex_models_fn=lambda: [{"slug": "gpt-6.2-sol", "efforts": ["low", "medium", "high", "xhigh", "max"]}],
            )
        self.assertIn("effort_forbidden_for_model", ctx.exception.reason)
        # replay override 로 codex 로 바꿔도 verify 단계의 medium 은 Sol 계약 내이므로 유지된다
        res = guidelines.resolve_slot_model(self.policy["stages"]["verify"], explicit_engine="codex")
        self.assertEqual(res["resolved"]["effort"], "medium")


class AdvancedValidationTest(unittest.TestCase):
    def test_defaults_and_round_trip(self):
        self.assertEqual(engines.normalize_advanced_models(None), engines.DEFAULT_ADVANCED_MODELS)
        self.assertEqual(engines.normalize_advanced_models(ADV_ON, strict=True), ADV_ON)
        self.assertEqual(engines.CLAUDE_MODELS[1], "claude-fable-5-2")
        self.assertNotIn("claude-fable-5-1", engines.CLAUDE_MODELS)

    def test_strict_rejections(self):
        bad_cases = [
            {"claude": {"enabled": "yes", "model": "claude-fable-5-2", "effort": "high"}},
            {"claude": {"enabled": True, "model": "", "effort": "high"}},
            {"claude": {"enabled": True, "model": "latest", "effort": "high"}},
            {"claude": {"enabled": True, "model": "--yolo", "effort": "high"}},
            {"claude": {"enabled": True, "model": "claude-fable-5-2", "effort": "max"}},
            {"codex": {"enabled": True, "model": "gpt-6.2-astra", "effort": "ultra"}},
            {"codex": {"enabled": True, "model": "gpt-6.2-astra", "effort": "max"}},
            {"agy": {"enabled": True, "model": "gemini-4-carbon-high", "effort": "high"}},
            {"agy": {"enabled": True, "model": "gemini-4-carbon-xhigh", "effort": ""}},
            {"agy": {"enabled": True, "model": "gemini-4-carbon-max", "effort": ""}},
            {"agy": {"enabled": True, "model": "gemini-x", "effort": "max"}},
        ]
        for case in bad_cases:
            with self.subTest(case=case):
                self.assertIsNone(engines.normalize_advanced_models(case, strict=True))
        # claude xhigh · gpt-6.2-sol xhigh · gemini-4-neon-xhigh 는 고급 모델 설정에서 허용된다
        adv_xhigh = engines.normalize_advanced_models({
            "claude": {"enabled": True, "model": "claude-fable-5-2", "effort": "xhigh"},
            "codex": {"enabled": True, "model": "gpt-6.2-sol", "effort": "xhigh"},
            "agy": {"enabled": True, "model": "gemini-4-neon-xhigh", "effort": ""},
        }, strict=True)
        self.assertIsNotNone(adv_xhigh)
        self.assertEqual(adv_xhigh["claude"], {"enabled": True, "model": "claude-fable-5-2", "effort": "xhigh"})
        self.assertEqual(adv_xhigh["codex"], {"enabled": True, "model": "gpt-6.2-sol", "effort": "xhigh"})
        self.assertEqual(adv_xhigh["agy"], {"enabled": True, "model": "gemini-4-neon-xhigh", "effort": ""})
        opus_xhigh = engines.normalize_advanced_models(
            {"claude": {"enabled": True, "model": "claude-opus-5-5", "effort": "xhigh"}}, strict=True
        )
        self.assertIsNotNone(opus_xhigh)
        self.assertEqual(opus_xhigh["claude"], {"enabled": True, "model": "claude-opus-5-5", "effort": "xhigh"})
        # claude/codex 고급 모델의 low 와 agy gemini-4-carbon-low 는 허용된다
        adv_low = engines.normalize_advanced_models({
            "claude": {"enabled": True, "model": "claude-fable-5-2", "effort": "low"},
            "codex": {"enabled": True, "model": "gpt-6.2-astra", "effort": "low"},
            "agy": {"enabled": True, "model": "gemini-4-carbon-low", "effort": ""},
        }, strict=True)
        self.assertIsNotNone(adv_low)
        self.assertEqual(adv_low["claude"], {"enabled": True, "model": "claude-fable-5-2", "effort": "low"})
        self.assertEqual(adv_low["codex"], {"enabled": True, "model": "gpt-6.2-astra", "effort": "low"})
        self.assertEqual(adv_low["agy"], {"enabled": True, "model": "gemini-4-carbon-low", "effort": ""})
        # 비엄격 읽기는 고친다
        loose = engines.normalize_advanced_models(
            {"claude": {"enabled": True, "model": "claude-fable-5-2", "effort": ""},
             "agy": {"enabled": True, "model": "gemini-4-carbon-medium", "effort": "high"}})
        self.assertEqual(loose["claude"]["effort"], "high")
        self.assertEqual(loose["agy"]["effort"], "")

    def test_resolve_advanced_display(self):
        self.assertEqual(engines.resolve_advanced(ADV_ON, "codex"),
                         {"enabled": True, "model": "gpt-6.2-astra", "effort": "high"})
        self.assertEqual(engines.resolve_advanced({}, "agy"),
                         {"enabled": False, "model": "gemini-4-carbon-high", "effort": ""})


class SeparateSwrrTest(_DbMixin, unittest.TestCase):
    def test_stage_and_audit_picks_do_not_skew_first_pass_ratio(self):
        with db.connect() as c:
            self._configure(c, COMBOS["all_three"], True)
            primaries = []
            for _ in range(10):
                revs = engines.auto_reviewers_for_tier(c, self.policy, "multi_agent", commit_state=True)
                primaries.append(revs[0]["engine"])
                before = db.get_meta(c, db.AUTO_RR_STATE)
                for stage in ("verify", "closure", "merge", "review_lens"):
                    engines.auto_stage_slot(c, stage, prefer_exclude={r["engine"] for r in revs})
                self.assertEqual(db.get_meta(c, db.AUTO_RR_STATE), before)
            self.assertEqual((primaries.count("codex"), primaries.count("claude"), primaries.count("agy")),
                             (6, 3, 1))
            self.assertNotEqual(db.get_meta(c, db.AUTO_STAGE_RR_STATE) or "{}", "{}")

    def test_preview_does_not_commit_either_state(self):
        with db.connect() as c:
            self._configure(c, COMBOS["all_three"], True)
            engines.auto_reviewers_for_tier(c, self.policy, "multi_agent", commit_state=False)
            engines.auto_stage_slot(c, "verify", commit_state=False)
            self.assertEqual(db.get_meta(c, db.AUTO_RR_STATE), "{}")
            self.assertEqual(db.get_meta(c, db.AUTO_STAGE_RR_STATE), "{}")

    def test_pool_change_resets_both_states(self):
        with db.connect() as c:
            self._configure(c, COMBOS["all_three"], False)
            engines.auto_reviewers_for_tier(c, self.policy, "multi_agent")
            self.assertNotEqual(db.get_meta(c, db.AUTO_STAGE_RR_STATE), "{}")
            engines.save_auto_pool(c, _pool(COMBOS["claude_codex"]))
            self.assertEqual(db.get_meta(c, db.AUTO_RR_STATE), "{}")
            self.assertEqual(db.get_meta(c, db.AUTO_STAGE_RR_STATE), "{}")

    def test_stage_prefers_advanced_enabled_engine(self):
        with db.connect() as c:
            self._configure(c, COMBOS["all_three"], False)
            engines.save_advanced_models(c, {**engines.DEFAULT_ADVANCED_MODELS, "agy": ADV_ON["agy"]})
            for _ in range(5):
                s = engines.auto_stage_slot(c, "verify", prefer_exclude={"claude"})
                self.assertEqual(s["engine"], "agy")
                self.assertEqual(s["model"], "gemini-4-carbon-high")
            # 비차단 verify 는 base 축이므로 고급 선호 대상이 아니다
            s = engines.auto_stage_slot(c, "verify", prefer_exclude={"claude"}, has_blocking=False)
            self.assertNotIn("gemini-4-carbon", s["model"])
            # merge 는 light 축이므로 고급 선호 대상이 아니다
            merges = {engines.auto_stage_slot(c, "merge")["engine"] for _ in range(10)}
            self.assertGreater(len(merges), 1)


class FailClosedTest(_DbMixin, unittest.TestCase):
    def test_missing_astra_raises_instead_of_falling_back_to_sol(self):
        with db.connect() as c:
            self._configure(c, COMBOS["claude_codex"], True)
            slot = engines.resolve_auto_slot(c, "codex", role="audit", use_advanced=True)
            self.assertEqual(slot["model"], "gpt-6.2-astra")
            with self.assertRaises(guidelines.ModelUnavailableError) as ctx:
                guidelines.resolve_slot_model(
                    slot, explicit_engine="codex",
                    codex_models_fn=lambda: [{"slug": "gpt-6.2-sol", "efforts": ["high"]}],
                )
            self.assertIn("model_not_found:codex:gpt-6.2-astra", ctx.exception.reason)

    def test_missing_carbon_raises_instead_of_falling_back_to_neon(self):
        neon_only = [m for m in AGY_LIST if "carbon" not in m]
        with db.connect() as c:
            self._configure(c, COMBOS["claude_agy"], True)
            with mock.patch.object(engines, "agy_models_verified", return_value=neon_only):
                for kw in ({"role": "audit"}, {"stage": "verify"}, {"stage": "closure"}):
                    slot = engines.resolve_auto_slot(c, "agy", use_advanced=True, **kw)
                    self.assertEqual(slot["model"], "gemini-4-carbon-high", kw)
                    with self.assertRaises(guidelines.ModelUnavailableError) as ctx:
                        guidelines.resolve_slot_model(slot, explicit_engine="agy")
                    self.assertIn("model_not_found:agy:gemini-4-carbon-high", ctx.exception.reason)

    def test_agy_gate_uses_injected_list(self):
        spec = {"engine": "agy", "model": "gemini-4-carbon-high", "effort": ""}
        self.assertEqual(guidelines.resolve_slot_model(
            spec, availability_fn=lambda: ALL_READY, agy_models_fn=lambda: AGY_LIST)["resolved"]["model"],
            "gemini-4-carbon-high")
        with self.assertRaises(guidelines.ModelUnavailableError):
            guidelines.resolve_slot_model(spec, availability_fn=lambda: ALL_READY,
                                          agy_models_fn=lambda: ["gemini-4-neon-high"])


class DashboardAdvancedTest(_DbMixin, unittest.TestCase):
    def test_build_and_round_trip(self):
        got = dashboard.build_review_defaults()
        self.assertEqual(got["advanced"], engines.DEFAULT_ADVANCED_MODELS)
        self.assertEqual(got["options"]["advanced_efforts"], ["low", "medium", "high", "xhigh"])
        self.assertEqual(set(got["resolved_advanced"]), set(engines.ENGINES))
        data = {**BASE_DEFAULTS, "pool": _pool(COMBOS["claude_codex"]), "advanced": ADV_ON}
        self.assertTrue(dashboard.do_review_defaults(data))
        got = dashboard.build_review_defaults()
        self.assertEqual(got["advanced"], ADV_ON)
        self.assertTrue(got["resolved_advanced"]["claude"]["enabled"])
        # review_defaults 모양은 그대로 (고급 설정은 별도 meta 키)
        with db.connect() as c:
            self.assertEqual(set(engines.review_defaults(c)), {"engine", "claude", "codex", "agy"})
            ev = json.loads(c.execute("SELECT detail FROM events WHERE type='operator_review_defaults'"
                                      " ORDER BY id DESC").fetchone()[0])
        self.assertEqual(ev["advanced_to"], ADV_ON)
        self.assertEqual(ev["advanced_from"], engines.DEFAULT_ADVANCED_MODELS)

    def test_invalid_advanced_rejects_atomically(self):
        with db.connect() as c:
            before = (engines.review_defaults(c), engines.auto_pool(c), engines.advanced_models(c))
        bad = {**BASE_DEFAULTS, "engine": "claude", "pool": _pool(COMBOS["all_three"]),
               "advanced": {**ADV_ON, "claude": {"enabled": True, "model": "claude-fable-5-2", "effort": "max"}}}
        self.assertFalse(dashboard.do_review_defaults(bad))
        bad_sol = {**BASE_DEFAULTS, "codex": {"model": "gpt-6.2-sol", "effort": "max"},
                   "pool": _pool(COMBOS["all_three"]), "advanced": ADV_ON}
        self.assertFalse(dashboard.do_review_defaults(bad_sol))
        with db.connect() as c:
            after = (engines.review_defaults(c), engines.auto_pool(c), engines.advanced_models(c))
            self.assertIsNone(db.get_meta(c, db.ADVANCED_MODELS))
        self.assertEqual(before, after)

    def test_inline_scripts_pass_node_check(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        for needle in ("rdAdvBlock", "고급 모델 사용 (엄격 감사·독립 검증)", "Fail-Closed", "rdContract"):
            self.assertIn(needle, dashboard.HTML)
        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", dashboard.HTML, re.S)
        self.assertTrue(scripts)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        for i, body in enumerate(scripts):
            path = os.path.join(tmp, f"s{i}.js")
            with open(path, "w", encoding="utf-8") as f:
                f.write(body)
            r = subprocess.run([node, "--check", path], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr[:2000])


# ── 2차 보완(Astra 리뷰 M1~M8 · S1~S4 · N1) 회귀 테스트 ───────────────────────────────────────
class _ArgvCapture:
    """subprocess.run 을 가로채 runner 가 만든 argv 만 기록한다(실제 CLI 미실행)."""

    def __init__(self, out='{"ok": true}'):
        self.calls, self.out = [], out

    def __call__(self, args, **kw):
        self.calls.append(list(args))
        if "-o" in args:
            with open(args[args.index("-o") + 1], "w", encoding="utf-8") as f:
                f.write(self.out)

        class P:
            returncode, stdout, stderr = 0, self.out, ""
        return P()


class M1SolEffortEverywhereTest(_DbMixin, unittest.TestCase):
    def test_empty_or_latest_model_with_toml_low_resolves_high_and_medium_stays_medium(self):
        with mock.patch.dict(config.CFG, {"codex_model": "gpt-6.2-sol"}), \
             mock.patch.object(engines, "codex_config_default", return_value={"model": "", "effort": "max"}), \
             mock.patch.object(engines, "codex_models", return_value=[]):
            for m in ("", "latest"):
                self.assertEqual(engines.resolve({"codex": {"model": m, "effort": ""}}, "codex"),
                                 {"model": "", "effort": "high"}, m)
        for allowed_eff in ("low", "medium"):
            with mock.patch.dict(config.CFG, {"codex_model": "gpt-6.2-sol"}), \
                 mock.patch.object(engines, "codex_config_default", return_value={"model": "", "effort": allowed_eff}), \
                 mock.patch.object(engines, "codex_models", return_value=[]):
                for m in ("", "latest"):
                    self.assertEqual(engines.resolve({"codex": {"model": m, "effort": ""}}, "codex"),
                                     {"model": "", "effort": allowed_eff}, (m, allowed_eff))
        # 목록이 effort 를 비워 둬도 max · ultra 는 Sol 계약 밖, low · medium · xhigh 는 유지
        with mock.patch.object(engines, "codex_models", return_value=[{"slug": "gpt-6.2-sol", "efforts": []}]):
            for eff in ("max", "ultra"):
                self.assertEqual(engines.resolve({"codex": {"model": "gpt-6.2-sol", "effort": eff}}, "codex")["effort"],
                                 "high", eff)
            for eff in ("low", "medium", "xhigh"):
                self.assertEqual(engines.resolve({"codex": {"model": "gpt-6.2-sol", "effort": eff}}, "codex")["effort"],
                                 eff, eff)

    def test_codex_runner_argv_enforces_sol_contract(self):
        cap = _ArgvCapture()
        with mock.patch.object(codex_runner.subprocess, "run", cap), \
             mock.patch.object(codex_runner, "MODEL", "gpt-6.2-sol"), \
             mock.patch.object(engines, "codex_config_default", return_value={"model": "", "effort": "max"}):
            for eff, want in ((None, "high"), ("low", "low"), ("medium", "medium"), ("max", "high"), ("ultra", "high"),
                              ("xhigh", "xhigh")):
                codex_runner.run("hi", cwd="/tmp", effort=eff)
                argv = cap.calls[-1]
                self.assertEqual(argv[argv.index("-m") + 1], "gpt-6.2-sol")
                self.assertIn(f'model_reasoning_effort="{want}"', argv, (eff, argv))
            # 계약 없는 모델은 건드리지 않는다
            codex_runner.run("hi", cwd="/tmp", model="gpt-a", effort="low")
            self.assertIn('model_reasoning_effort="low"', cap.calls[-1])

    def test_existing_card_stamp_sol_medium_and_low(self):
        with db.connect() as c:
            cid = db.upsert_card(c, "review:m1", "review", "o/r", 1, "verifying", "h")
            db.set_engine(c, cid, "codex")
            db.set_run_opts(c, cid, "gpt-6.2-sol", "medium")
            self.assertEqual(engines.run_opts(c, db.get_card(c, "review:m1")),
                             {"model": "gpt-6.2-sol", "effort": "medium"})
            db.set_run_opts(c, cid, "gpt-6.2-sol", "low")
            self.assertEqual(engines.run_opts(c, db.get_card(c, "review:m1")),
                             {"model": "gpt-6.2-sol", "effort": "low"})
            db.set_run_opts(c, cid, "gpt-6.2-sol", "max")
            self.assertEqual(engines.run_opts(c, db.get_card(c, "review:m1")),
                             {"model": "gpt-6.2-sol", "effort": "high"})

    def test_gate_rejects_sol_outside_contract_even_without_listed_efforts(self):
        listed = lambda: [{"slug": "gpt-6.2-sol", "efforts": []}]
        for eff in ("max", "ultra", ""):
            with self.subTest(eff=eff), mock.patch.object(
                    engines, "codex_config_default", return_value={"model": "", "effort": ""}):
                with self.assertRaises(guidelines.ModelUnavailableError) as ctx:
                    guidelines.resolve_slot_model({"engine": "codex", "model": "gpt-6.2-sol", "effort": eff},
                                                  codex_models_fn=listed)
                self.assertIn("effort_forbidden_for_model", ctx.exception.reason)
        for eff in ("low", "medium", "xhigh"):
            self.assertEqual(guidelines.resolve_slot_model(
                {"engine": "codex", "model": "gpt-6.2-sol", "effort": eff}, codex_models_fn=listed,
            )["resolved"]["effort"], eff)


class M2ModelContractTest(_DbMixin, unittest.TestCase):
    def test_strict_save_applies_model_contract_from_any_picker(self):
        rejected = [
            ("claude", "claude-fable-5-2", "max"),
            ("claude", "claude-opus-5-5", "max"),
            ("codex", "gpt-6.2-astra", "xhigh"), ("codex", "gpt-6.2-sol", "max"),
            ("agy", "gemini-4-carbon-xhigh", ""), ("agy", "gemini-4-carbon-ultra", ""),
            ("agy", "gemini-4-neon-low", ""), ("agy", "gemini-4-neon-max", ""),
        ]
        for eng, model, eff in rejected:
            with self.subTest(eng=eng, model=model, eff=eff):
                self.assertIsNone(engines.normalize_defaults(
                    {**BASE_DEFAULTS, eng: {"model": model, "effort": eff}}, strict=True))
        for eng, model, eff in (("claude", "claude-opus-5-5", "low"), ("claude", "claude-opus-5-5", "xhigh"),
                                ("claude", "claude-fable-5-2", "low"), ("claude", "claude-fable-5-2", "medium"),
                                ("codex", "gpt-6.2-sol", "low"),
                                ("codex", "gpt-6.2-astra", "low"), ("codex", "gpt-6.2-astra", "medium"),
                                ("agy", "gemini-4-neon-xhigh", ""), ("agy", "gemini-4-carbon-medium", ""),
                                # 목록 밖 사용자 지정 모델은 계약 밖 — 그대로 둔다
                                ("claude", "claude-opus-5-5[1m]", "max"), ("codex", "gpt-a", "low"),
                                ("agy", "gemini-x", "max")):
            with self.subTest(eng=eng, model=model, eff=eff):
                got = engines.normalize_defaults({**BASE_DEFAULTS, eng: {"model": model, "effort": eff}}, strict=True)
                self.assertEqual(got[eng], {"model": model, "effort": eff})

    def test_advanced_strict_rejects_carbon_ultra_and_contract_breaks(self):
        for case in ({"agy": {"enabled": True, "model": "gemini-4-carbon-ultra", "effort": ""}},
                     {"agy": {"enabled": True, "model": "gemini-4-carbon-xhigh", "effort": ""}},
                     {"codex": {"enabled": True, "model": "gpt-6.2-sol", "effort": "max"}}):
            with self.subTest(case=case):
                self.assertIsNone(engines.normalize_advanced_models(case, strict=True))

    def test_stored_fable_max_never_runs_max_in_deep_tier(self):
        with db.connect() as c:
            self._configure(c, COMBOS["claude_only"], False)
            db.set_meta(c, db.REVIEW_DEFAULTS, json.dumps({
                **BASE_DEFAULTS, "claude": {"model": "claude-fable-5-2", "effort": "max"}}))
            slot = engines.resolve_auto_slot(c, "claude", tier="deep_single")
        self.assertEqual((slot["model"], slot["effort"]), ("claude-fable-5-2", "high"))
        guidelines.resolve_slot_model(slot, explicit_engine="claude")

    def test_gate_rejects_contract_breaks_for_pinned_slots(self):
        for spec in ({"engine": "claude", "model": "claude-opus-5-5", "effort": "max"},
                     {"engine": "claude", "model": "claude-fable-5-2", "effort": "max"},
                     {"engine": "agy", "model": "gemini-4-carbon-high", "effort": "max"},
                     {"engine": "codex", "model": "gpt-6.2-astra", "effort": "xhigh"}):
            with self.subTest(spec=spec), self.assertRaises(guidelines.ModelUnavailableError) as ctx:
                guidelines.resolve_slot_model(spec, codex_models_fn=lambda: [
                    {"slug": "gpt-6.2-astra", "efforts": ["medium", "high", "xhigh"]}])
            self.assertIn("effort_forbidden_for_model", ctx.exception.reason)

    def test_replay_override_clamps_effort_to_the_picked_model_contract(self):
        astra_first = lambda: [{"slug": "gpt-6.2-astra", "efforts": ["medium", "high", "xhigh"]},
                               {"slug": "gpt-6.2-sol", "efforts": ["high", "xhigh"]}]
        res = guidelines.resolve_slot_model(
            {"engine": "claude", "model": "claude-opus-5-5", "effort": "xhigh"},
            explicit_engine="codex", codex_models_fn=astra_first)
        self.assertEqual(res["resolved"], {"engine": "codex", "model": "gpt-6.2-astra", "effort": "high"})


class M3AgyDiscoveryTest(_DbMixin, unittest.TestCase):
    def test_unverified_listing_fails_closed_for_carbon_but_keeps_ui_presets(self):
        with mock.patch.object(engines, "agy_models_verified", return_value=[]):
            self.assertIn("gemini-4-carbon-high", engines.agy_models())   # UI 프리셋은 그대로
            for fn in (None, lambda: []):
                with self.assertRaises(guidelines.ModelUnavailableError) as ctx:
                    guidelines.resolve_slot_model({"engine": "agy", "model": "gemini-4-carbon-high", "effort": ""},
                                                  agy_models_fn=fn)
                self.assertIn("model_list_unverified:agy:gemini-4-carbon-high", ctx.exception.reason)
            # Base Neon 은 목록 확인 실패만으로 막지 않는다(기존 동작)
            guidelines.resolve_slot_model({"engine": "agy", "model": "gemini-4-neon-high", "effort": ""})
            self.assertIn("gemini-4-carbon-high", dashboard.build_review_defaults()["options"]["agy"]["presets"])



class M3AgyCliFailureTest(unittest.TestCase):
    def test_cli_failure_returns_empty_verified_list_but_ui_presets(self):
        engines._AGY_MODELS_CACHE.update({"at": 0.0, "data": None})
        self.addCleanup(engines._AGY_MODELS_CACHE.update, {"at": 0.0, "data": None})
        with mock.patch.object(config, "resolve_bin", return_value="agy-not-installed"):
            self.assertEqual(engines.agy_models_verified(force=True), [])
            self.assertEqual(engines.agy_models(), list(engines.AGY_FALLBACK_MODELS))
        self.assertNotIn("gemini-4-neon-low", engines.AGY_FALLBACK_MODELS)   # 계약 밖 프리셋 제거


class M4EmptyEffortTest(unittest.TestCase):
    def test_runner_opts_preserves_empty_effort_for_suffix_models(self):
        self.assertEqual(engines.runner_opts("agy", "gemini-4-carbon-high", ""),
                         {"model": "gemini-4-carbon-high", "effort": ""})
        self.assertEqual(engines.runner_opts("agy", "gemini-4-neon-high", "xhigh"),
                         {"model": "gemini-4-neon-high", "effort": ""})
        self.assertEqual(engines.runner_opts("agy", "gemini-x", ""), {"model": "gemini-x", "effort": None})
        self.assertEqual(engines.runner_opts("claude", "claude-sonnet-5-5", ""),
                         {"model": "claude-sonnet-5-5", "effort": None})

    def test_review_slot_passes_empty_effort_to_runner(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        seen = []

        def _run(prompt, **kw):
            seen.append(kw)
            return {"lgtm": True, "summary": "", "findings": []}

        plan = {"repo": "o/r", "pr_number": 1, "head_sha": "a" * 40, "reviewers": [{
            "slot": "adversarial", "prompt_sha256": "x",
            "resolved": {"engine": "agy", "model": "gemini-4-carbon-high", "effort": ""}}]}
        handler.run_review_slots(plan, {"adversarial": "p"}, attempt_id="a1", seq=1, reviews_root=tmp,
                                 make_worktree_fn=lambda *a, **k: tmp, remove_worktree_fn=lambda *a, **k: None,
                                 run_json_fn=_run)
        self.assertEqual((seen[0]["model"], seen[0]["effort"]), ("gemini-4-carbon-high", ""))

    def test_agy_runner_argv_has_no_effort_for_carbon_even_with_config_effort(self):
        cap = _ArgvCapture(out='{"lgtm": true}')
        with mock.patch.object(agy_runner.subprocess, "run", cap), \
             mock.patch.object(agy_runner, "EFFORT", "xhigh"), \
             mock.patch.object(agy_runner, "_readonly_settings", return_value="/tmp/s.json"):
            for eff in (None, "", "xhigh"):
                try:
                    agy_runner.run("hi", cwd="/tmp/wt", model="gemini-4-carbon-high", effort=eff)
                except agy_runner.AgyError:
                    pass
                self.assertNotIn("--effort", cap.calls[-1], eff)


class M6TypeValidationTest(_DbMixin, unittest.TestCase):
    def test_non_dict_containers_are_refused_without_touching_saved_settings(self):
        with db.connect() as c:
            self._configure(c, COMBOS["all_three"], True)
            before = (engines.review_defaults(c), engines.auto_pool(c), engines.advanced_models(c))
        for bad in ({**BASE_DEFAULTS, "advanced": []}, {**BASE_DEFAULTS, "advanced": None},
                    {**BASE_DEFAULTS, "advanced": {"codex": True}}, {**BASE_DEFAULTS, "pool": []},
                    {**BASE_DEFAULTS, "pool": {"codex": 1}}, {**BASE_DEFAULTS, "claude": "opus"}, []):
            with self.subTest(bad=bad):
                self.assertFalse(dashboard.do_review_defaults(bad))
        with db.connect() as c:
            self.assertEqual((engines.review_defaults(c), engines.auto_pool(c), engines.advanced_models(c)), before)
        self.assertIsNone(engines.normalize_advanced_models([], strict=True))
        self.assertIsNone(engines.normalize_auto_pool("x", strict=True))
        self.assertIsNone(engines.normalize_defaults({**BASE_DEFAULTS, "codex": ["gpt"]}, strict=True))


class M7ConcurrentSaveTest(_DbMixin, unittest.TestCase):
    def test_pool_check_and_save_are_serialised(self):
        with db.connect() as c:
            self._configure(c, COMBOS["claude_codex"], False)
        a_req = {**BASE_DEFAULTS, "engine": "codex"}                      # 풀 생략 — 지금 풀에서 codex 등록 확인
        b_req = {**BASE_DEFAULTS, "engine": "claude", "pool": _pool(COMBOS["claude_only"])}
        results, b_thread = {}, {}
        real_auto_pool = engines.auto_pool

        def _hooked_auto_pool(c):
            # A 가 트랜잭션 안에서 풀을 읽는 순간 B 를 끼워 넣는다 — B 는 A 가 끝날 때까지 기다려야 한다
            if threading.current_thread().name == "A" and "t" not in b_thread:
                t = threading.Thread(target=lambda: results.__setitem__("B", dashboard.do_review_defaults(b_req)),
                                     name="B")
                b_thread["t"] = t
                t.start()
                t.join(0.5)
                results["B_blocked"] = t.is_alive()
            return real_auto_pool(c)

        with mock.patch.object(engines, "auto_pool", side_effect=_hooked_auto_pool):
            ta = threading.Thread(target=lambda: results.__setitem__("A", dashboard.do_review_defaults(a_req)),
                                  name="A")
            ta.start()
            ta.join(30)
            b_thread["t"].join(30)
        self.assertTrue(results["B_blocked"])
        self.assertTrue(results["A"])
        self.assertTrue(results["B"])
        with db.connect() as c:
            d, pool = engines.review_defaults(c), engines.auto_pool(c)
            events = [json.loads(r[0]) for r in c.execute(
                "SELECT detail FROM events WHERE type='operator_review_defaults' ORDER BY id")]
        # 최종 상태가 어긋나지 않는다: 기본 엔진은 등록된 엔진
        self.assertTrue(pool[d["engine"]]["enabled"], (d, pool))
        # B 의 이전값은 A 가 저장한 값(낡은 값을 기록하지 않는다)
        self.assertEqual(events[-1]["from"]["engine"], "codex")
        self.assertEqual(events[-1]["to"]["engine"], "claude")


class M8AgyBlockingVerifyTest(_DbMixin, unittest.TestCase):
    def test_blocking_verify_requests_neon_high_and_fails_closed_if_absent(self):
        with db.connect() as c:
            self._configure(c, COMBOS["claude_agy"], False, defaults={
                **BASE_DEFAULTS, "agy": {"model": "gemini-4-neon-medium", "effort": ""}})
            with mock.patch.object(engines, "agy_models_verified", return_value=["gemini-4-neon-medium"]):
                slot = engines.resolve_auto_slot(c, "agy", stage="verify", has_blocking=True)
                self.assertEqual(slot["model"], "gemini-4-neon-high")
                with self.assertRaises(guidelines.ModelUnavailableError) as ctx:
                    guidelines.resolve_slot_model(slot, explicit_engine="agy")
                self.assertIn("model_not_found:agy:gemini-4-neon-high", ctx.exception.reason)
                light = engines.resolve_auto_slot(c, "agy", stage="verify", has_blocking=False)
                self.assertEqual(light["model"], "gemini-4-neon-medium")


class S1S2PreviewTest(_DbMixin, unittest.TestCase):
    REPO = "zigbang/ceo-client"
    FILES = [{"path": "apps/CeoWeb/lib/auth/token.ts", "additions": 40, "deletions": 10},
             {"path": "apps/CeoWeb/lib/sentry.ts", "additions": 25, "deletions": 5}]

    def setUp(self):
        super().setUp()
        p = mock.patch.object(router, "WATCH_AUTHORS", [])   # 샘플 설정의 작성자 필터와 무관하게
        p.start()
        self.addCleanup(p.stop)

    def _pr_info(self, pr):
        return {"number": pr, "state": "OPEN", "isDraft": False, "headRefOid": "a" * 40,
                "baseRefName": "main", "headRefName": "fix/auth-token", "title": "fix(auth): sanitize token query",
                "author": {"login": "lilly-house"}, "assignees": [], "url": f"https://github.com/{self.REPO}/pull/{pr}",
                "files": self.FILES}

    def test_router_and_board_previews_honour_repo_policy(self):
        with db.connect() as c:
            self._configure(c, COMBOS["all_three"], True)
        with mock.patch.dict(config.CFG, {"repo_profiles": {self.REPO: {"allowed_engines": ["claude"]}},
                                          "review_pipeline": "hybrid"}), \
             mock.patch.object(ghclient, "pr_view", return_value=self._pr_info(910)), \
             mock.patch.object(ghclient, "_run", side_effect=ghclient.GhError("offline")), \
             mock.patch.object(engines, "auto_reviewers_for_tier", wraps=engines.auto_reviewers_for_tier) as spy:
            with db.connect() as c:
                router.ensure_pr_cards(c, self.REPO, 910, source="poll")
            dashboard.build_board()
        self.assertTrue(spy.call_args_list)
        for call in spy.call_args_list:
            self.assertEqual(call.kwargs.get("repo_policy", {}).get("allowed_engines"), ["claude"])
        with db.connect() as c:
            card = c.execute("SELECT payload FROM cards WHERE kind='review' AND pr_number=910").fetchone()
        models = json.loads(card["payload"])["auto_preview"]["models"]
        self.assertTrue(models)
        self.assertFalse([m for m in models if "gpt" in m.lower() or "sol" in m.lower()], models)

    def test_triage_brief_force_refresh_recomputes_with_live_connection(self):
        with db.connect() as c:
            self._configure(c, COMBOS["claude_only"], False)
        with mock.patch.dict(config.CFG, {"review_pipeline": "hybrid"}), \
             mock.patch.object(ghclient, "pr_view", return_value=self._pr_info(911)), \
             mock.patch.object(ghclient, "_run", side_effect=ghclient.GhError("offline")):
            with db.connect() as c:
                router.ensure_pr_cards(c, self.REPO, 911, source="poll")
                cid = c.execute("SELECT id FROM cards WHERE kind='review' AND pr_number=911").fetchone()[0]
                stale = json.loads(c.execute("SELECT payload FROM cards WHERE id=?", (cid,)).fetchone()[0])
                self.assertEqual(stale["auto_preview"]["slots"], 1)
                engines.save_advanced_models(c, {**engines.DEFAULT_ADVANCED_MODELS, "claude": ADV_ON["claude"]})
            brief_info = {**self._pr_info(911), "changedFiles": 2, "additions": 65, "deletions": 15, "commits": []}
            with mock.patch.object(ghclient, "pr_brief", return_value=brief_info):
                brief = dashboard.build_triage_brief(cid, force_refresh=True)
        self.assertEqual(brief["forecast"]["slots"], 2, brief["forecast"])


class S3LegacyStageCounterTest(_DbMixin, unittest.TestCase):
    def test_legacy_auto_verify_uses_stage_counter(self):
        with db.connect() as c:
            self._configure(c, COMBOS["claude_codex"], False)
            cid = db.upsert_card(c, "review:s3", "review", "o/r", 7, "verifying", "head",
                                 payload={"title": "t", "author": "a", "review_pipeline": "legacy",
                                          "review_policy": {"profile_type": "code"}})
            db.set_engine(c, cid, engines.AUTO_ENGINE)
            db.upsert_finding(c, cid, "o/r", 7, "head", "o/r#7:a.tsx:rule", "제목", json.dumps({"problem": "p"}),
                              "src/a.tsx", "1", "medium", "high", "pending_verify")
            diff = "diff --git a/src/a.tsx b/src/a.tsx\n+x\n"
            with mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "a"}), \
                 mock.patch.object(ghclient, "collect_author_replies", return_value=[]), \
                 mock.patch.object(ledger, "build", return_value=("", "")), \
                 mock.patch.object(prdiff, "fetch", return_value=diff), \
                 mock.patch.object(prdiff, "pack_logged", return_value=(diff, "M")), \
                 mock.patch.object(worktree, "make_worktree", return_value="/tmp/wt"), \
                 mock.patch.object(worktree, "remove_worktree"), \
                 mock.patch.object(prompt_tpl, "render", side_effect=lambda name, **_kw: name), \
                 mock.patch.object(engines, "run_json", return_value={"confirmed": True, "findings": []}), \
                 mock.patch.object(profiles, "policy_from_card", return_value={
                     "profile_type": "code", "no_confirmed_terminal": "commenting"}):
                verifier.process(c, db.get_card(c, "review:s3"))
            self.assertEqual(db.get_meta(c, db.AUTO_RR_STATE), "{}")
            self.assertNotEqual(db.get_meta(c, db.AUTO_STAGE_RR_STATE) or "{}", "{}")

    def test_legacy_closure_pick_uses_stage_counter(self):
        """N-R1: 소스 문자열이 아니라 임시 DB 에서 legacy closure 를 실제로 돌려 두 카운터를 비교한다."""
        with db.connect() as c:
            self._configure(c, COMBOS["claude_codex"], False)
            cid = db.upsert_card(c, "review:s3c", "review", "o/r", 8, "commenting", "head",
                                 payload={"title": "t", "author": "a", "review_pipeline": "legacy",
                                          "review_policy": {"profile_type": "code"}})
            db.set_engine(c, cid, engines.AUTO_ENGINE)
            fid = db.upsert_finding(c, cid, "o/r", 8, "head", "o/r#8:a.tsx:rule", "제목",
                                    json.dumps({"problem": "p"}), "src/a.tsx", "1", "medium", "high", "posted")
            c.execute("UPDATE findings SET comment_id=? WHERE id=?", (4242, fid))
            self.assertTrue(db.posted_findings_for_closure(c, "o/r", 8))
            diff = "diff --git a/src/a.tsx b/src/a.tsx\n+x\n"
            with mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "a"}), \
                 mock.patch.object(ghclient, "collect_author_replies", return_value=[]), \
                 mock.patch.object(prdiff, "fetch", return_value=diff), \
                 mock.patch.object(worktree, "make_worktree", return_value="/tmp/wt"), \
                 mock.patch.object(worktree, "remove_worktree"), \
                 mock.patch.object(profiles, "policy_from_card", return_value={"profile_type": "code"}), \
                 mock.patch.object(reviewer, "_run_closure") as run_closure:
                reviewer.refresh_author_decisions(c, db.get_card(c, "review:s3c"))
            run_closure.assert_called_once()
            self.assertIn(run_closure.call_args.args[4], ("claude", "codex"))   # 실제 엔진으로 풀렸다
            self.assertEqual(db.get_meta(c, db.AUTO_RR_STATE), "{}")
            self.assertNotEqual(db.get_meta(c, db.AUTO_STAGE_RR_STATE) or "{}", "{}")

    def test_hybrid_refresh_author_decisions_auto_pool_parses_payload(self):
        """Regression for PR #10519: hybrid refresh_author_decisions with auto engine parses card payload via _json."""
        with db.connect() as c:
            self._configure(c, COMBOS["claude_codex"], False)
            cid = db.upsert_card(
                c, "review:s3h", "review", "o/r", 9, "commenting", "head",
                payload={"title": "t", "author": "a", "review_pipeline": "hybrid", "hybrid_tier": "light",
                         "review_policy": {"profile_type": "code"}},
            )
            db.set_engine(c, cid, engines.AUTO_ENGINE)
            fid = db.upsert_finding(
                c, cid, "o/r", 9, "head", "o/r#9:a.tsx:rule", "제목",
                json.dumps({"problem": "p"}), "src/a.tsx", "1", "medium", "high", "posted",
            )
            c.execute("UPDATE findings SET comment_id=? WHERE id=?", ("https://github.com/o/r/pull/9#issuecomment-1", fid))
            diff = "diff --git a/src/a.tsx b/src/a.tsx\n+x\n"
            with mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "a"}), \
                 mock.patch.object(ghclient, "collect_author_replies", return_value=[]), \
                 mock.patch.object(prdiff, "fetch", return_value=diff), \
                 mock.patch.object(worktree, "make_worktree", return_value="/tmp/wt"), \
                 mock.patch.object(worktree, "remove_worktree"), \
                 mock.patch.object(profiles, "policy_from_card", return_value={"profile_type": "code"}), \
                 mock.patch.object(reviewer, "_run_closure") as run_closure:
                reviewer.refresh_author_decisions(c, db.get_card(c, "review:s3h"))
            run_closure.assert_called_once()
            self.assertIn(run_closure.call_args.args[4], ("claude", "codex"))


class R1TomlQuoteTest(unittest.TestCase):
    """R1: config.toml 의 작은따옴표 · 큰따옴표 문자열을 모두 읽는다(tomllib + 깨진 파일의 줄 단위 폴백)."""

    def _write(self, d, text):
        path = os.path.join(d, "config.toml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_single_double_quoted_and_broken_toml(self):
        cases = (
            ("model = 'gpt-6.2-sol'\nmodel_reasoning_effort = 'medium'\n[profiles.x]\nmodel = 'no'\n",
             {"model": "gpt-6.2-sol", "effort": "medium"}),
            ('model = "gpt-6.2-astra"\nmodel_reasoning_effort = "xhigh"\n',
             {"model": "gpt-6.2-astra", "effort": "xhigh"}),
            # TOML 로 깨진 파일 — 첫 [표] 전의 '…' 도 읽는다
            ("model = 'gpt-6.2-sol'\nmodel_reasoning_effort = 'low'\nbroken = = 1\n[t]\nmodel = 'no'\n",
             {"model": "gpt-6.2-sol", "effort": "low"}),
        )
        with tempfile.TemporaryDirectory() as d:
            for text, want in cases:
                with self.subTest(text=text):
                    self.assertEqual(engines.codex_config_default(self._write(d, text)), want)

    def test_codex_runner_runs_sol_high_for_single_quoted_toml_low(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "model = 'gpt-6.2-sol'\nmodel_reasoning_effort = 'max'\n")
            cap = _ArgvCapture()
            with mock.patch.object(engines, "CODEX_CONFIG", path), \
                 mock.patch.object(codex_runner, "MODEL", None), \
                 mock.patch.object(codex_runner.subprocess, "run", cap):
                codex_runner.run("hi", cwd="/tmp")
                codex_runner.run("hi", cwd="/tmp", effort="")
        for argv in cap.calls:
            self.assertIn('model_reasoning_effort="high"', argv)
            self.assertFalse([a for a in argv if "max" in a], argv)


class R2EffectiveModelGateTest(_DbMixin, unittest.TestCase):
    """R2: 게이트는 spec 글자가 아니라 runner 가 실제로 쓸 모델 · effort 를 검증한다."""

    def test_empty_codex_model_uses_cfg_codex_model(self):
        sol_only = lambda: [{"slug": "gpt-6.2-sol", "efforts": ["high", "xhigh"]}]
        with mock.patch.object(codex_runner, "MODEL", None), \
             mock.patch.dict(config.CFG, {"codex_model": "gpt-6.2-astra"}):
            with self.assertRaises(guidelines.ModelUnavailableError) as ctx:
                guidelines.resolve_slot_model({"engine": "codex", "model": "", "effort": "high"},
                                              codex_models_fn=sol_only)
            self.assertIn("model_not_found:codex:gpt-6.2-astra", ctx.exception.reason)
        with mock.patch.object(codex_runner, "MODEL", "gpt-6.2-astra"):
            with self.assertRaises(guidelines.ModelUnavailableError):
                guidelines.resolve_slot_model({"engine": "codex", "model": "", "effort": "high"},
                                              codex_models_fn=sol_only)

    def test_unsupported_toml_effort_fails_closed_or_is_made_explicit(self):
        with mock.patch.object(codex_runner, "MODEL", None), \
             mock.patch.dict(config.CFG, {"codex_model": None}), \
             mock.patch.object(engines, "codex_config_default",
                               return_value={"model": "gpt-6.2-astra", "effort": "xhigh"}):
            with self.assertRaises(guidelines.ModelUnavailableError) as ctx:
                guidelines.resolve_slot_model({"engine": "codex", "model": "", "effort": ""},
                                              codex_models_fn=lambda: CODEX_LIST)
            self.assertIn("gpt-6.2-astra", ctx.exception.reason)
            resolved = engines.resolve({"codex": {"model": "", "effort": ""}}, "codex")
            self.assertEqual(resolved["effort"], "high")                     # 지원하는 effort 를 명시
            res = guidelines.resolve_slot_model({"engine": "codex", **resolved}, codex_models_fn=lambda: CODEX_LIST)
            self.assertEqual(res["resolved"]["effort"], "high")
            self.assertEqual(engines.runner_opts("codex", "", "")["effort"], "high")

    def test_agy_replay_override_checks_cfg_agy_model(self):
        with mock.patch.object(agy_runner, "MODEL", None), \
             mock.patch.dict(config.CFG, {"agy_model": "gemini-4-carbon-high"}):
            with self.assertRaises(guidelines.ModelUnavailableError) as ctx:
                guidelines.resolve_slot_model({"engine": "claude", "model": "claude-opus-5-5", "effort": "high"},
                                              explicit_engine="agy", agy_models_fn=lambda: [])
            self.assertIn("model_list_unverified:agy:gemini-4-carbon-high", ctx.exception.reason)
            with self.assertRaises(guidelines.ModelUnavailableError) as ctx:
                guidelines.resolve_slot_model({"engine": "agy", "model": "", "effort": ""},
                                              agy_models_fn=lambda: ["gemini-4-neon-high"])
            self.assertIn("model_not_found:agy:gemini-4-carbon-high", ctx.exception.reason)


class R3RequireVerifiedTest(_DbMixin, unittest.TestCase):
    """R3: 고급 슬롯은 require_verified_model 을 싣고, 목록을 확인하지 못하면 모델 이름과 무관하게 보류한다."""

    def test_flag_is_carried_from_every_advanced_path(self):
        with db.connect() as c:
            self._configure(c, COMBOS["all_three"], True)
            for eng in engines.ENGINES:
                with self.subTest(eng=eng):
                    slot = engines.resolve_auto_slot(c, eng, stage="verify", use_advanced=True)
                    self.assertTrue(slot.get("require_verified_model"), slot)
            stage_v = engines.auto_stage_slot(c, "verify", commit_state=False, has_blocking=True)
            self.assertTrue(stage_v.get("require_verified_model"), stage_v)
            audits = [r for t in TIERS
                      for r in engines.auto_reviewers_for_tier(c, self.policy, t, commit_state=False)[1:]]
            self.assertTrue(audits)
            for r in audits:
                self.assertTrue(r.get("require_verified_model"), r)
            base = engines.resolve_auto_slot(c, "claude", stage="verify", use_advanced=False, has_blocking=False)
            self.assertNotIn("require_verified_model", base)

    def test_custom_agy_advanced_model_fails_when_list_unverified(self):
        with db.connect() as c:
            self._configure(c, COMBOS["claude_agy"], True)
            self.assertIsNotNone(engines.save_advanced_models(c, {**ADV_ON, "agy": {
                "enabled": True, "model": "gemini-x-pro", "effort": "high"}}))
            slot = {"slot": "custom-audit", **engines.resolve_auto_slot(c, "agy", stage="verify", use_advanced=True)}
        self.assertEqual(slot["model"], "gemini-x-pro")
        with self.assertRaises(guidelines.ModelUnavailableError) as ctx:
            guidelines.resolve_slot_model(slot, explicit_engine="agy", agy_models_fn=lambda: [])
        self.assertIn("model_list_unverified:agy:gemini-x-pro", ctx.exception.reason)
        ok = guidelines.resolve_slot_model(slot, explicit_engine="agy", agy_models_fn=lambda: ["gemini-x-pro"])
        self.assertEqual(ok["resolved"]["model"], "gemini-x-pro")
        # 같은 모델이라도 기본(Base) 슬롯은 플래그가 없어 이전처럼 통과한다
        base = {"engine": "agy", "model": "gemini-x-pro", "effort": "high"}
        self.assertFalse(guidelines.resolve_slot_model(base, agy_models_fn=lambda: [])["fallback_used"])


class R4LegacyRunnerContractTest(_DbMixin, unittest.TestCase):
    """R4: 이전 카드의 찍힌 값도 run_opts · runner 최종 argv 에서 계약으로 맞춘다."""

    def _card(self, c, key, engine, model, effort):
        cid = db.upsert_card(c, key, "review", "o/r", 1, "reviewing", "h")
        db.set_engine(c, cid, engine)
        db.set_run_opts(c, cid, model, effort)
        return db.get_card(c, key)

    def test_neon_low_card_runs_neon_medium(self):
        with db.connect() as c:
            opts = engines.run_opts(c, self._card(c, "review:r4a", "agy", "gemini-4-neon-low", ""))
        self.assertEqual(opts, {"model": "gemini-4-neon-medium", "effort": ""})
        cap = _ArgvCapture(out='{"lgtm": true}')
        with mock.patch.object(agy_runner.subprocess, "run", cap), \
             mock.patch.object(agy_runner, "EFFORT", "low"), \
             mock.patch.object(agy_runner, "_readonly_settings", return_value="/tmp/s.json"):
            try:
                agy_runner.run("hi", cwd="/tmp/wt", model="gemini-4-neon-low")
            except agy_runner.AgyError:
                pass
        argv = cap.calls[-1]
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-neon-medium")
        self.assertNotIn("gemini-4-neon-low", argv)
        self.assertNotIn("--effort", argv)

    def test_claude_empty_model_max_with_fable_default_runs_high(self):
        with mock.patch.dict(config.CFG, {"claude_model": "claude-fable-5-2"}), \
             mock.patch.object(claude_runner, "MODEL", "claude-fable-5-2"), \
             mock.patch.object(claude_runner, "EFFORT", None):
            with db.connect() as c:
                opts = engines.run_opts(c, self._card(c, "review:r4b", "claude", "", "max"))
            self.assertEqual(opts["effort"], "high")
            cap = _ArgvCapture(out='{"result": "ok"}')
            with mock.patch.object(claude_runner.subprocess, "run", cap):
                claude_runner.run("hi", model=None, effort="max")
                claude_runner.run("hi", model=opts["model"] or None, effort=opts["effort"] or None)
        for argv in cap.calls:
            self.assertEqual(argv[argv.index("--model") + 1], "claude-fable-5-2")
            self.assertEqual(argv[argv.index("--effort") + 1], "high")

    def test_explicit_fable_empty_effort_passes_valid_cfg_effort(self):
        with mock.patch.dict(config.CFG, {"claude_effort": "medium"}), \
             mock.patch.object(claude_runner, "EFFORT", "medium"):
            with db.connect() as c:
                opts = engines.run_opts(c, self._card(c, "review:r4c", "claude", "claude-fable-5-2", ""))
            self.assertEqual(opts, {"model": "claude-fable-5-2", "effort": "medium"})
            cap = _ArgvCapture(out='{"result": "ok"}')
            with mock.patch.object(claude_runner.subprocess, "run", cap):
                claude_runner.run("hi", model=opts["model"], effort=opts["effort"])
                claude_runner.run("hi", model="claude-fable-5-2", effort="")
        for argv in cap.calls:
            self.assertEqual(argv[argv.index("--effort") + 1], "medium")
        # 계약 밖 config 기본(max)이면 허용 effort 로 명시한다
        with mock.patch.object(claude_runner, "EFFORT", "max"):
            cap = _ArgvCapture(out='{"result": "ok"}')
            with mock.patch.object(claude_runner.subprocess, "run", cap):
                claude_runner.run("hi", model="claude-fable-5-2")
            self.assertEqual(cap.calls[-1][cap.calls[-1].index("--effort") + 1], "high")


class R5BlockingVerifyNeonHighTest(_DbMixin, unittest.TestCase):
    """R5: Base agy 모델이 비어도 차단 verify 는 Neon-high 를 확인 목록에서 찾아야 한다."""

    def test_empty_base_model_blocking_verify_requires_verified_neon_high(self):
        with db.connect() as c:
            self._configure(c, COMBOS["claude_agy"], False, defaults={
                **BASE_DEFAULTS, "agy": {"model": "", "effort": ""}})
            slot = engines.resolve_auto_slot(c, "agy", stage="verify", has_blocking=True,
                                             agy_models_fn=lambda: ["gemini-4-neon-medium"])
            self.assertEqual((slot["model"], slot["effort"]), ("gemini-4-neon-high", ""))
            self.assertTrue(slot.get("require_verified_model"))
            for listed, reason in (([], "model_list_unverified:agy:gemini-4-neon-high"),
                                   (["gemini-4-neon-medium"], "model_not_found:agy:gemini-4-neon-high")):
                with self.subTest(listed=listed):
                    with self.assertRaises(guidelines.ModelUnavailableError) as ctx:
                        guidelines.resolve_slot_model(slot, explicit_engine="agy", agy_models_fn=lambda: listed)
                    self.assertIn(reason, ctx.exception.reason)
            ok = guidelines.resolve_slot_model(slot, explicit_engine="agy",
                                               agy_models_fn=lambda: ["gemini-4-neon-high"])
            self.assertEqual(ok["resolved"]["model"], "gemini-4-neon-high")

    def test_s1_custom_non_neon_agy_default_not_overridden_on_blocking_verify(self):
        with mock.patch.dict(config.CFG, {"agy_model": "gemini-x-pro"}), \
             mock.patch.object(agy_runner, "MODEL", "gemini-x-pro"):
            with db.connect() as c:
                self._configure(c, COMBOS["claude_agy"], False, defaults={
                    **BASE_DEFAULTS, "agy": {"model": "", "effort": ""}})
                slot = engines.resolve_auto_slot(c, "agy", stage="verify", has_blocking=True,
                                                 agy_models_fn=lambda: ["gemini-x-pro"])
                self.assertEqual((slot["model"], slot["effort"]), ("", "high"))
                self.assertFalse(slot.get("require_verified_model"))
                ok = guidelines.resolve_slot_model(slot, explicit_engine="agy",
                                                   agy_models_fn=lambda: ["gemini-x-pro"])
                self.assertEqual(ok["resolved"]["model"], "")

    def test_s2_stored_neon_low_lifts_to_neon_medium_on_read_and_rejects_on_strict(self):
        raw = {**BASE_DEFAULTS, "agy": {"model": "gemini-4-neon-low", "effort": ""}}
        self.assertIsNone(engines.normalize_defaults(raw, strict=True))
        got = engines.normalize_defaults(raw, strict=False)
        self.assertEqual(got["agy"], {"model": "gemini-4-neon-medium", "effort": ""})

    def test_r3_m2_agy_suffix_default_blocking_verify_clears_effort_and_verifies_neon_xhigh(self):
        for agy_def, expect_req_ver in (("gemini-4-carbon-high", False), ("gemini-4-neon-xhigh", True)):
            with self.subTest(agy_def=agy_def):
                with mock.patch.dict(config.CFG, {"agy_model": agy_def}), \
                     mock.patch.object(agy_runner, "MODEL", agy_def):
                    with db.connect() as c:
                        self._configure(c, COMBOS["claude_agy"], False, defaults={
                            **BASE_DEFAULTS, "agy": {"model": "", "effort": ""}})
                        slot = engines.resolve_auto_slot(c, "agy", stage="verify", has_blocking=True,
                                                         agy_models_fn=lambda: [agy_def])
                        self.assertEqual((slot["model"], slot["effort"]), ("", ""))
                        self.assertEqual(bool(slot.get("require_verified_model")), expect_req_ver)
                        ok = guidelines.resolve_slot_model(slot, explicit_engine="agy",
                                                           agy_models_fn=lambda: [agy_def])
                        self.assertEqual(ok["resolved"], {"engine": "agy", "model": "", "effort": ""})
                        if expect_req_ver:
                            with self.assertRaises(guidelines.ModelUnavailableError):
                                guidelines.resolve_slot_model(slot, explicit_engine="agy", agy_models_fn=lambda: [])


class R3CodexHomeAndDashboardPriorityTest(unittest.TestCase):
    """R3 M1 & SF1: 실제 CODEX_HOME env 와 dashboard 선택기 우선순위 일치 검증."""

    def test_r3_m1_codex_home_env_honored_for_sol_medium_contract(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "config.toml"), "w", encoding="utf-8") as f:
                f.write('model = "gpt-6.2-sol"\nmodel_reasoning_effort = "medium"\n')
            with open(os.path.join(td, "models_cache.json"), "w", encoding="utf-8") as f:
                json.dump({"models": [{"slug": "gpt-6.2-sol", "visibility": "list", "priority": 1,
                                       "supported_reasoning_levels": [{"effort": "high"}]}]}, f)
            with mock.patch.object(engines, "CODEX_CONFIG", engines._DEFAULT_CODEX_CONFIG), \
                 mock.patch.object(engines, "CODEX_MODELS_CACHE", engines._DEFAULT_CODEX_MODELS_CACHE), \
                 mock.patch.object(config, "subprocess_env", return_value={"CODEX_HOME": td}), \
                 mock.patch.object(codex_runner, "MODEL", None), \
                 mock.patch.dict(config.CFG, {"codex_model": None}):
                self.assertEqual(engines.codex_config_default(), {"model": "gpt-6.2-sol", "effort": "medium"})
                self.assertEqual([m["slug"] for m in engines.codex_models()], ["gpt-6.2-sol"])
                res = engines.resolve({"codex": {"model": "", "effort": ""}}, "codex")
                self.assertEqual(res, {"model": "gpt-6.2-sol", "effort": "high"})

    def test_r3_sf1_dashboard_codex_config_matches_resolve_priority(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_p = os.path.join(td, "config.toml")
            with open(cfg_p, "w", encoding="utf-8") as f:
                f.write('model = "gpt-6.2-sol"\nmodel_reasoning_effort = "medium"\n')
            with mock.patch.dict(config.CFG, {"db_path": os.path.join(td, "t.sqlite"), "codex_model": "gpt-6.2-astra"}), \
                 mock.patch.object(engines, "CODEX_CONFIG", cfg_p), \
                 mock.patch.object(engines, "codex_models", return_value=CODEX_LIST), \
                 mock.patch.object(engines, "agy_models", return_value=list(AGY_LIST)), \
                 mock.patch.object(codex_runner, "MODEL", "gpt-6.2-astra"):
                db.init()
                rd = dashboard.build_review_defaults()
                self.assertEqual(rd["options"]["codex"]["config"]["model"], "gpt-6.2-sol")


class SR1CodexDefaultOptionTest(_DbMixin, unittest.TestCase):
    def test_options_expose_runner_fallback_codex_model(self):
        with mock.patch.object(codex_runner, "MODEL", None), \
             mock.patch.dict(config.CFG, {"codex_model": "gpt-6.2-sol"}), \
             mock.patch.object(engines, "codex_config_default", return_value={"model": "", "effort": "medium"}), \
             mock.patch.object(engines, "codex_models", return_value=[]):
            rd = dashboard.build_review_defaults()
        self.assertEqual(rd["options"]["codex"]["config"], {"model": "gpt-6.2-sol", "effort": "medium"})


class SR3DatabaseBusyTest(_DbMixin, unittest.TestCase):
    """S-R3: 다른 연결이 쓰기 잠금을 쥐고 있으면 저장은 재시도 가능한 503 으로 끝나고 데이터는 그대로다."""

    def setUp(self):
        super().setUp()
        import contextlib
        import sqlite3

        @contextlib.contextmanager
        def short_connect():
            conn = sqlite3.connect(config.path(config.CFG["db_path"]), timeout=0.05, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=50")
            try:
                yield conn
            finally:
                conn.close()

        self.blocker = sqlite3.connect(config.path(config.CFG["db_path"]), isolation_level=None)
        self.addCleanup(self.blocker.close)
        p = mock.patch.object(db, "connect", short_connect)
        p.start()
        self.addCleanup(p.stop)

    def test_locked_db_returns_retryable_503_and_keeps_data(self):
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        with db.connect() as c:
            before = engines.review_defaults(c)
        req = {**BASE_DEFAULTS, "engine": "claude"}
        self.blocker.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(dashboard.DatabaseBusy):
                dashboard.do_review_defaults(req)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            http_req = urllib.request.Request(
                f"http://127.0.0.1:{srv.server_address[1]}/api/review-defaults",
                data=json.dumps(req).encode(), method="POST",
                headers={"Content-Type": "application/json", "X-Lookout-Action": "1"})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(http_req, timeout=10)
            with ctx.exception as resp:
                self.assertEqual(resp.code, 503)
                self.assertEqual(json.loads(resp.read()),
                                 {"ok": False, "error": "database_locked", "retryable": True})
        finally:
            self.blocker.execute("ROLLBACK")
        with db.connect() as c:
            self.assertEqual(engines.review_defaults(c), before)
        self.assertTrue(dashboard.do_review_defaults(req))           # 잠금이 풀리면 재시도는 성공


def _js_fn(html: str, name: str) -> str:
    i = html.index(f"function {name}(")
    j, depth = html.index("{", i), 0
    for k in range(j, len(html)):
        if html[k] == "{":
            depth += 1
        elif html[k] == "}":
            depth -= 1
            if depth == 0:
                return html[i:k + 1]
    raise AssertionError(name)


class UiContractJsTest(_DbMixin, unittest.TestCase):
    """대시보드 effort 선택기를 Node 에서 실제 함수로 돌린다(M1 · M2 UI, S4 recap, N1 직접 입력)."""

    FNS = ("esc", "escA", "rdCodexEfforts", "rdEfforts", "rdCodexSlug", "rdRunModel", "rdContract", "rdAgyFamily", "rdAgyOk",
           "rdAgySuffix", "rdClampEffort", "rdEffortOpts", "rdEffSel", "rdTyped", "rcsTyped", "rdAdvEfforts",
           "rdAdvEffSel", "rdAdvFix", "rdAdvTyped", "rdAdvAgyOk", "rdAdvModelOpts")

    def test_effort_pickers_follow_model_contract_and_update_on_typing(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        rd = dashboard.build_review_defaults()
        src = "\n".join(_js_fn(dashboard.HTML, n) for n in self.FNS)
        script = """
const RD_AGY_SUFFIX=/-(low|medium|high|xhigh|max)$/;
let RD=%s, RD_DRAFT=null, RCS_DRAFT=null;
const els={};
const document={getElementById:id=>els[id]||(els[id]={innerHTML:'',disabled:false,classList:{toggle(){}}})};
function rdNow(){return ''} function rdDirty(){return true} function rcsDirty(){return true}
%s
const vals=o=>o.map(x=>x[0]);
const out={};
out.sol=vals(rdEffortOpts('codex','gpt-6.2-sol',true));
out.solRecap=vals(rdEffortOpts('codex','gpt-6.2-sol',true));
out.fable=vals(rdEffortOpts('claude','claude-fable-5-2',true));
out.opus=vals(rdEffortOpts('claude','claude-opus-5-5',true));
out.unguarded=vals(rdEffortOpts('codex','gpt-6.2-sol',false));
RCS_DRAFT={codex:{model:'gpt-6.2-astra',effort:'max'}};
rcsTyped('codex','gpt-6.2-sol'); out.rcsEffort=RCS_DRAFT.codex.effort; out.rcsSel=els['rcseff-codex'].innerHTML;
RD_DRAFT={agy:{model:'gemini-4-carbon-high',effort:''},advanced:{agy:{enabled:true,model:'gemini-4-carbon-high',effort:''}}};
rdTyped('agy','my-agy'); out.baseCustom=els['rdeff-agy'].innerHTML;
rdTyped('agy','gemini-4-neon-high'); out.baseSuffix=els['rdeff-agy'].innerHTML;
rdAdvTyped('agy','my-agy'); out.advCustom=els['rdadveff-agy'].innerHTML;
rdAdvTyped('agy','gemini-4-carbon-medium'); out.advSuffix=els['rdadveff-agy'].innerHTML;
RD.options.agy.models=['gemini-4-carbon-ultra','gemini-4-carbon-xhigh','gemini-4-carbon-low',
  'gemini-4-carbon-medium','gemini-4-neon-high','gemini-4-neon-low','my-agy','my-agy-low'];
out.advAgy=vals(rdAdvModelOpts('agy',''));
process.stdout.write(JSON.stringify(out));
""" % (json.dumps(rd), src)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "ui.js")
        with open(path, "w", encoding="utf-8") as f:
            f.write(script)
        r = subprocess.run([node, path], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr[:2000])
        out = json.loads(r.stdout)
        self.assertEqual(out["sol"], ["", "low", "medium", "high", "xhigh"])
        self.assertEqual(out["fable"], ["", "low", "medium", "high", "xhigh"])
        self.assertEqual(out["opus"], ["", "low", "medium", "high", "xhigh"])
        self.assertIn("low", out["unguarded"])
        self.assertEqual(out["rcsEffort"], "high")                       # S4: recap 도 Sol/max 를 남기지 않는다
        self.assertNotIn('value="max"', out["rcsSel"])
        self.assertIn('value="low"', out["rcsSel"])
        self.assertIn("onchange=", out["baseCustom"])                     # N1: 접미사 없는 직접 입력 → 활성
        self.assertIn("disabled", out["baseSuffix"])                       # N1: 접미사 모델 → 비활성
        self.assertIn("onchange=", out["advCustom"])
        self.assertIn("disabled", out["advSuffix"])
        # S-R2: 알려진 계열의 계약 밖 접미사(carbon-ultra · xhigh, neon-low, my-agy-low)는 고급 Agy 드롭다운에 없다 (carbon-low 는 허용)
        for bad in ("gemini-4-carbon-ultra", "gemini-4-carbon-xhigh",
                    "gemini-4-neon-low", "my-agy-low"):
            self.assertNotIn(bad, out["advAgy"])
        for good in ("gemini-4-carbon-high", "gemini-4-carbon-medium", "gemini-4-carbon-low", "gemini-4-neon-high", "gemini-4-neon-xhigh", "my-agy"):
            self.assertIn(good, out["advAgy"])


class ThreeAxisModelTest(_DbMixin, unittest.TestCase):
    """3축(표준 · 심층 · 고급): 단일 선택과 Auto 3단 라우팅 검증."""

    def test_three_axis_auto_routing_and_single_selection(self):
        defaults_3 = {**BASE_DEFAULTS, "claude": {"model": "claude-opus-5-5", "effort": "medium"}}
        deep_3 = {
            "claude": {"enabled": True, "model": "claude-opus-5-5", "effort": "high"},
            "codex": {"enabled": True, "model": "gpt-6.2-sol", "effort": "xhigh"},
            "agy": {"enabled": True, "model": "gemini-4-neon-high", "effort": ""},
        }
        adv_3 = {
            "claude": {"enabled": True, "model": "claude-fable-5-2", "effort": "low"},
            "codex": {"enabled": True, "model": "gpt-6.2-astra", "effort": "medium"},
            "agy": {"enabled": True, "model": "gemini-4-carbon-low", "effort": ""},
        }
        self.assertTrue(dashboard.do_review_defaults({
            **defaults_3, "pool": _pool(COMBOS["claude_only"]), "deep": deep_3, "advanced": adv_3,
        }))
        built = dashboard.build_review_defaults()
        self.assertEqual(built["resolved_deep"]["claude"], {"enabled": True, "model": "claude-opus-5-5", "effort": "high"})
        self.assertEqual(built["resolved_advanced"]["claude"], {"enabled": True, "model": "claude-fable-5-2", "effort": "low"})

        with db.connect() as c:
            # 1. Auto 3단 라우팅: standard -> 표준(opus medium), deep_single -> 심층(opus high), audit/verify -> 고급(fable low)
            std = engines.resolve_auto_slot(c, "claude", tier="standard")
            deep_slot = engines.resolve_auto_slot(c, "claude", tier="deep_single")
            audit_slot = engines.resolve_auto_slot(c, "claude", role="audit", use_advanced=True)
            ver_slot = engines.resolve_auto_slot(c, "claude", stage="verify", use_advanced=True, has_blocking=False)
            self.assertEqual((std["model"], std["effort"]), ("claude-opus-5-5", "medium"))
            self.assertEqual((deep_slot["model"], deep_slot["effort"]), ("claude-opus-5-5", "high"))
            self.assertEqual((audit_slot["model"], audit_slot["effort"]), ("claude-fable-5-2", "low"))
            self.assertEqual((ver_slot["model"], ver_slot["effort"]), ("claude-fable-5-2", "low"))

            # 2. 단일 모델 3축 선택(base / deep / advanced)
            for tier_key, want in (("base", ("claude-opus-5-5", "medium")),
                                   ("deep", ("claude-opus-5-5", "high")),
                                   ("advanced", ("claude-fable-5-2", "low"))):
                cid = db.upsert_card(c, f"three-{tier_key}", "review", "o/r", 1, status="intake",
                                     head_sha="a" * 40, payload={"review_mode": "single", "single_model_tier": tier_key})
                db.set_engine(c, cid, "claude")
                card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
                stamped = engines.stamp(c, card)
                self.assertEqual((stamped["model"], stamped["effort"]), want)

    def test_disabled_deep_tier_fails_closed_in_stamp_and_dashboard(self):
        with db.connect() as c:
            self._configure(c, COMBOS["claude_only"], adv_on=False)
            cid = db.upsert_card(c, "deep-off", "review", "o/r", 1, status="triage",
                                 head_sha="a" * 40, payload={"review_mode": "single", "single_model_tier": "deep"})
            db.set_engine(c, cid, "claude")
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            with self.assertRaises(guidelines.ModelUnavailableError):
                engines.stamp(c, card)
        with mock.patch.object(engines, "is_review_mode_ready", return_value=True), \
                mock.patch.object(dashboard, "kick_tick"):
            self.assertFalse(dashboard.do_action("start", cid, "claude", model_tier="deep"))


class LightModelAndCooldownTest(_DbMixin, unittest.TestCase):
    """엔진별 경량 모델 + 보조 작업 단계 SWRR + 쿼터 쿨다운 자동 우회 검증."""

    def test_light_model_config_and_routing(self):
        light_cfg = {
            "claude": {"enabled": True, "model": "claude-sonnet-5-5", "effort": "medium"},
            "codex": {"enabled": True, "model": "gpt-6.2-sol", "effort": "high"},
            "agy": {"enabled": True, "model": "gemini-4-neon-medium", "effort": ""},
        }
        self.assertTrue(dashboard.do_review_defaults({
            **BASE_DEFAULTS, "pool": _pool(COMBOS["all_three"]), "light": light_cfg,
        }))
        built = dashboard.build_review_defaults()
        self.assertEqual(built["resolved_light"]["claude"], {"enabled": True, "model": "claude-sonnet-5-5", "effort": "medium"})
        self.assertEqual(built["resolved_light"]["agy"], {"enabled": True, "model": "gemini-4-neon-medium", "effort": ""})
        # gpt-6.2-sol low · claude-opus-5-5 low 는 경량 설정으로 정상 저장 가능
        ok_low_light = {
            **light_cfg,
            "claude": {"enabled": True, "model": "claude-opus-5-5", "effort": "low"},
            "codex": {"enabled": True, "model": "gpt-6.2-sol", "effort": "low"},
        }
        self.assertTrue(dashboard.do_review_defaults({
            **BASE_DEFAULTS, "pool": _pool(COMBOS["all_three"]), "light": ok_low_light,
        }))
        # 원상복구 후 계약 위반(codex gpt-6.2-sol max)은 원자적으로 거부
        self.assertTrue(dashboard.do_review_defaults({
            **BASE_DEFAULTS, "pool": _pool(COMBOS["all_three"]), "light": light_cfg,
        }))
        bad_light = {**light_cfg, "codex": {"enabled": True, "model": "gpt-6.2-sol", "effort": "max"}}
        self.assertFalse(dashboard.do_review_defaults({
            **BASE_DEFAULTS, "pool": _pool(COMBOS["all_three"]), "light": bad_light,
        }))

        with db.connect() as c:
            for kw in ({"tier": "light"}, {"stage": "review_lens"}, {"stage": "relax_infer"}, {"stage": "comment_digest"}):
                slot = engines.resolve_auto_slot(c, "claude", **kw)
                self.assertEqual((slot["model"], slot["effort"]), ("claude-sonnet-5-5", "medium"), kw)
                self.assertTrue(slot.get("require_verified_model"))

    def test_quota_cooldown_parse_and_failover(self):
        t0 = 1_800_000_000.0
        with db.connect() as c:
            self._configure(c, COMBOS["claude_codex"], adv_on=False)
            entry = engines.mark_engine_cooldown(c, "claude", "Claude usage limit reached. Try again in 15 minutes.", now=t0)
            self.assertIsNotNone(entry)
            self.assertEqual(entry["remaining_seconds"], 900)
            self.assertIn("claude", engines.active_cooldowns(c, now=t0 + 100))
            self.assertNotIn("claude", engines.active_cooldowns(c, now=t0 + 901))
            # 비-재시도 문맥 숫자("5h window", "1m")는 오파싱하지 않고 기본 쿨다운으로 폴백
            self.assertEqual(
                engines._parse_quota_cooldown_seconds("Usage limit reached (5h window, 1000 tokens / 1m)"),
                engines.DEFAULT_QUOTA_COOLDOWN_SEC,
            )
            self.assertEqual(
                engines._parse_quota_cooldown_seconds("Rate limit exceeded, please retry after 1h 30m."),
                5400,
            )

            # 현재 시각 기준 claude 쿨다운 등록 → codex로 자동 우회
            engines.mark_engine_cooldown(c, "claude", "rate limit exceeded", seconds=1800)
            picks = [engines.pick_auto_engine(c, commit_state=True) for _ in range(5)]
            self.assertEqual(picks, ["codex"] * 5)
            stage_slot = engines.auto_stage_slot(c, "comment_digest", commit_state=True)
            self.assertEqual(stage_slot["engine"], "codex")

            # 모든 등록 엔진이 쿨다운이면 안전 폴백으로 None 대신 후보 반환
            engines.mark_engine_cooldown(c, "codex", "You've hit your usage limit", seconds=1800)
            fallback_eng = engines.pick_auto_engine(c, commit_state=False)
            self.assertIn(fallback_eng, ("claude", "codex"))

            # 해제하면 정상 복귀
            engines.clear_engine_cooldown(c)
            self.assertEqual(engines.active_cooldowns(c), {})

    def test_requeue_quota_marks_cooldown_and_dashboard_exposes_it(self):
        with db.connect() as c:
            self._configure(c, COMBOS["claude_codex"], adv_on=False)
            cid = db.upsert_card(c, "quota-cd", "review", "o/r", 12, status="reviewing", head_sha="a" * 40)
            db.set_engine(c, cid, "claude")
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            with mock.patch.object(tick.notify, "send"):
                tick._requeue_quota(c, card, "review", "Claude usage limit reached. Try again in 20 minutes.")
            cds = engines.active_cooldowns(c)
            self.assertIn("claude", cds)
            self.assertGreater(cds["claude"]["remaining_seconds"], 1000)
        built = dashboard.build_review_defaults()
        self.assertIn("claude", built["cooldowns"])

    def test_comment_digest_uses_stage_swrr_and_skips_cooldown(self):
        with db.connect() as c:
            self._configure(c, COMBOS["claude_codex"], adv_on=False)
            cid = db.upsert_card(c, "digest-swrr", "review", "o/r", 33, status="triage", head_sha="b" * 40)
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            picked = []
            for _ in range(6):
                res = comment_digest._resolve_engine_slot(c, card, requested_engine="")
                self.assertIsNotNone(res)
                picked.append(res[0])
            # claude(3) + codex(6) 비율대로 두 엔진 모두 사용되며 1차 리뷰 SWRR은 건드리지 않음
            self.assertIn("claude", picked)
            self.assertIn("codex", picked)
            self.assertEqual(db.get_meta(c, db.AUTO_RR_STATE), "{}")
            self.assertNotEqual(db.get_meta(c, db.AUTO_STAGE_RR_STATE) or "{}", "{}")

            # codex 쿨다운 등록 시 자동으로 claude로 우회
            engines.mark_engine_cooldown(c, "codex", "usage limit", seconds=1800)
            after_cd = [comment_digest._resolve_engine_slot(c, card, requested_engine="")[0] for _ in range(4)]
            self.assertEqual(after_cd, ["claude"] * 4)


if __name__ == "__main__":
    unittest.main()
