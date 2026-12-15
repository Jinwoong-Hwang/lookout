// Hermes PR Auto-Review — 일반 Mac 앱(창 우선) + 메뉴바 보조.
// 실행하면 대시보드 창이 바로 열리고, 상단 메뉴바에도 triage 개수가 뜬다.
// 백엔드(파이썬)는 launchd가 별개로 돌리며, 실행 시 죽어있으면 살린다.
import Cocoa
import UserNotifications
import WebKit

// dashboard_port는 config.json에서 바꿀 수 있다. 앱은 항상 같은 머신에서 도니
// host는 loopback으로 고정 — dashboard_host를 0.0.0.0으로 열어도 여기선 127.0.0.1.
func lookoutRepoDir() -> String? {
    if let p = Bundle.main.object(forInfoDictionaryKey: "LookoutRepoDir") as? String,
       FileManager.default.fileExists(atPath: p + "/update.sh") { return p }
    for c in ["\(NSHomeDirectory())/lookout", "\(NSHomeDirectory())/hermes-pr"] {
        if FileManager.default.fileExists(atPath: c + "/update.sh") { return c }
    }
    return nil
}

let DASH_PORT: Int = {
    guard let dir = lookoutRepoDir(),
          let data = FileManager.default.contents(atPath: dir + "/config.json"),
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let port = obj["dashboard_port"] as? Int else { return 8788 }
    return port
}()
let DASH_URL = "http://127.0.0.1:\(DASH_PORT)"
let API_URL = "\(DASH_URL)/api/board"
let AGENTS = ["io.hermes.receiver", "io.hermes.dashboard", "io.hermes.tick"]

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate,
                         UNUserNotificationCenterDelegate {
    var statusItem: NSStatusItem!
    var headerItem: NSMenuItem!
    var window: NSWindow?
    var webView: WKWebView?
    var timer: Timer?
    var webViewBorn = Date()     // 지금 WKWebView(=WebContent 프로세스)를 만든 시각
    var recycling = false
    var busySince: Date?         // 저장 안 한 입력을 처음 본 때 — 4시간 상한은 화면 나이가 아니라 여기서부터 센다

    // 태그 뒤 커밋까지 붙은 LookoutBuild(v1.2.0-3-gabc1234)를 먼저 쓴다 — 메뉴에서
    // "내가 최신인가"를 보려면 태그 이름만으로는 부족하다.
    var appVersion: String {
        (Bundle.main.object(forInfoDictionaryKey: "LookoutBuild") as? String)
            ?? (Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String)
            ?? "?"
    }

    // 알림을 눌러 앱이 뜨는 경우에도 클릭을 받으려면 실행이 끝나기 전에 delegate 를 걸어야 한다
    func applicationWillFinishLaunching(_ note: Notification) {
        UNUserNotificationCenter.current().delegate = self
    }

    func applicationDidFinishLaunching(_ note: Notification) {
        ensureBackend()
        buildMainMenu()
        buildStatusItem()
        // 처음 한 번 macOS 가 알림 허용을 묻는다(이후엔 묻지 않음)
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { _, _ in }
        // 알림을 띄우거나 누른 것 때문에 깨어난 경우엔 창을 띄우지 않는다 — 메뉴바만 조용히
        let defaultLaunch = (note.userInfo?[NSApplication.launchIsDefaultUserInfoKey] as? Bool) ?? true
        if defaultLaunch { openDashboard() }  // 일반 앱처럼 실행 시 창을 바로 띄움
        refreshCount()
        timer = Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { [weak self] _ in
            self?.refreshCount()
            self?.recycleIfStale()
        }
    }

    // 마지막 창을 닫아도 앱은 살아있음(메뉴바 유지). 종료는 Cmd+Q.
    func applicationShouldTerminateAfterLastWindowClosed(_ s: NSApplication) -> Bool { false }

    // Dock 아이콘 다시 클릭 시 창 복귀
    func applicationShouldHandleReopen(_ s: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag { openDashboard() }
        return true
    }

    // MARK: - Menus
    func buildMainMenu() {
        let main = NSMenu()

        let appItem = NSMenuItem(); main.addItem(appItem)
        let appMenu = NSMenu(); appItem.submenu = appMenu
        appMenu.addItem(withTitle: "Lookout v\(appVersion)", action: nil, keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "백엔드 재시작", action: #selector(restartBackend), keyEquivalent: "")
        appMenu.addItem(withTitle: "업데이트 확인…", action: #selector(checkForUpdates), keyEquivalent: "u")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Lookout 가리기", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Lookout 종료", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        let editItem = NSMenuItem(); main.addItem(editItem)
        let editMenu = NSMenu(title: "편집"); editItem.submenu = editMenu
        editMenu.addItem(withTitle: "실행 취소", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "다시 실행", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "잘라내기", action: Selector(("cut:")), keyEquivalent: "x")
        editMenu.addItem(withTitle: "복사", action: Selector(("copy:")), keyEquivalent: "c")
        editMenu.addItem(withTitle: "붙여넣기", action: Selector(("paste:")), keyEquivalent: "v")
        editMenu.addItem(withTitle: "전체 선택", action: Selector(("selectAll:")), keyEquivalent: "a")

        let winItem = NSMenuItem(); main.addItem(winItem)
        let winMenu = NSMenu(title: "윈도우"); winItem.submenu = winMenu
        winMenu.addItem(withTitle: "최소화", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        winMenu.addItem(withTitle: "닫기", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        winMenu.addItem(.separator())
        winMenu.addItem(withTitle: "대시보드 열기", action: #selector(openDashboard), keyEquivalent: "0")

        NSApp.mainMenu = main
        NSApp.windowsMenu = winMenu
    }

    func buildStatusItem() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.button?.title = "👁 …"
        let menu = NSMenu()
        headerItem = NSMenuItem(title: "Lookout", action: nil, keyEquivalent: "")
        headerItem.isEnabled = false
        menu.addItem(headerItem)
        menu.addItem(.separator())
        menu.addItem(NSMenuItem(title: "대시보드 열기", action: #selector(openDashboard), keyEquivalent: ""))
        menu.addItem(NSMenuItem(title: "백엔드 재시작", action: #selector(restartBackend), keyEquivalent: ""))
        menu.addItem(NSMenuItem(title: "업데이트 확인…", action: #selector(checkForUpdates), keyEquivalent: ""))
        menu.addItem(.separator())
        menu.addItem(NSMenuItem(title: "종료", action: #selector(NSApplication.terminate(_:)), keyEquivalent: ""))
        statusItem.menu = menu
    }

    // MARK: - Window
    @objc func openDashboard() { showDashboard(at: nil) }

    /// target 이 있으면(알림 클릭) 그 대시보드 주소(#recap/날짜 등)를 연다.
    func showDashboard(at target: URL?) {
        let url = target ?? URL(string: DASH_URL)!
        if window == nil {
            let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1180, height: 820),
                             styleMask: [.titled, .closable, .miniaturizable, .resizable],
                             backing: .buffered, defer: false)
            w.title = "Lookout"
            w.center()
            w.isReleasedWhenClosed = false
            w.minSize = NSSize(width: 720, height: 480)
            self.window = w
            installWebView(url: url, restore: nil)
        } else if target != nil {
            webView?.load(URLRequest(url: url))
        } else {
            webView?.reload()
        }
        NSApp.activate(ignoringOtherApps: true)
        window?.makeKeyAndOrderFront(nil)
    }

    /// 새 WKWebView 를 만들어 창에 넣는다. restore 는 페이지의 보기 상태 JSON({VIEW,REPO}) —
    /// 페이지가 시작할 때 sessionStorage 'lookout_restore' 로 받아 되살린다.
    func installWebView(url: URL, restore: String?) {
        guard let w = window else { return }
        let cfg = WKWebViewConfiguration()
        if let r = restore {
            // window.name 으로 한 번만: 이후 새로고침에선 옛 상태를 다시 넣지 않는다
            let js = "if(!window.name){window.name='lookout';try{sessionStorage.setItem('lookout_restore',JSON.stringify(\(r)));}catch(e){}}"
            cfg.userContentController.addUserScript(
                WKUserScript(source: js, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        }
        let wv = WKWebView(frame: w.contentView!.bounds, configuration: cfg)
        wv.autoresizingMask = [.width, .height]
        wv.navigationDelegate = self
        wv.uiDelegate = self
        // 클릭받은(first responder) 옛 WKWebView 는 창에서 떼어도 창이 계속 붙잡아 WebContent 가 안 죽었다(2026-12-11 재현)
        if let old = webView { w.makeFirstResponder(nil); old.stopLoading(); old.removeFromSuperview() }
        w.contentView?.addSubview(wv)
        wv.load(URLRequest(url: url))
        webView = wv
        webViewBorn = Date()
        busySince = nil
    }

    /// shortcut: WebContent 프로세스가 그래픽 메모리를 시간당 수백 MB씩 쌓고 놓지 않는다(macOS 26.5,
    /// 원인 미확정 — JS 힙·DOM 은 일정, location.reload 로도 안 풀림). 1시간 넘은 WKWebView 를
    /// 사용자가 안 볼 때 새로 만들어 프로세스째 버린다. 원인을 잡으면 지운다.
    func recycleIfStale() {
        guard let w = window, let wv = webView, !recycling else { return }
        let age = Date().timeIntervalSince(webViewBorn)
        // 창을 하루 종일 앞에 띄워 두면 '안 볼 때'가 오지 않는다 → 키보드·마우스 입력이 10분 없으면 안 보는 것으로 친다
        let idle = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: CGEventType(rawValue: ~0)!)
        let watching = NSApp.isActive && w.occlusionState.contains(.visible) && idle <= 600
        // 사용자가 돌아와 보고 있으면 미룬 기록을 지운다 — 남겨 두면 나중에 다른 입력 중 떠날 때 4시간이 이미 지난 것으로 보고 바로 바꾼다
        if watching { busySince = nil }
        guard age > 3600, !watching else { return }
        recycling = true
        var done = false
        func swap(_ state: String?, _ why: String) {
            if done { return }
            done = true; recycling = false
            NSLog("Lookout: 화면 프로세스 교체 age=%ds %@", Int(age), why)
            installWebView(url: URL(string: DASH_URL)!, restore: state)
        }
        // 저장 안 한 입력이나 돌고 있는 지침 실행이 있으면 4시간까지는 기다린다(판정은 페이지의 lookoutBusy,
        // textarea 검사는 lookoutBusy 가 없는 옛 대시보드용). 페이지가 굳어 답이 없으면 5초 뒤 그냥 바꾼다.
        let probe = "JSON.stringify({busy:window.lookoutBusy?!!lookoutBusy():[...document.querySelectorAll('textarea')].some(t=>t.value.trim()),s:{VIEW,REPO,Q:typeof SEARCH_QUERY==='string'?SEARCH_QUERY:''}})"
        wv.evaluateJavaScript(probe) { res, _ in
            guard !done else { return }
            guard let str = res as? String, let d = str.data(using: .utf8),
                  let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { swap(nil, "probe-fail"); return }
            // 창을 앞에 두고 몇 시간 쓰다 떠나면 화면 나이는 이미 4시간을 넘는다 — 처음 busy 를 본 때부터 센다
            if (o["busy"] as? Bool) == true {
                let since = self.busySince ?? Date(); self.busySince = since
                if Date().timeIntervalSince(since) < 4 * 3600 { done = true; self.recycling = false; return }
            }
            let st = (o["s"]).flatMap { try? JSONSerialization.data(withJSONObject: $0) }.flatMap { String(data: $0, encoding: .utf8) }
            swap(st, "ok")
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 5) { swap(nil, "probe-timeout") }
    }

    @objc func restartBackend() {
        AGENTS.forEach { kickstart($0, force: true) }
    }

    // MARK: - Notifications
    // 백엔드(src/notify.py)가 `open -g -a Lookout.app "lookout://notify?title=…"` 로 알림을 맡긴다.
    // terminal-notifier 로 보내면 터미널 아이콘으로 뜨고, -sender 로 이름만 빌리면 macOS 가 버린다.
    func application(_ application: NSApplication, open urls: [URL]) {
        for url in urls where url.scheme == "lookout" && url.host == "notify" {
            var q: [String: String] = [:]
            for item in URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? [] {
                q[item.name] = item.value ?? ""
            }
            postNotification(q)
        }
    }

    func postNotification(_ q: [String: String]) {
        let content = UNMutableNotificationContent()
        content.title = q["title"].flatMap { $0.isEmpty ? nil : $0 } ?? "Lookout"
        content.subtitle = q["subtitle"] ?? ""
        content.body = q["message"] ?? ""
        // 누르면 열 곳은 로컬 대시보드만 받는다 — 바깥 주소를 열게 하는 통로가 되지 않도록
        if let open = q["open"], open.hasPrefix(DASH_URL + "/") || open == DASH_URL {
            content.userInfo = ["open": open]
        }
        // 알림음은 빌드 때 gen_sound.py 가 만든 Lookout.wav. 옛 빌드처럼 파일이 없으면 시스템 기본음.
        // 끄고 싶으면 시스템 설정 → 알림 → Lookout → '알림 사운드 재생'.
        content.sound = Bundle.main.url(forResource: "Lookout", withExtension: "wav") != nil
            ? UNNotificationSound(named: UNNotificationSoundName("Lookout.wav")) : .default
        // 같은 group 은 같은 identifier → 새 알림이 옛 알림을 덮는다(terminal-notifier -group 과 같다)
        let id = q["group"].flatMap { $0.isEmpty ? nil : $0 } ?? UUID().uuidString
        let center = UNUserNotificationCenter.current()
        center.requestAuthorization(options: [.alert, .sound]) { granted, err in
            guard granted else {
                NSLog("Lookout notify: 알림 권한 없음 \(err.map { "\($0)" } ?? "")")
                return
            }
            center.add(UNNotificationRequest(identifier: id, content: content, trigger: nil)) { err in
                if let err = err { NSLog("Lookout notify: 전송 실패 \(err)") }
            }
        }
    }

    // 앱이 앞에 떠 있을 때도 배너·소리를 낸다(기본은 앞에 있는 앱의 알림을 숨기고, .sound 를 빼면 소리도 안 난다)
    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .list, .sound])
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                                withCompletionHandler completionHandler: @escaping () -> Void) {
        let open = response.notification.request.content.userInfo["open"] as? String
        DispatchQueue.main.async {
            self.showDashboard(at: open.flatMap { URL(string: $0) })
            completionHandler()
        }
    }

    // MARK: - Backend
    func ensureBackend() {
        if !probe() { AGENTS.forEach { kickstart($0, force: false) } }
    }

    func probe() -> Bool {
        guard let url = URL(string: API_URL) else { return false }
        let sem = DispatchSemaphore(value: 0)
        var ok = false
        var req = URLRequest(url: url); req.timeoutInterval = 1.5
        URLSession.shared.dataTask(with: req) { _, resp, _ in
            if let h = resp as? HTTPURLResponse, h.statusCode == 200 { ok = true }
            sem.signal()
        }.resume()
        _ = sem.wait(timeout: .now() + 2)
        return ok
    }

    func kickstart(_ label: String, force: Bool) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        let target = "gui/\(getuid())/\(label)"
        p.arguments = force ? ["kickstart", "-k", target] : ["kickstart", target]
        try? p.run()
    }

    // MARK: - WebView delegates
    // WebContent 프로세스가 죽으면(메모리 압박으로 jetsam 등) 빈 화면으로 남는다 → 새로 띄운다
    func webViewWebContentProcessDidTerminate(_ w: WKWebView) {
        NSLog("Lookout: WebContent 프로세스 종료됨 → 다시 띄움")
        guard w === webView else { return }
        installWebView(url: URL(string: DASH_URL)!, restore: nil)
    }

    // 외부 링크(github.com 등)는 기본 브라우저로, 로컬 대시보드는 webview 안에서
    func webView(_ webView: WKWebView,
                 decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if let url = navigationAction.request.url, let host = url.host,
           host != "127.0.0.1", host != "localhost" {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url { NSWorkspace.shared.open(url) }
        return nil
    }

    // JS alert()/confirm() — WKWebView는 기본으론 안 띄움 → 직접 NSAlert로 연결
    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let a = NSAlert(); a.messageText = message; a.addButton(withTitle: "확인")
        a.runModal(); completionHandler()
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let a = NSAlert(); a.messageText = message
        a.addButton(withTitle: "확인"); a.addButton(withTitle: "취소")
        completionHandler(a.runModal() == .alertFirstButtonReturn)
    }

    // MARK: - Menu-bar count
    func refreshCount() {
        guard let url = URL(string: API_URL) else { return }
        var req = URLRequest(url: url); req.timeoutInterval = 3
        URLSession.shared.dataTask(with: req) { data, _, _ in
            var triage = 0, total = 0, reachable = false
            if let data = data,
               let arr = try? JSONSerialization.jsonObject(with: data) as? [[String: Any]] {
                reachable = true
                total = arr.count
                triage = arr.filter { ($0["status"] as? String) == "triage" }.count
            }
            DispatchQueue.main.async {
                if !reachable {
                    self.statusItem.button?.title = "👁 ⚠️"
                    self.headerItem.title = "백엔드 응답 없음 — 재시작 해보세요"
                } else {
                    self.statusItem.button?.title = triage > 0 ? "👁 \(triage)" : "👁"
                    self.headerItem.title = "Triage \(triage) · 전체 \(total)"
                }
            }
        }.resume()
    }

    // MARK: - Updates (메뉴 → 업데이트 확인 → 팝업 승인 → 한방 업데이트)
    var progressWin: NSWindow?

    /// update.sh가 있는 lookout repo 경로. 빌드 시 Info.plist에 기록(LookoutRepoDir),
    /// 못 찾으면 흔한 위치로 폴백.
    func repoDir() -> String? { lookoutRepoDir() }

    @objc func checkForUpdates() {
        guard let dir = repoDir() else {
            showAlert("업데이트 위치를 찾을 수 없음", "앱을 다시 설치한 뒤 시도해 주세요.")
            return
        }
        runScript(dir: dir, args: ["--check"], timeout: 60) { code, out in
            if code != 0 {
                self.showAlert("업데이트 확인 실패",
                               out.isEmpty ? "네트워크 연결을 확인해 주세요." : self.tail(out))
                return
            }
            if out.contains("이미 최신") {
                self.showAlert("최신 버전입니다", "")
                return
            }
            let a = NSAlert()
            a.messageText = "업데이트가 있습니다"
            let log = self.commitSummary(out)
            a.informativeText = log.isEmpty ? "지금 업데이트할까요?" : log + "\n\n지금 업데이트할까요?"
            a.addButton(withTitle: "업데이트")
            a.addButton(withTitle: "나중에")
            if a.runModal() == .alertFirstButtonReturn { self.applyUpdate(dir: dir) }
        }
    }

    func applyUpdate(dir: String) {
        showProgress("업데이트 중…", "코드 받기 · 데몬 재시작 · 앱 재빌드")
        runScript(dir: dir, args: [], timeout: 300) { code, out in
            self.hideProgress()
            if code != 0 { self.showAlert("업데이트 실패", self.tail(out)); return }
            self.webView?.reload()                       // 새 대시보드 HTML/JS 반영
            if out.contains("재빌드") {                    // 새 버전 적용에 재실행 필요
                let a = NSAlert()
                a.messageText = "업데이트 완료"
                a.informativeText = "지금 재실행할까요?"
                a.addButton(withTitle: "재실행")
                a.addButton(withTitle: "나중에")
                if a.runModal() == .alertFirstButtonReturn { self.relaunch() }
            } else {
                self.showAlert("업데이트 완료", "")
            }
        }
    }

    /// update.sh를 백그라운드에서 실행, stdout+stderr를 합쳐 완료 시 메인스레드로 콜백.
    func runScript(dir: String, args: [String], timeout: TimeInterval,
                   completion: @escaping (Int32, String) -> Void) {
        DispatchQueue.global().async {
            let p = Process()
            p.currentDirectoryURL = URL(fileURLWithPath: dir)
            p.executableURL = URL(fileURLWithPath: "/bin/bash")
            p.arguments = ["update.sh"] + args
            var env = ProcessInfo.processInfo.environment   // git/python3/swiftc/launchctl PATH 보강
            env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:" + (env["PATH"] ?? "")
            p.environment = env
            let pipe = Pipe()
            p.standardOutput = pipe
            p.standardError = pipe
            do { try p.run() } catch {
                DispatchQueue.main.async { completion(-1, "실행 실패: \(error.localizedDescription)") }
                return
            }
            let killer = DispatchWorkItem { if p.isRunning { p.terminate() } }
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout, execute: killer)
            let data = pipe.fileHandleForReading.readDataToEndOfFile()  // waitUntilExit 전에 읽어 데드락 방지
            p.waitUntilExit()
            killer.cancel()
            let out = String(data: data, encoding: .utf8) ?? ""
            DispatchQueue.main.async { completion(p.terminationStatus, out) }
        }
    }

    func relaunch() {
        let candidates = ["/Applications/Lookout.app",
                          "\(NSHomeDirectory())/Applications/Lookout.app",
                          Bundle.main.bundlePath]
        let appPath = candidates.first { FileManager.default.fileExists(atPath: $0) } ?? Bundle.main.bundlePath
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = ["-c", "sleep 0.6; open \"\(appPath)\""]
        try? p.run()
        NSApp.terminate(nil)
    }

    func showProgress(_ title: String, _ sub: String) {
        let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 380, height: 110),
                         styleMask: [.titled], backing: .buffered, defer: false)
        w.title = "Lookout"
        w.center()
        let v = w.contentView!
        let spin = NSProgressIndicator(frame: NSRect(x: 22, y: 50, width: 26, height: 26))
        spin.style = .spinning
        spin.startAnimation(nil)
        v.addSubview(spin)
        let lbl = NSTextField(labelWithString: title)
        lbl.frame = NSRect(x: 60, y: 58, width: 300, height: 20)
        lbl.font = .boldSystemFont(ofSize: 14)
        v.addSubview(lbl)
        let sl = NSTextField(labelWithString: sub)
        sl.frame = NSRect(x: 60, y: 34, width: 300, height: 18)
        sl.textColor = .secondaryLabelColor
        sl.font = .systemFont(ofSize: 11)
        v.addSubview(sl)
        w.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        progressWin = w
    }

    func hideProgress() { progressWin?.orderOut(nil); progressWin = nil }

    func showAlert(_ title: String, _ info: String) {
        let a = NSAlert()
        a.messageText = title
        a.informativeText = info
        a.addButton(withTitle: "확인")
        a.runModal()
    }

    /// --check 출력의 들여쓴 커밋 줄에서 해시를 떼고 제목만 불릿으로.
    func commitSummary(_ out: String) -> String {
        out.split(separator: "\n").map(String.init)
            .filter { $0.hasPrefix("    ") }
            .map { line -> String in
                let t = line.trimmingCharacters(in: .whitespaces)   // "<hash> <subject>"
                if let sp = t.firstIndex(of: " ") { return "• " + String(t[t.index(after: sp)...]) }
                return "• " + t
            }
            .joined(separator: "\n")
    }

    func tail(_ s: String, _ n: Int = 14) -> String {
        s.split(separator: "\n").map(String.init).suffix(n).joined(separator: "\n")
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)  // 일반 앱 (Dock + 메뉴바)
app.run()
