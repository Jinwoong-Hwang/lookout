"""Unit tests for Stage 1 & Stage 2 PR Purpose / Review Perspective insight improvements."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from src import config, dashboard, db, ghclient, guidelines, handler, review_store


class TestTriageBriefInsights(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="lookout_brief_test_")
        self._orig_db = config.CFG.get("db_path")
        self._orig_reviews = config.CFG.get("reviews_dir")
        config.CFG["db_path"] = os.path.join(self._tmp.name, "test.db")
        config.CFG["reviews_dir"] = os.path.join(self._tmp.name, "reviews")
        db.init()
        dashboard._TRIAGE_BRIEF_CACHE.clear()

    def tearDown(self):
        dashboard._TRIAGE_BRIEF_CACHE.clear()
        if self._orig_db is not None:
            config.CFG["db_path"] = self._orig_db
        if self._orig_reviews is not None:
            config.CFG["reviews_dir"] = self._orig_reviews
        self._tmp.cleanup()

    def test_parse_pr_body_skips_stack_and_release_boilerplate(self):
        raw = """<!-- template -->
> **스택 6/7** · 앞 PR #10529 (알림 설정 공통 모델) 기준입니다.
> 베이스 브랜치: `feat/noti-base`

## [배포 일정 · 리뷰 처리 방침]
- 12/16 정기 배포 대상입니다.
- 코드 프리즈 전 머지 필요합니다.

## 요약
알림 그룹 설정 화면에서 마케팅 수신 동의 토글 저장 시 실패 롤백을 보강합니다.
- 저장 실패 시 낙관적 상태를 이전 값으로 복원
- 중복 저장 요청 차단

## 체크리스트
- [ ]
- [x]
"""
        parsed = dashboard._parse_pr_body(raw)
        self.assertIn("알림 그룹 설정 화면", parsed["excerpt"])
        self.assertNotIn("스택 6/7", parsed["excerpt"])
        self.assertNotIn("배포 일정", parsed["excerpt"])
        self.assertNotIn("체크리스트", parsed["excerpt"])
        self.assertTrue(parsed["truncated"])
        self.assertTrue(any("스택 6/7" in ch and "#10529" in ch for ch in parsed["meta_chips"]))
        self.assertTrue(any("12/16" in ch for ch in parsed["meta_chips"]))

    def test_smart_areas_from_files_monorepo_single_dir_and_multipackage(self):
        # 1) Deep common monorepo prefix splits into feature sub-areas
        mono_files = (
            [{"path": f"packages/screens/src/lib/NotificationGroup/settings/f{i}.tsx"} for i in range(6)]
            + [{"path": f"packages/screens/src/lib/LaunchPopup/p{i}.tsx"} for i in range(3)]
        )
        prefix, areas = dashboard._smart_areas_from_files(mono_files)
        self.assertEqual(prefix, "packages/screens/src/lib")
        by_area = {a["area"]: a["count"] for a in areas}
        self.assertEqual(by_area["NotificationGroup/settings"], 6)
        self.assertEqual(by_area["LaunchPopup"], 3)

        # 2) Single directory PR does NOT collapse into (base)
        single_dir = [{"path": f"src/auth/f{i}.ts"} for i in range(5)]
        prefix2, areas2 = dashboard._smart_areas_from_files(single_dir)
        self.assertEqual(prefix2, "")
        self.assertEqual(areas2, [{"area": "src/auth", "count": 5}])

        # 3) Multi-package PR strips intermediate src/lib boilerplate cleanly
        multi_pkg = (
            [{"path": f"packages/screens/src/lib/NotificationGroup/settings/f{i}.tsx"} for i in range(4)]
            + [{"path": "packages/bridge/src/index.ts"}]
        )
        prefix3, areas3 = dashboard._smart_areas_from_files(multi_pkg)
        self.assertEqual(prefix3, "packages")
        area_names = [a["area"] for a in areas3]
        self.assertIn("screens/NotificationGroup", area_names)
        self.assertIn("bridge", area_names)

        # 4) Dominant monorepo bucket + 1 root outlier still refines dominant bucket
        with_outlier = mono_files + [{"path": "package.json"}]
        prefix4, areas4 = dashboard._smart_areas_from_files(with_outlier)
        self.assertEqual(prefix4, "packages/screens/src/lib")
        by_area4 = {a["area"]: a["count"] for a in areas4}
        self.assertEqual(by_area4["NotificationGroup/settings"], 6)
        self.assertEqual(by_area4["LaunchPopup"], 3)
        self.assertEqual(by_area4["(root)"], 1)

    def test_change_profile_and_structural_signals(self):
        policy = guidelines.load_policy()
        files = [
            {"path": "packages/screens/src/lib/NotificationGroup/NotificationSettings.tsx", "additions": 210, "deletions": 40},
            {"path": "packages/screens/src/lib/NotificationGroup/Row.tsx", "additions": 20, "deletions": 5},
            {"path": "packages/screens/src/hooks/useConsentSync.ts", "additions": 30, "deletions": 10},
            {"path": "package.json", "additions": 2, "deletions": 1},
        ]
        profile = dashboard._change_profile_from_files(files, policy)
        self.assertEqual(profile["code_count"], 3)
        self.assertEqual(profile["test_count"], 0)
        self.assertEqual(profile["doc_config_count"], 1)
        # /lib/ feature folder must NOT false-positive as shared_module; hooks/ and package.json MUST match
        self.assertIn("packages/screens/src/hooks/useConsentSync.ts", profile["shared_files"])
        self.assertIn("package.json", profile["shared_files"])
        self.assertNotIn("packages/screens/src/lib/NotificationGroup/Row.tsx", profile["shared_files"])
        self.assertEqual(profile["hotspots"][0]["name"], "NotificationGroup/NotificationSettings.tsx")

        signals = dashboard._build_structural_signals(
            files_list=files,
            policy=policy,
            risk_signals=["auth_token_boundary"],
            saved_risk_files=["packages/screens/src/hooks/useConsentSync.ts"],
            file_profile=profile,
            files_count=len(files),
        )
        kinds = [s["kind"] for s in signals]
        self.assertIn("risk:auth_token_boundary", kinds)
        self.assertIn("no_tests", kinds)
        self.assertIn("shared_module", kinds)
        self.assertIn("hotspot", kinds)
        risk_sig = next(s for s in signals if s["kind"] == "risk:auth_token_boundary")
        self.assertIn("인증·토큰·세션 경계", risk_sig["label"])
        self.assertIn("useConsentSync.ts", risk_sig["detail"])

    def test_review_lens_new_schema_and_legacy_compatibility(self):
        policy = guidelines.load_policy()
        body = (
            "## 요약\n알림 설정 화면 저장 실패 시 상태 복원을 추가합니다. "
            "실기기 푸시 테스트는 후속 QA 티켓에서 진행합니다."
        )

        # New schema: pr_summary + risks_to_check
        def new_runner(prompt, *, engine, cwd, add_dir, model=None, effort=None):
            return {
                "pr_summary": "알림 설정 저장 실패 시 낙관적 상태를 이전 값으로 복원하도록 보강합니다.",
                "risks_to_check": ["[consent.ts] 저장 응답 지연 중 화면 재진입 시 이전 요청과 경합 가능"],
                "unmentioned_changes": ["hooks/useConsentSync.ts 변경의 타 설정 화면 파급"],
                "declared_non_goals": ["실기기 푸시 검증은 후속 QA 티켓 범위"],
            }

        with mock.patch.object(
            guidelines,
            "resolve_slot_model",
            return_value={"resolved": {"engine": "claude", "model": "claude-sonnet-5-5", "effort": "low"}},
        ):
            res_new = handler.prepare_review_lens(
                policy,
                repo="zigbang/zigbang-client",
                pr_number=10533,
                title="feat: consent rollback",
                author="dev",
                tier="deep_single",
                pr_body=body,
                changed_files=["src/consent.ts", "src/hooks/useConsentSync.ts"],
                risk_signals=[],
                run_json_fn=new_runner,
            )
        self.assertEqual(res_new["status"], "generated")
        self.assertIn("낙관적 상태", res_new["pr_summary"])
        self.assertTrue(any(b.startswith("[위험 확인]") for b in res_new["bullets"]))
        self.assertTrue(any(b.startswith("[본문 미언급 변경]") for b in res_new["bullets"]))
        # S-F anti-anchoring: declared_non_goals must never enter reviewer bullets
        self.assertFalse(any("QA" in b or "비범위" in b for b in res_new["bullets"]))

        # Legacy cached lens: claims_to_verify still formats as [주장 역검증]
        legacy_bullets = handler.format_review_lens_bullets({
            "claims_to_verify": ["중복 호출 시 직렬화 보장 여부"],
            "unmentioned_changes": ["shared/config.ts 수정"],
            "declared_non_goals": ["후속 티켓 제외"],
        })
        self.assertEqual(
            legacy_bullets,
            ["[주장 역검증] 중복 호출 시 직렬화 보장 여부", "[본문 미언급 변경] shared/config.ts 수정"],
        )

        # write_context includes pr_summary
        ctx_path = review_store.write_context(
            "zigbang/zigbang-client", 10533,
            {"title": "feat: consent rollback", "author": "dev", "head_sha": "a" * 40},
            review_lens=res_new,
        )
        with open(ctx_path, encoding="utf-8") as f:
            ctx_md = f.read()
        self.assertIn("[PR 핵심 요약]", ctx_md)

    def test_build_triage_brief_merges_saved_meta_and_lens_fields(self):
        repo, pr, head = "zigbang/zigbang-client", 10507, "a" * 40
        with db.connect() as c:
            cid = db.upsert_card(
                c, f"rev:{repo}#{pr}:{head}", "review", repo, pr, "triage", head, "main",
                payload={"review_pipeline": "hybrid", "author": "dev", "title": "feat: webview"},
            )
            c.commit()

        # Simulate saved meta.json from an earlier review with added_line_regex risk signal
        review_store.write_meta(repo, pr, {
            "head_sha": head,
            "risk_signals": ["unsafe_html_redirect"],
            "risk_files": ["packages/screens/src/lib/WebView/Bridge.ts"],
        })
        fake_lens = {
            "pr_summary": "웹뷰 브리지에서 외부 리다이렉트 허용 목록 검증을 추가합니다.",
            "risks_to_check": ["[Bridge.ts] 커스텀 스킴 우회 시 리다이렉트 차단 누락 가능"],
            "unmentioned_changes": [],
            "declared_non_goals": ["iOS 레거시 웹뷰는 후속 PR에서 마이그레이션"],
        }
        fake_brief = {
            "number": pr, "title": "feat: webview", "url": f"https://github.com/{repo}/pull/{pr}",
            "body": "> **스택 2/4** · 앞 PR #10500\n\n## 요약\n웹뷰 브리지 보안 보강",
            "headRefOid": head, "baseRefName": "main", "headRefName": "feat/webview",
            "additions": 140, "deletions": 20, "changedFiles": 2,
            "commits": [{"oid": head, "messageHeadline": "feat: webview guard", "authors": [{"login": "dev"}]}],
            "files": [
                {"path": "packages/screens/src/lib/WebView/Bridge.ts", "additions": 120, "deletions": 15},
                {"path": "packages/screens/src/lib/WebView/Helper.ts", "additions": 20, "deletions": 5},
            ],
        }
        with mock.patch.object(ghclient, "pr_brief", return_value=fake_brief), \
             mock.patch.object(review_store, "load_review_lens", return_value=fake_lens):
            brief = dashboard.build_triage_brief(cid, force_refresh=True)

        ov = brief["overview"]
        self.assertEqual(ov["pr_summary"], fake_lens["pr_summary"])
        self.assertEqual(ov["declared_non_goals"], fake_lens["declared_non_goals"])
        self.assertIn("unsafe_html_redirect", ov["risk_signals"])
        sig_kinds = [s["kind"] for s in ov["structural_signals"]]
        self.assertIn("risk:unsafe_html_redirect", sig_kinds)
        self.assertIn("no_tests", sig_kinds)
        self.assertTrue(any("스택 2/4" in ch for ch in ov["meta_chips"]))
        # Dashboard HTML contains state-dependent fold elements
        self.assertIn("tbrief-fold", dashboard.HTML)
        self.assertIn("postReviewBriefFold", dashboard.HTML)
        self.assertIn("renderTriageOverviewRow(", dashboard.HTML)


if __name__ == "__main__":
    unittest.main()
