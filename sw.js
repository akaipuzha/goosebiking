// Offline copy of the app itself (not the weather): the page, the engine and its Python code.
// A new release changes VERSION, which replaces the cache.
const VERSION = "2.12-d0ea18cbb2";
const CACHE = "goosebiking-" + VERSION;
const FILES = ["./", "bridge.js", "icons/icon-192.png", "icons/icon-512.png", "icons/maskable-512.png", "manifest.webmanifest", "py/app.py", "py/clothing.py", "py/engine.py", "py/forecastcheck.py", "py/mobile.py", "py/moon.py", "py/nws.py", "py/ridelog.py", "py/scoring.py", "py/sun.py", "py/today.py", "py/tzutil.py", "py/weathertab.py", "pyodide/pyodide-lock.json", "pyodide/pyodide.asm.js", "pyodide/pyodide.asm.wasm", "pyodide/pyodide.js", "pyodide/python_stdlib.zip", "pyodide/sqlite3-1.0.0.zip", "worker.js", "index.html"];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(FILES)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", e => {
  e.waitUntil(caches.keys()
    .then(keys => Promise.all(keys.filter(k => k.startsWith("goosebiking-") && k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (url.origin !== location.origin || e.request.method !== "GET") return;   // weather.gov goes straight to the network
  e.respondWith(caches.match(e.request, { ignoreSearch: true }).then(hit => hit || fetch(e.request)));
});
