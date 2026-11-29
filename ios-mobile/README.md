# GlobaleSIM Mobile — iPhone app

The phone-plan app (same screens as the Android **GlobaleSIM Mobile** app): `app.php?mobile` on globalesim.tel
inside an iPhone app, in the Mobile blue and green.

| | Android GlobaleSIM Mobile | iPhone GlobaleSIM Mobile |
|---|---|---|
| Home: number, data left, minutes, recent calls | ✓ | ✓ |
| Keypad, call screen, mute, hold, in-call keypad | ✓ native engine | ✓ web phone (WebRTC) while the app is open |
| Ring when the app is closed | ✓ rings | ✓ "Incoming call" alert (Apple push) → tap to answer |
| Texts (receive) | ✓ | ✓ |
| Mexican number (shown, calls ring here) | ✓ add / remove | ✓ shown; adding one is done on the website |
| + Add data, change plan, billing | ✓ | ✗ hidden (App Store rule 3.1.1 — no purchases inside the iPhone app) |
| Wi-Fi / cellular badge | ✓ | ✓ |
| 911 with location | ✓ | ✓ |

```
ios-mobile/
├── project.yml                       → Xcode project (XcodeGen, in GitHub Actions)
├── GlobaleSIMMobile/
│   ├── AppDelegate.swift             app, call alerts (push), deep links globalesimmobile://phone|texts
│   ├── MobileViewController.swift    web view + window.GlobaleSIM bridge, Wi-Fi/cellular watcher
│   ├── Info.plist                    name, microphone + location texts, portrait only
│   └── Assets.xcassets               icon (blue + green globe, same as the Play Store icon)
└── fastlane/metadata                 App Store listing text + App Review notes
.github/workflows/ios-mobile.yml          builds on every push to ios-mobile/ → TestFlight
.github/workflows/ios-mobile-listing.yml   uploads the listing text + screenshots (run by hand)
```

Bundle ID **tel.globalesim.mobile**. It uses the same four GitHub secrets as the GlobaleSIM iPhone app
(`APPSTORE_KEY_ID`, `APPSTORE_ISSUER_ID`, `APPSTORE_KEY_P8`, `APPLE_TEAM_ID`) — nothing new to add.

## One-time setup in Apple's sites
1. **developer.apple.com → Certificates, Identifiers & Profiles → Identifiers → +** → App IDs → App:
   Description *GlobaleSIM Mobile*, Bundle ID (Explicit) **tel.globalesim.mobile**, tick **Push Notifications** → Register.
2. **App Store Connect → Apps → + → New App**: iOS, name *GlobaleSIM Mobile*, language English (U.S.),
   bundle ID **tel.globalesim.mobile**, SKU `globalesim-mobile-ios`, Full Access.
3. GitHub → **Actions → Build GlobaleSIM Mobile iPhone app → Run workflow** (branch `ios`).
   About 15 minutes later the build is in App Store Connect → GlobaleSIM Mobile → **TestFlight**.
   Add testers there (yourself and your iPhone tester) and they install it with Apple's TestFlight app.

The call-alert key on the voice server (`apns.p8`) already works for this app too — it belongs to the whole team.
The voice server sends Mobile's alerts to `tel.globalesim.mobile` (it remembers which app each iPhone signed in from).
