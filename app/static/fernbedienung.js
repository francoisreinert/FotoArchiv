// FotoArchiv mit Fernbedienung oder Tastatur bedienen (z. B. am Fernseher mit Siri Remote, Air-Mouse, CEC):
//  Pfeile   bewegen eine sichtbare Markierung – in der Fotoübersicht von Foto zu Foto, sonst zum nächsten Knopf/Link
//           in dieser Richtung (Seitenleiste, Kopfzeile, Seiteninhalt, offene Fenster)
//  OK/Enter öffnet das markierte Foto bzw. drückt den Knopf
//  Zurück   (Escape oder Backspace) schließt Betrachter/Fenster, hebt eine Auswahl auf, springt aus dem Inhalt in die
//           Seitenleiste; dort optional zurück zur aufrufenden Seite (?zurueck=http://localhost:8080/ beim Öffnen)
// Maus und Tastenkürzel bleiben wie gehabt; nichts hiervon wird gespeichert außer der Rücksprung-Adresse dieser Sitzung.
(function () {
  const q = new URLSearchParams(location.search).get("zurueck");
  if (q && /^https?:\/\/(localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|100\.\d+\.\d+\.\d+|[\w-]+\.local)(:\d+)?(\/|$)/.test(q)) {
    try { sessionStorage.setItem("fa_zurueck", q); } catch { /* egal */ }
  }
  const zurueckUrl = () => { try { return sessionStorage.getItem("fa_zurueck"); } catch { return null; } };

  const SEL = "a[href], button:not([disabled]), input:not([type=hidden]):not([disabled]), select:not([disabled]), textarea, [tabindex]:not([tabindex='-1'])";
  const sichtbar = el => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2 || r.bottom < 0 || r.top > innerHeight || r.right < 0 || r.left > innerWidth) return false;
    if (el.closest("[hidden]")) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== "hidden" && cs.display !== "none" && cs.pointerEvents !== "none";
  };
  const offen = () => !viewer.el.hidden || $("#show") || (typeof ed !== "undefined" && ed.open) || (typeof vLive === "function" && vLive());
  const bereich = () => [...document.querySelectorAll(".modal-bg")].pop() || document;  // offenes Fenster: nur darin
  const ziele = () => [...bereich().querySelectorAll(SEL)].filter(el => !el.closest(".vgrid") && !el.closest("#viewer") && sichtbar(el));
  const zellen = () => (currentGrid && bereich() === document ? [...currentGrid.el.querySelectorAll(".cell")].filter(sichtbar) : []);

  // Aus dem Inhalt geht es nur nach links in die Seitenleiste, nicht nach oben/unten (sonst landet man am Seitenende dort)
  const ohneSeite = (von, richtung, liste) => (richtung === "ArrowLeft" || $("#side").contains(von) ? liste : liste.filter(el => !$("#side").contains(el)));

  // nächstes Ziel in Pfeilrichtung: Abstand in Richtung + doppelt gewichtete Lücke quer dazu (0, wenn sich beide
  // quer überlappen – breite Eingabefelder unter schmalen Knöpfen) + wenig Gewicht auf den Versatz der Mitten
  function naechstes(von, richtung, kandidaten) {
    const a = von.getBoundingClientRect ? von.getBoundingClientRect() : von;
    const ax = a.left + a.width / 2, ay = a.top + a.height / 2;
    let best = null, bestW = Infinity;
    for (const k of kandidaten) {
      if (k === von || k.contains(von) || von.contains(k)) continue;
      const b = k.getBoundingClientRect(), bx = b.left + b.width / 2, by = b.top + b.height / 2;
      const lueckeX = Math.max(0, b.left - a.right, a.left - b.right), lueckeY = Math.max(0, b.top - a.bottom, a.top - b.bottom);
      let haupt, quer;
      if (richtung === "ArrowRight") { if (b.left < a.right - 8 || bx <= ax) continue; haupt = b.left - a.right; quer = 2 * lueckeY + 0.05 * Math.abs(by - ay); }
      else if (richtung === "ArrowLeft") { if (b.right > a.left + 8 || bx >= ax) continue; haupt = a.left - b.right; quer = 2 * lueckeY + 0.05 * Math.abs(by - ay); }
      else if (richtung === "ArrowDown") { if (b.top < a.bottom - 8 || by <= ay) continue; haupt = b.top - a.bottom; quer = 2 * lueckeX + 0.05 * Math.abs(bx - ax); }
      else { if (b.bottom > a.top + 8 || by >= ay) continue; haupt = a.top - b.bottom; quer = 2 * lueckeX + 0.05 * Math.abs(bx - ax); }
      const w = Math.max(0, haupt) + quer;
      if (w < bestW) { bestW = w; best = k; }
    }
    return best;
  }

  // ---- Fotoübersicht (virtuelles Raster: Zellen außerhalb des Bildschirms gibt es nicht im DOM) ----
  const markiere = g => {
    g.el.querySelectorAll(".cell.kf").forEach(c => c.classList.remove("kf"));
    if (g.kf != null) { const c = g.el.querySelector(`.cell[data-i="${g.kf}"]`); if (c) c.classList.add("kf"); }
  };
  const render0 = VGrid.prototype.render;
  VGrid.prototype.render = function () { render0.call(this); markiere(this); };
  function rasterAn(g, i, spalteBehalten) {
    if (!spalteBehalten) g.kcol = null;
    g.kf = Math.max(0, Math.min(i, g.ids.length - 1));
    g.el.tabIndex = -1;
    if (document.activeElement !== g.el) g.el.focus({ preventScroll: true });
    g.scrollToIndex(g.kf);
    g.render();
    markiere(g);
  }
  const imRaster = () => currentGrid && document.activeElement === currentGrid.el && currentGrid.kf != null;
  function rasterSchritt(g, key) {
    const ri = g.rows.findIndex(r => r.t === "r" && g.kf >= r.start && g.kf < r.end);
    const row = g.rows[ri], col = g.kf - row.start;
    if (key === "ArrowRight") { g.kcol = null; return g.kf + 1 < g.ids.length ? g.kf + 1 : null; }
    if (key === "ArrowLeft") { g.kcol = null; return col > 0 ? g.kf - 1 : null; }  // ganz links: hinaus (Seitenleiste)
    const d = key === "ArrowDown" ? 1 : -1;
    if (g.kcol == null) g.kcol = col;  // gewünschte Spalte merken: kurze Monatszeilen verschieben sie nicht dauerhaft
    for (let r = ri + d; r >= 0 && r < g.rows.length; r += d) {
      const z = g.rows[r];
      if (z.t === "r") return Math.min(z.start + g.kcol, z.end - 1);
    }
    return null;  // oberste/unterste Zeile: hinaus
  }
  // Raster verlassen (Kopf der Seite, Seitenleiste)
  function hinaus(g, key) {
    const c = g.el.querySelector(`.cell[data-i="${g.kf}"]`);
    const ziel = c && naechstes(c, key, ohneSeite(c, key, ziele()));
    if (ziel) { ziel.focus(); return true; }
    return false;
  }

  function fokussiere(el) {
    if (currentGrid && el.classList && el.classList.contains("cell")) rasterAn(currentGrid, +el.dataset.i);
    else { el.focus(); if (el.scrollIntoView) el.scrollIntoView({ block: "nearest" }); }
  }

  function startpunkt() {
    if (currentGrid && currentGrid.ids.length) {
      const k = currentGrid.kf, sichtbarK = k != null && zellen().some(c => +c.dataset.i === k);
      const erste = zellen().sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top || +a.dataset.i - +b.dataset.i)[0];
      return rasterAn(currentGrid, sichtbarK ? k : erste ? +erste.dataset.i : 0);
    }
    const inhalt = ziele().filter(el => main.contains(el));
    const el = inhalt[0] || $("#side a.active") || ziele()[0];
    if (el) el.focus();
  }

  function zurueck() {
    if (selGrid) { selGrid.clearSel(); return; }
    const a = document.activeElement;
    if (!a || !$("#side").contains(a)) { ($("#side a.active") || $("#side a")).focus(); return; }
    const u = zurueckUrl();
    if (u) location.href = u;
  }

  // Zustand VOR allen anderen Tastenkürzeln merken (die schließen Betrachter/Fenster schon beim selben Tastendruck)
  let vorher = {};
  window.addEventListener("keydown", () => {
    vorher = { viewer: !viewer.el.hidden, fenster: !!$(".modal-bg") || !!$(".popover"), auswahl: !!selGrid, offen: !!offen() };
  }, true);

  document.addEventListener("keydown", e => {
    if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey) return;
    const k = e.key, a = document.activeElement;
    if (vorher.viewer) {  // Betrachter: Pfeile/Escape regelt er selbst; Backspace = Zurück
      if (k === "Backspace" && !(a && a.matches("input, textarea"))) { e.preventDefault(); if ($(".popover")) closePopover(); else closeViewer(); }
      return;
    }
    if (vorher.offen) return;
    const tippt = a && a.matches("input:not([type=checkbox]):not([type=radio]):not([type=range]):not([type=button]), textarea, [contenteditable]");
    const pfeil = /^Arrow(Up|Down|Left|Right)$/.test(k);

    if (k === "Backspace") {
      if (tippt) return;
      e.preventDefault();
      if (vorher.fenster) { closePopover(); return; }
      zurueck();
      return;
    }
    if (k === "Escape") {  // Fenster/Auswahl regeln die vorhandenen Kürzel; sonst Zurück
      if (vorher.fenster || vorher.auswahl) return;
      if (tippt) { a.blur(); a.focus(); }
      zurueck();
      return;
    }
    if (k === "Enter" && imRaster()) {
      e.preventDefault();
      const g = currentGrid;
      g.scrollToIndex(g.kf); g.render();
      const c = g.el.querySelector(`.cell[data-i="${g.kf}"]`);
      if (c) c.click();
      return;
    }
    if (k === "Enter" && a && a.tagName === "SELECT" && a.showPicker) { e.preventDefault(); try { a.showPicker(); } catch { /* egal */ } return; }
    if (!pfeil) return;

    if (tippt) {  // im Textfeld: links/rechts bewegen den Cursor, erst am Rand geht es hinaus
      if (a.tagName === "TEXTAREA" && (k === "ArrowUp" || k === "ArrowDown")) return;
      if (k === "ArrowLeft" && !(a.selectionStart === 0 && a.selectionEnd === 0)) return;
      if (k === "ArrowRight" && a.selectionStart != null && a.selectionEnd < (a.value || "").length) return;
    }
    if (a && a.matches("input[type=range]") && (k === "ArrowLeft" || k === "ArrowRight")) return;
    if (!$("#tvbar").hidden && (k === "ArrowLeft" || k === "ArrowRight") && !a) return;  // Diashow am Fernseher

    e.preventDefault();
    if (imRaster()) {
      const g = currentGrid, n = rasterSchritt(g, k);
      if (n != null) rasterAn(g, n, k === "ArrowUp" || k === "ArrowDown");
      else hinaus(g, k);
      return;
    }
    if (!a || a === document.body || !sichtbar(a)) { startpunkt(); return; }
    if (k === "ArrowRight" && $("#side").contains(a) && !vorher.fenster) {  // aus der Seitenleiste in den Inhalt
      if (currentGrid && currentGrid.ids.length) { startpunkt(); return; }
      const z = naechstes(a, k, ziele().filter(el => main.contains(el)));
      if (z) { fokussiere(z); return; }
    }
    const kand = ziele().concat(zellen());
    const ziel = naechstes(a, k, ohneSeite(a, k, kand));
    if (ziel) fokussiere(ziel);
  });

  // Nach dem Schließen des Betrachters wieder auf dem zuletzt gezeigten Foto stehen
  const close0 = closeViewer;
  closeViewer = function () {  // eslint-disable-line no-global-assign
    const g = currentGrid, warImRaster = g && g.kf != null && g.ids === viewer.ids, i = viewer.i;
    close0();
    if (warImRaster) rasterAn(g, Math.min(i, g.ids.length - 1));
  };
  // Klick in eine Zelle (Maus) setzt die Markierung mit
  document.addEventListener("click", e => {
    const c = e.target.closest && e.target.closest(".vgrid .cell");
    if (c && currentGrid) { currentGrid.kf = +c.dataset.i; markiere(currentGrid); }
  }, true);
})();
