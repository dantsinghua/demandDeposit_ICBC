'use strict';

const by = id => document.getElementById(id);
const dayFields = [
  ['department','部门'], ['productCode','产品代码'], ['investmentName','投资品名称'], ['bank','存款行'],
  ['holder','户名'], ['account','账号'], ['openingBank','开户行'], ['rate','利率%'],
  ['effectiveDate','生效时间'], ['maintenanceDay','利率维护日'], ['status','维护情况']
];
const quarterFields = [
  ['department','部门'], ['productCode','产品代码'], ['account','账号'], ['openingBank','开户行'],
  ['rate','利率%'], ['effectiveDate','生效时间'], ['bank','存款行'], ['status','是否更新']
];
const quarterNoteFields = new Set(['department','rate','effectiveDate']);
const metrics = {
  daily: [['total','核对明细','条'],['maintained','已维护','条'],['unmaintained','未维护','条'],['zero','零余额','条']],
  quarter: [['accounts','范围账户','户'],['updated','已更新','户'],['notUpdated','未更新','户'],['pending','待核项','项']]
};
const state = {tab:'daily', selectedDay:'', page:1, filters:{}, data:null, requestId:0, busy:false};
let editing = null;
let importing = null;
let toastTimer;
let recognitionTimer;
const chinaToday = () => new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date());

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
  by('historyBtn').hidden = !quarter;
  by('exportBtn').hidden = !quarter;
  by('exportBtn').disabled = state.busy || !state.data;
  by('historyBtn').disabled = state.busy || !state.data;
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
function renderHeaders(options={}) {
  const tr=make('tr');
  for (const [field,title] of fields()) {
    const th=make('th',title,field==='status'?'balStatusColumn':undefined);
    th.dataset.field=field;
    th.title=title;
    const select=make('select');
    select.dataset.filter=field;
    select.setAttribute('aria-label','筛选'+title);
    const all=make('option','全部');
    all.value='';
    select.append(all);
    const chosen=state.filters[field]||'';
    const items=(options[field]||[]).map(item=>({
      value:string(typeof item==='object' && item!==null ? item.value : item),
      label:string(typeof item==='object' && item!==null ? item.label ?? item.value : item)
    }));
    if(chosen && !items.some(item=>item.value===chosen)) items.push({value:chosen,label:chosen});
    for(const item of items){
      if(!item.value)continue;
      const option=make('option',item.label);
      option.value=item.value;
      select.append(option);
    }
    select.value=chosen;
    select.title=select.selectedOptions[0]?.textContent||'全部';
    th.append(select);
    tr.append(th);
  }
  if(state.tab==='quarter')tr.append(make('th','操作','balActionColumn'));
  by('balanceTable').querySelector('thead').replaceChildren(tr);
}
function issueText(item) {
  const issues = Array.isArray(item.issue) ? item.issue : [item.issue];
  return issues.filter(x=>typeof x==='string'&&x.trim()).join('；');
}
function statusCell(row,daily) {
  const cell=make('td',undefined,'balStatusColumn');
  const good=row.status=== (daily?'已维护':'已更新');
  const badge=make('span',display(row.status), 'status '+(good?'statusGood':row.status==='待核'?'statusPending':'bad'));
  cell.append(badge);
  if(daily && row.zero)cell.append(make('span','零余额','zeroBadge'));
  const issue=issueText(row);
  if(issue){
    const note=make('small',daily && row.rateMismatch ? '利率不一致' : issue,'balDetail');
    note.title=issue;
    cell.append(note);
  }
  cell.title=[row.status,daily && row.zero ? '零余额' : '',issue].filter(Boolean).join(' · ');
  return cell;
}
function balanceRateLine(label, value, style) {
  const line=make('span',undefined,'balanceRateLine '+style);
  line.append(make('small',label+' '),make('span',value));
  return line;
}
function resultRow(row) {
  const daily=state.tab==='daily';
  const tr=make('tr');
  tr.dataset.rowId=row.id;
  if(daily && row.status==='已维护')tr.classList.add('maintained');
  if(!daily && row.status==='已更新')tr.classList.add('quarterUpdated');
  for(const [key] of fields()){
    if(key==='status'){
      tr.append(statusCell(row,daily));
      continue;
    }
    const cell=make('td');
    if(key==='rate'){
      cell.className='balRate';
      if(daily && row.status==='未维护'){
        const different=(row.differentFields||[]).includes('balanceRate');
        cell.classList.add('balanceRatePair');
        if(different)cell.classList.add('balanceRateDifference');
        cell.append(balanceRateLine('函载',string(row.rate) ? rate(row.rate) : '未取得','balanceRateSource'),
          balanceRateLine('余额表',string(row.balanceRate) ? rate(row.balanceRate) : '未填','balanceRateInput'));
      }else cell.textContent=rate(row.rate);
    }else{
      cell.textContent=display(row[key]);
      if(key==='effectiveDate'||key==='maintenanceDay')cell.className='dateNum';
    }
    cell.title=cell.children.length?Array.from(cell.children,part=>part.textContent).join(' · '):cell.textContent;
    tr.append(cell);
  }
  if(!daily){
    const button=make('button','修改','balLink');
    button.type='button';
    button.dataset.edit=String(row.id);
    if(row.sourceOnly){button.disabled=true;button.title='仅保留零余额来源，无法标注账户';}
    const action=make('td',undefined,'balActionColumn');
    action.title=button.textContent;
    action.append(button);
    tr.append(action);
  }
  return tr;
}
function emptyRow(message) {
  const tr=make('tr'),cell=make('td',message,'balEmpty');
  cell.colSpan=fields().length+(state.tab==='quarter'?1:0);
  tr.append(cell);
  return tr;
}
function periodLabel(period) {
  if(!period)return '';
  const range=period.start+' 至 '+period.asOf;
  return period.preview ? range+' · 预览，结息日 '+period.settlement : range+' · 结息日 '+period.settlement;
}
function render(data) {
  renderMode();
  renderMetrics(data.stats);
  renderHeaders(data.options);
  const rows=data.rows.map(resultRow);
  by('balanceTable').querySelector('tbody').replaceChildren(...(rows.length?rows:[emptyRow('没有符合条件的记录')]));
  const snapshot=data.snapshot;
  const source=snapshot ? (state.tab==='quarter'?'余额快照 '+snapshot.day+' · ':'')+(snapshot.filename||snapshot.day)
    : (state.tab==='daily'?'当日未上传余额表':'余额来源不完整');
  by('dataLabel').textContent=[...new Set([source,...(data.notices||[])].filter(Boolean))].join(' · ');
  by('dataLabel').title=by('dataLabel').textContent;
  const prefix=state.tab==='quarter'?periodLabel(data.period):'';
  by('summary').textContent=(prefix?prefix+'　·　':'')+'共 '+data.total+' 条';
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
    by('dataLabel').textContent=e.message;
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
by('balanceTable').querySelector('thead').addEventListener('change',e=>{
  const key=e.target.dataset.filter;
  if(!key)return;
  if(e.target.value) state.filters[key]=e.target.value;
  else delete state.filters[key];
  refresh(true);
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
  if(state.tab!=='quarter'||state.busy||!state.data)return;
  const button=by('exportBtn');button.disabled=true;
  try{
    await workbench.download('/balance/quarter/export.xlsx?'+query(false),'季末核对_'+state.data.period.settlement+'.xlsx');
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
function openHistoryImport() {
  const period=state.data?.period;
  if(!period)return;
  const date=by('fileDate');
  by('uploadForm').reset();
  date.removeAttribute('list');
  by('historyDates')?.remove();
  by('sheetName').textContent='未选择文件';
  date.min=period.start;
  date.max=period.asOf < period.settlement?period.asOf:period.settlement;
  const dates=[...new Set((state.data.availableDates||[]).filter(v=>typeof v==='string'&&v>=date.min&&v<=date.max))].sort();
  if(dates.length){
    const suggestions=make('datalist');suggestions.id='historyDates';
    for(const value of dates){const option=make('option');option.value=value;suggestions.append(option);}
    date.parentElement.append(suggestions);date.setAttribute('list',suggestions.id);
  }
  date.value=dates[dates.length-1]||date.max;
  importing={viewDay:by('asOf').value,key:nextIntent(),saving:false};
  by('fileError').textContent='';
  setSaving(by('uploadDialog'),false);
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
by('pickSheet').addEventListener('click',()=>by('sheetFile').click());
by('sheetFile').addEventListener('change',()=>{
  by('sheetName').textContent=by('sheetFile').files[0]?.name||'未选择文件';
  by('fileError').textContent='';
});
by('historyBtn').addEventListener('click',openHistoryImport);
by('uploadForm').addEventListener('change',()=>{if(importing&&!importing.saving)importing.key=nextIntent();});
by('uploadDialog').addEventListener('close',()=>{importing=null;});
by('uploadForm').addEventListener('submit',async e=>{
  e.preventDefault();
  const operation=importing;
  if(!operation||operation.saving)return;
  const file=by('sheetFile').files[0];
  if(!file){by('fileError').textContent='请选择文件';by('pickSheet').focus();return;}
  const suffix=file.name.match(/\.[^.]+$/)?.[0].toLowerCase();
  if(!by('sheetFile').accept.split(',').includes(suffix)){
    by('fileError').textContent='请选择 XLSX 或 CSV 文件';
    return;
  }
  const route='/balance/history/import?'+new URLSearchParams({day:by('fileDate').value,asOf:operation.viewDay});
  const form=new FormData();form.append('file',file,file.name);
  operation.saving=true;setSaving(by('uploadDialog'),true);
  by('fileError').textContent='';
  try{
    const result=await workbench.request(route,{method:'POST',form,key:operation.key});
    by('uploadDialog').close();
    const text=Array.isArray(result?.notices)?result.notices.filter(v=>typeof v==='string').join('；'):'';
    toast(text||'已补录历史复核记录');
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
  by('dataLabel').textContent=error.message;toast(error.message);
});
