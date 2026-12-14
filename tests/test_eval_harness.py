"""Unit tests for Lookout's long-term review quality evaluation harness."""
from __future__ import annotations

import contextlib
import io
import json
import os
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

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
          comment_id TEXT,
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
          reused_from_id INTEGER,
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
                "mode": "pass_gap",
                "groups": [
                    {
                        "plain_title": "중복 결제 트랜잭션 락 누락",
                        "plain_problem": "동시 요청 시 이중 차감 가능",
                        "affected_files": ["src/billing.ts"],
                        "gap_verdict": "likely_missed_blocker",
                        "gap_reason": "기존 리뷰가 동시 결제 락 경로를 확인하지 않음",
                    }
                ],
                "pass_gap": {
                    "recommended_action": {
                        "action": "hold_and_recheck",
                        "label": "승인 보류 · 차단 재검토 권장",
                        "summary": "내 리뷰가 실제 결함을 놓쳤을 가능성이 높습니다.",
                    },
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
        self.assertIn(f"- DB: `{os.path.abspath(str(self.db_path))}`", md)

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
        gap_mc = by_cat["recall_gap"]["rubric"]["must_catch"][0]
        self.assertEqual(gap_mc["title"], "중복 결제 트랜잭션 락 누락")
        self.assertEqual(gap_mc["file"], "src/billing.ts")
        self.assertIn("결제", gap_mc["keywords"])
        self.assertIn("이중", gap_mc["keywords"])
        self.assertIn("동시 요청 시 이중 차감 가능", gap_mc["notes"])
        self.assertEqual(by_cat["precision_fp"]["pr_number"], 103)
        self.assertEqual(len(by_cat["precision_fp"]["rubric"]["must_not_block"]), 2)
        self.assertEqual(by_cat["convergence"]["replay_heads"], ["dddd444401", "dddd444403"])
        self.assertEqual(by_cat["clean_lgtm_edge"]["rubric"]["expected_gate"], "pass_or_note")

    def test_pass_gap_rubric_file_normalization_and_fallbacks(self) -> None:
        now = time.time() - 100
        c = sqlite3.connect(str(self.db_path))
        c.execute(
            "INSERT INTO pr_comment_digests(repo,pr_number,head_sha,status,result_json,created_at) VALUES(?,?,?,?,?,?)",
            (
                "org/app", 102, "bbbb222200", "ready",
                json.dumps({
                    "mode": "pass_gap",
                    "groups": [
                        {
                            "plain_title": "중복 결제 락 누락",
                            "plain_problem": "동시 요청 시 이중 차감 가능",
                            "affected_files": ["./src/billing.ts", "src/billing.ts"],
                            "gap_verdict": "likely_missed_blocker",
                            "gap_reason": "락 검사 누락",
                        },
                        {
                            "plain_title": "다중 파일 트랜잭션 경계 오류",
                            "plain_problem": "주문과 결제 커밋이 분리됨",
                            "affected_files": ["src/order.ts", "src/billing.ts"],
                            "gap_verdict": "likely_missed_blocker",
                            "gap_reason": "부분 실패 시 롤백 불가",
                        },
                        {
                            "plain_title": "인용 소스 기반 단일 파일 결함",
                            "plain_problem": "재시도 멱등키 미검증",
                            "affected_files": [],
                            "sources": [{"path": "./src/idempotency.ts"}],
                            "gap_verdict": "likely_missed_blocker",
                            "gap_reason": "중복 승인 위험",
                        },
                        {
                            "plain_title": "비차단 스타일 의견",
                            "plain_problem": "변수명 개선",
                            "affected_files": ["src/billing.ts"],
                            "gap_verdict": "contract_non_blocking",
                            "gap_reason": "차단 대상 아님",
                        },
                    ],
                    "pass_gap": {
                        "recommended_action": {"action": "hold_and_recheck"},
                        "summary": "누락 3건",
                        "verdict_counts": {"likely_missed_blocker": 3, "contract_non_blocking": 1},
                    },
                }),
                now,
            ),
        )
        # Empty groups fallback to pass_gap.summary
        c.execute(
            "INSERT INTO cards(key,kind,repo,pr_number,head_sha,base_sha,status,payload,model,engine,created_at,updated_at) "
            "VALUES('k110','review','org/app',110,'ffff110000','base000110','done',?,'claude-opus-5-5','claude',?,?)",
            (json.dumps({"title": "summary fallback pr"}), now - 50, now),
        )
        c.execute(
            "INSERT INTO pr_comment_digests(repo,pr_number,head_sha,status,result_json,created_at) VALUES(?,?,?,?,?,?)",
            (
                "org/app", 110, "ffff110000", "ready",
                json.dumps({
                    "mode": "pass_gap",
                    "groups": [],
                    "pass_gap": {
                        "recommended_action": {"action": "hold_and_recheck"},
                        "summary": "권한 우회 누락 의심 1건",
                        "verdict_counts": {"likely_missed_blocker": 1},
                    },
                }),
                now,
            ),
        )
        c.commit()
        c.close()

        ds = eval_metrics.build_dataset_draft(str(self.db_path), suite_name="unit-v1", per_category=5)
        gap_cases = {item["pr_number"]: item for item in ds["cases"] if item["category"] == "recall_gap"}
        mc102 = gap_cases[102]["rubric"]["must_catch"]
        self.assertEqual(len(mc102), 3)
        self.assertEqual(mc102[0]["file"], "src/billing.ts")
        self.assertEqual(mc102[1]["file"], "")
        self.assertIn("트랜잭션", mc102[1]["keywords"])
        self.assertIn("롤백", mc102[1]["keywords"])
        self.assertEqual(mc102[2]["file"], "src/idempotency.ts")
        mc110 = gap_cases[110]["rubric"]["must_catch"]
        self.assertEqual(len(mc110), 1)
        self.assertEqual(mc110[0]["title"], "권한 우회 누락 의심 1건")

    def test_foreign_exists_findings_excluded_from_own_metrics_and_dataset(self) -> None:
        now = time.time() - 100
        c = sqlite3.connect(str(self.db_path))
        cid101 = c.execute("SELECT id FROM cards WHERE key='k101'").fetchone()[0]
        # Foreign 'exists' rows without foreign_comment_url must not pollute own denominators
        c.execute(
            "INSERT INTO findings(card_id,repo,pr_number,head_sha,fp,title,body,file,line,severity,confidence,status,blocking_level,comment_id,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid101, "org/app", 101, "aaaa111100", "org/app#101:src/auth.ts:foreign-no-url-1",
                "타 리뷰어 차단 지적 1", json.dumps({"problem": "URL 없는 exists 행"}),
                "src/auth.ts", "10", "high", "high", "resolved", "blocking", "exists", now - 30, now - 10,
            ),
        )
        c.execute(
            "INSERT INTO findings(card_id,repo,pr_number,head_sha,fp,title,body,file,line,severity,confidence,status,blocking_level,comment_id,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid101, "org/app", 101, "aaaa111100", "org/app#101:src/auth.ts:foreign-no-url-2",
                "타 리뷰어 차단 지적 2", json.dumps({"problem": "URL 없는 dismissed exists 행"}),
                "src/auth.ts", "12", "high", "high", "dismissed", "blocking", "exists", now - 30, now - 10,
            ),
        )
        # Self-healed own finding with a real GitHub comment URL must stay own even if body retains foreign_comment_url
        c.execute(
            "INSERT INTO findings(card_id,repo,pr_number,head_sha,fp,title,body,file,line,severity,confidence,status,blocking_level,comment_id,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid101, "org/app", 101, "aaaa111100", "org/app#101:src/auth.ts:own-healed",
                "내 댓글 자가 치유 항목", json.dumps({"problem": "실제 내 댓글", "foreign_comment_url": "https://github.com/org/app/pull/101#discussion_r1"}),
                "src/auth.ts", "55", "high", "high", "resolved", "blocking",
                "https://github.com/org/app/pull/101#issuecomment-99", now - 30, now - 10,
            ),
        )
        # Archived PR #106 having ONLY a foreign 'exists' finding should still qualify as clean_lgtm_edge
        c.execute(
            "INSERT INTO cards(key,kind,repo,pr_number,head_sha,base_sha,status,payload,model,engine,created_at,updated_at) "
            "VALUES('k106','review','org/app',106,'ffff106000','base000106','archived',?,'gpt-6.2-sol','codex',?,?)",
            (json.dumps({"title": "only foreign exists"}), now - 20, now - 5),
        )
        cid106 = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute(
            "INSERT INTO findings(card_id,repo,pr_number,head_sha,fp,title,body,file,line,severity,confidence,status,blocking_level,comment_id,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid106, "org/app", 106, "ffff106000", "org/app#106:src/x.ts:foreign-only",
                "외부 차단만 존재", json.dumps({"problem": "URL 없음"}),
                "src/x.ts", "7", "high", "high", "resolved", "blocking", "exists", now - 15, now - 5,
            ),
        )
        c.commit()
        c.close()

        tel = eval_metrics.compute_live_telemetry(str(self.db_path))
        self.assertEqual(tel["precision"]["foreign_blocking_total"], 3)
        self.assertEqual(tel["precision"]["own_blocking_total"], 5)  # 4 seeded + 1 self-healed own
        self.assertAlmostEqual(tel["precision"]["resolved_rate"], round(3 / 4, 4))
        self.assertAlmostEqual(tel["precision"]["dismissed_rate"], round(1 / 4, 4))

        ds = eval_metrics.build_dataset_draft(str(self.db_path), suite_name="unit-v1", per_category=5)
        pr101 = next(item for item in ds["cases"] if item["pr_number"] == 101)
        mc_fps = {m["fp"] for m in pr101["rubric"]["must_catch"]}
        mnb_fps = {m["fp"] for m in pr101["rubric"]["must_not_block"]}
        self.assertNotIn("org/app#101:src/auth.ts:foreign-no-url-1", mc_fps)
        self.assertNotIn("org/app#101:src/auth.ts:foreign-no-url-2", mnb_fps)
        self.assertIn("org/app#101:src/auth.ts:own-healed", mc_fps)
        pr106 = next(item for item in ds["cases"] if item["pr_number"] == 106)
        self.assertEqual(pr106["category"], "clean_lgtm_edge")

        # Minimal legacy test schema without comment_id / reused_from_id columns must still work
        min_db = self.tmp / "minimal.sqlite"
        mc = sqlite3.connect(str(min_db))
        mc.executescript(
            """
            CREATE TABLE cards (id INTEGER PRIMARY KEY, key TEXT, kind TEXT, repo TEXT, pr_number INTEGER, head_sha TEXT, base_sha TEXT, status TEXT, payload TEXT, model TEXT, engine TEXT, created_at REAL, updated_at REAL);
            CREATE TABLE findings (id INTEGER PRIMARY KEY, card_id INTEGER, repo TEXT, pr_number INTEGER, head_sha TEXT, fp TEXT, title TEXT, body TEXT, file TEXT, line TEXT, status TEXT, blocking_level TEXT, created_at REAL, updated_at REAL);
            CREATE TABLE pr_comment_digests (id INTEGER PRIMARY KEY, repo TEXT, pr_number INTEGER, head_sha TEXT, status TEXT, result_json TEXT, created_at REAL);
            """
        )
        mc.execute(
            "INSERT INTO findings(id,card_id,repo,pr_number,head_sha,fp,title,body,file,line,status,blocking_level,created_at,updated_at) "
            "VALUES(1,1,'org/app',1,'h1','fp1','t',?,'a.py','1','resolved','blocking',?,?)",
            (json.dumps({"foreign_comment_url": "https://github.com/org/app/pull/1#discussion_r1"}), now, now),
        )
        mc.commit()
        mc.close()
        min_tel = eval_metrics.compute_live_telemetry(str(min_db))
        self.assertEqual(min_tel["precision"]["foreign_blocking_total"], 1)
        self.assertEqual(min_tel["precision"]["own_blocking_total"], 0)

    def test_pass_gap_deduplicates_per_pr_latest_zero_and_reused_rows(self) -> None:
        now = time.time()
        c = sqlite3.connect(str(self.db_path))
        # Re-run ready pass_gap on PR #102 (must count once, using latest counts)
        c.execute(
            "INSERT INTO pr_comment_digests(repo,pr_number,head_sha,status,result_json,created_at) VALUES(?,?,?,?,?,?)",
            (
                "org/app", 102, "bbbb222200", "ready",
                json.dumps({
                    "mode": "pass_gap",
                    "groups": [
                        {
                            "plain_title": "중복 결제 트랜잭션 락 누락",
                            "plain_problem": "동시 요청 시 이중 차감 가능",
                            "affected_files": ["src/billing.ts"],
                            "gap_verdict": "likely_missed_blocker",
                            "gap_reason": "재확인 누락",
                        }
                    ],
                    "pass_gap": {
                        "recommended_action": {"action": "hold_and_recheck"},
                        "summary": "재실행 1건",
                        "verdict_counts": {"likely_missed_blocker": 1, "contract_non_blocking": 1},
                    },
                }),
                now - 30,
            ),
        )
        # Newer standard digest on PR #102 must not erase latest pass_gap
        c.execute(
            "INSERT INTO pr_comment_digests(repo,pr_number,head_sha,status,result_json,created_at) VALUES(?,?,?,?,?,?)",
            ("org/app", 102, "bbbb222200", "ready", json.dumps({"mode": "standard", "groups": []}), now - 20),
        )
        # PR #107: older pass_gap missed=1, newer pass_gap missed=0 -> must NOT be selected as recall_gap
        c.execute(
            "INSERT INTO cards(key,kind,repo,pr_number,head_sha,base_sha,status,payload,model,engine,created_at,updated_at) "
            "VALUES('k107','review','org/app',107,'ffff107000','base000107','done',?,'claude-opus-5-5','claude',?,?)",
            (json.dumps({"title": "resolved gap pr"}), now - 100, now - 10),
        )
        c.execute(
            "INSERT INTO pr_comment_digests(repo,pr_number,head_sha,status,result_json,created_at) VALUES(?,?,?,?,?,?)",
            (
                "org/app", 107, "ffff107000", "ready",
                json.dumps({
                    "mode": "pass_gap",
                    "groups": [
                        {
                            "plain_title": "과거 누락 항목",
                            "plain_problem": "수정 전 문제",
                            "affected_files": ["src/old.ts"],
                            "gap_verdict": "likely_missed_blocker",
                            "gap_reason": "구 digest",
                        }
                    ],
                    "pass_gap": {
                        "recommended_action": {"action": "hold_and_recheck"},
                        "summary": "과거 누락 1건",
                        "verdict_counts": {"likely_missed_blocker": 1},
                    },
                }),
                now - 80,
            ),
        )
        c.execute(
            "INSERT INTO pr_comment_digests(repo,pr_number,head_sha,status,result_json,created_at) VALUES(?,?,?,?,?,?)",
            (
                "org/app", 107, "ffff107000", "ready",
                json.dumps({
                    "mode": "pass_gap",
                    "groups": [],
                    "pass_gap": {
                        "recommended_action": {"action": "keep_pass"},
                        "summary": "누락 없음",
                        "verdict_counts": {"likely_missed_blocker": 0, "already_in_ledger": 1},
                    },
                }),
                now - 10,
            ),
        )
        # PR #108: old original digest (10 days ago) reused recently (reused_from_id, result_json=NULL) + newer failed row
        c.execute(
            "INSERT INTO cards(key,kind,repo,pr_number,head_sha,base_sha,status,payload,model,engine,created_at,updated_at) "
            "VALUES('k108','review','org/app',108,'ffff108000','base000108','done',?,'claude-opus-5-5','claude',?,?)",
            (json.dumps({"title": "reused digest pr"}), now - 60, now - 5),
        )
        c.execute(
            "INSERT INTO pr_comment_digests(repo,pr_number,head_sha,status,result_json,created_at) VALUES(?,?,?,?,?,?)",
            (
                "org/app", 108, "ffff108000", "ready",
                json.dumps({
                    "mode": "pass_gap",
                    "groups": [
                        {
                            "plain_title": "캐시 재사용 누락 결함",
                            "plain_problem": "세션 고정 취약점",
                            "affected_files": ["src/session.ts"],
                            "gap_verdict": "likely_missed_blocker",
                            "gap_reason": "쿠키 재발급 누락",
                        }
                    ],
                    "pass_gap": {
                        "recommended_action": {"action": "hold_and_recheck"},
                        "summary": "재사용 누락 1건",
                        "verdict_counts": {"likely_missed_blocker": 1},
                    },
                }),
                now - 10 * 86400,
            ),
        )
        orig_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute(
            "INSERT INTO pr_comment_digests(repo,pr_number,head_sha,status,reused_from_id,result_json,created_at) VALUES(?,?,?,?,?,?,?)",
            ("org/app", 108, "ffff108000", "ready", orig_id, None, now - 5),
        )
        c.execute(
            "INSERT INTO pr_comment_digests(repo,pr_number,head_sha,status,result_json,created_at) VALUES(?,?,?,?,?,?)",
            ("org/app", 108, "ffff108000", "failed", None, now - 1),
        )
        c.commit()
        c.close()

        tel = eval_metrics.compute_live_telemetry(str(self.db_path), days=1)
        # 3 PRs (#102 latest=2 items, #107 latest=1 item, #108 reused=1 item) -> total 4 items, 2 missed
        self.assertEqual(tel["recall"]["digests_with_pass_gap"], 3)
        self.assertEqual(tel["recall"]["pass_gap_items_total"], 4)
        self.assertEqual(tel["recall"]["pass_gap_verdicts"]["likely_missed_blocker"], 2)
        self.assertEqual(tel["recall"]["pass_gap_actions"]["hold_and_recheck"], 2)
        self.assertEqual(tel["recall"]["pass_gap_actions"]["keep_pass"], 1)

        ds = eval_metrics.build_dataset_draft(str(self.db_path), suite_name="unit-v1", per_category=5)
        gap_prs = {item["pr_number"] for item in ds["cases"] if item["category"] == "recall_gap"}
        self.assertEqual(gap_prs, {102, 108})
        self.assertNotIn(107, gap_prs)

    def test_convergence_rounds_count_completed_attempts_only(self) -> None:
        now = time.time() - 50
        c = sqlite3.connect(str(self.db_path))
        # PR #105 already has 1 completed attempt; add running + partial_failed
        c.execute(
            "INSERT INTO review_attempts(attempt_id,repo,pr_number,head_sha,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("att-105-run", "org/app", 105, "eeee555500", "running", now - 20, now - 10),
        )
        c.execute(
            "INSERT INTO review_attempts(attempt_id,repo,pr_number,head_sha,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("att-105-pf", "org/app", 105, "eeee555500", "partial_failed", now - 15, now - 5),
        )
        # PR #109 has ONLY non-completed attempts
        c.execute(
            "INSERT INTO review_attempts(attempt_id,repo,pr_number,head_sha,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("att-109-pf", "org/app", 109, "ffff109000", "partial_failed", now - 10, now - 5),
        )
        c.commit()
        c.close()

        tel = eval_metrics.compute_live_telemetry(str(self.db_path))
        cv = tel["convergence"]
        self.assertEqual(cv["review_attempts_total"], 7)
        self.assertEqual(cv["unique_attempt_prs"], 2)  # PR #104 (3) and PR #105 (1)
        self.assertEqual(cv["rounds_distribution"], {"1": 1, "3": 1})
        self.assertAlmostEqual(cv["single_round_rate"], 0.5)
        self.assertEqual(cv["max_rounds"], 3)
        self.assertEqual(cv["completed_attempts"], 4)

        # Boundary: DB with only partial_failed attempts -> max_rounds=0, single_round_rate=None
        only_pf = self.tmp / "only_pf.sqlite"
        oc = sqlite3.connect(str(only_pf))
        oc.executescript(
            """
            CREATE TABLE cards (id INTEGER PRIMARY KEY, key TEXT, kind TEXT, repo TEXT, pr_number INTEGER, head_sha TEXT, base_sha TEXT, status TEXT, payload TEXT, model TEXT, engine TEXT, created_at REAL, updated_at REAL);
            CREATE TABLE findings (id INTEGER PRIMARY KEY, card_id INTEGER, repo TEXT, pr_number INTEGER, head_sha TEXT, fp TEXT, title TEXT, body TEXT, file TEXT, line TEXT, status TEXT, blocking_level TEXT, comment_id TEXT, created_at REAL, updated_at REAL);
            CREATE TABLE review_attempts (seq INTEGER PRIMARY KEY, attempt_id TEXT, repo TEXT, pr_number INTEGER, head_sha TEXT, status TEXT, created_at REAL, updated_at REAL);
            """
        )
        oc.execute(
            "INSERT INTO review_attempts(attempt_id,repo,pr_number,head_sha,status,created_at,updated_at) VALUES('a1','org/app',1,'h1','partial_failed',?,?)",
            (now - 10, now - 5),
        )
        oc.commit()
        oc.close()
        pf_tel = eval_metrics.compute_live_telemetry(str(only_pf))
        self.assertEqual(pf_tel["convergence"]["unique_attempt_prs"], 0)
        self.assertEqual(pf_tel["convergence"]["max_rounds"], 0)
        self.assertIsNone(pf_tel["convergence"]["single_round_rate"])

    def test_cli_reports_db_path_and_preserves_json_stdout(self) -> None:
        cli = runpy.run_path(str(ROOT / "eval-run.py"))
        env = cli["cmd_telemetry"].__globals__
        parser = cli["build_parser"]()
        resolved_db = os.path.abspath(str(self.db_path))

        # 1) telemetry --db --json: stdout stays valid JSON, stderr reports DB
        out_buf, err_buf = io.StringIO(), io.StringIO()
        args = parser.parse_args(["telemetry", "--db", str(self.db_path), "--json"])
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            self.assertEqual(args.func(args), 0)
        parsed = json.loads(out_buf.getvalue())
        self.assertEqual(parsed["db_path"], resolved_db)
        self.assertIn(resolved_db, err_buf.getvalue())
        self.assertNotIn("기본 경로", err_buf.getvalue())

        # 2) telemetry --db --out: prints DB path in completion message
        out_file = self.tmp / "tel.md"
        out_buf, err_buf = io.StringIO(), io.StringIO()
        args = parser.parse_args(["telemetry", "--db", str(self.db_path), "--out", str(out_file)])
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            self.assertEqual(args.func(args), 0)
        self.assertIn(resolved_db, out_buf.getvalue())
        self.assertIn(resolved_db, out_file.read_text(encoding="utf-8"))

        # 3) init-dataset --db: prints DB path in stdout summary
        ds_file = self.tmp / "ds.json"
        out_buf, err_buf = io.StringIO(), io.StringIO()
        args = parser.parse_args(["init-dataset", "--db", str(self.db_path), "--out", str(ds_file)])
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            self.assertEqual(args.func(args), 0)
        self.assertIn(resolved_db, out_buf.getvalue())
        self.assertEqual(err_buf.getvalue(), "")

        # 4) Fallback to ~/hermes-pr/db/kanban.sqlite when checkout DB missing -> stderr notice + valid JSON
        fake_home = self.tmp / "fake_home"
        fallback_db = fake_home / "hermes-pr" / "db" / "kanban.sqlite"
        fallback_db.parent.mkdir(parents=True, exist_ok=True)
        _seed_eval_db(fallback_db)
        empty_checkout = self.tmp / "empty_checkout"
        empty_checkout.mkdir()

        fb_abs = os.path.abspath(str(fallback_db))
        out_buf, err_buf = io.StringIO(), io.StringIO()
        args = parser.parse_args(["telemetry", "--json"])
        with patch.dict(env, HOME=str(empty_checkout)), patch.dict(os.environ, {"HOME": str(fake_home)}), \
                contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            self.assertEqual(args.func(args), 0)
        fb_parsed = json.loads(out_buf.getvalue())
        self.assertEqual(fb_parsed["db_path"], fb_abs)
        self.assertIn("기본 경로", err_buf.getvalue())
        self.assertIn(fb_abs, err_buf.getvalue())

        ds_fb = self.tmp / "ds_fb.json"
        out_buf, err_buf = io.StringIO(), io.StringIO()
        args = parser.parse_args(["init-dataset", "--out", str(ds_fb)])
        with patch.dict(env, HOME=str(empty_checkout)), patch.dict(os.environ, {"HOME": str(fake_home)}), \
                contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            self.assertEqual(args.func(args), 0)
        self.assertIn(fb_abs, out_buf.getvalue())
        self.assertIn("기본 경로", err_buf.getvalue())

    def test_gitignore_excludes_local_eval_dir(self) -> None:
        gi = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".eval/", gi)


if __name__ == "__main__":
    unittest.main()
