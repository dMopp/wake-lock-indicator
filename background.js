// Hält pro Tab und Frame den letzten gemeldeten Zustand. Der Service Worker kann jederzeit
// beendet werden, deshalb liegt alles in storage.session.
const STALE_MS = 3 * 60 * 1000;
const KEY = "tabs";
const DOTS_KEY = "dotted";
const READY_KEY = "ready";
const COUNTERS = ["wakeLock", "video", "audio", "webrtc"];
const SEND_MS = 1000;
const IS_FIREFOX = chrome.runtime.getURL("").startsWith("moz-extension:");

let queue = Promise.resolve();

function update(change) {
  queue = queue.then(async () => {
    const { [KEY]: tabs = {} } = await chrome.storage.session.get(KEY);
    if ((await change(tabs)) === false) return;
    await prune(tabs);
    await chrome.storage.session.set({ [KEY]: tabs });
    await refreshBadge(tabs);
  }).catch(console.error);
  return queue;
}

async function prune(tabs) {
  const oldest = Date.now() - STALE_MS;
  for (const [tabId, frames] of Object.entries(tabs)) {
    // Entfernte iframes melden sich nicht ab.
    const existing = await chrome.webNavigation.getAllFrames({ tabId: Number(tabId) }).catch(() => null);
    const frameIds = existing && new Set(existing.map((frame) => String(frame.frameId)));
    for (const [frameId, frame] of Object.entries(frames)) {
      if (frame.at < oldest || (frameIds && !frameIds.has(frameId))) delete frames[frameId];
    }
    if (Object.keys(frames).length === 0) delete tabs[tabId];
  }
}

function summarize(frames) {
  const sum = { wakeLock: 0, video: 0, audio: 0, webrtc: 0 };
  for (const frame of Object.values(frames)) {
    for (const key of COUNTERS) sum[key] += frame[key];
  }
  return sum;
}

// Die Seite kann Meldungen fälschen. Mehr als vier Zähler darf sie nicht im Speicher ablegen.
function readCounters(state) {
  return Object.fromEntries(COUNTERS.map((key) => [key, Math.max(0, Math.trunc(Number(state?.[key])) || 0)]));
}

async function listActive(tabs) {
  const result = [];
  const audible = await chrome.tabs.query({ audible: true });
  const audibleIds = new Set(audible.map((tab) => tab.id));
  const open = await chrome.tabs.query({});
  for (const tab of open) {
    const sum = summarize(tabs[tab.id] || {});
    const sound = audibleIds.has(tab.id);
    if (sound || sum.wakeLock + sum.video + sum.audio + sum.webrtc > 0) {
      result.push({
        ...sum,
        sound,
        id: tab.id,
        windowId: tab.windowId,
        title: tab.title,
        url: tab.url,
      });
    }
  }
  return result;
}

let badgeBytes = null;

// Das Favicon zeichnet bridge.js in der Seite. Hier mit den Rechten der Erweiterung geladen, stünden
// auch Bilder fremder Server lesbar im DOM der Seite.
async function loadBadge() {
  if (!badgeBytes) {
    const response = await fetch(chrome.runtime.getURL("icons/badge.png"));
    badgeBytes = [...new Uint8Array(await response.arrayBuffer())];
  }
  return badgeBytes;
}

// Ein hängender Tab antwortet nicht und darf die Warteschlange nicht für alle anderen anhalten.
// Die Nachricht gilt dann als gesendet, denn sie kommt noch an, sobald er wieder reagiert.
function sendDot(tabId, badge) {
  return Promise.race([
    chrome.tabs.sendMessage(tabId, { type: "dot", badge }, { frameId: 0 }).then(() => true, () => false),
    new Promise((resolve) => setTimeout(resolve, SEND_MS, true)),
  ]);
}

async function refreshDots(active) {
  const { [DOTS_KEY]: dotted = [] } = await chrome.storage.session.get(DOTS_KEY);
  const activeIds = new Set(active.map((tab) => tab.id));
  const badge = await loadBadge();
  await Promise.all(dotted.filter((tabId) => !activeIds.has(tabId)).map((tabId) => sendDot(tabId, null)));
  const next = await Promise.all(active.map(async (tab) => {
    if (dotted.includes(tab.id)) return tab.id;
    // Scheitert das Senden, ist die Seite noch nicht bereit: beim nächsten Durchlauf erneut.
    return (await sendDot(tab.id, badge)) ? tab.id : null;
  }));
  await chrome.storage.session.set({ [DOTS_KEY]: next.filter((tabId) => tabId !== null) });
}

async function refreshBadge(tabs) {
  const active = await listActive(tabs);
  await chrome.action.setBadgeBackgroundColor({ color: "#c62828" });
  await chrome.action.setBadgeText({ text: active.length ? String(active.length) : "" });
  await chrome.action.setTitle({
    title: active.length
      ? active.map((tab) => tab.title).join("\n")
      : chrome.i18n.getMessage("titleIdle"),
  });
  await refreshDots(active);
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message.type === "report" && sender.tab) {
    const tabId = sender.tab.id;
    const frameId = sender.frameId;
    const counters = readCounters(message.state);
    update((tabs) => {
      const frames = (tabs[tabId] = tabs[tabId] || {});
      if (COUNTERS.some((key) => counters[key] > 0)) frames[frameId] = { ...counters, at: Date.now() };
      else delete frames[frameId];
      if (Object.keys(frames).length === 0) delete tabs[tabId];
    });
    return;
  }
  // Frisch gestartetes bridge.js: Einen früheren Punkt hat es gerade entfernt.
  if (message.type === "hello" && sender.tab) {
    update(() => forgetDot(sender.tab.id));
    return;
  }
  if (message.type === "list") {
    update(() => {}).then(async () => {
      const { [KEY]: tabs = {} } = await chrome.storage.session.get(KEY);
      sendResponse(await listActive(tabs));
    });
    return true;
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  update((tabs) => delete tabs[tabId]);
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if ("audible" in changeInfo || "title" in changeInfo) update(() => {});
});

async function forgetDot(tabId) {
  const { [DOTS_KEY]: dotted = [] } = await chrome.storage.session.get(DOTS_KEY);
  await chrome.storage.session.set({ [DOTS_KEY]: dotted.filter((id) => id !== tabId) });
}

// Neues Dokument: Der alte Zustand gilt nicht mehr, im Hauptframe muss auch der Punkt neu gesetzt werden.
function forgetDocument(tabId, frameId) {
  update(async (tabs) => {
    if (frameId !== 0) return Boolean(tabs[tabId]) && delete tabs[tabId][frameId];
    delete tabs[tabId];
    await forgetDot(tabId);
  });
}

// Nicht tabs.onUpdated: Dessen status "loading" kommt in Chromium auch bei pushState und
// Hash-Änderungen, obwohl die Seite samt Verbindungen weiterläuft.
chrome.webNavigation.onCommitted.addListener(({ tabId, frameId }) => {
  forgetDocument(tabId, frameId);
});

// Chromium löst bei Fehlerseiten kein onCommitted aus, Firefox schon. Bei einem Abbruch bleibt
// die alte Seite dagegen offen.
chrome.webNavigation.onErrorOccurred.addListener(({ tabId, frameId, error }) => {
  if (!IS_FIREFOX && error !== "net::ERR_ABORTED") forgetDocument(tabId, frameId);
});

chrome.alarms.onAlarm.addListener(() => update(() => {}));

async function injectIntoOpenTabs() {
  const open = await chrome.tabs.query({ url: ["http://*/*", "https://*/*"], discarded: false });
  await Promise.all(open.map(async (tab) => {
    const target = { tabId: tab.id, allFrames: true };
    await chrome.scripting.executeScript({ target, files: ["bridge.js"] }).catch(() => {});
    await chrome.scripting.executeScript({ target, files: ["hook.js"], world: "MAIN" }).catch(() => {});
  }));
}

// Nach dem Wiedereinschalten kommt weder onInstalled noch onStartup. Der Sitzungsspeicher ist
// dagegen nach Installation, Update, Abschalten und Browserstart immer leer.
function setUp() {
  queue = queue.then(async () => {
    const { [READY_KEY]: ready } = await chrome.storage.session.get(READY_KEY);
    if (ready) return;
    await chrome.storage.session.set({ [READY_KEY]: true });
    await chrome.alarms.create("refresh", { periodInMinutes: 1 });
    // Nicht abwarten: Ein hängender Tab würde sonst die Warteschlange anhalten.
    injectIntoOpenTabs().catch(console.error);
  }).catch(console.error);
}

// Die Listener sorgen nur dafür, dass das Hintergrundskript in diesen Fällen überhaupt startet.
chrome.runtime.onInstalled.addListener(setUp);
chrome.runtime.onStartup.addListener(setUp);
setUp();
