'use strict';
(() => {
  const host = document.getElementById('rate-page'); if (!host) return;
  const $ = id => document.getElementById(id);
  const node = (tag, text, cls) => { const e = document.createElement(tag); if (text !== undefined) e.textContent = text; if (cls) e.className = cls; return e; };
  const button = (text, action, cls = '') => { const b = node('button', text, cls); b.type = 'button'; b.addEventListener('click', action); return b; };
  const copy = value => JSON.parse(JSON.stringify(value));
  const standalone = typeof window.depositRequest === 'function';
  const apiBase = window.rateApiBase || '/api/rate';
  const apiUrl = path => {
    const url = new URL(apiBase.replace(/\/$/, '') + path, location.origin);
    if (url.origin !== location.origin) throw new Error('利率函接口必须同源');
    return url.pathname + url.search;
  };
  const draftKey = 'deposit.rate-drafts.v1';
  let authLeaving = false;
  const trades = { document: null, columns: [], rows: [], page: 1, total: 0, loading: false, editing: null, drafts: new Map(), busy: false, comparing: false, compareAgain: false, seq: 0 };
  let imageUrl = null;
  const previewState = { page: 0, count: 0, request: 0, busy: false, url: null, controller: null };
  function releaseImage() { resetPreview(); if (imageUrl) URL.revokeObjectURL(imageUrl); imageUrl = null; }
  const state = { doc: null, values: null, dirty: false, busy: false, seq: 0, listSeq: 0, page: 1, drafts: new Map(), account: null, poll: null, listBusy: false, loading: false, loadedId: null };
  const labels = { recognized: '已识别', needs_review: '待复核', reviewed: '已复核', unrecognized: '无法识别', queued: '排队中', processing: '识别中', pending: '待复核', approved: '已复核', failed: '无法识别', skipped: '无法识别', passed: '核对通过', different: '存在差异' };
  const reasons = { ACCOUNT_TABLE_INCOMPLETE:'账户序号或跨页完整性未核实', CONDITIONAL_RATE_REVIEW_REQUIRED:'需核实本金、余额或支取条件', ACCOUNT_IDENTITY_CONFLICT:'同账号对应不同机构或产品户', ACCOUNT_OR_VERSION_CONFLICT:'账户或函件版本冲突', ACCOUNT_REQUIRED_OR_INVALID:'账号缺失或格式不明确', BANK_IDENTITY_CONFLICT:'开户行与落款机构不一致', EFFECTIVE_DATE_INVALID:'生效日期无效', IDENTITY_REQUIRED:'机构或产品户未确认', INSTITUTION_REVIEW_REQUIRED:'落款机构或分行需人工确认', LETTER_NOT_FOUND:'缺少对应利率函', LETTER_VERSION_CONFLICT:'同一发信时间存在不同版本', OPENING_BANK_REVIEW_REQUIRED:'开户行或分行需人工确认', RATE_INVALID:'利率无效', RATE_MISMATCH:'利率不一致', RATE_PERIOD_MISSING:'该日期缺少有效利率依据', RATE_UNIT_AMBIGUOUS:'利率单位不明确', OCR_SCOPE_UNRESOLVED:'仍有未决条款未归属账户', SEGMENTS_REQUIRED:'利率段缺失', SEGMENT_CONFLICT:'函内利率段冲突', SENT_AT_REQUIRED:'原发信时间缺失', TRANSACTION_CONFLICT:'交易表同日记录冲突' };
  labels.not_compared='尚未核对';
  reasons.EFFECTIVE_DATE_MISMATCH='生效日期不一致';
  reasons.OUTSIDE_COMPARISON_WINDOW='该交易段在本次核对起点前已结束';
  host.innerHTML = `<div id="rate-notice" role="status" class="notice" hidden></div>
    <section id="rate-letter-panel" class="rate-panel" aria-label="函件账户列表">
      <div class="rate-upload-bar"><button id="rate-letter-upload" class="primary" type="button">上传利率函</button><input id="rate-letter-files" type="file" accept=".docx,.pdf,.xls,.xlsx,.png,.jpg,.jpeg,.webp,.bmp" multiple hidden><span id="rate-letter-status" role="status" aria-live="polite">已完成</span><progress id="rate-letter-progress" max="100" value="0" aria-label="函件上传与解析进度"></progress></div>
      <div id="rate-results" class="rate-table-scroll" tabindex="0" aria-label="函件账户表"></div>
      <ul id="rate-letter-errors" class="rate-upload-errors" aria-label="函件处理问题" hidden></ul>
    </section>
    <section id="rate-trade-panel" class="rate-panel" aria-label="Excel交易原行列表">
      <div class="rate-upload-bar"><button id="rate-trade-upload" class="primary" type="button">上传Excel</button><input id="rate-trade-file" type="file" accept=".xls,.xlsx" hidden><span id="rate-trade-status" role="status" aria-live="polite">已完成</span><progress id="rate-trade-progress" max="100" value="0" aria-label="Excel上传与读取进度"></progress></div>
      <div id="rate-trade-results" class="rate-table-scroll" tabindex="0" aria-label="Excel交易原行表"></div>
      <ul id="rate-trade-errors" class="rate-upload-errors" aria-label="Excel读取问题" hidden></ul>
    </section>
  <dialog id="rate-modal" class="rate-modal" aria-labelledby="rate-title">
  <section id="rate-detail"><div class="section-heading"><button id="rate-back" type="button">关闭</button><div class="original-actions"><button id="rate-preview" type="button" aria-controls="rate-previewer">预览原件</button><a id="rate-download" download>下载原件</a></div><button id="rate-reload" type="button">刷新函件</button></div><p class="subtle">显示完整函件；复核本函将审核以下全部账户。</p><div id="rate-modal-notice" role="status" class="notice" hidden></div><h3 id="rate-title"></h3><p id="rate-meta" class="subtle"></p><div class="review-columns"><div class="rate-card"><section id="rate-previewer" aria-label="原件逐页预览" hidden><div class="preview-tools"><button id="rate-preview-prev" type="button">上一页</button><span id="rate-preview-page" role="status"></span><button id="rate-preview-next" type="button">下一页</button><button id="rate-preview-zoom" type="button" aria-pressed="false">放大</button></div><div class="preview-viewport"><img id="rate-preview-image" alt="" hidden></div></section><a id="rate-file-link" target="_blank" rel="noopener">打开原件 ↗</a><img id="rate-image" alt="利率函原图" hidden><p id="rate-pdf-hint" class="subtle" hidden>PDF原件可在新窗口打开；下方保留逐页识别证据。</p><details><summary>原始识别证据</summary><pre id="rate-original"></pre></details></div><div class="rate-card"><label>落款银行机构<input id="rate-institution" list="rate-bank-options"><datalist id="rate-bank-options"></datalist></label><label>签署日期原文<input id="rate-signed-date"></label><label>原发信时间<input id="rate-sent-at" type="datetime-local"></label><p id="rate-sent-hint" class="subtle"></p><ul id="rate-warnings" class="warnings"></ul></div></div><section id="rate-conditions" hidden></section><section id="rate-unresolved"></section><div id="rate-accounts"></div><button id="rate-add-account" type="button">＋ 按原件补充账户</button><label>复核备注<input id="rate-note" maxlength="4000"></label><div class="button-row"><button id="rate-save" type="button" class="primary">保存修改</button><button id="rate-approve" type="button">复核本函</button><button id="rate-delete" type="button">删除本函</button></div><p class="subtle">人工修改值用于后续核对；复核作用于整份函件。缺章不能通过；历史核对批次不会重算。</p><details><summary>修订历史</summary><pre id="rate-history"></pre></details></section>
  </dialog>
  <dialog id="rate-trade-modal" class="rate-modal" aria-labelledby="rate-trade-title"><div class="section-heading"><h3 id="rate-trade-title">修改Excel工作行</h3><div class="button-row"><button id="rate-trade-reload" type="button">重新读取</button><button id="rate-trade-close" type="button">关闭</button></div></div><div id="rate-trade-notice" role="status" class="notice" hidden></div><p id="rate-trade-source" class="subtle"></p><form id="rate-trade-editor"><div id="rate-trade-fields" class="rate-account-fields"></div><div class="button-row"><button id="rate-trade-save" type="submit" class="primary">保存修改</button><button id="rate-trade-delete" type="button">删除当前行</button></div></form><details><summary>读取与核对依据、修订证据</summary><pre id="rate-trade-evidence"></pre></details><p class="subtle">仅修改当前工作行；历史核对批次保留原结论。</p></dialog>`;
  function message(text, error = false) { const target = $('rate-modal').open ? $('rate-modal-notice') : $('rate-notice'); target.textContent = text; target.className = error ? 'notice error' : 'notice'; target.hidden = !text; }
  async function api(path, options = {}) {
    const { blob, ...requestOptions } = options;
    const headers = new Headers(requestOptions.headers);
    if (requestOptions.body) headers.set('Content-Type', 'application/json');
    const r = await (window.depositRequest || window.fetch.bind(window))(apiUrl(path), { ...requestOptions, headers, credentials: 'same-origin', cache: 'no-store' });
    if (blob && r.ok) return r.blob();
    let d;
    try { d = await r.json(); }
    catch (_) { const e = new Error(r.ok ? '服务返回的数据格式异常，请稍后重试。' : `服务暂不可用（HTTP ${r.status}），请稍后重试。`); e.status = r.status; throw e; }
    if (d === null || typeof d !== 'object') { const e = new Error('服务返回的数据格式异常，请稍后重试。'); e.status=r.status; throw e; }
    if (!r.ok) { const e = new Error(d.error || `HTTP ${r.status}`); e.status = r.status; throw e; } return d;
  }
  function clearReadError(prefix) {
    for(const id of ['rate-notice','rate-modal-notice']) {const e=$(id);if(e.textContent.startsWith(prefix)){e.textContent='';e.hidden=true;}}
  }
  const active = () => location.hash.startsWith('#rates') && (!standalone || window.depositAuthenticated === true);
  function stash() { if (state.doc && state.dirty) state.drafts.set(state.doc.id, { doc: state.doc, values: copy(state.values), sent: $('rate-sent-at').value, sentDirty: state.sentDirty, account: state.account, note: $('rate-note').value }); }
  function preserveDrafts() {
    stash();
    try {
      stashTrade();
      if (!state.drafts.size && !trades.drafts.size) { sessionStorage.removeItem(draftKey); return true; }
      // Only editable values and their concurrency version cross the login page.
      const drafts = [...state.drafts].map(([id, d]) => ({ id, version: d.doc?.version ?? d.version,
        values: d.values, sent: d.sent, sentDirty: d.sentDirty, account: d.account, note: d.note }));
      sessionStorage.setItem(draftKey, JSON.stringify({ username: window.depositUser, savedAt: Date.now(), drafts, tradeDrafts: [...trades.drafts] }));
      return true;
    } catch (_) { message('浏览器无法暂存草稿；离开前请保留未保存内容。', true); return false; }
  }
  function restoreDrafts() {
    authLeaving = false;
    try {
      const raw = sessionStorage.getItem(draftKey);
      if (!raw) return;
      const saved = JSON.parse(raw);
      sessionStorage.removeItem(draftKey);
      if (saved.username !== window.depositUser || !Number.isFinite(saved.savedAt) || Date.now() - saved.savedAt > 86400000 || !Array.isArray(saved.drafts)) return;
      for (const [key, d] of saved.tradeDrafts || []) { if(typeof key === 'string' && d && Number.isInteger(d.version) && d.cells && d.documentId && d.rowId) trades.drafts.set(key, d); }
      for (const d of saved.drafts) {
        if (/^[a-f0-9]{32}$/.test(d.id) && Number.isInteger(d.version) && d.values && Array.isArray(d.values.accounts)) state.drafts.set(d.id, d);
      }
    } catch (_) { message('暂存草稿无法恢复，请核对服务器中的函件。', true); }
  }
  if (standalone) {
    window.rateHasDrafts = () => state.dirty || state.drafts.size > 0 || trades.editing?.dirty || trades.drafts.size > 0;
    window.addEventListener('deposit:authenticated', restoreDrafts);
    window.addEventListener('deposit:auth-required', () => { clearTimeout(state.poll); releaseImage(); ++state.seq; authLeaving = preserveDrafts(); });
    window.addEventListener('deposit:logout', () => {
      clearTimeout(state.poll); releaseImage(); ++state.seq; ++trades.seq; trades.drafts.clear(); trades.editing=null; state.drafts.clear(); state.dirty = false; authLeaving = true;
      try { sessionStorage.removeItem(draftKey); } catch (_) { /* Storage may be disabled. */ }
    });
  }
  function updatePreviewControls() {
    const available = !!state.loadedId && state.loadedId === routeDocId() && !state.loading && !state.busy;
    $('rate-preview').disabled = !available || previewState.busy;
    $('rate-preview-prev').disabled = !available || previewState.busy || previewState.page <= 1;
    $('rate-preview-next').disabled = !available || previewState.busy || previewState.page >= previewState.count;
    $('rate-preview-zoom').disabled = !available || !previewState.url;
  }
  function resetPreview() {
    ++previewState.request;
    previewState.controller?.abort();
    if (previewState.url) URL.revokeObjectURL(previewState.url);
    Object.assign(previewState, {url:null, busy:false, controller:null, page:0, count:0});
    $('rate-previewer').hidden = true;
    $('rate-previewer').classList.remove('enlarged');
    $('rate-preview-zoom').textContent = '放大';
    $('rate-preview-zoom').setAttribute('aria-pressed','false');
    $('rate-preview-image').removeAttribute('src');
    $('rate-preview-image').hidden = true;
    $('rate-preview-page').textContent = '';
    $('rate-download').removeAttribute('href');
  }
  async function showPreview(number) {
    const id = state.loadedId;
    if (!id || id !== routeDocId() || state.loading || state.busy || previewState.busy) return;
    const request = ++previewState.request;
    const controller = new AbortController();
    previewState.controller = controller;
    previewState.busy = true;
    $('rate-previewer').hidden = false;
    $('rate-preview-page').textContent = '正在读取第 '+number+' 页…';
    updatePreviewControls();
    try {
      const url = apiUrl('/letters/'+id+'/preview?page='+number);
      const response = await (window.depositRequest || window.fetch.bind(window))(url, {signal:controller.signal, cache:'no-store', credentials:'same-origin'});
      if (!response.ok) {
        let reason = '原件预览失败（HTTP '+response.status+'），可下载原件。';
        if ((response.headers.get('Content-Type')||'').includes('application/json')) reason = (await response.json()).error || reason;
        throw new Error(reason);
      }
      const count = Number(response.headers.get('X-Page-Count'));
      if (!Number.isInteger(count) || count<number || count>200 || !(response.headers.get('Content-Type')||'').startsWith('image/png')) throw new Error('服务未返回有效的原件页图。');
      const blob = await response.blob();
      if (request !== previewState.request || id !== routeDocId()) return;
      const fresh = URL.createObjectURL(blob), prior = previewState.url;
      previewState.url = fresh;previewState.count=count;previewState.page=number;
      const img=$('rate-preview-image');img.src=fresh;img.alt='原件第 '+number+' 页';img.hidden=false;
      if (prior) URL.revokeObjectURL(prior);
      $('rate-preview-page').textContent='第 '+number+' / '+count+' 页';
      $('rate-previewer').scrollIntoView({block:'nearest'});
    } catch (error) {
      if (request === previewState.request && id === routeDocId()) {
        $('rate-preview-page').textContent=error.message+(previewState.page?'（当前仍显示第 '+previewState.page+' 页）':'');
      }
    } finally {
      if (request === previewState.request) {previewState.busy=false;previewState.controller=null;updatePreviewControls();}
    }
  }
  $('rate-preview').addEventListener('click',()=>showPreview(previewState.page || 1));
  $('rate-preview-prev').addEventListener('click',()=>showPreview(previewState.page-1));
  $('rate-preview-next').addEventListener('click',()=>showPreview(previewState.page+1));
  $('rate-preview-zoom').addEventListener('click',()=>{
    const enlarged=$('rate-previewer').classList.toggle('enlarged');
    $('rate-preview-zoom').setAttribute('aria-pressed',String(enlarged));
    $('rate-preview-zoom').textContent=enlarged?'适应宽度':'放大';
  });
  async function loadImage(id, seq) {
    try {
      const blob = await api('/letters/' + id + '/file', { blob: true });
      if (seq !== state.seq || routeDocId() !== id || !active()) return;
      if (imageUrl) URL.revokeObjectURL(imageUrl);
      imageUrl = URL.createObjectURL(blob); $('rate-image').src = imageUrl;
    } catch (e) { if (seq === state.seq) message('原图读取失败：' + e.message, true); }
  }
  if (standalone) $('rate-file-link').addEventListener('click', async event => {
    // The optional new-tab link navigates directly to the authenticated file.
    // PDF and image viewing in the dialog uses page images instead.
    if (!$('rate-file-link').hasAttribute('download')) return;
    event.preventDefault();
    const id = state.loadedId;
    if (!id || id !== routeDocId() || !state.doc) return;
    const filename = state.doc.filename;
    try {
      const blob = await api('/letters/' + id + '/file', { blob: true }), url = URL.createObjectURL(blob);
      if (state.loadedId === id && routeDocId() === id) {
        const link = node('a'); link.href = url; link.download = filename; link.click();
      }
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    } catch (e) { if (routeDocId() === id) message('原件读取失败：' + e.message, true); }
  });
  function go(path = '') { if (state.busy) return; stash(); window.dispatchEvent(new CustomEvent('icbc:navigate', { detail: { tab: 'rates', view: 'list', ratePath: path } })); }
  const print = value => JSON.stringify(value, null, 2);
  function localDate(value) { if (!value) return ''; const d = new Date(typeof value === 'number' ? value * (value > 1e11 ? 1 : 1000) : value); if (!Number.isFinite(d.getTime())) return ''; const z = n => String(n).padStart(2, '0'); return `${d.getFullYear()}-${z(d.getMonth()+1)}-${z(d.getDate())}T${z(d.getHours())}:${z(d.getMinutes())}`; }
  function sent(doc) { return (doc.sources || []).map(s => s.sent_at).filter(Boolean).map(localDate).filter(Boolean).sort().at(-1) || ''; }
  function routeDocId() { return /^#rates\/letter\/([a-f0-9]{32})(?:\/account\/\d+)?$/.exec(location.hash)?.[1] || null; }
  function editorDisabled() {
    const unavailable = state.loading || !state.doc || state.loadedId !== state.doc.id || routeDocId() !== state.doc.id
      || ['queued','processing','failed','skipped'].includes(state.doc.status);
    for (const e of $('rate-detail').querySelectorAll('button,input,select')) {
      if (e.id.startsWith('rate-preview')) continue;
      if (e.id === 'rate-back') { e.disabled = state.busy; continue; }
      if (e.id === 'rate-delete') { e.disabled = state.busy || state.loading || !state.doc || pending(state.doc); continue; }
      if (e.id === 'rate-reload') { e.disabled = state.busy || state.loading || !routeDocId(); continue; }
      e.disabled = state.busy || unavailable;
    }
    updatePreviewControls();
    if (!state.busy && !unavailable) $('rate-sent-at').disabled = (state.doc.sources || []).some(s => s.type !== 'manual_upload');
  }
  function setBusy(value) {
    state.busy = value;
    for (const e of $('rate-modal').querySelectorAll('button,input,select')) e.disabled = value;
    editorDisabled();
  }
  const uploads = { letter: { busy: false, jobs: [], total: 0, sending: false }, trade: { busy: false } };
  let letterItems = [], listTotal = 0, tooltipId = 0, letterSignature = '', tradeSignature = '';
  let effectiveRows = null, effectiveTotal = 0;
  const pending = doc => ['queued', 'processing'].includes(doc.status);
  function letterStatus(doc, accountStatus) {
    if (pending(doc)) return '';
    return labels[accountStatus?.display_status || doc.display_status || doc.status] || '待复核';
  }
  function statusCell(text, evidence) {
    const wrap = node('span'), label = node('span', text, 'rate-status'), tip = node('span', evidence, 'rate-tooltip');
    label.dataset.status = ({'已识别':'recognized','待复核':'needs_review','已复核':'reviewed','无法识别':'unrecognized'})[text] || 'unrecognized';
    label.title = evidence;
    label.tabIndex = 0; tip.id = 'rate-tip-' + (++tooltipId); tip.hidden = true; tip.setAttribute('role', 'tooltip'); label.setAttribute('aria-describedby', tip.id);
    const hide = () => { tip.hidden = true; };
    const show = () => { tip.hidden = false; const r = label.getBoundingClientRect(); tip.style.left = Math.max(12, Math.min(r.left, innerWidth - tip.offsetWidth - 12)) + 'px'; tip.style.top = Math.max(12, Math.min(r.bottom + 5, innerHeight - tip.offsetHeight - 12)) + 'px'; };
    label.addEventListener('mouseenter', show); label.addEventListener('mouseleave', hide); label.addEventListener('focus', show); label.addEventListener('blur', hide);
    label.addEventListener('keydown', e => { if(e.key === 'Escape') hide(); });
    wrap.append(label, tip); return wrap;
  }
  host.addEventListener('scroll', () => { for(const tip of host.querySelectorAll('.rate-tooltip:not([hidden])')) tip.hidden=true; }, true);
  function dataTable(headings, rows) {
    const t = node('table'), head = node('thead'), hr = node('tr'), body = node('tbody');
    const kinds = headings.map((h,i)=>i===headings.length-2?'status':i===headings.length-1?'actions':h.kind||'');
    const group=node('colgroup');let width=0;
    kinds.forEach(kind=>{const col=node('col'),size=kind==='status'||kind==='actions'?84:kind==='institution'?128:160;if(kind)col.style.width=size+'px';width+=size;group.append(col);});
    t.style.setProperty('--rate-min-width',width+'px');
    headings.forEach((h,i) => { const th = node('th', typeof h === 'string' ? h : h.name); th.title = h.title || th.textContent; th.scope = 'col'; if(h.id) th.dataset.columnId = h.id; if(kinds[i])th.dataset.colKind=kinds[i]; hr.append(th); });
    head.append(hr);
    for (const row of rows) { const tr = node('tr'); if(row.id) tr.dataset.id = row.id; if(row.index !== undefined) tr.dataset.accountIndex = row.index; if(row.segmentIndex!==undefined)tr.dataset.segmentIndex=row.segmentIndex; row.cells.forEach((v,i)=>{ const td = node('td');if(kinds[i])td.dataset.colKind=kinds[i]; if (v instanceof Node) td.append(v); else { td.textContent = v ?? ''; td.title = td.textContent; } tr.append(td); }); body.append(tr); }
    if (!rows.length) { const tr = node('tr'), td = node('td', '暂无记录');td.title=td.textContent; td.colSpan = headings.length; tr.append(td); body.append(tr); }
    t.append(group,head, body); return t;
  }
  function rowActions(label, edit, remove) {
    const wrap=node('span',undefined,'rate-row-actions');
    for(const [text,action,fn] of [[label,'edit',edit],['删除','delete',remove]]) {
      const link=node('a',text);link.href='#';link.dataset.action=action;link.title=text;
      link.addEventListener('click',e=>{e.preventDefault();if(!state.busy&&!trades.busy)fn();});wrap.append(link);
    }
    return wrap;
  }
  function displayTimelineEnd(row) {
    if (row.end_date_exclusive) return row.end_date_exclusive;
    // An unreadable end date can also normalize to null. Keep that row open for review.
    const openEnded = row.kind === 'segment' && row.effective_date && row.rate != null
      && !row.original?.end_date_exclusive;
    return openEnded ? '99991231' : '';
  }
  function renderLetters() {
    const signature=print(effectiveRows || letterItems);if(signature===letterSignature)return;letterSignature=signature;
    const rows = [],seen=new Set();
    if (effectiveRows !== null) {
      for (const row of effectiveRows) {
        const id=row.document_id, ai=row.account_index, si=row.segment_index;
        const source=letterItems.find(doc=>doc.id===id);
        const terminal=['failed','skipped'].includes(row.document_status);
        const status=terminal?'无法识别':row.document_status==='queued'?'排队中':row.document_status==='processing'?'识别中':
          row.status==='needs_review'?'待复核':row.document_status==='approved'?'已复核':'已识别';
        const evidence=[row.filename,...(row.issues||[]).map(code=>reasons[code]||code)].join(' · ');
        const edit=()=>go('/letter/'+id+(ai==null?'':'/account/'+ai));
        const remove=async()=>{
          try {
            const doc=source||await api('/letters/'+id);
            if(doc.version!==row.version) { message('原函已更新，请刷新后再操作。',true);return; }
            await deleteLetterRow(doc,ai,si);
          } catch(e) { message(e.message,true); }
        };
        const rate=row.rate==null?(row.original?.rate_raw||''):row.rate+'%';
        rows.push({id,index:ai,segmentIndex:si,cells:[row.institution,row.holder,row.product_code,row.account,
          row.opening_bank,rate,row.effective_date,displayTimelineEnd(row),statusCell(status,evidence),
          rowActions(status==='待复核'?'复核':'修改',edit,remove)]});
      }
    } else for (const doc of letterItems) {
      const accounts = doc.values?.accounts?.length ? doc.values.accounts : [null];
      accounts.forEach((a,index) => {
        const accountStatus = a ? doc.account_statuses?.find(item => item.index === index) : null;
        const status = letterStatus(doc, accountStatus);
        const open = () => go('/letter/' + doc.id + (a ? '/account/' + index : ''));
        const evidence = `源文件：${doc.filename}\n${doc.error || ''}\n${(accountStatus?.review_reasons ?? doc.review_reasons ?? []).map(x=>reasons[x]||x).join('；')}\n${(doc.values?.warnings || []).join('；')}`;
        (a?.segments?.length?a.segments:[null]).forEach((segment,segmentIndex)=>{
          const key=[segment?.rate_raw,doc.values?.institution,a?.holder,segment?.effective_date].map(v=>String(v??'').normalize('NFKC').trim());
          // Incomplete identities remain visible for manual correction.
          if(key.every(Boolean)){const value=JSON.stringify(key);if(seen.has(value))return;seen.add(value);}
          const actions=rowActions(status==='待复核'?'复核':'修改',open,()=>deleteLetterRow(doc,index,segment?segmentIndex:null));
          rows.push({id:doc.id,index,segmentIndex:segment?segmentIndex:-1,cells:[doc.values?.institution||'',a?.holder||'',a?.product_code||'',a?.account||'',a?.opening_bank||'',segment?.rate_raw||'',segment?.effective_date||'',segment?.end_date_exclusive||'',status?statusCell(status,evidence):'—',actions]});
        });
      });
    }
    const scroll = $('rate-results'), top = scroll.scrollTop, left = scroll.scrollLeft;
    scroll.replaceChildren(dataTable([{name:'机构',kind:'institution'},'户名','产品代码','银行账号',{name:'开户行',kind:'institution'},'利率','起始日期',{name:'截止日期',title:effectiveRows !== null ? '截止日期不含当日，99991231 表示无固定截止日' : '截止日期（不含当日）；未明确时留空'},'状态','操作'], rows));
    scroll.scrollTop = top; scroll.scrollLeft = left;
  }
  async function deleteLetterRow(doc,index,segmentIndex) {
    if(state.busy||trades.busy)return;
    const one=segmentIndex!==null,emptyAccount=!one&&doc.values?.accounts?.[index];
    if(!window.confirm(one?'删除当前原函中的这条利率结果？其余利率段、其他函件及历史批次保留。':emptyAccount?'删除这个尚无利率段的账户行？其他账户与历史批次保留。':'删除这份未形成利率结果的函件？原件与历史批次保留。'))return;
    state.busy=true;
    try{
      const payload=one?{version:doc.version,account_index:index,segment_index:segmentIndex}:emptyAccount?{version:doc.version,action:'save',note:'删除无利率段的账户行',values:{...copy(doc.values),accounts:copy(doc.values.accounts).filter((_,i)=>i!==index)}}:{version:doc.version};
      const result=await api('/letters/'+doc.id+(one?'/delete-result':emptyAccount?'/review':'/delete'),{method:'POST',body:JSON.stringify(payload)});
      ++state.listSeq;
      letterItems=result.status==='deleted'?letterItems.filter(d=>d.id!==doc.id):letterItems.map(d=>d.id===doc.id?result:d);
      if(result.status==='deleted')listTotal=Math.max(0,listTotal-1);
      state.drafts.delete(doc.id);
      renderLetters();
      message('已删除所选记录；原件与历史证据保留。');
    }catch(e){message('删除未完成：'+e.message+(e.status===409?'；记录已变化，请刷新后核对。':''),true);return;}
    finally{state.busy=false;}
    await loadList();
    await refreshComparison();
  }
  function setProgress(kind, text, value) {
    $('rate-' + kind + '-status').textContent = text; $('rate-' + kind + '-status').title = text;
    $('rate-' + kind + '-progress').value = Math.max(0, Math.min(100, value));
  }
  function uploadError(kind, file, error) { const list = $('rate-' + kind + '-errors'); list.hidden = false; list.append(node('li', file + '：' + error)); }
  function updateLetterProgress() {
    const batch = uploads.letter;
    if(batch.sending) return;
    const running = batch.jobs.filter(j => pending(j));
    if(batch.total) {
      const done = batch.jobs.filter(j => !pending(j)).length;
      setProgress('letter', running.length ? '解析中-' + (running.find(j => j.status === 'processing') || running[0]).filename : '已完成', 50 + 50 * done / batch.total);
      batch.busy = running.length > 0;
    } else {
      const job = letterItems.find(d => d.status === 'processing') || letterItems.find(pending);
      setProgress('letter', job ? '解析中-' + job.filename : '已完成', job ? 50 : 100);
    }
    $('rate-letter-upload').disabled = batch.busy;
  }
  function schedule() { clearTimeout(state.poll); if (active()) state.poll = setTimeout(loadList, document.hidden ? 30000 : 3000); }
  function nearListEnd(id) {
    const list=$(id);
    return list.clientHeight>0 && list.scrollTop+list.clientHeight>=list.scrollHeight-60;
  }
  async function loadList() {
    if (!active() || state.listBusy) return;
    state.listBusy = true;const listSeq=state.listSeq;
    let loaded=false;
    try {
      const items = [];
      let useTimeline = false;
      for(let page = 1; page <= state.page; page++) {
        const data = await api('/letters?' + new URLSearchParams({page, page_size:100}));
        if(!active() || listSeq!==state.listSeq) return;
        items.push(...data.items); listTotal = data.total; useTimeline = data.effective_timeline === true;
        if(items.length >= listTotal) break;
      }
      if(listSeq!==state.listSeq)return;
      if (useTimeline) {
        const segments=[];
        for(let page=1;page<=state.page;page++) {
          const data=await api('/timeline?'+new URLSearchParams({page,page_size:100}));
          if(!active()||listSeq!==state.listSeq)return;
          segments.push(...data.items);effectiveTotal=data.total;
          if(segments.length>=data.total)break;
        }
        effectiveRows=segments;
      }
      const previous = new Map(letterItems.map(d=>[d.id,d.status]));
      let finished = items.some(d=>previous.has(d.id) && ['queued','processing'].includes(previous.get(d.id)) && !pending(d));
      letterItems = items;
      for(const job of uploads.letter.jobs.filter(pending)) {
        try {
          const doc = items.find(d => d.id === job.id) || await api('/letters/' + job.id);
          if(!pending(doc)) finished=true;
          job.status = doc.status;
          if(!pending(doc) && letterStatus(doc) === '无法识别' && !job.reported) { uploadError('letter', job.filename, doc.error || '无法识别；原件保留，可在列表查看原因。'); job.reported = true; }
        } catch(e) {
          if(e.status===401)throw e;
          if(e.status===404)job.status='failed';
          if(!job.reported){uploadError('letter',job.filename,'处理状态读取失败：'+e.message+(e.status===404?'':'；稍后自动重试。'));job.reported=true;}
        }
      }
      if(!active()) return;
      renderLetters(); updateLetterProgress();clearReadError('读取函件失败：');
      loaded=true;
      if(finished) refreshComparison();
    } catch(e) { if(active()) message('读取函件失败：' + e.message, true); }
    finally {
      state.listBusy=false;
      schedule();
      loadTrades();
      if(loaded && active() && (effectiveRows ? effectiveRows.length<effectiveTotal : letterItems.length>=100*state.page && letterItems.length<listTotal) && nearListEnd('rate-results')) {
        state.page++;
        clearTimeout(state.poll);
        state.poll=setTimeout(loadList,0);
      }
    }
  }
  $('rate-results').addEventListener('scroll', () => { const el=$('rate-results'); if(!state.listBusy && (effectiveRows ? effectiveRows.length<effectiveTotal : letterItems.length < listTotal) && el.scrollTop + el.clientHeight >= el.scrollHeight - 60) { state.page++; loadList(); } });
  function field(parent,label,value,onInput,type='text') { const l=node('label',label),i=node('input');i.type=type;i.value=value??'';i.addEventListener('input',()=>{onInput(i.value);state.dirty=true;});l.append(i);parent.append(l);return i; }
  function renderAccounts() {
    $('rate-accounts').replaceChildren(); const accounts=state.values.accounts||[];
    accounts.forEach((account,index)=>{

      const box=node('fieldset',undefined,'rate-account');box.dataset.accountIndex=index;box.tabIndex=-1;if(index===state.account)box.classList.add('rate-account-focus');box.append(node('legend',`账户 ${index+1}`));
      const fields=node('div',undefined,'rate-account-fields');
      for(const [key,label] of [['holder','户名'],['product_code','产品代码'],['account','银行账号'],['opening_bank','开户行']]){const i=field(fields,label,account[key],v=>account[key]=v);i.dataset.field=key;}
      if(account.cnaps){const bankCode=field(fields,'大额支付系统行号',account.cnaps,value=>account.cnaps=value);bankCode.dataset.field='cnaps';}
      box.append(fields); const segments=node('div',undefined,'rate-segments');
      (account.segments||[]).forEach((segment,j)=>{const line=node('div',undefined,'rate-segment');line.dataset.segmentIndex=j;field(line,'生效日 YYYYMMDD',segment.effective_date,v=>segment.effective_date=v);field(line,'利率原文',segment.rate_raw,v=>segment.rate_raw=v);const l=node('label','单位'),select=node('select');for(const [v,t]of [['percent','百分数'],['ratio','小数比例'],['auto','未明确，转人工']]){const o=node('option',t);o.value=v;select.append(o);}select.value=segment.rate_unit||'auto';select.addEventListener('change',()=>{segment.rate_unit=select.value;state.dirty=true;});l.append(select);line.append(l);field(line,'截止日（不含，可空）',segment.end_date_exclusive||'',v=>{if(v)segment.end_date_exclusive=v;else delete segment.end_date_exclusive;});if(segment.condition_kind==='nonrenewal')line.append(node('small','未重新签署时适用'));line.append(button('移除此段',()=>{account.segments.splice(j,1);state.dirty=true;renderAccounts();}));segments.append(line);});
      box.append(button('删除此账户',()=>{if(!window.confirm('仅从本函当前工作值删除此账户；原件和历史批次保留，保存后生效。'))return;accounts.splice(index,1);state.account=null;state.dirty=true;renderAccounts();renderUnresolved();}),segments,button('＋ 添加利率段',()=>{account.segments.push({effective_date:'',rate_raw:'',rate_unit:'percent'});state.dirty=true;renderAccounts();}));$('rate-accounts').append(box);
    });
  }
  async function loadDoc(id,index,reload=false) {
    if(reload&&state.dirty&&!window.confirm('确认放弃当前未保存草稿并重新读取？'))return false;
    if (reload) state.drafts.delete(id); else stash();
    const seq=++state.seq, cached=reload?null:state.drafts.get(id);
    releaseImage();
    state.loading=true;state.loadedId=null;state.doc=null;state.values=null;state.dirty=false;state.sentDirty=false;
    $('rate-title').textContent='正在读取所选函件…';$('rate-meta').textContent='';
    $('rate-conditions').replaceChildren();$('rate-conditions').hidden=true;
    $('rate-accounts').replaceChildren();$('rate-unresolved').replaceChildren();$('rate-warnings').replaceChildren();
    $('rate-download').removeAttribute('href');
    $('rate-file-link').removeAttribute('href');$('rate-image').hidden=true;$('rate-image').removeAttribute('src');$('rate-pdf-hint').hidden=true;
    for(const key of ['rate-institution','rate-signed-date','rate-sent-at','rate-note'])$(key).value='';
    $('rate-original').textContent='';$('rate-history').textContent='';editorDisabled();
    try {
      const doc=cached?.doc||await api('/letters/'+id);
      if(seq!==state.seq||routeDocId()!==id)return false;
      if(doc.id!==id)throw new Error('函件响应身份不匹配');
      state.doc=cached?.version ? {...doc,version:cached.version} : doc;state.loadedId=id;state.values=copy(cached?.values||doc.values||{is_template:true,institution:'',stamp_present:null,signed_date:'',warnings:[],accounts:[],unresolved_clauses:[]});
      state.dirty=!!cached;state.account=index;state.sentDirty=!!cached?.sentDirty;
      if(index!==null&&!state.values.accounts[index])throw new Error('所选账户不存在，请返回列表刷新');
      $('rate-title').textContent=doc.filename;$('rate-meta').textContent=`${letterStatus(doc) || labels[doc.status] || doc.status} · ${state.values.accounts.length}个账户 · 版本${state.doc.version}${state.doc.version!==doc.version?'（服务器已更新至版本'+doc.version+'，请核对草稿）':''}`;
      const countCheck = state.values.completeness;
      if (countCheck) $('rate-meta').textContent += countCheck.verified
        ? ' · 原表序号 1–'+countCheck.last_serial+' 已核对'
        : ' · 跨页账户数量待核，请对照原件';
      $('rate-institution').value=state.values.institution||'';$('rate-signed-date').value=state.values.signed_date||'';$('rate-sent-at').value=cached?.sent??sent(doc);$('rate-note').value=cached?.note||'';
      const manual=(doc.sources||[]).every(s=>s.type==='manual_upload');$('rate-sent-hint').textContent=manual?'可以补充原始发信时间，修改将记录历史。':'企点发信时间来自原消息，不在页面覆盖。';
      const url=apiUrl('/letters/'+doc.id+'/file'), extension=String(doc.extension||'').replace(/^\./,'').toLowerCase();
      const pdf=extension==='pdf', docx=extension==='docx', excel=['xlsx','xls'].includes(extension), image=['png','jpg','jpeg','webp','bmp'].includes(extension);
      $('rate-download').href=apiUrl('/letters/'+id+'/download');$('rate-download').download=doc.filename;
      $('rate-file-link').href=url;$('rate-file-link').textContent=excel?'下载 Excel 原件':docx?'下载 DOCX 原件':'打开原件 ↗';
      $('rate-preview').hidden=excel;
      if(docx||excel)$('rate-file-link').download=doc.filename;else $('rate-file-link').removeAttribute('download');
      $('rate-image').hidden=!image;if(image){if(standalone)loadImage(id,seq);else $('rate-image').src=url;}
      $('rate-pdf-hint').hidden=!(pdf||docx||excel);$('rate-pdf-hint').textContent=excel?'请下载 Excel 原件核对工作表；下方保留来源行证据。':docx?'DOCX 可以逐页预览。下载原件可保留原 Word 格式。':'PDF 可以逐页预览，也可下载原件。';
      $('rate-original').textContent=print({original:doc.original,ocr:doc.ocr});$('rate-history').textContent=print(doc.history||[]);$('rate-warnings').replaceChildren(...[...(state.values.warnings||[]), ...(doc.error ? [doc.error] : [])].map(w=>node('li',String(w))));
      renderConditions();renderAccounts();renderUnresolved();if(index!==null){const focus=$('rate-accounts').querySelector(`[data-account-index="${index}"]`);focus?.focus({preventScroll:true});}message(cached?'已恢复未保存草稿；保存时校验版本。':'');return true;
    } catch(e) {
      if(seq===state.seq&&routeDocId()===id){state.doc=null;state.values=null;state.loadedId=null;$('rate-title').textContent='函件读取失败';message('读取函件失败：'+e.message,true);}return false;
    } finally {
      if(seq===state.seq){state.loading=false;editorDisabled();}
    }
  }
  function renderConditions() {
    const area=$('rate-conditions'), values=state.values || {};
    const conditions=values.conditions || [];
    const principals=values.principals?.length?values.principals:(values.principal?[values.principal]:[]);
    area.replaceChildren();area.hidden=!conditions.length&&!principals.length;
    if(area.hidden)return;
    area.append(node('h3','金额与支取条件'));
    for(const item of principals)area.append(node('p',item.raw_clause || item.amount_raw),node('p',item.minimum_balance_clause || ''));
    for(const clause of conditions){
      const target=clause.scope_accounts?.length?'适用账号：'+clause.scope_accounts.join('、')+'。':clause.notice_candidates?.length?'待核范围（本通知）：'+clause.notice_candidates.join('、')+'。':'账户范围待核。';
      area.append(node('p',target+clause.raw_clause));
    }
  }
  function renderUnresolved() {
    $('rate-unresolved').replaceChildren();
    for (const clause of state.values.unresolved_clauses || []) {
      const box=node('div',undefined,'notice error');box.dataset.clauseId=clause.id;
      box.append(node('strong','未决利率条款'),node('p',clause.raw_text||clause.rate_raw),node('p',clause.reason));
      const choose=node('select');choose.setAttribute('aria-label','条款适用账户');
      const empty=node('option','请选择条款适用账户');empty.value='';choose.append(empty);
      state.values.accounts.forEach((a,i)=>{const option=node('option',`${i+1} · ${a.holder||a.account||'未填写账户'}`);option.value=String(i);choose.append(option);});
      const assign=button('归入此账户并人工校正',()=>{
        if(state.busy||state.loading||choose.value==='')return;
        const index=Number(choose.value),account=state.values.accounts[index];if(!account)return;
        account.segments.push({effective_date:clause.effective_date||'',rate_raw:clause.rate_raw,rate_unit:clause.rate_unit||'auto',raw_clause:clause.raw_text});
        state.values.unresolved_clauses=state.values.unresolved_clauses.filter(item=>item.id!==clause.id);
        state.dirty=true;state.account=index;stash();go('/letter/'+state.doc.id+'/account/'+index);
      });
      box.append(choose,assign);$('rate-unresolved').append(box);
    }
  }
  async function save(action) {
    const target=routeDocId();
    if(state.busy||state.loading||!state.doc||state.loadedId!==target||state.doc.id!==target)return;
    const account=state.account, payload={version:state.doc.version,values:copy(state.values),action,note:$('rate-note').value};
    if(state.sentDirty)payload.sent_at=$('rate-sent-at').value?new Date($('rate-sent-at').value).toISOString():null;
    setBusy(true);
    try {
      const doc=await api('/letters/'+target+'/review',{method:'POST',body:JSON.stringify(payload)});
      if(doc.id!==target)throw new Error('保存响应身份不匹配');
      state.drafts.delete(target);
      if(routeDocId()!==target||state.loadedId!==target)return;
      state.dirty=false;state.sentDirty=false;
      const loaded=await loadDoc(target,account);
      if(routeDocId()!==target)return;
      message(loaded?(action==='approve'?'本函已复核；可确认的新机构已登记。历史核对批次保持不变。':'修改已保存，后续核对使用人工最终值；历史批次保持不变。'):'修改已保存，但详情重新读取失败，请刷新核对。',!loaded);
    } catch(e) {
      if(routeDocId()===target&&state.loadedId===target){state.dirty=true;stash();message(`保存失败：${e.message}。草稿保留${e.status===409?'，请核对最新版本后再提交':''}。`,true);}
    } finally {setBusy(false);loadList();}
    if(!state.dirty) refreshComparison();
  }
  function closeLetter() { if(state.busy) return; stash(); go(''); }
  function enter() {
    clearTimeout(state.poll);
    document.body.classList.toggle('rate-workspace-active', active());
    if(!active()){stash();++state.seq;$('rate-modal').close();$('rate-trade-modal').close();return;}
    const letter=/^#rates\/letter\/([a-f0-9]{32})(?:\/account\/(\d+))?$/.exec(location.hash);
    if(letter) {
      if(!$('rate-modal').open) { $('rate-modal').showModal(); $('rate-modal').scrollTop=0; }
      loadDoc(letter[1],letter[2]===undefined?null:Number(letter[2]));
    } else {
      stash(); ++state.seq; $('rate-modal').close(); releaseImage(); state.doc=null; state.values=null; state.loadedId=null; state.dirty=false; state.loading=false;
    }
    loadList(); loadTrades();
  }
  async function encoded(file, progress) {
    if(file.size > 16*1024*1024) throw new Error('文件超过16MB');
    return new Promise((resolve,reject) => { const reader=new FileReader(); reader.onprogress=e=>{ if(e.lengthComputable) progress?.(e.loaded/e.total); }; reader.onload=()=>{progress?.(1);resolve(String(reader.result).split(',')[1]);};reader.onerror=()=>reject(new Error('文件读取失败'));reader.onabort=()=>reject(new Error('文件读取已取消'));reader.readAsDataURL(file); });
  }
  $('rate-letter-upload').addEventListener('click', () => $('rate-letter-files').click());
  $('rate-trade-upload').addEventListener('click', () => $('rate-trade-file').click());
  $('rate-letter-files').addEventListener('change', async () => {
    const files = [...$('rate-letter-files').files]; $('rate-letter-files').value='';
    if(!files.length || uploads.letter.busy) return;
    if(files.length > 100) { message('一次最多选择100份函件；本次未上传任何文件。', true); return; }
    const batch = uploads.letter; batch.busy=true; batch.sending=true; batch.total=files.length; batch.jobs=[];
    $('rate-letter-upload').disabled=true; $('rate-letter-errors').replaceChildren(); $('rate-letter-errors').hidden=true;
    try {
      for(let i=0; i<files.length; i++) {
        if(!active()) break;
        const file=files[i]; setProgress('letter','上传中-'+file.name,50*i/files.length);
        try {
          const body=await encoded(file, fraction => setProgress('letter','上传中-'+file.name,50*(i+fraction*.4)/files.length));
          const doc=await api('/letters',{method:'POST',body:JSON.stringify({filename:file.name,file_base64:body,sent_at:null})});
          batch.jobs.push({id:doc.id,filename:file.name,status:doc.status});
          if(!pending(doc)) refreshComparison();
          if(!pending(doc) && letterStatus(doc)==='无法识别') { uploadError('letter',file.name,doc.error||'无法识别；原件保留。'); batch.jobs.at(-1).reported=true; }
        } catch(e) {
          uploadError('letter',file.name,e.message); batch.jobs.push({filename:file.name,status:'failed',reported:true});
          if(e.status===401) break;
        }
        setProgress('letter','上传中-'+file.name,50*(i+1)/files.length);
      }
    } finally { batch.sending=false; updateLetterProgress(); loadList(); }
  });
  $('rate-back').addEventListener('click',closeLetter);
  $('rate-modal').addEventListener('cancel',event=>{event.preventDefault();closeLetter();});
  $('rate-reload').addEventListener('click',()=>{const id=routeDocId();if(id)loadDoc(id,state.account,true);});$('rate-save').addEventListener('click',()=>save('save'));$('rate-approve').addEventListener('click',()=>save('approve'));
  $('rate-institution').addEventListener('input',()=>{if(state.values){state.values.institution=$('rate-institution').value;state.dirty=true;}});$('rate-signed-date').addEventListener('input',()=>{if(state.values){state.values.signed_date=$('rate-signed-date').value;state.dirty=true;}});$('rate-sent-at').addEventListener('input',()=>{state.sentDirty=true;state.dirty=true;});$('rate-note').addEventListener('input',()=>{state.dirty=true;});
  $('rate-institution').addEventListener('change',async()=>{const q=$('rate-institution').value;try{const d=await api('/institutions?q='+encodeURIComponent(q));if($('rate-institution').value!==q)return;$('rate-bank-options').replaceChildren(...(Array.isArray(d)?d:d.items||[]).slice(0,50).map(x=>{const o=node('option');o.value=x.name||x.inst_name;return o;}));}catch(_){}});
  $('rate-add-account').addEventListener('click',()=>{if(!state.values||state.busy)return;state.values.accounts.push({holder:'',product_code:'',account:'',opening_bank:'',segments:[{effective_date:'',rate_raw:'',rate_unit:'percent'}]});state.account=state.values.accounts.length-1;state.dirty=true;stash();go('/letter/'+state.doc.id+'/account/'+state.account);});
  $('rate-delete').addEventListener('click', async () => {
    const doc=state.doc;
    if(!doc || state.busy || state.loading || doc.id!==routeDocId()) return;
    if(!window.confirm('删除整份函件及其全部账户当前记录？原件与历史核对批次保留。')) return;
    setBusy(true);
    try {
      await api('/letters/'+doc.id+'/delete',{method:'POST',body:JSON.stringify({version:doc.version})});
      state.drafts.delete(doc.id);state.dirty=false;state.doc=null;setBusy(false);go('');refreshComparison();
      message('整份函件已从当前列表移除；原件与历史核对批次保留。');
    } catch(e) { message('删除未完成：'+e.message+(e.status===409?'，请刷新核对最新版本。':''),true); }
    finally {setBusy(false);}
  });
  function tradeKey(documentId,rowId) { return documentId + '/' + rowId; }
  function stashTrade() { const e=trades.editing;if(e?.dirty) trades.drafts.set(tradeKey(e.documentId,e.rowId),copy(e)); }
  function tradeMessage(text,error=false) { const e=$('rate-trade-notice');e.textContent=text;e.hidden=!text;e.className=error?'notice error':'notice'; }
  function tradeCellText(row, column) {
    const text = row.cells[column.id] ?? '';
    if (!['生效日','生效时间','生效日期','起始日期'].includes(column.original_name)) return text;
    const value = /^(\d{4})(\d{2})(\d{2})\.0+$/.exec(text);
    if (!value) return text;
    const iso = value.slice(1).join('-'), date = new Date(iso+'T00:00:00Z');
    return Number.isFinite(date.getTime()) && date.toISOString().slice(0,10)===iso ? value.slice(1).join('') : text;
  }
  function comparisonCell(comparison) {
    const result=node('div',undefined,'trade-comparison');
    result.dataset.result=comparison.status || 'not_compared';
    result.append(node('strong',labels[comparison.status] || '尚未核对'));
    const details=(comparison.reasons || []).map(code=>reasons[code]||code);
    for (const diff of comparison.date_errors || []) {
      details.push(`生效日应为 ${diff.expected}，交易表${diff.actual?'为 '+diff.actual:'缺少相应日期'}`);
    }
    for (const diff of comparison.rate_errors || []) {
      details.push(`${diff.date} 函上 ${diff.expected}%，交易表 ${diff.actual}%`);
    }
    for(const detail of details) result.append(node('small',detail));
    result.title=[labels[comparison.status]||'尚未核对',...details].join('\n');
    return result;
  }
  function renderTrades() {
    const signature=print([trades.document,trades.columns,trades.rows]);if(signature===tradeSignature)return;tradeSignature=signature;
    const rows = trades.rows.map(row => {
      const comparison=row.comparison || {};
      const evidence=`源文件：${trades.document.filename}\n工作表：${row.sheet || ''}；行号：${row.source_row}\n读取问题：${row.read_errors?.map(x=>typeof x==='string'?x:print(x)).join('；') || '无'}\n非核对列提示：${(row.read_warnings || []).join('；') || '无'}\n核对：${labels[comparison.status] || comparison.status || '尚未核对'}\n${(comparison.reasons || []).map(x=>reasons[x]||x).join('；')}\n匹配依据：${print(comparison.matches || [])}`;
      const cells=trades.columns.map(c=>tradeCellText(row,c));
      if (standalone) cells.unshift(comparisonCell(comparison));
      return { id:row.id,cells:[...cells,statusCell(row.read_status==='recognized'?'已识别':'无法识别',evidence),rowActions('修改',()=>openTrade(row),()=>deleteTradeRow(row))] };
    });
    const scroll=$('rate-trade-results'),top=scroll.scrollTop,left=scroll.scrollLeft;
    const headings=[...trades.columns,'状态','操作'];
    if (standalone) {
      headings.unshift({name:'核对结果',kind:'comparison'});
      $('rate-current-trade').textContent=trades.document?.filename?'当前表：'+trades.document.filename:'';
      $('rate-recompare').disabled=!trades.document || trades.comparing || uploads.trade.busy;
    }
    scroll.replaceChildren(dataTable(headings,rows));scroll.scrollTop=top;scroll.scrollLeft=left;
  }
  async function loadTrades() {
    if(!active() || trades.loading || trades.busy || uploads.trade.busy) return;
    trades.loading=true;const seq=trades.seq;
    let loaded=false;
    try {
      let document=null,columns=[],rows=[],total=0;
      for(let page=1;page<=trades.page;page++) {
        const data=await api('/transactions?'+new URLSearchParams({page,page_size:100}));
        if(seq!==trades.seq || !active()) return;
        if(page>1 && data.document?.id!==document?.id) {trades.page=1;return;}
        document=data.document;columns=data.columns;rows.push(...data.rows);total=data.total;
        if(rows.length>=total)break;
      }
      trades.document=document;trades.columns=columns;trades.rows=rows;trades.total=total;renderTrades();clearReadError('读取Excel工作表失败：');if(!uploads.trade.busy)setProgress('trade','已完成',100);
      loaded=true;
    } catch(e) { if(active())message('读取Excel工作表失败：'+e.message,true); }
    finally {
      trades.loading=false;
      if(loaded && active() && seq===trades.seq && trades.rows.length>=100*trades.page && trades.rows.length<trades.total && nearListEnd('rate-trade-results')) {
        trades.page++;
        loadTrades();
      }
    }
  }
  async function refreshComparison() {
    if(!active() || !trades.document) return;
    if(trades.comparing || uploads.trade.busy) {trades.compareAgain=true;return;}
    trades.comparing=true;const id=trades.document.id;
    if(standalone) $('rate-recompare').disabled=true;
    try {
      await api('/transactions/'+id+'/compare',{method:'POST',body:'{}'});
      if(trades.document?.id===id) await loadTrades();
    } catch(e) { if(active())message('工作行核对尚未更新：'+e.message,true); }
    finally {trades.comparing=false;if(standalone)$('rate-recompare').disabled=!trades.document || uploads.trade.busy;if(trades.compareAgain){trades.compareAgain=false;refreshComparison();}}
  }
  if (standalone) {
    const retry=button('重新核对',()=>refreshComparison());retry.id='rate-recompare';retry.disabled=true;
    const filename=node('span',undefined,'subtle');filename.id='rate-current-trade';
    $('rate-trade-upload').after(retry,filename);
  }
  $('rate-trade-results').addEventListener('scroll',()=>{const e=$('rate-trade-results');if(!trades.loading && trades.rows.length<trades.total && e.scrollTop+e.clientHeight>=e.scrollHeight-60){trades.page++;loadTrades();}});
  $('rate-trade-file').addEventListener('change',async()=>{
    const file=$('rate-trade-file').files[0];$('rate-trade-file').value='';
    if(!file || uploads.trade.busy)return;
    uploads.trade.busy=true;++trades.seq;$('rate-trade-upload').disabled=true;$('rate-trade-errors').replaceChildren();$('rate-trade-errors').hidden=true;
    setProgress('trade','上传中-'+file.name,0);
    try {
      const body=await encoded(file,f=>setProgress('trade','上传中-'+file.name,f*30));
      setProgress('trade','解析中-'+file.name,50);
      const data=await api('/transactions',{method:'POST',body:JSON.stringify({filename:file.name,file_base64:body})});
      trades.document=data.document;trades.columns=data.columns;trades.rows=data.rows;trades.total=data.total;trades.page=1;renderTrades();setProgress('trade','已完成',100);
    } catch(e) {uploadError('trade',file.name,e.message);setProgress('trade','已完成',100);}
    finally {uploads.trade.busy=false;$('rate-trade-upload').disabled=false;if(trades.compareAgain){trades.compareAgain=false;refreshComparison();}}
  });
  function openTrade(row) {
    if(trades.busy || !trades.document)return;
    stashTrade();const documentId=trades.document.id,key=tradeKey(documentId,row.id),draft=trades.drafts.get(key);
    trades.editing=draft?copy(draft):{documentId,rowId:row.id,version:row.version,cells:copy(row.cells),dirty:false};
    const editing=trades.editing;
    $('rate-trade-title').textContent='修改Excel工作行';$('rate-trade-source').textContent=`${trades.document.filename} · ${row.sheet||''} · 第${row.source_row}行 · 版本${editing.version}`;
    $('rate-trade-fields').replaceChildren();
    for(const col of trades.columns) {
      const label=node('label',col.name),input=node('input');input.value=editing.cells[col.id]??'';input.dataset.columnId=col.id;
      if(col.is_rate)input.inputMode='decimal';
      input.addEventListener('input',()=>{editing.cells[col.id]=input.value;editing.dirty=true;});label.append(input);$('rate-trade-fields').append(label);
    }
    $('rate-trade-evidence').textContent=print({original_cells:row.original_cells,read_errors:row.read_errors,comparison:row.comparison,version:row.version});
    tradeMessage(draft?'已恢复未保存草稿；保存时校验原版本'+(row.version!==draft.version?'，服务器已更新，请核对后再保存。':'。'):'');
    if(!$('rate-trade-modal').open)$('rate-trade-modal').showModal();
  }
  async function deleteTradeRow(row) {
    if(trades.busy||state.busy||!trades.document)return;
    const id=trades.document.id;
    if(!window.confirm('删除当前Excel工作行？原始Excel与历史核对批次保留。'))return;
    trades.busy=true;++trades.seq;
    try{
      const result=await api('/transactions/'+id+'/rows/'+row.id+'/delete',{method:'POST',body:JSON.stringify({version:row.version})});
      updateTradeAfterMutation(id,row.id,result,true);
      trades.drafts.delete(tradeKey(id,row.id));
      message('当前Excel工作行已删除；原始Excel与历史核对批次保留。');
    }catch(e){message('删除未完成：'+e.message+(e.status===409?'；记录已变化，请刷新后核对。':''),true);return;}
    finally{trades.busy=false;}
    await loadTrades();
    await refreshComparison();
  }
  function updateTradeAfterMutation(documentId,rowId,result,deleting) {
    if(trades.document?.id!==documentId)return;
    trades.document=result.document || trades.document;
    trades.rows=trades.rows.filter(row=>!deleting||row.id!==rowId).map(row=>({...(!deleting&&row.id===rowId?result.row:row),comparison:{status:'not_compared',reasons:[],matches:[]}}));
    if(deleting)trades.total=Math.max(0,trades.total-1);
    renderTrades();
  }
  function closeTrade() {if(trades.busy)return;stashTrade();$('rate-trade-modal').close();trades.editing=null;}
  $('rate-trade-close').addEventListener('click',closeTrade);
  $('rate-trade-reload').addEventListener('click',async()=>{
    const editing=trades.editing;if(!editing || trades.busy)return;
    if(editing.dirty && !window.confirm('放弃此工作行未保存草稿并读取服务器最新值？'))return;
    await loadTrades();
    const row=trades.document?.id===editing.documentId && trades.rows.find(r=>r.id===editing.rowId);
    if(!row){tradeMessage('当前Excel或工作行已变化，未丢弃草稿。',true);return;}
    trades.drafts.delete(tradeKey(editing.documentId,editing.rowId));editing.dirty=false;openTrade(row);
  });
  $('rate-trade-modal').addEventListener('cancel',e=>{e.preventDefault();closeTrade();});
  async function mutateTrade(action) {
    const editing=trades.editing;if(!editing || trades.busy)return;
    const deleting=action==='delete';
    if(deleting && !window.confirm('删除当前Excel工作行？未保存的修改将丢弃；原始Excel与历史核对批次保留，不会删除旧批次。'))return;
    trades.busy=true;for(const e of $('rate-trade-modal').querySelectorAll('button,input'))e.disabled=true;
    try {
      const payload=deleting?{version:editing.version}:{version:editing.version,cells:editing.cells};
      ++trades.seq;
      const result=await api('/transactions/'+editing.documentId+'/rows/'+editing.rowId+'/'+action,{method:'POST',body:JSON.stringify(payload)});
      updateTradeAfterMutation(editing.documentId,editing.rowId,result,deleting);
      trades.drafts.delete(tradeKey(editing.documentId,editing.rowId));editing.dirty=false;trades.busy=false;closeTrade();
      message(deleting?'当前Excel工作行已删除；原始Excel与历史核对批次保留。':'工作行修改已保存；历史核对批次保留原结论。');
    } catch(e) {editing.dirty=true;stashTrade();tradeMessage((deleting?'删除失败：':'保存失败：')+e.message+(e.status===409?'；服务器版本已变化，草稿保留，请重新读取后核对。':'；草稿保留。'),true);return;}
    finally {trades.busy=false;for(const e of $('rate-trade-modal').querySelectorAll('button,input'))e.disabled=false;}
    await loadTrades();
    await refreshComparison();
  }
  $('rate-trade-editor').addEventListener('submit',event=>{event.preventDefault();mutateTrade('save');});
  $('rate-trade-delete').addEventListener('click',()=>mutateTrade('delete'));
  window.addEventListener('icbc:workspace-change',enter);window.addEventListener('icbc:before-workspace-change',e=>{if(state.busy||trades.busy||((uploads.letter.busy||uploads.trade.busy)&&e.detail?.tab!=='rates')){e.preventDefault();message('当前正在提交，请等待完成。',true);}else {stash();stashTrade();}});
  window.addEventListener('beforeunload',e=>{if(!authLeaving&&(state.dirty||state.drafts.size||state.busy||trades.editing?.dirty||trades.drafts.size||trades.busy||uploads.letter.busy||uploads.trade.busy)){e.preventDefault();e.returnValue='';}});document.addEventListener('visibilitychange',()=>{if(active())loadList();});window.addEventListener('pagehide',()=>{clearTimeout(state.poll);releaseImage();});
  if(active())enter();
})();
