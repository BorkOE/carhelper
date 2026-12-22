/* The logging sheet and the two entry paths (§7.4, D17).
 *
 * Two buttons, two intents:
 *
 *  - "Parkera här och nu (GPS)" samples the position (geolocate.js) and opens the kerb
 *    question with the phone's own fix;
 *  - "Placera pin (manuell loggning)" arms the map: the page scrolls to it, the next tap
 *    drops the pin, and only then does the sheet open — with the retro time fields, because
 *    a hand-placed pin is exactly the case where "now" may not be the truth.
 *
 * Saving posts to /api/cars/<id>/parkings and reloads /app, where the server renders the new
 * card — one renderer, so the sheet cannot disagree with the page behind it.
 */
(function () {
  "use strict";

  const mapEl = document.getElementById("map");
  if (!mapEl) return;

  function fatal(message) {
    const box = document.createElement("p");
    box.className = "form-error app-fatal";
    box.setAttribute("role", "alert");
    box.textContent = message;
    document.body.insertBefore(box, document.body.firstChild);
    window.scrollTo(0, 0);
  }

  // A half-loaded page is worse than a broken one: say so instead of returning silently.
  if (!window.L) {
    fatal("Kartan kunde inte laddas. Ladda om sidan.");
    return;
  }
  if (!window.CarhelperMap || window.CarhelperMap.API !== 4) {
    fatal(
      "Sidan blandar en gammal och en ny version av appen. Ladda om sidan (dra nedåt i webbläsaren)."
    );
    return;
  }

  const config = JSON.parse(mapEl.dataset.config);
  const carId = mapEl.dataset.carId;
  const csrf = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";

  const $ = function (id) {
    return document.getElementById(id);
  };
  const sheet = $("sheet");
  const statusLine = $("position-status");
  const errorBox = $("sheet-error");
  const kerbBox = $("kerb-options");
  const retroBox = $("retro-time");
  const parkedInput = $("parked-at");
  const retroWarning = $("retro-warning");
  const pinHint = $("pin-hint");
  const saveButton = $("save-parking");
  const openNote = $("sheet-open-note");
  const placePinButton = $("place-pin");
  const pinModeHint = $("pin-mode-hint");

  let mapApi;
  try {
    mapApi = window.CarhelperMap.create(mapEl, config);
  } catch (error) {
    fatal("Kartan kunde inte startas: " + error.message + ". Ladda om sidan.");
    return;
  }

  let mode = "gps"; // "gps" | "pin"
  let accuracy = null;
  let pickedByHand = false;
  let nearby = null;
  let placing = false; // the map is waiting for the tap that drops the pin

  // --- small helpers ---------------------------------------------------------------

  function pad(value) {
    return String(value).padStart(2, "0");
  }

  function localInputValue(date) {
    return (
      date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" + pad(date.getDate()) +
      "T" + pad(date.getHours()) + ":" + pad(date.getMinutes())
    );
  }

  function showError(message) {
    errorBox.textContent = message;
    errorBox.hidden = false;
  }

  function clearError() {
    errorBox.hidden = true;
    errorBox.textContent = "";
  }

  function pick() {
    return mapApi.pickPosition();
  }

  // --- the sheet -------------------------------------------------------------------

  function openSheet() {
    sheet.hidden = false;
    clearError();
    if (config.openParkedAt) {
      openNote.textContent =
        "Den förra parkeringen avslutas " + config.openParkedAt + " när du sparar.";
      openNote.hidden = false;
    }
    document.body.classList.add("sheet-open");
  }

  function closeSheet() {
    sheet.hidden = true;
    document.body.classList.remove("sheet-open");
    mapApi.hidePick();
    pickedByHand = false;
    disarmPin();
    mapApi.setRulesClickable(true);
  }

  async function loadNearby() {
    const point = pick();
    if (!point) return;
    kerbBox.innerHTML = "";
    saveButton.disabled = true;
    statusLine.textContent = "Hämtar regler nära positionen…";
    try {
      const response = await fetch(
        "/api/cars/" + carId + "/rules/nearby?lat=" + point.lat + "&lon=" + point.lng,
        { headers: { Accept: "application/json" }, credentials: "same-origin" }
      );
      if (!response.ok) throw new Error("Kunde inte hämta reglerna.");
      nearby = await response.json();
      renderKerbs(nearby);
      saveButton.disabled = false;
    } catch (error) {
      statusLine.textContent = "";
      showError(error.message);
    }
  }

  function renderKerbs(data) {
    kerbBox.innerHTML = "";
    const groups = new Map();
    (data.miljo || []).forEach(function (hit) {
      const key = hit.gid;
      if (!groups.has(key)) {
        groups.set(key, { gid: key, distance: hit.distance_m, labels: [], text: hit.text });
      }
      groups.get(key).labels.push(hit.day + ":e " + hit.tid);
    });

    if (groups.size === 0) {
      statusLine.textContent =
        "Inga datumregler hittades nära positionen — spara ändå om du vill, då säger appen att gränsen är okänd.";
    } else {
      statusLine.textContent =
        "Närmast förvald. Osäker? Välj ”Vet inte” så tar vi alla regler inom " +
        data.conservative_radius_m +
        " m.";
    }

    let first = true;
    groups.forEach(function (group) {
      const id = "kerb-" + group.gid;
      const wrapper = document.createElement("label");
      wrapper.className = "kerb-option";
      const radio = document.createElement("input");
      radio.type = "radio";
      radio.name = "kerb";
      radio.value = String(group.gid);
      radio.id = id;
      if (first) {
        radio.checked = true;
        first = false;
      }
      const text = document.createElement("span");
      text.innerHTML =
        "<strong>" + group.labels.join(" / ") + "</strong> · " +
        Math.round(group.distance) + " m" +
        '<br><small class="hint">' + group.text + "</small>";
      wrapper.appendChild(radio);
      wrapper.appendChild(text);
      kerbBox.appendChild(wrapper);
    });

    const unsure = document.createElement("label");
    unsure.className = "kerb-option kerb-unsure";
    unsure.innerHTML =
      '<input type="radio" name="kerb" value="">' +
      "<span><strong>Vet inte</strong><br><small class=\"hint\">Använd alla regler inom " +
      data.conservative_radius_m +
      " m — vi tar den tidigaste.</small></span>";
    kerbBox.appendChild(unsure);
  }

  // --- path 1: GPS ------------------------------------------------------------------

  async function useGps() {
    mode = "gps";
    pickedByHand = false;
    retroBox.hidden = true;
    pinHint.hidden = false;
    clearError();
    statusLine.textContent =
      "Söker GPS i " + config.gpsSampleSeconds + " sekunder — håll still.";
    saveButton.disabled = true;

    try {
      if (!window.CarhelperGeo) throw new Error("GPS-modulen laddades inte. Ladda om sidan.");
      const fix = await window.CarhelperGeo.sample({
        seconds: config.gpsSampleSeconds,
        minSamples: config.gpsMinSamples,
        maxAccuracy: config.gpsMaxAccuracyM,
      });
      accuracy = fix.accuracy;
      mapApi.showPick(fix.lat, fix.lon);
      mapApi.focusPoint(fix.lat, fix.lon, 18);
      mapApi.onPickMoved(function () {
        pickedByHand = true;
      });
      const shaky = fix.accuracy > 25 || fix.spread > 30;
      statusLine.textContent =
        "Position hittad: ±" + Math.round(fix.accuracy) + " m (" + fix.samples + " mätningar)" +
        (shaky ? " — GPS:en är ostadig, flytta nålen om den hamnar fel." : ".");
      await loadNearby();
      mapApi.focusPoint(fix.lat, fix.lon, 18);
    } catch (error) {
      accuracy = null;
      showError(error.message);
      if (error.last) {
        // Start the pin where the phone thinks it is, even if the fix was too shaky to
        // claim an accuracy for — dragging from "roughly right" beats dragging from the
        // middle of the city.
        mapApi.showPick(error.last.lat, error.last.lon);
        mapApi.focusPoint(error.last.lat, error.last.lon, 18);
      }
      startPin(true).catch(function (failure) {
        showError("Något gick fel: " + failure.message);
      });
    }
  }

  // --- path 2: the pin --------------------------------------------------------------

  function armPin() {
    if (placing) {
      disarmPin();
      return;
    }
    placing = true;
    mapApi.setRulesClickable(false);
    mapApi.hidePick();
    pinModeHint.hidden = false;
    placePinButton.setAttribute("aria-pressed", "true");
    placePinButton.textContent = "Avbryt placering";

    // The map is the instrument here, so bring it into view first.
    mapEl.scrollIntoView({ behavior: "smooth", block: "center" });
    if (mapApi.isFullscreen()) mapApi.setFullscreen(false);

    mapApi.onMapClick(function (lat, lon) {
      mapApi.offMapClick();
      placing = false;
      pinModeHint.hidden = true;
      placePinButton.setAttribute("aria-pressed", "false");
      placePinButton.textContent = "Placera pin (manuell loggning)";
      mapApi.showPick(lat, lon);
      openSheet();
      startPin(false, { lat: lat, lon: lon }).catch(function (failure) {
        showError("Något gick fel: " + failure.message);
      });
    });
  }

  function disarmPin() {
    if (!placing) return;
    placing = false;
    mapApi.setRulesClickable(true);
    mapApi.offMapClick();
    pinModeHint.hidden = true;
    placePinButton.setAttribute("aria-pressed", "false");
    placePinButton.textContent = "Placera pin (manuell loggning)";
  }

  async function startPin(keepMessage, point) {
    mode = "pin";
    pickedByHand = true;
    mapApi.setRulesClickable(false);
    // In pin mode the map is the evidence: no dimming and a shorter panel, so the pin stays
    // visible above it while the user answers the kerb question. This also covers the GPS
    // that failed to get a usable fix.
    sheet.classList.add("sheet-pin");
    // The sheet covers the bottom of the screen, so the map has to sit at the top of it —
    // otherwise the pin lands behind the panel and the user cannot confirm the place.
    mapEl.scrollIntoView({ behavior: "smooth", block: "start" });
    retroBox.hidden = false;
    pinHint.hidden = false;
    saveButton.disabled = false;

    const centre = point || pick() || mapApi.map.getCenter();
    // A Leaflet LatLng calls it `lng`; the map-click handler passes `lon`. Normalise here
    // instead of hoping: `undefined` reached showPick once and killed the whole fallback.
    const centreLon = "lng" in centre ? centre.lng : centre.lon;
    mapApi.showPick(centre.lat, centreLon);
    mapApi.focusPoint(centre.lat, centreLon, 18);
    mapApi.onPickMoved(function () {
      pickedByHand = true;
      if (!keepMessage) statusLine.textContent = "Nål flyttad — kontrollera gatusidan.";
      loadNearby();
    });
    mapApi.onMapClick(function (lat, lon) {
      mapApi.showPick(lat, lon);
      loadNearby();
    });

    if (!keepMessage) statusLine.textContent = "Dra nålen dit bilen står, eller tryck på kartan.";
    if (!parkedInput.value) {
      parkedInput.value = localInputValue(new Date());
      parkedInput.max = localInputValue(new Date());
    }
    await loadNearby();
    // After the kerbs render the panel is at its full height — now the pin can be placed
    // in the strip that is actually visible.
    const final = pick();
    if (final) mapApi.focusPoint(final.lat, final.lng, 18);
  }

  // --- retro time ------------------------------------------------------------------

  function setQuickTime(kind) {
    const now = new Date();
    const target = new Date(now.getTime());
    if (kind === "morning") {
      target.setHours(8, 0, 0, 0);
      if (now.getHours() < 8) target.setDate(target.getDate() - 1);
    } else if (kind === "yesterday-evening") {
      target.setDate(target.getDate() - 1);
      target.setHours(18, 0, 0, 0);
    } else {
      target.setDate(target.getDate() - 1);
      target.setHours(8, 0, 0, 0);
    }
    parkedInput.value = localInputValue(target);
    checkRetroWarning();
  }

  function checkRetroWarning() {
    if (!parkedInput.value) {
      retroWarning.hidden = true;
      return;
    }
    const chosen = new Date(parkedInput.value);
    const days = (Date.now() - chosen.getTime()) / 86400000;
    if (days > 7) {
      retroWarning.textContent =
        "Tiden ligger mer än 7 dygn bakåt — boendeparkeringens gräns är redan passerad.";
      retroWarning.hidden = false;
    } else if (chosen.getTime() > Date.now()) {
      retroWarning.textContent = "Tiden ligger i framtiden.";
      retroWarning.hidden = false;
    } else {
      retroWarning.hidden = true;
    }
  }

  // --- save ------------------------------------------------------------------------

  async function save() {
    const point = pick();
    if (!point) {
      showError("Välj en position först.");
      return;
    }
    const chosen = Array.from(document.querySelectorAll('input[name="kerb"]:checked')).map(
      function (radio) {
        return radio.value;
      }
    );
    const body = {
      lat: point.lat,
      lon: point.lng,
      position_source: mode === "gps" && !pickedByHand ? "gps" : "pin",
      accuracy_m: mode === "gps" && !pickedByHand && accuracy ? Math.round(accuracy * 10) / 10 : null,
      chosen_gids: chosen.filter(Boolean).map(Number),
      section_gid: (nearby && nearby.section_gid) || null,
      parked_at: mode === "pin" && parkedInput.value ? parkedInput.value : null,
    };

    saveButton.disabled = true;
    saveButton.textContent = "Sparar…";
    clearError();
    try {
      const response = await fetch("/api/cars/" + carId + "/parkings", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        credentials: "same-origin",
        body: JSON.stringify(body),
      });
      const payload = await response.json().catch(function () {
        return {};
      });
      if (response.status === 201) {
        window.location.href = "/app?loggad=1";
        return;
      }
      if (response.status === 409) {
        showError(
          (payload.error && payload.error.message) ||
            "Tiden ligger före den parkering som redan är öppen."
        );
      } else {
        showError(
          (payload.error && payload.error.message) || "Kunde inte spara parkeringen."
        );
      }
    } catch (error) {
      showError("Nätverket svek: " + error.message);
    } finally {
      saveButton.disabled = false;
      saveButton.textContent = "Spara parkering";
    }
  }

  // --- wiring ----------------------------------------------------------------------

  const parkHere = $("park-here");
  if (parkHere) {
    parkHere.addEventListener("click", function () {
      openSheet();
      useGps();
    });
  }
  if (placePinButton) placePinButton.addEventListener("click", armPin);
  $("sheet-close").addEventListener("click", closeSheet);
  saveButton.addEventListener("click", save);
  parkedInput.addEventListener("input", checkRetroWarning);
  document.querySelectorAll("#quick-times [data-quick]").forEach(function (button) {
    button.addEventListener("click", function () {
      setQuickTime(button.dataset.quick);
    });
  });
  sheet.addEventListener("keydown", function (event) {
    if (event.key === "Escape") closeSheet();
  });

  const openInMaps = $("open-in-maps");
  if (openInMaps && config.lat != null) {
    const apple = /iPhone|iPad|iPod|Macintosh/.test(navigator.userAgent);
    openInMaps.href = apple
      ? "https://maps.apple.com/?daddr=" + config.lat + "," + config.lon
      : "https://www.google.com/maps/dir/?api=1&destination=" + config.lat + "," + config.lon;
  }
})();
