"""Phase-two projections from a consistent workbench and operations read snapshot."""
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from decimal import Decimal
import hashlib
import json
import re

from .rate_domain import PUBLIC_ALIASES, bank_key, display_product_name
from .rate_workbench_compare import _read, _slots, _candidates, _current_revisions, _project_letter_terms, _known_rule

LOCAL=timezone(timedelta(hours=8))
CNY_NAMES=('人民币','CNY')


def currency_key(value):
    value=(value or '').strip()
    return 'CNY' if value in CNY_NAMES else value


def fingerprint(parts):
    return hashlib.sha256(json.dumps(parts,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def iso(value):
    value=str(value or '')
    return value[:4]+'-'+value[4:6]+'-'+value[6:] if len(value)==8 and value.isascii() and value.isdigit() else value


def known_by(stamp,day):
    if not isinstance(stamp,str) or not stamp:
        return False
    try:
        dt=datetime.fromisoformat(stamp.replace('Z','+00:00'))
        return dt.tzinfo is not None and dt.astimezone(LOCAL).date().isoformat()<=day
    except ValueError:
        return False


def number_equal(a,b):
    try:return Decimal(str(a))==Decimal(str(b))
    except ArithmeticError:return False


CHECK_OK='已维护'
CHECK_FAIL='未维护'
CHECK_REASON='当天台账未维护该产品户'


def compact_text(value):
    return ''.join(str(value or '').split())


_OPENING_ALIASES=tuple(sorted(
    ((bank_key(alias),bank_key(legal)) for alias,legal in PUBLIC_ALIASES.items()),
    key=lambda item:len(item[0]), reverse=True))


def normalize_opening_name(value):
    text=bank_key(value)
    if not text:return ''
    for alias,legal in _OPENING_ALIASES:
        if text.startswith(legal):
            break
        if text.startswith(alias):
            text=legal+text[len(alias):]
            break
    text=re.sub(r'(壮族自治区|回族自治区|维吾尔自治区|自治区|省|市)分行','',text)
    text=re.sub(r'分行(?=[\u3400-\u9fff]{1,20}支行)','',text)
    text=re.sub(r'(省|市)(?=[\u3400-\u9fff]{1,20}(?:支行|分行|营业部))','',text)
    return text


def opening_incomplete(left,right):
    a,b=normalize_opening_name(left),normalize_opening_name(right)
    if not a or not b:return False
    return a==b or a in b or b in a


def ledger_covers(ledger,department,product,opening):
    dept,code=compact_text(department),compact_text(product)
    if not dept or not code:return False
    for row in ledger:
        if compact_text(row.get('department'))!=dept:continue
        if compact_text(row.get('product_code'))!=code:continue
        if opening_incomplete(opening,row.get('opening_bank') or row.get('institution')):
            return True
    return False


def _ledger_opening(row):
    return row.get('opening_bank') or row.get('institution') or ''


def _missing_ledger_fields(row):
    missing=[]
    if not compact_text(row.get('department')):missing.append('部门')
    if not compact_text(row.get('product_code')):missing.append('产品代码')
    if not compact_text(_ledger_opening(row)):missing.append('开户行')
    return missing


def _same_ledger_product(row,department,product,opening,account=''):
    dept,code=compact_text(department),compact_text(product)
    row_dept=compact_text(row.get('department')) or compact_text(row.get('match_department'))
    row_code=compact_text(row.get('product_code')) or compact_text(row.get('match_product_code'))
    row_open=_ledger_opening(row) or row.get('match_opening') or ''
    row_account=compact_text(row.get('account'))
    check_account=compact_text(account)
    # 台账展示字段为空时，仍可按银行账号认定是同一户；部门、产品代码、开户行已经对不上时，不能只凭账号套用另一户。
    if row_code and code and row_code!=code:return False
    if row_dept and dept and row_dept!=dept:return False
    if compact_text(row_open) and opening and not opening_incomplete(opening,row_open):return False
    if row_account and check_account and row_account==check_account:return True
    hits=0
    if row_code and code and row_code==code:hits+=1
    if row_dept and dept and row_dept==dept:hits+=1
    if compact_text(row_open) and opening and opening_incomplete(opening,row_open):hits+=1
    return hits>0


def _missing_field_reason(department,product,opening,ledger,account=''):
    found=[]
    for row in ledger:
        missing=_missing_ledger_fields(row)
        if missing and _same_ledger_product(row,department,product,opening,account):
            found.append(missing)
    if not found:return ''
    missing=min(found,key=len)
    return '该产品户缺乏「'+'、'.join(missing)+'」要素'


def check_status(department,product,opening,ledger,letter_codes=None,account=''):
    code=compact_text(product)
    if letter_codes is not None and not (code and code in letter_codes):
        return CHECK_FAIL,CHECK_REASON
    if ledger_covers(ledger,department,product,opening):
        return CHECK_OK,''
    missing=_missing_field_reason(department,product,opening,ledger,account)
    if missing:return CHECK_FAIL,missing
    return CHECK_FAIL,CHECK_REASON


def history_view(con,ws,day,today):
    letters,accounts,segments,_,_=_read(con,ws,all_revisions=True)
    docs={v['letter_id']:v for v in letters}
    if day<today:
        # Undo later mutations in reverse order. Source-only or import-only audit entries never change letter values.
        for row in con.execute("SELECT action,before_json,after_json,at FROM wb_audits WHERE workspace_id=? AND "
                               "julianday(at)>=julianday(?) ORDER BY id DESC",(ws,day+'T00:00:00+08:00')):
            if known_by(row['at'],day):continue
            before=json.loads(row['before_json'] or 'null');after=json.loads(row['after_json'] or 'null')
            old=before if isinstance(before,dict) and all(k in before for k in ('letterId','sourceId','accounts','segments','bank')) else None
            new=after if isinstance(after,dict) and all(k in after for k in ('letterId','sourceId','accounts','segments','bank')) else None
            if not old and not new:continue
            lid=(old or new)['letterId']
            if not old:
                if row['action']=='create':
                    docs.pop(lid,None);accounts.pop(lid,None);segments.pop(lid,None)
                continue
            sid=old['sourceId']
            e=con.execute("SELECT s.filename,s.sha256,s.relative_path,s.rowid AS source_order,e.received_at FROM sources s "
                          "LEFT JOIN wb_source_evidence e ON s.source_id=e.source_id AND s.workspace_id=e.workspace_id "
                          "WHERE s.source_id=? AND s.workspace_id=?",(sid,ws)).fetchone()
            docs[lid]=dict(dict(e) if e else {'received_at':None},letter_id=lid,source_id=sid,bank=old['bank'],version=old['version'],
                           review_policy=old.get('reviewPolicy','MANUAL'),review_status=old.get('reviewStatus','PENDING'),
                           posting_eligible=old.get('postingStatus') in ('ELIGIBLE','PARTIAL'))
            aa=[]
            for a in old['accounts']:
                opening=con.execute("SELECT opening_bank FROM wb_account_origins WHERE source_id=? AND account_id=? AND "
                                    "product_name=? AND product_code=? AND bank_account=?",(sid,a['accountId'],a['productName'],a['productCode'],a['bankAccount'])).fetchone()
                aa.append(dict(account_id=a['accountId'],product_code=a['productCode'],product_name=a['productName'],payment_account=a.get('paymentAccount'),
                               bank_account=a['bankAccount'],opening_bank=a.get('openingBank') if a.get('openingBank') is not None else (opening[0] if opening else '')))
            ss=[]
            for s in old['segments']:
                rule=con.execute("SELECT condition_kind,verified_fallback FROM wb_trusted_rules WHERE source_id=? AND segment_id=?",(sid,s['segmentId'])).fetchone()
                # Historical ownership grants cannot be inferred from a later decision.
                credit=con.execute("SELECT 1 FROM wb_scope_credits WHERE source_id=? AND segment_id=?",(sid,s['segmentId'])).fetchone()
                kind=rule[0] if rule else ('unresolved' if credit else None)
                ss.append(dict(segment_id=s['segmentId'],effective_date=s['effectiveDate'],end_date_exclusive=s.get('endDateExclusive'),
                               annual_rate_pct=s['annualRatePct'],condition_kind=kind,verified_fallback=rule[1] if rule else 0))
            accounts[lid]=aa;segments[lid]=ss
    active=[l for l in docs.values() if known_by(l.get('received_at'),day)]
    _project_letter_terms(con,ws,active,accounts,segments,as_of=day)
    return _current_revisions(active,accounts,segments,con=con,workspace=ws),accounts,segments


def account_index(con,ws,asof,today,target,canon):
    letters,accounts,segments=history_view(con,ws,asof,today)
    letters=[dict(l,bank=canon(l['bank']) or l['bank']) for l in letters]
    grouped=defaultdict(dict)
    for l in letters:
        for a in accounts[l['letter_id']]:
            key=(a['product_code'],canon(l['bank']),a['bank_account'])
            if not all(key):continue
            entry=grouped[key]
            if not entry or (l['received_at'] or '')>entry['receivedAt']:
                entry.update(productCode=key[0],bank=key[1],account=key[2],holder=a['product_name'],
                             openingBank=a['opening_bank'] or '',currency='',receivedAt=l['received_at'] or '',slot=None)
    slots=_slots(letters,accounts,segments,include_review=True)
    choices=defaultdict(list)
    for number,rows in slots.items():
        available=_candidates([s for s in rows if s['has_origin']],target)
        for item in available.values():
            if target not in item['dates']:continue
            s=item['slot'];l=s['letter'];a=s['account']
            choices[(a['product_code'],canon(l['bank']),number)].append(s)
    for key,a in grouped.items():
        hits=choices.get(key,[])
        if len(hits)==1:
            s=hits[0]
            a.update(slot=s,holder=s['account']['product_name'],openingBank=s['account']['opening_bank'] or '')
        a['issue']='' if len(hits)==1 else ('有效利率段存在多个候选' if hits else '缺少可证实的有效函段')
    return dict(grouped)


def ledger_asof(con,wb,ws,asof,canon):
    # A workbench receipt written after our workbench snapshot cannot be mixed into this run.
    allowed={tuple(r) for r in wb.execute("SELECT batch_id,transaction_id FROM wb_posting_events WHERE workspace_id=? AND delivered=1",(ws,))}
    slots={}
    for source,batch,rowkey,slot,stamp,raw in con.execute("SELECT source,batch,row_key,slot,stamp,value FROM postings ORDER BY stamp,rowid"):
        if source=='workbench' and (batch,rowkey) not in allowed:continue
        if not known_by(stamp,asof):continue
        v=json.loads(raw)
        if iso(v.get('business_date'))>asof:continue
        v['bank']=canon(v.get('institution',''));v['recordedAt']=stamp
        slots[slot]=v
    index=defaultdict(list)
    for p in slots.values():
        index[p['product_code'],p['bank'],p['account']].append(p)
    return index


def interval_matches(p,slot,target):
    start=iso(p.get('effective_date'));covered=iso(p.get('coverage_start'));end=iso(p.get('end_date_exclusive'))
    if not start or not covered or not (max(start,covered)<=target and (not end or target<end)):return False
    if not number_equal(p.get('rate'),slot['rate']):return False
    source=p.get('source') or {}
    if source.get('source_kind')=='workbench':
        term=slot['segment']
        return (source.get('document_id')==slot['letter']['letter_id'] and source.get('segment_id') in (term['segment_id'],*term.get('equivalent_ids',()))
                and source.get('account_id')==slot['account']['account_id'] and iso(source.get('letter_start'))==slot['start']
                and (bool(slot['account'].get('opening_bank')) or bool(slot.get('manual') and source.get('manual_audit_id')))
                and bank_key(p.get('opening_bank',''))==bank_key(slot['account']['opening_bank']))
    return True


def pick_receipt(records,slot,target,daily):
    eligible=[p for p in records if iso(p.get('effective_date'))<=target and (not daily or iso(p['business_date'])==target)]
    if not daily:
        # A later certificate for a temporary agreement can have expired by
        # settlement. Only rank receipts that cover the effective agreement.
        eligible=[p for p in eligible if interval_matches(p,slot,target)]
    if not eligible:return None
    newest=max((iso(p['effective_date']),iso(p['business_date'])) for p in eligible)
    hits={p['id']:p for p in eligible if (iso(p['effective_date']),iso(p['business_date']))==newest
          and (not daily or interval_matches(p,slot,target))}
    return next(iter(hits.values())) if len(hits)==1 else None


def receipt_fields(row,a,records,target,daily):
    row.update(account=a['account'],holder=display_product_name(a['holder'],row['productCode']),openingBank=a['openingBank'])
    s=a.get('slot')
    if a.get('issue') or not s:
        row['issue']=a.get('issue') or '缺少有效函段'
        return
    row.update(rate=str(s['rate']),effectiveDate=s['start'],letterId=s['letter']['letter_id'],sourceId=s['letter']['source_id'],
               letterVersion=s['letter']['version'],segmentId=s['segment']['segment_id'],accountId=s['account']['account_id'])
    if s.get('manual') and s['letter'].get('manual_open_tasks'):
        row['issue']='原件仍有未分配的条款'
        return
    if s.get('basis_issue') or not _known_rule(s['segment']):
        row['issue']=s.get('basis_issue') or '利率适用条件待核'
        return
    receipt=pick_receipt(records,s,target,daily)
    if receipt:
        row.update(maintenanceDay=iso(receipt['business_date']),receiptId=receipt['id'])
    if not daily:
        row.update(highlight=bool(receipt),status='已更新' if receipt else '未更新')
        if receipt:row['effectiveDate']=iso(receipt['effective_date'])
    elif (s['letter'].get('review_policy')=='MANUAL' and s['letter'].get('review_status')!='VERIFIED'
          and not s['segment'].get('human_reviewed')):
        row['issue']='该函件尚待人工复核'
    elif row.get('balanceRate') not in ('',None):
        if number_equal(row['balanceRate'],s['rate']):
            row.update(highlight=True,status='已维护')
        else:
            row.update(rateMismatch=True,issue=f"余额表利率 {row['balanceRate']}% 与函载利率 {s['rate']}% 不一致")


def base_row(ident):
    return dict(id=ident,version=1,department='',productCode='',investmentName='',bank='',holder='',account='',openingBank='',rate='',
                effectiveDate='',maintenanceDay='',status='未维护',issue='',amount='',zero=False,highlight=False,balanceRate='',rateMismatch=False,
                sourceRow=None,currency='',receiptId='',letterId='',sourceId='',letterVersion=None,accountId='',segmentId='')


def balance_currencies(records):
    by_group=defaultdict(set)
    by_account=defaultdict(set)
    for r in records:
        if r.get('scopeEligible',True) and r['currency']:
            group=(r['productCode'],r['bank'])
            by_group[group].add(r['currency'])
            by_account[(*group,r.get('sourceAccount',''))].add(r['currency'])
    return by_group,by_account


def daily_rows(records,accounts,ledger,target):
    currencies,account_currencies=balance_currencies(records);idx=defaultdict(list)
    for key,a in accounts.items():idx[key[:2]].append(a)
    output=[]
    for item in records:
        r=base_row(item['id']);r.update(item)
        group=(r['productCode'],r['bank'])
        candidates=idx[group] if r['bank'] else []
        if item.get('sourceAccount'):
            r['account']=item['sourceAccount']
            candidates=[a for a in candidates if a['account']==r['account']]
        known=currencies[group] if not r['account'] else account_currencies[(*group,r['account'])] | account_currencies[(*group,'')]
        if r['currency']:candidates=[a for a in candidates if not a.get('currency') or a['currency']==r['currency']]
        if r.get('sourceIssue'):r['issue']=r['sourceIssue']
        elif not r['bank']:r['issue']='具体存款行待核'
        elif not candidates:r['issue']='利率函中未找到匹配账户'
        elif len(candidates)!=1:r['issue']='多个账户候选，尚无可归属的正确凭证'
        elif len(known)>1 and not candidates[0].get('currency'):r['issue']='同一组合存在多个币种，缺少账户币种依据'
        else:
            a=candidates[0]
            receipt_fields(r,a,ledger[(*group,a['account'])],target,True)
        missing_rate = r.get('balanceRate') in ('', None)
        has_letter_rate = r.get('rate') not in ('', None)
        different_rate = has_letter_rate and not missing_rate and not number_equal(r['rate'], r['balanceRate'])
        r['differentFields'] = ['balanceRate'] if missing_rate or different_rate else []
        if missing_rate:
            r['issue']='；'.join(filter(None,('缺少余额表利率',r['issue'])))
        if r.get('departmentIssue'):r['issue']='；'.join(filter(None,(r['issue'],r['departmentIssue'])))
        output.append(r)
    return output


def quarter_rows(records,accounts,ledger,history,period,depts):
    groups=defaultdict(lambda:{'sources':set(),'balances':[],'receipts':[],'history':[]})
    source_only=[]
    for r in records:
        if not r.get('scopeEligible',True):
            row=base_row(fingerprint(['quarter-source-only',r['id']]))
            row.update({k:r.get(k) for k in ('productCode','department','investmentName','bank','sheet','sourceRow','currency',
                                              'amount','zero','investmentType','accruedInterest','sourceAccount')})
            row.update(status='待核',issue=r['sourceIssue'],scopeEligible=False,sourceOnly=True,scopeSources=['balance-source-only'],
                       balanceSourceRows=[r['sourceRow']],scopeReceiptIds=[],historyIds=[])
            source_only.append(row)
            continue
        g=groups[r['productCode'],r['bank'] or '@'+r['investmentName']]
        g['sources'].add('balance');g['balances'].append(r)
    for (product,bank,number),lines in ledger.items():
        for p in lines:
            # ledger_asof already excludes receipts not yet known on the
            # selected day. The rate's effective date determines its quarter.
            if period['start']<=iso(p['effective_date'])<=period['settlement']:
                g=groups[product,bank];g['sources'].add('ledger');g['receipts'].append(p)
    for h in history:
        for line in h.get('items',[]):
            scope=line.get('scope') or {}
            if not scope or line.get('status') not in ('ready','duplicate'):continue
            g=groups[scope['product_code'],scope['branch']]
            g['sources'].add('history');g['history'].append((scope,h['id']))
    by_group=defaultdict(dict)
    for key,a in accounts.items():by_group[key[:2]][key[2]]=a
    results=[]
    for (product,bank),scope in sorted(groups.items()):
        members=dict(by_group.get((product,bank),{}))
        balances=scope['balances']
        for p in scope['receipts']:
            members.setdefault(p['account'],dict(account=p['account'],holder=p.get('holder',''),openingBank=p.get('opening_bank',''),slot=None,issue='历史账户缺少当期函件依据'))
        for h,_ in scope['history']:
            members.setdefault(h['account'],dict(account=h['account'],holder=h.get('holder',''),openingBank=h.get('opening_bank',''),slot=None,issue='补录账户缺少当期函件依据'))
        for b in balances:
            if b.get('sourceAccount'):
                members.setdefault(b['sourceAccount'],dict(account=b['sourceAccount'],holder='',openingBank='',slot=None,issue='余额账号没有相应有效函件依据'))
        available=defaultdict(list)
        for b in balances:available[b.get('sourceAccount','')].append(b)
        if not members:members['']=dict(account='',holder='',openingBank='',slot=None,issue='具体支行或账户归属待确定')
        for num,a in sorted(members.items()):
            matching=available['']+(available[num] if num else [])
            master_currency=a.get('currency')
            cc={b['currency'] for b in matching if b['currency'] and
                (not master_currency or b.get('sourceAccount') or b['currency']==master_currency)}
            if master_currency:cc.add(master_currency)
            period_lines=[p for p in scope['receipts'] if p['account']==num]
            history_ids=sorted({hid for h,hid in scope['history'] if h['account']==num})
            for cur in sorted(cc or {''}):
                row=base_row(fingerprint(['quarter',product,bank,num,cur]))
                if cur=='CNY':
                    row['_legacyNoteIds']=[fingerprint(['quarter',product,bank,num,c]) for c in CNY_NAMES if c!=cur]
                source_rows=[b['sourceRow'] for b in matching if not b['currency'] or b['currency']==cur]
                department,department_issue=depts.get(product,('','余额快照未提供该产品的处室'))
                row.update(productCode=product,bank=bank if not bank.startswith('@') else '',currency=cur,department=department,
                           scopeSources=sorted(scope['sources']),balanceSourceRows=source_rows,
                           scopeReceiptIds=sorted({p['id'] for p in period_lines}),
                           historyIds=history_ids,status='待核',account=num)
                if master_currency and cur!=master_currency:row['issue']='余额表币种与账户主档不一致'
                elif len(cc)>1 and not master_currency:row['issue']='同一组合存在多个币种，缺少账户币种依据'
                else:
                    receipt_fields(row,a,period_lines,period['settlement'],False)
                if department_issue:row['issue']='；'.join(filter(None,(row['issue'],department_issue)))
                results.append(row)
    return results+source_only
