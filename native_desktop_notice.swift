import AppKit
import Foundation
import UserNotifications

private let noticeExtension = "hengshi-notice"
private let noticeIDKey = "hengshiNoticeID"
private let detailAction = "HENGSHI_SHOW_DETAILS"
private let noticeCategory = "HENGSHI_DESKTOP_NOTICE"

private struct Notice: Decodable {
    let id: String
    let title: String
    let subtitle: String
    let body: String
    let sound: Bool
    let submitted_at: String?
    let url: String?

    var sourceURL: URL? {
        guard let url, let parts = URLComponents(string: url), parts.scheme == "http",
              parts.host == "127.0.0.1", parts.port == 8765,
              parts.user == nil, parts.password == nil else { return nil }
        return parts.url
    }

    var summary: String {
        let line = body.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        if line.count <= 90 { return line }
        return String(line.prefix(90)) + "…"
    }
}

private struct NoticeFiles {
    let folder = Bundle.main.bundleURL.deletingLastPathComponent()
        .appendingPathComponent("desktop-notices", isDirectory: true).resolvingSymlinksInPath()

    func file(for identifier: String) -> URL? {
        let bytes = identifier.utf8
        guard bytes.count == 32,
              bytes.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else { return nil }
        return folder.appendingPathComponent(identifier).appendingPathExtension(noticeExtension)
    }

    func validate(_ path: String) -> URL? {
        let candidate = URL(fileURLWithPath: path).standardizedFileURL
        guard candidate.pathExtension == noticeExtension,
              let canonical = file(for: candidate.deletingPathExtension().lastPathComponent),
              candidate.resolvingSymlinksInPath().path == canonical.path else { return nil }
        return canonical
    }

    func read(_ file: URL) -> Notice? {
        guard let validated = validate(file.path),
              let data = try? Data(contentsOf: validated),
              let notice = try? JSONDecoder().decode(Notice.self, from: data),
              self.file(for: notice.id)?.path == validated.path else { return nil }
        return notice
    }

    func writeReceipt(_ status: String, for file: URL) {
        do {
            try Data(status.utf8).write(to: file.appendingPathExtension("receipt"), options: .atomic)
        } catch {
            NSLog("衡势无法保存通知回执：%@", error.localizedDescription)
        }
    }
}

private final class NoticeApp: NSObject, NSApplicationDelegate, UNUserNotificationCenterDelegate {
    private let files = NoticeFiles()
    private let detailsPath: String?
    private lazy var notifications = UNUserNotificationCenter.current()
    private var waiting: [(Notice, URL)] = []
    private var checkingAuthorization = false
    private var detailWindow: NSWindow?
    private var detailSourceURL: URL?

    init(detailsPath: String?) {
        self.detailsPath = detailsPath
    }

    func applicationWillFinishLaunching(_ notification: Notification) {
        guard detailsPath == nil else { return }
        notifications.delegate = self
        let action = UNNotificationAction(identifier: detailAction, title: "查看完整内容", options: .foreground)
        notifications.setNotificationCategories([
            UNNotificationCategory(identifier: noticeCategory, actions: [action], intentIdentifiers: [])
        ])
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        guard let detailsPath else { return }
        guard let file = files.validate(detailsPath), let notice = files.read(file) else {
            NSApp.terminate(nil)
            return
        }
        showDetails(title: notice.title, subtitle: notice.subtitle, body: notice.body,
                    time: notice.submitted_at, sourceURL: notice.sourceURL)
    }

    func application(_ sender: NSApplication, openFiles filenames: [String]) {
        for name in filenames {
            guard let file = files.validate(name) else { continue }
            if let notice = files.read(file) {
                waiting.append((notice, file))
            } else {
                files.writeReceipt("rejected", for: file)
            }
        }
        sender.reply(toOpenOrPrint: .success)
        checkAuthorization()
    }

    private func checkAuthorization() {
        guard !checkingAuthorization, !waiting.isEmpty else { return }
        checkingAuthorization = true
        let center = notifications
        center.getNotificationSettings { settings in
            if settings.authorizationStatus == .notDetermined {
                center.requestAuthorization(options: [.alert, .sound]) { granted, _ in
                    DispatchQueue.main.async { self.submitWaiting(authorized: granted) }
                }
            } else {
                let granted = settings.authorizationStatus != .denied
                DispatchQueue.main.async { self.submitWaiting(authorized: granted) }
            }
        }
    }

    private func submitWaiting(authorized: Bool) {
        let pending = waiting
        waiting.removeAll()
        checkingAuthorization = false
        for (notice, file) in pending {
            guard authorized else {
                files.writeReceipt("rejected", for: file)
                continue
            }
            let content = UNMutableNotificationContent()
            content.title = notice.title
            content.subtitle = notice.subtitle
            content.body = notice.summary
            content.categoryIdentifier = noticeCategory
            content.userInfo = [noticeIDKey: notice.id]
            if notice.sound { content.sound = .default }
            let request = UNNotificationRequest(identifier: notice.id, content: content, trigger: nil)
            let receiptFiles = files
            notifications.add(request) { error in
                receiptFiles.writeReceipt(error == nil ? "submitted" : "rejected", for: file)
            }
        }
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completion: @escaping (UNNotificationPresentationOptions) -> Void) {
        let options: UNNotificationPresentationOptions = [.banner, .list]
        completion(notification.request.content.sound == nil ? options : [options, .sound])
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                                withCompletionHandler completion: @escaping () -> Void) {
        guard response.actionIdentifier == UNNotificationDefaultActionIdentifier ||
              response.actionIdentifier == detailAction else {
            completion()
            return
        }
        let content = response.notification.request.content
        let id = content.userInfo[noticeIDKey] as? String
        DispatchQueue.main.async {
            if let id, let file = self.files.file(for: id), let notice = self.files.read(file) {
                self.showDetails(title: notice.title, subtitle: notice.subtitle, body: notice.body,
                                 time: notice.submitted_at, sourceURL: notice.sourceURL)
            } else {
                self.showDetails(title: content.title, subtitle: content.subtitle,
                                 body: content.body + "\n\n未找到这条提醒保存的完整内容。",
                                 time: nil, sourceURL: nil)
            }
            completion()
        }
    }

    private func showDetails(title: String, subtitle: String, body: String, time: String?, sourceURL: URL?) {
        let window: NSWindow
        if let current = detailWindow {
            window = current
        } else {
            window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 680, height: 520),
                              styleMask: [.titled, .closable, .miniaturizable, .resizable],
                              backing: .buffered, defer: false)
            window.isReleasedWhenClosed = false
            window.contentMinSize = NSSize(width: 360, height: 240)
            window.center()
            detailWindow = window
        }
        window.title = "衡势 · 通知详情"
        detailSourceURL = sourceURL

        let scroll = NSScrollView()
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        scroll.borderType = .noBorder
        let text = NSTextView(frame: scroll.contentView.bounds)
        text.isEditable = false
        text.isVerticallyResizable = true
        text.autoresizingMask = [.width]
        text.textContainer?.widthTracksTextView = true
        text.textContainerInset = NSSize(width: 24, height: 20)
        scroll.documentView = text

        let contents = NSMutableAttributedString()
        contents.append(NSAttributedString(string: title + "\n",
            attributes: [.font: NSFont.boldSystemFont(ofSize: 19), .foregroundColor: NSColor.labelColor]))
        let caption = [subtitle, time ?? ""].filter { !$0.isEmpty }.joined(separator: " · ")
        if !caption.isEmpty {
            contents.append(NSAttributedString(string: caption + "\n",
                attributes: [.font: NSFont.systemFont(ofSize: 13), .foregroundColor: NSColor.secondaryLabelColor]))
        }
        contents.append(NSAttributedString(string: "\n" + body,
            attributes: [.font: NSFont.systemFont(ofSize: 15), .foregroundColor: NSColor.labelColor]))
        text.textStorage?.setAttributedString(contents)

        let container = NSView()
        scroll.translatesAutoresizingMaskIntoConstraints = false
        container.addSubview(scroll)
        NSLayoutConstraint.activate([
            scroll.topAnchor.constraint(equalTo: container.topAnchor),
            scroll.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: container.trailingAnchor)
        ])
        if sourceURL != nil {
            let button = NSButton(title: "在衡势查看", target: self, action: #selector(openSource))
            button.translatesAutoresizingMaskIntoConstraints = false
            container.addSubview(button)
            NSLayoutConstraint.activate([
                button.topAnchor.constraint(equalTo: scroll.bottomAnchor, constant: 8),
                button.trailingAnchor.constraint(equalTo: container.trailingAnchor, constant: -20),
                button.bottomAnchor.constraint(equalTo: container.bottomAnchor, constant: -12)
            ])
        } else {
            scroll.bottomAnchor.constraint(equalTo: container.bottomAnchor).isActive = true
        }
        window.contentView = container
        window.makeKeyAndOrderFront(nil)
        NSApp.activate()
        text.scrollRangeToVisible(NSRange(location: 0, length: 0))
    }

    @objc private func openSource() {
        if let detailSourceURL { NSWorkspace.shared.open(detailSourceURL) }
    }
}

let arguments = CommandLine.arguments
let previewPath = arguments.count == 3 && arguments[1] == "--show-details" ? arguments[2] : nil
let application = NSApplication.shared
private let delegate = NoticeApp(detailsPath: previewPath)
application.setActivationPolicy(.accessory)
application.delegate = delegate
application.run()
