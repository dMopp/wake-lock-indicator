# Wake Lock Indicator

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Firefox Add-on](https://img.shields.io/amo/v/wake-lock-indicator?logo=firefoxbrowser&logoColor=white&label=Firefox)](https://addons.mozilla.org/firefox/addon/wake-lock-indicator/)
[![Chrome Web Store](https://img.shields.io/chrome-web-store/v/hfhnnfmgepmijopmlmchnadopgokapgc?logo=googlechrome&logoColor=white&label=Chrome)](https://chromewebstore.google.com/detail/hfhnnfmgepmijopmlmchnadopgokapgc)
[![Release](https://img.shields.io/github/v/release/dMopp/wake-lock-indicator)](https://github.com/dMopp/wake-lock-indicator/releases)
[![Discord](https://img.shields.io/badge/Discord-Join-5865F2?logo=discord&logoColor=white)](https://discord.gg/zHqg7uDzJZ)

Your PC won't lock or go to sleep, and you suspect a browser tab? This extension marks the tabs that
are the usual suspects.

- A **badge** on the toolbar icon shows how many tabs are suspicious.
- The **popup** lists those tabs and the reason. Clicking a title jumps to the tab.
- Suspicious tabs get a small **crossed-out moon** on their favicon.

Available in English and German.

## What it detects

- Screen wake locks requested through `navigator.wakeLock`
- Playing `video` and `audio` elements, including those in shadow DOM (except closed shadow roots
  declared in HTML)
- Connected `RTCPeerConnection`s
- Tabs the browser reports as playing sound

## What it can't tell you

Browsers offer no way to ask which tab really holds a wake lock, so the extension watches the APIs
above. That has limits:

- **A marked tab is a hint, not proof.** It may not be what keeps your screen awake.
- **An empty list is no all-clear.** Causes inside the browser that don't go through these APIs stay
  invisible.
- **Tabs already open at install time** are only partly covered. Media and sound are detected right
  away, earlier wake lock requests and WebRTC connections only after reloading the tab.

- **Some tabs show the moon without the site's icon**, because the icon is on another server that
  doesn't let the page read it. Sites with a strict content security policy may keep their normal
  icon. The badge and the popup are right in both cases.

To confirm a suspect, close the tab and check whether your desktop goes idle again.

## Install

### Firefox

Firefox 142 or newer.

https://addons.mozilla.org/de/firefox/addon/wake-lock-indicator/

### Chromium-based browsers (Brave, Chrome, Edge, Vivaldi …)

Chromium 111 or newer.

https://chromewebstore.google.com/detail/hfhnnfmgepmijopmlmchnadopgokapgc?utm_source=item-share-cp

## Permissions

| Permission | Why |
| --- | --- |
| Access to all websites | Wake locks, media and WebRTC can start on any page, and the favicon is changed there |
| `tabs` | Show titles, addresses and sound state of suspicious tabs |
| `scripting` | Add the detection to tabs that are already open when the extension starts |
| `storage` | Remember the current state while the background script sleeps (session only) |
| `alarms` | Regularly remove outdated entries |
| `webNavigation` | Reset a tab's state only when a new page loads, not when a running page just changes its address |

## Privacy

The extension sends nothing to the developer or to anyone else. It reads the titles and addresses of
suspicious tabs only to show them in the popup and the toolbar tooltip, and it doesn't store them.
The state of your tabs stays in the browser's session storage and is gone when the browser closes.
To add the moon, it requests the favicon of a marked tab again, from the address the website itself
gives for it and with no more rights than the website has.

## Side effects on pages

To see these calls, the extension wraps `navigator.wakeLock.request`, `HTMLMediaElement.play`,
`Element.attachShadow` and `RTCPeerConnection` inside every page, and it replaces the favicon of
marked tabs while they are marked. Pages can notice this, and it could affect a site in rare cases.
If a page misbehaves, disable the extension and check again, then please open an issue.

## Building

`python3 scripts/build.py` creates a Chromium and a Firefox ZIP in `dist/`. `manifest.json` is the
Chromium version, so the repository folder can be loaded as an unpacked extension directly. The
Firefox differences are applied by the build script.

## Testing

`python3 tests/e2e.py` checks the extension in headless Chromium and Firefox on local test pages, in
about a minute. It needs Selenium for Python, plus `chromium`, `chromedriver`, `firefox` and
`geckodriver` in the `PATH`. With Nix:

```bash
nix shell --impure --expr 'with import <nixpkgs> {}; [ (python3.withPackages (p: [ p.selenium ])) chromium chromedriver firefox geckodriver ]' -c python3 tests/e2e.py
```

Last run with Chromium 159, Brave 159 and Firefox 162. The oldest supported versions have not been tested.

## License

[MIT](LICENSE)

Written with help from Claude Code.
