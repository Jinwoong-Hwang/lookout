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


if __name__ == "__main__":
    unittest.main()
