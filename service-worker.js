const CACHE_NAME = "ipe3-alma-shell-v37";
const LEGACY_CACHE_NAME = "ipe3-v3.0.0";
const APP_SHELL = [
  "./",
  "./index.html",
  "./login.html",
  "./styles.css?v=34",
  "./app.js?v=34",
  "./config.js?v=34",
  "./manifest.webmanifest",
  "./assets/alma-icon.svg",
  "./assets/alma-192.png",
  "./assets/alma-512.png"
];
const SHELL_URLS = new Set(APP_SHELL.map((path) => new URL(path, self.registration.scope).href));

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(APP_SHELL))
      .then(() => self.skipWaiting())
      .catch((error) => {
        console.error("ALMA AI: no se pudo guardar la aplicación para uso sin conexión.", error);
        throw error;
      })
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((key) => (key.startsWith("ipe3-alma-shell-") && key !== CACHE_NAME) || key === LEGACY_CACHE_NAME)
          .map((key) => caches.delete(key))
      ))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") return;
  if (!SHELL_URLS.has(event.request.url)) return;
  event.respondWith((async () => {
    try {
      const request = new Request(event.request, { cache: "no-cache" });
      const response = await fetch(request);
      if (response.ok) {
        const cache = await caches.open(CACHE_NAME);
        await cache.put(event.request, response.clone());
      }
      return response;
    } catch (error) {
      const cached = await caches.match(event.request, { cacheName: CACHE_NAME });
      if (cached) return cached;
      throw error;
    }
  })());
});
