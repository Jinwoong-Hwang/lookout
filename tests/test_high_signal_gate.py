import copy
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import commenter, config, db, guideline_store, guidelines, handler, keys, ledger, profiles, prdiff, review_store, verifier, worktree


class HighSignalGateTest(unittest.TestCase):
    def setUp(self):
        self.policy = guidelines.load_policy()

    def _copy_guidelines(self, tmpdir: str) -> str:
        dst = os.path.join(tmpdir, "guidelines")
        shutil.copytree(guidelines.default_guidelines_dir(), dst)
        return dst

    def test_builtin_policy_high_signal_defaults_and_validation(self):
        self.assertEqual(self.policy["budgets"]["max_findings"], 4)
        self.assertEqual(self.policy["budgets"]["max_non_blocking_findings"], 1)
        self.assertEqual(self.policy["budgets"]["max_nit_findings"], 0)
        self.assertEqual(self.policy["budgets"]["max_domain_guidelines"], 3)
        self.assertEqual(
            self.policy["signal_gate"],
            {"enabled": True, "reject_below": 70, "blocking_min": 85},
        )
        self.assertEqual(
            self.policy["domain_priority"][:3],
            ["security_auth", "structure_refactor", "logic_state_async"],
        )
        # Synthetic policies without signal_gate stay disabled for backward compatibility
        pol_no_sg = copy.deepcopy(self.policy)
        pol_no_sg.pop("signal_gate", None)
        self.assertFalse(guidelines.signal_gate_config(pol_no_sg)["enabled"])

        invalid_sgs = [
            ("not_dict", "yes"),
            ("bad_enabled", {"enabled": "true", "reject_below": 70, "blocking_min": 85}),
            ("bool_reject_below", {"enabled": True, "reject_below": True, "blocking_min": 85}),
            ("neg_reject_below", {"enabled": True, "reject_below": -1, "blocking_min": 85}),
            ("over_blocking_min", {"enabled": True, "reject_below": 70, "blocking_min": 101}),
            ("inverted_bounds", {"enabled": True, "reject_below": 90, "blocking_min": 85}),
            ("unknown_key", {"enabled": True, "reject_below": 70, "blocking_min": 85, "extra": 1}),
        ]
        for name, bad_sg in invalid_sgs:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                gdir = self._copy_guidelines(tmp)
                mutated = copy.deepcopy(self.policy)
                mutated["signal_gate"] = bad_sg
                Path(gdir, "policy.json").write_text(json.dumps(mutated, ensure_ascii=False), encoding="utf-8")
                with self.assertRaises(guidelines.GuidelineError):
                    guidelines.load_policy(gdir)

    def test_guideline_store_signal_gate_override_and_disable(self):
        with tempfile.TemporaryDirectory() as tmp:
            builtin_dir = Path(self._copy_guidelines(tmp))
            ov_dir = Path(tmp, "custom")
            ov_dir.mkdir()

            # 1) Disable signal_gate via custom/policy.override.json (thorough opt-in)
            (ov_dir / "policy.override.json").write_text(
                json.dumps({"signal_gate": {"enabled": False}}, ensure_ascii=False),
                encoding="utf-8",
            )
            store = guideline_store.GuidelineStore(builtin_dir, ov_dir, lkg_path=None)
            self.assertEqual(store.validate(), [])
            pol = store.load_policy()
            self.assertEqual(pol["signal_gate"], {"enabled": False, "reject_below": 70, "blocking_min": 85})

            # 2) Custom thresholds
            (ov_dir / "policy.override.json").write_text(
                json.dumps({"signal_gate": {"reject_below": 60, "blocking_min": 80}}, ensure_ascii=False),
                encoding="utf-8",
            )
            self.assertEqual(store.validate(), [])
            pol2 = store.load_policy()
            self.assertEqual(pol2["signal_gate"], {"enabled": True, "reject_below": 60, "blocking_min": 80})

            # 3) Invalid override rejected by store.validate()
            (ov_dir / "policy.override.json").write_text(
                json.dumps({"signal_gate": {"reject_below": 90, "blocking_min": 80}}, ensure_ascii=False),
                encoding="utf-8",
            )
            issues = store.validate()
            self.assertTrue(any(i.get("severity") == "error" for i in issues))

    def test_verify_prompt_pr_title_optional_and_legacy_custom_compat(self):
        base_tokens = {
            "REPO": "team/app", "PR": 101, "HEAD": "abc123", "MERGE_BASE": "base123",
            "FILE": "a.ts", "LINE": "10", "BLOCKING_LEVEL": "blocking",
            "EVIDENCE_LEVEL": "code_verified", "UNVERIFIED_ASSUMPTIONS": "[]",
            "EXIT_CRITERIA": "fix it", "REGRESSION_RISK": "",
            "TITLE": "메시지 유실", "PROBLEM": "p", "FIX": "f", "DIFF": "+x",
            "FILES": "- a.ts", "PRIOR_FINDINGS": "(없음)", "AUTHOR_NOTES": "(없음)",
        }
        with_title = guidelines.assemble_verify_prompt(
            self.policy, tokens={**base_tokens, "PR_TITLE": "fix: 자동 재전송 유실 수정"},
        )
        self.assertIn("PR 제목: fix: 자동 재전송 유실 수정", with_title["prompt"])
        self.assertEqual(guidelines._PLACEHOLDER_RE.findall(with_title["prompt"]), [])

        # Backward compatibility: callers omitting PR_TITLE still succeed with fallback
        without_title = guidelines.assemble_verify_prompt(self.policy, tokens=base_tokens)
        self.assertIn("PR 제목: (미기재)", without_title["prompt"])
        self.assertEqual(guidelines._PLACEHOLDER_RE.findall(without_title["prompt"]), [])

        # Backward compatibility: custom/30-stages/verify.md without {PR_TITLE} passes validation
        with tempfile.TemporaryDirectory() as tmp:
            builtin_dir = Path(self._copy_guidelines(tmp))
            ov_dir = Path(tmp, "custom")
            (ov_dir / "30-stages").mkdir(parents=True)
            (ov_dir / "30-stages" / "verify.md").write_text(
                "Verify PR #{PR} in {REPO} at {HEAD}\nFile: {FILE}\nProblem: {PROBLEM}\n```diff\n{DIFF}\n```\n",
                encoding="utf-8",
            )
            store = guideline_store.GuidelineStore(builtin_dir, ov_dir, lkg_path=None)
            self.assertEqual(store.validate(), [])

    def test_evaluate_signal_gate_3_bands_high_harm_veto_and_fail_closed(self):
        sg = {"enabled": True, "reject_below": 70, "blocking_min": 85}

        # Low-signal confirmed=True with valid non-HIGH_HARM class is rejected by code gate (< reject_below)
        self.assertEqual(
            verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": 55, "harm_class": "functional"},
                cur_bl="blocking", sg_cfg=sg, allow_demote=False,
            ),
            ("reject", 55, "signal_gate_rejected_low_signal"),
        )
        self.assertEqual(
            verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": 69, "harm_class": "ux"},
                cur_bl="non_blocking", sg_cfg=sg, allow_demote=True,
            ),
            ("reject", 69, "signal_gate_rejected_low_signal"),
        )
        self.assertEqual(
            verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": 35, "harm_class": "functional"},
                cur_bl="blocking", sg_cfg=sg, allow_demote=False,
            ),
            ("reject", 35, "signal_gate_rejected_low_signal"),
        )

        # Default allow_demote=False forbids verifier solo blocking->non_blocking demotion
        self.assertEqual(
            verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": 70, "harm_class": "functional"},
                cur_bl="blocking", sg_cfg=sg, allow_demote=False,
            ),
            ("veto", 70, "signal_gate_veto_demote_disabled"),
        )
        self.assertEqual(
            verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": 84, "harm_class": "ux"},
                cur_bl="blocking", sg_cfg=sg, allow_demote=False,
            ),
            ("veto", 84, "signal_gate_veto_demote_disabled"),
        )

        # Opt-in allow_demote=True allows 70..84 blocking->non_blocking demotion for non-HIGH_HARM
        self.assertEqual(
            verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": 70, "harm_class": "functional"},
                cur_bl="blocking", sg_cfg=sg, allow_demote=True,
            )[:2],
            ("demote", 70),
        )
        self.assertEqual(
            verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": 84, "harm_class": "ux"},
                cur_bl="blocking", sg_cfg=sg, allow_demote=True,
            )[:2],
            ("demote", 84),
        )
        # Never upgrades non_blocking
        self.assertEqual(
            verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": 95, "harm_class": "functional"},
                cur_bl="non_blocking", sg_cfg=sg, allow_demote=True,
            )[:2],
            ("noop", 95),
        )
        self.assertEqual(
            verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": 85, "harm_class": "functional"},
                cur_bl="blocking", sg_cfg=sg, allow_demote=True,
            )[:2],
            ("noop", 85),
        )

        # HIGH_HARM_CLASSES asymmetric safety net even with allow_demote=True
        for harm in ("security_privacy", "data_loss_or_duplicate", "unrecoverable_state"):
            self.assertEqual(
                verifier._evaluate_signal_gate(
                    {"confirmed": True, "signal_score": 50, "harm_class": harm},
                    cur_bl="blocking", sg_cfg=sg, allow_demote=True,
                )[:2],
                ("veto", 50),
            )
            self.assertEqual(
                verifier._evaluate_signal_gate(
                    {"confirmed": True, "signal_score": 78, "harm_class": harm},
                    cur_bl="blocking", sg_cfg=sg, allow_demote=True,
                )[:2],
                ("veto", 78),
            )
            self.assertEqual(
                verifier._evaluate_signal_gate(
                    {"confirmed": True, "signal_score": 50, "harm_class": harm},
                    cur_bl="non_blocking", sg_cfg=sg, allow_demote=True,
                )[:2],
                ("veto", 50),
            )

        # Fail-closed on missing / non-int / bool / out-of-range signal_score
        for bad in (None, True, False, "75", 75.5, -1, 101):
            action, score, _ = verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": bad, "harm_class": "functional"},
                cur_bl="blocking", sg_cfg=sg, allow_demote=True,
            )
            self.assertEqual((action, score), ("noop", None), f"bad={bad!r}")

        # Missing/unknown harm_class fails closed (never silently rejected or demoted)
        self.assertEqual(
            verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": 55},
                cur_bl="blocking", sg_cfg=sg, allow_demote=False,
            ),
            ("veto", 55, "signal_gate_missing_harm_class"),
        )
        self.assertEqual(
            verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": 60, "harm_class": ""},
                cur_bl="non_blocking", sg_cfg=sg, allow_demote=True,
            ),
            ("veto", 60, "signal_gate_missing_harm_class"),
        )
        self.assertEqual(
            verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": 84},
                cur_bl="blocking", sg_cfg=sg, allow_demote=True,
            ),
            ("veto", 84, "signal_gate_missing_harm_class"),
        )
        self.assertEqual(
            verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": 84, "harm_class": "unknown"},
                cur_bl="non_blocking", sg_cfg=sg, allow_demote=True,
            ),
            ("noop", 84, "signal_gate_missing_harm_class"),
        )

        # Disabled gate does nothing
        self.assertEqual(
            verifier._evaluate_signal_gate(
                {"confirmed": True, "signal_score": 20, "harm_class": "functional"},
                cur_bl="blocking",
                sg_cfg={"enabled": False, "reject_below": 70, "blocking_min": 85},
                allow_demote=True,
            )[:2],
            ("noop", 20),
        )

    def test_security_exception_requires_all_evidence_and_bounded_score(self):
        fields = dict(occurrence_likelihood="rare", impact_level="limited",
                      recoverability="easy", exploitability="ruled_out")
        verdict = dict(confirmed=True, signal_score=75, harm_class="security_privacy",
                       demote_to="non_blocking", demote_category="rare_recoverable_edge",
                       demote_evidence="settings.ts:18", demote_reason="제한된 로컬 설정",
                       boundary_violation=False, core_path_failure=False, unverified_assumptions=[],
                       assessment_evidence={k: f"settings.ts:18 {k}" for k in fields}, **fields)

        def action(v, *, allow_demote=True):
            return verifier._evaluate_signal_gate(
                v, cur_bl="blocking", sg_cfg=self.policy["signal_gate"], allow_demote=allow_demote
            )[0]

        # Default allow_verifier_demote=False vetoes rare_recoverable_edge demotion too
        self.assertEqual(action(verdict, allow_demote=False), "veto")
        self.assertEqual(action(verdict, allow_demote=True), "demote")
        for key in verdict:
            with self.subTest(omitted=key):
                self.assertNotEqual(action({k: v for k, v in verdict.items() if k != key}), "demote")
        for override in (dict(exploitability="unverified"), dict(exploitability="easy"),
                         dict(boundary_violation=True), dict(core_path_failure=True),
                         dict(assessment_evidence={}), dict(unverified_assumptions=["server"]),
                         dict(harm_class="unrecoverable_state"), dict(harm_class="data_loss_or_duplicate"),
                         dict(signal_score=69), dict(signal_score=85)):
            self.assertNotEqual(action({**verdict, **override}), "demote")

    def test_signal_gate_settings_control_prompt_and_low_signal_rejection(self):
        base_tokens = {
            "REPO": "team/app", "PR": 37, "HEAD": "abc123", "MERGE_BASE": "base123",
            "FILE": "a.py", "LINE": "10", "BLOCKING_LEVEL": "blocking",
            "EVIDENCE_LEVEL": "code_verified", "UNVERIFIED_ASSUMPTIONS": "[]",
            "EXIT_CRITERIA": "fix it", "REGRESSION_RISK": "",
            "TITLE": "설정 반영", "PROBLEM": "p", "FIX": "f", "DIFF": "+x",
            "FILES": "- a.py", "PRIOR_FINDINGS": "(없음)", "AUTHOR_NOTES": "(없음)",
        }

        pol_disabled = copy.deepcopy(self.policy)
        pol_disabled["signal_gate"] = {"enabled": False, "reject_below": 70, "blocking_min": 85}
        pol_rb60 = copy.deepcopy(self.policy)
        pol_rb60["signal_gate"] = {"enabled": True, "reject_below": 60, "blocking_min": 80}
        pol_rb0 = copy.deepcopy(self.policy)
        pol_rb0["signal_gate"] = {"enabled": True, "reject_below": 0, "blocking_min": 85}
        pol_eq = copy.deepcopy(self.policy)
        pol_eq["signal_gate"] = {"enabled": True, "reject_below": 70, "blocking_min": 70}
        pol_max = copy.deepcopy(self.policy)
        pol_max["signal_gate"] = {"enabled": True, "reject_below": 100, "blocking_min": 100}

        p_disabled = guidelines.assemble_verify_prompt(pol_disabled, tokens=base_tokens)["prompt"]
        p_rb60 = guidelines.assemble_verify_prompt(pol_rb60, tokens=base_tokens)["prompt"]
        p_rb0 = guidelines.assemble_verify_prompt(pol_rb0, tokens=base_tokens)["prompt"]
        p_eq = guidelines.assemble_verify_prompt(pol_eq, tokens=base_tokens)["prompt"]
        p_max = guidelines.assemble_verify_prompt(pol_max, tokens=base_tokens)["prompt"]

        for rendered in (p_disabled, p_rb60, p_rb0, p_eq, p_max):
            self.assertNotIn("이 구간은 `confirmed: false`로 기각한다", rendered)
            self.assertEqual(guidelines._PLACEHOLDER_RE.findall(rendered), [])

        self.assertIn("비활성 (`signal_gate.enabled: false`)", p_disabled)
        self.assertIn("활성 (`reject_below: 60`, `blocking_min: 80`)", p_rb60)
        self.assertIn("`0–59`점 저실익 기각 대상", p_rb60)
        self.assertIn("`60–79`점 경계선 참고", p_rb60)
        self.assertIn("`80–100`점 차단 확정 유지", p_rb60)
        self.assertIn("저실익 점수 기각 없음(`reject_below: 0`)", p_rb0)
        self.assertNotIn("0–-1", p_rb0)
        self.assertIn("`0–69`점 저실익 기각 대상", p_eq)
        self.assertIn("`70–100`점 차단 확정 유지", p_eq)
        self.assertNotIn("70–69", p_eq)
        self.assertIn("`100`점 차단 확정 유지", p_max)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            config.CFG, {"db_path": os.path.join(tmp, "test.sqlite"), "allow_verifier_demote": False}
        ):
            db.init()
            with db.connect() as c:
                cid = db.upsert_card(c, "o/r#37", "review", "o/r", 37, "verifying", "abc", "main", payload={})
                card = {"id": cid, "key": "o/r#37"}

                def run_one(fp, verdict, gp):
                    db.upsert_finding(c, cid, "o/r", 37, "abc", fp, fp, "{}", "app.py", 10,
                                      "high", "high", "pending_verify", blocking_level="blocking")
                    f = c.execute("SELECT * FROM findings WHERE fp=?", (fp,)).fetchone()
                    item = dict(finding=f, detail={}, engine="claude", opts={}, blocking_level="blocking")
                    verifier._apply_verify_result(c, card, item, verdict, 0.2, hybrid=True,
                                                  done_count=1, total=1, item_durs=[], gpolicy=gp)
                    return c.execute("SELECT status, blocking_level, body FROM findings WHERE fp=?", (fp,)).fetchone()

                # enabled=False keeps confirmed+blocking even at score=65
                r_off = run_one("off-65", dict(confirmed=True, harm_class="functional", signal_score=65), pol_disabled)
                self.assertEqual((r_off["status"], r_off["blocking_level"]), ("confirmed", "blocking"))

                # reject_below=60 keeps score=65 (blocking under allow_verifier_demote=False) and rejects score=55/35
                r_65 = run_one("rb60-65", dict(confirmed=True, harm_class="functional", signal_score=65), pol_rb60)
                self.assertEqual((r_65["status"], r_65["blocking_level"]), ("confirmed", "blocking"))

                for fp, sc in (("rb60-55", 55), ("rb60-35", 35)):
                    r_low = run_one(fp, dict(confirmed=True, harm_class="functional", signal_score=sc), pol_rb60)
                    self.assertEqual(r_low["status"], "rejected", fp)
                    self.assertEqual(json.loads(r_low["body"]).get("rejected_reason"), "signal_gate_rejected_low_signal", fp)

                # reject_below=0 never low-signal-rejects even at score=0
                r_zero = run_one("rb0-0", dict(confirmed=True, harm_class="functional", signal_score=0), pol_rb0)
                self.assertEqual((r_zero["status"], r_zero["blocking_level"]), ("confirmed", "blocking"))

    def test_low_signal_rejection_preserves_protected_and_posted_lgtm_blockers(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            config.CFG,
            {"db_path": os.path.join(tmp, "test.sqlite"), "reviews_dir": os.path.join(tmp, "reviews"),
             "allow_verifier_demote": False},
        ):
            db.init()
            repo, pr, head = "o/r", 37, "f" * 40
            pr_info = {"headRefOid": head}
            repo_policy = {"no_finding_terminal": "lgtm"}
            cases = [
                ("high-harm-60", "", dict(confirmed=True, harm_class="data_loss_or_duplicate", signal_score=60),
                 "confirmed", ["open_blocking"], "commented", None),
                ("missing-harm-60", "", dict(confirmed=True, signal_score=60),
                 "confirmed", ["open_blocking"], "commented", None),
                ("my-posted-60", "https://github.com/o/r/pull/37#issuecomment-1",
                 dict(confirmed=True, harm_class="functional", signal_score=60),
                 "confirmed", ["open_blocking"], "commented", None),
                ("foreign-exists-60", "exists",
                 dict(confirmed=True, harm_class="functional", signal_score=60),
                 "confirmed", ["foreign_blocking_open"], "commented", None),
                ("dryrun-low-60", "DRYRUN",
                 dict(confirmed=True, harm_class="functional", signal_score=60),
                 "rejected", [], "lgtm", "signal_gate_rejected_low_signal"),
                ("silent-low-60", "SILENT",
                 dict(confirmed=True, harm_class="functional", signal_score=60),
                 "rejected", [], "lgtm", "signal_gate_rejected_low_signal"),
                ("normal-low-60", "", dict(confirmed=True, harm_class="functional", signal_score=60),
                 "rejected", [], "lgtm", "signal_gate_rejected_low_signal"),
                ("true-fp-high-harm", "", dict(confirmed=False, harm_class="data_loss_or_duplicate", signal_score=20),
                 "rejected", [], "lgtm", None),
                ("true-fp-score-60", "", dict(confirmed=False, harm_class="functional", signal_score=60),
                 "rejected", [], "lgtm", None),
            ]
            for fp, cid_val, verdict, exp_status, exp_blockers, exp_terminal, exp_reason in cases:
                with self.subTest(case=fp), db.connect() as c:
                    c.execute("DELETE FROM findings")
                    c.execute("DELETE FROM cards")
                    c.execute("DELETE FROM events")
                    key = keys.review_key(repo, pr, f"{head[:8]}-{fp}")
                    card_id = db.upsert_card(
                        c, key, "review", repo, pr, "verifying", head, "main",
                        payload={"review_pipeline": "hybrid"},
                    )
                    db.upsert_finding(c, card_id, repo, pr, head, fp, fp, "{}", "app.py", 10,
                                      "high", "high", "pending_verify", blocking_level="blocking")
                    if cid_val:
                        c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (cid_val, fp))
                    card = c.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
                    f = c.execute("SELECT * FROM findings WHERE fp=?", (fp,)).fetchone()
                    verifier._apply_verify_result(
                        c, card, dict(finding=f, detail={}, engine="claude", opts={}, blocking_level="blocking"),
                        verdict, 0.2, hybrid=True, done_count=1, total=1, item_durs=[], gpolicy=self.policy,
                    )
                    row = c.execute("SELECT status, blocking_level, body FROM findings WHERE fp=?", (fp,)).fetchone()
                    self.assertEqual(row["status"], exp_status)
                    self.assertEqual(row["blocking_level"], "blocking")
                    self.assertEqual(json.loads(row["body"]).get("rejected_reason"), exp_reason)
                    self.assertEqual(db.lgtm_blockers(c, card), exp_blockers)

                    commenter._hybrid_terminal(c, card, repo_policy, blocking_posted=False, pr_info=pr_info)
                    final_card = c.execute("SELECT status FROM cards WHERE id=?", (card_id,)).fetchone()
                    self.assertEqual(final_card["status"], exp_terminal)

                    ver_ev = json.loads(c.execute(
                        "SELECT detail FROM events WHERE key=? AND type='finding_verified'", (key,),
                    ).fetchone()["detail"])
                    self.assertEqual(ver_ev["confirmed"], exp_status == "confirmed")
                    self.assertEqual(ver_ev["raw_confirmed"], verdict["confirmed"])

    def test_default_allow_verifier_demote_false_and_low_signal_gate(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            config.CFG, {"db_path": os.path.join(tmp, "test.sqlite"), "allow_verifier_demote": False}
        ):
            db.init()
            with db.connect() as c:
                cid = db.upsert_card(c, "o/r#37", "review", "o/r", 37, "verifying", "abc", "main", payload={})
                card = {"id": cid, "key": "o/r#37"}

                # Borderline / unlabelled blocking findings stay confirmed + blocking under default allow_verifier_demote=False
                cases = [
                    ("func-80", dict(confirmed=True, harm_class="functional", signal_score=80)),
                    ("no-harm-84", dict(confirmed=True, signal_score=84)),
                    ("ux-75", dict(confirmed=True, harm_class="ux", signal_score=75)),
                ]
                for fp, verdict in cases:
                    db.upsert_finding(c, cid, "o/r", 37, "abc", fp, fp, "{}", "app.py", 10,
                                      "high", "high", "pending_verify", blocking_level="blocking")
                    f = c.execute("SELECT * FROM findings WHERE fp=?", (fp,)).fetchone()
                    item = dict(finding=f, detail={}, engine="claude", opts={}, blocking_level="blocking")
                    verifier._apply_verify_result(c, card, item, verdict, 0.2, hybrid=True,
                                                  done_count=1, total=1, item_durs=[], gpolicy=self.policy)
                    row = c.execute("SELECT status, blocking_level FROM findings WHERE fp=?", (fp,)).fetchone()
                    self.assertEqual(tuple(row), ("confirmed", "blocking"), fp)

                # Separate low-signal gate rejection (confirmed=True, score<70) vs real FP (confirmed=False)
                for fp, verdict, expect_reason in (
                    ("reject-low-55", dict(confirmed=True, harm_class="functional", signal_score=55), "signal_gate_rejected_low_signal"),
                    ("reject-fp-30", dict(confirmed=False, harm_class="functional", signal_score=30), None),
                    ("reject-sec-30", dict(confirmed=False, harm_class="security_privacy", signal_score=30), None),
                ):
                    db.upsert_finding(c, cid, "o/r", 37, "abc", fp, fp, "{}", "app.py", 12,
                                      "medium", "high", "pending_verify", blocking_level="blocking")
                    f = c.execute("SELECT * FROM findings WHERE fp=?", (fp,)).fetchone()
                    item = dict(finding=f, detail={}, engine="claude", opts={}, blocking_level="blocking")
                    verifier._apply_verify_result(c, card, item, verdict, 0.2, hybrid=True,
                                                  done_count=1, total=1, item_durs=[], gpolicy=self.policy)
                    row = c.execute("SELECT status, body FROM findings WHERE fp=?", (fp,)).fetchone()
                    self.assertEqual(row["status"], "rejected", fp)
                    self.assertEqual(json.loads(row["body"]).get("rejected_reason"), expect_reason, fp)

            # Even with allow_verifier_demote=True, low-signal (<70) valid non-HIGH_HARM is rejected, not R6b-demoted
            with mock.patch.dict(config.CFG, {"allow_verifier_demote": True}), db.connect() as c:
                cid = c.execute("SELECT id FROM cards WHERE key='o/r#37'").fetchone()["id"]
                card = {"id": cid, "key": "o/r#37"}
                fp = "low-signal-skips-r6b"
                db.upsert_finding(c, cid, "o/r", 37, "abc", fp, fp, "{}", "app.py", 15,
                                  "high", "high", "pending_verify", blocking_level="blocking")
                f = c.execute("SELECT * FROM findings WHERE fp=?", (fp,)).fetchone()
                item = dict(finding=f, detail={}, engine="claude", opts={}, blocking_level="blocking")
                verdict = dict(
                    confirmed=True, harm_class="functional", signal_score=60,
                    demote_to="non_blocking", demote_category="base_unexpanded",
                    demote_evidence="app.py:15", reason="저실익",
                )
                verifier._apply_verify_result(c, card, item, verdict, 0.2, hybrid=True,
                                              done_count=1, total=1, item_durs=[], gpolicy=self.policy)
                row = c.execute("SELECT status, blocking_level, body FROM findings WHERE fp=?", (fp,)).fetchone()
                self.assertEqual(row["status"], "rejected")
                self.assertEqual(row["blocking_level"], "blocking")
                self.assertEqual(json.loads(row["body"]).get("rejected_reason"), "signal_gate_rejected_low_signal")

    def test_non_blocking_cap_only_suppresses_unposted_rows(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            config.CFG, {"db_path": os.path.join(tmp, "test.sqlite")}
        ):
            db.init()
            with db.connect() as c:
                cid = db.upsert_card(c, "o/r#1", "review", "o/r", 1, "verifying", "abc", "main", payload={})
                card = {"id": cid, "key": "o/r#1"}
                for i, comment_id in enumerate(("https://example.org/1", "posted", "APPROVED", "123", "exists", "DRYRUN", "SILENT", "")):
                    fp = f"case-{i}"
                    db.upsert_finding(c, cid, "o/r", 1, "abc", fp, fp, "{}", "test.py", i + 1,
                                      "medium", "high", "confirmed", blocking_level="non_blocking")
                    c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (comment_id, fp))
                policy = {"budgets": {"max_non_blocking_findings": 0}}
                dropped = verifier._enforce_post_verify_non_blocking_cap(c, card, policy)
                self.assertCountEqual(dropped, ["case-5", "case-6", "case-7"])
                self.assertEqual(verifier._enforce_post_verify_non_blocking_cap(c, card, policy), [])

    def test_cap_prioritizes_high_harm_then_unclassified_demotions(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            config.CFG, {"db_path": os.path.join(tmp, "test.sqlite")}
        ):
            db.init()
            with db.connect() as c:
                cid = db.upsert_card(c, "o/r#1", "review", "o/r", 1, "verifying", "abc", "main", payload={})
                card = {"id": cid, "key": "o/r#1"}
                for harm, score in (("functional", 90), ("unknown", 55), ("security_privacy", 50)):
                    body = json.dumps(dict(harm_class=harm, signal_score=score, demoted_from="blocking"))
                    db.upsert_finding(c, cid, "o/r", 1, "abc", harm, harm, body, "test.py", 2,
                                      "high", "high", "confirmed", blocking_level="non_blocking")
                for cap, dropped in ((2, "functional"), (1, "unknown")):
                    policy = {"budgets": {"max_non_blocking_findings": cap}}
                    self.assertEqual(verifier._enforce_post_verify_non_blocking_cap(c, card, policy), [dropped])

    def test_score_alone_cannot_close_or_demote_posted_blockers(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            config.CFG, {"db_path": os.path.join(tmp, "test.sqlite"), "allow_verifier_demote": True}
        ):
            db.init()
            with db.connect() as c:
                cid = db.upsert_card(c, "o/r#1", "review", "o/r", 1, "verifying", "abc", "main", payload={})
                card = {"id": cid, "key": "o/r#1"}
                for cid_val in ("posted", "exists"):
                    for score in (55, 78):
                        fp = f"{cid_val}-{score}"
                        db.upsert_finding(c, cid, "o/r", 1, "abc", fp, fp, "{}", "test.py", 2,
                                          "high", "high", "pending_verify", blocking_level="blocking")
                        c.execute("UPDATE findings SET comment_id=? WHERE fp=?", (cid_val, fp))
                        f = db.findings_for_card(c, cid, status="pending_verify")[0]
                        item = dict(finding=f, detail={}, engine="claude", opts={}, blocking_level="blocking")
                        verdict = dict(confirmed=True, harm_class="functional", signal_score=score)
                        verifier._apply_verify_result(c, card, item, verdict, 0.2, hybrid=True,
                                                      done_count=1, total=1, item_durs=[], gpolicy=self.policy)
                        row = c.execute("SELECT status, blocking_level FROM findings WHERE fp=?", (fp,)).fetchone()
                        self.assertEqual(tuple(row), ("confirmed", "blocking"), fp)

    def test_opt_in_demotions_keep_verifier_text_private(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            config.CFG, {"db_path": os.path.join(tmp, "test.sqlite"), "allow_verifier_demote": True}
        ):
            db.init()
            with db.connect() as c:
                cid = db.upsert_card(c, "o/r#1", "review", "o/r", 1, "verifying", "abc", "main", payload={})
                card = {"id": cid, "key": "o/r#1"}
                for score in (78, 92):
                    fp = f"case-{score}"
                    db.upsert_finding(c, cid, "o/r", 1, "abc", fp, fp, "{}", "test.py", 2,
                                      "medium", "high", "pending_verify", blocking_level="blocking")
                    f = db.findings_for_card(c, cid, status="pending_verify")[0]
                    item = dict(finding=f, detail={}, engine="claude", opts={}, blocking_level="blocking")
                    verdict = dict(confirmed=True, harm_class="functional", signal_score=score,
                                   demote_to="non_blocking", demote_category="base_unexpanded",
                                   demote_evidence="src/caller.py:7 signal_score 내부 판정", reason="signal_score 내부 판정")
                    if score == 92:
                        verdict["demote_reason"] = "signal_score 92점"
                    verifier._apply_verify_result(c, card, item, verdict, 0.2, hybrid=True,
                                                  done_count=1, total=1, item_durs=[], gpolicy=self.policy)
                    row = c.execute("SELECT * FROM findings WHERE fp=?", (fp,)).fetchone()
                    self.assertEqual(row["blocking_level"], "non_blocking")
                    # N5: valid R6b category takes precedence over signal_gate low_practical_impact demotion
                    self.assertEqual(json.loads(row["body"])["demote_category"], "base_unexpanded")
                    dem_evs = [
                        json.loads(e["detail"])
                        for e in c.execute(
                            "SELECT detail FROM events WHERE key=? AND type='finding_verifier_demoted'",
                            (card["key"],),
                        ).fetchall()
                        if json.loads(e["detail"]).get("fp") == fp
                    ]
                    self.assertEqual([e["rule"] for e in dem_evs], ["R6b_verifier_demoted"])
                    rendered = commenter._hybrid_non_blocking_item(row, "o/r", "abc")
                    self.assertNotIn("signal_score", rendered)
                    self.assertNotIn("내부 판정", rendered)
                    self.assertIn("src/caller.py:7", rendered)

    def test_verifier_end_to_end_signal_gate_cap_and_comment_hides_score(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_db = config.CFG.get("db_path")
            old_reviews = config.CFG.get("reviews_dir")
            old_demote = config.CFG.get("allow_verifier_demote")
            old_conc = config.CFG.get("verify_concurrency")
            config.CFG["db_path"] = os.path.join(tmp, "test.sqlite")
            config.CFG["reviews_dir"] = os.path.join(tmp, "reviews")
            config.CFG["allow_verifier_demote"] = True
            config.CFG["verify_concurrency"] = 1
            try:
                db.init()
                repo, pr, head = "team/app", 101, "abcdef1234567890"
                key = keys.review_key(repo, pr, head)
                payload = {
                    "title": "fix: 자동 재전송 유실 수정",
                    "author": "dev",
                    "review_pipeline": "hybrid",
                    "review_mode": "single",
                    "single_model_tier": "deep",
                }
                with db.connect() as c:
                    cid = db.upsert_card(c, key, "review", repo, pr, "verifying", head, "main", payload=payload)
                    c.execute("UPDATE cards SET engine='claude' WHERE id=?", (cid,))

                    def add_finding(rule, file, line, severity, blocking_level, title):
                        fp = keys.finding_fp(repo, pr, file, line, rule)
                        body = json.dumps({
                            "rule": rule, "problem": f"{title} 문제", "fix": "수정 제안",
                            "evidence": "code()", "blocking_level": blocking_level,
                            "evidence_level": "code_verified", "unverified_assumptions": [],
                            "exit_criteria": "조건 해소",
                        }, ensure_ascii=False)
                        db.upsert_finding(
                            c, cid, repo, pr, head, fp, title, body, file, line,
                            severity, "high", "pending_verify", blocking_level=blocking_level,
                        )
                        return fp

                    fp_sec = add_finding("pat-leak", "ci.yml", "10", "high", "blocking", "PAT 권한 확대")
                    fp_low = add_finding("micro-edge", "chat.ts", "20", "medium", "blocking", "3중 조건 현미경 엣지")
                    fp_demote_hi = add_finding("ux-dup", "report.tsx", "30", "high", "blocking", "오류 제보 중복")
                    fp_demote_lo = add_finding("ux-minor", "modal.tsx", "40", "medium", "blocking", "모달 경계 지연")

                seen_prompts = []

                def fake_run_json(prompt, **_kwargs):
                    seen_prompts.append(prompt)
                    target_sec = prompt.split("## 검증 대상 Finding", 1)[1]
                    if "PAT 권한 확대" in target_sec:
                        return {"confirmed": True, "signal_score": 65, "harm_class": "security_privacy", "reason": "보안 경로"}
                    if "3중 조건 현미경 엣지" in target_sec:
                        return {"confirmed": True, "signal_score": 55, "harm_class": "functional", "reason": "현미경 엣지"}
                    if "오류 제보 중복" in target_sec:
                        return {
                            "confirmed": True, "signal_score": 78, "harm_class": "ux",
                            "demote_to": "non_blocking", "demote_category": "invalid_cat",
                            "demote_evidence": "report.tsx:30",
                            "reason": "signal_score 78점 — 경미 UX 중복",
                        }
                    if "모달 경계 지연" in target_sec:
                        return {"confirmed": True, "signal_score": 72, "harm_class": "functional", "reason": "경미 지연"}
                    raise AssertionError(f"unexpected prompt: {target_sec[:120]}")

                sample_diff = (
                    "diff --git a/ci.yml b/ci.yml\n--- a/ci.yml\n+++ b/ci.yml\n@@ -1 +1 @@\n+x\n"
                    "diff --git a/chat.ts b/chat.ts\n--- a/chat.ts\n+++ b/chat.ts\n@@ -1 +1 @@\n+x\n"
                    "diff --git a/report.tsx b/report.tsx\n--- a/report.tsx\n+++ b/report.tsx\n@@ -1 +1 @@\n+x\n"
                    "diff --git a/modal.tsx b/modal.tsx\n--- a/modal.tsx\n+++ b/modal.tsx\n@@ -1 +1 @@\n+x\n"
                )
                with (
                    mock.patch.object(prdiff, "fetch", return_value=sample_diff),
                    mock.patch.object(worktree, "make_worktree", return_value=tmp),
                    mock.patch.object(worktree, "remove_worktree"),
                    mock.patch.object(worktree, "local_file_diff", return_value=None),
                    mock.patch.object(verifier.ghclient, "pr_author_identity", return_value={"login": "dev", "assignees": ["dev"]}),
                    mock.patch.object(verifier.ghclient, "collect_author_replies", return_value=[]),
                    mock.patch.object(verifier.engines, "single_engine_spec", return_value=("claude", {"model": "claude-opus-5-5", "effort": "high"})),
                    mock.patch.object(verifier.engines, "availability", return_value={"claude": {"installed": True, "logged_in": True, "ready": True}}),
                    mock.patch.object(verifier.engines, "run_json", side_effect=fake_run_json),
                    mock.patch.object(verifier.ghclient, "list_review_comments_strict", return_value=[]) as comments,
                    mock.patch.object(review_store, "attempt_guidelines", return_value=self.policy),
                ):
                    with db.connect() as c:
                        card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
                        verifier.process(c, card)

                comments.assert_called_once_with(repo, pr)
                # PR_TITLE was injected into every verifier prompt
                self.assertEqual(len(seen_prompts), 4)
                for p in seen_prompts:
                    self.assertIn("PR 제목: fix: 자동 재전송 유실 수정", p)

                with db.connect() as c:
                    card = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
                    self.assertEqual(card["status"], "commenting")
                    # The commenter decides the budget after matching existing markers.
                    fresh = db.postable_findings_for_card(c, cid)
                    self.assertEqual(len(fresh), 3)
                    verifier._enforce_post_verify_non_blocking_cap(c, card, self.policy, candidates=fresh)
                    rows = {r["fp"]: r for r in c.execute("SELECT * FROM findings WHERE card_id=?", (cid,)).fetchall()}

                    # 1) HIGH_HARM vetoed -> stays confirmed + blocking
                    self.assertEqual(rows[fp_sec]["status"], "confirmed")
                    self.assertEqual(rows[fp_sec]["blocking_level"], "blocking")
                    self.assertEqual(json.loads(rows[fp_sec]["body"])["signal_score"], 65)

                    # 2) score=55 (<70) -> rejected by signal_gate (raw_confirmed=True, confirmed=False)
                    self.assertEqual(rows[fp_low]["status"], "rejected")
                    self.assertEqual(json.loads(rows[fp_low]["body"])["rejected_reason"], "signal_gate_rejected_low_signal")
                    low_ver = next(
                        json.loads(e["detail"]) for e in c.execute(
                            "SELECT detail FROM events WHERE key=? AND type='finding_verified'", (key,),
                        ).fetchall()
                        if json.loads(e["detail"]).get("fp") == fp_low
                    )
                    self.assertFalse(low_ver["confirmed"])
                    self.assertTrue(low_ver["raw_confirmed"])
                    self.assertEqual(low_ver["signal_gate_action"], "reject")

                    # 3) score=78 (70..84) -> demoted to non_blocking & kept as top-1 non_blocking
                    # M1: fixed Korean demote_reason prevents score leak; raw reason kept in verify_reason
                    self.assertEqual(rows[fp_demote_hi]["status"], "confirmed")
                    self.assertEqual(rows[fp_demote_hi]["blocking_level"], "non_blocking")
                    hi_body = json.loads(rows[fp_demote_hi]["body"])
                    self.assertEqual(hi_body["demote_category"], "low_practical_impact")
                    self.assertEqual(hi_body["demote_reason"], verifier.SIGNAL_GATE_DEMOTE_REASON)
                    self.assertEqual(hi_body["verify_reason"], "signal_score 78점 — 경미 UX 중복")
                    self.assertEqual(hi_body["demoted_from"], "blocking")
                    self.assertEqual(hi_body["signal_score"], 78)

                    # Nit 1: signal_gate demote must not record contradictory veto_rule in finding_verified
                    ver_ev = c.execute(
                        "SELECT detail FROM events WHERE key=? AND type='finding_verified'", (key,),
                    ).fetchall()
                    hi_ver = next(
                        json.loads(e["detail"]) for e in ver_ev if json.loads(e["detail"]).get("fp") == fp_demote_hi
                    )
                    self.assertTrue(hi_ver["demoted"])
                    self.assertEqual(hi_ver["veto_rule"], "")

                    # 4) score=72 (70..84) -> demoted, then suppressed by post-verify non_blocking cap (=1)
                    self.assertEqual(rows[fp_demote_lo]["status"], "rejected")
                    self.assertEqual(json.loads(rows[fp_demote_lo]["body"])["suppressed_reason"], "post_verify_non_blocking_cap")

                    # S1: ledger reports budget-capped finding as recheckable, not false positive
                    ledger_by_rule = {e["rule"]: e["state"] for e in ledger.rows(c, repo, pr)}
                    self.assertEqual(ledger_by_rule["ux-minor"], "예산 초과로 미게시(재확인 필요)")
                    self.assertEqual(ledger_by_rule["micro-edge"], "실무 영향이 낮아 미게시")

                    # GitHub comment hides numeric signal_score even when verifier reason mentions score (M1)
                    confirmed_rows = [rows[fp_sec], rows[fp_demote_hi]]
                    rendered = commenter.render_hybrid_bundle(
                        "dev", confirmed_rows, repo=repo, head_sha=head, meta=payload, gpolicy=self.policy,
                    )
                    self.assertIn("PAT 권한 확대", rendered)
                    self.assertIn("오류 제보 중복", rendered)
                    self.assertNotIn("low_practical_impact", rendered)
                    self.assertIn(verifier.SIGNAL_GATE_DEMOTE_REASON, rendered)
                    self.assertNotIn("signal_score", rendered)
                    self.assertNotIn("78점", rendered)
                    self.assertNotIn("78", rendered.replace(head, ""))  # Ignore numeric substrings in commit links.

                    # Re-validating finding with different signal_score must preserve closed author decision
                    c.execute(
                        "UPDATE findings SET status='dismissed', decision_evidence='의도됨' WHERE id=?",
                        (rows[fp_demote_hi]["id"],),
                    )
                    updated_body = dict(hi_body)
                    updated_body["signal_score"] = 81
                    res_reval = db.revalidate_finding(
                        c, cid, repo, pr, head, fp_demote_hi, "오류 제보 중복",
                        json.dumps(updated_body, ensure_ascii=False), "report.tsx", "30",
                        "high", "high", blocking_level="non_blocking",
                    )
                    self.assertEqual(res_reval, "sticky")
                    recheck = c.execute("SELECT status FROM findings WHERE fp=?", (fp_demote_hi,)).fetchone()
                    self.assertEqual(recheck["status"], "dismissed")
            finally:
                config.CFG["db_path"] = old_db
                config.CFG["reviews_dir"] = old_reviews
                if old_demote is None:
                    config.CFG.pop("allow_verifier_demote", None)
                else:
                    config.CFG["allow_verifier_demote"] = old_demote
                if old_conc is None:
                    config.CFG.pop("verify_concurrency", None)
                else:
                    config.CFG["verify_concurrency"] = old_conc


    def test_handler_blocking_exempt_from_max_findings_and_non_blocking_prioritizes_risk_files(self):
        """Blocking candidates bypass pre-verify max_findings=4; non_blocking keeps cap=4 & risk_files priority."""
        files = ["a.ts", "b.ts", "c.ts", "d.ts", "z_auth.ts"]
        raw_diff = "".join(
            f"diff --git a/src/{name} b/src/{name}\n--- a/src/{name}\n+++ b/src/{name}\n@@ -1,2 +1,3 @@\n+const x = 1;\n"
            for name in files
        )
        plan = {
            "repo": "team/app", "pr_number": 999, "head_sha": "a" * 40,
            "tier": "standard", "is_followup_turn": False, "converge_deep": False,
            "reviewers": [{"slot": "primary"}], "approval_state": {},
            "meta": {"title": "feat: mixed", "risk_files": ["src/z_auth.ts"]},
        }
        blocking_cands = [
            {
                "file": f"src/{name}", "line": "1", "rule": f"bug-{name}",
                "blocking_level": "blocking", "severity": "high", "confidence": "high",
                "evidence_level": "code_verified", "unverified_assumptions": [],
                "exit_criteria": "fix", "title": f"bug in {name}",
                "evidence": "const x = 1;", "problem": "p", "fix": "f",
            }
            for name in files
        ]
        nb_extra = [
            {
                "file": f"src/{name}", "line": "2", "rule": f"nb-{name}",
                "blocking_level": "non_blocking", "severity": "high", "confidence": "high",
                "evidence_level": "code_verified", "unverified_assumptions": [],
                "exit_criteria": "fix", "title": f"nb in {name}",
                "evidence": "const x = 1;", "problem": "p", "fix": "f",
            }
            for name in ("a.ts", "b.ts")
        ]
        # 5 blocking + 2 non_blocking under max_findings=4 -> all 5 blocking survive, non_blocking capped
        syn_blk = handler.synthesize_review(
            self.policy, plan, {"primary": {"findings": blocking_cands + nb_extra}},
            raw_diff=raw_diff, defer_non_blocking_cap=True,
        )
        self.assertEqual(len(syn_blk["findings"]), 5)
        self.assertTrue(all(f["blocking_level"] == "blocking" for f in syn_blk["findings"]))
        self.assertEqual(syn_blk["findings"][0]["file"], "src/z_auth.ts")
        self.assertEqual([r["reason"] for r in syn_blk["rejected"]], ["max_findings_cap", "max_findings_cap"])

        # 5 non_blocking under max_findings=4 -> capped to 4 with risk_files prioritized
        nb_cands = [{**c, "blocking_level": "non_blocking", "rule": f"nb-{i}"} for i, c in enumerate(blocking_cands)]
        syn_nb = handler.synthesize_review(
            self.policy, plan, {"primary": {"findings": nb_cands}},
            raw_diff=raw_diff, defer_non_blocking_cap=True,
        )
        self.assertEqual(len(syn_nb["findings"]), 4)
        self.assertEqual(syn_nb["findings"][0]["file"], "src/z_auth.ts")
        self.assertEqual([r["reason"] for r in syn_nb["rejected"]], ["max_findings_cap"])

        # 2 blocking + 4 non_blocking under max_findings=4 -> 2 blocking + 2 non_blocking (total 4)
        syn_mix = handler.synthesize_review(
            self.policy, plan, {"primary": {"findings": blocking_cands[:2] + nb_cands[:4]}},
            raw_diff=raw_diff, defer_non_blocking_cap=True,
        )
        self.assertEqual(len(syn_mix["findings"]), 4)
        self.assertEqual(sum(1 for f in syn_mix["findings"] if f["blocking_level"] == "blocking"), 2)
        self.assertEqual(sum(1 for f in syn_mix["findings"] if f["blocking_level"] == "non_blocking"), 2)

        # S1: review prompt wording matches blocking exemption from max_findings=4 cap
        assembled = guidelines.assemble_review_prompt(
            self.policy,
            engine="codex",
            pr_types=["logic_state_async"],
            context_tokens={
                "REPO": "o/r", "PR": 37, "TITLE": "feat: gate", "AUTHOR": "dev",
                "HEAD": "abc1234", "DIFF": "+x", "FILES": "a.ts",
                "PRIOR_FINDINGS": "(none)", "AUTHOR_NOTES": "(none)",
            },
        )
        self.assertIn("`blocking`은 빠짐없이 보고", assembled["prompt"])
        self.assertNotIn("상한: 전체 최대 `4`건,", assembled["prompt"])
        self.assertEqual(guidelines._PLACEHOLDER_RE.findall(assembled["prompt"]), [])


if __name__ == "__main__":
    unittest.main()
