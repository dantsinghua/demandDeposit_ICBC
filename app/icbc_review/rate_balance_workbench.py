"""Balance snapshots, daily/quarterly checks and auditable annotations on the existing operations store."""
import base64
from collections import defaultdict
from contextlib import contextmanager
from datetime import date,datetime,timedelta
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import unicodedata
import uuid

from .rate_balance_compute import LOCAL,account_index,currency_key,daily_rows,fingerprint,iso,known_by,ledger_asof,number_equal,quarter_rows
from .rate_domain import bank_key
from .rate_operations import fetch,save,objects
from .rate_operations_files import BranchNames
from .rate_quarter_history import period as old_period
from .rate_workbench_import import WorkbenchError,tabular_xlsx
from .rate_workbench_ledger import deliver

QFIELDS=('department','productCode','account','openingBank','rate','effectiveDate','bank')
NOTE_FIELDS=('department','rate','effectiveDate')
IDENTITY_FIELDS=('productCode','bank','account','openingBank')
QHEADERS=('部门','产品代码','账号','开户行','利率%','生效时间','存款行','是否更新')
FILTERS=('department','productCode','investmentName','bank','holder','account','openingBank','rate',
         'effectiveDate','maintenanceDay','status','currency','balanceRate','zero','issue')
RULE='balance-daily-quarter-20261201.1'
TARGET_TYPES={'同业存款','活期存款','同业活期存款','活期同业存款','同业存款(活期)','同业存款-活期'}


def target_type(value):
    return ''.join(unicodedata.normalize('NFKC',str(value or '')).split()) in TARGET_TYPES


def zero_amount(value):
    try:
        amount=Decimal(str(value).strip().replace(',',''))
        return amount.is_finite() and amount==0
    except ArithmeticError:
        return False


def error(msg,status=422,code='INVALID_FIELD',details=None):
    raise WorkbenchError(status,code,msg,details or [])


def natural(day):
    try:
        if not isinstance(day,str):raise ValueError()
        return date.fromisoformat(iso(day)).isoformat()
    except ValueError:error('请输入有效的自然日',422,'INVALID_DATE')


def period_for(day):
    d=date.fromisoformat(natural(day))
    q=(d.month-1)//3+1;y=d.year
    if d.month%3==0 and d.day>20:
        q+=1
        if q==5:q=1;y+=1
    start,end=old_period(y,q)
    return dict(year=y,quarter=q,start=iso(start),settlement=iso(end),asOf=d.isoformat(),preview=d.isoformat()<iso(end))


def maybe(con,kind,ident):
    row=con.execute('SELECT value FROM objects WHERE kind=? AND id=?',(kind,ident)).fetchone()
    return json.loads(row[0]) if row else None


def nstamp(value):
    if isinstance(value,str):
        value=datetime.fromisoformat(value.replace('Z','+00:00'))
    elif isinstance(value,(float,int)):
        value=datetime.fromtimestamp(value,LOCAL)
    if not isinstance(value,datetime) or value.tzinfo is None:raise RuntimeError('业务时钟须有时区')
    return value.astimezone(LOCAL)


def small_text(v,label,cap=500):
    if not isinstance(v,str) or not v.strip() or len(v)>cap or any(ord(c)<32 for c in v):error(label+'无效')
    return v.strip()


def note_time(note):
    try:return nstamp(note.get('at'))
    except (ValueError,TypeError,RuntimeError,OverflowError,OSError):return datetime.min.replace(tzinfo=LOCAL)


class BalanceWorkbench:
    def __init__(self,store,operations,*,clock=None):
        self.store=store
        self.operations=operations
        self.ws=store.workspace
        self.clock=clock or operations.clock
        self._old_snapshot_types={}
        with operations.store.connection() as src:
            self.names=BranchNames(operations.store._matcher(src))

    def _time(self):
        return nstamp(self.clock()).isoformat()

    def _canon(self,name):
        if not isinstance(name,str) or not name.strip():return ''
        normalized=self.names.resolve(name)
        if normalized:return normalized
        v=bank_key(name)
        # Exact qualified branches in a signed original are usable, including regional branches.
        if ('银行' in v or '信用社' in v) and v.endswith(('分行','营业部')) and len(v)<=100:return v
        return ''

    @contextmanager
    def _snapshot(self,write=True):
        # Fix a workbench snapshot whose prior events have reached operations.sqlite3.
        for _ in range(3):
            deliver(self.store,self.operations)
            with self.store.connection() as wb:
                if wb.execute('SELECT 1 FROM wb_posting_events WHERE workspace_id=? AND delivered=0 LIMIT 1',(self.ws,)).fetchone():
                    continue
                with self.operations.connection(write) as op:
                    yield wb,op
                return
        error('成功登记仍在同步，请稍后重新核对',503,'POSTING_PENDING')

    def _idempotent(self,con,action,key,body,fn):
        key=small_text(key,'请求标识',200)
        ident=fingerprint([self.ws,action,key])
        prior=maybe(con,'balance-v2-requests',ident)
        if prior and action=='import-balance':
            # A retry after midnight belongs to the original upload, including pre-upgrade requests.
            body=[prior['result']['day'],*body[1:]]
        digest=fingerprint(body)
        if prior:
            if prior['digest']!=digest:error('请求标识已用于不同内容',409,'IDEMPOTENCY_CONFLICT')
            return prior['result']
        val=fn()
        save(con,'balance-v2-requests',dict(id=ident,digest=digest,result=val))
        return val

    def _original(self,con,raw,sha):
        if not con.execute("SELECT 1 FROM objects WHERE kind='balance-v2-original' AND id=?",(sha,)).fetchone():
            save(con,'balance-v2-original',dict(id=sha,content=base64.b64encode(raw).decode('ascii')))

    def _snapshot_record(self,con,day,latest=False):
        sql='SELECT id FROM balances WHERE day<=? ORDER BY day DESC LIMIT 1' if latest else 'SELECT id FROM balances WHERE day=?'
        row=con.execute(sql,(day.replace('-',''),)).fetchone()
        return fetch(con,'balance-imports',row[0]) if row else None

    def _date_list(self,wb,op,asof):
        dates={iso(r[0]) for r in op.execute('SELECT day FROM balances')}
        dates.update(iso(r[0]) for r in wb.execute('SELECT DISTINCT business_day FROM wb_transaction_batches WHERE workspace_id=?',(self.ws,)))
        for row in wb.execute("SELECT DISTINCT e.received_at FROM wb_source_evidence e LEFT JOIN wb_discarded_sources d "
                              "ON d.source_id=e.source_id WHERE e.workspace_id=? AND d.source_id IS NULL AND e.received_at IS NOT NULL",(self.ws,)):
            try:dates.add(nstamp(row[0]).date().isoformat())
            except (TypeError,ValueError,RuntimeError):continue
        return sorted(x for x in dates if x and x<=asof)

    def import_balance(self,filename,data,*,received_at,actor,key):
        from .rate_balance_inputs import parse_balance
        received=nstamp(received_at)
        day=received.date().isoformat()
        filename=small_text(Path(filename).name,'文件名',250)
        sha=hashlib.sha256(data).hexdigest()
        # Validate the complete input before a snapshot pointer can be replaced.
        parsed=parse_balance(data,filename)
        if not parsed:error('没有可采用的余额源行')
        with self.operations.connection(True) as op:
            def write():
                prior=self._snapshot_record(op,day)
                ident=uuid.uuid4().hex;items=[]
                for r in parsed:
                    name=r['investmentName'];explicit_bank=r.get('bankRaw') or ''
                    if explicit_bank:
                        bk=self._canon(explicit_bank)
                    else:
                        mapped=maybe(op,'balance-v2-bank-name',fingerprint([self.ws,bank_key(name)]))
                        bk=mapped['bank'] if mapped else self._canon(name)
                    typ=r.get('investmentType') or '';amt=r['amount']
                    state=('zero' if zero_amount(amt) else 'positive') if target_type(typ) else 'out_of_scope'
                    items.append(dict(status=state,issues=[],sheet=r['sheet'],source_row=r['sourceRow'],product_code=r['productCode'],
                                      department=r.get('department',''),investment_name=name,investment_type=typ,branch=bk,
                                      source_bank=explicit_bank,source_account=r.get('account',''),
                                      currency=r['currency'],amount=amt,rate=r.get('balanceRate',''),accrued_interest=r.get('accruedInterest','')))
                stamp=self._time();version=int(prior.get('sequence',0))+1 if prior else 1
                self._original(op,data,sha)
                obj=dict(id=ident,filename=filename,sha256=sha,workspace=self.ws,generation=RULE,business_date=day.replace('-',''),
                         created_at=received.isoformat(),committed_at=stamp,confirmed_by=actor,status='committed',version=2,sequence=version,
                         previous_id=prior['id'] if prior else None,counts=dict(total=len(items)),items=items)
                save(op,'balance-imports',obj)
                op.execute('INSERT INTO balances VALUES (?,?) ON CONFLICT(day) DO UPDATE SET id=excluded.id',(obj['business_date'],ident))
                return dict(id=ident,version=version,sequence=version,day=day,filename=filename,rowCount=len(items))
            return self._idempotent(op,'import-balance',key,[day,filename,sha],write)

    def _old_types(self,op,snapshot):
        # The first release filled a missing type with 同业存款. Recover the real value
        # from its immutable uploaded file rather than granting scope to that default.
        if snapshot.get('generation')!='balance-daily-quarter-20261127.1':return {}
        sha=snapshot.get('sha256')
        if not sha:return {}
        cached=self._old_snapshot_types.get(sha)
        if cached is not None:return cached
        original=maybe(op,'balance-v2-original',sha)
        recovered={}
        if original:
            from .rate_balance_inputs import parse_balance
            raw=base64.b64decode(original['content'],validate=True)
            if hashlib.sha256(raw).hexdigest()!=sha:error('历史余额原件摘要不符，请重新核实',409,'SOURCE_INTEGRITY')
            for row in parse_balance(raw,snapshot['filename']):
                recovered[(row['sheet'],row['sourceRow'])]=row.get('investmentType') or ''
        self._old_snapshot_types={**dict(list(self._old_snapshot_types.items())[-3:]),sha:recovered}
        return recovered

    def _balance_rows(self,op,snapshot):
        if not snapshot:return [],{}
        rows=[];offices=defaultdict(set)
        recovered=self._old_types(op,snapshot)
        for seq,r in enumerate(snapshot.get('items',[]),1):
            raw=r.get('raw') or {};product=r.get('product_code','');dept=(r.get('department') or '').strip()
            if dept and product:offices[product].add(dept)
            name=r.get('investment_name') or raw.get('投资品名称') or r.get('branch','')
            row_no=r.get('source_row') or seq;sheet=r.get('sheet','')
            if '投资品类型' in raw or '投资品种类型' in raw:
                typ=raw.get('投资品类型',raw.get('投资品种类型')) or ''
            else:
                typ=recovered.get((sheet,row_no),r.get('investment_type','')) or ''
                if snapshot.get('generation')=='balance-daily-quarter-20261127.1' and (sheet,row_no) not in recovered and typ=='同业存款':
                    typ=''  # Ambiguous first-release default with no original type evidence.
            amt=r.get('amount')
            is_zero=zero_amount(amt);eligible=target_type(typ)
            if not eligible and not is_zero:continue
            source_issue=''
            if not eligible:source_issue='非目标存款类型，保留零余额源行，不作账户维护依据' if str(typ).strip() else '投资品类型不明，保留零余额源行，不作账户维护依据'
            elif r.get('status')=='error' and any(k!='BRANCH_REQUIRED' for k in r.get('issues',())):source_issue='余额源行有错误'
            ident=fingerprint([self.ws,snapshot['id'],sheet,row_no,seq])
            fix=maybe(op,'balance-v2-row-bank',ident)
            shared=maybe(op,'balance-v2-snapshot-bank-name',fingerprint([self.ws,snapshot['id'],bank_key(name)]))
            if shared and (not fix or shared.get('sequence',0)>fix.get('sequence',0)):fix=shared
            if r.get('source_bank'):
                bank=self._canon(r['source_bank'])
                fix=None
            else:bank=fix['bank'] if fix else self._canon(r.get('branch') or name)
            rows.append(dict(id=ident,version=fix['version'] if fix else 1,productCode=product,investmentName=name,
                             department=dept,rawDepartment=dept,bank=bank,bankCorrection=fix,sourceAccount=r.get('source_account',''),
                             sheet=sheet,sourceRow=row_no,currency=currency_key(r.get('currency')),amount=amt,zero=is_zero,investmentType=typ,
                             balanceRate=r.get('rate',''),accruedInterest=r.get('accrued_interest',raw.get('应计利息余额(元)','')),
                             scopeEligible=eligible,sourceIssue=source_issue))
        depts={p:(next(iter(office)),'') if len(office)==1 else ('','同一产品代码对应多个处室') for p,office in offices.items()}
        for row in rows:
            dept,issue=depts.get(row['productCode'],('','余额快照未提供该产品处室'))
            row.update(department=dept,departmentIssue=issue)
        return rows,depts

    def _history_records(self,op,period,*,for_write=False):
        current={}
        heads={}
        today=nstamp(self.clock()).date().isoformat()
        for (raw,) in op.execute("SELECT value FROM objects WHERE kind='history-imports' AND json_extract(value,'$.status')='committed' "
                                 "AND json_extract(value,'$.year')=? AND json_extract(value,'$.quarter')=? ORDER BY rowid",
                                 (period['year'],period['quarter'])):
            rec=json.loads(raw)
            if rec.get('workspace',self.ws)!=self.ws:continue
            cutoff=iso(rec.get('cutoff_date'))
            if cutoff>period['asOf']:continue
            if cutoff not in heads:
                heads[cutoff]=maybe(op,'balance-v2-history-head',self._history_head_key(period,cutoff))
            head=heads[cutoff]
            is_head=bool(head and head['importId']==rec['id'])
            if for_write and head and not is_head:continue
            committed=None
            for stamp in (rec.get('committed_at'),head.get('at') if is_head else None):
                if stamp is None:continue
                try:
                    committed=nstamp(stamp)
                    break
                except (ValueError,TypeError,RuntimeError,OverflowError,OSError):
                    continue
            # A preview creation time cannot prove that the file was confirmed
            # by a historical date. A committed legacy row is known today.
            if not for_write:
                if committed is None and period['asOf']!=today:continue
                if committed is not None and committed.date().isoformat()>period['asOf']:continue
            rank=(is_head,committed or datetime.min.replace(tzinfo=LOCAL),rec.get('sequence',0))
            if cutoff not in current or rank>=current[cutoff][0]:
                current[cutoff]=(rank,rec)
        return [current[k][1] for k in sorted(current)]

    def _history_head_key(self,period,day):
        return fingerprint([self.ws,period['year'],period['quarter'],day])

    def _history_head(self,op,period,day):
        return next((r for r in self._history_records(op,period,for_write=True) if iso(r['cutoff_date'])==day),None)

    def _advance_history(self,op,period,day,obj):
        save(op,'balance-v2-history-head',dict(id=self._history_head_key(period,day),workspace=self.ws,
             year=period['year'],quarter=period['quarter'],cutoffDate=day,importId=obj['id'],sequence=obj['sequence'],
             previousId=obj.get('previous_id'),at=obj['committed_at']))

    def _history(self,wb,op,day,asof,filename,data):
        from .rate_balance_inputs import parse_history
        day=natural(day);asof=natural(asof or day);period=period_for(asof)
        if not period['start']<=day<=min(period['asOf'],period['settlement']) or day not in self._date_list(wb,op,asof):
            error('截止日须为所选季度内已有导入资料且不晚于核对日的日期')
        rows=parse_history(data,filename)
        if not rows:error('历史文件没有有效行')
        accts=account_index(wb,self.ws,asof,nstamp(self.clock()).date().isoformat(),day,self._canon)
        by_num=defaultdict(list)
        for key,a in accts.items():by_num[key[2]].append((key,a))
        prior=self._history_records(op,period,for_write=True);seen={}
        for record in prior:
            for old in record.get('items',[]):
                sc=old.get('scope',{})
                if old.get('status') in ('ready','duplicate'):
                    seen[(sc.get('product_code'),self._canon(sc.get('branch') or sc.get('institution','')),sc.get('account'),iso(old.get('effective_date')))]=old.get('rate')
        items=[];invalid=conflicts=duplicates=0
        for r in rows:
            candidates=by_num.get(r['account'],[]);scope={};state='ready';reason=''
            if not period['start']<=r['effectiveDate']<=day:
                state,reason='invalid','生效日不在所选季度至补录截止日内'
            elif len(candidates)!=1:
                state,reason='invalid','账号未能唯一定位至产品及具体存款行'
            else:
                (p,b,n),a=candidates[0];sig=(p,b,n,r['effectiveDate'])
                scope=dict(id=fingerprint([p,b,n]),product_code=p,bank_id=bank_key(b),branch=b,institution=b,
                           account=n,holder=a['holder'],opening_bank=a['openingBank'],currency='')
                if r.get('conflict') or (sig in seen and Decimal(seen[sig])!=Decimal(r['rate'])):
                    state,reason='conflict','同一账户同一生效日存在不同利率'
                elif sig in seen or r.get('duplicate'):state='duplicate'
                seen[sig]=r['rate']
            invalid+=state=='invalid';conflicts+=state=='conflict';duplicates+=state=='duplicate'
            items.append(dict(sheet=r.get('sheet',''),source_row=r['sourceRow'],party_type=r.get('relatedPartyType',''),account=r['account'],
                              effective_date=r['effectiveDate'].replace('-',''),rate=r['rate'],scope=scope,status=state,issues=[reason] if reason else []))
        return period,items,dict(invalid=invalid,conflicts=conflicts,duplicates=duplicates)

    def _history_save(self,wb,op,day,asof,filename,data,actor,confirmed):
        period,items,counts=self._history(wb,op,day,asof,filename,data)
        sha=hashlib.sha256(data).hexdigest()
        if confirmed and (counts['invalid'] or counts['conflicts']):
            details=[dict(row=i['source_row'],field='历史复核',reason=i['issues'][0]) for i in items if i['issues']]
            error('历史补录未采用，请核对错误或冲突行',409 if counts['conflicts'] else 422,'HISTORY_CONFLICT' if counts['conflicts'] else 'HISTORY_INVALID',details)
        prior=self._history_head(op,period,day)
        if prior and prior.get('sha256')==sha:
            return dict(id=prior['id'],version=prior['version'],sequence=prior.get('sequence',1),rowCount=len(prior['items']),
                        status='committed',duplicates=prior.get('duplicates',0),unchanged=True)
        ident=uuid.uuid4().hex;now=self._time()
        # Legacy original download uses the existing four-column history namespace.
        if not maybe(op,'history-original',sha):save(op,'history-original',dict(id=sha,file_base64=base64.b64encode(data).decode('ascii')))
        obj=dict(id=ident,workspace=self.ws,year=period['year'],quarter=period['quarter'],cutoff_date=day.replace('-',''),
                 start_date=period['start'].replace('-',''),settlement_date=period['settlement'].replace('-',''),asOf=asof,
                 filename=filename,sha256=sha,status='committed' if confirmed else 'preview',version=2 if confirmed else 1,
                 created_at=now,committed_at=now if confirmed else None,confirmed_by=actor if confirmed else None,
                 previous_id=prior['id'] if prior else None,sequence=int((prior or {}).get('sequence',1 if prior else 0))+1,
                 total=len(items),items=items,**counts)
        save(op,'history-imports',obj)
        if confirmed:self._advance_history(op,period,day,obj)
        return dict(id=ident,version=obj['version'],sequence=obj['sequence'],status=obj['status'],rowCount=len(items),**counts)

    def import_history(self,day,filename,data,*,actor,key,confirmed=True,as_of=None):
        day=natural(day);asof=natural(as_of or day);filename=small_text(Path(filename).name,'文件名',250)
        if confirmed is not True:error('提交历史补录须明确确认')
        sha=hashlib.sha256(data).hexdigest()
        with self._snapshot() as (wb,op):
            return self._idempotent(op,'import-history',key,[day,asof,filename,sha],
                    lambda:self._history_save(wb,op,day,asof,filename,data,actor,True))

    def preview_history(self,day,filename,data,*,actor,key,as_of=None):
        day=natural(day);asof=natural(as_of or day);sha=hashlib.sha256(data).hexdigest()
        with self._snapshot() as (wb,op):
            return self._idempotent(op,'preview-history',key,[day,asof,filename,sha],
                    lambda:self._history_save(wb,op,day,asof,filename,data,actor,False))

    def commit_history(self,ident,version,*,actor,key):
        with self._snapshot() as (wb,op):
            def write():
                current=maybe(op,'history-imports',ident)
                if not current or current.get('workspace',self.ws)!=self.ws:error('历史预览不存在',404,'NOT_FOUND')
                if current['status']=='committed':return dict(id=ident,status='committed',version=current['version'])
                if current['version']!=version:error('历史预览版本已变化',409,'STALE_VERSION')
                raw=base64.b64decode(fetch(op,'history-original',current['sha256'])['file_base64'],validate=True)
                day=iso(current['cutoff_date']);asof=current.get('asOf') or day
                period,items,counts=self._history(wb,op,day,asof,current['filename'],raw)
                if counts['invalid'] or counts['conflicts']:error('历史归属或利率已变化，请重新预览',409,'HISTORY_CONFLICT')
                prior=self._history_head(op,period,day)
                if current.get('previous_id')!=(prior['id'] if prior else None):
                    error('同截止日历史批次已由其他操作替换，请重新预览',409,'STALE_VERSION')
                if [x['scope'] for x in items]!=[x['scope'] for x in current['items']]:error('历史账户归属已变化，请重新预览',409,'HISTORY_CONFLICT')
                current.update(status='committed',version=2,committed_at=self._time(),confirmed_by=actor,items=items,**counts)
                current['sequence']=int((prior or {}).get('sequence',1 if prior else 0))+1
                save(op,'history-imports',current)
                self._advance_history(op,period,day,current)
                return dict(id=ident,status='committed',version=2,sequence=current['sequence'],rowCount=len(items),**counts)
            return self._idempotent(op,'commit-history',key,[ident,version],write)

    def _overlays(self,wb,op,accounts,asof):
        holds=defaultdict(list)
        for aid,kind,reference in wb.execute('SELECT account_id,reason,reference FROM wb_projection_holds WHERE workspace_id=?',(self.ws,)):
            holds[aid].append((kind,reference))
        for key,a in accounts.items():
            s=a.get('slot')
            if not s:continue
            for kind,reference in holds.get(s['account']['account_id'],[]):
                if kind=='account-override':continue  # An operational note cannot replace the letter rate.
                record=maybe(op,kind,reference)
                if not record:
                    a['issue']='运营主档覆盖来源缺失';continue
                if kind=='mapping':
                    # A published lookup only fills a missing product code in the legacy projection.
                    if record.get('product_code') and a['productCode']!=record['product_code'] and record.get('holder')==a['holder']:
                        a['issue']='产品对照与原函的归属待核'
                elif kind in ('master-bank','master-account'):
                    job=maybe(op,'master-jobs',record.get('job_id',''))
                    if job and job.get('applied_at') and not known_by(job['applied_at'],asof):continue
                    if record.get('status')=='retired':
                        a['issue']='运营主档已停用，须核对历史有效性';continue
                    if kind=='master-bank':
                        if record.get('institution') and self._canon(record['institution'])!=key[1]:
                            a['issue']='存款行主档与原函身份不一致'
                    else:
                        f=record.get('fields') or {}
                        if f.get('currency'):a['currency']=currency_key(f['currency'])
                        changed=any(f.get(k) and f[k]!=val for k,val in (('account',key[2]),('product_code',key[0]),
                                          ('holder',a['holder']),('opening_bank',a['openingBank'])))
                        if changed:a['issue']='运营主档与原函的账户身份待核'

    @staticmethod
    def _compatible_note(heads,item_id,aliases):
        notes=[heads[i] for i in (item_id,*aliases) if i in heads]
        if not notes:return None
        if item_id in heads and heads[item_id].get('identityVersion')==2:return heads[item_id]
        newest=max(notes,key=lambda n:(note_time(n),n['revision']))
        if any(n['fields']!=newest['fields'] for n in notes):
            return dict(newest,fields={},issue='同币种的历史标注不一致，保留原记录，请重新核对')
        fields=newest['fields']
        if any(k in fields and fields[k]!=newest.get('computed',{}).get(k) for k in IDENTITY_FIELDS):
            return dict(newest,fields={},issue='历史标注曾改动账户身份，已保留原记录，请重新核对')
        return dict(newest,fields={k:v for k,v in fields.items() if k in NOTE_FIELDS})

    def _quarter_note_index(self,op,period,rows):
        # Notes are deliberately current for the entire settlement quarter.
        # Scope, receipts and rates continue to be evaluated as of the view day.
        sql="""SELECT value FROM objects WHERE kind=? AND json_extract(value,'$.settlement')=?
               AND json_extract(value,'$.workspace')=? ORDER BY rowid"""
        args=(period['settlement'],self.ws)
        heads={}
        note_scopes=defaultdict(list)
        def scope(row):
            return (row.get('productCode'),row.get('bank'),row.get('account'))
        for (raw,) in op.execute(sql,('balance-v2-quarter-note',*args)):
            n=json.loads(raw)
            heads[n['itemId']]=n
            key=scope(n.get('computed') or {})
            if all(key):note_scopes[key].append(n)
        if not heads:return {}

        # A missing currency can join a known one only if there is a single
        # possible currency for this product, branch and exact account.
        bridging=set()
        for row in rows:
            key=scope(row)
            if key not in note_scopes or row.get('sourceOnly'):continue
            if not row['currency'] or fingerprint(['quarter',*key,'']) in heads:bridging.add(key)
        currencies=defaultdict(set)
        for row in rows:
            if row.get('currency') and scope(row) in bridging:currencies[scope(row)].add(row['currency'])
        if bridging:
            by_product_bank=defaultdict(list)
            for key in bridging:by_product_bank[key[:2]].append(key)
            start=period['start'].replace('-','');end=period['settlement'].replace('-','')
            snapshots=op.execute("""SELECT o.value FROM balances b JOIN objects o ON o.kind='balance-imports' AND o.id=b.id
                        WHERE b.day BETWEEN ? AND ? OR (b.day=(SELECT max(day) FROM balances WHERE day<?)
                            AND NOT EXISTS (SELECT 1 FROM balances WHERE day=?))""",(start,end,start,start))
            for (raw,) in snapshots:
                for b in self._balance_rows(op,json.loads(raw))[0]:
                    if not b.get('scopeEligible',True) or not b['currency']:continue
                    for key in by_product_bank.get((b['productCode'],b['bank']),()):
                        if not b.get('sourceAccount') or b['sourceAccount']==key[2]:
                            currencies[key].add(b['currency'])
            frozen_currencies={}
            for key in bridging:
                for n in note_scopes[key]:
                    if n.get('currency'):currencies[key].add(currency_key(n['currency']))
                    elif 'currency' not in n and n.get('runId'):
                        run_id=n['runId']
                        if run_id not in frozen_currencies:
                            run=maybe(op,'balance-v2-run',run_id) or {}
                            rows_by_id={}
                            for chunk in range(0,run.get('rowCount',0),500):
                                page=maybe(op,'balance-v2-run-rows',run_id+':'+str(chunk//500)) or {}
                                rows_by_id.update((r['id'],(scope(r),r.get('currency',''))) for r in page.get('items',[]))
                            frozen_currencies[run_id]=rows_by_id
                        original=frozen_currencies[run_id].get(n['itemId'])
                        if original and original[0]==key and original[1]:
                            currencies[key].add(currency_key(original[1]))
                possible={fingerprint(['quarter',*key,cur]) for cur in ('',*currencies[key])}
                if 'CNY' in currencies[key]:possible.add(fingerprint(['quarter',*key,'人民币']))
                # An old note can refer to a currency on a replaced snapshot.
                # A candidate we cannot identify prevents a cross-currency join.
                if any(n['itemId'] not in possible for n in note_scopes[key]):
                    currencies[key].add(None)

        # A later rate edit must not reassert a department the operator never
        # changed. Reconstruct the changed fields of pre-upgrade audit images.
        previous={};order={};field_order={}
        if any(len(note_scopes[key])>1 and len(currencies[key])==1 for key in bridging):
            for i,(raw,) in enumerate(op.execute(sql,('balance-v2-note-audit',*args)),1):
                n=json.loads(raw);item=n['itemId'];fields=n['fields']
                if item not in heads:continue
                changed=n.get('changedFields')
                if changed is None:changed=[k for k,v in fields.items() if previous.get(item,{}).get(k)!=v]
                mark=(note_time(n),i)
                for k in changed:field_order[item,k]=mark
                order[n['revision']]=mark
                previous[item]=fields
        output={}
        for row in rows:
            ident=row['id'];key=scope(row)
            exact=self._compatible_note(heads,ident,row.pop('_legacyNoteIds',()))
            notes=[exact] if exact else []
            if key in bridging and len(currencies[key])==1 and None not in currencies[key]:
                cur=next(iter(currencies[key])) if not row['currency'] else ''
                other=fingerprint(['quarter',*key,cur])
                aliases=(fingerprint(['quarter',*key,'人民币']),) if cur=='CNY' else ()
                if other!=ident:
                    match=self._compatible_note(heads,other,aliases)
                    if match and not match.get('issue'):notes.append(match)
            if not notes:continue
            if len(notes)==1 or (exact and exact.get('issue')):
                output[ident]=notes[0]
                continue
            def newest(candidates,field=None):
                # All modern writes have append-only audit rows, including
                # two operator saves within one business-clock timestamp.
                ranked=[]
                for n in candidates:
                    rank=order.get(n['revision'],(note_time(n),0))
                    if field:
                        origin=(n.get('fieldRevisions') or {}).get(field)
                        rank=order.get(origin,field_order.get((n['itemId'],field),(note_time(n),0)))
                    ranked.append((rank,n))
                indexed=all(mark[1] for mark,_ in ranked)
                return max(ranked,key=lambda entry:entry[0][1] if indexed else entry[0])[1]
            merged={k:newest([n for n in notes if k in n['fields']],k)['fields'][k]
                    for k in NOTE_FIELDS if any(k in n['fields'] for n in notes)}
            output[ident]=dict(newest(notes),fields=merged)
        return output

    @staticmethod
    def _apply_note(row,note):
        row.update(note['fields'])
        if note.get('issue'):
            row['issue']='；'.join(filter(None,(row['issue'],note['issue'])))
            return
        computed=row['computed']
        changed_rate=row['rate']!=computed['rate'] and not number_equal(row['rate'],computed['rate'])
        if changed_rate or row['effectiveDate']!=computed['effectiveDate']:
            row.update(status='待核',receiptId='',highlight=False,maintenanceDay='',letterId='',sourceId='',
                       letterVersion=None,segmentId='')
            row['issue']='；'.join(filter(None,(row['issue'],'标注的利率或生效时间与计算结果不同，缺少对应维护凭证')))

    def _view(self,wb,op,day,tab):
        today=nstamp(self.clock()).date().isoformat()
        if day and day>today:error('核对日不能晚于今日')
        snap=self._snapshot_record(op,day or today,latest=not day or tab=='quarter')
        if day is None:
            day=iso(snap['business_date']) if tab=='daily' and snap else today
        period=period_for(day)
        records,depts=self._balance_rows(op,snap)
        notices=[]
        if not snap:notices.append('核对日暂无已采用余额快照' if tab=='daily' else '余额来源不完整：截至所选日期暂无已采用快照')
        elif tab=='quarter' and iso(snap['business_date'])!=day:notices.append('本次采用 '+iso(snap['business_date'])+' 的最近余额快照')
        tar=period['settlement'] if tab=='quarter' else day
        # A later received letter can verify the rate applicable on an earlier balance day.
        evidence_day=today if tab=='daily' else day
        accts=account_index(wb,self.ws,evidence_day,today,tar,self._canon)
        self._overlays(wb,op,accts,day)
        ledger=ledger_asof(op,wb,self.ws,day,self._canon)
        history=self._history_records(op,period) if tab=='quarter' else []
        if tab=='daily':
            rows=daily_rows(records,accts,ledger,day)
        else:
            rows=quarter_rows(records,accts,ledger,history,period,depts)
            if period['preview']:notices.append('季度预览截至 '+day+'；按已知条款检查 '+tar+' 的适用利率')
            notes=self._quarter_note_index(op,period,rows)
            for row in rows:
                row.pop('_legacyNoteIds',None)
                note=notes.get(row['id'])
                row['computed']={k:row[k] for k in (*QFIELDS,'status','receiptId','maintenanceDay',
                                                      'sourceId','letterId','letterVersion','segmentId')}
                material=fingerprint([day,tar,(snap or {}).get('id'),row])
                row['annotation']=note
                if note:self._apply_note(row,note)
                row['version']=int(fingerprint([material,(note or {}).get('revision',''),(note or {}).get('fields',{})])[:13],16)+1
        if tab=='quarter' and day<today and any(r['issue'] and not r.get('receiptId') for r in rows):
            notices.append('历史依据不足的明细已标出，不以事后形成的成功凭证倒推')
        summary=None if not snap else dict(id=snap['id'],filename=snap['filename'],day=iso(snap['business_date']),
                                          version=snap.get('sequence',snap.get('version',1)))
        evidence=[(r['id'],r['version'],r['status'],r['issue'],r.get('sourceId'),r.get('letterVersion'),r.get('receiptId'),
                   r.get('rate'),r.get('effectiveDate'),r.get('scopeReceiptIds'),r.get('historyIds')) for r in rows]
        ident=fingerprint([self.ws,RULE,day,tab,summary,evidence])
        if not maybe(op,'balance-v2-run',ident):
            # Immutable snapshots allow a later inspection without recomputing history.
            for i in range(0,len(rows),500):
                save(op,'balance-v2-run-rows',dict(id=ident+':'+str(i//500),items=rows[i:i+500]))
            save(op,'balance-v2-run',dict(id=ident,workspace=self.ws,rule=RULE,day=day,tab=tab,period=period,snapshot=summary,
                                         rowCount=len(rows),created_at=self._time(),notices=notices))
        return rows,dict(day=day,tab=tab,runId=ident,snapshot=summary,period=period,notices=notices)

    @staticmethod
    def _stats(rows,tab):
        known={ (r['productCode'],r.get('computed',r).get('bank',r['bank']),r.get('computed',r).get('account',r['account']),r['currency'])
                for r in rows if r.get('computed',r).get('account',r['account'])}
        return dict(total=len(rows),maintained=sum(r['status']=='已维护' for r in rows),unmaintained=sum(r['status']=='未维护' for r in rows),
                    zero=sum(r.get('zero',False) for r in rows),updated=sum(r['status']=='已更新' for r in rows),
                    notUpdated=sum(r['status']=='未更新' for r in rows),pending=sum(r['status']=='待核' for r in rows),accounts=len(known))

    @staticmethod
    def _filter(rows,query):
        filters=query.get('filters') or {}
        if isinstance(filters,str):
            try:filters=json.loads(filters)
            except ValueError:error('筛选条件不是有效 JSON')
        if not isinstance(filters,dict) or not set(filters)<=set(FILTERS):error('筛选字段无效')
        prepared={}
        for k,v in filters.items():
            values=v if isinstance(v,list) else [v]
            if len(values)>500 or not all(isinstance(x,(str,bool,int,float)) for x in values):error('筛选值无效')
            if values:prepared[k]={str(x) for x in values}
        def display(r,k):
            if k=='zero':return '零余额' if r.get(k) else '非零余额'
            return str(r.get(k) if r.get(k) is not None else '')
        options={k:sorted({display(r,k) for r in rows}) for k in FILTERS}
        selected=[r for r in rows if all(display(r,k) in values for k,values in prepared.items())]
        return selected,options

    def state(self,day=None,tab='daily',query=None):
        day=natural(day) if day is not None else None
        query=query or {}
        if tab not in ('daily','quarter'):error('核对页签无效')
        try:page=int(query.get('page',1));size=int(query.get('pageSize',10))
        except (TypeError,ValueError):error('分页参数无效')
        if page<1 or size not in (10,20,50,100):error('分页参数无效')
        with self._snapshot() as (wb,op):
            rows,doc=self._view(wb,op,day,tab)
            selected,options=self._filter(rows,query);total=len(selected)
            page=min(page,max(1,(total+size-1)//size))
            histories=self._history_records(op,doc['period'])
            files=[dict(id=h['id'],filename=h['filename'],cutoffDate=iso(h['cutoff_date']),count=len(h.get('items',[])),
                        version=h['version'],sequence=h.get('sequence',1),previousId=h.get('previous_id'),status=h['status']) for h in histories]
            pending=wb.execute('SELECT 1 FROM wb_drafts WHERE workspace_id=? AND pending=1 LIMIT 1',(self.ws,)).fetchone() is not None
            doc.update(rows=selected[(page-1)*size:page*size],stats=self._stats(rows,tab),total=total,page=page,pageSize=size,
                       options=options,availableDates=self._date_list(wb,op,doc['day']),historyFiles=files,recognitionPending=pending)
            return doc

    def annotate(self,day,item_id,fields,reason,version,*,actor,key):
        day=natural(day);reason=small_text(reason,'修改依据',1000)
        if not isinstance(fields,dict) or not fields or not set(fields)<=set(NOTE_FIELDS):error('季度标注只允许修改部门、利率和生效时间')
        if any(not isinstance(v,str) or len(v)>500 or any(ord(ch)<32 for ch in v) for v in fields.values()):error('修改内容无效')
        fields={k:v.strip() for k,v in fields.items()}
        if fields.get('effectiveDate'):fields['effectiveDate']=natural(fields['effectiveDate'])
        if fields.get('rate'):
            from .rate_operations_files import percent
            try:
                fields['rate']=percent(fields['rate'])
                if Decimal(fields['rate'])<0:raise ValueError()
            except ValueError:error('年利率须为非负十进制百分数')
        with self._snapshot() as (wb,op):
            def write():
                rows,doc=self._view(wb,op,day,'quarter')
                row=next((r for r in rows if r['id']==item_id),None)
                if not row or type(version) is not int or row['version']!=version:error('季度明细已变化，请重新打开',409,'STALE_VERSION')
                if row.get('sourceOnly'):error('该行仅保留零余额来源，不能标注为已核定的范围账户')
                revision=uuid.uuid4().hex;settle=doc['period']['settlement']
                key_id=fingerprint([self.ws,settle,item_id])
                old_ids=[fingerprint(['quarter',row['productCode'],row['bank'],row['account'],'人民币'])] if row['currency']=='CNY' else []
                own_heads={}
                for ident in (item_id,*old_ids):
                    head=maybe(op,'balance-v2-quarter-note',fingerprint([self.ws,settle,ident]))
                    if head:own_heads[ident]=head
                own=self._compatible_note(own_heads,item_id,old_ids) or {}
                # Bridged fields remain owned by their original currency until
                # the operator actually edits them on this row.
                old_fields={k:v for k,v in own.get('fields',{}).items() if k in NOTE_FIELDS}
                field_revs=dict(own.get('fieldRevisions') or {})
                if own and own['itemId']!=item_id:
                    for k in old_fields:field_revs.setdefault(k,own['revision'])
                field_revs.update(dict.fromkeys(fields,revision))
                note=dict(id=key_id,workspace=self.ws,itemId=item_id,settlement=settle,revision=revision,identityVersion=2,
                          currency=row['currency'],changedFields=sorted(fields),fieldRevisions=field_revs,
                          reason=reason,actor=actor,at=self._time(),fields={**old_fields,**fields},
                          computed=row['computed'],runId=doc['runId'])
                save(op,'balance-v2-quarter-note',note);save(op,'balance-v2-note-audit',dict(note,id=revision))
                return dict(id=item_id,revision=revision)
            return self._idempotent(op,'quarter-note',key,[day,item_id,fields,reason,version],write)

    def export(self,day,query=None):
        day=natural(day)
        with self._snapshot() as (wb,op):
            rows,_=self._view(wb,op,day,'quarter')
            filtered,_=self._filter(rows,query or {})
            return tabular_xlsx(QHEADERS,(tuple(r.get(k,'') for k in (*QFIELDS,'status')) for r in filtered))
