// Filament Tracker — shared config, data model + POST-only authenticated cloud sync
// Loaded by filament.html (after sync-auth.js).
// Backend contract: AppsScript_Secure_V2.gs (POST with Content-Type: text/plain + JSON body).

// ---- Edit these ----
const SYNC_URL = 'https://script.google.com/macros/s/AKfycbx81DU5oNSU6yOO4Svm2EZIfXOJCv4HQwwjtXB5tmEqg4-IjSv71RJ7T9QjENk-II5I/exec';
// ?sandbox in the URL = a throwaway copy (own cloud key + local storage) for trying things out.
const SANDBOX = /[?&]sandbox\b/.test(location.search);
const SYNC_USER = SANDBOX ? 'filament-sandbox' : 'filament-tracker';
const DEFAULT_TAX_RATE = 6;        // Michigan sales tax, %
const DEFAULT_SPOOL_GRAMS = 1000;
const BRANDS = ['Bambu Lab', 'Polymaker', 'eSun', 'Elegoo', 'Sunlu', 'Overture', 'Prusament'];
const MATERIALS = ['PLA Basic', 'PLA Matte', 'PLA Silk', 'PLA Silk Multi-Color', 'PLA Silk+', 'PLA Translucent',
                   'PLA Glow', 'PLA Marble', 'PLA-CF', 'PETG Basic', 'PETG HF', 'PETG Translucent', 'ABS', 'ASA',
                   'TPU 95A', 'TPU for AMS', 'Support for PLA', 'Support for PLA/PETG', 'PVA'];
const GEAR_TYPES = { Tool: '🔧', Accessory: '🧩', Upgrade: '⬆️' };

// ---- Entry schema (backward/forward compatible) ----
// Same rules as the driving log: only ADD fields (with a default below), never rename or
// repurpose a key; bump SCHEMA_VERSION + add a migrateEntry() case for a semantic change.
// Unknown fields are preserved so an older device never wipes newer data.
// Three record kinds share one list, told apart by `kind`:
//   filament — a color/product in the catalog      (want/need flag lives here)
//   order    — a purchase: items, tax, shipments   (owns the spools it bought)
//   spool    — one physical spool: sealed → open → empty
const SCHEMA_VERSION = 1;
const DEFAULTS = {
  filament: { v: SCHEMA_VERSION, id: '', kind: 'filament', name: '', brand: 'Bambu Lab', material: 'PLA Basic',
              code: '', hex: '#cccccc', hex2: '', flag: '', notes: '', t: 0, synced: false },
  order:    { v: SCHEMA_VERSION, id: '', kind: 'order', date: '', vendor: 'Bambu Lab', items: [], shipping: 0,
              discount: 0, taxRate: DEFAULT_TAX_RATE, tax: null, shipments: [], received: '', notes: '', t: 0, synced: false,
              orderNo: '', extras: [] },
  spool:    { v: SCHEMA_VERSION, id: '', kind: 'spool', fid: '', orderId: '', status: 'sealed', grams: DEFAULT_SPOOL_GRAMS,
              cost: null, opened: '', emptied: '', notes: '', t: 0, synced: false,
              remaining: null, checked: '', onSpool: false },
  spooladj: { v: SCHEMA_VERSION, id: '', kind: 'spooladj', delta: 0, date: '', note: '', t: 0, synced: false },
  gear:     { v: SCHEMA_VERSION, id: '', kind: 'gear', name: '', type: 'Upgrade', flag: 'want', price: null, link: '', notes: '',
              got: '', t: 0, synced: false }
};
// filament.flag  = '' | 'want' | 'need' | 'suggested' (an idea: on the Shopping list but unticked)
//                  | 'norestock' (kept in stock, never suggested on the Shopping list)
// gear           = tools / accessories / upgrades wish list: type Tool|Accessory|Upgrade, flag need|want|suggested,
//                  got = date bought ('' = still wanted)
// spool.onSpool  = this roll came on its own reusable spool (not a refill), so it added one to your spools.
// spooladj       = a manual correction to the reusable-spool count (from counting your empty spools).
// spool.remaining = estimated grams left (from the spool's markings or Bambu Handy); null = not
// estimated yet (treated as full). spool.checked = date of that estimate.
// order.items[]     = { fid, qty, price (per spool, pre-tax; null = unknown), grams, onSpool (came on a spool, not a refill) }
// order.shipments[] = { number, carrier, eta, received }
// order.extras[]    = { name, qty, price } — non-filament items (reusable spools, nozzles…): count toward the
//                     order total, but never become spools or affect $/kg
// order.orderNo     = the store's order number (e.g. Bambu "us6812…")
function migrateEntry(e) {
  e = e || {};
  // if ((e.v || 1) < 2) { ...; e.v = 2; }
  return e;
}
function normalizeEntry(e) {
  e = migrateEntry(e || {});
  const def = DEFAULTS[e.kind] || DEFAULTS.filament;
  const out = {};
  for (const k in def) {
    const d = def[k];
    out[k] = (e[k] !== undefined && e[k] !== null) ? e[k] : (Array.isArray(d) ? d.slice() : d);
  }
  for (const k in e) if (!(k in out)) out[k] = e[k];
  out.v = SCHEMA_VERSION;
  return out;
}
function newId() { return Date.now() + '-' + Math.random().toString(36).slice(2, 7); }
function todayISO() { const d = new Date(); return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10); }

// ---- Local storage: entries + pending deletes ----
const LKEY = SANDBOX ? 'filamentSandboxEntries' : 'filamentEntries';
const DKEY = SANDBOX ? 'filamentSandboxDeletes' : 'filamentPendingDeletes';
function loadLocal() { try { return (JSON.parse(localStorage.getItem(LKEY)) || []).map(normalizeEntry); } catch (e) { return []; } }
function saveLocal(a) { try { localStorage.setItem(LKEY, JSON.stringify(a)); } catch (e) {} }
function loadDeletes() { try { return JSON.parse(localStorage.getItem(DKEY)) || []; } catch (e) { return []; } }
function saveDeletes(a) { try { localStorage.setItem(DKEY, JSON.stringify(a)); } catch (e) {} }

// ---- Cloud (Apps Script V2 — POST-only authenticated JSON) ----
async function cloudList() {
  const j = await SyncAuth.post(SYNC_URL, SYNC_USER, 'logList');
  if (j && j.ok && Array.isArray(j.entries)) return { ok: true, entries: j.entries };
  return { ok: false, error: (j && j.error) || 'network', authError: !!(j && j.authError) };
}
async function cloudPost(action, extra) {
  const j = await SyncAuth.post(SYNC_URL, SYNC_USER, action, extra);
  return { ok: !!(j && j.ok), error: (j && j.error) || '', authError: !!(j && j.authError) };
}
async function cloudAdd(entry) {
  const e = Object.assign({}, entry, { synced: true }); delete e._new;
  return cloudPost('logAdd', { entry: e });
}
const cloudDelete = id => cloudPost('logDelete', { id });

// Run async jobs a few at a time (Apps Script is slow; the initial import is ~80 rows).
async function runPool(items, n, fn) {
  let i = 0;
  await Promise.all(Array.from({ length: Math.min(n, items.length) }, async () => {
    while (i < items.length) { const it = items[i++]; try { await fn(it); } catch (e) {} }
  }));
}

// Store: every change is written locally first (synced:false) and pushed in the background
// when unlocked. V2 logAdd upserts in place by id; pending deletes stay queued in DKEY.
// On sync, cloud is merged with pending local edits/deletes safely by timestamp.
const Store = {
  entries: loadLocal(),
  online: null,
  authState: (typeof SyncAuth !== 'undefined' && SyncAuth.hasKey()) ? 'idle' : 'locked',
  busy: false,
  listeners: [],
  onChange(fn) { this.listeners.push(fn); },
  emit() { this.listeners.forEach(fn => fn()); },
  pendingCount() { return this.entries.filter(e => !e.synced).length + loadDeletes().length; },

  all(kind) { return this.entries.filter(e => e.kind === kind); },
  get(id) { return this.entries.find(e => e.id === id); },

  // Batch writes: put many entries + delete many ids with one save/emit/flush.
  commit(puts, dels) {
    const byId = new Map(this.entries.map(e => [e.id, e]));
    puts = (puts || []).map(e => {
      e = normalizeEntry(e); e.id = e.id || newId(); e.t = Date.now(); e.synced = false;
      const prev = byId.get(e.id);
      if (!prev || prev._new) e._new = true; else delete e._new;   // _new = never reached the cloud: no delete needed
      return e;
    });
    dels = dels || [];
    puts.forEach(e => byId.set(e.id, e));
    const cloudDels = dels.filter(id => { const p = byId.get(id); return p && !p._new; });
    dels.forEach(id => byId.delete(id));
    this.entries = [...byId.values()];
    saveLocal(this.entries);
    if (cloudDels.length) saveDeletes([...new Set([...loadDeletes(), ...cloudDels])]);
    this.emit();
    if (SyncAuth.hasKey()) this.flush();
    else { this.authState = 'locked'; this.online = false; this.emit(); }
    return puts;
  },
  put(e) { return this.commit([e])[0]; },
  remove(id) { this.commit([], [id]); },

  async flush() {
    if (!SyncAuth.hasKey()) { this.authState = 'locked'; this.online = false; this.emit(); return; }
    if (this._flushing) { this._again = true; return this._flushing; }
    this._flushing = (async () => {
      do {
        this._again = false;
        let authFailed = false;
        const dels = loadDeletes();
        await runPool(dels, 4, async id => {
          if (authFailed) return;
          const r = await cloudDelete(id);
          if (r.ok) saveDeletes(loadDeletes().filter(x => x !== id));
          else if (r.error === 'unauthorized') authFailed = true;
        });
        if (authFailed) { this.authState = 'unauthorized'; this.online = false; this.emit(); return; }
        const dirty = this.entries.filter(e => !e.synced);
        await runPool(dirty, 4, async e => {
          if (authFailed) return;
          const snapT = e.t;
          // V2 backend upserts in place by id (no delete-then-add window)
          const r = await cloudAdd(e);
          if (r.ok) {
            const cur = this.get(e.id);
            if (cur) delete cur._new;
            if (cur && cur.t === snapT) cur.synced = true;
            this.emit();
          } else if (r.error === 'unauthorized') {
            authFailed = true;
          }
        });
        if (authFailed) { this.authState = 'unauthorized'; this.online = false; }
        saveLocal(this.entries);
        this.emit();
      } while (this._again);
    })().finally(() => { this._flushing = null; });
    return this._flushing;
  },

  async sync() {
    if (!SyncAuth.hasKey()) {
      this.authState = 'locked';
      this.online = false;
      this.busy = false;
      this.emit();
      return;
    }
    this.busy = true; this.emit();
    try {
      let listRes = await cloudList();
      if (!listRes.ok) {
        this.online = false;
        this.authState = listRes.error === 'unauthorized' ? 'unauthorized' : 'offline';
        this.busy = false; this.emit();
        return;
      }
      let cloud = listRes.entries;
      // Keep whichever copy has the newer timestamp before pushing pending local edits.
      const cloudById = new Map(cloud.map(e => [e.id, e]));
      let dropped = false;
      this.entries = this.entries.map(e => {
        const c = cloudById.get(e.id);
        if (!e.synced && c && (+c.t || 0) > (+e.t || 0)) { dropped = true; return Object.assign(normalizeEntry(c), { synced: true }); }
        return e;
      });
      if (dropped) saveLocal(this.entries);
      if (this.pendingCount()) {
        await this.flush();
        if (this.authState === 'unauthorized') { this.busy = false; this.emit(); return; }
        const postFlush = await cloudList();
        if (postFlush.ok) cloud = postFlush.entries;
      }
      this.syncedAt = Date.now();
      this.online = true;
      this.authState = 'synced';
      const pendingDel = new Set(loadDeletes());
      const byId = new Map();
      cloud.forEach(e => { if (!pendingDel.has(e.id)) byId.set(e.id, Object.assign(normalizeEntry(e), { synced: true })); });
      this.entries.forEach(e => { if (!e.synced) byId.set(e.id, e); });
      this.entries = [...byId.values()];
      saveLocal(this.entries);
    } catch (e) {
      this.online = false;
      this.authState = 'offline';
    }
    this.busy = false; this.emit();
  }
};

// ---- Derived data ----
const money = n => (n == null || isNaN(n)) ? '—' : '$' + (+n).toFixed(2);
const round2 = n => Math.round(n * 100) / 100;

function orderTotals(o) {
  let filSub = 0, extras = 0, unknown = 0, spools = 0;
  (o.items || []).forEach(it => {
    const q = +it.qty || 0; spools += q;
    if (it.price == null || it.price === '') unknown += q; else filSub += q * (+it.price);
  });
  (o.extras || []).forEach(x => { extras += (+x.qty || 0) * (+x.price || 0); });
  const subtotal = filSub + extras;
  const discount = +o.discount || 0, shipping = +o.shipping || 0;
  const tax = (o.tax != null && o.tax !== '') ? +o.tax : round2(Math.max(0, subtotal - discount) * (+o.taxRate || 0) / 100);
  const total = round2(subtotal - discount + shipping + tax);
  // Landed-cost factor spreads discount, shipping and tax across item prices (filament and extras alike).
  const factor = subtotal > 0 ? total / subtotal : 1;
  return { subtotal: round2(subtotal), filSub: round2(filSub), extras: round2(extras), discount, shipping, tax, total, factor, unknown, spools };
}
function orderReceived(o) {
  if (o.received) return o.received;
  const sh = o.shipments || [];
  if (sh.length && sh.every(s => s.received)) return sh.map(s => s.received).sort().pop();
  return '';
}
function orderEta(o) {
  const etas = (o.shipments || []).filter(s => !s.received && s.eta).map(s => s.eta).sort();
  return etas.length ? etas[etas.length - 1] : '';
}

// Make an order's spools match its items: add missing, drop extra sealed ones, refresh costs.
// Open/empty spools are never deleted (they're history). Returns { puts, dels } for Store.commit.
function reconcileOrderSpools(order, entries) {
  const T = orderTotals(order);
  const linked = entries.filter(e => e.kind === 'spool' && e.orderId === order.id);
  const want = new Map();
  (order.items || []).forEach(it => {
    if (!it.fid) return;
    const w = want.get(it.fid) || [];
    for (let i = 0; i < (+it.qty || 0); i++) w.push(it);
    want.set(it.fid, w);
  });
  const puts = [], dels = [];
  const fids = new Set([...want.keys(), ...linked.map(s => s.fid)]);
  const rank = { sealed: 0, open: 1, empty: 2 };
  fids.forEach(fid => {
    const items = want.get(fid) || [];
    const have = linked.filter(s => s.fid === fid).sort((a, b) => rank[b.status] - rank[a.status]); // keep used ones first
    have.forEach((s, i) => {
      if (i < items.length) {
        const it = items[i];
        const cost = (it.price == null || it.price === '') ? null : round2(+it.price * T.factor);
        const grams = +it.grams || DEFAULT_SPOOL_GRAMS;
        const onSpool = !!it.onSpool;
        if (s.cost !== cost || s.grams !== grams || !!s.onSpool !== onSpool) puts.push(Object.assign({}, s, { cost, grams, onSpool }));
      } else if (s.status === 'sealed') dels.push(s.id);
    });
    for (let i = have.length; i < items.length; i++) {
      const it = items[i];
      puts.push({ kind: 'spool', id: newId() + i, fid, orderId: order.id, status: 'sealed', onSpool: !!it.onSpool,
        grams: +it.grams || DEFAULT_SPOOL_GRAMS,
        cost: (it.price == null || it.price === '') ? null : round2(+it.price * T.factor) });
    }
  });
  return { puts, dels };
}

// Grams left on a spool: 0 when used up, the latest estimate when there is one, else full.
function spoolLeft(s) {
  if (s.status === 'empty') return 0;
  const g = +s.grams || DEFAULT_SPOOL_GRAMS;
  return s.remaining == null || s.remaining === '' ? g : Math.max(0, Math.min(g, +s.remaining));
}
function spoolPct(s) { return Math.round(spoolLeft(s) / (+s.grams || DEFAULT_SPOOL_GRAMS) * 100); }

// Per-filament stock summary. gramsLeft = estimated filament on hand (sealed + open, not incoming);
// openPcts = % left on each open spool, lowest first.
function stockFor(fid, entries) {
  const orders = new Map(entries.filter(e => e.kind === 'order').map(o => [o.id, o]));
  // sealedRefill / incomingRefill = rolls with no spool of their own yet (they'll each need one when opened)
  const r = { incoming: 0, sealed: 0, open: 0, empty: 0, spools: [], gramsLeft: 0, openPcts: [], sealedRefill: 0, incomingRefill: 0 };
  entries.forEach(s => {
    if (s.kind !== 'spool' || s.fid !== fid) return;
    r.spools.push(s);
    const o = orders.get(s.orderId);
    if (s.status === 'empty') r.empty++;
    else if (o && !orderReceived(o)) { r.incoming++; if (!s.onSpool) r.incomingRefill++; }
    else {
      if (s.status === 'sealed' && !s.onSpool) r.sealedRefill++;
      r[s.status === 'open' ? 'open' : 'sealed']++;
      r.gramsLeft += spoolLeft(s);
      if (s.status === 'open') r.openPcts.push(spoolPct(s));
    }
  });
  r.openPcts.sort((a, b) => a - b);
  r.onHand = r.sealed + r.open;
  r.needSpool = r.sealedRefill + r.incomingRefill;
  return r;
}
// Reusable-spool count. Owned = spools bought on their own (received "Other items" with "spool" in the
// name) + rolls that came on a spool + manual corrections. Every open roll sits on one, and a sealed roll
// that came on a spool has one in its box; the rest are empty and ready. Refills (sealed or on the way)
// will each need an empty spool when opened (only refills you already have count as waiting; ones on the way
// are counted separately). Marking a roll Used up frees its spool automatically.
const isSpoolItem = x => /spool/i.test(x && x.name || '');
function spoolInventory(entries) {
  const orders = new Map(entries.filter(e => e.kind === 'order').map(o => [o.id, o]));
  const r = { bought: 0, cameOnSpool: 0, adjust: 0, holding: 0, boxed: 0, waiting: 0, waitingNames: [],
              arriving: 0, arrivingNames: [], incomingWithSpool: 0, incomingBought: 0 };
  orders.forEach(o => {
    const n = (o.extras || []).filter(isSpoolItem).reduce((a, x) => a + (+x.qty || 0), 0);
    if (orderReceived(o)) r.bought += n; else r.incomingBought += n;
  });
  const names = new Map(entries.filter(e => e.kind === 'filament').map(f => [f.id, f.name]));
  entries.forEach(e => {
    if (e.kind === 'spooladj') { r.adjust += +e.delta || 0; return; }
    if (e.kind !== 'spool' || e.status === 'empty' && !e.onSpool) return;
    const o = orders.get(e.orderId), inc = !!(o && !orderReceived(o));
    if (inc) { if (e.onSpool) r.incomingWithSpool++; else { r.arriving++; r.arrivingNames.push(names.get(e.fid)); } return; }
    if (e.onSpool) r.cameOnSpool++;
    if (e.status === 'open') r.holding++;
    else if (e.status === 'sealed') { if (e.onSpool) r.boxed++; else { r.waiting++; r.waitingNames.push(names.get(e.fid)); } }
  });
  r.total = r.bought + r.cameOnSpool + r.adjust;
  r.empty = r.total - r.holding - r.boxed;
  // waiting = refills you have now with no spool; arriving = refills still on the way.
  r.shortNow = Math.max(0, r.waiting - r.empty);
  r.short = Math.max(0, r.waiting + r.arriving - r.empty - r.incomingBought);   // once everything on order arrives
  return r;
}

function spoolIncoming(s, entries) {
  const o = s.orderId && entries.find(e => e.id === s.orderId);
  return !!(o && !orderReceived(o) && s.status !== 'empty');
}

// Tracking links by carrier (auto-detected from the number when not given).
function detectCarrier(num) {
  const n = String(num || '').replace(/\s/g, '');
  if (/^1Z/i.test(n)) return 'UPS';
  if (/^(94|93|92|95)\d{18,20}$/.test(n) || /^[A-Z]{2}\d{9}US$/i.test(n)) return 'USPS';
  if (/^\d{12}$|^\d{15}$|^\d{20}$/.test(n)) return 'FedEx';
  return '';
}
function trackingUrl(num, carrier) {
  const n = encodeURIComponent(String(num || '').replace(/\s/g, ''));
  switch (carrier || detectCarrier(num)) {
    case 'UPS': return 'https://www.ups.com/track?tracknum=' + n;
    case 'FedEx': return 'https://www.fedex.com/fedextrack/?trknbr=' + n;
    case 'USPS': return 'https://tools.usps.com/go/TrackConfirmAction?tLabels=' + n;
    default: return 'https://www.google.com/search?q=' + n;
  }
}

function swatchCss(f) {
  if (!f) return '#ccc';
  return f.hex2 ? `linear-gradient(135deg, ${f.hex} 0%, ${f.hex} 30%, ${f.hex2} 70%, ${f.hex2} 100%)` : f.hex;
}
function sortFilaments(a) {
  return a.slice().sort((x, y) => (x.brand || '').localeCompare(y.brand || '') || (x.material || '').localeCompare(y.material || '')
    || String(x.code || '').localeCompare(String(y.code || ''), undefined, { numeric: true }) || x.name.localeCompare(y.name));
}
