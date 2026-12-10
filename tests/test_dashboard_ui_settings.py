"""디자인 토큰/테마 어셈블리 및 /api/ui-settings 영속화 테스트."""
import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from src import config, dashboard, db, ui


class UiSettingsAndAssetsTest(unittest.TestCase):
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

    def test_assembled_html_contains_tokens_and_all_themes(self):
        html = dashboard.HTML
        self.assertNotIn("/*__CSS__*/", html)
        self.assertNotIn("/*__JS__*/", html)
        self.assertIn("@layer tokens, themes, base, legacy, controls, layout, components, views, utilities;", html)
        self.assertIn('<meta name="color-scheme" content="light dark">', html)
        self.assertIn("/static/guidelines.css?v=__UI_VERSION__", html)
        self.assertIn("/static/guidelines.js?v=__UI_VERSION__", html)
        for theme_id in (*ui.VALID_DARK_THEMES, *ui.VALID_LIGHT_THEMES):
            self.assertIn(f':root[data-theme="{theme_id}"]', html)
        for density in ui.VALID_DENSITIES:
            self.assertIn(f':root[data-density="{density}"]', html)
        for font in ui.VALID_FONTS:
            self.assertIn(f':root[data-font="{font}"]', html)
        self.assertIn('id="tDeferred"', html)
        self.assertIn('id="cDeferred"', html)
        self.assertIn("deferred:", html)

    def test_normalize_ui_settings_validates_and_merges(self):
        base = ui.normalize_ui_settings({"mode": "dark", "dark_theme": "nord", "accent": "teal"})
        self.assertEqual(base["mode"], "dark")
        self.assertEqual(base["dark_theme"], "nord")
        self.assertEqual(base["accent"], "teal")
        patched = ui.normalize_ui_settings(
            {"density": "compact", "dark_theme": "invalid-theme", "sidebar_collapsed": True},
            base=base,
            stamp=True,
        )
        self.assertEqual(patched["dark_theme"], "nord")
        self.assertEqual(patched["accent"], "teal")
        self.assertEqual(patched["density"], "compact")
        self.assertTrue(patched["sidebar_collapsed"])
        self.assertGreater(patched["updated_at"], 0)

    def test_api_ui_settings_roundtrip_and_ssr_injection(self):
        with urllib.request.urlopen(self.base + "/api/ui-settings") as r:
            initial = json.loads(r.read().decode())
        self.assertEqual(initial["mode"], "auto")
        self.assertEqual(initial["dark_theme"], "graphite")
        self.assertEqual(initial["light_theme"], "porcelain")

        req_bad = urllib.request.Request(
            self.base + "/api/ui-settings",
            data=json.dumps({"mode": "dark"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req_bad)
        self.assertEqual(ctx.exception.code, 403)

        payload = {
            "mode": "light",
            "light_theme": "warm-paper",
            "accent": "coral",
            "density": "compact",
            "font": "system",
            "font_size": "lg",
            "sidebar_collapsed": True,
        }
        req = urllib.request.Request(
            self.base + "/api/ui-settings",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "X-Lookout-Action": "1"},
            method="POST",
        )
        with urllib.request.urlopen(req) as r:
            res = json.loads(r.read().decode())
        self.assertTrue(res["ok"])
        self.assertEqual(res["settings"]["light_theme"], "warm-paper")
        self.assertTrue(res["settings"]["sidebar_collapsed"])

        with urllib.request.urlopen(self.base + "/api/ui-settings") as r:
            saved = json.loads(r.read().decode())
        self.assertEqual(saved["light_theme"], "warm-paper")
        self.assertEqual(saved["accent"], "coral")
        self.assertEqual(saved["font_size"], "lg")

        with urllib.request.urlopen(self.base + "/") as r:
            page = r.read().decode()
        self.assertNotIn("__UI_SETTINGS__", page)
        self.assertIn('"light_theme": "warm-paper"', page)


if __name__ == "__main__":
    unittest.main()
