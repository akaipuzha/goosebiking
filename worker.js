// GooseBiking engine worker: runs the desktop app's Python code with Pyodide.
// Messages in:  {id, method, path, body}
// Messages out: {type: "reply", id, code, body} | {type: "status", text} | {type: "ready", version} | {type: "fatal", text}
importScripts("pyodide/pyodide.js");

const PY = ["app.py", "engine.py", "nws.py", "scoring.py", "clothing.py", "ridelog.py", "forecastcheck.py",
  "weathertab.py", "today.py", "sun.py", "moon.py", "tzutil.py", "mobile.py"];
const DATA = "/gb/data";
let py = null, mobile = null;
const queue = [];
let busy = false;

const say = text => postMessage({ type: "status", text });

function syncfs(populate) {
  return new Promise(res => py.FS.syncfs(populate, err => { if (err) console.warn("syncfs", err); res(); }));
}

async function boot() {
  say("Starting the weather engine…");
  py = await loadPyodide({ indexURL: new URL("pyodide/", self.location).href, stdout: () => {}, stderr: s => console.warn(s) });
  await py.loadPackage("sqlite3", { messageCallback: () => {}, errorCallback: s => console.warn(s) });
  py.FS.mkdirTree(DATA);
  py.FS.mount(py.FS.filesystems.IDBFS, {}, DATA);   // settings, forecast cache and ride log live in IndexedDB
  await syncfs(true);
  say("Loading GooseBiking…");
  const texts = await Promise.all(PY.map(f => fetch("py/" + f).then(r => { if (!r.ok) throw new Error(f + " " + r.status); return r.text(); })));
  PY.forEach((f, i) => py.FS.writeFile("/gb/" + f, texts[i]));
  py.runPython("import sys; sys.path.insert(0, '/gb')");
  mobile = py.pyimport("mobile");
  const version = mobile.start();
  await syncfs(false);
  postMessage({ type: "ready", version });
}

async function pump() {
  if (busy || !mobile) return;
  busy = true;
  try {
    while (queue.length) {
      const m = queue.shift();
      let code = 500, body = '{"error":"failed"}';
      try {
        [code, body] = JSON.parse(mobile.handle(m.method, m.path, m.body || ""));
      } catch (e) {
        body = JSON.stringify({ error: String(e.message || e) });
      }
      postMessage({ type: "reply", id: m.id, code, body });
      if (m.method !== "GET" || m.path.startsWith("/api/data") || m.path.startsWith("/api/afd") || m.path.startsWith("/api/accuracy")) await syncfs(false);
      // the desktop refreshes expired data on a thread; here it runs between requests
      if (!queue.length && mobile.refresh_pending()) {
        mobile.run_refresh();
        await syncfs(false);
      }
    }
  } finally {
    busy = false;
  }
}

onmessage = e => { queue.push(e.data); pump(); };

boot().then(pump).catch(err => {
  console.error(err);
  postMessage({ type: "fatal", text: String(err && err.message || err) });
});
