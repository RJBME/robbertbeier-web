#!/usr/bin/env python3
"""
scripts/qa_common.py — Shared routes, dynamic data expectations, static checks,
DOM/a11y/clipping audit JS, shared headless Chrome CDP client, and local HTTP
servers (including in-memory production isolation for native Safari) shared
across Chrome (qa_check.py), Playwright WebKit (qa_webkit.py),
Native Safari (qa_safari_native.py), and Math (test_math.py).
"""
import base64
import glob
import hashlib
import http.server
import json
import os
import re
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request

sys.dont_write_bytecode = True

try:
    import yaml
except ImportError:
    yaml = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE_DIR = os.path.join(REPO_ROOT, "_site")

ROUTES = [
    "/",
    "/blog.html",
    "/gallery.html",
    "/charging/",
    "/charging-history/",
    "/charging-analytics/",
    "/trip-calculator/",
    "/lookback/?v=2025%20Mach-E%20GT",
    "/fuel/",
    "/fuel-history/",
    "/fuel-analytics/",
    "/practice.html",
    "/practice-dashboard.html",
    "/history-practice.html",
    "/scale-practice.html",
    "/driving-dashboard.html",
    "/driving-log.html",
    "/filament.html?sandbox",
    "/filament-guide.html",
    "/charging-site-guide.html",
    "/blog-post-guide.html",
    "/halloween-sign.html",
    "/climate-sensor.html",
    "/mache-gemini.html",
]

# Routes using _layouts/default.html that support Light <-> Dark theme toggle
THEMED_ROUTES = [
    "/",
    "/blog.html",
    "/gallery.html",
    "/charging/",
    "/charging-history/",
    "/charging-analytics/",
    "/trip-calculator/",
    "/lookback/?v=2025%20Mach-E%20GT",
    "/fuel/",
    "/fuel-history/",
    "/fuel-analytics/",
]

# Representative routes for iPad emulation (all themed pages + key standalone apps/guides)
IPAD_ROUTES = THEMED_ROUTES + [
    "/practice.html",
    "/driving-log.html",
    "/filament.html?sandbox",
    "/blog-post-guide.html",
    "/charging-site-guide.html",
]

EXCLUDED_STRAY_OUTPUTS = [
    "2025-12-19-first-post copy.html",
    "tmp.txt",
    "fix_charging_files.py",
    "scripts",
    ".venv-qa",
    "qa-artifacts",
    "vendor",
    "node_modules",
]

BLOCKED_PROD_HOSTS = (
    "script.google.com",
    "script.googleusercontent.com",
    "robertbeier.goatcounter.com",
    "gc.zgo.at",
)

# Strictly synthetic passcode used only against local in-memory mock endpoints during QA.
SYNTHETIC_QA_KEY = "qa-synthetic-passcode-1234567890"

# SHA-256 digests of forbidden literals (legacy prod secret, disposable test secret, test deployment ID)
# so static leak checks catch them without embedding any real or test secret in QA source code.
FORBIDDEN_TOKEN_SHA256 = {
    "f6cdf637605e3c79d145fd09b0ce09d005c5ef9980976632774313326a708e70": "legacy-production-secret",
    "db4602340fa57d68d06537e34e0bafd563dfa77fa647014e4c70f8cb1b46ecb1": "disposable-test-secret",
    "aa91327c63da6dfb1b26a4295a26ecf781c4845c968adfa4b02abf1fab4c5114": "disposable-test-endpoint",
}


def redact_url(url):
    return re.sub(r"([?&]secret=)[^&]+", r"\1REDACTED", str(url or ""), flags=re.I)


def make_v2_mock_response(method, post_body_str):
    """Simulate AppsScript_Secure_V2.gs locally for isolated synthetic browser tests."""
    if method != "POST":
        return {"ok": False, "error": "method_not_allowed"}
    try:
        body = json.loads(post_body_str or "{}")
    except Exception:
        return {"ok": False, "error": "invalid_request"}
    if not isinstance(body, dict) or body.get("secret") != SYNTHETIC_QA_KEY:
        return {"ok": False, "error": "unauthorized"}
    action = body.get("action")
    if action == "logList":
        return {"ok": True, "entries": []}
    if action == "logAdd":
        eid = (body.get("entry") or {}).get("id") or "mock-id"
        return {"ok": True, "id": str(eid)}
    if action == "logDelete":
        return {"ok": True}
    if action == "save":
        return {"ok": True, "updated": "2026-12-12T00:00:00.000Z"}
    if action == "load":
        return {"ok": True, "updated": "2026-12-12T00:00:00.000Z", "data": None}
    return {"ok": False, "error": "invalid_user_or_action"}

AUDIT_JS = """(() => {
    const imgs = Array.from(document.querySelectorAll('img')).filter(i => {
        const s = getComputedStyle(i);
        return s.display !== 'none' && s.visibility !== 'hidden' && i.getAttribute('src');
    });
    const brokenImgs = imgs.filter(i => !i.complete || i.naturalWidth === 0).map(i => i.getAttribute('src'));
    const missingAlt = imgs.filter(i => i.getAttribute('alt') === null).length;

    // Clipped-content audit (respects intentionally scrollable containers & ellipsis)
    const clipped = [];
    function hasScrollableAncestor(el) {
        let p = el.parentElement;
        while (p && p !== document.body && p !== document.documentElement) {
            const ox = getComputedStyle(p).overflowX;
            if (ox === 'auto' || ox === 'scroll') return true;
            p = p.parentElement;
        }
        return false;
    }
    const sel = 'h1,h2,h3,h4,p,pre,table,.step-body,.anatomy-code,.anatomy-desc,.kpi-card,.chart-card,.fuel-kpi';
    for (const el of document.querySelectorAll(sel)) {
        const cs = getComputedStyle(el);
        if (cs.display === 'none' || cs.visibility === 'hidden') continue;
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;
        if (hasScrollableAncestor(el)) continue;
        const tag = el.tagName.toLowerCase() + (el.id ? '#' + el.id : (el.className && typeof el.className === 'string' ? '.' + el.className.trim().split(/\\s+/)[0] : ''));
        if (r.right > window.innerWidth + 2) {
            clipped.push({ tag, reason: 'extends-past-viewport', right: Math.round(r.right), innerW: window.innerWidth, text: (el.innerText || '').slice(0, 45) });
            continue;
        }
        if (cs.overflowX === 'hidden' || cs.overflowX === 'clip') {
            if (cs.textOverflow !== 'ellipsis' && el.scrollWidth > el.clientWidth + 4) {
                clipped.push({ tag, reason: 'clipped-inside-self', scrollW: el.scrollWidth, clientW: el.clientWidth, text: (el.innerText || '').slice(0, 45) });
                continue;
            }
        }
        const par = el.parentElement;
        if (par && par !== document.body && par !== document.documentElement) {
            const pcs = getComputedStyle(par);
            if (pcs.overflowX === 'hidden' || pcs.overflowX === 'clip') {
                const pr = par.getBoundingClientRect();
                if (pr.width > 0 && r.right > pr.right + 4 && pcs.textOverflow !== 'ellipsis') {
                    clipped.push({ tag, reason: 'clipped-by-parent', right: Math.round(r.right), parentRight: Math.round(pr.right), text: (el.innerText || '').slice(0, 45) });
                }
            }
        }
    }

    // Basic accessibility audit
    const a11yIssues = [];
    if (!document.documentElement.getAttribute('lang')) a11yIssues.push('missing-html-lang');
    if (!document.title || !document.title.trim()) a11yIssues.push('missing-title');
    if (missingAlt > 0) a11yIssues.push('img-missing-alt:' + missingAlt);
    const unlabeledBtns = Array.from(document.querySelectorAll('button')).filter(b => {
        const s = getComputedStyle(b);
        if (s.display === 'none' || s.visibility === 'hidden' || b.offsetParent === null) return false;
        const txt = (b.innerText || b.textContent || '').trim();
        return !txt && !b.getAttribute('aria-label') && !b.getAttribute('title');
    }).length;
    if (unlabeledBtns > 0) a11yIssues.push('unlabeled-buttons:' + unlabeledBtns);

    return {
        innerW: window.innerWidth,
        scrollW: document.documentElement.scrollWidth,
        overflowPx: Math.max(0, document.documentElement.scrollWidth - window.innerWidth),
        brokenImgs,
        clipped: clipped.slice(0, 8),
        a11yIssues,
        theme: document.documentElement.getAttribute('data-theme') || 'light',
    };
})()"""


def _read_front_matter(path):
    txt = open(path, encoding="utf-8", errors="ignore").read()
    if not txt.startswith("---"):
        return None
    parts = txt.split("---", 2)
    if len(parts) < 3 or yaml is None:
        return None
    return yaml.safe_load(parts[1])


def get_dynamic_expectations():
    """
    Derive expected record, location, and vehicle counts directly from the
    repository's live YAML collections so adding a new charging session, charger
    location, or fill-up via CloudCannon never causes false test failures.
    """
    if yaml is None:
        raise RuntimeError("PyYAML is required to derive dynamic expectations from _data/ and collections.")

    charging_sessions = 0
    active_locations = set()
    for f in sorted(glob.glob(os.path.join(REPO_ROOT, "_charging", "*.md"))):
        fm = _read_front_matter(f)
        if not isinstance(fm, dict):
            continue
        d = str(fm.get("date") or "").strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}", d):
            charging_sessions += 1
            loc = str(fm.get("location") or "").strip()
            if loc:
                active_locations.add(loc)

    locs_raw = yaml.safe_load(open(os.path.join(REPO_ROOT, "_data", "locations.yml"), encoding="utf-8")) or []
    geocoded_active_locations = sum(
        1 for item in locs_raw
        if isinstance(item, dict)
        and item.get("location") in active_locations
        and item.get("lat") is not None
        and item.get("lng") is not None
    )

    fuel_fillups = 0
    fuel_vehicles = set()
    for f in sorted(glob.glob(os.path.join(REPO_ROOT, "_fuelups", "*.md"))):
        fm = _read_front_matter(f)
        if not isinstance(fm, dict):
            continue
        fuel_fillups += 1
        fuel_vehicles.add(str(fm.get("vehicle") or "Unknown"))

    rates = yaml.safe_load(open(os.path.join(REPO_ROOT, "_data", "rates.yml"), encoding="utf-8")) or {}
    home_uplift_pct = float(rates.get("home_charge_uplift", 0.10))

    return {
        "charging_sessions": charging_sessions,
        "geocoded_active_locations": geocoded_active_locations,
        "fuel_fillups": fuel_fillups,
        "fuel_vehicles": len(fuel_vehicles),
        "home_charge_uplift_multiplier": 1.0 + home_uplift_pct,
    }


def find_free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=SITE_DIR, **kwargs)

    def log_message(self, fmt, *args):
        pass


class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_isolated_handler(mock_log):
    """
    HTTP handler serving _site/ with in-memory production isolation for browsers
    without native network interception (like Apple's safaridriver):
      - Rewrites all script.google.com / script.googleusercontent.com URLs -> /__qa_mock_sync
      - Strips GoatCounter tags and gc.zgo.at references
      - Neutralizes /sw.js so no Service Worker can cache or bypass isolation
      - Sends Cache-Control: no-store on rewritten responses
      - Handles GET/POST /__qa_mock_sync locally and logs hits to `mock_log`
    Never modifies any file on disk.
    """
    sync_re = re.compile(r"https?://script\.google(?:usercontent)?\.com[^\s'\"<>]*")
    gc_tag_re = re.compile(r"<script[^>]*goatcounter[^>]*>.*?</script>", re.S | re.I)
    gc_host_re = re.compile(r"(?:https?:)?//[^\s'\"<>]*(?:goatcounter\.com|gc\.zgo\.at)[^\s'\"<>]*", re.I)

    class IsolatedHandler(QuietHandler):
        def _send_mock_sync(self, method):
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""
            resp_obj = make_v2_mock_response(method, raw_body)
            mock_log.append({"method": method, "path": redact_url(self.path), "ok": bool(resp_obj.get("ok")), "error": resp_obj.get("error", "")})
            payload = json.dumps(resp_obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-QA-Mocked", "1")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            if self.path.startswith("/__qa_mock_sync"):
                self._send_mock_sync("POST")
                return
            self.send_error(405)

        def do_GET(self):
            if self.path.startswith("/__qa_mock_sync"):
                self._send_mock_sync("GET")
                return
            clean_path = self.path.split("?", 1)[0]
            if clean_path == "/sw.js":
                data = b"/* Service Worker disabled during isolated QA */\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            path = self.translate_path(self.path)
            if os.path.isdir(path):
                idx = os.path.join(path, "index.html")
                if os.path.isfile(idx):
                    path = idx
            if os.path.isfile(path) and path.endswith((".html", ".js")):
                raw = open(path, "rb").read()
                text = raw.decode("utf-8", errors="replace")
                rewritten = sync_re.sub("/__qa_mock_sync", text)
                rewritten = gc_tag_re.sub("<!-- goatcounter stripped during QA -->", rewritten)
                rewritten = gc_host_re.sub("/__qa_mock_gc", rewritten)
                data = rewritten.encode("utf-8")
                ctype = "text/html; charset=utf-8" if path.endswith(".html") else "application/javascript; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            super().do_GET()

    return IsolatedHandler


# ── Shared Chrome binary detection & minimal CDP client ───────────────────────

def detect_chrome_binary():
    env_bin = os.environ.get("CHROME_BIN")
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        shutil.which("google-chrome"),
        shutil.which("google-chrome-stable"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    raise RuntimeError("No Chrome or Chromium binary found. Set CHROME_BIN or install Google Chrome.")


class RawWebSocket:
    def __init__(self, host, port, path):
        self.sock = socket.create_connection((host, port), timeout=15)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket handshake failed")
            buf += chunk
        header, rest = buf.split(b"\r\n\r\n", 1)
        if b"101 " not in header.split(b"\r\n")[0]:
            raise RuntimeError(f"Bad WS status: {header[:120]}")
        self.buf = bytearray(rest)

    def _read_exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("WebSocket closed")
            self.buf.extend(chunk)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def send_text(self, text):
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv_text(self, timeout=10.0):
        self.sock.settimeout(timeout)
        fragments = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else None
            data = self._read_exact(length)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise EOFError("Close frame")
            if opcode == 0x9:
                continue
            if opcode in (0x1, 0x0):
                fragments.append(data)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


class CDPClient:
    def __init__(self, ws_url):
        no_scheme = ws_url.split("://", 1)[1]
        host_port, path = no_scheme.split("/", 1)
        host, port = host_port.split(":")
        self.ws = RawWebSocket(host, int(port), "/" + path)
        self.msg_id = 0
        self.events = []
        self.intercepted = []
        self.live_prod_leaks = []

    def _handle_event(self, msg):
        method = msg.get("method", "")
        params = msg.get("params", {})
        if method == "Fetch.requestPaused":
            req_id = params["requestId"]
            req = params.get("request", {})
            url = req.get("url", "")
            http_method = req.get("method", "GET")
            if "goatcounter" in url or "gc.zgo.at" in url:
                self.intercepted.append({"method": http_method, "url": redact_url(url), "ok": True})
                self.send_async("Fetch.fulfillRequest", {
                    "requestId": req_id,
                    "responseCode": 200,
                    "responseHeaders": [
                        {"name": "Content-Type", "value": "application/javascript"},
                        {"name": "X-QA-Mocked", "value": "1"},
                    ],
                    "body": base64.b64encode(b"/* blocked during QA */").decode(),
                })
            else:
                resp_obj = make_v2_mock_response(http_method, req.get("postData", ""))
                self.intercepted.append({"method": http_method, "url": redact_url(url), "ok": bool(resp_obj.get("ok")), "error": resp_obj.get("error", "")})
                body = json.dumps(resp_obj)
                self.send_async("Fetch.fulfillRequest", {
                    "requestId": req_id,
                    "responseCode": 200,
                    "responseHeaders": [
                        {"name": "Content-Type", "value": "application/json"},
                        {"name": "Access-Control-Allow-Origin", "value": "*"},
                        {"name": "X-QA-Mocked", "value": "1"},
                    ],
                    "body": base64.b64encode(body.encode()).decode(),
                })
            return
        if method == "Network.responseReceived":
            resp = params.get("response", {})
            u = resp.get("url", "")
            remote_ip = resp.get("remoteIPAddress", "")
            headers = {k.lower(): v for k, v in (resp.get("headers") or {}).items()}
            if any(h in u for h in BLOCKED_PROD_HOSTS):
                if headers.get("x-qa-mocked") != "1" or (remote_ip and remote_ip not in ("127.0.0.1", "::1")):
                    self.live_prod_leaks.append({
                        "url": redact_url(u),
                        "mocked": headers.get("x-qa-mocked") == "1",
                        "remoteIPAddress": remote_ip,
                    })
        self.events.append((method, params))

    def send_async(self, method, params=None):
        self.msg_id += 1
        self.ws.send_text(json.dumps({"id": self.msg_id, "method": method, "params": params or {}}))
        return self.msg_id

    def call(self, method, params=None, timeout=15.0):
        cid = self.send_async(method, params)
        deadline = time.time() + timeout
        while time.time() < deadline:
            rem = max(0.1, deadline - time.time())
            raw = self.ws.recv_text(timeout=rem)
            msg = json.loads(raw)
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP error in {method}: {msg['error']}")
                return msg.get("result", {})
            elif "method" in msg:
                self._handle_event(msg)
        raise TimeoutError(f"CDP call {method} timed out")

    def drain(self, seconds=0.4):
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                raw = self.ws.recv_text(timeout=min(0.15, max(0.02, deadline - time.time())))
                msg = json.loads(raw)
                if "method" in msg:
                    self._handle_event(msg)
            except socket.timeout:
                break

    def eval(self, expr, await_promise=False):
        res = self.call("Runtime.evaluate", {
            "expression": expr,
            "returnByValue": True,
            "awaitPromise": await_promise,
        })
        if "exceptionDetails" in res:
            return {"__exception__": res["exceptionDetails"]}
        return res.get("result", {}).get("value")

    def dispatch_key(self, key, code, key_code):
        """Send a real browser keyDown + keyUp event via CDP Input domain."""
        self.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": key, "code": code, "windowsVirtualKeyCode": key_code})
        self.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "code": code, "windowsVirtualKeyCode": key_code})

    def screenshot(self, path):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        res = self.call("Page.captureScreenshot", {"format": "png"})
        with open(path, "wb") as f:
            f.write(base64.b64decode(res["data"]))

    def close(self):
        self.ws.close()


def launch_chrome_cdp(prefix="qa_chrome_", enable_isolation=True):
    """
    Launch headless Chrome with deterministic cleanup support.
    Passes --no-sandbox only on Linux CI containers (not on macOS).
    Returns (proc, cdp, profile_dir, chrome_bin).
    """
    chrome_bin = detect_chrome_binary()
    cdp_port = find_free_port()
    profile_dir = tempfile.mkdtemp(prefix=prefix)
    host_rules = ", ".join(f"MAP {h} 127.0.0.1" for h in BLOCKED_PROD_HOSTS)
    chrome_args = [
        chrome_bin,
        "--headless=new",
        "--disable-gpu",
        "--disable-extensions",
        "--disable-background-networking",
        f"--host-resolver-rules={host_rules}",
        f"--remote-debugging-port={cdp_port}",
        f"--user-data-dir={profile_dir}",
        "--window-size=1440,900",
    ]
    if sys.platform.startswith("linux"):
        chrome_args.append("--no-sandbox")
    chrome_args.append("about:blank")

    proc = subprocess.Popen(chrome_args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ws_url = None
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json", timeout=1) as r:
                for tg in json.loads(r.read().decode()):
                    if tg.get("type") == "page" and tg.get("webSocketDebuggerUrl"):
                        ws_url = tg["webSocketDebuggerUrl"]
                        break
            if ws_url:
                break
        except Exception:
            time.sleep(0.15)
    if not ws_url:
        close_chrome_cdp(proc, None, profile_dir)
        raise RuntimeError("Could not connect to headless Chrome CDP")

    cdp = CDPClient(ws_url)
    cdp.call("Page.enable")
    cdp.call("Runtime.enable")
    cdp.call("Network.enable")
    cdp.call("Network.setBypassServiceWorker", {"bypass": True})
    cdp.call("Log.enable")
    if enable_isolation:
        cdp.call("Fetch.enable", {
            "patterns": [
                {"urlPattern": "*script.google.com*"},
                {"urlPattern": "*script.googleusercontent.com*"},
                {"urlPattern": "*goatcounter.com*"},
                {"urlPattern": "*gc.zgo.at*"},
            ]
        })
    return proc, cdp, profile_dir, chrome_bin


def close_chrome_cdp(proc, cdp, profile_dir):
    if cdp is not None:
        try:
            cdp.close()
        except Exception:
            pass
    if proc is not None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    if profile_dir:
        shutil.rmtree(profile_dir, ignore_errors=True)


def run_static_checks():
    results = []

    def add(name, ok, detail=""):
        results.append({"name": name, "ok": bool(ok), "detail": str(detail)})
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))

    print("=== Static Checks ===")
    if not os.path.isdir(SITE_DIR):
        add("_site build directory exists", False, "Run `bundle exec jekyll build` first")
        return results

    if yaml is None:
        add("PyYAML installed (required for YAML validation)", False, "Install PyYAML: pip install pyyaml==6.0.4")
    else:
        yaml_errs = []
        for f in sorted(glob.glob(os.path.join(REPO_ROOT, "_data", "*.yml"))):
            try:
                yaml.safe_load(open(f, encoding="utf-8"))
            except Exception as e:
                yaml_errs.append(f"{os.path.basename(f)}: {e}")
        add("_data/*.yml valid YAML", not yaml_errs, f"{len(yaml_errs)} errors" if yaml_errs else "all valid")

        fm_errs = []
        for col in ("_charging", "_fuelups", "_posts"):
            for f in sorted(glob.glob(os.path.join(REPO_ROOT, col, "*.md"))):
                txt = open(f, encoding="utf-8", errors="ignore").read()
                if not txt.startswith("---"):
                    fm_errs.append(f"{col}/{os.path.basename(f)}: missing front matter")
                    continue
                try:
                    fm = yaml.safe_load(txt.split("---", 2)[1])
                    if not isinstance(fm, dict):
                        fm_errs.append(f"{col}/{os.path.basename(f)}: non-dict front matter")
                except Exception as e:
                    fm_errs.append(f"{col}/{os.path.basename(f)}: {e}")
        add("Collection front matter valid", not fm_errs, f"{len(fm_errs)} errors" if fm_errs else "all valid")

    leaked = [p for p in EXCLUDED_STRAY_OUTPUTS if os.path.exists(os.path.join(SITE_DIR, p))]
    add("Stray/duplicate/vendor files excluded from _site", not leaked, f"leaked: {leaked}" if leaked else "clean")
    add("favicon.ico built in _site", os.path.isfile(os.path.join(SITE_DIR, "favicon.ico")))

    broken = []
    all_html = sorted(glob.glob(os.path.join(SITE_DIR, "**", "*.html"), recursive=True))
    for hp in all_html:
        rel_page = "/" + os.path.relpath(hp, SITE_DIR)
        content = open(hp, encoding="utf-8", errors="ignore").read()
        clean = re.sub(r"<script.*?</script>", "", content, flags=re.S)
        for attr, url in re.findall(r"(href|src)=[\"'](/[^\"'#?]+)", clean):
            if url.startswith("//"):
                continue
            target = os.path.join(SITE_DIR, url.lstrip("/"))
            if os.path.isdir(target):
                exists = os.path.isfile(os.path.join(target, "index.html"))
            else:
                exists = os.path.isfile(target) or os.path.isfile(target + ".html")
            if not exists:
                broken.append(f"{rel_page} -> {attr}={url}")
    add(f"Internal links & assets ({len(all_html)} HTML files)", not broken,
        f"{len(broken)} broken: {broken[:5]}" if broken else "0 broken")

    ca_path = os.path.join(SITE_DIR, "charging-analytics", "index.html")
    if os.path.isfile(ca_path):
        ca = open(ca_path, encoding="utf-8", errors="ignore").read()
        ca_body = re.sub(r"<script.*?</script>", "", ca, flags=re.S)
        canvases = set(re.findall(r'<canvas\s+id="([^"]+)"', ca_body))
        mkcharts = set(re.findall(r"mkChart\(\s*['\"]([^'\"]+)['\"]", ca))
        all_ids = re.findall(r'\bid="([^"]+)"', ca_body)
        dups = [i for i in set(all_ids) if all_ids.count(i) > 1]
        add("Charging Analytics canvas/mkChart 1:1 & unique IDs", canvases == mkcharts and not dups,
            f"canvases={len(canvases)}, mkChart={len(mkcharts)}, dupIDs={dups}")

    # Security leak guard: verify zero embedded secrets, test endpoints, or sensitive reports in _site/
    sec_leaks = []
    for root, _, files in os.walk(SITE_DIR):
        for fn in files:
            low = fn.lower()
            if ("security" in low and "report" in low) or ("review" in low and "report" in low) or low == "cloud_sync_test_url.txt" or (low.startswith("appsscript_secure") and low.endswith(".gs")):
                sec_leaks.append(f"sensitive-file:{os.path.relpath(os.path.join(root, fn), SITE_DIR)}")
                continue
            if not low.endswith((".html", ".js")):
                continue
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, SITE_DIR)
            txt = open(full, encoding="utf-8", errors="ignore").read()
            if re.search(r"SYNC_SECRET\s*=\s*['\"][^'\"]+['\"]", txt):
                sec_leaks.append(f"embedded-SYNC_SECRET:{rel}")
            for tok in set(re.findall(r"[A-Za-z0-9_-]{18,90}", txt)):
                h = hashlib.sha256(tok.encode("utf-8")).hexdigest()
                if h in FORBIDDEN_TOKEN_SHA256:
                    sec_leaks.append(f"{FORBIDDEN_TOKEN_SHA256[h]}:{rel}")
    add("No embedded credentials, test endpoints, or sensitive reports in _site",
        not sec_leaks, f"leaks={sec_leaks}" if sec_leaks else "clean")

    return results
