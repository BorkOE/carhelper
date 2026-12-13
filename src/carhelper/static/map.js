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
    const when = props.next_ban
      ? "Nästa gång: " + props.next_ban
      : "Ingen kommande gång hittad";
    const kind = props.kind === "other" ? " (veckoregel, styr ingen deadline)" : "";
    return (
      '<div class="popup">' +
      "<p><strong>" + (props.text || "") + "</strong></p>" +
      "<p class=\"hint\">" + when + kind + "</p>" +
      "</div>"
    );
  }

  function create(el, config) {
    const map = L.map(el, {
      zoomControl: true,
      attributionControl: true,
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

    const rulesLayer = L.geoJSON(null, {
      style: function (feature) {
        return {
          color: (feature.properties && feature.properties.colour) || "#62675c",
          weight: feature.properties && feature.properties.kind === "other" ? 2 : 4,
          opacity: 0.85,
          dashArray: feature.properties && feature.properties.kind === "other" ? "4 4" : null,
        };
      },
      onEachFeature: function (feature, layer) {
        layer.bindPopup(popupHtml(feature.properties || {}));
      },
    }).addTo(map);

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
      const response = await fetch(
        "/api/cars/" +
          config.carId +
          "/rules/geojson?bbox=" +
          encodeURIComponent(bbox) +
          "&layer=" +
          layer,
        { headers: { Accept: "application/json" }, credentials: "same-origin" }
      );
      if (!response.ok) return;
      target.clearLayers();
      target.addData(await response.json());
    }

    async function loadRules() {
      if (!config.carId) return;
      const bbox = bboxString();
      if (bbox === lastBbox) return;
      lastBbox = bbox;
      await loadLayer("miljo", rulesLayer, bbox);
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
      loadRules: loadRules,
    };
  }

  // The number app.js checks. Bump it whenever the object `create` returns changes shape:
  // a phone that cached an older map.js next to a newer app.js then gets a clear message
  // instead of buttons that silently do nothing.
  window.CarhelperMap = { create: create, API: 3 };
})();
