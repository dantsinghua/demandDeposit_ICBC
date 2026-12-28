'use strict';

let editor = null, drag = null;
const freshSegment = () => ({segmentId:crypto.randomUUID(),effectiveDate:'',annualRatePct:''});
const freshAccount = () => ({accountId:crypto.randomUUID(),productName:'',productCode:'',bankAccount:'',paymentAccount:''});
const accountFields = {productName:'产品名称',productCode:'产品代码',bankAccount:'银行账号',paymentAccount:'大额支付账号'};
const blankGroup = (bank='') => ({bank,accounts:[freshAccount()],segments:[freshSegment()],anchors:[]});
const getGroup = () => editor?.groups[editor.selected];
const isCurrent = state => editor === state && el('modal').open;
const sourcePath = id => '/sources/' + encodeId(id);
const letterPath = id => '/letters/' + encodeId(id);
const editingAccount = mode => mode === 'account' || mode === 'addAccount';
const segmentStamp = group => JSON.stringify((group.segments || []).map(s => ({
  segmentId: s.segmentId, effectiveDate: s.effectiveDate || '', annualRatePct: String(s.annualRatePct == null ? '' : s.annualRatePct)
})));
const creating = state => state.mode === 'source';

function groupDraft(group) {
  const value = structuredClone(group);
  value.bank ??= '';
  value.accounts ??= [];
  value.segments ??= [];
  value.anchors ??= [];
  return value;
}
function confirmedFileLock(state) {
  return state && (state.mode==='file' || state.mode==='account') && (state.review.reviewStatus==='VERIFIED' || state.review.reviewStatus==='NOT_REQUIRED');
}
function pendingIdentityLock(state) {
  return state && (state.mode==='file' || state.mode==='account') && state.review.reviewStatus==='PENDING';
}
function mappedAccount(state, account) {
  const opened = account && account.accountId && state && state.openedAccounts
    ? state.openedAccounts[account.accountId]
    : '';
  const number = String(opened || (account && account.bankAccount) || '').trim();
  if (!number || !state || !state.accountMaps) return null;
  return state.accountMaps[number] || null;
}
function identityFieldLocked(state, account, field) {
  if (!pendingIdentityLock(state)) return false;
  const mapped = mappedAccount(state, account);
  if (!mapped) return false;
  if (field === 'bankAccount') return true;
  if (field === 'productCode') return String(mapped.productCode || '').trim() !== '';
  if (field === 'productName') return String(mapped.productName || '').trim() !== '';
  return false;
}
function bankLocked(state, group) {
  if (!pendingIdentityLock(state)) return false;
  const accounts = (group && group.accounts) || [];
  if (!accounts.length) return false;
  const branches = [];
  for (let i = 0; i < accounts.length; i++) {
    const mapped = mappedAccount(state, accounts[i]);
    const branch = mapped ? String(mapped.branch || '').trim() : '';
    if (!branch) return false;
    branches.push(branch);
  }
  return branches.every(function(branch) { return branch === branches[0]; });
}
function fieldMarkup(key,label,value,type='text',allowEmpty=false,locked=false) {
  return '<label>' + label + '<input ' + (allowEmpty?'':'required ') +
    (locked?'readonly ':'') +
    'type="' + type + '" ' + (type==='number'?'min="0" step="any" ':'') + 'data-key="' + esc(key) +
    '" value="' + esc(value) + '"></label>';
}
function accountMarkup(account) {
  const locked=confirmedFileLock(editor);
  return Object.entries(accountFields).map(([key,label])=>{
    const optional=key==='paymentAccount' || (key==='productCode' && editor.originallyMissingCodes.has(account.accountId));
    const fieldLocked=key!=='paymentAccount' && (locked || identityFieldLocked(editor, account, key));
    return fieldMarkup(account.accountId+'.'+key,label,account[key],'text',optional,fieldLocked);
  }).join('');
}
function renderFields() {
  const state=editor, group=getGroup();
  if (!group) { el('fields').replaceChildren(); return; }
  let html='';
  if (editingAccount(state.mode)) {
    const account=group.accounts.find(a=>a.accountId===state.accountId);
    html=account ? '<h3>产品户信息</h3>'+accountMarkup(account) : '';
    if (account && state.mode==='account' && !state.draftRow && group.segments.length) {
      html+='<h3>适用利率段</h3>'+group.segments.map((s,i)=>'<div class="seg"><div class="segTop"><b>第 '+(i+1)+' 段</b></div>'+
        fieldMarkup(s.segmentId+'.effectiveDate','生效日期',s.effectiveDate,'date')+
        fieldMarkup(s.segmentId+'.annualRatePct','年利率（%）',s.annualRatePct,'number')+'</div>').join('');
    }
  } else {
    if (state.groups.length>1) {
      html+='<label>适用组<select id="edit-group">'+state.groups.map((g,i)=>
        '<option value="'+i+'" '+(i===state.selected?'selected':'')+'>第 '+(i+1)+' 组 · '+g.accounts.length+' 户</option>').join('')+'</select></label>';
    }
    html+=fieldMarkup('bank','银行机构（支行）',group.bank,'text',false,confirmedFileLock(state)||bankLocked(state, group))+fieldMarkup('signedDate','落款时间',group.signedDate||'','date',true)+'<h3>文件利率段 <small>适用于全部 '+group.accounts.length+' 个产品户</small></h3>';
    html+=group.segments.map((s,i)=>'<div class="seg"><div class="segTop"><b>第 '+(i+1)+' 段</b><button type="button" data-remove="'+
      esc(s.segmentId)+'" '+(group.segments.length===1?'disabled':'')+'>移除</button></div>'+
      fieldMarkup(s.segmentId+'.effectiveDate','生效日期',s.effectiveDate,'date')+
      fieldMarkup(s.segmentId+'.annualRatePct','年利率（%）',s.annualRatePct,'number')+'</div>').join('');
    html+='<button type="button" id="addSegment">＋ 添加利率段</button><h3>产品户信息 <small>共 '+group.accounts.length+' 户</small></h3>';
    html+=group.accounts.map((a,i)=>'<fieldset class="batchAccount"><legend>产品户 '+(i+1)+'</legend>'+
      (creating(state)?'<div class="segTop accountRemove"><button type="button" data-remove-account="'+esc(a.accountId)+'" '+
        (group.accounts.length===1?'disabled':'')+'>删除</button></div>':'')+accountMarkup(a)+
      (creating(state)&&state.groups.length>1?'<label>适用组<select data-move-account="'+esc(a.accountId)+'">'+
        state.groups.map((g,index)=>'<option value="'+index+'" '+(index===state.selected?'selected':'')+'>第 '+(index+1)+' 组</option>').join('')+
        '</select></label>':'')+'</fieldset>').join('');
    if (creating(state)) {
      html+='<div class="segTop"><button type="button" id="draft-add-account">＋ 添加产品户</button><button type="button" id="draft-add-group">＋ 添加适用组</button>'+
        (state.groups.length>1&&!group.accounts.length?'<button type="button" id="draft-remove-group">移除空组</button>':'')+'</div>';
    }
    if (state.unassigned.length) {
      html+='<h3>待确认归属</h3><div class="segTop"><select id="unassigned-clause" aria-label="选择待确认条款"><option value="">选择原文条款</option>'+
        state.unassigned.map((u,i)=>'<option value="'+esc(u.clauseId)+'" '+(state.clause===u.clauseId?'selected':'')+'>'+esc(u.text||u.reason||'待确认条款 '+(i+1))+'</option>').join('')+
        '</select><button type="button" id="assign-clause">归入当前利率段</button></div>';
      if (creating(state) && !state.savedGroups.length) html+='<button type="button" id="keep-for-review">保留原件，稍后确认归属</button>';
    }
    if (state.mode==='source' && state.savedGroups.length) {
      html+='<label>已保存的适用组<select id="existing-group"><option value="">选择要修改的组</option>'+
        state.savedGroups.map((g,i)=>'<option value="'+i+'">'+esc(g.bank)+' · '+g.accounts.length+' 户</option>').join('')+'</select></label>';
    }
  }
  el('fields').innerHTML=html;
}
function refreshFieldControls() {
  const panel=el('fields'),active=document.activeElement;
  const key=panel.contains(active)?active?.dataset.key:null;
  const start=active?.selectionStart, end=active?.selectionEnd, scroll=panel.scrollTop;
  renderFields();
  const field=key && fieldElement(key);
  if(field){
    field.focus({preventScroll:true});
    if(start!=null && end!=null && typeof field.setSelectionRange==='function')field.setSelectionRange(start,end);
  }
  panel.scrollTop=scroll;
}
function fieldElement(key) {
  return Array.from(el('fields').querySelectorAll('input[data-key]')).find(input=>input.dataset.key===key);
}
function editObject(group,key) {
  const sep=key.lastIndexOf('.');
  return {item:[...group.accounts,...group.segments].find(v=>(v.accountId || v.segmentId)===key.slice(0,sep)), field:key.slice(sep+1)};
}
function bindInput(e) {
  const key=e.target.dataset.key,state=editor,group=getGroup();
  if (!key || !group) return;
  if(confirmedFileLock(state) && (key==='bank' || key.endsWith('.productName') || key.endsWith('.productCode') || key.endsWith('.bankAccount')))return;
  if(pendingIdentityLock(state) && key==='bank' && bankLocked(state, group))return;
  if(pendingIdentityLock(state) && (key.endsWith('.productName') || key.endsWith('.productCode') || key.endsWith('.bankAccount'))){
    const edited=editObject(group,key);
    if(identityFieldLocked(state, edited.item, edited.field))return;
  }
  if(key==='bank')group.bank=e.target.value;
  else if(key==='signedDate')group.signedDate=e.target.value;
  else {const {item,field}=editObject(group,key); if(item)item[field]=e.target.value;}
  state.dirty=true;
}
el('fields').addEventListener('input',bindInput);
el('fields').addEventListener('focusin',e=>{if(e.target.dataset.key)locate(e.target.dataset.key);});
el('fields').addEventListener('change',e=>{
  const state=editor,group=getGroup();if(!group)return;
  if(e.target.id==='edit-group'){
    if(state.committed && state.mode==='file' && state.dirty){
      if(!window.confirm('放弃当前组未保存的修改？')){e.target.value=String(state.selected);return;}
      state.groups[state.selected]=groupDraft(state.savedGroups[state.selected]);state.dirty=false;
    }
    state.selected=Number(e.target.value);
    if(state.committed && state.mode==='file'){updateReview(state,getGroup());controls(state);}
    state.activeKey='bank';renderFields();showDocumentWarnings(state);locate('bank');
  }else if(e.target.dataset.moveAccount){
    const id=e.target.dataset.moveAccount, target=state.groups[Number(e.target.value)];
    if(target===group)return;
    const account=group.accounts.find(a=>a.accountId===id);
    const own=group.anchors.filter(a=>a.fieldKey.startsWith(id+'.'));
    group.accounts=group.accounts.filter(a=>a!==account);
    group.anchors=group.anchors.filter(a=>!own.includes(a));
    target.accounts.push(account);target.anchors.push(...own);
    state.dirty=true;renderFields();
  }else if(e.target.id==='unassigned-clause'){
    state.clause=e.target.value;
    const u=state.unassigned.find(u=>u.clauseId===state.clause);
    if(u)showLocation(u,true);
  }else if(e.target.id==='existing-group' && e.target.value!==''){
    if(state.dirty&&!window.confirm('放弃当前未保存的修改？')){e.target.value='';return;}
    openEditor('file',state.savedGroups[Number(e.target.value)]);
  }
});
el('fields').addEventListener('click',e=>{
  const state=editor,group=getGroup();if(!group)return;
  if(e.target.dataset.key){locate(e.target.dataset.key);return;}
  if(e.target.id==='addSegment'){
    const s=freshSegment();group.segments.push(s);state.dirty=true;renderFields();fieldElement(s.segmentId+'.effectiveDate')?.focus();
  }else if(e.target.dataset.remove){
    const id=e.target.dataset.remove;group.segments=group.segments.filter(s=>s.segmentId!==id);
    group.anchors=group.anchors.filter(a=>!a.fieldKey.startsWith(id+'.'));
    for(const [clause,segment] of state.resolutions)if(segment===id)state.resolutions.delete(clause);
    state.dirty=true;renderFields();locate('bank');
  }else if(e.target.id==='draft-add-account'){
    const a=freshAccount();group.accounts.push(a);state.dirty=true;renderFields();fieldElement(a.accountId+'.productName')?.focus();
  }else if(e.target.dataset.removeAccount){
    const id=e.target.dataset.removeAccount;
    if(group.accounts.length<2)return;
    group.accounts=group.accounts.filter(a=>a.accountId!==id);
    group.anchors=group.anchors.filter(a=>!a.fieldKey.startsWith(id+'.'));
    state.dirty=true;renderFields();locate('bank');
  }else if(e.target.id==='draft-add-group'){
    state.groups.push({bank:group.bank,accounts:[],segments:[freshSegment()],anchors:[]});
    state.selected=state.groups.length-1;state.dirty=true;renderFields();locate('bank');
  }else if(e.target.id==='draft-remove-group'){
    if(group.accounts.length)return;
    const ids=new Set(group.segments.map(s=>s.segmentId));
    for(const [clause,segment] of state.resolutions)if(ids.has(segment))state.resolutions.delete(clause);
    state.groups.splice(state.selected,1);state.selected=0;state.dirty=true;renderFields();locate('bank');
  }else if(e.target.id==='assign-clause'){
    const key=state.activeKey||'',id=key.slice(0,key.lastIndexOf('.'));
    if(!state.clause || !group.segments.some(s=>s.segmentId===id) || !group.anchors.some(a=>a.origin==='MANUAL'&&a.fieldKey.startsWith(id+'.'))){
      toast('请选择原文条款，点选目标段日期或利率，再在原件上框选依据');return;
    }
    state.resolutions.set(state.clause,id);state.dirty=true;toast('已标记归属，保存后生效');
  }else if(e.target.id==='keep-for-review'){
    if(window.confirm('保留原件，稍后确认条款归属？本次未保存的填写将丢弃。'))saveEditor('KEEP');
  }
});
function documentLabel(state,location='') {
  const link=el('originalFileName');
  link.textContent=state.filename;
  if(state.sourceId){
    link.href='/deposit/api/v1'+sourcePath(state.sourceId)+'/content';
    link.download=state.filename;
  }else{
    link.removeAttribute('href');link.removeAttribute('download');
  }
  el('sourceLocation').textContent=location;
}
function updateReview(state,data) {
  if(typeof data?.reviewRequired==='boolean' || data?.reviewPolicy || data?.reviewStatus){
    const prior=state.review||{};
    state.review={
      reviewRequired:data.reviewRequired,
      reviewPolicy:data.reviewPolicy,
      reviewStatus:data.reviewStatus,
      letterId:data.letterId||prior.letterId,
      draftOnly:data.draftOnly??prior.draftOnly
    };
  }
}
function updateDraft(state,result) {
  updateReview(state,result);
  if(!state.dirty)state.draftVersion=result.draftVersion;
  state.sourceId=result.sourceId||state.sourceId;state.filename=result.filename||state.filename;
  state.unassigned=result.unassigned||[];state.savedGroups=result.savedGroups||[];
  if(state.watchUpload && state.savedGroups.length && !state.unassigned.length){
    state.committed=true;
    state.mode='file';
    state.groups=state.savedGroups.map(groupDraft);
    state.selected=0;
    updateReview(state,state.groups[0]);
    el('mTitle').textContent='修改文件设置';
    renderFields();
    workbench.notifyReconciliation();
    uploadedLetterCreated(state.groups[0].letterId);
  }else if(!state.dirty){
    let data=result.groups?.length?result.groups:[result];
    if(state.mode==='source'&&state.savedGroups.length){
      const usedAccounts=new Set(state.savedGroups.flatMap(g=>g.accounts.map(a=>a.accountId)));
      const usedSegments=new Set(state.savedGroups.flatMap(g=>g.segments.map(s=>s.segmentId)));
      data=data.map(g=>({...g,accounts:(g.accounts||[]).filter(a=>!usedAccounts.has(a.accountId)),
        segments:(g.segments||[]).filter(s=>!usedSegments.has(s.segmentId))})).filter(g=>g.accounts.length);
      if(!data.length)data=[blankGroup(result.bank)];
    }
    state.groups=data.map(value=>{
      const g=groupDraft(value);
      if(!g.signedDate && result.signedDate)g.signedDate=result.signedDate;
      if(!g.segments.length)g.segments=[freshSegment()];
      if(!g.accounts.length)g.accounts=[freshAccount()];
      return g;
    });
    state.selected=Math.min(state.selected,state.groups.length-1);
    renderFields();
  }
  documentLabel(state);
  state.warnings=result.warnings||[];
}
function pageNumbers(items) {
  return Array.from(new Set((items||[]).map(item=>item?.page).filter(n=>Number.isInteger(n)&&n>0))).sort((a,b)=>a-b);
}
function referencePages(item) {
  return pageNumbers([...(item?.sourceRefs||[]), item]);
}
function postingWarning(group) {
  const issues=Array.isArray(group?.postingIssues)?group.postingIssues.filter(v=>typeof v==='string'&&v.trim()):[];
  if(!issues.length)return null;
  const title=group.postingStatus==='PARTIAL'?'部分账户的成功台账登记依据待核':'成功台账登记依据待核';
  return {title,issues:[...new Set(issues)]};
}
function showDocumentWarnings(state) {
  const viewer=el('viewer');
  viewer.querySelector('[data-note]')?.remove();
  const messages=[...state.warnings], posting=postingWarning(getGroup());
  if(state.analysisPending)messages.unshift(state.watchUpload?'正在识别原文，完成后将自动核对':'正在识别原文，可手动填写');
  const fileRefs=(state.sourceRefs||[]).filter(ref=>!ref.fieldKey && !ref.clauseId);
  if(!messages.length && !posting && !state.unassigned.length && !fileRefs.length)return;
  const note=document.createElement('div');note.dataset.note='';note.className='seg';
  if(messages.length){const line=document.createElement('p');line.textContent=messages.join('；');note.append(line);}
  if(posting){
    const title=document.createElement('p');title.textContent=posting.title+'。利率段显示“一致”时，仍需满足以下登记条件。';note.append(title);
    for(const cause of posting.issues){
      const line=document.createElement('p');line.textContent=cause;note.append(line);
    }
  }
  function pageButton(number,clauseId) {
    const button=document.createElement('button');button.type='button';
    button.dataset.sourcePage=number;
    if(clauseId)button.dataset.clause=clauseId;
    button.textContent='查看第 '+number+' 页';note.append(button);
  }
  for(const n of pageNumbers(fileRefs))pageButton(n);
  for(const [i,u] of state.unassigned.entries()){
    const pages=referencePages(u);
    const b=document.createElement('button');b.type='button';b.dataset.clause=u.clauseId;
    b.textContent='待确认归属'+(pages.length?' · 原文第 '+pages.join('、')+' 页':'')+' · '+(u.text||u.reason||'条款 '+(i+1));
    note.append(b);
    if(pages.length>1)for(const n of pages)pageButton(n,u.clauseId);
  }
  viewer.prepend(note);
}
function safeAsset(value) {
  const url=new URL(value,location.href);
  if(url.origin!==location.origin || !url.pathname.startsWith('/deposit/'))throw new Error('原文资源地址无效');
  return url.href;
}
function wordPageFallback(state) {
  const article=document.createElement('article'), original=document.createElement('a');
  original.href='/deposit/api/v1'+sourcePath(state.sourceId)+'/content';original.download=state.filename;
  original.textContent='下载原件';
  article.append('暂无可用的文字或图像预览。',original);
  return article;
}
async function showPreview(state) {
  const seq=++state.previewVersion;
  releasePdf(state);
  try {
    await renderPreview(state,seq);
  } catch(error) {
    if(isCurrent(state)&&seq===state.previewVersion)throw error;
  }
}
async function renderPreview(state,seq) {
  const preview=await workbench.request(sourcePath(state.sourceId)+'/preview');
  if(!isCurrent(state)||seq!==state.previewVersion)return;
  const viewer=el('viewer'), pages=preview.pages||[];
  state.unassigned=preview.unassigned||state.unassigned;
  updateReview(state,preview);controls(state);
  // A common field such as bank may be repeated at distinct positions in one original.
  // Only group-specific or unambiguous source locations can identify its evidence.
  const byKey=new Map();
  for(const anchor of preview.anchors||[]){
    const previous=byKey.get(anchor.fieldKey);
    if(previous===null)continue;
    if(previous && (previous.page!==anchor.page || JSON.stringify(previous.box)!==JSON.stringify(anchor.box)
        || JSON.stringify(previous.textRange)!==JSON.stringify(anchor.textRange)))byKey.set(anchor.fieldKey,null);
    else byKey.set(anchor.fieldKey,anchor);
  }
  state.autoAnchors=Array.from(byKey.values()).filter(Boolean);
  state.pageHints=preview.pageHints||[];state.sourceRefs=preview.sourceRefs||[];
  viewer.replaceChildren();state.pages=new Map();
  let pdf=null;
  if(preview.kind==='PDF'){
    const lib=await import('/deposit/workbench/pdf.min.mjs');
    if(!isCurrent(state)||seq!==state.previewVersion)return;
    lib.GlobalWorkerOptions.workerSrc='/deposit/workbench/pdf.worker.min.mjs';
    const res=await workbench.request(sourcePath(state.sourceId)+'/content',{blob:true});
    const data=await res.arrayBuffer();
    if(!isCurrent(state)||seq!==state.previewVersion)return;
    const task=lib.getDocument({data,useSystemFonts:true,isEvalSupported:false});
    state.pdfTask=task;pdf=await task.promise;
  }
  if(!isCurrent(state)||seq!==state.previewVersion)return;
  const visiblePages=pdf?Array.from({length:pdf.numPages},(_,i)=>pages.find(p=>p.page===i+1)||{page:i+1}):pages;
  for(const page of visiblePages){
    if(!isCurrent(state)||seq!==state.previewVersion)return;
    const container=document.createElement('div');container.className='docPage';container.dataset.page=page.page;
    viewer.append(container);state.pages.set(page.page,{container,text:page.text});
    if(pdf){
      const p=await pdf.getPage(page.page);
      if(!isCurrent(state)||seq!==state.previewVersion)return;
      const vp=p.getViewport({scale:1.25});
      const canvas=document.createElement('canvas');canvas.width=vp.width;canvas.height=vp.height;container.append(canvas);
      await p.render({canvasContext:canvas.getContext('2d'),viewport:vp}).promise;
    }else if(preview.kind==='DOC' || preview.kind==='DOCX'){
      if(typeof page.text==='string' && page.text.trim()){
        const article=document.createElement('article');article.textContent=page.text;container.append(article);
      }else{
        const references=page.assetUrls?.length?page.assetUrls:[page.assetUrl];
        const images=references.filter(Boolean).map(safeAsset).filter(url=>!new URL(url).pathname.endsWith('/content'));
        if(!images.length)container.append(wordPageFallback(state));
        for(const [i,src] of images.entries()){
          const img=new Image();img.alt='第 '+page.page+' 页原件'+(images.length>1?'，图 '+(i+1):'');
          img.onerror=()=>{if(isCurrent(state)&&seq===state.previewVersion)img.replaceWith(wordPageFallback(state));};
          img.src=src;container.append(img);
        }
      }
    }else{
      const img=new Image();img.alt='利率函原件';
      img.onload=()=>{if(isCurrent(state)&&state.activeKey)locate(state.activeKey);};
      img.src=safeAsset(page.assetUrl||'/deposit/api/v1'+sourcePath(state.sourceId)+'/content');container.append(img);
    }
  }
  if(!isCurrent(state)||seq!==state.previewVersion)return;
  if(!visiblePages.length){
    if(preview.kind==='DOC'||preview.kind==='DOCX')viewer.append(wordPageFallback(state));
    else viewer.textContent='原文暂无可用预览';
  }
  showDocumentWarnings(state);
  refreshFieldControls();
  locate(state.activeKey||'bank');
}
function paintText(page,number,state,selected) {
  const article=page.container.querySelector('article');
  if(!article||typeof page.text!=='string')return;
  const group=getGroup();
  const refs=[...state.unassigned,...(group?.anchors||[]),...state.autoAnchors.filter(a=>
    a.fieldKey==='bank'||editObject(group,a.fieldKey||'').item)];
  if(selected)refs.unshift(selected);
  const ranges=refs.filter(a=>a.page===number && !usableBox(a.box) && a.textRange && Number.isInteger(a.textRange.start) &&
    Number.isInteger(a.textRange.end) && a.textRange.start>=0 && a.textRange.end<=page.text.length && a.textRange.end>a.textRange.start);
  const bounds=Array.from(new Set([0,page.text.length,...ranges.flatMap(a=>[a.textRange.start,a.textRange.end])])).sort((a,b)=>a-b);
  const nodes=[];
  for(let i=1;i<bounds.length;i++){
    const from=bounds[i-1],to=bounds[i],text=page.text.slice(from,to);
    const match=ranges.find(a=>a.textRange.start<=from&&a.textRange.end>=to);
    if(!match){nodes.push(document.createTextNode(text));continue;}
    const mark=document.createElement('mark');
    mark.textContent=text;
    if(match===selected){mark.className='sel';mark.dataset.activeLocation='';}
    if(match.clauseId)mark.dataset.clause=match.clauseId;
    else if(match.fieldKey)mark.dataset.ref=match.fieldKey;
    nodes.push(mark);
  }
  article.replaceChildren(...nodes);
}
function usableBox(box) {
  return box && [box.x,box.y,box.width,box.height].every(Number.isFinite) && box.x>=0 && box.y>=0 &&
    box.width>0 && box.height>0 && box.x+box.width<=100.000001 && box.y+box.height<=100.000001;
}
function evidenceBox(anchor,selected) {
  const b=anchor.box, node=document.createElement(anchor.clauseId?'button':'span');
  node.className=selected?'box sel':'box';
  node.dataset.evidenceBox='';
  if(selected)node.dataset.activeLocation='';
  if(anchor.clauseId){
    node.type='button';node.dataset.clause=anchor.clauseId;
    node.title=anchor.text||anchor.reason||'待确认归属';
    node.setAttribute('aria-label',node.title);node.style.pointerEvents='auto';
  }
  Object.assign(node.style,{left:b.x+'%',top:b.y+'%',width:b.width+'%',height:b.height+'%'});
  return node;
}
function showLocation(anchor,scroll) {
  const state=editor;if(!state)return;
  const viewer=el('viewer');
  for(const [n,page] of state.pages){
    for(const old of page.container.querySelectorAll('[data-evidence-box]'))old.remove();
    paintText(page,n,state,anchor);
    for(const clause of state.unassigned.filter(u=>u.page===n && usableBox(u.box))){
      page.container.append(evidenceBox(clause,clause===anchor || Boolean(anchor?.clauseId&&anchor.clauseId===clause.clauseId)));
    }
  }
  const refs=referencePages(anchor);
  const number=anchor?.page || (refs.length===1?refs[0]:null);
  const page=state.pages.get(number);
  if(page && usableBox(anchor?.box) && !anchor.clauseId)page.container.append(evidenceBox(anchor,true));
  const highlighted=page?.container.querySelector('[data-active-location]');
  documentLabel(state,refs.length && !highlighted?' · 原文第 '+refs.join('、')+' 页（仅有页码依据）':'');
  if(!anchor || !page)return;
  const target=highlighted||page.container;
  if(scroll){
    const rect=target.getBoundingClientRect(),frame=viewer.getBoundingClientRect();
    viewer.scrollTo({top:viewer.scrollTop+rect.top-frame.top+(rect.height-viewer.clientHeight)/2,behavior:'instant'});
  }
}
function locate(key,scroll=true){
  const state=editor,group=getGroup();if(!group)return;
  state.activeKey=key;
  const candidates=[...group.anchors,...state.autoAnchors].filter(a=>a.fieldKey===key);
  const hints=[...(group.pageHints||[]),...(state.pageHints||[]),...(state.sourceRefs||[])].filter(h=>
    h.fieldKey===key && (!h.letterId || h.letterId===group.letterId) && (!h.sourceId || h.sourceId===state.sourceId));
  let anchor=candidates.find(a=>a.origin==='MANUAL')||candidates[0]||(hints.length?{sourceRefs:hints}:null);
  if(!anchor && key.endsWith('.productCode')){
    const owner=key.slice(0,key.lastIndexOf('.'));
    const refs=[...group.anchors,...state.autoAnchors];
    anchor=refs.find(a=>a.fieldKey===owner+'.productName')||refs.find(a=>a.fieldKey===owner+'.bankAccount');
    showLocation(anchor,scroll);
    documentLabel(state,anchor?' · 已定位本户，未找到代码原文位置':' · 本户产品代码无原文位置');
    return;
  }
  showLocation(anchor,scroll);
}
function chooseEvidence(ref,clause,page) {
  if(!editor)return;
  if(ref)fieldElement(ref)?.focus();
  if(clause){
    editor.clause=clause;
    const select=el('unassigned-clause');if(select)select.value=editor.clause;
    const task=editor.unassigned.find(u=>u.clauseId===editor.clause);
    showLocation(page?{page:Number(page)}:task,true);
  }else if(page)showLocation({page:Number(page)},true);
}
el('viewer').addEventListener('click',e=>{if(!editor?.ignoreClick)chooseEvidence(e.target.dataset.ref,e.target.dataset.clause,e.target.dataset.sourcePage);});
function point(e,p){
  const r=p.getBoundingClientRect();return [Math.max(0,Math.min(100,100*(e.clientX-r.left)/r.width)),Math.max(0,Math.min(100,100*(e.clientY-r.top)/r.height))];
}
el('viewer').addEventListener('pointerdown',e=>{
  const p=e.target.closest('.docPage');if(!editor?.activeKey||!p||e.pointerType==='touch'||e.button!==0)return;
  e.preventDefault();drag={p,start:point(e,p),key:editor.activeKey,ref:e.target.dataset.ref,clause:e.target.dataset.clause,moved:false};p.setPointerCapture(e.pointerId);
});
el('viewer').addEventListener('pointermove',e=>{
  if(!drag||!editor)return;
  const {p,key,start:[a,b]}=drag,[x,y]=point(e,p);if(Math.abs(a-x)<.5||Math.abs(b-y)<.5)return;
  const anchor={fieldKey:key,page:Number(p.dataset.page),box:{x:Math.min(a,x),y:Math.min(b,y),width:Math.abs(a-x),height:Math.abs(b-y)},textRange:null,origin:'MANUAL'};
  const group=getGroup();group.anchors=group.anchors.filter(old=>old.fieldKey!==key);group.anchors.push(anchor);
  editor.dirty=true;
  if(!drag.moved){
    showLocation(anchor,false);drag.marker=p.querySelector('[data-active-location]');drag.moved=true;
  }else if(drag.marker){
    Object.assign(drag.marker.style,{left:anchor.box.x+'%',top:anchor.box.y+'%',width:anchor.box.width+'%',height:anchor.box.height+'%'});
  }
});
el('viewer').addEventListener('pointerup',()=>{
  if(drag && editor){
    const state=editor;
    if(!drag.moved)chooseEvidence(drag.ref,drag.clause);
    state.ignoreClick=true;setTimeout(()=>state.ignoreClick=false,0);
  }
  drag=null;
});
el('viewer').addEventListener('pointercancel',()=>{drag=null;});
function releasePdf(state) {
  if(!state.pdfTask)return;
  const task=state.pdfTask;
  state.pdfTask=null;
  task.destroy().catch(()=>{});
}
function releaseEditor(state) {
  if(!state)return;
  clearTimeout(state.poll);
  releasePdf(state);
  drag=null;
}
function controls(state) {
  if(!isCurrent(state))return;
  const saving=Boolean(state.saving);
  const waiting=state.watchUpload&&state.analysisPending;
  el('save').disabled=saving||waiting||!state.ready;
  const manual=needsFileReview(state.review);
  const awaiting=awaitingOverviewConfirm(state.review);
  const release=state.mode==='file' && awaiting;
  el('formLabel').textContent=(editingAccount(state.mode)?'产品户信息':'文件设置')+(manual?'':' · 无需复核');
  el('save').textContent=awaiting?'保存':'确认';
  el('save').classList.toggle('primary', !release);
  el('verify').hidden=!release;
  el('verify').disabled=saving||waiting||!state.ready;
  el('verify').classList.toggle('primary', release);
  if(release)el('verify').textContent='确认';
  el('fields').inert=saving||waiting;
  el('viewer').inert=saving||waiting;
  el('modal').querySelectorAll('.close').forEach(b=>b.disabled=saving);
}
function pendingPoll(state) {
  clearTimeout(state.poll);
  if(!state.analysisPending||!isCurrent(state))return;
  state.poll=setTimeout(async()=>{
    if(!isCurrent(state)||state.saving)return;
    try{
      const result=await workbench.request(sourcePath(state.sourceId)+'/draft');
      if(!isCurrent(state)||state.saving)return;
      state.analysisPending=Boolean(result.analysisPending);
      if(!state.analysisPending){
        if(creating(state)){
          updateDraft(state,result);
        }else{
          const latest=await workbench.request(letterPath(getGroup().letterId));
          if(!isCurrent(state)||state.saving)return;
          updateReview(state,latest);
          Object.assign(getGroup(),{postingIssues:latest.postingIssues,postingStatus:latest.postingStatus});
        }
        controls(state);
        await showPreview(state);
        if(state.dirty)toast('识别已完成，已保留手动填写的草稿');
      }else showDocumentWarnings(state);
    }catch(e){if(isCurrent(state))toast(e.message);}
    pendingPoll(state);
  },1500);
}
async function openEditor(mode, group, accountId=null) {
  if(editor?.saving)return;
  releaseEditor(editor);
  const draftRow=Boolean(group?.draftOnly && mode==='account' && accountId);
  if(!draftRow && (group?.pendingAssignment||group?.draftOnly))mode='source';
  const state={mode,accountId,draftRow,originallyMissingCodes:new Set(),watchUpload:Boolean(group?.draftOnly&&!group.pendingAssignment&&!draftRow),groups:[],selected:group?.draftGroupIndex || 0,sourceId:group?.sourceId,filename:group?.filename||'',
    dirty:false,ready:false,saving:false,unassigned:[],savedGroups:[],resolutions:new Map(),warnings:[],autoAnchors:[],pages:new Map(),
    clause:null,poll:null,analysisPending:Boolean(group?.analysisPending),review:group||{},activeKey:null,previewVersion:0,keys:new Map(),accountMaps:{},openedAccounts:{}};
  editor=state;
  el('mTitle').textContent=mode==='source'&&!group.pendingAssignment?'补全利率函':{file:'修改文件设置',account:'修改产品户',addAccount:'添加产品户',source:'确认条款归属'}[mode];
  el('modal').classList.toggle('fit', editingAccount(mode));
  el('formLabel').textContent=editingAccount(mode)?'产品户信息':'文件设置';
  documentLabel(state);el('fields').replaceChildren();
  el('save').textContent='确认';el('verify').hidden=true;
  el('viewer').textContent='正在读取原文…';
  if(!el('modal').open)el('modal').showModal();
  controls(state);
  try {
    if(creating(state)||draftRow){
      const data=await workbench.request(sourcePath(state.sourceId)+'/draft');
      state.sourceId=data.sourceId||state.sourceId;
      state.analysisPending=Boolean(data.analysisPending);
      if(!isCurrent(state))return;
      if(draftRow){
        const saved=data.savedGroups?.find(g=>g.accounts.some(a=>a.accountId===accountId));
        if(saved)return openEditor('account',saved,accountId);
        const selected=data.groups?.find(g=>g.groupId===group.draftGroupId && g.accounts.some(a=>a.accountId===accountId));
        if(!selected || state.analysisPending || !Number.isSafeInteger(data.draftVersion)){
          throw new Error('草稿已变更，请刷新后重新打开该产品户');
        }
        state.draftVersion=data.draftVersion;
        state.selected=0;state.groups=[groupDraft(selected)];
        const account=selected.accounts.find(a=>a.accountId===accountId);
        if(!account.productCode)state.originallyMissingCodes.add(accountId);
        updateReview(state,data);state.unassigned=data.unassigned||[];
        state.warnings=data.warnings||[];
        renderFields();
      }else{
        if(group.draftGroupId && data.groups?.length && !data.savedGroups?.length){
          const index=data.groups.findIndex(g=>g.groupId===group.draftGroupId);
          if(index<0)throw new Error('适用组已变更，请刷新后重新打开');
          state.selected=index;
        }
        updateDraft(state,data);
      }
    }else{
      const info=await workbench.request(letterPath(group.letterId));if(!isCurrent(state))return;
      updateReview(state,info);state.analysisPending=Boolean(info.analysisPending);
      if(info.reviewStatus==='PENDING'){
        const mapped=await workbench.request('/account-maps');
        if(!isCurrent(state))return;
        state.accountMaps={};
        (mapped.items||[]).forEach(function(item){
          if(item && item.bankAccount)state.accountMaps[item.bankAccount]=item;
        });
        state.openedAccounts={};
        (info.accounts||[]).forEach(function(item){
          if(item && item.accountId)state.openedAccounts[item.accountId]=item.bankAccount||'';
        });
      }
      state.originallyMissingCodes=new Set((info.accounts||[]).filter(a=>!a.productCode).map(a=>a.accountId));
      const selected=groupDraft(info);state.sourceId=info.sourceId;state.filename=info.filename;state.groups=[selected];
      state.segmentStamp=segmentStamp(selected);
      state.unassigned=info.unassigned||[];
      if(mode==='addAccount'){
        const a=freshAccount();selected.accounts.push(a);state.accountId=a.accountId;
      }
      if(editingAccount(mode) && !selected.accounts.some(a=>a.accountId===state.accountId))throw new Error('产品户已变更，请重新打开');
      documentLabel(state);renderFields();
    }
    state.activeKey=editingAccount(mode)?state.accountId+'.productName':'bank';
    state.ready=true;controls(state);showDocumentWarnings(state);
    try {await showPreview(state);}
    catch(e){if(isCurrent(state)){el('viewer').textContent='原文预览失败：'+e.message;showDocumentWarnings(state);}}
    pendingPoll(state);
  }catch(e){
    if(isCurrent(state)){el('viewer').textContent='读取失败：'+e.message;controls(state);}
  }
}
function hydrateGroup(state,group,action) {
  // A group retains its own IDs and anchors; source preview anchors may also belong to another group.
  const keys=new Set(['bank']);
  for(const account of group.accounts)for(const field of Object.keys(accountFields))keys.add(account.accountId+'.'+field);
  for(const segment of group.segments)for(const field of ['effectiveDate','annualRatePct','endDateExclusive'])keys.add(segment.segmentId+'.'+field);
  const anchors=new Map();
  for(const a of [...state.autoAnchors,...group.anchors]){
    if(keys.has(a.fieldKey) && (a.box || a.textRange) && (anchors.get(a.fieldKey)?.origin!=='MANUAL'||a.origin==='MANUAL'))anchors.set(a.fieldKey,a);
  }
  return {bank:group.bank,signedDate:group.signedDate||'',accounts:group.accounts.map(a=>({accountId:a.accountId,productName:a.productName,productCode:a.productCode,
    bankAccount:a.bankAccount,paymentAccount:a.paymentAccount||null})),segments:group.segments.map(s=>({
      segmentId:s.segmentId,effectiveDate:s.effectiveDate,annualRatePct:s.annualRatePct})),
    anchors:Array.from(anchors.values()), action};
}
function validateGroup(group){
  if(!group.bank?.trim())return '请填写银行机构（支行）';
  if(!group.segments.length || group.segments.some(s=>!s.effectiveDate||!/^\d+(?:\.\d+)?$/.test(s.annualRatePct)))return '请填写有效日期和非负年利率';
  if(group.accounts.some(a=>!a.productName?.trim()||!a.productCode?.trim()||!a.bankAccount?.trim()))return '请补全产品名称、产品代码和银行账号';
  return '';
}
function stableSubmission(state,path,payload) {
  const content=path+' '+JSON.stringify(payload);
  if(!state.keys.has(content))state.keys.set(content,crypto.randomUUID());
  return state.keys.get(content);
}
async function saveEditor(action) {
  const state=editor, group=getGroup();if(!state?.ready||state.saving||!group)return;
  if(state.watchUpload&&state.analysisPending)return;
  if(state.draftRow && !state.dirty){el('modal').close();return;}
  if(action==='SAVE' && state.mode==='file' && state.committed && !state.dirty && group.comparisonBasis==='MANUAL_SAVE'){
    el('modal').close();return;
  }
  if(action==='CONFIRM_REVIEW' && !needsFileReview(state.review) && !awaitingOverviewConfirm(state.review))return;
  if(action!=='KEEP'&&!el('editor').reportValidity())return;
  const resolutions=Array.from(state.resolutions,([clauseId,segmentId])=>({clauseId,segmentId}));
  if(creating(state)&&action!=='KEEP'){
    for(let i=0;i<state.groups.length;i++){
      const required=validateGroup(state.groups[i])||(!state.groups[i].accounts.length?'请添加适用产品户或移除空组':'');
      if(required){
        state.selected=i;renderFields();el('editor').reportValidity();toast(required);return;
      }
    }
  }
  state.saving=true;controls(state);clearTimeout(state.poll);
  try{
    let result;
    if(creating(state)){
      let payload;
      if(action==='KEEP'){
        payload={sourceId:state.sourceId,groups:[],keepForReview:true};
      }else if(state.groups.length===1&&!resolutions.length && !state.unassigned.length){
        const body=hydrateGroup(state,group,'SAVE');delete body.action;payload={sourceId:state.sourceId,...body};
      }else{
        payload={sourceId:state.sourceId,groups:state.groups.map((g,i)=>({
          ...(g.groupId?{groupId:g.groupId}:{}),...hydrateGroup(state,g,i===state.selected?action:'SAVE')})),resolutions};
      }
      if(state.draftVersion!==undefined)payload.draftVersion=state.draftVersion;
      result=await workbench.request('/letters',{method:'POST',key:stableSubmission(state,'/letters',payload),json:payload});
    }else if(editingAccount(state.mode)){
      const add=state.mode==='addAccount';
      const values=hydrateGroup(state,group,'SAVE');
      const ratesChanged=!add && !state.draftRow && segmentStamp(group)!==state.segmentStamp;
      if(ratesChanged && group.accounts.length===1){
        result=await workbench.request(letterPath(group.letterId),{method:'PUT',version:group.version,json:values});
      }else if(ratesChanged){
        const startDates=JSON.parse(state.segmentStamp).map(s=>s.segmentId+'\0'+s.effectiveDate).join('\n');
        if(values.segments.map(s=>s.segmentId+'\0'+(s.effectiveDate||'')).join('\n')!==startDates){
          throw new Error('该利率函还有其他账号，生效日期请整份利率函修改');
        }
        const selected=values.accounts.find(a=>a.accountId===state.accountId);
        const {accountId,...fields}=selected;
        fields.anchors=values.anchors.filter(a=>a.fieldKey.startsWith(accountId+'.'));
        const accountPath=letterPath(group.letterId)+'/accounts/'+encodeId(accountId);
        const saved=await workbench.request(accountPath,{method:'PUT',version:group.version,json:fields});
        result=await workbench.request(accountPath+'/rates',{method:'PUT',version:saved.version,
          json:{segments:values.segments.map(s=>({segmentId:s.segmentId,effectiveDate:s.effectiveDate,annualRatePct:s.annualRatePct}))}});
      }else{
      const selected=values.accounts.find(a=>a.accountId===state.accountId);
      const {accountId,...fields}=selected;
      fields.anchors=values.anchors.filter(a=>a.fieldKey.startsWith(accountId+'.')).map(a=>
        add?{...a,fieldKey:a.fieldKey.slice(accountId.length+1)}:a);
      const path=state.draftRow?draftAccountPath(state.sourceId,group.groupId,accountId):letterPath(group.letterId)+'/accounts'+(add?'':'/'+encodeId(accountId));
      result=await workbench.request(path,{method:add?'POST':'PUT',version:state.draftRow?state.draftVersion:group.version,json:fields,
        key:add?stableSubmission(state,path,fields):undefined});
      }
    }else{
      const payload=hydrateGroup(state,group,action);
      if(resolutions.length)payload.resolutions=resolutions;
      result=await workbench.request(letterPath(group.letterId),{method:'PUT',version:group.version,json:payload});
    }
    state.committed=true;
    workbench.notifyReconciliation();
    if(!isCurrent(state))return;
    state.saving=false;el('modal').close();
    const results=(result?.groups||[result]).filter(Boolean);
    const pending=action!=='CONFIRM_REVIEW' && action!=='KEEP' && results.some(g=>g.reviewStatus==='PENDING');
    if(creating(state)){
      toast(action==='KEEP'?'已保留原件，待确认条款归属':'已确认，利率函总览已更新，已导入的交易表核对结果不变，后续导入交易表将按照利率函的最新情况核对。');
      await uploadedLetterCreated(result?.letterId||result?.groups?.[0]?.letterId||'source:'+state.sourceId);
    }else if(action==='CONFIRM_REVIEW'){
      toast(result&&result.removed
        ? '已删除。已导入的交易表核对结果不变，后续导入交易表将按照利率函的最新情况核对。'
        : (needsFileReview(state.review)
          ? '复核通过，利率函总览已更新，已导入的交易表核对结果不变，后续导入交易表将按照利率函的最新情况核对。'
          : '已确认，利率函总览已更新，已导入的交易表核对结果不变，后续导入交易表将按照利率函的最新情况核对。'));
      await refresh();
    }else if(pending){
      await refresh();
      toast(state.mode==='addAccount'
        ? '已添加产品户，仍在待确认。点确认后进入利率函总览'
        : state.mode==='account'
          ? '已修改产品户，仍在待确认。点确认后进入利率函总览'
          : '已保存，仍在待确认。点确认后进入利率函总览');
    }else{
      toast(state.draftRow&&!result?.letterId?'已保存产品户':'利率函总览已更新，已导入的交易表核对结果不变，后续导入交易表将按照利率函的最新情况核对。');
      await refresh();
    }
  }catch(e){
    if(isCurrent(state)){
      state.saving=false;controls(state);pendingPoll(state);
      toast(e.status===412?'文件已被修改，本次草稿保留；请重新打开核对后再提交':e.message);
    }
  }
}
function confirmReview(state) {
  if(!state || state.mode!=='file' || !state.ready)return false;
  if(!needsFileReview(state.review) || state.review.reviewStatus!=='PENDING')return false;
  return !(state.analysisPending && !state.review.reviewPolicy && typeof state.review.reviewRequired!=='boolean');
}
el('editor').addEventListener('submit',e=>{
  e.preventDefault();
  // 待确认里的「保存」只留在待确认。进入总览走旁边的「确认」。
  const confirmNow=confirmReview(editor) && !awaitingOverviewConfirm(editor&&editor.review);
  saveEditor(confirmNow?'CONFIRM_REVIEW':'SAVE');
});
el('verify').addEventListener('click',()=>{if(!editor?.saving)saveEditor('CONFIRM_REVIEW');});
el('modal').addEventListener('cancel', event => { event.preventDefault(); });
el('modal').querySelectorAll('.close').forEach(b=>b.addEventListener('click',()=>{if(!editor?.saving)el('modal').close();}));
el('modal').addEventListener('close',()=>{if(!el('modal').open){releaseEditor(editor);editor=null;el('viewer').replaceChildren();}});
