import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from unittest import mock

from src import agy_runner, cli, config, dashboard, db, engines

BIG = "가" * 50_000


class AgyRunnerTest(unittest.TestCase):
    def setUp(self):
        self.saved = subprocess.run
        self.calls = []
        self.stdout = (
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_type": "agent_response",
                    "text_delta": '{"lgtm": true}',
                },
            }) + "\n" +
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": "conv-1",
                    "status": "SUCCESS",
                    "response": '{"lgtm": true, "findings": []}\n',
                },
            }) + "\n"
        )
        self.stderr = ""
        self.returncode = 0

        def fake(args, **kw):
            self.calls.append((args, kw))

            class P:
                returncode = self.returncode
                stdout = self.stdout
                stderr = self.stderr

            return P()

        subprocess.run = fake

    def tearDown(self):
        subprocess.run = self.saved

    def test_run_sends_prompt_via_stream_json_stdin_not_argv(self):
        out = agy_runner.run(BIG, cwd="/tmp/org__repo__pr1__abcdef1234",
                             add_dir="/tmp/org__repo__pr1__abcdef1234")
        self.assertEqual(json.loads(out), {"lgtm": True, "findings": []})
        args, kw = self.calls[-1]
        self.assertNotIn(BIG, args)
        self.assertNotIn("--mode", args)
        self.assertIn("--sandbox", args)
        self.assertIn("--input-format", args)
        self.assertEqual(args[args.index("--input-format") + 1], "stream-json")
        self.assertIn("--output-format", args)
        self.assertEqual(args[args.index("--output-format") + 1], "stream-json")
        self.assertIn("--disable-slash-commands", args)
        self.assertIn("--add-dir", args)
        self.assertEqual(args[args.index("--add-dir") + 1], "/tmp/org__repo__pr1__abcdef1234")
        sent = json.loads(kw["input"])
        self.assertEqual(sent, {"event": "user", "message": {"content": BIG}})

    def test_readonly_settings_lock_presets_scope_read_and_deny_unsafe(self):
        agy_runner.run("review this", cwd="/tmp/wt")
        args, _ = self.calls[-1]
        self.assertIn("--sandbox", args)
        self.assertIn("--settings", args)
        settings = json.loads(args[args.index("--settings") + 1])
        self.assertEqual(settings["agentMode"], "plan")
        self.assertEqual(settings["toolPermission"], "request-review")
        self.assertIs(settings["allowNonWorkspaceAccess"], False)
        perms = settings["permissions"]
        real_wt = os.path.realpath("/tmp/wt")
        self.assertIn(f"read_file({real_wt})", perms["allow"])
        self.assertNotIn(f"read_file({real_wt}/**)", perms["allow"])
        self.assertNotIn("read_file(*)", perms["allow"])
        for allowed in ("command(grep)", "command(ls)", "command(git ls-files)",
                        "command(head)", "command(tail)", "command(wc)", "command(cat)",
                        "command(cut)", "command(tr)", "command(nl)", "command(stat)"):
            self.assertIn(allowed, perms["allow"])
        for unsafe in ("command(rg)", "command(find)", "command(file)", "command(git grep)",
                       "command(git diff)", "command(git log)", "command(git show)",
                       "command(python3)", "command(sh)", "command(bash)", "command(node)",
                       "command(cd)", "command(jq)", "command(xargs)", "command(echo)",
                       "command(basename)", "command(dirname)",
                       "command(tail -f)", "command(tail -F)", "command(tail --follow)"):
            self.assertNotIn(unsafe, perms["allow"])
            self.assertIn(unsafe, perms["deny"])
        for denied in ("write_file(*)", "mcp(*)", "read_url(*)",
                       "execute_url(*)", "download_url(*)"):
            self.assertIn(denied, perms["deny"])
        self.assertNotIn("unsandboxed(*)", perms["deny"])
        self.assertFalse(set(perms["allow"]) & set(perms["deny"]))

    def test_readonly_settings_none_target_fails_closed_and_rejects_globs(self):
        settings = json.loads(agy_runner._readonly_settings(None))
        perms = settings["permissions"]
        self.assertNotIn("read_file(*)", perms["allow"])
        self.assertIn("read_file(*)", perms["deny"])
        with self.assertRaises(ValueError):
            agy_runner._readonly_settings("/tmp/bad*path")

    def test_readonly_settings_includes_linked_worktree_gitdir_and_commondir(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_git = os.path.realpath(os.path.join(tmp, "repo", ".git"))
            wt_gitdir = os.path.join(repo_git, "worktrees", "pr1")
            wt_dir = os.path.realpath(os.path.join(tmp, "wt"))
            os.makedirs(wt_gitdir)
            os.makedirs(wt_dir)
            with open(os.path.join(repo_git, "HEAD"), "w") as f:
                f.write("ref: refs/heads/main\n")
            with open(os.path.join(wt_gitdir, "HEAD"), "w") as f:
                f.write("deadbeef\n")
            with open(os.path.join(wt_gitdir, "commondir"), "w") as f:
                f.write("../..\n")
            with open(os.path.join(wt_dir, ".git"), "w") as f:
                f.write(f"gitdir: {wt_gitdir}\n")

            settings = json.loads(agy_runner._readonly_settings(wt_dir))
            allow = settings["permissions"]["allow"]
            self.assertIn(f"read_file({wt_dir})", allow)
            self.assertIn(f"read_file({wt_gitdir})", allow)
            self.assertIn(f"read_file({repo_git})", allow)
            # Parent working tree directory itself must NOT be allowed
            self.assertNotIn(f"read_file({os.path.dirname(repo_git)})", allow)

    def test_subprocess_env_strips_github_and_other_secrets(self):
        fake_env = {
            "PATH": "/usr/bin",
            "HOME": "/Users/test",
            "GH_TOKEN": "ghp_secret",
            "GITHUB_TOKEN": "ghp_secret",
            "ANTHROPIC_API_KEY": "sk-ant",
            "OPENAI_API_KEY": "sk-oai",
            "SLACK_BOT_TOKEN": "xoxb-secret",
            "GEMINI_API_KEY": "gem-key",
            "LC_ALL": "C.UTF-8",
        }
        with mock.patch.object(config, "subprocess_env", return_value=fake_env):
            agy_runner.run("hi", cwd="/tmp/wt")
        _, kw = self.calls[-1]
        env = kw["env"]
        for secret in ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY",
                       "OPENAI_API_KEY", "SLACK_BOT_TOKEN"):
            self.assertNotIn(secret, env)
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["GEMINI_API_KEY"], "gem-key")
        self.assertEqual(env["LC_ALL"], "C.UTF-8")

    def test_empty_response_and_stale_deltas_and_finished_reason_fail_closed(self):
        """Empty result.response must NOT fall back to raw NDJSON or stale mid-turn deltas."""
        self.stdout = (
            json.dumps({"event": "init", "session_id": "s1"}) + "\n"
            + json.dumps({
                "event": "step_update",
                "step_update": {"step_type": "agent_response", "text_delta": 'checking {"port": 8080}'},
            }) + "\n"
            + json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": ""}}) + "\n"
        )
        self.stderr = "jetski: no output produced — tool permission auto-denied\n"
        with self.assertRaises(agy_runner.AgyError) as cm:
            agy_runner.run("hi", cwd="/tmp/wt")
        self.assertIn("agy returned no response", str(cm.exception))
        self.assertIn("auto-denied", str(cm.exception))

        # Stream without a result event must fail closed even if step_update existed
        self.stdout = (
            json.dumps({"event": "init", "session_id": "s1"}) + "\n"
            + json.dumps({
                "event": "step_update",
                "step_update": {"step_type": "agent_response", "text_delta": '{"lgtm": true}'},
            }) + "\n"
        )
        self.stderr = ""
        with self.assertRaises(agy_runner.AgyError):
            agy_runner.run("hi", cwd="/tmp/wt")

        # Early termination via finished_reason must fail closed
        self.stdout = json.dumps({
            "event": "result",
            "result": {"status": "SUCCESS", "finished_reason": "print_timeout", "response": '{"lgtm": true}'},
        }) + "\n"
        with self.assertRaises(agy_runner.AgyError) as cm2:
            agy_runner.run("hi", cwd="/tmp/wt")
        self.assertIn("print_timeout", str(cm2.exception))

        # Non-event plain JSON fallback still works when no stream events were seen
        self.stdout = '{"lgtm": true}'
        self.assertEqual(agy_runner.run("hi", cwd="/tmp/wt"), '{"lgtm": true}')

    def test_run_retries_once_on_headless_permission_auto_deny(self):
        """Headless command permission auto-deny triggers one retry with a read_file hint."""
        responses = [
            (
                0,
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": ""}}) + "\n",
                'jetski: no output produced — a tool required the "command" permission '
                'that headless mode cannot prompt for, so it was auto-denied.\n',
            ),
            (
                0,
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": '{"coverage": []}'}}) + "\n",
                "",
            ),
        ]
        calls = []

        def fake(args, **kw):
            calls.append((args, kw))
            rc, out, err = responses[len(calls) - 1]

            class P:
                returncode = rc
                stdout = out
                stderr = err

            return P()

        subprocess.run = fake
        got = agy_runner.run("audit this PR", cwd="/tmp/wt")
        self.assertEqual(got, '{"coverage": []}')
        self.assertEqual(len(calls), 2)
        first_prompt = json.loads(calls[0][1]["input"])["message"]["content"]
        second_prompt = json.loads(calls[1][1]["input"])["message"]["content"]
        self.assertEqual(first_prompt, "audit this PR")
        self.assertIn("read_file", second_prompt)
        self.assertIn("git diff", second_prompt)

    def test_run_does_not_retry_on_non_permission_empty_response(self):
        self.stdout = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": ""}}) + "\n"
        self.stderr = "jetski: no output produced — transient empty response\n"
        with self.assertRaises(agy_runner.AgyError):
            agy_runner.run("hi", cwd="/tmp/wt")
        self.assertEqual(len(self.calls), 1)

    def test_model_and_effort_options(self):
        agy_runner.run("hi", cwd="/tmp/wt", model="gemini-4-neon-high", effort="xhigh")
        args, _ = self.calls[-1]
        self.assertEqual(args[args.index("--model") + 1], "gemini-4-neon-high")
        self.assertEqual(args[args.index("--effort") + 1], "xhigh")

        with mock.patch.object(agy_runner, "EFFORT", "high"):
            agy_runner.run("hi", cwd="/tmp/wt", effort="")
        args2, _ = self.calls[-1]
        self.assertNotIn("--effort", args2)

    def test_nonzero_exit_preserves_wraps_and_stdout_quota_error(self):
        self.returncode = 1
        self.stdout = json.dumps({"event": "error", "error": "RESOURCE_EXHAUSTED on backend"}) + "\n"
        self.stderr = (
            "I1127 12:00:00.000000 1 server.go:10] Starting language server\n"
            "-- stack trace:\n"
            "| google3/third_party/jetski/foo.go:1\n"
            "Wraps: (2) rpc error: code = ResourceExhausted desc = quota exceeded\n"
        )
        with self.assertRaises(agy_runner.AgyError) as cm:
            agy_runner.run("hi", cwd="/tmp/wt")
        msg = str(cm.exception)
        self.assertIn("rc=1", msg)
        self.assertIn("RESOURCE_EXHAUSTED", msg)
        self.assertIn("Wraps:", msg)
        self.assertNotIn("Starting language server", msg)
        self.assertTrue(engines.is_quota_error(msg))

    def test_failed_result_status_raises_agy_error_with_stderr_fallback(self):
        self.stdout = json.dumps({
            "event": "result",
            "result": {"status": "ERROR"},
        }) + "\n"
        self.stderr = "rate limit exceeded\n"
        with self.assertRaises(agy_runner.AgyError) as cm:
            agy_runner.run("hi", cwd="/tmp/wt")
        self.assertIn("rate limit exceeded", str(cm.exception))


class AgyEngineIntegrationTest(unittest.TestCase):
    def test_engine_dispatch_and_run_json(self):
        with mock.patch.object(agy_runner, "run", return_value='{"lgtm": true}') as m:
            out = engines.run_json("prompt", engine="agy", cwd="/tmp/wt", add_dir="/tmp/wt")
        self.assertEqual(out, {"lgtm": True})
        m.assert_called_once_with("prompt", cwd="/tmp/wt", add_dir="/tmp/wt")

    def test_quota_error_detects_resource_exhausted(self):
        self.assertTrue(engines.is_quota_error("agy failed: RESOURCE_EXHAUSTED"))
        self.assertTrue(engines.is_quota_error("Resource exhausted on backend"))
        self.assertFalse(engines.is_quota_error("syntax error in json"))

    def test_empty_bin_config_falls_back_to_engine_name(self):
        with (mock.patch.dict(config.CFG, {"agy_bin": ""}),
              mock.patch.object(engines, "_installed", return_value=True) as minst,
              mock.patch.dict(engines._LOGIN_FN, {"agy": lambda: True})):
            st = engines._status("agy")
        minst.assert_called_once_with("agy")
        self.assertTrue(st["ready"])

    def test_default_engine_picks_ready_engine_with_three_engines(self):
        avail = {
            "claude": {"installed": True, "logged_in": True, "ready": True},
            "codex": {"installed": False, "logged_in": False, "ready": False},
            "agy": {"installed": True, "logged_in": True, "ready": True},
        }
        # 기본 엔진은 대시보드 🤖 자동 리뷰 설정(DB)에서 온다
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(db.SCHEMA)
        engines.save_review_defaults(conn, {"engine": "codex"})
        with mock.patch.object(engines, "availability", return_value=avail):
            self.assertEqual(engines.default_engine(conn), "claude")

    def test_agy_logged_in_requires_valid_env_or_state_and_keychain(self):
        # Whitespace-only API key must NOT count as logged in
        with (mock.patch.object(config, "subprocess_env", return_value={"GEMINI_API_KEY": "   "}),
              mock.patch("os.path.isfile", return_value=False)):
            self.assertFalse(engines._agy_logged_in())

        # Valid GOOGLE_API_KEY or AGY_ADC_AUTH counts
        with mock.patch.object(config, "subprocess_env", return_value={"GOOGLE_API_KEY": "k"}):
            self.assertTrue(engines._agy_logged_in())
        with mock.patch.object(config, "subprocess_env", return_value={"AGY_ADC_AUTH": "1"}):
            self.assertTrue(engines._agy_logged_in())

        # State file alone (e.g. after /logout) must return False when keychain is absent
        with (mock.patch.object(config, "subprocess_env", return_value={}),
              mock.patch("os.path.isfile", return_value=True),
              mock.patch("subprocess.run", return_value=mock.Mock(returncode=44))):
            self.assertFalse(engines._agy_logged_in())

        # Both state file AND keychain present -> True
        with (mock.patch.object(config, "subprocess_env", return_value={}),
              mock.patch("os.path.isfile", return_value=True),
              mock.patch("subprocess.run", return_value=mock.Mock(returncode=0)) as mrun):
            self.assertTrue(engines._agy_logged_in())
        self.assertEqual(mrun.call_args[0][0], ["security", "find-generic-password", "-s", "gemini"])

    def test_dashboard_and_cli_accept_agy_engine(self):
        self.assertIn("agy", engines.ENGINES)
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.executescript(db.SCHEMA)
        conn.execute("ALTER TABLE cards ADD COLUMN engine TEXT DEFAULT 'claude'")

        @contextmanager
        def fake_connect():
            yield conn

        try:
            cid1 = db.upsert_card(conn, "review:1", "review", "owner/r", 1, "triage", "aaa")
            cid2 = db.upsert_card(conn, "review:2", "review", "owner/r", 2, "triage", "bbb")
            with (mock.patch.object(db, "connect", fake_connect),
                  mock.patch.object(db, "init"),
                  mock.patch.object(dashboard.engines, "is_ready", return_value=True),
                  mock.patch.object(dashboard, "kick_tick")):
                self.assertTrue(dashboard.do_action("start", cid1, "agy"))
                cli.cmd_start(cid2, "agy")
            c1 = conn.execute("SELECT engine, status FROM cards WHERE id=?", (cid1,)).fetchone()
            c2 = conn.execute("SELECT engine, status FROM cards WHERE id=?", (cid2,)).fetchone()
            self.assertEqual((c1["engine"], c1["status"]), ("agy", "intake"))
            self.assertEqual((c2["engine"], c2["status"]), ("agy", "intake"))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
