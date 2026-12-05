import unittest

from src import prdiff, worktree


SAMPLE_DIFF_V1 = (
    "diff --git a/src/auth.ts b/src/auth.ts\n"
    "--- a/src/auth.ts\n"
    "+++ b/src/auth.ts\n"
    "@@ -10,2 +10,4 @@\n"
    " const x = 1;\n"
    "+const token = getToken();\n"
    "+check(token);\n"
    "diff --git a/src/ui.tsx b/src/ui.tsx\n"
    "--- a/src/ui.tsx\n"
    "+++ b/src/ui.tsx\n"
    "@@ -5,1 +5,2 @@\n"
    " <View />\n"
    "+<Text>hi</Text>\n"
)

SAMPLE_DIFF_V2 = (
    "diff --git a/src/auth.ts b/src/auth.ts\n"
    "--- a/src/auth.ts\n"
    "+++ b/src/auth.ts\n"
    "@@ -10,2 +10,4 @@\n"
    " const x = 1;\n"
    "+const token = getToken();\n"
    "+check(token);\n"
    "diff --git a/src/ui.tsx b/src/ui.tsx\n"
    "--- a/src/ui.tsx\n"
    "+++ b/src/ui.tsx\n"
    "@@ -5,1 +5,3 @@\n"
    " <View />\n"
    "+<Text>hello</Text>\n"
    "+<Text>world</Text>\n"
    "diff --git a/src/new.ts b/src/new.ts\n"
    "--- /dev/null\n"
    "+++ b/src/new.ts\n"
    "@@ -0,0 +1,2 @@\n"
    "+export const n = 1;\n"
    "+export const m = 2;\n"
)


class DiffHashAndWorktreeIsolationTest(unittest.TestCase):
    def test_index_width_does_not_change_hash_but_patch_content_does(self):
        base = SAMPLE_DIFF_V1
        variants = [
            base.replace("--- a/src/auth.ts", f"index {'ab12cd3456'[:width]}..{'de12fa3456'[:width]} 100644\r\n"
                         "--- a/src/auth.ts")
            for width in (7, 8, 10)
        ]
        normalized = prdiff.file_diff_hashes(base)
        for variant in variants:
            self.assertEqual(prdiff.file_diff_hashes(variant), normalized)
        self.assertEqual(len({prdiff.legacy_file_diff_hashes(diff)["src/auth.ts"] for diff in variants}), 3)
        changed = variants[-1].replace("+check(token);", "+check(other);")
        self.assertEqual(prdiff.changed_files_by_hash(prdiff.file_diff_hashes(changed), normalized), ["src/auth.ts"])

    def test_legacy_quoted_path_can_be_upgraded_to_canonical_path(self):
        header = 'diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"'
        raw = f"{header}\nold mode 100644\nnew mode 100755\n"
        stored = prdiff.legacy_file_diff_hashes(raw)
        self.assertEqual(list(stored), [header])
        current = prdiff.file_diff_hashes(raw)
        self.assertEqual(list(current), ["café.py"])
        aliases = prdiff.legacy_file_hash_aliases(raw)
        self.assertEqual(prdiff.normalize_stored_file_hashes(stored, current, aliases), current)
        self.assertEqual(prdiff.changed_files_by_hash(current, stored, aliases), [])

    def test_legacy_index_aliases_cover_every_available_width(self):
        path = "src/auth.ts"
        old, new = "ab" * 20, "cd" * 20

        def diff_at_width(width, new_width=None):
            header = f"index {old[:width]}..{new[:new_width or width]} 100644\n"
            return SAMPLE_DIFF_V1.replace(f"--- a/{path}", f"{header}--- a/{path}")

        full_diff = diff_at_width(40)
        current = prdiff.file_diff_hashes(full_diff)
        aliases = prdiff.legacy_file_hash_aliases(full_diff)
        for width in range(7, 41):
            with self.subTest(width=width):
                stored = prdiff.legacy_file_diff_hashes(diff_at_width(width))
                self.assertEqual(aliases.get((path, stored[path])), path)
                self.assertEqual(prdiff.changed_files_by_hash(current, stored, aliases), [])

        shortened = prdiff.legacy_file_diff_hashes(diff_at_width(8))
        self.assertEqual(prdiff.legacy_file_hash_aliases(diff_at_width(8, 9)).get(
            (path, shortened[path])), path)

    def test_file_diff_hashes_and_incremental_detection(self):
        h1 = prdiff.file_diff_hashes(SAMPLE_DIFF_V1)
        h2 = prdiff.file_diff_hashes(SAMPLE_DIFF_V2)

        # First turn (no previous hashes) -> all files
        self.assertEqual(prdiff.changed_files_by_hash(h1, None), ["src/auth.ts", "src/ui.tsx"])
        # Pure rebase (identical per-file chunks) -> empty list
        self.assertEqual(prdiff.changed_files_by_hash(h1, dict(h1)), [])
        # Partial update + new file -> only changed & new files
        self.assertEqual(prdiff.changed_files_by_hash(h2, h1), ["src/ui.tsx", "src/new.ts"])

    def test_hunk_line_ranges_and_filter_diff(self):
        ranges = prdiff.hunk_line_ranges(SAMPLE_DIFF_V1)
        self.assertEqual(ranges["src/auth.ts"], [(10, 13)])
        self.assertEqual(ranges["src/ui.tsx"], [(5, 6)])

        filtered = prdiff.filter_diff_by_files(SAMPLE_DIFF_V1, {"src/ui.tsx"})
        self.assertNotIn("src/auth.ts", filtered)
        self.assertIn("src/ui.tsx", filtered)

    def test_pack_ordered_prioritizes_explicit_file_order(self):
        packed, manifest, included, omitted = prdiff.pack_ordered(
            SAMPLE_DIFF_V2,
            budget=220,
            ordered_files=["src/new.ts", "src/auth.ts", "src/ui.tsx"],
        )
        self.assertIn("src/new.ts", included)
        self.assertIn("src/new.ts", packed)
        self.assertTrue(len(omitted) >= 1)
        self.assertIn("[미포함]", manifest)

    def test_worktree_path_isolation_across_slots_and_stages(self):
        p_legacy = worktree.worktree_path_for("zigbang/ceo-client", 12, "abcdef1234567890")
        p_slot1 = worktree.worktree_path_for("zigbang/ceo-client", 12, "abcdef1234567890", attempt_id="att1", slot="primary")
        p_slot2 = worktree.worktree_path_for("zigbang/ceo-client", 12, "abcdef1234567890", attempt_id="att1", slot="adversarial")
        p_verify = worktree.worktree_path_for("zigbang/ceo-client", 12, "abcdef1234567890", attempt_id="att1", slot="verify")
        p_recheck = worktree.worktree_path_for("zigbang/ceo-client", 12, "abcdef1234567890", attempt_id="att1", slot="commenter-recheck")

        paths = {p_legacy, p_slot1, p_slot2, p_verify, p_recheck}
        self.assertEqual(len(paths), 5)
        for p in paths:
            self.assertIn("zigbang__ceo-client__pr12__", p)


if __name__ == "__main__":
    unittest.main()
