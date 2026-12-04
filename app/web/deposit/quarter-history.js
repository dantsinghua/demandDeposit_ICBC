/* Historical files provide scope only. Explicit confirmation is required for each preview. */
export function addQuarterHistory(view, quarterField, ui) {
  const {el,button,request,filePayload,notify} = ui;
  const holder=el('details'), legend=el('summary','季中启用 · 历史成功记录补录');
  const form=el('div'), dateLabel=el('label','截至已导入日 '), cutoff=el('select');
  const fileLabel=el('label','选择四列 Excel '), file=el('input'), feedback=el('p'), preview=el('div');
  form.className='ops-form';file.type='file';file.accept='.xlsx,.xls';dateLabel.append(cutoff);fileLabel.append(file);
  const statusNames={ready:'待确认',duplicate:'重复凭证',invalid:'须修正',conflict:'与已确认记录冲突'};
  let epoch=0,current=null;
  function sel() {
    if(!quarterField.value)throw Error('请选择季度内月份');
    return {year:Number(quarterField.value.slice(0,4)),quarter:Math.ceil(Number(quarterField.value.slice(5))/3)};
  }
  function reset() {
    epoch++;current=null;preview.replaceChildren();feedback.textContent='';file.value='';
  }
  async function dates() {
    reset();
    cutoff.replaceChildren();
    const token=epoch,q=sel(),data=await request('ops/history-imports/dates?'+new URLSearchParams(q));
    if(token!==epoch || !holder.isConnected)return;
    for(const day of data.items.slice().reverse()){const o=el('option',day);o.value=day;cutoff.append(o)}
    if(!data.items.length)feedback.textContent='该季度尚无已导入资料日。导入业务资料后再选择截止日。';
  }
  quarterField.addEventListener('change',()=>{if(holder.open)dates().catch(e=>notify(e.message));else reset()});
  cutoff.addEventListener('change',reset);file.addEventListener('change',()=>{epoch++;current=null;preview.replaceChildren();feedback.textContent=''});
  async function show(row,page=1) {
    const token=++epoch;current=row;
    const details=await request('ops/history-imports/'+row.id+'/items?page='+page+'&page_size=50');
    if(token!==epoch || !holder.isConnected)return;
    feedback.textContent=row.filename+' · '+row.start_date+' 至 '+row.cutoff_date+' · '+(row.status==='committed'?'已确认':'待确认')
      +' · 总 '+row.total+' 行，重复 '+row.duplicates+'，无效 '+row.invalid+'，冲突 '+row.conflicts;
    const wrapper=el('div'),t=el('table'),header=t.createTHead().insertRow(),body=t.createTBody();
    wrapper.className='ops-grid';
    ['工作表/行','关联方类型','账号','原生效日','原利率(%)','核对结果'].forEach(n=>header.append(el('th',n)));
    for(const item of details.items){
      const tr=body.insertRow();
      [item.sheet+' / '+item.source_row,item.party_type,item.account,item.effective_date,item.rate,
       item.issues.length?item.issues.join('、'):(row.status==='committed'&&item.status==='ready'?'已确认':statusNames[item.status])]
        .forEach(val=>{tr.insertCell().textContent=val||'—'});
    }
    wrapper.append(t);preview.replaceChildren(wrapper);
    if(page>1)preview.append(button('上页历史行',()=>show(row,page-1)));
    if(page*50<details.total)preview.append(button('下页历史行',()=>show(row,page+1)));
    preview.append(el('p','原件 SHA-256　'+row.sha256+' · 导入 '+row.created_at+(row.committed_at?' · 确认 '+row.committed_at+' '+(row.confirmed_by||''):'')));
    preview.append(button('下载导入原件',async()=>{
      const source=await request('ops/history-imports/'+row.id+'/original',undefined,true);
      const url=URL.createObjectURL(source),link=el('a');link.href=url;link.download=row.filename;link.click();
      setTimeout(()=>URL.revokeObjectURL(url),30000);
    }));
    if(row.status==='preview'&&!row.invalid&&!row.conflicts){
      preview.append(button('确认历史记录已正确维护',async()=>{
        if(current?.id!==row.id||!window.confirm('确认这些历史记录已经正确维护，仅用来确定季度范围？'))return;
        const committed=await request('ops/history-imports/'+row.id+'/commit',{expected_version:row.version,confirmed:true});
        if(token!==epoch||!holder.isConnected)return;
        await show(committed);
        notify('已保存季中范围凭证，可重新生成季度清单。');
      }));
    }
  }
  async function history(page=1){
    const token=++epoch;current=null;
    const {year,quarter}=sel();
    const data=await request('ops/history-imports?'+new URLSearchParams({year,quarter,page,page_size:25}));
    if(token!==epoch||!holder.isConnected)return;
    preview.replaceChildren();feedback.textContent='本季度已导入文件 '+data.total+' 份';
    for(const row of data.items)preview.append(button(row.filename+' · '+row.created_at+' · '+(row.status==='committed'?'已确认':'待确认'),()=>show(row)));
    if(page>1)preview.append(button('上页文件',()=>history(page-1)));
    if(page*25<data.total)preview.append(button('下页文件',()=>history(page+1)));
  }
  form.append(dateLabel,fileLabel,button('预览历史文件',async()=>{
    if(!cutoff.value||!file.files.length)throw Error('请选择已导入资料日期和 Excel 文件');
    const token=++epoch,params={...sel(),cutoff_date:cutoff.value},data=await filePayload(file.files[0]);
    if(token!==epoch||!holder.isConnected)return;
    const row=await request('ops/history-imports/preview',{...params,...data});
    if(token===epoch&&holder.isConnected)await show(row);
  }),button('查询历史导入凭证',()=>history()));
  holder.append(legend,el('p','上传“关联方类型、账号、利率、生效时间”四列已核准记录。仅计入季度范围，原生效日保留；日常成功台账及结息日是否更新另依实际成功核对证据。'),form,feedback,preview);
  holder.addEventListener('toggle',()=>{if(holder.open)dates().catch(e=>notify(e.message));else reset()});
  view.toolbar.append(holder);
}
