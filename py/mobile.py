"""GooseBiking on a phone: the desktop app's own code, run by Pyodide in a Web Worker.

Everything the desktop server does is reused unchanged (app.Handler routing,
settings validation, engine, scoring, clothing, ride log, forecast checks). This
module only swaps the parts a browser can't do:
- HTTP: weather.gov is fetched with a synchronous XMLHttpRequest (allowed in workers)
  instead of urllib.
- Threads: the desktop refreshes expired data on a background thread; here the
  refresh is queued and the worker runs it right after answering the page.
- The local web server: the page's /api/... requests arrive as messages.
"""
import io
import json
import time

import app
import nws

from js import XMLHttpRequest

PLATFORM = "phone"


def _http_get(self, url):
    """Same contract as nws.Client._http_get: parsed JSON, or NWSError."""
    last = None
    for attempt in range(3):
        xhr = XMLHttpRequest.new()
        try:
            xhr.open("GET", url, False)
            xhr.setRequestHeader("Accept", "application/geo+json")
            xhr.send(None)
            status = int(xhr.status)
        except Exception as e:   # offline, DNS, CORS refusal: the browser raises NetworkError
            last, status = e, 0
        if status == 200:
            try:
                return json.loads(str(xhr.responseText))
            except ValueError as e:
                last = e
                status = 0
        if status in (429, 500, 502, 503, 504) and attempt < 2:
            time.sleep(5 if status == 429 else 2)
            continue
        if status:
            raise nws.NWSError("HTTP %s for %s" % (status, url))
        if attempt < 1:
            continue
        self.offline = True
        break
    raise nws.NWSError("no connection (%s) for %s" % (last or "network error", url))


nws.Client._http_get = _http_get

_pending = False


def _queue_background_refresh():
    """Replaces app.start_background_refresh: same throttle and lock, no thread."""
    global _pending
    if time.time() - app.STATE.last_refresh_try < 60:
        return
    if not app.STATE.refresh_lock.acquire(blocking=False):
        return
    app.STATE.last_refresh_try = time.time()
    _pending = True


app.start_background_refresh = _queue_background_refresh


def refresh_pending():
    return _pending


def run_refresh():
    """The body of the desktop's background refresh thread."""
    global _pending
    _pending = False
    try:
        settings = dict(app.STATE.settings)
        client = app.STATE.client()
        app.engine.build(settings, client)
        app.STATE.refresh_errors = list(client.errors)
    except Exception as e:
        app.STATE.refresh_errors = [str(e)]
        app.log.error("background refresh failed: %s", e)
    finally:
        try:
            app.STATE.refresh_lock.release()
        except RuntimeError:
            pass


class _Request(app.Handler):
    """app.Handler without a socket: the page's request comes in as strings."""

    def __init__(self, path, body):
        self.path = path
        self.headers = {"Host": "127.0.0.1", app.WRITE_HEADER: "1", "Content-Length": str(len(body))}
        self.rfile = io.BytesIO(body)
        self.out = (500, '{"error": "no answer"}')

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        elif isinstance(body, bytes):
            body = body.decode("utf-8")
        self.out = (code, body)


def handle(method, path, body):
    """Answer one /api/... request. Returns JSON text: [status, body text]."""
    p = path.split("?")[0]
    if p == "/api/open":      # the page opens Google Calendar links itself
        return json.dumps([400, json.dumps({"error": "open it in the browser"})])
    if p == "/api/quit":
        return json.dumps([404, json.dumps({"error": "not found"})])
    if p == "/api/platform":
        return json.dumps([200, json.dumps({"platform": PLATFORM, "version": app.VERSION})])
    req = _Request(path, (body or "").encode("utf-8"))
    try:
        (req.do_GET if method == "GET" else req.do_POST)()
    except Exception as e:
        app.log.exception("request %s %s failed", method, path)
        req.out = (500, json.dumps({"error": str(e)}))
    return json.dumps(list(req.out))


def start():
    app.STATE = app.State()
    return app.VERSION
