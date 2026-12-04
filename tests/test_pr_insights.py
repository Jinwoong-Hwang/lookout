import unittest

from src import pr_classifier


class PrInsightsTest(unittest.TestCase):
    def test_categories_tickets_related_prs_and_risk(self):
        # Hotfix / backmerge
        r_hot = pr_classifier.extract_pr_insights(
            title="[MASTER] hotfix(PH-6409) 역머지: Sentry 이벤트 IP 가리기 (#1324)",
            head_ref="backmerge/PH-6409-sentry-query-ip-to-master",
            pr_number=1330,
            tier="multi_agent",
        )
        self.assertEqual(r_hot["category"], "hotfix")
        self.assertEqual(r_hot["tickets"], ["PH-6409"])
        self.assertEqual(r_hot["primary_ticket"], "PH-6409")
        self.assertEqual(r_hot["related_prs"], [1324])
        self.assertEqual(r_hot["risk"], "normal")

        # Bug fix with related PRs and self exclusion + security risk
        r_fix = pr_classifier.extract_pr_insights(
            title="fix(PH-4195): 토큰 갱신 실패 시 수정(#1113)을 #1164 위에 재적용 (#1299)",
            head_ref="fix/PH-4195-reapply-on-4866",
            pr_number=1299,
            tier="large_security",
        )
        self.assertEqual(r_fix["category"], "fix")
        self.assertEqual(r_fix["tickets"], ["PH-4195"])
        self.assertEqual(r_fix["related_prs"], [1113, 1164])
        self.assertEqual(r_fix["risk"], "security")

        # Feature with large tier
        r_feat = pr_classifier.extract_pr_insights(
            title="feat(PH-6403): 채팅 웹뷰 Sentry 기록",
            head_ref="feature/PH-6403",
            pr_number=1328,
            tier="large",
        )
        self.assertEqual(r_feat["category"], "feat")
        self.assertEqual(r_feat["primary_ticket"], "PH-6403")
        self.assertEqual(r_feat["risk"], "large")

        # Refactor with multiple tickets
        r_ref = pr_classifier.extract_pr_insights(
            title="[PH-2449] refactor(stay): A/B 대조군 코드 제거 (PH-3627)",
            head_ref="feature/PH-3627",
            pr_number=10532,
            tier="light",
        )
        self.assertEqual(r_ref["category"], "refactor")
        self.assertEqual(r_ref["tickets"], ["PH-2449", "PH-3627"])
        self.assertEqual(r_ref["risk"], "quick")

        # Docs profile
        r_doc = pr_classifier.extract_pr_insights(
            title="docs(PH-2887): 직방 알림 세분화 — PRD v0.6",
            head_ref="feat/PH-2887",
            pr_number=5416,
            profile_type="doc",
        )
        self.assertEqual(r_doc["category"], "docs")
        self.assertEqual(r_doc["primary_ticket"], "PH-2887")

        # Chore + tech prefix exclusion (UTF-8, HTTP-2 should not be treated as tickets)
        r_chore = pr_classifier.extract_pr_insights(
            title="chore(deps): UTF-8 및 HTTP-2 파서 업그레이드",
            head_ref="chore/deps-bump",
            pr_number=50,
            tier="standard",
        )
        self.assertEqual(r_chore["category"], "chore")
        self.assertEqual(r_chore["tickets"], [])
        self.assertEqual(r_chore["risk"], "quick")


if __name__ == "__main__":
    unittest.main()
