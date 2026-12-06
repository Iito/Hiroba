// Hiroba's service worker: shows the hub's push notifications and opens the card on a tap.
// Served at /sw.js so its scope is the whole inbox. It caches nothing: the inbox is always live.
// The push itself is generic ("Hiroba", "3 new cards"): Web Push encryption is P-256, so nothing from a card may
// ride in it. After showing that, the worker asks the hub for the titles over the same origin with the browser's
// sign-in and swaps the notification. If that fails (signed out, offline, titles switched off) the generic one stays.
const ICON = '/_static/apple-touch-icon.png';
// Only paths on this inbox: a payload can't send the tap somewhere else.
const safeUrl = (u) => typeof u === 'string' && u.startsWith('/') && !u.startsWith('//') ? u : '/';

async function titled(tag, id) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 8000);
  try {
    const r = await fetch('/api/push/latest?id=' + encodeURIComponent(id), { credentials: 'same-origin', cache: 'no-store', signal: ctl.signal });
    if (!r.ok) return;
    const d = await r.json();
    if (!d || typeof d.title !== 'string' || !d.title) return;
    // The reviewer may have tapped or dismissed the generic one while this ran: don't bring it back.
    if (!(await self.registration.getNotifications({ tag })).length) return;
    await self.registration.showNotification(String(d.title), {
      body: String(d.body || ''), tag, renotify: false, icon: ICON, data: { url: safeUrl(d.url) },
    });
  } catch (_) { /* the generic notification stays */ } finally { clearTimeout(timer); }
}

self.addEventListener('push', (e) => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (_) { d = { body: e.data ? e.data.text() : '' }; }
  const tag = String(d.tag || 'hiroba');
  e.waitUntil((async () => {
    await self.registration.showNotification(String(d.title || 'Hiroba'), {
      body: String(d.body || ''), tag, renotify: true, icon: ICON, data: { url: safeUrl(d.url) },
    });
    // The test notification (tag hiroba-test) has nothing to look up; "more" is the hub's titles setting.
    if (tag === 'hiroba-card' && d.more === true && typeof d.id === 'string' && d.id) await titled(tag, d.id);
  })());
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
