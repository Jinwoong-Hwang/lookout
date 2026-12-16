"""Tests for Slice 3: 0-LLM preview, ReDoS timeout, sandbox worker, A/B compare, and CLI."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from src import (
    cli,
    config,
    db,
    engines,
    ghclient,
    guideline_store,
    guideline_test,
    guideline_test_worker,
    guidelines,
    model_catalog,
)


SAMPLE_AUTH_DIFF = """\
diff --git a/src/auth/token.ts b/src/auth/token.ts
index 1111111..2222222 100644
--- a/src/auth/token.ts
+++ b/src/auth/token.ts
@@ -1,3 +1,6 @@
 export function verifyToken(raw: string) {
+  const accessToken = raw.trim();
+  if (!accessToken) return null;
+  return { Authorization: `Bearer ${accessToken}` };
 }
"""

SAMPLE_UI_DIFF = """\
diff --git a/src/components/Button.tsx b/src/components/Button.tsx
index 1111111..2222222 100644
--- a/src/components/Button.tsx
+++ b/src/components/Button.tsx
@@ -1,2 +1,4 @@
 export function Button() {
+  return <button aria-label="save">Save</button>;
 }
"""


def _init_temp_git_repo(repo_dir: Path) -> tuple[str, str]:
    """Create a minimal local git repo with main -> feature commit."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo_dir, check=True, env=env)
    (repo_dir / "src" / "components").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "components" / "Button.tsx").write_text("export function Button() { return null; }\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True, env=env)
    base_sha = subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True).strip()

    (repo_dir / "src" / "components" / "Button.tsx").write_text(
        'export function Button() {\n  return <button aria-label="save">Save</button>;\n}\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "feat: button"], cwd=repo_dir, check=True, env=env)
    head_sha = subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True).strip()
    return base_sha, head_sha


class GuidelineStoreHelpersTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="lookout-s3-store-")))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.builtin = self.root / "guidelines"
        shutil.copytree(config.path("guidelines"), self.builtin)
        self.override = self.root / "custom" / "guidelines"
        self.lkg = self.root / ".lookout-state" / "lkg" / "guidelines.lkg.json"
        self.store = guideline_store.GuidelineStore(self.builtin, self.override, lkg_path=self.lkg)

    def test_delete_file_list_files_and_lkg_cleanup(self):
        self.store.write_file("10-domains/ui-a11y-compat.md", "# Custom UI\nCheck focus trap.\n")
        self.store.load_policy()
        self.assertTrue(self.lkg.is_file())
        files = {f["path"]: f["source"] for f in self.store.list_files()}
        self.assertEqual(files["10-domains/ui-a11y-compat.md"], "override")
        self.assertEqual(files["00-core/scope-and-blocking.md"], "builtin")

        self.assertTrue(self.store.delete_file("10-domains/ui-a11y-compat.md"))
        self.assertFalse(self.store.delete_file("10-domains/ui-a11y-compat.md"))
        self.assertFalse(self.lkg.exists())
        self.assertEqual(self.store.source("10-domains/ui-a11y-compat.md"), "builtin")

    def test_init_custom_dir_idempotent_and_preserves_existing(self):
        with mock.patch.object(config, "HERMES_HOME", str(self.root)), \
                mock.patch.dict(config.CFG, {"custom_dir": "custom"}):
            res1 = guideline_store.init_custom_dir()
            ov = Path(res1["guidelines_dir"]) / "policy.override.json"
            self.assertTrue(ov.is_file())
            ov.write_text('{"budgets": {"max_findings": 5}}\n', encoding="utf-8")
            res2 = guideline_store.init_custom_dir()
            self.assertEqual(res2["created"], [])
            self.assertEqual(json.loads(ov.read_text(encoding="utf-8"))["budgets"]["max_findings"], 5)


class PreviewAndRedosTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="lookout-s3-prev-")))
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_offline_preview_matches_rules_disabled_and_draft_diff(self):
        # 0 network calls: diff_text passed directly
        res = guideline_test.preview_review_plan(
            repo="org/app",
            pr_number=42,
            title="feat: verify auth token",
            diff_text=SAMPLE_AUTH_DIFF,
            no_custom=True,
            offline=True,
            draft_files={
                "policy.override.json": json.dumps({
                    "types": {
                        "security_auth": {"enabled": False},
                        "custom_perf": {
                            "path_globs": ["**/auth/**"],
                            "title_prefix": [],
                            "added_line_regex": [],
                        },
                    },
                }),
                "10-domains/custom_perf.md": "# Custom Perf\nCheck token parsing overhead.\n",
            },
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["classification"]["tier"], "multi_agent")
        self.assertIn("security_auth", res["classification"]["pr_types"])
        self.assertIn("custom_perf", res["classification"]["pr_types"])
        self.assertIn("security_auth", res["domains"]["disabled"])
        self.assertIn("10-domains/custom_perf.md", res["domains"]["included"])
        self.assertNotIn("10-domains/security-auth-env.md", res["domains"]["included"])
        self.assertTrue(res["builtin_diff_summary"]["guidelines_hash_changed"])
        self.assertIn("10-domains/custom_perf.md", res["builtin_diff_summary"]["domains_added"])
        self.assertIn("10-domains/security-auth-env.md", res["builtin_diff_summary"]["domains_removed"])
        self.assertTrue(any(r["id"] == "auth_token_boundary" for r in res["classification"]["matched_rules"]))
        self.assertTrue(res["prompts"])
        self.assertGreater(res["prompts"][0]["chars"], 0)

    def test_preview_rejects_invalid_draft_and_nested_quantifier(self):
        res = guideline_test.preview_review_plan(
            repo="org/app",
            pr_number=7,
            title="fix: test",
            diff_text=SAMPLE_UI_DIFF,
            no_custom=True,
            offline=True,
            draft_files={
                "policy.override.json": json.dumps({
                    "types": {"ui_a11y_compat": {"added_line_regex": ["(a+)+$"]}},
                }),
            },
        )
        self.assertFalse(res["ok"])
        self.assertTrue(any("nested" in i["message"].lower() for i in res["validation"]))

    def test_regex_smoke_subprocess_times_out_cleanly(self):
        # Backtracking pattern without nested quantifiers: (a|a)* is static-passable, slow on 32 'a's + '!'
        issues = guideline_test.run_regex_smoke_in_subprocess(
            [{"field": "types.x.added_line_regex[0]", "pattern": r"^(a|a|a|a|a|a|a|a|a|a|a|a|a|a|a|a|a|a|a|a|a|a|a|a|a|a)+$"}],
            timeout=0.4,
        )
        self.assertEqual(len(issues), 1)
        self.assertIn("timed out", issues[0]["message"].lower())


class SandboxGuardsAndCompareTest(unittest.TestCase):
    def test_worker_refuses_sandbox_without_env_guard(self):
        env = {k: v for k, v in os.environ.items() if k != guideline_test.SANDBOX_ENV}
        proc = subprocess.run(
            [sys.executable, "-m", "src.guideline_test_worker", "--mode", "sandbox", "--spec", "/nonexistent.json"],
            capture_output=True,
            text=True,
            cwd=config.HERMES_HOME,
            env=env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn(guideline_test.SANDBOX_ENV, proc.stderr)

    def test_compare_findings_matching_and_levels(self):
        a = [
            {"file": "a.ts", "line": "10", "rule": "null-guard", "blocking_level": "blocking", "title": "Null"},
            {"file": "a.ts", "line": "40", "rule": "stale-state", "blocking_level": "blocking", "title": "Stale"},
            {"file": "b.ts", "line": "5", "rule": "only-in-a", "blocking_level": "nit", "title": "Old"},
        ]
        b = [
            {"file": "a.ts", "line": "12", "rule": "null-guard", "blocking_level": "blocking", "title": "Null"},
            {"file": "a.ts", "line": "41", "rule": "stale-state", "blocking_level": "non_blocking", "title": "Stale"},
            {"file": "c.ts", "line": "99", "rule": "new-bug", "blocking_level": "blocking", "title": "New"},
        ]
        diff = guideline_test.compare_findings(a, b)
        self.assertEqual(diff["summary"], {
            "a_total": 3, "b_total": 3, "added": 1, "removed": 1, "level_changed": 1, "unchanged": 1,
        })
        self.assertEqual(diff["level_changed"][0]["from_level"], "blocking")
        self.assertEqual(diff["level_changed"][0]["to_level"], "non_blocking")
        self.assertEqual(diff["added"][0]["rule"], "new-bug")
        self.assertEqual(diff["removed"][0]["rule"], "only-in-a")


class SandboxLifecycleAndLocalRepoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="lookout-s3-sbx-")))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_concurrency_lock_stale_recovery_and_cancel(self):
        sbx_dir = self.tmp / "sandbox"
        with mock.patch.object(guideline_test, "sandbox_root", return_value=sbx_dir):
            # 1) Active live PID blocks second start
            sbx_dir.mkdir(parents=True, exist_ok=True)
            guideline_test._atomic_write_json(
                guideline_test._active_meta_path(),
                {"run_id": "sbx-live-1", "pid": os.getpid(), "pgid": os.getpgid(os.getpid()),
                 "lease_until": time.time() + 600},
            )
            busy = guideline_test.start_sandbox_test("org/repo", 1, no_custom=True, engine="claude")
            self.assertFalse(busy["ok"])
            self.assertEqual(busy["error"], "busy")

            # 2) Dead PID is recovered cleanly and state.json marked failed
            dead_run_dir = sbx_dir / "sbx-dead-1"
            dead_run_dir.mkdir(parents=True, exist_ok=True)
            guideline_test._atomic_write_json(
                dead_run_dir / "state.json",
                {"run_id": "sbx-dead-1", "status": "running", "pid": 999999, "started_at": time.time() - 10},
            )
            guideline_test._atomic_write_json(
                guideline_test._active_meta_path(),
                {"run_id": "sbx-dead-1", "pid": 999999, "lease_until": time.time() + 600},
            )
            self.assertIsNone(guideline_test._reconcile_active_lock())
            recovered = guideline_test.read_sandbox_status("sbx-dead-1")
            self.assertEqual(recovered["status"], "failed")
            self.assertEqual(recovered["error"], "stale_worker_recovered")

            # 3) Cancel kills a real child process group cleanly
            sleeper = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                start_new_session=True,
            )
            try:
                pgid = os.getpgid(sleeper.pid)
                run_dir = sbx_dir / "sbx-cancel-1"
                run_dir.mkdir(parents=True, exist_ok=True)
                guideline_test._atomic_write_json(
                    run_dir / "state.json",
                    {"run_id": "sbx-cancel-1", "status": "running", "pid": sleeper.pid, "pgid": pgid,
                     "started_at": time.time()},
                )
                guideline_test._atomic_write_json(
                    guideline_test._active_meta_path(),
                    {"run_id": "sbx-cancel-1", "pid": sleeper.pid, "pgid": pgid, "lease_until": time.time() + 600},
                )
                res = guideline_test.cancel_sandbox_test("sbx-cancel-1")
                self.assertTrue(res["ok"])
                self.assertEqual(res["status"], "cancelled")
                sleeper.wait(timeout=3)
                self.assertIsNotNone(sleeper.poll())
                self.assertFalse(guideline_test._active_meta_path().exists())
            finally:
                if sleeper.poll() is None:
                    sleeper.kill()
                    sleeper.wait(timeout=3)

    def test_ab_local_repo_sandbox_compare_and_write_guard(self):
        local_repo = self.tmp / "local_repo"
        base_sha, head_sha = _init_temp_git_repo(local_repo)
        run_dir = self.tmp / "run_ab"
        run_dir.mkdir(parents=True, exist_ok=True)
        cand_ov = self.tmp / "cand_ov"
        cand_ov.mkdir(parents=True, exist_ok=True)
        # Candidate adds a risk_signal matching Button.tsx -> changes tier standard -> multi_agent
        (cand_ov / "policy.override.json").write_text(
            json.dumps({
                "risk_signals": {
                    "ui_button_risk": {"path_globs": ["**/components/Button.tsx"], "added_line_regex": []},
                },
            }),
            encoding="utf-8",
        )
        spec = {
            "run_id": "sbx-ab-test",
            "run_dir": str(run_dir),
            "shared_repos_dir": str(self.tmp / "shared_repos"),
            "base_db": str(run_dir / "base.sqlite"),
            "builtin_dir": os.path.realpath(config.path("guidelines")),
            "candidate_override_dir": str(cand_ov),
            "repo": "org/ui-app",
            "pr_number": 99,
            "compare": True,
            "no_custom": False,
            "auto_mode": False,
            "engine": "claude",
            "model_axis": "base",
            "local_repo": str(local_repo),
            "base_ref": base_sha,
            "head_sha": head_sha,
            "title": "feat: add save button",
        }
        spec_path = run_dir / "spec.json"
        guideline_test._atomic_write_json(spec_path, spec)
        guideline_test._atomic_write_json(run_dir / "state.json", {"run_id": "sbx-ab-test", "status": "running"})

        call_count = {"n": 0}

        def fake_run_json(prompt="", *_args, **_kw):
            call_count["n"] += 1
            low = prompt.lower()
            if '"bullets"' in low or "review lens" in low:
                return {"bullets": ["버튼 type 속성 점검"]}
            if "confirmed" in low and "verdict" not in low:
                return {"confirmed": True, "blocking_level": "non_blocking", "reason": "ok"}
            # Return 1 finding only on candidate arm (whose prompt includes lens bullet or ui_button_risk)
            if "버튼 type 속성 점검" not in prompt and "ui_button_risk" not in prompt:
                return {"findings": [], "summary": "clean"}
            return {
                "findings": [{
                    "file": "src/components/Button.tsx",
                    "line": "2",
                    "rule": "missing-type-attr",
                    "title": "button type 누락",
                    "severity": "medium",
                    "blocking_level": "non_blocking",
                    "confidence": "high",
                    "evidence_level": "code_verified",
                    "evidence": "src/components/Button.tsx:2",
                    "problem": "form 내부에서 submit 기본 동작 위험",
                    "fix": 'type="button" 명시',
                    "exit_criteria": 'type="button" 추가',
                }],
                "summary": "1 finding",
            }

        orig_cfg = dict(config.CFG)
        sbx_dir = self.tmp / "sandbox"
        try:
            with mock.patch.dict(os.environ, {guideline_test.SANDBOX_ENV: "1"}), \
                    mock.patch.object(guideline_test, "sandbox_root", return_value=sbx_dir), \
                    mock.patch.object(engines, "availability", return_value={
                        e: {"installed": True, "logged_in": True, "ready": True} for e in engines.ENGINES
                    }), \
                    mock.patch.object(engines, "run_json", side_effect=fake_run_json):
                rc = guideline_test_worker._mode_sandbox(str(spec_path))
            self.assertEqual(rc, 0)
            st = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(st["status"], "done")
            self.assertTrue(st["tier_changed"])
            self.assertEqual(st["arm_a"]["tier"], "standard")
            self.assertEqual(st["arm_b"]["tier"], "multi_agent")
            self.assertEqual(st["comparison"]["summary"]["a_total"], 0)
            self.assertEqual(st["comparison"]["summary"]["b_total"], 1)
            self.assertEqual(st["comparison"]["summary"]["added"], 1)
            self.assertTrue(st["pr_unchanged"])
        finally:
            config.CFG.clear()
            config.CFG.update(orig_cfg)


class CliModelsAndGuidelinesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="lookout-s3-cli-")))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_models_list_and_validate_cli(self):
        code, out, _ = self._run_cli(["models", "list", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertIn("effort_contracts", data["catalog"])
        self.assertIn("medium", data["catalog"]["effort_contracts"]["gpt-6.2-sol"])

        code2, out2, _ = self._run_cli(["models", "validate", "--json"])
        self.assertEqual(code2, 0)
        self.assertTrue(json.loads(out2)["ok"])

    def test_guidelines_status_validate_preview_and_test_cli(self):
        code, out, _ = self._run_cli(["guidelines", "status", "--json"])
        self.assertEqual(code, 0)
        st = json.loads(out)
        self.assertIn("guidelines_hash", st)

        code_v, out_v, _ = self._run_cli(["guidelines", "validate", "--json"])
        self.assertEqual(code_v, 0)
        self.assertTrue(json.loads(out_v)["ok"])

        diff_file = self.tmp / "sample.diff"
        diff_file.write_text(SAMPLE_UI_DIFF, encoding="utf-8")
        code_p, out_p, _ = self._run_cli([
            "guidelines", "preview", "org/app", "12",
            "--diff-file", str(diff_file), "--title", "ui: save button", "--no-custom", "--json",
        ])
        self.assertEqual(code_p, 0)
        prev = json.loads(out_p)
        self.assertTrue(prev["ok"])
        self.assertIn("ui_a11y_compat", prev["classification"]["pr_types"])

        fake_start = {
            "ok": True, "run_id": "sbx-cli-1", "status": "running", "pid": 123,
            "estimate": guideline_test.estimate_sandbox_cost("org/app", 12, compare=True),
        }
        fake_done = {
            "run_id": "sbx-cli-1", "status": "done", "compare": True, "tier_changed": False,
            "comparison": {"summary": {"a_total": 1, "b_total": 1, "added": 0, "removed": 0,
                                       "level_changed": 0, "unchanged": 1}},
        }
        with mock.patch.object(guideline_test, "start_sandbox_test", return_value=fake_start), \
                mock.patch.object(guideline_test, "wait_sandbox_test", return_value=fake_done):
            code_t, out_t, _ = self._run_cli(["guidelines", "test", "org/app", "12", "--compare", "--json"])
        self.assertEqual(code_t, 0)
        self.assertEqual(json.loads(out_t)["status"], "done")

    def test_trace_matched_rules_excludes_skill_docs_from_text_and_test_only(self):
        policy = guidelines.load_policy()
        skill_diff = (
            "diff --git a/plugins/my-skill/SKILL.md b/plugins/my-skill/SKILL.md\n"
            "--- a/plugins/my-skill/SKILL.md\n"
            "+++ b/plugins/my-skill/SKILL.md\n"
            "@@ -1,0 +1,1 @@\n"
            "+# Skill rules\n"
        )
        matched = guideline_test_worker._trace_matched_rules(policy, title="feat: update skill", raw_diff=skill_diff)
        type_ids = [m["id"] for m in matched if m["kind"] == "type"]
        self.assertEqual(type_ids, ["skill_instruction_docs"])

        test_agents_diff = (
            "diff --git a/tests/AGENTS.md b/tests/AGENTS.md\n"
            "--- a/tests/AGENTS.md\n"
            "+++ b/tests/AGENTS.md\n"
            "@@ -1,0 +1,1 @@\n"
            "+# Test agents\n"
        )
        matched_ta = guideline_test_worker._trace_matched_rules(policy, title="docs: test agents", raw_diff=test_agents_diff)
        type_ids_ta = [m["id"] for m in matched_ta if m["kind"] == "type"]
        self.assertEqual(type_ids_ta, ["skill_instruction_docs"])


if __name__ == "__main__":
    unittest.main()
