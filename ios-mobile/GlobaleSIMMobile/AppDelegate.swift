import UIKit
import UserNotifications

/// GlobaleSIM Mobile for iPhone — the phone-plan app (same screens as the Android GlobaleSIM Mobile app).
@main
final class AppDelegate: UIResponder, UIApplicationDelegate, UNUserNotificationCenterDelegate {
    static let tokenKey = "gsm.pushToken"

    func application(_ application: UIApplication,
                     didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]?) -> Bool {
        // "Incoming call" alerts while the app is closed: the voice server sends an Apple push before it rings.
        let nc = UNUserNotificationCenter.current()
        nc.delegate = self
        nc.requestAuthorization(options: [.alert, .sound, .badge]) { ok, _ in
            if ok { DispatchQueue.main.async { application.registerForRemoteNotifications() } }
        }
        return true
    }

    func application(_ application: UIApplication, didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data) {
        let hex = deviceToken.map { String(format: "%02x", $0) }.joined()
        UserDefaults.standard.set(hex, forKey: Self.tokenKey)
        MobileViewController.current?.pushToken(hex)
    }

    func application(_ application: UIApplication, didFailToRegisterForRemoteNotificationsWithError error: Error) {
        NSLog("GlobaleSIM Mobile: push registration failed: \(error)")
    }

    // A call alert while the app is open: no banner (the app rings itself) — just make sure it is signed in right now.
    func userNotificationCenter(_ c: UNUserNotificationCenter, willPresent n: UNNotification,
                                withCompletionHandler done: @escaping (UNNotificationPresentationOptions) -> Void) {
        if n.request.content.userInfo["call"] != nil {
            MobileViewController.current?.wake()
            done([])
        } else {
            done([.banner, .sound, .list])
        }
    }

    // The person tapped the alert: open the app's home, signed in, so the call rings here.
    func userNotificationCenter(_ c: UNUserNotificationCenter, didReceive r: UNNotificationResponse,
                                withCompletionHandler done: @escaping () -> Void) {
        let info = r.notification.request.content.userInfo
        let u = URL(string: info["text"] != nil ? "globalesimmobile://texts" : "globalesimmobile://phone")!
        if let vc = MobileViewController.current { vc.open(deepLink: u) } else { SceneDelegate.pendingLink = u }
        done()
    }

    func application(_ application: UIApplication, configurationForConnecting connectingSceneSession: UISceneSession,
                     options: UIScene.ConnectionOptions) -> UISceneConfiguration {
        UISceneConfiguration(name: "Default", sessionRole: connectingSceneSession.role)
    }
}

final class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    static var pendingLink: URL?
    var window: UIWindow?
    private var home: MobileViewController?

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options connectionOptions: UIScene.ConnectionOptions) {
        guard let ws = scene as? UIWindowScene else { return }
        let vc = MobileViewController()
        home = vc
        let w = UIWindow(windowScene: ws)
        w.rootViewController = vc
        w.makeKeyAndVisible()
        window = w
        if let url = connectionOptions.urlContexts.first?.url ?? Self.pendingLink { vc.open(deepLink: url); Self.pendingLink = nil }
    }

    // globalesimmobile://phone, globalesimmobile://texts, globalesimmobile://order/<token> (back from PayPal in Safari)
    func scene(_ scene: UIScene, openURLContexts URLContexts: Set<UIOpenURLContext>) {
        if let url = URLContexts.first?.url { home?.open(deepLink: url) }
    }

    private var wentAway: Date?
    func sceneDidEnterBackground(_ scene: UIScene) { wentAway = Date() }

    // Back from the background: iOS paused the calling engine — start it fresh so calls have sound.
    func sceneDidBecomeActive(_ scene: UIScene) {
        if let u = Self.pendingLink { home?.open(deepLink: u); Self.pendingLink = nil; wentAway = nil; return }
        let away = wentAway.map { Date().timeIntervalSince($0) } ?? 0
        wentAway = nil
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { [weak self] in self?.home?.resumed(after: away) }
    }
}
