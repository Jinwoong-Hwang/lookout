import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import db, ghclient, prdiff, worktree


def mkfile(path, adds=0, dels=0):
    body = "".join(f"+line{i}\n" for i in range(adds)) + "".join(f"-old{i}\n" for i in range(dels))
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n{body}"


class SplitByFileTest(unittest.TestCase):
    def test_counts_hunk_lines_and_ignores_the_header(self):
        # `--- a/x` / `+++ b/x` are header lines, not a deletion and an addition
        files = prdiff.split_by_file(mkfile("x.py", adds=3, dels=2))
        self.assertEqual([(p, a, d) for p, _, a, d in files], [("x.py", 3, 2)])

    def test_splits_on_diff_git_boundaries(self):
        files = prdiff.split_by_file(mkfile("a.py", 1) + mkfile("b/c.py", 2))
        self.assertEqual([p for p, _, _, _ in files], ["a.py", "b/c.py"])

    def test_empty_diff_yields_no_files(self):
        self.assertEqual(prdiff.split_by_file(""), [])


class PackTest(unittest.TestCase):
    def test_whole_diff_is_kept_when_it_fits(self):
        diff = mkfile("a.py", 2) + mkfile("b.py", 2)
        packed, manifest, omitted = prdiff.pack(diff, budget=10**6)
        self.assertEqual(packed, diff)
        self.assertEqual(omitted, 0)
        self.assertIn("전체 diff가 위에 포함됨", manifest)

    def test_files_are_never_cut_mid_chunk(self):
        diff = mkfile("a.py", 5) + mkfile("b.py", 500)
        packed, _, omitted = prdiff.pack(diff, budget=len(mkfile("a.py", 5)) + 10)
        self.assertEqual(omitted, 1)
        # every kept file must be a complete chunk from the original
        for path, chunk, _, _ in prdiff.split_by_file(packed):
            self.assertIn(chunk, diff, f"{path} was cut mid-file")

    def test_addition_files_win_the_budget_over_deletion_only_files(self):
        """A mass-deletion refactor must not starve the files with new behavior."""
        diff = mkfile("deleted_only.py", 0, 400) + mkfile("new_behavior.py", 5, 0)
        packed, manifest, omitted = prdiff.pack(diff, budget=400)
        kept = [p for p, _, _, _ in prdiff.split_by_file(packed)]
        self.assertEqual(kept, ["new_behavior.py"])
        self.assertEqual(omitted, 1)
        self.assertIn("[미포함] deleted_only.py", manifest)

    def test_manifest_lists_every_file_so_omissions_are_explicit(self):
        diff = mkfile("kept.py", 2) + mkfile("dropped.py", 0, 500)
        _, manifest, _ = prdiff.pack(diff, budget=len(mkfile("kept.py", 2)) + 10)
        self.assertIn("[포함]   kept.py (+2/-0)", manifest)
        self.assertIn("[미포함] dropped.py (+0/-500)", manifest)


class TargetFileTest(unittest.TestCase):
    def test_manifest_lists_all_files_in_original_order(self):
        raw = mkfile("z.py", 1, 2) + mkfile("a.py", 3)
        expected = "2 files changed, +4 / -2\nz.py (+1/-2)\na.py (+3/-0)"
        self.assertEqual(prdiff.file_manifest(raw), expected)
        for target in ("a.py", "z.py"):
            prdiff.pack_target_file(raw, target)
            self.assertEqual(prdiff.file_manifest(raw), expected)
        self.assertEqual(prdiff.file_manifest(""), "0 files changed, +0 / -0")

    def test_uses_local_diff_first_then_only_the_matching_raw_chunk(self):
        target = mkfile("a.py", 1)
        raw = mkfile("b.py", 5) + target
        local_target = target + " eight-line context\n"
        self.assertEqual(prdiff.pack_target_file(raw, "a.py", local_target_diff=local_target),
                         (local_target, False))
        self.assertEqual(prdiff.pack_target_file(raw, "a.py", local_target_diff=""), (target, False))

    def test_missing_target_uses_pr_context_even_if_every_chunk_exceeds_budget(self):
        raw = mkfile("a.py", 3)
        for target in ("", "caller.py"):
            self.assertEqual(prdiff.pack_target_file(raw, target), (raw, False))
        clipped, truncated = prdiff.pack_target_file(raw, "caller.py", budget=65)
        self.assertIn("이하 생략", clipped)
        self.assertLessEqual(len(clipped), 65)
        self.assertFalse(truncated)

    def test_target_clipping_is_bounded_and_labeled(self):
        raw = mkfile("a.py", 100)
        clipped, truncated = prdiff.pack_target_file(raw, "a.py", budget=120)
        self.assertEqual(len(clipped), 120)
        self.assertIn("diff --git a/a.py b/a.py", clipped)
        self.assertIn("이하 생략", clipped)
        self.assertTrue(truncated)

    def test_git_quoted_path_and_rename_destination(self):
        quoted = 'diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"\nold mode 100644\nnew mode 100755\n'
        rename = "diff --git a/x b/old.py b/z.py\nsimilarity index 100%\nrename from x b/old.py\nrename to z.py\n"
        self.assertEqual(prdiff.file_manifest(quoted + rename),
                         "2 files changed, +0 / -0\ncafé.py (+0/-0)\nz.py (+0/-0)")
        self.assertEqual(prdiff.pack_target_file(quoted + rename, "café.py"), (quoted, False))


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row
        self.c.executescript(db.SCHEMA)
        self.card_id = db.upsert_card(self.c, "review:1", "review", "owner/repo", 1,
                                      "intake", "head", base_sha="main")
        self.card = self.c.execute("SELECT * FROM cards WHERE id=?", (self.card_id,)).fetchone()
        self.old_diff, self.old_local = ghclient.pr_diff, worktree.local_diff
        self.enterContext(mock.patch.dict(prdiff.CFG, diff_source=" API_FIRST "))

    def tearDown(self):
        ghclient.pr_diff, worktree.local_diff = self.old_diff, self.old_local
        self.c.close()

    def _events(self, kind):
        return self.c.execute("SELECT COUNT(*) n FROM events WHERE type=?", (kind,)).fetchone()["n"]

    def test_over_sized_diff_falls_back_to_the_local_clone(self):
        def refuse(*_):
            raise ghclient.DiffTooLarge("406 diff exceeded maximum lines")

        ghclient.pr_diff = refuse
        worktree.local_diff = lambda *_: mkfile("a.py", 3)
        self.assertIn("a.py", prdiff.fetch(self.c, self.card))
        self.assertEqual(self._events("diff_local_fallback"), 1)

    def test_other_gh_errors_are_not_swallowed(self):
        def boom(*_):
            raise ghclient.GhError("network down")

        ghclient.pr_diff = boom
        with self.assertRaises(ghclient.GhError):
            prdiff.fetch(self.c, self.card)

    def test_truncation_is_recorded_as_an_event(self):
        ghclient.pr_diff = lambda *_: mkfile("a.py", 5) + mkfile("b.py", 900)
        prdiff.collect(self.c, self.card, budget=len(mkfile("a.py", 5)) + 10)
        self.assertEqual(self._events("diff_truncated"), 1)

    def test_no_event_when_everything_fits(self):
        ghclient.pr_diff = lambda *_: mkfile("a.py", 2)
        prdiff.collect(self.c, self.card)
        self.assertEqual(self._events("diff_truncated"), 0)

    def test_api_first_does_not_try_local_primary(self):
        ghclient.pr_diff = lambda *_: "api diff"
        with mock.patch.object(worktree, "local_diff_with_base") as local:
            self.assertEqual(prdiff.fetch(self.c, self.card), "api diff")
        local.assert_not_called()
        self.assertEqual(self._events("diff_api_fallback"), 0)


class LocalFirstTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.repo_dir = Path(tmp, "owner__repo")
        self.repo_dir.mkdir()
        self.enterContext(mock.patch.dict(prdiff.CFG, repo_cache_dir=tmp))
        prdiff.CFG.pop("diff_source", None)  # Exercise the default.
        self.git("init", "--quiet")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Lookout test")
        self.path = "a[1].py"
        self.original = "".join(f"line {n}\n" for n in range(1, 26))
        (self.repo_dir / self.path).write_text(self.original)
        self.base = self.commit_tree("common ancestor")
        (self.repo_dir / "only-on-base.py").write_text("from base\n")
        self.base_tip = self.commit_tree("base moved", self.base)
        (self.repo_dir / "only-on-base.py").unlink()
        (self.repo_dir / self.path).write_text(self.original.replace("line 13\n", "changed\n"))
        (self.repo_dir / "a1.py").write_text("neighbor\n")
        self.head = self.commit_tree("PR changes", self.base)
        self.c = sqlite3.connect(":memory:")
        self.addCleanup(self.c.close)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(db.SCHEMA)
        self.card_id = db.upsert_card(self.c, "review:1", "review", "owner/repo", 1,
                                      "intake", self.head, base_sha="main",
                                      payload={"title": "PR"})
        self.card = db.get_card(self.c, "review:1")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo_dir), *args], text=True).strip()

    def commit_tree(self, title, parent=None):
        self.git("add", "-A")
        tree = self.git("write-tree")
        parents = ("-p", parent) if parent else ()
        return self.git("commit-tree", tree, *parents, "-m", title)

    def test_local_primary_stores_merge_base_then_reuses_it_without_fetch(self):
        real_git = worktree._git
        fetches = []

        def git(repo_dir, *args, **kwargs):
            if args[0] == "fetch":
                # Simulate ref transport only. Commit checks, merge-base and diff use real Git.
                fetches.append(args[-1])
                if args[-1].startswith("+main:"):
                    self.git("update-ref", args[-1].split(":", 1)[1], self.base_tip)
                return subprocess.CompletedProcess(args, 0, "", "")
            return real_git(repo_dir, *args, **kwargs)

        with mock.patch.object(worktree, "_git", side_effect=git), \
             mock.patch.object(ghclient, "pr_diff", side_effect=AssertionError("used the API")) as api:
            first = prdiff.fetch(self.c, self.card)
            self.assertEqual(fetches, ["pull/1/head", "+main:refs/lookout/base/pr1"])
            payload = json.loads(db.get_card(self.c, self.card["key"])["payload"])
            self.assertEqual(payload, {"title": "PR", "merge_base_sha": self.base, "merge_base_head": self.head,
                                       "merge_base_base_ref": "main"})
            self.assertEqual(self.git("for-each-ref", "refs/lookout/base/"), "")
            self.assertIn("+changed", first)
            self.assertNotIn("only-on-base.py", first)
            self.assertNotIn(" line 5\n", first)

            # Reuse the same stale Row and require an offline diff on the second call.
            with mock.patch.object(worktree, "ensure_clone") as ensure:
                self.assertEqual(prdiff.fetch(self.c, self.card), first)
            ensure.assert_not_called()
            self.assertEqual(len(fetches), 2)
        api.assert_not_called()
        self.assertEqual([row["type"] for row in self.c.execute("SELECT type FROM events")],
                         ["diff_local_primary"])

    def test_missing_base_branch_uses_origin_head(self):
        self.git("update-ref", "refs/remotes/origin/main", self.base_tip)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        real_git = worktree._git

        def git(repo_dir, *args, **kwargs):
            if args[0] == "fetch":
                if args[-1].startswith("+gone:"):
                    return subprocess.CompletedProcess(args, 128, "", "fatal: couldn't find remote ref gone")
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[:2] == ("remote", "set-head"):
                return subprocess.CompletedProcess(args, 0, "", "")
            return real_git(repo_dir, *args, **kwargs)

        with mock.patch.object(worktree, "_git", side_effect=git):
            diff, merge_base = worktree.local_diff_with_base("owner/repo", 1, self.head, "gone")
        self.assertEqual(merge_base, self.base)
        self.assertIn("+changed", diff)
        self.assertNotIn("only-on-base.py", diff)

    def test_target_diff_reads_eight_context_lines_for_literal_path(self):
        diff = worktree.local_file_diff("owner/repo", self.base, self.head, self.path)
        self.assertIn(" line 5\n", diff)
        self.assertIn(" line 21\n", diff)
        self.assertIn("+changed", diff)
        self.assertNotIn("neighbor", diff)
        self.assertEqual(worktree.local_file_diff("owner/repo", self.base, self.head, "caller.py"), "")
        self.assertIsNone(worktree.local_file_diff("owner/repo", "0" * 40, self.head, self.path))

    def test_renamed_target_has_one_hunk_and_eight_context_lines(self):
        old = self.repo_dir / "old [name].py"
        new = self.repo_dir / "new [name].py"
        original = "".join(f"line-{n:03d}\n" for n in range(1, 401))
        old.write_text(original)
        base = self.commit_tree("add old path", self.base)
        old.rename(new)
        new.write_text(original.replace("line-200", "edited-200"))
        head = self.commit_tree("rename and edit one line", base)
        raw = self.git("diff", "-M", base, head)
        old_path = prdiff.rename_sources(raw)[new.name]
        self.assertEqual(old_path, old.name)
        local = worktree.local_file_diff("owner/repo", base, head, new.name, old_path=old_path)
        packed, truncated = prdiff.pack_target_file(raw, new.name, local_target_diff=local)
        self.assertFalse(truncated)
        self.assertIn(f"rename from {old.name}", packed)
        self.assertIn(f"rename to {new.name}", packed)
        self.assertIn(" line-192\n", packed)
        self.assertIn(" line-208\n", packed)
        self.assertEqual(packed.count("\n@@ "), 1)
        self.assertEqual([(a, d) for _, _, a, d in prdiff.split_by_file(packed)], [(1, 1)])

    def test_cache_with_missing_blob_retries_local_then_returns_local_diff(self):
        db.merge_payload(self.c, self.card_id, {"merge_base_sha": self.base, "merge_base_head": self.head,
                                               "merge_base_base_ref": "main"})
        blob = self.git("rev-parse", f"{self.head}:{self.path}")
        (self.repo_dir / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
        self.assertIsNone(worktree.local_file_diff("owner/repo", self.base, self.head, self.path))
        real_git = worktree._git
        calls = []

        def git(repo_dir, *args, **kwargs):
            calls.append((args[0], kwargs.get("offline", False)))
            if args[0] == "fetch":
                if args[-1].startswith("+main:"):
                    self.git("update-ref", args[-1].split(":", 1)[1], self.base_tip)
                    self.assertEqual(self.git("hash-object", "-w", "--", self.path), blob)
                return subprocess.CompletedProcess(args, 0, "", "")
            return real_git(repo_dir, *args, **kwargs)

        with mock.patch.object(worktree, "_git", side_effect=git), \
             mock.patch.object(ghclient, "pr_diff", side_effect=AssertionError("API fallback used")) as api:
            self.assertIn("+changed", prdiff.fetch(self.c, self.card))
        self.assertEqual([offline for cmd, offline in calls if cmd == "diff"], [True, False])
        self.assertEqual([cmd for cmd, _ in calls].count("fetch"), 2)
        api.assert_not_called()

    def test_new_head_does_not_reuse_previous_merge_base(self):
        db.merge_payload(self.c, self.card_id, {"merge_base_sha": self.base, "merge_base_head": "old-head",
                                               "merge_base_base_ref": "main"})
        with mock.patch.object(worktree, "local_diff_with_base", return_value=("new diff", self.base)) as local:
            self.assertEqual(prdiff.fetch(self.c, self.card), "new diff")
        local.assert_called_once_with("owner/repo", 1, self.head, "main", cached_merge_base="")
        self.assertEqual(json.loads(db.get_card(self.c, self.card["key"])["payload"])["merge_base_head"], self.head)

    def test_retarget_at_same_head_invalidates_previous_base(self):
        db.merge_payload(self.c, self.card_id, {"merge_base_sha": self.base, "merge_base_head": self.head,
                                               "merge_base_base_ref": "main"})
        self.c.execute("UPDATE cards SET base_sha='release' WHERE id=?", (self.card_id,))
        with mock.patch.object(worktree, "local_diff_with_base", return_value=("retargeted diff", self.head)) as local:
            prdiff.fetch(self.c, self.card)
            prdiff.fetch(self.c, self.card)
        self.assertEqual(local.call_args_list, [
            mock.call("owner/repo", 1, self.head, "release", cached_merge_base=""),
            mock.call("owner/repo", 1, self.head, "release", cached_merge_base=self.head),
        ])
        payload = json.loads(db.get_card(self.c, self.card["key"])["payload"])
        self.assertEqual(prdiff.merge_base_for_head(payload, self.head, "release"), self.head)
        self.assertEqual(prdiff.merge_base_for_head(payload, self.head, "main"), "")

    def test_git_environment_uses_unlocalized_diagnostics(self):
        with mock.patch.object(worktree.config, "subprocess_env", return_value={"LC_ALL": "ko_KR.UTF-8"}):
            self.assertEqual(worktree._git_env()["LC_ALL"], "C")

    def test_local_failure_falls_back_to_api(self):
        with mock.patch.object(worktree, "local_diff_with_base", side_effect=RuntimeError("no merge base")), \
             mock.patch.object(ghclient, "pr_diff", return_value="api diff") as api:
            self.assertEqual(prdiff.fetch(self.c, self.card), "api diff")
        api.assert_called_once_with("owner/repo", 1)
        self.assertEqual(self.c.execute("SELECT type FROM events").fetchone()["type"], "diff_api_fallback")

    def test_api_oversize_after_local_failure_still_uses_the_legacy_fallback(self):
        with mock.patch.object(worktree, "local_diff_with_base", side_effect=RuntimeError("local failure")), \
             mock.patch.object(ghclient, "pr_diff", side_effect=ghclient.DiffTooLarge("oversize")), \
             mock.patch.object(worktree, "local_diff", return_value="legacy local") as legacy:
            self.assertEqual(prdiff.fetch(self.c, self.card), "legacy local")
        legacy.assert_called_once_with("owner/repo", 1, self.head, "main")

    def test_missing_head_skips_local_primary(self):
        self.c.execute("UPDATE cards SET head_sha='' WHERE id=?", (self.card_id,))
        with mock.patch.object(worktree, "local_diff_with_base") as local, \
             mock.patch.object(ghclient, "pr_diff", return_value="api diff"):
            self.assertEqual(prdiff.fetch(self.c, db.get_card(self.c, self.card["key"])), "api diff")
        local.assert_not_called()
        self.assertEqual(self.c.execute("SELECT type FROM events").fetchone()["type"], "diff_api_fallback")


if __name__ == "__main__":
    unittest.main()


class PackPreferTest(unittest.TestCase):
    def _diff(self, sizes):
        out = []
        for path, n in sizes.items():
            out.append(f"diff --git a/{path} b/{path}\n@@ -1 +1 @@\n")
            out.append("+x" * n + "\n")
        return "".join(out)

    def test_preferred_file_is_included_even_when_it_blows_the_budget(self):
        """지적 하나를 판정하는 호출에서 정작 그 파일이 예산에 밀려 빠지면 무의미하다."""
        diff = self._diff({"big.ts": 4000, "other.ts": 100, "another.ts": 100})
        text, manifest, _ = prdiff.pack(diff, budget=500, prefer=["big.ts"])
        self.assertIn("a/big.ts", text)
        self.assertIn("[포함]   big.ts", manifest)

    def test_remaining_budget_still_goes_to_other_files(self):
        diff = self._diff({"target.ts": 50, "other.ts": 50, "huge.ts": 9000})
        text, _manifest, omitted = prdiff.pack(diff, budget=400, prefer=["target.ts"])
        self.assertIn("a/target.ts", text)
        self.assertIn("a/other.ts", text)
        self.assertNotIn("a/huge.ts", text)
        self.assertEqual(omitted, 1)

    def test_prefer_is_optional_and_changes_nothing_by_default(self):
        diff = self._diff({"a.ts": 50, "b.ts": 9000})
        self.assertEqual(prdiff.pack(diff, budget=400),
                         prdiff.pack(diff, budget=400, prefer=[]))


class FpLineMigrationTest(unittest.TestCase):
    """지문에서 줄 번호를 뺄 때 기존 행을 옮겨 놓지 않으면, 열려 있던 지적 전부가
    '처음 보는 지적' 이 되어 한 번씩 중복 게시된다."""

    def _conn(self):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        c.executescript(db.SCHEMA)
        return c

    def test_old_shape_is_rewritten(self):
        self.assertEqual(db._fp_without_line("o/r#1:src/a.ts:89-94:rule-x"),
                         "o/r#1:src/a.ts:rule-x")
        self.assertEqual(db._fp_without_line("o/r#1:pkg/src/a.ts:10:rule-x"),
                         "o/r#1:pkg/src/a.ts:rule-x")

    def test_new_shape_is_left_alone(self):
        self.assertIsNone(db._fp_without_line("o/r#1:src/a.ts:rule-x"))
        self.assertIsNone(db._fp_without_line("topic:123-4"))

    def test_rows_split_by_line_are_merged_keeping_the_newest(self):
        c = self._conn()
        card = db.upsert_card(c, "k", "review", "o/r", 1, "intake", "head")
        for line, status in (("89-94", "resolved"), ("87-94", "posted")):
            db.upsert_finding(c, card, "o/r", 1, "head", f"o/r#1:src/a.ts:{line}:same",
                              "제목", "{}", "src/a.ts", line, "medium", "high", status)
        c.execute("UPDATE findings SET updated_at=? WHERE line=?", (1.0, "89-94"))
        c.execute("UPDATE findings SET updated_at=? WHERE line=?", (2.0, "87-94"))

        db._drop_line_from_fps(c)

        rows = c.execute("SELECT fp, line, status FROM findings").fetchall()
        self.assertEqual(len(rows), 1, "같은 문제는 한 행으로 합쳐진다")
        self.assertEqual(rows[0]["fp"], "o/r#1:src/a.ts:same")
        self.assertEqual(rows[0]["line"], "87-94")     # 최근 갱신된 쪽
        self.assertEqual(rows[0]["status"], "posted")

    def test_migration_is_idempotent(self):
        c = self._conn()
        card = db.upsert_card(c, "k", "review", "o/r", 1, "intake", "head")
        db.upsert_finding(c, card, "o/r", 1, "head", "o/r#1:src/a.ts:10:r",
                          "제목", "{}", "src/a.ts", "10", "medium", "high", "posted")
        db._drop_line_from_fps(c)
        db._drop_line_from_fps(c)
        rows = c.execute("SELECT fp FROM findings").fetchall()
        self.assertEqual([r["fp"] for r in rows], ["o/r#1:src/a.ts:r"])


class PurgeKeepsOpenFindingsTest(unittest.TestCase):
    """재게시 쿨다운이 지적을 옛 카드에 남겨 두므로, archived 정리가 열려 있는 PR 의
    미해결 지적까지 지우기 시작했다(셀프 리뷰 3회차). 게시 여부와 보존 수명은 별개다."""

    def _conn(self):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        c.executescript(db.SCHEMA)
        return c

    def test_open_finding_survives_its_archived_card(self):
        c = self._conn()
        old = db.upsert_card(c, "old", "review", "o/r", 1, "archived", "h1")
        db.upsert_finding(c, old, "o/r", 1, "h1", "o/r#1:src/a.ts:open-one", "열림",
                          "{}", "src/a.ts", "1", "medium", "high", "posted")
        db.upsert_finding(c, old, "o/r", 1, "h1", "o/r#1:src/b.ts:done-one", "닫힘",
                          "{}", "src/b.ts", "2", "medium", "high", "resolved")
        c.execute("UPDATE cards SET updated_at=0 WHERE id=?", (old,))

        db.purge_old(c, days=1)

        rows = {r["fp"].rsplit(":", 1)[-1]: r["status"]
                for r in c.execute("SELECT fp, status FROM findings")}
        self.assertEqual(rows, {"open-one": "posted"})
        self.assertEqual(db.open_findings_count(c, "o/r", 1), 1)
        # 지적이 남은 카드는 함께 지우지 않는다 — 고아 finding 을 만들지 않기 위해
        self.assertIsNotNone(c.execute("SELECT 1 FROM cards WHERE id=?", (old,)).fetchone())

    def test_a_fully_closed_card_is_still_purged(self):
        c = self._conn()
        old = db.upsert_card(c, "old", "review", "o/r", 1, "archived", "h1")
        db.upsert_finding(c, old, "o/r", 1, "h1", "o/r#1:src/a.ts:done", "닫힘",
                          "{}", "src/a.ts", "1", "medium", "high", "resolved")
        c.execute("UPDATE cards SET updated_at=0 WHERE id=?", (old,))

        out = db.purge_old(c, days=1)

        self.assertEqual(out["findings"], 1)
        self.assertEqual(out["cards"], 1)


class PrDiffEscapeSequencesTest(unittest.TestCase):
    """gh 2.100+ 는 ESC 바이트가 든 diff 를 파이프로 내보내지 않는다. #10255 가 번들
    JS(ANSI 색 코드 포함)를 품은 패치 파일을 지우자 리뷰가 diff 단계에서 계속 죽었다."""

    REFUSED = ("the diff contains terminal escape sequences; "
               "pass --allow-escape-sequences to output it anyway")

    def _wire(self, respond):
        saved = ghclient._run
        self.addCleanup(setattr, ghclient, "_run", saved)
        calls = []

        class Proc:
            def __init__(self, rc, out="", err=""):
                self.returncode, self.stdout, self.stderr = rc, out, err

        def fake_run(args, check=True):
            calls.append(args)
            return Proc(*respond(args))

        ghclient._run = fake_run
        return calls

    def test_refused_diff_is_fetched_verbatim_on_retry(self):
        diff = mkfile("patches/x.patch", 0, 1).replace("old0", "\x1b[33mold0")
        calls = self._wire(lambda a: (0, diff) if "--allow-escape-sequences" in a
                           else (1, "", self.REFUSED))
        self.assertEqual(ghclient.pr_diff("o/r", 1), diff)
        self.assertEqual(len(calls), 2)

    def test_the_flag_is_not_sent_when_gh_does_not_ask_for_it(self):
        """플래그를 모르는 구버전 gh 에 붙이면 모든 diff 가 unknown flag 로 실패한다."""
        calls = self._wire(lambda a: (0, mkfile("a.py", 1)))
        ghclient.pr_diff("o/r", 1)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("--allow-escape-sequences", calls[0])

    def test_other_failures_still_raise_without_a_retry(self):
        calls = self._wire(lambda a: (1, "", "HTTP 502"))
        with self.assertRaises(ghclient.GhError):
            ghclient.pr_diff("o/r", 1)
        self.assertEqual(len(calls), 1)
