#!/usr/bin/env python3
"""
scripts/test_math.py — EV Charging & Fuel Economy Mathematical Verification Suite.

Organized into two clearly separated categories:
  Part A — Independent Correctness Tests (hand-calculated expected values run
           directly against the actual production JS functions: enrichSession,
           getStepRate, getGasSavingsObj, getEgridFactor, renderAll,
           window.FUEL.computeSpans, and window.FUEL.aggregate):
    1. Home charging wall-loss multiplier (checked against _data/rates.yml,
       not production's own constant) across synthetic fixtures & all real Home sessions
    2. Public DCFC no-uplift, real efficiency, gas savings & CO2 on synthetic fixtures
    3. Historical electricity & gasoline step-rate boundary lookups
    4. CO2 eGRID factors (MI RFCM, WI MROE) & solar 0-emission overrides
    5. Membership fee amortization conservation (sum == active pass fees)
    6. Genuine EV empty-dataset rendering & rate-helper null/empty safety
    7. Fuel economy production computeSpans() + aggregate() on raw synthetic fill-ups
       (full-to-full MPG, partial accumulation, missed fill-up reset, outlier guard)
    8. Fuel empty-dataset & zero/invalid-input safety (no NaN/Infinity)

  Part B — Cross-Page & Regression Consistency Checks (detect drift across pages
           or unexpected regressions vs. a Python reference mirror of the rules):
    1. Charging Dashboard (Liquid) vs. Charging Analytics (JS)
    2. Look Back (2025 Mach-E GT) vs. Charging Analytics (JS)
    3. Charging Analytics (JS) vs. Python reference mirror
    4. Fuel Engine (JS) vs. Python reference mirror

Usage:
  python3 scripts/test_math.py [--report FILE]
"""
import argparse
import glob
import json
import os
import re
import sys
import threading
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import yaml
except ImportError:
    print("ERROR: PyYAML is required (`pip install pyyaml==6.0.4`).", file=sys.stderr)
    sys.exit(1)

from qa_common import (  # noqa: E402
    REPO_ROOT,
    SITE_DIR,
    QuietHandler,
    ThreadedServer,
    close_chrome_cdp,
    find_free_port,
    launch_chrome_cdp,
)

EPA_KG_CO2_PER_GAL = 8.887
LB_TO_KG = 0.4536
EGRID_SUBREGIONS = {
    "RFCM": 970.6,
    "MROE": 1397.3,
    "MROW": 920.1,
    "RFCW": 911.4,
    "RFCE": 596.9,
}
STATE_SUBREGION = {
    "MI": "RFCM", "WI": "MROE", "MN": "MROW", "IL": "RFCW",
    "OH": "RFCW", "IN": "RFCW", "PA": "RFCE", "NY": "RFCE",
}


def load_yaml_file(rel_path):
    with open(os.path.join(REPO_ROOT, rel_path), encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_collection(folder):
    rows = []
    for path in sorted(glob.glob(os.path.join(REPO_ROOT, folder, "*.md"))):
        txt = open(path, encoding="utf-8", errors="ignore").read()
        if not txt.startswith("---"):
            continue
        fm = yaml.safe_load(txt.split("---", 2)[1])
        if isinstance(fm, dict):
            rows.append(fm)
    return rows


def norm_date(val):
    if val is None:
        return ""
    s = str(val).strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    return m.group(1) if m else s[:10]


def ref_step_lookup(rows, target_date, key, default):
    chosen = default
    for row in rows or []:
        if norm_date(row.get("date")) <= target_date:
            if row.get(key) is not None:
                chosen = row[key]
    return chosen


def ev_reference_mirror():
    """Reference mirror of EV site rules from raw YAML (used for Part B consistency checks)."""
    rates = load_yaml_file("_data/rates.yml")
    memberships = (load_yaml_file("_data/memberships.yml") or {}).get("memberships") or []
    locations = load_yaml_file("_data/locations.yml") or []
    sessions = load_collection("_charging")

    uplift = 1.0 + float(rates.get("home_charge_uplift", 0.10))
    home_rates = rates.get("home_electricity") or []
    gas_rates = rates.get("gas_savings") or []
    solar_locs = {l.get("location") for l in locations if l.get("solar")}

    mbr_window_kwh = []
    for m in memberships:
        net = str(m["network"]).lower()
        wk = sum(
            float(s.get("energy_kwh") or 0)
            for s in sessions
            if net in str(s.get("location") or "").lower()
            and m["start"] <= norm_date(s.get("date")) <= m["end"]
        )
        mbr_window_kwh.append(wk)

    enriched = []
    for s in sessions:
        d = norm_date(s.get("date"))
        if len(d) != 10:
            continue
        loc = str(s.get("location") or "")
        loc_l = loc.lower()
        veh = str(s.get("vehicle") or "2025 Mach-E GT")
        kwh = float(s.get("energy_kwh") or 0)
        raw_cost = float(s.get("cost") or 0)

        h_rate = float(ref_step_lookup(home_rates, d, "rate", 0.196))
        cost = (kwh * h_rate * uplift) if ("home" in loc_l) else raw_cost

        mbr_fee = 0.0
        for idx, m in enumerate(memberships):
            net = str(m["network"]).lower()
            if net in loc_l and m["start"] <= d <= m["end"] and mbr_window_kwh[idx] > 0:
                mbr_fee += float(m["fee"]) * (kwh / mbr_window_kwh[idx])
        cost += mbr_fee

        mpg = 23.0 if "LRB" in veh else float(ref_step_lookup(gas_rates, d, "mpg", 24.4))
        gas_price = float(ref_step_lookup(gas_rates, d, "gas_price", 3.26))
        mi_per_kwh = float(ref_step_lookup(gas_rates, d, "mi_per_kwh", 3.0))

        batt = float(s.get("battery_kwh") or 0)
        eff_kwh = batt if (0 < batt <= kwh) else kwh
        miles_added = float(s.get("miles_added") or 0)
        raw_eff = (miles_added / eff_kwh) if (miles_added > 0 and eff_kwh > 0) else None
        has_real = raw_eff is not None and 1.5 <= raw_eff <= 4.75
        est_miles = miles_added if has_real else kwh * mi_per_kwh

        gallons = est_miles / mpg
        gas_equiv = gallons * gas_price
        saving = gas_equiv - cost

        if s.get("solar") or loc in solar_locs:
            egrid = 0.0
        else:
            st_match = re.search(r"\b([A-Z]{2})\s*$", loc) or re.search(r",\s*([A-Z]{2})\b", loc)
            sub = STATE_SUBREGION.get(st_match.group(1), "RFCM") if st_match else "RFCM"
            egrid = EGRID_SUBREGIONS.get(sub, 970.6) * LB_TO_KG / 1000.0

        co2_gas = gallons * EPA_KG_CO2_PER_GAL
        co2_grid = kwh * egrid
        co2_net = co2_gas - co2_grid

        enriched.append({
            "date": d, "location": loc, "vehicle": veh, "kwh": kwh, "cost": cost,
            "raw_cost": raw_cost, "mbr_fee": mbr_fee, "is_free": cost < 0.005,
            "est_miles": est_miles, "gallons": gallons, "gas_equiv": gas_equiv,
            "saving": saving, "co2_net": co2_net, "co2_grid": co2_grid, "egrid": egrid,
        })

    by_veh = {}
    for e in enriched:
        v = by_veh.setdefault(e["vehicle"], {"sessions": 0, "kwh": 0.0, "cost": 0.0, "saving": 0.0, "co2_net": 0.0})
        v["sessions"] += 1
        v["kwh"] += e["kwh"]
        v["cost"] += e["cost"]
        v["saving"] += e["saving"]
        v["co2_net"] += e["co2_net"]

    expected_mbr_total = sum(float(m["fee"]) for idx, m in enumerate(memberships) if mbr_window_kwh[idx] > 0)

    return {
        "sessions": len(enriched),
        "kwh": sum(e["kwh"] for e in enriched),
        "cost": sum(e["cost"] for e in enriched),
        "saving": sum(e["saving"] for e in enriched),
        "co2_net": sum(e["co2_net"] for e in enriched),
        "expected_mbr_total": expected_mbr_total,
        "uplift_multiplier": uplift,
        "home_rates": home_rates,
        "by_vehicle": by_veh,
    }


def fuel_reference_mirror():
    """Reference mirror of fuel economy rules from _fuelups/*.md (used for Part B consistency)."""
    raw = load_collection("_fuelups")
    entries = []
    for f in raw:
        gal = float(f.get("gallons") or 0)
        odo = float(f.get("odometer") or 0)
        tc = float(f.get("total_cost") or 0)
        ppg = float(f.get("price_per_gallon") or 0)
        if not tc and ppg and gal:
            tc = ppg * gal
        if not ppg and tc and gal:
            ppg = tc / gal
        entries.append({
            "date": norm_date(f.get("date")),
            "vehicle": str(f.get("vehicle") or "Unknown"),
            "odometer": odo,
            "gallons": gal,
            "total_cost": tc,
            "ppg": ppg,
            "partial": bool(f.get("partial", False)),
            "missed": bool(f.get("missed_fillup", False)),
            "co2": gal * EPA_KG_CO2_PER_GAL,
            "mpg": None,
            "miles_this_tank": None,
        })

    by_v = {}
    for e in entries:
        by_v.setdefault(e["vehicle"], []).append(e)
    for lst in by_v.values():
        lst.sort(key=lambda e: e["date"] + str(int(e["odometer"])).zfill(9))
        last_full_odo = None
        gal_since_full = 0.0
        broken = False
        for e in lst:
            if e["missed"]:
                last_full_odo = None
                gal_since_full = 0.0
                broken = True
            gal_since_full += e["gallons"]
            if not e["partial"]:
                if last_full_odo is not None and not broken and e["odometer"] > last_full_odo and gal_since_full > 0:
                    miles = e["odometer"] - last_full_odo
                    mpg = miles / gal_since_full
                    if 3.0 <= mpg <= 200.0:
                        e["miles_this_tank"] = miles
                        e["mpg"] = mpg
                last_full_odo = e["odometer"]
                gal_since_full = 0.0
                broken = False

    miles_tracked = 0.0
    for lst in by_v.values():
        odos = [e["odometer"] for e in lst if e["odometer"] > 0]
        if odos:
            miles_tracked += max(odos) - min(odos)

    mpgs = [e["mpg"] for e in entries if e["mpg"] is not None]
    return {
        "n": len(entries),
        "gallons": sum(e["gallons"] for e in entries),
        "cost": sum(e["total_cost"] for e in entries),
        "miles": miles_tracked,
        "avg_mpg": (sum(mpgs) / len(mpgs)) if mpgs else None,
    }


def parse_money(text):
    m = re.search(r"([-\d,.]+)", text or "")
    return float(m.group(1).replace(",", "")) if m else None


def parse_mwh_or_kwh(text):
    t = (text or "").strip()
    m = re.search(r"([\d,.]+)\s*(MWh|kWh)", t, re.I)
    if not m:
        return None
    val = float(m.group(1).replace(",", ""))
    return val * 1000.0 if m.group(2).lower() == "mwh" else val


def run_math_tests(report_path=None):
    if not os.path.isdir(SITE_DIR):
        raise RuntimeError(f"Missing {SITE_DIR}; run `bundle exec jekyll build` first.")

    print("=== Computing Reference Values from Raw YAML ===")
    ev_ref = ev_reference_mirror()
    fuel_ref = fuel_reference_mirror()
    print(f"  EV Reference:   {ev_ref['sessions']} sessions, {ev_ref['kwh']:.2f} kWh, ${ev_ref['cost']:.2f} cost, ${ev_ref['saving']:.2f} savings, {ev_ref['co2_net']:.1f} kg CO2")
    print(f"  Fuel Reference: {fuel_ref['n']} fill-ups, {fuel_ref['gallons']:.2f} gal, ${fuel_ref['cost']:.2f} cost, {fuel_ref['miles']:.0f} mi, avg {fuel_ref['avg_mpg']:.2f} MPG")

    http_port = find_free_port()
    server = ThreadedServer(("127.0.0.1", http_port), QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{http_port}"

    proc, cdp, profile_dir = None, None, None
    results = []

    def check(category, name, ok, detail=""):
        results.append({"category": category, "name": name, "ok": bool(ok), "detail": str(detail)})
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}: {detail}")

    try:
        proc, cdp, profile_dir, _ = launch_chrome_cdp(prefix="qa_math_")

        def open_page(route, wait=1.0):
            cdp.events.clear()
            cdp.call("Page.navigate", {"url": base_url + route})
            deadline = time.time() + 12.0
            while time.time() < deadline:
                cdp.drain(0.1)
                if any(m == "Page.loadEventFired" for m, _ in cdp.events):
                    break
            cdp.drain(wait)

        # ═══════════════════════════════════════════════════════════════════
        # PART A — INDEPENDENT CORRECTNESS TESTS (on actual production code)
        # ═══════════════════════════════════════════════════════════════════
        print("\n=== Part A: Independent Correctness Tests (Production Code vs. Hand-Calculated Values) ===")
        open_page("/charging-analytics/", wait=1.5)

        expected_uplift = ev_ref["uplift_multiplier"]  # Independent read from _data/rates.yml (1.10)
        ev_indep = cdp.eval(f"""(() => {{
            const yamlUplift = {expected_uplift};
            // 1. Check production HOME_CHARGE_UPLIFT itself matches _data/rates.yml (1.10)
            const prodUplift = HOME_CHARGE_UPLIFT;

            // 2. Call ACTUAL production enrichSession() on hand-calculated synthetic fixtures
            // Fixture A: Home 10.0 kWh on 2025-09-17 (rate $0.196, +10% uplift => $2.156)
            const sHome1 = enrichSession({{
                date: '2025-09-17', startDate: '2025-09-17', startTime: '22:00', endTime: '23:30',
                location: 'Home', vehicle: '2025 Mach-E GT', kwh: 10.0, batteryKwh: 0,
                rawCost: 0, milesAdded: 30, solar: false, tempC: null, tempF: null
            }});
            // Fixture B: Home 20.0 kWh on 2025-09-18 (step change to $0.191, +10% uplift => $4.202)
            const sHome2 = enrichSession({{
                date: '2025-09-18', startDate: '2025-09-18', startTime: '01:00', endTime: '03:00',
                location: 'Home', vehicle: '2025 Mach-E GT', kwh: 20.0, batteryKwh: 0,
                rawCost: 0, milesAdded: 0, solar: false, tempC: null, tempF: null
            }});
            // Fixture C: Public DCFC 25.0 kWh, billed $11.25 on 2026-05-01, 75 mi added (no uplift!)
            const sDcfc = enrichSession({{
                date: '2026-05-01', startDate: '2026-05-01', startTime: '14:00', endTime: '14:30',
                location: 'Tesla Supercharger, Novi, MI', vehicle: '2025 Mach-E GT', kwh: 25.0,
                batteryKwh: 25.0, rawCost: 11.25, milesAdded: 75, solar: false, tempC: null, tempF: null
            }});
            // Fixture D: Solar session 100.0 kWh, 300 mi added => 0 grid CO2
            const sSolar = enrichSession({{
                date: '2026-05-01', startDate: '2026-05-01', startTime: '10:00', endTime: '14:00',
                location: 'Work', vehicle: '2025 Mach-E GT', kwh: 100.0, batteryKwh: 0,
                rawCost: 0, milesAdded: 300, solar: true, tempC: null, tempF: null
            }});
            // Fixture E: Wisconsin MROE 100.0 kWh, 300 mi added => MROE grid CO2
            const sWi = enrichSession({{
                date: '2026-05-01', startDate: '2026-05-01', startTime: '10:00', endTime: '12:00',
                location: 'Tesla Supercharger, Madison, WI', vehicle: '2025 Mach-E GT', kwh: 100.0,
                batteryKwh: 0, rawCost: 40.0, milesAdded: 300, solar: false, tempC: null, tempF: null
            }});

            // 3. Verify ALL real Home sessions match kwh * stepRate * yamlUplift + membershipFee
            const allHome = validSessions.filter(s => s.location.toLowerCase().includes('home'));
            const homeMismatches = allHome.filter(s => {{
                const r = getStepRate(homeRates, s.date, 'rate', 0.196);
                const exp = s.kwh * r * yamlUplift + (s.membershipFee || 0);
                return Math.abs(s.cost - exp) >= 0.005;
            }}).length;
            const allPaidPub = validSessions.filter(s => !s.location.toLowerCase().includes('home') && s.rawCost > 0);
            const pubMismatches = allPaidPub.filter(s => Math.abs(s.cost - (s.rawCost + (s.membershipFee || 0))) >= 0.005).length;

            // 4. Rate step boundaries
            const rPre    = getStepRate(homeRates, '2024-01-01', 'rate', 0.196);
            const rBefore = getStepRate(homeRates, '2025-09-17', 'rate', 0.196);
            const rExact  = getStepRate(homeRates, '2025-09-18', 'rate', 0.196);
            const rJuly   = getStepRate(homeRates, '2026-07-22', 'rate', 0.196);
            const gApr    = getGasSavingsObj('2026-04-30', '2025 Mach-E GT');
            const gMay    = getGasSavingsObj('2026-05-01', '2025 Mach-E GT');
            const gLRB    = getGasSavingsObj('2026-05-01', "LRB's 2025 Mach-E GT");

            // 5. Location-level solar override & empty/null rate helper resilience
            const solarLoc = (locationData || []).find(l => l.solar);
            const efSolarLoc = solarLoc ? getEgridFactor(solarLoc.location) : 0;
            const emptyRate = getStepRate([], '2026-01-01', 'rate', 0.196);
            const nullRate  = getStepRate(null, '2026-01-01', 'rate', 0.196);

            return {{
                prodUplift, yamlUplift,
                sHome1Cost: sHome1.cost,
                sHome2Cost: sHome2.cost,
                sDcfc: {{ cost: sDcfc.cost, estMiles: sDcfc.estMiles, gasGallons: sDcfc.gasGallons, gasEquiv: sDcfc.gasEquiv, saving: sDcfc.saving, hasRealEff: sDcfc.hasRealEff, realMiPerKwh: sDcfc.realMiPerKwh }},
                sSolar: {{ co2GridEmit: sSolar.co2GridEmit, co2GasCould: sSolar.co2GasCould, co2NetAvoided: sSolar.co2NetAvoided }},
                sWi: {{ co2GridEmit: sWi.co2GridEmit, co2GasCould: sWi.co2GasCould, co2NetAvoided: sWi.co2NetAvoided, egridFactor: sWi.egridFactor }},
                allHomeCount: allHome.length, homeMismatches,
                allPaidPubCount: allPaidPub.length, pubMismatches,
                rPre, rBefore, rExact, rJuly,
                gAprPrice: gApr.gas_price, gMayPrice: gMay.gas_price, gRjbMpg: gMay.mpg, gLrbMpg: gLRB.mpg,
                solarLocName: solarLoc ? solarLoc.location : null, efSolarLoc,
                emptyRate, nullRate,
            }};
        }})()""")

        # Hand-calculated expected values (independent of production formulas/constants)
        exp_home1_cost = 10.0 * 0.196 * expected_uplift   # $2.156
        exp_home2_cost = 20.0 * 0.191 * expected_uplift   # $4.202
        check("independent", "Home wall-loss multiplier (production enrichSession vs. hand-calculated +10% & all Home sessions)",
              abs(ev_indep["prodUplift"] - expected_uplift) < 1e-9
              and abs(ev_indep["sHome1Cost"] - exp_home1_cost) < 1e-6
              and abs(ev_indep["sHome2Cost"] - exp_home2_cost) < 1e-6
              and ev_indep["allHomeCount"] > 0 and ev_indep["homeMismatches"] == 0,
              f"prodUplift={ev_indep['prodUplift']:.2f}, sHome1=${ev_indep['sHome1Cost']:.3f} (exp ${exp_home1_cost:.3f}), sHome2=${ev_indep['sHome2Cost']:.3f} (exp ${exp_home2_cost:.3f}), allHome={ev_indep['allHomeCount']} (mismatches={ev_indep['homeMismatches']})")

        # Hand-calculated DCFC: 75 mi / 24.4 mpg = 3.0737705 gal * $4.67 = $14.354508; saving = $14.354508 - $11.25 = $3.104508
        exp_dcfc_gal = 75.0 / 24.4
        exp_dcfc_gas = exp_dcfc_gal * 4.67
        exp_dcfc_save = exp_dcfc_gas - 11.25
        sd = ev_indep["sDcfc"]
        check("independent", "Public DCFC no-uplift, real efficiency & gas savings (production enrichSession vs. hand math)",
              abs(sd["cost"] - 11.25) < 1e-6
              and sd["hasRealEff"] is True and abs(sd["realMiPerKwh"] - 3.0) < 1e-6
              and abs(sd["gasGallons"] - exp_dcfc_gal) < 1e-5
              and abs(sd["gasEquiv"] - exp_dcfc_gas) < 1e-4
              and abs(sd["saving"] - exp_dcfc_save) < 1e-4
              and ev_indep["allPaidPubCount"] > 0 and ev_indep["pubMismatches"] == 0,
              f"cost=${sd['cost']:.2f}, mi/kWh={sd['realMiPerKwh']:.2f}, saving=${sd['saving']:.4f} (exp ${exp_dcfc_save:.4f}), allPaidPub={ev_indep['allPaidPubCount']} (mismatches={ev_indep['pubMismatches']})")

        check("independent", "Historical electricity rate step boundaries (actual getStepRate)",
              ev_indep["rPre"] == 0.196 and ev_indep["rBefore"] == 0.196
              and ev_indep["rExact"] == 0.191 and ev_indep["rJuly"] == 0.198,
              f"pre={ev_indep['rPre']}, 09-17={ev_indep['rBefore']}, 09-18={ev_indep['rExact']}, 07-22={ev_indep['rJuly']}")

        check("independent", "Historical gasoline rate boundaries & per-vehicle MPG baseline (actual getGasSavingsObj)",
              ev_indep["gAprPrice"] == 4.24 and ev_indep["gMayPrice"] == 4.67
              and ev_indep["gRjbMpg"] == 24.4 and ev_indep["gLrbMpg"] == 23.0,
              f"Apr=${ev_indep['gAprPrice']}, May=${ev_indep['gMayPrice']}, RJB={ev_indep['gRjbMpg']}mpg, LRB={ev_indep['gLrbMpg']}mpg")

        # Hand-calculated CO2: 300 mi / 24.4 mpg * 8.887 = 109.266393 kg gas CO2
        # WI MROE grid: 100 kWh * (1397.3 * 0.4536 / 1000) = 63.381528 kg grid CO2 => net = 45.884865 kg
        exp_gas_co2 = (300.0 / 24.4) * 8.887
        exp_wi_grid = 100.0 * (1397.3 * 0.4536 / 1000.0)
        exp_wi_net = exp_gas_co2 - exp_wi_grid
        check("independent", "CO2 eGRID (WI MROE) & solar 0-emission overrides (production enrichSession vs. hand math)",
              ev_indep["sSolar"]["co2GridEmit"] == 0
              and abs(ev_indep["sSolar"]["co2NetAvoided"] - exp_gas_co2) < 1e-4
              and abs(ev_indep["sWi"]["co2GridEmit"] - exp_wi_grid) < 1e-4
              and abs(ev_indep["sWi"]["co2NetAvoided"] - exp_wi_net) < 1e-4
              and ev_indep["efSolarLoc"] == 0,
              f"solarGrid={ev_indep['sSolar']['co2GridEmit']}, wiGrid={ev_indep['sWi']['co2GridEmit']:.3f}kg (exp {exp_wi_grid:.3f}), wiNet={ev_indep['sWi']['co2NetAvoided']:.3f}kg (exp {exp_wi_net:.3f}), solarLoc({ev_indep['solarLocName']})={ev_indep['efSolarLoc']}")

        # Membership conservation on live validSessions
        ana = cdp.eval("""(() => {
            if (typeof finishCounts === 'function') finishCounts();
            return {
                sessions: validSessions.length,
                kwh: validSessions.reduce((a,s) => a + s.kwh, 0),
                cost: validSessions.reduce((a,s) => a + s.cost, 0),
                saving: validSessions.reduce((a,s) => a + s.saving, 0),
                co2Net: validSessions.reduce((a,s) => a + (s.co2NetAvoided || 0), 0),
                mbrSum: validSessions.reduce((a,s) => a + (s.membershipFee || 0), 0),
                gt: (() => {
                    const gt = validSessions.filter(s => s.vehicle === '2025 Mach-E GT');
                    return {
                        sessions: gt.length,
                        kwh: gt.reduce((a,s) => a + s.kwh, 0),
                        cost: gt.reduce((a,s) => a + s.cost, 0),
                        saving: gt.reduce((a,s) => a + s.saving, 0),
                        co2Net: gt.reduce((a,s) => a + (s.co2NetAvoided || 0), 0),
                    };
                })(),
            };
        })()""")
        check("independent", "Membership fee amortization conservation (sum across sessions == pass fees in memberships.yml)",
              abs(ana["mbrSum"] - ev_ref["expected_mbr_total"]) < 0.01,
              f"amortizedSum=${ana['mbrSum']:.4f} vs passFees=${ev_ref['expected_mbr_total']:.2f}")

        # Genuine EV empty-dataset verification (live renderAll with 0 sessions + rate helper empty/null)
        ev_empty = cdp.eval("""(async () => {
            const f = document.getElementById('drFrom');
            const t = document.getElementById('drTo');
            f.value = '2099-01-01'; t.value = '2099-01-02';
            f.dispatchEvent(new Event('change', { bubbles: true }));
            await new Promise(r => setTimeout(r, 300));
            if (typeof finishCounts === 'function') finishCounts();
            const noSess = document.querySelector('.analytics-container').classList.contains('no-sessions');
            const kpiTexts = Array.from(document.querySelectorAll('.kpi-value')).map(el => el.textContent.trim());
            const hasNaNOrInf = kpiTexts.some(txt => /NaN|Infinity/i.test(txt));
            const sessText = document.getElementById('kpi-sessions')?.textContent.trim();
            // Restore All time
            document.querySelector('.filter-toolbar .dr-preset[data-preset="all"]').click();
            await new Promise(r => setTimeout(r, 300));
            const recovered = !document.querySelector('.analytics-container').classList.contains('no-sessions');
            return { noSess, hasNaNOrInf, sessText, kpiTexts, recovered };
        })()""", await_promise=True)
        check("independent", "Genuine EV empty-dataset state (0 sessions renders cleanly, no NaN/Infinity, helpers safe)",
              ev_empty["noSess"] and not ev_empty["hasNaNOrInf"] and ev_empty["recovered"]
              and ev_indep["emptyRate"] == 0.196 and ev_indep["nullRate"] == 0.196,
              f"noSess={ev_empty['noSess']}, hasNaNOrInf={ev_empty['hasNaNOrInf']}, recovered={ev_empty['recovered']}, emptyRate={ev_indep['emptyRate']}")

        # Fuel economy independent tests calling ACTUAL production window.FUEL.computeSpans + aggregate
        open_page("/fuel/", wait=0.9)
        fuel_indep = cdp.eval("""(() => {
            // Raw synthetic fill-ups WITHOUT precomputed mpg or milesThisTank:
            //   1. Baseline full:  odo 10000, 12 gal, $36.00 -> mpg = null
            //   2. Partial:        odo 10150,  5 gal, $15.00 -> mpg = null (accumulates 5 gal)
            //   3. Full:           odo 10360,  7 gal, $24.50 -> 360 mi / (5+7) gal = 30.0 MPG
            //   4. Missed fill-up: odo 10960, 10 gal, $35.00 -> breaks chain, mpg = null
            //   5. Full:           odo 11210, 10 gal, $32.00 -> 250 mi / 10 gal = 25.0 MPG
            //   6. Outlier full:   odo 11710,  1 gal,  $3.50 -> 500 MPG > 200 -> rejected (null)
            const rawFixture = [
                { date: '2026-01-01', vehicle: 'TestCar', odometer: 10000, gallons: 12, totalCost: 36.00, ppg: 3.00, partial: false, missed: false },
                { date: '2026-01-05', vehicle: 'TestCar', odometer: 10150, gallons:  5, totalCost: 15.00, ppg: 3.00, partial: true,  missed: false },
                { date: '2026-01-10', vehicle: 'TestCar', odometer: 10360, gallons:  7, totalCost: 24.50, ppg: 3.50, partial: false, missed: false },
                { date: '2026-01-20', vehicle: 'TestCar', odometer: 10960, gallons: 10, totalCost: 35.00, ppg: 3.50, partial: false, missed: true  },
                { date: '2026-01-25', vehicle: 'TestCar', odometer: 11210, gallons: 10, totalCost: 32.00, ppg: 3.20, partial: false, missed: false },
                { date: '2026-01-30', vehicle: 'TestCar', odometer: 11710, gallons:  1, totalCost:  3.50, ppg: 3.50, partial: false, missed: false },
            ];
            const computed = window.FUEL.computeSpans(rawFixture);
            const agg = window.FUEL.aggregate(computed);

            // Empty dataset & zero/invalid inputs through ACTUAL computeSpans + aggregate
            const emptyA = window.FUEL.aggregate(window.FUEL.computeSpans([]));
            const badComputed = window.FUEL.computeSpans([
                { date: '2026-01-01', vehicle: 'BadCar', odometer: 0, gallons: 0, totalCost: 0, ppg: 0, partial: false, missed: false },
                { date: '2026-01-02', vehicle: 'BadCar', odometer: 0, gallons: 0, totalCost: 0, ppg: 0, partial: false, missed: false },
            ]);
            const badA = window.FUEL.aggregate(badComputed);
            const badHasNaN = Object.values(badA).some(v => typeof v === 'number' && (Number.isNaN(v) || !Number.isFinite(v)));

            // Real dataset invariants
            const partials = window.FUEL.all.filter(e => e.partial);
            const missed = window.FUEL.all.filter(e => e.missed);
            return {
                mpgs: computed.map(e => e.mpg),
                agg,
                emptyA,
                badHasNaN,
                badA: { avgPpg: badA.avgPpg, costPerMile: badA.costPerMile, avgMpg: badA.avgMpg },
                fmtNullUsd: window.FUEL.fmtUSD(null),
                fmtNullNum: window.FUEL.fmtNum(null),
                liveA: window.FUEL.aggregate(window.FUEL.all),
                realPartialsNull: partials.every(e => e.mpg === null),
                realMissedNull: missed.every(e => e.mpg === null),
                realBoundsOk: window.FUEL.all.filter(e => e.mpg !== null).every(e => e.mpg >= 3 && e.mpg <= 200),
            };
        })()""")

        f_agg = fuel_indep["agg"]
        # Hand-calculated: gallons=45, cost=$146.00, miles=1710, mpgs=[null,null,30,null,25,null], avgMpg=27.5, best=30, worst=25
        check("independent", "Fuel production computeSpans() + aggregate() (full-to-full, partial accumulation, missed break, outlier guard)",
              fuel_indep["mpgs"] == [None, None, 30, None, 25, None]
              and f_agg["n"] == 6
              and abs(f_agg["gallons"] - 45.0) < 1e-6
              and abs(f_agg["cost"] - 146.0) < 1e-6
              and abs(f_agg["miles"] - 1710.0) < 1e-6
              and abs(f_agg["avgMpg"] - 27.5) < 1e-6
              and abs(f_agg["bestMpg"] - 30.0) < 1e-6
              and abs(f_agg["worstMpg"] - 25.0) < 1e-6
              and abs(f_agg["avgPpg"] - (146.0 / 45.0)) < 1e-5
              and abs(f_agg["costPerMile"] - (146.0 / 1710.0)) < 1e-5
              and fuel_indep["realPartialsNull"] and fuel_indep["realMissedNull"] and fuel_indep["realBoundsOk"],
              f"mpgs={fuel_indep['mpgs']}, gal={f_agg['gallons']}, cost=${f_agg['cost']:.2f}, mi={f_agg['miles']}, avgMpg={f_agg['avgMpg']}")

        eA = fuel_indep["emptyA"]
        check("independent", "Fuel empty dataset & zero/invalid inputs (actual computeSpans + aggregate, no NaN/Infinity)",
              eA["n"] == 0 and eA["gallons"] == 0 and eA["cost"] == 0 and eA["miles"] == 0
              and eA["avgMpg"] is None and eA["avgPpg"] is None and eA["costPerMile"] is None
              and not fuel_indep["badHasNaN"]
              and fuel_indep["badA"]["avgMpg"] is None and fuel_indep["badA"]["avgPpg"] is None
              and fuel_indep["fmtNullUsd"] == "—" and fuel_indep["fmtNullNum"] == "—",
              f"emptyN={eA['n']}, badHasNaN={fuel_indep['badHasNaN']}, nullFmt={fuel_indep['fmtNullUsd']}")

        # ═══════════════════════════════════════════════════════════════════
        # PART B — CROSS-PAGE & REGRESSION CONSISTENCY CHECKS
        # ═══════════════════════════════════════════════════════════════════
        print("\n=== Part B: Cross-Page & Regression Consistency Checks ===")

        # 1. Cross-page: Liquid Dashboard vs. JS Analytics
        open_page("/charging/", wait=0.8)
        dash = cdp.eval("""(() => {
            const map = {};
            document.querySelectorAll('.status-item').forEach(it => {
                const lbl = (it.querySelector('.status-label')?.textContent || '').trim();
                const val = (it.querySelector('.status-value')?.textContent || '').trim();
                map[lbl] = val;
            });
            return map;
        })()""")
        dash_kwh = parse_mwh_or_kwh(dash.get("Total Energy", ""))
        dash_cost = parse_money(dash.get("Actual Cost", ""))
        dash_save = parse_money(dash.get("Gas Savings", ""))
        check("consistency", "Cross-page: Dashboard (Liquid) vs. Analytics (JS) Total Energy (±10 kWh MWh rounding)",
              dash_kwh is not None and abs(dash_kwh - ana["kwh"]) <= 10.0,
              f"Dashboard={dash.get('Total Energy')} ({dash_kwh} kWh) vs Analytics={ana['kwh']:.2f} kWh")
        check("consistency", "Cross-page: Dashboard (Liquid) vs. Analytics (JS) Total Cost (±$0.05)",
              dash_cost is not None and abs(dash_cost - ana["cost"]) <= 0.05,
              f"Dashboard=${dash_cost:.2f} vs Analytics=${ana['cost']:.2f}")
        check("consistency", "Cross-page: Dashboard (Liquid) vs. Analytics (JS) Gas Savings (±$1 rounding)",
              dash_save is not None and abs(dash_save - round(ana["saving"])) <= 1.0,
              f"Dashboard=${dash_save:.0f} vs Analytics=${ana['saving']:.2f}")

        # 2. Cross-page: Look Back (2025 Mach-E GT) vs. Analytics (JS same vehicle)
        open_page("/lookback/?v=2025%20Mach-E%20GT", wait=1.2)
        lb = cdp.eval("""(() => {
            const cards = {};
            document.querySelectorAll('.lb-card').forEach(c => {
                const k = (c.querySelector('.lb-k')?.textContent || '').trim();
                const v = (c.querySelector('.lb-v')?.textContent || '').replace(/\\s+/g, ' ').trim();
                cards[k] = v;
            });
            return cards;
        })()""")
        gt_ana = ana["gt"]
        lb_kwh = parse_mwh_or_kwh(lb.get("Energy Charged", ""))
        lb_cost = parse_money(lb.get("Total Cost", ""))
        lb_save = parse_money(lb.get("Gas Savings", ""))
        lb_sess = int(re.sub(r"[^\d]", "", lb.get("Sessions", "0")) or 0)
        lb_co2 = parse_money(lb.get("CO₂ Avoided", ""))
        check("consistency", "Cross-page: Look Back (2025 Mach-E GT) vs. Analytics (JS same vehicle)",
              (lb_kwh is not None and abs(lb_kwh - gt_ana["kwh"]) <= 10.0)
              and (lb_cost is not None and abs(lb_cost - gt_ana["cost"]) <= 0.05)
              and (lb_save is not None and abs(lb_save - gt_ana["saving"]) <= 0.05)
              and (lb_sess == gt_ana["sessions"])
              and (lb_co2 is not None and abs(lb_co2 - gt_ana["co2Net"]) <= 2.0),
              f"LookBack(kwh={lb_kwh}, cost=${lb_cost}, save=${lb_save}, sess={lb_sess}, co2={lb_co2}kg) vs Analytics(kwh={gt_ana['kwh']:.1f}, cost=${gt_ana['cost']:.2f}, save=${gt_ana['saving']:.2f}, sess={gt_ana['sessions']}, co2={gt_ana['co2Net']:.1f}kg)")

        # 3. Regression parity vs. Python reference mirror
        check("consistency", "Regression mirror: EV Analytics (JS) vs. Python rule mirror (kWh, cost, savings, CO2)",
              abs(ana["kwh"] - ev_ref["kwh"]) < 0.05
              and abs(ana["cost"] - ev_ref["cost"]) < 0.05
              and abs(ana["saving"] - ev_ref["saving"]) < 0.10
              and abs(ana["co2Net"] - ev_ref["co2_net"]) < 0.5,
              f"JS(kwh={ana['kwh']:.2f}, cost=${ana['cost']:.2f}, save=${ana['saving']:.2f}, co2={ana['co2Net']:.1f}) vs Mirror(kwh={ev_ref['kwh']:.2f}, cost=${ev_ref['cost']:.2f}, save=${ev_ref['saving']:.2f}, co2={ev_ref['co2_net']:.1f})")

        liveA = fuel_indep["liveA"]
        check("consistency", "Regression mirror: Fuel Engine (JS) vs. Python rule mirror (n, gal, cost, miles, avg MPG)",
              liveA["n"] == fuel_ref["n"]
              and abs(liveA["gallons"] - fuel_ref["gallons"]) < 0.05
              and abs(liveA["cost"] - fuel_ref["cost"]) < 0.05
              and abs(liveA["miles"] - fuel_ref["miles"]) < 1.0
              and (liveA["avgMpg"] is not None and abs(liveA["avgMpg"] - fuel_ref["avg_mpg"]) < 0.01),
              f"JS(n={liveA['n']}, gal={liveA['gallons']:.2f}, cost=${liveA['cost']:.2f}, mi={liveA['miles']:.0f}, mpg={liveA['avgMpg']:.2f}) vs Mirror(n={fuel_ref['n']}, mpg={fuel_ref['avg_mpg']:.2f})")

    finally:
        close_chrome_cdp(proc, cdp, profile_dir)
        server.shutdown()

    indep_res = [r for r in results if r["category"] == "independent"]
    cons_res = [r for r in results if r["category"] == "consistency"]
    summary = {
        "independent_passed": sum(1 for r in indep_res if r["ok"]),
        "independent_total": len(indep_res),
        "consistency_passed": sum(1 for r in cons_res if r["ok"]),
        "consistency_total": len(cons_res),
        "passed": sum(1 for r in results if r["ok"]),
        "total": len(results),
    }
    print("\n=== Math Verification Summary ===")
    print(json.dumps(summary, indent=2))
    if report_path:
        os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
        with open(report_path, "w") as f:
            json.dump({"summary": summary, "checks": results}, f, indent=2)

    sys.exit(0 if (len(results) > 0 and summary["passed"] == summary["total"]) else 1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", default=None, help="Optional JSON report output path")
    args = ap.parse_args()
    run_math_tests(args.report)
