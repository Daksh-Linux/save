// save's service worker exists so the app opens instantly from the home screen.
// That matters more here than in most apps: the moment this tool has to work is
// the moment you are standing in a shop holding something you want, and a
// three-second load is three seconds of arguing yourself into buying it.
//
// Only the shell is cached. Anything under /api/ always goes to the network -
// a stale countdown would show a wait as over when it isn't, which is exactly
// the mistake that lets an impulse through.
const CACHE = "save-shell-v1";
const SHELL = ["/", "/login", "/manifest.json"];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const { request } = event;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/")) return;

  // Network first, falling back to the cached shell. The shell is tiny, so the
  // usual path stays fresh and the offline path still renders something.
  event.respondWith(
    fetch(request)
      .then((response) => {
        if (response.ok && response.type === "basic") {
          const copy = response.clone();
          caches.open(CACHE).then((cache) => cache.put(request, copy));
        }
        return response;
      })
      .catch(() => caches.match(request).then((hit) => hit || caches.match("/")))
  );
});
