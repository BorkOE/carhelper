/* The public share page: just the map for one car, no logging controls.
 * Reuses map.js (car pin, Malmö rules, permit zone, fullscreen) and wires the
 * "Öppna i kartapp" link the same way app.js does.
 */
(function () {
  "use strict";

  const mapEl = document.getElementById("map");
  if (!mapEl) return;

  if (!window.L) {
    const box = document.createElement("p");
    box.className = "form-error";
    box.setAttribute("role", "alert");
    box.textContent = "Kartan kunde inte laddas. Ladda om sidan.";
    document.body.insertBefore(box, document.body.firstChild);
    return;
  }
  if (!window.CarhelperMap) {
    const box = document.createElement("p");
    box.className = "form-error";
    box.setAttribute("role", "alert");
    box.textContent = "Kartan kunde inte startas. Ladda om sidan.";
    document.body.insertBefore(box, document.body.firstChild);
    return;
  }

  const config = JSON.parse(mapEl.dataset.config);
  window.CarhelperMap.create(mapEl, config);

  const openInMaps = document.getElementById("open-in-maps");
  if (openInMaps && config.lat != null) {
    const apple = /iPhone|iPad|iPod|Macintosh/.test(navigator.userAgent);
    openInMaps.href = apple
      ? "https://maps.apple.com/?daddr=" + config.lat + "," + config.lon
      : "https://www.google.com/maps/dir/?api=1&destination=" + config.lat + "," + config.lon;
  }
})();
