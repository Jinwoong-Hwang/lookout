import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from unittest import mock

from src import agy_runner, claude_runner, cli, config, dashboard, db, engines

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
        self.assertIn("--print-timeout", args)
        self.assertEqual(args[args.index("--print-timeout") + 1], f"{agy_runner.RUN_TIMEOUT}s")
        self.assertEqual(kw["timeout"], agy_runner.RUN_TIMEOUT + 15)
        self.assertIn("--disable-slash-commands", args)
        self.assertIn("--add-dir", args)
        self.assertEqual(args[args.index("--add-dir") + 1], "/tmp/org__repo__pr1__abcdef1234")
        sent = json.loads(kw["input"])
        # 실행 환경 규칙(sandbox 밖 실행 · 서브에이전트 금지)이 프롬프트 앞에 붙는다
        self.assertEqual(sent, {"event": "user", "message": {"content": agy_runner.RULES + BIG}})
        self.assertNotIn("--conversation", args)

        # Explicit timeout syncs --print-timeout and gives subprocess.run +15s grace
        agy_runner.run("short", cwd="/tmp/wt", timeout=180)
        args2, kw2 = self.calls[-1]
        self.assertEqual(args2[args2.index("--print-timeout") + 1], "180s")
        self.assertEqual(kw2["timeout"], 195)

    def test_readonly_settings_lock_presets_scope_read_and_deny_unsafe(self):
        agy_runner.run("review this", cwd="/tmp/wt")
        args, _ = self.calls[-1]
        self.assertIn("--sandbox", args)
        self.assertIn("--settings", args)
        settings = json.loads(args[args.index("--settings") + 1])
        self.assertEqual(settings["agentMode"], "plan")
        # request-review 는 목록 밖 명령 · 글롭 인자마다 승인을 물어 헤드리스 실행이 끊겼다
        self.assertEqual(settings["toolPermission"], "proceed-in-sandbox")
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
                       "command(git -C)", "command(git rev-parse)", "command(git cat-file)",
                       "command(egrep)", "command(fd)", "command(less)", "command(readlink)",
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

        # input_only=True must remove all READONLY_COMMAND_ALLOW from allow AND explicitly deny them
        # (so agy token-prefix matching never falls through to headless `ask` turn abort).
        io_settings = json.loads(agy_runner._readonly_settings("/tmp/wt", input_only=True))
        io_perms = io_settings["permissions"]
        for cmd_rule in (*agy_runner.READONLY_COMMAND_ALLOW, "command(git)", "command(*)"):
            self.assertNotIn(cmd_rule, io_perms["allow"])
            self.assertIn(cmd_rule, io_perms["deny"])
        self.assertFalse(set(io_perms["allow"]) & set(io_perms["deny"]))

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
        with self.assertRaises(agy_runner.AgyStopped) as cm:   # 이어 갈 대화 id 가 없으면 그대로 실패
            agy_runner.run("hi", cwd="/tmp/wt")
        self.assertIn("auto-denied", str(cm.exception))
        self.assertEqual(len(self.calls), 1)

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

    def test_model_and_effort_options(self):
        agy_runner.run("hi", cwd="/tmp/wt", model="gemini-x", effort="xhigh")
        args, _ = self.calls[-1]
        self.assertEqual(args[args.index("--model") + 1], "gemini-x")
        self.assertEqual(args[args.index("--effort") + 1], "xhigh")

        # 접미사가 effort 인 모델에는 --effort 를 붙이지 않는다(넘긴 값 · config agy_effort 모두)
        for eff in ("xhigh", None, ""):
            with mock.patch.object(agy_runner, "EFFORT", "xhigh"):
                agy_runner.run("hi", cwd="/tmp/wt", model="gemini-4-carbon-high", effort=eff)
            argv, _ = self.calls[-1]
            self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-carbon-high")
            self.assertNotIn("--effort", argv, eff)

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


def _result(response="", conv="conv-1", **extra):
    return json.dumps({"event": "result", "result": {"conversation_id": conv, "status": "SUCCESS",
                                                     "response": response, **extra}}) + "\n"


class AgyFollowupTest(unittest.TestCase):
    """헤드리스 agy 가 승인을 못 받아 멈추거나 JSON 대신 글로 답하면 같은 대화를 이어 바로잡는다.
    실측(2026-12-08): 목록 밖 명령 · 글롭 인자 → 실행 종료, gemini-4-neon 이 마크다운 리뷰로 답함,
    서브에이전트를 띄우고 '기다리는 중' 으로 끝남."""

    def setUp(self):
        self.outs, self.calls = [], []

        def fake(args, **kw):
            self.calls.append((args, kw))
            stdout, stderr = self.outs.pop(0)

            class P:
                returncode = 0

            P.stdout, P.stderr = stdout, stderr
            return P()

        self.addCleanup(mock.patch.stopall)
        mock.patch.object(subprocess, "run", side_effect=fake).start()
        mock.patch.object(agy_runner, "print", create=True).start()   # tick 로그 한 줄 — 테스트에선 조용히

    def sent(self, i):
        return json.loads(self.calls[i][1]["input"])["message"]["content"]

    def conv_arg(self, i):
        args = self.calls[i][0]
        return args[args.index("--conversation") + 1] if "--conversation" in args else None

    def test_stopped_run_is_resumed_and_its_mid_turn_text_is_not_used(self):
        self.outs = [
            (_result("관련 호출부를 확인 중입니다.", denied_actions=["command(unzip -l x.zip)"]), ""),
            (_result('{"lgtm": false, "findings": [1]}'), ""),
        ]
        out = agy_runner.run("review", cwd="/tmp/wt", expect_json=True)
        self.assertEqual(json.loads(out), {"lgtm": False, "findings": [1]})
        self.assertEqual(len(self.calls), 2)
        self.assertIsNone(self.conv_arg(0))
        self.assertEqual(self.conv_arg(1), "conv-1")
        self.assertIn("unzip -l x.zip", self.sent(1))
        self.assertNotIn("review", self.sent(1))   # 이어 가는 대화에 원래 프롬프트를 다시 보내지 않는다
        # 같은 sandbox · 권한으로 이어 간다
        a0, a1 = self.calls[0][0], self.calls[1][0]
        self.assertEqual(a0[a0.index("--settings") + 1], a1[a1.index("--settings") + 1])
        self.assertIn("--sandbox", a1)

    def test_prose_instead_of_json_is_resumed_once_for_json(self):
        self.outs = [(_result("### 1. [중요] 플래그 해제 지연\n- 위치: a.ts"), ""),
                     (_result('{"lgtm": true, "findings": []}'), "")]
        self.assertEqual(engines.run_json("review", engine="agy", cwd="/tmp/wt"), {"lgtm": True, "findings": []})
        self.assertEqual(self.conv_arg(1), "conv-1")
        self.assertIn("JSON", self.sent(1))

    def test_json_nudge_restates_the_output_section_of_the_prompt(self):
        # 형식을 다시 안 보여 주면 모델이 키 이름을 지어낸다(실측: body/suggestion, confidence 없음)
        prompt = ("## diff\n+ JSON ONLY 라는 글자가 diff 에 있어도\n"
                  "## 5. 출력 — JSON ONLY (다른 텍스트 금지)\n{\"lgtm\": true, \"findings\": "
                  "[{\"severity\": \"high|medium\", \"confidence\": \"high|medium\"}]}")
        self.outs = [(_result("리뷰 결과입니다. ### 1. ..."), ""), (_result('{"lgtm": true, "findings": []}'), "")]
        agy_runner.run(prompt, cwd="/tmp/wt", expect_json=True)
        nudge = self.sent(1)
        self.assertIn('"confidence": "high|medium"', nudge)
        self.assertIn("## 5. 출력 — JSON ONLY", nudge)
        self.assertNotIn("## diff", nudge)   # 마지막 출력 절만 — diff 는 다시 보내지 않는다
        self.assertEqual(agy_runner._output_spec("no marker here"), "")

    def test_caller_check_failure_is_resumed_with_the_reason(self):
        # 실측: 경로 점검이 JSON 으로 답했지만 coverage 를 빼 무효가 됐다 — 무엇이 틀렸는지 알려 주고 다시 받는다
        from src import pathway_auditor
        good = {"coverage": [{"outcome": "o", "entry_point": "e", "trigger": "t", "handler_chain": ["h"],
                              "success_sink": "s", "failure_sink": "f", "covered_by_change": True,
                              "evidence": ["a.ts:1"]}], "findings": []}
        self.outs = [(_result('{"findings": []}'), ""), (_result(json.dumps(good)), "")]
        out = engines.run_json("audit\nJSON only:\n{\"coverage\": []}", engine="agy", cwd="/tmp/wt",
                               check=pathway_auditor.validate_result)
        self.assertEqual(out, good)
        self.assertIn("coverage must be a non-empty list", self.sent(1))
        # 다른 엔진은 이어 갈 수 없으니 검증 실패가 그대로 올라간다
        with mock.patch.object(engines.codex_runner, "run", return_value='{"findings": []}'), \
                self.assertRaises(ValueError):
            engines.run_json("audit", engine="codex", check=pathway_auditor.validate_result)

    def test_gives_up_after_max_followups(self):
        n = agy_runner.MAX_FOLLOWUPS + 1
        self.outs = [(_result("Waiting for the research subagent."), "")] * n
        with self.assertRaises(claude_runner.ClaudeError):   # 빈 결과로 때우지 않고 파싱 실패로 남긴다
            engines.run_json("review", engine="agy", cwd="/tmp/wt")
        self.assertEqual(len(self.calls), n)
        self.outs = [(_result("", denied_actions=["x"]), "")] * n
        self.calls.clear()
        with self.assertRaises(agy_runner.AgyStopped):
            agy_runner.run("review", cwd="/tmp/wt", expect_json=True)
        self.assertEqual(len(self.calls), n)

    def test_text_callers_are_not_nudged_for_json(self):
        # 세션 요약처럼 글을 받는 호출은 JSON 을 요구하지 않는다
        self.outs = [(_result("# 오늘 한 일\n- 리뷰 3건"), "")]
        self.assertEqual(agy_runner.run("recap", cwd="/tmp/s"), "# 오늘 한 일\n- 리뷰 3건")
        self.assertEqual(len(self.calls), 1)

    def test_rule_denied_commands_do_not_count_as_a_stop(self):
        # deny 규칙(rg 등)에 걸린 명령은 TOOL_ERROR 를 받고 실행이 이어진다 — 결과에 denied_actions 가 없다
        self.outs = [(_result('{"lgtm": true}'), "")]
        self.assertEqual(agy_runner.run("review", cwd="/tmp/wt", expect_json=True), '{"lgtm": true}')
        self.assertEqual(len(self.calls), 1)


class AgyEngineIntegrationTest(unittest.TestCase):
    def test_engine_dispatch_and_run_json(self):
        with mock.patch.object(agy_runner, "run", return_value='{"lgtm": true}') as m:
            out = engines.run_json("prompt", engine="agy", cwd="/tmp/wt", add_dir="/tmp/wt")
        self.assertEqual(out, {"lgtm": True})
        m.assert_called_once_with("prompt", cwd="/tmp/wt", add_dir="/tmp/wt", expect_json=True, check=None)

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
                  mock.patch.object(engines, "availability", return_value={"agy": {"ready": True}}),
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
