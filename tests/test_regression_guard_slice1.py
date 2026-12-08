import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import commenter, config, db, engines, ghclient, guidelines, handler, keys, prdiff, reviewer, verifier, worktree


REPO = "example/lookout-fixture"
PR = 71
HEAD = "a" * 40
PREV_HEAD = "b" * 40
ANCHOR = "src/auth/session.ts"
RISK_HEADING = "## 반복 수정 파일 회귀 점검"
LEDGER_HEADING = "## 이미 지적된 것 (원장)"
READY = {"claude": {"ready": True}, "codex": {"ready": True}}
MODELS = [{"slug": "gpt-6.2-sol", "efforts": ["low", "medium", "high"]}]


def diff_for(path, content="check();"):
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n+++ b/{path}\n"
        f"@@ -1 +1,2 @@\n const original = true;\n+{content}\n"
    )


def finding(rule="shared-guard", **changes):
    return {
        "file": ANCHOR, "line": "2", "rule": rule, "blocking_level": "blocking",
        "severity": "high", "confidence": "high", "evidence_level": "code_verified",
        "title": "Shared guard skips the check", "evidence": "check();",
        "problem": "Calling check in this state skips validation.",
        "fix": "Validate the shared state.",
        "exit_criteria": "Reject the invalid state on this path.",
        **changes,
    }


def history(path, fp, status="resolved", **changes):
    return {"file": path, "fp": fp, "status": status, "title": fp, **changes}


def make_plan(policy, raw_diff, **kwargs):
    return handler.plan_review(
        policy, repo=REPO, pr_number=PR, title="fix: session guard", author="dev",
        base_ref="main", head_ref="fix/guard", head_sha=HEAD, raw_diff=raw_diff,
        availability_fn=lambda: READY, codex_models_fn=lambda: MODELS, **kwargs,
    )


class RegressionGuardPlanningTest(unittest.TestCase):
    def setUp(self):
        self.policy = guidelines.load_policy()

    def test_force_full_scan_only_flags_changed_included_files_with_eligible_history(self):
        unchanged, few, repeated, omitted = (
            "src/general/stable.ts", "src/general/few.ts",
            "src/general/repeated.ts", "src/general/oversize.ts",
        )
        unchanged_diff = diff_for(unchanged)
        raw = (
            diff_for(ANCHOR) + unchanged_diff + diff_for(few) + diff_for(repeated)
            + diff_for(omitted, "x" * 4000)
        )
        previous = prdiff.file_diff_hashes(diff_for(ANCHOR, "old();") + unchanged_diff)
        self.policy["budgets"]["max_diff_chars"] = 1200
        rows = [
            history(ANCHOR, "resolved-once", body=json.dumps({"exit_criteria": "Keep check guarded."})),
            history(unchanged, "stable-resolved"), history(omitted, "omitted-resolved"),
            history(few, "same-fp", "posted"), history(few, "same-fp", "unresolved"),
            history(repeated, "prior-1", "confirmed"), history(repeated, "prior-2", "posted"),
        ]
        plan, prompts = make_plan(
            self.policy, raw, previous_file_hashes=previous,
            force_full_scan=True, repeat_patch_history=rows,
        )
        self.assertIn(unchanged, plan["included_files"])
        self.assertIn(omitted, plan["omitted_code_files"])
        self.assertEqual(plan["repeat_patch_files"], [p for p in plan["included_files"] if p in (ANCHOR, repeated)])
        for prompt in prompts.values():
            section = prompt.split(RISK_HEADING, 1)[1].split(LEDGER_HEADING, 1)[0]
            self.assertIn("resolved-once — Keep check guarded.", section)
            self.assertIn(f"{repeated} — 서로 다른 차단 지적 2건", section)
            for excluded in (unchanged, few, omitted):
                self.assertNotIn(excluded, section)

    def test_first_turn_drain_and_converge_skip_repeat_patch_history(self):
        raw = diff_for(ANCHOR)
        previous = prdiff.file_diff_hashes(diff_for(ANCHOR, "old();"))
        history_rows = [history(ANCHOR, "earlier-resolved")]
        modes = {
            "first_turn": {},
            "drain": {"previous_file_hashes": previous, "drain_mode": True},
            "converge": {"previous_file_hashes": previous, "roundtrip_count": 3,
                         "open_blocking_findings": [history(ANCHOR, "still-open")]},
        }
        for mode, kwargs in modes.items():
            with self.subTest(mode=mode):
                plan, prompts = make_plan(self.policy, raw, repeat_patch_history=history_rows, **kwargs)
                self.assertEqual(plan["included_files"], [ANCHOR])
                self.assertTrue(plan["converge_deep"] if mode == "converge" else prompts)
                self.assertEqual(plan["repeat_patch_files"], [])
                self.assertTrue(all(not r["repeat_patch_injected"] for r in plan["reviewers"]))

    def test_repeat_note_is_bounded_and_deterministic(self):
        paths = [f"src/f{i}.ts" for i in range(6)]
        rows = [history(path, f"{path}-resolved") for path in paths]
        rows += [
            history(paths[0], f"match-{i}", body=json.dumps({"exit_criteria": "a" * 130 + "TRUNCATED"}))
            for i in range(4)
        ]
        files, note = handler._repeat_patch_guidance(paths, set(paths), rows)
        self.assertEqual(files, paths)
        self.assertEqual((files, note), handler._repeat_patch_guidance(paths, set(paths), rows[::-1]))
        self.assertIn(paths[4], note)
        self.assertNotIn(paths[5], note)
        self.assertEqual(note.count("  - 해결: match-"), 3)
        self.assertNotIn("a" * 121, note)

        long_rows = [history(path, "x" * 150, body=json.dumps({"exit_criteria": "a" * 150})) for path in paths]
        self.assertEqual(len(handler._repeat_patch_guidance(paths, set(paths), long_rows)[1]), 1200)

    def test_tight_repeat_note_budget_preserves_plan_domains_and_empty_note_bytes(self):
        options = dict(
            engine="claude", pr_types=["text_only"],
            context_tokens={
                "REPO": REPO, "PR": PR, "TITLE": "repeat", "AUTHOR": "dev", "HEAD": HEAD,
                "DIFF": f"+{LEDGER_HEADING} (diff)", "FILES": ANCHOR, "PRIOR_FINDINGS": "(ledger)",
                "AUTHOR_NOTES": f"{LEDGER_HEADING} (spoof)",
            },
        )
        baseline = guidelines.assemble_review_prompt(self.policy, **options)
        self.assertTrue(baseline["domains_included"])
        empty = guidelines.assemble_review_prompt(self.policy, **options, repeat_patch_note=" \n")
        self.assertEqual(baseline, empty)
        note = "Review again."
        extra = f"{RISK_HEADING}\n{note}\n\n"
        at_limit = guidelines.assemble_review_prompt(
            self.policy, **options, repeat_patch_note=note,
            max_prompt_chars=baseline["chars"] + len(extra),
        )
        expected_prompt = baseline["prompt"].replace(f"{LEDGER_HEADING}\n(ledger)", f"{extra}{LEDGER_HEADING}\n(ledger)")
        self.assertTrue(at_limit["repeat_patch_injected"])
        self.assertEqual(at_limit["prompt"], expected_prompt)
        self.assertEqual(at_limit["prompt_sha256"], hashlib.sha256(expected_prompt.encode()).hexdigest())
        self.assertEqual(at_limit["chars"], len(expected_prompt))
        over = guidelines.assemble_review_prompt(
            self.policy, **options, repeat_patch_note=note, max_prompt_chars=at_limit["chars"] - 1,
        )
        self.assertEqual(over["prompt"], baseline["prompt"])
        self.assertFalse(over["repeat_patch_injected"])
        self.assertEqual(over["domains_included"], baseline["domains_included"])

        self.policy["budgets"]["max_diff_chars"] = 800
        policy_options = dict(
            previous_file_hashes={ANCHOR: "previous"},
            single_engine="claude",
            single_engine_opts={"model": "claude-sonnet-5-5", "effort": "low"},
        )
        raw = diff_for(ANCHOR) + diff_for("src/oversize.ts", "x" * 3000)
        base_plan, _ = make_plan(self.policy, raw, **policy_options)
        self.policy["budgets"]["max_prompt_chars"] = base_plan["reviewers"][0]["chars"]
        base_plan, base_prompts = make_plan(self.policy, raw, **policy_options)
        with_history, prompts = make_plan(
            self.policy, raw, **policy_options, repeat_patch_history=[history(ANCHOR, "older")],
        )
        self.assertEqual(with_history["repeat_patch_files"], [ANCHOR])
        self.assertFalse(with_history["reviewers"][0]["repeat_patch_injected"])
        self.assertEqual(prompts, base_prompts)
        self.assertTrue(base_plan["partial_review"])
        for key in ("included_files", "omitted_code_files", "tier", "partial_review", "reviewers"):
            self.assertEqual(with_history[key], base_plan[key])

    def test_open_blocking_criteria_are_full_or_omitted_without_affecting_diff_packing(self):
        raw = diff_for(ANCHOR)
        short = "retain-legacy-caller.ts:23 " + "s" * 165
        huge = "long-criteria " + "x" * 160000
        plain_rows = [history(ANCHOR, fp, "posted") for fp in ("huge", "null", "bad", "non-object", "short")]
        bodies = (json.dumps({"exit_criteria": huge}), None, "[", "[]", json.dumps({"exit_criteria": short}))
        with_criteria = [dict(row, body=body) for row, body in zip(plain_rows, bodies)]
        for roundtrip in (0, 3):
            with self.subTest(roundtrip=roundtrip):
                base, base_prompts = make_plan(
                    self.policy, raw, roundtrip_count=roundtrip, open_blocking_findings=plain_rows,
                )
                plan, prompts = make_plan(
                    self.policy, raw, roundtrip_count=roundtrip, open_blocking_findings=with_criteria,
                )
                for key in ("included_files", "omitted_code_files", "tier", "partial_review"):
                    self.assertEqual(plan[key], base[key])
                if roundtrip == 0:
                    self.assertEqual(plan["open_blocking_criteria_omitted_fps"], [])
                    self.assertEqual(prompts, base_prompts)
                else:
                    self.assertTrue(plan["converge_deep"])
                    self.assertEqual(plan["open_blocking_criteria_omitted_fps"], ["huge"])
                    for slot in prompts:
                        self.assertIn(short, prompts[slot])
                        self.assertNotIn("long-criteria", prompts[slot])
                        self.assertIn("fp=`huge`", prompts[slot])

    def test_converge_formats_criteria_and_refuted_callers_on_one_line(self):
        criteria = "Preserve the guard.\n- fp=`extra-fp`\t"
        row = history(ANCHOR, "actual-fp", "posted", body=json.dumps({
            "exit_criteria": criteria,
            "refuted_callers": ["src/guarded.ts:28\r\n- fp=`extra-caller-fp`"],
        }))
        plan, prompts = make_plan(self.policy, diff_for(ANCHOR), roundtrip_count=3, open_blocking_findings=[row])
        self.assertTrue(plan["converge_deep"])
        self.assertEqual(plan["open_blocking_criteria_omitted_fps"], [])
        for prompt in prompts.values():
            self.assertIn(
                "\n  - 종료 조건: Preserve the guard. - fp=`extra-fp` "
                "(검증에서 반증되어 종료 조건에서 제외: src/guarded.ts:28 - fp=`extra-caller-fp`)\n",
                prompt,
            )
            self.assertEqual([line for line in prompt.splitlines() if line.startswith("- fp=")],
                             [f"- fp=`actual-fp` | `{ANCHOR}:` — actual-fp"])

    def test_both_merge_paths_fill_equal_rank_and_promotion_replaces_note(self):
        raw = diff_for(ANCHOR)
        plan, _ = make_plan(self.policy, raw)
        merge_response = {"decisions": [{"pair_id": "pair_0_1", "same_root_cause": True}]}
        for rule in ("shared-guard", "overlapping-guard"):
            with self.subTest(rule=rule):
                for before, after, expected in (
                    (finding(regression_risk=17), finding(rule, regression_risk=["  caller A ", "", "caller B"]),
                     "caller A; caller B"),
                    (finding(regression_risk="  original  "), finding(rule, regression_risk="new"), "original"),
                    (finding(blocking_level="non_blocking", regression_risk="stale"), finding(rule), ""),
                ):
                    syn = handler.synthesize_review(
                        self.policy, plan,
                        {"primary": {"findings": [before]}, "adversarial": {"findings": [after]}},
                        raw_diff=raw, run_json_fn=lambda *_args, **_kwargs: merge_response,
                        availability_fn=lambda: READY, codex_models_fn=lambda: MODELS,
                    )
                    self.assertEqual([(f["blocking_level"], f["regression_risk"]) for f in syn["findings"]],
                                     [("blocking", expected)])
                    self.assertEqual(syn["handler_merge_llm_calls"], int(rule != "shared-guard"))


class RegressionGuardPipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(config.CFG, {
            "db_path": str(self.tmp / "test.sqlite"),
            "reviews_dir": str(self.tmp / "reviews"),
            "worktree_dir": str(self.tmp / "worktrees"),
            "repo_cache_dir": str(self.tmp / "repos"),
            "review_pipeline": "hybrid",
            "dry_run_comments": True,
        }))
        for obj, attr, result in (
            (engines, "availability", READY), (engines, "codex_models", MODELS),
            (ghclient, "my_login", "lookout-fixture"),
            (ghclient, "pr_author_identity", {"login": "dev"}),
            (ghclient, "collect_author_replies", []),
            (worktree, "make_worktree", str(self.tmp)), (worktree, "remove_worktree", None),
            (worktree, "local_file_diff", None), (worktree, "changed_files_between", {ANCHOR}),
            (prdiff, "fetch", diff_for(ANCHOR)),
        ):
            self.enterContext(mock.patch.object(obj, attr, return_value=result))
        self.enterContext(mock.patch.object(ghclient, "_run", side_effect=AssertionError("Unexpected gh call")))
        db.init()
        self.c = self.enterContext(db.connect())

    def _card(self, head):
        key = f"fixture:{REPO}#{PR}:{head}"
        db.upsert_card(self.c, key, "review", REPO, PR, "intake", head, "main", payload={
            "title": "fix: session guard", "author": "dev", "head_ref": "fix/guard",
            "approval_state": {}, "review_pipeline": "hybrid",
        })
        return db.get_card(self.c, key)

    def _stored(self, card, fp, *, status="posted", body=None, cid=None, level="blocking",
                file=ANCHOR, repo=REPO, pr=PR, head=PREV_HEAD):
        inserted = db.upsert_finding(self.c, card["id"], repo, pr, head, fp, fp, json.dumps(body or {}),
                                     file, "2", "high", "high", status, blocking_level=level)
        self.assertTrue(inserted, fp)
        self.c.execute("UPDATE findings SET comment_id=? WHERE repo=? AND pr_number=? AND fp=?", (cid, repo, pr, fp))
        return self.c.execute("SELECT * FROM findings WHERE repo=? AND pr_number=? AND fp=?", (repo, pr, fp)).fetchone()

    def _render(self, rows, **kwargs):
        return commenter.render_hybrid_bundle("dev", rows, repo=REPO, head_sha=HEAD, meta={}, **kwargs)

    def _finish_previous_attempt(self, card):
        db.reserve_attempt(self.c, card["key"], card["id"], REPO, PR, card["head_sha"])
        db.complete_attempt(
            self.c, card["key"], file_diff_hashes=prdiff.file_diff_hashes(diff_for(ANCHOR, "old();")),
            blocking_posted=True, status="completed",
        )

    def test_process_hybrid_stores_and_renders_regression_note_without_demotion(self):
        card = self._card(HEAD)
        earlier = self._card(PREV_HEAD)
        self._stored(earlier, "historical-fix", status="resolved", cid="posted")
        self._finish_previous_attempt(earlier)
        reevaluated_fp = keys.finding_fp(REPO, PR, ANCHOR, "2", "revalidated-guard")
        old_row = self._stored(earlier, reevaluated_fp, status="rejected", body={"regression_risk": "old"})
        candidates = [
            finding(regression_risk="  Preserve src/legacy/caller.ts:41 behavior.\n"),
            finding("revalidated-guard", regression_risk="New finding context."),
            finding("missing-risk"),
        ]
        with mock.patch.object(handler, "run_review_slots", return_value={"primary": {"findings": candidates}}) as slots:
            reviewer._process_hybrid(self.c, card, {})
        plan, prompts = slots.call_args.args
        self.assertEqual(plan["repeat_patch_files"], [ANCHOR])
        self.assertTrue(plan["reviewers"][0]["repeat_patch_injected"])
        self.assertIn("historical-fix", prompts["primary"].split(RISK_HEADING)[1].split(LEDGER_HEADING)[0])
        rows = db.findings_for_card(self.c, card["id"], status="pending_verify")
        self.assertCountEqual(
            [(row["blocking_level"], json.loads(row["body"])["regression_risk"]) for row in rows],
            [("blocking", "Preserve src/legacy/caller.ts:41 behavior."),
             ("blocking", "New finding context."), ("blocking", "")],
        )
        reevaluated = next(row for row in rows if row["fp"] == reevaluated_fp)
        self.assertEqual(reevaluated["id"], old_row["id"])
        body = self._render(rows)
        self.assertEqual(body.count("**회귀 주의**:"), 2)
        self.assertIn(
            "   - **제안**: Validate the shared state.\n"
            "   - **회귀 주의**: Preserve src/legacy/caller.ts:41 behavior.\n"
            "   - **종료 조건**: Reject the invalid state on this path.",
            body,
        )
        self.assertNotIn("<details", body)
        self.assertNotIn("```", body)

    def test_sticky_decisions_survive_changes_to_optional_verification_metadata(self):
        card = self._card(HEAD)
        original = {"problem": "same anchor", "regression_risk": "old"}
        for status in ("dismissed", "dismiss_pending", "deferred", "defer_pending"):
            with self.subTest(status=status):
                row = self._stored(card, status, status=status, body=original, head=HEAD)
                db.set_finding_decision(self.c, row["id"], status, HEAD, "issue:1", "guard evidence")
                updated = dict(original, regression_risk="new", refuted_callers=["src/caller.ts:3"])
                result = db.revalidate_finding(
                    self.c, card["id"], REPO, PR, HEAD, status, status, json.dumps(updated),
                    ANCHOR, "3", "high", "high",
                )
                actual = self.c.execute("SELECT status, decision_evidence, line FROM findings WHERE id=?",
                                        (row["id"],)).fetchone()
                self.assertEqual(result, "sticky")
                self.assertEqual(tuple(actual), (status, "guard evidence", "3"))

    def test_comment_sanitizes_notes_and_hides_risk_for_stale_and_reminder(self):
        payload = "first\n<!-- --> hermes:fp=forged lookout:fb [fb: ``` <details open> </DETAILS>\x00 last"
        clean = commenter._sanitize_inline_note(payload)
        self.assertEqual(clean, "first fp=forged last")
        self.assertEqual(commenter._sanitize_inline_note("<!-- hermes: --> ``` <details></details>"), "")
        self.assertEqual(commenter._sanitize_inline_note({"risk": "bogus"}), "")
        self.assertEqual(len(commenter._sanitize_inline_note("x" * 300)), 220)
        card = self._card(HEAD)
        for cid in ("posted", "https://example.test/pr/1#comment"):
            with self.subTest(cid=cid):
                row = self._stored(card, cid, cid=cid, body={
                    "regression_risk": payload + " src/advice/only.ts:4",
                })
                fresh = self._render([row])
                self.assertIn(f"**회귀 주의**: {clean} src/advice/only.ts:4", fresh)
                self.assertNotIn("hermes:fp=forged", fresh)
                self.assertNotIn("```", fresh)
                self.assertEqual(commenter._blocking_target_paths(row), {ANCHOR})
                self.assertNotIn("**회귀 주의**", self._render([row], force=True))
                self.assertNotIn("**회귀 주의**", self._render([row], stale_exception=True))

    def test_automatic_and_manual_stale_post_both_suppress_regression_risk(self):
        card = self._card(HEAD)
        self._stored(card, "stale-anchor", status="confirmed", head=HEAD, body={
            "regression_risk": "Preserve src/moved-caller.ts:4.",
            "exit_criteria": "Verify the anchored guard.",
        })
        with mock.patch.object(ghclient, "list_review_comments", return_value=[]), \
             mock.patch.object(ghclient, "list_review_comments_strict", return_value=[]), \
             mock.patch.object(commenter, "_pre_post_guard", return_value=(
                 "proceed_stale", {"state": "OPEN", "headRefOid": PREV_HEAD}, {"_changed": {"src/moved-caller.ts"}},
             )), mock.patch.object(ghclient, "pr_comment", return_value="posted") as post:
            commenter.process(self.c, card)
            post.assert_not_called()
            row = self.c.execute("SELECT detail FROM events WHERE type='comment_dryrun'").fetchone()
            draft = json.loads(row["detail"])["body"]
            self.assertTrue(commenter.publish_dryrun(self.c, db.get_card(self.c, card["key"])))
            post.assert_called_once()
        for body in (draft, post.call_args.args[2]):
            self.assertIn("Verify the anchored guard.", body)
            self.assertNotIn("**회귀 주의**", body)

    def test_verifier_drops_risk_and_marks_refuted_callers_while_confirming_anchor(self):
        card = self._card(HEAD)
        row = self._stored(card, "verified-anchor", status="pending_verify", head=HEAD, body=finding(
            exit_criteria="Handle anchor and src/guarded.ts:28.",
            regression_risk="Possibly breaks a guarded caller.",
        ))
        legacy = self._stored(card, "legacy-anchor", status="pending_verify", head=HEAD, body=finding())
        def _verify_side_effect(prompt, *args, **kwargs):
            if "Possibly breaks a guarded caller." in prompt:
                return {
                    "confirmed": True,
                    "drop_regression_risk": True,
                    "refuted_callers": [" src/guarded.ts:28 "],
                }
            return {"confirmed": True}

        with mock.patch.object(engines, "run_json", side_effect=_verify_side_effect) as verify:
            verifier.process(self.c, card)
        prompts = [call.args[0] for call in verify.call_args_list]
        self.assertTrue(any("- regression_risk: Possibly breaks a guarded caller." in p for p in prompts))
        self.assertTrue(any("- regression_risk: (없음)" in p for p in prompts))
        after = self.c.execute("SELECT * FROM findings WHERE id=?", (row["id"],)).fetchone()
        self.assertEqual((after["status"], after["blocking_level"]), ("confirmed", "blocking"))
        detail = json.loads(after["body"])
        self.assertEqual(detail["regression_risk"], "")
        self.assertEqual(detail["refuted_callers"], ["src/guarded.ts:28"])
        self.assertIn(
            "Handle anchor and src/guarded.ts:28. *(검증 제외 호출자: src/guarded.ts:28)*",
            self._render([after]),
        )
        self.assertNotIn("**회귀 주의**", self._render([after]))
        self.assertEqual(self.c.execute("SELECT body FROM findings WHERE id=?", (legacy["id"],)).fetchone()[0],
                         legacy["body"])

    def test_verifier_keeps_string_callers_from_mixed_list_and_bounds_metadata(self):
        card = self._card(HEAD)
        row = self._stored(card, "mixed-callers", status="pending_verify", head=HEAD, body=finding(
            regression_risk=["legacy", "x" * 550],
        ))
        caller_paths = [f"src/caller{i}.ts:2" for i in range(10)]
        with mock.patch.object(engines, "run_json", return_value={
            "confirmed": True, "refuted_callers": [None, " \t", " z" + "a" * 220, 7, *caller_paths],
        }) as verify:
            verifier.process(self.c, card)
        risk_line = next(line for line in verify.call_args.args[0].splitlines() if line.startswith("- regression_risk: "))
        self.assertEqual(risk_line, "- regression_risk: legacy; " + "x" * 492)
        after = self.c.execute("SELECT body FROM findings WHERE id=?", (row["id"],)).fetchone()
        self.assertEqual(json.loads(after["body"])["refuted_callers"], ["z" + "a" * 199, *caller_paths[:9]])

    def test_caller_only_change_reopens_closure_when_anchor_and_reply_are_unchanged(self):
        prior = self._card(PREV_HEAD)
        raw_exit = "Check the caller at caller.ts:40."
        row = self._stored(prior, "caller-change-fp", body={"exit_criteria": raw_exit}, cid="posted")
        newest_reply = ghclient.replies_digest([])
        db.mark_finding_judged(self.c, row["id"], PREV_HEAD, newest_reply)
        card = self._card(HEAD)
        pending = db.prior_open_findings(self.c, REPO, PR, card["id"])
        caller = "src/client/caller.ts"
        self.assertTrue(reviewer._nothing_changed(card, pending[0], HEAD, newest_reply, {PREV_HEAD: {"src/other.ts"}}))

        with mock.patch.object(worktree, "changed_files_between", return_value={caller}) as changed, \
             mock.patch.object(engines, "run_json", return_value={"status": "resolved"}) as closure:
            self.assertFalse(reviewer._nothing_changed(card, pending[0], HEAD, newest_reply, {}))
            judged = reviewer._run_closure(
                self.c, card, pending, diff_for(caller), "claude", str(self.tmp),
                {"profile_type": "code"}, {"login": "dev"}, [], opts={"model": "claude-sonnet-5-5"},
                hybrid=True,
            )
        self.assertEqual(changed.call_args_list, [mock.call(REPO, PREV_HEAD, HEAD)] * 2)
        closure.assert_called_once()
        self.assertIn(f"- exit_criteria: {raw_exit}\n", closure.call_args.args[0])
        self.assertEqual(judged, {"caller-change-fp"})
        self.assertEqual(self.c.execute("SELECT status FROM findings WHERE id=?", (row["id"],)).fetchone()[0], "resolved")

    def test_omitted_converge_criteria_require_standard_closure_even_with_two_fixed_votes(self):
        prior = self._card(PREV_HEAD)
        huge = "closure needs this full criterion " + "x" * 160000 + " end of full criterion"
        excluded = "src/guarded.ts:28"
        exclusion = f" (검증에서 반증되어 종료 조건에서 제외: {excluded})"
        self._stored(prior, "fallback-fp", cid="posted", body={
            "exit_criteria": huge, "refuted_callers": [excluded],
        })
        self._stored(prior, "fits-fp", cid="posted", body={
            "exit_criteria": "Short criterion fits", "refuted_callers": [excluded],
        })
        self._finish_previous_attempt(prior)
        self.c.execute("UPDATE pr_review_state SET roundtrip_count=3 WHERE repo=? AND pr_number=?", (REPO, PR))
        card = self._card(HEAD)

        def two_fixed_votes(plan, prompts, **kwargs):
            self.assertTrue(plan["converge_deep"])
            self.assertEqual(plan["open_blocking_criteria_omitted_fps"], ["fallback-fp"])
            self.assertEqual(len(prompts), 2)
            for prompt in prompts.values():
                self.assertIn(f"Short criterion fits{exclusion}\n", prompt)
                self.assertNotIn("closure needs this full criterion", prompt)
            return {
                slot: {"findings": [], "blocking_verdicts": [
                    {"fp": fp, "verdict": "fixed"} for fp in ("fallback-fp", "fits-fp")
                ]}
                for slot in prompts
            }

        with mock.patch.object(handler, "run_review_slots", side_effect=two_fixed_votes), \
             mock.patch.object(engines, "run_json", return_value={"status": "unresolved"}) as closure:
            reviewer._process_hybrid(self.c, card, {})
        closure.assert_called_once()
        self.assertIn(f"- exit_criteria: {huge}{exclusion}\n", closure.call_args.args[0])
        result = dict(self.c.execute("SELECT fp, status FROM findings WHERE repo=? AND pr_number=?", (REPO, PR)))
        self.assertNotEqual(result["fallback-fp"], "resolved")
        self.assertEqual(result["fits-fp"], "resolved")

    def test_repeat_patch_db_uses_only_posted_blocking_history_and_excludes_head(self):
        card = self._card(PREV_HEAD)
        self._stored(card, "resolved-null-level", status="resolved", level=None, cid="posted", file="a.ts")
        self._stored(card, "posted-empty-level", level="", cid="https://example.test/comment/1", file="b.ts")
        self._stored(card, "confirmed", status="confirmed", cid="posted")
        self._stored(card, "unresolved", status="unresolved", cid="posted")
        self._stored(card, "same-head", head=HEAD, cid="posted")
        self._stored(card, "empty-head", head="", cid="posted")
        self._stored(card, "missing-head", head=None, cid="posted")
        self._stored(card, "wrong-pr", pr=PR + 1, cid="posted")
        self._stored(card, "wrong-repo", repo="example/elsewhere", cid="posted")
        self._stored(card, "non-blocking", level="non_blocking", cid="posted")
        for status in ("dismissed", "deferred", "dismiss_pending", "defer_pending",
                       "rejected", "superseded", "pending_verify"):
            self._stored(card, status, status=status, cid="posted")
        for cid in ("exists", "DRYRUN", "SILENT", "SUPERSEDED", "", None):
            self._stored(card, f"placeholder-{cid!r}", status="resolved", cid=cid)

        queries = []
        self.c.set_trace_callback(queries.append)
        try:
            rows = db.repeat_patch_history(self.c, REPO, PR, exclude_head=HEAD)
        finally:
            self.c.set_trace_callback(None)
        self.assertEqual(len(queries), 1)
        self.assertEqual([row["fp"] for row in rows],
                         ["resolved-null-level", "posted-empty-level", "confirmed", "unresolved"])
        self.assertTrue(all(isinstance(row, dict) for row in rows))
        all_heads = db.repeat_patch_history(self.c, REPO, PR)
        self.assertIn("same-head", {row["fp"] for row in all_heads})
        self.assertEqual(db.repeat_patch_history(self.c, REPO, PR, exclude_head=None), all_heads)
