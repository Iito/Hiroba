// Hiroba's service worker: shows the hub's push notifications and opens the card on a tap.
// Served at /sw.js so its scope is the whole inbox. It caches nothing: the inbox is always live.
self.addEventListener('push', (e) => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (_) { d = { body: e.data ? e.data.text() : '' }; }
  // Only paths on this inbox: a payload can't send the tap somewhere else.
  const url = typeof d.url === 'string' && d.url.startsWith('/') && !d.url.startsWith('//') ? d.url : '/';
  e.waitUntil(self.registration.showNotification(String(d.title || 'Hiroba'), {
    body: String(d.body || ''), tag: String(d.tag || 'hiroba'), renotify: true,
    icon: '/_static/apple-touch-icon.png', data: { url },
  }));
});

self.addEventListener('notificationclick', (e) => {
  e.notification.close();
  const url = new URL((e.notification.data && e.notification.data.url) || '/', self.location.origin).href;
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const w of wins) {
      if (new URL(w.url).origin === self.location.origin && 'focus' in w) {
        await w.focus();
        return w.navigate ? w.navigate(url) : undefined;
      }
    }
    return self.clients.openWindow(url);
  })());
});
