"""알림은 Lookout.app 이 알림 기능 빌드면 그 앱에 맡기고(Lookout 아이콘), 아니면 terminal-notifier."""
import os
import plistlib
import shutil
import tempfile
import unittest
import urllib.parse
from unittest import mock

from src import notify


class NotifyRouteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.app = os.path.join(self.tmp, "Lookout.app")
        p = mock.patch.object(notify, "LOOKOUT_APPS", (os.path.join(self.tmp, "none.app"), self.app))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.dict(notify.CFG, {"notify_enabled": True})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(notify.subprocess, "run")
        self.run = p.start()
        self.addCleanup(p.stop)
        self.run.return_value.returncode = 0

    def _install(self, info):
        os.makedirs(os.path.join(self.app, "Contents"))
        with open(os.path.join(self.app, "Contents", "Info.plist"), "wb") as f:
            plistlib.dump(info, f)

    def test_notify_capable_app_gets_the_notification(self):
        self._install({"CFBundleIdentifier": "io.lookout.app", "LookoutNotify": True})
        title, msg = "Lookout — 승인 대기", "o/r#7 fix: a&b=c #1 100% 완료"
        self.assertTrue(notify.send(title, msg, subtitle="alice · LGTM", group="lookout-approve-o/r#7",
                                    open_url="http://127.0.0.1:8788/#recap/2026-11-05"))
        args = self.run.call_args[0][0]
        self.assertEqual(args[:4], ["/usr/bin/open", "-g", "-a", self.app])
        url = urllib.parse.urlsplit(args[4])
        self.assertEqual((url.scheme, url.netloc), ("lookout", "notify"))
        q = dict(urllib.parse.parse_qsl(url.query, keep_blank_values=True))
        self.assertEqual(q, {"title": title, "subtitle": "alice · LGTM", "message": msg,
                             "group": "lookout-approve-o/r#7",
                             "open": "http://127.0.0.1:8788/#recap/2026-11-05"})

    def test_old_app_build_falls_back_to_terminal_notifier(self):
        self._install({"CFBundleIdentifier": "io.lookout.app"})   # LookoutNotify 없음
        with mock.patch.object(notify.config, "resolve_bin", return_value="/x/terminal-notifier"):
            notify.send("t", "m", group="g")
        self.assertEqual(self.run.call_args[0][0][0], "/x/terminal-notifier")

    def test_missing_or_broken_app_falls_back(self):
        os.makedirs(os.path.join(self.app, "Contents"))
        with open(os.path.join(self.app, "Contents", "Info.plist"), "w") as f:
            f.write("<plist><dict><key>broken")
        with mock.patch.object(notify.config, "resolve_bin", return_value="/x/terminal-notifier"):
            notify.send("t", "m")
        self.assertEqual(self.run.call_args[0][0][0], "/x/terminal-notifier")

    def test_open_failure_is_swallowed(self):
        self._install({"LookoutNotify": True})
        self.run.side_effect = OSError("boom")
        self.assertFalse(notify.send("t", "m"))

    def test_disabled_sends_nothing(self):
        self._install({"LookoutNotify": True})
        with mock.patch.dict(notify.CFG, {"notify_enabled": False}):
            self.assertFalse(notify.send("t", "m"))
        self.run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
