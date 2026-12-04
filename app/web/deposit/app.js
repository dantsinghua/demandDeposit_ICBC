'use strict';
(() => {
  const base = '/deposit';
  const $ = id => document.getElementById(id);
  const routePattern = /^#rates(?:\/(?:batches|institutions|letter\/[a-f0-9]{32}(?:\/account\/\d+)?|batch\/[a-f0-9]{32}))?$/;
  const cleanHash = hash => routePattern.test(hash) ? hash : '#rates';
  let session = null, expiryTimer = null, redirecting = false, checking = false;
  let currentHash = cleanHash(location.hash);
  window.rateApiBase = base + '/api/rate';
  window.depositAuthenticated = false;

  function notice(text, error = false) {
    $('deposit-session-notice').textContent = text;
    $('deposit-session-notice').className = error ? 'notice error' : 'notice';
    $('deposit-session-notice').hidden = !text;
  }
  function authError() { const error = new Error('登录已失效，请重新登录'); error.status = 401; return error; }
  function requireLogin() {
    if (redirecting) return;
    redirecting = true;
    window.depositAuthenticated = false;
    clearTimeout(expiryTimer);
    // The rate workspace checkpoints editable drafts before navigation.
    window.dispatchEvent(new CustomEvent('deposit:auth-required'));
    session = null;
    $('deposit-logout').disabled = true;
    notice('登录已失效，正在返回登录页。', true);
    location.replace(base + '/login?next=' + encodeURIComponent(cleanHash(location.hash)) + '&reason=expired');
  }
  window.depositRequest = async (input, options = {}) => {
    const url = new URL(input, location.origin);
    if (url.origin !== location.origin || !(url.pathname.startsWith(base + '/api/rate/') || url.pathname === base + '/api/logout')) {
      throw new Error('请求地址不在利率函同源接口范围内');
    }
    if (!session || !window.depositAuthenticated || session.expires_at * 1000 <= Date.now()) {
      requireLogin(); throw authError();
    }
    const method = (options.method || 'GET').toUpperCase(), headers = new Headers(options.headers);
    if (!['GET', 'HEAD'].includes(method)) headers.set('X-CSRF-Token', session.csrf_token);
    const response = await fetch(url.href, { ...options, method, headers, credentials: 'same-origin', cache: 'no-store', redirect: 'error' });
    if (response.status === 401) { requireLogin(); throw authError(); }
    if (!window.depositAuthenticated) throw authError();
    return response;
  };
  function navigate(hash, fromHistory = false) {
    if (!window.depositAuthenticated) return;
    hash = cleanHash(hash);
    const detail = { tab: 'rates', view: 'list', ratePath: hash.slice(6) };
    if (!window.dispatchEvent(new CustomEvent('icbc:before-workspace-change', { cancelable: true, detail }))) {
      if (fromHistory) history.replaceState(null, '', base + '/' + currentHash);
      return;
    }
    if (fromHistory || hash === currentHash) history.replaceState(null, '', base + '/' + hash);
    else history.pushState(null, '', base + '/' + hash);
    currentHash = hash;
    window.dispatchEvent(new CustomEvent('icbc:workspace-change', { detail }));
  }
  window.addEventListener('icbc:navigate', event => {
    if (event.detail?.tab === 'rates') navigate('#rates' + (event.detail.ratePath || ''));
  });
  window.addEventListener('hashchange', () => navigate(location.hash, true));
  document.querySelector('.brand').addEventListener('click', event => { event.preventDefault(); navigate('#rates'); });
  document.addEventListener('visibilitychange', () => {
    if (session && session.expires_at * 1000 <= Date.now()) requireLogin();
  });
  window.addEventListener('pageshow', event => {
    if (event.persisted) { window.depositAuthenticated = false; $('rate-page').hidden = true; checkSession(); }
  });
  async function checkSession() {
    if (checking || redirecting) return;
    checking = true;
    $('deposit-session-retry').hidden = true;
    notice('正在确认登录状态…');
    try {
      const response = await fetch(base + '/api/session', { credentials: 'same-origin', cache: 'no-store', redirect: 'error' });
      if (response.status === 401) { requireLogin(); return; }
      if (!response.ok) throw new Error('会话服务暂不可用');
      const data = await response.json();
      if (data.authenticated === false) { requireLogin(); return; }
      if (data.authenticated !== true || typeof data.username !== 'string' || !Number.isFinite(data.expires_at)
        || typeof data.csrf_token !== 'string' || !data.csrf_token) throw new Error('会话响应不完整');
      session = data;
      if (data.expires_at * 1000 <= Date.now()) { requireLogin(); return; }
      window.depositUser = data.username;
      window.depositAuthenticated = true;
      clearTimeout(expiryTimer);
      expiryTimer = setTimeout(requireLogin, Math.min(2147483647, data.expires_at * 1000 - Date.now()));
      $('deposit-user').textContent = data.username;
      $('deposit-expiry').textContent = '登录有效至 ' + new Date(data.expires_at * 1000).toLocaleString('zh-CN');
      $('deposit-logout').disabled = false;
      $('open-operations').hidden = false;
      $('open-reference-batch').hidden = false;
      $('rate-page').hidden = false;
      notice('');
      window.dispatchEvent(new CustomEvent('deposit:authenticated'));
      navigate(location.hash, true);
    } catch (_) {
      notice('无法确认登录状态，请检查连接后重试。', true);
      $('deposit-session-retry').hidden = false;
    } finally { checking = false; }
  }
  async function openWorkspaceSection(section) {
    if (!window.depositAuthenticated) return;
    try {
      const { openOperations } = await import('/deposit/operations.js');
      if (window.depositAuthenticated) openOperations(section);
    } catch (_) { notice('运营工作台加载失败，请重试。', true); }
  }
  $('open-operations').addEventListener('click', () => openWorkspaceSection());
  $('open-reference-batch').addEventListener('click', () => openWorkspaceSection('批量导入'));
  $('deposit-session-retry').addEventListener('click', checkSession);
  $('deposit-logout').addEventListener('click', async () => {
    if (!window.dispatchEvent(new CustomEvent('icbc:before-workspace-change', { cancelable: true, detail: { tab: 'logout' } }))) return;
    if (window.rateHasDrafts?.() && !window.confirm('退出将清除本标签页未保存的复核草稿，确认退出？')) return;
    $('deposit-logout').disabled = true;
    try {
      const response = await window.depositRequest(base + '/api/logout', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      if (!response.ok) throw new Error('退出未完成');
      clearTimeout(expiryTimer);
      window.dispatchEvent(new CustomEvent('deposit:logout'));
      window.depositAuthenticated = false;
      session = null;
      redirecting = true;
      location.replace(base + '/login');
    } catch (_) {
      if (!redirecting) { notice('退出未完成，请重试。', true); $('deposit-logout').disabled = false; }
    }
  });
  document.addEventListener('DOMContentLoaded', checkSession, { once: true });
})();
