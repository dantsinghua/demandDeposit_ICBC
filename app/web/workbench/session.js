'use strict';
const workbench = (() => {
  const endpoint = '/deposit/api/v1';
  const login = '/deposit/login';
  let session;
  let signingOut = false;
  const retryKeys = new Map();

  async function authenticate() {
    const response = await fetch('/deposit/api/session', {credentials: 'same-origin', cache: 'no-store'});
    if (!response.ok) throw new Error('读取登录状态失败，请刷新重试');
    const current = await response.json();
    if (!current.authenticated) {
      if (!signingOut) location.replace(login);
      const error = new Error('请重新登录');
      error.status = 401;
      throw error;
    }
    session = current;
    return current;
  }

  async function request(path, options = {}) {
    const {method = 'GET', json, form, version, key, blob, absolute = false} = options;
    const headers = new Headers();
    if (method !== 'GET') {
      if (!session) await authenticate();
      headers.set('X-CSRF-Token', session.csrf_token);
    }
    if (version !== undefined) headers.set('If-Match', '"' + version + '"');
    if (key) headers.set('Idempotency-Key', key);
    if (json !== undefined) headers.set('Content-Type', 'application/json');
    const res = await fetch(absolute ? path : endpoint + path, {
      method, headers, credentials: 'same-origin', cache: 'no-store',
      body: form || (json === undefined ? undefined : JSON.stringify(json))
    });
    if (!res.ok) {
      let problem;
      try { problem = await res.json(); } catch { problem = {}; }
      if (res.status === 401 && !signingOut) location.replace(login);
      const details = Array.isArray(problem.details) ? problem.details : [];
      const message = problem.message || problem.error || '请求失败（' + res.status + '）';
      const detail = details.map(d => {
        const position = [d.row && '第 ' + d.row + ' 行', d.field].filter(Boolean).join(' ');
        return [position, d.reason].filter(Boolean).join('：');
      }).filter(Boolean).join('；');
      const error = new Error(detail && details.length === 1 && details[0].reason === message
        ? detail : [message, detail].filter(Boolean).join('：'));
      error.status = res.status;
      throw error;
    }
    if (res.status === 204) return null;
    if (blob) return res;
    return res.json();
  }

  async function submitFile(path, file) {
    const hash = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', await file.arrayBuffer())),
      b => b.toString(16).padStart(2, '0')).join('');
    const identity = path + ':' + file.name + ':' + hash;
    const key = retryKeys.get(identity) || crypto.randomUUID();
    retryKeys.set(identity, key);
    const form = new FormData();
    form.append('file', file, file.name);
    for (let attempt = 0; ; attempt++) {
      try {
        const value = await request(path, {method:'POST',form,key});
        retryKeys.delete(identity);
        return value;
      } catch (error) {
        if (error.status && ![502,503,504].includes(error.status)) {
          retryKeys.delete(identity);
          throw error;
        }
        if (attempt) throw error;
      }
    }
  }

  function onFileChosen(button, input, handle) {
    button.addEventListener('click', () => input.click());
    input.addEventListener('change', async () => {
      const files = Array.from(input.files);
      input.value = '';
      if (!files.length || button.disabled) return;
      button.disabled = true;
      input.disabled = true;
      button.setAttribute('aria-busy', 'true');
      try { await handle(input.multiple ? files : files[0]); }
      catch (error) { toast(error.message); }
      finally {
        button.disabled = false;
        input.disabled = false;
        button.removeAttribute('aria-busy');
      }
    });
  }

  async function download(path, fallback, absolute = false) {
    const response = await request(path, {blob: true, absolute});
    const disposition = response.headers.get('Content-Disposition') || '';
    const extended = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
    const plain = /filename="([^"]+)"|filename=([^;]+)/i.exec(disposition);
    let filename = plain ? (plain[1] || plain[2]).trim() : fallback;
    if (extended) {
      try { filename = decodeURIComponent(extended[1].trim()); } catch { filename = fallback; }
    }
    const type = (response.headers.get('Content-Type') || '').split(';')[0];
    if (!['application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','application/octet-stream'].includes(type)) {
      throw new Error('下载响应不是 Excel 文件，请刷新后重试');
    }
    const a = document.createElement('a');
    const url = URL.createObjectURL(await response.blob());
    a.href = url;
    a.setAttribute('download',filename.replace(/[\\/]/g, '_') || fallback);
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
  }

  const entry = document.getElementById('enter-workspace');
  if (entry) entry.addEventListener('click', () => location.assign(login));
  const exit = document.getElementById('logout');
  if (exit) exit.addEventListener('click', async () => {
    if (signingOut) return;
    signingOut = true;
    exit.disabled = true;
    try {
      await request('/session/logout', {method: 'POST',json:{}});
    } catch (error) {
      if (error.status !== 401) {
        signingOut = false;
        exit.disabled = false;
        toast(error.message);
        return;
      }
    }
    location.replace('/deposit/workbench/signed-out.html');
  });
  addEventListener('pageshow', e => {
    if (e.persisted && exit) location.reload();
  });
  const changes=typeof BroadcastChannel==='function'?new BroadcastChannel('deposit-workbench-reconciliation'):null;
  function notifyReconciliation() { changes?.postMessage('refresh'); }
  function onReconciliation(callback) {
    changes?.addEventListener('message',event=>{if(event.data==='refresh')callback();});
    document.addEventListener('visibilitychange',()=>{if(!document.hidden)callback();});
  }
  return {authenticate, request, submitFile, onFileChosen, download, notifyReconciliation, onReconciliation};
})();
