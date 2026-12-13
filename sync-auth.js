// Shared private passcode authentication + POST-only cloud sync helper
// Used by Driving Log, Driving Dashboard, Filament Tracker, SOS Practice & Practice Dashboard.
// Never embeds credentials and never reads passcodes from URL parameters or hash fragments.
(function (global) {
  'use strict';

  const STORAGE_KEY = 'rbSyncPasscode';
  let lastError = '';
  const listeners = [];

  function getKey() {
    try {
      const s = sessionStorage.getItem(STORAGE_KEY);
      if (s) return s;
    } catch (e) {}
    try {
      const l = localStorage.getItem(STORAGE_KEY);
      if (l) return l;
    } catch (e) {}
    return '';
  }

  function hasKey() {
    return getKey().length > 0;
  }

  function isRemembered() {
    try { return !!localStorage.getItem(STORAGE_KEY); } catch (e) { return false; }
  }

  function setKey(passcode, remember) {
    const clean = String(passcode || '').trim();
    lastError = '';
    try { sessionStorage.removeItem(STORAGE_KEY); } catch (e) {}
    try { localStorage.removeItem(STORAGE_KEY); } catch (e) {}
    if (clean) {
      if (remember !== false) {
        try { localStorage.setItem(STORAGE_KEY, clean); } catch (e) {}
      } else {
        try { sessionStorage.setItem(STORAGE_KEY, clean); } catch (e) {}
      }
    }
    notify();
  }

  function lock() {
    lastError = '';
    try { sessionStorage.removeItem(STORAGE_KEY); } catch (e) {}
    try { localStorage.removeItem(STORAGE_KEY); } catch (e) {}
    notify();
  }

  function onChange(fn) {
    if (typeof fn === 'function') listeners.push(fn);
  }

  function notify() {
    listeners.forEach(fn => { try { fn(); } catch (e) {} });
  }

  // POST JSON using text/plain (CORS simple request, browser-compatible with Apps Script redirects)
  async function post(url, user, action, extra) {
    if (!url) return { ok: false, error: 'disabled', authError: false };
    const secret = getKey();
    if (!secret) {
      return { ok: false, error: 'locked', authError: true };
    }
    const payload = Object.assign({}, extra || {}, { secret, user, action });
    try {
      const resp = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'text/plain;charset=utf-8' },
        body: JSON.stringify(payload),
      });
      const j = await resp.json();
      if (j && j.ok) {
        lastError = '';
        return j;
      }
      const err = (j && j.error) ? String(j.error) : 'server_error';
      if (err === 'unauthorized') {
        lastError = 'unauthorized';
        return { ok: false, error: 'unauthorized', authError: true };
      }
      return { ok: false, error: err, authError: false };
    } catch (e) {
      return { ok: false, error: 'network', authError: false };
    }
  }

  // ---- Clean private passcode modal (<dialog>) ----
  function ensureDialog() {
    let dlg = document.getElementById('sa-dialog');
    if (dlg) return dlg;
    if (!document.getElementById('sa-styles')) {
      const st = document.createElement('style');
      st.id = 'sa-styles';
      st.textContent = `
        #sa-dialog{border:none;border-radius:14px;padding:0;width:min(380px,calc(100vw - 28px));background:#fff;color:#1f2733;box-shadow:0 12px 36px rgba(0,0,0,.28);font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;}
        #sa-dialog::backdrop{background:rgba(15,23,42,.52);}
        #sa-dialog .sa-in{padding:20px;}
        #sa-dialog h3{margin:0 0 6px;font-size:1.1rem;}
        #sa-dialog p{margin:0 0 12px;font-size:.86rem;color:#556;line-height:1.45;}
        #sa-dialog input[type="password"]{width:100%;box-sizing:border-box;padding:11px 12px;font-size:16px;border:1px solid #cbd5e1;border-radius:9px;background:#fff;color:#111;}
        #sa-dialog .sa-rem{display:flex;align-items:center;gap:8px;margin-top:10px;font-size:.86rem;color:#334;cursor:pointer;}
        #sa-dialog .sa-err{color:#c62828;font-size:.82rem;margin-top:8px;min-height:1.1em;}
        #sa-dialog .sa-btns{display:flex;gap:8px;margin-top:14px;justify-content:flex-end;}
        #sa-dialog button{padding:9px 15px;border-radius:9px;border:1px solid #cbd5e1;background:#f8fafc;color:#1f2733;font:600 .9rem inherit;cursor:pointer;}
        #sa-dialog button.sa-pri{background:#0056b3;border-color:#0056b3;color:#fff;}
        .sa-inline-btn{background:none;border:none;color:inherit;text-decoration:underline;cursor:pointer;font:inherit;padding:0 2px;opacity:.9;}
        .sa-inline-btn:hover{opacity:1;}
        @media (prefers-color-scheme: dark){
          #sa-dialog{background:#1e293b;color:#f1f5f9;}
          #sa-dialog p,#sa-dialog .sa-rem{color:#cbd5e1;}
          #sa-dialog input[type="password"]{background:#0f172a;color:#f8fafc;border-color:#475569;}
          #sa-dialog button{background:#334155;color:#f1f5f9;border-color:#475569;}
        }
      `;
      document.head.appendChild(st);
    }
    dlg = document.createElement('dialog');
    dlg.id = 'sa-dialog';
    dlg.innerHTML = `
      <form class="sa-in" id="sa-form" method="dialog">
        <h3>🔑 Unlock Cloud Sync</h3>
        <p>Enter your private sync passcode. Without it, everything still works and stays saved on this device.</p>
        <input type="password" id="sa-input" autocomplete="current-password" placeholder="Sync passcode" aria-label="Sync passcode">
        <label class="sa-rem"><input type="checkbox" id="sa-remember" checked> Remember on this device</label>
        <div class="sa-err" id="sa-err" role="alert"></div>
        <div class="sa-btns">
          <button type="button" id="sa-cancel">Cancel</button>
          <button type="submit" class="sa-pri" id="sa-submit">Unlock</button>
        </div>
      </form>`;
    document.body.appendChild(dlg);
    dlg.querySelector('#sa-cancel').addEventListener('click', () => {
      dlg.querySelector('#sa-input').value = '';
      dlg.close('cancel');
    });
    dlg.addEventListener('close', () => {
      const inp = dlg.querySelector('#sa-input');
      if (inp) inp.value = '';
    });
    return dlg;
  }

  function openDialog(onUnlock) {
    const dlg = ensureDialog();
    const form = dlg.querySelector('#sa-form');
    const inp = dlg.querySelector('#sa-input');
    const rem = dlg.querySelector('#sa-remember');
    const err = dlg.querySelector('#sa-err');
    inp.value = '';
    rem.checked = hasKey() ? isRemembered() : true;
    err.textContent = lastError === 'unauthorized' ? 'Previous passcode was rejected. Please re-enter.' : '';

    form.onsubmit = (ev) => {
      ev.preventDefault();
      const val = inp.value.trim();
      if (!val) {
        err.textContent = 'Enter a passcode to unlock cloud sync.';
        inp.focus();
        return;
      }
      setKey(val, rem.checked);
      inp.value = '';
      dlg.close('ok');
      if (typeof onUnlock === 'function') onUnlock();
    };

    if (typeof dlg.showModal === 'function') {
      if (!dlg.open) dlg.showModal();
    } else {
      const val = global.prompt('Enter your private sync passcode:');
      if (val && val.trim()) {
        setKey(val.trim(), true);
        if (typeof onUnlock === 'function') onUnlock();
      }
      return;
    }
    setTimeout(() => inp.focus(), 30);
  }

  // Render consistent status + Unlock / Refresh / Lock links inside an app's #sync-status element
  function renderStatus(el, opts) {
    if (!el) return;
    const o = opts || {};
    const state = o.state || (hasKey() ? 'synced' : 'locked');
    const msg = o.message || '';
    const parts = [];
    if (msg) parts.push(document.createTextNode(msg));

    const addSep = () => { if (parts.length) parts.push(document.createTextNode(' · ')); };
    const mkBtn = (label, id, fn) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'sa-inline-btn';
      if (id) b.id = id;
      b.textContent = label;
      b.onclick = fn;
      return b;
    };

    if (state === 'locked') {
      addSep();
      parts.push(mkBtn('Unlock sync', 'sync-unlock', () => openDialog(o.onUnlock)));
    } else if (state === 'unauthorized') {
      addSep();
      parts.push(mkBtn('Re-enter passcode', 'sync-unlock', () => openDialog(o.onUnlock)));
      addSep();
      parts.push(mkBtn('Lock', 'sync-lock', () => { lock(); if (o.onLock) o.onLock(); }));
    } else {
      if (typeof o.onRefresh === 'function') {
        addSep();
        parts.push(mkBtn(o.refreshLabel || 'Refresh', 'sync-now', o.onRefresh));
      }
      addSep();
      parts.push(mkBtn('Lock', 'sync-lock', () => { lock(); if (o.onLock) o.onLock(); }));
    }

    el.innerHTML = '';
    parts.forEach(n => el.appendChild(n));
  }

  global.SyncAuth = {
    getKey,
    hasKey,
    isRemembered,
    setKey,
    lock,
    post,
    openDialog,
    renderStatus,
    onChange,
    get lastError() { return lastError; },
  };
})(window);
