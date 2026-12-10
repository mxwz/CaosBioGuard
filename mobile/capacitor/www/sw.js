/* CaosBioGuard PWA：只缓存静态壳，API 永远走网络，避免运营数据陈旧。 */
const CACHE = 'caos-mobile-v10';
const ASSETS = [
  './', './index.html', './styles.css', './config.js', './app.js', './manifest.json',
  './js/api.js', './js/ui.js',
  './js/pages/dashboard.js', './js/pages/features.js', './js/pages/records.js',
  './js/pages/devices.js', './js/pages/statistics.js', './js/pages/availability.js',
  './js/pages/more.js', './js/pages/reports.js', './js/pages/compare.js',
  './js/pages/assistant.js', './js/pages/settings.js'
];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE).then(c => c.addAll(ASSETS)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  event.waitUntil(caches.keys().then(keys =>
    Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k)))
  ).then(() => self.clients.claim()));
});

self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.pathname.startsWith('/api/')) return;
  event.respondWith(
    caches.match(event.request).then(hit => hit || fetch(event.request).then(res => {
      const copy = res.clone();
      caches.open(CACHE).then(c => c.put(event.request, copy)).catch(() => {});
      return res;
    })).catch(() => caches.match('./index.html'))
  );
});
