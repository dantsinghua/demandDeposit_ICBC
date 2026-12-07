'use strict';
const el = id => document.getElementById(id);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const encodeId = id => encodeURIComponent(id);
const opened = new Set();
const views = ['ALL', 'DIFFERENCES', 'PENDING_REVIEW'];
const differences = ['ALL','MISSING_TRANSACTION','MATCH','MISMATCH','MISSING_ACCOUNT'];
const labels = ['全部记录','仅看差异','待复核文件'];
let pageNumber = 1, currentView = 0, pageTab = 'trade', ledger, listVersion = 0, firstLoad = true;
let toastTimer, removal, pendingRefresh;

function toast(message) {
  el('toast').textContent = message;
  el('toast').style.display = 'block';
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el('toast').style.display = 'none', 3500);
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
  return '<td rowspan="' + span + '"><div class="productLine"><b>' + esc(account.productName || '--') +
    '</b><span class="productCode">' + esc(account.productCode || (account.accountId?'待补产品代码':'')) + '</span></div><div class="ident"><span>银行账号</span><strong>' +
    esc(account.bankAccount) + '</strong>' +
    (account.openingBank?'<span>开户行</span><strong class="accountOpeningBank" title="'+esc(account.openingBank)+'">'+esc(account.openingBank)+'</strong>':'') +
    '<span>大额支付账号</span><strong>' + esc(account.paymentAccount || placeholder) + '</strong></div>' +
    (account.otherLetterCount>0 ? '<small class="fileInfo">同一银行下，该产品和账号另有 '+esc(account.otherLetterCount)+' 份利率函</small>' : '') + '</td>';
}
const arrow = '<span class="symbol" aria-hidden="true"><svg width="14" height="14" viewBox="0 0 16 16" fill="none"><path d="M6 3.5 10.5 8 6 12.5" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg></span>';
function toggleButton(id, expanded, forced, title) {
  return '<button class="branch" aria-expanded="' + expanded + '" ' + (forced?'disabled ':'') +
    'data-act="toggle" data-f="' + esc(id) + '">' + arrow + title + '</button>';
}
function discrepancyReasons(row) {
  const reasons = [...(row.conditionCheck?.reasons || [])];
  if(row.basisIssue)reasons.push(row.basisIssue);
  if (row.differentFields?.includes('annualRatePct') && row.transactionValue && row.letterValue) {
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
function missingGroup(group, forced) {
  const key = 'missing';
  const expanded = forced || opened.has(key);
  const heading = '<tr class="branchRow missingHead"><td colspan="5"><div class="fileHead">' +
    toggleButton(key,expanded,forced,'<strong>'+esc(group.label)+'</strong>') +
    '<span class="fileInfo">' + group.distinctAccountCount + ' 个账号 · ' + group.transactionCount + ' 条交易记录</span></div></td></tr>';
  return heading + (!expanded ? '' : group.rows.map(row => {
    const value=row.transactionValue;
    return '<tr class="missingRecord">' + productCell(row,1,'--') +
      '<td>' + esc(value?.effectiveDate || '--') + '</td><td class="rateNum">' + esc(fmt(value?.annualRatePct) || '--') +
      '</td><td class="resultCell"><span class="status orphanBadge">缺失利率函</span>'+reasonNote(discrepancyReasons(row))+'</td><td>--</td></tr>';
  }).join(''));
}
function accountRows(group, item) {
  const account = item.account;
  const rows = group.draftOnly && !item.rows.length ?
    [{sequence:null,differentFields:[],result:'REVIEW_REQUIRED'}] : item.rows;
  return rows.map(row => {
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
    return '<tr>' + productCell(account, 1) + '<td class="' + (dateDiff?'flag':'') + '">' +
      esc(row.transactionValue?.effectiveDate) + '</td><td class="rateNum ' + (rateDiff?'flag':'') + '">' +
      esc(fmt(row.transactionValue?.annualRatePct)) + '</td><td class="resultCell"><span' + (gap ? '' : ' title="' + esc(detail || reason) + '"') + ' class="status ' +
      badge + '">' + status + '</span>' + (gap || reasonNote(detail)) + '</td><td class="rowops">' +
      (account.accountId && (!group.draftOnly || group.draftGroupId) ? actionButton('account','修改',group,account.accountId) + actionButton('delAccount','删除',group,account.accountId) : '—') + '</td></tr>';
  }).join('');
}
function draftRowStatus(group,account,row) {
  if(group.analysisPending)return '识别中';
  if(!account.productCode)return '待补产品代码';
  if(!account.productName||!account.bankAccount)return '待补产品户信息';
  if(group.pendingAssignment)return '条款待归属';
  if(group.draftBankMissing||!group.bank||group.bank==='待补全')return '待补落款银行';
  if(!row.letterValue?.effectiveDate||row.letterValue.annualRatePct==null||row.letterValue.annualRatePct==='')return '待补利率段';
  if(row.conditionPending)return '适用条件待核';
  return group.reviewRequired?'待复核':'待保存核对';
}
function displayKey(group) { return group.fileMembers ? 'file:' + group.fileKey : groupKey(group); }
function businessGroups() { return ledger.groups.flatMap(g=>[g,...(g.fileMembers || [])]); }
function renderGroup(group, forced, nested=false) {
  if (group.kind === 'MISSING_LETTER') return missingGroup(group, forced);
  const filename=esc(group.lastUploadFilename||group.filename);
  const received=group.lastUploadAt&&!nested?'<span class="fileInfo" title="最近上传时间（北京时间）">'+
    esc(new Date(group.lastUploadAt).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}))+'</span>':'';
  if (!nested && group.fileMembers?.length) {
    const members=[group,...group.fileMembers], key=displayKey(group);
    const expanded=forced || opened.has(key);
    const sameBank=members.every(g=>g.bank===group.bank) && !['识别中','待确定归属','待补全'].includes(group.bank);
    const title=sameBank?'<span><strong>'+esc(group.bank)+'</strong><small>'+filename+'</small></span>':'<strong>'+filename+'</strong>';
    const receipts=new Set(members.map(g=>g.sourceId)).size;
    const count=receipts>1 ? receipts+' 次上传' : members.length+' 个分组';
    return '<tr class="branchRow"><td colspan="5"><div class="fileHead">'+toggleButton(key,expanded,forced,title)+
      '<span class="fileInfo">'+count+'</span>'+received+'</div></td></tr>'+
      (expanded?members.map(g=>renderGroup(g,forced,true)).join(''):'');
  }
  const expanded = nested || forced || opened.has(groupKey(group));
  const title = '<span><strong>' + esc(group.bank) + '</strong><small>' + filename + '</small></span>';
  const toggle=nested?'<span class="fileInfo">'+esc(group.bank)+' · '+esc(group.filename)+
    (group.receivedAt?' · '+esc(new Date(group.receivedAt).toLocaleString('zh-CN',{hour12:false})):'')+'</span>':
    toggleButton(groupKey(group),expanded,forced,title);
  const status='<span class="fstatus" title="'+esc((group.reviewIssues||[]).join('；')||reviewLabel(group))+'">'+esc(reviewLabel(group))+'</span>';
  const counts='<span class="fileInfo">'+group.accountCount+' 户 · '+group.segments.length+' 段</span>';
  const heading = expanded
    ? '<div class="fileHead">'+toggle+counts+status+received+'</div>'
    : '<div class="fileHead"><div class="foldedIdentity">'+toggle+
      '<div class="fileMeta">'+counts+status+received+'</div></div></div>';
  const actions = actionButton('file','修改',group) + (group.pendingAssignment ? '' : actionButton('delFile','删除',group));
  if (!expanded && group.segments.length) return group.segments.map((segment, i) => {
    const span = group.segments.length;
    return '<tr class="fileSegment">' + (i?'':'<td rowspan="'+span+'">'+heading+'</td>') +
      '<td colspan="3"></td>'+(i?'':'<td class="rowops" rowspan="'+span+'">'+actions+'</td>')+'</tr>';
  }).join('');
  return '<tr class="'+(nested?'fileMember':'branchRow')+'"><td colspan="4">'+heading+'</td><td class="rowops">'+actions+'</td></tr>'+
    (expanded ? group.accounts.map(item=>accountRows(group,item)).join('')+
    (!group.draftOnly?'<tr><td colspan="5" class="addAccount">'+actionButton('addAccount','＋ 添加产品户',group)+'</td></tr>':'') : '');
}
function periodOf(row) {
  const letter = row.letterValue || {};
  const trade = row.transactionValue || {};
  const start = letter.effectiveDate || trade.effectiveDate || '';
  return {key: start || '未标明', label: start ? start + ' 起' : '未标明时间段', start: start};
}
function rateText(row) {
  const trade = row.transactionValue || {};
  const letter = row.letterValue || {};
  const value = trade.annualRatePct != null && trade.annualRatePct !== '' ? trade.annualRatePct : letter.annualRatePct;
  return fmt(value);
}
function pushRate(list, rate) {
  if (rate && list.indexOf(rate) < 0) list.push(rate);
}
function visitLines(group, lines) {
  if (group.kind === 'MISSING_LETTER') {
    (group.rows || []).forEach(row => {
      const period = periodOf(row);
      lines.push({branch: row.openingBank || '未标明支行', product: row.productName || '—',
        account: row.bankAccount || '—', period: period.label, start: period.start, rate: rateText(row)});
    });
    return;
  }
  (group.accounts || []).forEach(item => {
    const account = item.account || {};
    const branch = account.openingBank || group.bank || '未标明支行';
    (item.rows || []).forEach(row => {
      if (!row.transactionId && !row.transactionValue) return;
      const period = periodOf(row);
      lines.push({branch: branch, product: account.productName || '—', account: account.bankAccount || '—',
        period: period.label, start: period.start, rate: rateText(row)});
    });
  });
}
function collectLines(groups) {
  const lines = [];
  groups.forEach(group => {
    visitLines(group, lines);
    (group.fileMembers || []).forEach(member => visitLines(member, lines));
  });
  return lines;
}
function byRate(a, b) {
  const left = parseFloat(a), right = parseFloat(b);
  if (left < right) return -1;
  if (left > right) return 1;
  return a < b ? -1 : a > b ? 1 : 0;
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
      const key = item.product + '\0' + item.account + '\0' + item.period;
      if (!byDetail.has(key)) byDetail.set(key, {product: item.product, account: item.account, period: item.period, start: item.start, rates: [], letterId: item.letterId, accountId: item.accountId});
      pushRate(byDetail.get(key).rates, item.rate);
    });
    const periods = Array.from(byPeriod.values()).sort((a, b) => a.start < b.start ? -1 : a.start > b.start ? 1 : 0);
    periods.forEach(period => {
      period.rates.sort(byRate);
      period.rateItems = Array.from(period.rateItems.values()).sort((a, b) => byRate(a.rate, b.rate));
    });
    const details = Array.from(byDetail.values()).sort((a, b) => a.product < b.product ? -1 : a.product > b.product ? 1 :
      a.account < b.account ? -1 : a.account > b.account ? 1 : a.start < b.start ? -1 : a.start > b.start ? 1 : 0);
    details.forEach(detail => detail.rates.sort(byRate));
    return {branch: branch, periods: periods, details: details};
  });
}
const summaryRateLookup = new Map();
function renderBranch(board, forced) {
  const key = 'branch:' + board.branch;
  const expanded = forced || opened.has(key);
  const periods = board.periods.length ? board.periods : [{period: '—', rateItems: []}];
  const lines = [];
  periods.forEach(period => {
    const items = period.rateItems && period.rateItems.length ? period.rateItems : [{rate: (period.rates || []).join('、') || '—'}];
    items.forEach(item => lines.push({period: period, item: item}));
  });
  const summary = lines.map((line, i) => {
    const branchCell = i ? '' : '<td class="branchName" rowspan="' + lines.length + '" colspan="2">' +
      toggleButton(key, expanded, forced, '<strong>' + esc(board.branch) + '</strong>') + '</td>';
    const samePeriod = i > 0 && lines[i - 1].period === line.period;
    let periodCount = 0;
    if (!samePeriod) {
      for (let n = i; n < lines.length && lines[n].period === line.period; n += 1) periodCount += 1;
    }
    const periodCell = samePeriod ? '' : '<td class="summaryPeriod" rowspan="' + periodCount + '">' + esc(line.period.period) + '</td>';
    const item = line.item;
    if (item.letterId && item.segmentId) summaryRateLookup.set(item.letterId + '\0' + item.segmentId, item);
    const edit = item.letterId && item.segmentId
      ? '<button type="button" data-act="summaryRate" data-f="' + esc(item.letterId) + '" data-seg="' + esc(item.segmentId) + '">修改</button>'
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
    while (index + span < board.details.length && board.details[index + span].product === line.product && board.details[index + span].account === line.account) span += 1;
    for (let offset = 0; offset < span; offset += 1) {
      const row = board.details[index + offset];
      const head = offset ? '' : '<td class="accountCell" rowspan="' + span + '">' + esc(line.product) + '</td><td class="accountCell" rowspan="' + span + '">' + esc(line.account) + '</td>';
      const ops = offset ? '' : '<td class="rowops" rowspan="' + span + '">' +
        (line.letterId && line.accountId ? '<button data-act="letterAccount" data-f="' + esc(line.letterId) + '" data-a="' + esc(line.accountId) + '">修改</button>' : '') +
        '</td>';
      details += '<tr class="branchDetail">' + head + '<td>' + esc(row.period) + '</td><td class="rateNum">' +
        esc(row.rates.join('、') || '—') + '</td>' + ops + '</tr>';
    }
    index += span;
  }
  return summary + details;
}
function findLetterGroup(letterId) {
  const groups = ledger && ledger.letterGroups || [];
  for (let i = 0; i < groups.length; i += 1) {
    const group = groups[i];
    if (group.letterId === letterId) return group;
    const members = group.fileMembers || [];
    for (let j = 0; j < members.length; j += 1) {
      if (members[j].letterId === letterId) return members[j];
    }
  }
  return null;
}
function letterLines(groups) {
  const lines = [];
  const visit = group => {
    if (!group || group.kind === 'MISSING_LETTER') return;
    const segments = group.segments || [];
    (group.accounts || []).forEach(item => {
      const account = item.account || {};
      const branch = account.openingBank || group.bank || '未标明支行';
      const rows = (item.rows || []).filter(row => {
        const letter = row.letterValue || {};
        return letter.annualRatePct != null && letter.annualRatePct !== '';
      });
      const terms = rows.length ? rows.map(row => {
        const letter = row.letterValue || {};
        return {start: letter.effectiveDate || '', rate: fmt(letter.annualRatePct), raw: letter.annualRatePct, segmentId: row.segmentId};
      }) : segments.map(seg => ({start: seg.effectiveDate || '', rate: fmt(seg.annualRatePct), raw: seg.annualRatePct, segmentId: seg.segmentId}));
      terms.forEach(term => {
        lines.push({branch: branch, product: account.productName || '—', account: account.bankAccount || '—',
          letterId: group.letterId, accountId: account.accountId, segmentId: term.segmentId, raw: term.raw,
          period: term.start ? term.start + ' 起' : '未标明时间段', start: term.start, rate: term.rate});
      });
    });
  };
  (groups || []).forEach(group => {
    visit(group);
    (group.fileMembers || []).forEach(visit);
  });
  return lines;
}
function renderTradeGroup(group) {
  if (group.kind === 'MISSING_LETTER') {
    return (group.rows || []).map(row => {
      const value = row.transactionValue || {};
      return '<tr class="missingRecord">' + productCell(row, 1, '--') +
        '<td>' + esc(value.effectiveDate || '--') + '</td><td class="rateNum">' + esc(fmt(value.annualRatePct) || '--') +
        '</td><td class="resultCell"><span class="status orphanBadge">缺失利率函</span>' + reasonNote(discrepancyReasons(row)) + '</td><td>--</td></tr>';
    }).join('');
  }
  return [group].concat(group.fileMembers || []).map(member =>
    (member.accounts || []).map(item => accountRows(member, item)).join('')).join('');
}
function draw() {
  if (!ledger) return;
  const s = ledger.statistics;
  const counts = [s.letterCount,s.accountCount,s.mismatchSegmentCount,s.missingTransactionCount];
  el('stats').innerHTML=['上传利率函','识别产品户','有差异利率段','交易表缺失'].map((label,i)=>
    '<div class="metric"><label><span class="ico">'+['▦','✓','≠','◷'][i]+'</span>'+label+'</label><b>'+counts[i]+'</b><small>'+['份','户','段','段'][i]+'</small></div>').join('');
  const letters = pageTab === 'letters';
  el('tabs').innerHTML = '<button data-tab="letters" class="' + (letters ? 'active' : '') + '">利率函总览</button>' +
    '<button data-tab="trade" class="' + (letters ? '' : 'active') + '">交易表核对结果</button>';
  const table = document.querySelector('.ledger table');
  if (letters) {
    summaryRateLookup.clear();
    const boards = ledger.letterBoards || [];
    table.querySelector('colgroup').innerHTML = '<col><col><col><col><col class="opsCol">';
    table.querySelector('thead').innerHTML = '<tr><th>支行 / 产品</th><th>账号</th><th>时间段</th><th>利率</th><th>操作</th></tr>';
    const size = Number(el('size').value) || 6;
    const pages = Math.max(1, Math.ceil(boards.length / size));
    if (pageNumber > pages) pageNumber = pages;
    const forced = Boolean(el('search').value.trim());
    const slice = boards.slice((pageNumber - 1) * size, pageNumber * size);
    el('rows').innerHTML = slice.map(board => renderBranch(board, forced)).join('') ||
      '<tr><td colspan="5" class="empty">没有符合条件的记录</td></tr>';
    el('range').textContent = '共 ' + boards.length + ' 个支行';
    el('pager').innerHTML = Array.from({length:pages},(_,i)=>'<button class="'+(pageNumber===i+1?'active':'')+'" data-page="'+(i+1)+'">'+(i+1)+'</button>').join('');
    return;
  }
  table.querySelector('colgroup').innerHTML = '<col class="productCol"><col><col><col class="resultCol"><col class="opsCol">';
  table.querySelector('thead').innerHTML = '<tr><th>支行 / 产品账户</th><th>生效时间</th><th>年利率</th><th class="resultCell">核对结果</th><th>操作</th></tr>';
  const groups = ledger.groups || [];
  const size = Number(el('size').value) || 6;
  const pages = Math.max(1, Math.ceil(groups.length / size));
  if (pageNumber > pages) pageNumber = pages;
  const slice = groups.slice((pageNumber - 1) * size, pageNumber * size);
  el('rows').innerHTML = slice.map(group => renderTradeGroup(group)).join('') ||
    '<tr><td colspan="5" class="empty">没有符合条件的记录</td></tr>';
  el('range').textContent = '共 ' + (ledger.filteredSegmentCount || 0) + ' 条核对明细';
  el('pager').innerHTML = Array.from({length:pages},(_,i)=>'<button class="'+(pageNumber===i+1?'active':'')+'" data-page="'+(i+1)+'">'+(i+1)+'</button>').join('');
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
async function refresh(page=pageNumber) {
  clearTimeout(pendingRefresh);
  const seq = ++listVersion;
  pageNumber = page;
  const base = {groupByFile:'1', view:'ALL', difference:differences[el('type').selectedIndex],
    q:el('search').value.trim(), pageSize:'24'};
  if(currentUpload && currentUpload.items.length>1 && currentUpload.items.some(item=>item.state==='WAITING' || item.state==='UPLOADING' || inQueue(item))) {
    base.hidePendingDrafts='1';
  }
  try {
    const trade = await loadGroups(base, seq);
    if (!trade) return;
    const letters = await loadGroups(Object.assign({}, base, {view:'OVERVIEW', difference:'ALL'}), seq);
    if (!letters) return;
    const groups = trade.groups;
    ledger = trade.response;
    ledger.groups = groups;
    ledger.letterGroups = letters.groups;
    ledger.letterBoards = branchBoards(letterLines(letters.groups));
    const size = Number(el('size').value) || 6;
    const total = pageTab === 'letters' ? ledger.letterBoards.length : ledger.groups.length;
    pageNumber = Math.min(page, Math.max(1, Math.ceil(total / size) || 1));
    firstLoad = false;
    draw();
    if(ledger.recognitionPending || groups.some(group=>group.analysisPending || (group.fileMembers || []).some(member=>member.analysisPending))) {
      pendingRefresh=setTimeout(()=>refresh(pageNumber),2500);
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
  pageTab = b.dataset.tab === 'letters' ? 'letters' : 'trade';
  pageNumber = 1;
  draw();
});
el('pager').addEventListener('click',e=>{const b=e.target.closest('[data-page]'); if(b)refresh(Number(b.dataset.page));});
el('search').addEventListener('input',()=>refresh(1));
el('size').addEventListener('change',()=>refresh(1));
el('type').addEventListener('change',()=>{if(el('type').selectedIndex===4)currentView=0;refresh(1);});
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
let summaryRateEdit = null;
function openSummaryRate(item) {
  summaryRateEdit = item;
  const names = [];
  (item.accounts || []).forEach(account => {
    const name = account.product || account.account;
    if (name && names.indexOf(name) < 0) names.push(name);
  });
  el('rateEditTitle').textContent = '修改 ' + (item.period || '该时间段') + '的利率';
  el('rateEditWho').textContent = '用于' + (names.join('、') || '该账号');
  el('rateEditValue').value = item.raw == null ? '' : String(item.raw);
  el('rateEdit').returnValue = '';
  el('rateEdit').showModal();
}
el('rateEdit').addEventListener('close', async () => {
  const item = summaryRateEdit;
  summaryRateEdit = null;
  if (!item || el('rateEdit').returnValue !== 'yes') return;
  const value = el('rateEditValue').value.trim();
  if (!/^\d+(?:\.\d+)?$/.test(value)) { toast('请填写非负年利率'); return; }
  try {
    const letter = await workbench.request('/letters/' + encodeId(item.letterId));
    const segments = (letter.segments || []).map(seg => ({
      segmentId: seg.segmentId,
      effectiveDate: seg.effectiveDate,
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
    toast('已保存，已按人工维护值重新核对');
    await refresh();
  } catch (error) {
    toast(error.message);
  }
});
el('rows').addEventListener('click', async e=>{
  const b=e.target.closest('[data-act]'); if(!b || !ledger) return;
  const {f:id,act,a:accountId}=b.dataset;
  if(act==='toggle'){opened.has(id)?opened.delete(id):opened.add(id);draw();return;}
  if(act==='summaryRate'){
    const item=summaryRateLookup.get(id+'\0'+(b.dataset.seg||''));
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
  const group=businessGroups().find(g=>groupKey(g)===id); if(!group) return;
  if(act.startsWith('del')){
    const acc=group.accounts.find(item=>item.account.accountId===accountId)?.account;
    if(act==='delAccount'&&!acc)return;
    let path,version=group.version;
    if(group.draftOnly && act==='delAccount'){
      path=draftAccountPath(group.sourceId,group.draftGroupId,accountId);
      version=group.draftVersion;
      if(!Number.isSafeInteger(version)){toast('请刷新后重试');return;}
    }else if(group.draftOnly){
      path='/sources/'+encodeId(group.sourceId);
      try {
        version=group.draftVersion ?? (await workbench.request(path+'/draft')).draftVersion;
      } catch(error) { toast(error.message);return; }
      if(!Number.isSafeInteger(version)){toast('请刷新后重试');return;}
    }else{
      path='/letters/'+encodeId(id)+(act==='delAccount'?'/accounts/'+encodeId(accountId):'');
    }
    removal={path,version};
    el('confirm').returnValue='';
    el('detail').textContent=acc?'删除产品户「'+acc.productName+'」及其交易匹配记录？同文件其他产品户保留。':(group.draftOnly?'删除上传的原件「'+group.filename+'」？':'删除「'+group.bank+'」的利率函及其 '+group.accountCount+' 个产品户的全部核对记录？');
    if(group.draftOnly && act==='delFile' && group.uploadCount>1) el('detail').textContent+='本次只撤回所选上传，其他同原件回执保留。';
    el('confirm').showModal();
  } else await openEditor(act,group,accountId);
});
el('confirm').addEventListener('close',async()=>{
  const item=removal; removal=null;
  if(!item || el('confirm').returnValue!=='yes')return;
  try{await workbench.request(item.path,{method:'DELETE',version:item.version});workbench.notifyReconciliation();toast('已删除');}
  catch(e){toast(e.message);}
  await refresh();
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
function importSummary(result) {
  const missing = result.missingAccountRows;
  const unlocated = (result.unmatchedRows || 0) - (missing || 0);
  return '读取 '+result.importedRows+' 行，已采用 '+result.appliedRows+' 行，保留原值 '+result.retainedRows+' 行'+
    (result.keptMatchedRows?'，未重新导入已一致 '+result.keptMatchedRows+' 行':'')+
    (result.reviewRequiredRows?'，待核对 '+result.reviewRequiredRows+' 行':'')+
    (missing?'，未匹配交易 '+missing+' 行':'')+
    (unlocated?'，'+(missing==null?'待核交易':'见账户核对明细')+' '+unlocated+' 行':'');
}

function displayRetained(heading,result) {
  el('msg').textContent=heading+'：'+importSummary(result);
  retainedDifferences=result.retainedDifferences;
  showMoreDifferences();
  el('retainedResult').hidden=false;
}

el('moreRetained').addEventListener('click',showMoreDifferences);
el('import').addEventListener('click',async()=>{
  el('imp').showModal();
  if(el('csv').disabled)return;
  const request=++importReportVersion;
  resetImportResult();
  el('msg').textContent='';
  try{
    const latest=await workbench.request('/transactions/import/latest');
    if(request!==importReportVersion||!el('imp').open||!latest)return;
    const heading='最近一次导入 '+latest.filename;
    if(latest.retainedRows)displayRetained(heading,latest);
    else el('msg').textContent=heading+'：'+importSummary(latest);
  }catch(error){
    if(request===importReportVersion && el('imp').open)el('msg').textContent='读取最近导入结果失败：'+error.message;
  }
});
el('close-import').addEventListener('click',()=>el('imp').close());
el('csv').addEventListener('change',async e=>{
  const input=e.target,file=input.files[0];if(!file||input.disabled)return;
  ++importReportVersion;
  input.disabled=true;resetImportResult();el('msg').textContent='正在导入交易表…';
  try{
    let result=await workbench.submitFile('/transactions/import',file);
    if(result.needsFutureConfirm){
      const proceed=await askFutureRate(result.futureRows||[]);
      if(!proceed){
        el('msg').textContent='已取消导入';
        return;
      }
    }
    if(result.needsConfirm){
      const accept=await askReimport(result.conflicts||[]);
      el('msg').textContent=accept?'正在重新导入交易表…':'正在导入其余交易…';
      const futureAck=result.needsFutureConfirm?'ackFuture=1&':'';
      result=await workbench.submitFile('/transactions/import?'+futureAck+'replace='+(accept?'1':'0'),file);
    }else if(result.needsFutureConfirm){
      el('msg').textContent='正在导入交易表…';
      result=await workbench.submitFile('/transactions/import?ackFuture=1',file);
    }
    workbench.notifyReconciliation();
    const summary=importSummary(result);
    if(result.retainedRows){
      displayRetained(file.name,result);
      if(!el('imp').open)toast(summary+'。可在“导入交易表”查看差异');
    }else{
      el('imp').close();
      toast(summary);
    }
    await refresh();
  }catch(error){el('msg').textContent=error.message;if(!el('imp').open)toast(error.message);}
  finally{input.disabled=false;input.value='';}
});
for(const [id,path,name,absolute] of [
  ['template','/transactions/template','活期存款交易表.xlsx',false],
  ['exportLedger','/deposit/api/rate/ops/ledger/export.xlsx','成功台账.xlsx',true]
]) el(id).addEventListener('click',async()=>{
  el(id).disabled=true;
  try{await workbench.download(path,name,absolute);}catch(e){toast(e.message);}finally{el(id).disabled=false;}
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
  COMPLETED:'识别完成', NEEDS_REVIEW:'识别完成', UNRECOGNIZED:'未能识别', UNAVAILABLE:'原件已不可用', UPLOAD_FAILED:'上传失败',
  OVERWRITE_CONFIRM:'待确认是否覆盖', OVERWRITE_KEPT:'已保留原利率'};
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
    items.find(inQueue) || items.find(item=>item.state==='WAITING') || items.find(item=>!recognized(item)) || items[items.length-1];
  const status = currentUpload.delayed && inQueue(current) ? '状态待更新' : uploadStates[current.state];
  const suffix = ' '+status+'('+items.filter(recognized).length+'/'+items.length+')';
  uploadLine.hidden=false;
  uploadLine.title=current.name+suffix;
  if (uploadName.textContent!==current.name) uploadName.textContent=current.name;
  if (uploadCount.textContent!==suffix) uploadCount.textContent=suffix;
}

function scheduleUploadPoll(batch, delay) {
  if (currentUpload!==batch || batch.polling || uploadPollTimer || !batch.items.some(inQueue)) return;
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
        if(state==='OVERWRITE_CONFIRM' && !item.confirming){
          item.confirming=true;
          item.conflicts=row.conflicts || [];
        }
        if(!inQueue(item))finished=true;
      }
    }
    batch.delayed=false;
  } catch { batch.delayed=true; }
  finally {
    batch.polling=false;
    if(currentUpload===batch) {
      renderUploadProgress();
      const asking=batch.items.some(item=>item.confirming && !item.answered);
      if(finished && !asking){workbench.notifyReconciliation();refresh();}
      if(!asking) scheduleUploadPoll(batch,1500);
    }
  }
  if(currentUpload!==batch) return;
  for(const item of batch.items){
    if(!item.confirming || item.answered) continue;
    item.answered=true;
    await settleOverwrite(batch, item);
  }
}

function overwriteLine(item) {
  const period = item.period ? item.period + ' 起' : '未标明';
  return item.branch + ' / ' + item.product + '、' + item.account + '账号、' + period + '时间段核对结果为“一致”，存在利率' + (fmt(item.rate) || item.rate) + '，是否需要覆盖？';
}
function askOverwrite(conflicts) {
  const body = el('overwriteBody');
  body.textContent = '';
  const lines = conflicts.length ? conflicts : [];
  if (!lines.length) {
    const p = document.createElement('p');
    p.textContent = '同一支行、产品和账号的该时间段已有利率，是否需要覆盖？';
    body.appendChild(p);
  }
  lines.forEach(item => {
    const p = document.createElement('p');
    p.textContent = overwriteLine(item);
    body.appendChild(p);
  });
  const dialog = el('overwrite');
  dialog.returnValue = '';
  dialog.showModal();
  return new Promise(resolve => {
    const done = () => {
      dialog.removeEventListener('close', done);
      resolve(dialog.returnValue === 'yes');
    };
    dialog.addEventListener('close', done);
  });
}
function futureRateLine(item) {
  return '第' + item.row + '行、' + item.party + '关联方类型、' + item.account + '账号、' + item.effectiveDate + '生效时间未提前配置区间年利率。';
}
function askFutureRate(rows) {
  const body = el('futureRateBody');
  body.textContent = '';
  const lines = rows.length ? rows : [];
  if (!lines.length) {
    const p = document.createElement('p');
    p.textContent = '生效时间为未来日期，未提前配置区间年利率。';
    body.appendChild(p);
  }
  lines.forEach(item => {
    const p = document.createElement('p');
    p.textContent = futureRateLine(item);
    body.appendChild(p);
  });
  const dialog = el('futureRate');
  dialog.returnValue = '';
  dialog.showModal();
  return new Promise(resolve => {
    const done = () => {
      dialog.removeEventListener('close', done);
      resolve(dialog.returnValue === 'yes');
    };
    dialog.addEventListener('close', done);
  });
}
function reimportLine(item) {
  return item.party + '关联方类型、' + item.account + '账号、' + item.effectiveDate + '生效时间导入过交易表数据且核对结果为“一致”，是否需要重新导入交易表。';
}
function askReimport(conflicts) {
  const body = el('reimportBody');
  body.textContent = '';
  const lines = conflicts.length ? conflicts : [];
  if (!lines.length) {
    const p = document.createElement('p');
    p.textContent = '该关联方类型、账号、生效时间导入过交易表数据且核对结果为“一致”，是否需要重新导入交易表。';
    body.appendChild(p);
  }
  lines.forEach(item => {
    const p = document.createElement('p');
    p.textContent = reimportLine(item);
    body.appendChild(p);
  });
  const dialog = el('reimport');
  dialog.returnValue = '';
  dialog.showModal();
  return new Promise(resolve => {
    const done = () => {
      dialog.removeEventListener('close', done);
      resolve(dialog.returnValue === 'yes');
    };
    dialog.addEventListener('close', done);
  });
}
async function settleOverwrite(batch, item) {
  const accept = await askOverwrite(item.conflicts || []);
  if(currentUpload!==batch) return;
  try {
    await workbench.request('/sources/' + encodeId(item.id) + '/overwrite', {method:'POST', json:{accept:accept}});
    item.state = accept ? 'COMPLETED' : 'OVERWRITE_KEPT';
    toast(accept ? '已用新的利率函覆盖原利率' : '已保留原利率函');
    workbench.notifyReconciliation();
    await refresh();
  } catch (error) {
    item.state = 'UPLOAD_FAILED';
    toast(error.message);
  }
  renderUploadProgress();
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
    } catch { item.state='UPLOAD_FAILED'; }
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
function wave(){let c=el('wave'),w=c.width=c.clientWidth*2,h=c.height=c.clientHeight*2,g=c.getContext('2d');g.scale(2,2);w/=2;h/=2;for(let j=0;j<66;j++){g.beginPath();for(let x=0;x<w;x+=3){let u=x/w,y=h*(.66+.36*Math.sin(u*9+j*.021)+.27*Math.cos(u*5-j*.02))+(j-30)*(1.2+u*.1);x?g.lineTo(x,y):g.moveTo(x,y)}let grad=g.createLinearGradient(w*.24,0,w,0);grad.addColorStop(0,'#ec829300');grad.addColorStop(.52,'#f7a6b455');grad.addColorStop(1,'#f6a4b732');g.strokeStyle=grad;g.lineWidth=.75;g.stroke()}}new ResizeObserver(wave).observe(el('wave'));
