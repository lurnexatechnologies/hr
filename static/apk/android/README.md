# Android launcher icons

These are **build inputs** for the Kyro People Android app, not web assets. They are
generated from `static/img/kyro-logo.png` — the same master the PWA icons come from —
so the app icon and the web/PWA icon stay visually identical.

## Why this exists

The shipped `static/apk/kyro-people.apk` does **not** use this logo. Its adaptive icon
is the stock Android Studio default: a teal `#FF26A69A` plate (complete with the
generated guide-line grid) behind a generic person glyph. That is what users see on
their home screen today. The files here replace it with the real logo.

## What is here

```
app/src/main/res/
  mipmap-anydpi-v26/ic_launcher.xml         adaptive icon (Android 8+)
  mipmap-anydpi-v26/ic_launcher_round.xml   adaptive icon, round variant
  values/ic_launcher_background.xml         the white plate colour
  mipmap-<density>/ic_launcher_foreground.png   adaptive foreground, transparent
  mipmap-<density>/ic_launcher.png              legacy square icon (Android 7.1-)
  mipmap-<density>/ic_launcher_round.png        legacy round icon (Android 7.1-)
  drawable/splash.png                           splash art
```

Densities are `mdpi, hdpi, xhdpi, xxhdpi, xxxhdpi`. Launcher icons are
48/72/96/144/192 px; adaptive foregrounds are 108/162/216/324/432 px (108dp square).

## Two rules worth knowing

**Android 8+ ignores the PNG launcher icons.** It builds the icon from
`mipmap-anydpi-v26/ic_launcher.xml`, which composes a background and a foreground.
Replacing only the PNGs will not change the icon on any modern phone.

**The adaptive foreground gets masked to a circle** of 66.67% diameter. Every opaque
pixel must sit within 33.33% of the canvas from centre, measured *radially* — a
bounding-box check is not enough. The previous foregrounds passed a box check at
44% x 62% while their true radius was ~35%, so the key's bow and teeth were clipped.
The current foregrounds peak at ~32.9%.

## What the shipped app actually is

Read out of `kyro-people.apk` itself:

| | |
|--- |--- |
| appId | `in.kyropeople.app` |
| type | Capacitor (not TWA) |
| webview target | `https://kyro-people.in/auth/login/` |
| allowNavigation | `kyro-people.in`, `127.0.0.1` |
| native plugins | `@capacitor/push-notifications`, `@capacitor/local-notifications` |

Because the webview points at the live site, app *content* already updates with every
deploy. Only the icon and splash are baked into the binary.

## Rebuilding the APK

Nothing in this Django repo builds the APK. To ship a new icon you need three things
that are **not** in this repo:

1. The `in.kyropeople.app` Capacitor project source.
2. Its **original signing keystore**. Android refuses to update an app across
   different signing keys — a new key forces every user to uninstall and reinstall.
3. `google-services.json`, the FCM client config. Without it the push and local
   notification plugins above stop working.

Then:

```
# copy this res/ over the project's app/src/main/res/
./gradlew assembleRelease          # sign with the ORIGINAL keystore
```

Replace `static/apk/kyro-people.apk` with the new binary and commit it. Users must
reinstall to pick up a new icon; Android does not auto-update a sideloaded APK.

A build toolchain already exists on this machine under `D:\lurnexa-android`
(JDK 17, Android SDK build-tools 35/36 with `aapt2`, `apksigner`, `zipalign`), so only
the three items above are missing. Note that `D:\lurnexa-android` itself is the
separate **Lurnexa Textbooks** TWA (`in.lurnexa.textbooks`) — its project and keystore
are not interchangeable with this app.

## Regenerating the icons

If the master logo changes, regenerate rather than hand-editing — the safe-zone
constraint is solved numerically, not eyeballed. Everything derives from
`static/img/kyro-logo.png`.
