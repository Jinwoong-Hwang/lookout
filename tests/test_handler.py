import os
import tempfile
import time
import unittest

from src import config, guidelines, handler, prdiff


AUTH_DIFF = (
    "diff --git a/src/auth/session.ts b/src/auth/session.ts\n"
    "--- a/src/auth/session.ts\n"
    "+++ b/src/auth/session.ts\n"
    "@@ -10,2 +10,5 @@\n"
    " export function check() {\n"
    "+  const token = refreshToken();\n"
    "+  if (!token) return null;\n"
    "+  return token;\n"
    " }\n"
)

LOCALE_DIFF = (
    "diff --git a/packages/app/locale/ko/common.json b/packages/app/locale/ko/common.json\n"
    "--- a/packages/app/locale/ko/common.json\n"
    "+++ b/packages/app/locale/ko/common.json\n"
    "@@ -1,2 +1,3 @@\n"
    " {\n"
    '+  "email": "cs@zigbang.com"\n'
    " }\n"
)


def _avail_all():
    return {"claude": {"ready": True}, "codex": {"ready": True}, "agy": {"ready": False}}


def _codex_models():
    return [{"slug": "gpt-6.2-sol", "efforts": ["low", "medium", "high"]}]


def _diff_chunk(path, text):
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1 @@\n+{text}\n"


class HandlerTest(unittest.TestCase):
    def setUp(self):
        self.policy = guidelines.load_policy()
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_reviews = config.CFG.get("reviews_dir")
        config.CFG["reviews_dir"] = os.path.join(self.tmp.name, "reviews")

    def tearDown(self):
        if self.orig_reviews is None:
            config.CFG.pop("reviews_dir", None)
        else:
            config.CFG["reviews_dir"] = self.orig_reviews
        self.tmp.cleanup()

    def _plan(self, diff, **kw):
        defaults = dict(
            repo="zigbang/ceo-client",
            pr_number=200,
            title="feat: auth update",
            author="lovejaco",
            base_ref="main",
            head_ref="feat/auth",
            head_sha="a" * 40,
            raw_diff=diff,
            availability_fn=_avail_all,
            codex_models_fn=_codex_models,
        )
        defaults.update(kw)
        return handler.plan_review(self.policy, **defaults)

    def test_omitted_documentation_and_runtime_files_gate_approval(self):
        code = _diff_chunk("src/core.py", "value = 1")
        self.policy["budgets"]["max_diff_chars"] = len(code)
        for path, required in (
            ("docs/runtime.ts", True),
            ("docs/scripts/deploy.sh", True),
            ("packages/core/docs/runtime.ts", True),
            ("guidelines/readme.ko.md", True),
            ("plugins/review/readme.md", False),
            ("plugins/review/README.ko.md", False),
            ("packages/core/docs/guide/intro.md", False),
            ("packages/core/docs/intro.md", False),
        ):
            with self.subTest(path=path):
                plan, _ = self._plan(code + _diff_chunk(path, "x" * 900), title="update core")
                self.assertEqual(plan["included_files"], ["src/core.py"])
                self.assertEqual(plan["partial_review"], required)
                self.assertEqual(plan["pending_after"], [path] if required else [])
                self.assertEqual(plan["omitted_test_doc_files"], [] if required else [path])

    def test_docs_only_pr_still_requires_omitted_localized_readme(self):
        first = _diff_chunk("README.md", "intro")
        path = "plugins/review/readme.ko.md"
        self.policy["budgets"]["max_diff_chars"] = len(first)
        plan, _ = self._plan(first + _diff_chunk(path, "x" * 900), title="update docs")
        self.assertTrue(plan["partial_review"])
        self.assertIn(path, plan["pending_after"])
        self.assertEqual(plan["omitted_test_doc_files"], [])

    def test_required_files_precede_tests_and_optional_readme_does_not_hold_approval(self):
        code = _diff_chunk("src/core.py", "value = 1")
        instruction = _diff_chunk("AGENTS.md", "Review changed files")
        linked = _diff_chunk("tests/test_core.py", "assert value == 1")
        other = _diff_chunk("tests/test_other.py", "assert ok")
        readme = _diff_chunk("plugins/review/README.md", "x" * 900)
        self.policy["budgets"]["max_diff_chars"] = len(code + instruction + linked)
        plan, _ = self._plan(readme + other + linked + instruction + code, title="update core")
        self.assertCountEqual(plan["included_files"], ["src/core.py", "AGENTS.md", "tests/test_core.py"])
        self.assertCountEqual(plan["omitted_test_doc_files"], ["plugins/review/README.md", "tests/test_other.py"])
        self.assertFalse(plan["partial_review"])
        self.assertEqual(plan["pending_after"], [])
        plan, _ = self._plan(code + _diff_chunk("AGENTS.md", "x" * 900), title="update core")
        self.assertTrue(plan["partial_review"])
        self.assertEqual(plan["pending_after"], ["AGENTS.md"])

    def test_code_precedes_larger_locale_when_budget_fits_one(self):
        code = _diff_chunk("src/core.py", "value = 1")
        path = "locales/ko/strings.json"
        rows = [f'"k{i}": "{"v" * 80}",' for i in range(8)]
        locale = (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1,{len(rows)} @@\n"
                  + "".join(f"+{row}\n" for row in rows))
        self.policy["budgets"]["max_diff_chars"] = len(locale)
        plan, _ = self._plan(locale + code, title="update core")
        self.assertEqual(plan["included_files"], ["src/core.py"])
        self.assertEqual(plan["pending_after"], [path])

    def test_oversize_documentation_svg_does_not_hold_approval(self):
        code = _diff_chunk("src/core.py", "value = 1")
        self.policy["budgets"]["max_diff_chars"] = len(code)
        plan, _ = self._plan(code + _diff_chunk("docs/architecture.svg", "<svg>" + "x" * 900), title="update core")
        self.assertEqual(plan["included_files"], ["src/core.py"])
        self.assertFalse(plan["partial_review"])
        self.assertEqual(plan["pending_after"], [])
        self.assertEqual(plan["omitted_test_doc_files"], ["docs/architecture.svg"])

    def test_light_pr_has_zero_handler_llm_calls_and_single_sonnet_slot(self):
        plan, prompts = self._plan(LOCALE_DIFF, title="copy: update email")
        self.assertEqual(plan["tier"], "light")
        self.assertEqual(plan["handler_plan_llm_calls"], 0)
        self.assertEqual(len(plan["reviewers"]), 1)
        self.assertEqual(plan["reviewers"][0]["resolved"], {
            "engine": "claude", "model": "claude-sonnet-5-5", "effort": "low",
        })
        self.assertIn("primary", prompts)

        syn = handler.synthesize_review(
            self.policy, plan, {"primary": {"lgtm": True, "findings": []}},
            raw_diff=LOCALE_DIFF,
        )
        self.assertEqual(syn["handler_merge_llm_calls"], 0)
        self.assertEqual(syn["findings"], [])

    def test_pure_rebase_followup_skips_new_exploration(self):
        hashes = prdiff.file_diff_hashes(AUTH_DIFF)
        plan, prompts = self._plan(AUTH_DIFF, previous_file_hashes=hashes)
        self.assertTrue(plan["is_followup_turn"])
        self.assertTrue(plan["skip_new_exploration"])
        self.assertEqual(plan["reviewers"], [])
        self.assertEqual(prompts, {})

    def test_parallel_slots_isolated_worktrees_quota_error_and_cache_reuse(self):
        plan, prompts = self._plan(AUTH_DIFF)
        self.assertEqual(plan["tier"], "multi_agent")
        self.assertEqual(len(plan["reviewers"]), 2)

        created_wts = {}
        removed_wts = []
        active_wts = set()
        llm_calls = []

        def fake_mk(repo, pr, head, eng, *, attempt_id="", slot=""):
            wt = os.path.join(self.tmp.name, f"wt_{attempt_id}_{slot}")
            os.makedirs(wt, exist_ok=True)
            created_wts[slot] = wt
            active_wts.add(wt)
            return wt

        def fake_rm(repo, wt):
            removed_wts.append(wt)
            active_wts.discard(wt)

        # First attempt: primary succeeds (slower), adversarial fails with quota error (faster)
        def fake_llm_fail(prompt, *, engine, cwd, add_dir, model, effort):
            llm_calls.append((engine, cwd))
            if engine == "claude":
                raise RuntimeError("Claude usage limit reached")
            time.sleep(0.05)
            # Ensure sibling failure/cleanup did NOT delete primary's cwd
            self.assertIn(cwd, active_wts)
            return {"lgtm": False, "findings": []}

        with self.assertRaises(handler.SlotExecutionError) as ctx:
            handler.run_review_slots(
                plan, prompts,
                attempt_id="att_1", seq=1,
                make_worktree_fn=fake_mk, remove_worktree_fn=fake_rm,
                run_json_fn=fake_llm_fail,
            )
        self.assertTrue(ctx.exception.is_quota)
        self.assertEqual(ctx.exception.engine, "claude")
        self.assertEqual(len(set(created_wts.values())), 2)
        self.assertEqual(active_wts, set())  # both cleaned up

        # Second attempt (retry): primary MUST be reused from cache -> only claude is called!
        retry_calls = []

        def fake_llm_retry(prompt, *, engine, cwd, add_dir, model, effort):
            retry_calls.append(engine)
            return {"lgtm": True, "findings": []}

        outputs = handler.run_review_slots(
            plan, prompts,
            attempt_id="att_1", seq=1,
            make_worktree_fn=fake_mk, remove_worktree_fn=fake_rm,
            run_json_fn=fake_llm_retry,
        )
        self.assertEqual(retry_calls, ["claude"])
        self.assertEqual(set(outputs.keys()), {"primary", "adversarial"})

    def test_code_demotion_rules_r1_to_r5(self):
        plan, _ = self._plan(
            AUTH_DIFF,
            approval_state={"other_approved": True, "approved_head_sha": "old"},
        )
        valid_base = {
            "file": "src/auth/session.ts",
            "line": "11",
            "severity": "high",
            "confidence": "high",
            "evidence_level": "code_verified",
            "unverified_assumptions": [],
            "exit_criteria": "토큰 null 가드 추가 및 단위 테스트 확인",
            "title": "t",
            "evidence": "const token = refreshToken();",
            "problem": "input X -> null deref",
            "fix": "guard",
        }
        findings = [
            {**valid_base, "rule": "r1-missing"},  # R1 missing label
            {**valid_base, "rule": "r2-no-ev", "blocking_level": "blocking", "evidence": ""},  # R2
            {**valid_base, "rule": "r3-outside", "blocking_level": "blocking", "line": "999"},  # R3
            {**valid_base, "rule": "r4-med-conf", "blocking_level": "blocking", "confidence": "medium"},  # R4
            {**valid_base, "rule": "r5-approved", "blocking_level": "blocking"},  # R5 after approval
        ]
        policy_r5 = {**self.policy, "budgets": {**self.policy["budgets"], "max_findings": 8, "max_non_blocking_findings": 5}}
        syn = handler.synthesize_review(
            policy_r5, plan, {"primary": {"findings": findings}, "adversarial": {"findings": []}},
            raw_diff=AUTH_DIFF,
            post_approval_changed_files=set(),  # file not changed after approval
        )
        by_rule = {f["rule"]: f["blocking_level"] for f in syn["findings"]}
        for r in ("r1-missing", "r2-no-ev", "r3-outside", "r4-med-conf", "r5-approved"):
            self.assertEqual(by_rule[r], "non_blocking")

        reasons_flat = [rsn for d in syn["demotions"] for rsn in d["reasons"]]
        self.assertIn("R1_missing_or_unknown_label", reasons_flat)
        self.assertIn("R2_missing_evidence_or_location", reasons_flat)
        self.assertIn("R3_outside_diff_hunk", reasons_flat)
        self.assertIn("R4_non_high_confidence", reasons_flat)
        self.assertIn("R5_after_valid_approval", reasons_flat)

        # Without valid approval, valid finding stays blocking
        plan_no_app, _ = self._plan(AUTH_DIFF)
        syn_ok = handler.synthesize_review(
            self.policy, plan_no_app,
            {"primary": {"findings": [{**valid_base, "rule": "real-bug", "blocking_level": "blocking"}]},
             "adversarial": {"findings": []}},
            raw_diff=AUTH_DIFF,
        )
        self.assertEqual(syn_ok["findings"][0]["blocking_level"], "blocking")
        self.assertEqual(syn_ok["counts"]["blocking"], 1)

    def test_closed_by_decision_blocks_reemission_even_with_rewording(self):
        plan, _ = self._plan(AUTH_DIFF)
        hashes = prdiff.file_diff_hashes(AUTH_DIFF)
        existing = [{
            "fp": "zigbang/ceo-client#200:src/auth/session.ts:old-rule",
            "file": "src/auth/session.ts",
            "status": "dismissed",
        }]
        reemitted = {
            "file": "src/auth/session.ts",
            "line": "12",
            "rule": "old-rule",
            "blocking_level": "blocking",
            "severity": "high",
            "confidence": "high",
            "title": "완전히 다르게 쓴 제목",
            "evidence": "if (!token) return null;",
            "problem": "다르게 서술한 문제",
            "fix": "fix",
        }
        syn = handler.synthesize_review(
            self.policy, plan,
            {"primary": {"findings": [reemitted]}, "adversarial": {"findings": []}},
            raw_diff=AUTH_DIFF,
            existing_findings=existing,
            previous_file_hashes=hashes,
        )
        self.assertEqual(syn["findings"], [])
        self.assertEqual(syn["rejected"][0]["reason"], "closed_by_decision")

    def test_closed_decision_outside_both_diffs_requires_previous_snapshot(self):
        plan, _ = self._plan(AUTH_DIFF)
        path = "src/auth/caller.ts"
        existing = [{
            "fp": f"zigbang/ceo-client#200:{path}:old-rule",
            "file": path,
            "status": "dismissed",
        }]
        outputs = {"primary": {"findings": [{
            "file": path, "line": "12", "rule": "old-rule", "title": "caller finding",
            "blocking_level": "blocking", "severity": "high", "confidence": "high",
        }]}}
        hashes = prdiff.file_diff_hashes(AUTH_DIFF)
        cases = (
            (hashes, True),
            ({}, False),
            ({**hashes, path: "previous caller patch"}, False),
        )
        for previous, protected in cases:
            with self.subTest(previous=previous):
                syn = handler.synthesize_review(
                    self.policy, plan, outputs, raw_diff=AUTH_DIFF,
                    existing_findings=existing, previous_file_hashes=previous,
                )
                self.assertEqual(
                    [r["reason"] for r in syn["rejected"] if r["reason"] == "closed_by_decision"],
                    ["closed_by_decision"] if protected else [],
                )
                self.assertEqual(len(syn["findings"]), 0 if protected else 1)

    def test_multi_slot_merge_llm_called_only_on_overlap_and_never_upgrades_level(self):
        plan, _ = self._plan(AUTH_DIFF)
        f_primary = {
            "file": "src/auth/session.ts", "line": "11", "rule": "null-token",
            "blocking_level": "non_blocking", "severity": "medium", "confidence": "high",
            "title": "primary", "evidence": "refreshToken()", "problem": "p", "fix": "f",
        }
        f_adv = {
            "file": "src/auth/session.ts", "line": "12", "rule": "token-empty-check",
            "blocking_level": "non_blocking", "severity": "medium", "confidence": "high",
            "title": "adv", "evidence": "if (!token)", "problem": "p2", "fix": "f2",
        }
        merge_calls = []

        def fake_merge(prompt, *, engine, model, effort):
            merge_calls.append(engine)
            return {
                "decisions": [{
                    "pair_id": "pair_0_1",
                    "same_root_cause": True,
                    "keep_rule": "null-token",
                    "reason": "같은 null 처리 누락",
                }]
            }

        syn = handler.synthesize_review(
            self.policy, plan,
            {"primary": {"findings": [f_primary]}, "adversarial": {"findings": [f_adv]}},
            raw_diff=AUTH_DIFF,
            run_json_fn=fake_merge,
            availability_fn=_avail_all,
            codex_models_fn=_codex_models,
        )
        self.assertEqual(syn["handler_merge_llm_calls"], 1)
        self.assertEqual(len(merge_calls), 1)
        self.assertEqual(len(syn["findings"]), 1)
        self.assertEqual(syn["findings"][0]["rule"], "null-token")
        self.assertEqual(syn["findings"][0]["blocking_level"], "non_blocking")  # no consensus upgrade!
        self.assertEqual(set(syn["findings"][0]["source_slots"]), {"primary", "adversarial"})

    def test_followup_nit_suppressed_and_initial_nit_capped(self):
        # Default policy sets max_nit_findings=0 -> all nits suppressed on initial turn
        plan1, _ = self._plan(LOCALE_DIFF, title="copy: text")
        nits = [
            {"file": "packages/app/locale/ko/common.json", "line": "2", "rule": f"n{i}",
             "blocking_level": "nit", "severity": "low", "confidence": "medium",
             "title": f"nit {i}", "evidence": "e", "problem": "p", "fix": "f"}
            for i in range(3)
        ]
        syn_default = handler.synthesize_review(
            self.policy, plan1, {"primary": {"findings": nits}}, raw_diff=LOCALE_DIFF,
        )
        self.assertEqual(syn_default["counts"]["nit"], 0)
        self.assertEqual([r["reason"] for r in syn_default["rejected"]], ["max_nit_cap"] * 3)

        # Custom override max_nit_findings=2 -> initial turn capped at 2
        policy_nit2 = {**self.policy, "budgets": {**self.policy["budgets"], "max_nit_findings": 2}}
        syn1 = handler.synthesize_review(
            policy_nit2, plan1, {"primary": {"findings": nits}}, raw_diff=LOCALE_DIFF,
        )
        self.assertEqual(syn1["counts"]["nit"], 2)

        # Follow-up turn: new nit suppressed completely even when max_nit_findings > 0
        plan2, _ = self._plan(
            LOCALE_DIFF, title="copy: text",
            previous_file_hashes={"packages/app/locale/ko/common.json": "old_hash"},
        )
        syn2 = handler.synthesize_review(
            policy_nit2, plan2, {"primary": {"findings": nits[:1]}}, raw_diff=LOCALE_DIFF,
        )
        self.assertEqual(syn2["findings"], [])
        self.assertEqual(syn2["rejected"][0]["reason"], "followup_nit_suppressed")

    def test_non_blocking_precision_filter_and_cap(self):
        plan, _ = self._plan(AUTH_DIFF)
        base = {
            "file": "src/auth/session.ts", "line": "11", "blocking_level": "non_blocking",
            "evidence": "const token = refreshToken();", "problem": "p", "fix": "f",
        }
        cands = [
            {**base, "rule": "nb-low-hi", "severity": "low", "confidence": "high", "title": "low/high dropped"},
            {**base, "rule": "nb-med-med", "severity": "medium", "confidence": "medium", "title": "med/med dropped"},
            {**base, "rule": "nb-hi-hi", "severity": "high", "confidence": "high", "title": "keep 1"},
            {**base, "rule": "nb-hi-med", "severity": "high", "confidence": "medium", "title": "keep 2"},
            {**base, "rule": "nb-med-hi-1", "severity": "medium", "confidence": "high", "title": "keep 3"},
            {**base, "rule": "nb-med-hi-2", "severity": "medium", "confidence": "high", "title": "capped 4th"},
        ]
        syn = handler.synthesize_review(
            self.policy, plan, {"primary": {"findings": cands}, "adversarial": {"findings": []}},
            raw_diff=AUTH_DIFF,
        )
        kept_rules = [f["rule"] for f in syn["findings"]]
        self.assertEqual(kept_rules, ["nb-hi-hi"])
        deferred = handler.synthesize_review(
            self.policy, plan, {"primary": {"findings": cands}, "adversarial": {"findings": []}},
            raw_diff=AUTH_DIFF, defer_non_blocking_cap=True,
        )
        self.assertEqual(len(deferred["findings"]), 4)
        rej_by_rule = {r["fp"].split(":")[-1]: r["reason"] for r in syn["rejected"]}
        self.assertEqual(rej_by_rule["nb-low-hi"], "non_blocking_low_severity_dropped")
        self.assertEqual(rej_by_rule["nb-med-med"], "non_blocking_low_confidence_dropped")
        self.assertEqual(rej_by_rule["nb-hi-med"], "max_non_blocking_cap")
        self.assertEqual(rej_by_rule["nb-med-hi-1"], "max_non_blocking_cap")
        self.assertEqual(rej_by_rule["nb-med-hi-2"], "max_non_blocking_cap")

        # Custom max_non_blocking_findings=3 still caps cleanly at 3
        policy_nb3 = {**self.policy, "budgets": {**self.policy["budgets"], "max_findings": 8, "max_non_blocking_findings": 3}}
        syn3 = handler.synthesize_review(
            policy_nb3, plan, {"primary": {"findings": cands}, "adversarial": {"findings": []}},
            raw_diff=AUTH_DIFF,
        )
        self.assertEqual([f["rule"] for f in syn3["findings"]], ["nb-hi-hi", "nb-hi-med", "nb-med-hi-1"])
        rej3 = {r["fp"].split(":")[-1]: r["reason"] for r in syn3["rejected"]}
        self.assertEqual(rej3["nb-med-hi-2"], "max_non_blocking_cap")

    def test_converge_deep_scope_guard_and_dual_slot_verdicts(self):
        plan, _ = self._plan(
            AUTH_DIFF,
            roundtrip_count=3,
            open_blocking_count=3,
            open_blocking_files=["src/auth/session.ts"],
            open_blocking_findings=[
                {"fp": "fp:fixed", "file": "src/auth/session.ts", "line": "10", "title": "a"},
                {"fp": "fp:retract", "file": "src/auth/session.ts", "line": "11", "title": "b"},
                {"fp": "fp:split", "file": "src/auth/session.ts", "line": "12", "title": "c"},
            ],
            previous_file_hashes={"src/auth/session.ts": "prev_hash"},
        )
        self.assertTrue(plan["converge_deep"])
        self.assertEqual(plan["tier"], "multi_agent")

        out_p = {
            "findings": [{
                "file": "src/other/unrelated.ts", "line": "5", "rule": "drift",
                "blocking_level": "blocking", "severity": "high", "confidence": "high",
                "title": "out of scope", "evidence": "x", "problem": "p", "fix": "f",
            }],
            "blocking_verdicts": [
                {"fp": "fp:fixed", "verdict": "fixed", "reason": "ok"},
                {"fp": "fp:retract", "verdict": "not_a_defect", "reason": "상위 보장"},
                {"fp": "fp:split", "verdict": "fixed", "reason": "ok"},
            ],
        }
        out_a = {
            "findings": [],
            "blocking_verdicts": [
                {"fp": "fp:fixed", "verdict": "fixed", "reason": "ok"},
                {"fp": "fp:retract", "verdict": "not_a_defect", "reason": "오탐"},
                {"fp": "fp:split", "verdict": "still_valid", "reason": "남음"},
            ],
        }
        syn = handler.synthesize_review(
            self.policy, plan, {"primary": out_p, "adversarial": out_a},
            raw_diff=AUTH_DIFF,
        )
        self.assertEqual(syn["findings"], [])
        self.assertEqual(syn["rejected"][0]["reason"], "out_of_converge_scope")
        verdicts = {v["fp"]: v for v in syn["converge_verdicts"]}
        self.assertEqual(verdicts["fp:fixed"]["action"], "resolved")
        self.assertEqual(verdicts["fp:retract"]["action"], "dismiss_pending")
        self.assertEqual(verdicts["fp:retract"]["evidence"], "자체 철회")
        self.assertEqual(verdicts["fp:split"]["action"], "unresolved")


if __name__ == "__main__":
    unittest.main()
