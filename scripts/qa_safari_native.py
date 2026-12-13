#!/usr/bin/env python3
"""
scripts/qa_safari_native.py — W3C WebDriver QA runner for the actual installed
macOS Safari browser via Apple's built-in /usr/bin/safaridriver.

Dependencies: Python 3 + PyYAML (for dynamic YAML expectations in qa_common.py).

Production Data Safety (Pre-Flight Verified):
  Because Apple's safaridriver does not expose a network request interceptor,
  this script serves _site/ through `qa_common.make_isolated_handler()`, which
  rewrites `script.google.com` sync URLs to a local `/__qa_mock_sync` endpoint,
  strips GoatCounter, and neutralizes `/sw.js` in RAM on the fly (never modifying
  any file on disk).

  BEFORE launching Safari or executing any write-capable test, this script runs
  `verify_preflight_isolation()` across EVERY `.html` and `.js` file in `_site/`
  to confirm zero blocked production hosts remain and that `/__qa_mock_sync`
  handles GET/POST locally. Inside Safari, write-capable tests also verify
  `SYNC_URL === '/__qa_mock_sync'` before submitting any form.

Prerequisites (macOS only):
  Run `sudo safaridriver --enable` once (or enable Safari -> Settings ->
  Developer -> Allow Remote Automation) and run from macOS Terminal.

Usage:
  python3 scripts/qa_safari_native.py [--screenshots DIR] [--report FILE]
"""
import argparse
import base64
import glob
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qa_common import (  # noqa: E402
    AUDIT_JS,
    BLOCKED_PROD_HOSTS,
    SITE_DIR,
    SYNTHETIC_QA_KEY,
    ThreadedServer,
    find_free_port,
    get_dynamic_expectations,
    make_isolated_handler,
)

SAFARIDRIVER_BIN = "/usr/bin/safaridriver"

NATIVE_SAFARI_ROUTES = [
    "/",
    "/charging/",
    "/charging-history/",
    "/charging-analytics/",
    "/trip-calculator/",
    "/lookback/?v=2025%20Mach-E%20GT",
    "/fuel/",
    "/fuel-analytics/",
    "/practice.html",
    "/driving-log.html",
    "/filament.html?sandbox",
    "/blog-post-guide.html",
    "/charging-site-guide.html",
]

RESPONSIVE_ROUTES = [
    "/",
    "/charging-analytics/",
    "/fuel-analytics/",
    "/blog-post-guide.html",
]

INSTALL_ERR_HOOK_JS = """
window.__qaErrors = [];
if (!window.__qaHooked) {
    window.__qaHooked = true;
    window.addEventListener('error', e => window.__qaErrors.push(String(e.message || e.error || 'error').slice(0, 180)));
    window.addEventListener('unhandledrejection', e => window.__qaErrors.push(String(e.reason || 'rejection').slice(0, 180)));
}
"""


def verify_preflight_isolation(base_url, mock_sync_log):
    """
    Pre-flight gate executed BEFORE starting Safari or running any write-capable test.
    Scans EVERY .html and .js file in _site/ over HTTP through IsolatedHandler to
    prove zero blocked production hosts remain and verifies /__qa_mock_sync locally.
    """
    print("=== Pre-Flight Production Isolation Verification ===")
    leaks = []
    all_assets = sorted(
        f for f in glob.glob(os.path.join(SITE_DIR, "**", "*"), recursive=True)
        if os.path.isfile(f) and f.endswith((".html", ".js"))
    )
    rewritten_sync_files = {}
    for abs_path in all_assets:
        rel = "/" + os.path.relpath(abs_path, SITE_DIR).replace(os.sep, "/")
        url = base_url + urllib.parse.quote(rel)
        with urllib.request.urlopen(url, timeout=5) as r:
            body = r.read().decode("utf-8", errors="replace")
            for host in BLOCKED_PROD_HOSTS:
                if host in body:
                    leaks.append(f"{rel} still contains {host}")
            if rel in ("/driving-sync.js", "/filament-sync.js", "/practice.html", "/practice-dashboard.html"):
                rewritten_sync_files[rel] = "/__qa_mock_sync" in body

    with urllib.request.urlopen(base_url + "/sw.js", timeout=5) as r:
        sw_body = r.read().decode("utf-8", errors="replace")
    sw_neutralized = "disabled during isolated QA" in sw_body and "clients.claim" not in sw_body

    before = len(mock_sync_log)
    with urllib.request.urlopen(base_url + "/__qa_mock_sync?action=logList", timeout=5) as r:
        get_data = json.loads(r.read().decode("utf-8"))
        get_mocked = r.headers.get("X-QA-Mocked") == "1"
    bad_post = urllib.request.Request(
        base_url + "/__qa_mock_sync",
        data=json.dumps({"secret": "wrong-key", "user": "rowan-driving", "action": "logList"}).encode("utf-8"),
        headers={"Content-Type": "text/plain;charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(bad_post, timeout=5) as r:
        bad_data = json.loads(r.read().decode("utf-8"))
    ok_post = urllib.request.Request(
        base_url + "/__qa_mock_sync",
        data=json.dumps({"secret": SYNTHETIC_QA_KEY, "user": "rowan-driving", "action": "logList"}).encode("utf-8"),
        headers={"Content-Type": "text/plain;charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(ok_post, timeout=5) as r:
        post_data = json.loads(r.read().decode("utf-8"))
        post_mocked = r.headers.get("X-QA-Mocked") == "1"
    preflight_hits = len(mock_sync_log) - before
    del mock_sync_log[before:]

    ok = (
        len(all_assets) > 0
        and not leaks
        and len(rewritten_sync_files) == 4
        and all(rewritten_sync_files.values())
        and sw_neutralized
        and get_data.get("error") == "method_not_allowed"
        and bad_data.get("error") == "unauthorized"
        and post_data.get("ok") is True
        and isinstance(post_data.get("entries"), list)
        and get_mocked
        and post_mocked
        and preflight_hits == 3
    )
    detail = {
        "assets_scanned": len(all_assets),
        "leaks": leaks,
        "rewritten_sync_files": rewritten_sync_files,
        "sw_neutralized": sw_neutralized,
        "mock_v2_contract_ok": bool(get_data.get("error") == "method_not_allowed" and bad_data.get("error") == "unauthorized" and post_data.get("ok") is True),
    }
    print(f"  [{'PASS' if ok else 'FAIL'}] Pre-flight isolation verified across {len(all_assets)} HTML/JS assets: {detail}")
    return ok, detail


class WebDriverClient:
    """Minimal W3C WebDriver HTTP client for Apple's safaridriver."""
    def __init__(self, port):
        self.base = f"http://127.0.0.1:{port}"
        self.session_id = None
        self.safari_version = "unknown"

    def _req(self, method, path, body=None, timeout=20.0):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"WebDriver {method} {path} -> HTTP {e.code}: {err_body[:300]}")

    def start_session(self):
        res = self._req(
            "POST",
            "/session",
            {"capabilities": {"alwaysMatch": {"browserName": "safari", "platformName": "macOS"}}},
            timeout=60.0,
        )
        val = res.get("value", {})
        self.session_id = val.get("sessionId") or res.get("sessionId")
        caps = val.get("capabilities", {})
        self.safari_version = caps.get("browserVersion", "unknown")
        if not self.session_id:
            raise RuntimeError(f"Failed to start Safari session: {res}")

    def set_window_rect(self, width, height):
        return self._req("POST", f"/session/{self.session_id}/window/rect", {"x": 0, "y": 0, "width": width, "height": height})

    def goto(self, url):
        self._req("POST", f"/session/{self.session_id}/url", {"url": url})

    def eval(self, script):
        res = self._req("POST", f"/session/{self.session_id}/execute/sync", {"script": script, "args": []})
        return res.get("value")

    def screenshot(self, path):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        res = self._req("GET", f"/session/{self.session_id}/screenshot")
        b64 = res.get("value", "")
        with open(path, "wb") as f:
            f.write(base64.b64decode(b64))

    def quit(self):
        if self.session_id:
            try:
                self._req("DELETE", f"/session/{self.session_id}", timeout=5)
            except Exception:
                pass
            self.session_id = None


def run_native_safari(screenshot_dir=None, report_path=None):
    if not os.path.isfile(SAFARIDRIVER_BIN):
        raise RuntimeError(f"{SAFARIDRIVER_BIN} not found (macOS Safari only)")

    exp = get_dynamic_expectations()
    mock_sync_log = []
    http_port = find_free_port()
    wd_port = find_free_port()
    server = ThreadedServer(("127.0.0.1", http_port), make_isolated_handler(mock_sync_log))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{http_port}"

    # Pre-flight isolation MUST pass before Safari even starts (reported separately from feature tests)
    preflight_ok, preflight_detail = verify_preflight_isolation(base_url, mock_sync_log)
    if not preflight_ok:
        server.shutdown()
        if report_path:
            os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
            with open(report_path, "w") as f:
                json.dump({"status": "preflight_isolation_failed", "preflight": preflight_detail}, f, indent=2)
        sys.exit(1)

    proc = subprocess.Popen([SAFARIDRIVER_BIN, "-p", str(wd_port)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    time.sleep(0.8)

    wd = WebDriverClient(wd_port)
    try:
        wd.start_session()
    except Exception as e:
        proc.terminate()
        try:
            _, err_bytes = proc.communicate(timeout=3)
            sd_err = err_bytes.decode("utf-8", errors="replace").strip()
        except Exception:
            proc.kill()
            sd_err = ""
        server.shutdown()
        msg = str(e)
        if sd_err:
            print(f"safaridriver stderr: {sd_err}")
        if "Allow Remote Automation" in msg:
            print("NATIVE SAFARI BLOCKED: Remote Automation is not enabled in Safari.")
            print("  Fix: Run `sudo safaridriver --enable` once in Terminal (or enable in Safari Settings -> Developer).")
            if report_path:
                os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
                with open(report_path, "w") as f:
                    json.dump({"status": "blocked_remote_automation", "error": msg, "preflight": preflight_detail}, f, indent=2)
            sys.exit(2)
        if "session not created" in msg.lower() or isinstance(e, TimeoutError) or "timed out" in msg.lower():
            print(f"NATIVE SAFARI SESSION ERROR: {msg}")
            print("  Tip: Quit Safari (Cmd+Q), verify Allow Remote Automation is enabled, and run from macOS Terminal.")
            if report_path:
                os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
                with open(report_path, "w") as f:
                    json.dump({"status": "session_not_created", "error": msg, "stderr": sd_err, "preflight": preflight_detail}, f, indent=2)
            sys.exit(2)
        raise

    print(f"Using Native macOS Safari: {wd.safari_version}")
    page_results = []
    responsive_results = []
    feature_results = []
    shots = []

    def rec_feat(name, ok, detail=""):
        feature_results.append({"name": name, "ok": bool(ok), "detail": str(detail)})
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}: {detail}")

    try:
        wd.set_window_rect(1440, 900)
        wd.goto(base_url + "/")
        time.sleep(0.4)
        wd.eval("localStorage.setItem('theme', 'light');")

        print(f"\n=== Native Safari ({wd.safari_version}) Desktop Sweep ({len(NATIVE_SAFARI_ROUTES)} routes) ===")
        for route in NATIVE_SAFARI_ROUTES:
            wd.goto(base_url + route)
            time.sleep(1.3 if "analytics" in route or "lookback" in route else 0.6)
            m = wd.eval("return " + AUDIT_JS)
            ok = not (m["brokenImgs"] or m["overflowPx"] > 2 or m["clipped"] or m["a11yIssues"])
            page_results.append({"engine": f"native_safari_{wd.safari_version}", "viewport": "desktop", "route": route, "ok": ok, "metrics": m})
            print(f"  [{'PASS' if ok else 'FAIL'}] {route:34s} | {m['innerW']}/{m['scrollW']} | clipped:{len(m['clipped'])} a11y:{len(m['a11yIssues'])}")

        print(f"\n=== Native Safari ({wd.safari_version}) Feature Verification ===")

        # 1. Desktop Navigation dropdown
        wd.goto(base_url + "/")
        time.sleep(0.4)
        wd.eval(INSTALL_ERR_HOOK_JS)
        nav_res = wd.eval("""
            const trig = document.querySelector('#learning-dropdown .nav-dropdown-trigger');
            trig.click();
            const opened = document.getElementById('learning-dropdown').classList.contains('open');
            document.body.click();
            const closed = !document.getElementById('learning-dropdown').classList.contains('open');
            return { opened, closed, jsErrors: window.__qaErrors };
        """)
        rec_feat("Native Safari desktop navigation dropdown",
                 nav_res["opened"] and nav_res["closed"] and not nav_res["jsErrors"], nav_res)

        # 2. EV Analytics: Chart.js, explicit Apple WebGL/MapLibre vector map assertion, fold & nav
        wd.goto(base_url + "/charging-analytics/")
        time.sleep(1.8)
        wd.eval(INSTALL_ERR_HOOK_JS)
        if screenshot_dir:
            sp = os.path.join(screenshot_dir, "native_safari_charging_analytics_light.png")
            wd.screenshot(sp); shots.append(sp)

        ca = wd.eval("""
            const charts = Array.from(document.querySelectorAll('.chart-wrap canvas'));
            const nonZeroCharts = charts.filter(c => c.getBoundingClientRect().width > 0 && c.getBoundingClientRect().height > 0).length;
            const expectedNavDots = document.querySelectorAll('.section-header[id]').length;
            const mapVis = getComputedStyle(document.getElementById('chargingMap')).display !== 'none';
            const markers = document.querySelectorAll('#chargingMap .ev-map-icon').length;
            const usingVector = !!document.querySelector('#chargingMap .leaflet-gl-layer');
            const usingRaster = !!document.querySelector('#chargingMap .leaflet-tile-pane img');
            const recHdr = document.getElementById('records');
            recHdr.click();
            const foldClosed = recHdr.classList.contains('collapsed');
            recHdr.click();
            const foldOpen = !recHdr.classList.contains('collapsed');
            window.scrollTo(0, 1400);
            window.dispatchEvent(new Event('scroll'));
            return {
                totalCharts: charts.length, nonZeroCharts, expectedNavDots,
                mapVis, markers, usingVector, usingRaster, foldClosed, foldOpen,
                gaAdjDisc: document.getElementById('gaAdjDiscount')?.textContent,
                navDots: document.querySelectorAll('.section-nav a[style*="--sec-color"]').length,
                jsErrors: window.__qaErrors
            };
        """)
        time.sleep(0.45)
        st = wd.eval("""
            const sb = document.getElementById('vehicleFilterSticky');
            const cs = getComputedStyle(sb);
            const bf = cs.backdropFilter || cs.webkitBackdropFilter || '';
            const btn = document.getElementById('stickyDcfcBtn');
            btn.click();
            const dcfcOn = btn.classList.contains('active') && document.getElementById('dcfcOnlyToggle').checked;
            btn.click();
            const dcfcOff = !btn.classList.contains('active') && !document.getElementById('dcfcOnlyToggle').checked;
            return { visible: sb.classList.contains('visible'), height: sb.offsetHeight, backdropFilter: bf, dcfcOn, dcfcOff, jsErrors: window.__qaErrors };
        """)
        if screenshot_dir:
            sp = os.path.join(screenshot_dir, "native_safari_charging_analytics_sticky.png")
            wd.screenshot(sp); shots.append(sp)

        rec_feat("Native Safari EV Analytics charts, WebGL vector map, fold & nav", (
            ca["nonZeroCharts"] == ca["totalCharts"] and ca["totalCharts"] > 0
            and ca["mapVis"] and ca["markers"] == exp["geocoded_active_locations"]
            and ca["usingVector"] and not ca["usingRaster"]
            and ca["navDots"] == ca["expectedNavDots"] and ca["expectedNavDots"] > 0
            and ca["foldClosed"] and ca["foldOpen"] and not ca["jsErrors"]
        ), {**ca, "expectedMarkers": exp["geocoded_active_locations"]})

        rec_feat("Native Safari sticky bar, backdrop-filter & DCFC sync",
                 st["visible"] and st["height"] > 40 and "blur" in st["backdropFilter"] and st["dcfcOn"] and st["dcfcOff"] and not st["jsErrors"],
                 st)

        # 3. Dark mode toggle + reload persistence in real Safari
        wd.eval("window.scrollTo(0, 0); document.getElementById('theme-toggle').click();")
        time.sleep(0.5)
        if screenshot_dir:
            sp = os.path.join(screenshot_dir, "native_safari_charging_analytics_dark.png")
            wd.screenshot(sp); shots.append(sp)
        wd.goto(base_url + "/charging-analytics/")
        time.sleep(1.2)
        wd.eval(INSTALL_ERR_HOOK_JS)
        dark_persisted = wd.eval("return document.documentElement.getAttribute('data-theme') === 'dark' && localStorage.getItem('theme') === 'dark';")
        wd.eval("document.getElementById('theme-toggle').click();")
        time.sleep(0.3)
        rec_feat("Native Safari dark mode toggle & localStorage persistence", dark_persisted, {"dark_persisted": dark_persisted})

        # 4. Date input filtering + empty-filter state + reset recovery (dynamic total sessions)
        wd.eval("""
            const f = document.getElementById('drFrom');
            const t = document.getElementById('drTo');
            f.value = '2026-06-01'; t.value = '2026-08-31';
            f.dispatchEvent(new Event('change', { bubbles: true }));
        """)
        time.sleep(0.5)
        dr_cnt = wd.eval("if (typeof finishCounts === 'function') finishCounts(); return parseInt(document.getElementById('kpi-sessions').textContent, 10);")
        wd.eval("""
            const f = document.getElementById('drFrom');
            const t = document.getElementById('drTo');
            f.value = '2099-01-01'; t.value = '2099-01-02';
            f.dispatchEvent(new Event('change', { bubbles: true }));
        """)
        time.sleep(0.35)
        dr_empty = wd.eval("""
            return {
                noSess: document.querySelector('.analytics-container').classList.contains('no-sessions'),
                printDisabled: document.getElementById('printFab').disabled
            };
        """)
        wd.eval("document.querySelector('.filter-toolbar .dr-preset[data-preset=\"all\"]').click();")
        time.sleep(0.45)
        dr_rec = wd.eval("return { recovered: !document.querySelector('.analytics-container').classList.contains('no-sessions'), jsErrors: window.__qaErrors };")
        rec_feat("Native Safari <input type=date> filtering, empty-state & recovery",
                 0 < (dr_cnt or 0) < exp["charging_sessions"] and dr_empty["noSess"] and dr_empty["printDisabled"] and dr_rec["recovered"] and not dr_rec["jsErrors"],
                 {"filtered_sessions": dr_cnt, "total_sessions": exp["charging_sessions"], **dr_empty, **dr_rec})

        # 5. Fuel Analytics charts & vehicle filter pills (dynamic vehicle count)
        wd.goto(base_url + "/fuel-analytics/")
        time.sleep(1.0)
        wd.eval(INSTALL_ERR_HOOK_JS)
        fa = wd.eval("""
            const pills = Array.from(document.querySelectorAll('.vf-pill'));
            if (pills.length > 1) pills[1].click();
            const canvases = Array.from(document.querySelectorAll('canvas'));
            const nonZero = canvases.filter(c => c.getBoundingClientRect().width > 0 && c.getBoundingClientRect().height > 0).length;
            return { pills: pills.length, canvases: canvases.length, nonZero, active: document.querySelectorAll('.vf-pill.active').length, jsErrors: window.__qaErrors };
        """)
        expected_fuel_pills = exp["fuel_vehicles"] + 1
        rec_feat("Native Safari Fuel Analytics charts & filter pills",
                 fa["pills"] == expected_fuel_pills and fa["canvases"] >= 6 and fa["nonZero"] == fa["canvases"] and fa["active"] == 1 and not fa["jsErrors"],
                 {**fa, "expectedPills": expected_fuel_pills})

        # 6. Write-capable test #1: Driving Log (in-browser SYNC_URL gate + locked->unlocked POST + lock!)
        before_mocks = len(mock_sync_log)
        wd.goto(base_url + "/driving-log.html")
        time.sleep(0.7)
        wd.eval(INSTALL_ERR_HOOK_JS)
        dl_sync_url = wd.eval("return typeof SYNC_URL === 'string' ? SYNC_URL : null;")
        if dl_sync_url != "/__qa_mock_sync":
            rec_feat("Native Safari Driving Log isolated mock POST", False,
                     f"ABORTED before submit: SYNC_URL was {dl_sync_url!r}, not '/__qa_mock_sync'")
        else:
            wd.eval(f"SyncAuth.setKey('{SYNTHETIC_QA_KEY}', true);")
            dl_res = wd.eval("""
                const btn = document.querySelector('.sn-bar button');
                btn.click();
                const snOpen = !!document.querySelector('.sn-panel.open');
                document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
                const snClosed = !document.querySelector('.sn-panel.open');
                document.getElementById('date').value = '2026-12-12';
                document.getElementById('minutes').value = '25';
                document.getElementById('miles').value = '11.2';
                document.getElementById('form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
                return { snOpen, snClosed };
            """)
            time.sleep(0.6)
            dl_post_state = wd.eval("const ok = (localStorage.getItem('drivingLogEntries') || '').includes('11.2'); SyncAuth.lock(); return { saved_local: ok, locked_after: !SyncAuth.hasKey(), jsErrors: window.__qaErrors };")
            post_hits = [m for m in mock_sync_log[before_mocks:] if m["method"] == "POST" and m.get("ok")]
            rec_feat("Native Safari Driving Log authenticated mock POST & Escape nav",
                     dl_res["snOpen"] and dl_res["snClosed"] and dl_post_state["saved_local"] and dl_post_state["locked_after"] and len(post_hits) >= 1 and not dl_post_state["jsErrors"],
                     {**dl_res, "sync_url": dl_sync_url, **dl_post_state, "ok_post_hits": len(post_hits)})

        # 7. Write-capable test #2: Filament Tracker (?sandbox) (in-browser SYNC_URL gate + authenticated POST!)
        before_fil = len(mock_sync_log)
        wd.goto(base_url + "/filament.html?sandbox")
        time.sleep(0.8)
        wd.eval(INSTALL_ERR_HOOK_JS)
        fil_sync_url = wd.eval("return typeof SYNC_URL === 'string' ? SYNC_URL : null;")
        if fil_sync_url != "/__qa_mock_sync":
            rec_feat("Native Safari Filament Tracker (?sandbox) isolated mock POST", False,
                     f"ABORTED before submit: SYNC_URL was {fil_sync_url!r}, not '/__qa_mock_sync'")
        else:
            wd.eval(f"""
                SyncAuth.setKey('{SYNTHETIC_QA_KEY}', true);
                document.getElementById('add-fil').click();
                const inp = document.getElementById('f-name');
                inp.value = 'QA Native Safari Cobalt';
                inp.dispatchEvent(new Event('input', {{ bubbles: true }}));
                document.getElementById('f-save').click();
            """)
            time.sleep(0.7)
            fil_state = wd.eval("const ok = document.body.innerText.includes('QA Native Safari Cobalt'); SyncAuth.lock(); return { rendered: ok, locked_after: !SyncAuth.hasKey(), jsErrors: window.__qaErrors };")
            fil_posts = [m for m in mock_sync_log[before_fil:] if m["method"] == "POST" and m.get("ok")]
            rec_feat("Native Safari Filament Tracker (?sandbox) authenticated mock POST",
                     fil_state["rendered"] and fil_state["locked_after"] and len(fil_posts) >= 1 and not fil_state["jsErrors"],
                     {"sync_url": fil_sync_url, **fil_state, "ok_post_hits": len(fil_posts)})

        # 8. Responsive narrow-window sweep & mobile hamburger drawer
        print(f"\n=== Native Safari ({wd.safari_version}) Responsive Narrow-Viewport Sweep ===")
        wd.set_window_rect(520, 844)
        time.sleep(0.4)
        for route in RESPONSIVE_ROUTES:
            wd.goto(base_url + route)
            time.sleep(1.2 if "analytics" in route else 0.5)
            m = wd.eval("return " + AUDIT_JS)
            ok = not (m["brokenImgs"] or m["overflowPx"] > 2 or m["clipped"] or m["a11yIssues"])
            responsive_results.append({"engine": f"native_safari_{wd.safari_version}", "viewport": f"narrow_{m['innerW']}", "route": route, "ok": ok, "metrics": m})
            print(f"  [{'PASS' if ok else 'FAIL'}] {route:34s} | {m['innerW']}/{m['scrollW']} | clipped:{len(m['clipped'])} a11y:{len(m['a11yIssues'])}")
            if route == "/charging-analytics/" and screenshot_dir:
                sp = os.path.join(screenshot_dir, "native_safari_charging_analytics_narrow.png")
                wd.screenshot(sp); shots.append(sp)

        wd.goto(base_url + "/")
        time.sleep(0.4)
        wd.eval(INSTALL_ERR_HOOK_JS)
        mob_nav = wd.eval("""
            const ham = document.getElementById('hamburger');
            const hamVis = ham && getComputedStyle(ham).display !== 'none';
            if (!hamVis) return { hamVis: false, opened: false, closed: false, innerW: window.innerWidth, jsErrors: window.__qaErrors };
            ham.click();
            const opened = document.getElementById('mobile-menu').classList.contains('open');
            document.getElementById('mobile-menu-close').click();
            const closed = !document.getElementById('mobile-menu').classList.contains('open');
            return { hamVis, opened, closed, innerW: window.innerWidth, jsErrors: window.__qaErrors };
        """)
        rec_feat("Native Safari narrow-viewport mobile drawer",
                 mob_nav["hamVis"] and mob_nav["opened"] and mob_nav["closed"] and not mob_nav["jsErrors"], mob_nav)

    finally:
        wd.quit()
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
        server.shutdown()

    summary = {
        "engine": f"native_safari_{wd.safari_version}",
        "preflight_passed": preflight_ok,
        "desktop_pages_passed": sum(1 for r in page_results if r["ok"]),
        "desktop_pages_total": len(page_results),
        "responsive_pages_passed": sum(1 for r in responsive_results if r["ok"]),
        "responsive_pages_total": len(responsive_results),
        "features_passed": sum(1 for r in feature_results if r["ok"]),
        "features_total": len(feature_results),
        "mock_sync_intercepted": len(mock_sync_log),
        "screenshots": shots,
    }
    print("\n=== Native Safari Summary ===")
    print(json.dumps(summary, indent=2))
    if report_path:
        os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
        with open(report_path, "w") as f:
            json.dump({
                "summary": summary,
                "preflight": preflight_detail,
                "desktop_pages": page_results,
                "responsive_pages": responsive_results,
                "features": feature_results,
            }, f, indent=2)

    all_ok = (
        preflight_ok
        and summary["desktop_pages_total"] > 0
        and summary["responsive_pages_total"] > 0
        and summary["features_total"] > 0
        and summary["desktop_pages_passed"] == summary["desktop_pages_total"]
        and summary["responsive_pages_passed"] == summary["responsive_pages_total"]
        and summary["features_passed"] == summary["features_total"]
    )
    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--screenshots", default=None, help="Directory to save native Safari screenshots")
    ap.add_argument("--report", default=None, help="Optional JSON report output path")
    args = ap.parse_args()
    run_native_safari(args.screenshots, args.report)
