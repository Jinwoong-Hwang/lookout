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

        for run in (run_origin, run_fork):
            run["cases"].append({"case_id": by_cat["convergence"]["case_id"], "status": "ok"})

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
        self.assertEqual(decoded["human_audits_a"][orig_finding_key.split("::", 1)[1]], "Over-block")

        enriched_ds, added = eval_metrics.merge_rubric_additions(ds, decoded["rubric_additions"])
        self.assertEqual(added, 1)
        # Re-merging the same addition is deduplicated (idempotent)
        _, added_again = eval_metrics.merge_rubric_additions(enriched_ds, decoded["rubric_additions"])
        self.assertEqual(added_again, 0)

    def test_run_blind_separates_keys_and_suppresses_named_results(self) -> None:
        import contextlib
        import io
        import runpy
        from unittest.mock import patch

        cli = runpy.run_path(str(ROOT / "eval-run.py"))
        env = cli["cmd_run"].__globals__
        env["HOME"] = str(self.tmp)
        (self.tmp / "config.json").write_text(json.dumps(
            {"gh_bin": "/opt/gh", "codex_model": "live", "repo_profiles": {"org/app": {}}}))
        suite = self.tmp / "suite.json"
        suite.write_text(json.dumps({"cases": [{"case_id": "case1"}]}))
        git, git_calls, worktrees = self._fake_git()

        def worker(cmd, *, timeout, capture):
            self.assertEqual(capture, blind)
            cfg = json.loads((Path(cmd[cmd.index("--target-dir") + 1]) / "config.json").read_text())
            # Target defaults plus binaries only: no live model, repo profiles or comment posting.
            self.assertEqual((cfg["codex_model"], cfg["gh_bin"], cfg["dry_run_comments"]), ("example", "/opt/gh", True))
            self.assertNotIn("repo_profiles", cfg)
            out = Path(cmd[cmd.index("--out-json") + 1])
            out.write_text(json.dumps({"case_id": "case1", "status": "ok"}))
            return 0

        for blind in (True, False):
            args = cli["build_parser"]().parse_args([
                "run", "--suite", str(suite), "--target", "Alpha=main", "--target", "Beta=HEAD",
                *(["--blind"] if blind else [])])
            buf = io.StringIO()
            with patch.dict(env, _git_rev_parse=lambda ref: "abc", _run_case_worker=worker), patch.object(
                subprocess, "run", side_effect=git
            ), contextlib.redirect_stdout(buf):
                args.func(args)
            reports = self.tmp / ".eval/reports"
            self.assertEqual(bool(list(reports.glob("*scorecard.md"))), not blind)
            self.assertEqual("Alpha" in buf.getvalue(), not blind)
            self.assertEqual("gate=" in buf.getvalue(), not blind)
            self.assertTrue(list(reports.glob("*blind.json")))
            self.assertFalse(list(reports.glob("*.keymap.json")))
            self.assertTrue(list((self.tmp / ".eval/keys").glob("*.keymap.json")))
        self.assertEqual(len(worktrees), 4)
        self.assertFalse(any(wt.exists() for wt in worktrees))
        self.assertEqual(git_calls.count(["worktree", "remove"]), 4)

    def _fake_git(self):
        calls: list[list[str]] = []
        worktrees: list[Path] = []

        def git(cmd, **_kwargs):
            calls.append(cmd[3:5])
            if cmd[3:5] == ["worktree", "add"]:
                wt = Path(cmd[-2])
                worktrees.append(wt)
                (wt / "config.example.json").write_text(json.dumps({"codex_model": "example"}))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        return git, calls, worktrees

    def test_run_rejects_unsafe_targets_and_dry_plan_has_no_side_effects(self) -> None:
        import contextlib
        import io
        import runpy
        from unittest.mock import patch

        cli = runpy.run_path(str(ROOT / "eval-run.py"))
        env = cli["cmd_run"].__globals__
        env["HOME"] = str(self.tmp)
        suite = self.tmp / "suite.json"
        suite.write_text(json.dumps({"cases": [
            {"case_id": "c1", "repo": "org/app", "pr_number": 1, "head_sha": "abcdef123456"}]}))

        def parse(*opts):
            return cli["build_parser"]().parse_args(["run", "--suite", str(suite), *opts])

        for opts in (["--target", "x=."], ["--target", "x=WORKTREE"], ["--target", "../x=HEAD"],
                     ["--target", "a/b=HEAD"], ["--target", "x=HEAD", "--model", "m"],
                     ["--target", "x=HEAD", "--repeats", "6"], ["--target", "x=HEAD", "--repeats", "0"],
                     ["--target", "x=HEAD", "--case-timeout", "0"]):
            with self.subTest(opts=opts), self.assertRaises(SystemExit):
                args = parse(*opts)
                args.func(args)

        for extra in ([], ["--dry-plan"]):
            args = parse("--target", "A=main", "--target", "B=HEAD", "--blind", "--repeats", "2", *extra)
            with self.subTest(extra=extra), patch.object(subprocess, "run", side_effect=AssertionError(
                "reject before resolving refs or starting workers"
            )), self.assertRaisesRegex(SystemExit, "--blind"):
                args.func(args)

        args = parse("--target", "A=main", "--target", "B=HEAD", "--repeats", "2", "--dry-plan")
        buf = io.StringIO()
        with patch.dict(env, _git_rev_parse=lambda ref: "abc"), patch.object(
            subprocess, "run", side_effect=AssertionError("dry-plan must not run subprocesses")
        ), contextlib.redirect_stdout(buf):
            self.assertEqual(args.func(args), 0)
        self.assertIn("c1", buf.getvalue())
        self.assertFalse((self.tmp / ".eval").exists())

    def test_run_is_exclusive_and_cleans_up_when_terminated(self) -> None:
        import contextlib
        import io
        import runpy
        import signal
        from unittest.mock import patch

        cli = runpy.run_path(str(ROOT / "eval-run.py"))
        env = cli["cmd_run"].__globals__
        env["HOME"] = str(self.tmp)
        suite = self.tmp / "suite.json"
        suite.write_text(json.dumps({"cases": [{"case_id": "case1"}]}))
        git, git_calls, worktrees = self._fake_git()

        with env["_exclusive_run"]():
            with self.assertRaises(SystemExit):
                with env["_exclusive_run"]():
                    pass

        def worker(cmd, *, timeout, capture):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
            self.fail("SIGTERM was not turned into SystemExit")

        before = signal.getsignal(signal.SIGTERM)
        args = cli["build_parser"]().parse_args(["run", "--suite", str(suite), "--target", "A=main"])
        with patch.dict(env, _git_rev_parse=lambda ref: "abc", _run_case_worker=worker), patch.object(
            subprocess, "run", side_effect=git
        ), contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
            args.func(args)
        self.assertEqual(cm.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)
        self.assertEqual(len(worktrees), 1)
        self.assertFalse(worktrees[0].exists())
        self.assertIn(["worktree", "remove"], git_calls)
        with env["_exclusive_run"]():
            pass

    def test_case_timeout_kills_worker_process_group(self) -> None:
        import runpy

        run_worker = runpy.run_path(str(ROOT / "eval-run.py"))["_run_case_worker"]
        self.assertEqual(run_worker([sys.executable, "-c", "raise SystemExit(3)"], timeout=30, capture=True), 3)

        pid_file = self.tmp / "child.pid"
        script = (
            "import subprocess, sys, time\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
            "time.sleep(60)\n"
        )
        started = time.time()
        self.assertIsNone(run_worker([sys.executable, "-c", script], timeout=3, capture=True))
        self.assertLess(time.time() - started, 20)
        child = int(pid_file.read_text())
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("LLM-like grandchild outlived the timed-out worker")

    def test_worker_records_applied_models_fix_text_and_eval_only_cache(self) -> None:
        gh = self.tmp / "fake_gh"
        gh.write_text(
            "#!/bin/sh\n"
            'n=$(cat "$0.n" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "$0.n"\n'
            'echo "{\\"updated_at\\": \\"$n\\"}"\n',
            encoding="utf-8",
        )
        gh.chmod(0o755)
        fake_wt = self._make_fake_worktree(
            "applied",
            gh_bin=str(gh),
            reviewer_src=(
                "import json\n"
                "from . import config, engines\n"
                "def process(c, card):\n"
                "    engines.run('p', 'codex')\n"
                "    engines.run('p', 'claude')\n"
                "    body = json.dumps({'problem': 'p', 'fix': 'use x'})\n"
                "    c.execute(\"INSERT INTO findings(repo, pr_number, fp, title, body, file, line, severity, confidence, status, blocking_level) "
                "VALUES('org/app', 1, 'fp', ?, ?, 'a.py', '1', 'high', 'high', 'open', 'blocking')\", "
                "(config.CFG['repo_cache_dir'], body))\n"
                "    c.execute(\"UPDATE cards SET status='done' WHERE id=?\", (card['id'],))\n"
            ),
            commenter_src="def process(c, card): pass\n",
        )
        res, proc = self._run_fake_worker(fake_wt, "--engine", "claude", "--model", "m", "--share-repo-cache")
        self.assertEqual(res["status"], "ok", f"res={res} stderr={proc.stderr}")
        self.assertEqual(res["models_used"], ["codex", "claude/m"])
        finding = res["findings"][0]
        self.assertEqual(finding["suggestion"], "use x")
        self.assertEqual(finding["title"], str(ROOT / ".eval" / "cache" / "repos"))
        self.assertNotIn("verified_citations", finding)
        # A PR changed by people or the live bot is reported, not treated as our write.
        self.assertIn("external_change", res)

    def test_replay_ignores_later_approval_on_same_head(self) -> None:
        for approved in (False, True):
            with self.subTest(approved=approved):
                wt = self._make_fake_worktree(
                    f"approval-{approved}",
                    reviewer_src="""import json
from . import ghclient
def process(c, card):
    view = ghclient.pr_view(card['repo'], card['pr_number'])
    state = json.loads(card['payload'])['approval_state']
    assert not view['reviews'] and not view.get('reviewDecision')
    assert state == ghclient.approval_state_from_pr_view(view)
    level = 'non_blocking' if state['other_approved'] else 'blocking'
    c.execute("INSERT INTO findings(repo,pr_number,status,blocking_level) VALUES('org/app',1,'posted',?)", (level,))
    c.execute("UPDATE cards SET status='done'")
""",
                    commenter_src="def process(c, card): pass",
                )
                info = {"headRefOid": "abc1234567", "baseRefName": "main", "reviews": []}
                if approved:
                    info.update(reviewDecision="APPROVED", reviews=[{
                        "state": "APPROVED", "author": {"login": "other"}, "commit": {"oid": info["headRefOid"]},
                    }])
                with (wt / "src/ghclient.py").open("a") as f:
                    f.write(f"def pr_view(r, p): return {info!r}\n"
                            "def approval_state_from_pr_view(info):\n"
                            "    return {'other_approved': bool(info['reviews'] or info.get('reviewDecision'))}\n")
                result, proc = self._run_fake_worker(wt, "--pipeline", "hybrid")
                self.assertEqual(proc.returncode, 0, result)
                self.assertEqual(result["findings"][0]["blocking_level"], "blocking")
                self.assertEqual(result["actual_gate"], "block")

    def test_worker_write_violation_guard_blocks_github_writes(self) -> None:
        for method in ("pr_comment", "pr_approve", "pr_review_comment"):
            with self.subTest(method=method):
                self._assert_worker_rejects(method)

    def _assert_worker_rejects(self, method: str) -> None:
        """Verify isolated `_worker` raises WriteViolation (rc=4) if any stage attempts pr_comment."""
        fake_wt = self._make_fake_worktree(
            method,
            reviewer_src=(
                "def process(c, card):\n"
                "    c.execute(\"UPDATE cards SET status='commenting' WHERE id=?\", (card['id'],))\n"
            ),
            commenter_src=(
                "from . import ghclient\n"
                "def process(c, card):\n"
                "    getattr(ghclient, '%s')('org/app', 1, 'illegal write')\n" % method
            ),
        )
        res, proc = self._run_fake_worker(fake_wt)
        self.assertEqual(proc.returncode, 4, f"rc={proc.returncode} res={res} stderr={proc.stderr}")
        self.assertEqual(res["status"], "write_violation")
        self.assertIn("GitHub write blocked", res["error"])

    def _make_fake_worktree(self, name: str, *, reviewer_src: str, commenter_src: str, gh_bin: str = "true") -> Path:
        fake_wt = self.tmp / name
        (fake_wt / "src").mkdir(parents=True)
        (fake_wt / "config.json").write_text(json.dumps({"gh_bin": gh_bin}), encoding="utf-8")
        (fake_wt / "src" / "__init__.py").write_text("", encoding="utf-8")
        (fake_wt / "src" / "config.py").write_text(
            f"CFG = {{'gh_bin': {gh_bin!r}, 'db_path': '', 'repo_cache_dir': ''}}\n"
            "def resolve_bin(x): return x\n"
            "def subprocess_env(): return {}\n",
            encoding="utf-8",
        )
        (fake_wt / "src" / "db.py").write_text(
            "import json, sqlite3\n"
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
            "    c.execute('INSERT INTO cards(key,kind,repo,pr_number,status,head_sha,base_sha,payload) VALUES(?,?,?,?,?,?,?,?)', (key,kind,repo,pr,status,head,base,json.dumps(payload)))\n"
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
        (fake_wt / "src" / "reviewer.py").write_text(reviewer_src, encoding="utf-8")
        (fake_wt / "src" / "verifier.py").write_text("def process(c, card): pass\n", encoding="utf-8")
        (fake_wt / "src" / "commenter.py").write_text(commenter_src, encoding="utf-8")
        return fake_wt

    def _run_fake_worker(self, fake_wt: Path, *opts: str):
        case_file = self.tmp / "case.json"
        out_file = self.tmp / (fake_wt.name + ".json")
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
                *opts,
            ],
            capture_output=True, text=True,
        )
        return json.loads(out_file.read_text(encoding="utf-8")), proc

    def test_match_requires_description_and_full_path(self) -> None:
        ds = eval_metrics.build_dataset_draft(str(self.db_path))
        item = next(c for c in ds["cases"] if c["category"] == "recall_bug")["rubric"]["must_catch"][0]
        self.assertFalse({"org", "app", "src", "auth", "ts"} & set(item["keywords"]))
        item["keywords"].extend(["org", "app", "src", "auth", "ts"])
        matches = eval_metrics._finding_matches_rubric_item
        genuine = dict(file="./src/auth.ts", title=item["title"])
        self.assertTrue(matches(genuine, item))
        for path in ("other/auth.ts", "extra/src/auth.ts", "src/Auth.ts"):
            self.assertFalse(matches(dict(genuine, file=path, fp=item["fp"]), item))
        for title in ("로그 레벨 오타", "", "src auth"):
            unrelated = dict(file=item["file"], fp=item["fp"], title=title)
            self.assertFalse(matches(unrelated, item))
            self.assertTrue(eval_metrics._case_disagrees({"findings": [unrelated]}, {"findings": [item]}))

    def test_coverage_requires_every_case_each_repeat(self) -> None:
        ds = {"cases": [{"case_id": x} for x in "abcde"]}
        for ids, repeats, passes in [("a", 1, False), ("aabcd", 1, False), ("abcde", 1, True),
                                     ("abcde", 2, False), ("abcdeabcde", 2, True)]:
            run = {"cases": [{"case_id": x, "status": "ok"} for x in ids], "repeats": repeats}
            score = eval_metrics.score_run(run, ds)
            self.assertEqual(score["guardrails_all_pass"], passes, ids)
            self.assertEqual(set(score["tier1_deterministic"]["case_coverage"]["missing"]),
                             {x for x in "abcde" if ids.count(x) < repeats})

    def test_blind_cli_and_run_specific_audits(self) -> None:
        import contextlib
        import io
        import runpy

        cli = runpy.run_path(str(ROOT / "eval-run.py"))
        cli["cmd_score"].__globals__["HOME"] = str(self.tmp)
        ds = {"cases": [{"case_id": "c", "rubric": {"expected_gate": "block"}}]}
        finding = {"fp": "shared", "title": "토큰 만료", "file": "src/auth.ts"}
        for name in ("Alpha", "Beta", "Other"):
            run = {"run_id": name, "target_name": name,
                   "cases": [{"case_id": "c", "status": "ok", "findings": [finding]}]}
            (self.tmp / name).write_text(json.dumps(run))
        suite = self.tmp / "suite.json"
        suite.write_text(json.dumps(ds))

        def score(names, *opts):
            args = cli["build_parser"]().parse_args([
                "rescore", "--suite", str(suite), *(str(self.tmp / n) for n in names), *opts])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                args.func(args)
            return buf.getvalue()

        stem = self.tmp / "reports" / "run-v1.2"
        output = score(["Alpha", "Beta"], "--blind", str(stem), "--all-cases", "--json")
        packet = json.loads(Path(f"{stem}.json").read_text())
        for name in ("Alpha", "Beta"):
            self.assertNotIn(name, output + json.dumps(packet) + Path(f"{stem}.md").read_text())
        self.assertFalse(list(stem.parent.glob("*.keymap.json")))
        key = json.loads(next((self.tmp / ".eval/keys").glob("run-v1.2-*.keymap.json")).read_text())
        case = packet["cases"][0]
        slot = next(k for k, v in key["case_slots"]["c"].items() if v == "run_a")
        label = case[f"slot_{slot}"]["blocking_findings"][0]["audit_key"]
        case["human_verdict"]["finding_labels"][label] = "FP"
        decoded = eval_metrics.unblind_audit_results(packet, key)
        self.assertEqual(decoded["human_audits_b"], {})
        audits = self.tmp / "audits.json"
        audits.write_text(json.dumps(decoded))
        for names in (["Alpha"], ["Beta", "Alpha"], ["Other", "Alpha", "Beta"]):
            result = json.loads(score(names, "--audits", str(audits), "--json"))
            if len(names) == 1:
                rows = [result]
            elif len(names) == 2:
                rows = [result["target_a"], result["target_b"]]
            else:
                rows = result
            self.assertEqual([row["run_id"] for row in rows], names)
            for row in rows:
                self.assertEqual(row["tier2_rubric"]["judged_fp_or_overblock"], int(row["run_id"] == "Alpha"))

    def test_saved_repeats_reject_blind_and_audits_but_allow_scoring(self) -> None:
        import contextlib
        import io
        import runpy

        cli = runpy.run_path(str(ROOT / "eval-run.py"))
        cli["cmd_score"].__globals__["HOME"] = str(self.tmp)
        suite, single, repeated, audits = (self.tmp / x for x in ("suite", "single", "repeated", "audits"))
        case = {"case_id": "c", "status": "ok"}
        suite.write_text(json.dumps({"cases": [case]}))
        single.write_text(json.dumps({"cases": [case]}))
        audits.write_text("{}")
        for run in ({"repeats": 2, "cases": [case]}, {"cases": [case, case]}):
            repeated.write_text(json.dumps(run))
            for command in ("score", "rescore"):
                for opts in (["--blind", str(self.tmp / "sheet")], ["--audits", str(audits)]):
                    args = cli["build_parser"]().parse_args([
                        command, "--suite", str(suite), str(single), str(repeated), *opts])
                    with self.subTest(run=run, command=command, option=opts[0]), contextlib.redirect_stdout(
                        io.StringIO()
                    ), self.assertRaisesRegex(SystemExit, "반복"):
                        args.func(args)
                args = cli["build_parser"]().parse_args([command, "--suite", str(suite), str(repeated)])
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(args.func(args), 0)
        self.assertFalse((self.tmp / "sheet.json").exists())

    def test_blind_failures_are_visible_without_exposing_errors(self) -> None:
        passed = {"status": "ok", "actual_gate": "pass_or_note"}
        blocked = {"status": "ok", "actual_gate": "block", "findings": [{"fp": "real"}]}
        timeout = {"status": "timeout", "error": "private detail"}
        failed = {"status": "stage_failed", "actual_gate": "pass_or_note",
                  "findings": [{"title": "private detail"}]}
        for left, right, gates in [
            (passed, timeout, ("pass_or_note", "error")),
            (failed, passed, ("error", "pass_or_note")),
            (blocked, failed, ("block", "error")),
            (timeout, failed, ("error", "error")),
            ({"status": "error"}, {}, ("error", "pass_or_note")),
        ]:
            for diff_only in (True, False):
                with self.subTest(gates=gates, diff_only=diff_only):
                    runs = [{"cases": [dict(row, case_id="c")]} for row in (left, right)]
                    packet, key, md = eval_metrics.build_blind_comparison(*runs, {}, diff_only=diff_only)
                    self.assertEqual(len(packet["cases"]), 1)
                    case = packet["cases"][0]
                    self.assertEqual(case["disagrees"], gates[0] != gates[1])
                    for slot, target in key["case_slots"]["c"].items():
                        result = case["slot_" + slot]
                        self.assertEqual(result["actual_gate"], gates[0 if target == "run_a" else 1])
                        self.assertEqual(len(result["blocking_findings"]), int(result["actual_gate"] == "block"))
                    self.assertIn("검수 불가", md)
                    self.assertNotIn("private detail", json.dumps(packet) + md)
                    self.assertIn("`error`", md)

    def test_blind_failure_preserves_later_slot_mapping(self) -> None:
        passed = {"case_id": "first", "status": "ok"}
        a = {"cases": [passed, {"case_id": "second", "actual_gate": "block"}]}
        b = {"cases": [dict(passed), {"case_id": "second"}]}
        _, baseline, _ = eval_metrics.build_blind_comparison(a, b, {}, seed="fixed")
        b["cases"][0]["status"] = "timeout"
        packet, key, _ = eval_metrics.build_blind_comparison(a, b, {}, seed="fixed")
        self.assertEqual([c["case_id"] for c in packet["cases"]], ["first", "second"])
        self.assertEqual(key["case_slots"]["second"], baseline["case_slots"]["second"])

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
