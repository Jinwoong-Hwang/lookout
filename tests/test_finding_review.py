"""Unit and HTTP integration tests for on-demand blocking finding AI re-review (foreign & own)."""
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from src import config, dashboard, db, engines, finding_review, ghclient, relax_review


REPO = "zigbang/zigbang-client"
PR = 10999
HEAD = "a" * 40
BASE = "b" * 40


class FindingReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test-finding-review-")
        self._old_db = config.CFG["db_path"]
        config.CFG["db_path"] = os.path.join(self.tmp, "kanban.sqlite")
        db.init()
        self._cm = db.connect()
        self.c = self._cm.__enter__()
        self.card_id = db.upsert_card(
            self.c, f"pr-auto-review:{REPO}#{PR}:review:{HEAD}", "review",
            REPO, PR, "commented", HEAD, "master",
            payload={"review_pipeline": "hybrid", "author": "pr-author"},
        )

    def tearDown(self):
        self._cm.__exit__(None, None, None)
        config.CFG["db_path"] = self._old_db

    def _add_finding(self, slug="foreign-blocker", *, status="unresolved", comment_id="exists",
                     blocking_level="blocking", file="src/auth.ts", line="10-20"):
        fp = f"{REPO}#{PR}:{file}:{slug}"
        db.upsert_finding(
            self.c, self.card_id, REPO, PR, HEAD, fp, f"Title {slug}",
            json.dumps({
                "problem": "진행 중인 저장을 기다리지 않습니다",
                "evidence_level": "code_verified",
                "fix": "대기 가드 추가",
            }, ensure_ascii=False),
            file, line, "medium", "high", status, blocking_level=blocking_level,
        )
        if comment_id is not None:
            self.c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (comment_id, fp))
        return self.c.execute("SELECT * FROM findings WHERE fp=?", (fp,)).fetchone()

    def test_start_finding_review_accepts_foreign_and_own_blocking_and_rejects_invalid(self):
        f_foreign = self._add_finding("foreign-1", comment_id="exists", blocking_level="blocking")
        f_nb = self._add_finding("nb-1", comment_id="https://github.com/x/y/pull/1#issuecomment-1",
                                 blocking_level="non_blocking")
        f_closed = self._add_finding("closed-1", status="dismissed", comment_id="exists")

        self.assertEqual(finding_review.start_finding_review(self.c, finding_id=999999)["error"], "finding_not_found")
        self.assertEqual(finding_review.start_finding_review(self.c, finding_id=f_closed["id"])["error"], "finding_not_open")
        self.assertEqual(finding_review.start_finding_review(self.c, finding_id=f_nb["id"])["error"], "finding_not_blocking")

        fake_proc = mock.Mock(pid=424242)
        pr_open = {"state": "OPEN", "headRefOid": HEAD, "baseRefOid": BASE}
        with mock.patch.object(ghclient, "pr_view", return_value=pr_open), \
             mock.patch.object(relax_review, "_resolve_engine_slot", return_value=("codex", "gpt-6.2-sol", "high")), \
             mock.patch.object(finding_review, "_pid_is_finding_review_worker", return_value=True), \
             mock.patch.object(finding_review.subprocess, "Popen", return_value=fake_proc) as m_popen:
            res = finding_review.start_finding_review(self.c, finding_id=f_foreign["id"])
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["review"]["status"], "running")
            self.assertEqual(res["review"]["finding_id"], f_foreign["id"])
            m_popen.assert_called_once()
            # Duplicate active run rejected
            dup = finding_review.start_finding_review(self.c, finding_id=f_foreign["id"])
            self.assertFalse(dup["ok"])
            self.assertEqual(dup["error"], "review_active")

            # Concurrency limit (MAX=2)
            f_own2 = self._add_finding("own-2", comment_id="https://github.com/x/y/pull/1#issuecomment-2")
            f_own3 = self._add_finding("own-3", comment_id="https://github.com/x/y/pull/1#issuecomment-3")
            self.assertTrue(finding_review.start_finding_review(self.c, finding_id=f_own2["id"])["ok"])
            lim = finding_review.start_finding_review(self.c, finding_id=f_own3["id"])
            self.assertFalse(lim["ok"])
            self.assertEqual(lim["error"], "review_limit")

    def test_collect_finding_context_gathers_origin_comment_author_replies_and_diff(self):
        f_foreign = self._add_finding("foreign-ctx", comment_id="exists", file="src/auth.ts")
        pr_open = {
            "state": "OPEN", "headRefOid": HEAD, "baseRefOid": BASE,
            "title": "fix: auth guard", "body": "PR 목표 설명",
            "author": {"login": "pr-author"},
            "files": [{"path": "src/auth.ts"}, {"path": "src/other.ts"}],
        }
        diff_text = (
            "diff --git a/src/auth.ts b/src/auth.ts\n"
            "--- a/src/auth.ts\n+++ b/src/auth.ts\n@@ -1,2 +1,3 @@\n+const ok = true;\n"
        )
        cms = [
            {
                "id": 5001, "login": "other_rev", "created_at": "2026-12-08T01:00:00Z",
                "html_url": f"https://github.com/{REPO}/pull/{PR}#issuecomment-5001",
                "body": f"타 리뷰어 원 지적 본문\n<!-- hermes:fp={f_foreign['fp']} -->",
            },
            {
                "id": 5002, "login": "pr-author", "created_at": "2026-12-08T02:00:00Z",
                "body": "src/auth.ts 는 기존 base 동작이고 이 PR 범위 밖입니다.",
            },
        ]
        with mock.patch.object(ghclient, "pr_view", return_value=pr_open), \
             mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
             mock.patch.object(ghclient, "list_review_comments", return_value=cms), \
             mock.patch.object(relax_review, "_fetch_readonly_diff", return_value=(diff_text, "github_compare_ro")):
            ctx = finding_review.collect_finding_context(self.c, f_foreign, HEAD)
        self.assertTrue(ctx["finding"]["is_foreign"])
        self.assertEqual(ctx["origin_comment"]["author"], "other_rev")
        self.assertEqual(len(ctx["author_replies"]), 1)
        self.assertIn("PR 범위 밖", ctx["author_replies"][0]["body"])
        self.assertEqual(ctx["scoped_files"], ["src/auth.ts"])

        # Head change during collection raises head_changed
        with mock.patch.object(ghclient, "pr_view", side_effect=[pr_open, {**pr_open, "headRefOid": "c" * 40}]), \
             mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
             mock.patch.object(ghclient, "list_review_comments", return_value=cms), \
             mock.patch.object(relax_review, "_fetch_readonly_diff", return_value=(diff_text, "github_compare_ro")):
            with self.assertRaisesRegex(ValueError, "head_changed"):
                finding_review.collect_finding_context(self.c, f_foreign, HEAD)

    def test_validate_finding_review_result_gates_release_on_checks_and_blocks_secrets(self):
        ctx = {
            "diff_slices": [{"file": "src/auth.ts", "diff": "+x", "truncated": False}],
            "diff_source": "github_compare_ro",
            "head_sha": HEAD, "base_sha": BASE,
            "finding": {"is_foreign": True},
            "origin_comment": {"author": "other_rev"},
            "author_replies": [{"author": "pr-author"}],
        }
        # Empty checks -> downgrade_non_blocking is conservatively downgraded to needs_check
        out_empty = finding_review.validate_finding_review_result({
            "blocking_verdict": "downgrade_non_blocking",
            "defect_status": "confirmed",
            "in_pr_scope": "out_of_scope",
            "summary": "범위 밖입니다.",
            "checks": [],
            "scoped_files": ["src/auth.ts", "src/not-provided.ts"],
        }, ctx)
        self.assertEqual(out_empty["blocking_verdict"], "needs_check")
        self.assertTrue(out_empty["evidence_downgraded"])
        self.assertEqual(out_empty["scoped_files"], ["src/auth.ts"])

        # With concrete checks -> downgrade_non_blocking preserved
        out_ok = finding_review.validate_finding_review_result({
            "blocking_verdict": "downgrade_non_blocking",
            "defect_status": "confirmed",
            "in_pr_scope": "out_of_scope",
            "summary": "기존 base 동작이며 PR 범위 밖이므로 머지 차단이 불필요합니다.",
            "blocking_rationale": "변경 전부터 존재한 경로이며 이번 PR이 노출을 넓히지 않았습니다.",
            "checks": [{"claim": "PR 범위 포함 여부", "status": "refuted", "evidence": "diff에 해당 호출 변경 없음"}],
            "scoped_files": ["src/auth.ts"],
        }, ctx)
        self.assertEqual(out_ok["blocking_verdict"], "downgrade_non_blocking")
        self.assertFalse(out_ok["evidence_downgraded"])
        self.assertEqual(out_ok["in_pr_scope_label"], "PR 범위 밖")

        # Secret detection rejects output
        with self.assertRaisesRegex(ValueError, "secret_detected"):
            finding_review.validate_finding_review_result({
                "blocking_verdict": "keep_blocking",
                "summary": "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz1234",
            }, ctx)

    def test_run_finding_review_job_is_read_only_and_saves_ready(self):
        f_foreign = self._add_finding("foreign-job", comment_id="exists", file="src/auth.ts")
        now = db.now()
        token = "tok123"
        rid = int(self.c.execute(
            """INSERT INTO pr_finding_reviews(
                 finding_id, repo, pr_number, head_sha, status, engine, model, effort,
                 run_token, lease_until, created_at, updated_at
               ) VALUES(?,?,?,?,'running','codex','gpt-6.2-sol','high',?,?,?,?)""",
            (f_foreign["id"], REPO, PR, HEAD, token, now + 600, now, now),
        ).lastrowid)
        self.c.commit()

        fake_ctx = {
            "repo": REPO, "pr_number": PR, "head_sha": HEAD, "base_sha": BASE,
            "diff_source": "github_compare_ro",
            "finding": {"id": f_foreign["id"], "is_foreign": True},
            "diff_slices": [{"file": "src/auth.ts", "diff": "+guard", "truncated": False}],
            "origin_comment": {"author": "other_rev", "body": "지적"},
            "author_replies": [],
        }
        fake_llm = {
            "blocking_verdict": "false_positive",
            "defect_status": "refuted",
            "in_pr_scope": "in_scope",
            "summary": "상위 가드가 이미 존재해 오탐으로 판단됩니다.",
            "blocking_rationale": "호출 전 null 가드가 존재합니다.",
            "checks": [{"claim": "null 역참조 가능성", "status": "refuted", "evidence": "src/auth.ts L5에 가드 존재"}],
            "residual_risks": [],
            "scoped_files": ["src/auth.ts"],
        }
        with mock.patch.object(finding_review, "collect_finding_context", return_value=fake_ctx), \
             mock.patch.object(engines, "run_json", return_value=fake_llm) as m_run:
            finding_review.run_finding_review_job(rid)
        self.assertTrue(m_run.call_args.kwargs.get("input_only"))

        rv = finding_review.latest_reviews_by_finding_ids(self.c, [f_foreign["id"]], current_head=HEAD)[f_foreign["id"]]
        self.assertEqual(rv["status"], "ready")
        self.assertEqual(rv["verdict"], "false_positive")
        self.assertEqual(rv["verdict_label"], "오탐·해제 권장")
        # Finding row must remain untouched (read-only)
        f_after = self.c.execute("SELECT status, comment_id FROM findings WHERE id=?", (f_foreign["id"],)).fetchone()
        self.assertEqual((f_after["status"], f_after["comment_id"]), ("unresolved", "exists"))

    def test_dashboard_api_and_html_expose_finding_review(self):
        f_foreign = self._add_finding("foreign-api", comment_id="exists", file="src/auth.ts")
        self.c.commit()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        base = f"http://127.0.0.1:{port}"

        fake_proc = mock.Mock(pid=515151)
        pr_open = {"state": "OPEN", "headRefOid": HEAD, "baseRefOid": BASE}
        with mock.patch.object(ghclient, "pr_view", return_value=pr_open), \
             mock.patch.object(relax_review, "_resolve_engine_slot", return_value=("codex", "gpt-6.2-sol", "high")), \
             mock.patch.object(finding_review, "_pid_is_finding_review_worker", return_value=True), \
             mock.patch.object(finding_review, "_stop_process"), \
             mock.patch.object(finding_review.subprocess, "Popen", return_value=fake_proc):
            req = urllib.request.Request(
                f"{base}/api/finding-review/start",
                data=json.dumps({"finding_id": f_foreign["id"]}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Lookout-Action": "1"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                started = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(started["ok"])
            rv_id = started["review"]["id"]

            with urllib.request.urlopen(f"{base}/api/relax?repo={REPO}&pr={PR}", timeout=5) as resp:
                listed = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(listed["ok"])
            self.assertIn(str(f_foreign["id"]), listed["finding_reviews"])
            self.assertEqual(listed["finding_reviews"][str(f_foreign["id"])]["status"], "running")

            req_c = urllib.request.Request(
                f"{base}/api/finding-review/cancel",
                data=json.dumps({"review_id": rv_id}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Lookout-Action": "1"},
                method="POST",
            )
            with urllib.request.urlopen(req_c, timeout=5) as resp:
                cancelled = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(cancelled["ok"])
            self.assertEqual(cancelled["review"]["error"], "cancelled")

        self.assertIn("🔎 코드 흐름 재검토", dashboard.HTML)
        self.assertIn("🔎 작성자 맥락 코드 검증", dashboard.HTML)
        self.assertIn('data-finding-gate="1"', dashboard.HTML)
        self.assertIn("author_context_analysis", dashboard.HTML)
        self.assertIn("repro_in_code_flow", dashboard.HTML)
        self.assertIn("startFindingReview(", dashboard.HTML)
        self.assertIn("renderFindingReviews(", dashboard.HTML)
        self.assertIn("내 승인 보류 해제 검토", dashboard.HTML)

    def test_author_context_steelman_collection_and_validation(self):
        f_gate = self._add_finding("gate-author-ctx", status="defer_pending", file="src/view.tsx")
        self.c.execute(
            "UPDATE findings SET decision_kind='deferred', decision_evidence=?, decision_follow_up=? WHERE id=?",
            ("상위 guardHelper.ts에서 언마운트 시 콜백을 차단해 실제 테스트에서는 정상 동작합니다.", "product-hub#6684", f_gate["id"]),
        )
        self.c.commit()
        f_row = self.c.execute("SELECT * FROM findings WHERE id=?", (f_gate["id"],)).fetchone()

        fake_pr = {
            "state": "OPEN",
            "title": "feat: notification settings",
            "body": "알림 설정 화면 변경",
            "author": {"login": "jejette"},
            "headRefOid": HEAD,
            "baseRefOid": BASE,
            "files": [{"path": "src/view.tsx"}, {"path": "src/guardHelper.ts"}],
            "reviews": [
                {"author": {"login": "jejette"}, "body": "리뷰 감사합니다. guardHelper.ts 기준 정상 동작합니다.", "submittedAt": "2026-12-08T08:40:51Z"},
            ],
        }
        fake_diff = (
            "diff --git a/src/view.tsx b/src/view.tsx\n--- a/src/view.tsx\n+++ b/src/view.tsx\n@@ -1 +1 @@\n+track()\n"
            "diff --git a/src/guardHelper.ts b/src/guardHelper.ts\n--- a/src/guardHelper.ts\n+++ b/src/guardHelper.ts\n@@ -1 +1 @@\n+if (!mounted) return\n"
        )
        with mock.patch.object(ghclient, "pr_view", return_value=fake_pr), \
             mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
             mock.patch.object(ghclient, "issue_comments", return_value=[]), \
             mock.patch.object(relax_review, "_fetch_readonly_diff", return_value=(fake_diff, "github_compare_ro")):
            ctx = finding_review.collect_finding_context(self.c, f_row, HEAD)

        # Author decision reply + PR review body collected, and guardHelper.ts cited in reply is sliced!
        self.assertIn("src/guardHelper.ts", ctx["scoped_files"])
        self.assertEqual(ctx["finding"]["author_decision_reply"]["follow_up"], "product-hub#6684")
        self.assertGreaterEqual(len(ctx["author_replies"]), 2)

        out = finding_review.validate_finding_review_result({
            "blocking_verdict": "false_positive",
            "repro_in_code_flow": "not_reproducible",
            "defect_status": "refuted",
            "in_pr_scope": "in_scope",
            "summary": "작성자 맥락대로 상위 guardHelper 가드로 인해 재현되지 않습니다.",
            "author_context_analysis": "guardHelper.ts의 mounted 체크가 언마운트 후 콜백 실행을 막아 실제 테스트에서 정상 동작합니다.",
            "blocking_rationale": "코드 흐름상 기존 차단 시나리오가 재현되지 않아 답변 수용을 제안합니다.",
            "checks": [{"claim": "guardHelper 가드 동작", "status": "supported", "evidence": "src/guardHelper.ts:1"}],
            "scoped_files": ["src/view.tsx", "src/guardHelper.ts"],
        }, ctx)
        self.assertEqual(out["repro_in_code_flow"], "not_reproducible")
        self.assertEqual(out["repro_status_label"], "코드 흐름상 재현 불가")
        self.assertIn("mounted 체크", out["author_context_analysis"])

    def test_disposition_opt_in_comment_with_review_summary_and_pause_guard(self):
        from src import relax, settings

        f = self._add_finding("disp-comment-opt", status="defer_pending", file="src/view.tsx")
        now = db.now()
        review_res = {
            "blocking_verdict": "false_positive",
            "repro_in_code_flow": "not_reproducible",
            "repro_status_label": "코드 흐름상 재현 불가",
            "defect_status": "refuted",
            "in_pr_scope": "in_scope",
            "summary": "작성자 맥락대로 상위 가드에서 차단되어 재현되지 않습니다.",
            "author_context_analysis": "상위 guardHelper.ts의 mounted 체크가 언마운트 후 호출을 막습니다.",
            "blocking_rationale": "코드 흐름상 재현 불가하므로 답변 수용을 제안합니다.",
            "checks": [{"claim": "mounted 체크", "status": "supported", "evidence": "src/guardHelper.ts:1"}],
            "scoped_files": ["src/view.tsx"],
        }
        self.c.execute(
            """INSERT INTO pr_finding_reviews(
                 finding_id, repo, pr_number, head_sha, status, engine, model, effort,
                 verdict, result_json, created_at, updated_at
               ) VALUES(?,?,?,?,'ready','codex','gpt-6.2-sol','high','false_positive',?,?,?)""",
            (f["id"], REPO, PR, HEAD, json.dumps(review_res, ensure_ascii=False), now, now),
        )
        self.c.commit()

        # 1) Default post_comment=False -> 0 GitHub writes
        with mock.patch.object(ghclient, "pr_comment") as m_post, \
             mock.patch.object(ghclient, "my_login", return_value="lovejaco"):
            res_local = relax.record_finding_disposition(
                self.c,
                finding_id=f["id"],
                disposition="keep_blocking",
                defect_status="confirmed",
                reason="로컬 기록만 테스트",
            )
        self.assertTrue(res_local["ok"])
        self.assertFalse(res_local["comment_posted"])
        self.assertEqual(m_post.call_count, 0)

        # 2) post_paused strictly blocks GitHub comment while keeping local disposition saved
        with mock.patch.object(settings, "is_post_paused", return_value=True), \
             mock.patch.object(ghclient, "pr_comment") as m_post, \
             mock.patch.object(ghclient, "my_login", return_value="lovejaco"):
            res_paused = relax.record_finding_disposition(
                self.c,
                finding_id=f["id"],
                disposition="keep_blocking",
                defect_status="confirmed",
                reason="일시중지 테스트",
                post_comment=True,
                include_review_summary=True,
                force_publish_dryrun=True,
            )
        self.assertTrue(res_paused["ok"])
        self.assertFalse(res_paused["comment_posted"])
        self.assertEqual(res_paused["comment_error"], "post_paused")
        self.assertEqual(m_post.call_count, 0)

        # 3) Opt-in post_comment=True + include_review_summary=True posts formatted reply with relax-post marker
        posted_bodies: list[str] = []

        def fake_pr_comment(repo, pr, body, timeout=30):
            posted_bodies.append(body)
            return f"https://github.com/{repo}/pull/{pr}#issuecomment-99999"

        with mock.patch.object(settings, "is_post_paused", return_value=False), \
             mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "headRefOid": HEAD}), \
             mock.patch.object(ghclient, "pr_comment", side_effect=fake_pr_comment), \
             mock.patch.object(ghclient, "my_login", return_value="lovejaco"):
            res_pub = relax.record_finding_disposition(
                self.c,
                finding_id=f["id"],
                disposition="dismiss_false_positive",
                defect_status="refuted",
                reason="작성자 맥락 검증 결과 정상 동작 확인",
                post_comment=True,
                include_review_summary=True,
                force_publish_dryrun=True,
            )
        self.assertTrue(res_pub["ok"])
        self.assertTrue(res_pub["comment_posted"])
        self.assertTrue(res_pub["review_summary_included"])
        self.assertIn("#issuecomment-99999", res_pub["comment_url"])
        self.assertEqual(len(posted_bodies), 1)
        body = posted_bodies[0]
        self.assertIn("오탐으로 닫기", body)
        self.assertIn("작성자 맥락 · 코드 흐름 검증 요약", body)
        self.assertIn("guardHelper.ts의 mounted 체크", body)
        self.assertTrue(ghclient.is_relax_reply_comment(body))

        # 3b) Blank manual reason with include_review_summary=True succeeds without duplicating '- **사유**:'
        posted_blank: list[str] = []
        f2 = self._add_finding("disp-comment-blank-reason", status="posted", file="src/view.tsx")
        self.c.execute(
            """INSERT INTO pr_finding_reviews(
                 finding_id, repo, pr_number, head_sha, status, engine, model, effort,
                 verdict, result_json, created_at, updated_at
               ) VALUES(?,?,?,?,'ready','codex','gpt-6.2-sol','high','keep_blocking',?,?,?)""",
            (f2["id"], REPO, PR, HEAD, json.dumps(review_res, ensure_ascii=False), now, now),
        )
        self.c.commit()
        with mock.patch.object(settings, "is_post_paused", return_value=False), \
             mock.patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b, timeout=30: (posted_blank.append(b) or f"https://github.com/{r}/pull/{p}#issuecomment-99998")), \
             mock.patch.object(ghclient, "my_login", return_value="lovejaco"):
            res_blank = relax.record_finding_disposition(
                self.c,
                finding_id=f2["id"],
                disposition="keep_blocking",
                defect_status="confirmed",
                reason="",
                post_comment=True,
                include_review_summary=True,
                force_publish_dryrun=True,
            )
        self.assertTrue(res_blank["ok"])
        self.assertTrue(res_blank["comment_posted"])
        self.assertTrue(res_blank["review_summary_included"])
        saved_disp = self.c.execute(
            "SELECT reason FROM pr_finding_dispositions WHERE id=?", (res_blank["disposition_id"],)
        ).fetchone()
        self.assertIn("재현되지 않습니다", saved_disp["reason"])
        self.assertEqual(len(posted_blank), 1)
        self.assertNotIn("- **사유**:", posted_blank[0])
        self.assertIn("작성자 맥락 · 코드 흐름 검증 요약", posted_blank[0])

        # 4) Dashboard HTML exposes opt-in checkboxes and summary toggle
        self.assertIn("dispPost_", dashboard.HTML)
        self.assertIn("dispRevSum_", dashboard.HTML)
        self.assertIn("작성자 맥락 재검증 결과 요약 포함", dashboard.HTML)

    def test_fixed_author_reply_surfaces_finding_id_and_body_full(self):
        from src import relax_infer

        f = self._add_finding("fixed-reply-src", status="posted", file="src/shell.tsx")
        now = db.now()
        res_json = json.dumps({
            "contract_version": "1",
            "refs": [{"ref": "F1", "finding_id": f["id"], "section": "blocking", "display_no": 1}],
            "per_ref": {
                "F1": {
                    "ref": "F1",
                    "state": "no_request",
                    "intent": "fixed",
                    "quote": "c17f370df5에서 수정했습니다.",
                    "finding_id": f["id"],
                }
            },
        }, ensure_ascii=False)
        self.c.execute(
            """INSERT INTO relax_sources(
                 repo, pr_number, source_kind, comment_id, comment_url, revision,
                 body, body_sha256, author_id, author_login, author_type, author_role,
                 trigger_kind, status, infer_state, infer_reason, result_json,
                 created_at, updated_at
               ) VALUES(?,?, 'issue', '7512652034', 'https://github.com/r/p/pull/1#issuecomment-7512652034', 1,
                 ?, 'sha', '100', 'jejette', 'User', 'author',
                 'mention', 'active', 'done', 'no_request', ?, ?, ?)""",
            (REPO, PR, "@lovejaco 증거 요청에 답합니다 — c17f370df5에서 수정했습니다.", res_json, now, now),
        )
        self.c.commit()
        srcs = relax_infer.list_sources(self.c, REPO, PR)
        self.assertEqual(len(srcs), 1)
        self.assertIn("c17f370df5에서 수정했습니다.", srcs[0]["body_full"])
        self.assertEqual(srcs[0]["result_summary"][0]["finding_id"], f["id"])
        self.assertEqual(srcs[0]["result_summary"][0]["intent"], "fixed")
        self.assertIn("finding-reply-slot", dashboard.HTML)
        self.assertIn("감지된 작성자 답변 · 수정 보고/질문", dashboard.HTML)

    def test_collect_finding_context_prioritizes_latest_evidence_reply_and_disposition(self):
        from src import relax

        f = self._add_finding("evidence-reply-prio", status="posted", file="src/shell.tsx")
        now = db.now()
        # Record a prior request_evidence disposition
        with mock.patch.object(ghclient, "my_login", return_value="lovejaco"):
            relax.record_finding_disposition(
                self.c,
                finding_id=f["id"],
                disposition="request_evidence",
                defect_status="unverified",
                decision_question="isDeeplinkColdEntry가 hostTab 쿼리에서 false를 반환하나요?",
            )
        # Linked relax_sources reply (simulates #issuecomment-7512652034)
        res_json = json.dumps({
            "contract_version": "1",
            "per_ref": {"F1": {"ref": "F1", "state": "no_request", "intent": "fixed", "finding_id": f["id"]}},
        })
        ev_body = "@lovejaco 증거 요청에 답합니다 — c17f370df5(스택 #10533)에서 수정했습니다."
        self.c.execute(
            """INSERT INTO relax_sources(
                 repo, pr_number, source_kind, comment_id, comment_url, revision,
                 body, body_sha256, author_id, author_login, author_type, author_role,
                 trigger_kind, status, infer_state, infer_reason, result_json,
                 created_at, updated_at
               ) VALUES(?,?, 'issue', '7512652034', 'https://github.com/r/p/pull/1#issuecomment-7512652034', 1,
                 ?, 'sha', '100', 'jejette', 'User', 'author',
                 'mention', 'active', 'done', 'no_request', ?, ?, ?)""",
            (REPO, PR, ev_body, res_json, now, now),
        )
        self.c.commit()
        f_row = self.c.execute("SELECT * FROM findings WHERE id=?", (f["id"],)).fetchone()

        # 6 older comments + latest evidence reply at the end
        old_comments = [
            {"user": "jejette", "created_at": f"2026-12-0{i+1}T01:00:00Z", "body": f"오래된 일반 댓글 {i}"}
            for i in range(6)
        ] + [{"user": "jejette", "created_at": "2026-12-08T09:35:10Z", "body": ev_body}]
        fake_pr = {
            "state": "OPEN", "title": "feat: launch", "body": "body",
            "author": {"login": "jejette"}, "headRefOid": HEAD, "baseRefOid": BASE,
            "files": [{"path": "src/shell.tsx"}], "reviews": [],
        }
        fake_diff = "diff --git a/src/shell.tsx b/src/shell.tsx\n--- a/src/shell.tsx\n+++ b/src/shell.tsx\n@@ -1 +1 @@\n+x\n"
        with mock.patch.object(ghclient, "pr_view", return_value=fake_pr), \
             mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
             mock.patch.object(ghclient, "issue_comments", return_value=old_comments), \
             mock.patch.object(relax_review, "_fetch_readonly_diff", return_value=(fake_diff, "github_compare_ro")):
            ctx = finding_review.collect_finding_context(self.c, f_row, HEAD)

        self.assertGreaterEqual(len(ctx["author_replies"]), 1)
        self.assertIn("증거 요청에 답합니다", ctx["author_replies"][0]["body"])
        self.assertIn("#10533", ctx["author_replies"][0]["body"])
        self.assertEqual(
            ctx["finding"]["latest_disposition"]["decision_question"],
            "isDeeplinkColdEntry가 hostTab 쿼리에서 false를 반환하나요?",
        )

    def test_pr_relax_summary_excludes_non_blocking_finding_pending_requests(self):
        from src import relax

        f_blk = self._add_finding("blk-rel", status="posted", blocking_level="blocking", file="src/a.ts")
        f_nb = self._add_finding("nb-rel", status="posted", blocking_level="non_blocking", file="src/b.ts")
        now = db.now()
        self.c.execute(
            """INSERT INTO pr_relax_requests(
                 repo, pr_number, request_id, source_comment_id, requester_login, target_login, scope,
                 finding_id, requested_action, reason_code, evidence_text, status, created_at, updated_at
               ) VALUES
                 (?, ?, 'rlx-blk', '101', 'dev', 'lovejaco', 'finding', ?, 'dismiss', 'nit_over_blocking', '근거', 'pending_manual', ?, ?),
                 (?, ?, 'rlx-nb',  '102', 'dev', 'lovejaco', 'finding', ?, 'defer',   'nit_over_blocking', '근거', 'pending_manual', ?, ?),
                 (?, ?, 'rlx-pr',  '103', 'dev', 'lovejaco', 'pr',      NULL, 'converge_only', 'oscillation', '근거', 'pending_manual', ?, ?)""",
            (REPO, PR, f_blk["id"], now, now, REPO, PR, f_nb["id"], now, now, REPO, PR, now, now),
        )
        self.c.commit()
        summary = relax.pr_relax_summary(self.c, REPO, PR)
        # Only blocking finding + PR-scope pending requests are counted (non_blocking excluded!)
        self.assertEqual(summary["pending_count"], 2)

    def test_accept_defer_optional_fields_and_deferred_tracking_dashboard(self):
        from src import relax

        f1 = self._add_finding("defer-opt-1", status="posted", blocking_level="blocking", file="src/a.ts")
        f2 = self._add_finding("defer-pend-2", status="defer_pending", blocking_level="blocking", file="src/b.ts")
        f3 = self._add_finding("defer-over-3", status="posted", blocking_level="non_blocking", file="src/c.ts")
        self.c.execute(
            "UPDATE findings SET decision_kind='deferred', decision_evidence=? WHERE id=?",
            ("후속 이슈 zigbang/product-hub#6684 에서 처리", f2["id"]),
        )
        self.c.commit()

        # 1) accept_defer succeeds WITHOUT follow_up_ref or follow_up_due (only reason)
        posted_bodies: list[str] = []
        with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "headRefOid": HEAD}), \
             mock.patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b, timeout=30: (posted_bodies.append(b) or f"https://github.com/{r}/pull/{p}#issuecomment-77777")), \
             mock.patch.object(ghclient, "my_login", return_value="lovejaco"):
            res1 = relax.record_finding_disposition(
                self.c,
                finding_id=f1["id"],
                disposition="accept_defer",
                defect_status="confirmed",
                reason="코드 프리징 기간 이후 리팩토링 예정",
                post_comment=True,
                force_publish_dryrun=True,
            )
            res3 = relax.record_finding_disposition(
                self.c,
                finding_id=f3["id"],
                disposition="accept_defer",
                defect_status="confirmed",
                reason="기한 지정 테스트",
                follow_up_ref="#999",
                follow_up_due="2020-01-01",
            )
        self.assertTrue(res1["ok"], res1)
        self.assertTrue(res1["comment_posted"])
        self.assertTrue(res3["ok"], res3)
        self.assertNotIn("- **추후 반영**:", posted_bodies[0])
        row_f1 = self.c.execute("SELECT status, decision_follow_up FROM findings WHERE id=?", (f1["id"],)).fetchone()
        self.assertEqual(row_f1["status"], "deferred")
        self.assertFalse(row_f1["decision_follow_up"])

        # 2) build_deferred() aggregates counts, extracts issue links, and flags overdue items
        def_data = dashboard.build_deferred()
        sm = def_data["summary"]
        self.assertEqual(sm["total"], 3)
        self.assertEqual(sm["confirmed_deferred"], 2)
        self.assertEqual(sm["pending_deferred"], 1)
        self.assertEqual(sm["blocking_count"], 2)
        self.assertEqual(sm["non_blocking_count"], 1)
        self.assertEqual(sm["with_issue_ref"], 2)
        self.assertEqual(sm["missing_issue_ref"], 1)
        self.assertEqual(sm["overdue_count"], 1)

        by_id = {x["id"]: x for x in def_data["items"]}
        self.assertFalse(by_id[f1["id"]]["has_issue_ref"])
        self.assertEqual(by_id[f2["id"]]["follow_up_ref"], "zigbang/product-hub#6684")
        self.assertEqual(by_id[f2["id"]]["follow_up_url"], "https://github.com/zigbang/product-hub/issues/6684")
        self.assertTrue(by_id[f3["id"]]["overdue"])

        # 3) GET /api/deferred & dashboard HTML wiring
        srv = dashboard.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/deferred", timeout=5) as resp:
                api_res = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(api_res["summary"]["total"], 3)
        finally:
            srv.shutdown()
            srv.server_close()

        self.assertIn("tDeferred", dashboard.HTML)
        self.assertIn("renderDeferred(", dashboard.HTML)
        self.assertIn("/api/deferred", dashboard.HTML)

    def test_disposition_comment_url_persisted_and_legacy_event_backfilled(self):
        from src import relax

        f1 = self._add_finding("disp-url-new", status="posted", blocking_level="blocking", file="src/a.ts")
        f2 = self._add_finding("disp-url-legacy", status="posted", blocking_level="blocking", file="src/b.ts")
        new_url = f"https://github.com/{REPO}/pull/{PR}#issuecomment-88801"
        legacy_url = f"https://github.com/{REPO}/pull/{PR}#issuecomment-88802"

        with mock.patch.object(ghclient, "pr_comment", return_value=new_url), \
             mock.patch.object(ghclient, "my_login", return_value="lovejaco"):
            r1 = relax.record_finding_disposition(
                self.c,
                finding_id=f1["id"],
                disposition="request_evidence",
                defect_status="unverified",
                decision_question="실제 경로에서 재현되지 않는 증거가 있나요?",
                post_comment=True,
                force_publish_dryrun=True,
            )
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(r1["comment_url"], new_url)

        # Simulate legacy row where comment_url column was empty but events recorded the URL
        with db.immediate_tx(self.c):
            legacy_disp_id = relax.insert_finding_disposition_in_tx(
                self.c,
                finding_id=f2["id"],
                repo=REPO,
                pr=PR,
                head_sha=HEAD,
                disposition="request_evidence",
                defect_status="unverified",
                decision_question="레거시 질문?",
                decided_by="lovejaco",
            )
            db.log_event(self.c, "finding_disposition_comment_posted", f"relax:{REPO}#{PR}", {
                "disposition_id": legacy_disp_id,
                "finding_id": f2["id"],
                "comment_url": legacy_url,
            })

        disps = relax.latest_dispositions_by_finding_ids(self.c, [f1["id"], f2["id"]])
        self.assertEqual(disps[f1["id"]]["comment_url"], new_url)
        self.assertEqual(disps[f2["id"]]["comment_url"], legacy_url)

    def test_cited_commit_readonly_lookup_and_timeline_ui_contract(self):
        # 1) _extract_cited_commits extracts mixed-hex SHAs, ignores numbers/words/HEAD/BASE
        shas = finding_review._extract_cited_commits(
            [
                "스택 PR #10533 커밋 c17f370df5 에서 수정했고 issuecomment-7512652034 deadbeef 1234567890",
                f"현재 HEAD {HEAD[:10]} 및 중복 c17f370df5a1b2c3d4",
            ],
            exclude_shas={HEAD, BASE},
        )
        self.assertEqual(shas, ["c17f370df5a1b2c3d4"])

        # 2) collect_finding_context fetches cited commit read-only and matches sibling test stem
        f_row = self._add_finding(
            "stacked-fix",
            status="posted",
            file="apps/web/src/hooks/useRemindPopupManager.web.tsx",
        )
        now = db.now()
        self.c.execute(
            """INSERT INTO relax_sources(
                 repo, pr_number, source_kind, comment_id, comment_url, revision, body, body_sha256,
                 author_login, status, infer_state, result_json, created_at, updated_at
               ) VALUES(?, ?, 'issue', '9901', 'https://github.com/o/r/pull/1#issuecomment-9901', 1, ?, 'h',
                 'dev', 'active', 'done', ?, ?, ?)""",
            (
                REPO,
                PR,
                "@lovejaco #10533 커밋 c17f370df5 에서 isDeeplinkColdEntry 가드와 테스트를 추가했습니다.",
                json.dumps({"per_ref": {"B1": {"finding_id": f_row["id"], "intent": "fixed"}}}),
                now,
                now,
            ),
        )
        self.c.commit()

        fake_commit_resp = mock.Mock(
            returncode=0,
            stdout=json.dumps({
                "sha": "c17f370df5999999999999999999999999999999",
                "commit": {
                    "message": "fix: guard isDeeplinkColdEntry and add unit test",
                    "author": {"name": "dev", "date": "2026-12-08T09:30:00Z"},
                },
                "author": {"login": "dev"},
                "files": [
                    {
                        "filename": "apps/web/src/hooks/__tests__/useRemindPopupManagerWeb.test.tsx",
                        "status": "added",
                        "additions": 25,
                        "deletions": 0,
                        "patch": "@@ -0,0 +1,5 @@\n+it('skips popup on hostTab deeplink', () => {});",
                    },
                    {
                        "filename": "apps/web/src/hooks/useRemindPopupManager.web.tsx",
                        "status": "modified",
                        "additions": 4,
                        "deletions": 1,
                        "patch": "@@ -10,2 +10,5 @@\n+if (isDeeplinkColdEntry) return;",
                    },
                ],
            }),
        )
        fake_obs = {
            "state": "OPEN",
            "headRefOid": HEAD,
            "baseRefOid": BASE,
            "title": "base PR",
            "body": "",
            "author": {"login": "dev"},
            "files": [{"path": "apps/web/src/hooks/useRemindPopupManager.web.tsx"}],
            "reviews": [],
        }
        fake_diff = "diff --git a/apps/web/src/hooks/useRemindPopupManager.web.tsx b/apps/web/src/hooks/useRemindPopupManager.web.tsx\n+const x = 1;\n"
        with mock.patch.object(ghclient, "pr_view", return_value=fake_obs), \
             mock.patch.object(ghclient, "my_login", return_value="lovejaco"), \
             mock.patch.object(ghclient, "issue_comments", return_value=[]), \
             mock.patch.object(ghclient, "_run", return_value=fake_commit_resp) as m_run, \
             mock.patch.object(relax_review, "_fetch_readonly_diff", return_value=(fake_diff, "github_compare_ro")):
            ctx = finding_review.collect_finding_context(self.c, f_row, HEAD)

        self.assertEqual(len(ctx["referenced_commits"]), 1)
        rc = ctx["referenced_commits"][0]
        self.assertTrue(rc["sha"].startswith("c17f370df5"))
        patched_files = [p["file"] for p in rc["file_patches"]]
        self.assertEqual(patched_files[0], "apps/web/src/hooks/useRemindPopupManager.web.tsx")
        self.assertIn("apps/web/src/hooks/__tests__/useRemindPopupManagerWeb.test.tsx", patched_files)
        m_run.assert_called_with(["api", f"repos/{REPO}/commits/c17f370df5"], check=False, timeout=12)

        validated = finding_review.validate_finding_review_result(
            {
                "blocking_verdict": "keep_blocking",
                "repro_in_code_flow": "reproducible",
                "defect_status": "confirmed",
                "in_pr_scope": "in_scope",
                "summary": "현재 PR HEAD에서는 재현되나 스택 커밋 c17f370df5에서 수정 확인",
                "checks": [{"claim": "스택 커밋 수정", "status": "supported", "evidence": "isDeeplinkColdEntry 가드 확인"}],
            },
            ctx,
        )
        self.assertEqual(validated["referenced_commit_count"], 1)
        self.assertEqual(validated["referenced_commit_shas"], ["c17f370df5"])

        # 3) Dashboard timeline ordering, jump bar, link contrast, and refuted warning badge
        h = dashboard.HTML
        self.assertIn("dispHtml}${openBlk(f)?`<div class=\"finding-reply-slot\"", h)
        self.assertIn("rlx-jump-bar", h)
        self.assertIn("jumpToFindingCard(", h)
        self.assertIn("disp-replied-badge", h)
        self.assertIn("[hidden]{display:none!important}", h)
        self.assertIn(".finding-reply-box a,.disp-box a,#relaxStatusSlot a", h)
        self.assertIn("refuted:['✕ 불일치·반박','#fbbf24']", h)
        self.assertIn("언급 커밋 ${Number(res.referenced_commit_count)}건 참조", h)

    def test_disposition_downgrade_non_blocking_and_out_of_scope(self):
        from src import relax

        f_down = self._add_finding("down-nb", status="posted", blocking_level="blocking", file="src/a.ts")
        f_oos = self._add_finding("oos-blk", status="posted", blocking_level="blocking", file="src/b.ts")

        posted_bodies: list[str] = []
        with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "headRefOid": HEAD}), \
             mock.patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b, timeout=30: (posted_bodies.append(b) or f"https://github.com/{r}/pull/{p}#issuecomment-99100")), \
             mock.patch.object(ghclient, "my_login", return_value="lovejaco"):
            # 1) downgrade_non_blocking -> blocking_level='non_blocking', still 1 blocker left (f_oos)
            r1 = relax.record_finding_disposition(
                self.c,
                finding_id=f_down["id"],
                disposition="downgrade_non_blocking",
                defect_status="confirmed",
                reason="기본 흐름 정상, 엣지 케이스라 비차단 참고 의견으로 전환",
                post_comment=True,
                force_publish_dryrun=True,
            )
            self.assertTrue(r1["ok"], r1)
            self.assertEqual(r1["disposition_label"], "비차단 전환")
            self.assertFalse(r1["transitioned"])
            row1 = self.c.execute("SELECT status, blocking_level, body FROM findings WHERE id=?", (f_down["id"],)).fetchone()
            self.assertEqual(row1["status"], "posted")
            self.assertEqual(row1["blocking_level"], "non_blocking")
            self.assertEqual(json.loads(row1["body"])["demote_category"], "operator_downgrade")
            self.assertIn("**비차단 전환**", posted_bodies[0])

            # 2) out_of_scope -> status='dismissed' (accepted_exception), last blocker clears -> transitions to lgtm!
            r2 = relax.record_finding_disposition(
                self.c,
                finding_id=f_oos["id"],
                disposition="out_of_scope",
                defect_status="confirmed",
                reason="기존 base 코드 동작으로 이번 PR 범위 밖",
                post_comment=True,
                force_publish_dryrun=True,
            )
            self.assertTrue(r2["ok"], r2)
            self.assertEqual(r2["disposition_label"], "PR 범위 벗어남")
            self.assertTrue(r2["transitioned"])
            row2 = self.c.execute("SELECT status, decision_kind, decision_evidence FROM findings WHERE id=?", (f_oos["id"],)).fetchone()
            self.assertEqual(row2["status"], "dismissed")
            self.assertEqual(row2["decision_kind"], "accepted_exception")
            self.assertIn("PR 범위 벗어남:", row2["decision_evidence"])
            self.assertIn("**PR 범위 벗어남**", posted_bodies[1])

        h = dashboard.HTML
        self.assertIn('value="downgrade_non_blocking"', h)
        self.assertIn('value="out_of_scope"', h)


if __name__ == "__main__":
    unittest.main()
