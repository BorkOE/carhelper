/* The service worker: a push becomes a notification, a tap opens /app (§7.5, phase 6).
 *
 * Deliberately tiny and stateless — there is no offline cache in this phase (the plan puts
 * that in phase 7 with the manifest), because a stale cached deadline is worse than a
 * network round-trip: the number the user is looking at must be the one the server computed.
 */
"use strict";

self.addEventListener("push", (event) => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch (error) {
    payload = { title: "Vart fan är bilen?!", body: "Öppna appen för att se läget." };
  }
  const title = payload.title || "Vart fan är bilen?!";
  const options = {
    body: payload.body || "",
    tag: payload.tag || "parking",
    renotify: true,
    data: { url: payload.url || "/app" },
    badge: "/static/icons/badge.png",
    icon: "/static/icons/icon-192.png",
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const target = (event.notification.data && event.notification.data.url) || "/app";
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clients) => {
      for (const client of clients) {
        if (client.url.includes(target) && "focus" in client) {
          return client.focus();
        }
      }
      return self.clients.openWindow(target);
    }),
  );
});
