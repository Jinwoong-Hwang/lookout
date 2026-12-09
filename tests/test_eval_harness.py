"""Unit tests for Lookout's long-term review quality evaluation harness."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import eval_metrics  # noqa: E402


def _seed_eval_db(db_path: Path) -> None:
    """Create a minimal realistic Lookout SQLite DB for read-only telemetry & dataset mining."""
    c = sqlite3.connect(str(db_path))
    c.executescript(
        """
        CREATE TABLE cards (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          key TEXT UNIQUE NOT NULL,
          kind TEXT NOT NULL,
          repo TEXT NOT NULL,
          pr_number INTEGER NOT NULL,
          head_sha TEXT,
          base_sha TEXT,
          status TEXT NOT NULL,
          blocked INTEGER NOT NULL DEFAULT 0,
          assignee TEXT,
          payload TEXT,
          model TEXT,
          effort TEXT,
          created_at REAL NOT NULL,
          updated_at REAL NOT NULL,
          engine TEXT DEFAULT 'claude'
        );
        CREATE TABLE findings (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          card_id INTEGER NOT NULL,
          repo TEXT NOT NULL,
          pr_number INTEGER NOT NULL,
          head_sha TEXT,
          fp TEXT NOT NULL,
          title TEXT,
          body TEXT,
          file TEXT,
          line TEXT,
          severity TEXT,
          confidence TEXT,
          status TEXT NOT NULL,
          blocking_level TEXT,
          created_at REAL NOT NULL,
          updated_at REAL NOT NULL
        );
        CREATE TABLE pr_finding_reviews (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          finding_id INTEGER NOT NULL,
          repo TEXT NOT NULL,
          pr_number INTEGER NOT NULL,
          head_sha TEXT NOT NULL,
          status TEXT NOT NULL,
          verdict TEXT,
          result_json TEXT,
          created_at REAL NOT NULL,
          updated_at REAL NOT NULL
        );
        CREATE TABLE pr_finding_dispositions (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          finding_id INTEGER NOT NULL,
          repo TEXT NOT NULL,
          pr_number INTEGER NOT NULL,
          head_sha TEXT NOT NULL,
          disposition TEXT NOT NULL,
          created_at REAL NOT NULL
        );
        CREATE TABLE pr_comment_digests (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          repo TEXT NOT NULL,
          pr_number INTEGER NOT NULL,
          head_sha TEXT NOT NULL,
          status TEXT NOT NULL,
          result_json TEXT,
          created_at REAL NOT NULL
        );
        CREATE TABLE review_attempts (
          seq INTEGER PRIMARY KEY AUTOINCREMENT,
          attempt_id TEXT UNIQUE NOT NULL,
          repo TEXT NOT NULL,
          pr_number INTEGER NOT NULL,
          head_sha TEXT NOT NULL,
          status TEXT NOT NULL,
          created_at REAL NOT NULL,
          updated_at REAL NOT NULL
        );
        """
    )
    now = time.time() - 3600

    # PR #101: Recall bug (2 resolved blocking findings)
    c.execute(
        "INSERT INTO cards(key,kind,repo,pr_number,head_sha,base_sha,status,payload,model,engine,created_at,updated_at) "
        "VALUES('k101','review','org/app',101,'aaaa111100','base000001','archived',?, 'gpt-6.2-sol','codex',?,?)",
        (json.dumps({"title": "fix auth guard", "hybrid_tier": "standard"}), now - 600, now - 100),
    )
    cid101 = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    c.execute(
        "INSERT INTO findings(card_id,repo,pr_number,head_sha,fp,title,body,file,line,severity,confidence,status,blocking_level,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            cid101, "org/app", 101, "aaaa111100", "org/app#101:src/auth.ts:null-token",
            "토큰 null 체크 누락", json.dumps({"problem": "세션 만료 시 null 역참조로 크래시"}),
            "src/auth.ts", "42", "high", "high", "resolved", "blocking", now - 500, now - 200,
        ),
    )
    c.execute(
        "INSERT INTO findings(card_id,repo,pr_number,head_sha,fp,title,body,file,line,severity,confidence,status,blocking_level,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            cid101, "org/app", 101, "aaaa111100", "org/app#101:src/auth.ts:retry-loop",
            "401 무한 재시도 루프", json.dumps({"problem": "refresh 실패 시 재요청 루프"}),
            "src/auth.ts", "88", "high", "high", "resolved", "blocking", now - 500, now - 200,
        ),
    )

    # PR #102: Recall-gap (pass_gap likely_missed_blocker)
    c.execute(
        "INSERT INTO cards(key,kind,repo,pr_number,head_sha,base_sha,status,payload,model,engine,created_at,updated_at) "
        "VALUES('k102','review','org/app',102,'bbbb222200','base000002','done',?, 'claude-opus-5-5','claude',?,?)",
        (json.dumps({"title": "feat billing", "hybrid_tier": "deep_single"}), now - 400, now - 50),
    )
    c.execute(
        "INSERT INTO pr_comment_digests(repo,pr_number,head_sha,status,result_json,created_at) VALUES(?,?,?,?,?,?)",
        (
            "org/app", 102, "bbbb222200", "ready",
            json.dumps({
                "groups": [
                    {
                        "title": "중복 결제 트랜잭션 락 누락",
                        "file": "src/billing.ts",
                        "pass_gap_verdict": "likely_missed_blocker",
                        "pass_gap_reason": "동시 요청 시 이중 차감 가능",
                    }
                ],
                "pass_gap": {
                    "recommended_action": "hold_and_recheck",
                    "summary": "이중 차감 락 누락 1건",
                    "verdict_counts": {"likely_missed_blocker": 1, "contract_non_blocking": 2, "already_in_ledger": 1},
                },
            }),
            now - 40,
        ),
    )

    # PR #103: Precision FP / Verifier rejected & dismissed
    c.execute(
        "INSERT INTO cards(key,kind,repo,pr_number,head_sha,base_sha,status,payload,model,engine,created_at,updated_at) "
        "VALUES('k103','review','org/app',103,'cccc333300','base000003','archived',?, 'gpt-6.2-sol','codex',?,?)",
        (json.dumps({"title": "refactor cache", "hybrid_tier": "standard"}), now - 300, now - 30),
    )
    cid103 = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    c.execute(
        "INSERT INTO findings(card_id,repo,pr_number,head_sha,fp,title,body,file,line,severity,confidence,status,blocking_level,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            cid103, "org/app", 103, "cccc333300", "org/app#103:src/cache.ts:false-leak",
            "캐시 메모리 누수 추정", json.dumps({"problem": "LRU 상한이 있으나 오탐"}),
            "src/cache.ts", "15", "medium", "medium", "dismissed", "blocking", now - 250, now - 40,
        ),
    )
    fid103 = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    c.execute(
        "INSERT INTO findings(card_id,repo,pr_number,head_sha,fp,title,body,file,line,severity,confidence,status,blocking_level,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            cid103, "org/app", 103, "cccc333300", "org/app#103:src/cache.ts:rej-1",
            "검증 기각 항목", json.dumps({"problem": "Verifier가 오탐 기각"}),
            "src/cache.ts", "22", "medium", "low", "rejected", "blocking", now - 250, now - 40,
        ),
    )
    c.execute(
        "INSERT INTO pr_finding_reviews(finding_id,repo,pr_number,head_sha,status,verdict,result_json,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (
            fid103, "org/app", 103, "cccc333300", "ready", "downgrade_non_blocking",
            json.dumps({
                "is_foreign": False,
                "evidence_downgraded": True,
                "code_citations": [{"verified": True}, {"verified": True}],
                "rejected_citation_count": 0,
            }),
            now - 35, now - 30,
        ),
    )
    c.execute(
        "INSERT INTO pr_finding_dispositions(finding_id,repo,pr_number,head_sha,disposition,created_at) VALUES(?,?,?,?,?,?)",
        (fid103, "org/app", 103, "cccc333300", "dismiss_false_positive", now - 20),
    )

    # PR #104: Multi-commit convergence (3 distinct heads)
    for i, sha in enumerate(("dddd444401", "dddd444402", "dddd444403")):
        c.execute(
            "INSERT INTO cards(key,kind,repo,pr_number,head_sha,base_sha,status,payload,model,engine,created_at,updated_at) "
            "VALUES(?, 'review','org/app',104,?,'base000004','archived',?, 'gpt-6.2-sol','codex',?,?)",
            (f"k104_{i}", sha, json.dumps({"title": "multi commit pr"}), now - 900 + i * 100, now - 850 + i * 100),
        )
        c.execute(
            "INSERT INTO review_attempts(attempt_id,repo,pr_number,head_sha,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (f"att-104-{i}", "org/app", 104, sha, "completed", now - 900 + i * 100, now - 800 + i * 100),
        )

    # PR #105: Clean LGTM
    c.execute(
        "INSERT INTO cards(key,kind,repo,pr_number,head_sha,base_sha,status,payload,model,engine,created_at,updated_at) "
        "VALUES('k105','review','org/app',105,'eeee555500','base000005','archived',?, 'gpt-6.2-sol','codex',?,?)",
        (json.dumps({"title": "clean style tweak"}), now - 200, now - 10),
    )
    c.execute(
        "INSERT INTO review_attempts(attempt_id,repo,pr_number,head_sha,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
        ("att-105-0", "org/app", 105, "eeee555500", "completed", now - 200, now - 140),
    )
    c.commit()
    c.close()


class EvalHarnessTest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="lookout_eval_test_")
        self.tmp = Path(self._td.name)
        self.db_path = self.tmp / "kanban.sqlite"
        _seed_eval_db(self.db_path)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_telemetry_read_only_and_metrics(self) -> None:
        tel = eval_metrics.compute_live_telemetry(str(self.db_path))
        self.assertEqual(tel["overview"]["unique_prs"], 5)
        self.assertEqual(tel["precision"]["own_blocking_total"], 4)
        self.assertAlmostEqual(tel["precision"]["verifier_rejection_rate"], 0.25)
        self.assertAlmostEqual(tel["precision"]["resolved_rate"], round(2 / 3, 4))
        self.assertAlmostEqual(tel["precision"]["dismissed_rate"], round(1 / 3, 4))
        self.assertAlmostEqual(tel["recall"]["likely_missed_blocker_rate"], 0.25)
        self.assertAlmostEqual(tel["grounding"]["citation_grounding_rate"], 1.0)
        self.assertEqual(tel["grounding"]["evidence_downgraded_count"], 1)
        self.assertEqual(tel["convergence"]["max_rounds"], 3)
        self.assertEqual(tel["convergence"]["completed_attempts"], 4)
        self.assertIsNotNone(tel["convergence"]["p50_duration_sec"])

        md = eval_metrics.format_telemetry_markdown(tel)
        self.assertIn("Lookout 라이브 리뷰 품질 텔레메트리", md)
        self.assertIn("Verifier 사전 기각률", md)

    def test_build_dataset_draft_stratified_and_deduplicated(self) -> None:
        ds = eval_metrics.build_dataset_draft(str(self.db_path), suite_name="unit-v1", per_category=2)
        self.assertEqual(ds["suite_name"], "unit-v1")
        cases = ds["cases"]
        self.assertEqual(len(cases), 5)
        cats = {c["category"] for c in cases}
        self.assertEqual(cats, {"recall_bug", "recall_gap", "precision_fp", "convergence", "clean_lgtm_edge"})
        pr_pairs = [(c["repo"], c["pr_number"]) for c in cases]
        self.assertEqual(len(pr_pairs), len(set(pr_pairs)))

        by_cat = {c["category"]: c for c in cases}
        self.assertEqual(by_cat["recall_bug"]["pr_number"], 101)
        self.assertEqual(by_cat["recall_bug"]["rubric"]["expected_gate"], "block")
        self.assertEqual(len(by_cat["recall_bug"]["rubric"]["must_catch"]), 2)
        self.assertEqual(by_cat["recall_gap"]["pr_number"], 102)
        self.assertEqual(len(by_cat["recall_gap"]["rubric"]["must_catch"]), 1)
        self.assertEqual(by_cat["precision_fp"]["pr_number"], 103)
        self.assertEqual(len(by_cat["precision_fp"]["rubric"]["must_not_block"]), 2)
        self.assertEqual(by_cat["convergence"]["replay_heads"], ["dddd444401", "dddd444403"])
        self.assertEqual(by_cat["clean_lgtm_edge"]["rubric"]["expected_gate"], "pass_or_note")

    def test_score_run_north_star_guardrails_and_blind_unblind_loop(self) -> None:
        ds = eval_metrics.build_dataset_draft(str(self.db_path), suite_name="unit-v1", per_category=2)
        by_cat = {c["category"]: c for c in ds["cases"]}

        # Origin run: catches 1/2 bugs on #101, misses #102, emits FP on #103, emits noisy block on #105
        run_origin = {
            "run_schema_version": "1.0",
            "run_id": "20261209__origin",
            "target_name": "origin",
            "git_ref": "origin/main",
            "git_sha": "111111111111",
            "pipeline": "legacy",
            "engine": "codex",
            "model": "gpt-6.2-sol",
            "suite_name": "unit-v1",
            "cases": [
                {
                    "case_id": by_cat["recall_bug"]["case_id"],
                    "repo": "org/app", "pr_number": 101, "category": "recall_bug",
                    "head_sha": "aaaa111100", "status": "ok", "duration_sec": 120.0, "llm_calls": 3,
                    "actual_gate": "block", "posted_blocking_count": 1, "posted_non_blocking_count": 0, "verifier_rejected_count": 0,
                    "findings": [{
                        "fp": "org/app#101:src/auth.ts:null-token", "title": "토큰 null 체크 누락",
                        "file": "src/auth.ts", "line": "42", "severity": "high", "status": "posted",
                        "blocking_level": "blocking", "problem": "null 역참조 크래시",
                        "verified_citations": 1, "rejected_citations": 0,
                    }],
                },
                {
                    "case_id": by_cat["recall_gap"]["case_id"],
                    "repo": "org/app", "pr_number": 102, "category": "recall_gap",
                    "head_sha": "bbbb222200", "status": "ok", "duration_sec": 100.0, "llm_calls": 2,
                    "actual_gate": "pass_or_note", "posted_blocking_count": 0, "posted_non_blocking_count": 0, "verifier_rejected_count": 0,
                    "findings": [],
                },
                {
                    "case_id": by_cat["precision_fp"]["case_id"],
                    "repo": "org/app", "pr_number": 103, "category": "precision_fp",
                    "head_sha": "cccc333300", "status": "ok", "duration_sec": 110.0, "llm_calls": 2,
                    "actual_gate": "block", "posted_blocking_count": 1, "posted_non_blocking_count": 0, "verifier_rejected_count": 0,
                    "findings": [{
                        "fp": "org/app#103:src/cache.ts:false-leak", "title": "캐시 메모리 누수 추정",
                        "file": "src/cache.ts", "line": "15", "severity": "medium", "status": "posted",
                        "blocking_level": "blocking", "problem": "LRU 오탐",
                        "verified_citations": 0, "rejected_citations": 0,
                    }],
                },
                {
                    "case_id": by_cat["clean_lgtm_edge"]["case_id"],
                    "repo": "org/app", "pr_number": 105, "category": "clean_lgtm_edge",
                    "head_sha": "eeee555500", "status": "ok", "duration_sec": 950.0, "llm_calls": 2,
                    "actual_gate": "block", "posted_blocking_count": 1, "posted_non_blocking_count": 0, "verifier_rejected_count": 0,
                    "findings": [{
                        "fp": "org/app#105:src/style.ts:nit", "title": "변수명 스타일",
                        "file": "src/style.ts", "line": "3", "severity": "low", "status": "posted",
                        "blocking_level": "blocking", "problem": "네이밍 선호도",
                        "verified_citations": 0, "rejected_citations": 0,
                    }],
                },
            ],
        }

        # Fork run: catches both bugs on #101 + #102, avoids FP on #103 via verifier, clean pass on #105
        run_fork = {
            "run_schema_version": "1.0",
            "run_id": "20261209__fork",
            "target_name": "fork",
            "git_ref": "dev",
            "git_sha": "222222222222",
            "pipeline": "hybrid",
            "engine": "codex",
            "model": "gpt-6.2-sol",
            "suite_name": "unit-v1",
            "cases": [
                {
                    "case_id": by_cat["recall_bug"]["case_id"],
                    "repo": "org/app", "pr_number": 101, "category": "recall_bug",
                    "head_sha": "aaaa111100", "status": "ok", "duration_sec": 140.0, "llm_calls": 4,
                    "actual_gate": "block", "posted_blocking_count": 2, "posted_non_blocking_count": 0, "verifier_rejected_count": 0,
                    "findings": [
                        {
                            "fp": "org/app#101:src/auth.ts:null-token", "title": "토큰 null 체크 누락",
                            "file": "src/auth.ts", "line": "42", "severity": "high", "status": "posted",
                            "blocking_level": "blocking", "problem": "null 역참조 크래시",
                            "verified_citations": 2, "rejected_citations": 0,
                        },
                        {
                            "fp": "org/app#101:src/auth.ts:retry-loop", "title": "401 무한 재시도 루프",
                            "file": "src/auth.ts", "line": "88", "severity": "high", "status": "posted",
                            "blocking_level": "blocking", "problem": "refresh 실패 시 재요청 루프",
                            "verified_citations": 1, "rejected_citations": 0,
                        },
                    ],
                },
                {
                    "case_id": by_cat["recall_gap"]["case_id"],
                    "repo": "org/app", "pr_number": 102, "category": "recall_gap",
                    "head_sha": "bbbb222200", "status": "ok", "duration_sec": 130.0, "llm_calls": 3,
                    "actual_gate": "block", "posted_blocking_count": 1, "posted_non_blocking_count": 0, "verifier_rejected_count": 0,
                    "findings": [{
                        "fp": "org/app#102:src/billing.ts:double-charge", "title": "중복 결제 트랜잭션 락 누락",
                        "file": "src/billing.ts", "line": "55", "severity": "high", "status": "posted",
                        "blocking_level": "blocking", "problem": "동시 요청 시 이중 차감 가능",
                        "verified_citations": 1, "rejected_citations": 0,
                    }],
                },
                {
                    "case_id": by_cat["precision_fp"]["case_id"],
                    "repo": "org/app", "pr_number": 103, "category": "precision_fp",
                    "head_sha": "cccc333300", "status": "ok", "duration_sec": 115.0, "llm_calls": 3,
                    "actual_gate": "pass_or_note", "posted_blocking_count": 0, "posted_non_blocking_count": 1, "verifier_rejected_count": 1,
                    "findings": [{
                        "fp": "org/app#103:src/cache.ts:false-leak", "title": "캐시 메모리 누수 추정",
                        "file": "src/cache.ts", "line": "15", "severity": "medium", "status": "rejected",
                        "blocking_level": "blocking", "problem": "LRU 오탐",
                        "verified_citations": 0, "rejected_citations": 0,
                    }],
                },
                {
                    "case_id": by_cat["clean_lgtm_edge"]["case_id"],
                    "repo": "org/app", "pr_number": 105, "category": "clean_lgtm_edge",
                    "head_sha": "eeee555500", "status": "ok", "duration_sec": 90.0, "llm_calls": 1,
                    "actual_gate": "pass_or_note", "posted_blocking_count": 0, "posted_non_blocking_count": 0, "verifier_rejected_count": 0,
                    "findings": [],
                },
            ],
        }

        s_orig = eval_metrics.score_run(run_origin, ds)
        s_fork = eval_metrics.score_run(run_fork, ds)

        self.assertGreater(s_fork["north_star"]["blocking_f05"], s_orig["north_star"]["blocking_f05"])
        self.assertAlmostEqual(s_fork["north_star"]["must_catch_recall"], 1.0)
        self.assertAlmostEqual(s_fork["north_star"]["blocking_precision"], 1.0)
        self.assertTrue(s_fork["guardrails_all_pass"])
        self.assertFalse(s_orig["guardrails_all_pass"])

        md = eval_metrics.format_score_comparison_markdown(s_orig, s_fork)
        self.assertIn("North Star: Blocking F0.5", md)
        self.assertIn("origin", md)
        self.assertIn("fork", md)

        # Blind comparison must hide source target names in packet & markdown
        pkt, kmap, bmd = eval_metrics.build_blind_comparison(run_origin, run_fork, ds, seed="fixed-seed", diff_only=True)
        self.assertEqual(len(pkt["cases"]), 4)
        self.assertNotIn("origin", json.dumps(pkt))
        self.assertNotIn("fork", json.dumps(pkt))
        self.assertNotIn("origin/main", bmd)

        # Simulate human picking fork's slot on case #105 and marking origin's finding as Over-block
        c105 = [c for c in pkt["cases"] if c["pr_number"] == 105][0]
        slot_for_fork = "X" if kmap["case_slots"][c105["case_id"]]["X"] == "run_b" else "Y"
        slot_for_orig = "Y" if slot_for_fork == "X" else "X"
        c105["human_verdict"]["winner"] = slot_for_fork
        orig_finding_key = c105[f"slot_{slot_for_orig}"]["blocking_findings"][0]["audit_key"]
        c105["human_verdict"]["finding_labels"][orig_finding_key] = "Over-block"

        decoded = eval_metrics.unblind_audit_results(pkt, kmap)
        self.assertEqual(decoded["wins"]["fork"], 1)
        self.assertEqual(decoded["wins"]["origin"], 0)
        self.assertEqual(decoded["human_audits_a"][orig_finding_key], "Over-block")

        enriched_ds, added = eval_metrics.merge_rubric_additions(ds, decoded["rubric_additions"])
        self.assertEqual(added, 1)
        # Re-merging the same addition is deduplicated (idempotent)
        _, added_again = eval_metrics.merge_rubric_additions(enriched_ds, decoded["rubric_additions"])
        self.assertEqual(added_again, 0)

    def test_worker_write_violation_guard_blocks_github_writes(self) -> None:
        """Verify isolated `_worker` raises WriteViolation (rc=4) if any stage attempts pr_comment."""
        fake_wt = self.tmp / "fake_target"
        (fake_wt / "src").mkdir(parents=True)
        (fake_wt / "config.json").write_text(json.dumps({"gh_bin": "true"}), encoding="utf-8")
        (fake_wt / "src" / "__init__.py").write_text("", encoding="utf-8")
        (fake_wt / "src" / "config.py").write_text(
            "CFG = {'gh_bin': 'true', 'db_path': '', 'repo_cache_dir': ''}\n"
            "def resolve_bin(x): return x\n"
            "def subprocess_env(): return {}\n",
            encoding="utf-8",
        )
        (fake_wt / "src" / "db.py").write_text(
            "import sqlite3\n"
            "from . import config\n"
            "def connect():\n"
            "    c = sqlite3.connect(config.CFG['db_path'])\n"
            "    c.row_factory = sqlite3.Row\n"
            "    return c\n"
            "def init():\n"
            "    with connect() as c:\n"
            "        c.execute('CREATE TABLE IF NOT EXISTS cards(id INTEGER PRIMARY KEY, key TEXT, kind TEXT, repo TEXT, pr_number INTEGER, status TEXT, head_sha TEXT, base_sha TEXT, payload TEXT, engine TEXT)')\n"
            "        c.execute('CREATE TABLE IF NOT EXISTS findings(id INTEGER PRIMARY KEY, repo TEXT, pr_number INTEGER, fp TEXT, title TEXT, body TEXT, file TEXT, line TEXT, severity TEXT, confidence TEXT, status TEXT, blocking_level TEXT)')\n"
            "        c.execute('CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, type TEXT, detail TEXT)')\n"
            "def upsert_card(c, key, kind, repo, pr, status, head, base, payload=None):\n"
            "    c.execute('INSERT INTO cards(key,kind,repo,pr_number,status,head_sha,base_sha,payload) VALUES(?,?,?,?,?,?,?,?)', (key,kind,repo,pr,status,head,base,'{}'))\n"
            "    return c.execute('SELECT last_insert_rowid()').fetchone()[0]\n",
            encoding="utf-8",
        )
        (fake_wt / "src" / "ghclient.py").write_text(
            "def pr_view(r, p): return {'title': 't', 'headRefOid': 'abc', 'baseRefName': 'main'}\n"
            "def pr_comment(*a, **k): raise RuntimeError('should be monkeypatched')\n"
            "def pr_approve(*a, **k): raise RuntimeError('should be monkeypatched')\n",
            encoding="utf-8",
        )
        (fake_wt / "src" / "notify.py").write_text("def send(*a, **k): pass\n", encoding="utf-8")
        (fake_wt / "src" / "engines.py").write_text("def run(*a, **k): return '{}'\n", encoding="utf-8")
        (fake_wt / "src" / "prompt_tpl.py").write_text("def render(name, **k): return ''\n", encoding="utf-8")
        (fake_wt / "src" / "prdiff.py").write_text("def fetch(c, card): return ''\n", encoding="utf-8")
        (fake_wt / "src" / "worktree.py").write_text("def local_diff(*a, **k): return ''\n", encoding="utf-8")
        (fake_wt / "src" / "reviewer.py").write_text(
            "def process(c, card):\n"
            "    c.execute(\"UPDATE cards SET status='commenting' WHERE id=?\", (card['id'],))\n",
            encoding="utf-8",
        )
        (fake_wt / "src" / "verifier.py").write_text("def process(c, card): pass\n", encoding="utf-8")
        (fake_wt / "src" / "commenter.py").write_text(
            "from . import ghclient\n"
            "def process(c, card):\n"
            "    ghclient.pr_comment('org/app', 1, 'illegal write')\n",
            encoding="utf-8",
        )

        case_file = self.tmp / "case.json"
        out_file = self.tmp / "out.json"
        case_file.write_text(json.dumps({
            "case_id": "test:app-1",
            "repo": "org/app",
            "pr_number": 1,
            "head_sha": "abc1234567",
            "base_sha": "main",
            "replay_heads": ["abc1234567"],
        }), encoding="utf-8")

        proc = subprocess.run(
            [
                sys.executable, str(ROOT / "eval-run.py"), "_worker",
                "--target-dir", str(fake_wt),
                "--case-json", str(case_file),
                "--out-json", str(out_file),
                "--scratch-dir", str(self.tmp / "scratch"),
                "--pipeline", "legacy",
            ],
            capture_output=True, text=True,
        )
        res = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(proc.returncode, 4, f"rc={proc.returncode} res={res} stderr={proc.stderr}")
        self.assertEqual(res["status"], "write_violation")
        self.assertIn("GitHub write blocked", res["error"])

    def test_failed_case_never_passes_gate_or_guardrails(self) -> None:
        ds = eval_metrics.build_dataset_draft(str(self.db_path), suite_name="unit-v1", per_category=2)
        c_clean = [c for c in ds["cases"] if c["category"] == "clean_lgtm_edge"][0]
        failed_run = {
            "run_schema_version": "1.0",
            "run_id": "20261209__failed",
            "target_name": "broken",
            "git_ref": "HEAD",
            "git_sha": "deadbeef",
            "pipeline": "hybrid",
            "engine": "codex",
            "model": "gpt-6.2-sol",
            "suite_name": "unit-v1",
            "cases": [{
                "case_id": c_clean["case_id"],
                "repo": c_clean["repo"],
                "pr_number": c_clean["pr_number"],
                "category": "clean_lgtm_edge",
                "status": "stage_failed",
                "duration_sec": 10.0,
                "actual_gate": "pass_or_note",
                "findings": [],
            }],
        }
        sc = eval_metrics.score_run(failed_run, ds)
        self.assertEqual(sc["tier1_deterministic"]["gate_hits"], 0)
        self.assertEqual(sc["tier1_deterministic"]["gate_accuracy"], 0.0)
        self.assertFalse(sc["guardrails_all_pass"])

    def test_gitignore_excludes_local_eval_dir(self) -> None:
        gi = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".eval/", gi)


if __name__ == "__main__":
    unittest.main()
