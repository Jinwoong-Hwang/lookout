import copy
import json
import os
import shutil
import tempfile
import unittest
from itertools import product
from pathlib import Path

from src import guidelines, profiles


def _sample_context(**overrides):
    base = {
        "REPO": "zigbang/ceo-client",
        "PR": 1234,
        "TITLE": "feat: add auth guard",
        "AUTHOR": "lovejaco",
        "HEAD": "abcdef1234567890",
        "DIFF": "diff --git a/src/auth.ts b/src/auth.ts\n+const ok = true;",
        "FILES": "- src/auth.ts",
        "PRIOR_FINDINGS": "(없음)",
        "AUTHOR_NOTES": "(없음)",
    }
    base.update(overrides)
    return base


class GuidelinesTest(unittest.TestCase):
    def setUp(self):
        self.policy = guidelines.load_policy()

    def _copy_guidelines(self, tmpdir):
        dst = os.path.join(tmpdir, "guidelines")
        shutil.copytree(guidelines.default_guidelines_dir(), dst)
        return dst

    def test_load_real_policy_and_hash_stability(self):
        h1 = guidelines.guidelines_hash(self.policy)
        h2 = guidelines.guidelines_hash(self.policy)
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 64)

        with tempfile.TemporaryDirectory() as tmp:
            gdir = self._copy_guidelines(tmp)
            p = guidelines.load_policy(gdir)
            h_before = guidelines.guidelines_hash(p, gdir)
            with open(os.path.join(gdir, "00-core/scope-and-blocking.md"), "a", encoding="utf-8") as f:
                f.write("\n<!-- changed -->\n")
            h_after = guidelines.guidelines_hash(p, gdir)
            self.assertNotEqual(h_before, h_after)

    def test_fail_fast_on_invalid_policy_mutations(self):
        cases = []

        # 1) unsupported version
        p = copy.deepcopy(self.policy)
        p["version"] = 99
        cases.append(("version", p))

        # 2) missing file
        p = copy.deepcopy(self.policy)
        p["types"]["text_only"]["guideline"] = "10-domains/does-not-exist.md"
        cases.append(("missing_file", p))

        # 3) path traversal
        p = copy.deepcopy(self.policy)
        p["types"]["text_only"]["guideline"] = "../README.md"
        cases.append(("traversal", p))

        # 4) unknown engine in tier
        p = copy.deepcopy(self.policy)
        p["tiers"]["standard"]["reviewers"][0]["engine"] = "unknown-engine"
        cases.append(("unknown_engine", p))

        # 5) unsupported effort for claude
        p = copy.deepcopy(self.policy)
        p["tiers"]["deep_single"]["reviewers"][0]["effort"] = "ultra"
        cases.append(("bad_effort", p))

        # 6) invalid regex
        p = copy.deepcopy(self.policy)
        p["sync_patterns"]["title_regex"].append("[unclosed")
        cases.append(("bad_regex", p))

        # 7) mismatched domain_priority
        p = copy.deepcopy(self.policy)
        p["domain_priority"] = ["security_auth"]
        cases.append(("domain_priority_mismatch", p))

        # 8) missing output schema in core_guidelines
        p = copy.deepcopy(self.policy)
        p["core_guidelines"] = ["00-core/scope-and-blocking.md"]
        cases.append(("missing_schema", p))

        for name, mutated in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                gdir = self._copy_guidelines(tmp)
                with open(os.path.join(gdir, "policy.json"), "w", encoding="utf-8") as f:
                    json.dump(mutated, f, ensure_ascii=False)
                with self.assertRaises(guidelines.GuidelineError):
                    guidelines.load_policy(gdir)

    def test_duplicate_json_key_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            gdir = self._copy_guidelines(tmp)
            with open(os.path.join(gdir, "policy.json"), "w", encoding="utf-8") as f:
                f.write('{"version": 1, "version": 1}')
            with self.assertRaises(guidelines.GuidelineError):
                guidelines.load_policy(gdir)

    def test_domain_priority_ordering_cap_and_large_pr(self):
        selected, omitted = guidelines.select_domain_guidelines(
            self.policy,
            ["text_only", "ui_a11y_compat", "structure_refactor", "security_auth", "logic_state_async"],
            include_large_pr=True,
        )
        self.assertEqual(
            selected,
            [
                "10-domains/security-auth-env.md",
                "10-domains/structure-refactor.md",
                "10-domains/logic-state-async.md",
                "10-domains/large-pr.md",
            ],
        )
        self.assertEqual(omitted, ["ui_a11y_compat", "text_only"])

        with self.assertRaises(guidelines.GuidelineError):
            guidelines.select_domain_guidelines(self.policy, ["not_a_real_type"])

    def test_model_resolution_no_silent_fallback_and_explicit_fallback(self):
        avail_both = lambda: {"claude": {"ready": True}, "codex": {"ready": True}, "agy": {"ready": False}}
        codex_list = lambda: [{"slug": "gpt-6.2-sol", "efforts": ["low", "medium", "high"]}]

        # Happy path
        slot = self.policy["tiers"]["standard"]["reviewers"][0]
        res = guidelines.resolve_slot_model(slot, availability_fn=avail_both, codex_models_fn=codex_list)
        self.assertFalse(res["fallback_used"])
        self.assertEqual(res["resolved"], {"engine": "codex", "model": "gpt-6.2-sol", "effort": "high"})

        # Missing codex model -> ModelUnavailableError (no silent substitution)
        with self.assertRaises(guidelines.ModelUnavailableError) as ctx:
            guidelines.resolve_slot_model(
                {"engine": "codex", "model": "gpt-nonexistent", "effort": "high"},
                availability_fn=avail_both,
                codex_models_fn=codex_list,
            )
        self.assertIn("model_not_found", ctx.exception.reason)

        # Unsupported effort by codex model -> ModelUnavailableError
        with self.assertRaises(guidelines.ModelUnavailableError) as ctx:
            guidelines.resolve_slot_model(
                {"engine": "codex", "model": "gpt-6.2-sol", "effort": "ultra"},
                availability_fn=avail_both,
                codex_models_fn=codex_list,
            )
        self.assertIn("effort_not_supported_by_model", ctx.exception.reason)

        # Engine not ready + explicit fallback -> uses explicit fallback and records reason
        avail_claude_only = lambda: {"claude": {"ready": True}, "codex": {"ready": False}}
        slot_with_fb = {
            "engine": "codex",
            "model": "gpt-6.2-sol",
            "effort": "high",
            "fallback": {"engine": "claude", "model": "claude-opus-5-5", "effort": "high"},
        }
        res_fb = guidelines.resolve_slot_model(
            slot_with_fb, availability_fn=avail_claude_only, codex_models_fn=codex_list
        )
        self.assertTrue(res_fb["fallback_used"])
        self.assertEqual(res_fb["resolved"]["engine"], "claude")
        self.assertEqual(res_fb["requested"]["engine"], "codex")
        self.assertIn("engine_not_ready:codex", res_fb["fallback_reason"])

        # Unknown explicit engine -> GuidelineError
        with self.assertRaises(guidelines.GuidelineError):
            guidelines.resolve_slot_model(slot, explicit_engine="bogus", availability_fn=avail_both)

    def test_builtin_review_contract_is_identical_across_auto_engines(self):
        # Domain trimming must not remove the core checks for partial failures.
        cases = (
            ["logic_state_async", "ui_a11y_compat"],
            ["security_auth", "structure_refactor", "logic_state_async", "ui_a11y_compat"],
        )
        root = Path(guidelines.default_guidelines_dir())
        for types, large, deep in product(cases, (False, True), (False, True)):
            with self.subTest(types=types, large=large, deep=deep):
                contracts = []
                for engine in ("claude", "codex", "agy"):
                    prompt = guidelines.assemble_review_prompt(
                        self.policy, engine=engine, pr_types=types,
                        context_tokens=_sample_context(OPEN_BLOCKING="(없음)"),
                        include_large_pr=large, converge_deep=deep,
                    )["prompt"]
                    notes = (root / self.policy["engine_guidelines"][engine]).read_text(encoding="utf-8").strip()
                    self.assertEqual(prompt.count(notes), 1)
                    contracts.append(prompt.replace(notes, "", 1))
                self.assertEqual(len(set(contracts)), 1)
                for check in ("부분 실패", "복구 경로", "전역 메모리"):
                    self.assertIn(check, contracts[0])

    def test_exploration_budget_is_only_in_agy_review_prompts(self):
        for engine in ("agy", "claude", "codex"):
            with self.subTest(engine=engine):
                prompt = guidelines.assemble_review_prompt(
                    self.policy, engine=engine, pr_types=["logic_state_async"],
                    context_tokens=_sample_context(),
                )["prompt"]
                for marker in ("추가 읽기 최대 6–8회", "±40줄", "테스트 파일 전체 정독 금지", "즉시 JSON"):
                    self.assertEqual(marker in prompt, engine == "agy", marker)

    def test_assemble_review_prompt_single_schema_and_budget_trimming(self):
        out = guidelines.assemble_review_prompt(
            self.policy,
            engine="claude",
            pr_types=["security_auth", "ui_a11y_compat"],
            context_tokens=_sample_context(FOCUS_POINTS="- 401 경계 확인"),
        )
        self.assertIn("blocking_level", out["prompt"])
        self.assertIn("401 경계 확인", out["prompt"])
        self.assertEqual(out["files_included"].count("00-core/output-schema.md"), 1)
        self.assertIn("20-engines/claude.md", out["files_included"])
        self.assertEqual(out["domains_omitted_by_budget"], [])
        self.assertEqual(len(out["prompt_sha256"]), 64)

        # Tight budget drops lowest-priority domain guideline while preserving core + engine + schema
        full_len = out["chars"]
        tight_budget = full_len - 100
        trimmed = guidelines.assemble_review_prompt(
            self.policy,
            engine="claude",
            pr_types=["security_auth", "ui_a11y_compat"],
            context_tokens=_sample_context(),
            max_prompt_chars=tight_budget,
        )
        self.assertLessEqual(trimmed["chars"], tight_budget)
        self.assertEqual(trimmed["files_included"].count("00-core/output-schema.md"), 1)
        self.assertIn("20-engines/claude.md", trimmed["files_included"])
        self.assertTrue(len(trimmed["domains_omitted_by_budget"]) >= 1)

        # Budget smaller than required core/context -> fail-fast GuidelineError
        with self.assertRaises(guidelines.GuidelineError):
            guidelines.assemble_review_prompt(
                self.policy,
                engine="claude",
                pr_types=["text_only"],
                context_tokens=_sample_context(),
                max_prompt_chars=200,
            )

    def test_unreplaced_placeholder_fails_fast(self):
        with tempfile.TemporaryDirectory() as tmp:
            gdir = self._copy_guidelines(tmp)
            # Runtime adapter file allows known tokens but fails fast on unknown placeholders at assemble time
            with open(os.path.join(gdir, "00-core/dedupe-and-ledger.md"), "a", encoding="utf-8") as f:
                f.write("\nCheck {MISSING_TOKEN} carefully.\n")
            p = guidelines.load_policy(gdir)
            with self.assertRaises(guidelines.GuidelineError):
                guidelines.assemble_review_prompt(
                    p,
                    engine="claude",
                    pr_types=["text_only"],
                    context_tokens=_sample_context(),
                    guidelines_dir=gdir,
                )

    def test_portable_core_rejects_runtime_placeholders_at_load_time(self):
        for rel in ("10-domains/text-and-docs.md", "00-core/author-response-protocol.md", "20-engines/agy.md"):
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as tmp:
                gdir = self._copy_guidelines(tmp)
                with open(os.path.join(gdir, rel), "a", encoding="utf-8") as f:
                    f.write("\nLeaked {DIFF} placeholder.\n")
                with self.assertRaises(guidelines.GuidelineError):
                    guidelines.load_policy(gdir)

    def test_verify_and_closure_prompts_compose_shared_portable_core(self):
        v = guidelines.assemble_verify_prompt(
            self.policy,
            tokens={
                "REPO": "o/r", "PR": 1, "HEAD": "abc", "MERGE_BASE": "base-123", "FILE": "a.ts", "LINE": "1",
                "BLOCKING_LEVEL": "blocking", "EVIDENCE_LEVEL": "code_verified",
                "UNVERIFIED_ASSUMPTIONS": "[]", "EXIT_CRITERIA": "guard",
                "REGRESSION_RISK": "",
                "TITLE": "t", "PROBLEM": "p", "FIX": "f", "DIFF": "",
                "FILES": "", "PRIOR_FINDINGS": "", "AUTHOR_NOTES": "",
            },
        )
        self.assertEqual(v["files_included"], ["00-core/verification-and-closure.md", "30-stages/verify.md"])
        self.assertIn("3갈래 독립 검증 기준", v["prompt"])
        self.assertIn("`git show <merge-base>:<path>`", v["prompt"])
        self.assertEqual(guidelines._PLACEHOLDER_RE.findall(v["prompt"]), [])
        verify_order = (
            "Merge base: base-123", "## 변경 파일 (전체 목록)", "## 이미 지적된 것 (원장)",
            "## 작성자가 쓴 글 (PR 본문 · 회신)", "## 검증 대상 Finding", "## 대상 파일 Diff",
            "## 출력 — JSON ONLY",
        )
        positions = [v["prompt"].index(marker) for marker in verify_order]
        self.assertEqual(positions, sorted(positions))

        cl = guidelines.assemble_closure_prompt(
            self.policy,
            tokens={
                "REPO": "o/r", "PR": 1, "HEAD": "abc", "MERGE_BASE": "base-123",
                "FILE": "a.ts", "LINE": "1", "TITLE": "t", "PROBLEM": "p",
                "EXIT_CRITERIA": "guard",
                "DIFF": "", "FILES": "", "STATUS": "posted", "AUTHOR": "dev", "REPLIES_JSON": "[]",
            },
        )
        self.assertEqual(cl["files_included"], ["00-core/verification-and-closure.md", "30-stages/closure.md"])
        self.assertIn("proof_requested", cl["prompt"])
        self.assertIn("`git show <merge-base>:<path>`", cl["prompt"])
        self.assertEqual(guidelines._PLACEHOLDER_RE.findall(cl["prompt"]), [])
        closure_order = (
            "Merge base: base-123", "## 변경 파일 (전체 목록)", "## 백엔드 검증된 작성자 · 담당자 회신",
            "## 기존 지적 항목", "## 현재 Diff", "## 출력 — JSON ONLY",
        )
        positions = [cl["prompt"].index(marker) for marker in closure_order]
        self.assertEqual(positions, sorted(positions))

    def test_all_portable_export_combinations_are_placeholder_free(self):
        combinations = product(("skill", "rules"), ("both", "reviewer", "author"),
                               ("generic", "claude", "codex", "agy"))
        with tempfile.TemporaryDirectory() as tmp:
            for fmt, role, target in combinations:
                with self.subTest(fmt=fmt, role=role, target=target):
                    out = str(Path(tmp, f"{fmt}-{role}-{target}"))
                    result = guidelines.export_agent_bundle(
                        self.policy, fmt=fmt, role=role, target=target, domains="all", out_path=out)
                    self.assertTrue(result["written_files"])
                    for path in result["written_files"]:
                        content = Path(path).read_text(encoding="utf-8")
                        self.assertEqual(guidelines._PLACEHOLDER_RE.findall(content), [], path)

    def test_export_agent_bundle_skill_and_rules_for_claude_codex_agy(self):
        from src import cli
        with tempfile.TemporaryDirectory() as tmp:
            # 1) Default --format skill: unified pr-review-protocol, engine-neutral, 0 placeholders
            skill_dir = os.path.join(tmp, "pr-review-protocol")
            res_skill = guidelines.export_agent_bundle(
                self.policy, fmt="skill", role="both", target="generic", domains="all", out_path=skill_dir
            )
            self.assertEqual(res_skill["skill_name"], "pr-review-protocol")
            self.assertTrue(os.path.isfile(os.path.join(skill_dir, "SKILL.md")))
            self.assertTrue(os.path.isfile(os.path.join(skill_dir, "references", "00-author-response-protocol.md")))
            self.assertTrue(os.path.isfile(os.path.join(skill_dir, "references", "00-scope-and-blocking.md")))
            self.assertFalse(any("20-engines" in rel for rel in res_skill["files_included"]))
            self.assertNotIn("JSON ONLY", res_skill["skill_md"])
            self.assertEqual(guidelines._PLACEHOLDER_RE.findall(res_skill["skill_md"]), [])

            # 2) Target-specific exports keep tool notes without assigning review duties.
            for eng in ("claude", "codex", "agy"):
                out_file = os.path.join(tmp, f"rules-{eng}.md")
                res_rules = guidelines.export_agent_bundle(
                    self.policy, fmt="rules", role="reviewer", target=eng,
                    domains="security_auth,logic_state_async", out_path=out_file,
                )
                self.assertIn(f"20-engines/{eng}.md", res_rules["files_included"])
                for role in ("author", "reviewer", "both"):
                    skill = guidelines.export_agent_bundle(
                        self.policy, fmt="skill", role=role, target=eng, domains="core-only"
                    )["skill_md"]
                    ref = f"references/20-{eng}.md"
                    self.assertEqual(skill.count(ref), 1)
                    self.assertIn(f"`{ref}` — 도구 사용법을 확인할 때만 참조", skill)
                    self.assertNotIn("엔진 보정", skill)
                self.assertIn("10-domains/security-auth-env.md", res_rules["files_included"])
                self.assertNotIn("00-core/author-response-protocol.md", res_rules["files_included"])
                self.assertEqual(guidelines._PLACEHOLDER_RE.findall(res_rules["content"]), [])
                self.assertTrue(os.path.isfile(out_file))

            # 3) Author-only rules file + CLI smoke test
            author_out = os.path.join(tmp, "author-rules.md")
            cli.cmd_export_guidelines(["--format", "rules", "--role", "author", "--out", author_out])
            with open(author_out, encoding="utf-8") as f:
                author_txt = f.read()
            self.assertIn("3-Gate 판별", author_txt)
            self.assertIn("Proof-Back", author_txt)
            self.assertNotIn("10-domains", author_txt)

    def test_a4_demotion_boundaries_reach_verify_closure_and_reviewer_exports(self):
        """A4/S4: base_unexpanded·platform_runtime_assumption 의 정례(F37·F38)와 반례(F68·상위 가드)가
        verify·closure 프롬프트와 reviewer/both export 에 함께 들어가고 author-only 에는 새지 않는다."""
        tokens = {
            "REPO": "o/r", "PR": 1, "HEAD": "abc", "MERGE_BASE": "base-123", "FILE": "a.ts", "LINE": "1",
            "BLOCKING_LEVEL": "blocking", "EVIDENCE_LEVEL": "code_verified",
            "UNVERIFIED_ASSUMPTIONS": "[]", "EXIT_CRITERIA": "guard",
            "REGRESSION_RISK": "",
            "TITLE": "t", "PROBLEM": "p", "FIX": "f", "DIFF": "",
            "FILES": "", "PRIOR_FINDINGS": "", "AUTHOR_NOTES": "",
        }
        v = guidelines.assemble_verify_prompt(self.policy, tokens=tokens)["prompt"]
        cl = guidelines.assemble_closure_prompt(self.policy, tokens={
            "REPO": "o/r", "PR": 1, "HEAD": "abc", "MERGE_BASE": "base-123",
            "FILE": "a.ts", "LINE": "1", "TITLE": "t", "PROBLEM": "p",
            "EXIT_CRITERIA": "guard",
            "DIFF": "", "FILES": "", "STATUS": "posted", "AUTHOR": "dev", "REPLIES_JSON": "[]",
        })["prompt"]
        core_rules = (
            "이 PR이 직접 고치려던 동작의 잔여 실패에는 쓰지 않는다",  # F38 정례
            "순수 기존 동작",                                        # F68 반례
            "표준 HTTP 응답은 미확인 전제가 아니다",                  # F37 정례
            "상위 공통 처리",                                         # 상위 가드 반례
        )
        for rule in core_rules:
            self.assertIn(rule, v, rule)
            self.assertIn(rule, cl, rule)
        # stage 적용 안내는 verify 에만, 기존 veto·JSON 스키마는 그대로.
        self.assertIn("408·429·503", v)
        self.assertIn('"demote_category"', v)
        self.assertIn("platform_runtime_assumption", v)
        self.assertEqual(guidelines._PLACEHOLDER_RE.findall(v), [])
        # verifier 의 코드 veto(닫힌 enum)는 문구 보강과 무관하게 유지된다.
        from src import verifier
        self.assertEqual(verifier.VALID_DEMOTE_CATEGORIES, frozenset({
            "platform_runtime_assumption", "base_unexpanded",
            "debug_or_test_only_caller", "documented_intended_tradeoff"}))
        # scope-and-blocking 의 스코프 정의와 일치
        with open(os.path.join(guidelines.default_guidelines_dir(), "00-core", "scope-and-blocking.md"),
                  encoding="utf-8") as f:
            scope = f.read()
        self.assertIn("미완료 수정", scope)
        self.assertIn("표준 HTTP 응답 ≠ 미확인 전제", scope)

        for role in ("reviewer", "both"):
            res = guidelines.export_agent_bundle(self.policy, fmt="rules", role=role, target="codex",
                                                 domains="all", out_path=None)
            self.assertIn("이 PR이 직접 고치려던 동작의 잔여 실패에는 쓰지 않는다", res["content"], role)
            self.assertIn("표준 HTTP 응답은 미확인 전제가 아니다", res["content"], role)
            self.assertEqual(guidelines._PLACEHOLDER_RE.findall(res["content"]), [], role)
        author = guidelines.export_agent_bundle(self.policy, fmt="rules", role="author", target="generic",
                                                domains="all", out_path=None)
        self.assertNotIn("표준 HTTP 응답은 미확인 전제가 아니다", author["content"])

    def test_assemble_merge_prompt(self):
        out = guidelines.assemble_merge_prompt(
            self.policy,
            repo="zigbang/ceo-client",
            pr=99,
            title="fix: auth",
            candidate_pairs='[{"pair_id":"p1"}]',
        )
        self.assertIn("pair_id", out["prompt"])
        self.assertIn('"same_root_cause": true', out["prompt"])
        self.assertEqual(out["files_included"], ["30-stages/handler-merge.md"])

    def test_legacy_profiles_compatibility(self):
        self.assertTrue(guidelines.supports_hybrid(self.policy, profiles.CODE_POLICY))
        self.assertFalse(guidelines.supports_hybrid(self.policy, profiles.DOC_POLICY))

        # Existing profiles.py legacy prompt_set shapes remain intact
        self.assertEqual(profiles.prompt_name(profiles.CODE_POLICY, "review", "claude"), "review.claude.md")
        self.assertEqual(profiles.prompt_name(profiles.CODE_POLICY, "review", "codex"), "review.codex.md")
        self.assertEqual(profiles.prompt_name(profiles.DOC_POLICY, "review", "claude"), "doc_review.md")
        legacy_card_policy = {"prompt_set": {"review": "review.md"}}
        self.assertEqual(profiles.prompt_name(legacy_card_policy, "review", "claude"), "review.claude.md")

    def test_relax_review_and_core_guidelines_enforce_scope_and_non_speculative_blocking(self):
        gdir = guidelines.default_guidelines_dir()
        with open(os.path.join(gdir, "30-stages", "relax-review.md"), encoding="utf-8") as f:
            relax_md = f.read()
        with open(os.path.join(gdir, "00-core", "scope-and-blocking.md"), encoding="utf-8") as f:
            scope_md = f.read()
        with open(os.path.join(gdir, "00-core", "verification-and-closure.md"), encoding="utf-8") as f:
            verify_md = f.read()
        self.assertIn("PR 범위 포함 여부", relax_md)
        self.assertIn("작성자 관점", relax_md)
        self.assertIn("과도한 엣지케이스", relax_md)
        self.assertIn("명확한 머지 차단 사유", relax_md)
        self.assertIn("명시되지 않은 기능·비기능 요구사항", scope_md)
        self.assertIn("과도한 엣지케이스", scope_md)
        self.assertIn("명시되지 않은 기능·비기능 요구사항", verify_md)
        self.assertIn("과도한 엣지케이스", verify_md)

    def test_impact_domain_guidelines_double_submit_and_export_triggers(self):
        gdir = guidelines.default_guidelines_dir()
        with open(os.path.join(gdir, "10-domains", "logic-state-async.md"), encoding="utf-8") as f:
            logic_md = f.read()
        self.assertIn("중복 클릭·동시 진입", logic_md)
        self.assertIn("이중 요청·이중 제출", logic_md)
        self.assertIn("입력 검증·응답 가드·필터링", logic_md)
        self.assertIn("2단계 이상 드문 타이밍", logic_md)

        assembled = guidelines.assemble_review_prompt(
            self.policy,
            engine="codex",
            pr_types=["logic_state_async"],
            context_tokens={
                "REPO": "o/r", "PR": 36, "TITLE": "fix: submit", "AUTHOR": "dev",
                "HEAD": "abc1234", "DIFF": "+submit()", "FILES": "a.ts",
                "PRIOR_FINDINGS": "(none)", "AUTHOR_NOTES": "(none)",
            },
        )
        self.assertIn("이중 요청·이중 제출", assembled["prompt"])
        self.assertEqual(guidelines._PLACEHOLDER_RE.findall(assembled["prompt"]), [])

        exported = guidelines.export_agent_bundle(
            self.policy, fmt="skill", role="both", target="generic", domains="all"
        )
        self.assertIn("이중 요청·이중 제출", exported["references"]["10-logic-state-async.md"])
        self.assertEqual(guidelines._PLACEHOLDER_RE.findall(exported["references"]["10-logic-state-async.md"]), [])
        skill_md = exported["skill_md"]
        self.assertIn(
            "`references/10-logic-state-async.md` — 기능·상태·비동기 핵심 결함(침묵 실패·이중 제출·입력 검증·재시도) 변경 시",
            skill_md,
        )
        self.assertIn(
            "`references/10-ui-a11y-compat.md` — UI 핵심 사용자 흐름·모달·웹뷰·플랫폼 호환성 변경 시",
            skill_md,
        )
        self.assertIn(
            "`references/10-structure-refactor.md` — 아키텍처·공용 타입·API/브리지 계약·복잡도 변경 시",
            skill_md,
        )
        for stale in (
            "비동기·상태 전이·동시성·재시도·에러 경계 변경 시",
            "UI 레이아웃·모달·접근성·모바일/웹뷰 호환성 변경 시",
            "공용 타입·브리지 계약·리팩터·모듈 경계 변경 시",
        ):
            self.assertNotIn(stale, skill_md)

        # Custom trigger_summary continues to take precedence over built-in ref_triggers.
        custom_policy = copy.deepcopy(self.policy)
        custom_policy["types"]["ui_a11y_compat"]["trigger_summary"] = "커스텀 UI 트리거"
        custom_skill = guidelines.export_agent_bundle(
            custom_policy, fmt="skill", role="reviewer", target="generic", domains="ui_a11y_compat"
        )["skill_md"]
        self.assertIn("`references/10-ui-a11y-compat.md` — 커스텀 UI 트리거", custom_skill)

        # Author-only rules export must not include domain checklists.
        author_rules = guidelines.export_agent_bundle(
            self.policy, fmt="rules", role="author", target="generic", domains="all"
        )["content"]
        self.assertNotIn("이중 요청·이중 제출", author_rules)

    def test_skill_instruction_docs_domain_is_portable_and_exported(self):
        self.assertIn("skill_instruction_docs", self.policy["types"])
        self.assertIn("skill_instruction_docs", self.policy["domain_priority"])
        selected, _ = guidelines.select_domain_guidelines(self.policy, ["skill_instruction_docs"])
        self.assertEqual(selected, ["10-domains/skill-and-instruction-docs.md"])
        assembled = guidelines.assemble_review_prompt(
            self.policy,
            engine="codex",
            pr_types=["skill_instruction_docs"],
            context_tokens=_sample_context(TITLE="docs: update SKILL.md"),
        )
        self.assertIn("스킬 · 지침 문서", assembled["prompt"])
        self.assertEqual(guidelines._PLACEHOLDER_RE.findall(assembled["prompt"]), [])
        exported = guidelines.export_agent_bundle(
            self.policy, fmt="skill", role="reviewer", target="generic", domains="skill_instruction_docs"
        )
        self.assertIn("10-skill-and-instruction-docs.md", exported["references"])


if __name__ == "__main__":
    unittest.main()
