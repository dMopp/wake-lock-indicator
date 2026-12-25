#!/usr/bin/env python3
"""Prüft die Erweiterung in echten Browsern (Chromium und Firefox, headless).

Braucht Selenium sowie chromium, chromedriver, firefox und geckodriver im PATH.
Jeder Fall läuft in einem eigenen Wegwerf-Profil.

  tests/e2e.py                       alle Fälle in beiden Browsern
  tests/e2e.py icon_leak bfcache     nur Fälle, deren Name so beginnt
  tests/e2e.py --source ORDNER       anderen Quellstand prüfen, z. B. eine alte Version
"""
import argparse
import http.server
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import urllib.parse
import wave
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.firefox.service import Service as FirefoxService

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
FIREFOX_ID = "wake-lock-indicator@dmopp"
FIREFOX_UUID = "11111111-2222-4333-8444-555555555555"
RELEASE_0_3_2 = "257cee3"
BOTH = ("chromium", "firefox")


# --- Testserver: "localhost" ist die Seite, "127.0.0.1" der fremde Server ---

def png(red, green, blue, size=64):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = (b"\0" + bytes((red, green, blue)) * size) * size
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def silence():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(8000)
        file.writeframes(bytes(2 * 8000 * 30))
    return buffer.getvalue()


GREEN, BLUE, RED = png(0, 128, 0), png(0, 0, 255), png(255, 0, 0)
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" fill="#008000"/></svg>'
FILES = {
    "/green.png": ("image/png", GREEN, {}),
    "/red.png": ("image/png", RED, {}),
    "/secret.png": ("image/png", BLUE, {}),
    "/shared.png": ("image/png", BLUE, {"Access-Control-Allow-Origin": "*"}),
    "/icon.svg": ("image/svg+xml", SVG, {}),
    # Ein Video-Element spielt auch reine Tondateien, eine Videodatei braucht es dafür nicht.
    "/media.wav": ("audio/wav", silence(), {}),
}


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def answer(self, status, kind, body, headers):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        try:
            if url.path == "/page":
                icon = query.get("icon", "/green.png")
                link = "" if icon == "none" else f'<link rel="icon" href="{icon}">'
                headers = {"Content-Security-Policy": query["csp"]} if "csp" in query else {}
                html = (f'<!doctype html><html><head><meta charset="utf-8"><title>{query.get("title", "page")}</title>'
                        f'{link}</head><body>{query.get("body", "")}</body></html>')
                self.answer(200, "text/html", html.encode(), headers)
            elif url.path == "/redirect.png":
                target = f"http://127.0.0.1:{self.server.server_port}/secret.png"
                self.answer(302, "text/plain", b"", {"Location": target})
            elif url.path == "/hang.png":
                time.sleep(20)
                self.answer(404, "text/plain", b"", {})
            elif url.path in FILES:
                kind, body, headers = FILES[url.path]
                headers = {**headers, "Accept-Ranges": "bytes"}
                wanted = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
                if wanted:
                    start = int(wanted[1])
                    end = int(wanted[2] or len(body) - 1)
                    headers["Content-Range"] = f"bytes {start}-{end}/{len(body)}"
                    self.answer(206, kind, body[start:end + 1], headers)
                else:
                    self.answer(200, kind, body, headers)
            else:
                self.answer(404, "text/plain", b"", {})
        except (BrokenPipeError, ConnectionResetError):
            pass


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128


# --- Sondenseite: nur sie kommt in der Testkopie dazu, der Rest bleibt unverändert ---

PROBE_HTML = '<!doctype html><meta charset="utf-8"><title>probe</title><script src="probe.js"></script>'
PROBE_JS = """
const ops = {
  badge: () => chrome.action.getBadgeText({}),
  list: () => chrome.runtime.sendMessage({ type: "list" }),
  alarms: () => chrome.alarms.getAll(),
  icon: async (title) => (await chrome.tabs.query({ title }))[0].favIconUrl,
  discard: async (title) => { await chrome.tabs.discard((await chrome.tabs.query({ title }))[0].id); },
  discarded: async () => (await chrome.tabs.query({ discarded: true })).length,
  age: async (ms) => {
    const { tabs = {} } = await chrome.storage.session.get("tabs");
    for (const frames of Object.values(tabs)) for (const frame of Object.values(frames)) frame.at -= ms;
    await chrome.storage.session.set({ tabs });
  },
};
addEventListener("probe", async (event) => {
  const { op, arg, number } = JSON.parse(event.detail);
  const result = await Promise.resolve(ops[op](arg)).then((ok) => ({ ok }), (error) => ({ error: String(error) }));
  document.documentElement.setAttribute("data-out-" + number, JSON.stringify(result));
});
"""


def write_extension(source, target, kind):
    spec = importlib.util.spec_from_file_location("build", source / "scripts/build.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir()
    for name in build.FILES:
        shutil.copy(source / name, target)
    for name in build.DIRS:
        shutil.copytree(source / name, target / name)
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    if kind == "firefox":
        manifest = build.firefox_manifest(manifest)
    (target / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (target / "probe.html").write_text(PROBE_HTML, encoding="utf-8")
    (target / "probe.js").write_text(PROBE_JS, encoding="utf-8")


def program(name):
    path = shutil.which(name)
    if not path:
        sys.exit(f"{name} fehlt im PATH")
    return path


class Browser:
    def __init__(self, kind, port, source, install=True):
        self.kind, self.port, self.source, self.number = kind, port, source, 0
        self.folder = Path(tempfile.mkdtemp(prefix=f"wake-lock-indicator-{kind}-"))
        self.extension = self.folder / "extension"
        self.checks = []
        self.driver = None
        try:
            write_extension(source, self.extension, kind)
            self.driver = self.start_chromium() if kind == "chromium" else self.start_firefox()
            self.driver.set_script_timeout(20)
            self.driver.command_executor.client_config.timeout = 15  # Eine eingefrorene Seite antwortet nie.
            self.page = self.driver.current_window_handle
            if install:
                self.install()
        except BaseException:
            self.close()
            raise

    def start_chromium(self):
        options = webdriver.ChromeOptions()
        options.binary_location = program("chromium")
        options.enable_bidi = True
        for argument in ("--headless=new", "--no-first-run", f"--user-data-dir={self.folder / 'profile'}",
                         "--autoplay-policy=no-user-gesture-required", "--js-flags=--expose-gc",
                         "--enable-unsafe-extension-debugging", "--remote-debugging-pipe"):
            options.add_argument(argument)
        return webdriver.Chrome(options=options, service=ChromeService(program("chromedriver")))

    def start_firefox(self):
        options = webdriver.FirefoxOptions()
        options.binary_location = program("firefox")
        options.add_argument("-headless")
        options.set_preference("extensions.webextensions.uuids", json.dumps({FIREFOX_ID: FIREFOX_UUID}))
        options.set_preference("media.autoplay.default", 0)
        options.set_preference("media.volume_scale", "0.01")
        options.set_preference("media.peerconnection.ice.loopback", True)
        options.set_preference("media.peerconnection.ice.obfuscate_host_addresses", False)
        service = FirefoxService(program("geckodriver"), service_args=["--allow-system-access"],
                                 log_output=str(self.folder / "geckodriver.log"))
        return webdriver.Firefox(options=options, service=service)

    def close(self):
        try:
            if self.driver:
                self.driver.command_executor.client_config.timeout = 8
                self.driver.quit()
        except Exception:
            # Eine eingefrorene Seite verhindert das Beenden, dann hart über die Prozessnummer.
            pid = self.driver.capabilities.get("moz:processID") or self.driver.capabilities.get("goog:processID")
            if pid:
                os.kill(pid, signal.SIGKILL)
        finally:
            shutil.rmtree(self.folder, ignore_errors=True)

    def install(self):
        """Installiert die Testkopie; ein zweiter Aufruf ist ein Update."""
        if self.kind == "chromium":
            self.id = self.driver.webextension.install(path=str(self.extension))["extension"]
            self.base = f"chrome-extension://{self.id}"
        else:
            self.driver.install_addon(str(self.extension), temporary=True)
            self.base = f"moz-extension://{FIREFOX_UUID}"
        time.sleep(1.2)
        self.open_probe()

    def turn_off_and_on(self):
        if self.kind == "chromium":
            self.open("chrome://extensions")
            for enabled in (False, True):
                self.js("return new Promise((done) => chrome.management.setEnabled(arguments[0], arguments[1], done))",
                        self.id, enabled)
                time.sleep(1)
        else:
            with self.driver.context("chrome"):
                self.driver.execute_async_script("""const done = arguments[1];
                  const { AddonManager } = ChromeUtils.importESModule("resource://gre/modules/AddonManager.sys.mjs");
                  AddonManager.getAddonByID(arguments[0]).then(async (addon) => {
                    await addon.disable(); await addon.enable(); done(); });""", FIREFOX_ID)
            time.sleep(1.5)
        self.driver.switch_to.window(self.page)
        self.open_probe()

    def open_probe(self):
        self.probe_window = self.open(f"{self.base}/probe.html")
        self.driver.switch_to.window(self.page)

    def open(self, url):
        self.driver.switch_to.new_window("window")
        self.driver.get(url)
        return self.driver.current_window_handle

    def url(self, host="localhost", **query):
        return f"http://{host}:{self.port}/page?{urllib.parse.urlencode(query)}"

    def foreign(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def goto(self, **query):
        self.driver.get(self.url(**query))

    def js(self, code, *args):
        return self.driver.execute_script(code, *args)

    def play(self):
        return self.js("""const video = document.createElement("video");
          video.src = "/media.wav"; video.loop = true; video.muted = true;
          document.body.append(video); window.video = video; return video.play();""")

    def pause(self):
        self.js("video.pause()")

    def ask(self, op, arg=None, wait=5):
        window = self.driver.current_window_handle
        self.driver.switch_to.window(self.probe_window)
        self.number += 1
        name = f"data-out-{self.number}"
        self.js("window.dispatchEvent(new CustomEvent('probe', { detail: arguments[0] }))",
                json.dumps({"op": op, "arg": arg, "number": self.number}))
        answer = self.until(lambda: self.js("return document.documentElement.getAttribute(arguments[0])", name), wait)
        self.driver.switch_to.window(window)
        return json.loads(answer).get("ok") if answer else "keine Antwort"

    def badge(self):
        return self.ask("badge")

    def answered_tabs(self):
        tabs = self.ask("list", wait=3)
        return len(tabs) if isinstance(tabs, list) else tabs

    def reasons(self):
        """Was das Popup zeigt: {Titel: {Grund: Anzahl}}."""
        tabs = self.ask("list")
        if not isinstance(tabs, list):
            return tabs
        keys = ("wakeLock", "video", "audio", "webrtc", "sound")
        return {tab["title"]: {key: tab[key] for key in keys if tab.get(key)} for tab in tabs}

    def icons(self):
        """Wirksame Icon-Links; Data-URLs, die der Mond sein können, heißen "moon"."""
        links = self.js("""return [...document.querySelectorAll('link[rel~="icon"]')].map((l) => l.getAttribute("href"))""")
        return ["moon" if href.startswith("data:image/png") else href for href in links]

    def moon(self):
        """Farbe des Seitensymbols unter dem Mond, "leer" ohne Seitensymbol, None ohne Mond."""
        pixel = self.driver.execute_async_script("""
          const done = arguments[0];
          const link = [...document.querySelectorAll('link[rel~="icon"]')].reverse()
            .find((l) => l.href.startsWith("data:image/png"));
          if (!link) return done(null);
          const image = new Image();
          image.onload = () => {
            const context = Object.assign(document.createElement("canvas"), { width: 64, height: 64 }).getContext("2d");
            context.drawImage(image, 0, 0);
            done([...context.getImageData(6, 6, 1, 1).data]);
          };
          image.onerror = () => done(null);
          image.src = link.href;""")
        if pixel is None:
            return None
        if pixel[3] == 0:
            return "leer"
        return ("rot", "grün", "blau")[pixel.index(max(pixel[:3]))]

    @staticmethod
    def until(test, wait=5):
        end = time.time() + wait
        while True:
            result = test()
            if result or time.time() > end:
                return result
            time.sleep(0.15)

    def check(self, name, test, expected, wait=5):
        """Wartet, bis test() den erwarteten Wert liefert."""
        seen = []

        def matches():
            seen[:] = [test()]
            return seen[0] == expected
        ok = self.until(matches, wait)
        self.checks.append((ok, name, expected, seen[0]))


# --- Fälle ---

CASES = {}


def case(*kinds, install=True):
    def register(function):
        CASES[function.__name__] = (function, kinds or BOTH, install)
        return function
    return register


RTC = """const a = new Connection(), b = new Connection(); window.a = a; window.b = b;
  a.onicecandidate = (e) => e.candidate && b.addIceCandidate(e.candidate);
  b.onicecandidate = (e) => e.candidate && a.addIceCandidate(e.candidate);
  a.createDataChannel("x");
  return a.createOffer().then((o) => a.setLocalDescription(o)).then(() => b.setRemoteDescription(a.localDescription))
    .then(() => b.createAnswer()).then((o) => b.setLocalDescription(o)).then(() => a.setRemoteDescription(b.localDescription));"""
IFRAME = """const frame = document.createElement("iframe"); frame.src = arguments[0]; window.frame = frame;
  document.body.append(frame);"""
AUTOPLAY = '<video src="/media.wav" autoplay muted loop></video>'


@case()
def detection(b):
    b.goto(title="t")
    b.js("return navigator.wakeLock.request('screen').then((lock) => { window.lock = lock; })")
    b.check("Wake-Lock erkannt", b.reasons, {"t": {"wakeLock": 1}})
    b.check("Badge zählt", b.badge, "1")
    b.js("return lock.release()")
    b.check("Wake-Lock gelöscht", b.reasons, {})
    b.js(RTC.replace("Connection()", "RTCPeerConnection()"))
    b.check("WebRTC erkannt", b.reasons, {"t": {"webrtc": 2}})
    b.js("a.close(); b.close()")
    b.check("WebRTC gelöscht", b.reasons, {}, 8)
    b.js("window.sound = new Audio('/media.wav'); sound.loop = true; return sound.play()")
    b.check("new Audio() erkannt", lambda: b.reasons().get("t", {}).get("audio"), 1)
    b.js("sound.pause()")
    b.check("Audio gelöscht", b.reasons, {}, 8)
    b.js("""const host = document.createElement("div"); document.body.append(host);
      const video = document.createElement("video"); video.src = "/media.wav"; video.muted = true;
      host.attachShadow({ mode: "closed" }).append(video); return video.play();""")
    b.check("geschlossenes Shadow DOM erkannt", b.reasons, {"t": {"video": 1}})


@case()
def sound(b):
    b.goto(title="t")
    b.js("""const context = new AudioContext(); const gain = context.createGain(); gain.gain.value = 0.02;
      const tone = context.createOscillator(); tone.connect(gain).connect(context.destination); tone.start();
      window.context = context; context.resume();""")
    b.check("Ton erkannt", b.reasons, {"t": {"sound": True}}, 8)
    b.check("Mond bei reinem Ton", b.moon, "grün")
    b.js("context.close()")
    b.check("Ton gelöscht", b.reasons, {}, 8)


@case("chromium")
def webkit_rtc(b):
    b.goto(title="t")
    b.js(RTC.replace("Connection()", "webkitRTCPeerConnection()"))
    b.check("webkitRTCPeerConnection erkannt", b.reasons, {"t": {"webrtc": 2}})
    b.check("Alias bleibt gleich", lambda: b.js("return webkitRTCPeerConnection === RTCPeerConnection"), True)


@case()
def icon_leak(b):
    for name, icon in (("direkt", b.foreign("/secret.png")), ("Umleitung", "/redirect.png")):
        b.open(b.url(icon=icon))
        time.sleep(1)
        b.play()
        b.check(f"fremdes Bild {name} nicht lesbar", b.moon, "leer")


@case()
def icon_kinds(b):
    for name, icon, color in (("eigenes PNG", "/green.png", "grün"), ("SVG", "/icon.svg", "grün"),
                              ("fremdes Bild mit CORS", b.foreign("/shared.png"), "blau"), ("ohne", "none", "leer")):
        b.open(b.url(icon=icon))
        time.sleep(1)
        b.play()
        b.check(f"Symbol: {name}", b.moon, color)
        b.pause()
        b.check(f"zurückgesetzt: {name}", b.icons, ["/favicon.ico" if icon == "none" else icon])


@case()
def icon_hangs(b):
    b.goto(title="t")
    b.js("document.querySelector('link').href = '/hang.png'")
    b.play()
    b.check("Badge wartet nicht aufs Symbol", b.badge, "1", 2)
    b.check("Mond ohne Symbol nach Zeitgrenze", b.moon, "leer", 6)


@case()
def icon_changes(b):
    b.goto()
    b.play()
    b.check("markiert", b.moon, "grün")
    b.js("""document.querySelector('link[rel~="icon"]').href = "/red.png" """)
    b.check("neues Symbol übernommen", b.moon, "rot")
    b.js("""for (const link of document.querySelectorAll('link[rel~="icon"]')) link.remove();
      const link = document.createElement("link"); link.rel = "icon"; link.href = "/green.png"; document.head.append(link);""")
    b.check("ersetzter Link übernommen", b.moon, "grün")
    count = "return document.querySelectorAll('link').length"
    before = b.js(count)
    b.js("""for (let i = 0; i < 20; i++) setTimeout(() => {
      document.querySelector('link[rel~="icon"]').href = i % 2 ? "/red.png" : "/green.png"; }, i * 50);""")
    time.sleep(1.5)
    b.check("blinkendes Symbol übernommen", b.moon, "rot")
    b.check("keine zusätzlichen Links", lambda: b.js(count), before)
    b.pause()
    b.check("neues Symbol bleibt", lambda: [icon.rsplit("/", 1)[-1] for icon in b.icons()][-1:], ["red.png"])
    b.check("Mond weg", b.moon, None)


@case(install=False)
def open_tab(b):
    b.goto(title="t")
    b.play()
    b.install()
    b.check("Video erkannt", b.reasons, {"t": {"video": 1}})
    time.sleep(1)
    b.check("markiert", b.moon, "grün")
    b.check("nur der Mond wirksam", b.icons, ["moon"])
    b.pause()
    b.check("zurückgesetzt", b.icons, ["/green.png"])


@case()
def update_marked(b):
    b.goto(title="t")
    b.play()
    b.check("vor dem Update markiert", b.moon, "grün")
    b.install()
    b.check("sofort wieder erkannt", b.reasons, {"t": {"video": 1}})
    time.sleep(1)
    b.check("wieder markiert", b.moon, "grün")
    b.check("nur ein Mond", b.icons, ["moon"])
    b.pause()
    b.check("zurückgesetzt", b.icons, ["/green.png"])


@case()
def update_from_0_3_2(b):
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", RELEASE_0_3_2], capture_output=True)
    if archive.returncode:
        b.checks.append((True, "übersprungen, Commit von 0.3.2 fehlt", None, None))
        return
    new, old = b.source, b.folder / "old"
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as file:
        file.extractall(old, filter="data")
    write_extension(old, b.extension, b.kind)
    b.install()
    b.goto(title="t")
    time.sleep(1)  # 0.3.2 kennt das Seitensymbol erst, wenn der Browser es geladen hat.
    b.play()
    b.check("mit 0.3.2 markiert", b.moon, "grün")
    write_extension(new, b.extension, b.kind)
    b.install()
    b.check("nach dem Update erkannt", b.badge, "1", 34)
    b.pause()
    b.check("Badge leer", b.badge, "", 8)
    b.goto(title="t")
    b.play()
    b.check("nach Neuladen markiert", b.moon, "grün")
    b.pause()
    b.check("nach Neuladen zurückgesetzt", b.icons, ["/green.png"])


@case()
def bfcache(b):
    starts = {
        "Wake-Lock": "return navigator.wakeLock.request('screen').then(() => {})",
        "Video": None,
    }
    for name, start in starts.items():
        b.goto(title="t")
        b.js("window.kept = true")
        b.js(start) if start else b.play()
        b.check(f"{name}: markiert", b.moon, "grün")
        b.goto(title="andere")
        time.sleep(1)
        b.driver.back()
        b.check(f"{name}: Seite kam aus dem bfcache", lambda: b.js("return window.kept || false"), True)
        if not start:
            b.pause()
        time.sleep(2)
        b.check(f"{name}: Mond weg", b.icons, ["/green.png"])
        b.check(f"{name}: Badge leer", b.badge, "")
        if not start:
            b.js("return video.play()")
            b.check("danach wieder markierbar", b.moon, "grün")


@case()
def iframe(b):
    b.goto(title="t")
    b.js(IFRAME, b.url(body=AUTOPLAY))
    b.check("Video im iframe erkannt", b.reasons, {"t": {"video": 1}})
    b.js("frame.src = '/page?title=leer'")
    b.check("weiternavigiert: gelöscht", b.badge, "")
    b.js("frame.remove()")
    b.js(IFRAME, b.url(body=AUTOPLAY))
    b.check("wieder erkannt", b.reasons, {"t": {"video": 1}})
    b.js("frame.remove()")
    b.check("entfernt: gelöscht", b.reasons, {})
    b.check("Mond weg", b.moon, None)


@case()
def iframe_without_address(b):
    b.goto(title="leer")
    b.js("""const frame = document.createElement("iframe"); document.body.append(frame);
      const video = frame.contentDocument.createElement("video"); video.src = "/media.wav";
      video.muted = true; video.loop = true; frame.contentDocument.body.append(video); return video.play();""")
    b.open(b.url(title="srcdoc"))
    b.js("""const frame = document.createElement("iframe"); frame.srcdoc = arguments[0]; document.body.append(frame);""", AUTOPLAY)
    time.sleep(5)
    b.check("beide erkannt und behalten", b.reasons, {"leer": {"video": 1}, "srcdoc": {"video": 1}}, 1)


@case("chromium")
def prerender(b):
    b.goto()
    target = b.url(title="t", body=AUTOPLAY)
    b.js("""const rules = document.createElement("script"); rules.type = "speculationrules";
      rules.textContent = JSON.stringify({ prerender: [{ source: "list", urls: [arguments[0]], eagerness: "immediate" }] });
      document.head.append(rules);""", target)
    time.sleep(2)
    b.js("location.href = arguments[0]", target)
    time.sleep(1)
    b.check("vorgerendert", lambda: b.js("return performance.getEntriesByType('navigation')[0].activationStart > 0"), True)
    b.check("erkannt", b.reasons, {"t": {"video": 1}})
    b.check("markiert", b.moon, "grün")


@case()
def strict_csp(b):
    b.goto(title="t", csp="default-src 'self'; img-src 'self'")
    time.sleep(1)
    before = b.ask("icon", "t")
    b.play()
    b.check("erkannt", b.badge, "1")
    time.sleep(2)
    b.check("Seitensymbol bleibt im Tab", lambda: b.ask("icon", "t") == before, True)
    b.pause()
    b.check("zurückgesetzt", b.icons, ["/green.png"])


@case()
def icon_fight(b):
    b.goto(title="t")
    b.js("""const enforce = () => { for (const link of document.querySelectorAll('link[rel~="icon"]'))
        if (link.getAttribute("href") !== "/red.png") link.href = "/red.png"; };
      enforce(); new MutationObserver(enforce).observe(document.head, { childList: true, subtree: true, attributes: true });
      window.ticks = 0; setInterval(() => window.ticks++, 100);""")
    b.play()
    time.sleep(2)
    before = b.js("return window.ticks")
    b.check("Seite reagiert noch", lambda: b.js("return window.ticks") > before, True)
    b.pause()
    b.check("zurückgesetzt", b.icons, ["/red.png"])


@case()
def icon_changes_while_loading(b):
    b.goto(icon="/hang.png")
    b.play()
    time.sleep(1)
    b.js("""document.querySelector('link').href = "/red.png" """)
    b.check("neues Symbol übernommen", b.moon, "rot", 8)


@case()
def unloaded_tab(b):
    b.goto(title="t")
    b.play()
    b.driver.switch_to.new_window("tab")
    b.driver.get(b.url(title="entladen"))
    b.driver.switch_to.window(b.page)
    b.ask("discard", "entladen")
    b.check("ein Tab entladen", lambda: b.ask("discarded"), 1)
    b.turn_off_and_on()
    b.check("anderer Tab erkannt", b.reasons, {"t": {"video": 1}}, 8)
    b.check("bleibt entladen", lambda: b.ask("discarded"), 1)


@case()
def stale_entry(b):
    b.goto(title="t")
    b.play()
    b.check("erkannt", b.badge, "1")
    b.ask("age", 4 * 60 * 1000)
    b.check("Popup folgt dem Verfall", b.reasons, {}, 1)


@case()
def blocked_tab(b):
    b.driver.get(b.url(host="127.0.0.1", title="blockiert"))
    b.js("""setTimeout(() => {
      const video = document.createElement("video"); video.src = "/media.wav"; video.muted = true; video.loop = true;
      document.body.append(video);
      video.addEventListener("playing", () => {
        const channel = new MessageChannel();
        channel.port1.onmessage = () => { const end = Date.now() + 12000; while (Date.now() < end); };
        channel.port2.postMessage(1);
      });
      video.play();
    }, 30)""")
    b.open(b.url(title="zweiter"))
    b.play()
    b.check("Badge zählt beide", b.badge, "2", 4)
    b.check("Popup antwortet", b.answered_tabs, 2, 0)


@case()
def off_and_on(b):
    b.goto(title="t")
    b.play()
    b.check("erkannt", b.badge, "1")
    b.turn_off_and_on()
    b.check("wieder erkannt", b.reasons, {"t": {"video": 1}}, 8)
    b.check("Alarm da", lambda: len(b.ask("alarms")), 1)
    time.sleep(1)
    b.pause()
    b.check("zurückgesetzt", b.icons, ["/green.png"])


@case()
def forged_report(b):
    b.goto(title="böse")
    b.js("""for (const state of [null, 5, { wakeLock: "x" }, { wakeLock: -1 }])
      window.dispatchEvent(new CustomEvent("__wake-lock-indicator", { detail: JSON.stringify(state) }));""")
    b.check("Unsinn ignoriert", b.reasons, {})
    b.js("""for (let size = 10485760 - 1200; size <= 10485760; size += 100)
      window.dispatchEvent(new CustomEvent("__wake-lock-indicator", { detail: JSON.stringify(
        { wakeLock: 1, video: 0, audio: 0, webrtc: 0, junk: "x".repeat(size) }) }));""")
    time.sleep(3)
    b.open(b.url(title="ehrlich"))
    b.play()
    b.check("anderer Tab bleibt sichtbar", lambda: b.reasons().get("ehrlich"), {"video": 1}, 8)


@case()
def shadow_roots(b):
    b.goto(title="t", body=f'<div><template shadowrootmode="open">{AUTOPLAY}</template></div>')
    b.check("deklaratives Shadow DOM erkannt", b.reasons, {"t": {"video": 1}}, 8)
    if b.kind == "chromium":  # Firefox hat keine erzwingbare Speicherbereinigung im Seitenkontext.
        b.goto()
        b.js("""window.refs = [];
          for (let i = 0; i < 2000; i++) {
            const host = document.createElement("div"); host.attachShadow({ mode: "open" }); refs.push(new WeakRef(host));
          }""")

        def alive():
            b.js("gc()")
            return b.js("return refs.filter((ref) => ref.deref()).length") < 100
        b.check("entfernte Komponenten werden freigegeben", alive, True)


@case()
def popup_focus(b):
    b.goto(title="t")
    b.play()
    b.check("erkannt", b.badge, "1")
    b.open(f"{b.base}/popup.html")
    b.until(lambda: b.js("return document.querySelector('.title')"))
    b.js("document.querySelector('.title').focus()")
    time.sleep(2.5)
    b.check("Fokus bleibt", lambda: b.js("return document.activeElement.className"), "title", 0)


def run(name, kind, port, source):
    function, _, install = CASES[name]
    start, browser, checks = time.time(), None, []
    try:
        browser = Browser(kind, port, source, install)
        function(browser)
        checks = browser.checks
    except Exception:
        checks = (browser.checks if browser else []) + [(False, "Abbruch", None, traceback.format_exc()[-600:])]
    finally:
        if browser:
            browser.close()
    return name, kind, time.time() - start, checks


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cases", nargs="*", help="Namensanfänge der Fälle")
    parser.add_argument("--source", type=Path, default=ROOT, help="Quellstand der Erweiterung")
    parser.add_argument("--jobs", type=int, default=10, help="gleichzeitige Browser")
    options = parser.parse_args()

    server = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    jobs = [(name, kind) for name, (_, kinds, _) in CASES.items() for kind in kinds
            if not options.cases or name.startswith(tuple(options.cases))]
    failed = 0
    with ThreadPoolExecutor(options.jobs) as pool:
        futures = [pool.submit(run, name, kind, server.server_port, options.source.resolve()) for name, kind in jobs]
        for future in futures:
            name, kind, seconds, checks = future.result()
            bad = [check for check in checks if not check[0]]
            failed += bool(bad)
            print(f"{'FEHLER' if bad else 'ok':6} {name} [{kind}] {len(checks) - len(bad)}/{len(checks)}, {seconds:.0f} s",
                  flush=True)
            for _, label, expected, seen in bad:
                print(f"         {label}: erwartet {expected!r}, gesehen {seen!r}")
    print(f"{len(jobs) - failed} von {len(jobs)} Fällen in Ordnung")
    sys.exit(bool(failed))


if __name__ == "__main__":
    main()
