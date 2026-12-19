import AppKit
import WebKit

// Ссылка мастера содержит одноразовый секрет. Она остаётся только в памяти.
struct WizardAddress {
    let url: URL

    init?(_ text: String) {
        guard text.range(of: #"\Ahttp://127\.0\.0\.1:[1-9][0-9]{0,4}/#[a-zA-Z0-9_-]{43}\z"#,
                         options: .regularExpression) != nil,
              let parsed = URL(string: text), let port = parsed.port, port <= 65535 else { return nil }
        url = parsed
    }

    func accepts(_ other: URL) -> Bool {
        other.scheme == url.scheme && other.host == url.host && other.port == url.port &&
            other.user == nil && other.password == nil && other.path == "/" && other.query == nil &&
            (other.fragment == nil || other.fragment == url.fragment)
    }

    static func telegram(_ url: URL) -> Bool {
        url.absoluteString.range(
            of: #"\Ahttps://t\.me/(?:BotFather|[A-Za-z0-9_]{1,64}\?start=[A-Za-z0-9_-]{1,64})\z"#,
            options: .regularExpression) != nil
    }
}

final class InstallView: NSView {
    let heading = NSTextField(labelWithString: "")
    let detail = NSTextField(wrappingLabelWithString: "")
    let spinner = NSProgressIndicator()
    let action = NSButton(title: "Закрыть", target: nil, action: nil)
    let retry = NSButton(title: "Повторить", target: nil, action: nil)
    private let stack = NSStackView()
    private let status = NSStackView()

    init() {
        super.init(frame: .zero)
        wantsLayer = true
        layer?.backgroundColor = NSColor(srgbRed: 0.953, green: 0.973, blue: 0.961, alpha: 1).cgColor
        let image = NSImageView(image: NSApp.applicationIconImage)
        image.imageScaling = .scaleProportionallyUpOrDown
        heading.font = .systemFont(ofSize: 28, weight: .semibold)
        heading.textColor = NSColor(srgbRed: 0.07, green: 0.22, blue: 0.20, alpha: 1)
        detail.font = .systemFont(ofSize: 15)
        detail.textColor = NSColor(srgbRed: 0.24, green: 0.36, blue: 0.33, alpha: 1)
        detail.alignment = .center
        detail.preferredMaxLayoutWidth = 475
        detail.maximumNumberOfLines = 5
        spinner.style = .spinning
        spinner.controlSize = .small
        status.orientation = .horizontal
        status.alignment = .centerY
        status.spacing = 10
        status.addArrangedSubview(spinner)
        status.addArrangedSubview(detail)
        let buttons = NSStackView(views: [action, retry])
        buttons.spacing = 8
        for button in [action, retry] {
            button.bezelStyle = .rounded
            button.controlSize = .large
            button.widthAnchor.constraint(greaterThanOrEqualToConstant: 104).isActive = true
        }
        retry.keyEquivalent = "\r"
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 14
        for view in [image, heading, status, buttons] as [NSView] { stack.addArrangedSubview(view) }
        stack.setCustomSpacing(32, after: status)
        stack.translatesAutoresizingMaskIntoConstraints = false
        addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: centerYAnchor, constant: 12),
            image.widthAnchor.constraint(equalToConstant: 130),
            image.heightAnchor.constraint(equalTo: image.widthAnchor),
            detail.widthAnchor.constraint(lessThanOrEqualToConstant: 475)
        ])
    }

    required init?(coder: NSCoder) { nil }

    func show(_ title: String, _ message: String, failed: Bool = false, closing: Bool = false) {
        heading.stringValue = title
        detail.stringValue = message
        retry.isHidden = !failed
        action.isEnabled = !closing
        action.title = failed ? "Закрыть" : "Отменить"
        if failed { spinner.stopAnimation(nil) } else { spinner.startAnimation(nil) }
        spinner.isHidden = failed
    }
}

// Оболочка работает дочерним процессом без эмулятора терминала. После установки
// она выполняет exec мастера, поэтому дескриптор процесса остаётся тем же.
final class Session {
    let process = Process()
    private let pipe = Pipe()
    private(set) var ready = false

    func launch(rollback: Bool, receive: @escaping (String) -> Void,
                finished: @escaping () -> Void) throws {
        guard let script = Bundle.main.url(forResource: "Install", withExtension: "command")
        else { throw CocoaError(.fileNoSuchFile) }
        process.executableURL = URL(fileURLWithPath: "/bin/zsh")
        process.arguments = ["-f", script.path] + (rollback ? ["--rollback"] : [])
        process.currentDirectoryURL = FileManager.default.homeDirectoryForCurrentUser
        var env = ProcessInfo.processInfo.environment
        env["REELS_MAC_APP"] = "1"
        env["REELS_MAC_PARENT_PID"] = String(getpid())
        env["LANG"] = "en_US.UTF-8"
        // Старая версия при откате может пытаться открыть обычный браузер.
        env["BROWSER"] = "/usr/bin/true %s"
        process.environment = env
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = pipe
        process.standardError = FileHandle.nullDevice
        try process.run()
        let input = pipe.fileHandleForReading
        DispatchQueue.global(qos: .userInitiated).async { [self] in
            var buffer = Data()
            while true {
                let chunk = input.availableData
                if chunk.isEmpty { break }
                buffer.append(chunk)
                while let end = buffer.firstIndex(of: 10) {
                    if end - buffer.startIndex <= 2048,
                       let line = String(data: buffer[..<end], encoding: .utf8) {
                        DispatchQueue.main.async { receive(line) }
                    }
                    buffer.removeSubrange(...end)
                }
                if buffer.count > 4096 { buffer.removeAll() }
            }
            process.waitUntilExit()
            DispatchQueue.main.async { finished() }
        }
    }

    func markReady() { ready = true }

    func stop() {
        guard process.isRunning else { return }
        let pid = process.processIdentifier
        // До запуска мастера останавливаем также скачивание и распаковку. Мастер
        // сам завершает планировщик, давая ему время закрыть базу и отпустить файлы.
        if !ready && pid > 1 && getpgid(pid) == pid {
            killpg(pid, SIGTERM)
        } else {
            process.terminate()
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + (ready ? 23 : 5)) { [weak self] in
            guard let self, self.process.isRunning, pid > 1 else { return }
            if getpgid(pid) == pid { killpg(pid, SIGKILL) } else { kill(pid, SIGKILL) }
        }
    }
}

final class ReelsApp: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate {
    private var window: NSWindow!
    private var install: InstallView!
    private var web: WKWebView?
    private var address: WizardAddress?
    private var session: Session?
    private var lastError: String?
    private var quitting = false
    private var rollingBack = false
    private var running = false
    private var offline = false
    private var rollbackItem: NSMenuItem!

    static func main() {
        let app = NSApplication.shared
        let delegate = ReelsApp()
        app.setActivationPolicy(.regular)
        app.delegate = delegate
        withExtendedLifetime(delegate) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMenu()
        let visible = NSScreen.main?.visibleFrame.size ?? NSSize(width: 1024, height: 768)
        let content = NSRect(x: 0, y: 0, width: min(960, visible.width - 30),
                             height: min(690, visible.height - 65))
        window = NSWindow(contentRect: content, styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "Reels"
        window.isRestorable = false
        window.isReleasedWhenClosed = false
        window.contentMinSize = NSSize(width: 760, height: 520)
        window.appearance = NSAppearance(named: .aqua)
        window.delegate = self
        install = InstallView()
        install.retry.target = self
        install.retry.action = #selector(retry)
        install.action.target = NSApp
        install.action.action = #selector(NSApplication.terminate(_:))
        window.contentView = install
        window.center()
        window.makeKeyAndOrderFront(nil)
        if #available(macOS 14.0, *) { NSApp.activate() }
        else { NSApp.activate(ignoringOtherApps: true) }
        start()
    }

    private func setupMenu() {
        let bar = NSMenu()
        let app = NSMenu(title: "Reels")
        bar.addItem(withTitle: app.title, action: nil, keyEquivalent: "").submenu = app
        app.addItem(withTitle: "О приложении Reels", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        rollbackItem = app.addItem(withTitle: "Вернуться к предыдущей версии…", action: #selector(rollback), keyEquivalent: "")
        rollbackItem.target = self
        app.addItem(.separator())
        app.addItem(withTitle: "Скрыть Reels", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        app.addItem(withTitle: "Завершить Reels", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let edit = NSMenu(title: "Правка")
        bar.addItem(withTitle: edit.title, action: nil, keyEquivalent: "").submenu = edit
        for (title, selector, key) in [("Отменить", "undo:", "z"), ("Повторить", "redo:", "Z"),
                                        ("Вырезать", "cut:", "x"), ("Скопировать", "copy:", "c"),
                                        ("Вставить", "paste:", "v"), ("Выбрать всё", "selectAll:", "a")] {
            edit.addItem(withTitle: title, action: Selector(selector), keyEquivalent: key)
        }
        let windows = NSMenu(title: "Окно")
        bar.addItem(withTitle: windows.title, action: nil, keyEquivalent: "").submenu = windows
        windows.addItem(withTitle: "Свернуть", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windows.addItem(withTitle: "Закрыть", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        NSApp.mainMenu = bar
        NSApp.windowsMenu = windows
    }

    private func start(rollback: Bool = false) {
        guard session == nil && !quitting else { return }
        running = false
        offline = false
        lastError = nil
        window.title = "Reels"
        window.contentView = install
        install.show("Запускаем Reels", "Проверяем установку на этом Mac…")
        let next = Session()
        session = next
        do {
            try next.launch(rollback: rollback, receive: { [weak self] line in
                self?.receive(line)
            }, finished: { [weak self] in self?.ended() })
        } catch {
            session = nil
            install.show("Не удалось открыть Reels", "Скопируйте приложение в «Программы» и повторите запуск.", failed: true)
        }
    }

    private func receive(_ line: String) {
        guard !quitting && !rollingBack else { return }
        if line.hasPrefix("REELS_ERROR ") {
            if lastError == nil { lastError = String(line.dropFirst(12).prefix(360)) }
            return
        }
        if line.hasPrefix("REELS_STAGE ") {
            switch line.dropFirst(12) {
            case "update": install.show("Запускаем Reels", "Проверяем обновления на GitHub…")
            case "download": install.show("Установка Reels", "Скачиваем файлы программы…")
            case "python": install.show("Установка Reels", "Готовим Python и библиотеки. Это может занять несколько минут.")
            case "browser": install.show("Установка Reels", "Загружаем отдельный браузер для работы с Instagram…")
            case "check": install.show("Установка Reels", "Проверяем компоненты и настройки…")
            case "start": install.show("Запускаем Reels", "Открываем мастер настройки…")
            case "offline": offline = true
            case "rollback": install.show("Возврат к предыдущей версии", "Проверяем совместимость данных…")
            case "running": running = true
            case "stopped": running = false
            default: break
            }
            return
        }
        // До появления приложения мастер передавал ссылку одной строкой.
        let text = line.hasPrefix("REELS_READY ") ? String(line.dropFirst(12)) : line
        if address == nil, let local = WizardAddress(text) {
            address = local
            session?.markReady()
            lastError = nil
            presentWizard(local)
        }
    }

    private func presentWizard(_ local: WizardAddress) {
        web?.navigationDelegate = nil
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        let view = WKWebView(frame: window.contentView!.bounds, configuration: configuration)
        view.navigationDelegate = self
        view.allowsBackForwardNavigationGestures = false
        web = view
        view.load(URLRequest(url: local.url))
    }

    func webView(_ view: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard view === web, let url = action.request.url else { decisionHandler(.cancel); return }
        if address?.accepts(url) == true && action.targetFrame?.isMainFrame == true {
            decisionHandler(.allow)
            return
        }
        decisionHandler(.cancel)
        if action.navigationType == .linkActivated && WizardAddress.telegram(url) {
            NSWorkspace.shared.open(url)
        }
    }

    func webView(_ view: WKWebView, didFinish navigation: WKNavigation!) {
        guard view === web, !quitting, !rollingBack else { return }
        window.title = offline ? "Reels — без обновления" : "Reels"
        window.contentView = view
        window.makeFirstResponder(view)
    }

    private func webError(_ view: WKWebView) {
        guard view === web && !quitting && !rollingBack else { return }
        window.contentView = install
        install.show("Не удалось открыть мастер", "Проверьте, что Reels работает, и повторите попытку.", failed: true)
    }

    func webView(_ view: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        webError(view)
    }
    func webView(_ view: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { webError(view) }
    func webViewWebContentProcessDidTerminate(_ view: WKWebView) { webError(view) }

    @objc private func retry() {
        if let local = address {
            install.show("Запускаем Reels", "Открываем мастер настройки…")
            presentWizard(local)
        } else { start() }
    }

    @objc private func rollback() {
        guard !quitting && !rollingBack && (session == nil || address != nil) else { return }
        let alert = NSAlert()
        alert.messageText = "Вернуться к предыдущей версии Reels?"
        alert.informativeText = "Сбор остановится. Данные и настройки останутся на этом Mac."
        alert.addButton(withTitle: "Вернуться")
        alert.addButton(withTitle: "Отмена")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        if let active = session {
            rollingBack = true
            stopping()
            active.stop()
        } else { start(rollback: true) }
    }

    private func stopping() {
        window.contentView = install
        install.show("Завершаем работу", "Останавливаем процессы Reels…", closing: true)
    }

    private func ended() {
        session = nil
        address = nil
        web?.navigationDelegate = nil
        web = nil
        running = false
        if quitting {
            NSApp.reply(toApplicationShouldTerminate: true)
        } else if rollingBack {
            rollingBack = false
            start(rollback: true)
        } else {
            window.contentView = install
            install.show("Не удалось запустить Reels", lastError ??
                "Проверьте подключение к интернету и убедитесь, что другая копия Reels закрыта.", failed: true)
        }
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        NSApp.terminate(self)
        return false
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let active = session else { return .terminateNow }
        if quitting { return .terminateLater }
        if running {
            let alert = NSAlert()
            alert.messageText = "Остановить парсер и закрыть Reels?"
            alert.informativeText = "Чтобы продолжить сбор, оставьте приложение открытым. Окно можно свернуть."
            alert.addButton(withTitle: "Оставить открытым")
            alert.addButton(withTitle: "Остановить и закрыть")
            if alert.runModal() != .alertSecondButtonReturn { return .terminateCancel }
            if session == nil { return .terminateNow }
        }
        quitting = true
        stopping()
        active.stop()
        return .terminateLater
    }
}
