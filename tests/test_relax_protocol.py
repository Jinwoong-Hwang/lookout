"""Phase 1 MVP test suite for the Lookout Review Relax Protocol (v2: T1–T10, T15–T30)."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import (
    approver,
    commenter,
    config,
    dashboard,
    db,
    diagnostic,
    feedback,
    ghclient,
    guidelines,
    handler,
    keys,
    monitor,
    prdiff,
    relax,
    router,
    settings,
)

REPO = "zigbang/sample"
DOC_REPO = "zigbang/product-hub"
PR = 42
HEAD1 = "1" * 40
HEAD2 = "2" * 40
AUTHOR_ID = "1001"
ASSIGNEE_ID = "1002"
OTHER_ID = "9999"
REVIEWER_LOGIN = "sam-reviewer"
AUTHOR_LOGIN = "alice-author"
ASSIGNEE_LOGIN = "bob-assignee"


def _make_diff(files: dict[str, str]) -> str:
    chunks = []
    for path, added_line in files.items():
        chunks.append(
            f"diff --git a/{path} b/{path}\n"
            f"--- a/{path}\n"
            f"+++ b/{path}\n"
            f"@@ -1,1 +1,2 @@\n"
            f" existing\n"
            f"+{added_line}\n"
        )
    return "".join(chunks)


def _comment(
    cid,
    body,
    *,
    user=AUTHOR_LOGIN,
    user_id=AUTHOR_ID,
    user_type="User",
    updated_at="2026-12-06T12:00:00Z",
):
    return {
        "id": cid,
        "html_url": f"https://github.com/{REPO}/pull/{PR}#issuecomment-{cid}",
        "body": body,
        "created_at": "2026-12-06T12:00:00Z",
        "updated_at": updated_at,
        "user": user,
        "user_id": user_id,
        "user_type": user_type,
    }


def _author_identity():
    return {
        "login": AUTHOR_LOGIN,
        "id": AUTHOR_ID,
        "assignees": [{"login": ASSIGNEE_LOGIN, "id": ASSIGNEE_ID}],
        "body": "",
        "created_at": "2026-12-06T10:00:00Z",
    }


class RelaxProtocolPhase1Test(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        p_cfg = patch.dict(config.CFG, {
            "db_path": str(self.root / "test.sqlite"),
            "reviews_dir": str(self.root / "reviews"),
            "repo_cache_dir": str(self.root / "repos"),
            "allowlist": [REPO, DOC_REPO],
            "watch_authors": [],
            "dry_run_comments": False,
            "dry_run_approve": False,
            "review_pipeline": "hybrid",
            "repo_profiles": {
                DOC_REPO: {
                    "profile_type": "doc",
                    "mode": "comment_only",
                    "approval_allowed": False,
                    "comment_policy": "dry_run",
                    "auto_review": False,
                },
            },
        })
        p_cfg.start()
        self.addCleanup(p_cfg.stop)
        p_notify = patch.object(relax.notify, "send", return_value=True)
        p_notify.start()
        self.addCleanup(p_notify.stop)
        p_allow = patch.object(router, "ALLOWLIST", {REPO, DOC_REPO})
        p_allow.start()
        self.addCleanup(p_allow.stop)
        p_watch = patch.object(router, "WATCH_AUTHORS", set())
        p_watch.start()
        self.addCleanup(p_watch.stop)
        p_kick = patch.object(dashboard, "_kick_fast_stages", lambda: None)
        p_kick.start()
        self.addCleanup(p_kick.stop)
        p_proj = patch.object(relax.review_store, "project_state_md", lambda *a, **kw: None)
        p_proj.start()
        self.addCleanup(p_proj.stop)
        p_diff = patch.object(relax.prdiff, "fetch", return_value="")
        p_diff.start()
        self.addCleanup(p_diff.stop)
        db.init()
        self._cm = db.connect()
        self.c = self._cm.__enter__()
        self.addCleanup(self._cm.__exit__, None, None, None)

    def _seed_review_card(self, repo=REPO, pr=PR, head=HEAD1, status="commented", pipeline="hybrid", policy=None):
        vkey = keys.review_key(repo, pr, head)
        rkey = keys.root_key(repo, pr)
        db.upsert_card(self.c, rkey, "root", repo, pr, status="monitoring", head_sha=head,
                       payload={"title": "Test PR", "author": AUTHOR_LOGIN})
        pol = policy or {
            "profile_type": "code", "mode": "full", "approval_allowed": True,
            "comment_policy": "global", "no_finding_terminal": "lgtm",
        }
        cid = db.upsert_card(
            self.c, vkey, "review", repo, pr, status=status, head_sha=head,
            payload={
                "title": "Test PR", "author": AUTHOR_LOGIN,
                "url": f"https://github.com/{repo}/pull/{pr}",
                "review_pipeline": pipeline, "review_policy": pol,
            },
        )
        return cid, vkey

    def _seed_finding(self, card_id, *, repo=REPO, pr=PR, head=HEAD1, file="src/app.py",
                      rule="null-deref", status="posted", comment_id=None, blocking_level="blocking"):
        fp = keys.finding_fp(repo, pr, file, "42", rule)
        body = json.dumps({"problem": "Null pointer risk", "fix": "Add check", "blocking_level": blocking_level})
        db.upsert_finding(self.c, card_id, repo, pr, head, fp, title=f"{rule} in {file}",
                          body=body, file=file, line="42", severity="high", confidence="high",
                          status=status, blocking_level=blocking_level)
        row = self.c.execute("SELECT id FROM findings WHERE repo=? AND pr_number=? AND fp=?", (repo, pr, fp)).fetchone()
        cid_val = comment_id if comment_id is not None else f"https://github.com/{repo}/pull/{pr}#issuecomment-500"
        self.c.execute("UPDATE findings SET comment_id=? WHERE id=?", (cid_val, row["id"]))
        return int(row["id"]), fp

    # ── T1, T19: Sender authentication (3rd party, Bot, self/my_login) ──
    def test_t1_t19_sender_auth_rejects_third_party_bot_and_self(self):
        valid_body = (
            f"🤝 **리뷰 완화 요청** `@{REVIEWER_LOGIN}` · "
            f"`[lookout:relax v=1 id=rlx-11111111 to={REVIEWER_LOGIN} scope=pr action=converge_only reason=oscillation]`\n"
            "- **근거**: 동일 파일에서 3회 연속 진동이 발생해 수렴 모드를 요청합니다."
        )
        comments = [
            _comment(101, valid_body, user="stranger", user_id=OTHER_ID),
            _comment(102, valid_body, user=AUTHOR_LOGIN, user_id=AUTHOR_ID, user_type="Bot"),
            _comment(103, valid_body, user=REVIEWER_LOGIN, user_id="5555"),
        ]
        # Even if reviewer is also listed as an assignee, sender == my_login MUST be rejected (T19/M1)
        auth_with_self_assignee = _author_identity()
        auth_with_self_assignee["assignees"].append({"login": REVIEWER_LOGIN, "id": "5555"})
        res = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=auth_with_self_assignee,
            comments=comments, my_login=REVIEWER_LOGIN,
        )
        self.assertEqual(res["created_ids"], [])
        n = self.c.execute("SELECT COUNT(*) n FROM pr_relax_requests").fetchone()["n"]
        self.assertEqual(n, 0)
        ev = self.c.execute("SELECT COUNT(*) n FROM events WHERE type='relax_self_rejected'").fetchone()["n"]
        self.assertEqual(ev, 1)

    # ── T2, T15, T16, T17: Parser markdown stripping & inline backtick allowance ──
    def test_t2_t15_t16_t17_parser_stripping_and_inline_backticks(self):
        token = f"[lookout:relax v=1 to={REVIEWER_LOGIN} scope=pr action=converge_only reason=oscillation]"
        ev = "\n- **근거**: src/app.py:42 이미 가드가 있고 3회 진동 발생함."
        # T15: HTML comment hidden token -> ignored
        self.assertIsNone(relax.parse_relax_token(f"<!-- {token} -->{ev}"))
        # T2: fenced ``` code block -> ignored
        self.assertIsNone(relax.parse_relax_token(f"```markdown\n{token}\n```{ev}"))
        # T17: ~~~ fence, 4-space indent, >> nested quote -> ignored
        self.assertIsNone(relax.parse_relax_token(f"~~~\n{token}\n~~~{ev}"))
        self.assertIsNone(relax.parse_relax_token(f"    {token}{ev}"))
        self.assertIsNone(relax.parse_relax_token(f"> > {token}{ev}"))
        self.assertIsNone(relax.parse_relax_token(f">> {token}{ev}"))
        # T16: inline backtick template -> valid!
        parsed = relax.parse_relax_token(f"🤝 **리뷰 완화 요청** `@{REVIEWER_LOGIN}` · `{token}`{ev}")
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed["valid"])
        self.assertEqual(parsed["action"], "converge_only")
        # Multi token in one comment -> invalid_multi (S8)
        multi = relax.parse_relax_token(f"`{token}` and `{token}`{ev}")
        self.assertFalse(multi["valid"])
        self.assertEqual(multi["invalid_reason"], "invalid_multi")
        # scope=finding with to=* -> forbidden (M3)
        wc = relax.parse_relax_token(
            f"`[lookout:relax v=1 to=* scope=finding action=dismiss file=src/app.py rule=null-deref reason=oscillation]`{ev}"
        )
        self.assertFalse(wc["valid"])
        self.assertEqual(wc["invalid_reason"], "invalid_target_wildcard")
        # Wrong version v=2 -> ignored (M3)
        self.assertIsNone(relax.parse_relax_token(
            f"`[lookout:relax v=2 to={REVIEWER_LOGIN} scope=pr action=converge_only reason=oscillation]`{ev}"
        ))

    # ── T3: Bare request without evidence -> invalid_no_evidence ──
    def test_t3_bare_request_without_evidence_rejected(self):
        bare = f"🤝 **리뷰 완화 요청** `@{REVIEWER_LOGIN}` · `[lookout:relax v=1 to={REVIEWER_LOGIN} scope=pr action=converge_only reason=oscillation]`"
        res = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(201, bare)], my_login=REVIEWER_LOGIN,
        )
        self.assertEqual(res["created_ids"], [])
        row = self.c.execute("SELECT status, invalid_reason FROM pr_relax_requests WHERE source_comment_id='201'").fetchone()
        self.assertEqual(row["status"], "invalid")
        self.assertEqual(row["invalid_reason"], "invalid_no_evidence")

    # ── T4 & T27: Idempotent rescan & duplicate custom ID across comments ──
    def test_t4_t27_idempotency_and_duplicate_custom_id(self):
        body1 = (
            f"`[lookout:relax v=1 id=rlx-deadbeef to={REVIEWER_LOGIN} scope=pr action=converge_only reason=oscillation]`\n"
            "- **근거**: 3회 연속 진동 발생하여 수렴 모드 적용을 요청드립니다."
        )
        body2 = (
            f"`[lookout:relax v=1 id=rlx-deadbeef to={REVIEWER_LOGIN} scope=pr action=pause_pr reason=oscillation]`\n"
            "- **근거**: 다른 댓글에서 동일한 커스텀 ID를 재사용해 보았습니다."
        )
        r1 = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(301, body1)], my_login=REVIEWER_LOGIN,
        )
        self.assertEqual(len(r1["created_ids"]), 1)
        # T4: rescanning exact same comment is idempotent (0 new rows)
        r2 = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(301, body1)], my_login=REVIEWER_LOGIN,
        )
        self.assertEqual(r2["created_ids"], [])
        # T27: reusing rlx-deadbeef on a different comment -> invalid_duplicate_id
        relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(301, body1), _comment(302, body2)], my_login=REVIEWER_LOGIN,
        )
        row1 = self.c.execute("SELECT status FROM pr_relax_requests WHERE source_comment_id='301'").fetchone()
        row2 = self.c.execute("SELECT status, invalid_reason FROM pr_relax_requests WHERE source_comment_id='302'").fetchone()
        self.assertEqual(row1["status"], "pending_manual")
        self.assertEqual(row2["status"], "invalid")
        self.assertEqual(row2["invalid_reason"], "invalid_duplicate_id")

    # ── T5, T18, T26: Isolation from commenter, collect_author_replies, pr_conversation, LLM escape ──
    def test_t5_t18_t26_isolation_and_escape(self):
        req_body = (
            f"🤝 **리뷰 완화 요청** `@{REVIEWER_LOGIN}` · "
            f"`[lookout:relax v=1 to={REVIEWER_LOGIN} scope=pr action=converge_only reason=oscillation]`\n"
            "- **근거**: src/app.py:42 회귀 진동 완화 요청합니다."
        )
        reply_body = (
            f"🤝 **리뷰 완화 수락 (수동)** ← `@{AUTHOR_LOGIN}` · "
            f"`[lookout:relax-reply v=1 ref=c301 status=accepted mode=manual applied=converge_only]`\n"
            "- **처리**: 수렴 모드 적용\n"
            "<!-- hermes:relax-post=abcdef0123456789 -->"
        )
        self.assertTrue(ghclient.is_relax_comment(req_body))
        self.assertTrue(ghclient.is_relax_comment(reply_body))
        self.assertTrue(ghclient.is_relax_reply_comment(reply_body))
        # T26: relax-reply is NOT parsed as a relax request
        self.assertIsNone(relax.parse_relax_token(reply_body))
        # T18: diagnostic._RESERVED and commenter._INLINE_NOTE_MARKERS sanitize `lookout:relax`
        self.assertIsNotNone(diagnostic._RESERVED.search(req_body))
        sanitized_diag = diagnostic._RESERVED.sub(lambda m: m[0].replace(":", "："), req_body)
        self.assertIsNone(relax.parse_relax_token(sanitized_diag))
        sanitized_note = commenter._sanitize_inline_note(req_body)
        self.assertNotIn("lookout:relax", sanitized_note)
        # T26: collect_author_replies excludes both relax request & relax reply issue comments
        fake_lines = "\n".join(json.dumps(x) for x in [
            {"id": 1, "author_id": AUTHOR_ID, "login": AUTHOR_LOGIN, "created_at": "2026-12-06T12:00:00Z",
             "body": req_body, "html_url": "https://github.com/x/y/pull/1#issuecomment-1"},
            {"id": 2, "author_id": AUTHOR_ID, "login": AUTHOR_LOGIN, "created_at": "2026-12-06T12:01:00Z",
             "body": reply_body, "html_url": "https://github.com/x/y/pull/1#issuecomment-2"},
            {"id": 3, "author_id": AUTHOR_ID, "login": AUTHOR_LOGIN, "created_at": "2026-12-06T12:02:00Z",
             "body": "일반 작성자 답변입니다.", "html_url": "https://github.com/x/y/pull/1#issuecomment-3"},
        ])
        def fake_run(args, check=True, input_text=None, timeout=None):
            if "issues/" in " ".join(args):
                return type("P", (), {"returncode": 0, "stdout": fake_lines, "stderr": ""})()
            return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        with patch.object(ghclient, "_run", side_effect=fake_run):
            replies = ghclient.collect_author_replies(REPO, PR, _author_identity())
        self.assertEqual([r["id"] for r in replies], ["issue:3"])
        # feedback.py does not parse relax tokens
        self.assertEqual(feedback.parse_structured_feedback(req_body), [])

    # ── T6, T9, T30: Manual dismiss -> LGTM transition, permanent chip across head push, approval body bucket ──
    def test_t6_t9_t30_manual_dismiss_chip_and_approval_body(self):
        card_id, vkey = self._seed_review_card(head=HEAD1, status="commented")
        fid, _fp = self._seed_finding(card_id, file="src/app.py", rule="null-deref")
        req_body = (
            f"`[lookout:relax v=1 to={REVIEWER_LOGIN} scope=finding action=dismiss file=src/app.py rule=null-deref reason=oscillation]`\n"
            "- **근거**: src/app.py:42 상위 호출자에서 non-null이 보장됩니다."
        )
        res_sync = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(401, req_body)], my_login=REVIEWER_LOGIN,
        )
        req_id = res_sync["created_ids"][0]
        with patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": HEAD1}), \
             patch.object(ghclient, "pr_comment", return_value=f"https://github.com/{REPO}/pull/{PR}#issuecomment-999") as m_post:
            dec = relax.apply_manual_decision(self.c, req_id, decision="accept", note="상위 가드 확인 완료")
        self.assertTrue(dec["ok"])
        self.assertTrue(dec["transitioned"])
        self.assertEqual(dec["reply_status"], "posted")
        self.assertEqual(m_post.call_count, 1)

        f_row = self.c.execute("SELECT status, decision_kind, decision_evidence FROM findings WHERE id=?", (fid,)).fetchone()
        self.assertEqual(f_row["status"], "dismissed")
        self.assertEqual(f_row["decision_kind"], "relax")
        self.assertTrue(f_row["decision_evidence"].startswith("relax_request:"))
        card_row = self.c.execute("SELECT status FROM cards WHERE id=?", (card_id,)).fetchone()
        self.assertEqual(card_row["status"], "lgtm")

        # T9 + T30: Even after an empty commit push (HEAD2), permanent chip stays & approval body buckets relax separately
        card2_id, _ = self._seed_review_card(head=HEAD2, status="lgtm")
        card2 = self.c.execute("SELECT * FROM cards WHERE id=?", (card2_id,)).fetchone()
        summary = relax.pr_relax_summary(self.c, REPO, PR)
        self.assertEqual(summary["manual_accept_count"], 1)
        self.assertEqual(summary["chip_mode"], "manual")

        body = approver.preview_approve_body(self.c, card2)
        self.assertIn("완화 요청 수용 1건", body)
        self.assertNotIn("작성자 결정 1건 수용", body)
        self.assertIn("- 완화 적용:", body)

        # M11: If finding is reopened later, approval body does NOT count it as active relax, while permanent chip stays
        self.c.execute("UPDATE findings SET status='posted' WHERE id=?", (fid,))
        body_reopened = approver.preview_approve_body(self.c, card2)
        self.assertNotIn("완화 요청 수용", body_reopened)
        self.assertEqual(relax.pr_relax_summary(self.c, REPO, PR)["total_accept_count"], 1)

    # ── T7, T23: converge_only skips unchanged R files, escapes on new/risk_signals files ──
    def test_t7_t23_converge_only_skip_and_escape(self):
        gpolicy = guidelines.load_policy()
        diff_base = _make_diff({"src/app.py": "x = 1"})
        hashes_base = prdiff.file_diff_hashes(diff_base)
        # T7: unchanged file in R -> 0 reviewer slots (skip_new_exploration=True) even with high roundtrip (converge_deep)
        plan_skip, prompts_skip = handler.plan_review(
            gpolicy, repo=REPO, pr_number=PR, title="feat", author=AUTHOR_LOGIN,
            base_ref="main", head_ref="feat", head_sha=HEAD1, raw_diff=diff_base,
            previous_file_hashes=hashes_base, reviewed_file_hashes=hashes_base,
            roundtrip_count=4, open_blocking_count=1, open_blocking_files=["src/app.py"],
            single_engine="claude",
            relax_converge_active=True, relax_converge_files=hashes_base,
        )
        self.assertTrue(plan_skip["relax_converge_active"])
        self.assertTrue(plan_skip["skip_new_exploration"])
        self.assertEqual(prompts_skip, {})
        self.assertEqual(plan_skip["relax_converge_skipped_files"], ["src/app.py"])
        self.assertFalse(plan_skip["relax_converge_escaped"])

        # T23: adding a new high-risk file (auth/token.py) escapes converge_only -> normal review + escaped flag
        diff_escape = _make_diff({
            "src/app.py": "x = 1",
            "src/auth/token_manager.py": "jwt_secret = os.getenv('SECRET')",
        })
        plan_esc, prompts_esc = handler.plan_review(
            gpolicy, repo=REPO, pr_number=PR, title="feat", author=AUTHOR_LOGIN,
            base_ref="main", head_ref="feat", head_sha=HEAD2, raw_diff=diff_escape,
            previous_file_hashes=hashes_base, reviewed_file_hashes=hashes_base,
            roundtrip_count=4, open_blocking_count=1, open_blocking_files=["src/app.py"],
            single_engine="claude",
            single_engine_opts={"model": "claude-opus-5-5", "effort": "high"},
            availability_fn=lambda: {"claude": {"ready": True}},
            relax_converge_active=True, relax_converge_files=hashes_base,
        )
        self.assertFalse(plan_esc["skip_new_exploration"])
        self.assertTrue(plan_esc["relax_converge_escaped"])
        self.assertIn("src/auth/token_manager.py", plan_esc["relax_converge_escaped_files"])
        self.assertEqual(plan_esc["included_files"], ["src/auth/token_manager.py"])
        self.assertTrue(bool(prompts_esc))

        # Approval body mentions skipped files when converge_only skipped > 0
        card_id, _ = self._seed_review_card(head=HEAD2, status="lgtm")
        self.c.execute(
            """INSERT INTO pr_review_state(repo, pr_number, relax_mode, relax_converge_skipped_count, updated_at)
               VALUES(?, ?, 'converge_only', 1, ?)
               ON CONFLICT(repo, pr_number) DO UPDATE SET relax_mode='converge_only', relax_converge_skipped_count=1""",
            (REPO, PR, db.now()),
        )
        card = self.c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
        ap_body = approver.preview_approve_body(self.c, card)
        self.assertIn("완화(수렴 모드)로 신규 탐색 생략 파일 1개", ap_body)

    # ── T8: pause_pr holds new push in triage + manual resume clears mode ──
    def test_t8_pause_pr_holds_new_push_in_triage(self):
        db.set_auto_review(self.c, AUTHOR_LOGIN, True)
        self._seed_review_card(head=HEAD1, status="commented")
        req_body = (
            f"`[lookout:relax v=1 to=* scope=pr action=pause_pr reason=oscillation]`\n"
            "- **근거**: 대규모 리팩토링 중간 커밋이라 완료 전까지 자동 리뷰 중단을 요청합니다."
        )
        res = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(501, req_body)], my_login=REVIEWER_LOGIN,
        )
        with patch.object(ghclient, "pr_comment", return_value=f"https://github.com/{REPO}/pull/{PR}#issuecomment-502"):
            dec = relax.apply_manual_decision(self.c, res["created_ids"][0], decision="accept", note="중단 수용")
        self.assertTrue(dec["ok"])
        with patch.object(ghclient, "pr_view", return_value={
            "state": "OPEN", "isDraft": False, "headRefOid": HEAD2,
            "baseRefName": "main", "headRefName": "feat", "title": "Test",
            "url": f"https://github.com/{REPO}/pull/{PR}",
            "author": {"login": AUTHOR_LOGIN}, "assignees": [],
        }):
            router.ensure_pr_cards(self.c, REPO, PR, source="webhook")
        c2 = db.get_card(self.c, keys.review_key(REPO, PR, HEAD2))
        self.assertEqual(c2["status"], "triage")
        # Clearing mode with resume_triage promotes triage -> intake while keeping relax history chip
        clr = relax.clear_relax_mode(self.c, REPO, PR, resume_triage=True)
        self.assertEqual(clr["promoted_card_id"], c2["id"])
        self.assertEqual(db.get_card(self.c, keys.review_key(REPO, PR, HEAD2))["status"], "intake")
        self.assertEqual(relax.pr_relax_summary(self.c, REPO, PR)["total_accept_count"], 1)

    # ── T10, T28, T29: dry_run, silent, doc profile, ui_post_pause strict block ──
    def test_t10_t28_t29_publish_policy_guards(self):
        # T28: doc repo (default comment_policy='dry_run') applies locally & saves dryrun reply draft
        card_id, _ = self._seed_review_card(
            repo=DOC_REPO, pr=PR, head=HEAD1, status="commented", pipeline="legacy",
            policy={
                "profile_type": "doc", "mode": "comment_only", "approval_allowed": False,
                "comment_policy": "dry_run", "no_finding_terminal": "done",
            },
        )
        self._seed_finding(card_id, repo=DOC_REPO, pr=PR, head=HEAD1, file="docs/spec.md", rule="missing-owner")
        req_body = (
            f"`[lookout:relax v=1 to={REVIEWER_LOGIN} scope=pr action=converge_only reason=nit_over_blocking]`\n"
            "- **근거**: 문서 초안 단계라 기존 차단 항목만 수렴하려고 합니다."
        )
        res = relax.sync_pr_relax_requests(
            self.c, DOC_REPO, PR, author_identity=_author_identity(),
            comments=[_comment(601, req_body)], my_login=REVIEWER_LOGIN,
        )
        with patch.object(ghclient, "pr_comment") as m_post:
            dec = relax.apply_manual_decision(self.c, res["created_ids"][0], decision="accept", note="수렴 적용")
        self.assertTrue(dec["ok"])
        self.assertEqual(dec["reply_status"], "dryrun")
        self.assertEqual(m_post.call_count, 0)
        self.assertEqual(relax.pr_relax_summary(self.c, DOC_REPO, PR)["unpublished_reply_count"], 1)

        # T29: ui_post_pause blocks even force_publish_dryrun=True!
        settings.apply_updates(self.c, {"ui_post_pause": True})
        with patch.object(ghclient, "pr_comment") as m_post2:
            pub_paused = relax.publish_relax_reply(self.c, res["created_ids"][0], force_publish_dryrun=True)
        self.assertFalse(pub_paused["ok"])
        self.assertEqual(pub_paused["reason"], "post_paused")
        self.assertEqual(m_post2.call_count, 0)

        # Once ui_post_pause is cleared, explicit force_publish_dryrun=True succeeds
        settings.apply_updates(self.c, {"ui_post_pause": False})
        with patch.object(ghclient, "pr_comment", return_value=f"https://github.com/{DOC_REPO}/pull/{PR}#issuecomment-777") as m_post3:
            pub_ok = relax.publish_relax_reply(self.c, res["created_ids"][0], force_publish_dryrun=True)
        self.assertTrue(pub_ok["ok"])
        self.assertEqual(pub_ok["reply_status"], "posted")
        self.assertEqual(m_post3.call_count, 1)

        # T10: silent comment_policy blocks even force_publish_dryrun=True
        silent_repo = "zigbang/silent-repo"
        with patch.dict(config.CFG["repo_profiles"], {silent_repo: {"comment_policy": "silent"}}):
            self._seed_review_card(
                repo=silent_repo, pr=10, head=HEAD1, status="commented",
                policy={"profile_type": "code", "comment_policy": "silent", "no_finding_terminal": "lgtm"},
            )
            r_sil = relax.sync_pr_relax_requests(
                self.c, silent_repo, 10, author_identity=_author_identity(),
                comments=[_comment(611, req_body)], my_login=REVIEWER_LOGIN,
            )
            with patch.object(ghclient, "pr_comment") as m_sil:
                d_sil = relax.apply_manual_decision(self.c, r_sil["created_ids"][0], decision="accept", note="silent 확인")
                p_sil = relax.publish_relax_reply(self.c, r_sil["created_ids"][0], force_publish_dryrun=True)
            self.assertTrue(d_sil["ok"])
            self.assertEqual(d_sil["reply_status"], "silent_skipped")
            self.assertFalse(p_sil["ok"])
            self.assertEqual(p_sil["reason"], "silent")
            self.assertEqual(m_sil.call_count, 0)

    # ── T20: Same rule in two files without file= -> ambiguous_target ──
    def test_t20_ambiguous_target_when_file_omitted(self):
        card_id, _ = self._seed_review_card(head=HEAD1, status="commented")
        self._seed_finding(card_id, file="src/a.py", rule="dup-rule")
        self._seed_finding(card_id, file="src/b.py", rule="dup-rule")
        req_body = (
            f"`[lookout:relax v=1 to={REVIEWER_LOGIN} scope=finding action=dismiss rule=dup-rule reason=nit_over_blocking]`\n"
            "- **근거**: 파일 경로를 생략하고 동일한 rule에 대해 완화 요청합니다."
        )
        res = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(701, req_body)], my_login=REVIEWER_LOGIN,
        )
        row = self.c.execute("SELECT finding_id, target_status FROM pr_relax_requests WHERE id=?", (res["created_ids"][0],)).fetchone()
        self.assertIsNone(row["finding_id"])
        self.assertEqual(row["target_status"], "ambiguous_target")
        listed = relax.list_pr_relax_requests(self.c, REPO, PR)
        self.assertEqual(len(listed[0]["candidate_findings"]), 2)

    # ── T21: Accepting finding relax while card is reviewing -> blocked ──
    def test_t21_reject_finding_accept_while_reviewing(self):
        card_id, _ = self._seed_review_card(head=HEAD1, status="reviewing")
        self._seed_finding(card_id, file="src/app.py", rule="null-deref")
        req_body = (
            f"`[lookout:relax v=1 to={REVIEWER_LOGIN} scope=finding action=dismiss file=src/app.py rule=null-deref reason=oscillation]`\n"
            "- **근거**: 현재 재리뷰 진행 중인 상태에서 철회를 요청해 봅니다."
        )
        res = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(751, req_body)], my_login=REVIEWER_LOGIN,
        )
        dec = relax.apply_manual_decision(self.c, res["created_ids"][0], decision="accept", note="수락 시도")
        self.assertFalse(dec["ok"])
        self.assertEqual(dec["reason"], "card_not_commented")

    # ── T22: revalidate_finding sticky on same file hash, reopens with tag on changed hash ──
    def test_t22_revalidate_sticky_same_hash_and_reopen_on_hash_change(self):
        card_id, vkey = self._seed_review_card(head=HEAD1, status="commented")
        fid, fp = self._seed_finding(card_id, file="src/app.py", rule="null-deref")
        self.c.execute(
            """UPDATE findings SET status='dismissed', decision_head=?, decision_kind='relax',
                 decision_evidence='relax_request:https://github.com/x/y/pull/42#issuecomment-401',
                 decision_comment_id='401', decision_file_hash='hash-v1' WHERE id=?""",
            (HEAD1, fid),
        )
        card2_id, _ = self._seed_review_card(head=HEAD2, status="reviewing")
        new_body = json.dumps({"problem": "Slightly reworded null check", "fix": "Add guard"})
        # Same file hash across new head -> MUST stay sticky!
        prev_same = db.revalidate_finding(
            self.c, card2_id, REPO, PR, HEAD2, fp,
            title="New title", body=new_body, file="src/app.py", line="45",
            severity="high", confidence="high", current_file_hash="hash-v1",
        )
        self.assertEqual(prev_same, "sticky")
        self.assertEqual(self.c.execute("SELECT status FROM findings WHERE id=?", (fid,)).fetchone()["status"], "dismissed")

        # Changed file hash -> MUST reopen with reopened_after_relax tag!
        prev_diff = db.revalidate_finding(
            self.c, card2_id, REPO, PR, HEAD2, fp,
            title="New title", body=new_body, file="src/app.py", line="45",
            severity="high", confidence="high", current_file_hash="hash-v2",
        )
        self.assertEqual(prev_diff, "dismissed")
        reopened = self.c.execute("SELECT status, body, comment_id FROM findings WHERE id=?", (fid,)).fetchone()
        self.assertEqual(reopened["status"], "pending_verify")
        self.assertIsNone(reopened["comment_id"])
        self.assertEqual(json.loads(reopened["body"]).get("reopened_after_relax"), "401")
        # Rendered hybrid comment includes reopen notice
        rendered = commenter._hybrid_blocking_item(
            1, dict(reopened, fp=fp, title="T", file="src/app.py", line="45"),
            REPO, HEAD2, numbered=True, reminding=False,
        )
        self.assertIn("완화 수락 후 재발", rendered)

    # ── T24: Pre-decision edit -> superseded+rev2, post-decision edit -> audit flag, pre-decision delete -> withdrawn ──
    def test_t24_edit_and_delete_lifecycle(self):
        b1 = (
            f"`[lookout:relax v=1 to={REVIEWER_LOGIN} scope=pr action=converge_only reason=oscillation]`\n"
            "- **근거**: 첫 번째 초안 근거 텍스트가 여기에 들어갑니다."
        )
        b1_edited = (
            f"`[lookout:relax v=1 to={REVIEWER_LOGIN} scope=pr action=pause_pr reason=oscillation]`\n"
            "- **근거**: 결정 전에 수렴 모드에서 일시 중단으로 수정했습니다."
        )
        r1 = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(801, b1)], my_login=REVIEWER_LOGIN,
        )
        id1 = r1["created_ids"][0]
        # Pre-decision edit -> id1 superseded, rev2 created with same attempt_no=1
        r2 = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(801, b1_edited, updated_at="2026-12-06T12:05:00Z")], my_login=REVIEWER_LOGIN,
        )
        self.assertEqual(r2["superseded_ids"], [id1])
        id2 = r2["created_ids"][0]
        row1 = self.c.execute("SELECT status FROM pr_relax_requests WHERE id=?", (id1,)).fetchone()
        row2 = self.c.execute("SELECT revision, attempt_no, requested_action FROM pr_relax_requests WHERE id=?", (id2,)).fetchone()
        self.assertEqual(row1["status"], "superseded")
        self.assertEqual((row2["revision"], row2["attempt_no"], row2["requested_action"]), (2, 1, "pause_pr"))

        # Decide rev2, then edit comment post-decision -> audit flag only (no re-apply)
        with patch.object(ghclient, "pr_comment", return_value=f"https://github.com/{REPO}/pull/{PR}#issuecomment-899"):
            relax.apply_manual_decision(self.c, id2, decision="decline", note="아직 필수 수정이 남아 거절합니다.")
        b1_post_edit = b1_edited + "\n추가 수정 문구"
        r3 = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(801, b1_post_edit, updated_at="2026-12-06T12:10:00Z")], my_login=REVIEWER_LOGIN,
        )
        self.assertEqual(r3["post_edited_ids"], [id2])
        self.assertEqual(
            self.c.execute("SELECT status, edited_after_decision FROM pr_relax_requests WHERE id=?", (id2,)).fetchone()["edited_after_decision"],
            1,
        )

        # Pre-decision delete -> withdrawn
        r4 = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(801, b1_post_edit), _comment(802, b1)], my_login=REVIEWER_LOGIN,
        )
        id_del = r4["created_ids"][0]
        r5 = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(801, b1_post_edit)], my_login=REVIEWER_LOGIN,
        )
        self.assertEqual(r5["withdrawn_ids"], [id_del])
        self.assertEqual(
            self.c.execute("SELECT status FROM pr_relax_requests WHERE id=?", (id_del,)).fetchone()["status"],
            "withdrawn",
        )

    # ── M14: Decline requires note; M1: Self-relax & author template; M12: Root monitor cursor ──
    def test_m1_m12_m14_self_relax_decline_guard_and_root_cursor(self):
        card_id, _ = self._seed_review_card(head=HEAD1, status="commented")
        card = self.c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
        # M1: Author request template has no hidden fp markers and parses cleanly as valid token!
        tpl = relax.build_author_request_template(
            self.c, card, scope="pr", action="converge_only",
            diag_url=f"https://github.com/{REPO}/pull/{PR}#issuecomment-10",
            my_login=REVIEWER_LOGIN,
        )
        self.assertNotIn("hermes:fp", tpl)
        parsed = relax.parse_relax_token(tpl)
        self.assertTrue(parsed and parsed["valid"])

        # M14: Decline without reason rejected
        r_sync = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(901, tpl)], my_login=REVIEWER_LOGIN,
        )
        bad_dec = relax.apply_manual_decision(self.c, r_sync["created_ids"][0], decision="decline", note="   ")
        self.assertFalse(bad_dec["ok"])
        self.assertEqual(bad_dec["reason"], "decline_reason_required")

        # M1: Reviewer Self-Relax applies converge_only + records accepted self row
        with patch.object(ghclient, "my_login", return_value=REVIEWER_LOGIN), \
             patch.object(ghclient, "pr_comment", return_value=f"https://github.com/{REPO}/pull/{PR}#issuecomment-999"):
            sr = relax.apply_self_relax(self.c, card_id, action="converge_only", note="진단 결과 수렴 집중")
        self.assertTrue(sr["ok"])
        self.assertEqual(relax.pr_relax_summary(self.c, REPO, PR)["mode"], "converge_only")

        # M12: monitor.process_root only triggers issue_comments when cursor changes
        root_card = db.get_card(self.c, keys.root_key(REPO, PR))
        info1 = {
            "state": "OPEN", "headRefOid": HEAD1,
            "comments": {"totalCount": 1, "nodes": [{"databaseId": 901, "updatedAt": "2026-12-06T12:00:00Z"}]},
        }
        with patch.object(relax, "sync_pr_relax_requests", return_value={}) as m_sync:
            monitor.process_root(self.c, root_card, info=info1)
            self.assertEqual(m_sync.call_count, 1)
            # Same cursor -> 0 extra scans
            monitor.process_root(self.c, root_card, info=info1)
            self.assertEqual(m_sync.call_count, 1)
            # Updated updatedAt on same comment -> triggers scan!
            info2 = {
                "state": "OPEN", "headRefOid": HEAD1,
                "comments": {"totalCount": 1, "nodes": [{"databaseId": 901, "updatedAt": "2026-12-06T12:05:00Z"}]},
            }
            monitor.process_root(self.c, root_card, info=info2)
            self.assertEqual(m_sync.call_count, 2)

    # ── Reconcile post_unknown reply, pending cap (M14), and dashboard board payload ──
    def test_reconcile_reply_rate_cap_and_dashboard_board_payload(self):
        card_id, _ = self._seed_review_card(head=HEAD1, status="commented")
        # M14: 6 pending requests -> 6th rejected as invalid_rate
        comments = []
        for idx in range(1, relax.MAX_PENDING_PER_PR + 2):
            body = (
                f"`[lookout:relax v=1 to={REVIEWER_LOGIN} scope=pr action=converge_only reason=oscillation]`\n"
                f"- **근거**: 스팸 테스트 근거 문장 {idx}번 — 15자 이상 충분한 텍스트입니다."
            )
            comments.append(_comment(950 + idx, body))
        res = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=comments, my_login=REVIEWER_LOGIN,
        )
        self.assertEqual(len(res["created_ids"]), relax.MAX_PENDING_PER_PR)
        last_row = self.c.execute(
            "SELECT status, invalid_reason FROM pr_relax_requests WHERE source_comment_id=?",
            (str(950 + relax.MAX_PENDING_PER_PR + 1),),
        ).fetchone()
        self.assertEqual(last_row["status"], "invalid")
        self.assertEqual(last_row["invalid_reason"], "invalid_rate")

        # Q4: post_unknown -> reconcile_relax_reply recovers posted URL using trailing nonce line + my_login
        req_id = res["created_ids"][0]
        with patch.object(ghclient, "pr_comment", side_effect=ghclient.GhError("timeout")):
            dec = relax.apply_manual_decision(self.c, req_id, decision="accept", note="수렴 모드 적용")
        self.assertTrue(dec["ok"])
        self.assertEqual(dec["reply_status"], "post_unknown")
        saved = self.c.execute("SELECT reply_body, reply_nonce FROM pr_relax_requests WHERE id=?", (req_id,)).fetchone()
        remote_comments = [
            {"id": 7777, "login": REVIEWER_LOGIN, "body": saved["reply_body"],
             "html_url": f"https://github.com/{REPO}/pull/{PR}#issuecomment-7777"},
        ]
        with patch.object(ghclient, "my_login", return_value=REVIEWER_LOGIN), \
             patch.object(ghclient, "list_review_comments_strict", return_value=remote_comments):
            rec = relax.reconcile_relax_reply(self.c, req_id)
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["reply_status"], "posted")
        self.assertEqual(rec["reply_comment_url"], f"https://github.com/{REPO}/pull/{PR}#issuecomment-7777")

        # Dashboard build_board() exposes relax summary with permanent chip + active mode
        board = dashboard.build_board()
        card_entry = next(x for x in board if x["id"] == card_id)
        self.assertIsInstance(card_entry["relax"], dict)
        self.assertEqual(card_entry["relax"]["mode"], "converge_only")
        self.assertEqual(card_entry["relax"]["chip_mode"], "manual")
        self.assertEqual(card_entry["relax"]["total_accept_count"], 1)

    def test_dashboard_http_endpoints_end_to_end(self):
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer

        card_id, _ = self._seed_review_card(head=HEAD1, status="commented")
        self._seed_finding(card_id, file="src/app.py", rule="null-deref")
        req_body = (
            f"`[lookout:relax v=1 to={REVIEWER_LOGIN} scope=finding action=dismiss file=src/app.py rule=null-deref reason=oscillation]`\n"
            "- **근거**: HTTP 엔드포인트 통합 검증을 위한 충분한 길이의 근거 텍스트입니다."
        )
        r_sync = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(990, req_body)], my_login=REVIEWER_LOGIN,
        )
        req_id = r_sync["created_ids"][0]

        srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)

        base = f"http://127.0.0.1:{port}"
        # 1. GET /api/relax
        with urllib.request.urlopen(f"{base}/api/relax?repo={REPO}&pr={PR}") as resp:
            j = json.loads(resp.read().decode())
        self.assertTrue(j["ok"])
        self.assertTrue(j["can_decide_finding"])
        self.assertEqual(j["summary"]["pending_count"], 1)

        # 2. GET /api/relax/template
        with patch.object(ghclient, "my_login", return_value=REVIEWER_LOGIN):
            with urllib.request.urlopen(f"{base}/api/relax/template?card_id={card_id}&scope=pr&action=converge_only") as resp:
                jt = json.loads(resp.read().decode())
        self.assertTrue(jt["ok"])
        self.assertIn("[lookout:relax v=1", jt["template"])

        # 3. POST /api/relax/decision (accept dismiss)
        with patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": HEAD1}), \
             patch.object(ghclient, "pr_comment", return_value=f"https://github.com/{REPO}/pull/{PR}#issuecomment-991"):
            req = urllib.request.Request(
                f"{base}/api/relax/decision",
                data=json.dumps({"request_id": req_id, "decision": "accept", "note": "확인 완료"}).encode(),
                headers={"Content-Type": "application/json", "X-Lookout-Action": "1"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                jd = json.loads(resp.read().decode())
        self.assertTrue(jd["ok"])
        self.assertTrue(jd["transitioned"])
        self.assertEqual(jd["reply_status"], "posted")

        # N-7: invalid scope/action on /api/relax/template -> HTTP 400
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"{base}/api/relax/template?card_id={card_id}&scope=finding&action=pause_pr")
        self.assertEqual(ctx.exception.code, 400)

    # ── MF-1: Legacy/doc file hashes persist -> converge_only skips LLM & relax dismiss stays sticky ──
    def test_mf1_legacy_doc_file_hashes_persist_for_converge_and_sticky(self):
        from src import doc_planner, reviewer

        doc_diff = _make_diff({"docs/spec.md": "## Overview"})
        doc_hashes = prdiff.file_diff_hashes(doc_diff)
        doc_pol = {
            "profile_type": "doc", "mode": "comment_only", "approval_allowed": False,
            "comment_policy": "dry_run", "no_finding_terminal": "done",
        }
        # Turn 1: simulate doc review completing and persisting file hashes via record_legacy_file_hashes
        card1_id, _ = self._seed_review_card(
            repo=DOC_REPO, pr=PR, head=HEAD1, status="commented", pipeline="legacy", policy=doc_pol,
        )
        fid, fp = self._seed_finding(card1_id, repo=DOC_REPO, pr=PR, head=HEAD1, file="docs/spec.md", rule="missing-owner")
        db.record_legacy_file_hashes(self.c, DOC_REPO, PR, HEAD1, doc_hashes, mark_reviewed=True)

        # Accept converge_only on doc PR -> relax_converge_files snapshot must be populated
        req_body = (
            f"`[lookout:relax v=1 to={REVIEWER_LOGIN} scope=pr action=converge_only reason=nit_over_blocking]`\n"
            "- **근거**: 문서 초안 단계라 기존 지적 수렴만 진행하려고 합니다."
        )
        r_sync = relax.sync_pr_relax_requests(
            self.c, DOC_REPO, PR, author_identity=_author_identity(),
            comments=[_comment(1101, req_body)], my_login=REVIEWER_LOGIN,
        )
        dec = relax.apply_manual_decision(self.c, r_sync["created_ids"][0], decision="accept", note="수렴 적용")
        self.assertTrue(dec["ok"])
        st = db.get_pr_review_state(self.c, DOC_REPO, PR)
        self.assertEqual(st["relax_converge_files"], doc_hashes)

        # Turn 2: run reviewer.process on doc card with identical diff -> 0 LLM calls, no escape chip!
        card2_id, _ = self._seed_review_card(
            repo=DOC_REPO, pr=PR, head=HEAD2, status="reviewing", pipeline="legacy", policy=doc_pol,
        )
        card2 = self.c.execute("SELECT * FROM cards WHERE id=?", (card2_id,)).fetchone()
        fake_plan = {"summary_only": False, "review_mode": "standard", "changed_file_count": 1, "diff_lines": 2, "epic_roots": []}
        with patch.object(reviewer, "_stale_check", return_value=(False, None)), \
             patch.object(reviewer.prdiff, "fetch", return_value=doc_diff), \
             patch.object(reviewer.prdiff, "pack_logged", return_value=(doc_diff, "docs/spec.md")), \
             patch.object(reviewer.ghclient, "pr_author_identity", return_value=_author_identity()), \
             patch.object(reviewer.ghclient, "collect_author_replies", return_value=[]), \
             patch.object(reviewer.ghclient, "pr_conversation", return_value=""), \
             patch.object(reviewer.ghclient, "pr_changed_files", return_value=["docs/spec.md"]), \
             patch.object(reviewer.worktree, "make_worktree", return_value=str(self.root)), \
             patch.object(reviewer.worktree, "remove_worktree", return_value=None), \
             patch.object(doc_planner, "build_plan", return_value=fake_plan), \
             patch.object(reviewer, "_run_closure", return_value=set()), \
             patch.object(reviewer.engines, "run_json", side_effect=AssertionError("LLM must not run")) as m_llm:
            reviewer.process(self.c, card2)
        self.assertEqual(m_llm.call_count, 0)
        st2 = db.get_pr_review_state(self.c, DOC_REPO, PR)
        self.assertIsNone(st2["relax_converge_escaped_head"])
        self.assertEqual(st2["relax_converge_skipped_count"], 1)

        # MF-1 (M9): legacy relax dismiss populates decision_file_hash -> next head same hash stays sticky!
        self.c.execute("UPDATE cards SET status='archived' WHERE id=?", (card1_id,))
        self.c.execute("UPDATE cards SET status='commented' WHERE id=?", (card2_id,))
        self.c.execute("UPDATE findings SET card_id=? WHERE id=?", (card2_id, fid))
        req_find = (
            f"`[lookout:relax v=1 to={REVIEWER_LOGIN} scope=finding action=dismiss file=docs/spec.md rule=missing-owner reason=nit_over_blocking]`\n"
            "- **근거**: 문서 담당자는 별도 메타 테이블에 이미 명시되어 있습니다."
        )
        r_f = relax.sync_pr_relax_requests(
            self.c, DOC_REPO, PR, author_identity=_author_identity(),
            comments=[_comment(1102, req_find)], my_login=REVIEWER_LOGIN,
        )
        with patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": HEAD2}):
            df = relax.apply_manual_decision(self.c, r_f["created_ids"][0], decision="accept", note="철회")
        self.assertTrue(df["ok"])
        frow = self.c.execute("SELECT decision_file_hash FROM findings WHERE id=?", (fid,)).fetchone()
        self.assertEqual(frow["decision_file_hash"], doc_hashes["docs/spec.md"])
        prev = db.revalidate_finding(
            self.c, card2_id, DOC_REPO, PR, "3" * 40, fp,
            title="missing-owner", body=json.dumps({"problem": "reworded"}),
            file="docs/spec.md", line="10", severity="high", confidence="high",
            current_file_hash=doc_hashes["docs/spec.md"],
        )
        self.assertEqual(prev, "sticky")

    # ── MF-2: hybrid converge_only advances reviewed coverage so modified/new files aren't re-explored on H3 ──
    def test_mf2_hybrid_converge_only_advances_reviewed_coverage(self):
        gpolicy = guidelines.load_policy()
        diff_h1 = _make_diff({"src/a.py": "a = 1", "src/b.py": "b = 1"})
        hashes_h1 = prdiff.file_diff_hashes(diff_h1)
        # H2: A modified, C newly added, B unchanged
        diff_h2 = _make_diff({"src/a.py": "a = 2", "src/b.py": "b = 1", "src/c.py": "c = 1"})
        hashes_h2 = prdiff.file_diff_hashes(diff_h2)
        plan_h2, _ = handler.plan_review(
            gpolicy, repo=REPO, pr_number=PR, title="feat", author=AUTHOR_LOGIN,
            base_ref="main", head_ref="feat", head_sha=HEAD2, raw_diff=diff_h2,
            previous_file_hashes=hashes_h1, reviewed_file_hashes=hashes_h1,
            single_engine="claude", single_engine_opts={"model": "claude-opus-5-5", "effort": "high"},
            availability_fn=lambda: {"claude": {"ready": True}},
            relax_converge_active=True, relax_converge_files=hashes_h1,
        )
        self.assertEqual(sorted(plan_h2["included_files"]), ["src/a.py", "src/c.py"])
        self.assertTrue(plan_h2["relax_converge_escaped"])
        self.assertEqual(plan_h2["relax_converge_escaped_files"], ["src/c.py"])

        # H3: B modified, A & C unchanged after H2 reviewed them -> ONLY B explored, NO repeated escape on C!
        diff_h3 = _make_diff({"src/a.py": "a = 2", "src/b.py": "b = 2", "src/c.py": "c = 1"})
        plan_h3, _ = handler.plan_review(
            gpolicy, repo=REPO, pr_number=PR, title="feat", author=AUTHOR_LOGIN,
            base_ref="main", head_ref="feat", head_sha="3" * 40, raw_diff=diff_h3,
            previous_file_hashes=hashes_h2, reviewed_file_hashes=hashes_h2,
            single_engine="claude", single_engine_opts={"model": "claude-opus-5-5", "effort": "high"},
            availability_fn=lambda: {"claude": {"ready": True}},
            relax_converge_active=True, relax_converge_files=hashes_h1,
        )
        self.assertEqual(plan_h3["included_files"], ["src/b.py"])
        self.assertFalse(plan_h3["relax_converge_escaped"])

    # ── SF-1..SF-5 + N-5/N-7/N-12 hardening regressions ──
    def test_sf1_sf2_sf3_sf4_sf5_hardening(self):
        # SF-1: empty my_login fails closed & does not advance root cursor
        card_id, _ = self._seed_review_card(head=HEAD1, status="commented")
        body_ok = (
            f"`[lookout:relax v=1 to={REVIEWER_LOGIN} scope=pr action=converge_only reason=oscillation]`\n"
            "- **근거**: 충분한 길이의 완화 요청 근거 텍스트가 포함되어 있습니다."
        )
        with patch.object(ghclient, "my_login", return_value=""):
            res_fail = relax.sync_pr_relax_requests(
                self.c, REPO, PR, author_identity=_author_identity(),
                comments=[_comment(1201, body_ok)], my_login=None,
            )
            self.assertFalse(res_fail["ok"])
            self.assertEqual(res_fail["reason"], "identity_unavailable")
            root_card = db.get_card(self.c, keys.root_key(REPO, PR))
            info = {"state": "OPEN", "headRefOid": HEAD1,
                    "comments": {"totalCount": 1, "nodes": [{"databaseId": 1201, "updatedAt": "2026-12-06T12:00:00Z"}]}}
            self.assertFalse(relax.maybe_sync_from_root(self.c, REPO, PR, info))
        st_sf1 = db.get_pr_review_state(self.c, REPO, PR)
        self.assertIsNone(st_sf1.get("relax_last_comment_total") if st_sf1 else None)

        # SF-2: unclosed HTML comment & link reference definition ignored
        tok = f"[lookout:relax v=1 to={REVIEWER_LOGIN} scope=pr action=converge_only reason=oscillation]"
        self.assertIsNone(relax.parse_relax_token(f"<!-- hidden\n{tok}\n근거 텍스트 충분히 길게 작성했습니다"))
        self.assertIsNone(relax.parse_relax_token(f"{tok}: https://example.com\n근거 텍스트 충분히 길게 작성했습니다"))

        # SF-3: pre-decision edit removing token or retargeting to another reviewer withdraws pending row
        r_in = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(1202, body_ok)], my_login=REVIEWER_LOGIN,
        )
        rid = r_in["created_ids"][0]
        r_retarget = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(1202, "그냥 일반 댓글로 수정했습니다.", updated_at="2026-12-06T12:05:00Z")],
            my_login=REVIEWER_LOGIN,
        )
        self.assertEqual(r_retarget["withdrawn_ids"], [rid])
        self.assertEqual(
            self.c.execute("SELECT status FROM pr_relax_requests WHERE id=?", (rid,)).fetchone()["status"],
            "withdrawn",
        )

        # SF-4: pause_pr closes out active reviewing card cleanly (archives + supersedes orphan finding + fresh triage card)
        rev_id, _ = self._seed_review_card(head=HEAD2, status="reviewing")
        orphan_fid, _ = self._seed_finding(rev_id, head=HEAD2, file="src/x.py", rule="temp-rule", status="pending_verify", comment_id="")
        with patch.object(ghclient, "my_login", return_value=REVIEWER_LOGIN), \
             patch.object(ghclient, "pr_comment", return_value=f"https://github.com/{REPO}/pull/{PR}#issuecomment-1299"), \
             patch.object(relax.worktree, "kill_review_process", return_value=None):
            sr = relax.apply_self_relax(self.c, rev_id, action="pause_pr", note="중단")
        self.assertTrue(sr["ok"])
        self.assertEqual(self.c.execute("SELECT status FROM cards WHERE id=?", (rev_id,)).fetchone()["status"], "archived")
        self.assertEqual(self.c.execute("SELECT status FROM findings WHERE id=?", (orphan_fid,)).fetchone()["status"], "superseded")
        triage_rows = self.c.execute(
            "SELECT id, status FROM cards WHERE repo=? AND pr_number=? AND kind='review' AND status='triage'",
            (REPO, PR),
        ).fetchall()
        self.assertEqual(len(triage_rows), 1)
        # N-12: self-only relax yields chip_mode == 'self'
        self.assertEqual(relax.pr_relax_summary(self.c, REPO, PR)["chip_mode"], "self")

        # SF-5: post_unknown cannot be directly republished and is not overwritten to dryrun under ui_post_pause
        r_p = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(1203, body_ok)], my_login=REVIEWER_LOGIN,
        )
        rid2 = r_p["created_ids"][0]
        with patch.object(ghclient, "pr_comment", side_effect=ghclient.GhError("net err")):
            relax.apply_manual_decision(self.c, rid2, decision="accept", note="수락")
        settings.apply_updates(self.c, {"ui_post_pause": True})
        with patch.object(ghclient, "pr_comment") as m_dup:
            pub_blk = relax.publish_relax_reply(self.c, rid2, force_publish_dryrun=True)
        self.assertFalse(pub_blk["ok"])
        self.assertEqual(pub_blk["reason"], "post_unknown_reconcile_required")
        self.assertEqual(m_dup.call_count, 0)
        self.assertEqual(
            self.c.execute("SELECT reply_status FROM pr_relax_requests WHERE id=?", (rid2,)).fetchone()["reply_status"],
            "post_unknown",
        )
        settings.apply_updates(self.c, {"ui_post_pause": False})

        # N-5: post-decision edit updates body_sha256 so rescanning does not fire post_edited_ids twice
        edited_post = body_ok + "\n수정됨"
        e1 = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(1203, edited_post, updated_at="2026-12-06T12:10:00Z")], my_login=REVIEWER_LOGIN,
        )
        e2 = relax.sync_pr_relax_requests(
            self.c, REPO, PR, author_identity=_author_identity(),
            comments=[_comment(1203, edited_post, updated_at="2026-12-06T12:10:00Z")], my_login=REVIEWER_LOGIN,
        )
        self.assertEqual(e1["post_edited_ids"], [rid2])
        self.assertEqual(e2["post_edited_ids"], [])

        # N-7: unedited template without diag_url does NOT pass evidence filter
        card_ref = self.c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
        raw_tpl = relax.build_author_request_template(self.c, card_ref, my_login=REVIEWER_LOGIN)
        parsed_tpl = relax.parse_relax_token(raw_tpl)
        self.assertFalse(parsed_tpl["valid"])
        self.assertEqual(parsed_tpl["invalid_reason"], "invalid_no_evidence")


if __name__ == "__main__":
    unittest.main()
