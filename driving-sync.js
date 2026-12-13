// Driving Log — shared config + POST-only authenticated cloud sync
// Loaded by driving-log.html and driving-dashboard.html (after sync-auth.js).
// Backend contract: AppsScript_Secure_V2.gs (POST with Content-Type: text/plain + JSON body).

// ---- Edit these ----
const SYNC_URL = 'https://script.google.com/macros/s/AKfycbx81DU5oNSU6yOO4Svm2EZIfXOJCv4HQwwjtXB5tmEqg4-IjSv71RJ7T9QjENk-II5I/exec';
const SYNC_USER = 'rowan-driving';
const VEHICLES = ['2026 Mach-E SR', "LRB's 2026 Mach-E SR"];   // current cars (match the charging log)
const SUPERVISORS = ['Mom', 'Dad'];              // edit to your supervisors

// ---- Michigan Level 1 goals ----
const GOAL_HOURS = 50;
const GOAL_NIGHT_HOURS = 10;
const SEG2_HOURS = 30;        // Segment 2 interim: 30 total hours...
const SEG2_NIGHT_HOURS = 2;   // ...including 2 at night
const SEG2_DAYS = 90;         // and held Level 1 >= 90 days
const LEVEL2_MONTHS = 6;      // Level 2 eligibility: held Level 1 >= 6 months

// ---- Field options ----
const WEATHER_OPTS = ['Rain', 'Snow', 'Fog', 'Ice'];
const ROAD_OPTS = ['Residential', 'City', 'Highway/Freeway', 'Rural', 'Parking lot'];
const TRAFFIC_OPTS = ['Light', 'Moderate', 'Heavy'];
const MANEUVER_OPTS = ['Turns', 'Lane changes', 'Parallel parking', 'Perpendicular parking',
                       'Backing up', 'Freeway merging', 'Roundabouts', 'Hills', 'Intersections & stops'];

// ---- Entry schema (backward/forward compatible) ----
const SCHEMA_VERSION = 1;
const ENTRY_DEFAULTS = {
  v: SCHEMA_VERSION, id: '', date: '', start: '', end: '', minutes: 0, nightMinutes: 0,
  miles: null, vehicle: '', supervisor: '', traffic: '', weather: [], roads: [],
  maneuvers: [], notes: '', t: 0, synced: false
};
function migrateEntry(e) {
  e = e || {};
  return e;
}
function normalizeEntry(e) {
  e = migrateEntry(e || {});
  const out = {};
  for (const k in ENTRY_DEFAULTS) {
    const d = ENTRY_DEFAULTS[k];
    out[k] = (e[k] !== undefined && e[k] !== null) ? e[k] : (Array.isArray(d) ? d.slice() : d);
  }
  for (const k in e) if (!(k in out)) out[k] = e[k];
  out.v = SCHEMA_VERSION;
  return out;
}

// ---- Storage (entries + metadata + pending offline/locked deletes) ----
const LKEY = 'drivingLogEntries', MKEY = 'drivingLogMeta', DKEY = 'drivingLogPendingDeletes';
function loadLocalEntries() { try { return (JSON.parse(localStorage.getItem(LKEY)) || []).map(normalizeEntry); } catch (e) { return []; } }
function saveLocalEntries(a) { try { localStorage.setItem(LKEY, JSON.stringify(a)); } catch (e) {} }
function loadPendingDeletes() { try { return JSON.parse(localStorage.getItem(DKEY)) || []; } catch (e) { return []; } }
function savePendingDeletes(a) { try { localStorage.setItem(DKEY, JSON.stringify(a)); } catch (e) {} }
function getMeta() { try { return JSON.parse(localStorage.getItem(MKEY)) || {}; } catch (e) { return {}; } }
function setMeta(m) { try { localStorage.setItem(MKEY, JSON.stringify(m)); } catch (e) {} }

// ---- Formatting / math ----
function fmtHM(min) { min = Math.round(min || 0); const h = Math.floor(min / 60), m = min % 60; return h ? (m ? h + 'h ' + m + 'm' : h + 'h') : m + 'm'; }
function fmtHrs(min) { return ((min || 0) / 60).toFixed(1); }
function totals(entries) {
  let tot = 0, night = 0, miles = 0;
  entries.forEach(e => { tot += (e.minutes || 0); night += (e.nightMinutes || 0); miles += (+e.miles || 0); });
  return { minutes: tot, nightMinutes: night, hours: tot / 60, nightHours: night / 60, miles, drives: entries.length };
}
function sortEntries(a) { return a.slice().sort((x, y) => (x.date + (x.start || '')).localeCompare(y.date + (y.start || ''))); }

// ---- Cloud (Apps Script V2 — POST-only authenticated JSON) ----
async function cloudList() {
  const j = await SyncAuth.post(SYNC_URL, SYNC_USER, 'logList');
  if (j && j.ok && Array.isArray(j.entries)) return { ok: true, entries: j.entries };
  return { ok: false, error: (j && j.error) || 'network', authError: !!(j && j.authError) };
}
async function cloudAdd(entry) {
  const clean = Object.assign({}, entry, { synced: true });
  const j = await SyncAuth.post(SYNC_URL, SYNC_USER, 'logAdd', { entry: clean });
  return !!(j && j.ok);
}
async function cloudDelete(id) {
  const j = await SyncAuth.post(SYNC_URL, SYNC_USER, 'logDelete', { id: id });
  return !!(j && j.ok);
}

// Reconcile cloud + pending local additions, edits, and deletes safely on reconnect.
// Returns { entries, online, status: 'synced' | 'locked' | 'unauthorized' | 'offline' }.
async function syncEntries() {
  let local = loadLocalEntries();
  if (!SyncAuth.hasKey()) {
    return { entries: sortEntries(local), online: false, status: 'locked' };
  }

  // 1. Pull current cloud state (also validates passcode before mutating anything)
  const res = await cloudList();
  if (!res.ok) {
    const status = res.error === 'unauthorized' ? 'unauthorized' : (res.error === 'locked' ? 'locked' : 'offline');
    return { entries: sortEntries(local), online: false, status };
  }

  // 2. Flush pending deletes queued while locked/offline (track all IDs intended for deletion
  //    so stale entries returned in step 1 are never resurrected after a successful delete)
  let pendingDels = loadPendingDeletes();
  const excludedDelIds = new Set(pendingDels);
  if (pendingDels.length) {
    const remainingDels = [];
    for (const id of pendingDels) {
      if (!(await cloudDelete(id))) remainingDels.push(id);
    }
    pendingDels = remainingDels;
    savePendingDeletes(pendingDels);
  }

  // 3. Reconcile cloud vs. local unsynced entries by timestamp (never overwrite a newer edit)
  const cloudById = new Map();
  res.entries.forEach(e => {
    const norm = normalizeEntry(e);
    if (!excludedDelIds.has(norm.id)) cloudById.set(norm.id, Object.assign(norm, { synced: true }));
  });

  for (const e of local) {
    if (excludedDelIds.has(e.id)) continue;
    if (!e.synced) {
      const c = cloudById.get(e.id);
      if (!c || (+e.t || 0) >= (+c.t || 0)) {
        if (await cloudAdd(e)) {
          e.synced = true;
          cloudById.set(e.id, Object.assign(normalizeEntry(e), { synced: true }));
        }
      }
    }
  }

  // 4. Merge: all synced cloud entries + any still-pending local entries that failed to push
  const merged = new Map(cloudById);
  for (const e of local) {
    if (!e.synced && !excludedDelIds.has(e.id)) merged.set(e.id, e);
  }
  local = sortEntries([...merged.values()].map(normalizeEntry));
  saveLocalEntries(local);
  return { entries: local, online: true, status: 'synced' };
}

async function addEntry(entry) {
  entry = normalizeEntry(entry);
  entry.id = entry.id || (Date.now() + '-' + Math.random().toString(36).slice(2, 7));
  entry.t = entry.t || Date.now();
  entry.synced = false;
  const local = loadLocalEntries(); local.push(entry); saveLocalEntries(local);
  if (SyncAuth.hasKey()) {
    try {
      if (await cloudAdd(entry)) {
        const a = loadLocalEntries(); const i = a.findIndex(x => x.id === entry.id);
        if (i >= 0) { a[i].synced = true; saveLocalEntries(a); }
        entry.synced = true;
      }
    } catch (e) {}
  }
  return entry;
}

// Edit an existing entry in place (keeps the same id; V2 logAdd upserts without duplication).
async function updateEntry(entry) {
  entry = normalizeEntry(entry);
  entry.t = Date.now();
  entry.synced = false;
  const local = loadLocalEntries();
  const i = local.findIndex(x => x.id === entry.id);
  if (i >= 0) local[i] = entry; else local.push(entry);
  saveLocalEntries(local);
  if (SyncAuth.hasKey()) {
    try {
      if (await cloudAdd(entry)) {
        const a = loadLocalEntries(); const j = a.findIndex(x => x.id === entry.id);
        if (j >= 0) { a[j].synced = true; saveLocalEntries(a); }
        entry.synced = true;
      }
    } catch (e) {}
  }
  return entry;
}

async function removeEntry(id) {
  saveLocalEntries(loadLocalEntries().filter(e => e.id !== id));
  let deletedInCloud = false;
  if (SyncAuth.hasKey()) {
    try { deletedInCloud = await cloudDelete(id); } catch (e) {}
  }
  if (!deletedInCloud) {
    const dels = loadPendingDeletes();
    if (!dels.includes(id)) { dels.push(id); savePendingDeletes(dels); }
  }
}
