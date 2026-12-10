"""Unit tests for shared `code_citations`, server-verified snippets, anti-guessing gates, and finding_review cache."""
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from src import code_citations, comment_digest, config, db, engines
try:
    from src import finding_review
except ImportError:
    finding_review = None

REPO = "zigbang/ceo-client"
PR = 1349
HEAD = "24c115fa31ad2d573b3895016987cdc51eba3f47"
BASE = "6919a7920784917cd0abfe3f1b45ca060cc25b06"


class CodeCitationsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_db = config.CFG["db_path"]
        self.orig_cache = config.CFG["repo_cache_dir"]
        config.CFG["db_path"] = os.path.join(self.tmp.name, "test.sqlite")
        config.CFG["repo_cache_dir"] = os.path.join(self.tmp.name, "repos")
        db.init()
        self.c = self.enterContext(db.connect())

    def tearDown(self):
        config.CFG["db_path"] = self.orig_db
        config.CFG["repo_cache_dir"] = self.orig_cache
        self.tmp.cleanup()

    def _init_temp_mirror(self, files: dict[str, str]) -> str:
        repo_dir = os.path.join(config.CFG["repo_cache_dir"], "zigbang__ceo-client")
        os.makedirs(repo_dir, exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=repo_dir, check=True)
        for rel, content in files.items():
            full = os.path.join(repo_dir, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(content)
        subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=repo_dir, check=True)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()

    def test_load_repo_files_resolves_korean_particles_and_hinted_windows(self):
        big_lines = [f"const line{i} = {i}" for i in range(1, 301)]
        big_lines[151] = "if (isSubmitting && !isFetchingGeocode) endLocating()"
        sha = self._init_temp_mirror({
            "apps/web/house/AdItemContent.tsx": "\n".join(big_lines) + "\n",
            "apps/web/apt/AdItemContent.tsx": "export const siblingShouldNotLoad = true\n",
            "apps/web/hooks/useAdItemListFilter.ts": 'const status = searchParams.get("status") || "open"\n',
            "apps/web/hooks/useAdItemListFilter.test.ts": "test('skip me', () => {})\n",
        })
        out = code_citations.load_repo_files(
            REPO,
            sha,
            primary_paths=["apps/web/house/AdItemContent.tsx"],
            mention_texts=["AdItemContent.tsx:152행의 잠금 해제와 useAdItemListFilter의 기본값을 확인해야 합니다."],
            per_file_limit=3000,
        )
        self.assertTrue(out["available"])
        self.assertEqual(out["loaded_paths"], ["apps/web/house/AdItemContent.tsx", "apps/web/hooks/useAdItemListFilter.ts"])
        # Window around hinted line 152 preserved even under tight per_file_limit
        self.assertIn("152: if (isSubmitting && !isFetchingGeocode) endLocating()", out["formatted_text"])
        self.assertIn('1: const status = searchParams.get("status") || "open"', out["formatted_text"])

    def test_verify_code_citations_extracts_literal_lines_and_rejects_fabricated_refs(self):
        lines_by_path = {
            "src/useAdItemListFilter.ts": [
                "const searchParams = useSearchParams()",
                'const status = searchParams.get("status") || "open"',
                "return { status }",
            ],
        }
        raw = [
            {"path": "src/useAdItemListFilter.ts", "start_line": 1, "end_line": 2, "role": "기본값 open fallback"},
            {"path": "src/useAdItemListFilter.ts", "start_line": 1, "end_line": 2, "role": "중복"},
            {"path": "../etc/passwd", "start_line": 1, "end_line": 1, "role": "traversal"},
            {"path": "src/nonexistent.ts", "start_line": 5, "end_line": 6, "role": "missing file"},
            {"path": "src/useAdItemListFilter.ts", "start_line": 999, "end_line": 1000, "role": "oob line"},
        ]
        verified, rejected = code_citations.verify_code_citations(
            raw, repo=REPO, head_sha=HEAD, lines_by_path=lines_by_path,
        )
        self.assertEqual(len(verified), 1)
        self.assertEqual(rejected, 3)
        c0 = verified[0]
        self.assertEqual(c0["loc_label"], "useAdItemListFilter.ts:L1-L2")
        self.assertEqual(
            c0["url"],
            f"https://github.com/{REPO}/blob/{HEAD}/src/useAdItemListFilter.ts#L1-L2",
        )
        self.assertIn('2 | const status = searchParams.get("status") || "open"', c0["snippet"])
        self.assertEqual(c0["provenance"], "repo_verified")

    @unittest.skipIf(finding_review is None, "finding_review lands in PR 5/5")
    def test_finding_review_downgrades_unverified_and_missing_citations(self):
        lines_by_path = {
            "src/useAdItemListFilter.ts": [
                "const a = 1",
                'const status = searchParams.get("status") || "open"',
            ],
        }
        ctx = {
            "repo": REPO, "head_sha": HEAD, "base_sha": BASE,
            "diff_source": "github_compare_ro",
            "diff_slices": [{"file": "src/AdMain.tsx", "diff": "+useAdItemList()", "truncated": False}],
            "source_file_paths": ["src/useAdItemListFilter.ts"],
            "missing_source_paths": [],
            "_lines_by_path": lines_by_path,
            "finding": {"is_foreign": True},
            "origin_comment": {"author": "breadceo"},
            "author_replies": [],
        }

        # 1) unverified check -> MUST downgrade downgrade_non_blocking to needs_check (id=32 scenario!)
        res_unv = finding_review.validate_finding_review_result({
            "blocking_verdict": "downgrade_non_blocking",
            "defect_status": "unverified",
            "in_pr_scope": "in_scope",
            "summary": "딥링크일 때만 생길 것 같습니다.",
            "code_citations": [{"path": "src/useAdItemListFilter.ts", "start_line": 2, "end_line": 2, "role": "check"}],
            "checks": [{"claim": "cleanup 동작", "status": "unverified", "evidence": "diff에 없음"}],
        }, ctx)
        self.assertEqual(res_unv["blocking_verdict"], "needs_check")
        self.assertTrue(res_unv["evidence_downgraded"])
        self.assertEqual(res_unv["evidence_downgrade_reason"], "unverified_evidence")

        # 2) source_file_paths loaded but 0 citations -> MUST downgrade
        res_nocite = finding_review.validate_finding_review_result({
            "blocking_verdict": "keep_blocking",
            "defect_status": "confirmed",
            "in_pr_scope": "in_scope",
            "summary": "재현됩니다.",
            "checks": [{"claim": "기본값 open", "status": "supported", "evidence": "line 2"}],
        }, ctx)
        self.assertEqual(res_nocite["blocking_verdict"], "needs_check")
        self.assertEqual(res_nocite["evidence_downgrade_reason"], "no_verified_code_citation")

        # 3) Fabricated citation line -> MUST downgrade with all_code_citations_invalid
        res_badcite = finding_review.validate_finding_review_result({
            "blocking_verdict": "keep_blocking",
            "defect_status": "confirmed",
            "in_pr_scope": "in_scope",
            "summary": "재현됩니다.",
            "code_citations": [{"path": "src/useAdItemListFilter.ts", "start_line": 500, "end_line": 502, "role": "fake"}],
            "checks": [{"claim": "기본값 open", "status": "supported", "evidence": "line 500"}],
        }, ctx)
        self.assertEqual(res_badcite["blocking_verdict"], "needs_check")
        self.assertEqual(res_badcite["evidence_downgrade_reason"], "all_code_citations_invalid")
        self.assertEqual(res_badcite["rejected_citation_count"], 1)

        # 4) Valid citation + verified checks -> keep_blocking preserved with literal server snippet!
        res_ok = finding_review.validate_finding_review_result({
            "blocking_verdict": "keep_blocking",
            "defect_status": "confirmed",
            "in_pr_scope": "in_scope",
            "repro_in_code_flow": "reproducible",
            "summary": "일반 진입에서도 open 기본값으로 재현됩니다.",
            "code_citations": [{"path": "src/useAdItemListFilter.ts", "start_line": 2, "end_line": 2, "role": "기본값 open"}],
            "checks": [{"claim": "기본값 open", "status": "supported", "evidence": "useAdItemListFilter.ts:2"}],
        }, ctx)
        self.assertEqual(res_ok["blocking_verdict"], "keep_blocking")
        self.assertFalse(res_ok["evidence_downgraded"])
        self.assertEqual(res_ok["provenance"]["level"], "code_verified")
        self.assertEqual(len(res_ok["code_citations"]), 1)
        self.assertIn('|| "open"', res_ok["code_citations"][0]["snippet"])

    @unittest.skipIf(finding_review is None, "finding_review lands in PR 5/5")
    def test_finding_review_job_reuses_cache_unless_forced(self):
        cid = db.upsert_card(self.c, f"review:{REPO}#{PR}@{HEAD[:10]}", "review", REPO, PR, "commented", head_sha=HEAD)
        fid = db.upsert_finding(
            self.c, cid, REPO, PR, HEAD, f"{REPO}#{PR}:src/a.ts:loop", "Mount loop", "{}",
            "src/a.ts", "10", "high", "high", status="posted", blocking_level="blocking",
        )
        finding_review._ensure_table(self.c)
        fake_ctx = {
            "repo": REPO, "pr_number": PR, "head_sha": HEAD, "base_sha": BASE,
            "diff_source": "github_compare_ro",
            "diff_slices": [{"file": "src/a.ts", "diff": "+x", "truncated": False}],
            "source_file_paths": ["src/a.ts"], "missing_source_paths": [],
            "source_files_sha": "abc123",
            "_lines_by_path": {"src/a.ts": ["export const x = 1"]},
            "finding": {"id": fid, "fp": f"{REPO}#{PR}:src/a.ts:loop", "status": "posted", "title": "Mount loop", "is_foreign": False},
            "origin_comment": None, "author_replies": [], "referenced_commits": [],
        }
        fake_llm = {
            "blocking_verdict": "keep_blocking", "defect_status": "confirmed",
            "in_pr_scope": "in_scope", "repro_in_code_flow": "reproducible",
            "summary": "재현됨",
            "code_citations": [{"path": "src/a.ts", "start_line": 1, "end_line": 1, "role": "근거"}],
            "checks": [{"claim": "x 확인", "status": "supported", "evidence": "src/a.ts:1"}],
        }

        def _insert_running(token: str, force: bool = False) -> int:
            now = db.now()
            rid = int(self.c.execute(
                """INSERT INTO pr_finding_reviews(
                     finding_id, repo, pr_number, head_sha, status, engine, model, effort,
                     run_token, lease_until, progress_json, created_at, updated_at
                   ) VALUES(?,?,?,?, 'running', 'claude', 'claude-opus-5-5', 'medium', ?,?,?,?,?)""",
                (fid, REPO, PR, HEAD, token, now + 600, json.dumps({"force": force}), now, now),
            ).lastrowid)
            self.c.commit()
            return rid

        with patch.object(finding_review, "collect_finding_context", return_value=fake_ctx), \
             patch.object(engines, "run_json", return_value=fake_llm) as m_llm:
            r1 = _insert_running("tok1")
            finding_review.run_finding_review_job(r1)
            self.assertEqual(m_llm.call_count, 1)

            # Second run with identical input -> reuses r1 without calling LLM!
            r2 = _insert_running("tok2", force=False)
            finding_review.run_finding_review_job(r2)
            self.assertEqual(m_llm.call_count, 1)
            row2 = self.c.execute("SELECT result_json FROM pr_finding_reviews WHERE id=?", (r2,)).fetchone()
            res2 = json.loads(row2["result_json"])
            self.assertEqual(res2["reused_from_id"], r1)

            # Third run with force=True -> bypasses cache and invokes LLM!
            r3 = _insert_running("tok3", force=True)
            finding_review.run_finding_review_job(r3, force=True)
            self.assertEqual(m_llm.call_count, 2)

    def test_pass_gap_requires_verified_code_citations_when_source_lines_present(self):
        collected = {
            "mode": "pass_gap", "repo": REPO, "pr_number": PR, "head_sha": HEAD,
            "floor_iso": "2026-12-09T01:00:00Z", "anchor_sha": HEAD, "seen_iso": "",
            "changed_files": ["src/a.ts"], "review_completed_iso": "2026-12-09T01:52:00Z",
            "diff_available": True, "diff_omitted_count": 0,
            "diff_included_files": ["src/a.ts"], "diff_omitted_files": [],
            "file_context_paths": ["src/a.ts"], "file_context_missing": [],
            "_lines_by_path": {"src/a.ts": ["line1", "endLocating()"]},
            "our_ledger_by_id": {},
            "candidates": [{
                "ref_id": "inline:1", "source": "inline", "actor_key": "breadceo", "anon_actor": "reviewer-1",
                "author_login": "breadceo", "author_kind": "human_reviewer", "created_at": "2026-12-09T01:58:00Z",
                "updated_at": "2026-12-09T01:58:00Z", "review_state": "", "path": "src/a.ts", "line": "2",
                "round": "current", "is_resolved": False, "is_outdated": False, "author_replied_after": None,
                "body": "endLocating 누락으로 잠금 유지", "body_sha": "aaa", "truncated": False,
                "url": f"https://github.com/{REPO}/pull/{PR}#discussion_r1", "timing_vs_review": "after_review",
            }],
            "candidates_omitted": 0, "omitted": [], "pre_excluded": [],
            "threads_truncated": False, "threads_unavailable": False, "local_dryrun_blocking_count": 0,
        }
        # Missing citations when _lines_by_path is populated -> downgraded to needs_check
        out_miss = comment_digest.validate_and_rebind({
            "headline": "h",
            "groups": [{
                "category": "correctness_bug", "plain_title": "잠금 누락",
                "affected_files": ["src/a.ts"], "evidence_strength": "strong",
                "gap_verdict": "likely_missed_blocker", "gap_reason": "누락",
                "gap_code_evidence": "src/a.ts:2",
                "source_refs": [{"ref_id": "inline:1", "quote": "endLocating 누락으로 잠금 유지"}],
            }],
            "excluded": [],
        }, collected)
        self.assertEqual(out_miss["groups"][0]["gap_verdict"], "needs_check")
        self.assertEqual(out_miss["groups"][0]["gap_downgrade_reason"], "no_verified_code_citation")

        # Valid citation -> preserved with server-extracted literal snippet
        out_ok = comment_digest.validate_and_rebind({
            "headline": "h",
            "groups": [{
                "category": "correctness_bug", "plain_title": "잠금 누락",
                "affected_files": ["src/a.ts"], "evidence_strength": "strong",
                "gap_verdict": "likely_missed_blocker", "gap_reason": "누락",
                "gap_code_evidence": "src/a.ts:2",
                "code_citations": [{"path": "src/a.ts", "start_line": 2, "end_line": 2, "role": "잠금 해제 조건"}],
                "source_refs": [{"ref_id": "inline:1", "quote": "endLocating 누락으로 잠금 유지"}],
            }],
            "excluded": [],
        }, collected)
        self.assertEqual(out_ok["groups"][0]["gap_verdict"], "likely_missed_blocker")
        self.assertEqual(out_ok["groups"][0]["provenance"]["level"], "code_verified")
        self.assertIn("2 | endLocating()", out_ok["groups"][0]["code_citations"][0]["snippet"])


if __name__ == "__main__":
    unittest.main()
