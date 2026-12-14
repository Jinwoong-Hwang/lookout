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

    def test_gitignore_excludes_local_eval_dir(self) -> None:
        gi = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".eval/", gi)


if __name__ == "__main__":
    unittest.main()
