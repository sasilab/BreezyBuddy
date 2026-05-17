/* ===================================================================
   sw.js — BreezeBuddy service worker.

   Kept deliberately tiny. It exists for two reasons:
     1. To allow `registration.showNotification(...)` so notifications
        fire even when the tab is in the background.
     2. To focus an existing tab (or open one) when a notification is
        clicked.

   We DO NOT cache app assets here — the backend serves the latest files
   directly and a stale cache would just confuse beginners.
   =================================================================== */

self.addEventListener("install", (event) => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

// Click on a notification → focus an existing BreezeBuddy tab if one is
// already open, otherwise open a new one at the root. Either way, tell the
// page to expand the chat (used to leave Background Mode).
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil((async () => {
    const allClients = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const client of allClients) {
      if ("focus" in client) {
        try { client.postMessage({ type: "focus-chat" }); } catch (e) { /* ignore */ }
        return client.focus();
      }
    }
    if (self.clients.openWindow) {
      // No tab open — try to reopen. This only works if the local server
      // is still running on the same origin.
      const win = await self.clients.openWindow("/");
      if (win) {
        try { win.postMessage({ type: "focus-chat" }); } catch (e) { /* ignore */ }
      }
      return win;
    }
  })());
});

// Optional fetch handler — currently a pass-through. Beginners can add
// caching here later if they want offline support.
self.addEventListener("fetch", () => {
  // intentionally empty — let the network handle it
});
