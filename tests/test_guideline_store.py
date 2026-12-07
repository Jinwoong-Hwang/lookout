import itertools
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from src import (commenter, config, dashboard, db, engines, ghclient, guideline_store,
                 guidelines, handler, model_catalog, pr_classifier, prdiff, review_store, reviewer, tick,
                 verifier, worktree)

REPO = "owner/example"
HEAD = "a" * 40
ROOT = Path(__file__).resolve().parents[1]
LENS = "30-stages/review-lens.md"
VERIFY = "30-stages/verify.md"
POLICY = "policy.override.json"
CODE_DIFF = (
    "diff --git a/src/example.py b/src/example.py\n"
    "--- a/src/example.py\n+++ b/src/example.py\n"
    "@@ -1,1 +1,1 @@\n-old()\n+new()\n"
)


class GuidelineStoreTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "lookout"
        self.builtin = self.home / "guidelines"
        self.custom = self.home / "custom" / "guidelines"
        self.lkg = self.home / ".lookout-state" / "lkg" / "guidelines.lkg.json"
        shutil.copytree(ROOT / "guidelines", self.builtin)
        self.enterContext(mock.patch.object(config, "HERMES_HOME", str(self.home)))
        self.enterContext(mock.patch.dict(config.CFG, {
            "custom_dir": "custom",
            "reviews_dir": str(self.root / "reviews"),
            "db_path": str(self.root / "lookout.sqlite"),
        }))
        self.enterContext(mock.patch.object(guideline_store.LOG, "warning"))
        self.enterContext(mock.patch.object(engines, "availability", return_value={
            "claude": {"ready": True}, "codex": {"ready": True}, "agy": {"ready": False},
        }))
        self.enterContext(mock.patch.object(engines, "codex_models", return_value=[
            {"slug": "gpt-6.2-sol", "efforts": ["high", "xhigh"]},
        ]))

    def patch_policy(self, patch):
        guideline_store.default_store().write_file(POLICY, json.dumps(patch))

    def test_layer_sources_and_explicit_directory_isolation(self):
        rel = "10-domains/logic-state-async.md"
        baseline = guidelines.load_policy()
        store = guideline_store.default_store()
        self.assertEqual(store.source(rel), "builtin")
        self.assertEqual(guideline_store.guidelines_source(), "builtin")
        store.write_file(rel, "Replacement checklist.\n")
        store.write_file("10-domains/custom_check.md", "Custom-only checklist.\n")
        self.patch_policy({"types": {"custom_check": {}}})
        merged = guidelines.load_policy()
        self.assertEqual(store.source(rel), "override")
        self.assertEqual(store.source("10-domains/custom_check.md"), "custom")
        self.assertEqual(store.source("10-domains/missing.md"), None)
        self.assertEqual(store.read(rel), "Replacement checklist.\n")
        self.assertEqual(guideline_store.guidelines_source(), "override")
        self.assertEqual(guidelines.load_policy(self.builtin), baseline)
        self.assertNotEqual(guidelines.guidelines_hash(merged), guidelines.guidelines_hash(baseline))
        with self.assertRaisesRegex(guidelines.GuidelineError, "custom_check.md"):
            guidelines.guidelines_hash(merged, self.builtin)
        self.assertNotIn("custom_check", baseline["types"])

    def test_cache_detects_atomic_replacement_even_with_preserved_mtime(self):
        store = guideline_store.default_store()
        rel = "10-domains/domain-spec.md"
        store.write_file(rel, "first")
        initial = store.load_policy()
        path = self.custom / rel
        old = path.stat()
        swap = self.root / "replacement"
        swap.write_text("later")
        os.utime(swap, ns=(old.st_atime_ns, old.st_mtime_ns))
        os.replace(swap, path)
        self.assertEqual(store.read(rel), "later")
        self.assertEqual(initial.guideline_files[rel], "first")

    def test_path_allowlist_and_symlinks_include_parent_of_new_file(self):
        store = guideline_store.default_store()
        for rel in ("../outside.md", "/tmp/outside.md", "policy.json", "extra.json", "00-core/sub/a.md",
                    "20-engines/notes.txt", "30-stages/diagnostic.md", "30-stages/comment-digest.md",
                    "30-stages/relax-infer.md", "30-stages/relax-review.md"):
            with self.subTest(rel=rel), self.assertRaises(guidelines.GuidelineError):
                store.write_file(rel, "no")
        with self.assertRaisesRegex(guidelines.GuidelineError, "128 KiB"):
            store.write_file("10-domains/example.md", "가" * (guideline_store.MAX_OVERRIDE_BYTES // 3 + 1))

        outside = self.root / "outside"
        outside.mkdir()
        (outside / "domain-spec.md").write_text("outside content")
        self.custom.mkdir(parents=True)
        domain_dir = self.custom / "10-domains"
        domain_dir.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(guidelines.GuidelineError, "symlink"):
            store.write_file("10-domains/new_file.md", "must not escape")
        self.assertFalse((outside / "new_file.md").exists())
        self.assertEqual(store.load_policy().guidelines_source, "builtin_fallback")
        domain_dir.unlink()
        domain_dir.mkdir()
        (domain_dir / "domain-spec.md").symlink_to(outside / "domain-spec.md")
        self.assertTrue(any(item["file"] == "10-domains/domain-spec.md" for item in store.validate()))
        self.assertNotEqual(store.read("10-domains/domain-spec.md"), "outside content")
        with self.assertRaisesRegex(guidelines.GuidelineError, "symlink"):
            store.write_file("10-domains/domain-spec.md", "must not escape")

    def test_builtin_symlink_escape_and_isolated_policy_path_are_rejected(self):
        outside = self.root / "outside.json"
        builtin_policy = self.builtin / "policy.json"
        builtin_policy.replace(outside)
        builtin_policy.symlink_to(outside)
        with self.assertRaisesRegex(guidelines.GuidelineError, "escapes"):
            guidelines.load_policy(self.builtin)
        with self.assertRaises(guidelines.GuidelineError):
            guidelines.load_policy()

    def test_all_allowed_policy_keys_and_list_patches(self):
        self.patch_policy({
            "budgets": {"max_findings": 12},
            "large_pr": {"max_changed_files": 40},
            "exclude_globs": {"add": ["assets/*.bin"], "remove": ["*.lock"]},
            "coverage_exempt_globs": ["generated/**"],
            "types": {
                "logic_state_async": {"path_globs": ["**/*.py"], "title_prefix": {"add": ["runtime:"]},
                                      "added_line_regex": {"add": ["signal"], "remove": ["not present"]}},
                "zz_audit": {}, "aa_audit": {},
            },
            "domain_priority": list(guidelines.load_policy()["domain_priority"]),
            "comment_intros": {"reminder": "Pinned reminder."},
            "risk_signals": {"env_secret_ci": {"path_globs": ["infra/.secret*"]}},
        })
        store = guideline_store.default_store()
        store.write_file("10-domains/zz_audit.md", "Last custom domain.")
        store.write_file("10-domains/aa_audit.md", "First custom domain.")
        policy = store.load_policy()
        self.assertEqual(store.validate(), [])
        self.assertEqual(policy["budgets"]["max_findings"], 12)
        self.assertEqual(policy["large_pr"]["max_changed_files"], 40)
        self.assertIn("assets/*.bin", policy["exclude_globs"])
        self.assertNotIn("*.lock", policy["exclude_globs"])
        self.assertEqual(policy["coverage_exempt_globs"], ["generated/**"])
        self.assertEqual(policy["domain_priority"][-2:], ["aa_audit", "zz_audit"])
        self.assertEqual(policy["types"]["aa_audit"]["guideline"], "10-domains/aa_audit.md")
        self.assertEqual(policy["types"]["logic_state_async"]["path_globs"], ["**/*.py"])
        self.assertIn("runtime:", policy["types"]["logic_state_async"]["title_prefix"])
        self.assertIn("signal", policy["types"]["logic_state_async"]["added_line_regex"])
        self.assertEqual(policy["comment_intros"]["reminder"], "Pinned reminder.")

    def test_forbidden_keys_are_reported_together(self):
        keys = {"version", "profile_scope", "core_guidelines", "engine_guidelines", "stage_guidelines",
                "portable_bundles", "stages", "tiers", "unrecognized"}
        self.patch_policy(dict.fromkeys(keys))
        problems = guideline_store.validate()
        self.assertEqual({item["field"] for item in problems}, keys)
        self.assertTrue(all(item["file"] == POLICY and item["severity"] == "error" for item in problems))
        self.assertEqual(guideline_store.guidelines_source(), "builtin_fallback")

    def test_policy_invariants_cover_slots_light_types_ranges_and_exclusion(self):
        original = json.loads((self.builtin / "policy.json").read_text())
        all_patterns = ["*", "**", "**/*", "*.*", "./**", "**/*.*"]
        self.patch_policy({
            "budgets": {"max_prompt_chars": 19_999, "max_diff_chars": 300_001, "max_findings": True},
            "large_pr": {"max_changed_files": 201, "max_changed_lines": 49},
            "exclude_globs": all_patterns,
            "types": {"NOT_VALID": {}, "text_only": {"guideline": "00-core/scope-and-blocking.md"}},
        })
        issues = guideline_store.validate()
        self.assertEqual(sum(i["field"] == "exclude_globs" for i in issues), len(all_patterns))
        self.assertTrue({"budgets.max_prompt_chars", "budgets.max_diff_chars", "budgets.max_findings",
                         "large_pr.max_changed_files", "large_pr.max_changed_lines", "types.NOT_VALID",
                         "types.text_only.guideline"} <= {issue["field"] for issue in issues})

        original["tiers"]["standard"]["reviewers"] = []
        original["tiers"]["light"]["allowed_types"].append("unknown")
        (self.builtin / "policy.json").write_text(json.dumps(original))
        issues = guideline_store.validate()
        self.assertTrue({"tiers.standard.reviewers", "tiers.light.allowed_types"} <= {i["field"] for i in issues})
        with self.assertRaises(guidelines.GuidelineError):
            guidelines.load_policy(self.builtin)

    def test_runtime_exclusion_guard_keeps_pr_eligible_for_review(self):
        self.patch_policy({"exclude_globs": ["src/*.py"]})
        policy = guidelines.load_policy()
        kwargs = dict(repo=REPO, pr_number=1, head_sha=HEAD, title="fix: runtime", author="dev",
                      head_ref="fix/run", base_ref="main", raw_diff=CODE_DIFF)
        with self.assertLogs(handler.LOG, "WARNING") as logs:
            plan, prompts = handler.plan_review(policy, **kwargs)
        self.assertIn("exclude every changed file", logs.output[0])
        self.assertEqual(plan["meta"]["changed_files"], ["src/example.py"])
        self.assertEqual(plan["meta"]["excluded_files"], [])
        self.assertIn("+new()", next(iter(prompts.values())))
        self.assertEqual(plan["guidelines_hash"], guidelines.guidelines_hash(policy))
        guideline_store.LOG.warning.assert_not_called()

    def test_risk_signals_allow_additions_only(self):
        baseline = guidelines.load_policy()["risk_signals"]
        self.patch_policy({"risk_signals": {
            "auth_token_boundary": {"path_globs": ["auth_ext/**"], "added_line_regex": {"add": ["oauth2"]}},
            "custom_risk": {"added_line_regex": ["dangerousCall"]},
        }})
        signals = guidelines.load_policy()["risk_signals"]
        self.assertEqual(signals[0]["path_globs"], baseline[0]["path_globs"] + ["auth_ext/**"])
        self.assertEqual(signals[0]["added_line_regex"], baseline[0]["added_line_regex"] + ["oauth2"])
        self.assertEqual(signals[-1]["id"], "custom_risk")
        for bad in ([], {"auth_token_boundary": {"path_globs": {"remove": baseline[0]["path_globs"]}}},
                    {"auth_token_boundary": {"enabled": False}}):
            with self.subTest(bad=bad):
                self.patch_policy({"risk_signals": bad})
                self.assertTrue(guideline_store.validate())
                self.assertEqual(guidelines.load_policy()["risk_signals"], signals)

    def test_disabled_domain_skipped_before_cap_and_routing_is_unchanged(self):
        baseline = guidelines.load_policy()
        disabled = baseline["domain_priority"][0]
        others = baseline["domain_priority"][1:3]
        self.patch_policy({"budgets": {"max_domain_guidelines": 1}, "types": {disabled: {"enabled": False}}})
        policy = guidelines.load_policy()
        files, omitted = guidelines.select_domain_guidelines(policy, [disabled, *others])
        self.assertEqual(files, [policy["types"][others[0]]["guideline"]])
        self.assertEqual(omitted, [others[1]])
        diff = CODE_DIFF.replace("src/example.py", "README.md")
        kwargs = dict(repo=REPO, pr_number=1, head_sha=HEAD, title="copy: typo", author="dev",
                      head_ref="fix/copy", base_ref="main", raw_diff=diff)
        before = pr_classifier.classify_pr(baseline, **kwargs)
        after = pr_classifier.classify_pr(policy, **kwargs)
        self.assertEqual(before["types"], after["types"])
        self.assertEqual(before["tier"], after["tier"])
        self.assertNotIn(policy["types"][disabled]["guideline"], guidelines.export_agent_bundle(policy)["files_included"])
        self.assertIn(policy["types"][disabled]["guideline"],
                      guidelines.export_agent_bundle(policy, domains=[disabled])["files_included"])

    def test_stage_tokens_report_all_contract_errors(self):
        store = guideline_store.default_store()
        good = store.load_policy()
        for stage, contract in guidelines.STAGE_TOKENS.items():
            rel = good["stage_guidelines"][stage]
            self.assertLessEqual(contract["required"], contract["allowed"])
            store.write_file(rel, "Invalid {UNKNOWN_TOKEN}")
        issues = store.validate()
        for stage in guidelines.STAGE_TOKENS:
            rel = good["stage_guidelines"][stage]
            messages = [problem["message"] for problem in issues if problem["file"] == rel]
            self.assertEqual(len(messages), 2)
            self.assertTrue(any("required" in message for message in messages))
            self.assertTrue(any("UNKNOWN_TOKEN" in message for message in messages))
        (self.builtin / LENS).write_text("Invalid {UNKNOWN_TOKEN}")
        explicit = guidelines.load_policy(self.builtin)
        with self.assertRaisesRegex(guidelines.GuidelineError, "stage token"):
            guidelines.assemble_review_lens_prompt(explicit, tokens={"UNKNOWN_TOKEN": "x"}, guidelines_dir=self.builtin)

    def test_regex_diagnostics_include_lengths_nested_and_invalid_patterns(self):
        self.patch_policy({"types": {"text_only": {"added_line_regex": ["x" * 501, "(a+)+", "(", r"\(a\)\+"]}}})
        issues = guideline_store.validate()
        self.assertEqual([item["field"] for item in issues], [
            "types.text_only.added_line_regex[0]",
            "types.text_only.added_line_regex[1]",
            "types.text_only.added_line_regex[2]",
        ])
        self.assertIn("500", issues[0]["message"])
        self.assertIn("nested", issues[1]["message"])

    def test_identical_lkg_is_not_rewritten_and_manual_deletion_clears_it(self):
        self.patch_policy({"budgets": {"max_findings": 12}})
        self.assertEqual(guidelines.load_policy()["budgets"]["max_findings"], 12)
        first = self.lkg.stat()
        self.patch_policy({"budgets": {"max_findings": 12}})
        guidelines.load_policy()
        self.assertEqual(first.st_ino, self.lkg.stat().st_ino)
        self.assertEqual(first.st_mtime_ns, self.lkg.stat().st_mtime_ns)
        (self.custom / POLICY).unlink()
        self.assertEqual(guideline_store.guidelines_source(), "builtin")
        self.assertFalse(self.lkg.exists())
        (self.custom / POLICY).write_text("{")
        self.assertEqual(guideline_store.guidelines_source(), "builtin_fallback")

    def test_lkg_is_loaded_in_fresh_process_and_invalidated_by_builtin_tree_change(self):
        self.patch_policy({"budgets": {"max_findings": 12}})
        guidelines.load_policy()
        (self.custom / POLICY).write_text("{")
        script = (
            "import json, sys; from src import config, guidelines; "
            "config.HERMES_HOME=sys.argv[1]; config.CFG['custom_dir']='custom'; "
            "p=guidelines.load_policy(); print(json.dumps([p.guidelines_source, p.guidelines_warning, "
            "p['budgets']['max_findings']]))"
        )
        def fresh_process():
            return json.loads(subprocess.check_output([sys.executable, "-c", script, str(self.home)],
                                                      cwd=ROOT, text=True))
        source, warning, budget = fresh_process()
        self.assertEqual((source, budget), ("lkg", 12))
        self.assertTrue(warning)
        diagnostic = self.builtin / "30-stages/diagnostic.md"
        diagnostic.write_bytes(diagnostic.read_bytes() + b"\n")
        source, warning, budget = fresh_process()
        self.assertEqual((source, budget), ("builtin_fallback", 8))
        self.assertTrue(warning)

    def test_unreferenced_file_reports_warning_and_remains_a_custom_file(self):
        store = guideline_store.default_store()
        store.write_file("10-domains/freeform.md", "Not wired to a domain.")
        self.assertEqual(store.source("10-domains/freeform.md"), "custom")
        self.assertEqual(store.validate()[0]["severity"], "warning")

    def test_git_isolation_trailing_slash_cache_and_non_git_install(self):
        git = config.resolve_bin("git")
        subprocess.run([git, "init", "-q", str(self.home)], check=True)
        (self.home / ".git" / "info" / "exclude").write_text("/local-guidelines/\n")
        with mock.patch.dict(config.CFG, {"custom_dir": "local-guidelines"}), \
                mock.patch.object(guideline_store.subprocess, "run", wraps=subprocess.run) as run:
            self.assertEqual(guideline_store.guidelines_source(), "builtin")
            self.assertEqual(guideline_store.guidelines_source(), "builtin")
            check_calls = [call.args[0] for call in run.call_args_list if "check-ignore" in call.args[0]]
            self.assertEqual(check_calls, [[git, "-C", os.path.realpath(self.home),
                                            "check-ignore", "-q", "--", "local-guidelines/"]])
            self.assertFalse((self.home / "local-guidelines").exists())
        self.custom.mkdir(parents=True)
        (self.custom / POLICY).write_text('{"budgets": {"max_findings": 12}}')
        self.assertEqual(guideline_store.guidelines_source(), "builtin_fallback")
        self.assertIn("Git must ignore custom/", guideline_store.guidelines_warning())
        self.assertFalse(self.lkg.exists())
        with mock.patch.dict(config.CFG, {"custom_dir": str(self.root / "external")}):
            self.patch_policy({"budgets": {"max_findings": 12}})
            self.assertEqual(guidelines.load_policy()["budgets"]["max_findings"], 12)
        shutil.rmtree(self.home / ".git")
        guideline_store._git_isolation_warning.cache_clear()
        guideline_store._default_store.cache_clear()
        self.assertEqual(guidelines.load_policy()["budgets"]["max_findings"], 12)

    def test_git_isolation_failure_never_loads_a_previous_lkg(self):
        self.patch_policy({"budgets": {"max_findings": 12}})
        guidelines.load_policy()
        subprocess.run([config.resolve_bin("git"), "init", "-q", str(self.home)], check=True)
        guideline_store._git_isolation_warning.cache_clear()
        guideline_store._default_store.cache_clear()
        policy = guidelines.load_policy()
        self.assertEqual(policy.guidelines_source, "builtin_fallback")
        self.assertEqual(policy["budgets"]["max_findings"], 8)

    def test_tick_logs_once_and_status_exposes_guideline_warning(self):
        self.patch_policy({"version": 1})
        with (mock.patch.object(tick, "run_fast_once", return_value=True),
              mock.patch.object(engines, "agy_models", return_value=[])):
            db.init()
            tick.main(["--fast"])
            tick.main(["--fast"])
            defaults = dashboard.build_review_defaults()
        with db.connect() as c:
            rows = c.execute("SELECT detail FROM events WHERE type='guidelines_warning'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(defaults["guidelines_source"], "builtin_fallback")
        self.assertEqual(json.loads(rows[0]["detail"])["warning"], defaults["guidelines_warning"])

    def test_startup_warning_dedup_is_per_type_and_keeps_changes(self):
        with (mock.patch.object(tick, "run_fast_once", return_value=True),
              mock.patch.object(model_catalog, "catalog_source", return_value="lkg") as source,
              mock.patch.object(model_catalog, "catalog_warning", return_value="first") as warning,
              mock.patch.object(guideline_store, "guidelines_status", return_value={
                  "guidelines_source": "lkg", "guidelines_warning": "first",
              })):
            tick.main(["--fast"])
            tick.main(["--fast"])
            source.return_value = "builtin_fallback"
            tick.main(["--fast"])
            warning.return_value = "changed"
            tick.main(["--fast"])
            tick.main(["--fast"])
            source.return_value = "lkg"
            warning.return_value = "first"
            tick.main(["--fast"])
        with db.connect() as c:
            rows = [(row["type"], json.loads(row["detail"])) for row in c.execute(
                "SELECT type, detail FROM events WHERE type IN ('catalog_warning', 'guidelines_warning') ORDER BY id",
            )]
        self.assertEqual(rows, [
            ("catalog_warning", {"source": "lkg", "warning": "first"}),
            ("guidelines_warning", {"source": "lkg", "warning": "first"}),
            ("catalog_warning", {"source": "builtin_fallback", "warning": "first"}),
            ("catalog_warning", {"source": "builtin_fallback", "warning": "changed"}),
            ("catalog_warning", {"source": "lkg", "warning": "first"}),
        ])

    def test_comment_intro_uses_current_policy_only_when_snapshot_is_missing(self):
        self.patch_policy({"comment_intros": {"blocking": "Current blocking intro."}})
        pinned = guidelines.load_policy()
        rows = [{"blocking_level": "blocking", "comment_id": "", "body": "{}",
                 "title": "Example", "file": "src/example.py", "line": 1, "fp": "fixture"}]
        kwargs = dict(repo=REPO, head_sha=HEAD, meta={})

        def intro(policy=None):
            return commenter.render_hybrid_bundle("dev", rows, gpolicy=policy, **kwargs).splitlines()[0]

        self.assertEqual(intro(pinned), intro())
        self.assertIn("Current blocking intro.", intro())
        self.patch_policy({"comment_intros": {"blocking": "New blocking intro."}})
        self.assertIn("New blocking intro.", intro())
        self.assertIn("Current blocking intro.", intro(pinned))
        with mock.patch.object(guidelines, "load_policy", side_effect=guidelines.GuidelineError("unavailable")):
            self.assertTrue(intro().endswith("기준으로 머지 전 확인·수정이 필요한 차단 항목을 정리했습니다."))
            self.assertIn("Current blocking intro.", intro(pinned))

    def test_single_letter_generic_is_portable(self):
        rel = "10-domains/logic-state-async.md"
        store = guideline_store.default_store()
        store.write_file(rel, "Example `Array<{T}>`.")
        self.assertEqual(store.validate(), [])
        exported = guidelines.export_agent_bundle(store.load_policy())
        self.assertIn("Array<{T}>", exported["references"]["10-logic-state-async.md"])

    def test_review_lens_cache_invalidated_by_template_and_model_settings_only(self):
        store = guideline_store.default_store()
        called = mock.Mock(return_value={"claims_to_verify": ["Check the state transition."]})
        override = mock.Mock(return_value={"engine": "claude", "model": "claude-sonnet-5-5", "effort": "low"})
        kwargs = dict(repo=REPO, pr_number=2, title="fix: runtime", author="dev", tier="deep_single",
                      pr_body="A detailed pull request explanation containing 40 or more characters.",
                      changed_files=["src/example.py"], risk_signals=[], run_json_fn=called, stage_cfg_override=override)
        def lens(settings):
            return handler.prepare_review_lens(store.load_policy(), **kwargs, stage_model_settings=settings)
        self.assertEqual(lens({"effort": "low"})["status"], "generated")
        store.write_file("10-domains/domain-spec.md", "A new domain checklist.")
        self.assertEqual(lens({"effort": "low"})["status"], "cached")
        self.assertEqual(override.call_count, 1)
        store.write_file(LENS, store.read(LENS) + "\nA revised lens question.\n")
        self.assertEqual(lens({"effort": "low"})["status"], "generated")
        self.assertIn("A revised lens question.", called.call_args.args[0])
        override.return_value["effort"] = "medium"
        self.assertEqual(lens({"effort": "medium"})["status"], "generated")
        self.assertEqual(lens({"effort": "medium"})["status"], "cached")
        self.assertEqual(called.call_count, 3)

    def test_attempt_snapshot_is_content_addressed_and_used_by_verifier_and_commenter(self):
        store = guideline_store.default_store()
        store.write_file(VERIFY, store.read(VERIFY) + "\nPinned verify adapter.\n")
        self.patch_policy({"comment_intros": {"non_blocking_only": "Pinned comment intro."}})
        db.init()

        def fake_run(prompt, **kwargs):
            if "Pinned verify adapter." in prompt:
                return {"confirmed": True, "reason": "Confirmed by the fixture."}
            return {"findings": [{
                "file": "src/example.py", "line": 1, "title": "A deterministic finding", "rule": "example",
                "severity": "high", "confidence": "high", "blocking_level": "blocking",
                "evidence_level": "code_verified", "problem": "Example problem.", "fix": "Example fix.",
                "exit_criteria": "Example exit criterion.", "verification": "Example evidence.",
            }]}

        with (db.connect() as c, mock.patch.object(ghclient, "_run", side_effect=AssertionError("unexpected gh")),
              mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": HEAD}),
              mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "dev", "assignees": []}),
              mock.patch.object(ghclient, "my_login", return_value="lookout"),
              mock.patch.object(ghclient, "collect_author_replies", return_value=[]),
              mock.patch.object(ghclient, "other_bot_findings", return_value=[]),
              mock.patch.object(ghclient, "list_review_comments", return_value=[]),
              mock.patch.object(prdiff, "fetch", return_value=CODE_DIFF),
              mock.patch.object(worktree, "make_worktree", return_value=str(self.root)),
              mock.patch.object(worktree, "local_file_diff", return_value=None),
              mock.patch.object(worktree, "remove_worktree"),
              mock.patch.object(engines, "run_json", side_effect=fake_run) as run,
              mock.patch.dict(config.CFG, {"dry_run_comments": True, "review_pipeline": "hybrid"})):
            key = "fixture:review"
            db.upsert_card(c, key, "review", REPO, 41, "reviewing", HEAD, "main", payload={
                "review_pipeline": "hybrid", "title": "fix: example", "author": "dev",
                "head_ref": "fix/example", "approval_state": {},
            })
            card = db.get_card(c, key)
            reviewer._process_hybrid(c, card, {})
            attempt = c.execute("SELECT guidelines_hash FROM review_attempts WHERE attempt_id=?", (key,)).fetchone()
            digest = attempt["guidelines_hash"]
            saved = Path(review_store.pr_dir(REPO, 41)) / f"guidelines-{digest[:16]}.json"
            data = json.loads(saved.read_text())
            self.assertEqual(set(data), {"guidelines_hash", "policy", "files"})
            self.assertEqual(data["guidelines_hash"], digest)
            self.assertIn("Pinned verify adapter.", data["files"][VERIFY])
            self.assertEqual(guidelines.guidelines_hash(review_store.attempt_guidelines(c, card)), digest)

            store.write_file(VERIFY, store.read(VERIFY).replace("Pinned verify adapter.", "Latest verify adapter."))
            self.patch_policy({"comment_intros": {"non_blocking_only": "Latest comment intro."}})
            self.assertNotEqual(guidelines.guidelines_hash(guidelines.load_policy()), digest)
            verifier.process(c, db.get_card(c, key))
            self.assertIn("Pinned verify adapter.", run.call_args.args[0])
            self.assertNotIn("Latest verify adapter.", run.call_args.args[0])
            commenter.process(c, db.get_card(c, key))
            draft = Path(review_store.turn_dir(REPO, 41, 1)) / "comment-draft.md"
            self.assertIn("Pinned comment intro.", draft.read_text())
            self.assertNotIn("Latest comment intro.", draft.read_text())

    def test_export_matrix_and_custom_domain_trigger_summary(self):
        baseline = guidelines.load_policy()
        for fmt, role, target in itertools.product(
            ("skill", "rules"), ("reviewer", "author", "both"), ("generic", "claude", "codex", "agy")
        ):
            with self.subTest(fmt=fmt, role=role, target=target):
                result = guidelines.export_agent_bundle(baseline, fmt=fmt, role=role, target=target)
                bundle = result["content"] if fmt == "rules" else result["skill_md"] + "".join(result["references"].values())
                self.assertFalse(guidelines._PLACEHOLDER_RE.findall(bundle))
        rel = "10-domains/custom_check.md"
        guideline_store.default_store().write_file(rel, "Custom checklist content.")
        self.patch_policy({"types": {"custom_check": {"trigger_summary": "When this custom check applies."}}})
        for fmt in ("skill", "rules"):
            result = guidelines.export_agent_bundle(guidelines.load_policy(), fmt=fmt)
            bundle = result.get("content") or result["skill_md"]
            self.assertIn("custom/guidelines/", bundle)
            self.assertIn(rel, bundle)
            self.assertIn(POLICY, bundle)
            self.assertIn("When this custom check applies.", bundle)
            self.assertIn(rel, result["files_included"])


class InstallerIsolationTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.root / "checkout"
        self.repo.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.git = config.resolve_bin("git")
        subprocess.run([self.git, "init", "-q", str(self.repo)], check=True)
        (self.repo / "macapp").mkdir()
        for name in ("install.sh", "macapp/build_app.sh"):
            script = self.repo / name
            script.write_text("#!/bin/bash\nexit 0\n")
            script.chmod(0o700)
        for name, status in (("launchctl", 0), ("lsof", 1)):
            script = self.bin / name
            script.write_text(f"#!/bin/bash\nexit {status}\n")
            script.chmod(0o700)
        for name in ("setup.sh", "update.sh", "config.example.json"):
            shutil.copy(ROOT / name, self.repo / name)
        self.env = {
            **os.environ, "PATH": os.pathsep.join([str(self.bin), str(Path(sys.executable).parent), os.environ["PATH"]]),
            "LOOKOUT_TEST_REAL_GIT": self.git,
            "LOOKOUT_TEST_GIT_ADD_LOG": str(self.root / "git-add.log"),
        }

    def run_script(self, name, *args):
        result = subprocess.run([str(self.repo / name), *args], cwd=self.repo, env=self.env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_setup_and_update_write_git_info_exclude_idempotently(self):
        (self.repo / "config.json").write_text("{}")
        self.run_script("setup.sh")
        self.run_script("setup.sh")
        exclude = self.repo / ".git/info/exclude"
        for entry in ("/custom/", "/.lookout-state/"):
            self.assertEqual(exclude.read_text().splitlines().count(entry), 1)
        exclude.unlink()
        self.install_git_fixture()
        self.run_script("update.sh", "--check")
        self.assertFalse(exclude.exists())
        self.run_script("update.sh")
        first = exclude.stat()
        self.run_script("update.sh", "--check")
        self.assertEqual(exclude.stat().st_mtime_ns, first.st_mtime_ns)
        self.run_script("update.sh")
        ignore = exclude.read_text().splitlines()
        self.assertEqual(ignore.count("/custom/"), 1)
        self.assertEqual(ignore.count("/.lookout-state/"), 1)

    def install_git_fixture(self, *, real_history=False):
        # Let the actual Git implementation run check-ignore, pathspec staging
        # and inspection. The history fixture uses an isolated local branch.
        self.env["LOOKOUT_TEST_REAL_HISTORY"] = "1" if real_history else "0"
        shim = self.bin / "git"
        shim.write_text("""#!/bin/bash
set -eu
case "$LOOKOUT_TEST_REAL_HISTORY:$1" in
  1:fetch) exit 0 ;;
  1:commit)
    parent=$("$LOOKOUT_TEST_REAL_GIT" rev-parse HEAD)
    tree=$("$LOOKOUT_TEST_REAL_GIT" write-tree)
    tip=$("$LOOKOUT_TEST_REAL_GIT" commit-tree "$tree" -p "$parent" -m fixture-backup)
    exec "$LOOKOUT_TEST_REAL_GIT" update-ref HEAD "$tip" "$parent" ;;
  1:add) ;;
  1:*) exec "$LOOKOUT_TEST_REAL_GIT" "$@" ;;
esac
case "$*" in
  'rev-parse --abbrev-ref HEAD') echo dev ;;
  'rev-list --count HEAD..origin/dev') echo 1 ;;
  'rev-list --count origin/dev..HEAD') echo 0 ;;
  'describe --tags --always '*) echo fixture ;;
  'diff --name-only HEAD..origin/dev') ;;
  '-C '*' --literal-pathspecs ls-tree '*) ;;
  'fetch '*|'checkout '*|'commit '*|'reset '*|'--no-pager log '*) ;;
  'add '*) printf '%s\n' "$@" > "$LOOKOUT_TEST_GIT_ADD_LOG"
           exec "$LOOKOUT_TEST_REAL_GIT" "$@" ;;
  *) exec "$LOOKOUT_TEST_REAL_GIT" "$@" ;;
esac
""")
        shim.chmod(0o700)

    def repo_git(self, *args):
        return subprocess.check_output([self.git, *args], env=self.env, cwd=self.repo, text=True).strip()

    def prepare_update_history(self):
        self.install_git_fixture(real_history=True)
        self.env.update({
            "GIT_AUTHOR_NAME": "Lookout Test", "GIT_AUTHOR_EMAIL": "lookout-test@example.invalid",
            "GIT_COMMITTER_NAME": "Lookout Test", "GIT_COMMITTER_EMAIL": "lookout-test@example.invalid",
        })
        (self.repo / ".gitignore").write_text("/config.json\n")
        tracked = self.repo / "tracked.txt"
        tracked.write_text("base\n")
        self.repo_git("symbolic-ref", "HEAD", "refs/heads/dev")
        self.repo_git("add", ".")
        base = self.repo_git("commit-tree", self.repo_git("write-tree"), "-m", "fixture-base")
        self.repo_git("update-ref", "HEAD", base)
        tracked.write_text("upstream\n")
        self.repo_git("add", "tracked.txt")
        upstream = self.repo_git("commit-tree", self.repo_git("write-tree"), "-p", base, "-m", "fixture-upstream")
        self.repo_git("update-ref", "refs/remotes/origin/dev", upstream)
        self.repo_git("reset", "--hard", "HEAD")
        tracked.write_text("local change\n")
        return upstream

    def backup_branch_after_update(self, upstream):
        self.assertEqual(self.repo_git("branch", "--show-current"), "dev")
        self.assertEqual(self.repo_git("rev-parse", "HEAD"), upstream)
        backup = self.repo_git("for-each-ref", "--format=%(refname:short)", "refs/heads/backup")
        self.assertTrue(backup.startswith("backup/pre-update-"), backup)
        self.assertEqual(self.repo_git("show", f"{backup}:tracked.txt"), "local change")
        return backup

    def test_update_default_existing_custom_preserves_files_and_finishes_backup(self):
        upstream = self.prepare_update_history()
        (self.repo / "config.json").write_text('{"custom_dir": "custom"}')
        guideline = self.repo / "custom/guidelines/10-domains/local_audit.md"
        guideline.parent.mkdir(parents=True)
        guideline.write_text("local guideline")
        self.run_script("update.sh")
        backup = self.backup_branch_after_update(upstream)
        self.assertEqual(guideline.read_text(), "local guideline")
        self.assertEqual(self.repo_git("ls-tree", "-r", "--name-only", backup, "--", "custom"), "")
        self.assertEqual((self.root / "git-add.log").read_text().splitlines(), ["add", "-A", "--", "."])

    def test_update_preserves_unignored_in_repo_symlink_to_external_custom_dir(self):
        upstream = self.prepare_update_history()
        outside = self.root / "outside"
        outside.mkdir()
        guideline = outside / "local.md"
        guideline.write_text("external guideline")
        alias = self.repo / "external-custom"
        alias.symlink_to(outside, target_is_directory=True)
        (self.repo / "config.json").write_text(json.dumps({"custom_dir": str(alias)}))
        self.run_script("update.sh")
        backup = self.backup_branch_after_update(upstream)
        self.assertTrue(alias.is_symlink())
        self.assertEqual((alias / "local.md").read_text(), "external guideline")
        self.assertEqual(self.repo_git("ls-tree", "-r", "--name-only", backup, "--", alias.name), "")
        self.assertIn(f":(top,exclude,literal){alias.name}", (self.root / "git-add.log").read_text().splitlines())

    def test_update_stages_regular_files_but_not_custom_or_state_paths(self):
        self.install_git_fixture()
        alt = self.repo / "local [guidelines]"
        alt.mkdir()
        (alt / "private.md").write_text("private")
        outside = self.root / "elsewhere"
        outside.mkdir()
        (outside / "private.md").write_text("external private")
        alias = self.repo / "outside-link"
        alias.symlink_to(outside, target_is_directory=True)
        for path in (self.repo / "custom", self.repo / ".lookout-state"):
            path.mkdir()
            (path / "private.md").write_text("private")
        (self.repo / ".gitignore").write_text("/config.json\n/outside-link\n")
        (self.repo / "work.txt").write_text("public work")
        config_path = self.repo / "config.json"
        config_path.write_text(json.dumps({"custom_dir": alt.name}))
        self.run_script("update.sh")
        indexed = subprocess.check_output([self.git, "ls-files"], cwd=self.repo, text=True).splitlines()
        self.assertIn("work.txt", indexed)
        self.assertFalse(any("private.md" in path for path in indexed))
        self.assertTrue((alt / "private.md").exists())
        (self.repo / ".gitignore").write_text("/config.json\n/outside-link\n/local [guidelines]/\n".replace("[", r"\["))
        config_path.write_text(json.dumps({"custom_dir": alias.name}))
        self.run_script("update.sh")
        self.assertEqual((outside / "private.md").read_text(), "external private")
        self.assertEqual((self.root / "git-add.log").read_text().splitlines(), ["add", "-A", "--", "."])

    def test_update_stops_before_backup_when_private_path_is_already_indexed(self):
        self.install_git_fixture()
        custom = self.repo / "custom"
        custom.mkdir()
        (custom / "private.md").write_text("staged material")
        subprocess.run([self.git, "add", "-f", "custom/private.md"], cwd=self.repo, check=True)
        result = subprocess.run([str(self.repo / "update.sh")], cwd=self.repo, env=self.env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Git tracks private Lookout files", result.stderr)
        self.assertFalse((self.root / "git-add.log").exists())
