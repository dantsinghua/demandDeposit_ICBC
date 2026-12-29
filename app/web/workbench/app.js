'use strict';
const el = id => document.getElementById(id);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const encodeId = id => encodeURIComponent(id);
const opened = new Set();
const foldedInSearch = new Set();
function searchText() {
  const box = el('search');
  return box ? box.value.trim() : '';
}
function rowOpen(id) {
  return searchText() ? !foldedInSearch.has(id) : opened.has(id);
}
const views = ['ALL', 'DIFFERENCES', 'PENDING_REVIEW'];
const differences = ['ALL','MATCH','MISSING_LETTER'];
function chinaToday() {
  return new Intl.DateTimeFormat('sv-SE', {timeZone: 'Asia/Shanghai'}).format(new Date());
}
function chinaStamp() {
  const parts = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false
  }).formatToParts(new Date());
  const pick = type => parts.find(part => part.type === type).value;
  const hour = pick('hour') === '24' ? '00' : pick('hour');
  return pick('year') + pick('month') + pick('day') + hour + pick('minute') + pick('second');
}
const labels = ['全部记录','仅看差异','待确认利率函'];
const tabKey = 'workbench.pageTab';
function readPageTab() {
  try {
    const saved = sessionStorage.getItem(tabKey);
    if (saved === 'letters' || saved === 'trade' || saved === 'review') return saved;
  } catch (e) {}
  return 'letters';
}
function setPageTab(tab) {
  pageTab = tab === 'letters' || tab === 'review' ? tab : 'trade';
  try { sessionStorage.setItem(tabKey, pageTab); } catch (e) {}
}
let pageNumber = 1, currentView = 0, pageTab = readPageTab(), ledger, listVersion = 0, firstLoad = true;
let accountMaps = [];
let accountMapsPage = 1;
let pendingMapSave = null;
let pendingMapDelete = null;
let linkedLetterChoices = new Map();
let linkedLetterBankAccount = '';
let toastTimer, removal, pendingRefresh;

function toast(message) {
  const node = el('toast');
  node.textContent = message;
  clearTimeout(toastTimer);
  // 弹窗在最上层。提示也放到这一层，否则会被利率函、删除、导入这些窗口挡住。
  node.style.display = 'block';
  if (typeof node.showPopover === 'function' && !node.matches(':popover-open')) {
    try { node.showPopover(); } catch (error) {}
  }
  toastTimer = setTimeout(() => {
    node.style.display = 'none';
    if (typeof node.hidePopover === 'function' && node.matches(':popover-open')) {
      try { node.hidePopover(); } catch (error) {}
    }
  }, 3500);
}

function fmt(value) {
  if (value == null || value === '') return '';
  const [whole, fraction = ''] = String(value).split('.');
  return whole + '.' + fraction.replace(/0+$/, '').padEnd(2, '0') + '%';
}
function needsFileReview(value={}) {
  if(typeof value.reviewRequired==='boolean')return value.reviewRequired;
  if(value.reviewPolicy)return value.reviewPolicy!=='NATIVE_TEXT';
  return value.reviewStatus!=='NOT_REQUIRED';
}
function reviewLabel(group) {
  if(group.draftOnly&&group.analysisPending)return '识别中';
  if(group.pendingAssignment)return '条款待归属';
  if(group.draftOnly)return '待补全';
  // 点确认后进入总览：扫描件、图片显示已复核，正文函显示无需复核。
  if(group.reviewStatus==='VERIFIED' || group.reviewStatus==='NOT_REQUIRED'){
    return needsFileReview(group)?'已复核':'无需复核';
  }
  const issues=group.reviewIssues||[];
  if(issues.some(issue=>issue.includes('产品代码')))return '产品代码待补';
  if(issues.some(issue=>issue.includes('条件')))return '利率条件待核';
  if(issues.length)return '字段待核';
  if(!needsFileReview(group))return '无需复核';
  if(group.analysisPending && !group.reviewPolicy && typeof group.reviewRequired!=='boolean')return '识别中';
  return group.reviewStatus==='VERIFIED'?'已复核':'待复核';
}
function groupKey(group) { return group.letterId || 'source:' + group.sourceId + (group.draftGroupIndex ? ':'+group.draftGroupIndex : ''); }
function draftAccountPath(sourceId,groupId,accountId) {
  if(!sourceId||!groupId||!accountId)throw new Error('草稿已变更，请刷新后重试');
  return '/sources/'+encodeId(sourceId)+'/draft/groups/'+encodeId(groupId)+'/accounts/'+encodeId(accountId);
}
function actionButton(action,label,group,accountId='') {
  return '<button data-act="' + action + '" data-f="' + esc(groupKey(group)) + '" data-a="' + esc(accountId) + '">' + label + '</button>';
}
function productCell(account,span,placeholder='—') {
  return '<td class="product" rowspan="' + span + '"><div class="productLine"><b>' + esc(account.productName || '--') +
    '</b><span class="productCode">' + esc(account.productCode || (account.accountId?'待补产品代码':'')) + '</span></div><div class="ident"><span>银行账号</span><strong>' +
    esc(account.bankAccount) + '</strong>' +
    (account.openingBank?'<span>开户行</span><strong class="accountOpeningBank" title="'+esc(account.openingBank)+'">'+esc(account.openingBank)+'</strong>':'') +
    '<span>大额支付账号</span><strong>' + esc(account.paymentAccount || placeholder) + '</strong></div>' +
    (account.otherLetterCount>0 ? '<small class="fileInfo">同一银行下，该产品和账号另有 '+esc(account.otherLetterCount)+' 份利率函</small>' : '') + '</td>';
}
function tradeAccountCell(number) {
  return '<td class="tradeAccount">' + esc(number || '--') + '</td>';
}
const arrow = '<span class="symbol" aria-hidden="true"><svg width="14" height="14" viewBox="0 0 16 16" fill="none"><path d="M6 3.5 10.5 8 6 12.5" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg></span>';
function toggleButton(id, expanded, title) {
  return '<button class="branch" aria-expanded="' + expanded + '" data-act="toggle" data-f="' + esc(id) + '">' +
    arrow + title + '</button>';
}
function discrepancyReasons(row, withoutRate) {
  const reasons = [...(row.conditionCheck?.reasons || [])];
  if(row.basisIssue)reasons.push(row.basisIssue);
  if (!withoutRate && row.differentFields?.includes('annualRatePct') && row.transactionValue && row.letterValue) {
    reasons.push('交易年利率 '+fmt(row.transactionValue.annualRatePct)+'，利率函年利率 '+fmt(row.letterValue.annualRatePct));
  }
  return [...new Set(reasons)].join('；');
}
function reasonNote(reason) {
  return reason ? '<small class="resultReason">'+esc(reason)+'</small>' : '';
}
function rateGapNote(row) {
  const fields = row.differentFields || [];
  if (fields.indexOf('annualRatePct') < 0 || !row.transactionValue || !row.letterValue) return '';
  return '<small class="rateGap"><span>交易表 ' + esc(fmt(row.transactionValue.annualRatePct) || '--') +
    '</span><span>利率函 ' + esc(fmt(row.letterValue.annualRatePct) || '--') + '</span></small>';
}
function placeReasonTip(note) {
  const tip = el('reasonTip');
  const text = note.textContent || '';
  if (!text || note.scrollWidth <= note.clientWidth + 1) {
    tip.hidden = true;
    return;
  }
  tip.textContent = text;
  tip.hidden = false;
  const box = note.getBoundingClientRect();
  const width = tip.offsetWidth;
  const height = tip.offsetHeight;
  let left = box.left;
  if (left + width > window.innerWidth - 8) left = window.innerWidth - width - 8;
  let top = box.bottom + 6;
  if (top + height > window.innerHeight - 8) top = box.top - height - 6;
  tip.style.left = Math.max(8, left) + 'px';
  tip.style.top = Math.max(8, top) + 'px';
}
function accountRows(group, item) { return accountRowList(group, item).join(''); }
function reviewAccountRows(group, item) {
  const account = item.account;
  const segments = (group.segments || []).filter(segment => segment && (segment.effectiveDate || segment.annualRatePct != null && segment.annualRatePct !== ''));
  const lines = segments.length ? segments : [null];
  const actions = account.accountId && (!group.draftOnly || group.draftGroupId)
    ? actionButton('account','修改',group,account.accountId) + actionButton('delAccount','删除',group,account.accountId)
    : '—';
  const label = group.draftOnly
    ? draftRowStatus(group, account, {letterValue: segments[0] || {}})
    : reviewLabel(group);
  const statusInner = '<span class="status" title="' + esc((group.reviewIssues || []).join('；') || label) + '">' + esc(label) + '</span>';
  return lines.map((segment, index) => {
    const span = lines.length;
    const head = index === 0 ? productCell(account, span) : '';
    const ops = index === 0 ? '<td class="rowops" rowspan="' + span + '">' + actions + '</td>' : '';
    const status = index === 0 ? '<td class="resultCell" rowspan="' + span + '">' + statusInner + '</td>' : '';
    return '<tr>' + head + '<td>' + esc(segment ? periodText(segment.effectiveDate) : '') + '</td><td class="rateNum">' +
      esc(segment ? fmt(segment.annualRatePct) : '') + '</td>' + status + ops + '</tr>';
  }).join('');
}
function periodText(start) {
  return start ? start + ' 起' : '未标明时间段';
}
function accountRowList(group, item) {
  const account = item.account;
  const rows = group.draftOnly && !item.rows.length ?
    [{sequence:null,differentFields:[],result:'REVIEW_REQUIRED'}] : item.rows;
  const merge = pageTab === 'review' && rows.length > 1;
  return rows.map((row, index) => {
    const dateDiff = row.differentFields.includes('effectiveDate');
    const rateDiff = row.differentFields.includes('annualRatePct');
    const review = group.draftOnly ? draftRowStatus(group,account,row) : row.missingProductCode ? '待补产品代码' : row.conditionPending ? '适用条件待核' : '交易归属待核';
    const status = row.comparisonOnly && !row.numericResult ?
      ({DATE_OUTSIDE_PERIOD:'日期不在函载范围',SEGMENT_RECOGNITION_ERROR:'待补利率段',REVIEW_REQUIRED:'适用利率段待核'}[row.result] || review) :
      row.comparisonOnly ? (row.numericResult==='MATCH'?'数值一致':'数值不一致')+' · '+review :
      group.draftOnly ? review : row.missingProductCode ? '待补产品代码' : {MISSING_TRANSACTION:'缺记录',DATE_OUTSIDE_PERIOD:'日期不在函载范围',SEGMENT_RECOGNITION_ERROR:'利率段识别异常',REVIEW_REQUIRED:row.conditionPending?'适用条件待核':'函载依据待核',MATCH:'一致',MISMATCH:'不一致',MISSING_LETTER:'缺失利率函'}[row.result];
    const reason = row.result === 'MISMATCH' ? [dateDiff && '日期',rateDiff && '利率'].filter(Boolean).join('、')+'不一致' : status;
    const detail = discrepancyReasons(row);
    const gap = rateGapNote(row);
    const badge = {MISSING_TRANSACTION:'neutral',DATE_OUTSIDE_PERIOD:'bad',SEGMENT_RECOGNITION_ERROR:'bad',REVIEW_REQUIRED:'neutral',MATCH:'',MISMATCH:'bad',MISSING_LETTER:'orphanBadge'}[row.numericResult||row.result];
    const shown = row.transactionValue || (row.result === 'MISSING_TRANSACTION' && row.letterValue) || {};
    const when = pageTab === 'review' ? periodText(shown.effectiveDate) : (shown.effectiveDate || '');
    const head = !merge || index === 0 ? tradeAccountCell(account.bankAccount) : '';
    const matched = !row.comparisonOnly && !group.draftOnly && row.result === 'MATCH';
    return '<tr' + (matched ? ' class="maintained"' : '') + '>' + head + '<td class="' + (dateDiff?'flag':'') + '">' +
      esc(when) + '</td><td class="rateNum ' + (rateDiff?'flag':'') + '">' +
      esc(fmt(shown.annualRatePct)) + '</td><td class="resultCell"><span' + (gap ? '' : ' title="' + esc(detail || reason) + '"') + ' class="status ' +
      badge + '">' + status + '</span>' + (gap ? gap + reasonNote(discrepancyReasons(row, true)) : reasonNote(detail)) + '</td></tr>';
  });
}
function draftRowStatus(group,account,row) {
  if(group.analysisPending)return '识别中';
  if(!account.productCode)return '待补产品代码';
  if(!account.productName||!account.bankAccount)return '待补产品户信息';
  if(group.pendingAssignment)return '条款待归属';
  if(group.draftBankMissing||!group.bank||group.bank==='待补全')return '待补落款银行';
  const segments=group.segments||[];
  if(segments.length>1&&segments.some(segment=>!segment?.effectiveDate||segment.annualRatePct==null||segment.annualRatePct===''))return '待补全';
  if(!row.letterValue?.effectiveDate||row.letterValue.annualRatePct==null||row.letterValue.annualRatePct==='')return '待补利率段';
  if(row.conditionPending)return '适用条件待核';
  return group.reviewRequired?'待复核':'待保存核对';
}
function displayKey(group) { return group.fileMembers ? 'file:' + group.fileKey : groupKey(group); }
function businessGroups() {
  const groups = pageTab === 'review' ? (ledger.reviewGroups || []) : (ledger.groups || []);
  return groups.flatMap(g => [g].concat(g.fileMembers || []));
}
function renderReviewGroup(group, nested) {
  const filename = esc(group.lastUploadFilename || group.filename);
  const received = group.lastUploadAt && !nested ? '<span class="fileInfo" title="最近上传时间（北京时间）">' +
    esc(new Date(group.lastUploadAt).toLocaleString('zh-CN', {timeZone:'Asia/Shanghai', month:'2-digit', day:'2-digit',
      hour:'2-digit', minute:'2-digit', second:'2-digit', hour12:false})) + '</span>' : '';
  if (!nested && group.fileMembers && group.fileMembers.length) {
    const members = [group].concat(group.fileMembers);
    const key = displayKey(group);
    const expanded = rowOpen(key);
    const sameBank = members.every(g => g.bank === group.bank) && ['识别中', '待确定归属', '待补全'].indexOf(group.bank) < 0;
    const title = sameBank
      ? '<span><strong>' + esc(group.bank) + '</strong><small>' + filename + '</small></span>'
      : '<strong>' + filename + '</strong>';
    const receipts = new Set(members.map(g => g.sourceId)).size;
    const count = receipts > 1 ? receipts + ' 次上传' : members.length + ' 个分组';
    return '<tr class="branchRow"><td colspan="5"><div class="fileHead">' + toggleButton(key, expanded, title) +
      '<span class="fileInfo">' + count + '</span>' + received + '</div></td></tr>' +
      (expanded ? members.map(g => renderReviewGroup(g, true)).join('') : '');
  }
  const expanded = nested || rowOpen(groupKey(group));
  const title = '<span><strong>' + esc(group.bank) + '</strong><small>' + filename + '</small></span>';
  const toggle = nested
    ? '<span class="fileInfo">' + esc(group.bank) + ' · ' + esc(group.filename) +
      (group.receivedAt ? ' · ' + esc(new Date(group.receivedAt).toLocaleString('zh-CN', {hour12:false})) : '') + '</span>'
    : toggleButton(groupKey(group), expanded, title);
  const label = reviewLabel(group);
  const statusInner = '<span class="status" title="' +
    esc((group.reviewIssues || []).join('；') || label) + '">' + esc(label) + '</span>';
  const counts = '<span class="fileInfo">' + group.accountCount + ' 户 · ' + (group.segments || []).length + ' 段</span>';
  const heading = expanded
    ? '<div class="fileHead">' + toggle + counts + received + '</div>'
    : '<div class="fileHead"><div class="foldedIdentity">' + toggle +
      '<div class="fileMeta">' + counts + received + '</div></div></div>';
  const fileLabel = group.draftOnly
    ? (group.pendingAssignment ? '确认归属' : '补全')
    : '文件设置';
  const actions = actionButton('file', fileLabel, group) +
    (group.pendingAssignment ? '' : actionButton('delFile', '删除', group));
  if (!expanded && (group.segments || []).length) {
    return group.segments.map((segment, i) => {
    const span = group.segments.length;
      return '<tr class="fileSegment">' + (i ? '' : '<td rowspan="' + span + '">' + heading + '</td>') +
        '<td>' + esc(periodText(segment.effectiveDate)) + '</td><td class="rateNum">' + esc(fmt(segment.annualRatePct)) +
        '</td>' + (i ? '' : '<td class="resultCell" rowspan="' + span + '">' + statusInner + '</td>') +
        (i ? '' : '<td class="rowops" rowspan="' + span + '">' + actions + '</td>') + '</tr>';
  }).join('');
  }
  return '<tr class="' + (nested ? 'fileMember' : 'branchRow') + '"><td>' + heading +
    '</td><td></td><td></td><td class="resultCell">' + statusInner + '</td><td class="rowops">' + actions + '</td></tr>' +
    (expanded
      ? (group.accounts || []).map(item => reviewAccountRows(group, item)).join('') +
        (!group.draftOnly
          ? '<tr><td colspan="5" class="addAccount">' + actionButton('addAccount', '＋ 添加产品户', group) + '</td></tr>'
          : '')
      : '');
}
function pushRate(list, rate) {
  if (rate && list.indexOf(rate) < 0) list.push(rate);
}
function byRate(a, b) {
  const left = parseFloat(a), right = parseFloat(b);
  if (left < right) return -1;
  if (left > right) return 1;
  return a < b ? -1 : a > b ? 1 : 0;
}
function letterReady(group) {
  if (!group || group.draftOnly || group.kind === 'MISSING_LETTER' || !group.letterId) return false;
  return group.reviewStatus === 'VERIFIED' || !needsFileReview(group);
}
function awaitingOverviewConfirm(group) {
  // 待确认、待复核都先留在待确认。点确认后才进入总览。
  return !!(group && !group.draftOnly && group.letterId && group.reviewStatus === 'PENDING');
}
function collectBranchLetters(groups) {
  const map = new Map();
  const add = (branch, group) => {
    if (!map.has(branch)) map.set(branch, []);
    const list = map.get(branch);
    if (!list.some(item => groupKey(item) === groupKey(group))) list.push(group);
  };
  const visit = group => {
    // 还没确认的函、待补全的草稿都留在待确认里办理，总览和「查看利率函」先不列出。
    if (!group || group.kind === 'MISSING_LETTER' || group.draftOnly || awaitingOverviewConfirm(group)) return;
    if (!group.letterId) return;
    if (!letterReady(group) && group.reviewStatus !== 'PENDING') return;
    const face = (overviewFace(group) || {}).face || group;
    const branches = new Set();
    branches.add(face.bank || group.bank || '未标明支行');
    (face.accounts || group.accounts || []).forEach(item => {
      const account = item.account || item;
      const opening = account.openingBank;
      if (opening) branches.add(opening);
    });
    branches.forEach(branch => add(branch, group));
  };
  (groups || []).forEach(group => {
    visit(group);
    (group.fileMembers || []).forEach(visit);
  });
  return map;
}
function attachBranchLetters(boards, branchLetters) {
  const seen = new Set(boards.map(board => board.branch));
  boards.forEach(board => {
    board.letters = branchLetters.get(board.branch) || [];
  });
  branchLetters.forEach((letters, branch) => {
    if (seen.has(branch) || !letters.length) return;
    boards.push({branch: branch, periods: [], details: [], letters: letters});
  });
  return boards;
}
function branchBoards(lines) {
  const map = new Map();
  lines.forEach(line => {
    if (!map.has(line.branch)) map.set(line.branch, []);
    map.get(line.branch).push(line);
  });
  return Array.from(map, entry => {
    const branch = entry[0], items = entry[1];
    const byPeriod = new Map(), byDetail = new Map();
    items.forEach(item => {
      if (!byPeriod.has(item.period)) byPeriod.set(item.period, {period: item.period, start: item.start, rates: [], rateItems: new Map()});
      const period = byPeriod.get(item.period);
      pushRate(period.rates, item.rate);
      if (item.letterId && item.segmentId) {
        const bucketKey = item.letterId + '\0' + item.segmentId;
        if (!period.rateItems.has(bucketKey)) period.rateItems.set(bucketKey, {rate: item.rate, raw: item.raw, letterId: item.letterId, segmentId: item.segmentId, period: item.period, accounts: []});
        const bucket = period.rateItems.get(bucketKey);
        if (!bucket.accounts.some(account => account.accountId === item.accountId)) bucket.accounts.push({accountId: item.accountId, product: item.product, account: item.account});
      }
      const key = item.product + '\0' + item.account + '\0' + (item.letterId || '') + '\0' + item.period;
      if (!byDetail.has(key)) byDetail.set(key, {product: item.product, account: item.account, period: item.period, start: item.start, rates: [], letterId: item.letterId, accountId: item.accountId});
      pushRate(byDetail.get(key).rates, item.rate);
    });
    const periods = Array.from(byPeriod.values()).sort((a, b) => a.start < b.start ? -1 : a.start > b.start ? 1 : 0);
    periods.forEach(period => {
      period.rates.sort(byRate);
      period.rateItems = Array.from(period.rateItems.values()).sort((a, b) => byRate(a.rate, b.rate));
    });
    const details = Array.from(byDetail.values()).sort((a, b) => a.product < b.product ? -1 : a.product > b.product ? 1 :
      a.account < b.account ? -1 : a.account > b.account ? 1 : a.letterId < b.letterId ? -1 : a.letterId > b.letterId ? 1 :
      a.start < b.start ? -1 : a.start > b.start ? 1 : 0);
    details.forEach(detail => detail.rates.sort(byRate));
    return {branch: branch, periods: periods, details: details, letters: []};
  });
}
const summaryRateLookup = new Map();
function renderBranch(board) {
  const key = 'branch:' + board.branch;
  const expanded = rowOpen(key);
  const periods = board.periods.length ? board.periods : [{period: '—', rateItems: []}];
  const lines = [];
  periods.forEach(period => {
    const items = period.rateItems && period.rateItems.length ? period.rateItems : [{rate: (period.rates || []).join('、') || '—'}];
    items.forEach(item => lines.push({period: period, item: item}));
  });
  const letterCount = (board.letters || []).length;
  const lettersBtn = letterCount
    ? '<button type="button" class="letterFilesBtn" data-act="branchLetters" data-b="' + esc(board.branch) +
      '">查看利率函' + (letterCount > 1 ? ' · ' + letterCount : '') + '</button>'
    : '';
  const summary = lines.map((line, i) => {
    const branchCell = i ? '' : '<td class="branchName" rowspan="' + lines.length + '" colspan="2">' +
      '<div class="branchHead">' + toggleButton(key, expanded, '<strong>' + esc(board.branch) + '</strong>') +
      lettersBtn + '</div></td>';
    const samePeriod = i > 0 && lines[i - 1].period === line.period;
    let periodCount = 0;
    if (!samePeriod) {
      for (let n = i; n < lines.length && lines[n].period === line.period; n += 1) periodCount += 1;
    }
    const periodCell = samePeriod ? '' : '<td class="summaryPeriod" rowspan="' + periodCount + '">' + esc(line.period.period) + '</td>';
    const item = line.item;
    if (item.letterId && item.segmentId) summaryRateLookup.set(board.branch + '\0' + item.letterId + '\0' + item.segmentId, item);
    const edit = item.letterId && item.segmentId
      ? '<button type="button" data-act="summaryRate" data-f="' + esc(item.letterId) + '" data-seg="' + esc(item.segmentId) +
        '" data-b="' + esc(board.branch) + '">修改</button>'
      : '';
    return '<tr class="fileSegment">' + branchCell + periodCell + '<td class="rateNum">' +
      esc(item.rate || '—') + '</td><td class="rowops">' + edit + '</td></tr>';
  }).join('');
  if (!expanded) return summary;
  let details = '';
  let index = 0;
  while (index < board.details.length) {
    const line = board.details[index];
    let span = 1;
    while (index + span < board.details.length && board.details[index + span].product === line.product &&
      board.details[index + span].account === line.account && board.details[index + span].letterId === line.letterId) span += 1;
    for (let offset = 0; offset < span; offset += 1) {
      const row = board.details[index + offset];
      const head = offset ? '' : '<td class="accountCell" rowspan="' + span + '">' + esc(line.product) + '</td><td class="accountCell" rowspan="' + span + '">' + esc(line.account) + '</td>';
      const ops = offset ? '' : '<td class="rowops" rowspan="' + span + '">' +
        (line.letterId && line.accountId
          ? '<button data-act="letterAccount" data-f="' + esc(line.letterId) + '" data-a="' + esc(line.accountId) + '">修改</button>' +
            '<button data-act="delAccount" data-f="' + esc(line.letterId) + '" data-a="' + esc(line.accountId) + '">删除</button>'
          : '') +
        '</td>';
      details += '<tr class="branchDetail">' + head + '<td>' + esc(row.period) + '</td><td class="rateNum">' +
        esc(row.rates.join('、') || '—') + '</td>' + ops + '</tr>';
    }
    index += span;
  }
  return summary + details;
}
function overviewLetterGroups() {
  const groups = ledger && ledger.letterGroups || [];
  return groups.flatMap(group => [group].concat(group.fileMembers || []));
}
function findLetterGroup(letterId) {
  const groups = overviewLetterGroups();
  for (let i = 0; i < groups.length; i += 1) {
    if (groups[i].letterId === letterId) return groups[i];
  }
  return null;
}
function findOverviewLetterByKey(key) {
  return overviewLetterGroups().find(group => groupKey(group) === key) || null;
}
async function loadLedgerGroups(query) {
  const groups = [];
  let page = 1;
  let response;
  do {
    const params = new URLSearchParams(Object.assign({}, query, {page: String(page)}));
    response = await workbench.request('/ledger?' + params);
    groups.push.apply(groups, response.groups || []);
    page += 1;
  } while (response.page * response.pageSize < response.totalGroups && page < 51);
  return groups;
}
function confirmedLettersForAccount(groups, bankAccount) {
  const seen = new Set();
  const found = [];
  (groups || []).forEach(group => {
    [group].concat(group.fileMembers || []).forEach(item => {
      const face = overviewFace(item);
      if (!face || item.reviewStatus === 'PENDING' || seen.has(item.letterId)) return;
      const accounts = (face.face.accounts || []).map(entry => entry.account || entry);
      if (!accounts.some(account => (account.bankAccount || '').trim() === bankAccount)) return;
      seen.add(item.letterId);
      found.push(item);
    });
  });
  return found;
}
function linkedLetterMeta(group, bankAccount) {
  const face = (overviewFace(group) || {}).face || group;
  const accounts = (face.accounts || []).map(entry => entry.account || entry);
  const matched = accounts.filter(account => (account.bankAccount || '').trim() === bankAccount);
  const codes = [...new Set(matched.map(account => (account.productCode || '').trim()).filter(Boolean))];
  const segments = (face.segments || group.segments || []).length;
  return [face.bank || group.bank || '', codes.join('、'), segments + ' 段'].filter(Boolean).join(' · ');
}
function linkedAccountId(group, bankAccount) {
  const face = (overviewFace(group) || {}).face || group;
  const accounts = (face.accounts || []).map(entry => entry.account || entry);
  const matched = accounts.find(account => (account.bankAccount || '').trim() === bankAccount);
  return matched && matched.accountId || '';
}
async function openLinkedAccount(group, bankAccount) {
  const accountId = linkedAccountId(group, bankAccount);
  if (!accountId) {
    toast('没有找到对应产品户，请刷新后重试');
    return;
  }
  await openEditor('account', group, accountId);
}
function openLinkedLetterPicker(bankAccount, letters) {
  const dialog = el('letterFiles');
  const body = el('letterFilesBody');
  const title = el('letterFilesTitle');
  if (!dialog || !body || !title) {
    toast('利率函窗口暂不可用，请刷新后重试');
    return;
  }
  linkedLetterChoices = new Map(letters.map(group => [group.letterId, group]));
  linkedLetterBankAccount = bankAccount;
  title.textContent = '选择利率函';
  body.textContent = '';
  letters.forEach(group => {
    const row = document.createElement('div');
    row.className = 'letterFileRow';
    const head = document.createElement('div');
    head.className = 'fileHead';
    const name = document.createElement('strong');
    name.textContent = group.filename || '利率函';
    const meta = document.createElement('span');
    meta.className = 'fileInfo';
    meta.textContent = linkedLetterMeta(group, bankAccount);
    const ops = document.createElement('span');
    ops.className = 'rowops';
    ops.innerHTML = '<button type="button" data-act="linkedAccount" data-f="' + esc(group.letterId) + '">修改产品户</button>';
    head.append(name, meta, ops);
    row.appendChild(head);
    body.appendChild(row);
  });
  if (!dialog.open) dialog.showModal();
}
async function openLinkedLetters(bankAccount) {
  const groups = await loadLedgerGroups({groupByFile: '1', view: 'OVERVIEW', difference: 'ALL', pageSize: '24', q: bankAccount});
  const letters = confirmedLettersForAccount(groups, bankAccount);
  if (!letters.length) {
    toast('没有找到已确认的利率函，请刷新后重试');
    return;
  }
  if (letters.length === 1) {
    linkedLetterChoices = new Map();
    linkedLetterBankAccount = bankAccount;
    await openLinkedAccount(letters[0], bankAccount);
    return;
  }
  openLinkedLetterPicker(bankAccount, letters);
}
function openBranchLetters(branch) {
  const dialog = el('letterFiles');
  const body = el('letterFilesBody');
  const title = el('letterFilesTitle');
  if (!dialog || !body || !title) {
    toast('利率函窗口暂不可用，请刷新后重试');
    return;
  }
  const letters = (ledger && ledger.branchLetters && typeof ledger.branchLetters.get === 'function'
    ? ledger.branchLetters.get(branch)
    : null) || [];
  title.textContent = (branch || '未标明支行') + ' · 利率函';
  body.textContent = '';
  if (!letters.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = '暂无利率函';
    body.appendChild(empty);
  } else {
    letters.forEach(group => {
      const row = document.createElement('div');
      row.className = 'letterFileRow';
      const head = document.createElement('div');
      head.className = 'fileHead';
      const name = document.createElement('strong');
      name.textContent = group.filename || '利率函';
      const meta = document.createElement('span');
      meta.className = 'fileInfo';
      const face = ((overviewFace(group) || {}).face) || group;
      meta.textContent = ((face.accounts || []).length || group.accountCount || 0) + ' 户 · ' +
        ((face.segments || group.segments || []).length) + ' 段';
      const ops = document.createElement('span');
      ops.className = 'rowops';
      const key = esc(groupKey(group));
      const fileLabel = group.draftOnly ? (group.pendingAssignment ? '确认归属' : '补全') : '文件设置';
      ops.innerHTML =
        '<button type="button" data-act="file" data-f="' + key + '">' + fileLabel + '</button>' +
        (group.draftOnly ? '' : '<button type="button" data-act="addAccount" data-f="' + key + '">＋ 产品户</button>') +
        '<button type="button" data-act="delFile" data-f="' + key + '">' +
        '删函</button>';
      head.append(name, meta, ops);
      row.appendChild(head);
      body.appendChild(row);
    });
  }
  if (!dialog.open) dialog.showModal();
}
function overviewFace(group) {
  // 待确认、待复核先不进总览。已确认的函用现网内容，避免被旧快照锁住。
  if (!group || group.kind === 'MISSING_LETTER' || group.draftOnly || !group.letterId) return null;
  if (group.reviewStatus === 'PENDING') return null;
  if (letterReady(group)) return {face: group, editable: true};
  return null;
}
function guidePendingReview(message) {
  toast(message || '已进入待确认。点确认后进入利率函总览');
}
function absorbReviewGroups(letterGroups, reviewGroups) {
  const seen = new Set();
  const mark = group => {
    seen.add(groupKey(group));
    (group.fileMembers || []).forEach(item => seen.add(groupKey(item)));
  };
  (letterGroups || []).forEach(mark);
  const extra = [];
  (reviewGroups || []).forEach(group => {
    if (seen.has(groupKey(group))) return;
    const members = (group.fileMembers || []).filter(item => !seen.has(groupKey(item)));
    seen.add(groupKey(group));
    members.forEach(item => seen.add(groupKey(item)));
    extra.push(members.length === (group.fileMembers || []).length ? group : Object.assign({}, group, {fileMembers: members}));
  });
  return (letterGroups || []).concat(extra);
}
function letterLines(groups) {
  const lines = [];
  const visit = group => {
    const view = overviewFace(group);
    if (!view) return;
    const face = view.face;
    const editable = view.editable;
    const segments = face.segments || [];
    (face.accounts || []).forEach(item => {
      const account = item.account || {};
      const branch = account.openingBank || face.bank || group.bank || '未标明支行';
      const rows = (item.rows || []).filter(row => {
        const letter = row.letterValue || {};
        return letter.annualRatePct != null && letter.annualRatePct !== '';
      });
      const terms = rows.length ? rows.map(row => {
        const letter = row.letterValue || {};
        return {start: letter.effectiveDate || '', rate: fmt(letter.annualRatePct), raw: letter.annualRatePct, segmentId: row.segmentId};
      }) : segments.map(seg => ({start: seg.effectiveDate || '', rate: fmt(seg.annualRatePct), raw: seg.annualRatePct, segmentId: seg.segmentId}));
      terms.forEach(term => {
        lines.push({branch: branch, product: account.productCode || '—', account: account.bankAccount || '—',
          letterId: editable ? group.letterId : '', accountId: editable ? account.accountId : '',
          segmentId: editable ? term.segmentId : '', raw: term.raw,
          period: periodText(term.start), start: term.start, rate: term.rate});
      });
    });
  };
  (groups || []).forEach(group => {
    visit(group);
    (group.fileMembers || []).forEach(visit);
  });
  return lines;
}
function renderTradeGroup(group) { return tradeRowList(group).join(''); }
// 交易表核对结果按明细行分页：每个元素是一条独立的 <tr>（产品单元格 rowspan=1），可安全跨页切分。
function tradeRowList(group) {
  if (group.kind === 'MISSING_LETTER') {
    return (group.rows || []).map(row => {
      const value = row.transactionValue || {};
      return '<tr class="missingRecord">' + tradeAccountCell(row.bankAccount) +
        '<td>' + esc(value.effectiveDate || '--') + '</td><td class="rateNum">' + esc(fmt(value.annualRatePct) || '--') +
        '</td><td class="resultCell"><span class="status orphanBadge">缺失利率函</span>' + reasonNote(discrepancyReasons(row)) + '</td></tr>';
    });
  }
  return [group].concat(group.fileMembers || []).flatMap(member =>
    (member.accounts || []).flatMap(item => accountRowList(member, item)));
}
// 分页条：‹ 上一页 · 页码 · 下一页 ›，首末页时箭头置灰。
function pagerHtml(pages) {
  const nums = Array.from({length:pages},(_,i)=>'<button class="'+(pageNumber===i+1?'active':'')+'" data-page="'+(i+1)+'">'+(i+1)+'</button>').join('');
  return '<button class="pagerArrow" data-page="prev" aria-label="上一页" title="上一页"'+(pageNumber<=1?' disabled':'')+'>‹</button>' + nums +
    '<button class="pagerArrow" data-page="next" aria-label="下一页" title="下一页"'+(pageNumber>=pages?' disabled':'')+'>›</button>';
}
function tradeRowCount(groups) {
  return (groups || []).reduce((n, group) => n + tradeRowList(group).length, 0);
}
function mapRows() {
  const q = (el('accountMapsSearch').value || '').trim();
  if (!q) return accountMaps;
  return accountMaps.filter(row => [row.unlinked ? '未关联' : '已关联', row.bankAccount, row.productCode, row.productName, row.branch, row.department]
    .some(value => String(value || '').includes(q)));
}
function accountMapsSize() {
  const size = Number(el('accountMapsSize').value);
  return size === 20 || size === 50 || size === 100 ? size : 10;
}
function drawAccountMaps() {
  const rows = mapRows();
  const size = accountMapsSize();
  const pages = Math.max(1, Math.ceil(rows.length / size));
  if (accountMapsPage > pages) accountMapsPage = pages;
  const from = (accountMapsPage - 1) * size;
  const slice = rows.slice(from, from + size);
  el('accountMapsRows').innerHTML = slice.map((row, index) => '<tr data-map="' + esc(row.bankAccount) + '">' +
    '<td>' + (from + index + 1) + '</td>' +
    '<td>' + esc(row.bankAccount) + '</td>' +
    '<td><input data-field="productCode" value="' + esc(row.productCode) + '"></td>' +
    '<td><input data-field="productName" value="' + esc(row.productName) + '"></td>' +
    '<td><input data-field="branch" value="' + esc(row.branch) + '"></td>' +
    '<td><input data-field="department" value="' + esc(row.department) + '"></td>' +
    '<td>' + (row.unlinked ? '<span class="mapUnlinked">未关联</span>' : '<button type="button" class="mapLinked" data-act="open-map-letter">已关联</button>') + '</td>' +
    '<td class="rowops"><button type="button" data-act="save-map">保存</button>' +
    (row.unlinked ? '<button type="button" data-act="del-map">删除</button>' : '') + '</td></tr>').join('') ||
    '<tr><td colspan="8" class="empty">确认利率函后，这里会按产品户列出维护关系</td></tr>';
  el('accountMapsRange').textContent = rows.length + '个银行账号';
  const nums = Array.from({length: pages}, (_, i) => '<button type="button" class="' + (accountMapsPage === i + 1 ? 'active' : '') + '" data-map-page="' + (i + 1) + '">' + (i + 1) + '</button>').join('');
  el('accountMapsPager').innerHTML = '<button type="button" data-map-page="prev"' + (accountMapsPage <= 1 ? ' disabled' : '') + '>‹</button>' + nums +
    '<button type="button" data-map-page="next"' + (accountMapsPage >= pages ? ' disabled' : '') + '>›</button>';
}
async function openAccountMaps() {
  const mapped = await workbench.request('/account-maps');
  accountMaps = mapped.items || [];
  accountMapsPage = 1;
  el('accountMapsSearch').value = '';
  drawAccountMaps();
  el('accountMaps').showModal();
}
function draw() {
  if (!ledger) return;
  const s = ledger.statistics;
  const counts = [s.letterCount,s.accountCount,s.mismatchSegmentCount,s.missingTransactionCount];
  el('stats').innerHTML=['生效利率函','识别产品户','有差异利率段','交易表缺失'].map((label,i)=>
    '<div class="metric"><label><span class="ico">'+['▦','✓','≠','◷'][i]+'</span>'+label+'</label><b>'+counts[i]+'</b><small>'+['份','户','段','段'][i]+'</small></div>').join('');
  const letters = pageTab === 'letters';
  const review = pageTab === 'review';
  reasonTip.hidden = true;
  el('type').hidden = letters || review;
  el('tradeDayLabel').hidden = letters || review;
  el('accountMapsBtn').hidden = !letters;
  el('tabs').innerHTML =
    '<button data-tab="letters" class="' + (letters ? 'active' : '') + '">利率函总览</button>' +
    '<button data-tab="trade" class="' + (!letters && !review ? 'active' : '') + '">交易表核对结果</button>' +
    '<button data-tab="review" class="' + (review ? 'active' : '') + '">待确认利率函</button>';
  const table = document.querySelector('.ledger table');
  if (letters) {
    summaryRateLookup.clear();
    const boards = ledger.letterBoards || [];
    table.querySelector('colgroup').innerHTML = '<col><col><col><col><col class="opsCol">';
    table.querySelector('thead').innerHTML = '<tr><th>支行 / 产品代码</th><th>银行账号</th><th>时间段</th><th>年利率</th><th>操作</th></tr>';
    const size = Number(el('size').value) || 10;
    const pages = Math.max(1, Math.ceil(boards.length / size));
    if (pageNumber > pages) pageNumber = pages;
    const slice = boards.slice((pageNumber - 1) * size, pageNumber * size);
    el('rows').innerHTML = slice.map(board => renderBranch(board)).join('') ||
      '<tr><td colspan="5" class="empty">没有符合条件的记录</td></tr>';
    el('range').textContent = '共 ' + boards.length + ' 个支行';
    el('pager').innerHTML = pagerHtml(pages);
    return;
  }
  table.querySelector('colgroup').innerHTML = review
    ? '<col class="productCol"><col><col><col class="resultCol"><col class="opsCol">'
    : '<col class="seqCol"><col class="productCol"><col><col><col class="resultCol">';
  table.querySelector('thead').innerHTML = review
    ? '<tr><th>支行 / 产品户</th><th>时间段</th><th>年利率</th><th>状态</th><th>操作</th></tr>'
    : '<tr><th class="seqCol">序号</th><th>银行账号</th><th>生效时间</th><th>年利率</th><th class="resultCell">核对结果</th></tr>';
  const groups = review ? (ledger.reviewGroups || []) : (ledger.groups || []);
  const tradeRows = review ? null : groups.flatMap(tradeRowList);
  const size = Number(el('size').value) || 10;
  const pages = Math.max(1, Math.ceil((review ? groups.length : tradeRows.length) / size));
  if (pageNumber > pages) pageNumber = pages;
  const from = (pageNumber - 1) * size, to = pageNumber * size;
  el('rows').innerHTML = (review
    ? groups.slice(from, to).map(group => renderReviewGroup(group))
    : tradeRows.slice(from, to).map((html, index) => html.replace(/<tr([^>]*)>/, '<tr$1><td class="seq">' + (from + index + 1) + '</td>'))).join('') ||
    '<tr><td colspan="5" class="empty">没有符合条件的记录</td></tr>';
  el('range').textContent = review
    ? '共 ' + groups.length + ' 份待确认利率函'
    : '共 ' + ((ledger.filteredSegmentCount || 0) + (ledger.filteredMissingLetterCount || 0)) + ' 条核对明细';
  el('pager').innerHTML = pagerHtml(pages);
}
async function loadGroups(base, seq) {
  const groups = [];
  let response, guard = 0;
  do {
    const query = new URLSearchParams(Object.assign({}, base, {page: String(response ? response.page + 1 : 1)}));
    response = await workbench.request('/ledger?' + query);
    if (seq !== listVersion) return null;
    groups.push.apply(groups, response.groups || []);
    guard += 1;
  } while (response.page * response.pageSize < response.totalGroups && guard < 50);
  return {response: response, groups: groups};
}
async function refreshAccountMaps() {
  if (!el('accountMaps').open) return;
  const mapped = await workbench.request('/account-maps');
  accountMaps = mapped.items || [];
  drawAccountMaps();
}
async function refresh(page=pageNumber) {
  clearTimeout(pendingRefresh);
  const seq = ++listVersion;
  pageNumber = page;
  if (!el('tradeDay').value) el('tradeDay').value = chinaToday();
  const base = {groupByFile:'1', view:'ALL', difference:differences[el('type').selectedIndex],
    q:el('search').value.trim(), pageSize:'24'};
  if(currentUpload && currentUpload.items.length>1 && currentUpload.items.some(item=>item.state==='WAITING' || item.state==='UPLOADING' || inQueue(item))) {
    base.hidePendingDrafts='1';
  }
  try {
    const trade = await loadGroups(Object.assign({}, base, {day: el('tradeDay').value}), seq);
    if (!trade) return;
    const letters = await loadGroups(Object.assign({}, base, {view:'OVERVIEW', difference:'ALL'}), seq);
    if (!letters) return;
    const pending = await loadGroups(Object.assign({}, base, {view:'PENDING_REVIEW', difference:'ALL'}), seq);
    if (!pending) return;
    const groups = trade.groups;
    ledger = trade.response;
    ledger.groups = groups;
    ledger.letterGroups = absorbReviewGroups(letters.groups, pending.groups);
    ledger.branchLetters = collectBranchLetters(ledger.letterGroups);
    ledger.letterBoards = attachBranchLetters(branchBoards(letterLines(letters.groups)), ledger.branchLetters);
    ledger.reviewGroups = pending.groups;
    const size = Number(el('size').value) || 10;
    const total = pageTab === 'letters' ? ledger.letterBoards.length
      : pageTab === 'review' ? ledger.reviewGroups.length
      : tradeRowCount(ledger.groups);
    pageNumber = Math.min(page, Math.max(1, Math.ceil(total / size) || 1));
      firstLoad = false;
    draw();
    await refreshAccountMaps();
    const reviewing = (ledger.reviewGroups || []).some(group =>
      group.analysisPending || (group.fileMembers || []).some(member => member.analysisPending));
    if (ledger.recognitionPending || reviewing ||
        groups.some(group => group.analysisPending || (group.fileMembers || []).some(member => member.analysisPending))) {
      pendingRefresh = setTimeout(() => refresh(pageNumber), 2500);
    }
  } catch(e) {
    if (seq !== listVersion) return;
    ledger = null;
    el('rows').innerHTML='<tr><td colspan="5" class="empty">'+esc(e.message)+'</td></tr>';
    for (const id of ['stats','range','pager']) el(id).replaceChildren();
    toast(e.message);
  }
}
el('tabs').addEventListener('click', e=>{
  const b=e.target.closest('[data-tab]'); if (!b) return;
  setPageTab(b.dataset.tab);
  pageNumber = 1;
  draw();
});
el('pager').addEventListener('click',e=>{
  const b=e.target.closest('[data-page]'); if(!b||b.disabled)return;
  const pages=el('pager').querySelectorAll('[data-page]:not(.pagerArrow)').length||1;
  const v=b.dataset.page;
  pageNumber=v==='prev'?Math.max(1,pageNumber-1):v==='next'?Math.min(pages,pageNumber+1):Number(v);
  draw();
});
el('search').addEventListener('input',()=>{ foldedInSearch.clear(); refresh(1); });
el('size').addEventListener('change',()=>{pageNumber=1;draw();});
el('type').addEventListener('change',()=>{refresh(1);});
el('tradeDay').addEventListener('change',()=>{refresh(1);});
const reasonTip = document.createElement('div');
reasonTip.id = 'reasonTip';
reasonTip.hidden = true;
document.body.append(reasonTip);
el('rows').addEventListener('mouseover', e => {
  const note = e.target.closest('.resultReason');
  if (!note) { reasonTip.hidden = true; return; }
  placeReasonTip(note);
});
el('rows').addEventListener('mouseout', e => {
  const note = e.target.closest('.resultReason');
  if (!note || (e.relatedTarget && note.contains(e.relatedTarget))) return;
  reasonTip.hidden = true;
});
document.querySelector('.ledger').addEventListener('scroll', () => { reasonTip.hidden = true; });
window.addEventListener('scroll', () => { reasonTip.hidden = true; }, {passive: true});
let summaryRateEdit = null;
const rateNumber = /^\d+(?:\.\d+)?$/;
async function openSummaryRate(item) {
  let letter;
  try {
    letter = await workbench.request('/letters/' + encodeId(item.letterId));
  } catch (error) {
    toast(error.message);
    return;
  }
  const segment = (letter.segments || []).find(seg => seg.segmentId === item.segmentId);
  if (!segment) { toast('利率函已变更，请刷新后重试'); return; }
  summaryRateEdit = {item: item, letter: letter, raw: String(segment.annualRatePct)};
  const names = [];
  (letter.accounts || []).forEach(account => {
    const name = account.productName || account.bankAccount;
    if (name && names.indexOf(name) < 0) names.push(name);
  });
  el('rateEditTitle').textContent = '修改 ' + (item.period || '该时间段') + '的利率';
  el('rateEditWho').textContent = '用于' + (names.join('、') || '该账号');
  el('rateEditValue').value = summaryRateEdit.raw;
  el('rateEdit').returnValue = '';
  el('rateEdit').showModal();
}
el('rateEdit').querySelector('form').addEventListener('submit', e => {
  if (!e.submitter || e.submitter.value !== 'yes') return;
  if (!rateNumber.test(el('rateEditValue').value.trim())) {
    e.preventDefault();
    toast('请填写非负年利率');
  }
});
el('rateEdit').addEventListener('close', async () => {
  const edit = summaryRateEdit;
  summaryRateEdit = null;
  if (!edit || el('rateEdit').returnValue !== 'yes') return;
  const item = edit.item, letter = edit.letter;
  const value = el('rateEditValue').value.trim();
  if (!rateNumber.test(value)) { toast('请填写非负年利率'); return; }
  if (Number(value) === Number(edit.raw)) return;
  try {
    const segments = (letter.segments || []).map(seg => ({
      segmentId: seg.segmentId,
      effectiveDate: seg.effectiveDate,
      endDateExclusive: seg.endDateExclusive || null,
      annualRatePct: seg.segmentId === item.segmentId ? value : String(seg.annualRatePct)
    }));
    const accounts = (letter.accounts || []).map(account => ({
      accountId: account.accountId,
      productName: account.productName,
      productCode: account.productCode,
      bankAccount: account.bankAccount,
      paymentAccount: account.paymentAccount || null
    }));
    await workbench.request('/letters/' + encodeId(item.letterId), {
      method: 'PUT', version: letter.version,
      json: {bank: letter.bank, accounts: accounts, segments: segments, anchors: letter.anchors || [], action: 'SAVE'}
    });
    await refresh();
    toast('利率函总览已更新，已导入的交易表核对结果不变，后续导入交易表将按照利率函的最新情况核对。');
  } catch (error) {
    toast(error.message);
  }
});
async function handleLetterAction(act, id, accountId) {
  // 总览删户/改户优先用利率函分组；交易表分组可能未带上该产品户，会导致删除无响应
  const group = findOverviewLetterByKey(id) || findLetterGroup(id) ||
    businessGroups().find(g => groupKey(g) === id);
  if (!group) { toast('请刷新后重试'); return; }
  if (act.startsWith('del')) {
    const acc = (group.accounts || []).map(item => item.account).find(account => account && account.accountId === accountId);
    if (act === 'delAccount' && !acc) { toast('产品户已变更，请刷新后重试'); return; }
    let path, version = group.version;
    if (group.draftOnly && act === 'delAccount') {
      path = draftAccountPath(group.sourceId, group.draftGroupId, accountId);
      version = group.draftVersion;
      if (!Number.isSafeInteger(version)) { toast('请刷新后重试'); return; }
    } else if (group.draftOnly) {
      path = '/sources/' + encodeId(group.sourceId);
      try {
        version = group.draftVersion != null ? group.draftVersion : (await workbench.request(path + '/draft')).draftVersion;
      } catch (error) { toast(error.message); return; }
      if (!Number.isSafeInteger(version)) { toast('请刷新后重试'); return; }
    } else {
      path = '/letters/' + encodeId(group.letterId || id) + (act === 'delAccount' ? '/accounts/' + encodeId(accountId) : '');
    }
    const letterName = group.filename || group.bank || '这封利率函';
    removal = {path: path, version: version, closeLetterFiles: el('letterFiles').open, needsReview: needsFileReview(group),
      uploadReview: group.reviewStatus==='PENDING'};
    el('confirm').returnValue = '';
    el('confirmTitle').textContent = '确认删除';
    const detail = el('detail');
    detail.replaceChildren();
    if (acc) {
      detail.textContent = '删除产品户「' + acc.productName + '」及其交易匹配记录？同文件其他产品户保留。';
    } else if (group.draftOnly) {
      detail.textContent = '删除上传的原件「' + group.filename + '」？';
    } else {
      detail.append('删除「' + letterName + '」的利率函？', document.createElement('br'),
        '已导入的交易表核对结果不变，后续导入交易表将按照利率函的最新情况核对。');
    }
    if (group.draftOnly && act === 'delFile' && group.uploadCount > 1) {
      el('detail').textContent += '本次只撤回所选上传，其他同原件回执保留。';
    }
    if (el('letterFiles').open) el('letterFiles').close();
    el('confirm').showModal();
    return;
  }
  if (el('letterFiles').open) el('letterFiles').close();
  await openEditor(act, group, accountId);
}
el('accountMapsBtn').addEventListener('click', async () => {
  try { await openAccountMaps(); }
  catch (error) { toast(error.message); }
});
el('accountMapsExport').addEventListener('click', async () => {
  const button = el('accountMapsExport');
  button.disabled = true;
  try { await workbench.download('/account-maps/export.xlsx', '账号部门_' + chinaStamp() + '.xlsx'); }
  catch (error) { toast(error.message); }
  finally { button.disabled = false; }
});
const askMapImport = changes => {
  const body = el('mapImportConfirmBody');
  body.textContent = '';
  const scroll = document.createElement('div');
  scroll.className = 'failScroll';
  const table = document.createElement('table');
  const head = document.createElement('thead');
  const headRow = document.createElement('tr');
  ['银行账号', '变动项', '原值', '改后值'].forEach(name => {
    const cell = document.createElement('th');
    cell.scope = 'col';
    cell.textContent = name;
    headRow.appendChild(cell);
  });
  head.appendChild(headRow);
  const rows = document.createElement('tbody');
  changes.forEach(item => {
    (item.fields || []).forEach(field => {
      const row = document.createElement('tr');
      [item.bankAccount || '', field.label || '', field.before || '—', field.after || '—'].forEach(value => {
        const cell = document.createElement('td');
        cell.textContent = value;
        row.appendChild(cell);
      });
      rows.appendChild(row);
    });
  });
  table.append(head, rows);
  scroll.appendChild(table);
  body.appendChild(scroll);
  el('mapImportConfirmCount').textContent = '共 ' + changes.length + ' 个银行账号有变动';
  const dialog = el('mapImportConfirm');
  dialog.returnValue = '';
  dialog.showModal();
  return new Promise(resolve => {
    const done = () => {
      dialog.removeEventListener('close', done);
      resolve(dialog.returnValue === 'yes' ? 'yes' : null);
    };
    dialog.addEventListener('close', done);
  });
};
el('accountMapsImport').addEventListener('click', () => el('accountMapsFile').click());
el('accountMapsFile').addEventListener('change', async () => {
  const input = el('accountMapsFile');
  const file = input.files[0];
  if (!file || input.disabled) return;
  input.disabled = true;
  el('accountMapsImport').disabled = true;
  try {
    const preview = await workbench.submitFile('/account-maps/preview', file);
    const changes = preview.changes || [];
    if (!changes.length) {
      toast('明细没有变动');
      return;
    }
    const choice = await askMapImport(changes);
    if (choice !== 'yes') return;
    const result = await workbench.request('/account-maps/import', {
      method: 'POST',
      json: {changes: changes},
      key: crypto.randomUUID()
    });
    toast('已更新 ' + String(Number(result.updated) || 0) + ' 个银行账号的产品代码、产品名称、部门');
    const mapped = await workbench.request('/account-maps');
    accountMaps = mapped.items || [];
    drawAccountMaps();
    await refresh(pageNumber);
  } catch (error) {
    toast(error.message);
  } finally {
    input.disabled = false;
    input.value = '';
    el('accountMapsImport').disabled = false;
  }
});
el('close-accountMaps').addEventListener('click', () => el('accountMaps').close());
el('accountMapsSearch').addEventListener('input', () => { accountMapsPage = 1; drawAccountMaps(); });
el('accountMapsSize').addEventListener('change', () => { accountMapsPage = 1; drawAccountMaps(); });
el('accountMapsPager').addEventListener('click', e => {
  const b = e.target.closest('[data-map-page]');
  if (!b || b.disabled) return;
  const rows = mapRows();
  const pages = Math.max(1, Math.ceil(rows.length / accountMapsSize()));
  const v = b.dataset.mapPage;
  accountMapsPage = v === 'prev' ? Math.max(1, accountMapsPage - 1) : v === 'next' ? Math.min(pages, accountMapsPage + 1) : Number(v);
  drawAccountMaps();
});
el('accountMapsRows').addEventListener('click', async e => {
  const openMapLetter = e.target.closest('[data-act="open-map-letter"]');
  if (openMapLetter) {
    const row = openMapLetter.closest('tr');
    const current = accountMaps.find(item => item.bankAccount === row.dataset.map);
    if (!current || current.unlinked) return;
    openMapLetter.disabled = true;
    try {
      await openLinkedLetters(current.bankAccount);
    } catch (error) {
      toast(error.message);
    } finally {
      openMapLetter.disabled = false;
    }
    return;
  }
  const delMap = e.target.closest('[data-act="del-map"]');
  if (delMap) {
    const row = delMap.closest('tr');
    const current = accountMaps.find(item => item.bankAccount === row.dataset.map);
    if (!current || !current.unlinked) return;
    pendingMapDelete = {bankAccount: current.bankAccount, version: current.version, button: delMap};
    el('mapDeleteConfirm').returnValue = '';
    el('mapDeleteDetail').textContent = '删除银行账号「' + current.bankAccount + '」的账号部门记录？';
    el('mapDeleteConfirm').showModal();
    return;
  }
  const saveMap = e.target.closest('[data-act="save-map"]');
  if (!saveMap) return;
  const row = saveMap.closest('tr');
  const current = accountMaps.find(item => item.bankAccount === row.dataset.map);
  if (!current) return;
  const body = {bankAccount: current.bankAccount, version: current.version};
  for (const input of row.querySelectorAll('input[data-field]')) body[input.dataset.field] = input.value.trim();
  const missing = [];
  if (!body.productCode) missing.push('产品代码');
  if (!body.productName) missing.push('产品名称');
  if (!body.branch) missing.push('支行');
  if (!body.department) missing.push('部门');
  if (missing.length) {
    toast(missing.join('、') + '不能为空');
    return;
  }
  pendingMapSave = {body: body, button: saveMap};
  el('mapSaveConfirm').returnValue = '';
  el('mapSaveDetail').textContent = '保存银行账号「' + current.bankAccount + '」的维护关系？保存后，相关利率函及台账的产品代码、产品名称、支行及部门会按这次维护关系更新。';
  el('mapSaveConfirm').showModal();
});
el('mapDeleteConfirm').addEventListener('close', async () => {
  const item = pendingMapDelete;
  pendingMapDelete = null;
  if (!item || el('mapDeleteConfirm').returnValue !== 'yes') return;
  item.button.disabled = true;
  try {
    await workbench.request('/account-maps/' + encodeId(item.bankAccount), {method:'DELETE', version: item.version});
    toast('已删除');
    const mapped = await workbench.request('/account-maps');
    accountMaps = mapped.items || [];
    drawAccountMaps();
  } catch (error) {
    toast(error.message);
  } finally {
    item.button.disabled = false;
  }
});
el('mapSaveConfirm').addEventListener('close', async () => {
  const item = pendingMapSave;
  pendingMapSave = null;
  if (!item || el('mapSaveConfirm').returnValue !== 'yes') return;
  item.button.disabled = true;
  try {
    await workbench.request('/account-maps', {method:'PUT', json: item.body, key: crypto.randomUUID()});
    toast('已保存，相关利率函及台账的产品代码、产品名称、支行及部门已按维护关系更新');
    const mapped = await workbench.request('/account-maps');
    accountMaps = mapped.items || [];
    drawAccountMaps();
    await refresh(pageNumber);
  } catch (error) {
    toast(error.message);
  } finally {
    item.button.disabled = false;
  }
});
el('rows').addEventListener('click', async e=>{
  const b=e.target.closest('[data-act]'); if(!b || !ledger) return;
  const {f:id,act,a:accountId}=b.dataset;
  if(act==='toggle'){
    if (searchText()) foldedInSearch.has(id) ? foldedInSearch.delete(id) : foldedInSearch.add(id);
    else opened.has(id) ? opened.delete(id) : opened.add(id);
    draw();
    return;
  }
  if(act==='branchLetters'){
    openBranchLetters(b.dataset.b || '');
    return;
  }
  if(act==='summaryRate'){
    const item=summaryRateLookup.get((b.dataset.b||'')+'\0'+id+'\0'+(b.dataset.seg||''));
    if(!item){toast('请刷新后重试');return;}
    openSummaryRate(item);
    return;
  }
  if(act==='letterAccount'){
    const group=findLetterGroup(id);
    if(!group){toast('请刷新后重试');return;}
    await openEditor('account', group, accountId);
    return;
  }
  await handleLetterAction(act, id, accountId);
});
el('letterFilesBody').addEventListener('click', async e => {
  const b = e.target.closest('[data-act]');
  if (!b || !ledger) return;
  if (b.dataset.act === 'linkedAccount') {
    const group = linkedLetterChoices.get(b.dataset.f);
    if (!group || group.reviewStatus === 'PENDING') {
      toast('请刷新后重试');
      return;
    }
    if (el('letterFiles').open) el('letterFiles').close();
    await openLinkedAccount(group, linkedLetterBankAccount);
    return;
  }
  await handleLetterAction(b.dataset.act, b.dataset.f, b.dataset.a);
});
el('close-letterFiles').addEventListener('click', () => el('letterFiles').close());
el('close-letterFiles2').addEventListener('click', () => el('letterFiles').close());
el('confirm').addEventListener('close',async()=>{
  const item=removal; removal=null;
  if(!item || el('confirm').returnValue!=='yes')return;
  try{
    await workbench.request(item.path,{method:'DELETE',version:item.version});
    workbench.notifyReconciliation();
    const pendingAccount = /\/letters\/[^/]+\/accounts\//.test(item.path) && item.needsReview && item.uploadReview;
  await refresh();
    if (pendingAccount) guidePendingReview('已删除产品户，仍在待确认。点确认后进入利率函总览');
    else toast('已删除');
  }catch(e){toast(e.message); await refresh();}
});
let retainedDifferences = [];
let importReportVersion = 0;
const retainedChunk = 100;

function resetImportResult() {
  retainedDifferences=[];
  el('retainedRows').replaceChildren();
  el('retainedResult').hidden=true;
  el('moreRetained').hidden=true;
}

function showMoreDifferences() {
  const body=el('retainedRows'), start=body.rows.length;
  const batch=document.createDocumentFragment();
  for(const row of retainedDifferences.slice(start,start+retainedChunk)){
    const tr=document.createElement('tr');
    const different=row.differentFields;
    const labels=different.map(field=>({effectiveDate:'生效日期',annualRatePct:'年利率'}[field]||field));
    const value=row.transactionValue, previous=row.previousValue, letter=row.letterValue;
    const dates=row.expectedEffectiveDates?.length?row.expectedEffectiveDates:[letter.effectiveDate];
    const cells=[
      '第 '+row.sourceRow+' 行',row.bankAccount,(row.sequence==null?'—':String(row.sequence).padStart(2,'0')),
      value.effectiveDate+' · '+fmt(value.annualRatePct),
      previous.effectiveDate+' · '+fmt(previous.annualRatePct),
      dates.join('、')+' · '+fmt(letter.annualRatePct), row.conditionCheck ? discrepancyReasons(row) : labels.join('、')
    ];
    for(const text of cells){
      const td=document.createElement('td');
      td.textContent=text;
      td.title=text;
      tr.append(td);
    }
    tr.lastElementChild.className='bad';
    tr.lastElementChild.title=discrepancyReasons(row)||tr.lastElementChild.textContent;
    batch.append(tr);
  }
  body.append(batch);
  const remaining=retainedDifferences.length-body.rows.length;
  el('moreRetained').hidden=remaining<=0;
  el('moreRetained').textContent='继续显示 '+Math.min(retainedChunk,remaining)+' 条（剩余 '+remaining+' 条）';
}
function importStatusLine(result) {
  const parts = ['读取 ' + result.importedRows + ' 行', '采用 ' + result.appliedRows + ' 行'];
  if (result.retainedRows) parts.push('保留原值 ' + result.retainedRows + ' 行');
  const failed = result.failedRows || (result.failures ? result.failures.length : 0);
  if (failed) parts.push('未进当天 ' + failed + ' 条');
  return parts.join('，');
}
function importSummary(result) {
  const matched = result.matchedRows || 0;
  const missingLetter = result.missingLetterRows != null ? result.missingLetterRows : (result.missingAccountRows || 0);
  const read = result.importedRows || 0;
  return '读取' + read + '行：核对结果“一致”' + matched + '行，核对结果“缺失利率函”' + missingLetter + '行。';
}

function showImportFailures(failures) {
  const body = el('importFailBody');
  body.textContent = '';
  const lead = document.createElement('p');
  lead.textContent = '这些内容没有进入当天的核对结果。一致和缺失利率函已按当天保存。';
  body.appendChild(lead);
  const scroll = document.createElement('div');
  scroll.className = 'failScroll';
  const table = document.createElement('table');
  const head = document.createElement('thead');
  const headRow = document.createElement('tr');
  ['关联方类型', '账号', '利率', '生效时间', '原因'].forEach(name => {
    const cell = document.createElement('th');
    cell.scope = 'col';
    cell.textContent = name;
    headRow.appendChild(cell);
  });
  head.appendChild(headRow);
  const rows = document.createElement('tbody');
  failures.forEach(item => {
    const row = document.createElement('tr');
    const values = item.reason
      ? [item.relatedPartyType || '', item.account || '', item.transactionRate || '—', item.effectiveDate || '—', item.note || '']
      : ['', '', '', '', item.message || ''];
    values.forEach(value => {
      const cell = document.createElement('td');
      cell.textContent = value;
      row.appendChild(cell);
    });
    rows.appendChild(row);
  });
  table.append(head, rows);
  scroll.appendChild(table);
  body.appendChild(scroll);
  const dialog = el('importFail');
  dialog.returnValue = '';
  dialog.showModal();
  return new Promise(resolve => {
    const done = () => {
      dialog.removeEventListener('close', done);
      resolve();
    };
    dialog.addEventListener('close', done);
  });
}
function importWhen(value) {
  if (!value) return '';
  const time = new Date(value);
  if (isNaN(time.getTime())) return value;
  const pad = function (n) { return (n < 10 ? '0' : '') + n; };
  return time.getFullYear() + '-' + pad(time.getMonth() + 1) + '-' + pad(time.getDate()) + ' ' + pad(time.getHours()) + ':' + pad(time.getMinutes());
}
function shanghaiDay(value) {
  const time = new Date(value);
  if (isNaN(time.getTime())) return '';
  return new Intl.DateTimeFormat('sv-SE', {timeZone: 'Asia/Shanghai'}).format(time);
}
function appendImportCells(tr, values) {
  values.forEach(text => {
    const td = document.createElement('td');
    td.textContent = text;
    tr.appendChild(td);
  });
}
function loadImportLog() {
  const box = el('importLogToggle');
  const body = el('importLogRows');
  body.textContent = '';
  return workbench.request('/transactions/import/records').then(rows => {
    const today = chinaToday();
    const records = (rows || []).filter(item => shanghaiDay(item.at) === today);
    box.hidden = !records.length;
    records.forEach(item => {
      const tr = document.createElement('tr');
      appendImportCells(tr, [importWhen(item.at), item.actor || '—', item.filename || '', item.businessDay || '',
        String(Number(item.importedRows) || 0), String(Number(item.matchedRows) || 0),
        String(Number(item.missingLetterRows) || 0), String(Number(item.mismatchRows) || 0),
        String(Number(item.missingTransactionRows) || 0)]);
      body.appendChild(tr);
    });
  }).catch(() => { box.hidden = true; });
}
function displayRetained(heading,result) {
  el('msg').textContent=heading+'\n'+importStatusLine(result);
  retainedDifferences=result.retainedDifferences;
  showMoreDifferences();
  el('retainedResult').hidden=false;
}

el('moreRetained').addEventListener('click',showMoreDifferences);
el('importLogToggle').addEventListener('click', () => {
  const dialog = el('importLog');
  if (!dialog.open) dialog.showModal();
});
el('close-import-log').addEventListener('click', () => el('importLog').close());
el('imp').addEventListener('close', () => {
  const dialog = el('importLog');
  if (dialog.open) dialog.close();
});
el('import').addEventListener('click',()=>{
  el('imp').showModal();
  loadImportLog();
  if(el('csv').disabled)return;
  ++importReportVersion;
  resetImportResult();
  el('msg').textContent='';
});
document.body.appendChild(el('ledgerMenuList'));
const closeLedgerMenu = () => {
  el('ledgerMenuList').hidden = true;
  el('ledgerMenuBtn').setAttribute('aria-expanded', 'false');
};
el('ledgerMenuBtn').addEventListener('click', event => {
  event.stopPropagation();
  const list = el('ledgerMenuList');
  const open = list.hidden;
  if (open) {
    const box = el('ledgerMenuBtn').getBoundingClientRect();
    list.style.top = (box.bottom + 8) + 'px';
    list.style.right = (window.innerWidth - box.right) + 'px';
    list.style.zIndex = '1000';
  }
  list.hidden = !open;
  el('ledgerMenuBtn').setAttribute('aria-expanded', open ? 'true' : 'false');
});
el('ledgerMenuList').addEventListener('click', () => closeLedgerMenu());
document.addEventListener('click', closeLedgerMenu);
el('importManual').addEventListener('click',()=>{
  el('manualLedger').showModal();
  el('manualMsg').textContent='';
});
el('close-manual').addEventListener('click',()=>el('manualLedger').close());
function askManualImport(preview) {
  const body = el('manualImportConfirmBody');
  const checks = preview.checks || [];
  body.textContent = '';
  const scroll = document.createElement('div');
  scroll.className = 'failScroll';
  const table = document.createElement('table');
  const head = document.createElement('thead');
  const headRow = document.createElement('tr');
  ['关联方类型', '账号', '利率', '生效时间', '部门', '户名', '产品代码', '开户行', '结果', '说明'].forEach(name => {
    const cell = document.createElement('th');
    cell.scope = 'col';
    cell.textContent = name;
    headRow.appendChild(cell);
  });
  head.appendChild(headRow);
  const rows = document.createElement('tbody');
  checks.forEach(item => {
    const row = document.createElement('tr');
    const values = [item.relatedPartyType || '', item.account || '', item.transactionRate || '—',
      item.effectiveDate || '—', item.department || '—', item.productName || '—', item.productCode || '—',
      item.bank || '—', item.resultLabel || '', item.note || ''];
    values.forEach((value, index) => {
      const cell = document.createElement('td');
      cell.textContent = value;
      if (index === 8 && item.result !== 'MATCH') cell.className = 'bad';
      row.appendChild(cell);
    });
    rows.appendChild(row);
  });
  table.append(head, rows);
  scroll.appendChild(table);
  body.appendChild(scroll);
  el('manualImportConfirmCount').textContent = '共 ' + checks.length + ' 条手工台账';
  el('manualImportConfirmYes').hidden = !checks.some(item => item.result === 'MATCH');
  const dialog = el('manualImportConfirm');
  dialog.returnValue = '';
  dialog.showModal();
  return new Promise(resolve => {
    const done = () => {
      dialog.removeEventListener('close', done);
      resolve(dialog.returnValue === 'yes' ? 'yes' : null);
    };
    dialog.addEventListener('close', done);
  });
}
el('manualFile').addEventListener('change',async e=>{
  const input=e.target,file=input.files[0];if(!file||input.disabled)return;
  input.disabled=true;el('manualMsg').textContent='正在核对账号部门…';
  try{
    const preview=await workbench.submitFile('/ledger/manual-preview',file);
    el('manualMsg').textContent='';
    const choice=await askManualImport(preview);
    if(choice!=='yes')return;
    el('manualMsg').textContent='正在导入手工台账…';
    const result=await workbench.submitFile('/ledger/manual-import',file);
    const day=result.businessDay?String(result.businessDay).replace(/^(\d{4})(\d{2})(\d{2})$/,'$1-$2-$3'):'';
    const summary='手工台账：已导入 '+String(Number(result.importedRows)||0)+' 条（利率维护日为 '+(day||'')+'），未导入 '+String(Number(result.unmatchedRows)||0)+' 条';
    el('manualLedger').close();
    toast(summary);
    workbench.notifyReconciliation();
    await refresh();
  }catch(error){el('manualMsg').textContent=error.message;if(!el('manualLedger').open)toast(error.message);}
  finally{input.disabled=false;input.value='';}
});
el('close-import').addEventListener('click',()=>el('imp').close());
el('csv').addEventListener('change',async e=>{
  const input=e.target,file=input.files[0];if(!file||input.disabled)return;
  ++importReportVersion;
  input.disabled=true;resetImportResult();el('msg').textContent='正在导入交易表…';
  try{
    let result=await workbench.submitFile('/transactions/import',file);
    if(result.needsPartialConfirm){
      el('msg').textContent='';
      const choice=await askPartialImport(result.checks||[]);
      if(choice!=='yes') return;
      el('msg').textContent='正在导入一致和缺失利率函…';
      result=await workbench.submitFile('/transactions/import?ackPartial=1',file);
    }
    workbench.notifyReconciliation();
    if (result.businessDay) el('tradeDay').value = result.businessDay;
    const summary=importSummary(result);
    if(result.failures && result.failures.length){
      el('imp').close();
      await showImportFailures(result.failures);
      if(result.appliedRows) toast(summary);
    }else if(result.retainedRows){
      displayRetained(file.name,result);
      if(!el('imp').open)toast(summary);
    }else{
      el('imp').close();
      toast(summary);
    }
    await refresh();
    loadImportLog();
  }catch(error){el('msg').textContent=error.message;if(!el('imp').open)toast(error.message);}
  finally{input.disabled=false;input.value='';}
});
for(const [id,path,name,absolute] of [
  ['template','/transactions/template','活期存款交易表.xlsx',false],
  ['exportLedger','/deposit/api/rate/ops/ledger/export.xlsx','成功台账.xlsx',true]
]) el(id).addEventListener('click',async()=>{
  el(id).disabled=true;
  const filename = id === 'exportLedger' ? '成功台账_' + chinaStamp() + '.xlsx' : name;
  try{await workbench.download(path,filename,absolute);}catch(e){toast(e.message);}finally{el(id).disabled=false;}
});
function validateLetterFile(file) {
  const extension=file.name.split('.').pop().toLowerCase();
  const formats={doc:['application/msword','application/vnd.ms-word','application/vnd.ms-office','application/x-ole-storage','application/cdfv2','application/x-cfb','application/x-msword'],
    docx:['application/vnd.openxmlformats-officedocument.wordprocessingml.document','application/zip','application/x-zip-compressed'],
    pdf:['application/pdf'],png:['image/png','image/x-png'],jpg:['image/jpeg','image/jpg'],jpeg:['image/jpeg','image/jpg'],
    webp:['image/webp'],bmp:['image/bmp','image/x-ms-bmp']};
  const mime=(file.type||'').toLowerCase().split(';')[0].trim();
  if(!formats[extension] || (mime && mime!=='application/octet-stream' && !formats[extension].includes(mime))){
    throw new Error('请选择对应格式的 DOC、DOCX、PDF 或图片文件');
  }
  if (!file.size || file.size > 16*1024*1024) throw new Error('文件为空或超过16MB');
}

const uploadStates = {WAITING:'待上传', UPLOADING:'上传中', QUEUED:'排队中', PROCESSING:'识别中',
  COMPLETED:'识别完成', NEEDS_REVIEW:'识别完成', UNRECOGNIZED:'未能识别', UNAVAILABLE:'原件已不可用', UPLOAD_FAILED:'上传失败'};
const inQueue = item => item.state === 'QUEUED' || item.state === 'PROCESSING';
const recognized = item => item.state === 'COMPLETED' || item.state === 'NEEDS_REVIEW';
let currentUpload, uploadPollTimer;
const uploadLine = el('uploadQueue');
const uploadName = uploadLine.firstElementChild;
const uploadCount = uploadLine.lastElementChild;

function renderUploadProgress() {
  if (!currentUpload) return;
  const items = currentUpload.items;
  const current = items.find(item=>item.state==='PROCESSING') || items.find(item=>item.state==='UPLOADING') ||
    items.find(inQueue) || items.find(item=>item.state==='WAITING') ||
    items.find(item=>!recognized(item)) || items[items.length-1];
  const status = currentUpload.delayed && inQueue(current) ? '状态待更新' : uploadStates[current.state];
  const suffix = ' '+status+'('+items.filter(recognized).length+'/'+items.length+')';
  uploadLine.hidden=false;
  uploadLine.title=current.name+suffix;
  if (uploadName.textContent!==current.name) uploadName.textContent=current.name;
  if (uploadCount.textContent!==suffix) uploadCount.textContent=suffix;
}

function scheduleUploadPoll(batch, delay) {
  const pending = batch.items.some(inQueue);
  if (currentUpload!==batch || batch.polling || uploadPollTimer || !pending) return;
  uploadPollTimer=setTimeout(()=>pollUpload(batch),delay);
}
async function pollUpload(batch) {
  uploadPollTimer=null;
  if(currentUpload!==batch)return;
  batch.polling=true;
  let finished=false;
  try {
    const waiting=batch.items.filter(inQueue);
    for(let start=0;start<waiting.length;start+=50) {
      const chunk=waiting.slice(start,start+50);
      const result=await workbench.request('/sources/recognition-status?'+new URLSearchParams({ids:chunk.map(item=>item.id).join(',')}));
      if(currentUpload!==batch)return;
      const states=new Map(result.items.map(row=>[row.sourceId,row]));
      for(const item of chunk) {
        const row=states.get(item.id) || {};
        const state=row.status;
        if(!Object.hasOwn(uploadStates,state)) throw new Error('识别状态暂不可用');
        item.state=state;
        if(!inQueue(item))finished=true;
      }
    }
    batch.delayed=false;
  } catch { batch.delayed=true; }
  finally {
    batch.polling=false;
    if(currentUpload===batch) {
      renderUploadProgress();
      if(finished){workbench.notifyReconciliation();refresh();}
      scheduleUploadPoll(batch,1500);
    }
  }
  scheduleUploadPoll(batch,1500);
}

function askPartialImport(checks) {
  const body = el('partialImportBody');
  body.textContent = '';
  const lead = document.createElement('p');
  lead.append(
    '本批次的交易数据存在核对结果为“不一致”或“缺记录”。',
    document.createElement('br'),
    '点击“继续导入”只会导入核对结果为“一致”、“缺失利率函”的交易数据。');
  body.appendChild(lead);
  const scroll = document.createElement('div');
  scroll.className = 'failScroll';
  const table = document.createElement('table');
  const head = document.createElement('thead');
  const headRow = document.createElement('tr');
  ['关联方类型', '账号', '利率', '生效时间', '支行', '产品代码', '核对结果', '说明'].forEach(name => {
    const cell = document.createElement('th');
    cell.scope = 'col';
    cell.textContent = name;
    headRow.appendChild(cell);
  });
  head.appendChild(headRow);
  const rows = document.createElement('tbody');
  checks.forEach(item => {
    const row = document.createElement('tr');
    const values = [item.relatedPartyType || '', item.account || '', item.transactionRate || '—',
      item.effectiveDate || '—', item.bank || '—', item.productCode || '—', item.resultLabel || '', item.note || ''];
    values.forEach((value, index) => {
      const cell = document.createElement('td');
      cell.textContent = value;
      if (index === 6 && item.result === 'MISMATCH') cell.className = 'bad';
      if (index === 6 && item.result === 'MISSING_TRANSACTION') cell.className = 'warn';
      row.appendChild(cell);
    });
    rows.appendChild(row);
  });
  table.append(head, rows);
  scroll.appendChild(table);
  body.appendChild(scroll);
  el('partialImportCount').textContent = '共 ' + checks.length + ' 条交易数据';
  const dialog = el('partialImport');
  dialog.returnValue = '';
  dialog.showModal();
  return new Promise(resolve => {
    const done = () => {
      dialog.removeEventListener('close', done);
      resolve(dialog.returnValue === 'yes' ? 'yes' : null);
    };
    dialog.addEventListener('close', done);
  });
}

workbench.onFileChosen(el('upload'),el('doc'),async files=>{
  clearTimeout(uploadPollTimer);
  uploadPollTimer=null;
  const batch={items:files.map(file=>({name:file.name,state:'WAITING'}))};
  currentUpload=batch;
  if(files.length>1) refresh();
  for(const [index,file] of files.entries()) {
    const item=batch.items[index];
    item.state='UPLOADING';
    renderUploadProgress();
    try {
      validateLetterFile(file);
      const accepted=await workbench.submitFile('/sources',file);
      item.id=accepted.sourceId;
      item.state='QUEUED';
      scheduleUploadPoll(batch,0);
    } catch (error) {
      item.state='UPLOAD_FAILED';
      toast(error && error.message ? error.message : '上传失败');
    }
  }
  renderUploadProgress();
  const first=batch.items.find(item=>item.id);
  if(first) {
    workbench.notifyReconciliation();
    await uploadedLetterCreated('source:'+first.id);
  } else if(files.length>1) await refresh();
});
function uploadedLetterCreated(letterId) {
  opened.add(letterId);currentView=0;el('type').selectedIndex=0;el('search').value='';return refresh(1);
}
workbench.onReconciliation(()=>refresh());
workbench.authenticate().then(()=>refresh()).catch(e=>toast(e.message));
const dialogs = document.querySelectorAll('dialog');
for (let i = 0; i < dialogs.length; i += 1) {
  dialogs[i].addEventListener('cancel', event => { event.preventDefault(); });
}
function wave(){let c=el('wave'),w=c.width=c.clientWidth*2,h=c.height=c.clientHeight*2,g=c.getContext('2d');g.scale(2,2);w/=2;h/=2;for(let j=0;j<66;j++){g.beginPath();for(let x=0;x<w;x+=3){let u=x/w,y=h*(.66+.36*Math.sin(u*9+j*.021)+.27*Math.cos(u*5-j*.02))+(j-30)*(1.2+u*.1);x?g.lineTo(x,y):g.moveTo(x,y)}let grad=g.createLinearGradient(w*.24,0,w,0);grad.addColorStop(0,'#ec829300');grad.addColorStop(.52,'#f7a6b455');grad.addColorStop(1,'#f6a4b732');g.strokeStyle=grad;g.lineWidth=.75;g.stroke()}}new ResizeObserver(wave).observe(el('wave'));
