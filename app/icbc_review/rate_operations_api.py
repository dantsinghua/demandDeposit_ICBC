"""Socket-independent JSON and XLSX resources for the operations page."""
from . import rate_quarter_history as history_ops
from .rate_api import RateApi
from .rate_domain import RateConflictError
from .rate_operations import RateOperations, summary
from .rate_operations_files import FIELDS, mapping_rows, report_xlsx

PREFIX = '/api/rate/ops/'
MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
FILTERS = frozenset((*FIELDS, 'id','status','bank_id','business_date','currency','updated_label','branch','amount','balance_rate'))


def select(rows,query,export=False):
    filters = {k:str(RateApi._query(query,k)) for k in FILTERS if k in query and RateApi._query(query,k) != ''}
    institution = filters.pop('institution', None)
    if institution:
        rows = [r for r in rows if institution in (r.get('institution'),r.get('institution_full'),r.get('institution_display'))]
    rows = [r for r in rows if all(str(r.get(k,'')) == v for k,v in filters.items())]
    issue = RateApi._query(query,'issues')
    if issue:
        rows = [r for r in rows if issue in r.get('issues', [])]
    start = RateApi._query(query,'date_from')
    end = RateApi._query(query,'date_to')
    if start or end:
        from .rate_operations import date_value
        start,end = date_value(start) if start else '', date_value(end) if end else '99991231'
        rows = [r for r in rows if start <= r.get('business_date','') <= end]
    if export:
        return rows
    page = int(RateApi._query(query,'page',1))
    size = int(RateApi._query(query,'page_size',100))
    if page < 1 or not 1 <= size <= 100:
        raise ValueError('分页范围无效')
    return dict(items=rows[(page-1)*size:page*size],total=len(rows),page=page,page_size=size)


class OperationsApi:
    def __init__(self, store, transactions=None):
        self.operations = RateOperations(store,transactions)
        if store.nas:
            store.projection_factory = self.operations.projection

    def handle(self,method,path,query,payload,*,actor=''):
        try:
            if not isinstance(query,dict) or not isinstance(payload,dict):
                raise ValueError('参数须为对象')
            if not path.startswith(PREFIX):
                raise KeyError(path)
            parts = path[len(PREFIX):].split('/')
            if method == 'GET' and len(parts)==3 and parts[0]=='history-imports' and parts[2]=='original':
                import base64
                from urllib.parse import quote
                with self.operations.connection() as con:
                    row=history_ops.fetch(con,'history-imports',parts[1])
                    data=history_ops.fetch(con,'history-original',row['sha256'])
                mime=MIME if row['filename'].lower().endswith('.xlsx') else 'application/vnd.ms-excel'
                return RateApi._response(200,base64.b64decode(data['file_base64']),mime,
                                         {'Content-Disposition':"attachment; filename*=UTF-8''"+quote(row['filename'],safe='')})
            if method == 'POST':
                status,value = self._post(parts,payload,actor)
            elif method == 'GET':
                status,value = 200,self._get(parts,query)
                if isinstance(value,bytes):
                    return RateApi._response(status,value,MIME,{'Content-Disposition':f'attachment; filename="{parts[0]}.xlsx"'})
            else:
                return RateApi._response(405,{'code':'METHOD_NOT_ALLOWED','error':'不支持该方法'})
            return RateApi._response(status,value)
        except RateConflictError as exc:
            return RateApi._response(409,{'code':'VERSION_CONFLICT','error':str(exc)})
        except KeyError:
            return RateApi._response(404,{'code':'NOT_FOUND','error':'运营资源不存在'})
        except (ValueError,TypeError,OverflowError) as exc:
            return RateApi._response(400,{'code':'INVALID_INPUT','error':str(exc)[:300]})

    def _post(self,parts,p,actor):
        op = self.operations
        match parts:
            case ['reference-batches','preview']:
                def decode(entry):
                    if not isinstance(entry,dict):
                        raise ValueError('文件条目格式无效')
                    return RateApi._file(entry), entry.get('filename')
                files = p.get('mappings', [])
                if not isinstance(files,list) or len(files)>20:
                    raise ValueError('每批最多20份对照')
                balance = decode(p['balance']) if p.get('balance') is not None else None
                return 201,op.preview_reference_batch(balance,[decode(entry) for entry in files])
            case ['reference-batches',ident,'commit']:
                return 200,op.commit_reference_batch(ident,p.get('expected_version'))
            case ['history-imports','preview']:
                return 201,history_ops.preview(op,p,RateApi._file(p))
            case ['history-imports',ident,'commit']:
                return 200,history_ops.commit(op,ident,p,actor)
            case ['balance-imports','preview']:
                return 201,op.preview_balance(RateApi._file(p),p.get('filename'))
            case ['balance-imports',ident,'commit']:
                return 200,op.commit_balance(ident,p.get('expected_version'))
            case ['mappings','preview']:
                if 'file_base64' in p:
                    if 'items' in p:
                        raise ValueError('文件和对照列表请二选一')
                    items = mapping_rows(RateApi._file(p),p.get('filename'))
                    return 201,op.preview_mapping(items,p.get('source') or p.get('filename'))
                return 201,op.preview_mapping(p.get('items'),p.get('source'))
            case ['mappings',ident,'publish']:
                return 200,op.publish_mapping(ident,p.get('expected_version'))
            case ['comparisons',ident,'confirm']:
                receipt = op.confirm(ident,p.get('source_kind'),current_only=True)
                if receipt.get('status') == 'requires_recompare':
                    raise RateConflictError('该批次使用旧核对规则，请重新核对后登记；历史批次已保留')
                return 200,receipt
            case ['daily-runs']:
                return 201,op.daily(p.get('business_date'))
            case ['quarter-runs']:
                return 201,op.quarter(p.get('year'),p.get('quarter'))
            case ['quarter-runs',ident,'items',item,'save']:
                return 200,op.annotate(ident,item,p.get('expected_version'),p.get('fields'),p.get('reason'))
            case ['work-banks','preview']:
                return 201,op.preview_master('bank',p)
            case ['work-accounts','preview']:
                return 201,op.preview_master('account',p)
            case ['master-jobs',ident,'apply']:
                return 200,op.apply_master(ident,p.get('digest'))
            case ['bulk-jobs','preview']:
                return 201,op.preview_bulk(p.get('account_ids'),p.get('segments'),p.get('mode','replace'))
            case ['bulk-jobs',ident,'apply']:
                return 200,op.apply_bulk(ident,p.get('digest'))
            case _:
                raise KeyError(parts)

    def _get(self,parts,query):
        op = self.operations
        export = parts[-1]=='export.xlsx'
        match parts:
            case ['history-imports','dates']:
                year=int(RateApi._query(query,'year',0))
                quarter=int(RateApi._query(query,'quarter',0))
                with op.connection() as con, op.store.connection() as src:
                    return {'items':history_ops.imported_dates(op,con,src,year,quarter)}
            case ['history-imports',ident,'items']:
                rows = op.record('history-imports',ident)['items']
            case ['history-imports',ident]:
                return summary(op.record('history-imports',ident))
            case ['history-imports']:
                rows = [summary(r) for r in reversed(op.listing('history-imports'))]
                for part in ('year','quarter'):
                    if part in query:
                        n=int(RateApi._query(query,part))
                        rows=[r for r in rows if r[part]==n]
            case ['ledger'] | ['ledger','export.xlsx']:
                rows = op.ledger(history=RateApi._query(query,'history')=='1')
                kind = 'ledger'
            case ['letter-results'] | ['letter-results','export.xlsx']:
                rows = op.letter_results()
                kind = 'letter-results'
            case ['quarter-runs',ident,'items'|'export.xlsx']:
                rows = op.record('quarter-runs',ident)['items']
                kind = 'quarter'
            case ['daily-runs'|'bulk-jobs'|'master-jobs' as resource,ident,'items'] | ['balance-imports' as resource,ident,'rows']:
                rows = op.record(resource,ident)['items']
            case ['work-accounts']:
                rows = op.accounts(RateApi._query(query,'status','active'))
            case ['work-banks']:
                rows = op.banks(RateApi._query(query,'status','active'))
            case ['mappings']:
                rows = op.listing('mapping')
            case ['balance-imports'|'daily-runs'|'quarter-runs'|'bulk-jobs' as resource]:
                rows = [summary(r) for r in reversed(op.listing(resource))]
            case ['balance-imports'|'daily-runs'|'quarter-runs'|'bulk-jobs'|'master-jobs' as resource,ident]:
                return summary(op.record(resource,ident))
            case ['comparisons',ident,'posting']:
                return op.record('receipt',RateApi._query(query,'source_kind','transaction')+':'+ident)
            case _:
                raise KeyError(parts)
        rows = select(rows,query,export)
        return report_xlsx(kind,rows) if export else rows

