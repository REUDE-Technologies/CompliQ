'use strict';
/*
 * Clients tab (organizations other than REUDE): the organization's clients, which client each turbine belongs to,
 * and each turbine's report cover photo. Both appear on the turbine's inspection report.
 *   GET/POST /api/clients, PATCH/DELETE /api/clients/:id                     (changes: Administrator)
 *   PUT /api/turbines/:id/client, PUT/GET/DELETE /api/turbines/:id/cover     (changes: roles that edit fleet data)
 * dashboard.js opens it with { orgQuery, onTurbine } so the report picks up changes without a reload.
 */
(() => {
  const MANAGE_ROLES = ['Administrator'];
  const FLEET_ROLES = ['Administrator', 'Fleet Operator', 'Maintenance Engineer', 'Site Manager', 'Editor'];
  const MAX_COVER_BYTES = 5_000_000;
  const S = { ctx: {}, clients: [], turbines: [], covers: new Map(), editing: null, busy: false };

  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const $ = (sel, root = document) => root.querySelector(sel);
  const api = (route, options) => window.CompliQApi.request(route, options);
  const user = () => { try { return JSON.parse(localStorage.getItem('compliq_session') || 'null') || {}; } catch (_) { return {}; } };
  const canManage = () => { const u = user(); return !!(u.globalAdmin || MANAGE_ROLES.includes(u.role)); };
  const canAssign = () => { const u = user(); return !!(u.globalAdmin || FLEET_ROLES.includes(u.role)); };
  const toast = (msg, kind) => (typeof window.showToast === 'function' ? window.showToast(msg, kind) : console.log(msg));
  const base = () => String(window.COMPLIQ_API_BASE_URL || '').replace(/\/$/, '');
  const authHeaders = () => {
    const token = sessionStorage.getItem(window.CompliQApi?.tokenKey || 'compliq_api_token');
    return { ...(token ? { Authorization: `Bearer ${token}` } : {}), 'X-Requested-With': 'compliq' };
  };
  const q = () => S.ctx.orgQuery || '';
  const withQ = (route) => route + q();

  // ---------------------------------------------------------------- loading
  async function open(ctx = {}) {
    S.ctx = ctx;
    const root = $('#clients-root');
    if (!root) return;
    if (!root.dataset.ready) shell(root);
    await load();
  }

  function shell(root) {
    root.dataset.ready = '1';
    root.innerHTML = `<div class="cl-shell">
      <div class="panel cl-panel">
        <div class="panel-header"><div><h3>Clients</h3>
          <p>The companies you inspect turbines for. A turbine's client is shown on the cover and details page of its report.</p></div></div>
        <div class="panel-body">
          <form class="cl-add" id="cl-add" hidden>
            <input class="insp-select cl-input" id="cl-add-name" maxlength="120" placeholder="Client name, e.g. ABT" aria-label="New client name" autocomplete="off">
            <button class="view-btn" type="submit">Add client</button>
          </form>
          <div id="cl-list" class="cl-list"><p class="insp-muted">Loading…</p></div>
        </div>
      </div>
      <div class="panel cl-panel">
        <div class="panel-header"><div><h3>Turbines</h3>
          <p>Choose each turbine's client and the photo on its report cover (JPEG or PNG, up to 5 MB; a wide 16:9 drone shot looks best).</p></div>
          <button class="view-btn" id="cl-refresh" type="button">Refresh</button></div>
        <div class="panel-body table-panel"><div id="cl-turbines"><p class="insp-muted">Loading…</p></div></div>
      </div>
    </div>`;
    $('#cl-add').addEventListener('submit', (e) => { e.preventDefault(); addClient(); });
    $('#cl-refresh').addEventListener('click', () => load());
  }

  async function load() {
    try {
      const [c, t] = await Promise.all([api(withQ('/clients')), api(withQ('/turbines'))]);
      S.clients = c.clients || [];
      S.turbines = t.turbines || [];
    } catch (err) {
      $('#cl-list').innerHTML = `<p class="insp-muted">${esc(err.message || 'Clients could not load.')}</p>`;
      $('#cl-turbines').innerHTML = '';
      return;
    }
    render();
  }

  // ---------------------------------------------------------------- clients
  function render() {
    $('#cl-add').hidden = !canManage();
    renderClients();
    renderTurbines();
  }

  function renderClients() {
    const list = $('#cl-list');
    if (!S.clients.length) {
      list.innerHTML = `<p class="insp-muted">${canManage() ? 'No clients yet. Add the first one above.' : 'No clients yet. Your Administrator can add them.'}</p>`;
      return;
    }
    list.innerHTML = S.clients.map((c) => {
      const count = Number(c.turbines) || 0;
      const meta = `${count} turbine${count === 1 ? '' : 's'}`;
      if (S.editing === c.id) {
        return `<div class="cl-row" data-id="${esc(c.id)}">
          <input class="insp-select cl-input" data-role="rename" maxlength="120" value="${esc(c.name)}" aria-label="Client name">
          <span class="cl-actions"><button class="view-btn" data-act="save" type="button">Save</button>
          <button class="view-btn cl-quiet" data-act="cancel" type="button">Cancel</button></span></div>`;
      }
      return `<div class="cl-row" data-id="${esc(c.id)}">
        <span class="cl-name">${esc(c.name)}</span><span class="insp-muted">${meta}</span>
        ${canManage() ? `<span class="cl-actions"><button class="view-btn cl-quiet" data-act="rename" type="button">Rename</button>
          <button class="view-btn cl-danger" data-act="delete" type="button">Delete</button></span>` : ''}</div>`;
    }).join('');
    list.querySelectorAll('[data-act]').forEach((b) => b.addEventListener('click', () => clientAction(b.closest('.cl-row').dataset.id, b.dataset.act)));
    const input = list.querySelector('[data-role="rename"]');
    if (input) {
      input.focus();
      input.select();
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') clientAction(S.editing, 'save');
        if (e.key === 'Escape') clientAction(S.editing, 'cancel');
      });
    }
  }

  async function guarded(job) {
    if (S.busy) return;
    S.busy = true;
    try { await job(); } catch (err) { toast(err.message || 'That did not work. Please try again.', 'error'); } finally { S.busy = false; }
  }

  function addClient() {
    const input = $('#cl-add-name');
    const name = input.value.trim();
    if (!name) { input.focus(); return; }
    guarded(async () => {
      await api(withQ('/clients'), { method: 'POST', body: JSON.stringify({ name }) });
      input.value = '';
      toast(`Added ${name}.`);
      await load();
    });
  }

  function clientAction(id, act) {
    const client = S.clients.find((c) => c.id === id);
    if (!client) return;
    if (act === 'rename') { S.editing = id; renderClients(); return; }
    if (act === 'cancel') { S.editing = null; renderClients(); return; }
    if (act === 'save') {
      const name = $('#cl-list [data-role="rename"]')?.value.trim() || '';
      if (!name || name === client.name) { S.editing = null; renderClients(); return; }
      guarded(async () => {
        await api(`/clients/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify({ name }) });
        S.editing = null;
        toast(`Renamed to ${name}.`);
        await load();
        syncReport();
      });
      return;
    }
    if (act === 'delete') {
      const count = Number(client.turbines) || 0;
      const note = count ? ` Its ${count} turbine${count === 1 ? '' : 's'} will have no client.` : '';
      if (!window.confirm(`Delete the client ${client.name}?${note}`)) return;
      guarded(async () => {
        await api(`/clients/${encodeURIComponent(id)}`, { method: 'DELETE' });
        toast(`Deleted ${client.name}.`);
        await load();
        syncReport();
      });
    }
  }

  // ---------------------------------------------------------------- turbines
  function renderTurbines() {
    const wrap = $('#cl-turbines');
    const fleetOnly = (S.ctx.fleetOnly || []).filter(Boolean);
    const note = fleetOnly.length
      ? `<p class="insp-muted cl-note">${esc(fleetOnly.join(', '))} ${fleetOnly.length === 1 ? 'is' : 'are'} only in the fleet list. A client and cover photo can be set once the turbine is published from Inspection Studio.</p>`
      : '';
    if (!S.turbines.length) {
      wrap.innerHTML = `<p class="insp-muted cl-note">No turbines yet. They appear here once an inspection is published from Inspection Studio.</p>${note}`;
      return;
    }
    const assign = canAssign();
    const options = (sel) => `<option value="">No client</option>` + S.clients.map((c) =>
      `<option value="${esc(c.id)}"${c.id === sel ? ' selected' : ''}>${esc(c.name)}</option>`).join('');
    wrap.innerHTML = `<table class="data-table cl-table"><thead><tr><th>Turbine</th><th>Client</th><th>Report cover photo</th><th></th></tr></thead><tbody>
      ${S.turbines.map((t) => `<tr data-id="${esc(t.id)}">
        <td><strong>${esc(t.code)}</strong>${t.name && t.name !== t.code ? ` <span class="insp-muted">${esc(t.name)}</span>` : ''}
          <div class="insp-muted">${esc([t.manufacturer, t.model].filter(Boolean).join(' ') || '—')}${t.site ? ` · ${esc(t.site)}` : ''}</div></td>
        <td>${assign ? `<select class="insp-select" data-role="client" aria-label="Client of ${esc(t.code)}">${options(t.client_id)}</select>`
          : esc(t.client_name || '—')}</td>
        <td><div class="cl-thumb" data-role="thumb">${t.has_cover ? '<span class="insp-muted">Loading…</span>' : '<span class="insp-muted">No photo</span>'}</div></td>
        <td>${assign ? `<div class="cl-actions"><label class="view-btn cl-upload">${t.has_cover ? 'Replace' : 'Upload'} photo
            <input type="file" accept="image/jpeg,image/png" data-role="file" hidden></label>
          ${t.has_cover ? '<button class="view-btn cl-danger" data-act="remove" type="button">Remove</button>' : ''}</div>` : ''}</td>
      </tr>`).join('')}</tbody></table>${note}`;
    wrap.querySelectorAll('tr[data-id]').forEach((row) => {
      const id = row.dataset.id;
      row.querySelector('[data-role="client"]')?.addEventListener('change', (e) => setClient(id, e.target.value || null, e.target));
      row.querySelector('[data-role="file"]')?.addEventListener('change', (e) => { const f = e.target.files?.[0]; e.target.value = ''; if (f) uploadCover(id, f); });
      row.querySelector('[data-act="remove"]')?.addEventListener('click', () => removeCover(id));
      const t = S.turbines.find((x) => x.id === id);
      if (t?.has_cover) showThumb(row, id);
    });
  }

  function setClient(id, clientId, select) {
    const t = S.turbines.find((x) => x.id === id);
    const before = t?.client_id || '';
    guarded(async () => {
      try {
        await api(`/turbines/${encodeURIComponent(id)}/client`, { method: 'PUT', body: JSON.stringify({ client_id: clientId }) });
      } catch (err) { select.value = before; throw err; }
      const name = S.clients.find((c) => c.id === clientId)?.name || '';
      toast(clientId ? `${t?.code || 'Turbine'} now belongs to ${name}.` : `${t?.code || 'Turbine'} has no client now.`);
      await load();
      syncReport();
    });
  }

  async function coverUrl(id, fresh) {
    if (!fresh && S.covers.has(id)) return S.covers.get(id);
    const res = await fetch(`${base()}/api/turbines/${encodeURIComponent(id)}/cover`, { headers: authHeaders(), credentials: 'same-origin', cache: fresh ? 'reload' : 'default' });
    if (!res.ok) throw new Error('The cover photo could not load.');
    const url = URL.createObjectURL(await res.blob());
    if (S.covers.has(id)) URL.revokeObjectURL(S.covers.get(id));
    S.covers.set(id, url);
    return url;
  }

  function showThumb(row, id, fresh = false) {
    const box = row.querySelector('[data-role="thumb"]');
    coverUrl(id, fresh)
      .then((url) => { if (box.isConnected) box.innerHTML = `<img src="${url}" alt="Report cover photo">`; })
      .catch(() => { if (box.isConnected) box.innerHTML = '<span class="insp-muted">Photo unavailable</span>'; });
  }

  function uploadCover(id, file) {
    if (!['image/jpeg', 'image/png'].includes(file.type)) { toast('The cover photo must be a JPEG or PNG image.', 'error'); return; }
    if (file.size > MAX_COVER_BYTES) { toast('The photo is over 5 MB. Please use a smaller one.', 'error'); return; }
    guarded(async () => {
      const res = await fetch(`${base()}/api/turbines/${encodeURIComponent(id)}/cover`, {
        method: 'PUT', body: file, credentials: 'same-origin', headers: { ...authHeaders(), 'Content-Type': file.type }
      });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || `Upload failed (${res.status}).`);
      if (S.covers.has(id)) { URL.revokeObjectURL(S.covers.get(id)); S.covers.delete(id); }
      toast('Cover photo saved. It appears on this turbine\'s report.');
      await load();
      syncReport();
    });
  }

  function removeCover(id) {
    const t = S.turbines.find((x) => x.id === id);
    if (!window.confirm(`Remove the report cover photo of ${t?.code || 'this turbine'}?`)) return;
    guarded(async () => {
      await api(`/turbines/${encodeURIComponent(id)}/cover`, { method: 'DELETE' });
      if (S.covers.has(id)) { URL.revokeObjectURL(S.covers.get(id)); S.covers.delete(id); }
      toast('Cover photo removed.');
      await load();
      syncReport();
    });
  }

  /** Hand the new client / cover state to the dashboard's fleet list, which the report reads. */
  function syncReport() {
    if (typeof S.ctx.onTurbine !== 'function') return;
    for (const t of S.turbines) {
      S.ctx.onTurbine(t.id, { clientId: t.client_id || null, clientName: t.client_name || '', hasCover: !!t.has_cover });
    }
  }

  window.CompliQClients = { open };
})();
