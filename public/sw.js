/* Trader Sadnan service worker: shows signal notifications even when the page is minimised.
   The page sends it a message for each new 4★/5★ signal; a "push" handler is ready for
   server-sent Web Push once the site runs on HTTPS. No caching: signals must always be live. */

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));

function show(n) {
  return self.registration.showNotification(n.title, {
    body: n.body,
    icon: "icon-192.png",
    badge: "favicon.png",
    tag: n.tag || "signal",
    renotify: true,
    requireInteraction: !!n.requireInteraction,   // SUPER signals stay until tapped
    vibrate: n.vibrate || [],   // the page sends the pattern: 2 buzzes for SUPER, none for others
    data: { url: n.url || "/" },
  });
}

self.addEventListener("message", e => {
  if (e.data && e.data.type === "signal") e.waitUntil(show(e.data));
});

self.addEventListener("push", e => {
  let n = { title: "Trader Sadnan", body: "নতুন সিগন্যাল" };
  try { n = Object.assign(n, e.data.json()); } catch (err) {}
  e.waitUntil(show(n));
});

self.addEventListener("notificationclick", e => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || "/";
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(list => {
    for (const c of list) if ("focus" in c) return c.focus();
    return self.clients.openWindow(url);
  }));
});
