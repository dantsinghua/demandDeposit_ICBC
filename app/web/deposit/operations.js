const dialog = document.getElementById('operations-dialog');
const content = document.getElementById('ops-content');
const message = document.getElementById('ops-message');
const navigation = document.getElementById('ops-navigation');
const names = {before_rates:'变更前',after_rates:'变更后',account_count:'账户数',business_date:'业务日',filename:'文件',status:'状态',product_code:'产品代码',branch:'具体支行',
  currency:'币种',rate:'利率(%)',amount:'投资品余额(元)',department:'部门',holder:'户名',account:'银行账号',
  opening_bank:'开户行',effective_date:'生效时间',institution:'存款行',updated_label:'是否更新',
  start_date:'窗口起点',settlement_date:'结息日',source:'对照来源',issues:'待处理原因',source_row:'源行'};
Object.assign(names,{institution_display:'三级简称',institution_short_source:'简称来源',segment_text:'生效区间与利率'});
const statuses = {active:'在用',retired:'已停用',positive:'有余额',zero:'零余额',out_of_scope:'范围外',error:'识别错误',preview:'待提交',
  committed:'已采用',missing_snapshot:'缺余额快照',empty_snapshot:'空余额快照',complete:'已生成',recognition_error:'识别错误',needs_review:'待复核',unmatched:'缺对应函件',updated:'已更新',not_updated:'未更新',
  covered:'已覆盖',uncovered:'未覆盖',account_ambiguous:'账户待核实',letter_missing:'缺对应函件'};
const dailyIssues = {BALANCE_WITHOUT_MATCHING_LETTER:'余额未匹配到函件', MULTIPLE_ACCOUNTS:'匹配到多个银行账户',
  CURRENCY_AMBIGUOUS:'币种归属待核实', EFFECTIVE_RATE_REQUIRES_REVIEW:'当日有效利率待核实',
  BRANCH_REQUIRED:'缺少具体支行', BALANCE_INVALID:'余额格式错误', BALANCE_NEGATIVE:'余额为负数',
  BALANCE_IDENTITY_REQUIRED:'缺少产品代码或币种', BALANCE_RATE_INVALID:'余额表利率无效'};
const base = '/deposit/api/rate/';
const fields = ['department','holder','product_code','account','opening_bank','rate','effective_date','institution'];
let generation = 0;
let section = '';
function el(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  return node;
}
function notify(text) { message.textContent = text; message.hidden = !text; }
function button(label, handler) {
  const b = el('button', label); b.type = 'button';
  b.addEventListener('click', async () => {
    const sequence = generation; b.disabled = true;
    try { await handler(); }
    catch (error) { if (generation === sequence) notify(error.message); }
    finally { b.disabled = false; }
  });
  return b;
}
function input(type, title, value = '') {
  const wrap = el('label', title), field = el('input');
  field.type = type; field.value = value; wrap.append(field); return [wrap, field];
}
async function request(path, payload, blob = false) {
  const options = payload === undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)};
  const response = await window.depositRequest(base + path,options);
  if (blob && response.ok) return response.blob();
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || '操作失败');
  return data;
}
async function filePayload(file) {
  if (file.size > 16 * 1024 * 1024) throw new Error('文件超过16MB');
  const data = await new Promise((resolve,reject) => {
    const reader = new FileReader(); reader.onload = () => resolve(reader.result.split(',')[1]);
    reader.onerror = () => reject(new Error('读取文件失败')); reader.readAsDataURL(file);
  });
  return {filename:file.name, file_base64:data};
}
function table(target, columns, rows, action, filters) {
  const wrap = el('div'), t = el('table'), head = t.createTHead().insertRow(), body = t.createTBody();
  wrap.className = 'ops-grid';
  if (action) head.append(el('th','操作'));
  columns.forEach(key => {
    const th=el('th',names[key] || key);
    if (filters) th.append(filters.field(key));
    head.append(th);
  });
  rows.forEach(row => {
    const tr = body.insertRow();
    if (action) tr.insertCell().append(action(row));
    columns.forEach(key => {
      const td = tr.insertCell();
      const raw = key==='segment_text'?periodText(row.segments||[])||'暂无有效函段':row[key] ?? (key==='account_count'?row.account_ids?.length:'') ?? '';
      td.textContent = key === 'status' ? statuses[raw] || raw : Array.isArray(raw) ? raw.map(v=>key==='issues'?(dailyIssues[v]||v):v).join('、') : raw;
      td.title = td.textContent;
      if (key === 'institution' && !columns.includes('institution_display') && row.institution_display && raw === row.institution_full && !Object.hasOwn(row.annotation?.fields || {}, key)) {
        td.textContent = row.institution_display;
        td.title = row.institution_full;
      }
      if (key === 'department' && !raw && row.department_issue) {
        td.textContent = '待核：' + row.department_issue;
        td.title = td.textContent;
      }
    });
  });
  if (!rows.length) { const cell = body.insertRow().insertCell(); cell.colSpan = columns.length + Boolean(action); cell.textContent = '暂无记录'; }
  wrap.append(t); target.replaceChildren(wrap);
}
function panel() {
  const toolbar = el('div'), detail = el('div'), results = el('div');
  toolbar.className = 'ops-toolbar'; content.replaceChildren(toolbar,detail,results);
  return {toolbar,detail,results};
}
async function pageTable(view,path,columns,action,query = {},page = 1) {
  const stamp = generation;
  const requestId = view.requestId = (view.requestId || 0) + 1;
  const pageSize = 100;
  const data = await request('ops/' + path + '?' + new URLSearchParams({...query,page,page_size:pageSize}));
  if (generation !== stamp || view.requestId !== requestId) return;
  view.appliedQuery=query;
  table(view.results,columns,data.items,action,view.filters);
  if (data.total > pageSize) {
    const prev = button('上一页',()=>pageTable(view,path,columns,action,query,page-1)); prev.disabled = page <= 1;
    const next = button('下一页',()=>pageTable(view,path,columns,action,query,page+1)); next.disabled = page * pageSize >= data.total;
    view.results.append(prev,el('span',` 第 ${page} 页，共 ${data.total} 条 `),next);
  }
}
function filterColumns(view, path, columns, accountField) {
  const values = {};
  const query = () => {
    const params = Object.fromEntries(Object.entries(values).filter(([,v])=>v));
    if (params.issues) params.issues = Object.keys(dailyIssues).find(key=>dailyIssues[key]===params.issues) || params.issues;
    return params;
  };
  const apply = () => pageTable(view,path,columns,null,query());
  const applyFromField = () => {
    const stamp=generation;
    apply().catch(error=>{if(stamp===generation) notify(error.message);});
  };
  const submit = button('应用筛选',apply);
  const controls = el('div'); controls.className = 'ops-toolbar';
  controls.append(submit,button('清除筛选',()=>{
    for (const key of columns) delete values[key];
    if (accountField) accountField.value='';
    return apply();
  }));
  view.filterBar?.remove(); view.filterBar=controls; view.toolbar.append(controls);
  view.filters = {field(key) {
    const field = el(key==='status'?'select':'input');
    field.className='ops-column-filter'; field.setAttribute('aria-label','筛选'+(names[key]||key));
    if (key==='status') {
      for(const code of ['','covered','uncovered','unmatched','needs_review','recognition_error']) {
        const option=el('option',statuses[code] || '全部'); option.value=code; field.append(option);
      }
    } else { field.type='search';field.placeholder='筛选'; }
    field.value=values[key] || '';
    field.addEventListener('input',()=>{
      values[key]=field.value.trim();
      if (key==='account' && accountField) accountField.value=field.value;
    });
    if (key==='status') field.addEventListener('change',()=>{values[key]=field.value;applyFromField();});
    field.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();applyFromField();}});
    return field;
  }};
  if (accountField) accountField.addEventListener('input',()=>{
    values.account=accountField.value.trim();
    const header=view.results.querySelector('[aria-label="筛选银行账号"]');
    if(header) header.value=accountField.value;
  });
  return {apply,query};
}
function download(title, path, params = {}) {
  return button(title,async () => {
    const query = typeof params === 'function' ? await params() : params;
    const url = URL.createObjectURL(await request(path+'?'+new URLSearchParams(query),undefined,true));
    const a = el('a'); a.href = url; a.download = title+'.xlsx'; a.click(); setTimeout(()=>URL.revokeObjectURL(url),30000);
  });
}
function upload(view,label,accept,previewPath,onPreview) {
  const picker = el('input'); picker.type='file'; picker.accept=accept; picker.hidden=true;
  const b = button(label,()=>picker.click());
  picker.addEventListener('change',async () => {
    const file = picker.files[0]; if (!file) return;
    const stamp=generation; b.disabled=true; notify('正在读取 '+file.name);
    try {
      const data = await request('ops/'+previewPath,await filePayload(file));
      if (stamp===generation) { notify('请核对预览后提交'); await onPreview(data); }
    } catch (error) { if (stamp===generation) notify(error.message); }
    finally { picker.value=''; b.disabled=false; }
  });
  view.toolbar.append(b,picker);
}
function search(view, run) {
  const [label,field] = input('search','银行账号'); view.toolbar.append(label,button('查询',()=>run(field.value.trim())));
  return field;
}
async function referenceBatch() {
  const v = panel();
  const accept = '.csv,.xlsx,.xls';
  const [balanceLabel, balance] = input('file','日终完整余额表（可选，一份）');
  const [mapLabel, maps] = input('file','特殊产品代码对照（可选，可多份）');
  balance.accept = maps.accept = accept;
  maps.multiple = true;
  balance.id = 'batch-balance-file';
  maps.id = 'batch-mapping-files';
  const intro = el('p','对照表填写户名、产品代码；同名户可加银行账号。余额表按投资组合代码关联组合所属处室。');
  let revision = 0;
  const clear = () => { revision++; v.detail.replaceChildren(); v.results.replaceChildren(); };
  balance.onchange = maps.onchange = clear;
  const preview = button('预览本批资料',async () => {
    clear();
    const token = revision;
    const funds = balance.files[0];
    const files = Array.from(maps.files);
    if (!funds && !files.length) throw new Error('请选择余额表或特殊产品对照');
    if (files.length > 20 || [...files,...(funds?[funds]:[])].reduce((sum,f)=>sum+f.size,0)>16*1024*1024) {
      throw new Error('每批最多20份对照，合计不超过16MB');
    }
    const data = await request('ops/reference-batches/preview',{
      balance:funds ? await filePayload(funds) : null, mappings:await Promise.all(files.map(filePayload))
    });
    if (token !== revision || !v.detail.isConnected) return;
    const report = el('ul');
    for (const f of data.files) {
      const errors = f.counts?.error || 0;
      report.append(el('li',f.filename+' · '+(f.kind==='balance'?'完整余额快照':'特殊产品对照')+' · '+f.rows+' 行'+(errors?' · '+errors+' 行识别异常':'')));
    }
    v.detail.append(report);
    if (data.replaces_balance) v.detail.append(el('p','本次确认将替换 '+data.business_date+' 已采用的日终快照。'));
    if (data.mapping_sample.length) {
      v.detail.append(el('p','对照预览（最多10行）'));
      const box=el('div');table(box,['holder','account','product_code'],data.mapping_sample);v.detail.append(box);
    }
    if (data.balance_sample.length) {
      v.detail.append(el('p','余额预览（最多10行）'));
      const box=el('div');table(box,['product_code','department','branch','amount','status'],data.balance_sample);v.detail.append(box);
    }
    const commit=button('确认采用本批资料', async()=>{
      if (token !== revision || !window.confirm('确认采用预览中的余额和产品对照？')) return;
      const result=await request('ops/reference-batches/'+data.id+'/commit',{expected_version:1});
      if (token !== revision || !v.detail.isConnected) return;
      clear(); balance.value=''; maps.value='';
      v.detail.append(el('p','已采用 '+result.files.length+' 份资料，'+result.mapping_count+' 条产品对照。'));
    });
    v.detail.append(commit);
  });
  v.toolbar.append(intro,balanceLabel,mapLabel,preview);
}

async function balances() {
  const v=panel();
  const open=async row=>{
    const box=el('div');
    const counts=row.counts || {};
    box.append(el('p',row.business_date+' · '+row.filename+' · 有余额 '+(counts.positive||0)+' 行，识别错误 '+(counts.error||0)+' 行'));
    if (row.status==='preview') box.append(button('采用此日终快照',async()=>{
      if (!window.confirm('确认用这份完整余额表作为该业务日的快照？')) return;
      await request('ops/balance-imports/'+row.id+'/commit',{expected_version:row.version}); await show('余额快照');
    }));
    v.detail.replaceChildren(box);
    await pageTable(v,'balance-imports/'+row.id+'/rows',['source_row','product_code','branch','currency','rate','amount','status','issues']);
  };
  upload(v,'上传余额表','.csv,.xlsx,.xls','balance-imports/preview',open);
  await pageTable(v,'balance-imports',['business_date','filename','status'],row=>button('查看',()=>open(row)));
}
async function mappings() {
  const v=panel();
  upload(v,'上传产品对照','.csv,.xlsx,.xls','mappings/preview',async data=>{
    table(v.results,['holder','account','product_code'],data.items);
    v.detail.replaceChildren(button('发布对照',async()=>{
      await request('ops/mappings/'+data.id+'/publish',{expected_version:data.version}); await show('产品对照');
    }));
  });
  v.toolbar.append(el('span','表头为户名、银行账号、产品代码。同名时填写银行账号。'));
  await pageTable(v,'mappings',['holder','account','product_code','source']);
}
async function results(ledger) {
  const v=panel(), path=ledger?'ledger':'letter-results', cols=ledger?['business_date',...fields]:fields;
  const filter=search(v,()=>refresh());
  const header=ledger?filterColumns(v,path,cols,filter):null;
  const q = () => header?header.query():(filter.value.trim()?{account:filter.value.trim()}:{});
  const refresh = () => pageTable(v,path,cols,null,q());
  v.toolbar.append(download(ledger?'导出成功台账':'导出八列结果','ops/'+path+'/export.xlsx',async()=>{
    const current=q();
    if(ledger && JSON.stringify(current)!==JSON.stringify(v.appliedQuery)) await pageTable(v,path,cols,null,current);
    return current;
  }));
  if (!ledger) v.toolbar.append(download('兼容七列结果','export.xlsx'));
  if (ledger) v.toolbar.append(button('登记当前交易表核对结果',async()=>{
    const sheet=await request('transactions?page_size=1'); if (!sheet.batch_id || sheet.comparison_stale) throw new Error('请先完成当前交易表核对');
    const receipt=await request('ops/comparisons/'+sheet.batch_id+'/confirm',{source_kind:'transaction'});
    notify('已登记 '+(receipt.registered||0)+' 行，重复 '+(receipt.duplicates||0)+' 行'); await pageTable(v,path,cols,null,q());
  }));
  await refresh();
}
function localDay() {return new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date());}
async function reconciliation(quarter) {
  const v=panel(), path=quarter?'quarter-runs':'daily-runs', day=localDay();
  const scopeLabels={balance:'余额',ledger:'季内成功台账',history:'已确认历史补录'};
  names.range_sources='范围来源'; names.balance_rate='余额利率(%)';
  dailyIssues.BALANCE_RATE_MISMATCH='余额利率与应执行利率不同';
  dailyIssues.HISTORICAL_ACCOUNT_REQUIRES_REVIEW='季内记录的账户归属待核实';
  const [label,field]=input(quarter?'month':'date',quarter?'季度内月份':'业务日',quarter?day.slice(0,7):day);
  const cols=quarter?['department','product_code','account','opening_bank','rate','effective_date','institution','updated_label']:
    ['product_code','branch','currency','amount','account','balance_rate','rate','status','issues'];
  async function display(run) {
    const counts=run.counts || {}, total=counts.total || 0;
    let note='业务日 '+run.business_date+' · '+(statuses[run.status]||run.status)+' · '+total+' 行';
    if (quarter) {
      const updated=counts.updated||0, missing=(counts.not_updated||0)+(counts.unmatched||0);
      note+=`；已更新 ${updated} 行，未更新 ${missing} 行，待核 ${total-updated-missing} 行`;
    }
    notify(note);
    v.detail.replaceChildren();
    if (quarter) v.detail.append(download('季度结息清单','ops/'+path+'/'+run.id+'/export.xlsx'));
    const edit=row=>{
      const form=el('div'), values={}; form.className='ops-form';
      for (const key of cols.filter(k=>k!=='updated_label')) {const [l,i]=input('text',names[key],row[key]||'');values[key]=i;form.append(l);}
      const [l,reason]=input('text','修改依据'); form.append(l,button('保存标注',async()=>{
        const changed=Object.fromEntries(Object.entries(values).filter(([k,i])=>i.value!==(row[k]||'')).map(([k,i])=>[k,i.value]));
        if(!Object.keys(changed).length || !reason.value.trim()) throw new Error('请修改字段并填写依据');
        await request('ops/'+path+'/'+run.id+'/items/'+row.id+'/save',{expected_version:row.version,fields:changed,reason:reason.value});
        await display(run);
      }),button('取消',()=>display(run)));v.detail.replaceChildren(form);
    };
    const itemsPath=path+'/'+run.id+'/items';
    if (quarter) await pageTable(v,itemsPath,cols,row=>{
      const item=el('div');
      item.append(button('修改',()=>edit(row)),el('p',(row.range_sources||[]).map(k=>scopeLabels[k]||k).join('、')));
      if(row.issues?.length)item.append(el('p',row.issues.map(k=>dailyIssues[k]||k).join('、')));
      if(row.issues?.includes('BALANCE_RATE_MISMATCH'))item.append(el('p','余额 '+row.balance_rate+'%，应执行 '+row.rate+'%'));
      if(row.history_refs?.length)item.append(el('small',row.history_refs.map(r=>r.filename+' / '+r.sheet+' 第'+r.source_row+'行').join('；')));
      return item;
    });
    else await filterColumns(v,itemsPath,cols).apply();
  }
  v.toolbar.append(label,button(quarter?'生成季度清单':'执行日末核对',async()=>{
    if (!field.value) throw new Error('请选择日期');
    const payload=quarter?{year:Number(field.value.slice(0,4)),quarter:Math.ceil(Number(field.value.slice(5))/3)}:{business_date:field.value};
    await display(await request('ops/'+path,payload));
  }));
  if(quarter){
    const {addQuarterHistory}=await import('./quarter-history.js');
    if(v.toolbar.isConnected)addQuarterHistory(v,field,{el,button,request,filePayload,notify});
  }
  await pageTable(v,path,['business_date','status'],row=>button('查看',()=>display(row)));
}
function periodText(segments) {
  return segments.map(s=>s.effective_date+' 起，'+(s.end_date_exclusive?s.end_date_exclusive+' 前':'持续有效')+' · '+s.rate+'%').join('；');
}
async function fetchBanks() {
  const banks=[];
  for(let page=1;;page++) {
    const part=await request('ops/work-banks?'+new URLSearchParams({page,page_size:100}));
    banks.push(...part.items);
    if(banks.length>=part.total) return banks;
  }
}
async function bulk() {
  const v=panel(), chosen=new Set(), stamp=generation;
  const banks=await fetchBanks();
  if(stamp!==generation) return;
  const controls=el('fieldset'), bankChecks=new Map(), summary=el('p');
  controls.append(el('legend','按银行选择账户'));
  const current=el('select'); current.ariaLabel='查看银行账户';
  const all=el('option','全部银行的账户');all.value='';current.append(all);
  for(const bank of banks) {
    const label=el('label'), c=el('input');c.type='checkbox';
    c.disabled=!bank.selectable_account_ids.length;
    c.ariaLabel='选择银行 '+bank.institution;
    label.append(c,document.createTextNode(bank.institution+' · 可选 '+bank.selectable_account_ids.length+' 户'));
    bankChecks.set(bank.id,c);
    c.onchange=()=>{for(const id of bank.selectable_account_ids) c.checked?chosen.add(id):chosen.delete(id);draw().catch(e=>notify(e.message));};
    controls.append(label);
    const option=el('option',bank.institution); option.value=bank.id; current.append(option);
  }
  const columns=['institution','holder','product_code','account','opening_bank'];
  function counts(){
    for(const bank of banks) {
      const c=bankChecks.get(bank.id),ids=bank.selectable_account_ids;
      const selected=ids.filter(id=>chosen.has(id)).length;
      c.checked=Boolean(selected)&&selected===ids.length;c.indeterminate=Boolean(selected)&&selected<ids.length;
    }
    summary.textContent='已选择 '+chosen.size+' 个账户';
  }
  const select=row=>{const c=el('input');c.type='checkbox';c.checked=chosen.has(row.id);c.ariaLabel='选择账户 '+row.account;
    if(!row.can_bulk) { const n=el('span','暂无可用函段'); n.title='尚未匹配有效函件，不能批量替换利率';return n;}
    c.onchange=()=>{c.checked?chosen.add(row.id):chosen.delete(row.id);counts();};return c;};
  async function draw(){
    counts();
    await pageTable(v,'work-accounts',columns,select,current.value?{bank_id:current.value}:{});
  }
  current.onchange=()=>draw().catch(e=>notify(e.message));
  const selectBank=button('全选当前银行可维护账户',()=>{
    const bank=banks.find(b=>b.id===current.value);
    if(!bank) throw new Error('请先选择要全选的银行');
    bank.selectable_account_ids.forEach(id=>chosen.add(id));return draw();
  });
  const form=el('div'), segments=[];form.className='ops-form';
  const add=()=>{const row=el('div'); row.className='ops-form';const [a,start]=input('date','起始日'),[b,end]=input('date','截止日（不含）'),[c,rate]=input('text','利率(%)');
    const s={start,end,rate};segments.push(s);row.append(a,b,c,button('移除这段',()=>{segments.splice(segments.indexOf(s),1);row.remove();}));form.append(row);};
  add();v.toolbar.append(controls,current,selectBank,summary,button('清空选择',()=>{chosen.clear();return draw();}),button('添加利率段',add),button('预览替换',async()=>{
    if(!chosen.size) throw new Error('请至少选择一个有函件利率段的账户');
    const data=await request('ops/bulk-jobs/preview',{account_ids:[...chosen],mode:'replace',segments:segments.map(s=>({effective_date:s.start.value,end_date_exclusive:s.end.value,rate:s.rate.value}))});
    const range=data.effective_range;
    const note=el('p',`${data.banks.join('、')} · ${data.account_count} 个选中账户 · ${range.start} 至 ${range.end_date_exclusive||'持续有效'}`);
    const confirm=button('确认应用本次预览',async()=>{
      await request('ops/bulk-jobs/'+data.id+'/apply',{digest:data.digest});await show('批量维护');notify('已应用所选账户的利率段');
    });v.detail.replaceChildren(note,confirm,button('取消',()=>show('批量维护')));
    const periods=periodText;
    table(v.results,['institution','account','before_rates','after_rates'],data.items.map(i=>({...i,before_rates:periods(i.before),after_rates:periods(i.after)})));
  }));v.detail.append(form);await draw();
}
async function masters() {
  const v=panel();
  const kind=el('select'), status=el('select');
  for (const [menu,pairs] of [[kind,[['work-banks','银行'],['work-accounts','账户']]],
                               [status,[['active','在用'],['retired','已停用']]]]) {
    for (const [value,label] of pairs) {const o=el('option',label);o.value=value;menu.append(o);}
  }
  kind.ariaLabel='主档类型';status.ariaLabel='主档状态';
  async function form(action,row) {
    const resource=kind.value,isBank=resource==='work-banks', fields={}, shortFields={};
    const box=el('form');box.className='ops-form';box.onsubmit=e=>e.preventDefault();
    if (action!=='retire') {
      if (!isBank) {
        const label=el('label','存款行'),list=el('select');label.append(list);box.append(label);fields.bank_id=list;
        let page=1,total=0;
        do {
          const response=await request('ops/work-banks?page_size=100&page='+page);
          for(const b of response.items) { const option=el('option',b.institution);option.value=b.id;list.append(option); }
          total=response.total;page++;
        } while ((page-1)*100<total);
        if(row)list.value=row.bank_id;
      }
      if(isBank) {
        const hints=row?.institution_short_parts||{};
        for(const [k,title] of [['subject','主体简称'],['first_level','一级行简称'],['branch','具体支行简称']]) {
          const [l,i]=input('text',title,row?.short_parts?.[k]||''); i.placeholder=hints[k]||'待配置';
          shortFields[k]=i; box.append(l);
        }
        box.append(el('p','三项同时填写为人工简称；全部留空时按落款规则显示。'));
      }
      for(const k of (isBank?['institution']:['holder','product_code','account','opening_bank','currency'])) {
        const [l,i]=input('text',names[k],row?.[k]||'');fields[k]=i;box.append(l);
      }
    }
    const [l,note]=input('text','变更依据');box.append(l,button('预览变更',async()=>{
      const body={action,reason:note.value};
      if (row) Object.assign(body,{id:row.id,expected_revision:row.revision});
      if(action==='retire' && isBank) body.account_ids=row.account_ids;
      if(action!=='retire') {
        body.fields=Object.fromEntries(Object.entries(fields).filter(([k,c])=>!row||c.value!==(row[k]||'')).map(([k,c])=>[k,c.value]));
        if(isBank) {
          const parts=Object.fromEntries(Object.entries(shortFields).map(([k,c])=>[k,c.value.trim()]));
          const values=Object.values(parts);
          if(values.some(Boolean)&&!values.every(Boolean)) throw new Error('请完整填写三级简称，或全部留空');
          const next=values.some(Boolean)?parts:null, prior=row?.short_parts||null;
          if(['subject','first_level','branch'].some(k=>next?.[k]!==prior?.[k])) body.fields.short_parts=next;
        }
        if(!Object.keys(body.fields).length) throw new Error('没有变更的字段');
      }
      const preview=await request('ops/'+resource+'/preview',body);
      const banks=[preview.before?.institution,preview.after?.institution].filter(Boolean);
      let description=Array.from(new Set(banks)).join(' → ')+' · 涉及 '+preview.account_count+' 个账户 · '+note.value;
      if(isBank && body.fields && 'short_parts' in body.fields) description+=' · 简称：'+(body.fields.short_parts?Object.values(body.fields.short_parts).join('／'):'恢复规则');
      const desc=el('p',description);
      v.detail.replaceChildren(desc,button('确认主档变更',async()=>{
        await request('ops/master-jobs/'+preview.id+'/apply',{digest:preview.digest});await draw();notify('主档变更已保存');
      }),button('取消',draw));
      table(v.results,['account','holder','opening_bank','product_code','status'],preview.items.map(i=>i.after));
    }),button('取消',draw));v.detail.replaceChildren(box);
  }
  async function draw() {
    v.detail.replaceChildren();
    const isBank=kind.value==='work-banks', cols=isBank?['institution','institution_display','institution_short_source','account_count','status']:['institution','account','holder','product_code','opening_bank','status'];
    await pageTable(v,kind.value,cols,status.value==='active'?row=>{
      const bar=el('span');
      if(isBank) bar.append(button('查看账户与组合',async()=>{
        v.detail.replaceChildren(el('h3',row.institution+' · 利率组合'));
        const list=el('ul');
        for(const group of row.combinations) list.append(el('li',periodText(group.segments)+' · '+group.account_ids.length+' 户'));
        if(!row.combinations.length) list.append(el('li','暂无已识别的利率组合'));
        v.detail.append(list,button('返回银行列表',draw),el('h3','该行账户及时间段'));
        await pageTable(v,'work-accounts',['product_code','holder','account','segment_text'],null,{bank_id:row.id});
      }));
      bar.append(button('修改',()=>form('update',row)),button('停用',()=>form('retire',row)));return bar;
    }:null,{status:status.value});
  }
  kind.onchange=()=>draw().catch(e=>notify(e.message));status.onchange=kind.onchange;
  v.toolbar.append(kind,status,button('新增',()=>form('create',null)));await draw();
}
const sections={'余额快照':balances,'批量导入':referenceBatch,'产品对照':mappings,'银行与账户':masters,'利率整理表':()=>results(false),'成功台账':()=>results(true),
  '日末核对':()=>reconciliation(false),'季度结息':()=>reconciliation(true),'批量维护':bulk};
async function show(name) {
  generation++;section=name; notify('');
  navigation.replaceChildren(...Object.keys(sections).map(key=>{
    const b=button(key,()=>show(key));b.setAttribute('aria-pressed',String(key===name));return b;
  }));
  await sections[name]();
}
export function openOperations(target) {
  if (!dialog.open) dialog.showModal();
  show(target || section || '余额快照').catch(e=>notify(e.message));
}
dialog.addEventListener('close',()=>{generation++;content.replaceChildren();notify('');});
document.getElementById('ops-close').addEventListener('click',()=>dialog.close());
window.addEventListener('deposit:auth-required',()=>dialog.close());
