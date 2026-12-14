"""Tests for deleting/excluding non-blocking findings from dashboard cards."""
from contextlib import contextmanager
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from src import (approver, commenter, config, dashboard, db, feedback, ghclient,
                 monitor, poller, review_store, review_submission, tick)


HEAD1 = "a" * 40
HEAD0 = "b" * 40


class NonBlockingDeleteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lookout-nb-del-")
        self._orig_db = config.CFG["db_path"]
        self._orig_reviews = config.CFG.get("reviews_dir")
        config.CFG["db_path"] = os.path.join(self.tmp, "kanban.sqlite")
        config.CFG["reviews_dir"] = os.path.join(self.tmp, "reviews")
        db.init()

    def tearDown(self):
        config.CFG["db_path"] = self._orig_db
        if self._orig_reviews is not None:
            config.CFG["reviews_dir"] = self._orig_reviews
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed_approve_with_non_blocking(self, *, repo="acme/web-app", pr=4201, count=3):
        with db.connect() as c:
            rev_key = f"pr-auto-review:{repo}#{pr}:review:{HEAD1}"
            rev_id = db.upsert_card(
                c, rev_key, "review", repo, pr, "archived", HEAD1,
                payload={
                    "title": "chore: deploy snapshot",
                    "author": "dev-author",
                    "review_pipeline": "hybrid",
                    "review_policy": {"profile_type": "code", "comment_policy": "global", "approval_allowed": True},
                },
            )
            db.reserve_attempt(c, rev_key, rev_id, repo, pr, HEAD1)
            db.complete_attempt(
                c, rev_key,
                file_diff_hashes={"ci/a.yml": "h1", "docs/b.md": "h2"},
                included_file_hashes={"ci/a.yml": "h1", "docs/b.md": "h2"},
                status="completed",
            )
            fids = []
            for idx in range(count):
                fp = f"{repo}#{pr}:ci/a.yml:nb-{idx}"
                db.upsert_finding(
                    c, rev_id, repo, pr, HEAD1, fp,
                    f"비차단 지적 #{idx + 1}",
                    json.dumps({"problem": f"문제 {idx + 1}", "fix": f"수정 {idx + 1}"}, ensure_ascii=False),
                    "ci/a.yml", str(10 + idx), "medium", "high", "confirmed",
                    blocking_level="non_blocking",
                )
                row = c.execute("SELECT id FROM findings WHERE fp=?", (fp,)).fetchone()
                fids.append(int(row["id"]))
            gate_key = f"pr-auto-review:{repo}#{pr}:approve:{HEAD1}"
            gate_id = db.upsert_card(
                c, gate_key, "approve", repo, pr, "approve_blocked", HEAD1, blocked=1,
                payload={
                    "title": "chore: deploy snapshot",
                    "author": "dev-author",
                    "review_pipeline": "hybrid",
                    "review_card_id": rev_id,
                    "review_attempt_id": rev_key,
                    "deferred_finding_ids": list(fids),
                    "review_policy": {"profile_type": "code", "comment_policy": "global", "approval_allowed": True},
                },
            )
            return rev_id, gate_id, fids

    def _decision(self):
        self.enterContext(mock.patch.dict(config.CFG, dry_run_comments=False, dry_run_approve=False))
        _, gate, fids = self._seed_approve_with_non_blocking(count=1)
        self.enterContext(mock.patch.object(ghclient, "my_approved", return_value=False))
        self.pr = self.enterContext(mock.patch.object(ghclient, "pr_view", return_value={
            "state": "OPEN", "headRefOid": HEAD1, "isDraft": False, "author": {"login": "writer"}}))
        self.kick = self.enterContext(mock.patch.object(dashboard, "kick_approve_async"))
        self.approve = self.enterContext(mock.patch.object(ghclient, "pr_approve", return_value="{}"))
        self.post = self.enterContext(mock.patch.object(ghclient, "pr_review_comment", side_effect=self._receipt))
        self.board_card = lambda: next(card for card in dashboard.build_board() if card["id"] == gate)
        card = self.board_card()
        return dict(action="review_comment", card_id=gate, revision=card["review_submission"]["revision"],
                    head_sha=HEAD1)

    @staticmethod
    def _receipt(repo, pr, body, head):
        return dict(state="COMMENTED", commit_id=head, body=body, id=92,
                    html_url=f"https://github.com/{repo}/pull/{pr}#pullrequestreview-92")

    def test_submission_failure_returns_safe_error_without_approval(self):
        req = self._decision()
        self.pr.side_effect = RuntimeError("private detail")
        with self.assertLogs(dashboard.__name__, level="WARNING") as logs:
            result = dashboard.submit_review(req)
        self.assertFalse(result["ok"])
        self.assertIn("게시 기록", result["reason"])
        self.assertNotIn("private detail", str(logs.output) + str(result))
        self.post.assert_not_called()
        self.kick.assert_not_called()

    def test_comment_then_explicit_approval(self):
        req = self._decision()
        plan = self.board_card()["review_submission"]
        self.assertEqual(plan["comment"].split("\n")[0], "검토한 범위에서 차단할 문제는 발견하지 못했습니다.")
        self.assertEqual(plan["comment"].partition("\n")[1:], plan["approve"].partition("\n")[1:])
        out = dashboard.submit_review(req)
        self.assertTrue(out["ok"], out)
        body = self.post.call_args.args[2]
        self.assertTrue(body.startswith(plan["comment"] + "\n\n<!-- lookout:review-comment:"))
        self.assertIn("비차단 지적 #1", body)
        self.assertNotIn("LGTM", body)
        self.assertNotIn("검수자 승인", body)
        self.assertFalse(dashboard.submit_review(req)["ok"])
        self.assertEqual(self.post.call_count, 1)
        self.kick.assert_not_called()
        self.approve.assert_not_called()
        card = self.board_card()
        self.assertEqual(card["status"], "done")
        self.assertEqual(card["done_mode"], "comment_only")
        self.assertTrue(card["review_submission"]["after_comment"])
        self.assertNotIn("비차단 지적 #1", card["review_submission"]["approve"])
        approve = dict(req, action="review_approve", note="", revision=card["review_submission"]["revision"])
        self.assertFalse(dashboard.submit_review(approve)["ok"])
        self.assertTrue(dashboard.submit_review(dict(approve, confirm_approval=True))["ok"])
        self.kick.assert_called_once_with(card["id"])
        with db.connect() as c:
            gate = c.execute("SELECT * FROM cards WHERE id=?", (card["id"],)).fetchone()
            approver.process_gate(c, gate)
        self.assertEqual(self.approve.call_count, 1)
        self.assertNotIn("비차단 지적 #1", self.approve.call_args.args[2])
        self.assertEqual(self.board_card()["done_mode"], "approved")

    def test_comment_timeout_reconciles_without_repost(self):
        req = self._decision()
        self.post.side_effect = TimeoutError()
        self.assertFalse(dashboard.submit_review(req)["ok"])
        self.assertEqual(self.board_card()["status"], "review_posting")
        self.assertFalse(dashboard.do_action("unblock", req["card_id"]))
        self.assertFalse(dashboard.submit_review(req)["ok"])
        receipt = self._receipt(*self.post.call_args.args)
        with mock.patch.object(ghclient, "find_review_comment", return_value=receipt):
            self.assertTrue(dashboard.submit_review(dict(req, action="review_check"))["ok"])
        self.assertEqual(self.board_card()["done_mode"], "comment_only")
        self.assertEqual(self.post.call_count, 1)
        self.kick.assert_not_called()
        self.approve.assert_not_called()

    def test_comment_refuses_stale_head_body_draft_blocker_and_pause(self):
        req = self._decision()
        for patch in ({"head_sha": HEAD0}, {"revision": "outdated"}, {"note": "이전 게시 창에서 보낸 문구"}):
            self.assertFalse(dashboard.submit_review({**req, **patch})["ok"])
        for patch in ({"headRefOid": HEAD0}, {"isDraft": True}, {"state": "CLOSED"}):
            with mock.patch.dict(self.pr.return_value, patch):
                self.assertFalse(dashboard.submit_review(req)["ok"])
        with mock.patch.dict(config.CFG, dry_run_comments=True):
            self.assertFalse(dashboard.submit_review(req)["ok"])
        with mock.patch.object(approver.settings, "is_post_paused", return_value=True):
            self.assertFalse(dashboard.submit_review(req)["ok"])
        with mock.patch.object(approver, "current_blockers", return_value=["partial_review"]):
            self.assertFalse(dashboard.submit_review(req)["ok"])
        self.post.assert_not_called()
        self.approve.assert_not_called()
        self.kick.assert_not_called()
        self.assertEqual(self.board_card()["status"], "approve_blocked")

    def test_comment_event_pinned_and_does_not_cancel_existing_approval(self):
        with mock.patch.object(ghclient, "_run", return_value=mock.Mock(stdout="{}", returncode=0)) as run:
            ghclient.pr_review_comment("org/repo", 123, "text", HEAD1)
            self.assertEqual(json.loads(run.call_args.kwargs["input_text"]),
                             {"event": "COMMENT", "commit_id": HEAD1, "body": "text"})
            self.assertIn("repos/org/repo/pulls/123/reviews", run.call_args.args[0])
            run.return_value.stdout = "\n".join(json.dumps(dict(state=s, commit_id=HEAD1, user=dict(login="me")))
                                               for s in ("APPROVED", "COMMENTED"))
            with mock.patch.object(ghclient, "my_login", return_value="me"):
                self.assertTrue(ghclient.my_approved("org/repo", 123, HEAD1))

    def _add_foreign_blocker(self, rev_id, *, repo="acme/web-app", pr=4201, fp_suffix="foreign-1"):
        with db.connect() as c:
            fp = f"{repo}#{pr}:ci/a.yml:{fp_suffix}"
            db.upsert_finding(
                c, rev_id, repo, pr, HEAD1, fp,
                "타 리뷰어 차단 지적",
                json.dumps({"problem": "외부 차단", "fix": "수정"}, ensure_ascii=False),
                "ci/a.yml", "12", "high", "high", "posted",
                blocking_level="blocking",
            )
            c.execute("UPDATE findings SET comment_id='exists' WHERE fp=?", (fp,))

    def test_blocked_hybrid_approve_holds_and_restores_review_card_while_disabling_comment(self):
        self.enterContext(mock.patch.dict(config.CFG, dry_run_comments=False, dry_run_approve=False))
        rev_id, gate_id, _ = self._seed_approve_with_non_blocking(count=1)
        self._add_foreign_blocker(rev_id)
        self.enterContext(mock.patch.object(ghclient, "my_approved", return_value=False))
        self.enterContext(mock.patch.object(ghclient, "pr_view", return_value={
            "state": "OPEN", "headRefOid": HEAD1, "isDraft": False, "author": {"login": "writer"}}))
        kick = self.enterContext(mock.patch.object(dashboard, "kick_approve_async"))
        post = self.enterContext(mock.patch.object(ghclient, "pr_review_comment", side_effect=self._receipt))
        approve_api = self.enterContext(mock.patch.object(ghclient, "pr_approve", return_value="{}"))

        card = next(x for x in dashboard.build_board() if x["id"] == gate_id)
        plan = card["review_submission"]
        self.assertTrue(plan["can_approve"])
        self.assertTrue(plan["comment_disabled"])
        self.assertIn("foreign_blocking_open", card["approve_blockers"])

        # review_comment refuses without closing the gate
        comment_res = dashboard.submit_review({
            "action": "review_comment", "card_id": gate_id,
            "head_sha": HEAD1, "revision": plan["revision"],
        })
        self.assertFalse(comment_res["ok"])
        self.assertNotIn("held", comment_res)
        post.assert_not_called()

        # unconfirmed review_approve must not mutate gate state
        unconfirmed = dashboard.submit_review({
            "action": "review_approve", "card_id": gate_id,
            "head_sha": HEAD1, "revision": plan["revision"], "confirm_approval": False,
        })
        self.assertFalse(unconfirmed["ok"])
        self.assertNotIn("held", unconfirmed)
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (gate_id,)).fetchone()["status"],
                             "approve_blocked")
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (rev_id,)).fetchone()["status"],
                             "archived")

        # confirmed review_approve performs hold + restores review card to commented
        res = dashboard.submit_review({
            "action": "review_approve", "card_id": gate_id,
            "head_sha": HEAD1, "revision": "stale-after-blocker", "confirm_approval": True,
        })
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("held"))
        self.assertTrue(res.get("review_restored"))
        self.assertIn("미해결 타 리뷰어 차단 1건", res["reason"])
        kick.assert_not_called()
        approve_api.assert_not_called()
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (gate_id,)).fetchone()["status"],
                             "archived")
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (rev_id,)).fetchone()["status"],
                             "commented")

    def test_blocked_hybrid_unknown_source_holds_without_restoring_and_after_comment_refuses(self):
        self.enterContext(mock.patch.dict(config.CFG, dry_run_comments=False, dry_run_approve=False))
        # A) gate_source_unknown keeps gate in approve_blocked with review_restored=False
        rev_id, gate_id, _ = self._seed_approve_with_non_blocking(pr=4202, count=1)
        with db.connect() as c:
            db.merge_payload(c, gate_id, {"review_attempt_id": "other-attempt"})
        kick = self.enterContext(mock.patch.object(dashboard, "kick_approve_async"))
        card = next(x for x in dashboard.build_board() if x["id"] == gate_id)
        self.assertTrue(card["review_submission"]["comment_disabled"])
        res = dashboard.submit_review({
            "action": "review_approve", "card_id": gate_id,
            "head_sha": HEAD1, "revision": card["review_submission"]["revision"], "confirm_approval": True,
        })
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("held"))
        self.assertFalse(res.get("review_restored"))
        kick.assert_not_called()
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (gate_id,)).fetchone()["status"],
                             "approve_blocked")
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (rev_id,)).fetchone()["status"],
                             "archived")

        # B) done(after_comment) refuses without reviving archived review card (prevents duplicate live cards)
        req = self._decision()
        self.assertTrue(dashboard.submit_review(req)["ok"])
        done_card = self.board_card()
        self.assertEqual(done_card["status"], "done")
        with db.connect() as c:
            rev_row = c.execute(
                "SELECT id FROM cards WHERE kind='review' AND repo='acme/web-app' AND pr_number=4201"
            ).fetchone()
        self._add_foreign_blocker(rev_row["id"], fp_suffix="foreign-after-comment")
        res_after = dashboard.submit_review({
            "action": "review_approve", "card_id": done_card["id"],
            "head_sha": HEAD1, "revision": done_card["review_submission"]["revision"], "confirm_approval": True,
        })
        self.assertFalse(res_after["ok"])
        self.assertNotIn("held", res_after)
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (done_card["id"],)).fetchone()["status"],
                             "done")
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (rev_row["id"],)).fetchone()["status"],
                             "archived")

    def test_legacy_and_doc_approve_gates_not_blocked_by_foreign_finding(self):
        self.enterContext(mock.patch.dict(config.CFG, dry_run_comments=False, dry_run_approve=False))
        kick = self.enterContext(mock.patch.object(dashboard, "kick_approve_async"))
        for idx, (pipeline, profile_type) in enumerate((("legacy", "code"), ("hybrid", "doc"))):
            pr = 4300 + idx
            repo = "acme/web-app"
            with db.connect() as c:
                rev_id = db.upsert_card(
                    c, f"pr-auto-review:{repo}#{pr}:review:{HEAD1}", "review", repo, pr, "archived", HEAD1,
                    payload={"review_pipeline": pipeline, "review_policy": {
                        "profile_type": profile_type, "comment_policy": "global", "approval_allowed": True}},
                )
                gate_id = db.upsert_card(
                    c, f"pr-auto-review:{repo}#{pr}:approve:{HEAD1}", "approve", repo, pr, "approve_blocked", HEAD1,
                    blocked=1,
                    payload={"review_pipeline": pipeline, "review_card_id": rev_id, "review_policy": {
                        "profile_type": profile_type, "comment_policy": "global", "approval_allowed": True}},
                )
            self._add_foreign_blocker(rev_id, repo=repo, pr=pr, fp_suffix=f"legacy-{idx}")
            card = next(x for x in dashboard.build_board() if x["id"] == gate_id)
            self.assertEqual(card["approve_blockers"], [])
            self.assertFalse(card["review_submission"]["comment_disabled"])
            res = dashboard.submit_review({
                "action": "review_approve", "card_id": gate_id, "head_sha": HEAD1,
                "revision": card["review_submission"]["revision"], "confirm_approval": True,
            })
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["mode"], "approve")
            with db.connect() as c:
                self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (gate_id,)).fetchone()["status"],
                                 "approving")
        self.assertEqual(kick.call_count, 2)

    def test_review_posting_auto_cleanup_in_poller_and_monitor_respects_lock(self):
        repo = "acme/web-app"
        self.enterContext(mock.patch.dict(config.CFG, allowlist=[repo], dry_run_comments=False, dry_run_approve=False))
        self.enterContext(mock.patch.object(feedback, "snapshot_pr"))

        # 1) poller archives review_posting for closed PR and leaves OPEN PR alone
        with db.connect() as c:
            db.set_meta(c, f"onboarded:{repo}", "1")
            closed_id = db.upsert_card(c, f"pr-auto-review:{repo}#4401:approve:{HEAD1}", "approve",
                                       repo, 4401, "review_posting", HEAD1, blocked=1, payload={})
            open_id = db.upsert_card(c, f"pr-auto-review:{repo}#4402:approve:{HEAD1}", "approve",
                                     repo, 4402, "review_posting", HEAD1, blocked=1, payload={})
            raced_id = db.upsert_card(c, f"pr-auto-review:{repo}#4403:approve:{HEAD1}", "approve",
                                      repo, 4403, "review_posting", HEAD1, blocked=1, payload={})
            db.mark_seen_head(c, repo, 4402, HEAD1)

        @contextmanager
        def finish_raced_on_lock():
            with db.connect() as c2:
                c2.execute("UPDATE cards SET status='done' WHERE id=? AND status='review_posting'", (raced_id,))
            yield

        with mock.patch.object(ghclient, "pr_list_open", return_value=[{"number": 4402, "headRefOid": HEAD1}]), \
             mock.patch.object(approver, "_approve_lock", side_effect=finish_raced_on_lock):
            with db.connect() as c:
                poller.poll(c)
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (closed_id,)).fetchone()["status"],
                             "archived")
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (open_id,)).fetchone()["status"],
                             "review_posting")
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (raced_id,)).fetchone()["status"],
                             "done")

        # 2) monitor.process_approve_stale lock-race check (must not overwrite a card that just completed to done)
        with db.connect() as c:
            mon_raced_id = db.upsert_card(c, f"pr-auto-review:{repo}#4406:approve:{HEAD1}", "approve",
                                          repo, 4406, "review_posting", HEAD1, blocked=1, payload={})
            mon_raced = c.execute("SELECT * FROM cards WHERE id=?", (mon_raced_id,)).fetchone()

        @contextmanager
        def finish_mon_raced():
            with db.connect() as c2:
                c2.execute("UPDATE cards SET status='done' WHERE id=? AND status='review_posting'", (mon_raced_id,))
            yield

        with mock.patch.object(approver, "_approve_lock", side_effect=finish_mon_raced):
            with db.connect() as c:
                monitor.process_approve_stale(c, mon_raced, {"state": "MERGED", "headRefOid": HEAD1})
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (mon_raced_id,)).fetchone()["status"],
                             "done")

        # 3) tick._monitor_github_state archives MERGED & stale-head review_posting, keeps OPEN same-head
        with db.connect() as c:
            merged_id = db.upsert_card(c, f"pr-auto-review:{repo}#4404:approve:{HEAD1}", "approve",
                                       repo, 4404, "review_posting", HEAD1, blocked=1, payload={})
            stale_id = db.upsert_card(c, f"pr-auto-review:{repo}#4405:approve:{HEAD1}", "approve",
                                      repo, 4405, "review_posting", HEAD1, blocked=1, payload={})

        states = {
            (repo, 4402): {"state": "OPEN", "headRefOid": HEAD1},
            (repo, 4403): {"state": "OPEN", "headRefOid": HEAD1},
            (repo, 4404): {"state": "MERGED", "headRefOid": HEAD1},
            (repo, 4405): {"state": "OPEN", "headRefOid": HEAD0},
            (repo, 4406): {"state": "OPEN", "headRefOid": HEAD1},
        }
        with mock.patch.object(ghclient, "pr_states", return_value=states), \
             mock.patch.object(ghclient, "pr_view", side_effect=AssertionError("unexpected pr_view")), \
             mock.patch.object(monitor.health, "observe_scalar_state"), \
             mock.patch.object(monitor.health, "observe_live_pr_meta"):
            tick._monitor_github_state()
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (open_id,)).fetchone()["status"],
                             "review_posting")
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (merged_id,)).fetchone()["status"],
                             "archived")
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (stale_id,)).fetchone()["status"],
                             "archived")

    def test_build_board_tolerates_preview_exception_without_failing_board(self):
        _, gate_id, _ = self._seed_approve_with_non_blocking(pr=4501, count=1)
        with mock.patch.object(review_submission, "preview", side_effect=RuntimeError("sensitive-payload")):
            with self.assertLogs(dashboard.__name__, level="WARNING") as logs:
                board = dashboard.build_board()
        card = next(x for x in board if x["id"] == gate_id)
        self.assertIsNone(card["review_submission"])
        self.assertIn("RuntimeError", "\n".join(logs.output))
        self.assertNotIn("sensitive-payload", "\n".join(logs.output))

    def test_approve_note_truncates_over_limit_and_rejects_non_string(self):
        req = self._decision()
        base_approve = dict(req, action="review_approve", confirm_approval=True)
        # Non-string note rejected
        self.assertFalse(dashboard.submit_review({**base_approve, "note": 123})["ok"])
        self.assertFalse(dashboard.submit_review({**base_approve, "note": ["x"]})["ok"])
        # Non-empty note on review_comment still rejected
        self.assertFalse(dashboard.submit_review({**req, "note": "memo"})["ok"])
        # Over-1200-char note succeeds and is truncated to MAX_APPROVE_NOTE_CHARS like main
        long_note = "A" * (approver.MAX_APPROVE_NOTE_CHARS + 250)
        res = dashboard.submit_review({**base_approve, "note": long_note})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["mode"], "approve")
        with db.connect() as c:
            gate = c.execute("SELECT payload FROM cards WHERE id=?", (req["card_id"],)).fetchone()
            saved = json.loads(gate["payload"])["operator_approve_note"]
        self.assertEqual(len(saved), approver.MAX_APPROVE_NOTE_CHARS)
        self.assertEqual(saved, "A" * approver.MAX_APPROVE_NOTE_CHARS)

    def test_submit_gate_js_hold_toast_matches_unblock_contract(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        html = dashboard.HTML
        start = html.index("const submittingGates=new Set();")
        end = html.index("function mergeApproveBodyWithNote(")
        submit_src = html[start:end]
        esc_src = html[html.index("function esc("):html.index("\n", html.index("function esc("))]
        harness = esc_src + "\n" + submit_src + r"""
const calls = [];
let closed = 0, loaded = 0, nextResult = null;
function closeSplitMenu(){}
function closeM(){closed++;}
function load(){loaded++;}
function showToast(msg, spin){calls.push({msg, spin});}
function buildApproveConfirmMsg(){return '';}
function confirm(){return true;}
function reviewTarget(){return {id: 7, review_head: 'a'.repeat(40), review_submission: {revision: 'r1', can_approve: true, approval_dry_run: false, after_comment: false, comment_disabled: false}};}
async function postReviewAction(){return nextResult;}
const document = {getElementById(){return null;}};
(async () => {
  nextResult = {ok: false, held: true, reason: '미해결 타 리뷰어 차단 1건', review_restored: true};
  await submitGate({stopPropagation(){}}, 7, 'approve');
  const first = {closed, loaded, toast: calls.at(-1)};

  nextResult = {ok: false, held: true, reason: '승인 근거 리뷰 미확인(재리뷰 필요)', review_restored: false};
  await submitGate({stopPropagation(){}}, 7, 'approve');
  const second = {closed, loaded, toast: calls.at(-1)};

  nextResult = {ok: false, reason: '일반 오류'};
  await submitGate({stopPropagation(){}}, 7, 'approve');
  const third = {closed, loaded, toast: calls.at(-1)};

  console.log(JSON.stringify({first, second, third}));
})();
"""
        proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout)
        self.assertEqual(out["first"]["closed"], 1)
        self.assertIn("승인 보류 — 미해결 타 리뷰어 차단 1건 · 리뷰 카드로 돌아갔습니다", out["first"]["toast"]["msg"])
        self.assertEqual(out["second"]["closed"], 2)
        self.assertIn("승인 근거 리뷰를 확인할 수 없어 게이트는 승인 대기(보류)에 머뭅니다 — 재 리뷰가 필요합니다",
                      out["second"]["toast"]["msg"])
        self.assertEqual(out["third"]["closed"], 2)  # non-held error does not close modal
        self.assertIn("일반 오류 카드 상태를 확인하세요.", out["third"]["toast"]["msg"])

    def test_delete_non_blocking_on_approve_blocked_updates_preview_and_board_without_gh_call(self):
        _, gate_id, fids = self._seed_approve_with_non_blocking(count=2)

        with mock.patch.object(ghclient, "pr_view", side_effect=AssertionError("gh pr_view must not be called")):
            # Delete first non-blocking finding
            res1 = dashboard.do_finding_action_detail(
                "dismiss_non_blocking", fids[0], card_id=gate_id, head_sha=HEAD1, expected_status="confirmed",
            )
            self.assertTrue(res1["ok"], res1)
            self.assertFalse(res1["transitioned"])
            self.assertFalse(res1["was_posted"])
            self.assertEqual(res1["remaining_non_blocking"], 1)

        with db.connect() as c:
            f0 = c.execute("SELECT * FROM findings WHERE id=?", (fids[0],)).fetchone()
            self.assertEqual(f0["status"], "dismissed")
            self.assertEqual(f0["decision_evidence"], approver.NON_BLOCKING_DELETE_EVIDENCE)
            self.assertEqual(f0["decision_head"], HEAD1)
            self.assertEqual(f0["decision_file_hash"], "h1")
            gate = c.execute("SELECT * FROM cards WHERE id=?", (gate_id,)).fetchone()
            self.assertEqual(json.loads(gate["payload"])["deferred_finding_ids"], [fids[1]])
            body1 = approver.preview_approve_body(c, gate)
            self.assertIn("LGTM with comments", body1)
            self.assertNotIn("비차단 지적 #1", body1)
            self.assertIn("비차단 지적 #2", body1)
            self.assertNotIn("운영자 철회", body1)

        board1 = {x["id"]: x for x in dashboard.build_board()}
        card1 = board1[gate_id]
        self.assertEqual([f["id"] for f in card1["findings"]], [fids[1]])
        self.assertEqual(card1["closure"]["withdrawn"], 1)
        self.assertEqual(card1["closure"]["accepted"], 0)
        self.assertIn("비차단 지적 #2", card1["approve_comment"])
        self.assertNotIn("비차단 지적 #1", card1["approve_comment"])

        # Delete second (last) non-blocking finding -> clean LGTM without comments
        with mock.patch.object(ghclient, "pr_view", side_effect=AssertionError("gh pr_view must not be called")):
            res2 = dashboard.do_finding_action_detail(
                "dismiss_non_blocking", fids[1], card_id=gate_id, head_sha=HEAD1,
            )
            self.assertTrue(res2["ok"], res2)
            self.assertEqual(res2["remaining_non_blocking"], 0)

        with db.connect() as c:
            gate = c.execute("SELECT * FROM cards WHERE id=?", (gate_id,)).fetchone()
            self.assertEqual(json.loads(gate["payload"])["deferred_finding_ids"], [])
            body2 = approver.preview_approve_body(c, gate)
            self.assertIn(f"🤖 {HEAD1} 기준 LGTM", body2)
            self.assertNotIn("LGTM with comments", body2)
            self.assertNotIn("비차단 지적 #2", body2)
            self.assertNotIn("운영자 철회", body2)

        board2 = {x["id"]: x for x in dashboard.build_board()}
        self.assertEqual(board2[gate_id]["findings"], [])

    def test_delete_non_blocking_rejects_blocking_and_invalid_states(self):
        rev_id, gate_id, fids = self._seed_approve_with_non_blocking(count=1)
        repo, pr = "acme/web-app", 4201
        with db.connect() as c:
            # 1) Blocking finding must be rejected
            db.upsert_finding(
                c, rev_id, repo, pr, HEAD1, f"{repo}#{pr}:ci/a.yml:blk",
                "차단 지적", "{}", "ci/a.yml", "1", "high", "high", "confirmed",
                blocking_level="blocking",
            )
            blk_id = int(c.execute("SELECT id FROM findings WHERE fp LIKE '%:blk'").fetchone()["id"])
            # 2) Legacy NULL blocking_level must be treated as blocking and rejected
            db.upsert_finding(
                c, rev_id, repo, pr, HEAD1, f"{repo}#{pr}:ci/a.yml:legacy-blk",
                "레거시 차단", "{}", "ci/a.yml", "2", "high", "high", "confirmed",
                blocking_level=None,
            )
            legacy_id = int(c.execute("SELECT id FROM findings WHERE fp LIKE '%:legacy-blk'").fetchone()["id"])
            # 3) Non-blocking finding on an older head not in deferred_finding_ids -> not_on_board
            db.upsert_finding(
                c, rev_id, repo, pr, HEAD0, f"{repo}#{pr}:ci/a.yml:old-nb",
                "이전 head 비차단", "{}", "ci/a.yml", "3", "low", "high", "confirmed",
                blocking_level="non_blocking",
            )
            old_nb_id = int(c.execute("SELECT id FROM findings WHERE fp LIKE '%:old-nb'").fetchone()["id"])
            # 4) Pending author decision -> finding_state
            db.upsert_finding(
                c, rev_id, repo, pr, HEAD1, f"{repo}#{pr}:ci/a.yml:pend-nb",
                "대기 비차단", "{}", "ci/a.yml", "4", "low", "high", "dismiss_pending",
                blocking_level="non_blocking",
            )
            pend_id = int(c.execute("SELECT id FROM findings WHERE fp LIKE '%:pend-nb'").fetchone()["id"])

        self.assertEqual(
            dashboard.do_finding_action_detail("dismiss_non_blocking", blk_id, card_id=gate_id)["reason"],
            "not_non_blocking",
        )
        self.assertEqual(
            dashboard.do_finding_action_detail("dismiss_non_blocking", legacy_id, card_id=gate_id)["reason"],
            "not_non_blocking",
        )
        self.assertEqual(
            dashboard.do_finding_action_detail("dismiss_non_blocking", old_nb_id, card_id=gate_id)["reason"],
            "not_on_board",
        )
        self.assertEqual(
            dashboard.do_finding_action_detail("dismiss_non_blocking", pend_id, card_id=gate_id)["reason"],
            "finding_state",
        )
        # Wrong head_sha -> head_mismatch
        self.assertEqual(
            dashboard.do_finding_action_detail("dismiss_non_blocking", fids[0], card_id=gate_id, head_sha=HEAD0)["reason"],
            "head_mismatch",
        )
        # Wrong updated_at -> finding_changed
        self.assertEqual(
            dashboard.do_finding_action_detail("dismiss_non_blocking", fids[0], card_id=gate_id, expected_updated_at=1.0)["reason"],
            "finding_changed",
        )
        # Approve card in approving / done -> card_not_editable
        with db.connect() as c:
            db.set_status(c, gate_id, "approving")
        self.assertEqual(
            dashboard.do_finding_action_detail("dismiss_non_blocking", fids[0], card_id=gate_id)["reason"],
            "card_not_editable",
        )
        with db.connect() as c:
            db.set_status(c, gate_id, "done")
        self.assertEqual(
            dashboard.do_finding_action_detail("dismiss_non_blocking", fids[0], card_id=gate_id)["reason"],
            "card_not_editable",
        )

    def test_delete_non_blocking_on_dryrun_review_card_excludes_from_publish(self):
        repo, pr = "acme/mobile-app", 2099
        with db.connect() as c:
            rev_key = f"pr-auto-review:{repo}#{pr}:review:{HEAD1}"
            rev_id = db.upsert_card(
                c, rev_key, "review", repo, pr, "commented", HEAD1,
                payload={"review_pipeline": "hybrid", "review_policy": {"profile_type": "code", "comment_policy": "dry_run"}},
            )
            db.upsert_finding(
                c, rev_id, repo, pr, HEAD1, f"{repo}#{pr}:a.ts:nb-dry",
                "DRYRUN 비차단", json.dumps({"problem": "p"}, ensure_ascii=False),
                "a.ts", "5", "low", "high", "posted", blocking_level="nit",
            )
            fid = int(c.execute("SELECT id FROM findings WHERE fp LIKE '%:nb-dry'").fetchone()["id"])
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE id=?", (fid,))
            self.assertEqual(db.dryrun_findings_for_card(c, rev_id), 1)

        res = dashboard.do_finding_action_detail("dismiss_non_blocking", fid, card_id=rev_id, head_sha=HEAD1)
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["was_posted"])
        with db.connect() as c:
            self.assertEqual(db.dryrun_findings_for_card(c, rev_id), 0)
            self.assertEqual(db.publishable_dryrun_findings(c, rev_id), [])

    def test_reattached_deferred_non_blocking_visible_and_deletable_on_approve_card(self):
        rev_id, gate_id, fids = self._seed_approve_with_non_blocking(count=1)
        repo, pr = "acme/web-app", 4201
        with db.connect() as c:
            # Simulate a deferred finding whose head_sha is from HEAD0, listed in deferred_finding_ids
            c.execute("UPDATE findings SET head_sha=? WHERE id=?", (HEAD0, fids[0]))
        board = {x["id"]: x for x in dashboard.build_board()}
        self.assertEqual([f["id"] for f in board[gate_id]["findings"]], [fids[0]])
        res = dashboard.do_finding_action_detail("dismiss_non_blocking", fids[0], card_id=gate_id, head_sha=HEAD1)
        self.assertTrue(res["ok"], res)
        board_after = {x["id"]: x for x in dashboard.build_board()}
        self.assertEqual(board_after[gate_id]["findings"], [])

    def test_in_flight_finding_cannot_be_deleted(self):
        repo, pr = "acme/mobile-app", 2100
        with db.connect() as c:
            rev_key = f"pr-auto-review:{repo}#{pr}:review:{HEAD1}"
            rev_id = db.upsert_card(
                c, rev_key, "review", repo, pr, "commented", HEAD1,
                payload={"review_pipeline": "hybrid"},
            )
            db.upsert_finding(
                c, rev_id, repo, pr, HEAD1, f"{repo}#{pr}:a.ts:inflight",
                "전송중 비차단", "{}", "a.ts", "8", "low", "high", "confirmed",
                blocking_level="non_blocking",
            )
            fid = int(c.execute("SELECT id FROM findings WHERE fp LIKE '%:inflight'").fetchone()["id"])
            db.merge_payload(c, rev_id, {"pending_post": {"nonce": "abc", "ids": [fid]}})
        res = dashboard.do_finding_action_detail("dismiss_non_blocking", fid, card_id=rev_id, head_sha=HEAD1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "finding_in_flight")

    def test_restore_deleted_non_blocking_on_approve_blocked_repopulates_deferred_and_preview(self):
        _, gate_id, fids = self._seed_approve_with_non_blocking(count=1)
        with mock.patch.object(ghclient, "pr_view", side_effect=AssertionError("gh pr_view must not be called")):
            d_res = dashboard.do_finding_action_detail(
                "dismiss_non_blocking", fids[0], card_id=gate_id, head_sha=HEAD1,
            )
            self.assertTrue(d_res["ok"], d_res)

        board_mid = {x["id"]: x for x in dashboard.build_board()}
        self.assertEqual(board_mid[gate_id]["findings"], [])
        self.assertNotIn("LGTM with comments", board_mid[gate_id]["approve_comment"])
        hist_item = next(h for h in board_mid[gate_id]["closure_history"] if h["id"] == fids[0])
        self.assertEqual(hist_item["blocking_level"], "non_blocking")
        self.assertEqual(hist_item["head_sha"], HEAD1)

        with mock.patch.object(ghclient, "pr_view", side_effect=AssertionError("gh pr_view must not be called")):
            r_res = dashboard.do_finding_action_detail(
                "restore_finding", fids[0], card_id=gate_id, head_sha=HEAD1,
                expected_status="dismissed", expected_updated_at=hist_item["updated_at"],
            )
            self.assertTrue(r_res["ok"], r_res)
            self.assertTrue(r_res["is_non_blocking"])
            self.assertEqual(r_res["restored_status"], "confirmed")
            self.assertIsNone(r_res["revived_card_id"])

        with db.connect() as c:
            f0 = c.execute("SELECT * FROM findings WHERE id=?", (fids[0],)).fetchone()
            self.assertEqual(f0["status"], "confirmed")
            self.assertIsNone(f0["decision_evidence"])
            self.assertIsNone(f0["decision_head"])
            gate = c.execute("SELECT * FROM cards WHERE id=?", (gate_id,)).fetchone()
            self.assertEqual(json.loads(gate["payload"])["deferred_finding_ids"], [fids[0]])
            body = approver.preview_approve_body(c, gate)
            self.assertIn("LGTM with comments", body)
            self.assertIn("비차단 지적 #1", body)

        board_after = {x["id"]: x for x in dashboard.build_board()}
        self.assertEqual([f["id"] for f in board_after[gate_id]["findings"]], [fids[0]])
        self.assertFalse(any(h["id"] == fids[0] for h in board_after[gate_id]["closure_history"]))

    def test_restore_withdrawn_blocking_on_approve_blocked_closes_gate_and_revives_review(self):
        rev_id, gate_id, _ = self._seed_approve_with_non_blocking(count=0)
        repo, pr = "acme/web-app", 4201
        orig_url = f"https://github.com/{repo}/pull/{pr}#issuecomment-777"
        with db.connect() as c:
            db.upsert_finding(
                c, rev_id, repo, pr, HEAD1, f"{repo}#{pr}:ci/a.yml:blk-withdrawn",
                "철회된 차단 지적", json.dumps({"problem": "p", "fix": "f"}, ensure_ascii=False),
                "ci/a.yml", "12", "high", "high", "dismissed", blocking_level="blocking",
            )
            fid = int(c.execute("SELECT id FROM findings WHERE fp LIKE '%:blk-withdrawn'").fetchone()["id"])
            c.execute(
                "UPDATE findings SET comment_id=?, decision_head=?, decision_evidence='operator override' WHERE id=?",
                (orig_url, HEAD1, fid),
            )

        with mock.patch.object(ghclient, "pr_view", side_effect=AssertionError("gh pr_view must not be called")):
            r_res = dashboard.do_finding_action_detail("restore_finding", fid, card_id=gate_id, head_sha=HEAD1)
            self.assertTrue(r_res["ok"], r_res)
            self.assertFalse(r_res["is_non_blocking"])
            self.assertEqual(r_res["restored_status"], "posted")
            self.assertTrue(r_res["gate_closed"])
            self.assertEqual(r_res["revived_card_id"], rev_id)

        with db.connect() as c:
            f_row = c.execute("SELECT status, comment_id, decision_evidence FROM findings WHERE id=?", (fid,)).fetchone()
            self.assertEqual(f_row["status"], "posted")
            self.assertEqual(f_row["comment_id"], orig_url)
            self.assertIsNone(f_row["decision_evidence"])
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (gate_id,)).fetchone()["status"], "archived")
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (rev_id,)).fetchone()["status"], "commented")

    def test_restore_withdrawn_blocking_on_lgtm_review_reopens_to_commented_and_rejects_invalid(self):
        repo, pr = "acme/mobile-app", 2101
        with db.connect() as c:
            rev_key = f"pr-auto-review:{repo}#{pr}:review:{HEAD1}"
            rev_id = db.upsert_card(
                c, rev_key, "review", repo, pr, "lgtm", HEAD1,
                payload={"review_pipeline": "hybrid"},
            )
            db.upsert_finding(
                c, rev_id, repo, pr, HEAD1, f"{repo}#{pr}:a.ts:blk-lgtm",
                "철회 차단", "{}", "a.ts", "9", "high", "high", "dismissed", blocking_level="blocking",
            )
            fid = int(c.execute("SELECT id FROM findings WHERE fp LIKE '%:blk-lgtm'").fetchone()["id"])
            c.execute("UPDATE findings SET comment_id='exists', decision_evidence=? WHERE id=?",
                      (approver.LOCAL_ACCEPT_EVIDENCE, fid))
            db.upsert_finding(
                c, rev_id, repo, pr, HEAD1, f"{repo}#{pr}:a.ts:res-1",
                "해결된 지적", "{}", "a.ts", "10", "high", "high", "resolved", blocking_level="blocking",
            )
            res_id = int(c.execute("SELECT id FROM findings WHERE fp LIKE '%:res-1'").fetchone()["id"])

        # Cannot restore resolved finding
        self.assertEqual(
            dashboard.do_finding_action_detail("restore_finding", res_id, card_id=rev_id)["reason"],
            "finding_state",
        )
        # Restore foreign blocking on lgtm review -> reopens to commented
        r = dashboard.do_finding_action_detail("restore_finding", fid, card_id=rev_id, head_sha=HEAD1)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["card_reopened"])
        self.assertEqual(r["restored_status"], "posted")
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (rev_id,)).fetchone()["status"], "commented")
            self.assertEqual(c.execute("SELECT status FROM findings WHERE id=?", (fid,)).fetchone()["status"], "posted")

    def test_ui_renders_delete_button_for_non_blocking_on_approve_blocked_and_hides_on_done(self):
        from tests.test_advanced_models import _js_fn

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        html = dashboard.HTML
        helpers = (
            "esc", "escA", "repoShort", "findingOutcomeBadge", "dryrunApproveWarn",
            "fadAttrs", "buildFindingVerifyPrompt", "renderDigestHostHtml",
            "clearDigestTimer", "clearRelaxReviewTimer",
        )
        open_modal_src = html[html.index("function openModal("):html.index("function clearDigestTimer()")]
        fn_code = "\n".join(_js_fn(html, n) for n in helpers) + "\n" + open_modal_src

        harness = r"""
const SEVC={critical:'#f43f5e',high:'#fb7185',medium:'#fbbf24',low:'#9fabbe'};
const LOCAL_ACCEPT_EV='operator local accept (foreign)';
const NB_DELETE_EV='operator removed non-blocking';
const BLK_LABEL={open_blocking:'미해결 차단'};
const TRIAGE_BRIEF_CACHE={};
const window={};
function pill(c){return 'color:'+c;}
function stripe(c){return c;}
function repoColor(){return '#60a5fa';}
function smeta(s){return {c:'#60a5fa',ko:s};}
function prCatMeta(){return {c:'#60a5fa',ic:'🐛',l:'수정'};}
function stripHtmlComments(s){return String(s||'');}
function renderMiniMd(s){return esc(s);}
function closeDiag(){}
function rdLabel(e){return e||'auto';}
function formatTierLabelJS(t){return t;}
function formatTierReasonJS(r){return r;}
function groupAreasJS(){return [];}
function mergeReadinessInfo(k){return [k,'#4ade80'];}
function fmtWaitAge(){return null;}
function renderFindingDispositionBadge(){return '';}
function renderFindingDispositionDrawer(){return '';}
function renderModalProgress(){return '';}
function renderTriageBriefBody(){return '';}
function renderTriageLinks(){return '';}
function loadTriageBrief(){}
function loadRelaxPanel(){}
function loadDigestPanel(){}
function loadCommentBody(){}
const modalEl={className:'', innerHTML:''};
const ovEl={classList:{add(){}, remove(){}}};
const document={getElementById(id){return id==='modal'?modalEl:(id==='ov'?ovEl:null);}};
""" + fn_code + r"""
const baseCard = {
  id: 541, kind: 'approve', status: 'approve_blocked', pipeline: 'hybrid',
  repo: 'acme/web-app', pr: 4201, head: 'aaaaaaaaaa', head_sha: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
  author: 'dev-author', title: 'chore: deploy', url: 'https://github.com/acme/web-app/pull/4201',
  engine: 'claude', hybrid_tier: 'multi_agent', prior_reviews: 1, roundtrip_count: 0,
  approve_comment: '🤖 aaaaaaaaaa 기준 LGTM with comments',
  findings: [
    {id: 415, status: 'confirmed', blocking_level: 'non_blocking', severity: 'high', confidence: 'high', file: 'ci/a.yml', line: '26-34', title: '비차단 1', problem: 'p1', comment_id: null, updated_at: 100},
    {id: 416, status: 'confirmed', blocking_level: 'non_blocking', severity: 'medium', confidence: 'high', file: 'docs/b.md', line: '22', title: '타 리뷰어 비차단', problem: 'p2', comment_id: 'exists', updated_at: 101}
  ],
  closure: {resolved: 1, dismissed: 1, accepted: 0, withdrawn: 1, local_accepted: 0, deferred: 0, unresolved: 0, pending: 0},
  closure_history: [
    {id: 410, card_id: 540, head_sha: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', blocking_level: 'non_blocking', comment_id: null, updated_at: 99, title: '이미 삭제된 비차단', file: 'docs/c.md', line: '1', status: 'dismissed', decision_evidence: 'operator removed non-blocking'},
    {id: 409, card_id: 540, head_sha: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', blocking_level: 'blocking', comment_id: 'https://github.com/acme/web-app/pull/4201#issuecomment-1', updated_at: 98, title: '해결 완료 지적', file: 'docs/d.md', line: '2', status: 'resolved', decision_evidence: ''}
  ],
  comments: []
};
openModal(baseCard);
const htmlApproveBlocked = modalEl.innerHTML;
if(htmlApproveBlocked.split('id="digestPanelHost"').length!==2 || htmlApproveBlocked.includes('foreignGapBannerSlot') || htmlApproveBlocked.indexOf('digestPanelHost')>htmlApproveBlocked.indexOf('apPreviewBody_'))throw Error('digest placement');
if(!renderApprovalPreview('LGTM\n<sub>리뷰 모델: sample</sub>').includes('<small class="review-model">리뷰 모델: sample</small>'))throw Error('model preview');
const promptSingle = buildFindingVerifyPrompt(baseCard, [baseCard.findings[0]]);
const promptAll = buildFindingVerifyPrompt(baseCard, window._OPEN_COPY_FINDINGS);
openModal({...baseCard, status: 'done'});
const htmlApproveDone = modalEl.innerHTML;
openModal({
  ...baseCard, id: 540, kind: 'review', status: 'commented', approve_comment: '',
  findings: [
    {id: 500, status: 'posted', blocking_level: 'blocking', severity: 'high', confidence: 'high', file: 'a.ts', line: '1', title: '차단 지적', problem: 'pb', fix: 'fb', exit_criteria: '가드 추가', comment_id: 'https://github.com/acme/web-app/pull/4201#issuecomment-1', updated_at: 200},
    {id: 501, status: 'confirmed', blocking_level: 'non_blocking', severity: 'low', confidence: 'high', file: 'b.ts', line: '2', title: '비차단 지적', problem: 'pnb', comment_id: 'DRYRUN', updated_at: 201}
  ]
});
const htmlReviewCommented = modalEl.innerHTML;
const promptMixed = buildFindingVerifyPrompt(window._OPEN_MODAL_CARD, window._OPEN_COPY_FINDINGS);
console.log(JSON.stringify({htmlApproveBlocked, htmlApproveDone, htmlReviewCommented, promptSingle, promptAll, promptMixed}));
"""
        proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout)

        # 1) approve_blocked: shows delete buttons, restore button for dismissed (NOT resolved), and copy buttons
        self.assertIn('data-fad="dismiss_non_blocking"', out["htmlApproveBlocked"])
        self.assertIn('data-finding-id="415"', out["htmlApproveBlocked"])
        self.assertIn('data-finding-id="416"', out["htmlApproveBlocked"])
        self.assertIn("🗑️ 삭제", out["htmlApproveBlocked"])
        self.assertIn("삭제됨", out["htmlApproveBlocked"])
        self.assertIn("운영자 비차단 지적 삭제", out["htmlApproveBlocked"])
        self.assertIn('data-fad="restore_finding" data-finding-id="410"', out["htmlApproveBlocked"])
        self.assertIn("↩️ 되돌리기", out["htmlApproveBlocked"])
        self.assertNotIn('data-fad="restore_finding" data-finding-id="409"', out["htmlApproveBlocked"])
        self.assertIn("📋 전체 복사 (2)", out["htmlApproveBlocked"])
        self.assertIn("copyFindingItem(event,415,this)", out["htmlApproveBlocked"])
        self.assertIn("copyFindingItem(event,416,this)", out["htmlApproveBlocked"])

        # 2) approve done: NO delete button and NO restore button, but per-item & bulk copy STILL work
        self.assertNotIn('data-fad="dismiss_non_blocking"', out["htmlApproveDone"])
        self.assertNotIn('data-fad="restore_finding"', out["htmlApproveDone"])
        self.assertIn("📋 복사", out["htmlApproveDone"])
        self.assertIn("📋 전체 복사 (2)", out["htmlApproveDone"])

        # 3) review commented: blocking keeps operator_dismiss ('의견 철회'), non-blocking gets '🗑️ 삭제', both get copy
        self.assertIn('data-fad="operator_dismiss" data-finding-id="500"', out["htmlReviewCommented"])
        self.assertIn("의견 철회", out["htmlReviewCommented"])
        self.assertIn('data-fad="dismiss_non_blocking" data-finding-id="501"', out["htmlReviewCommented"])
        self.assertIn("🗑️ 삭제", out["htmlReviewCommented"])
        self.assertIn("copyFindingItem(event,500,this)", out["htmlReviewCommented"])
        self.assertIn("copyFindingItem(event,501,this)", out["htmlReviewCommented"])

        # 4) Verification prompt content (single + all + mixed blocking/non-blocking)
        self.assertIn("실제 코드 기준으로 사실인지 정밀 검증해 주세요", out["promptSingle"])
        self.assertIn("acme/web-app#4201", out["promptSingle"])
        self.assertIn("[비차단 · 높음] 비차단 1", out["promptSingle"])
        self.assertIn("`ci/a.yml:26-34`", out["promptSingle"])
        self.assertIn("2건이 실제 코드 기준으로 사실인지 항목별로 정밀 검증해 주세요", out["promptAll"])
        self.assertIn("### 1. [비차단 · 높음] 비차단 1", out["promptAll"])
        self.assertIn("### 2. [비차단 · 보통] 타 리뷰어 비차단", out["promptAll"])
        self.assertIn("### 1. [차단 · 높음] 차단 지적", out["promptMixed"])
        self.assertIn("종료 조건: 가드 추가", out["promptMixed"])
        self.assertIn("### 2. [비차단 · 낮음] 비차단 지적", out["promptMixed"])


if __name__ == "__main__":
    unittest.main()
