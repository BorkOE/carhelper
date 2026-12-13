/* GPS sampling per PLAN.md §7.4 step 2.
 *
 * A phone under a tree gives a scatter of readings, so one fix is not a position: watch for
 * a few seconds, throw away the wild ones, and average the rest weighted by 1/accuracy².
 * The reported accuracy is the weighted standard error, and the spread is reported so the
 * sheet can say "GPS:en är ostadig" instead of pretending.
 */
(function () {
  "use strict";

  function toRad(deg) {
    return (deg * Math.PI) / 180;
  }

  function distanceM(a, b) {
    const R = 6371000;
    const dLat = toRad(b.lat - a.lat);
    const dLon = toRad(b.lon - a.lon);
    const lat1 = toRad(a.lat);
    const lat2 = toRad(b.lat);
    const h =
      Math.sin(dLat / 2) ** 2 + Math.cos(lat1) * Math.cos(lat2) * Math.sin(dLon / 2) ** 2;
    return 2 * R * Math.asin(Math.min(1, Math.sqrt(h)));
  }

  function spreadOf(readings) {
    let worst = 0;
    for (let i = 0; i < readings.length; i += 1) {
      for (let j = i + 1; j < readings.length; j += 1) {
        worst = Math.max(worst, distanceM(readings[i], readings[j]));
      }
    }
    return worst;
  }

  function sample(options) {
    const seconds = (options && options.seconds) || 8;
    const minSamples = (options && options.minSamples) || 3;
    const maxAccuracy = (options && options.maxAccuracy) || 40;
    const maxSamples = 6;

    return new Promise(function (resolve, reject) {
      if (!navigator.geolocation) {
        reject(new Error("Enheten har ingen GPS. Dra nålen på kartan i stället."));
        return;
      }

      const readings = [];
      let settled = false;
      let watchId = null;

      function stop() {
        if (watchId !== null) {
          navigator.geolocation.clearWatch(watchId);
          watchId = null;
        }
        clearTimeout(timer);
      }

      function finish() {
        if (settled) return;
        settled = true;
        stop();

        const valid = readings.filter(function (r) {
          return r.accuracy <= maxAccuracy;
        });
        if (valid.length < minSamples) {
          const last = valid.length ? valid[valid.length - 1] : null;
          const error = new Error(
            valid.length
              ? "GPS:en är ostadig (" + valid.length + " av " + minSamples + " mätningar). Dra nålen till rätt plats."
              : "Vi fick ingen användbar position. Dra nålen till rätt plats."
          );
          // The best reading so far is still the best guess for where the pin should start.
          error.last = last;
          reject(error);
          return;
        }

        let sumWeight = 0;
        let sumLat = 0;
        let sumLon = 0;
        valid.forEach(function (r) {
          const w = 1 / (r.accuracy * r.accuracy);
          sumWeight += w;
          sumLat += w * r.lat;
          sumLon += w * r.lon;
        });

        resolve({
          lat: sumLat / sumWeight,
          lon: sumLon / sumWeight,
          accuracy: 1 / Math.sqrt(sumWeight),
          samples: valid.length,
          spread: spreadOf(valid),
        });
      }

      const timer = setTimeout(finish, seconds * 1000);

      watchId = navigator.geolocation.watchPosition(
        function (position) {
          readings.push({
            lat: position.coords.latitude,
            lon: position.coords.longitude,
            accuracy: position.coords.accuracy,
          });
          if (readings.length >= maxSamples) finish();
        },
        function (error) {
          if (settled) return;
          settled = true;
          stop();
          reject(new Error("GPS:en svarade inte (" + error.message + "). Flytta nålen i stället."));
        },
        { enableHighAccuracy: true, timeout: 15000, maximumAge: 0 }
      );
    });
  }

  window.CarhelperGeo = { sample: sample, distanceM: distanceM };
})();
