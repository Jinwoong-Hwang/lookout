import unittest

from src import guidelines, handler, prdiff


class CoverageTest(unittest.TestCase):
    def setUp(self):
        self.policy = guidelines.load_policy()

    def test_document_exemptions_protect_instructions(self):
        for path in ("plugins/review/README.md", "a/CHANGELOG.md", "a/b/CONTRIBUTING.md"):
            self.assertTrue(handler._is_coverage_exempt(path, self.policy), path)
        for path in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", "SKILL.md", "docs/AGENTS.md",
                     "docs/prompts/system.md", "skills/probe/SKILL.md", "prompts/README.md"):
            self.assertFalse(handler._is_coverage_exempt(path, self.policy), path)

    def test_document_variants_follow_policy_and_protect_code(self):
        for policy in (self.policy, {}):
            for path in ("a/ReadMe.en.MD", "a/CHANGELOG.zh-Hant.md", "b/contributing.pt_BR.md",
                         "docs/intro.md", "README.ko.md", "website/docs/guides/advanced/setup.md",
                         "docs/architecture.svg"):
                self.assertTrue(handler._is_coverage_exempt(path, policy), path)
            for path in ("docs/build.py", "docs/scripts/run", "docs/runtime.ts", "a/README.build.md",
                         "a/readme.en.md.sh", "docs/prompts/readme.en.md", "docs/AGENTS.override.md",
                         "docs/guide.mdx", "website/docs/guides/advanced/setup.mdx",
                         "src/app/docs/[slug]/page.mdx", ".claude/commands/README.md",
                         ".claude/agents/README.md", ".github/agents/CHANGELOG.md"):
                self.assertFalse(handler._is_coverage_exempt(path, policy), path)
        self.assertFalse(handler._is_coverage_exempt("a/readme.ko.md", {"coverage_exempt_globs": []}))

    def test_override_must_name_protected_directory(self):
        globs = self.policy["coverage_exempt_globs"]
        for path in ("docs/rules/naming.md", "docs/guidelines/style.md"):
            self.assertFalse(handler._is_coverage_exempt(path, self.policy), path)
        for extra, path, exempt in (
            ("docs/rules/**", "docs/rules/naming.md", True),
            ("docs/guidelines/*.md", "docs/guidelines/style.md", True),
            ("docs/rules/**", "docs/rules/prompts/system.md", False),
            ("**/*.md", "docs/rules/naming.md", False),
            ("docs/**", "docs/AGENTS.md", False),
        ):
            with self.subTest(extra=extra, path=path):
                policy = {**self.policy, "coverage_exempt_globs": [*globs, extra]}
                self.assertEqual(handler._is_coverage_exempt(path, policy), exempt)

    def test_compact_doc_hunks_preserve_changes_and_locations(self):
        path = "plugins/review/README.md"
        header = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        pad = " " + "context" * 100 + "\n"
        raw = header + "@@ -4,2 +4,3 @@\n" + pad + "+added\n end\n@@ -12,3 +13,2 @@\n a\n-old\n b\n"
        packed, _, inc, omitted = prdiff.pack_ordered(raw, budget=300, compact_docs={path})
        self.assertEqual((inc, omitted), ([path], []))
        self.assertEqual(packed, header + "@@ -4,0 +5,1 @@\n+added\n@@ -13,1 +13,0 @@\n-old\n")
        self.assertEqual(prdiff.pack_ordered(raw, budget=300)[3], [path])
        self.assertEqual(prdiff.pack_ordered(raw, budget=50, compact_docs={path})[3], [path])
