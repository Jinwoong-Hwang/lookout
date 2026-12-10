"""macOS 데스크톱 알림. 알림 실패가 tick을 죽이면 안 되므로 전부 삼킨다.

Lookout.app 이 알림 기능이 들어간 빌드(Info.plist LookoutNotify)면 그 앱에 맡겨 Lookout
이름·아이콘으로 띄운다. 아니면 terminal-notifier(-group으로 같은 종류 알림을 덮어씀),
그것도 없으면 osascript로 떨어뜨린다. launchd는 PATH를 비우므로 config.subprocess_env()를 쓴다.
"""
import os
import plistlib
import subprocess
import urllib.parse

from . import config, db, settings

CFG = config.CFG


def _notify_enabled() -> bool:
    try:
        with db.connect() as c:
            return bool(settings.effective(c, "notify_enabled"))
    except Exception:  # noqa: BLE001
        return bool(CFG.get("notify_enabled", True))


def _q(s: str) -> str:
    """AppleScript 문자열 리터럴 이스케이프."""
    return '"' + (s or "").replace("\\", "\\\\").replace('"', '\\"') + '"'


# build_app.sh 가 설치하는 두 자리(/Applications 가 안 되면 ~/Applications)
LOOKOUT_APPS = ("/Applications/Lookout.app", "~/Applications/Lookout.app")


def _lookout_app() -> str:
    """알림을 대신 띄워 줄 Lookout.app 경로. 알림 기능이 없는 옛 빌드면 ""."""
    for path in LOOKOUT_APPS:
        app = os.path.expanduser(path)
        try:
            with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
                if plistlib.load(f).get("LookoutNotify") is True:
                    return app
        except Exception:  # noqa: BLE001 — 없거나 깨진 plist 는 다음 후보로
            continue
    return ""


def send(title: str, message: str, subtitle: str = "", group: str = "lookout",
         open_url: str = "") -> bool:
    """알림 1건. 성공하면 True. 어떤 예외도 밖으로 내보내지 않는다.
    open_url 은 Lookout.app·terminal-notifier 일 때만 붙는다(클릭하면 그 주소를 연다).
    Lookout.app 은 로컬 대시보드 주소만 받아 앱 창에서 연다."""
    if not _notify_enabled():
        return False
    env = config.subprocess_env()
    try:
        app = _lookout_app()
        if app:
            # -g: 앱을 앞으로 끌어오지 않는다. 앱이 꺼져 있으면 창 없이 메뉴바로만 뜬다.
            q = urllib.parse.urlencode({"title": title, "subtitle": subtitle, "message": message,
                                        "group": group, "open": open_url},
                                       quote_via=urllib.parse.quote)
            return subprocess.run(["/usr/bin/open", "-g", "-a", app, f"lookout://notify?{q}"],
                                  capture_output=True, timeout=10, env=env).returncode == 0
        tn = config.resolve_bin("terminal-notifier")
        if os.path.isabs(tn):
            args = [tn, "-title", title, "-message", message, "-group", group]
            if subtitle:
                args += ["-subtitle", subtitle]
            if open_url:
                args += ["-open", open_url]
            return subprocess.run(args, capture_output=True, timeout=10,
                                  env=env).returncode == 0
        script = f"display notification {_q(message)} with title {_q(title)}"
        if subtitle:
            script += f" subtitle {_q(subtitle)}"
        return subprocess.run(["osascript", "-e", script], capture_output=True,
                              timeout=10, env=env).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
