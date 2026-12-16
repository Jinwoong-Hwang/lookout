import unittest

from src import guidelines, pr_classifier


def _make_diff(entries):
    """entries: [(path, added_lines_list)] -> unified diff string."""
    parts = []
    for path, lines in entries:
        body = "".join(f"+{ln}\n" for ln in lines)
        parts.append(
            f"diff --git a/{path} b/{path}\n"
            f"--- a/{path}\n"
            f"+++ b/{path}\n"
            f"@@ -1,0 +1,{len(lines)} @@\n"
            f"{body}"
        )
    return "".join(parts)


class PrClassifierTest(unittest.TestCase):
    def setUp(self):
        self.policy = guidelines.load_policy()

    def _classify(self, diff, **kw):
        defaults = dict(
            repo="zigbang/ceo-client",
            pr_number=100,
            title="chore: update",
            author="lovejaco",
            base_ref="main",
            head_ref="feat/sample",
            head_sha="a" * 40,
            raw_diff=diff,
        )
        defaults.update(kw)
        return pr_classifier.classify_pr(self.policy, **defaults)

    def test_pure_locale_json_routes_to_light(self):
        diff = _make_diff([
            ("packages/company/locale/ko/common.json", ['"email": "cs@zigbang.com"']),
            ("packages/company/locale/en/common.json", ['"email": "cs@zigbang.com"']),
        ])
        meta = self._classify(diff, title="copy: update support email")
        self.assertEqual(meta["types"], ["text_only"])
        self.assertEqual(meta["tier"], "light")
        self.assertFalse(meta["uncertain"])

    def test_text_and_fixture_tokens_do_not_raise_tier(self):
        meta = self._classify(_make_diff([("guides/auth.md", ["Send the Bearer header."])]), title="docs: auth")
        self.assertEqual((meta["tier"], meta["risk_files"]), ("light", []))
        meta = self._classify(_make_diff([
            ("src/app.py", ["value = 1"]),
            ("fixtures/login.json", ['{"accessToken": "mock"}']),
        ]))
        self.assertEqual((meta["tier"], meta["risk_files"]), ("standard", []))
        self.assertEqual(meta["priority_ordered_files"], ["src/app.py", "fixtures/login.json"])

    def test_documentation_runtime_code_counts_as_production(self):
        meta = self._classify(_make_diff([("docs/scripts/deploy.sh", ["echo $API_KEY"])]))
        self.assertEqual(meta["prod_changed_files_count"], 1)
        self.assertEqual(meta["risk_files"], ["docs/scripts/deploy.sh"])

    def test_locale_plus_code_mix_is_not_light(self):
        diff = _make_diff([
            ("packages/company/locale/ko/common.json", ['"email": "cs@zigbang.com"']),
            ("src/hooks/useFooter.ts", ["useEffect(() => {}, []);"]),
        ])
        meta = self._classify(diff)
        self.assertNotIn("text_only", meta["types"])
        self.assertIn("logic_state_async", meta["types"])
        self.assertEqual(meta["tier"], "standard")

    def test_permission_json_and_small_security_change_trigger_multi_agent(self):
        diff_perm = _make_diff([
            ("config/permission/roles.json", ['"isAdmin": true']),
        ])
        meta_perm = self._classify(diff_perm)
        self.assertNotIn("text_only", meta_perm["types"])
        self.assertIn("payment_permission", meta_perm["risk_signals"])
        self.assertEqual(meta_perm["tier"], "multi_agent")

        diff_small_sec = _make_diff([
            ("src/auth/refresh.ts", [f"const line{i} = refreshToken;" for i in range(15)]),
        ])
        meta_sec = self._classify(diff_small_sec)
        self.assertIn("security_auth", meta_sec["types"])
        self.assertIn("auth_token_boundary", meta_sec["risk_signals"])
        self.assertEqual(meta_sec["tier"], "multi_agent")

    def test_lockfile_excluded_from_large_pr_scale(self):
        diff = _make_diff([
            ("yarn.lock", [f"pkg-{i}:" for i in range(2000)]),
            ("src/utils/calc.ts", [f"export const v{i} = {i};" for i in range(30)]),
        ])
        meta = self._classify(diff)
        self.assertEqual(meta["excluded_files"], ["yarn.lock"])
        self.assertEqual(meta["changed_files_count"], 1)
        self.assertEqual(meta["changed_lines"], 30)
        self.assertFalse(meta["is_large_pr"])
        self.assertEqual(meta["tier"], "standard")

    def test_large_pr_boundaries_exact_1000_vs_1001_and_20_vs_21(self):
        d1000 = _make_diff([("src/a.ts", [f"const x{i} = {i};" for i in range(1000)])])
        m1000 = self._classify(d1000)
        self.assertFalse(m1000["is_large_pr"])
        self.assertEqual(m1000["tier"], "deep_single")  # >= 300 lines

        d1001 = _make_diff([("src/a.ts", [f"const x{i} = {i};" for i in range(1001)])])
        m1001 = self._classify(d1001)
        self.assertTrue(m1001["is_large_pr"])
        self.assertEqual(m1001["tier"], "large")

        d20 = _make_diff([(f"src/f{i}.ts", ["const a = 1;"]) for i in range(20)])
        self.assertFalse(self._classify(d20)["is_large_pr"])

        d21 = _make_diff([(f"src/f{i}.ts", ["const a = 1;"]) for i in range(21)])
        m21 = self._classify(d21)
        self.assertTrue(m21["is_large_pr"])
        self.assertEqual(m21["tier"], "large")

    def test_large_plus_risk_selects_large_security_and_orders_risk_files_first(self):
        entries = [(f"src/f{i}.ts", [f"const a{j} = {j};" for j in range(5)]) for i in range(21)]
        entries.append(("src/auth/guard.ts", ["const h = Authorization;"]))
        entries.append(("tests/guard.test.ts", ["expect(true).toBe(true);"]))
        meta = self._classify(_make_diff(entries))
        self.assertEqual(meta["tier"], "large_security")
        self.assertEqual(meta["priority_ordered_files"][0], "src/auth/guard.ts")
        self.assertEqual(meta["priority_ordered_files"][-1], "tests/guard.test.ts")

    def test_sync_pr_takes_top_priority(self):
        diff = _make_diff([("src/auth/token.ts", ["const x = refreshToken;"])])
        meta = self._classify(diff, head_ref="release/2026-12", title="chore: deploy")
        self.assertTrue(meta["is_sync_pr"])
        self.assertEqual(meta["tier"], "sync")

    def test_converge_deep_activates_at_3_roundtrips_with_open_blocking_and_auto_exits(self):
        diff = _make_diff([("src/utils/math.ts", ["export const add = (a, b) => a + b;"])])
        m2 = self._classify(diff, roundtrip_count=2, open_blocking_count=1)
        self.assertFalse(m2["converge_deep"])
        self.assertEqual(m2["tier"], "standard")

        m3 = self._classify(diff, roundtrip_count=3, open_blocking_count=1)
        self.assertTrue(m3["converge_deep"])
        self.assertEqual(m3["tier"], "multi_agent")

        m3_cleared = self._classify(diff, roundtrip_count=3, open_blocking_count=0)
        self.assertFalse(m3_cleared["converge_deep"])
        self.assertEqual(m3_cleared["tier"], "standard")

    def test_unmatched_file_marks_uncertain_and_routes_to_standard(self):
        diff = _make_diff([("scripts/custom_tool.rb", ["puts 'hi'"])])
        meta = self._classify(diff)
        self.assertTrue(meta["uncertain"])
        self.assertEqual(meta["tier"], "standard")

    def test_pure_test_pr_with_mock_auth_ui_async_and_jira_routes_to_light(self):
        diff = _make_diff([
            ("src/components/__tests__/LoginModal.test.tsx", [
                "it('[PH-2887] handles 401 Bearer refreshToken with window.location.pathname', async () => {",
                "  await flushPromises();",
                "  expect(window.location.pathname).toBe('/login');",
                "});",
            ]),
        ])
        meta = self._classify(diff, title="[PH-2887] test(auth): add login retry tests")
        self.assertEqual(meta["types"], ["test_only"])
        self.assertEqual(meta["risk_signals"], [])
        self.assertFalse(meta["uncertain"])
        self.assertEqual(meta["tier"], "light")

    def test_large_pure_test_pr_over_200_lines_falls_back_to_standard_not_deep_or_multi(self):
        diff = _make_diff([
            ("src/components/__tests__/BigSuite.test.tsx", [
                f"it('[PH-2887] case {i} Bearer 401', async () => {{ await Promise.resolve({i}); }});"
                for i in range(250)
            ]),
        ])
        meta = self._classify(diff, title="test: expand suite")
        self.assertEqual(meta["types"], ["test_only"])
        self.assertEqual(meta["risk_signals"], [])
        self.assertEqual(meta["tier"], "standard")

    def test_mixed_pr_ignores_risk_and_domain_spec_inside_test_files(self):
        diff = _make_diff([
            ("src/utils/formatTitle.ts", ["export const formatTitle = (s: string) => s.trim();"]),
            ("src/utils/__tests__/formatTitle.test.ts", [
                "const fakeBearer = 'Bearer secret';",
                "export interface TestFixture { id: string; }",
                "it('[PH-2887] AC-1 status 401 permission approve', () => {});",
            ]),
        ])
        meta = self._classify(diff, title="[PH-2887] feat: trim title")
        self.assertEqual(meta["risk_signals"], [])
        self.assertNotIn("domain_spec", meta["types"])
        self.assertNotIn("structure_refactor", meta["types"])
        self.assertEqual(meta["tier"], "standard")

    def test_large_pr_counts_prod_files_and_lines_only(self):
        entries = [(f"src/utils/u{i}.ts", [f"export const u{i} = {i};" for _ in range(10)]) for i in range(15)]
        entries.extend([(f"src/utils/__tests__/u{i}.test.ts", [f"it('{i}', () => {{}});" for _ in range(100)]) for i in range(10)])
        meta = self._classify(_make_diff(entries))
        self.assertEqual(meta["changed_files_count"], 25)
        self.assertEqual(meta["prod_changed_files_count"], 15)
        self.assertFalse(meta["is_large_pr"])
        self.assertNotIn(meta["tier"], ("large", "large_security"))

    def test_domain_spec_requires_policy_path_or_prefix_not_jira_key(self):
        diff_jira = _make_diff([("src/components/Banner.tsx", ["// PH-2887 PRD AC-1", "export const Banner = () => null;"])])
        meta_jira = self._classify(diff_jira, title="[PH-2887] feat: banner")
        self.assertNotIn("domain_spec", meta_jira["types"])
        self.assertEqual(meta_jira["tier"], "standard")

        diff_pricing = _make_diff([("src/pricing/discount.ts", ["export const rate = 0.1;"])])
        meta_pricing = self._classify(diff_pricing, title="feat: pricing")
        self.assertIn("domain_spec", meta_pricing["types"])
        self.assertEqual(meta_pricing["tier"], "deep_single")

    def test_structure_refactor_excludes_plain_interface_and_package_json(self):
        diff_plain = _make_diff([
            ("package.json", ['"version": "1.0.1"']),
            ("src/components/Card.tsx", ["export interface CardProps { title: string; }"] + [f"const x{i} = {i};" for i in range(200)]),
        ])
        meta_plain = self._classify(diff_plain, title="feat: card props")
        self.assertNotIn("structure_refactor", meta_plain["types"])
        self.assertEqual(meta_plain["tier"], "standard")

        diff_contract = _make_diff([
            ("src/contracts/order.ts", [f"export const k{i} = {i};" for i in range(160)]),
        ])
        meta_contract = self._classify(diff_contract, title="feat: order contract")
        self.assertIn("structure_refactor", meta_contract["types"])
        self.assertEqual(meta_contract["tier"], "deep_single")

    def test_risk_signals_distinguish_benign_reads_and_os_permissions_from_real_risks(self):
        diff_benign = _make_diff([
            ("src/screens/PushModal.tsx", [
                "const p = window.location.pathname;",
                "const same = window.location === window.top;",
                "const granted = await Notification.requestPermission();",
                "const permission = Notification.permission;",
                "const approveLabel = '허용';",
            ]),
        ])
        meta_benign = self._classify(diff_benign)
        self.assertEqual(meta_benign["risk_signals"], [])

        for line, expected_sig in [
            ("window.location.href = nextUrl;", "unsafe_html_redirect"),
            ("window.location.replace(nextUrl);", "unsafe_html_redirect"),
            ("requirePermission(user, 'admin');", "payment_permission"),
            ("charge(orderId, amount);", "payment_permission"),
        ]:
            meta_risk = self._classify(_make_diff([("src/services/action.ts", [line])]))
            self.assertIn(expected_sig, meta_risk["risk_signals"], f"expected {expected_sig} for {line!r}")

    def test_preview_auto_plan_includes_tier_reason(self):
        preview = pr_classifier.preview_auto_plan(
            self.policy,
            repo="zigbang/ceo-client",
            pr_number=777,
            info={
                "title": "test: unit spec",
                "headRefName": "test/unit",
                "baseRefName": "main",
                "headRefOid": "b" * 40,
                "author": {"login": "dev"},
                "files": [{"path": "src/__tests__/foo.test.ts", "additions": 20, "deletions": 0}],
            },
        )
        self.assertEqual(preview["tier"], "light")
        self.assertTrue(preview["tier_reason"].startswith("light("))

    def test_skill_and_instruction_docs_route_to_skill_domain_without_risk_false_positives(self):
        skill_only = _make_diff([
            ("plugins/my-skill/SKILL.md", [
                "# Skill",
                "Send Authorization: Bearer API_KEY when calling the endpoint.",
            ]),
        ])
        meta_skill = self._classify(skill_only, title="docs: update skill")
        self.assertIn("skill_instruction_docs", meta_skill["types"])
        self.assertNotIn("text_only", meta_skill["types"])
        self.assertEqual(meta_skill["risk_signals"], [])
        self.assertEqual(meta_skill["tier"], "standard")

        skill_plus_script = _make_diff([
            ("plugins/my-skill/SKILL.md", ["Run scripts/verdict.mjs"]),
            ("plugins/my-skill/scripts/verdict.mjs", ["export const ok = true;"]),
        ])
        meta_mixed = self._classify(skill_plus_script, title="feat: add verdict script")
        self.assertIn("skill_instruction_docs", meta_mixed["types"])
        self.assertNotIn("text_only", meta_mixed["types"])

        prompts_only = _make_diff([("prompts/doc_review.md", ["Check boundary operators."])])
        meta_prompt = self._classify(prompts_only, title="docs: update prompt")
        self.assertIn("skill_instruction_docs", meta_prompt["types"])
        self.assertEqual(meta_prompt["tier"], "standard")

    def test_instruction_docs_under_test_directories_keep_skill_domain(self):
        for path in ("tests/AGENTS.md", "src/__tests__/AGENTS.md"):
            meta = self._classify(_make_diff([(path, ["# Test agent rules"])]), title="docs: update test instructions")
            self.assertIn("skill_instruction_docs", meta["types"])
            self.assertNotIn("test_only", meta["types"])
            selected, _ = guidelines.select_domain_guidelines(self.policy, meta["types"])
            self.assertEqual(selected, ["10-domains/skill-and-instruction-docs.md"])
            self.assertEqual(meta["tier"], "standard")

    def test_nested_instruction_folder_files_match_skill_instruction_docs(self):
        for path in (
            ".claude/commands/release.md",
            "plugins/zax/agents/reviewer.md",
            "plugins/zax/agents/sub/nested.md",
            "apps/web/prompts/system.md",
            "packages/core/instructions/guide.md",
            "packages/core/rules/lint.md",
        ):
            meta = self._classify(_make_diff([(path, ["# Instruction"])]), title="docs: update instruction")
            self.assertEqual(meta["types"], ["skill_instruction_docs"], f"failed for {path}")
            self.assertNotIn("text_only", meta["types"], f"failed for {path}")
            self.assertEqual(meta["tier"], "standard", f"failed for {path}")

    def test_skill_instruction_docs_priority_and_pure_skill_title_prefix_guard(self):
        mixed = _make_diff([
            ("src/contracts/order.ts", ["export type Order = { id: string };"]),
            ("src/hooks/useOrder.ts", ["useEffect(() => {}, []);"]),
            ("src/components/OrderCard.tsx", ["return <div role='region' />;"]),
            ("AGENTS.md", ["# Agent notes"]),
        ])
        meta_mixed = self._classify(mixed, title="feat: order card")
        selected, _ = guidelines.select_domain_guidelines(self.policy, meta_mixed["types"])
        self.assertIn("10-domains/ui-a11y-compat.md", selected)

        skill_only = _make_diff([("plugins/my-skill/SKILL.md", ["# Skill rules"])])
        meta_feat = self._classify(skill_only, title="feat: update skill")
        self.assertEqual(meta_feat["types"], ["skill_instruction_docs"])
        self.assertEqual(meta_feat["tier"], "standard")

        meta_policy = self._classify(skill_only, title="policy: tighten skill")
        self.assertEqual(meta_policy["types"], ["skill_instruction_docs"])
        self.assertEqual(meta_policy["tier"], "standard")


if __name__ == "__main__":
    unittest.main()
