import UIKit
import WebKit
import AVFoundation
import AVKit
import Network

/// GlobaleSIM Mobile home for iPhone.
///
/// Shows globalesim.tel/app.php?mobile (home with data left, keypad, calls, texts, My plan) — the same screens
/// as the Android GlobaleSIM Mobile app — and gives the page the same small bridge, `window.GlobaleSIM`:
///   - deviceInfo()        → JSON about this phone (built in at page start, so it stays synchronous)
///   - installToPhone(ac)  → opens Apple's eSIM installer with the plan (iOS 17.4+), else copies the code
///   - openDataSettings()  → how to keep cellular data for calls
///   - copy(text), openExternal(url)
/// Calling uses the page's web phone (WebRTC) while the app is open; when it is closed, the voice server sends
/// an Apple push ("Incoming call") and the app signs in again as soon as it is opened.
/// The page also hears whether the phone is on Wi-Fi or cellular (window.gsVoiceEvent {type:"net"}).
/// Only pages on globalesim.tel may use the bridge; every other link (and links marked ext=1) opens in Safari.
final class MobileViewController: UIViewController, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler {

    static let homeURL = URL(string: "https://globalesim.tel/app.php?mobile")!
    static let storeHost = "globalesim.tel"
    static weak var current: MobileViewController?

    static let blue = UIColor(red: 0x0B / 255, green: 0x3D / 255, blue: 0x91 / 255, alpha: 1)
    static let green = UIColor(red: 0x12 / 255, green: 0xA1 / 255, blue: 0x50 / 255, alpha: 1)

    private var web: WKWebView!
    private let progress = UIProgressView(progressViewStyle: .bar)
    private let offline = UIStackView()
    private let bottomFill = UIView()
    private var progressObs: NSKeyValueObservation?
    private var pending: URL?
    private weak var bridgeUCC: WKUserContentController?
    private let pathMon = NWPathMonitor()
    private var net = "wifi"

    override var preferredStatusBarStyle: UIStatusBarStyle { .lightContent }
    override var supportedInterfaceOrientations: UIInterfaceOrientationMask { .portrait }

    override func viewDidLoad() {
        super.viewDidLoad()
        Self.current = self
        view.backgroundColor = Self.blue

        let cfg = WKWebViewConfiguration()
        cfg.allowsInlineMediaPlayback = true                       // call audio and ringtone play inside the page
        cfg.mediaTypesRequiringUserActionForPlayback = []
        // GlobaleSIMApp = inside our app, GlobaleSIMiOS = iPhone (no purchases in the app), GlobaleSIMMobile = this app
        cfg.applicationNameForUserAgent = "GlobaleSIMApp/1 GlobaleSIMiOS/1 GlobaleSIMMobile/1"
        let ucc = WKUserContentController()
        ucc.add(WeakHandler(self), name: "gs")
        ucc.addUserScript(WKUserScript(source: bridgeJS(), injectionTime: .atDocumentStart, forMainFrameOnly: true))
        cfg.userContentController = ucc
        bridgeUCC = ucc

        web = WKWebView(frame: .zero, configuration: cfg)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.allowsBackForwardNavigationGestures = false            // the page has its own tabs; a swipe would leave them
        web.scrollView.contentInsetAdjustmentBehavior = .never      // the page fills the space between the status bar and the home bar
        web.scrollView.bounces = false
        web.isOpaque = false
        web.backgroundColor = UIColor(red: 0xF5 / 255, green: 0xF8 / 255, blue: 0xFC / 255, alpha: 1)
        if #available(iOS 16.4, *) { web.isInspectable = false }

        bottomFill.backgroundColor = .white                         // under the page's tab bar, behind the home bar
        [bottomFill, web, progress].forEach { $0.translatesAutoresizingMaskIntoConstraints = false; view.addSubview($0) }
        progress.progressTintColor = Self.green
        let safe = view.safeAreaLayoutGuide
        NSLayoutConstraint.activate([
            web.topAnchor.constraint(equalTo: safe.topAnchor),
            web.bottomAnchor.constraint(equalTo: safe.bottomAnchor),
            web.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            web.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            bottomFill.topAnchor.constraint(equalTo: safe.bottomAnchor),
            bottomFill.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            bottomFill.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            bottomFill.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            progress.topAnchor.constraint(equalTo: safe.topAnchor),
            progress.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            progress.trailingAnchor.constraint(equalTo: view.trailingAnchor),
        ])
        progressObs = web.observe(\.estimatedProgress) { [weak self] w, _ in
            self?.progress.progress = Float(w.estimatedProgress)
            self?.progress.isHidden = w.estimatedProgress >= 1
        }
        buildOffline()
        watchNetwork()
        web.load(URLRequest(url: pending ?? Self.homeURL))
        pending = nil
    }

    deinit { pathMon.cancel() }

    // MARK: Wi-Fi or cellular (the page shows it and saves data on cellular)
    private func watchNetwork() {
        pathMon.pathUpdateHandler = { [weak self] p in
            let n = p.status != .satisfied ? "none" : (p.usesInterfaceType(.wifi) || p.usesInterfaceType(.wiredEthernet)) ? "wifi"
                : p.usesInterfaceType(.cellular) ? "cell" : "other"
            DispatchQueue.main.async { self?.net = n; self?.sendNet() }
        }
        pathMon.start(queue: DispatchQueue(label: "gsm.net"))
    }

    private func sendNet() {
        guard let web, Self.isStore(web.url) else { return }
        web.evaluateJavaScript("window.gsVoiceEvent && window.gsVoiceEvent({type:'net',net:'\(net)'})", completionHandler: nil)
    }

    // MARK: deep links
    func open(deepLink url: URL) {
        guard url.scheme == "globalesimmobile" || url.scheme == "globalesim" else { return }
        var target = Self.homeURL
        if url.host == "order", let t = url.pathComponents.last, t.range(of: "^[a-f0-9]{32}$", options: .regularExpression) != nil {
            target = URL(string: "https://globalesim.tel/app.php?order=\(t)")!
        } else if url.host == "texts" {
            target = URL(string: "\(Self.homeURL.absoluteString)&tab=texts")!
        } else {
            // fresh page: iOS leaves the paused web phone without microphone/speaker after the background
            if Date().timeIntervalSince(lastHomeLoad) < 3 { return }
        }
        lastHomeLoad = Date()
        if web == nil { pending = target } else { web.load(URLRequest(url: target)) }
    }

    private var lastHomeLoad = Date.distantPast

    /// Back from the background: start the Mobile screens fresh (working call audio); a short trip just signs in again.
    func resumed(after seconds: TimeInterval) {
        guard let web, let cur = web.url, Self.isStore(cur) else { return }
        sendNet()
        if seconds > 3, cur.query?.contains("mobile") == true {
            if Date().timeIntervalSince(lastHomeLoad) < 3 { return }
            lastHomeLoad = Date(); web.reload()
        } else { wake() }
    }

    /// The calling engine signs in again right away (after the background, or when a call alert arrives).
    func wake() {
        guard let web, Self.isStore(web.url) else { return }
        web.evaluateJavaScript("window.GSWake && window.GSWake()", completionHandler: nil)
    }

    /// Apple gave this iPhone its push address: the page sends it to the voice server.
    func pushToken(_ hex: String) {
        guard let web, Self.isStore(web.url), hex.range(of: "^[0-9a-f]{64,200}$", options: .regularExpression) != nil else { return }
        web.evaluateJavaScript("window.GSPushToken='\(hex)';window.dispatchEvent(new CustomEvent('gs-push',{detail:'\(hex)'}))", completionHandler: nil)
    }

    // MARK: the bridge
    private func bridgeJS() -> String {
        let v = ProcessInfo.processInfo.operatingSystemVersion
        let info: [String: Any] = [
            "esim": true,                 // every iPhone that runs this app (XS and newer) has eSIM
            "ios": "\(v.majorVersion).\(v.minorVersion)",
            "model": UIDevice.current.model,
            "app": 1,
            "mobile": true,
            "platform": "ios",
            "voice": false,               // calls use the page's web phone (WebRTC) while the app is open
            "mic": true,
            "net": net,
            "cardManager": false,
            "esimLink": v.majorVersion > 17 || (v.majorVersion == 17 && v.minorVersion >= 4),
            "pushToken": UserDefaults.standard.string(forKey: AppDelegate.tokenKey) ?? "",
        ]
        let json = String(data: try! JSONSerialization.data(withJSONObject: info), encoding: .utf8)!
        return """
        (function () {
          if (location.protocol !== 'https:' || !/(^|\\.)globalesim\\.tel$/.test(location.hostname)) return;
          const post = (fn, arg) => window.webkit.messageHandlers.gs.postMessage({ fn: fn, arg: String(arg == null ? '' : arg) });
          window.GlobaleSIM = {
            deviceInfo: () => JSON.stringify(\(json)),
            copy: t => post('copy', t),
            installToPhone: ac => post('installToPhone', ac),
            openDataSettings: () => post('dataSettings', ''),
            openExternal: u => post('openExternal', u),
            audioSpeaker: on => post('speaker', on ? '1' : '0'),
            audioPicker: () => post('audioPicker', ''),
          };
        })();
        """
    }

    func userContentController(_ ucc: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.frameInfo.isMainFrame, Self.isStore(message.frameInfo.request.url ?? web.url),
              let body = message.body as? [String: Any], let fn = body["fn"] as? String else { return }
        let arg = (body["arg"] as? String) ?? ""
        switch fn {
        case "copy":
            UIPasteboard.general.string = String(arg.prefix(500)); toast("Copied")
        case "installToPhone":
            installToPhone(arg)
        case "dataSettings":
            dataSettings()
        case "speaker":                   // call on the loudspeaker, or back to the earpiece / AirPods
            let ses = AVAudioSession.sharedInstance()
            if arg == "1" { try? ses.overrideOutputAudioPort(.speaker) } else { try? ses.overrideOutputAudioPort(.none) }
        case "audioPicker":               // Apple's own list: iPhone / Speaker / AirPods / car
            showAudioPicker()
        case "openExternal":
            if let u = URL(string: arg), u.scheme == "https" { UIApplication.shared.open(u) }
        default: break
        }
    }

    private let routePicker = AVRoutePickerView(frame: CGRect(x: 0, y: 0, width: 1, height: 1))
    private func showAudioPicker() {
        if routePicker.superview == nil { routePicker.alpha = 0.02; view.addSubview(routePicker) }
        (routePicker.subviews.first { $0 is UIButton } as? UIButton)?.sendActions(for: .touchUpInside)
    }

    private func installToPhone(_ ac: String) {
        guard ac.hasPrefix("LPA:1$"), ac.count < 300 else { return toast("Invalid activation code") }
        UIPasteboard.general.string = ac
        // Apple's eSIM install link (iOS 17.4+): opens Settings → Add eSIM with the plan filled in.
        var c = URLComponents(string: "https://esimsetup.apple.com/esim_qrcode_provisioning")!
        c.queryItems = [URLQueryItem(name: "carddata", value: ac)]
        if #available(iOS 17.4, *), let u = c.url {
            UIApplication.shared.open(u) { ok in if !ok { self.manualInstall() } }
        } else {
            manualInstall()
        }
    }

    private func manualInstall() {
        let a = UIAlertController(title: "Install your eSIM",
            message: "Your code is copied.\n\nOpen Settings → Cellular (or Mobile Data) → Add eSIM → Use QR Code → Enter Details Manually, then paste the code.",
            preferredStyle: .alert)
        a.addAction(UIAlertAction(title: "Open Settings", style: .default) { _ in
            if let u = URL(string: UIApplication.openSettingsURLString) { UIApplication.shared.open(u) }
        })
        a.addAction(UIAlertAction(title: "OK", style: .cancel))
        present(a, animated: true)
    }

    /// iPhones have no link straight to "cellular data per app", so say where it is.
    private func dataSettings() {
        let a = UIAlertController(title: "Save your data for calls",
            message: "Open the Settings app → Cellular (or Mobile Data). Scroll down to the list of apps and turn off cellular data for video and social apps you don't need away from Wi-Fi. Keep GlobaleSIM Mobile on.",
            preferredStyle: .alert)
        a.addAction(UIAlertAction(title: "OK", style: .default))
        present(a, animated: true)
    }

    // MARK: navigation — our pages stay in the app, everything else (and ext=1 links) opens in Safari
    private static func isStore(_ u: URL?) -> Bool {
        guard let u, u.scheme == "https", let h = u.host?.lowercased() else { return false }
        return h == storeHost || h == "www.\(storeHost)"
    }

    private static func wantsOutside(_ u: URL) -> Bool {
        URLComponents(url: u, resolvingAgainstBaseURL: false)?.queryItems?.contains { $0.name == "ext" && $0.value == "1" } == true
    }

    func webView(_ w: WKWebView, decidePolicyFor a: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let u = a.request.url else { return decisionHandler(.cancel) }
        if u.scheme == "about" || u.scheme == "blob" || u.scheme == "data" { return decisionHandler(.allow) }
        if u.scheme == "globalesimmobile" || u.scheme == "globalesim" { open(deepLink: u); return decisionHandler(.cancel) }
        if a.targetFrame?.isMainFrame == false && u.scheme == "https" { return decisionHandler(.allow) }   // embedded frames
        if Self.isStore(u) && !Self.wantsOutside(u) { return decisionHandler(.allow) }
        if ["https", "http", "mailto", "tel", "sms"].contains(u.scheme ?? "") { UIApplication.shared.open(u) }
        decisionHandler(.cancel)
    }

    // target=_blank links: ours here, others in Safari
    func webView(_ w: WKWebView, createWebViewWith c: WKWebViewConfiguration, for a: WKNavigationAction, windowFeatures f: WKWindowFeatures) -> WKWebView? {
        if let u = a.request.url {
            if Self.isStore(u) && !Self.wantsOutside(u) { w.load(a.request) } else if u.scheme == "https" { UIApplication.shared.open(u) }
        }
        return nil
    }

    // Microphone for calls: only our own pages may ask (iOS still shows its own permission prompt the first time)
    @available(iOS 15.0, *)
    func webView(_ w: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin, initiatedByFrame frame: WKFrameInfo,
                 type: WKMediaCaptureType, decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        let ours = origin.protocol == "https" && (origin.host == Self.storeHost || origin.host == "www.\(Self.storeHost)")
        decisionHandler(ours && type == .microphone ? .grant : .deny)
    }

    func webView(_ w: WKWebView, runJavaScriptAlertPanelWithMessage m: String, initiatedByFrame f: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let a = UIAlertController(title: nil, message: m, preferredStyle: .alert)
        a.addAction(UIAlertAction(title: "OK", style: .default) { _ in completionHandler() })
        present(a, animated: true)
    }

    func webView(_ w: WKWebView, runJavaScriptConfirmPanelWithMessage m: String, initiatedByFrame f: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let a = UIAlertController(title: nil, message: m, preferredStyle: .alert)
        a.addAction(UIAlertAction(title: "Cancel", style: .cancel) { _ in completionHandler(false) })
        a.addAction(UIAlertAction(title: "OK", style: .default) { _ in completionHandler(true) })
        present(a, animated: true)
    }

    func webView(_ w: WKWebView, didStartProvisionalNavigation n: WKNavigation!) {
        if let ucc = bridgeUCC {   // keep the device info current (push address and network may have changed)
            ucc.removeAllUserScripts()
            ucc.addUserScript(WKUserScript(source: bridgeJS(), injectionTime: .atDocumentStart, forMainFrameOnly: true))
        }
    }

    func webView(_ w: WKWebView, didFinish n: WKNavigation!) { offline.isHidden = true; sendNet() }
    func webView(_ w: WKWebView, didFail n: WKNavigation!, withError e: Error) { failed(e) }
    func webView(_ w: WKWebView, didFailProvisionalNavigation n: WKNavigation!, withError e: Error) { failed(e) }
    func webViewWebContentProcessDidTerminate(_ w: WKWebView) { w.reload() }

    private func failed(_ e: Error) {
        if (e as NSError).code == NSURLErrorCancelled { return }
        offline.isHidden = false
    }

    @objc private func reload(_ s: Any?) {
        offline.isHidden = true
        if web.url == nil { web.load(URLRequest(url: Self.homeURL)) } else { web.reload() }
    }

    private func buildOffline() {
        let box = UIView(); box.backgroundColor = Self.blue
        let t = UILabel(); t.text = "No connection"; t.font = .boldSystemFont(ofSize: 20); t.textColor = .white
        let s = UILabel(); s.text = "Check your Wi-Fi or cellular data and try again."; s.textColor = UIColor(white: 1, alpha: 0.75); s.numberOfLines = 0; s.textAlignment = .center
        let b = UIButton(type: .system); b.setTitle("Try again", for: .normal); b.titleLabel?.font = .boldSystemFont(ofSize: 17)
        b.tintColor = .white; b.backgroundColor = Self.green; b.layer.cornerRadius = 14
        b.contentEdgeInsets = UIEdgeInsets(top: 12, left: 28, bottom: 12, right: 28)
        b.addTarget(self, action: #selector(reload(_:)), for: .touchUpInside)
        [t, s, b].forEach(offline.addArrangedSubview)
        offline.axis = .vertical; offline.spacing = 12; offline.alignment = .center; offline.isHidden = true
        offline.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(offline)
        NSLayoutConstraint.activate([
            offline.centerXAnchor.constraint(equalTo: view.centerXAnchor),
            offline.centerYAnchor.constraint(equalTo: view.centerYAnchor),
            offline.widthAnchor.constraint(lessThanOrEqualTo: view.widthAnchor, constant: -48),
        ])
        // cover the page while offline so the message is readable
        offline.layoutMargins = .zero
        offline.insertSubview(box, at: 0)
        box.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            box.topAnchor.constraint(equalTo: offline.topAnchor, constant: -28),
            box.bottomAnchor.constraint(equalTo: offline.bottomAnchor, constant: 28),
            box.leadingAnchor.constraint(equalTo: offline.leadingAnchor, constant: -28),
            box.trailingAnchor.constraint(equalTo: offline.trailingAnchor, constant: 28),
        ])
        box.layer.cornerRadius = 22
    }

    private func toast(_ text: String) {
        let l = PaddedLabel(); l.text = text; l.numberOfLines = 0; l.textAlignment = .center
        l.textColor = .white; l.font = .systemFont(ofSize: 15, weight: .semibold)
        l.backgroundColor = UIColor(white: 0.1, alpha: 0.92); l.layer.cornerRadius = 12; l.clipsToBounds = true
        l.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(l)
        NSLayoutConstraint.activate([
            l.centerXAnchor.constraint(equalTo: view.centerXAnchor),
            l.bottomAnchor.constraint(equalTo: view.safeAreaLayoutGuide.bottomAnchor, constant: -90),
            l.widthAnchor.constraint(lessThanOrEqualTo: view.widthAnchor, constant: -48),
        ])
        UIView.animate(withDuration: 0.3, delay: 2.2, options: []) { l.alpha = 0 } completion: { _ in l.removeFromSuperview() }
    }
}

/// Keeps WKUserContentController from holding the view controller forever.
private final class WeakHandler: NSObject, WKScriptMessageHandler {
    weak var target: WKScriptMessageHandler?
    init(_ t: WKScriptMessageHandler) { target = t }
    func userContentController(_ c: WKUserContentController, didReceive m: WKScriptMessage) { target?.userContentController(c, didReceive: m) }
}

private final class PaddedLabel: UILabel {
    override func drawText(in r: CGRect) { super.drawText(in: r.insetBy(dx: 16, dy: 10)) }
    override var intrinsicContentSize: CGSize { let s = super.intrinsicContentSize; return CGSize(width: s.width + 32, height: s.height + 20) }
}
