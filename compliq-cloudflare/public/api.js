'use strict';

(() => {
  const base = String(window.COMPLIQ_API_BASE_URL || '').replace(/\/$/, '');
  const TOKEN_KEY = 'compliq_api_token';

  async function send(route, options = {}) {
    const headers = new Headers(options.headers || {});
    if (options.body !== undefined && !(options.body instanceof FormData)) headers.set('Content-Type', 'application/json');
    const token = sessionStorage.getItem(TOKEN_KEY);
    if (token) headers.set('Authorization', `Bearer ${token}`);
    headers.set('X-Requested-With', 'compliq');
    const response = await fetch(`${base}/api${route}`, { ...options, headers, credentials: 'same-origin' });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      if (response.status === 401) sessionStorage.removeItem(TOKEN_KEY);
      // Temporary password (new organization operator, or reset by an admin): send the user to set a new one.
      if (response.status === 403 && payload.code === 'PASSWORD_CHANGE_REQUIRED' && !/account(\.html)?$/.test(location.pathname)) {
        location.href = 'account.html';
      }
      const error = new Error(payload.error || `API request failed (${response.status}).`);
      error.status = response.status;
      throw error;
    }
    return { payload, response };
  }

  async function request(route, options = {}) {
    return (await send(route, options)).payload;
  }

  /** Same as request(), plus the response's ETag (the data store's version), for saving back with If-Match. */
  async function requestWithEtag(route, options = {}) {
    const { payload, response } = await send(route, options);
    return { data: payload, etag: response.headers.get('etag') };
  }

  async function login(credentials) {
    const result = await request('/auth/login', { method: 'POST', body: JSON.stringify(credentials) });
    // A login can answer { choose: [...] } (several accounts for this email) without signing in yet.
    if (result.token) sessionStorage.setItem(TOKEN_KEY, result.token);
    return result;
  }

  // Copies of server data that pages keep in this browser. Signing out removes them so the next person on this
  // computer cannot read them. REUDE's own fleet ('reude_fleet_db' with no suffix) lives only in this browser and
  // is never removed here; neither are solar stores, CAT overrides or saved anomaly boxes.
  const SERVER_CACHE_KEYS = ['compliq_users', 'compliq_orgs', 'compliq_admin_overview_cache'];
  const SERVER_CACHE_PREFIXES = ['reude_fleet_db:'];

  function clearServerCaches() {
    try {
      for (const key of SERVER_CACHE_KEYS) localStorage.removeItem(key);
      for (let i = localStorage.length - 1; i >= 0; i--) {
        const key = localStorage.key(i);
        if (key && SERVER_CACHE_PREFIXES.some(prefix => key.startsWith(prefix))) localStorage.removeItem(key);
      }
    } catch (_) {}
  }

  async function logout() {
    // Pages navigate away right after calling this, often without waiting. keepalive lets the request finish after
    // the page is gone, and the token is dropped straight away (sessionStorage outlives a same-tab navigation).
    const done = request('/auth/logout', { method: 'POST', keepalive: true }).catch(() => {});
    sessionStorage.removeItem(TOKEN_KEY);
    clearServerCaches();
    await done;
  }

  window.CompliQApi = {
    request,
    requestWithEtag,
    login,
    logout,
    hasSession: () => Boolean(sessionStorage.getItem(TOKEN_KEY)),
    tokenKey: TOKEN_KEY
  };
})();
