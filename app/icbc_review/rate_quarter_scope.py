"""Combine quarterly membership separately from evidence of an up-to-date rate."""
from collections import defaultdict
from .rate_operations import applies, fingerprint


def fill_account(item, a, segments, records, day, quarter_start, currency_ambiguous=False):
    item.update(account=a['account'],opening_bank=a['opening_bank'],institution=a['institution'],
                holder=a['holder'],bank_id=a['bank_id'],account_id=a['id'],document_id=a['document_id'])
    for key in ('institution_display','institution_full','department_issue'):
        if a.get(key):
            item[key]=a[key]
    if currency_ambiguous:
        item['issues'].append('CURRENCY_AMBIGUOUS')
        return
    if a['issues'] or len(segments)!=1 or not segments[0]['rate'] or segments[0].get('conditional') or segments[0].get('issues'):
        item['issues'].extend(a['issues'] or ['EFFECTIVE_RATE_REQUIRES_REVIEW'])
        return
    s=segments[0]
    item.update(rate=s['rate'],effective_date=s['effective_date'],end_date_exclusive=s.get('end_date_exclusive'),
                document_id=s.get('document_id',a['document_id']))
    if item['balance_rate'] and item['balance_rate']!=s['rate']:
        item['issues'].append('BALANCE_RATE_MISMATCH')
    item['today_action']=any(v['business_date']==day for v in records)
    started=[v for v in records if v['effective_date']<=day]
    newest=max(((v['effective_date'],v['business_date']) for v in started),default=None)
    evidence=[v['id'] for v in started if (v['effective_date'],v['business_date'])==newest and applies(v,day)
              and v['coverage_start']<=day and v['rate']==s['rate'] and (not quarter_start or v['effective_date']>=quarter_start)]
    covered=bool(evidence)
    status=('updated' if covered else 'not_updated') if quarter_start else ('covered' if covered else 'uncovered')
    item.update(status=status,covered=covered,updated=covered,updated_label='是' if covered else '否',ledger_ids=evidence)


def identity(r):
    return (r['product_code'],r['bank_id'],r['account'])


def merge_quarter(rows,accounts,ledger,imports,day,start):
    buckets=defaultdict(list)
    accounts_by_identity=defaultdict(list)
    full_ledger=defaultdict(list)
    for a in accounts:
        accounts_by_identity[identity(a)].append(a)
    for line in ledger:
        if line['business_date']>day:
            continue
        key=identity(line)
        full_ledger[key].append(line)
        if start<=line['effective_date']<=day:
            buckets[(key,'')].append(('ledger',line,line['id']))
    for batch in imports:
        for line in batch['items']:
            scope=line['scope']
            key=identity(scope)
            ref=dict(import_id=batch['id'],sha256=batch['sha256'],filename=batch['filename'],
                     sheet=line['sheet'],source_row=line['source_row'],effective_date=line['effective_date'],rate=line['rate'])
            buckets[(key,scope.get('currency',''))].append(('history',scope,ref))
    current=defaultdict(list)
    for row in rows:
        if row.get('account'):
            current[identity(row)].append(row)
    # A confirmed import and ordinary ledger can describe the same account with different amounts of currency information.
    for (key,currency),sources in sorted(buckets.items()):
        candidates=accounts_by_identity[key]
        if currency:
            candidates=[a for a in candidates if not a['currency'] or a['currency']==currency]
        a=candidates[0] if len(candidates)==1 else None
        currency=currency or (a.get('currency','') if a else '')
        existing=[r for r in current[key] if not currency or not r['currency'] or r['currency']==currency]
        if not currency and len({r['currency'] for r in existing})>1:
            # An unqualified record does not establish which currency was updated.
            existing=[r for r in existing if not r['currency']]
            a=None
        if not existing:
            source=sources[0][1]
            item=dict(id=fingerprint(['quarter-source',*key,currency]), product_code=key[0],bank_id=key[1],account=key[2],
                      opening_bank=source.get('opening_bank',''),holder=source.get('holder',''),
                      institution=source.get('institution',''),branch=(a or source).get('branch',''),
                      currency=currency,department=source.get('department',''),balance_rate='',amount=None,
                      rate='',effective_date='',status='needs_review',issues=[],version=1,covered=False,
                      updated=False,updated_label='待核',today_action=False,ledger_ids=[],candidates=[],
                      balance_sources=[],range_sources=[],history_refs=[],scope_ledger_ids=[])
            if a is not None:
                # Match balance-side IDs so annotations survive a later balance for this same account and currency.
                item['id']=fingerprint([a['id'],currency,''])
                fill_account(item,a,[s for s in a['segments'] if applies(s,day)],full_ledger[key],day,start)
            else:
                item['issues'].append('HISTORICAL_ACCOUNT_REQUIRES_REVIEW')
            current[key].append(item)
            rows.append(item)
            existing=[item]
        for item in existing:
            for kind,source,ref in sources:
                if kind not in item['range_sources']:
                    item['range_sources'].append(kind)
                item['scope_ledger_ids' if kind=='ledger' else 'history_refs'].append(ref)
    return rows
