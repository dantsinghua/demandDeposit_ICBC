'use strict';
(() => {
  const $ = id => document.getElementById(id), form = $('deposit-login-form');
  const params = new URLSearchParams(location.search);
  const requestedHash = params.get('next') || location.hash || '#rates';
  const hash = /^#rates(?:\/(?:batches|institutions|letter\/[a-f0-9]{32}(?:\/account\/\d+)?|batch\/[a-f0-9]{32}))?$/.test(requestedHash) ? requestedHash : '#rates';
  let busy = false;
  function notice(text) { $('deposit-login-notice').textContent = text; $('deposit-login-notice').hidden = !text; }
  if (params.get('reason') === 'expired') notice('请重新登录；若本标签页暂存了复核草稿，登录后将恢复供你检查。');
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (busy || !form.reportValidity()) return;
    busy = true;
    const submit = form.querySelector('button[type="submit"]');
    submit.disabled = true;
    notice('正在登录…');
    try {
      const response = await fetch('/deposit/api/login', {
        method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: $('deposit-username').value.trim(), password: $('deposit-password').value })
      });
      // Never echo server response text: it may contain authentication details.
      if (!response.ok) { notice(response.status === 429 ? '尝试过于频繁，请稍后再试。' : '登录失败，请核对账号和密码后重试。'); return; }
      const data = await response.json();
      if (data.authenticated !== true || !Number.isFinite(data.expires_at) || data.expires_at * 1000 <= Date.now()
        || typeof data.csrf_token !== 'string' || !data.csrf_token) { notice('登录响应无效，请重试。'); return; }
      location.replace(params.get('next') === 'balance' ? '/deposit/balance/' : '/deposit/' + hash);
    } catch (_) { notice('连接失败，请检查网络后重试。'); }
    finally { $('deposit-password').value = ''; busy = false; submit.disabled = false; }
  });
  window.addEventListener('pagehide', () => { $('deposit-password').value = ''; });
})();
