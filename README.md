# robbertbeier-web

Personal website for **robertbeier.com**, built with Jekyll (`github-pages`), hosted on GitHub Pages, and managed with CloudCannon CMS for charging and fuel data collections.

---

## Site Overview

* **Core Site:** Timeline (`/`), Blog (`/blog.html`), Photo Gallery (`/gallery.html`)
* **EV Charging Suite:** Dashboard (`/charging/`), History (`/charging-history/`), EV Analytics (`/charging-analytics/`), Trip Calculator (`/trip-calculator/`), Vehicle Look Back (`/lookback/`)
* **Fuel (ICE) Suite:** Fuel Log (`/fuel/`), Fuel History (`/fuel-history/`), Fuel Analytics (`/fuel-analytics/`)
* **Learning & Practice Tools:** Michigan SOS Permit Practice (`/practice.html`, `/practice-dashboard.html`), Ancient History (`/history-practice.html`), Scale Factor Math (`/scale-practice.html`)
* **Trackers & Project Guides:** Supervised Driving Log (`/driving-log.html`, `/driving-dashboard.html`), 3D Filament Tracker (`/filament.html`, `/filament-guide.html`), Smart Halloween Sign (`/halloween-sign.html`), Garage & Basement Sensors (`/climate-sensor.html`), Author & Site Guides (`/charging-site-guide.html`, `/blog-post-guide.html`)

---

## 1. Building & Previewing Locally

Before testing or pushing changes, build the site locally from the repository root:

```bash
# Build the static website into the _site/ folder
bundle exec jekyll build

# Start a live local preview server at http://localhost:4000
bundle exec jekyll serve
```

> **Tip:** Press `Ctrl+C` in the terminal to stop `jekyll serve`. The `_site/` folder is listed in `.gitignore`, so local builds are never committed to Git.

---

## 2. Installing QA Dependencies (One-Time Setup)

All automated test scripts live in `scripts/` and share common routes, dynamic YAML expectations, Chrome CDP helpers, and static checks in `scripts/qa_common.py`:

| Suite | Script | What it needs |
|---|---|---|
| **Static + Chrome QA** | `scripts/qa_check.py` | Python 3, `PyYAML` (`6.0.4`), and Google Chrome |
| **EV & Fuel Math Verification** | `scripts/test_math.py` | Python 3, `PyYAML` (`6.0.4`), and Google Chrome |
| **WebKit (Safari Engine) QA** | `scripts/qa_webkit.py` | Local `.venv-qa` virtual environment with `playwright==1.66.0` + `pyyaml==6.0.4` + WebKit |
| **Native macOS Safari QA** | `scripts/qa_safari_native.py` | Python 3, `PyYAML`, built-in macOS Safari + `/usr/bin/safaridriver` (no Playwright/Selenium needed) |

### Setting up `.venv-qa` for Playwright WebKit (Mac or Linux)

To avoid cluttering your computer's system Python, install Playwright and WebKit into a gitignored `.venv-qa/` folder inside the repo:

```bash
# Create an isolated Python virtual environment (gitignored)
python3 -m venv .venv-qa

# Install pinned Playwright and PyYAML versions inside it
.venv-qa/bin/pip install playwright==1.66.0 pyyaml==6.0.4

# Download the WebKit browser engine (~90 MB)
.venv-qa/bin/playwright install webkit
```

*(On Linux, use `.venv-qa/bin/playwright install --with-deps webkit` so system libraries are installed too.)*

---

## 3. Running Automated Tests

Always run `bundle exec jekyll build` first whenever you edit site content, CSS, or JavaScript so `_site/` reflects your latest changes.

### A. Static Checks Only (fastest — ~1 second)

Validates all `_data/*.yml` files, Jekyll collection front matter (`_charging`, `_fuelups`, `_posts`), excluded stray/vendor files, `favicon.ico`, internal links across every HTML page, and Chart.js canvas/ID integrity:

```bash
python3 scripts/qa_check.py --static-only
```

### B. Chrome Regression Suite (Desktop + Mobile × Light + Dark)

Runs all 6 static checks, a 70-page matrix (`Desktop 1440×900` and `Mobile 390×844` in Light and Dark themes), clipped-content & overflow audits, real CDP keyboard/accessibility checks, explicit raster-map fallback verification (headless `--disable-gpu`), and 13 interactive/mocked-form flows using dynamic counts derived from your YAML data:

```bash
python3 scripts/qa_check.py --screenshots /tmp/qa_chrome --report /tmp/qa_chrome.json
```

### C. WebKit (Safari Engine) Suite (Desktop + iPhone + iPad × Light + Dark)

Tests Safari's WebKit engine across 97 page combinations (`Desktop 1440×900`, emulated `iPhone 390×844` 3× DPR touch, and emulated `iPad 820×1180` 2× DPR touch in Light and Dark themes), genuine Playwright clicks/keyboard presses/touch taps, explicit WebGL/MapLibre vector-tile map verification, `backdrop-filter`, `<input type="date">`, `localStorage` persistence across reload, `@media print`, app-level safe-area/theme styles, and PWA manifest/icon/`sw.js` syntax validity:

```bash
.venv-qa/bin/python scripts/qa_webkit.py --screenshots /tmp/qa_webkit --report /tmp/qa_webkit.json
```

### D. Native macOS Safari Smoke Suite (Optional Local Mac Check)

Runs key flows directly inside the **actual Safari app installed on your Mac** using Apple's built-in `/usr/bin/safaridriver`:

1. **One-time Safari setup:** Quit Safari (`⌘Q`), run `sudo /usr/bin/safaridriver --enable` once in Terminal (or enable **Safari → Settings → Developer → Allow Remote Automation**).
2. Run from your macOS **Terminal** window:

```bash
python3 scripts/qa_safari_native.py --screenshots /tmp/qa_safari --report /tmp/qa_safari.json
```

> **Note:** Native Safari opens a visible Safari automation window while running and runs only on macOS Terminal. If Remote Automation is turned off or Safari cannot start an automation session, the script exits with **nonzero code `2`** and prints setup instructions without modifying any system settings.

### E. EV & Fuel Mathematical Verification

Runs two clearly separated sets of checks against your live production JavaScript (`enrichSession`, `getStepRate`, `getGasSavingsObj`, `getEgridFactor`, `window.FUEL.computeSpans`, `window.FUEL.aggregate`) and Jekyll Liquid templates:
1. **Part A — Independent Correctness Tests:** Hand-calculated expected values run on actual production functions (home `+10%` wall-loss uplift checked against `_data/rates.yml`, DCFC no-uplift, rate step boundaries, CO₂ eGRID & solar overrides, membership fee conservation, genuine EV empty-dataset rendering, and raw synthetic fuel fill-ups testing full-to-full MPG, partial accumulation, missed fill-up resets, and outlier bounds).
2. **Part B — Cross-Page & Regression Consistency Checks:** Verifies agreement within documented display-rounding tolerances across the Liquid Charging Dashboard, JS Charging Analytics, Look Back, Fuel Engine, and a Python reference mirror of the rules from `_charging/`, `_fuelups/`, and `_data/`.

```bash
python3 scripts/test_math.py --report /tmp/math_report.json
```

### F. Run the Complete Cross-Browser QA Suite in One Command

```bash
bundle exec jekyll build && \
  python3 scripts/qa_check.py --screenshots /tmp/qa_chrome --report /tmp/qa_chrome.json && \
  .venv-qa/bin/python scripts/qa_webkit.py --screenshots /tmp/qa_webkit --report /tmp/qa_webkit.json && \
  python3 scripts/test_math.py --report /tmp/math_report.json
```

*(Add `&& python3 scripts/qa_safari_native.py --report /tmp/qa_safari.json` from macOS Terminal when verifying native Safari.)*

> **Production Data Safety:** Every test runner isolates production services (`script.google.com`, `script.googleusercontent.com`, `robertbeier.goatcounter.com`, and `gc.zgo.at`):
> * **Chrome (`qa_check.py`)** blocks live hosts via Chrome DNS rules (when no external proxy overrides DNS), disables Service Worker bypass, intercepts requests in CDP with `X-QA-Mocked: 1`, and fails if any unmocked response reaches a blocked host.
> * **WebKit (`qa_webkit.py`)** disables Service Workers (`service_workers="block"`) so `/sw.js` cannot bypass `context.route()`, intercepts all blocked hosts with `X-QA-Mocked: 1`, and fails if any unmocked response leaks.
> * **Native Safari (`qa_safari_native.py`)** serves `_site/` through an **in-memory RAM-only isolation proxy** (`make_isolated_handler()` in `scripts/qa_common.py`) that rewrites sync URLs to `/__qa_mock_sync`, strips GoatCounter, and neutralizes `/sw.js`. A **pre-flight gate** scans every `.html` and `.js` file in `_site/` before Safari launches, and write-capable tests verify `SYNC_URL === '/__qa_mock_sync'` inside Safari before submitting any form.

---

## 4. Interpreting Test Failures

When a check fails, the terminal prints `[FAIL]` alongside a short diagnostic summary, and every script exits with a **nonzero exit code** so CI catches the failure:

| Output Code | What it means | Where to look first |
|---|---|---|
| `ex:1` | **Uncaught JavaScript exception** (a script crashed while loading or clicking) | Check `exceptions` in the JSON report (`--report`) or open DevTools Console. |
| `ce:1` | **`console.error` logged** (a caught error or failed library init) | Inspect `console_errors` in the JSON report. |
| `net:1` | **Broken local file or HTTP 404** (missing image, JS, or favicon) | Inspect `local_net_fails` to see the exact missing path. |
| `390/486` (or `overflowPx > 0`) | **Horizontal overflow on mobile** (content wider than the `390px` screen) | Check wide tables, `<pre>` code blocks, or fixed-width CSS containers. |
| `clipped:N` | **Text or code cut off inside a non-scrollable container** | Usually a flex/grid child missing `min-width: 0` or a wide block needing `overflow-x: auto`. |
| `a11y:[...]` | **Accessibility issue** (missing `lang`, `<title>`, image `alt`, or unlabeled button) | Add the missing attribute or `aria-label` on the flagged page. |
| **Math `[FAIL]`** | **Calculation or cross-page mismatch** | Check whether Part A (production formula vs. hand math) or Part B (cross-page consistency) failed. |
| **`live_prod_leaks` non-empty** | **A request reached a blocked production host without `X-QA-Mocked: 1`** | Check whether a new sync/analytics hostname was added or a Service Worker bypassed interception. |

If `--screenshots` is provided, any failing page or interactive flow automatically saves a `fail_*.png` screenshot so you can inspect the exact visual problem.

---

## 5. Understanding GitHub Actions & CloudCannon Compatibility

This repository includes a GitHub Actions workflow at [`.github/workflows/qa.yml`](.github/workflows/qa.yml) that runs **two parallel jobs on free Linux runners (`ubuntu-latest`)** — no paid macOS minutes or extra subscriptions required.

### When it runs automatically
* **On every `push` to `main`** — automatically validates direct commits pushed by **CloudCannon** (new charging sessions, fuel-ups, or blog posts) as well as direct pushes from your Mac. If a CloudCannon entry has invalid YAML or breaks a page, GitHub notifies you immediately.
* **On every `pull_request` targeting `main`** — validates code/layout changes before you merge them.
* **Manually (`workflow_dispatch`)** — click **Run workflow** anytime in the **Actions** tab on GitHub.

### What the two jobs do
Both jobs run with minimal read-only permissions (`contents: read`) and **no production secrets** — they cannot deploy, push, or modify live data:
1. **Job 1 — `Chrome QA & Math Verification`:** Builds Jekyll, runs static checks + the 70-route Chrome QA suite (`scripts/qa_check.py`), runs the 15-check EV & Fuel math suite (`scripts/test_math.py`), and uploads **`qa-chrome-artifacts`**.
2. **Job 2 — `WebKit (Safari Engine) QA`:** Installs pinned Playwright (`1.66.0`) + WebKit on Linux, builds Jekyll, runs the 97-route WebKit QA suite across Desktop, iPhone, and iPad (`scripts/qa_webkit.py`), and uploads **`qa-webkit-artifacts`**.

### Important: Branch Protection & CloudCannon Direct Publishing

> **Do NOT enable "Require status checks to pass before merging" or "Require a pull request before merging" on `main` if CloudCannon publishes directly to `main`.** GitHub rejects direct pushes to branches with required status checks, which would **block CloudCannon from saving new charging sessions, fuel-ups, and blog posts**.

You have two CloudCannon-safe options:
1. **Recommended (Keep CloudCannon simple):** Leave `main` unprotected so CloudCannon can keep committing directly to `main`. Every CloudCannon commit still automatically triggers the `push` QA workflow and emails you if anything breaks, while code changes you make on branches/PRs still show green/red status checks on the PR page before you click Merge.
2. **Optional (Strict branch protection):** Only enable required status checks on `main` if you first configure CloudCannon to commit to a separate staging branch (e.g., `content-updates`) and merge into `main` via Pull Requests.

---

## 6. Reviewing & Approving a Pull Request (Quick Checklist)

When reviewing code changes in a PR (from yourself or an AI assistant):
1. **Check the Actions status box** at the bottom of the PR — wait for both **Chrome QA & Math Verification** and **WebKit (Safari Engine) QA** to turn green (✅).
2. **If a check is red (❌):** Click **Details** to read the failing `[FAIL]` line, and download **`qa-chrome-artifacts`** or **`qa-webkit-artifacts`** from the run's Summary page to inspect the failure screenshot and JSON report.
3. **Skim the "Files changed" tab:** Confirm only the files you expected were modified and no personal secrets or stray temporary files were added.
4. **Merge when satisfied:** Click **Merge pull request** — GitHub Pages will automatically rebuild and publish your live site a minute or two later.
