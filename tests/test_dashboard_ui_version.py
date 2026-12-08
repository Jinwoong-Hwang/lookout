"""업데이트 뒤 열려 있던 창이 새 화면 코드를 스스로 다시 불러오는지 — 서버가 화면 버전을 모든 응답에 싣고,
페이지는 자기 버전을 품고 있다가 폴링 때 다르면 새로 고친다."""
import os
import shutil
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from src import config, dashboard, db


class UiVersionTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        p = mock.patch.dict(config.CFG, {"db_path": os.path.join(self.dir, "t.sqlite")})
        p.start()
        self.addCleanup(p.stop)
        db.init()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def test_page_carries_its_version_and_is_not_cached(self):
        with urllib.request.urlopen(self.base + "/") as r:
            html = r.read().decode()
            self.assertEqual(r.headers["X-Lookout-UI"], dashboard.UI_VERSION)
            self.assertEqual(r.headers["Cache-Control"], "no-store")
        self.assertIn(f"const UI_VERSION='{dashboard.UI_VERSION}';", html)
        self.assertNotIn("__UI_VERSION__", html)

    def test_api_responses_carry_the_version_the_page_compares(self):
        with urllib.request.urlopen(self.base + "/api/recap") as r:
            self.assertEqual(r.headers["X-Lookout-UI"], dashboard.UI_VERSION)
        # 페이지는 /api/board 응답 헤더를 보고, 다르면 새로 고친다(설정 창이 열려 있으면 기다린다)
        self.assertIn("rb.headers.get('X-Lookout-UI')", dashboard.HTML)
        self.assertIn("location.reload()", dashboard.HTML)

    def test_version_follows_the_page_code(self):
        self.assertEqual(len(dashboard.UI_VERSION), 12)
        self.assertEqual(dashboard.UI_VERSION, dashboard._compute_ui_version())

    def test_board_and_html_expose_hybrid_tier_reason_and_axis_labels(self):
        self.assertIn("TIER_AXIS_LABEL", dashboard.HTML)
        self.assertIn("TIER_LABEL_KO", dashboard.HTML)
        self.assertIn("RISK_SIGNAL_KO", dashboard.HTML)
        self.assertIn("formatTierLabelJS", dashboard.HTML)
        self.assertIn("formatTierReasonJS", dashboard.HTML)
        self.assertIn("hybrid_tier_reason", dashboard.HTML)
        with db.connect() as c:
            cid = db.upsert_card(
                c,
                "pr-auto-review:zigbang/ceo-client#9999:review:1",
                "review",
                "zigbang/ceo-client",
                9999,
                "commented",
                head_sha="a" * 40,
                payload={
                    "title": "test: unit",
                    "author": "dev",
                    "hybrid_tier": "light",
                    "hybrid_tier_reason": "light(types=['test_only'],lines=20,files=1)",
                },
            )
            c.execute("UPDATE cards SET engine='auto' WHERE id=?", (cid,))
        self.assertTrue(cid)
        board = dashboard.build_board()
        card = next(x for x in board if x["pr"] == 9999)
        self.assertEqual(card["hybrid_tier"], "light")
        self.assertEqual(card["hybrid_tier_reason"], "light(types=['test_only'],lines=20,files=1)")


if __name__ == "__main__":
    unittest.main()
