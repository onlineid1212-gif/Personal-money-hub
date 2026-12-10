// Minimal service worker: network-first, so finance data is never stale.
// It exists mainly so the app is installable (PWA / future Android wrapper).
self.addEventListener('fetch', function (e) { e.respondWith(fetch(e.request).catch(function () { return caches.match(e.request); })); });
