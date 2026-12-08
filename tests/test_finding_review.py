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

        self.assertIn("🔍 차단 여부 재검토", dashboard.HTML)
        self.assertIn("startFindingReview(", dashboard.HTML)
        self.assertIn("renderFindingReviews(", dashboard.HTML)
        self.assertIn("로컬 차단 해제(수용) 검토", dashboard.HTML)


if __name__ == "__main__":
    unittest.main()
