"""Regression tests for upstream PR #13 review findings (A1–A5, B6–B12, C13, C15)."""
import http.client
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from src import (
    claude_runner,
    comment_digest,
    commenter,
    config,
    dashboard,
    db,
    diagnostic,
    engines,
    ghclient,
    guidelines,
    handler,
    health,
    profiles,
    review_store,
    settings,
    tick,
    ui,
    verifier,
    worktree,
)

REPO = "acme/web-app"


class _IsolatedDbMixin:
    def _setup_tmp_db(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_db = config.CFG.get("db_path")
        self._old_reviews = config.CFG.get("reviews_dir")
        self._old_allow = config.CFG.get("allowlist")
        self._old_dry_c = config.CFG.get("dry_run_comments")
        self._old_dry_a = config.CFG.get("dry_run_approve")
        self._old_partial = config.CFG.get("partial_review_blocks_lgtm")
        self._old_demote = config.CFG.get("allow_verifier_demote")
        self._old_stale = config.CFG.get("hold_auto_review_stale_conflict")
        config.CFG["db_path"] = os.path.join(self._tmp.name, "test.sqlite")
        config.CFG["reviews_dir"] = os.path.join(self._tmp.name, "reviews")
        config.CFG["allowlist"] = [REPO]
        db.init()

    def _teardown_tmp_db(self):
        for k, v in (
            ("db_path", self._old_db),
            ("reviews_dir", self._old_reviews),
            ("allowlist", self._old_allow),
            ("dry_run_comments", self._old_dry_c),
            ("dry_run_approve", self._old_dry_a),
            ("partial_review_blocks_lgtm", self._old_partial),
            ("allow_verifier_demote", self._old_demote),
            ("hold_auto_review_stale_conflict", self._old_stale),
        ):
            if v is None:
                config.CFG.pop(k, None)
            else:
                config.CFG[k] = v
        self._tmp.cleanup()


class UpstreamPR13FixesTest(_IsolatedDbMixin, unittest.TestCase):
    def setUp(self):
        self._setup_tmp_db()

    def tearDown(self):
        self._teardown_tmp_db()

    # ── A1: update.sh preserves reviews_dir & review_store falls back safely ──
    def test_a1_reviews_root_empty_fallback_and_update_sh_preserves_reviews_dir(self):
        config.CFG["reviews_dir"] = ""
        self.assertEqual(review_store.reviews_root(), config.path("reviews"))
        config.CFG["reviews_dir"] = "   "
        self.assertEqual(review_store.reviews_root(), config.path("reviews"))

        update_sh = os.path.join(config.HERMES_HOME, "update.sh")
        with open(update_sh, encoding="utf-8") as f:
            script = f.read()
        self.assertIn('"reviews_dir"', script)

    # ── A2: ui_post_pause blocks diagnostic force_publish_dryrun & publish_dryrun ──
    def test_a2_post_pause_blocks_diagnostic_force_publish_and_publish_dryrun(self):
        head = "a" * 40
        with db.connect() as c:
            settings.apply_updates(c, {"ui_post_pause": True})
            cid = db.upsert_card(
                c, f"review:{REPO}#10@{head[:10]}", "review", REPO, 10, "commented", head, "main",
                payload={"review_pipeline": "hybrid", "author": "dev"},
            )
            db.upsert_finding(
                c, cid, REPO, 10, head, f"{REPO}#10:src/app.ts:r1",
                "title", json.dumps({"problem": "p", "fix": "f"}), "src/app.ts", "10",
                "high", "high", "posted", blocking_level="blocking",
            )
            c.execute("UPDATE findings SET comment_id='DRYRUN' WHERE card_id=?", (cid,))

            # 1) publish_dryrun must refuse fresh publish when post_paused
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            with mock.patch.object(ghclient, "pr_comment") as m_post, \
                 mock.patch.object(ghclient, "list_review_comments_strict", return_value=[]):
                ok = commenter.publish_dryrun(c, card)
            self.assertFalse(ok)
            m_post.assert_not_called()
            ev = c.execute(
                "SELECT detail FROM events WHERE type='publish_dryrun_refused' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(ev)
            self.assertEqual(json.loads(ev["detail"])["decision"], "post_paused")

            # 2) diagnostic.post_comment must refuse even when force_publish_dryrun=True
            diag_id = c.execute(
                """INSERT INTO pr_diagnostics(
                     card_id, repo, pr_number, head_sha, engine, model, effort,
                     status, result_json, created_at, updated_at
                   ) VALUES (?,?,?,?,?,?,?,'ready',?,?,?)""",
                (cid, REPO, 10, head, "codex", "", "",
                 json.dumps({"summary": "ok", "comment_draft": "draft body"}), db.now(), db.now()),
            ).lastrowid
            with mock.patch.object(ghclient, "pr_view", return_value={"state": "OPEN", "isDraft": False, "headRefOid": head}), \
                 mock.patch.object(ghclient, "pr_comment") as m_diag_post:
                res = diagnostic.post_diagnostic(
                    c, diag_id, "draft body",
                    confirmed_remote_head=head, force_publish_dryrun=True,
                )
            self.assertFalse(res["ok"])
            self.assertEqual(res.get("error"), "post_paused")
            m_diag_post.assert_not_called()

    # ── A3: config.reload_if_changed() reloads disk changes in-place ──────────
    def test_a3_config_reload_if_changed_updates_cfg_in_place_and_fast_sync_calls_it(self):
        cfg_file = os.path.join(self._tmp.name, "config.json")
        with open(cfg_file, "w", encoding="utf-8") as f:
            json.dump({"dry_run_comments": True, "dry_run_approve": True}, f)

        old_path = config.CONFIG_PATH
        old_stat = config._LOADED_STAT
        old_cfg_snapshot = dict(config.CFG)
        try:
            config.CONFIG_PATH = cfg_file
            config._LOADED_STAT = None
            self.assertTrue(config.reload_if_changed())
            self.assertTrue(config.CFG["dry_run_comments"])
            self.assertFalse(config.reload_if_changed())  # untouched -> no-op

            # Live edit on disk flips dry_run_comments to False
            with open(cfg_file, "w", encoding="utf-8") as f:
                json.dump({"dry_run_comments": False, "dry_run_approve": True, "extra": 1}, f)
            self.assertTrue(config.reload_if_changed())
            self.assertFalse(config.CFG["dry_run_comments"])
        finally:
            config.CONFIG_PATH = old_path
            config._LOADED_STAT = old_stat
            config.CFG.clear()
            config.CFG.update(old_cfg_snapshot)

        with mock.patch.object(config, "reload_if_changed", return_value=False) as m_rel, \
             mock.patch.object(tick, "run_fast_once"), \
             mock.patch.object(diagnostic, "recover_orphans"), \
             mock.patch.object(comment_digest, "recover_orphans"), \
             mock.patch.object(dashboard.relax_review, "recover_orphans"), \
             mock.patch.object(dashboard.finding_review, "recover_orphans"), \
             mock.patch.object(tick, "has_pending_slow_work", return_value=False):
            dashboard._fast_sync_once()
        m_rel.assert_called_once()

    # ── A4: GET /api/* Host check & strict fetch_comment_body repo validation ─
    def test_a4_api_get_host_protection_and_comment_body_repo_validation(self):
        dashboard._COMMENT_BODY_CACHE.clear()
        with mock.patch.object(ghclient, "issue_comment_body", return_value="secret") as m_gh:
            # Path traversal / malformed repo / unknown repo MUST be rejected before gh call
            self.assertFalse(dashboard.fetch_comment_body("acme/../secret", "https://github.com/a/b#issuecomment-1")["ok"])
            self.assertFalse(dashboard.fetch_comment_body("acme/a/b", "https://github.com/a/b#issuecomment-1")["ok"])
            self.assertFalse(dashboard.fetch_comment_body("private-org/secret-repo", "https://github.com/private-org/secret-repo/pull/1#issuecomment-1")["ok"])
            m_gh.assert_not_called()

            # Allowlisted repo is permitted
            res_ok = dashboard.fetch_comment_body(REPO, f"https://github.com/{REPO}/pull/1#issuecomment-42")
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["body"], "secret")
            m_gh.assert_called_once_with(REPO, "42")

        # HTTP server rejects DNS rebinding Host on GET /api/comment-body and GET /api/board
        server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", f"/api/comment-body?repo={REPO}&url=issuecomment-42", headers={"Host": "rebind.evil.example:8788"})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 403)

            conn.request("GET", "/api/board", headers={"Host": "rebind.evil.example:8788"})
            resp2 = conn.getresponse()
            resp2.read()
            self.assertEqual(resp2.status, 403)
            conn.close()
        finally:
            server.shutdown()
            server.server_close()

    # ── A5: Quota cooldown scoped strictly to real LLM errors in LLM stages ───
    def test_a5_quota_cooldown_ignores_non_llm_stages_gh_errors_and_parse_errors(self):
        head = "b" * 40
        with db.connect() as c:
            cid = db.upsert_card(c, f"review:{REPO}#11@{head[:10]}", "review", REPO, 11, "commenting", head, "main")
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()

        # 1) GitHub API rate limit in commenter stage must NOT cool down LLM engine or bounce to triage
        with mock.patch.object(engines, "mark_engine_cooldown") as m_cool:
            tick._process_one(
                lambda _c, _card: (_ for _ in ()).throw(ghclient.GhError("API rate limit exceeded")),
                card, "commenter",
            )
        m_cool.assert_not_called()
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (cid,)).fetchone()["status"], "commenting")

        # 2) ClaudeParseError quoting model text containing 'rate limit' in reviewer stage must NOT trigger cooldown
        with db.connect() as c:
            cid2 = db.upsert_card(c, f"review:{REPO}#12@{head[:10]}", "review", REPO, 12, "reviewing", head, "main")
            card2 = c.execute("SELECT * FROM cards WHERE id=?", (cid2,)).fetchone()
        with mock.patch.object(engines, "mark_engine_cooldown") as m_cool:
            tick._process_one(
                lambda _c, _card: (_ for _ in ()).throw(
                    claude_runner.ClaudeParseError("could not parse JSON from claude reply: adds rate limit guard")
                ),
                card2, "reviewer",
            )
        m_cool.assert_not_called()

        # 3) GhError in reviewer stage must NOT trigger LLM cooldown
        with mock.patch.object(engines, "mark_engine_cooldown") as m_cool:
            tick._process_one(
                lambda _c, _card: (_ for _ in ()).throw(ghclient.GhError("gh api rate limit exceeded")),
                card2, "reviewer",
            )
        m_cool.assert_not_called()

        # 4) Genuine LLM quota error in reviewer stage DOES cool down engine and requeue to triage
        with mock.patch.object(engines, "mark_engine_cooldown") as m_cool, \
             mock.patch.object(tick.notify, "send"):
            tick._process_one(
                lambda _c, _card: (_ for _ in ()).throw(
                    claude_runner.ClaudeError("claude failed (rc=1): Claude usage limit reached")
                ),
                card2, "reviewer",
            )
        m_cool.assert_called_once()
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM cards WHERE id=?", (cid2,)).fetchone()["status"], "triage")

    # ── B6: Hybrid slot schema validation prevents silent empty-findings LGTM ─
    def test_b6_run_review_slots_rejects_missing_findings_key_or_malformed_items(self):
        plan = {
            "repo": REPO, "pr_number": 20, "head_sha": "c" * 40,
            "reviewers": [{"slot": "primary", "resolved": {"engine": "codex", "model": "gpt-test", "effort": "high"}, "prompt_sha256": "p1"}],
        }
        prompts = {"primary": "review prompt"}

        for bad_payload in (
            {},  # missing findings key
            {"findings": "not-a-list"},
            {"findings": ["not-an-object"]},
            {"findings": [{"title": "missing sev/conf"}]},
            {"findings": [], "blocking_verdicts": "not-a-list"},
        ):
            with self.assertRaises(handler.SlotExecutionError) as ctx:
                handler.run_review_slots(
                    plan, prompts, attempt_id="att-b6", seq=1,
                    reviews_root=config.CFG["reviews_dir"],
                    make_worktree_fn=lambda *a, **kw: self._tmp.name,
                    remove_worktree_fn=lambda *a, **kw: None,
                    run_json_fn=lambda *a, **kw: bad_payload,
                )
            self.assertFalse(ctx.exception.is_quota)

    # ── B7: partial_review_blocks_lgtm default True + 0-files oversize always blocks ──
    def test_b7_partial_review_default_and_zero_files_oversize_always_block_lgtm(self):
        head = "d" * 40
        with db.connect() as c:
            cid = db.upsert_card(
                c, f"review:{REPO}#21@{head[:10]}", "review", REPO, 21, "commenting", head, "main",
                payload={
                    "review_pipeline": "hybrid",
                    "partial_review": True,
                    "skip_new_exploration": True,
                    "oversize_files": ["src/huge.ts"],
                    "included_files_count": 0,
                },
            )
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            # Default blocks
            config.CFG.pop("partial_review_blocks_lgtm", None)
            self.assertIn("partial_review", db.lgtm_blockers(c, card))
            # Even with explicit opt-out, 0-files-reviewed oversize PR STILL blocks LGTM!
            config.CFG["partial_review_blocks_lgtm"] = False
            self.assertIn("partial_review", db.lgtm_blockers(c, card))

    # ── B8: defer_to_approve disabled when dry_run_approve=True ───────────────
    def test_b8_commenter_does_not_defer_non_blocking_when_dry_run_approve_true(self):
        head = "e" * 40
        config.CFG["dry_run_comments"] = False
        config.CFG["dry_run_approve"] = True
        with db.connect() as c:
            cid = db.upsert_card(
                c, f"review:{REPO}#22@{head[:10]}", "review", REPO, 22, "commenting", head, "main",
                payload={"review_pipeline": "hybrid", "author": "dev", "hybrid_tier": "standard"},
            )
            db.upsert_finding(
                c, cid, REPO, 22, head, f"{REPO}#22:src/a.ts:nb1",
                "non-blocking note", json.dumps({"problem": "p", "fix": "f"}), "src/a.ts", "10",
                "medium", "high", "confirmed", blocking_level="non_blocking",
            )
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            pr_info = {"state": "OPEN", "isDraft": False, "headRefOid": head, "author": {"login": "dev"}}
            posted = []
            with mock.patch.object(ghclient, "pr_view", return_value=pr_info), \
                 mock.patch.object(ghclient, "my_login", return_value="reviewer1"), \
                 mock.patch.object(ghclient, "list_review_comments", return_value=[]), \
                 mock.patch.object(ghclient, "pr_comment", side_effect=lambda r, p, b: posted.append(b) or "https://github.com/acme/web-app/pull/22#issuecomment-99"):
                commenter.process(c, card)
            # Non-blocking finding was posted directly instead of being deferred into a dry-run approve
            self.assertEqual(len(posted), 1)
            row = c.execute("SELECT comment_id FROM findings WHERE card_id=?", (cid,)).fetchone()
            self.assertIn("issuecomment-99", row["comment_id"])

    # ── B9: Active CHANGES_REQUESTED sets revoked=True even if another approved ─
    def test_b9_changes_requested_from_other_reviewer_sets_revoked_without_branch_protection(self):
        info = {
            "reviewDecision": "",  # repo without branch protection
            "reviews": [
                {"state": "APPROVED", "author": {"login": "alice"}, "commit": {"oid": "1" * 40}},
                {"state": "CHANGES_REQUESTED", "author": {"login": "bob"}, "commit": {"oid": "1" * 40}},
            ],
        }
        st = ghclient.approval_state_from_pr_view(info, my_login_fn=lambda: "me")
        self.assertTrue(st["other_approved"])
        self.assertTrue(st["revoked"])

    # ── B10: Verifier solo demote disabled by default; high-harm always vetoed ─
    def test_b10_verifier_demote_disabled_by_default_and_high_harm_vetoed_all_categories(self):
        config.CFG.pop("allow_verifier_demote", None)
        vetoed, rule = verifier._evaluate_r6b_demote_veto({
            "demote_to": "non_blocking",
            "demote_category": "base_unexpanded",
            "harm_class": "functional",
            "demote_evidence": "src/a.ts:12",
        })
        self.assertTrue(vetoed)
        self.assertEqual(rule, "R6b_veto_demote_disabled")

        for cat in verifier.VALID_DEMOTE_CATEGORIES:
            for harm in verifier.HIGH_HARM_CLASSES:
                v, r = verifier._evaluate_r6b_demote_veto({
                    "demote_to": "non_blocking",
                    "demote_category": cat,
                    "harm_class": harm,
                    "demote_evidence": "src/a.ts:12",
                }, allow_demote=True)
                self.assertTrue(v, f"expected veto for {cat}/{harm}")
                self.assertIn("high_harm", r)

    # ── B11: Verify worktree sanitized for agy when non-blocking verifier uses agy ─
    def test_b11_verifier_sanitizes_shared_worktree_when_non_blocking_engine_is_agy(self):
        head = "f" * 40
        with db.connect() as c:
            cid = db.upsert_card(
                c, f"review:{REPO}#25@{head[:10]}", "review", REPO, 25, "verifying", head, "main",
                payload={"review_pipeline": "hybrid", "review_mode": "auto", "author": "dev", "hybrid_tier": "standard"},
            )
            db.set_engine(c, cid, "auto")
            db.upsert_finding(
                c, cid, REPO, 25, head, f"{REPO}#25:src/a.ts:blk1",
                "blk", json.dumps({"problem": "p", "fix": "f"}), "src/a.ts", "4",
                "high", "high", "pending_verify", blocking_level="blocking",
            )
            db.upsert_finding(
                c, cid, REPO, 25, head, f"{REPO}#25:src/a.ts:nb1",
                "nb", json.dumps({"problem": "p", "fix": "f"}), "src/a.ts", "5",
                "medium", "high", "pending_verify", blocking_level="non_blocking",
            )
            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            wt_engines = []

            def fake_make_wt(repo, pr, h, engine="", **kw):
                wt_engines.append(engine)
                return self._tmp.name

            def fake_auto_stage_slot(_c, _stage, *, has_blocking=True, **_kw):
                if has_blocking:
                    return {"engine": "claude", "model": "claude-opus-5", "effort": "medium"}
                return {"engine": "agy", "model": "gemini-4-hydrogen", "effort": "medium"}

            def fake_resolve(spec, **_kw):
                return {"resolved": dict(spec)}

            with mock.patch.object(engines, "auto_stage_slot", side_effect=fake_auto_stage_slot), \
                 mock.patch.object(guidelines, "resolve_slot_model", side_effect=fake_resolve), \
                 mock.patch.object(worktree, "make_worktree", side_effect=fake_make_wt), \
                 mock.patch.object(worktree, "remove_worktree"), \
                 mock.patch.object(verifier.prdiff, "fetch", return_value="diff --git a/src/a.ts b/src/a.ts\n"), \
                 mock.patch.object(ghclient, "pr_author_identity", return_value={"login": "dev", "assignees": []}), \
                 mock.patch.object(ghclient, "collect_author_replies", return_value=[]), \
                 mock.patch.object(engines, "run_json", return_value={"confirmed": True, "reason": "ok"}):
                verifier.process(c, card)
            self.assertEqual(wt_engines, ["agy"])

    # ── B12: pass_gap needs_review / unclassified prevent verified_clean ──────
    def test_b12_pass_gap_needs_review_and_unclassified_keep_needs_confirm_true(self):
        head = "9" * 40
        with db.connect() as c:
            cid = db.upsert_card(
                c, f"approve:{REPO}#30@{head[:10]}", "approve", REPO, 30, "approve_blocked", head, "main",
                payload={"author": "dev"},
            )
            c.execute(
                """INSERT INTO pr_comment_digests(
                     card_id, repo, pr_number, head_sha, status, engine,
                     group_count, comments_total, reviews_total, result_json, created_at, updated_at
                   ) VALUES (?,?,?,?,'ready','codex',0,2,1,?,?,?)""",
                (
                    cid, REPO, 30, head,
                    json.dumps({
                        "mode": "pass_gap",
                        "pass_gap": {"verdict_counts": {"likely_missed_blocker": 0, "needs_check": 0}},
                        "needs_review": [{"ref_id": "r1"}],
                        "unclassified": [],
                    }),
                    db.now(), db.now(),
                ),
            )
            bulk = comment_digest.bulk_latest_pass_gap_digests(c, {(REPO, 30)})
            self.assertEqual(bulk[(REPO, 30)]["needs_review_count"], 1)
            self.assertEqual(bulk[(REPO, 30)]["unclassified_count"], 0)

            card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            health_row = {
                "head_sha": head,
                "dirty": 0,
                "comments_total": 2,
                "reviews_total": 1,
                "refreshed_at": db.now(),
                "metrics_json": json.dumps({
                    "foreign_activity": {
                        "items": [
                            {"author": "bob", "body": "fix this", "created_at": "2026-12-10T00:00:00Z"}
                        ],
                        "changes_requested_reviewers": [],
                    }
                }),
            }
            sig = health.evaluate_foreign_gap_signal(
                c, card, health_row, latest_pass_gap=bulk[(REPO, 30)],
            )
            self.assertFalse(sig["verified_clean"])
            self.assertTrue(sig["needs_confirm"])
            self.assertEqual(sig["pass_gap_digest"]["needs_review_count"], 1)

    # ── C13 & C15: safe defaults & zero external CDN resources in dashboard HTML ──
    def test_c13_and_c15_defaults_and_no_external_cdn_links(self):
        loaded = config.load()
        self.assertFalse(loaded["hold_auto_review_stale_conflict"])
        self.assertTrue(loaded["partial_review_blocks_lgtm"])
        self.assertFalse(loaded["allow_verifier_demote"])

        html = ui.build_html()
        self.assertNotIn("cdn.jsdelivr.net", html)
        self.assertNotIn("fonts.googleapis.com", html)
        self.assertNotIn("fonts.gstatic.com", html)

    # ── PR #18 review: fast_sync_enabled=False disables background loop & run-demo disables it ─
    def test_pr18_fast_sync_disabled_flag_and_run_demo_no_background_loop(self):
        old_fs = config.CFG.get("fast_sync_enabled")
        try:
            config.CFG["fast_sync_enabled"] = False
            self.assertIsNone(dashboard._start_fast_sync_loop())

            fake_srv = mock.MagicMock()
            with mock.patch.object(dashboard, "ThreadingHTTPServer", return_value=fake_srv), \
                 mock.patch.object(dashboard, "_start_fast_sync_loop") as m_loop, \
                 mock.patch.object(dashboard.diagnostic, "recover_orphans") as m_diag_rec:
                dashboard.main()
            m_loop.assert_not_called()
            m_diag_rec.assert_not_called()
            fake_srv.serve_forever.assert_called_once()
        finally:
            if old_fs is None:
                config.CFG.pop("fast_sync_enabled", None)
            else:
                config.CFG["fast_sync_enabled"] = old_fs

        demo_py = os.path.join(config.HERMES_HOME, "run-demo.py")
        with open(demo_py, encoding="utf-8") as f:
            src = f.read()
        self.assertIn('fast_sync_enabled', src)
        self.assertIn('start_fast_sync=False', src)


if __name__ == "__main__":
    unittest.main()
