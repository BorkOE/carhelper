/* The Leaflet map (§7.3): car pin, the miljöparkering lines for the current viewport, and
 * a draggable pick marker for the "log a forgotten parking" path.
 *
 * The lines come from /api/cars/<id>/rules/geojson?bbox=… on every settle of the map, so a
 * phone never downloads all 2 279 of them. Colours follow the ban window, like Malmö's own
 * map: green 08–12, blue 12–16, red 18–22.
 */
(function () {
  "use strict";

  const MALMO = [55.6049, 13.0038];

  function popupHtml(props) {
    // The geojson features carry no next_ban, so no "next time" line is shown; only the
    // rule text and, for a weekday rule, the note that it does not drive a deadline.
    const notes = [];
    if (props.next_ban) notes.push("Nästa gång: " + props.next_ban);
    if (props.kind === "other") notes.push("Veckoregel, styr ingen deadline");
    return (
      '<div class="popup">' +
      "<p><strong>" +
      (props.text || "") +
      "</strong></p>" +
      (notes.length ? '<p class="hint">' + notes.join(" · ") + "</p>" : "") +
      "</div>"
    );
  }

  function create(el, config) {
    // The authenticated app endpoints and the public share endpoints have different bases;
    // the config names the base (share links) or leaves it to the car id (the app).
    const rulesBase =
      config.rulesBase || (config.carId ? "/api/cars/" + config.carId + "/rules/geojson" : null);
    const map = L.map(el, {
      zoomControl: true,
      attributionControl: true,
      // A popup opened from a rule line must stay until the user closes it (or taps
      // another rule): a stray tap or a pan is not a reason to lose the text.
      closePopupOnClick: false,
      center: config.lat != null ? [config.lat, config.lon] : MALMO,
      zoom: config.lat != null ? 17 : 13,
    });

    L.tileLayer(config.tileUrl, {
      maxZoom: 19,
      attribution: config.attribution,
    }).addTo(map);

    // The permit zone sits below the rule lines: a wide violet band that says "you may
    // stand here", never something that can hide a ban.
    map.createPane("permitPane");
    map.getPane("permitPane").style.zIndex = 350;
    const permitLayer = L.geoJSON(null, {
      pane: "permitPane",
      interactive: false,
      style: function () {
        return {
          color: "#7c3aed",
          weight: 10,
          opacity: 0.28,
          lineCap: "round",
        };
      },
    }).addTo(map);

    // The visible lines are 2–4 px wide — too thin to hit with a thumb. A second,
    // invisible copy of the same geometry with a fat stroke is the click target: it
    // receives the taps while the drawn line above stays crisp.
    const HIT_WEIGHT = 34;
    const rulesLayer = L.geoJSON(null, {
      interactive: false,
      style: function (feature) {
        return {
          color: (feature.properties && feature.properties.colour) || "#62675c",
          weight: feature.properties && feature.properties.kind === "other" ? 2 : 4,
          opacity: 0.85,
          dashArray: feature.properties && feature.properties.kind === "other" ? "4 4" : null,
        };
      },
    }).addTo(map);

    const hitLayer = L.geoJSON(null, {
      style: function () {
        return {
          className: "rule-hit",
          color: "#000000",
          opacity: 0,
          weight: HIT_WEIGHT,
          fill: false,
          interactive: true,
        };
      },
      onEachFeature: function (feature, layer) {
        layer.on("click", function (event) {
          if (!rulesClickable) {
            // Pin placement owns the next tap: hand the click to the map handler.
            map.fire("click", { latlng: event.latlng, originalEvent: event.originalEvent });
            return;
          }
          L.DomEvent.stop(event);
          openRulePopup(event.latlng, feature.properties || {});
        });
      },
    }).addTo(map);

    // One map-level popup, not a popup bound to the line: reloading the rules on moveend
    // clears the layer, and a bound popup died with it (the "vanishes after a few seconds"
    // report). This one survives pans and data refreshes until closed.
    const rulePopup = L.popup({
      autoClose: false,
      closeButton: true,
      closeOnClick: false,
      maxWidth: 300,
      minWidth: 180,
      className: "rule-popup",
      autoPan: true,
    });

    let rulesClickable = true;

    function openRulePopup(latlng, props) {
      // The sticky action bar covers the bottom of the map on a phone; keep the popup
      // above it so its text and close button are actually reachable.
      const bar = document.querySelector(".screen-actions");
      const barHeight =
        bar && !fullscreen && bar.getBoundingClientRect().height
          ? bar.getBoundingClientRect().height
          : 0;
      rulePopup.options.autoPanPaddingTopLeft = L.point(12, 12);
      rulePopup.options.autoPanPaddingBottomRight = L.point(12, Math.round(barHeight) + 16);
      rulePopup.setLatLng(latlng).setContent(popupHtml(props)).openOn(map);
    }

    let carMarker = null;
    if (config.lat != null) {
      carMarker = L.circleMarker([config.lat, config.lon], {
        radius: 9,
        color: "#16170f",
        weight: 3,
        fillColor: "#ffd166",
        fillOpacity: 1,
      }).addTo(map);
    }

    let pickMarker = null;
    let pickHandlers = [];
    let lastBbox = null;
    let timer = null;
    let fullscreen = false;
    let fullscreenButton = null;

    // --- fullscreen (§7.3) ----------------------------------------------------------
    //
    // CSS, not the Fullscreen API: iOS Safari refuses `requestFullscreen` on anything but a
    // video, and this app is installed as a PWA on iPhones. A fixed-position container
    // gives the same effect everywhere and keeps the sheet above it (z-index 1000 vs 900).

    function setFullscreen(on) {
      fullscreen = on;
      el.classList.toggle("map-fullscreen", on);
      // Leaflet writes `position: relative` *inline* on the container when it initialises,
      // and an inline declaration beats any stylesheet rule — so fullscreen has to set it
      // on the element as well, not only in the class.
      el.style.position = on ? "fixed" : "relative";
      document.body.classList.toggle("map-fullscreen-open", on);
      if (fullscreenButton) {
        fullscreenButton.textContent = on ? "✕" : "⛶";
        fullscreenButton.setAttribute(
          "aria-label",
          on ? "Stäng helskärm" : "Helskärm"
        );
        fullscreenButton.title = on ? "Stäng helskärm" : "Helskärm";
      }
      // Twice: once after the class change, once after the transition, or Leaflet keeps
      // painting into the old size.
      setTimeout(function () {
        map.invalidateSize();
      }, 60);
      setTimeout(function () {
        map.invalidateSize();
      }, 320);
    }

    const FullscreenControl = L.Control.extend({
      options: { position: "topright" },
      onAdd: function () {
        const container = L.DomUtil.create("div", "leaflet-bar map-fullscreen-control");
        const button = L.DomUtil.create("button", "", container);
        button.type = "button";
        button.textContent = "⛶";
        button.title = "Helskärm";
        button.setAttribute("aria-label", "Helskärm");
        L.DomEvent.disableClickPropagation(container);
        L.DomEvent.on(button, "click", function (event) {
          L.DomEvent.stop(event);
          setFullscreen(!fullscreen);
        });
        fullscreenButton = button;
        return container;
      },
    });
    map.addControl(new FullscreenControl());

    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && fullscreen) setFullscreen(false);
    });

    function bboxString() {
      const b = map.getBounds();
      return [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()]
        .map(function (v) {
          return v.toFixed(6);
        })
        .join(",");
    }

    async function loadLayer(layer, target, bbox) {
      if (!rulesBase) return;
      const response = await fetch(
        rulesBase +
          "?bbox=" +
          encodeURIComponent(bbox) +
          "&layer=" +
          layer,
        { headers: { Accept: "application/json" }, credentials: "same-origin" }
      );
      if (!response.ok) return;
      target.clearLayers();
      target.addData(await response.json());
    }

    async function loadMiljo(bbox) {
      if (!rulesBase) return;
      const response = await fetch(
        rulesBase +
          "?bbox=" +
          encodeURIComponent(bbox) +
          "&layer=miljo",
        { headers: { Accept: "application/json" }, credentials: "same-origin" }
      );
      if (!response.ok) return;
      const data = await response.json();
      rulesLayer.clearLayers();
      hitLayer.clearLayers();
      rulesLayer.addData(data);
      hitLayer.addData(data);
    }

    async function loadRules() {
      if (!rulesBase) return;
      const bbox = bboxString();
      if (bbox === lastBbox) return;
      lastBbox = bbox;
      await loadMiljo(bbox);
      if (config.permitArea) await loadLayer("permit", permitLayer, bbox);
    }

    map.on("moveend", function () {
      clearTimeout(timer);
      timer = setTimeout(loadRules, 250);
    });
    loadRules();

    function setCarPosition(lat, lon) {
      if (carMarker) {
        carMarker.setLatLng([lat, lon]);
      } else {
        carMarker = L.circleMarker([lat, lon], {
          radius: 9,
          color: "#16170f",
          weight: 3,
          fillColor: "#ffd166",
          fillOpacity: 1,
        }).addTo(map);
      }
    }

    function showPick(lat, lon) {
      if (!pickMarker) {
        pickMarker = L.marker([lat, lon], { draggable: true, autoPan: true })
          .on("dragend", function () {
            pickHandlers.forEach(function (handler) {
              handler();
            });
          })
          .addTo(map);
      } else {
        pickMarker.setLatLng([lat, lon]);
        pickMarker.addTo(map);
      }
      return pickMarker;
    }

    function hidePick() {
      if (pickMarker) map.removeLayer(pickMarker);
    }

    function pickPosition() {
      return pickMarker ? pickMarker.getLatLng() : null;
    }

    return {
      map: map,
      setCarPosition: setCarPosition,
      showPick: showPick,
      hidePick: hidePick,
      pickPosition: pickPosition,
      setFullscreen: setFullscreen,
      isFullscreen: function () {
        return fullscreen;
      },
      // Centre a point, or — when the sheet covers the bottom of the screen — put it a
      // fifth of the way down so it stays visible while the user answers the kerb question.
      // Computed from the container point rather than panInside: the padded box is smaller
      // than the container in this layout, and panInside quietly does nothing then.
      focusPoint: function (lat, lon, zoom) {
        const sheetOpen = document.body.classList.contains("sheet-open");
        const size = map.getSize();
        const targetY = sheetOpen ? Math.round(size.y * 0.22) : Math.round(size.y / 2);
        map.setView([lat, lon], zoom || 18, { animate: false });
        const delta = Math.round(size.y / 2) - targetY;
        if (delta <= 0) return;
        const centre = map.containerPointToLatLng(
          L.point(Math.round(size.x / 2), Math.round(size.y / 2) + delta)
        );
        map.setView(centre, zoom || 18, { animate: true });
      },
      // Replaced, not accumulated: the sheet re-registers on every step and would
      // otherwise fire a fetch per previous registration.
      onPickMoved: function (handler) {
        pickHandlers = [handler];
      },
      onMapClick: function (handler) {
        map.off("click");
        map.on("click", function (event) {
          handler(event.latlng.lat, event.latlng.lng);
        });
      },
      // Stop listening for taps (the "place a pin" mode is cancellable).
      offMapClick: function () {
        map.off("click");
      },
      // While the pin path owns taps, rule lines must not swallow them into a popup.
      setRulesClickable: function (on) {
        rulesClickable = !!on;
      },
      loadRules: loadRules,
    };
  }

  // The number app.js checks. Bump it whenever the object `create` returns changes shape:
  // a phone that cached an older map.js next to a newer app.js then gets a clear message
  // instead of buttons that silently do nothing.
  window.CarhelperMap = { create: create, API: 5 };
})();
