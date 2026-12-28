'use strict';

const by = id => document.getElementById(id);
const dayFields = [
  ['department','部门'], ['productCode','产品代码'], ['openingBank','开户行'], ['status','比对结果'], ['reason','原因']
];
const quarterFields = [
  ['department','部门'], ['productCode','产品代码'], ['openingBank','开户行'], ['status','比对结果'], ['reason','原因']
];
const quarterNoteFields = new Set(['department','rate','effectiveDate']);
const metrics = {
  daily: [['total','核对明细','条'],['maintained','已维护','条'],['unmaintained','未维护','条'],['accounts','核对记录','条']],
  quarter: [['total','核对明细','条'],['maintained','已维护','条'],['unmaintained','未维护','条'],['accounts','核对记录','条']]
};
const state = {tab:'daily', selectedDay:'', page:1, filters:{}, data:null, requestId:0, busy:false};
let editing = null;
let importing = null;
let quarterBalancePick = null;
let historyPick = null;
let dialogFiles = null;
let toastTimer;
let recognitionTimer;
const chinaToday = () => new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date());
const chinaStamp = () => {
  const parts = new Intl.DateTimeFormat('en-GB',{
    timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',
    hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false
  }).formatToParts(new Date());
  const pick = type => parts.find(part => part.type===type).value;
  const hour = pick('hour')==='24' ? '00' : pick('hour');
  return pick('year')+pick('month')+pick('day')+hour+pick('minute')+pick('second');
};

function make(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}
function string(value) { return value == null ? '' : String(value); }
function display(value) { return string(value) || '—'; }
function rate(value) {
  const number = string(value).trim().replace(/[%％]$/, '');
  if (!number) return '—';
  if (!/^-?\d+(?:\.\d+)?$/.test(number)) return number+'%';
  const [whole, decimal=''] = number.split('.');
  return whole+'.'+decimal.replace(/0+$/,'').padEnd(2,'0')+'%';
}
function toast(message) {
  const node = by('toast');
  node.textContent = message;
  clearTimeout(toastTimer);
  node.style.display = 'block';
  if (typeof node.showPopover === 'function' && !node.matches(':popover-open')) {
    try { node.showPopover(); } catch (error) {}
  }
  toastTimer = setTimeout(() => {
    node.style.display = 'none';
    if (typeof node.hidePopover === 'function' && node.matches(':popover-open')) {
      try { node.hidePopover(); } catch (error) {}
    }
  }, 3800);
}
function fields() { return state.tab==='daily' ? dayFields : quarterFields; }
function query(paged=true) {
  const args = new URLSearchParams();
  const day=paged?state.selectedDay:state.data?.day;
  if(day)args.set('day',day);
  if (paged) {
    args.set('tab',state.tab);
    args.set('page',String(state.page));
    args.set('pageSize',by('pageSize').value);
  }
  if (Object.keys(state.filters).length) args.set('filters',JSON.stringify(state.filters));
  return args;
}
function renderMode() {
  const quarter = state.tab === 'quarter';
  for (const button of by('modes').querySelectorAll('[data-mode]')) {
    const active = (button.dataset.mode==='quarter') === quarter;
    button.classList.toggle('active',active);
    button.setAttribute('aria-pressed',String(active));
  }
  by('uploadBalance').hidden = quarter;
  by('historyBtn').hidden = !quarter;
  by('exportBtn').hidden = false;
  by('exportBtn').disabled = state.busy || !state.data;
  by('historyBtn').disabled = state.busy || !state.data;
  by('uploadBalance').disabled = state.busy;
}
function renderMetrics(values={}) {
  const nodes = metrics[state.tab].map(([key,name,unit],i)=>{
    const card=make('div',undefined,'metric');
    const label=make('label');
    label.append(make('span',['▦','✓','≠','◷'][i],'ico'),document.createTextNode(name));
    card.append(label,make('b',values[key] == null?'—':values[key]),make('small',unit));
    return card;
  });
  by('stats').replaceChildren(...nodes);
}
function renderHeaders() {
  const tr=make('tr');
  const seq=make('th','序号','balSeqColumn');
  seq.dataset.field='seq';
  seq.title='序号';
  tr.append(seq);
  for (const [field,title] of fields()) {
    const th=make('th',title,field==='status'?'balStatusColumn':field==='reason'?'balReasonColumn':undefined);
    th.dataset.field=field;
    th.title=title;
    tr.append(th);
  }
  by('balanceTable').querySelector('thead').replaceChildren(tr);
}
function issueText(item) {
  const issues = Array.isArray(item.issue) ? item.issue : [item.issue];
  return issues.filter(x=>typeof x==='string'&&x.trim()).join('；');
}
function statusCell(row,daily) {
  const cell=make('td',undefined,'balStatusColumn');
  const good=row.status==='已维护';
  const badge=make('span',display(row.status), 'status '+(good?'statusGood':'bad'));
  cell.append(badge);
  cell.title=row.status||'';
  return cell;
}
function balanceRateLine(label, value, style) {
  const line=make('span',undefined,'balanceRateLine '+style);
  line.append(make('small',label+' '),make('span',value));
  return line;
}
function resultRow(row, seq) {
  const daily=state.tab==='daily';
  const tr=make('tr');
  tr.dataset.rowId=row.id;
  if(row.status==='已维护')tr.classList.add('maintained');
  const seqCell=make('td',String(seq),'balSeqColumn');
  seqCell.title=seqCell.textContent;
  tr.append(seqCell);
  for(const [key] of fields()){
    if(key==='status'){
      tr.append(statusCell(row,daily));
      continue;
    }
    if(key==='reason'){
      const cell=make('td',display(row.reason),'balReasonColumn');
      cell.title=cell.textContent;
      tr.append(cell);
      continue;
    }
    const cell=make('td');
    cell.textContent=display(row[key]);
    cell.title=cell.textContent;
    tr.append(cell);
  }
  return tr;
}
function emptyRow(message) {
  const tr=make('tr'),cell=make('td',message,'balEmpty');
  cell.colSpan=fields().length+1;
  tr.append(cell);
  return tr;
}
function render(data) {
  renderMode();
  renderMetrics(data.stats);
  renderHeaders();
  const start=(Number(data.page)-1)*Number(data.pageSize);
  const rows=data.rows.map((row,index)=>resultRow(row,start+index+1));
  by('balanceTable').querySelector('tbody').replaceChildren(...(rows.length?rows:[emptyRow('没有符合条件的记录')]));
  const snapshot=data.snapshot;
  const source=snapshot && state.tab!=='quarter' ? (snapshot.filename||snapshot.day) : '';
  by('dataLabel').textContent=[...new Set([source,...(data.notices||[])].filter(Boolean))].join(' · ');
  by('dataLabel').title=by('dataLabel').textContent;
  by('summary').textContent='共 '+data.total+' 条';
  const size=Number(data.pageSize), max=Math.max(1,Math.ceil(data.total/size));
  const pages=by('balPages');
  pages.replaceChildren();
  for (let number=1; number<=max; number+=1) {
    const button=make('button',String(number),number===state.page?'active':'');
    button.type='button';
    button.dataset.page=String(number);
    pages.append(button);
  }
}
async function refresh(reset=false) {
  clearTimeout(recognitionTimer);
  if(reset)state.page=1;
  const seq=++state.requestId;
  const table=by('balanceTable');
  state.busy=true;
  table.setAttribute('aria-busy','true');
  table.querySelector('tbody').inert=true;
  renderMode();
  try{
    const data=await workbench.request('/balance/state?'+query());
    if(seq!==state.requestId)return;
    state.data=data;state.page=data.page;
    by('asOf').value=data.day;
    state.busy=false;
    render(data);
    if(data.recognitionPending)recognitionTimer=setTimeout(()=>refresh(),2000);
  }catch(e){
    if(seq!==state.requestId)return;
    state.data=null;state.busy=false;renderMode();renderMetrics();renderHeaders();
    by('dataLabel').textContent=e.message==='Failed to fetch'?'':e.message;
    table.querySelector('tbody').replaceChildren(emptyRow('未能读取核对结果'));
    by('balPages').replaceChildren();by('summary').textContent='';
  }finally{
    if(seq===state.requestId){
      table.setAttribute('aria-busy','false');
      table.querySelector('tbody').inert=false;
    }
  }
}
function resetView() {
  state.filters={};
  return refresh(true);
}
by('asOf').addEventListener('change',()=>{
  state.selectedDay=by('asOf').value;
  resetView();
});
workbench.onReconciliation(()=>refresh());
by('pageSize').addEventListener('change',()=>refresh(true));
by('modes').addEventListener('click',e=>{
  const button=e.target.closest('[data-mode]');
  if(!button)return;
  state.tab=button.dataset.mode==='quarter'?'quarter':'daily';
  resetView();
});
by('balPages').addEventListener('click',e=>{
  const button=e.target.closest('[data-page]');
  if(!button||state.busy)return;
  const page=Number(button.dataset.page);
  if(!page||page===state.page)return;
  state.page=page;
  refresh();
});
by('exportBtn').addEventListener('click',async()=>{
  if(state.busy||!state.data)return;
  const button=by('exportBtn');button.disabled=true;
  try{
    if(state.tab==='quarter')await workbench.download('/balance/quarter/export.xlsx?'+query(false),'季末核对_'+chinaStamp()+'.xlsx');
    else await workbench.download('/balance/daily/export.xlsx?'+query(false),'日末核对_'+chinaStamp()+'.xlsx');
  }catch(e){toast(e.message);}
  finally{button.disabled=state.busy||!state.data;}
});

function setSaving(dialog,saving) {
  for(const control of dialog.querySelectorAll('button,input,select,textarea'))control.disabled=saving;
  dialog.setAttribute('aria-busy',String(saving));
}
function closeDialog(dialog) {
  if(dialog.getAttribute('aria-busy')!=='true')dialog.close();
}
for(const dialog of [by('uploadDialog'),by('editDialog')]){
  dialog.addEventListener('cancel', event => { event.preventDefault(); });
  for(const button of dialog.querySelectorAll('[data-close]'))button.addEventListener('click',()=>closeDialog(dialog));
}
function nextIntent() { return crypto.randomUUID(); }
function historyFileFor(data, day) {
  const files=(data && data.historyFiles) || [];
  for (let i=0;i<files.length;i+=1) {
    if (files[i] && files[i].cutoffDate===day) return files[i];
  }
  return null;
}
function syncDeleteButtons() {
  const balanceName=by('quarterBalanceName').textContent;
  const historyName=by('sheetName').textContent;
  by('deleteQuarterBalance').hidden=!balanceName || balanceName==='未选择文件';
  by('deleteHistory').hidden=!historyName || historyName==='未选择文件';
}
async function syncDialogFiles() {
  const day=by('fileDate').value;
  if(!day)return;
  dialogFiles=await workbench.request('/balance/state?'+new URLSearchParams({day:day,tab:'quarter',pageSize:'10'}));
  if(!quarterBalancePick){
    const snapshot=dialogFiles.snapshot;
    const name=snapshot && snapshot.day===day ? snapshot.filename : '';
    by('quarterBalanceName').textContent=name || '未选择文件';
  }
  if(!historyPick){
    const file=historyFileFor(dialogFiles, day);
    by('sheetName').textContent=file && file.filename ? file.filename : '未选择文件';
  }
  syncDeleteButtons();
}
function openHistoryImport() {
  const period=state.data?.period;
  if(!period)return;
  const date=by('fileDate');
  by('uploadForm').reset();
  date.removeAttribute('list');
  by('historyDates')?.remove();
  by('sheetName').textContent='未选择文件';
  by('quarterBalanceName').textContent='未选择文件';
  quarterBalancePick=null;
  historyPick=null;
  dialogFiles=null;
  const today=chinaToday();
  date.min=period.start;
  date.max=today<period.settlement?today:period.settlement;
  const dates=[...new Set((state.data.availableDates||[]).filter(v=>typeof v==='string'&&v>=date.min&&v<=date.max))].sort();
  if(dates.length){
    const suggestions=make('datalist');suggestions.id='historyDates';
    for(const value of dates){const option=make('option');option.value=value;suggestions.append(option);}
    date.parentElement.append(suggestions);date.setAttribute('list',suggestions.id);
  }
  date.value=(today>=date.min && today<=date.max)?today:date.max;
  importing={viewDay:by('asOf').value||today,key:nextIntent(),saving:false};
  by('fileError').textContent='';
  setSaving(by('uploadDialog'),false);
  syncDeleteButtons();
  by('uploadDialog').showModal();
}
workbench.onFileChosen(by('uploadBalance'),by('balanceFile'),async file=>{
  if(!/\.(csv|xlsx?)$/i.test(file.name)){toast('请选择 XLS、XLSX 或 CSV 文件');return;}
  const result=await workbench.submitFile('/balance/import',file);
  state.selectedDay='';
  by('asOf').value=result.day;
  workbench.notifyReconciliation();
  await resetView();
  toast('已导入 '+result.rowCount+' 行余额并完成核对');
});
const fileMark = kind => kind==='balance'?'【余额表数据】':'【历史复核表】';
const markFileError = (kind, message) => {
  const text=String(message||'');
  const mark=fileMark(kind);
  return text.indexOf(mark)===0?text:mark+text;
};
const pickDialogFile = async (file, kind) => {
  const nameNode=by(kind==='balance'?'quarterBalanceName':'sheetName');
  if(kind==='balance' && !/\.(csv|xlsx?)$/i.test(file.name)){toast(markFileError(kind,'请选择 XLS、XLSX 或 CSV 文件'));return;}
  if(kind==='history' && !/\.(csv|xlsx)$/i.test(file.name)){toast(markFileError(kind,'请选择 XLSX 或 CSV 文件'));return;}
  try{
    await workbench.submitFile(kind==='balance'?'/balance/quarter/validate':'/balance/history/validate',file);
    if(kind==='balance')quarterBalancePick=file;
    else historyPick=file;
    nameNode.textContent=file.name;
    by('fileError').textContent='';
    syncDeleteButtons();
  }catch(error){
    if(kind==='balance')quarterBalancePick=null;
    else historyPick=null;
    nameNode.textContent='未选择文件';
    syncDeleteButtons();
    toast(markFileError(kind,error.message));
  }
};
const clearDialogPick = kind => {
  if(kind==='balance')quarterBalancePick=null;
  else historyPick=null;
  by(kind==='balance'?'quarterBalanceName':'sheetName').textContent='未选择文件';
  by('fileError').textContent='';
  syncDeleteButtons();
};
const deleteDialogFile = async kind => {
  const picked=kind==='balance'?quarterBalancePick:historyPick;
  if(picked){clearDialogPick(kind);return;}
  const day=by('fileDate').value;
  if(!day){by('fileError').textContent='请选择日期';return;}
  const operation=importing;
  if(!operation||operation.saving)return;
  operation.saving=true;setSaving(by('uploadDialog'),true);
  by('fileError').textContent='';
  try{
    const route=kind==='balance'
      ? '/balance/quarter/delete?'+new URLSearchParams({day:day})
      : '/balance/history/delete?'+new URLSearchParams({day:day,asOf:operation.viewDay||day});
    await workbench.request(route,{method:'POST',json:{},key:nextIntent()});
    if(kind==='balance')quarterBalancePick=null;
    else historyPick=null;
    await refresh();
    await syncDialogFiles();
    toast(kind==='balance'?'已删除余额表数据':'已删除历史复核表');
  }catch(error){
    by('fileError').textContent=markFileError(kind,error.message);
  }finally{
    operation.saving=false;setSaving(by('uploadDialog'),false);
  }
};
by('pickQuarterBalance').addEventListener('click',()=>by('quarterBalanceFile').click());
by('quarterBalanceFile').addEventListener('change',async()=>{
  const file=by('quarterBalanceFile').files[0];
  by('quarterBalanceFile').value='';
  if(file)await pickDialogFile(file,'balance');
});
by('pickSheet').addEventListener('click',()=>by('sheetFile').click());
by('sheetFile').addEventListener('change',async()=>{
  const file=by('sheetFile').files[0];
  by('sheetFile').value='';
  if(file)await pickDialogFile(file,'history');
});
by('historyBtn').addEventListener('click',openHistoryImport);
by('deleteQuarterBalance').addEventListener('click',()=>deleteDialogFile('balance'));
by('deleteHistory').addEventListener('click',()=>deleteDialogFile('history'));
by('fileDate').addEventListener('change',()=>{
  if(!importing||importing.saving)return;
  by('fileError').textContent='';
});
by('uploadForm').addEventListener('change',()=>{if(importing&&!importing.saving)importing.key=nextIntent();});
by('uploadDialog').addEventListener('close',()=>{importing=null;});
by('uploadForm').addEventListener('submit',async e=>{
  e.preventDefault();
  const operation=importing;
  if(!operation||operation.saving)return;
  if(!quarterBalancePick && !historyPick){
    const historyMissing=by('sheetName').textContent==='未选择文件';
    const balanceShown=by('quarterBalanceName').textContent && by('quarterBalanceName').textContent!=='未选择文件';
    by('fileError').textContent=historyMissing && balanceShown ? '【历史复核表】请选择文件' : '请选择文件';
    by('pickQuarterBalance').focus();
    return;
  }
  const day=by('fileDate').value;
  if(!day){by('fileError').textContent='请选择日期';return;}
  operation.saving=true;setSaving(by('uploadDialog'),true);
  by('fileError').textContent='';
  try{
    const notes=[];
    if(quarterBalancePick && historyPick){
      const form=new FormData();
      form.append('balance',quarterBalancePick,quarterBalancePick.name);
      form.append('history',historyPick,historyPick.name);
      const route='/balance/quarter/pair?'+new URLSearchParams({day:day,asOf:operation.viewDay});
      let result;
      try{result=await workbench.request(route,{method:'POST',form:form,key:operation.key});}
      catch(error){throw new Error(error.message);}
      notes.push('已导入 '+result.balance.rowCount+' 行余额并完成核对');
      const history=result.history||{};
      const text=Array.isArray(history.notices)?history.notices.filter(function(v){return typeof v==='string';}).join('；'):'';
      notes.push(text||'已导入历史复核表并完成核对');
    }else if(quarterBalancePick){
      let balance;
      try{balance=await workbench.submitFile('/balance/quarter/import?'+new URLSearchParams({day:day}),quarterBalancePick);}
      catch(error){throw new Error(markFileError('balance',error.message));}
      notes.push('已导入 '+balance.rowCount+' 行余额并完成核对');
    }else if(historyPick){
      const route='/balance/history/import?'+new URLSearchParams({day:day,asOf:operation.viewDay});
      let result;
      try{result=await workbench.submitFile(route,historyPick);}
      catch(error){throw new Error(markFileError('history',error.message));}
      const text=Array.isArray(result && result.notices)?result.notices.filter(function(v){return typeof v==='string';}).join('；'):'';
      notes.push(text||'已导入历史复核表并完成核对');
    }
    by('uploadDialog').close();
    toast(notes.join('；'));
    state.selectedDay=day;
    by('asOf').value=day;
    await resetView();
  }catch(error){
    by('fileError').textContent=error.message;
  }finally{
    operation.saving=false;
    setSaving(by('uploadDialog'),false);
  }
});
function editInput(key,title,row) {
  const label=make('label',title), input=make('input');
  input.name=key;
  input.type=key==='effectiveDate'?'date':key==='rate'?'number':'text';
  if(key==='rate'){input.step='any';input.min='0';}
  input.value=string(row[key]);
  if(!quarterNoteFields.has(key)){input.readOnly=true;input.setAttribute('aria-readonly','true');}
  label.append(input);
  const source=row.computed;
  if(key!=='status'&&source&&Object.hasOwn(source,key)&&string(source[key])!==string(row[key])){
    label.append(make('small','计算值：'+display(source[key])));
  }
  return label;
}
function openEdit(row) {
  editing={row,day:by('asOf').value,saving:false,stale:false,signature:null,key:null};
  by('editError').textContent='';
  const parts=quarterFields.map(([key,title])=>editInput(key,title,row));
  if(row.annotation?.reason)parts.push(make('small','上次修改依据：'+row.annotation.reason));
  const label=make('label','修改依据');
  const reason=make('input');reason.type='text';reason.name='reason';reason.required=true;
  label.append(reason);parts.push(label);
  by('editFields').replaceChildren(...parts);
  setSaving(by('editDialog'),false);
  by('editDialog').showModal();
}
by('balanceTable').querySelector('tbody').addEventListener('click',e=>{
  const button=e.target.closest('[data-edit]');
  if(!button||state.tab!=='quarter'||state.busy||!state.data)return;
  const row=state.data.rows.find(item=>String(item.id)===button.dataset.edit);
  if(row)openEdit(row);
});
by('editDialog').addEventListener('close',()=>{
  const stale=editing?.stale;
  editing=null;
  if(stale)refresh();
});
by('editForm').addEventListener('submit',async e=>{
  e.preventDefault();
  const op=editing;
  if(!op||op.saving||op.stale)return;
  const form=e.currentTarget, values=new FormData(form);
  const reason=string(values.get('reason')).trim();
  if(!reason){by('editError').textContent='请填写修改依据';return;}
  const changed={};
  for(const key of quarterNoteFields){
    const value=string(values.get(key)).trim();
    if(value!==string(op.row[key]))changed[key]=value;
  }
  if(!Object.keys(changed).length){by('editError').textContent='请先修改需要更正的字段';return;}
  const payload={day:op.day,itemId:op.row.id,version:op.row.version,reason,fields:changed};
  const signature=JSON.stringify(payload);
  if(op.signature!==signature){op.signature=signature;op.key=nextIntent();}
  op.saving=true;setSaving(by('editDialog'),true);by('editError').textContent='';
  try{
    await workbench.request('/balance/quarter-note',{
      method:'PUT',json:payload,version:op.row.version,key:op.key
    });
    by('editDialog').close();
    toast('已保存季度标注');
    await resetView();
  }catch(error){
    op.stale=error.status===412||error.status===409;
    by('editError').textContent=op.stale?'该记录已更新，请取消后重新打开查看最新结果':error.message;
  }finally{
    op.saving=false;setSaving(by('editDialog'),false);
    if(op.stale)form.querySelector('button.primary').disabled=true;
  }
});
by('asOf').value=chinaToday();
workbench.authenticate().then(()=>refresh(true)).catch(error=>{
  by('dataLabel').textContent=error.message==='Failed to fetch'?'':error.message;toast(error.message);
});
