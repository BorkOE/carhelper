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

    function bboxString() {
      const b = map.getBounds();
      return [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()]
        .map(function (v) {
          return v.toFixed(6);
        })
        .join(",");
    }

    async function loadRules() {
      if (!config.carId) return;
      const bbox = bboxString();
      if (bbox === lastBbox) return;
      lastBbox = bbox;
      const response = await fetch(
        "/api/cars/" + config.carId + "/rules/geojson?bbox=" + encodeURIComponent(bbox),
        { headers: { Accept: "application/json" }, credentials: "same-origin" }
      );
      if (!response.ok) return;
      rulesLayer.clearLayers();
      rulesLayer.addData(await response.json());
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
      loadRules: loadRules,
    };
  }

  window.CarhelperMap = { create: create };
})();
