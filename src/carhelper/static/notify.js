// The settings page's push half: subscribe, unsubscribe, send a test (§7.1, phase 6).
// Everything here degrades to "the server-rendered toggles still work" — this file only
// adds the one thing a form cannot do, which is create a push subscription.
(() => {
  "use strict";

  const csrf = document.querySelector('meta[name="csrf-token"]');
  const token = csrf ? csrf.getAttribute("content") : "";

  const stateLine = document.getElementById("push-state");
  const enableButton = document.getElementById("push-enable");
  if (!stateLine || !enableButton) {
    return; // no VAPID keys, or not the settings page
  }
  const disableButton = document.getElementById("push-disable");

  function say(element, text, kind) {
    if (!element) return;
    element.textContent = text;
    element.hidden = false;
    element.className = kind === "error" ? "form-error" : "form-notice";
  }

  function keyBytes(base64) {
    const padded = (base64 + "=".repeat((4 - (base64.length % 4)) % 4))
      .replace(/-/g, "+")
      .replace(/_/g, "/");
    const raw = atob(padded);
    const bytes = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i += 1) bytes[i] = raw.charCodeAt(i);
    return bytes;
  }

  async function register() {
    if (!("serviceWorker" in navigator)) return null;
    try {
      return await navigator.serviceWorker.register("/sw.js", { scope: "/" });
    } catch (error) {
      say(document.getElementById("push-result"), "Kunde inte starta tjänstearbetaren: " + error, "error");
      return null;
    }
  }

  async function currentSubscription(registration) {
    if (!registration) return null;
    try {
      return await registration.pushManager.getSubscription();
    } catch (error) {
      return null;
    }
  }

  function reflect(subscription) {
    const on = Boolean(subscription);
    stateLine.textContent = on
      ? "Påslaget i den här webbläsaren."
      : "Inte påslaget i den här webbläsaren.";
    stateLine.dataset.subscribed = on ? "true" : "false";
    if (disableButton) disableButton.hidden = !on;
    enableButton.hidden = on;
  }

  async function subscribe() {
    const registration = await register();
    if (!registration) return;
    const permission = await Notification.requestPermission();
    if (permission !== "granted") {
      say(document.getElementById("push-result"),
          "Webbläsaren tillåter inga notiser. Ändra det i webbläsarens inställningar.", "error");
      return;
    }
    const subscription = await registration.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: keyBytes(enableButton.dataset.key),
    });
    const response = await fetch("/api/push/subscribe", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": token },
      body: JSON.stringify(subscription.toJSON()),
    });
    if (!response.ok) {
      say(document.getElementById("push-result"), "Servern tog inte emot prenumerationen.", "error");
      return;
    }
    reflect(subscription);
    say(document.getElementById("push-result"), "Notiser är påslagna här.", "ok");
  }

  async function unsubscribe() {
    const registration = await navigator.serviceWorker.ready;
    const subscription = await registration.pushManager.getSubscription();
    if (!subscription) return;
    const endpoint = subscription.endpoint;
    await fetch("/api/push/subscribe", {
      method: "DELETE",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": token },
      body: JSON.stringify({ endpoint }),
    }).catch(() => null);
    await subscription.unsubscribe();
    reflect(null);
    say(document.getElementById("push-result"), "Notiser är avstängda i den här webbläsaren.", "ok");
  }

  async function test(channel, resultId) {
    const target = document.getElementById(resultId);
    const response = await fetch("/api/notifications/test", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": token },
      body: JSON.stringify({ channel }),
    });
    let payload = {};
    try {
      payload = await response.json();
    } catch (error) {
      payload = {};
    }
    if (response.status === 202) {
      say(target, "Testnotis skickad.", "ok");
    } else if (payload && payload.error) {
      say(target, payload.error.message, "error");
    } else {
      say(target, "Testnotisen kunde inte skickas.", "error");
    }
  }

  enableButton.addEventListener("click", () => subscribe().catch((error) => {
    say(document.getElementById("push-result"), "Något gick fel: " + error, "error");
  }));
  if (disableButton) {
    disableButton.addEventListener("click", () => unsubscribe().catch(() => null));
  }
  const pushTest = document.getElementById("push-test");
  if (pushTest) {
    pushTest.addEventListener("click", () => test("webpush", "push-result").catch(() => null));
  }
  const emailTest = document.getElementById("email-test");
  if (emailTest) {
    emailTest.addEventListener("click", () => test("email", "email-result").catch(() => null));
  }

  register().then((registration) => currentSubscription(registration)).then(reflect).catch(() => null);
})();
