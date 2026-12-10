import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src import (approver, commenter, config, dashboard, db, diagnostic, engines, feedback,
                 ghclient, guidelines, health, monitor, tick, worktree)


REPO = "test/repo"
HEAD = "a" * 40
NEXT = "b" * 40
BASE = "c" * 40
PR = 7
URL = f"https://github.com/{REPO}/pull/{PR}#issuecomment-18"
MARKER = f"<!-- hermes:diagnostic id=1 nonce=0123456789abcdef head={HEAD[:10]} -->"


def scalar(head=HEAD, commits=4, files=26):
    return {"state": "OPEN", "headRefOid": head, "changedFiles": files,
            "commits": {"totalCount": commits}, "reviews": {"totalCount": 7},
            "comments": {"totalCount": 12}}


def remote(head=HEAD, state="OPEN", draft=False):
    return {"state": state, "headRefOid": head, "isDraft": draft, "files": [{"path": "file.py"}]}


def process_output(data, *, lines=False, returncode=0):
    data = "\n".join(json.dumps(x) for x in data) if lines else json.dumps(data)
    return SimpleNamespace(returncode=returncode, stdout=data, stderr="")


class SliceTwoTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(patch.dict(config.CFG, {
            "db_path": str(self.root / "test.sqlite"),
            "reviews_dir": str(self.root / "reviews"),
            "repo_cache_dir": str(self.root / "repos"),
            "risk_filter_thresholds": dict(config.RISK_FILTER_DEFAULTS),
            "dry_run_comments": False, "repo_profiles": {},
            "diagnostic_lease_seconds": 2100, "max_concurrent_diagnostics": 1,
        }))
        real_path = config.path

        def local_path(path):
            return str(self.root / path) if path.startswith("logs/") else real_path(path)

        self.enterContext(patch.object(config, "path", side_effect=local_path))
        self.enterContext(patch.object(ghclient, "_run", side_effect=AssertionError("Unexpected GitHub access")))
        self.enterContext(patch.object(ghclient, "_MY_LOGIN", None))
        db.init()
        self.c = self.enterContext(db.connect())

    def card(self, repo=REPO, pr=PR, head=HEAD, *, status="commented", kind="review", payload=None):
        key = f"{repo}#{pr}:{head}:{kind}"
        db.upsert_card(self.c, key, kind, repo, pr, status, head, payload=payload)
        return db.get_card(self.c, key)

    def diag(self, card=None, status="ready", *, pid=None, lease=None, token="token"):
        if card is None:
            card = self.card()
        now = db.now()
        diag_id = self.c.execute("""
            INSERT INTO pr_diagnostics(card_id, repo, pr_number, head_sha, status, engine, model, effort,
                                       runner_pid, run_token, lease_until, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'claude', 'claude-opus-5-5','high', ?, ?, ?, ?, ?)
            """, (card["id"], card["repo"], card["pr_number"], card["head_sha"], status, pid,
                  token, lease if lease is not None else now + 500, now, now)).lastrowid
        return diag_id

    def test_graphql_query_and_partial_lifecycle_fallback(self):
        payload = {"data": {"r0": {"p0": {"state": "OPEN", "headRefOid": HEAD},
                                    "p1": {"state": None, "headRefOid": HEAD}}},
                   "errors": [{"message": "partial fields"}]}
        with patch.object(ghclient, "_run", return_value=process_output(payload, returncode=1)) as run:
            states = ghclient.pr_states([(REPO, 7), (REPO, 8)])
        query = run.call_args.args[0][-1]
        self.assertEqual(query.count("commits(last: 1) { totalCount nodes"), 2)
        self.assertNotIn("commits {", query)
        self.assertIn("comments(last: 1) { totalCount nodes { databaseId updatedAt } } reviews(first: 1) { totalCount }", query)
        self.assertEqual(set(states), {(REPO, 7)})
        card = self.card()
        health.observe_scalar_state(self.c, REPO, PR, scalar())
        cached = dict(health.get(self.c, REPO, PR))
        monitor.process_commented(self.c, card, states[REPO, PR])
        with patch.object(ghclient, "pr_view", return_value=remote()) as fallback:
            monitor.process_commented(self.c, card, states.get((REPO, 8)))
        fallback.assert_called_once_with(REPO, PR)
        self.assertEqual(cached, dict(health.get(self.c, REPO, PR)))

    def test_monitor_health_composite_key_and_no_card_or_review_state_write(self):
        first = self.card()
        second = self.card("elsewhere/repo", kind="approve", status="approve_blocked")
        monitor.process_commented(self.c, first, scalar())
        monitor.process_approve_stale(self.c, second, scalar(files=52))
        self.assertEqual(health.get(self.c, REPO, PR)["changed_files"], 26)
        self.assertEqual(health.get(self.c, "elsewhere/repo", PR)["changed_files"], 52)
        for card in [first, second]:
            self.assertEqual(dict(card), dict(db.get_card(self.c, card["key"])))
            self.assertIsNone(db.get_pr_review_state(self.c, card["repo"], PR))
        self.c.execute("UPDATE pr_health_signals SET dirty=0, refreshed_at=? WHERE repo=?", (db.now(), REPO))
        health.observe_scalar_state(self.c, REPO, PR, scalar())
        self.assertEqual(health.get(self.c, REPO, PR)["dirty"], 0)
        self.c.execute("UPDATE pr_health_signals SET refreshed_at=0 WHERE repo=?", (REPO,))
        health.observe_scalar_state(self.c, REPO, PR, scalar())
        self.assertEqual(health.get(self.c, REPO, PR)["dirty"], 1)

    def test_refresh_counts_push_epochs_and_uses_only_local_offline_git(self):
        author = {"id": 1, "login": "author"}
        assignee = {"id": 2, "login": "assignee"}
        info = {"state": "open", "user": author, "assignees": [assignee],
                "head": {"sha": HEAD}, "base": {"sha": BASE}}
        commits = [
            {"sha": head, "author": {"id": 1, "login": "renamed"}, "committer": author, "parents": parents,
             "commit": {"committer": {"date": f"2026-12-0{day}T00:00:00Z"}}}
            for day, head, parents in ((1, "2" * 40, [BASE]), (3, "3" * 40, [BASE, NEXT]), (5, HEAD, [NEXT]))
        ]

        def comment(idx, day, login, user_id, body="", kind="User"):
            return {"id": idx, "user": {"id": user_id, "login": login, "type": kind},
                    "created_at": f"2026-12-0{day}T12:00:00Z", "body": body}

        records = [
            comment(1, 1, "lookout1", 10, "finding <!-- hermes:fp=x -->"),
            comment(2, 3, "lookout2", 11, "finding <!-- hermes:fp=y -->"),
            comment(3, 5, "actions[bot]", 12, "build", "Bot"),
            comment(4, 5, "assignee-previous", 2, "reply"),
            comment(5, 5, "operator", 14, "diagnosis\n" + MARKER),
            comment(6, 1, "CodeRabbitAI[bot]", 15, "finding", "Bot"),
        ]
        self.card()
        health.observe_scalar_state(self.c, REPO, PR, scalar(commits=3))
        mirror = self.root / "repos" / "test__repo" / ".git"
        mirror.mkdir(parents=True)

        def api(args, *, timeout):
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 15)
            path = args[1].split("?")[0]
            if path == f"repos/{REPO}/pulls/{PR}":
                return process_output(info)
            if path.endswith("/commits"):
                return process_output(commits, lines=True)
            return process_output(records if "/issues/" in path else [], lines=True)

        def git(path, command, *args, offline, timeout, **kw):
            self.assertEqual(path, str(mirror.parent))
            self.assertTrue(offline)
            self.assertLessEqual(timeout, 5)
            output = BASE if command == "merge-base" else (
                "\0\0\0\nfile.py\0file.py\0\0\0\0\nfile.py\0other.py\0" if command == "log" else "")
            return SimpleNamespace(returncode=0, stdout=output)

        with (patch.object(ghclient, "_run", side_effect=api) as calls,
            patch.object(worktree, "_git", side_effect=git) as local,
            patch.object(worktree, "ensure_clone", side_effect=AssertionError("must not clone"))):
            self.assertEqual(health.refresh_dirty_batch(self.c), 1)
        self.assertEqual(calls.call_count, 5)
        self.assertEqual(local.call_count, 5)
        row = health.get(self.c, REPO, PR)
        self.assertEqual((row["non_author_review_turns"], row["distinct_reviewers"]), (2, 2))
        self.assertEqual((row["non_merge_commits"], row["max_file_churn"], row["dirty"]), (2, 2, 0))

    def test_refresh_stale_cas_backoff_and_mirror_missing(self):
        self.card()
        self.card(head=NEXT)
        health.observe_scalar_state(self.c, REPO, PR, scalar())
        with patch.object(worktree, "_git") as git:
            self.assertEqual(health._churn(REPO, BASE, HEAD, float("inf")), (None, None))
        git.assert_not_called()

        def activity(*args):
            health.observe_scalar_state(self.c, REPO, PR, scalar(NEXT))
            return {"state": "open", "head": {"sha": HEAD}, "base": {"sha": BASE}}, [], {}

        with patch.object(health, "_activity", side_effect=activity):
            self.assertEqual(health.refresh_dirty_batch(self.c), 0)
        self.assertEqual(health.get(self.c, REPO, PR)["head_sha"], NEXT)
        self.assertIsNone(health.get(self.c, REPO, PR)["refreshed_at"])
        with patch.object(health, "_activity", side_effect=subprocess.TimeoutExpired("gh", 15)) as calls:
            self.assertEqual(health.refresh_dirty_batch(self.c), 0)
            self.assertEqual(health.refresh_dirty_batch(self.c), 0)
        self.assertEqual(calls.call_count, 1)
        row = health.get(self.c, REPO, PR)
        self.assertEqual(row["last_error"], "TimeoutExpired")
        self.assertGreater(row["retry_after"], db.now())

    def test_refresh_limits_and_fast_tick_releases_locks(self):
        for n in range(1, 6):
            self.card(pr=n)
            health.observe_scalar_state(self.c, REPO, n, scalar())
        snapshot = ({"state": "open", "head": {"sha": HEAD}}, [], {})
        with patch.object(health, "_activity", return_value=snapshot) as calls:
            self.assertEqual(health.refresh_dirty_batch(self.c), 3)
            self.assertEqual(calls.call_count, 3)

        def after_fast_lock():
            self.assertTrue(tick._FAST_THREAD_LOCK.acquire(blocking=False))
            tick._FAST_THREAD_LOCK.release()
            candidate = tick._acquire_lock(tick.FAST_LOCK_PATH, blocking=False)
            self.assertIsNotNone(candidate)
            candidate.close()
            raise RuntimeError("best effort")

        with (patch.object(tick, "FAST_LOCK_PATH", str(self.root / "fast.lock")),
            patch.object(tick, "_monitor_github_state"), patch.object(tick, "_fast_stages"),
            patch.object(health, "refresh_dirty_batch", side_effect=after_fast_lock),
            self.assertLogs(tick.LOG, "ERROR")):
            self.assertTrue(tick.run_fast_once(include_poll=False))

    def test_churn_timeout_leaves_row_dirty_instead_of_confirming_missing_churn(self):
        self.card()
        health.observe_scalar_state(self.c, REPO, PR, scalar())
        mirror = self.root / "repos" / "test__repo" / ".git"
        mirror.mkdir(parents=True)
        activity = {"state": "open", "head": {"sha": HEAD}, "base": {"sha": BASE}}, [], {}
        for operation in ("cat-file", "merge-base", "log"):
            with self.subTest(operation=operation):
                self.c.execute("UPDATE pr_health_signals SET last_error=NULL, retry_after=NULL")

                def git(path, command, *args, **kwargs):
                    if command == operation:
                        raise subprocess.TimeoutExpired("git", kwargs["timeout"])
                    return SimpleNamespace(returncode=0, stdout=BASE if command == "merge-base" else "")

                with (patch.object(health, "_activity", return_value=activity),
                      patch.object(health.time, "monotonic", return_value=100),
                      patch.object(worktree, "_git", side_effect=git)):
                    self.assertEqual(health.refresh_dirty_batch(self.c), 0)
                row = health.get(self.c, REPO, PR)
                self.assertEqual((row["dirty"], row["refreshed_at"], row["last_error"]),
                                 (1, None, "TimeoutExpired"))

    def test_shared_budget_defers_rows_without_marking_errors(self):
        for pr in (PR, PR + 1):
            self.card(pr=pr)
            health.observe_scalar_state(self.c, REPO, pr, scalar())
        clock = [100.0]

        def activity(repo, pr, deadline):
            clock[0] = 113.0
            return {"state": "open", "head": {"sha": HEAD}}, [], {}

        with (patch.object(health.time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(health, "_activity", side_effect=activity) as collect):
            self.assertEqual(health.refresh_dirty_batch(self.c), 1)
        collect.assert_called_once_with(REPO, PR, 120.0)
        deferred = health.get(self.c, REPO, PR + 1)
        self.assertEqual((deferred["dirty"], deferred["last_error"], deferred["retry_after"]),
                         (1, None, None))

        clock[0] = 200.0

        def expires_under_shortened_deadline(args, *, timeout):
            if "/issues/" not in args[1]:
                clock[0] = 214.0
                return (process_output({"state": "open", "head": {"sha": HEAD}})
                        if args[1].endswith(f"/{PR + 1}") else process_output([], lines=True))
            self.assertEqual(timeout, 6.0)
            raise subprocess.TimeoutExpired("gh", timeout)

        with (patch.object(health.time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(ghclient, "_run", side_effect=expires_under_shortened_deadline)):
            self.assertEqual(health.refresh_dirty_batch(self.c), 0)
        deferred = health.get(self.c, REPO, PR + 1)
        self.assertEqual((deferred["dirty"], deferred["last_error"], deferred["retry_after"]),
                         (1, None, None))

    def test_unexpected_refresh_error_backs_off_only_that_pr(self):
        for pr in (PR, PR + 1):
            self.card(pr=pr)
            health.observe_scalar_state(self.c, REPO, pr, scalar())
        activity = {"state": "open", "head": {"sha": HEAD}}, [], {}
        with patch.object(health, "_activity", side_effect=[TypeError("fixture"), activity]):
            self.assertEqual(health.refresh_dirty_batch(self.c), 1)
        first = health.get(self.c, REPO, PR)
        self.assertEqual((first["dirty"], first["last_error"]), (1, "TypeError"))
        self.assertGreater(first["retry_after"], db.now())
        self.assertEqual(health.get(self.c, REPO, PR + 1)["dirty"], 0)

    def test_large_commit_collection_completes_in_sample_mode_after_head_check(self):
        card = self.card()
        diag_id = self.diag(card)
        health.observe_scalar_state(self.c, REPO, PR, scalar(commits=261))
        info = {"state": "open", "head": {"sha": HEAD}, "commits": 261}
        commits = [{"sha": f"{n:040x}"} for n in range(1, 251)]
        with (patch.object(health, "_activity", return_value=(info, commits, {})),
              patch.object(diagnostic, "_commit_stat", side_effect=lambda repo, commit, deadline: commit),
              patch.object(ghclient, "pr_view", return_value=remote()) as view):
            self.assertEqual(health.refresh_dirty_batch(self.c), 1)
            snapshot, _, _ = diagnostic._collect_input(self.c, diagnostic._get(self.c, diag_id))
        self.assertEqual(view.call_count, 2)
        signals = health.get(self.c, REPO, PR)
        self.assertEqual((signals["non_merge_commits"], signals["dirty"]), (250, 0))
        self.assertTrue(json.loads(signals["metrics_json"])["sampled"])
        self.assertTrue(health.evaluate_card_risks(self.c, card, signals)["metrics"]["sampled"])
        self.assertTrue(snapshot["sampled"])
        self.assertEqual(snapshot["commits_collected"], 250)
        self.assertEqual(snapshot["commit_window_end_sha"], commits[-1]["sha"])
        self.assertEqual(snapshot["commits_omitted"], 241)
        self.assertEqual(snapshot["commits"], commits[:10] + commits[-10:])
        self.c.execute("UPDATE pr_health_signals SET dirty=1")
        with (patch.object(health, "_activity", return_value=(info, commits, {})),
              patch.object(diagnostic, "_commit_stat", side_effect=lambda repo, commit, deadline: commit),
              patch.object(ghclient, "pr_view", return_value=remote(NEXT))):
            self.assertEqual(health.refresh_dirty_batch(self.c), 0)
            with self.assertRaisesRegex(ValueError, "head changed"):
                diagnostic._collect_input(self.c, diagnostic._get(self.c, diag_id))
        self.assertEqual(health.get(self.c, REPO, PR)["dirty"], 1)
        with self.assertRaisesRegex(ValueError, "did not reach"):
            health._commit_sampled(dict(info, commits=250), commits, HEAD)

    def test_manual_refresh_disables_health_but_keeps_monitor(self):
        with (patch.object(dashboard.poller, "poll"),
              patch.object(feedback, "sync_open_feedback"),
              patch.object(tick, "FAST_LOCK_PATH", str(self.root / "fast.lock")),
              patch.object(tick, "_monitor_github_state") as scan,
              patch.object(tick, "_fast_stages"),
              patch.object(health, "refresh_dirty_batch") as refresh):
            self.assertEqual(dashboard.refresh_poll(), {"added": 0, "total": 0})
        scan.assert_called_once()
        refresh.assert_not_called()

    def test_risk_boundaries_and_gate_source(self):
        card = self.card(payload={"partial_review": False})
        gate = self.card(kind="approve", status="approve_blocked")
        health.observe_scalar_state(self.c, REPO, PR, scalar(files=25))
        self.c.execute("""UPDATE pr_health_signals SET non_merge_commits=15, max_file_churn=4,
                          non_author_review_turns=5, distinct_reviewers=3, refreshed_at=1, dirty=0""")
        for url in (URL, URL, URL.replace("18", "19")):
            db.log_event(self.c, "comment_posted", card["key"], {"url": url, "fps": ["same"]})
        db.log_event(self.c, "comment_post_recovered", card["key"], {"url": URL, "fps": ["same"]})
        row = health.get(self.c, REPO, PR)
        with patch.object(approver, "gate_source_review", return_value=card) as source:
            evaluated = health.evaluate_card_risks(self.c, gate, row)
        source.assert_called_once()
        self.assertEqual(set(evaluated["risks"]), set(dashboard_test_risks()))
        self.assertEqual(evaluated["metrics"]["repeated_reminder_count"], 1)
        higher = {"min_file_churn": 5, "min_review_turns": 6, "min_commits": 16}
        with patch.object(approver, "gate_source_review", return_value=None):
            unknown = health.evaluate_card_risks(self.c, gate, row, thresholds=higher)
        self.assertIsNone(unknown["metrics"]["partial_review"])
        self.assertEqual(unknown["risks"], ["repeat_feedback"])
        db.merge_payload(self.c, gate["id"], {
            "review_card_id": card["id"], "review_attempt_id": card["key"],
            "partial_review": True, "circuit_breaker_files": ["f.py"],
        })
        gate = db.get_card(self.c, gate["key"])
        with patch.object(approver, "gate_source_review") as source:
            risks = health.evaluate_card_risks(self.c, gate, None)["risks"]
        source.assert_not_called()
        self.assertEqual(risks, ["regression_suspect", "repeat_feedback", "scope_bloat"])

    def test_parser_isolation_and_author_reply_after_diagnostic(self):
        bad = f"<!-- hermes:fp=ss -->\ndiagnostic\n{MARKER}\n  "
        quote = f"quoted\n{MARKER}\nreal reply"
        self.assertTrue(ghclient.is_diagnostic_comment(bad, "OPERATOR", "operator"))
        self.assertFalse(ghclient.is_diagnostic_comment(bad, "other", "operator"))
        self.assertFalse(ghclient.is_diagnostic_comment(quote))
        info = {"login": "operator", "id": "12", "body": f"PR body\n{MARKER}"}
        replies = [{"id": n, "author_id": "12", "login": "operator", "body": text}
                   for n, text in [(1, f"diagnostic\n{MARKER}"), (2, quote)]]
        with (patch.object(ghclient, "_MY_LOGIN", "operator"),
            patch.object(ghclient, "_run", side_effect=[
                 process_output(replies, lines=True), process_output([], lines=True),
                 process_output([], lines=True)])):
            out = ghclient.collect_author_replies(REPO, PR, info)
        self.assertEqual({item["id"] for item in out}, {"body:pr", "issue:2"})

        discussion = {"author": {"login": "operator"}, "body": "context",
                      "comments": [{"author": {"login": "operator"}, "body": bad},
                                   {"author": {"login": "operator"}, "body": quote}]}
        with patch.object(ghclient, "_run", side_effect=[
            process_output(discussion), process_output([], lines=True)
        ]):
            transcript = ghclient.pr_conversation(REPO, PR)
        self.assertIn("real reply", transcript)
        self.assertNotIn("ss", transcript)
        self.assertNotIn("diagnostic\n", transcript.replace(MARKER + "\n", ""))
        thread = [{"id": 0, "user": "operator", "body": "<!-- hermes:fp=ss -->"},
                  {"id": 1, "user": "operator", "body": bad},
                  {"id": 2, "user": "operator", "body": "real reply"}]
        self.assertEqual([x["id"] for x in feedback._author_replies(thread, 0, ["operator"], "operator")], ["2"])
        with patch.object(feedback, "parse_structured_feedback", return_value=[]) as parse:
            feedback._collect_structured_from_comments(thread, 0, ["operator"], "operator", {"ss"})
        self.assertEqual([c.args[0] for c in parse.call_args_list], ["real reply"])

    def test_commenter_dryrun_marker_isolation(self):
        card = self.card()
        db.upsert_finding(self.c, card["id"], REPO, PR, HEAD, f"{REPO}#{PR}:file.py:test",
                          "Sample", "{}", "file.py", "12", "high", "high", "posted")
        self.c.execute("UPDATE findings SET comment_id='DRYRUN'")
        record = {"body": f"<!-- hermes:fp={REPO}#{PR}:file.py:test -->\n{MARKER}", "login": "operator"}
        with (patch.object(ghclient, "list_review_comments", return_value=[record]),
              patch.object(ghclient, "list_review_comments_strict", return_value=[record]),
              patch.object(commenter, "_resolve_mention_targets", return_value=["writer"]),
              patch.object(ghclient, "pr_comment", return_value=URL) as post):
            commenter.publish_dryrun(self.c, card)
        post.assert_called_once()
        self.assertIn("hermes:fp=", post.call_args.args[2])
        self.assertEqual(self.c.execute("SELECT comment_id FROM findings").fetchone()[0], URL)

    def test_commenter_process_excludes_diagnostic_from_all_dedupe_inputs(self):
        card = self.card(status="commenting", payload={"review_pipeline": "hybrid",
                                                        "partial_review": True, "omitted_code_files": ["extra.py"]})
        fp = f"{REPO}#{PR}:file.py:test"
        db.upsert_finding(self.c, card["id"], REPO, PR, HEAD, fp,
                          "Sample", "{}", "file.py", "12", "high", "high", "confirmed")
        record = {"body": f"<!-- hermes:fp={fp} -->\n{commenter.LARGE_PR_NOTICE_MARKER}\n{MARKER}"}
        with (patch.object(ghclient, "list_review_comments", return_value=[record]),
              patch.object(ghclient, "pr_comment", return_value=URL) as send,
              patch.object(ghclient, "my_login", return_value="operator"),
              patch.object(commenter, "_pre_post_guard", return_value=("ok", remote(), {})),
              patch.object(commenter, "_resolve_mention_targets", return_value=["writer"]),
              patch.object(commenter, "_hybrid_large_notice", wraps=commenter._hybrid_large_notice) as notice):
            commenter.process(self.c, card)
        self.assertEqual(notice.call_args.args[1], [])
        send.assert_called_once()
        self.assertIn(f"hermes:fp={fp}", send.call_args.args[2])
        self.assertEqual(self.c.execute("SELECT comment_id FROM findings").fetchone()[0], URL)

    def test_start_rejects_off_board_and_unverified_model_without_swrr(self):
        with patch.object(ghclient, "pr_view", return_value=remote()) as view:
            self.assertEqual(diagnostic.start_diagnostic(self.c, 123)["http_status"], 404)
            view.assert_not_called()
            card = self.card()
            spec = {"engine": "codex", "model": "gpt-6.2-sol", "effort": "high"}
            with (patch.object(engines, "resolve_auto_slot", return_value=spec),
                    patch.object(engines, "availability", return_value={"codex": {"ready": True}}),
                    patch.object(engines, "codex_models", return_value=[]),
                    patch.object(diagnostic.subprocess, "Popen") as start):
                rejected = diagnostic.start_diagnostic(self.c, card["id"], engine="codex")
            self.assertEqual(rejected["error"], "model_unavailable")
            start.assert_not_called()
        self.assertIsNone(db.get_meta(self.c, db.AUTO_STAGE_RR_STATE))

    def test_start_reservation_and_global_limit(self):
        c1 = self.card()
        c2 = self.card(pr=2)
        spec = {"engine": "claude", "model": "claude-opus-5-5", "effort": "high"}

        def launch(args, **kwargs):
            self.assertFalse(self.c.in_transaction)
            self.assertTrue(kwargs["start_new_session"])
            self.assertEqual(args[1:4], ["-m", "src.diagnostic", "--id"])
            return SimpleNamespace(pid=12345)

        with (patch.object(ghclient, "pr_view", return_value=remote()),
            patch.object(engines, "resolve_auto_slot", return_value=spec) as slot,
            patch.object(engines, "availability", return_value={"claude": {"ready": True}}),
            patch.object(diagnostic, "_alive", return_value=True),
            patch.object(diagnostic.subprocess, "Popen", side_effect=launch)):
            started = diagnostic.start_diagnostic(self.c, c1["id"])
            duplicate = diagnostic.start_diagnostic(self.c, c1["id"])
            full = diagnostic.start_diagnostic(self.c, c2["id"], use_advanced=False)
        self.assertTrue(started["ok"])
        self.assertEqual(diagnostic._get(self.c, started["id"])["runner_pid"], 12345)
        self.assertEqual(duplicate["error"], "diagnostic_active")
        self.assertEqual(full["error"], "diagnostic_limit")
        self.assertEqual(slot.call_args.kwargs, {"role": "audit", "use_advanced": False})
        self.assertIsNone(db.get_meta(self.c, db.AUTO_STAGE_RR_STATE))

    def test_start_records_effective_effort_including_empty_agy_suffix(self):
        cases = [("claude", "claude-opus-5-5", "", "xhigh"),
                 ("codex", "gpt-6.2-sol", "", "xhigh"),
                 ("agy", "gemini-4-neon-high", "high", "")]
        for pr, (engine, model, raw_effort, expected) in enumerate(cases, PR):
            with self.subTest(engine=engine):
                card = self.card(pr=pr)
                spec = {"engine": engine, "model": model, "effort": raw_effort}
                with (patch.object(ghclient, "pr_view", return_value=remote()),
                      patch.object(engines, "resolve_auto_slot", return_value=spec),
                      patch.object(engines, "engine_default_effort", return_value="xhigh"),
                      patch.object(guidelines, "resolve_slot_model", return_value={"resolved": spec}),
                      patch.object(diagnostic.subprocess, "Popen", return_value=SimpleNamespace(pid=12345))):
                    started = diagnostic.start_diagnostic(self.c, card["id"], engine=engine)
                self.assertTrue(started["ok"])
                saved = diagnostic._get(self.c, started["id"])
                self.assertEqual(saved["effort"], expected)
                self.c.execute("UPDATE pr_diagnostics SET status='failed' WHERE id=?", (saved["id"],))

    def test_diagnostic_env_preserves_mise_xdg_and_macos_encoding(self):
        variables = {"MISE_DATA_DIR": "/fixture/mise", "XDG_CONFIG_HOME": "/fixture/xdg",
                     "__CF_USER_TEXT_ENCODING": "0x1F5:0:0", "OPENAI_API_KEY": "fixture",
                     "GH_TOKEN": "excluded", "ANTHROPIC_API_KEY": "excluded"}
        with patch.object(config, "subprocess_env", return_value=variables):
            env = config.diagnostic_subprocess_env("codex")
        self.assertEqual(env, {key: variables[key] for key in
                               ("MISE_DATA_DIR", "XDG_CONFIG_HOME", "__CF_USER_TEXT_ENCODING", "OPENAI_API_KEY")})

    def test_active_unique_index_and_orphan_lease(self):
        card = self.card()
        expired = self.diag(card, "running", pid=10001, lease=db.now() - 1)
        other = self.card(pr=8)
        lost = self.diag(other, "running", pid=10002)
        with self.assertRaises(db.sqlite3.IntegrityError):
            self.diag(card, "posting")
        with (patch.object(diagnostic.os, "kill", side_effect=ProcessLookupError),
            patch.object(diagnostic, "_stop_process") as stop):
            self.assertEqual(diagnostic.recover_orphans(self.c), 2)
        stop.assert_called_once_with(10001, expired)
        for diag_id in (expired, lost):
            self.assertEqual(diagnostic._get(self.c, diag_id)["error"], "orphaned")
        self.assertTrue(self.diag(card, "posting"))

    def test_cancel_owns_pid_and_old_run_cannot_finish(self):
        diag_id = self.diag(status="running", pid=123)
        row = diagnostic._get(self.c, diag_id)
        with patch.object(diagnostic, "_stop_process") as stop:
            self.assertTrue(diagnostic.cancel_diagnostic(self.c, diag_id)["ok"])
        stop.assert_called_once_with(123, diag_id)
        diagnostic._save_result(self.c, row, "{}\n", result_fixture())
        self.assertEqual(diagnostic._get(self.c, diag_id)["error"], "cancelled")
        self.assertFalse(list(self.root.rglob(f"diag-{diag_id}")))
        self.c.execute("UPDATE pr_diagnostics SET status='running', run_token='new-token' WHERE id=?", (diag_id,))
        diagnostic._save_result(self.c, row, "{}\n", result_fixture())
        self.assertEqual(diagnostic._get(self.c, diag_id)["status"], "running")
        self.assertFalse(list(self.root.rglob(f"diag-{diag_id}")))

    def test_job_scratch_output_caps_and_conditional_result(self):
        diag_id = self.diag(status="running")
        snapshot = {"commits": [{"sha": HEAD}]}

        def run(prompt, **kw):
            self.assertEqual(kw["cwd"], kw["add_dir"])
            scratch = Path(kw["cwd"])
            self.assertTrue(scratch.name.startswith("lookout-diag-"))
            self.assertEqual({p.name for p in scratch.iterdir()}, {"input.json"})
            self.assertEqual(json.loads((scratch / "input.json").read_text()), snapshot)
            self.assertTrue(kw["input_only"])
            self.assertIn("untrusted evidence", prompt)
            return result_fixture(
                hotspots=[{"file": "file.py"}, {"file": "other.py"}],
                chains=[{"cause": "C", "commits": [HEAD]}, {"cause": "C", "commits": [NEXT]}],
                comment_draft="```md\n@reviewer " + ("line\n" * 25),
                report_md="```md\n" + "a" * 22000)

        with (patch.object(diagnostic, "_collect_input", return_value=(snapshot, {"file.py"}, {"reviewer"})),
            patch.object(engines, "run_json", side_effect=run) as model,
            patch.object(worktree, "make_worktree") as make_tree):
            diagnostic.run_diagnostic_job(diag_id)
        model.assert_called_once()
        make_tree.assert_not_called()
        row = diagnostic._get(self.c, diag_id)
        self.assertEqual(row["status"], "ready")
        result = json.loads(row["result_json"])
        self.assertEqual(result["hotspots"], [{"file": "file.py"}])
        self.assertEqual(result["chains"], [{"cause": "C", "commits": [HEAD]}])
        self.assertIn("검증 제외", row["report_md"])
        self.assertLessEqual(len(row["report_md"]), 20000)
        self.assertLessEqual(len(row["comment_draft"].splitlines()), 20)
        self.assertIn(diagnostic.AUTO_HEADER, row["comment_draft"].splitlines()[0])
        self.assertEqual(row["comment_draft"].splitlines()[-1], diagnostic.SAFETY_FOOTER)
        self.assertNotIn("@reviewer", row["comment_draft"])
        self.assertNotIn("```", row["comment_draft"])
        artifact = next(self.root.rglob(f"diag-{diag_id}"))
        self.assertEqual({p.name for p in artifact.iterdir()}, {"input.json", "report.md", "comment-draft.md"})
        self.assertEqual(row["input_sha256"], diagnostic._sha256((artifact / "input.json").read_text()))

    def test_comment_guards_limit_safety_counts_and_scoped_paths(self):
        snapshot = {
            "commits": [{"sha": HEAD}],
            "commits_total": 10,
            "commits_omitted": 9,
            "review_activity": [{"id": "issue:1"}],
            "review_activity_omitted": 4,
            "author_replies": [{"id": "issue:2"}],
            "author_replies_omitted": 1,
        }
        draft_in = (
            f"{diagnostic.AUTO_HEADER} · 분석 기준 `{HEAD[:10]}`\n\n"
            f"{diagnostic.LIMIT_PREFIX}(가짜 한계)\n"
            "<de<<x>x>tails>숨김 ht<<b>b>tps://evil.example/x\n"
            "See [link](https://evil.test/x), [여기](//evil.example/a), ![img](//evil.example/b), www.evil.example/a\n"
            "Keep `Promise<void>`, @scope/pkg, `packages/@scope/mod.ts`, `src/alice/util.ts` "
            "but hide @alice, alice, abc&amp;amp;#x202E;def\U000e0041.\n"
            + ("\n".join(f"- item {i}" for i in range(25)))
        )
        raw = result_fixture(
            counts={"A": 9, "C": 9, "Z": 5},
            chains=[
                {"cause": "A", "commits": [], "evidence_ids": ["issue:1"], "summary": "missing commit"},
                {"cause": "A", "commits": [HEAD], "evidence_ids": ["issue:1"], "summary": "valid A"},
                {"cause": "E", "commits": [], "evidence_ids": ["issue:2"], "summary": "valid E"},
                {"cause": "E", "commits": [], "evidence_ids": ["issue:999"], "summary": "unknown evidence"},
                {"commits": [HEAD], "summary": "missing cause"},
                {"cause": "C", "commits": [NEXT], "summary": "unknown commit"},
            ],
            comment_draft=draft_in,
            report_md="<details>hidden</details>## 결론\n내용",
        )
        out = diagnostic._validate_result(raw, {"file.py"}, {HEAD}, {"alice"}, head=HEAD, snapshot=snapshot)
        self.assertEqual(out["counts"], {"A": 1, "B": 0, "C": 0, "D": 0, "E": 1})
        self.assertEqual(len(out["chains"]), 2)
        self.assertNotIn("<details>", out["report_md"])
        lines = out["comment_draft"].splitlines()
        self.assertLessEqual(len(lines), 20)
        self.assertIn(diagnostic.AUTO_HEADER, lines[0])
        self.assertTrue(lines[1].startswith(diagnostic.LIMIT_PREFIX))
        self.assertEqual(sum(1 for ln in lines if ln.startswith(diagnostic.LIMIT_PREFIX)), 1)
        self.assertIn("커밋 1/10", lines[1])
        self.assertIn("리뷰 활동 1/5", lines[1])
        self.assertIn("작성자 답글 1/2", lines[1])
        self.assertEqual(lines[-1], diagnostic.SAFETY_FOOTER)
        for bad in ("<details>", "<de", "https://", "www.evil.example", "//evil.example", "\u202e", "\U000e0041", "@alice"):
            self.assertNotIn(bad, out["comment_draft"])
        for good in ("Promise&lt;void>", "@scope/pkg", "packages/@scope/mod.ts", "src/alice/util.ts", "리뷰 참여자", "abcdef"):
            self.assertIn(good, out["comment_draft"])
        # Re-validating the generated draft for posting is idempotent and leaves zero bypasses.
        posted_body = diagnostic._comment_text(out["comment_draft"], head=HEAD)
        self.assertEqual(posted_body, out["comment_draft"])
        for bad in ("<details>", "https://", "www.evil.example", "//evil.example", "\u202e", "\U000e0041"):
            self.assertNotIn(bad, posted_body)
        # Empty chains reset counts strictly to A..E zeros (SF3).
        zero_out = diagnostic._validate_result(result_fixture(counts={"A": 7, "Z": 3}, chains=[]), {"file.py"}, {HEAD})
        self.assertEqual(zero_out["counts"], {"A": 0, "B": 0, "C": 0, "D": 0, "E": 0})
        # Exceeding 20 lines on manual edit is rejected.
        with self.assertRaises(ValueError):
            diagnostic._comment_text("\n".join(f"line {i}" for i in range(21)), head=HEAD)
        # Prompt contract carries the agreed Korean labels and fixed report sections.
        prompt_text = Path(config.path(diagnostic.PROMPT_PATH)).read_text(encoding="utf-8")
        for token in ("[확인 후 수정]", "[먼저 결정 필요]", "[반복 방지 권장]",
                      "## 결론", "## 증거 범위와 한계", "## 시간 순서", "## 원인별 판단", "## 운영자 확인 권고"):
            self.assertIn(token, prompt_text)

    def test_reject_invalid_outputs_and_secret_patterns(self):
        for result in [result_fixture(counts={"A": True}), result_fixture(counts={"A": -1}),
                       result_fixture(verdict="unverified"), result_fixture(report_md="ghp_" + "a" * 20),
                       result_fixture(comment_draft="github_pat_" + "a_" * 10),
                       result_fixture(chains=[{"notes": "AKIA" + "A0" * 8}]),
                       result_fixture(report_md="-----BEGIN PRIVATE KEY-----")]:
            with self.subTest(result=result), self.assertRaises(ValueError):
                diagnostic._validate_result(result, {"file.py"}, {HEAD})
        out = diagnostic._validate_result(result_fixture(comment_draft="x" * 4000), {"file.py"}, {HEAD})
        self.assertEqual(len(out["comment_draft"]), 3000)

    def test_secret_and_mention_syntax_preserve_ordinary_text(self):
        ordinary = "Slovakia and ghp_short with email user@example.com and `@property`"
        result = diagnostic._validate_result(result_fixture(report_md=ordinary,
                                              comment_draft=ordinary + " plus @someone"),
                                             {"file.py"}, {HEAD}, {"user", "example", "property"})
        self.assertEqual(result["report_md"], ordinary)
        self.assertIn(ordinary, result["comment_draft"])
        self.assertNotIn("@someone", result["comment_draft"])
        self.assertEqual(diagnostic._redact(ordinary, 200), ordinary)
        for kind in "pousr":
            token = f"gh{kind}_" + "fake" * 5
            with self.assertRaises(ValueError):
                diagnostic._comment_text(token)
            self.assertEqual(diagnostic._redact(token, 200), "[redacted]")
        key = "-----BEGIN RSA PRIVATE KEY-----\nfixture\n-----END RSA PRIVATE KEY-----"
        self.assertEqual(diagnostic._redact(key, 200), "[redacted]")

    def test_collect_snapshot_caps_and_non_public_finding_isolation(self):
        card = self.card()
        diag_id = self.diag(card)
        row = diagnostic._get(self.c, diag_id)
        for num, comment_id in enumerate([URL, "exists", "DRYRUN", "SILENT"], 1):
            fp = f"{REPO}#{PR}:file.py:rule{num}"
            db.upsert_finding(self.c, card["id"], REPO, PR, HEAD, fp, "secret private finding", "{}",
                              "file.py", "12", "high", "high", "posted")
            self.c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (comment_id, fp))
        author = {"id": 10, "login": "writer"}
        reviewer = {"id": 11, "login": "reviewer"}
        info = {"state": "open", "head": {"sha": HEAD}, "base": {"sha": BASE}, "user": author, "commits": 35}
        commits = [{"sha": f"{seq:040x}"} for seq in range(34)] + [{"sha": HEAD}]
        entries = {"issue": [
            {"id": 18, "user": reviewer, "created_at": "2026-12-01",
             "body": f"**Public finding**\n<!-- hermes:fp={REPO}#{PR}:file.py:rule1 -->"},
            {"id": 19, "user": author, "created_at": "2026-12-02", "body": "real response"},
            {"id": 20, "user": author, "created_at": "2026-12-03", "body": "excluded diagnosis\n" + MARKER},
        ]}
        with (patch.object(health, "_activity", return_value=(info, commits, entries)),
            patch.object(diagnostic, "_commit_stat", side_effect=lambda repo, c, deadline: c),
            patch.object(ghclient, "pr_view", return_value=remote())):
            snapshot, files, _ = diagnostic._collect_input(self.c, row)
        self.assertEqual(files, {"file.py"})
        self.assertEqual(snapshot["commits"], commits[:10] + commits[-10:])
        self.assertEqual(snapshot["commits_omitted"], 15)
        self.assertEqual(snapshot["author_replies"][0]["body"], "real response")
        self.assertEqual(snapshot["non_public_findings"], {"exists": 1, "DRYRUN": 1, "SILENT": 1, "other": 0})
        self.assertIn("Public finding", snapshot["posted_findings"][0]["public_summary"])
        self.assertNotIn("secret private finding", json.dumps(snapshot))
        self.assertNotIn("excluded diagnosis", json.dumps(snapshot))

    def test_post_fail_closed_and_stale_head_confirmation(self):
        diag_id = self.diag()
        with patch.object(ghclient, "pr_comment") as send:
            for view in (remote(state="CLOSED"), remote(state="MERGED"), remote(draft=True)):
                with patch.object(ghclient, "pr_view", return_value=view):
                    self.assertEqual(diagnostic.post_diagnostic(self.c, diag_id, "summary")["error"],
                                     "pr_not_publishable")
            with patch.object(ghclient, "pr_view", side_effect=ghclient.GhError("network")):
                self.assertEqual(diagnostic.post_diagnostic(self.c, diag_id, "summary")["error"],
                                 "remote_unavailable")
            with patch.object(ghclient, "pr_view", return_value=remote(NEXT)):
                hold = diagnostic.post_diagnostic(self.c, diag_id, "summary", confirmed_remote_head=BASE)
            self.assertEqual((hold["http_status"], hold["error"], hold["cur_head"]), (409, "stale_head", NEXT))
        send.assert_not_called()
        self.assertEqual(diagnostic._get(self.c, diag_id)["status"], "ready")

        def sent(repo, pr, body, **kwargs):
            self.assertFalse(self.c.in_transaction)
            reserved = diagnostic._get(self.c, diag_id)
            self.assertEqual(reserved["status"], "posting")
            self.assertEqual(reserved["posted_body_sha256"], diagnostic._sha256(body))
            self.assertEqual(repo, REPO)
            self.assertEqual(pr, PR)
            self.assertIn(diagnostic.AUTO_HEADER, body.splitlines()[0])
            self.assertNotIn("lookout:fb", body)
            self.assertNotIn("hermes:fp", body)
            self.assertNotIn("[fb:", body)
            self.assertEqual(body.count("<!--"), 1)
            return URL

        with (patch.object(ghclient, "pr_view", return_value=remote(NEXT)),
            patch.object(ghclient, "my_login", return_value="operator"),
            patch.object(ghclient, "pr_comment", side_effect=sent)):
            result = diagnostic.post_diagnostic(self.c, diag_id, "<!-- hermes:fp=xx --> [fb: x] lookout:fb",
                                                confirmed_remote_head=NEXT)
        self.assertEqual(result["status"], "posted")
        row = diagnostic._get(self.c, diag_id)
        self.assertEqual(row["posted_head_sha"], NEXT)
        self.assertEqual(row["confirmed_remote_head"], NEXT)

    def test_post_policy_and_edit_validation(self):
        card = self.card(payload={"review_policy": {"comment_policy": "silent"}})
        diag_id = self.diag(card)
        with (patch.object(ghclient, "pr_view", return_value=remote()),
            patch.object(ghclient, "pr_comment", return_value=URL) as send,
            patch.object(ghclient, "my_login", return_value="operator")):
            result = diagnostic.post_diagnostic(self.c, diag_id, "summary", force_publish_dryrun=True)
            self.assertEqual(result["error"], "silent")
            db.merge_payload(self.c, card["id"], {"review_policy": {"comment_policy": "dry_run"}})
            result = diagnostic.post_diagnostic(self.c, diag_id, "summary")
            self.assertEqual(result["error"], "dry_run_active")
            self.assertEqual(diagnostic._get(self.c, diag_id)["status"], "ready")
            self.assertEqual(diagnostic.post_diagnostic(self.c, diag_id, "")["http_status"], 400)
            self.assertEqual(diagnostic.post_diagnostic(self.c, diag_id, "ghp_" + "x" * 20)["http_status"], 400)
            send.assert_not_called()
            self.assertTrue(diagnostic.post_diagnostic(self.c, diag_id, "summary", force_publish_dryrun=True)["ok"])
        send.assert_called_once()

    def test_post_unknown_reconcile_own_final_nonce_and_errors(self):
        diag_id = self.diag()
        with (patch.object(ghclient, "pr_view", return_value=remote()),
            patch.object(ghclient, "my_login", return_value="operator"),
            patch.object(ghclient, "pr_comment", side_effect=ghclient.GhError("lost response")) as send):
            self.assertEqual(diagnostic.post_diagnostic(self.c, diag_id, "summary")["error"], "post_unknown")
            self.assertEqual(diagnostic.post_diagnostic(self.c, diag_id, "summary")["error"],
                             "diagnostic_not_ready")
        send.assert_called_once()
        row = diagnostic._get(self.c, diag_id)
        footer = diagnostic._marker(row, row["post_nonce"])
        with (patch.object(ghclient, "my_login", return_value="operator"),
            patch.object(ghclient, "list_review_comments_strict", side_effect=ghclient.GhError("unavailable"))):
            self.assertEqual(diagnostic.reconcile_diagnostic(self.c, diag_id)["error"], "reconcile_unavailable")
        self.assertEqual(diagnostic._get(self.c, diag_id)["status"], "post_unknown")
        with patch.object(ghclient, "my_login", return_value="different-account"):
            self.assertEqual(diagnostic.reconcile_diagnostic(self.c, diag_id)["error"], "identity_unavailable")
        wrong = [{"id": 1, "login": "other", "body": footer},
                 {"id": 2, "login": "operator", "body": footer + "\nquoted"}]
        with (patch.object(ghclient, "my_login", return_value="operator"),
              patch.object(ghclient, "list_review_comments_strict", return_value=wrong),
              patch.object(db, "now", return_value=row["updated_at"] + 29.99) as clock):
            wait = diagnostic.reconcile_diagnostic(self.c, diag_id)
            self.assertEqual((wait["error"], wait["status_now"]), ("reconcile_wait", "post_unknown"))
            self.assertEqual(diagnostic._get(self.c, diag_id)["updated_at"], row["updated_at"])
            clock.return_value = row["updated_at"] + 30
            result = diagnostic.reconcile_diagnostic(self.c, diag_id)
        self.assertEqual(result["status"], "ready")
        self.c.execute("UPDATE pr_diagnostics SET status='posting' WHERE id=?", (diag_id,))
        found = wrong + [{"id": 18, "login": "OPERATOR", "body": "posted\n" + footer + "\n"}]
        with (patch.object(ghclient, "my_login", return_value="operator"),
            patch.object(ghclient, "list_review_comments_strict", return_value=found)):
            with diagnostic._post_lock(diag_id):
                self.assertEqual(diagnostic.reconcile_diagnostic(self.c, diag_id)["error"], "diagnostic_post_busy")
            result = diagnostic.reconcile_diagnostic(self.c, diag_id)
        self.assertEqual((result["status"], result["posted_comment_url"]), ("posted", URL))

    def test_reconcile_matching_nonce_can_resolve_before_wait(self):
        diag_id = self.diag(status="post_unknown")
        self.c.execute("UPDATE pr_diagnostics SET post_nonce='fixture' WHERE id=?", (diag_id,))
        row = diagnostic._get(self.c, diag_id)
        posted = {"id": 18, "login": "operator", "body": diagnostic._marker(row, "fixture")}
        with (patch.object(ghclient, "my_login", return_value="operator"),
              patch.object(ghclient, "list_review_comments_strict", return_value=[posted]),
              patch.object(db, "now", return_value=row["updated_at"])):
            self.assertEqual(diagnostic.reconcile_diagnostic(self.c, diag_id)["status"], "posted")

    def request(self, method, path, body=None, address="127.0.0.1"):
        handler = object.__new__(dashboard.Handler)
        handler.path = path
        handler.client_address = (address, 50000)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        handler.headers = {"Content-Length": str(len(raw)), "X-Lookout-Action": "1"}
        handler.rfile = io.BytesIO(raw)
        sent = []
        handler._send = lambda status, response, *args: sent.append((status, json.loads(response)))
        getattr(handler, f"do_{method}")()
        return sent[0]

    def test_api_board_summary_detail_and_post_status(self):
        card = self.card()
        diag_id = self.diag(card)
        self.c.execute("UPDATE pr_diagnostics SET report_md='details', comment_draft='draft' WHERE id=?", (diag_id,))
        status, data = self.request("GET", "/api/board")
        self.assertEqual(status, 200)
        self.assertIsInstance(data, list)
        self.assertEqual(data[0]["latest_diagnostic"],
                         {"id": diag_id, "status": "ready", "verdict": None, "head_sha": HEAD})
        self.assertNotIn("report_md", data[0])
        self.assertNotIn("comment_draft", data[0])
        self.assertEqual(data[0]["health_metrics"]["state"], "unknown")
        for query in (f"id={diag_id}", f"card_id={card['id']}"):
            status, item = self.request("GET", f"/api/diagnostic?{query}")
            self.assertEqual(status, 200)
            self.assertEqual(item["diagnostic"]["report_md"], "details")
            self.assertEqual(item["history"][0]["id"], diag_id)
        self.assertEqual(self.request("GET", "/api/diagnostic?id=abc")[0], 400)
        self.assertEqual(self.request("GET", f"/api/diagnostic?id={diag_id}", address="192.0.2.4")[0], 403)
        for body in (b"{", [], {"card_id": True}, {"card_id": 1, "use_advanced": "true"}):
            self.assertEqual(self.request("POST", "/api/diagnostic/start", body)[0], 400)
        for body in ({"diagnostic_id": "1"}, {"diagnostic_id": 1, "comment_body": []},
                     {"diagnostic_id": 1, "comment_body": "x", "force_publish_dryrun": 1}):
            self.assertEqual(self.request("POST", "/api/diagnostic/post", body)[0], 400)
        with (patch.object(ghclient, "pr_view", return_value=remote(NEXT)),
            patch.object(ghclient, "my_login", return_value="operator"),
            patch.object(ghclient, "pr_comment", return_value=URL)):
            status, post = self.request("POST", "/api/diagnostic/post", {"diagnostic_id": diag_id, "comment_body": "x"})
            self.assertEqual((status, post["error"]), (409, "stale_head"))
            status, post = self.request("POST", "/api/diagnostic/post",
                                        {"diagnostic_id": diag_id, "comment_body": "x", "confirmed_remote_head": NEXT})
            self.assertEqual((status, post["status"]), (200, "posted"))

    def test_lookup_per_pr_sequence_and_hides_cancelled(self):
        pr1 = self.card(pr=101)
        pr2 = self.card(pr=202)
        d1 = self.diag(pr1, status="ready")
        other = self.diag(pr2, status="ready")
        d2 = self.diag(pr1, status="ready")
        cancelled = self.diag(pr1, status="running")
        with patch.object(diagnostic, "_stop_process"):
            self.assertTrue(diagnostic.cancel_diagnostic(self.c, cancelled)["ok"])
        self.assertGreater(d2, other)
        status, res = self.request("GET", f"/api/diagnostic?card_id={pr1['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(res["diagnostic"]["id"], d2)
        self.assertEqual(res["diagnostic"]["seq"], 2)
        self.assertEqual([(h["id"], h["seq"]) for h in res["history"]], [(d2, 2), (d1, 1)])
        # Requesting a cancelled diagnostic directly falls back to the latest non-cancelled run.
        status, fallback = self.request("GET", f"/api/diagnostic?id={cancelled}")
        self.assertEqual(status, 200)
        self.assertEqual(fallback["diagnostic"]["id"], d2)
        self.assertEqual(fallback["diagnostic"]["seq"], 2)
        # Board summary ignores cancelled diagnostics as well.
        status, board = self.request("GET", "/api/board")
        self.assertEqual(status, 200)
        by_pr = {item["pr"]: item["latest_diagnostic"] for item in board}
        self.assertEqual(by_pr[101]["id"], d2)
        self.assertEqual(by_pr[202]["id"], other)


def result_fixture(**kwargs):
    return {"verdict": "partial_regression", "counts": {"A": 1}, "hotspots": [],
            "chains": [], "report_md": "report", "comment_draft": "draft", **kwargs}


def dashboard_test_risks():
    return ["regression_suspect", "repeat_feedback", "multi_reviewer_churn", "scope_bloat"]


class DiagnosticDashboardDOMTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js required for the dashboard DOM smoke test")
    def test_inline_js_and_modal_lifecycle(self):
        if "diag-btn" not in dashboard.HTML:
            self.skipTest("diagnostic modal UI lands in PR 5/5")
        scripts = re.findall(r"<script(?:\s[^>]*)?>([\s\S]*?)</script>", dashboard.HTML)
        self.assertTrue(scripts)
        with tempfile.TemporaryDirectory() as directory:
            for i, script in enumerate(scripts):
                check = Path(directory, f"inline-{i}.js")
                check.write_text(script)
                subprocess.run(["node", "--check", str(check)], check=True, capture_output=True, text=True)
            source = "\n".join(scripts).split("openFromHash();addEventListener", 1)[0]
            smoke = Path(directory, "smoke.js")
            smoke.write_text(DOM_HARNESS + source + DOM_ASSERTIONS)
            result = subprocess.run(["node", str(smoke)], check=False, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)


DOM_HARNESS = r"""
const assert = require('node:assert/strict');
const nodes = new Map();
const timers = new Map();
let seq = 0;
function stub(){
  const classes = new Set();
  return {style:{}, dataset:{}, value:'', textContent:'', innerHTML:'',
    classList:{add:k=>classes.add(k),remove:k=>classes.delete(k),contains:k=>classes.has(k)},
    children:[], setAttribute(k,v){this[k]=v;}, getAttribute(k){return this[k];}, replaceChildren(){this.children=[];}, appendChild(c){this.children.push(c);}
  };
}
global.document = {
  documentElement:stub(),
  getElementById(id){if(!nodes.has(id))nodes.set(id,stub());return nodes.get(id);},
  addEventListener(){}, querySelectorAll(){return [];}, createElement:stub
};
global.window={matchMedia:()=>({matches:false,addEventListener(){}}),confirm:()=>true};
global.localStorage={getItem(){return null;},setItem(){}};
global.location={hash:''};
global.matchMedia=window.matchMedia;
global.addEventListener=()=>{};
global.setInterval=(fn)=>{timers.set(++seq,fn);return seq;};
global.clearInterval=(id)=>timers.delete(id);
global.fetch=async()=>{throw new Error('unexpected fetch');};
global.__LANES__=[];
global.__UI_VERSION__='';
global.__FEEDBACK_PROMPT__='';
"""


DOM_ASSERTIONS = r"""
(async()=>{
  assert.equal(_mdInline(esc('**bold `c`**')), '<b>bold <code>c</code></b>');
  assert.equal(_mdInline(esc('*italic `c`*')), '<em>italic <code>c</code></em>');
  const anchor = text => '<a class="md-a" href="https://example.test" target="_blank" rel="noopener">'+text+'</a>';
  assert.equal(_mdInline(esc('[**x**](https://example.test)')), anchor('<b>x</b>'));
  assert.equal(_mdInline(esc('[a`b`](https://example.test)')), anchor('a<code>b</code>'));
  assert.equal(_mdInline(esc('**[a`b`](https://example.test)**')), '<b>'+anchor('a<code>b</code>')+'</b>');
  const poison = '[**<img src=x onerror=alert(1)>**](https://example.test/`"onerror=bad"`)';
  const protectedLink = _mdInline(esc(poison));
  assert.match(protectedLink, /<b>&lt;img/);
  assert.doesNotMatch(protectedLink, /<img|href="[^"]*<code>|"onerror=/);
  assert.doesNotMatch(_mdInline(esc('[**bad**](javascript:alert(1))')), /<a /);
  DATA=[
    {id:1,repo:'r/a',status:'commented',health_risks:['repeat_feedback','regression_suspect'],
     insights:{risk:'security',category:'fix'}},
    {id:2,repo:'r/a',status:'approve_blocked',health_risks:['scope_bloat'],
     insights:{risk:'large',category:'fix'}},
    {id:3,repo:'r/b',status:'commented',health_risks:['scope_bloat'],
     insights:{risk:'security',category:'feat'}},
    {id:4,repo:'r/b',status:'commented',health_risks:[],insights:{risk:'security',category:'fix'}}
  ];
  renderInsightBar();
  assert.match(diagNode('insightbar').innerHTML,/위험 신호 \(3\)/);
  assert.match(diagNode('insightbar').innerHTML,/다중 리뷰어 폭주/);
  PR_HEALTH.add('repeat_feedback');PR_HEALTH.add('scope_bloat');
  assert.deepEqual(viewData().map(c=>c.id),[1,2,3]);
  PR_RISK='security';
  assert.deepEqual(viewData().map(c=>c.id),[1,3]);
  REPO='r/a';
  assert.deepEqual(viewData().map(c=>c.id),[1]);
  const latest={id:8,head_sha:'aaaaaaaaaa',status:'running',model:'fixture'};
  const history=[latest];
  let current={ok:true,diagnostic:latest,history};
  global.fetch=async()=>({json:async()=>current});
  openDiagnostic(null,1);
  await new Promise(setImmediate);
  assert.equal(timers.size,1);
  const originalPoll=[...timers.values()][0];
  const draft='</textarea><img src=x onerror=alert(1)>';
  const report='**proof** <script>alert(1)</script> [x](javascript:alert(1)) [x](https://example.test/`"oops"`)';
  current={ok:true,diagnostic:{...latest,status:'ready',comment_draft:draft,report_md:report},history};
  await originalPoll();
  assert.equal(timers.size,0);
  assert.equal(diagNode('diagDraft').value,draft);
  assert.match(diagNode('diagReport').innerHTML,/<b>proof<\/b>/);
  assert.match(diagNode('diagReport').innerHTML,/&lt;script&gt;/);
  assert.doesNotMatch(diagNode('diagReport').innerHTML,/<script>|<img|href="javascript:|href="[^"]*<code>/);
  diagNode('diagDraft').value='edited in place';
  await originalPoll();
  assert.equal(diagNode('diagDraft').value,'edited in place');
  const previous=DIAG;
  let finish;
  global.fetch=()=>new Promise(resolve=>{finish=resolve;});
  const pending=loadDiagnostic(previous,8,true);
  closeM();
  assert.equal(DIAG,null);
  assert.equal(timers.size,0);
  finish({json:async()=>({ok:true,diagnostic:{...latest,comment_draft:'late'},history})});
  await pending;
  assert.equal(diagNode('diagDraft').value,'edited in place');
  assert.equal(timers.size,0);
  openDiagnostic(null,2);
  finish({json:async()=>({ok:false,error:'<img src=x onerror=alert(1)>'})});
  await new Promise(setImmediate);
  assert.equal(diagNode('diagMessage').textContent,'진단 요청을 처리할 수 없습니다.');
  assert.equal(diagNode('diagMessage').innerHTML,'');
  closeM();
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
