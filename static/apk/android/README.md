# Android launcher icons

These are **build inputs** for the Kyro People Android app, not web assets. They are
generated from `static/img/kyro-logo.png` — the same master the PWA icons come from —
so the app icon and the web/PWA icon stay visually identical.

The authoritative copies live in the Capacitor project at
`C:\Users\HP\Documents\Kyropeople_Mobile_Desktop_Apps\mobile-app\android\app\src\main\res`.
The set here is the reference copy kept with the web app.

## What is here

```
app/src/main/res/
  mipmap-anydpi-v26/ic_launcher.xml         adaptive icon (Android 8+)
  mipmap-anydpi-v26/ic_launcher_round.xml   adaptive icon, round variant
  values/ic_launcher_background.xml         the white plate colour
  mipmap-<density>/ic_launcher_foreground.png   adaptive foreground, transparent
  mipmap-<density>/ic_launcher.png              legacy square icon (Android 7.1-)
  mipmap-<density>/ic_launcher_round.png        legacy round icon (Android 7.1-)
  drawable/splash.xml                           splash layer-list (centred, not stretched)
  drawable-xxxhdpi/splash_logo.png              splash logo bitmap
```

Densities are `mdpi, hdpi, xhdpi, xxhdpi, xxxhdpi`. Launcher icons are
48/72/96/144/192 px; adaptive foregrounds are 108/162/216/324/432 px (108dp square).

## Three rules worth knowing

**Android 8+ ignores the PNG launcher icons.** It builds the icon from
`mipmap-anydpi-v26/ic_launcher.xml`, which composes a background and a foreground.
Replacing only the PNGs will not change the icon on any modern phone. The version
shipped before 2026-09-21 used a stock Android Studio vector foreground, which is why
the app icon never matched the website.

**The adaptive foreground gets masked to a circle** of 66.67% diameter. Every opaque
pixel must sit within 33.33% of the canvas from centre, measured *radially* — a
bounding-box check is not enough. The old foregrounds passed a box check at 44% x 62%
while their true radius was ~35%, clipping the key's bow and teeth on round launchers.
The current ones peak at 32.9%, solved numerically per density.

**The splash is a window background** (`AppTheme.NoActionBarLaunch` sets
`android:background="@drawable/splash"`), so Android stretches it to fill the screen.
The project previously shipped eleven identical copies of the 396x536 master logo
across portrait and landscape buckets, distorted on every device. It now uses a
layer-list (`drawable/splash.xml`) that paints white and centres `splash_logo` at its
intrinsic size, which is correct at any aspect ratio and needs only one bitmap.

## The shipped app

| | |
|--- |--- |
| package | `com.lurnexa.hrms` (the `appId` in capacitor.config.json is only the JS bridge id) |
| type | Capacitor |
| webview target | `https://kyro-people.in/auth/login/` |
| native plugins | `@capacitor/push-notifications`, `@capacitor/local-notifications` |

Because the webview points at the live site, app *content* already updates with every
deploy. Only the icon and splash are baked into the binary.

## Rebuilding

```
cd C:\Users\HP\Documents\Kyropeople_Mobile_Desktop_Apps\mobile-app\android
set JAVA_HOME=D:\lurnexa-android\jdk-extract\jdk-17.0.20.1+1
set ANDROID_HOME=D:\lurnexa-android\sdk
gradlew.bat assembleRelease
```

Output: `app\build\outputs\apk\release\app-release.apk`. Copy it over
`static/apk/kyro-people.apk` and commit.

Signing credentials come from `android/keystore.properties` (gitignored). The keystore
and its password live in `Kyropeople_Mobile_Desktop_Apps\signing\` — **back that folder
up off-machine**; losing it forces every user to reinstall.

Builds are signed v1+v2+v3. v3 carries a signing-certificate lineage, so the release
key can be rotated in future without forcing another reinstall.

## Regenerating the icons

If the master logo changes, regenerate rather than hand-editing — the safe-zone
constraint is solved numerically, not eyeballed. Everything derives from
`static/img/kyro-logo.png`.
