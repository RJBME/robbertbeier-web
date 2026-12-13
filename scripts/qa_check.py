#!/usr/bin/env python3
"""
scripts/qa_check.py — Automated Static + Headless Chrome QA suite for robbertbeier-web.

Uses shared routes, dynamic YAML-derived expectations, static checks, DOM/a11y/clipping
audit JS, and Chrome CDP client from `scripts/qa_common.py`.

Verifies:
  1. Static checks (YAML data, front matter, exclusions, favicon, internal links, chart IDs)
  2. Full 4-way matrix:
       - Desktop Light (1440x900) across all 24 routes
       - Mobile Light (390x844) across all 24 routes
       - Desktop Dark (1440x900) across all 11 themed routes
       - Mobile Dark (390x844) across all 11 themed routes
  3. Interactive flows using real CDP keyboard events, empty-filter & focused-section
     views, active map-path verification plus deterministic WebGL-disabled raster-fallback
     verification, and mocked form submissions with strict production data isolation.

Usage:
  python3 scripts/qa_check.py [--static-only] [--screenshots DIR] [--report FILE]
"""
import argparse
import json
import os
import re
import sys
import threading
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qa_common import (  # noqa: E402
    AUDIT_JS,
    ROUTES,
    SYNTHETIC_QA_KEY,
    THEMED_ROUTES,
    QuietHandler,
    ThreadedServer,
    close_chrome_cdp,
    find_free_port,
    get_dynamic_expectations,
    launch_chrome_cdp,
    run_static_checks,
)


def run_browser_checks(screenshot_dir=None):
    exp = get_dynamic_expectations()
    http_port = find_free_port()
    server = ThreadedServer(("127.0.0.1", http_port), QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{http_port}"

    proc, cdp, profile_dir = None, None, None
    matrix_results = []
    interactions = []
    shots = []

    try:
        proc, cdp, profile_dir, chrome_bin = launch_chrome_cdp(prefix="qa_chrome_")
        print(f"Using Chrome: {chrome_bin}")
        print(f"Dynamic expectations: {exp}")

        def navigate(url, width=1440, height=900, mobile=False, wait=0.7, theme=None):
            cdp.events.clear()
            if theme in ("light", "dark"):
                cdp.eval(f"try{{localStorage.setItem('theme','{theme}');}}catch(e){{}}")
            cdp.call("Emulation.setDeviceMetricsOverride", {
                "width": width, "height": height,
                "deviceScaleFactor": 2 if mobile else 1,
                "mobile": mobile,
            })
            cdp.call("Page.navigate", {"url": url})
            deadline = time.time() + 12.0
            while time.time() < deadline:
                cdp.drain(0.1)
                if any(m == "Page.loadEventFired" for m, _ in cdp.events):
                    break
            cdp.drain(wait)

        def collect_errors():
            ce, ex, ln = [], [], []
            req_urls = {}
            for m, p in cdp.events:
                if m == "Network.requestWillBeSent":
                    req_urls[p.get("requestId")] = p.get("request", {}).get("url", "")
                elif m == "Runtime.consoleAPICalled" and p.get("type") == "error":
                    ce.append(" ".join(str(a.get("value", a.get("description", ""))) for a in p.get("args", []))[:240])
                elif m == "Runtime.exceptionThrown":
                    d = p.get("exceptionDetails", {})
                    ex.append(f"{d.get('text', '')}: {d.get('exception', {}).get('description', '')}"[:240])
                elif m == "Network.responseReceived":
                    u = p.get("response", {}).get("url", "")
                    st = p.get("response", {}).get("status", 0)
                    if st >= 400 and u.startswith(base_url):
                        ln.append(f"HTTP {st} {u.replace(base_url, '')}")
                elif m == "Network.loadingFailed":
                    u = req_urls.get(p.get("requestId"), "")
                    if u.startswith(base_url) and not p.get("canceled"):
                        ln.append(f"FAIL {p.get('errorText')} {u.replace(base_url, '')}")
            return ce, ex, ln

        def sweep_combo(label, routes, width, height, mobile, theme):
            print(f"\n=== Browser Sweep: {label} ({len(routes)} routes) ===")
            navigate(base_url + "/", width, height, mobile, wait=0.25, theme=theme)
            for route in routes:
                wait = 1.1 if ("analytics" in route or "lookback" in route) else 0.45
                navigate(base_url + route, width, height, mobile, wait=wait, theme=theme)
                ce, ex, ln = collect_errors()
                m = cdp.eval(AUDIT_JS)
                if not isinstance(m, dict) or "__exception__" in m:
                    m = {"innerW": 0, "scrollW": 0, "overflowPx": 999, "brokenImgs": ["audit-failed"], "clipped": [], "a11yIssues": ["audit-exception"], "theme": "unknown"}
                zoomed_out = mobile and m["innerW"] > width + 2
                theme_ok = (theme != "dark") or (m["theme"] == "dark")
                ok = not (ce or ex or ln or m["brokenImgs"] or m["overflowPx"] > 2 or zoomed_out or m["clipped"] or m["a11yIssues"] or not theme_ok)
                matrix_results.append({
                    "combo": label, "route": route, "ok": ok,
                    "metrics": m, "console_errors": ce, "exceptions": ex, "local_net_fails": ln,
                    "zoomed_out": zoomed_out, "theme_ok": theme_ok,
                })
                extra = ""
                if m["clipped"]:
                    extra += f" clipped:{len(m['clipped'])}"
                if m["a11yIssues"]:
                    extra += f" a11y:{m['a11yIssues']}"
                if not theme_ok:
                    extra += f" theme:{m['theme']}"
                print(f"  [{'PASS' if ok else 'FAIL'}] {route:34s} | {m['innerW']}/{m['scrollW']} | ex:{len(ex)} ce:{len(ce)} net:{len(ln)}{extra}")
                if not ok and screenshot_dir:
                    slug = re.sub(r"[^a-zA-Z0-9]+", "_", f"fail_{label}_{route}").strip("_")
                    sp = os.path.join(screenshot_dir, slug + ".png")
                    cdp.screenshot(sp)
                    shots.append(sp)

        # ── 4-way matrix ──
        sweep_combo("desktop_light", ROUTES, 1440, 900, False, "light")
        sweep_combo("mobile_light", ROUTES, 390, 844, True, "light")
        sweep_combo("desktop_dark", THEMED_ROUTES, 1440, 900, False, "dark")
        sweep_combo("mobile_dark", THEMED_ROUTES, 390, 844, True, "dark")

        def rec(name, ok, detail=""):
            interactions.append({"name": name, "ok": bool(ok), "detail": str(detail)})
            print(f"  [{'PASS' if ok else 'FAIL'}] {name}: {detail}")
            if not ok and screenshot_dir:
                slug = re.sub(r"[^a-zA-Z0-9]+", "_", f"fail_flow_{name}").strip("_")
                sp = os.path.join(screenshot_dir, slug + ".png")
                cdp.screenshot(sp)
                shots.append(sp)

        print("\n=== Interactive, Keyboard, Edge-State & Mocked Form Flows ===")

        # 1. Nav dropdown + theme toggle (desktop light)
        navigate(base_url + "/", 1440, 900, False, wait=0.4, theme="light")
        nav = cdp.eval("""(() => {
            const dd = document.getElementById('learning-dropdown');
            const trig = dd.querySelector('.nav-dropdown-trigger');
            trig.click();
            const open1 = dd.classList.contains('open') && trig.getAttribute('aria-expanded') === 'true';
            document.body.click();
            const closed1 = !dd.classList.contains('open') && trig.getAttribute('aria-expanded') === 'false';
            const before = document.documentElement.getAttribute('data-theme') || 'light';
            document.getElementById('theme-toggle').click();
            const after = document.documentElement.getAttribute('data-theme');
            const saved = localStorage.getItem('theme');
            document.getElementById('theme-toggle').click();
            return { open1, closed1, before, after, saved };
        })()""")
        rec("Site nav dropdown (ARIA) & theme toggle",
            nav["open1"] and nav["closed1"] and nav["before"] == "light" and nav["after"] == "dark" and nav["saved"] == "dark", nav)

        # 2. Mobile hamburger drawer open & genuine CDP Escape-key close
        navigate(base_url + "/", 390, 844, True, wait=0.4, theme="light")
        opened = cdp.eval("document.getElementById('hamburger').click(); document.getElementById('mobile-menu').classList.contains('open')")
        cdp.dispatch_key("Escape", "Escape", 27)
        cdp.drain(0.15)
        closed_esc = cdp.eval("!document.getElementById('mobile-menu').classList.contains('open')")
        rec("Mobile drawer open & real Escape-key close", opened and closed_esc, {"opened": opened, "closedEsc": closed_esc})

        # 3. Charging Analytics: controls, real CDP keyboard Enter/Space, active map & deterministic raster fallback
        navigate(base_url + "/charging-analytics/", 1440, 900, False, wait=1.4, theme="light")
        if screenshot_dir:
            sp = os.path.join(screenshot_dir, "charging_analytics_light_desktop.png")
            cdp.screenshot(sp)
            shots.append(sp)

        # Focus #records and send REAL browser Enter + Space keys via CDP
        cdp.eval("document.getElementById('records').focus()")
        cdp.dispatch_key("Enter", "Enter", 13)
        cdp.drain(0.15)
        kb_collapsed = cdp.eval("document.getElementById('records').classList.contains('collapsed') && document.getElementById('records').getAttribute('aria-expanded') === 'false'")
        cdp.dispatch_key(" ", "Space", 32)
        cdp.drain(0.15)
        kb_expanded = cdp.eval("!document.getElementById('records').classList.contains('collapsed') && document.getElementById('records').getAttribute('aria-expanded') === 'true'")

        ca = cdp.eval("""(async () => {
            const expectedNavDots = document.querySelectorAll('.section-header[id]').length;
            const navDots = document.querySelectorAll('.section-nav a[style*="--sec-color"]').length;
            const gaAdjDisc = document.getElementById('gaAdjDiscount')?.textContent;
            const gaScenCount = document.querySelectorAll('.ga-scenario .ga-stat').length;
            const slider = document.getElementById('gasPriceSlider');
            slider.value = '5.00';
            slider.dispatchEvent(new Event('input', { bubbles: true }));
            await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
            const sliderLbl = document.getElementById('gasPriceLabel').textContent;
            document.querySelector('#locViewBtns button[data-view="provider"]').click();
            const provRows = document.querySelectorAll('#locationStatsBody tr').length;
            document.querySelector('#locViewBtns button[data-view="location"]').click();
            const locRows = document.querySelectorAll('#locationStatsBody tr').length;
            const mapVisible = getComputedStyle(document.getElementById('chargingMap')).display !== 'none';
            const mapMarkers = document.querySelectorAll('#chargingMap .ev-map-icon').length;
            const usingVector = !!document.querySelector('#chargingMap .leaflet-gl-layer');
            const usingRaster = !!document.querySelector('#chargingMap .leaflet-tile-pane img');
            let browserWebGL = false;
            try {
                const tc = document.createElement('canvas');
                const gl = window.WebGLRenderingContext && (tc.getContext('webgl2') || tc.getContext('webgl') || tc.getContext('experimental-webgl'));
                browserWebGL = !!gl;
                if (gl) { const ext = gl.getExtension('WEBGL_lose_context'); if (ext) ext.loseContext(); }
            } catch (e) { browserWebGL = false; }
            return { expectedNavDots, navDots, gaAdjDisc, gaScenCount, sliderLbl, provRows, locRows, mapVisible, mapMarkers, browserWebGL, usingVector, usingRaster };
        })()""", await_promise=True)
        _, ca_ex, _ = collect_errors()

        # Deterministically verify the CARTO raster fallback path even on platforms
        # where headless Chrome exposes software WebGL (e.g. Linux CI SwiftShader).
        fb_script_id = None
        fb, fb_ex = {}, []
        try:
            res = cdp.call("Page.addScriptToEvaluateOnNewDocument", {
                "source": """(() => {
                    const orig = HTMLCanvasElement.prototype.getContext;
                    HTMLCanvasElement.prototype.getContext = function(type, ...args) {
                        if (typeof type === 'string' && type.toLowerCase().includes('webgl')) return null;
                        return orig.call(this, type, ...args);
                    };
                })();"""
            })
            fb_script_id = res.get("identifier")
            navigate(base_url + "/charging-analytics/", 1440, 900, False, wait=1.4, theme="light")
            fb = cdp.eval("""(() => ({
                fallbackMapVisible: getComputedStyle(document.getElementById('chargingMap')).display !== 'none',
                fallbackMarkers: document.querySelectorAll('#chargingMap .ev-map-icon').length,
                fallbackVector: !!document.querySelector('#chargingMap .leaflet-gl-layer'),
                fallbackRaster: !!document.querySelector('#chargingMap .leaflet-tile-pane img'),
            }))()""")
            _, fb_ex, _ = collect_errors()
        finally:
            if fb_script_id:
                cdp.call("Page.removeScriptToEvaluateOnNewDocument", {"identifier": fb_script_id})

        active_map_ok = (ca["usingVector"] and not ca["usingRaster"]) if ca["browserWebGL"] else (ca["usingRaster"] and not ca["usingVector"])
        fallback_map_ok = bool(
            fb.get("fallbackMapVisible")
            and fb.get("fallbackMarkers") == exp["geocoded_active_locations"]
            and fb.get("fallbackRaster")
            and not fb.get("fallbackVector")
            and not fb_ex
        )
        rec("Charging Analytics controls, real keyboard, map & deterministic raster fallback", (
            ca["navDots"] == ca["expectedNavDots"] and ca["expectedNavDots"] > 0
            and ca["gaScenCount"] == 8 and ca["gaAdjDisc"] not in (None, "", "—")
            and kb_collapsed and kb_expanded and ca["sliderLbl"] == "$5.00"
            and ca["locRows"] > ca["provRows"] > 0
            and ca["mapVisible"] and ca["mapMarkers"] == exp["geocoded_active_locations"]
            and active_map_ok and fallback_map_ok
            and not ca_ex
        ), {**ca, **fb, "expectedMarkers": exp["geocoded_active_locations"], "kbCollapsed": kb_collapsed, "kbExpanded": kb_expanded, "exceptions": ca_ex + fb_ex})

        # 4. Charging Analytics empty-filter state & recovery
        emp = cdp.eval("""(async () => {
            const f = document.getElementById('drFrom');
            const t = document.getElementById('drTo');
            f.value = '2099-01-01'; t.value = '2099-01-02';
            f.dispatchEvent(new Event('change', { bubbles: true }));
            await new Promise(r => setTimeout(r, 250));
            const noSess = document.querySelector('.analytics-container').classList.contains('no-sessions');
            const hasWarn = document.getElementById('dateFilterStatus').classList.contains('dr-warn');
            const printDisabled = document.getElementById('printFab').disabled;
            const toolbarVisible = getComputedStyle(document.getElementById('filterToolbar')).display !== 'none';
            document.querySelector('.filter-toolbar .dr-preset[data-preset="all"]').click();
            await new Promise(r => setTimeout(r, 350));
            const recovered = !document.querySelector('.analytics-container').classList.contains('no-sessions');
            return { noSess, hasWarn, printDisabled, toolbarVisible, recovered };
        })()""", await_promise=True)
        rec("Charging Analytics empty-filter state & recovery", all(emp.values()), emp)

        # 5. Sticky bar & DCFC sync on scroll
        st = cdp.eval("""(async () => {
            window.scrollTo(0, 1400);
            window.dispatchEvent(new Event('scroll'));
            await new Promise(r => setTimeout(r, 200));
            const sb = document.getElementById('vehicleFilterSticky');
            const visible = sb.classList.contains('visible');
            const height = sb.offsetHeight;
            const btn = document.getElementById('stickyDcfcBtn');
            btn.click();
            const dcfcOn = btn.classList.contains('active') && document.getElementById('dcfcOnlyToggle').checked;
            btn.click();
            const dcfcOff = !btn.classList.contains('active') && !document.getElementById('dcfcOnlyToggle').checked;
            return { visible, height, dcfcOn, dcfcOff };
        })()""", await_promise=True)
        rec("Charging Analytics sticky bar & DCFC sync", st["visible"] and st["height"] > 40 and st["dcfcOn"] and st["dcfcOff"], st)

        # 6. Focused-section mode (?section=records)
        navigate(base_url + "/charging-analytics/?section=records", 1440, 900, False, wait=1.0, theme="light")
        foc = cdp.eval("""(() => ({
            isFocus: document.body.classList.contains('section-focus'),
            bannerVis: getComputedStyle(document.querySelector('.focus-banner')).display !== 'none',
            recVis: getComputedStyle(document.getElementById('records')).display !== 'none',
            monHidden: getComputedStyle(document.getElementById('monthly')).display === 'none',
            toolbarVis: getComputedStyle(document.getElementById('filterToolbar')).display !== 'none',
        }))()""")
        rec("Charging Analytics focused-section (?section=records)", all(foc.values()), foc)

        # 7. Charging History search (dynamic total rows from YAML)
        navigate(base_url + "/charging-history/", 1440, 900, False, wait=0.6, theme="light")
        ch = cdp.eval("""(() => {
            const rows = document.querySelectorAll('table tbody tr');
            const visBefore = Array.from(rows).filter(r => r.style.display !== 'none').length;
            const s = document.querySelector('input[type="search"], input[type="text"], #searchInput');
            s.value = 'Tesla'; s.dispatchEvent(new Event('input', { bubbles: true }));
            const visAfter = Array.from(rows).filter(r => r.style.display !== 'none').length;
            return { visBefore, visAfter };
        })()""")
        rec("Charging History search filter",
            ch["visBefore"] == exp["charging_sessions"] and 0 < ch["visAfter"] < ch["visBefore"],
            {**ch, "expectedBefore": exp["charging_sessions"]})

        # 8. Fuel Analytics filter pills (dynamic vehicle count)
        navigate(base_url + "/fuel-analytics/", 1440, 900, False, wait=0.9, theme="light")
        fa = cdp.eval("""(() => {
            const pills = Array.from(document.querySelectorAll('.vf-pill'));
            if (pills.length > 1) pills[1].click();
            return { pillCount: pills.length, canvases: document.querySelectorAll('canvas').length, active: document.querySelectorAll('.vf-pill.active').length };
        })()""")
        _, fa_ex, _ = collect_errors()
        expected_fuel_pills = exp["fuel_vehicles"] + 1  # "All" + each distinct vehicle
        rec("Fuel Analytics vehicle filter pills",
            fa["pillCount"] == expected_fuel_pills and fa["canvases"] >= 6 and fa["active"] == 1 and not fa_ex,
            {**fa, "expectedPills": expected_fuel_pills, "exceptions": fa_ex})

        # 9. SOS Practice Test quiz flow
        navigate(base_url + "/practice.html", 1440, 900, False, wait=0.6)
        pr = cdp.eval("""(() => {
            const btn = Array.from(document.querySelectorAll('#splash-screen button')).find(b => /Short/i.test(b.textContent));
            if (!btn) return { foundMode: false };
            btn.click();
            const opts = Array.from(document.querySelectorAll('.option')).filter(o => o.offsetParent !== null);
            if (opts.length) opts[0].click();
            const expVis = getComputedStyle(document.querySelector('.explanation-box')).display !== 'none';
            return { foundMode: true, optionCount: opts.length, answered: document.querySelectorAll('.option.correct, .option.wrong').length, expVisible: expVis };
        })()""")
        _, pr_ex, _ = collect_errors()
        rec("SOS Practice Test quiz flow", pr.get("foundMode") and pr.get("answered", 0) >= 1 and pr.get("expVisible") and not pr_ex, {**pr, "exceptions": pr_ex})

        # 10. Driving Log: locked local-only save (0 POSTs) -> wrong passcode -> modal unlock -> synced POST -> lock
        navigate(base_url + "/driving-log.html", 1440, 900, False, wait=0.5)
        cdp.eval("SyncAuth.lock(); localStorage.removeItem('drivingLogEntries');")
        navigate(base_url + "/driving-log.html", 1440, 900, False, wait=0.5)
        before_locked = sum(1 for x in cdp.intercepted if "script.google.com" in x["url"])
        sn_open = cdp.eval("document.querySelector('.sn-bar button').click(); !!document.querySelector('.sn-panel.open')")
        cdp.dispatch_key("Escape", "Escape", 27)
        cdp.drain(0.15)
        sn_closed = cdp.eval("!document.querySelector('.sn-panel.open')")
        saved_locked = cdp.eval("""(async () => {
            document.getElementById('date').value = '2026-12-12';
            document.getElementById('minutes').value = '35';
            document.getElementById('nightmin').value = '10';
            document.getElementById('miles').value = '18.5';
            document.getElementById('form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
            await new Promise(r => setTimeout(r, 250));
            return (localStorage.getItem('drivingLogEntries') || '').includes('18.5');
        })()""", await_promise=True)
        cdp.drain(0.25)
        after_locked = sum(1 for x in cdp.intercepted if "script.google.com" in x["url"])
        locked_zero_net = (after_locked == before_locked)

        # Wrong passcode rejected cleanly without losing local record
        cdp.eval("SyncAuth.setKey('wrong-passcode-xyz', false);")
        bad_res = cdp.eval("syncEntries()", await_promise=True)
        cdp.drain(0.25)
        bad_rejected = isinstance(bad_res, dict) and bad_res.get("status") == "unauthorized" and len(bad_res.get("entries", [])) >= 1

        # Unlock via real passcode modal with synthetic QA key -> POST succeeds -> Lock clears key
        before_unlock = sum(1 for x in cdp.intercepted if "script.google.com" in x["url"] and x["method"] == "POST" and x.get("ok"))
        cdp.eval("SyncAuth.lock();")
        navigate(base_url + "/driving-log.html", 1440, 900, False, wait=0.4)
        modal_ok = cdp.eval(f"""(async () => {{
            document.getElementById('sync-unlock').click();
            await new Promise(r => setTimeout(r, 80));
            const dlg = document.getElementById('sa-dialog');
            if (!dlg || !dlg.open) return false;
            document.getElementById('sa-input').value = '{SYNTHETIC_QA_KEY}';
            document.getElementById('sa-form').dispatchEvent(new Event('submit', {{ bubbles: true, cancelable: true }}));
            await new Promise(r => setTimeout(r, 500));
            return SyncAuth.hasKey() && (document.getElementById('sync-status')?.textContent || '').includes('Synced');
        }})()""", await_promise=True)
        cdp.drain(0.3)
        after_unlock = sum(1 for x in cdp.intercepted if "script.google.com" in x["url"] and x["method"] == "POST" and x.get("ok"))
        locked_after = cdp.eval("document.getElementById('sync-lock')?.click(); !SyncAuth.hasKey()")
        _, dl_ex, _ = collect_errors()
        rec("Driving Log auth states (locked/wrong/modal-unlock/POST/lock) & real Escape nav",
            sn_open and sn_closed and saved_locked and locked_zero_net and bad_rejected and modal_ok and after_unlock > before_unlock and locked_after and not dl_ex,
            {"snOpen": sn_open, "snClosedEsc": sn_closed, "savedLocked": saved_locked, "lockedZeroNet": locked_zero_net, "badRejected": bad_rejected, "modalUnlocked": modal_ok, "okPosts": after_unlock - before_unlock, "lockedAfter": locked_after, "exceptions": dl_ex})

        # 11. Filament Tracker (?sandbox) unlocked synthetic mocked POST save
        navigate(base_url + "/filament.html?sandbox", 1440, 900, False, wait=0.5)
        cdp.eval(f"SyncAuth.setKey('{SYNTHETIC_QA_KEY}', true);")
        before_fil = sum(1 for x in cdp.intercepted if "script.google.com" in x["url"] and x["method"] == "POST" and x.get("ok"))
        fil = cdp.eval("""(async () => {
            const addBtn = document.getElementById('add-fil');
            if (!addBtn) return { hasAddBtn: false };
            addBtn.click();
            await new Promise(r => setTimeout(r, 150));
            const dlg = document.getElementById('dlg-fil');
            const modalOpened = !!(dlg && dlg.open);
            const inp = document.getElementById('f-name');
            inp.value = 'QA Test Cobalt';
            inp.dispatchEvent(new Event('input', { bubbles: true }));
            document.getElementById('f-save').click();
            await new Promise(r => setTimeout(r, 400));
            return { hasAddBtn: true, modalOpened, renderedInPage: document.body.innerText.includes('QA Test Cobalt') };
        })()""", await_promise=True)
        cdp.drain(0.4)
        cdp.eval("SyncAuth.lock();")
        after_fil = sum(1 for x in cdp.intercepted if "script.google.com" in x["url"] and x["method"] == "POST" and x.get("ok"))
        _, fil_ex, _ = collect_errors()
        rec("Filament Tracker (?sandbox) authenticated mocked POST save",
            fil.get("hasAddBtn") and fil.get("modalOpened") and fil.get("renderedInPage") and after_fil > before_fil and not fil_ex,
            {**fil, "intercepted_ok_posts": after_fil - before_fil, "exceptions": fil_ex})

        # 12. Charging Site Guide slide nav
        navigate(base_url + "/charging-site-guide.html", 1440, 900, False, wait=0.5)
        sl = cdp.eval("""(() => {
            const before = document.getElementById('slide-counter')?.textContent;
            const btns = document.querySelectorAll('nav button');
            if (btns.length) btns[btns.length - 1].click();
            const after = document.getElementById('slide-counter')?.textContent;
            return { before, after };
        })()""")
        rec("Charging Site Guide slide nav", sl["before"] and sl["after"] and sl["before"] != sl["after"], sl)

        # 13. Production data isolation verification (POST-only sync, zero GETs to script.google.com, zero live leaks)
        sg_hits = [x for x in cdp.intercepted if "script.google.com" in x["url"]]
        sg_gets = [x for x in sg_hits if x["method"] != "POST"]
        gc_hits = [x for x in cdp.intercepted if "goatcounter" in x["url"] or "gc.zgo.at" in x["url"]]
        rec("Production isolation (POST-only sync, script.google.com & GoatCounter blocked)",
            len(sg_hits) >= 2 and len(sg_gets) == 0 and len(gc_hits) >= 1 and len(cdp.live_prod_leaks) == 0,
            {"script_google_posts": len(sg_hits), "non_post_sync_calls": len(sg_gets), "goatcounter_intercepted": len(gc_hits), "live_prod_leaks": cdp.live_prod_leaks})

    finally:
        close_chrome_cdp(proc, cdp, profile_dir)
        server.shutdown()

    return matrix_results, interactions, shots


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--static-only", action="store_true", help="Run only static YAML/HTML/link checks")
    ap.add_argument("--screenshots", default=None, help="Directory to save verification & failure screenshots")
    ap.add_argument("--report", default=None, help="Optional JSON report output path")
    args = ap.parse_args()

    static_res = run_static_checks()
    matrix_res, inter_res, shots = [], [], []
    if not args.static_only:
        matrix_res, inter_res, shots = run_browser_checks(args.screenshots)

    by_combo = {}
    for row in matrix_res:
        c = row["combo"]
        by_combo.setdefault(c, {"passed": 0, "total": 0})
        by_combo[c]["total"] += 1
        if row["ok"]:
            by_combo[c]["passed"] += 1

    summary = {
        "static_passed": sum(1 for x in static_res if x["ok"]),
        "static_total": len(static_res),
        "matrix_passed": sum(1 for x in matrix_res if x["ok"]),
        "matrix_total": len(matrix_res),
        "matrix_by_combo": by_combo,
        "interactions_passed": sum(1 for x in inter_res if x["ok"]),
        "interactions_total": len(inter_res),
        "screenshots": shots,
    }
    print("\n=== Summary ===")
    print(json.dumps(summary, indent=2))

    if args.report:
        os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
        with open(args.report, "w") as f:
            json.dump({"summary": summary, "static": static_res, "matrix": matrix_res, "interactions": inter_res}, f, indent=2)

    all_ok = (
        summary["static_total"] > 0
        and summary["static_passed"] == summary["static_total"]
        and (args.static_only or (summary["matrix_total"] > 0 and summary["interactions_total"] > 0))
        and summary["matrix_passed"] == summary["matrix_total"]
        and summary["interactions_passed"] == summary["interactions_total"]
    )
    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
