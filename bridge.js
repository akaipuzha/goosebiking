// GooseBiking phone bridge: the page asks /api/... as on the desktop; this answers
// from the engine worker instead of a local server. Loaded before the page's script.
(function () {
  const worker = new Worker("worker.js");
  const waits = new Map();
  let seq = 0, ready = false, fatal = null;
  // Last good answers, shown at once while the engine starts (a few seconds on each launch).
  const CACHED = ["/api/data", "/api/rides", "/api/settings"];
  const KEY = p => "gb-last:" + p;
  const store = (p, body) => { try { localStorage.setItem(KEY(p), body); } catch (e) {} };
  const recall = p => { try { return localStorage.getItem(KEY(p)); } catch (e) { return null; } };

  const banner = document.createElement("div");
  banner.id = "boot";
  banner.setAttribute("role", "status");
  const showBanner = text => {
    banner.textContent = text;
    banner.hidden = !text;
    if (!banner.isConnected && document.body) document.body.prepend(banner);
  };
  document.addEventListener("DOMContentLoaded", () => { if (banner.textContent && !banner.isConnected) document.body.prepend(banner); });

  worker.onmessage = e => {
    const m = e.data;
    if (m.type === "reply") {
      const w = waits.get(m.id);
      waits.delete(m.id);
      if (m.code === 200 && w && (CACHED.includes(w.path) || w.path === "/api/refresh")) store(w.path === "/api/refresh" ? "/api/data" : w.path, m.body);
      if (w) w.resolve(new Response(m.body, { status: m.code, headers: { "Content-Type": "application/json" } }));
    } else if (m.type === "status") {
      if (!ready) showBanner(m.text);
    } else if (m.type === "ready") {
      ready = true;
      showBanner("");
    } else if (m.type === "fatal") {
      fatal = m.text;
      showBanner("GooseBiking couldn't start: " + m.text + ". Close and reopen the app; if it keeps happening, check your connection.");
      for (const w of waits.values()) w.reject(new Error(m.text));
      waits.clear();
    }
  };
  worker.onerror = e => { if (!ready) worker.onmessage({ data: { type: "fatal", text: e.message || "the engine failed to load" } }); };

  const realFetch = window.fetch.bind(window);
  window.fetch = function (input, opts) {
    const url = typeof input === "string" ? input : input.url;
    if (!url.startsWith("/api/")) return realFetch(input, opts);
    opts = opts || {};
    const method = (opts.method || "GET").toUpperCase(), path = url;
    if (fatal) return Promise.reject(new TypeError(fatal));
    if (path === "/api/ping") return Promise.resolve(new Response('{"app":"goosebiking"}', { status: 200 }));
    if (!ready && method === "GET" && CACHED.includes(path)) {
      let body = recall(path);
      if (body) {
        if (path === "/api/data") {   // keep the page asking until the engine has fresh numbers
          try { const d = JSON.parse(body); d.refreshing = ["starting"]; body = JSON.stringify(d); } catch (e) { body = null; }
        }
        if (body) return Promise.resolve(new Response(body, { status: 200, headers: { "Content-Type": "application/json" } }));
      }
    }
    return new Promise((resolve, reject) => {
      const id = ++seq;
      waits.set(id, { resolve, reject, path });
      worker.postMessage({ id, method, path, body: typeof opts.body === "string" ? opts.body : "" });
    });
  };

  if ("serviceWorker" in navigator) {
    const hadController = !!navigator.serviceWorker.controller;
    addEventListener("load", () => navigator.serviceWorker.register("sw.js").catch(e => console.warn("offline cache unavailable", e)));
    // a new release took over: reload once so the page and engine match it
    navigator.serviceWorker.addEventListener("controllerchange", () => { if (hadController) location.reload(); });
  }
  window.GB_PHONE = true;
})();
