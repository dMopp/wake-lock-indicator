// Isolierter Kontext: reicht Meldungen aus hook.js an den Service Worker weiter und
// tauscht im Hauptframe das Favicon gegen die Variante mit Mond-Plakette.
(() => {
  // Firefox startet Inhaltsskripte in offenen Tabs selbst, das Hintergrundskript danach noch einmal.
  if (window.__wakeLockIndicatorCleanup) window.__wakeLockIndicatorCleanup();

  const REPORT_EVENT = "__wake-lock-indicator";
  const REFRESH_EVENT = "__wake-lock-indicator-refresh";
  const DISABLED_REL = "wake-lock-indicator-disabled";
  const ORIGINAL_REL = "wakeLockIndicatorRel";
  // Der eigene Link ist im DOM markiert: Nach einem Update weiß das neue Skript sonst nicht,
  // welches Icon der Mond der alten Version ist.
  const DOT = "link[data-wake-lock-indicator]";
  const SIZE = 64;
  const FETCH_MS = 3000;
  const SETTLE_MS = 1000;

  // Tab, den eine Version bis 0.3.2 markiert hat. Deren Beobachter läuft in Chromium weiter und
  // schaltet jedes neue Icon ab, deshalb bleibt das Favicon hier bis zum Neuladen, wie es ist.
  const legacy = !document.querySelector(DOT) && document.querySelector(`link[rel="${DISABLED_REL}"]`);

  let badge = null;
  let dotHref = null;
  let iconHref = null;
  let drawing = 0;
  let settleTimer = null;
  let settledAt = 0;

  // Nach einem Update laufen die Listener dieses Skripts weiter, die Erweiterung dazu gibt es nicht mehr.
  const isAlive = () => Boolean(chrome.runtime?.id);

  function send(message) {
    if (isAlive()) chrome.runtime.sendMessage(message).catch(() => {});
  }

  function onReport(event) {
    try {
      send({ type: "report", state: JSON.parse(event.detail) });
    } catch {
      // Kein JSON, also nicht von hook.js.
    }
  }

  // Der Hintergrund soll den Punkt neu setzen und hook.js den Zustand neu melden.
  function refresh() {
    if (window === window.top) send({ type: "hello" });
    window.dispatchEvent(new CustomEvent(REFRESH_EVENT));
  }

  // Seitenfavicons abschalten, sonst wählt der Browser eventuell eines davon statt des Punkts.
  function disablePageIcons() {
    for (const link of document.querySelectorAll(`link[rel~="icon"]:not(${DOT})`)) {
      link.dataset[ORIGINAL_REL] = link.rel;
      link.rel = DISABLED_REL;
    }
  }

  function pageIcon() {
    const links = [...document.querySelectorAll(`link[rel~="icon"]:not(${DOT}), link[rel="${DISABLED_REL}"]`)];
    return links.findLast((link) => link.href && (!link.media || matchMedia(link.media).matches));
  }

  function pageIconHref() {
    return pageIcon()?.href || new URL("/favicon.ico", location.href).href;
  }

  // Die Seite kann den fertigen Punkt aus ihrem DOM auslesen. Darin darf deshalb nur stehen, was
  // sie selbst lesen dürfte: Ein fetch aus dem Inhaltsskript unterliegt dem CORS der Seite, auch
  // nach Umleitungen. Nicht auf tab.favIconUrl, /_favicon/ oder ein <img> ausweichen, die liefern
  // auch Bilder fremder Server.
  async function loadIcon(href) {
    const response = await fetch(href, { signal: AbortSignal.timeout(FETCH_MS) });
    if (!response.ok) throw new Error(`favicon ${response.status}`);
    const blob = await response.blob();
    if (!blob.type.startsWith("image/svg")) return createImageBitmap(blob);

    // createImageBitmap kann kein SVG, und Firefox zeichnet es nur mit fester Größe.
    const svg = new DOMParser().parseFromString(await blob.text(), "image/svg+xml");
    svg.documentElement.setAttribute("width", SIZE);
    svg.documentElement.setAttribute("height", SIZE);
    const url = URL.createObjectURL(new Blob([new XMLSerializer().serializeToString(svg)], { type: "image/svg+xml" }));
    try {
      const image = new Image();
      image.src = url;
      await image.decode();
      return image;
    } finally {
      URL.revokeObjectURL(url);
    }
  }

  // Liefert das Favicon als data-URL mit Mond-Plakette, ohne lesbares Favicon nur die Plakette.
  async function drawDot(href) {
    const BACKING = 17;
    const BADGE = 28;
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = SIZE;
    const context = canvas.getContext("2d");
    const icon = await loadIcon(href).catch(() => null);
    if (icon) context.drawImage(icon, 0, 0, SIZE, SIZE);
    // Dunkler Grund, damit der gelbe Mond auch auf hellen Favicons und Tableisten sichtbar bleibt.
    const center = SIZE - BACKING;
    context.beginPath();
    context.arc(center, center, BACKING, 0, 2 * Math.PI);
    context.fillStyle = "#18181c";
    context.fill();
    const moon = await createImageBitmap(new Blob([new Uint8Array(badge)], { type: "image/png" }));
    context.drawImage(moon, center - BADGE / 2, center - BADGE / 2, BADGE, BADGE);
    return canvas.toDataURL("image/png");
  }

  async function showDot() {
    const current = ++drawing;
    iconHref = pageIconHref();
    const href = await drawDot(iconHref);
    // Inzwischen ausgeblendet oder mit neuem Icon neu begonnen.
    if (current !== drawing) return;
    dotHref = href;
    let link = document.querySelector(DOT);
    if (!link) {
      link = document.createElement("link");
      link.dataset.wakeLockIndicator = "";
    }
    link.rel = "icon";
    link.href = dotHref;
    disablePageIcons();
    if (!link.isConnected) (document.head || document.documentElement).append(link);
    observer.observe(document.head || document.documentElement, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["href", "rel"],
    });
    // Icon während des Zeichnens gewechselt, da lief der Beobachter noch nicht.
    if (pageIconHref() !== iconHref) settleSoon();
  }

  // Höchstens einmal pro Sekunde und nie direkt im Beobachter: Überwacht die Seite ihr Icon auch,
  // würden sich beide sonst endlos gegenseitig korrigieren und den Tab einfrieren.
  function settleSoon() {
    if (settleTimer !== null) return;
    settleTimer = setTimeout(settle, Math.max(0, settledAt + SETTLE_MS - Date.now()));
  }

  function settle() {
    settleTimer = null;
    settledAt = Date.now();
    const link = document.querySelector(DOT);
    if (link && link.getAttribute("href") !== dotHref) {
      // Die Seite hat ihr Icon ändern wollen und dabei den Punkt erwischt.
      let page = pageIcon();
      if (!page) {
        page = document.createElement("link");
        page.rel = "icon";
        link.before(page);
      }
      page.href = link.href;
      link.href = dotHref;
    }
    disablePageIcons();
    if (!link || pageIconHref() !== iconHref) showDot();
  }

  const observer = new MutationObserver(() => {
    // Nach einem Update darf der Beobachter der alten Version nicht mehr eingreifen.
    if (isAlive()) settleSoon();
    else observer.disconnect();
  });

  function hideDot() {
    drawing++;
    clearTimeout(settleTimer);
    settleTimer = null;
    observer.disconnect();
    const link = document.querySelector(DOT);
    if (!link) return;
    link.remove();
    const disabled = document.querySelectorAll(`link[rel="${DISABLED_REL}"]`);
    for (const link of disabled) link.rel = link.dataset[ORIGINAL_REL];
    if (disabled.length === 0) {
      // Seite ohne eigenen Link: Der Browser soll wieder das Standard-Favicon verwenden.
      const fallback = document.createElement("link");
      fallback.rel = "icon";
      fallback.href = "/favicon.ico";
      (document.head || document.documentElement).append(fallback);
    }
  }

  function onMessage(message) {
    if (message.type !== "dot" || legacy) return;
    badge = message.badge;
    if (badge) showDot();
    else hideDot();
  }

  // Im bfcache erreicht keine Nachricht die Seite, der Punkt bliebe nach "Zurück" stehen.
  function onPageHide() {
    if (isAlive()) hideDot();
  }

  // Verzögert, weil der Hintergrund den Tab bei onCommitted erst noch vergisst.
  function onPageShow(event) {
    if (event.persisted) setTimeout(refresh, 500);
  }

  window.addEventListener(REPORT_EVENT, onReport);
  window.addEventListener("pagehide", onPageHide);
  window.addEventListener("pageshow", onPageShow);
  chrome.runtime.onMessage.addListener(onMessage);

  window.__wakeLockIndicatorCleanup = () => {
    window.removeEventListener(REPORT_EVENT, onReport);
    window.removeEventListener("pagehide", onPageHide);
    window.removeEventListener("pageshow", onPageShow);
    chrome.runtime?.onMessage?.removeListener(onMessage);
    hideDot();
  };

  // Den Punkt eines Vorgängers wegräumen, der nicht mehr selbst aufräumen konnte.
  hideDot();
  refresh();
})();
