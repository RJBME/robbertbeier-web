#!/usr/bin/env python3
"""
scripts/qa_webkit.py — Playwright WebKit cross-browser QA suite for robbertbeier-web.

Tests Safari's WebKit engine across:
  - Desktop Light (1440x900, 24 routes)
  - iPhone Light emulation (390x844, 3x DPR, touch, iOS Safari UA, 24 routes)
  - Desktop Dark (1440x900, 11 themed routes)
  - iPhone Dark emulation (390x844, 11 themed routes)
  - iPad Light emulation (820x1180, 2x DPR, touch, 16 key routes)
  - iPad Dark emulation (820x1180, 11 themed routes)
  - Genuine Playwright user interactions (locator clicks, real keyboard presses,
    iPhone touch taps), explicit WebGL/MapLibre vector-tile assertion,
    empty-filter & focused-section views, mocked form submissions, @media print,
    app-level safe-area/theme CSS checks, and PWA manifest/icon/sw.js validation
  - Strict production data isolation (service_workers="block" + context.route()
    with X-QA-Mocked: 1 verification)

Usage:
  .venv-qa/bin/python scripts/qa_webkit.py [--screenshots DIR] [--report FILE]
"""
import argparse
import json
import os
import re
import sys
import threading

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qa_common import (  # noqa: E402
    AUDIT_JS,
    BLOCKED_PROD_HOSTS,
    IPAD_ROUTES,
    ROUTES,
    SYNTHETIC_QA_KEY,
    THEMED_ROUTES,
    QuietHandler,
    ThreadedServer,
    find_free_port,
    get_dynamic_expectations,
    make_v2_mock_response,
    redact_url,
)

from playwright.sync_api import sync_playwright  # noqa: E402

IPHONE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
)
IPAD_UA = (
    "Mozilla/5.0 (iPad; CPU OS 18_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
)


def run_webkit_suite(screenshot_dir=None, report_path=None):
    exp = get_dynamic_expectations()
    http_port = find_free_port()
    server = ThreadedServer(("127.0.0.1", http_port), QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{http_port}"

    intercepted = []
    live_prod_leaks = []
    matrix_results = []
    interactions = []
    safari_checks = []
    shots = []

    def install_isolation(context):
        def handle_sync(route):
            req = route.request
            resp_obj = make_v2_mock_response(req.method, req.post_data or "")
            intercepted.append({"method": req.method, "url": redact_url(req.url), "host": "script.google.com", "ok": bool(resp_obj.get("ok")), "error": resp_obj.get("error", "")})
            route.fulfill(
                status=200,
                content_type="application/json",
                headers={"Access-Control-Allow-Origin": "*", "X-QA-Mocked": "1"},
                body=json.dumps(resp_obj),
            )

        def handle_gc(route):
            req = route.request
            intercepted.append({"method": req.method, "url": redact_url(req.url), "host": "goatcounter", "ok": True})
            route.fulfill(
                status=200,
                content_type="application/javascript",
                headers={"X-QA-Mocked": "1"},
                body="/* goatcounter blocked during QA */",
            )

        context.route(re.compile(r"script\.google(?:usercontent)?\.com"), handle_sync)
        context.route(re.compile(r"goatcounter\.com"), handle_gc)
        context.route(re.compile(r"gc\.zgo\.at"), handle_gc)

    def attach_monitors(page, ce, ex, ln):
        def on_console(msg):
            if msg.type == "error":
                ce.append(msg.text[:240])

        def on_pageerror(err):
            ex.append(str(err)[:240])

        def on_response(resp):
            u = resp.url
            if any(h in u for h in BLOCKED_PROD_HOSTS):
                mocked = resp.headers.get("x-qa-mocked") == "1"
                try:
                    addr = resp.server_addr()
                except Exception:
                    addr = None
                if not mocked or (addr and addr.get("ipAddress") not in (None, "", "127.0.0.1", "::1")):
                    live_prod_leaks.append({"url": redact_url(u), "mocked": mocked, "ip": addr})
            if resp.status >= 400 and u.startswith(base_url):
                ln.append(f"HTTP {resp.status} {u.replace(base_url, '')}")

        def on_reqfailed(req):
            if req.url.startswith(base_url):
                failure = req.failure or ""
                if "cancelled" not in failure.lower() and "aborted" not in failure.lower():
                    ln.append(f"FAIL {failure} {req.url.replace(base_url, '')}")

        page.on("console", on_console)
        page.on("pageerror", on_pageerror)
        page.on("response", on_response)
        page.on("requestfailed", on_reqfailed)

    try:
        with sync_playwright() as p:
            browser = p.webkit.launch(headless=True)
            wk_ver = browser.version
            print(f"Using Playwright WebKit: {wk_ver}")
            print(f"Dynamic expectations: {exp}")

            def make_context(width, height, mobile=False, touch=False, dpr=1, ua=None, theme="light", persist_init_theme=True):
                kwargs = {
                    "viewport": {"width": width, "height": height},
                    "device_scale_factor": dpr,
                    "is_mobile": mobile,
                    "has_touch": touch,
                    "color_scheme": theme,
                    # Block Service Workers so /sw.js cannot bypass Playwright WebKit context.route() isolation
                    "service_workers": "block",
                }
                if ua:
                    kwargs["user_agent"] = ua
                ctx = browser.new_context(**kwargs)
                install_isolation(ctx)
                if persist_init_theme:
                    ctx.add_init_script(f"try{{localStorage.setItem('theme','{theme}');}}catch(e){{}}")
                return ctx

            def sweep_combo(label, routes, width, height, mobile=False, touch=False, dpr=1, ua=None, theme="light"):
                print(f"\n=== WebKit Sweep: {label} ({len(routes)} routes) ===")
                ctx = make_context(width, height, mobile=mobile, touch=touch, dpr=dpr, ua=ua, theme=theme)
                try:
                    for route in routes:
                        ce, ex, ln = [], [], []
                        page = ctx.new_page()
                        attach_monitors(page, ce, ex, ln)
                        page.goto(base_url + route, wait_until="load", timeout=20000)
                        wait_ms = 1100 if ("analytics" in route or "lookback" in route) else 450
                        page.wait_for_timeout(wait_ms)
                        m = page.evaluate(AUDIT_JS)
                        zoomed_out = mobile and m["innerW"] > width + 2
                        theme_ok = (theme != "dark") or (m["theme"] == "dark")
                        ok = not (ce or ex or ln or m["brokenImgs"] or m["overflowPx"] > 2 or zoomed_out or m["clipped"] or m["a11yIssues"] or not theme_ok)
                        matrix_results.append({
                            "engine": f"playwright_webkit_{wk_ver}",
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
                            os.makedirs(screenshot_dir, exist_ok=True)
                            slug = re.sub(r"[^a-zA-Z0-9]+", "_", f"fail_webkit_{label}_{route}").strip("_")
                            sp = os.path.join(screenshot_dir, slug + ".png")
                            page.screenshot(path=sp)
                            shots.append(sp)
                        page.close()
                finally:
                    ctx.close()

            # ── Full WebKit Matrix (Desktop + iPhone + iPad × Light + Dark) ──
            sweep_combo("desktop_light", ROUTES, 1440, 900, mobile=False, touch=False, dpr=1, theme="light")
            sweep_combo("iphone_light", ROUTES, 390, 844, mobile=True, touch=True, dpr=3, ua=IPHONE_UA, theme="light")
            sweep_combo("desktop_dark", THEMED_ROUTES, 1440, 900, mobile=False, touch=False, dpr=1, theme="dark")
            sweep_combo("iphone_dark", THEMED_ROUTES, 390, 844, mobile=True, touch=True, dpr=3, ua=IPHONE_UA, theme="dark")
            sweep_combo("ipad_light", IPAD_ROUTES, 820, 1180, mobile=True, touch=True, dpr=2, ua=IPAD_UA, theme="light")
            sweep_combo("ipad_dark", THEMED_ROUTES, 820, 1180, mobile=True, touch=True, dpr=2, ua=IPAD_UA, theme="dark")

            def rec(bucket, name, ok, detail="", page_for_shot=None):
                bucket.append({"name": name, "ok": bool(ok), "detail": str(detail)})
                print(f"  [{'PASS' if ok else 'FAIL'}] {name}: {detail}")
                if not ok and screenshot_dir and page_for_shot is not None:
                    os.makedirs(screenshot_dir, exist_ok=True)
                    slug = re.sub(r"[^a-zA-Z0-9]+", "_", f"fail_webkit_flow_{name}").strip("_")
                    sp = os.path.join(screenshot_dir, slug + ".png")
                    try:
                        page_for_shot.screenshot(path=sp)
                        shots.append(sp)
                    except Exception:
                        pass

            print("\n=== WebKit Interactive, Real Keyboard, Edge-State & Mocked Form Flows ===")
            ctx = make_context(1440, 900, mobile=False, touch=False, dpr=1, theme="light", persist_init_theme=False)
            page = ctx.new_page()
            ce, ex, ln = [], [], []
            attach_monitors(page, ce, ex, ln)

            # 1. Nav dropdown + localStorage theme persistence across reload
            page.goto(base_url + "/", wait_until="load")
            page.evaluate("localStorage.setItem('theme', 'light')")
            page.reload(wait_until="load")
            page.wait_for_timeout(300)
            page.locator("#learning-dropdown .nav-dropdown-trigger").click()
            dd_open = page.eval_on_selector("#learning-dropdown", "el => el.classList.contains('open')")
            page.mouse.click(5, 5)
            dd_closed = not page.eval_on_selector("#learning-dropdown", "el => el.classList.contains('open')")
            page.locator("#theme-toggle").click()
            page.reload(wait_until="load")
            page.wait_for_timeout(300)
            persisted_dark = page.evaluate("document.documentElement.getAttribute('data-theme') === 'dark' && localStorage.getItem('theme') === 'dark'")
            page.locator("#theme-toggle").click()
            rec(interactions, "Nav dropdown & localStorage theme persistence across reload",
                dd_open and dd_closed and persisted_dark,
                {"dd_open": dd_open, "dd_closed": dd_closed, "persisted_dark": persisted_dark}, page)

            # 2. Charging Analytics: genuine clicks, real keyboard Enter/Space, charts & explicit WebGL vector map assertion
            ce.clear(); ex.clear(); ln.clear()
            page.goto(base_url + "/charging-analytics/", wait_until="load")
            page.wait_for_timeout(1300)
            if screenshot_dir:
                os.makedirs(screenshot_dir, exist_ok=True)
                sp = os.path.join(screenshot_dir, "webkit_charging_analytics_light_desktop.png")
                page.screenshot(path=sp); shots.append(sp)

            # Real keyboard Enter/Space on #records
            page.locator("#records").focus()
            page.keyboard.press("Enter")
            kb_collapsed = page.evaluate("document.getElementById('records').classList.contains('collapsed') && document.getElementById('records').getAttribute('aria-expanded') === 'false'")
            page.keyboard.press("Space")
            kb_expanded = page.evaluate("!document.getElementById('records').classList.contains('collapsed') && document.getElementById('records').getAttribute('aria-expanded') === 'true'")

            # Genuine locator clicks on location/provider view buttons
            page.locator('#locViewBtns button[data-view="provider"]').click()
            prov_rows = page.locator("#locationStatsBody tr").count()
            page.locator('#locViewBtns button[data-view="location"]').click()
            loc_rows = page.locator("#locationStatsBody tr").count()

            ca_info = page.evaluate("""async () => {
                const expectedNavDots = document.querySelectorAll('.section-header[id]').length;
                const navDots = document.querySelectorAll('.section-nav a[style*="--sec-color"]').length;
                const gaAdjDisc = document.getElementById('gaAdjDiscount')?.textContent;
                const gaScenCount = document.querySelectorAll('.ga-scenario .ga-stat').length;
                const chartCanvases = Array.from(document.querySelectorAll('.chart-wrap canvas'));
                const nonZeroCharts = chartCanvases.filter(c => c.getBoundingClientRect().width > 0 && c.getBoundingClientRect().height > 0).length;
                const slider = document.getElementById('gasPriceSlider');
                slider.value = '5.00';
                slider.dispatchEvent(new Event('input', { bubbles: true }));
                await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                const sliderLbl = document.getElementById('gasPriceLabel').textContent;
                const mapVisible = getComputedStyle(document.getElementById('chargingMap')).display !== 'none';
                const mapMarkers = document.querySelectorAll('#chargingMap .ev-map-icon').length;
                const usingVector = !!document.querySelector('#chargingMap .leaflet-gl-layer');
                const usingRaster = !!document.querySelector('#chargingMap .leaflet-tile-pane img');
                return {
                    expectedNavDots, navDots, gaAdjDisc, gaScenCount,
                    totalCharts: chartCanvases.length, nonZeroCharts, sliderLbl,
                    mapVisible, mapMarkers, usingVector, usingRaster
                };
            }""")
            rec(interactions, "Charging Analytics controls, real keyboard, charts & WebGL vector map", (
                ca_info["navDots"] == ca_info["expectedNavDots"] and ca_info["expectedNavDots"] > 0
                and ca_info["gaScenCount"] == 8 and ca_info["gaAdjDisc"] not in (None, "", "—")
                and ca_info["nonZeroCharts"] == ca_info["totalCharts"] and ca_info["totalCharts"] > 0
                and kb_collapsed and kb_expanded and ca_info["sliderLbl"] == "$5.00"
                and loc_rows > prov_rows > 0
                and ca_info["mapVisible"] and ca_info["mapMarkers"] == exp["geocoded_active_locations"]
                and ca_info["usingVector"] and not ca_info["usingRaster"]
                and not ex
            ), {**ca_info, "expectedMarkers": exp["geocoded_active_locations"], "kbCollapsed": kb_collapsed, "kbExpanded": kb_expanded, "provRows": prov_rows, "locRows": loc_rows, "exceptions": list(ex)}, page)

            # 3. Sticky bar + backdrop-filter + genuine click DCFC sync
            page.evaluate("window.scrollTo(0, 1400); window.dispatchEvent(new Event('scroll'));")
            page.wait_for_timeout(300)
            page.locator("#stickyDcfcBtn").click()
            dcfc_on = page.evaluate("document.getElementById('stickyDcfcBtn').classList.contains('active') && document.getElementById('dcfcOnlyToggle').checked")
            page.locator("#stickyDcfcBtn").click()
            dcfc_off = page.evaluate("!document.getElementById('stickyDcfcBtn').classList.contains('active') && !document.getElementById('dcfcOnlyToggle').checked")
            st = page.evaluate("""() => {
                const sb = document.getElementById('vehicleFilterSticky');
                const cs = getComputedStyle(sb);
                return { visible: sb.classList.contains('visible'), height: sb.offsetHeight, backdropFilter: cs.backdropFilter || cs.webkitBackdropFilter || '' };
            }""")
            if screenshot_dir:
                sp = os.path.join(screenshot_dir, "webkit_charging_analytics_sticky.png")
                page.screenshot(path=sp); shots.append(sp)
            rec(interactions, "Sticky bar, backdrop-filter & DCFC sync",
                st["visible"] and st["height"] > 40 and "blur" in st["backdropFilter"] and dcfc_on and dcfc_off,
                {**st, "dcfcOn": dcfc_on, "dcfcOff": dcfc_off}, page)

            # 4. Date inputs (dynamic sub-range + empty-filter state + genuine click recovery)
            page.evaluate("window.scrollTo(0, 0)")
            page.fill("#drFrom", "2026-06-01")
            page.fill("#drTo", "2026-08-31")
            page.wait_for_timeout(350)
            filtered_sessions = page.evaluate("if (typeof finishCounts === 'function') finishCounts(); parseInt(document.getElementById('kpi-sessions').textContent, 10)")
            # Set #drTo first so filling a future #drFrom does not trigger the reverse-range auto-swap (from > to)
            page.fill("#drTo", "2099-01-02")
            page.fill("#drFrom", "2099-01-01")
            page.wait_for_timeout(300)
            empty_state = page.evaluate("""() => ({
                noSess: document.querySelector('.analytics-container').classList.contains('no-sessions'),
                printDisabled: document.getElementById('printFab').disabled,
                toolbarVisible: getComputedStyle(document.getElementById('filterToolbar')).display !== 'none',
            })""")
            page.locator('.filter-toolbar .dr-preset[data-preset="all"]').click()
            page.wait_for_timeout(350)
            recovered = page.evaluate("!document.querySelector('.analytics-container').classList.contains('no-sessions')")
            rec(interactions, "WebKit <input type=date> filtering & empty-filter recovery",
                0 < filtered_sessions < exp["charging_sessions"]
                and empty_state["noSess"] and empty_state["printDisabled"] and empty_state["toolbarVisible"] and recovered,
                {"filteredSessions": filtered_sessions, "totalSessions": exp["charging_sessions"], **empty_state, "recovered": recovered}, page)

            # 5. Safari-specific: @media print layout hides UI chrome & keeps KPIs/charts
            page.emulate_media(media="print")
            page.wait_for_timeout(200)
            pr_css = page.evaluate("""() => {
                const hiddenIds = ['chargingPageNav', 'filterToolbar', 'vehicleFilterSticky', 'printFab'];
                const allHidden = hiddenIds.every(id => {
                    const el = document.getElementById(id);
                    return !el || getComputedStyle(el).display === 'none';
                });
                const kpiVisible = getComputedStyle(document.querySelector('.kpi-strip')).display !== 'none';
                const cardVisible = getComputedStyle(document.querySelector('.chart-card')).display !== 'none';
                return { allHidden, kpiVisible, cardVisible };
            }""")
            page.emulate_media(media="screen")
            rec(safari_checks, "WebKit @media print hides UI chrome & keeps KPIs/charts", all(pr_css.values()), pr_css, page)

            # 6. Safari-specific: App-level safe-area markup (#di-shield, viewport-fit=cover) & real Light/Dark CSS theme tokens
            light_bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
            page.locator("#theme-toggle").click()
            page.wait_for_timeout(350)
            dark_bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
            if screenshot_dir:
                sp = os.path.join(screenshot_dir, "webkit_charging_analytics_dark_desktop.png")
                page.screenshot(path=sp); shots.append(sp)
            app_css = page.evaluate("""() => {
                const vp = document.querySelector('meta[name="viewport"]')?.getAttribute('content') || '';
                const shield = document.getElementById('di-shield');
                const shieldFixed = shield ? getComputedStyle(shield).position === 'fixed' : false;
                return { hasCover: vp.includes('viewport-fit=cover'), hasShield: !!shield, shieldFixed };
            }""")
            page.locator("#theme-toggle").click()
            rec(safari_checks, "App safe-area setup (viewport-fit=cover, fixed #di-shield) & Light/Dark computed styles",
                all(app_css.values()) and light_bg != dark_bg,
                {**app_css, "lightBg": light_bg, "darkBg": dark_bg}, page)

            # 7. Focused-section mode
            page.goto(base_url + "/charging-analytics/?section=records", wait_until="load")
            page.wait_for_timeout(900)
            foc = page.evaluate("""() => ({
                isFocus: document.body.classList.contains('section-focus'),
                bannerVis: getComputedStyle(document.querySelector('.focus-banner')).display !== 'none',
                recVis: getComputedStyle(document.getElementById('records')).display !== 'none',
                monHidden: getComputedStyle(document.getElementById('monthly')).display === 'none',
                toolbarVis: getComputedStyle(document.getElementById('filterToolbar')).display !== 'none',
            })""")
            rec(interactions, "Focused-section mode (?section=records)", all(foc.values()), foc, page)

            # 8. Charging History search (dynamic session count)
            page.goto(base_url + "/charging-history/", wait_until="load")
            page.wait_for_timeout(600)
            ch_before = page.evaluate("Array.from(document.querySelectorAll('table tbody tr')).filter(r => r.style.display !== 'none').length")
            page.locator('input[type="search"], input[type="text"], #searchInput').first.fill("Tesla")
            ch_after = page.evaluate("Array.from(document.querySelectorAll('table tbody tr')).filter(r => r.style.display !== 'none').length")
            rec(interactions, "Charging History search filter",
                ch_before == exp["charging_sessions"] and 0 < ch_after < ch_before,
                {"before": ch_before, "after": ch_after, "expectedBefore": exp["charging_sessions"]}, page)

            # 9. Fuel Analytics filter pills (genuine click + dynamic vehicle count)
            page.goto(base_url + "/fuel-analytics/", wait_until="load")
            page.wait_for_timeout(800)
            pills_loc = page.locator("#fuelVFilter .vf-pill")
            pill_count = pills_loc.count()
            if pill_count > 1:
                pills_loc.nth(1).click()
            fa_canvases = page.locator("canvas").count()
            fa_active = page.locator("#fuelVFilter .vf-pill.active").count()
            expected_fuel_pills = exp["fuel_vehicles"] + 1
            rec(interactions, "Fuel Analytics vehicle filter pills",
                pill_count == expected_fuel_pills and fa_canvases >= 6 and fa_active == 1,
                {"pills": pill_count, "expectedPills": expected_fuel_pills, "canvases": fa_canvases, "active": fa_active}, page)

            # 10. SOS Practice Test quiz flow (genuine clicks)
            page.goto(base_url + "/practice.html", wait_until="load")
            page.wait_for_timeout(600)
            short_btn = page.locator("#splash-screen button", has_text=re.compile("Short", re.I)).first
            short_btn.click()
            page.locator(".option").first.click()
            pr_answered = page.locator(".option.correct, .option.wrong").count()
            pr_exp_vis = page.locator(".explanation-box").is_visible()
            rec(interactions, "SOS Practice Test quiz flow", pr_answered >= 1 and pr_exp_vis,
                {"answered": pr_answered, "expVisible": pr_exp_vis}, page)

            # 11. Driving Log: locked local-only save (0 POSTs) -> real modal unlock -> synced POST -> lock + Escape nav
            page.goto(base_url + "/driving-log.html", wait_until="load")
            page.evaluate("SyncAuth.lock(); localStorage.removeItem('drivingLogEntries');")
            page.reload(wait_until="load")
            page.wait_for_timeout(450)
            before_locked = sum(1 for x in intercepted if x["host"] == "script.google.com")
            page.locator(".sn-bar button").first.click()
            sn_open = page.locator(".sn-panel.open").count() > 0
            page.keyboard.press("Escape")
            sn_closed = page.locator(".sn-panel.open").count() == 0
            page.fill("#date", "2026-12-12")
            page.fill("#minutes", "35")
            page.fill("#miles", "18.5")
            page.locator("#submit-btn").click()
            page.wait_for_timeout(350)
            dl_saved = page.evaluate("(localStorage.getItem('drivingLogEntries') || '').includes('18.5')")
            locked_zero_net = (sum(1 for x in intercepted if x["host"] == "script.google.com") == before_locked)

            # Unlock via genuine modal interaction with synthetic QA passcode -> reconciles & syncs via POST
            before_dl = sum(1 for x in intercepted if x["host"] == "script.google.com" and x["method"] == "POST" and x.get("ok"))
            page.goto(base_url + "/driving-log.html", wait_until="load")
            page.wait_for_timeout(400)
            page.locator("#sync-unlock").click()
            page.locator("#sa-input").fill(SYNTHETIC_QA_KEY)
            page.locator("#sa-submit").click()
            page.wait_for_timeout(600)
            dl_synced_ui = "Synced" in (page.text_content("#sync-status") or "")
            after_dl = sum(1 for x in intercepted if x["host"] == "script.google.com" and x["method"] == "POST" and x.get("ok"))
            page.locator("#sync-lock").click()
            dl_locked_after = page.evaluate("!SyncAuth.hasKey()")
            rec(interactions, "Driving Log auth states (locked/modal-unlock/POST/lock) & real Escape nav",
                sn_open and sn_closed and dl_saved and locked_zero_net and dl_synced_ui and after_dl > before_dl and dl_locked_after,
                {"snOpen": sn_open, "snClosedEsc": sn_closed, "savedLocked": dl_saved, "lockedZeroNet": locked_zero_net, "syncedUi": dl_synced_ui, "okPosts": after_dl - before_dl, "lockedAfter": dl_locked_after}, page)

            # 12. Filament Tracker (?sandbox) authenticated mocked POST save
            page.goto(base_url + "/filament.html?sandbox", wait_until="load")
            page.wait_for_timeout(500)
            page.evaluate(f"SyncAuth.setKey('{SYNTHETIC_QA_KEY}', true);")
            before_fil = sum(1 for x in intercepted if x["host"] == "script.google.com" and x["method"] == "POST" and x.get("ok"))
            page.locator("#add-fil").click()
            page.locator("#f-name").fill("QA WebKit Cobalt")
            page.locator("#f-save").click()
            page.wait_for_timeout(450)
            fil_saved = page.evaluate("document.body.innerText.includes('QA WebKit Cobalt')")
            page.evaluate("SyncAuth.lock();")
            after_fil = sum(1 for x in intercepted if x["host"] == "script.google.com" and x["method"] == "POST" and x.get("ok"))
            rec(interactions, "Filament Tracker (?sandbox) authenticated mocked POST save",
                fil_saved and after_fil > before_fil,
                {"renderedInPage": fil_saved, "intercepted_ok_posts": after_fil - before_fil}, page)

            # 13. Charging Site Guide slide nav (genuine click)
            page.goto(base_url + "/charging-site-guide.html", wait_until="load")
            page.wait_for_timeout(400)
            before_sl = page.text_content("#slide-counter")
            page.locator("nav button").last.click()
            after_sl = page.text_content("#slide-counter")
            rec(interactions, "Charging Site Guide slide nav", before_sl != after_sl, {"before": before_sl, "after": after_sl}, page)

            # 14. Safari-specific: PWA manifest JSON, icon PNG responses & sw.js valid JS syntax
            manifest_resp = page.request.get(base_url + "/manifest.json")
            manifest = manifest_resp.json()
            icon_checks = []
            for ic in manifest.get("icons", []):
                ir = page.request.get(base_url + ic["src"])
                icon_checks.append((ir.status, ir.headers.get("content-type", "")))
            sw_resp = page.request.get(base_url + "/sw.js")
            sw_text = sw_resp.text()
            # Parse sw.js as real JavaScript inside WebKit to catch syntax errors (strictly falsifiable)
            sw_syntax_ok = page.evaluate("""(code) => {
                try { new Function(code); return true; } catch (e) { return false; }
            }""", sw_text)
            pwa_ok = (
                manifest_resp.status == 200
                and manifest.get("start_url") == "/charging/"
                and len(icon_checks) >= 2
                and all(st_code == 200 and "image/" in ct for st_code, ct in icon_checks)
                and sw_resp.status == 200
                and sw_syntax_ok
            )
            rec(safari_checks, "PWA manifest, icon assets & sw.js JS syntax validity",
                pwa_ok,
                {"manifest_status": manifest_resp.status, "icons": icon_checks, "sw_status": sw_resp.status, "sw_syntax_ok": sw_syntax_ok})

            ctx.close()

            # ── iPhone Touch Interactions & Screenshots ──
            print("\n=== WebKit iPhone Touch & iPad Layout Verification ===")
            ictx = make_context(390, 844, mobile=True, touch=True, dpr=3, ua=IPHONE_UA, theme="light")
            ipage = ictx.new_page()
            ice, iex, iln = [], [], []
            attach_monitors(ipage, ice, iex, iln)

            ipage.goto(base_url + "/", wait_until="load")
            ipage.wait_for_timeout(300)
            ipage.locator("#hamburger").tap()
            drawer_open = ipage.evaluate("document.getElementById('mobile-menu').classList.contains('open')")
            ipage.locator("#mobile-menu-close").tap()
            drawer_closed = ipage.evaluate("!document.getElementById('mobile-menu').classList.contains('open')")
            rec(safari_checks, "iPhone touch tap mobile navigation drawer", drawer_open and drawer_closed and not iex,
                {"drawer_open": drawer_open, "drawer_closed": drawer_closed, "exceptions": iex}, ipage)

            ipage.goto(base_url + "/charging-analytics/", wait_until="load")
            ipage.wait_for_timeout(1200)
            if screenshot_dir:
                sp = os.path.join(screenshot_dir, "webkit_charging_analytics_iphone.png")
                ipage.screenshot(path=sp); shots.append(sp)
            ipage.locator("#records").tap()
            tap_collapsed = ipage.evaluate("document.getElementById('records').classList.contains('collapsed')")
            ipage.locator("#records").tap()
            tap_expanded = ipage.evaluate("!document.getElementById('records').classList.contains('collapsed')")
            vf_pills = ipage.locator("#vehicleFilterBtns .vf-btn")
            if vf_pills.count() > 1:
                vf_pills.nth(1).tap()
                ipage.wait_for_timeout(450)
                vf_active = ipage.evaluate("document.querySelectorAll('#vehicleFilterBtns .vf-btn.active').length === 1 && !document.querySelector('#vehicleFilterBtns .vf-btn[data-vehicle=\"all\"]').classList.contains('active')")
                vf_pills.nth(0).tap()
                ipage.wait_for_timeout(400)
            else:
                vf_active = True
            ipage.locator("#chartMonthlyKwh").scroll_into_view_if_needed()
            ipage.locator("#chartMonthlyKwh").tap()
            ipage.wait_for_timeout(150)
            rec(safari_checks, "iPhone touch taps (section fold, vehicle filter, Chart.js canvas)",
                tap_collapsed and tap_expanded and vf_active and not iex,
                {"tap_collapsed": tap_collapsed, "tap_expanded": tap_expanded, "vf_active": vf_active, "exceptions": iex}, ipage)

            if screenshot_dir:
                ipage.goto(base_url + "/blog-post-guide.html", wait_until="load")
                ipage.wait_for_timeout(500)
                ipage.evaluate("document.getElementById('upload').scrollIntoView({behavior:'instant'})")
                ipage.wait_for_timeout(200)
                sp = os.path.join(screenshot_dir, "webkit_blog_post_guide_iphone.png")
                ipage.screenshot(path=sp); shots.append(sp)
            ictx.close()

            if screenshot_dir:
                pctx = make_context(820, 1180, mobile=True, touch=True, dpr=2, ua=IPAD_UA, theme="light")
                ppage = pctx.new_page()
                ppage.goto(base_url + "/charging-analytics/", wait_until="load")
                ppage.wait_for_timeout(1200)
                sp = os.path.join(screenshot_dir, "webkit_charging_analytics_ipad.png")
                ppage.screenshot(path=sp); shots.append(sp)
                pctx.close()

            # Production data isolation check (POST-only sync, zero non-POST sync calls, zero live leaks)
            sg_hits = [x for x in intercepted if x["host"] == "script.google.com"]
            sg_non_post = [x for x in sg_hits if x["method"] != "POST"]
            gc_hits = [x for x in intercepted if x["host"] == "goatcounter"]
            rec(interactions, "WebKit production isolation (POST-only sync, script.google.com & GoatCounter blocked)",
                len(sg_hits) >= 2 and len(sg_non_post) == 0 and len(gc_hits) >= 1 and len(live_prod_leaks) == 0,
                {"script_google_posts": len(sg_hits), "non_post_sync_calls": len(sg_non_post), "goatcounter_intercepted": len(gc_hits), "live_prod_leaks": live_prod_leaks})

            browser.close()
    finally:
        server.shutdown()

    by_combo = {}
    for row in matrix_results:
        c = row["combo"]
        by_combo.setdefault(c, {"passed": 0, "total": 0})
        by_combo[c]["total"] += 1
        if row["ok"]:
            by_combo[c]["passed"] += 1

    summary = {
        "engine": f"playwright_webkit_{wk_ver}",
        "matrix_passed": sum(1 for x in matrix_results if x["ok"]),
        "matrix_total": len(matrix_results),
        "matrix_by_combo": by_combo,
        "interactions_passed": sum(1 for x in interactions if x["ok"]),
        "interactions_total": len(interactions),
        "safari_specific_passed": sum(1 for x in safari_checks if x["ok"]),
        "safari_specific_total": len(safari_checks),
        "screenshots": shots,
    }
    print("\n=== WebKit Summary ===")
    print(json.dumps(summary, indent=2))

    if report_path:
        os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
        with open(report_path, "w") as f:
            json.dump({
                "summary": summary,
                "matrix": matrix_results,
                "interactions": interactions,
                "safari_specific": safari_checks,
            }, f, indent=2)

    all_ok = (
        summary["matrix_total"] > 0
        and summary["interactions_total"] > 0
        and summary["safari_specific_total"] > 0
        and summary["matrix_passed"] == summary["matrix_total"]
        and summary["interactions_passed"] == summary["interactions_total"]
        and summary["safari_specific_passed"] == summary["safari_specific_total"]
    )
    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--screenshots", default=None, help="Directory to save comparison & failure screenshots")
    ap.add_argument("--report", default=None, help="Optional JSON report output path")
    args = ap.parse_args()
    run_webkit_suite(args.screenshots, args.report)
