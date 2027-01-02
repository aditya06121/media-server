# Fire TV app

A thin native shell that puts the media server's web UI on a Fire TV Stick
running **Vega OS**.

## Why this exists

The new Fire TV Sticks replaced Fire OS with Vega OS. Vega cannot install
APKs at all, so nothing from the Android world runs on them. Its bundled
browser, Silk, swallows the D-pad to drive its own mouse cursor, which makes
the web UI unusable with a remote.

This app solves both problems. It is a Vega WebView pointed at the server,
with `allowSystemKeyEvents` set, which hands the remote's buttons straight to
the page as ordinary browser key events:

| Remote button | `event.key` | `keyCode` |
| ------------- | ----------- | --------- |
| Up / Down     | `ArrowUp` / `ArrowDown`     | 38 / 40 |
| Left / Right  | `ArrowLeft` / `ArrowRight`  | 37 / 39 |
| Select        | `Enter`                     | 13      |
| Back          | `GoBack` (code `BrowserBack`) | 27    |

`web/nav.js` already maps every one of those, so the UI needs no changes for
this app and **all UI work stays a `git pull` on the Pi**. The app only needs
rebuilding if the server's address changes.

## The server address

One line, at the top of [`src/App.tsx`](src/App.tsx):

```ts
const SERVER = 'http://192.168.1.12:8000';
```

## Building

```sh
cd firetv
npm install
npm run build:release
```

The package lands at `build/aarch64-release/firetv_aarch64.vpkg`.
(`armv7` and `x86_64` are built too; the stick is aarch64.)

## Running it on the emulator

The virtual device sits behind QEMU user-mode networking on 10.0.2.0/24. It
**cannot reach the LAN**, so it cannot talk to the Pi. To test against it,
run a server on the build machine and point `SERVER` at `http://10.0.2.2:8001`
— 10.0.2.2 is how the guest sees the host.

```sh
vega virtual-device start --timeout 300
vega run-app ./build/aarch64-release/firetv_aarch64.vpkg com.streamserver.tv.main
```

There is no screen and no DevTools port. Two things make up for that:

```sh
# everything the app and its WebView log
vega device start-log-stream

# press remote buttons (the same path a real remote takes)
vega device run-cmd --command 'inputd-cli button_press KEY_DOWN'
vega device run-cmd --command 'inputd-cli button_press KEY_ENTER'
```

Key names are evdev names: `KEY_UP`, `KEY_DOWN`, `KEY_LEFT`, `KEY_RIGHT`,
`KEY_ENTER`, `KEY_BACK`.

## Installing on the real stick

Developer Mode has to be on first, on the stick itself:

1. Settings → My Fire TV → About → press the device name seven times
2. Developer Options → Developer Mode → Continue

Then, on the Mac:

```sh
vega devmode login                      # your own Amazon account
vega devmode enable-device --code <code-shown-on-the-TV>
# the stick reboots
vega device list
vega run-app ./build/aarch64-release/firetv_aarch64.vpkg com.streamserver.tv.main
```

A factory reset turns Developer Mode back off.

## The cleartext workaround

The WebView switches on Android's cleartext-traffic check for itself, and with
it on it refuses to navigate to any `http://` URL, failing with
`net::ERR_CLEARTEXT_NOT_PERMITTED`. The server is plain HTTP on a home LAN and
has no certificate to offer, so `App.tsx` calls
`setCheckCleartextPermitted(false)`.

Calling it once at import time is not enough: the WebView lives in a system
bundle on the device that is evaluated *after* this module and sets the flag
back to true. So the call is repeated on every navigation, and once more after
a failed load, which then re-mounts the WebView to trigger a fresh attempt
(the component has no `reload()` method — changing its `key` is the way).
