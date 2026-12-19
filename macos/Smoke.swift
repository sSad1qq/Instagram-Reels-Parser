// Отдельная точка входа для проверки окна. В дистрибутив не входит.
import AppKit
import WebKit

@main
struct Smoke {
    static var testing = false

    static func fail(_ message: String) -> Never {
        FileHandle.standardError.write(Data((message + "\n").utf8))
        exit(1)
    }

    static func main() {
        let token = String(repeating: "a", count: 43)
        guard let local = WizardAddress("http://127.0.0.1:8123/#" + token),
              local.accepts(URL(string: "http://127.0.0.1:8123/")!),
              !local.accepts(URL(string: "http://127.0.0.1:8124/")!),
              !local.accepts(URL(string: "https://example.org/")!),
              WizardAddress("http://example.org:8123/#" + token) == nil,
              WizardAddress.telegram(URL(string: "https://t.me/BotFather")!),
              !WizardAddress.telegram(URL(string: "https://t.me.example.org/BotFather")!)
        else { fail("Ошибка проверки адресов") }
        guard let path = ProcessInfo.processInfo.environment["REELS_SMOKE_HOME"],
              path == ProcessInfo.processInfo.environment["HOME"] else { fail("Нет тестового профиля") }
        let terminal = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.Terminal")
        let deadline = Date().addingTimeInterval(60)
        Timer.scheduledTimer(withTimeInterval: 0.3, repeats: true) { timer in
            if Date() > deadline { fail("Мастер не открылся за минуту") }
            for app in NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.Terminal") {
                if !terminal.contains(app) { fail("Запущен Терминал") }
            }
            guard !testing, let window = NSApp.windows.first(where: { $0.title == "Reels" }) else { return }
            if let progress = window.contentView as? InstallView {
                if !progress.retry.isHidden { fail(progress.heading.stringValue) }
                return
            }
            guard let web = window.contentView as? WKWebView else { return }
            testing = true
            web.evaluateJavaScript("""
                document.documentElement.classList.contains('mac-app') &&
                !document.getElementById('screens').hidden && location.hash === '' &&
                document.getElementById('error').hidden && document.getElementById('login').offsetWidth > 0
                """) { result, _ in
                guard result as? Bool == true else { testing = false; return }
                timer.invalidate()
                DispatchQueue.main.asyncAfter(deadline: .now() + 1) {
                    web.takeSnapshot(with: nil) { image, _ in
                        guard let data = image?.tiffRepresentation,
                              let png = NSBitmapImageRep(data: data)?.representation(using: .png, properties: [:])
                        else { fail("Нет снимка мастера") }
                        let home = URL(fileURLWithPath: path)
                        do { try png.write(to: home.appendingPathComponent("wizard.png")) }
                        catch { fail("Не удалось сохранить снимок") }
                        window.performClose(nil)
                    }
                }
            }
        }
        ReelsApp.main()
    }
}
