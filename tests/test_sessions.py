"""세션 기록 수집 — Claude Code · Codex · Agy 세션 파일을 구간으로 잘라 요청 · PR · 커밋을 건진다.

세션 파일은 임시 디렉토리에 만든다."""
import datetime
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from src import config, sessions


def _ts(h, m, day=4):
    return datetime.datetime(2026, 11, day, h, m).timestamp()


def _iso(h, m, day=4):
    return datetime.datetime(2026, 11, day, h, m).astimezone(datetime.timezone.utc) \
        .strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _write_jsonl(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")


def _user(text, h, m, **kw):
    d = {"type": "user", "entrypoint": "cli", "cwd": "/w/app", "gitBranch": "fix/PH-1",
         "sessionId": "s1", "timestamp": _iso(h, m), "message": {"role": "user", "content": text}}
    d.update(kw)
    return d


def _assistant(parts, h, m, **kw):
    d = {"type": "assistant", "entrypoint": "cli", "cwd": "/w/app", "gitBranch": "fix/PH-1",
         "sessionId": "s1", "timestamp": _iso(h, m), "message": {"role": "assistant", "content": parts}}
    d.update(kw)
    return d


class CleanPromptTest(unittest.TestCase):
    def test_builtin_command_dropped_skill_kept(self):
        self.assertEqual(sessions.clean_prompt("<command-name>/clear</command-name>"), "")
        self.assertEqual(
            sessions.clean_prompt("<command-message>x</command-message>\n<command-name>/dev-webview-deploy</command-name>"
                                  "<command-args>--worktree a</command-args>"),
            "/dev-webview-deploy --worktree a")

    def test_injected_text_dropped(self):
        for t in ("<local-command-stdout>ok</local-command-stdout>", "<task-notification>x",
                  "[Request interrupted by user]", "Caveat: the messages below"):
            self.assertEqual(sessions.clean_prompt(t), "", t)

    def test_reminder_block_before_prompt_is_not_the_whole_message(self):
        # 하네스가 앞 블록에 system-reminder 를 끼우면 합친 문자열 전체가 주입물처럼 보였다
        content = [{"type": "text", "text": "<system-reminder>CLAUDE.md …</system-reminder>"},
                   {"type": "text", "text": "fe_house 채널 형식 학습해줘"}]
        self.assertEqual(sessions.user_prompt(content), "fe_house 채널 형식 학습해줘")


class ParseClaudeTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "s1.jsonl")

    def parse(self, rows, since=_ts(14, 0), until=_ts(18, 0)):
        _write_jsonl(self.path, rows)
        return sessions.parse_claude(self.path, since, until)

    def test_window_prompts_prior_context_and_signals(self):
        s = self.parse([
            {"type": "ai-title", "aiTitle": "PH-1 배지 고착", "sessionId": "s1"},
            _user("PH-1 배지 문제 고쳐줘", 13, 30),
            _user("PR 올려줘", 15, 0),
            _assistant([{"type": "tool_use", "name": "Bash", "input": {
                "command": "git commit -m \"$(cat <<'EOF'\nfix(PH-1): 배지가 1로 남는다\n\n본문\nEOF\n)\""}}], 15, 1),
            _assistant([{"type": "tool_use", "name": "Bash", "input": {
                "command": 'gh pr create --base main --title "[PH-1] 배지 고착" --body x'}}], 15, 2),
            _assistant([{"type": "tool_use", "name": "Skill", "input": {"skill": "dev-webview-deploy"}}], 15, 3),
            {"type": "pr-link", "sessionId": "s1", "prUrl": "https://github.com/o/app/pull/7",
             "timestamp": _iso(15, 4)},
            _assistant([{"type": "text", "text": "PR 을 올렸습니다."}], 15, 5),
            _user("밖에서 한 말", 19, 0),
        ])
        self.assertEqual(s["title"], "PH-1 배지 고착")
        self.assertEqual([p for _, p in s["prompts"]], ["PR 올려줘"])
        self.assertEqual([p for _, p in s["prior"]], ["PH-1 배지 문제 고쳐줘"])
        self.assertEqual(s["commits"], ["fix(PH-1): 배지가 1로 남는다"])
        self.assertEqual(s["pr_actions"], ["PR 생성: [PH-1] 배지 고착"])
        self.assertEqual(s["skills"], ["dev-webview-deploy"])
        self.assertEqual(s["prs"], ["https://github.com/o/app/pull/7"])
        self.assertEqual(s["last_reply"], "PR 을 올렸습니다.")
        self.assertEqual(s["branch"], "fix/PH-1")

    def test_headless_subsession_excluded(self):
        # red-team 리뷰어처럼 대화형 세션이 띄운 headless 세션 — 일은 부모 세션에 이미 잡힌다
        self.assertIsNone(self.parse([_user("리뷰해", 15, 0, entrypoint="sdk-cli")]))
        # 데스크톱 앱 · IDE 처럼 cli 가 아닌 대화형 진입점은 센다
        self.assertIsNotNone(self.parse([_user("고쳐줘", 15, 0, entrypoint="claude-vscode")]))

    def test_lookout_bot_worktree_excluded_but_checkout_is_not(self):
        bot = os.path.join(config.HERMES_HOME, "worktrees", "o__app--pr1")
        self.assertIsNone(self.parse([_user("리뷰", 15, 0, cwd=bot)]))
        # 같은 체크아웃에서 사람이 직접 한 개발 세션은 센다(실측: 이걸 빼서 세션이 사라졌다)
        self.assertIsNotNone(self.parse([_user("기능 추가", 15, 0, cwd=config.HERMES_HOME)]))

    def test_sidechain_meta_and_compact_summary_ignored(self):
        s = self.parse([
            _user("진짜 요청", 15, 0),
            _user("서브에이전트 지시", 15, 1, isSidechain=True),
            _user("meta", 15, 2, isMeta=True),
            _user("This session is being continued…", 15, 3, isCompactSummary=True),
        ])
        self.assertEqual([p for _, p in s["prompts"]], ["진짜 요청"])

    def test_agent_tail_without_prompt_counts_only_if_substantial(self):
        tail = [_user("큰 작업 맡김", 13, 50)]
        self.assertIsNone(self.parse(tail + [_assistant([{"type": "text", "text": "끝"}], 14, 1)]))
        busy = tail + [_assistant([{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}], 14, i)
                       for i in range(1, 1 + sessions.MIN_TAIL_ACTIVITY)]
        s = self.parse(busy)
        self.assertIsNotNone(s)
        self.assertEqual(s["prompts"], [])
        self.assertIn("구간 안 요청 없음", sessions.digest(s, "S1"))


class ParseCodexTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "rollout-x.jsonl")

    def _rows(self, originator="codex-tui"):
        return [
            {"timestamp": _iso(14, 30), "type": "session_meta", "payload": {
                "id": "c1", "cwd": "/w/app", "originator": originator,
                "git": {"branch": "feat/x", "repository_url": "https://github.com/o/app.git"}}},
            {"timestamp": _iso(14, 31), "type": "event_msg", "payload": {"type": "user_message", "message": "목록 정렬 고쳐"}},
            {"timestamp": _iso(14, 40), "type": "response_item", "payload": {
                "type": "function_call", "arguments": json.dumps({"command": ["bash", "-lc", "git commit -m 'fix: 정렬'"]})}},
            {"timestamp": _iso(14, 41), "type": "event_msg", "payload": {"type": "agent_message", "message": "고쳤습니다"}},
        ]

    def test_parsed(self):
        _write_jsonl(self.path, self._rows())
        s = sessions.parse_codex(self.path, _ts(14, 0), _ts(18, 0))
        self.assertEqual((s["repo"], s["branch"]), ("app", "feat/x"))
        self.assertEqual([p for _, p in s["prompts"]], ["목록 정렬 고쳐"])
        self.assertEqual(s["commits"], ["fix: 정렬"])
        self.assertEqual(s["last_reply"], "고쳤습니다")

    def test_exec_runs_excluded(self):
        _write_jsonl(self.path, self._rows("codex_exec"))
        self.assertIsNone(sessions.parse_codex(self.path, _ts(14, 0), _ts(18, 0)))


def _pb_varint(v: int) -> bytes:
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_ld(field: int, payload: bytes) -> bytes:
    return _pb_varint((field << 3) | 2) + _pb_varint(len(payload)) + payload


def _agy_raw_summary(workspaces: list) -> bytes:
    """[(uri, owner_repo, repo_url, branch), ...] → field 9 protobuf bytes."""
    buf = bytearray()
    for uri, owner_repo, repo_url, branch in workspaces:
        ws = bytearray()
        if uri:
            ws += _pb_ld(1, uri.encode("utf-8"))
        if owner_repo or repo_url:
            repo_msg = bytearray()
            if owner_repo:
                repo_msg += _pb_ld(1, owner_repo.encode("utf-8"))
            if repo_url:
                repo_msg += _pb_ld(2, repo_url.encode("utf-8"))
            ws += _pb_ld(3, bytes(repo_msg))
        if branch:
            ws += _pb_ld(4, branch.encode("utf-8"))
        buf += _pb_ld(9, bytes(ws))
    return bytes(buf)


def _agy_user(text, h, m, **kw):
    d = {
        "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
        "created_at": _iso(h, m),
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nnow\n</ADDITIONAL_METADATA>",
    }
    d.update(kw)
    return d


def _agy_planner(h, m, content="", tool_calls=None, **kw):
    d = {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": _iso(h, m)}
    if content:
        d["content"] = content
    if tool_calls:
        d["tool_calls"] = tool_calls
    d.update(kw)
    return d


def _agy_generic(h, m, content="", exit_code=0, **kw):
    d = {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
         "exit_code": exit_code, "created_at": _iso(h, m), "content": content}
    d.update(kw)
    return d


class ParseAgyTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "brain", "conv-1", ".system_generated", "logs", "transcript.jsonl")
        os.makedirs(os.path.dirname(self.path))

    def parse(self, rows, meta=None, since=_ts(14, 0), until=_ts(18, 0)):
        _write_jsonl(self.path, rows)
        return sessions.parse_agy(self.path, since, until, meta=meta)

    def test_window_prompts_signals_and_pr_url_scoping(self):
        s = self.parse([
            _agy_user("PH-7024 작업 이어서 해줘", 13, 30),
            _agy_user("/clear", 14, 5),
            _agy_user("/Users/me/HANDOFF.md 보고 PR 올려줘", 15, 0),
            # gh pr list 의 출력에 포함된 무관한 PR 은 prs 에 섞이지 않아야 한다
            _agy_planner(15, 1, tool_calls=[{
                "name": "run_command",
                "args": {"CommandLine": json.dumps("gh pr list --state open")},
            }]),
            _agy_generic(15, 1, "https://github.com/o/app/pull/999\n"),
            # read_file SKILL.md → skills
            _agy_planner(15, 2, tool_calls=[{
                "name": "read_file",
                "args": {"Path": json.dumps("/Users/me/.claude/skills/dev-webview-deploy/SKILL.md")},
            }]),
            # git commit + gh pr create → commits, pr_actions, prs
            _agy_planner(15, 3, tool_calls=[
                {"name": "run_command", "args": {"CommandLine": json.dumps("git commit -m 'fix(PH-7024): 배지 수정'")}},
                {"name": "run_command", "args": {"CommandLine": json.dumps('gh pr create --title "[PH-7024] 배지 수정"')}},
            ]),
            _agy_generic(15, 3, "Creating pull request...\nhttps://github.com/o/app/pull/10617\n"),
            _agy_planner(15, 4, content="PR #10617 을 생성했습니다."),
            _agy_user("밖에서 한 말", 19, 0),
        ], meta={"cid": "conv-1", "cwd": "/w/app", "repo": "app", "branch": "feature/PH-7024", "title": "PH-7024 배지"})
        self.assertEqual(s["source"], "agy")
        self.assertEqual(s["title"], "PH-7024 배지")
        self.assertEqual(s["branch"], "feature/PH-7024")
        self.assertEqual([p for _, p in s["prior"]], ["PH-7024 작업 이어서 해줘"])
        self.assertEqual([p for _, p in s["prompts"]], ["/Users/me/HANDOFF.md 보고 PR 올려줘"])
        self.assertEqual(s["commits"], ["fix(PH-7024): 배지 수정"])
        self.assertEqual(s["pr_actions"], ["PR 생성: [PH-7024] 배지 수정"])
        self.assertEqual(s["prs"], ["https://github.com/o/app/pull/10617"])
        self.assertEqual(s["skills"], ["dev-webview-deploy"])
        self.assertEqual(s["last_reply"], "PR #10617 을 생성했습니다.")
        self.assertIn("S1 · Agy · app · feature/PH-7024", sessions.digest(s, "S1"))

    def test_truncated_user_request_still_extracted(self):
        row = _agy_user("x", 15, 0, content="<USER_REQUEST>\n긴 요청 본문 일부\n<truncated 999 bytes>")
        s = self.parse([row])
        self.assertEqual([p for _, p in s["prompts"]], ["긴 요청 본문 일부\n<truncated 999 bytes>"])

    def test_lookout_headless_and_subagent_excluded(self):
        # agy_runner.RULES 프리픽스
        self.assertIsNone(self.parse([_agy_user("[실행 환경 — 반드시 지킬 것]\n리뷰해", 15, 0)]))
        # Lookout recap 임시 디렉토리
        self.assertIsNone(self.parse([_agy_user("요약", 15, 0)], meta={"cwd": "/tmp/lookout-recap-abc"}))
        # Lookout 봇 워크트리
        bot = os.path.join(config.HERMES_HOME, "worktrees", "o__app--pr1")
        self.assertIsNone(self.parse([_agy_user("리뷰", 15, 0)], meta={"cwd": bot}))
        # 서브에이전트
        self.assertIsNone(self.parse([_agy_user("조사", 15, 0)], meta={"is_subagent": True}))


class CollectAgyTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.agy_home = os.path.join(self.dir, "antigravity-cli")
        os.makedirs(os.path.join(self.agy_home, "annotations"))
        self.db_path = os.path.join(self.agy_home, "conversation_summaries.db")
        self.conn = sqlite3.connect(self.db_path)
        self.conn.execute(
            "CREATE TABLE conversation_summaries ("
            "conversation_id TEXT PRIMARY KEY, title TEXT, workspace_uris TEXT,"
            "parent_conversation_id TEXT, nesting_depth INTEGER, raw_summary BLOB)"
        )
        self.conn.commit()
        self.addCleanup(self.conn.close)

    def _add_transcript(self, cid, rows, mtime):
        p = os.path.join(self.agy_home, "brain", cid, ".system_generated", "logs", "transcript.jsonl")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        _write_jsonl(p, rows)
        os.utime(p, (mtime, mtime))
        return p

    def test_interactive_collected_and_headless_subagent_excluded(self):
        t0, t1 = _ts(14, 0), _ts(18, 0)
        mt = _ts(15, 0)

        # 1. 정상 대화형 세션 (history + annotation + DB + multi-workspace protobuf)
        self._add_transcript("c-interactive", [_agy_user("세션 요약에 agy 추가", 15, 0)], mt)
        with open(os.path.join(self.agy_home, "history.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"conversationId": "c-interactive", "workspace": "/w/zigbang-client/PH-1"}) + "\n")
            f.write(json.dumps({"conversationId": "c-brandnew", "workspace": "/w/lookout"}) + "\n")
        with open(os.path.join(self.agy_home, "annotations", "c-interactive.pbtxt"), "w", encoding="utf-8") as f:
            f.write('title:"Agy 세션 요약"\n')
        raw_pb = _agy_raw_summary([
            ("file:///Users/me/.zb-task/PH-1", "", "", ""),
            ("file:///w/zigbang-client/PH-1", "zigbang/zigbang-client",
             "https://github.com/zigbang/zigbang-client.git", "feature/PH-1"),
        ])
        self.conn.execute(
            "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?)",
            ("c-interactive", "Agy 세션 요약",
             json.dumps(["file:///Users/me/.zb-task/PH-1", "file:///w/zigbang-client/PH-1"]),
             "", 0, raw_pb),
        )

        # 2. 방금 시작해 아직 제목이 없는 대화형 세션 (history.jsonl 에만 있음) → 포함
        self._add_transcript("c-brandnew", [_agy_user("방금 물어본 질문", 15, 10)], mt)

        # 3. history.jsonl 에서 밀렸지만 annotation 이 있는 대화형 세션 → 포함
        self._add_transcript("c-ann-only", [_agy_user("오래된 대화형 작업", 15, 20)], mt)
        with open(os.path.join(self.agy_home, "annotations", "c-ann-only.pbtxt"), "w", encoding="utf-8") as f:
            f.write('title:"이전 대화"\n')
        self.conn.execute(
            "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?)",
            ("c-ann-only", "", json.dumps(["file:///w/single-page"]), "", 0, b""),
        )

        # 4. headless agy -p (history 없음, annotation 없음, DB title 비어 있음) → 제외
        self._add_transcript("c-headless", [_agy_user("PR diff 검토해", 15, 30)], mt)
        self.conn.execute(
            "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?)",
            ("c-headless", "", json.dumps(["file:///w/lookout"]), "", 0, b""),
        )

        # 5. 서브에이전트 (parent_conversation_id 있음) → 제외
        self._add_transcript("c-subagent", [_agy_user("서브 조사", 15, 40)], mt)
        self.conn.execute(
            "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?)",
            ("c-subagent", "Subagent Title", json.dumps(["file:///w/lookout"]), "c-interactive", 1, b""),
        )
        self.conn.commit()

        with mock.patch.object(sessions, "CLAUDE_PROJECTS", os.path.join(self.dir, "none-claude")), \
                mock.patch.object(sessions, "CODEX_SESSIONS", os.path.join(self.dir, "none-codex")), \
                mock.patch.object(sessions, "AGY_HOME", self.agy_home):
            got = sessions.collect(t0, t1)

        by_sid = {s["sid"]: s for s in got}
        self.assertEqual(set(by_sid.keys()), {"c-interactive", "c-brandnew", "c-ann-only"})
        self.assertEqual(by_sid["c-interactive"]["repo"], "zigbang-client")
        self.assertEqual(by_sid["c-interactive"]["branch"], "feature/PH-1")
        self.assertEqual(by_sid["c-interactive"]["title"], "Agy 세션 요약")
        self.assertEqual(by_sid["c-brandnew"]["repo"], "lookout")
        self.assertEqual(by_sid["c-ann-only"]["title"], "이전 대화")
        self.assertEqual(by_sid["c-ann-only"]["repo"], "single-page")


if __name__ == "__main__":
    unittest.main()
