"""Authenticated HTTP transport for the rate workbench. Paths are relative to /deposit."""
from datetime import datetime, timedelta, timezone
from email.message import Message
from email import policy
from email.parser import BytesParser
import json
import logging
from pathlib import Path
import re
from urllib.parse import quote

from .rate_balance_workbench import BalanceWorkbench
from .rate_files import bounded_bytes, clean_filename, validate_letter
from .rate_workbench_sources import blank, convert, preview
from .rate_workbench_native import configure_pdfium, word_asset
from .rate_workbench_doc import read_doc
from .rate_workbench_store import WorkbenchError, WorkbenchStore
from . import rate_workbench_compare as comparisons
from . import rate_manual_ledger as manual_ledger

LOG = logging.getLogger('icbc_deposit')
PREFIX='/api/v1/'
EXPORT='/api/rate/ops/ledger/export.xlsx'
MIME_XLSX='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
MIME = {'doc':'application/msword','pdf':'application/pdf','docx':'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        'png':'image/png','jpg':'image/jpeg','jpeg':'image/jpeg','bmp':'image/bmp','webp':'image/webp'}
ASSETS={'balance.js':'text/javascript','balance.css':'text/css',
        'app.js':'text/javascript','editor.js':'text/javascript','session.js':'text/javascript',
        'signed-out.html':'text/html','style.css':'text/css','logo.png':'image/png',
        'jszip.min.js':'text/javascript','pdf.min.mjs':'text/javascript','pdf.worker.min.mjs':'text/javascript'}
PUBLIC={'signed-out.html','session.js','style.css','logo.png'}


class RequestError(Exception):
    def __init__(self,status,code,message):
        super().__init__(message)
        self.status,self.code,self.details=status,code,[]


def read_file(ctype, body):
    header=Message()
    header['Content-Type']=ctype
    boundary=header.get_param('boundary')
    if header.get_content_type()!='multipart/form-data' or not boundary or not re.fullmatch(r"[\w'()+,./:=? -]{1,70}",boundary,re.ASCII):
        raise RequestError(415,'MULTIPART_REQUIRED','请选择一个文件上传')
    # Read ordinary browser FormData. Filename bytes are UTF-8 in modern browsers.
    parsed=BytesParser(policy=policy.default).parsebytes(b'Content-Type: '+ctype.encode('ascii')+b'\r\nMIME-Version: 1.0\r\n\r\n'+body)
    parts=list(parsed.iter_parts())
    if parsed.defects or len(parts)!=1 or parts[0].is_multipart() or parts[0].get_content_disposition()!='form-data' or parts[0].get_param('name', header='content-disposition')!='file':
        raise RequestError(422,'INVALID_FILE','请求须包含一个 file 文件字段')
    name=clean_filename(parts[0].get_filename())
    data=parts[0].get_payload(decode=True)
    bounded_bytes(data)
    return name,data


def read_named_files(ctype, body, names):
    header=Message()
    header['Content-Type']=ctype
    boundary=header.get_param('boundary')
    if header.get_content_type()!='multipart/form-data' or not boundary or not re.fullmatch(r"[\w'()+,./:=? -]{1,70}",boundary,re.ASCII):
        raise RequestError(415,'MULTIPART_REQUIRED','请选择文件上传')
    parsed=BytesParser(policy=policy.default).parsebytes(b'Content-Type: '+ctype.encode('ascii')+b'\r\nMIME-Version: 1.0\r\n\r\n'+body)
    parts=list(parsed.iter_parts())
    if parsed.defects or len(parts)!=len(names):
        raise RequestError(422,'INVALID_FILE','请求须同时包含余额表和历史复核表')
    found={}
    for part in parts:
        if part.is_multipart() or part.get_content_disposition()!='form-data':
            raise RequestError(422,'INVALID_FILE','请求须同时包含余额表和历史复核表')
        field=part.get_param('name', header='content-disposition')
        if field not in names or field in found:
            raise RequestError(422,'INVALID_FILE','请求须同时包含余额表和历史复核表')
        data=part.get_payload(decode=True)
        bounded_bytes(data)
        found[field]=(clean_filename(part.get_filename()), data)
    if set(found)!=set(names):
        raise RequestError(422,'INVALID_FILE','请求须同时包含余额表和历史复核表')
    return found


def read_json(headers,body):
    if headers.get('content-type','').split(';')[0].strip().lower()!='application/json':
        raise RequestError(415,'JSON_REQUIRED','本操作要求 JSON')
    if len(body)>2*1024*1024:
        raise RequestError(413,'BODY_TOO_LARGE','字段内容超过限制')
    data=json.loads(body)
    if not isinstance(data,dict):
        raise ValueError('需要 JSON 对象')
    return data


def version(headers):
    raw=headers.get('if-match','')
    if not raw:
        raise RequestError(428,'VERSION_REQUIRED','请携带当前文件版本')
    m=re.fullmatch(r'"([0-9]{1,16})"|([0-9]{1,16})',raw)
    if not m:
        raise RequestError(400,'INVALID_VERSION','文件版本无效')
    return int(m[1] or m[2])


def content_disposition(name, inline=False):
    return ('inline' if inline else 'attachment')+"; filename*=UTF-8''"+quote(name,safe='')


class WorkbenchHttp:
    def __init__(self,app,root,workspace,allow_empty,baseline_dir=None):
        self.app=app
        self.recognizing_source = None
        configure_pdfium(app.ocr)
        options = {"baseline_dir": baseline_dir} if baseline_dir is not None else {}
        self.store=WorkbenchStore(root,workspace,allow_empty=allow_empty,**options)
        self.operations=app.operations_api.operations
        self.balance = BalanceWorkbench(
            self.store, self.operations,
            clock=lambda: datetime.fromtimestamp(self.app.clock(), timezone.utc).isoformat(),
        )

    def serve(self,method,route,headers,body,query,session):
        try:
            return self.dispatch(method,route,headers,body,query,session)
        except (WorkbenchError,RequestError) as e:
            return self.app.response(e.status,dict(code=e.code,message=str(e),details=e.details or []))
        except (ValueError,TypeError,UnicodeError,OverflowError) as e:
            return self.app.response(422,dict(code='INVALID_INPUT',message=str(e)[:220],details=[]))
        except (KeyError,FileNotFoundError):
            return self.app.response(404,dict(code='NOT_FOUND',message='记录或原件不存在',details=[]))

    def dispatch(self,method,route,headers,body,query,session):
        response=self.app.response
        actor=session['username']
        if route==EXPORT and method=='GET':
            data=comparisons.success_ledger(self.store,self.operations,query,export=True)
            stamp=datetime.fromtimestamp(self.app.clock(),timezone(timedelta(hours=8))).strftime('%Y%m%d%H%M%S')
            name=f'成功台账_{stamp}.xlsx'
            return response(200,data,MIME_XLSX,{'Content-Disposition':content_disposition(name)})
        if route=='/api/rate/ops/ledger' and method=='GET':
            return response(200,comparisons.success_ledger(self.store,self.operations,query))
        parts=route[len(PREFIX):].split('/')
        key=headers.get('idempotency-key','')
        if parts[0] == 'balance':
            return self.balance_request(method, parts[1:], headers, body, query, actor, key)
        if method=='POST' and (parts in (['sources'],['letters'],['transactions','import'],['ledger','manual-import'],['ledger','manual-preview'],['account-maps','preview'],['account-maps','import']) or (len(parts)==3 and parts[2] in ('accounts','overwrite'))):
            if not 1<=len(key)<=200 or not key.isprintable():
                raise RequestError(400,'IDEMPOTENCY_REQUIRED','写入操作缺少有效的幂等键')
        if parts==['ledger'] and method=='GET':
            return response(200,self.store.overlay_pending_ledger(comparisons.list_ledger(self.store,query)))
        if parts==['account-maps'] and method=='GET':
            return response(200,self.store.account_maps())
        if parts==['account-maps','export.xlsx'] and method=='GET':
            stamp=datetime.fromtimestamp(self.app.clock(),timezone(timedelta(hours=8))).strftime('%Y%m%d%H%M%S')
            return response(200,self.store.export_account_maps(),MIME_XLSX,
                            {'Content-Disposition':content_disposition('账号部门_'+stamp+'.xlsx')})
        if parts==['account-maps','preview'] and method=='POST':
            name,data=read_file(headers.get('content-type',''),body)
            return response(200,self.store.preview_account_map_import(name,data))
        if parts==['account-maps','import'] and method=='POST':
            return response(200,self.store.import_account_map_changes(read_json(headers,body),actor=actor))
        if parts==['account-maps'] and method=='PUT':
            if not 1<=len(key)<=200 or not key.isprintable():
                raise RequestError(400,'IDEMPOTENCY_REQUIRED','写入操作缺少有效的幂等键')
            return response(200,self.store.save_account_map(read_json(headers,body),actor=actor))
        if len(parts)==2 and parts[0]=='account-maps' and method=='DELETE':
            return response(200,self.store.delete_account_map(parts[1],version(headers),actor=actor))
        if parts==['sources','recognition-status'] and method=='GET':
            values = query.get('ids', [])
            if len(values) != 1 or not re.fullmatch(r'[0-9a-f]{32}(?:,[0-9a-f]{32}){0,49}',values[0]):
                raise RequestError(422,'INVALID_QUERY','请提供 1 至 50 个原件标识')
            ids = list(dict.fromkeys(values[0].split(',')))
            return response(200,{'items':self.store.recognition_statuses(ids,self.recognizing_source)})
        if parts==['sources'] and method=='POST':
            name,data=read_file(headers.get('content-type',''),body)
            if Path(name).suffix.lower() not in ('.doc','.docx','.pdf','.png','.jpg','.jpeg','.bmp','.webp'):
                raise RequestError(422,'INVALID_FILE_TYPE','请选择图片、PDF、DOC 或 DOCX')
            if Path(name).suffix.lower()=='.doc':
                read_doc(data)
                ext='doc'
            else:
                ext=validate_letter(data,name)
            declared=Path(name).suffix.lower().lstrip('.')
            if ext != ('jpg' if declared=='jpeg' else declared):
                raise RequestError(422,'INVALID_FILE_TYPE','文件内容与扩展名不一致')
            return response(201,self.store.upload_source(name,data,ext,lambda path,sid: blank(path,sid,self.app.ocr),key=key,actor=actor))
        if len(parts)==3 and parts[0]=='sources' and parts[2]=='overwrite' and method=='POST':
            payload=read_json(headers,body)
            out=self.store.resolve_overwrite(parts[1],payload.get('accept'),actor=actor,key=key)
            self._deliver_safe()
            return response(200,out)
        if len(parts)==2 and parts[0]=='sources' and method=='DELETE':
            self.store.discard_source(parts[1],version(headers),actor=actor)
            return response(204,b'')
        if len(parts)==6 and parts[0]=='sources' and parts[2]=='pages' and parts[4]=='images' and method=='GET':
            path,_,_=self.store.source_file(parts[1])
            if path.suffix.lower() not in ('.doc','.docx') or not all(re.fullmatch(r'[1-9][0-9]{0,3}',p) for p in (parts[3],parts[5])):
                raise KeyError(route)
            return response(200,word_asset(path,int(parts[3]),int(parts[5])),'image/png')
        if len(parts)==7 and parts[0]=='sources' and parts[2:4]==['draft','groups'] and parts[5]=='accounts' and method in ('PUT','DELETE'):
            payload=read_json(headers,body) if method=='PUT' else None
            return response(200,self.store.change_draft_account(parts[1],parts[4],parts[6],version(headers),payload,actor=actor))
        if len(parts)==3 and parts[0]=='sources' and method=='GET':
            sid,action=parts[1:]
            if action=='preview':
                return response(200,preview(self.store,sid,self.app.ocr))
            if action=='draft':
                return response(200,self.store.draft(sid))
            if action=='content':
                path,name,_=self.store.source_file(sid)
                return response(200,path.read_bytes(),MIME.get(path.suffix[1:],'application/octet-stream'),
                                {'Content-Disposition':content_disposition(name)})
        if parts==['letters'] and method=='POST':
            out=self.store.create_letter(read_json(headers,body),key=key,actor=actor)
            self._deliver_safe()
            return response(201,out)
        if parts[0]=='letters' and len(parts)>=2:
            ident=parts[1]
            if len(parts)==2:
                if method=='GET':
                    return response(200,self.store.get_letter(ident))
                if method=='PUT':
                    out=self.store.save_letter(ident,version(headers),read_json(headers,body),actor=actor)
                    self._deliver_safe()
                    return response(200,out)
                if method=='DELETE':
                    self.store.delete_letter(ident,version(headers),actor=actor)
                    self._deliver_safe()
                    return response(204,b'')
            if parts[2:]==['accounts'] and method=='POST':
                out=self.store.add_account(ident,version(headers),read_json(headers,body),key=key,actor=actor)
                self._deliver_safe()
                return response(200,out)
            if len(parts)==4 and parts[2]=='accounts':
                if method=='DELETE':
                    out=self.store.delete_account(ident,parts[3],version(headers),actor=actor)
                    self._deliver_safe()
                    return response(200,out)
                if method=='PUT':
                    out=self.store.edit_account(ident,parts[3],version(headers),read_json(headers,body),actor=actor)
                    self._deliver_safe()
                    return response(200,out)
            if len(parts)==5 and parts[2]=='accounts' and parts[4]=='rates' and method=='PUT':
                return response(200,self.store.edit_account_rates(ident,parts[3],version(headers),read_json(headers,body),actor=actor))
        if parts==['transactions','import','records'] and method=='GET':
            return response(200,comparisons.transaction_import_records(self.store))
        if parts==['transactions','import','latest'] and method=='GET':
            return response(200,comparisons.latest_transaction_import(self.store))
        if parts==['transactions','import'] and method=='POST':
            name,data=read_file(headers.get('content-type',''),body)
            choice=query.get('replace',[None])
            if len(choice)!=1 or choice[0] not in (None,'1','0'):
                raise RequestError(422,'INVALID_QUERY','请确认是否重新导入')
            future=query.get('ackFuture',[None])
            if len(future)!=1 or future[0] not in (None,'1','0'):
                raise RequestError(422,'INVALID_QUERY','请确认未来生效时间')
            partial=query.get('ackPartial',[None])
            if len(partial)!=1 or partial[0] not in (None,'1'):
                raise RequestError(422,'INVALID_QUERY','请确认是否继续导入')
            replace_matched=None if choice[0] is None else choice[0]=='1'
            return response(200,comparisons.import_transactions(self.store,name,data,key,actor,now=datetime.fromtimestamp(self.app.clock(),timezone.utc),replace_matched=replace_matched,ack_future=future[0]=='1',ack_partial=partial[0]=='1',operations=self.operations))
        if parts==['ledger','manual-preview'] and method=='POST':
            name,data=read_file(headers.get('content-type',''),body)
            return response(200,manual_ledger.preview_manual(self.store,name,data))
        if parts==['ledger','manual-import'] and method=='POST':
            name,data=read_file(headers.get('content-type',''),body)
            return response(200,manual_ledger.import_manual(self.store,name,data,key,actor,now=datetime.fromtimestamp(self.app.clock(),timezone.utc)))
        if parts==['transactions','template'] and method=='GET':
            return response(200,comparisons.transaction_template(self.store),MIME_XLSX,
                            {'Content-Disposition':content_disposition('交易表导入模板.xlsx')})
        if parts==['session','logout'] and method=='POST':
            self.app.auth.logout(self.app._token(headers))
            return response(204,b'',extra={'Set-Cookie':self.app._cookie('',True)})
        raise KeyError(route)

    def balance_request(self, method, parts, headers, body, query, actor, key):
        def parameter(name, default=None):
            values = query.get(name)
            if values is None:
                return default
            if len(values) != 1:
                raise RequestError(422, 'INVALID_QUERY', '查询参数重复')
            return values[0]

        if method in ('POST', 'PUT') and not (1 <= len(key) <= 200 and key.isprintable()):
            raise RequestError(400, 'IDEMPOTENCY_REQUIRED', '余额写入需要有效的幂等键')
        response = self.app.response
        if method == 'GET' and parts in (['state'], ['quarter', 'export.xlsx'], ['daily', 'export.xlsx']):
            day = parameter('day')
            raw_filters = parameter('filters', '{}')
            if len(raw_filters) > 10000:
                raise RequestError(422, 'INVALID_FILTER', '筛选内容过长')
            filters = json.loads(raw_filters)
            if (not isinstance(filters, dict) or len(filters) > 16
                    or any(not isinstance(v, str) or len(v) > 500 for v in filters.values())):
                raise RequestError(422, 'INVALID_FILTER', '列筛选无效')
            options = {'page': int(parameter('page', '1')), 'pageSize': int(parameter('pageSize', '10')),
                       'filters': filters}
            if parts == ['state']:
                return response(200, self.balance.state(day, parameter('tab','daily'), options))
            if parts == ['daily', 'export.xlsx']:
                data = self.balance.export(day, options, tab='daily')
                stamp = datetime.fromtimestamp(self.app.clock(), timezone(timedelta(hours=8))).strftime('%Y%m%d%H%M%S')
                return response(200, data, MIME_XLSX, {'Content-Disposition': content_disposition('日末核对_'+stamp+'.xlsx')})
            data = self.balance.export(day, options)
            stamp = datetime.fromtimestamp(self.app.clock(), timezone(timedelta(hours=8))).strftime('%Y%m%d%H%M%S')
            return response(200, data, MIME_XLSX, {'Content-Disposition': content_disposition('季末核对_'+stamp+'.xlsx')})

        if method == 'POST' and parts in (['quarter', 'delete'], ['history', 'delete']):
            day = parameter('day')
            if parts == ['quarter', 'delete']:
                value = self.balance.delete_quarter_balance(day, actor=actor, key=key)
            else:
                value = self.balance.delete_history(day, actor=actor, key=key, as_of=parameter('asOf', day))
            return response(200, value)
        if method == 'POST' and parts == ['quarter', 'pair']:
            received_at = self.app.clock()
            files = read_named_files(headers.get('content-type', ''), body, ('balance', 'history'))
            value = self.balance.import_quarter_pair(parameter('day'), files['balance'][0], files['balance'][1],
                                                     files['history'][0], files['history'][1],
                                                     received_at=received_at, actor=actor, key=key,
                                                     as_of=parameter('asOf', parameter('day')))
            return response(201, value)
        if method == 'POST' and parts in (['import'], ['quarter', 'import'], ['quarter', 'validate'],
                                          ['history', 'import'], ['history', 'validate']):
            received_at = self.app.clock()
            filename, original = read_file(headers.get('content-type', ''), body)
            if parts == ['quarter', 'validate']:
                return response(200, self.balance.validate_balance(filename, original))
            if parts == ['history', 'validate']:
                return response(200, self.balance.validate_history(filename, original))
            if parts == ['import']:
                value = self.balance.import_balance(filename, original, received_at=received_at, actor=actor, key=key)
            elif parts == ['quarter', 'import']:
                value = self.balance.import_balance(filename, original, received_at=received_at, actor=actor, key=key,
                                                    day=parameter('day'), quarter=True)
            else:
                day = parameter('day')
                value = self.balance.import_history(day, filename, original, actor=actor, key=key,
                                                    confirmed=True, as_of=parameter('asOf', day))
            return response(201, value)
        if method == 'PUT' and parts == ['quarter-note']:
            payload = read_json(headers, body)
            day = payload.get('day')
            item_id = payload.get('itemId')
            revision = payload.get('version')
            if not isinstance(item_id,str) or not item_id or len(item_id)>256 or type(revision) is not int or revision<1:
                raise RequestError(422,'INVALID_ITEM','请使用所选行的有效标识和版本')
            value = self.balance.annotate(day, item_id, payload.get('fields'), payload.get('reason'), revision,
                                          actor=actor, key=key)
            return response(200, value)
        raise KeyError('balance route')

    def deliver(self):
        comparisons.deliver(self.store,self.operations)

    def _deliver_safe(self):
        if self.operations is None:
            return
        try:
            self.deliver()
        except WorkbenchError:
            pass

    def run_once(self):
        for sid in self.store.pending_recognitions(limit=1):
            self.recognizing_source = sid
            try:
                try:
                    path,_,_=self.store.source_file(sid)
                    result=convert(path,sid,self.app.ocr)
                except Exception as exc:
                    LOG.warning('workbench_recognition_incomplete type=%s',type(exc).__name__)
                    result=self.store.draft(sid)
                    result.update(analysisPending=False,recognition='MANUAL',warnings=['识别未完成，请核对原件并补录'])
                self.store.set_recognition(sid,result)
            finally:
                self.recognizing_source = None
            return True
        return False
