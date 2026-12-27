// Shows Commute Watch alerts while the site is closed. It caches nothing: old arrival times would be worse than none.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("push", (e) => {
  let d = {}; try { d = e.data.json(); } catch { /* still has to show something */ }
  e.waitUntil(self.registration.showNotification(d.title || "Ghost Bus", { body: d.body || "Check your bus.", tag: d.tag, renotify: Boolean(d.tag), icon: "/icon-192.png", data: { url: d.url || "/" } }));
});
self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const url = new URL(e.notification.data?.url || "/", self.location.origin); if (url.origin !== self.location.origin) return;
  e.waitUntil(self.clients.matchAll({ type: "window" }).then(async (l) => { const c = l[0]; if (!c) return self.clients.openWindow(url.href); await c.focus(); return c.navigate(url.href).catch(() => self.clients.openWindow(url.href)); }));
});
