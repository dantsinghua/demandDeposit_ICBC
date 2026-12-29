"""Bounded, side-effect-free input decoding for balance snapshots and quarter history."""
import csv
import codecs
import io
import posixpath
import re
import unicodedata
import zlib
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from zipfile import BadZipFile, ZipFile

from .rate_excel_styles import (check_numeric, check_text_display, numeric_identifier,
                               xlsx_styles, xlsx_style_defaults, xlsx_cell_format, xlsx_formula)
from .rate_files import (MAX_BYTES, MAX_CELLS, MAX_EXPANDED, MAX_ROWS, REL, XlsReaderUnavailable, _column, excel_business_day,
                         _local, _xml, workbench_xls_table)
from .rate_workbench_import import WorkbenchError, decimal_string


BALANCE_FIELDS = {
    'department': ('组合所属处室','所属处室','部门'),
    'productCode': ('投资组合代码','投资组合编码','投资代码','产品代码','组合代码','产品账号'),
    'investmentName': ('投资品名称','投资品种名称','开户行'),
    'amount': ('投资品余额(元)','投资品余额','余额','余额(元)','期末余额','期末余额(元)'),
    'balanceRate': ('投资品利率(%)','投资品利率','余额表利率','余额利率','余额利率(%)','利率','利率(%)'),
    'bankRaw': ('存款银行','存款支行'),
    'account': ('银行账号','账号','银行账户账号','存款账号'),
    'currency': ('币种','货币','货币代码'),
    'investmentType': ('投资品类型','投资品种类型'),
    'accruedInterest': ('应计利息余额(元)','应计利息余额','应计利息(元)'),
}
REQUIRED = ('productCode','investmentName')
HISTORY_FIELDS = {
    'department': BALANCE_FIELDS['department'],
    'productCode': BALANCE_FIELDS['productCode'],
    'openingBank': ('开户行','投资品名称','投资品种名称'),
}
HISTORY_REQUIRED = {
    'department': '部门或组合所属处室',
    'productCode': '产品代码或投资组合代码',
    'openingBank': '开户行或投资品名称',
}
HISTORY_PREFERRED = {
    'department': '部门',
    'productCode': '产品代码',
    'openingBank': '开户行',
}
EMPTY = ('','text','',0)
NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]{1,2})?')
THOUSANDS = re.compile(r'[+-]?[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?')
# Excel built-in autofilter range. Only local A1 references; no names, operators, external workbooks or functions.
FILTER_RANGE = re.compile(r"(?:(?:'(?:[^'\[\]\n]|'')+'|[^!'\[\]:,()+\-=\s]+)!)?\$?[A-Z]{1,3}\$?[1-9]\d{0,6}(?::\$?[A-Z]{1,3}\$?[1-9]\d{0,6})?",re.I)


def bad(code, reason, row=None, field=None):
    raise WorkbenchError(422,code,reason,[dict(row=row,field=field,reason=reason)])


def heading(value):
    return ''.join(unicodedata.normalize('NFKC',value).split()).casefold()


def strip_balance_mark(value):
    return str(value or '').replace("'",'').replace('＇','')


def _open_workbook(raw):
    with ZipFile(io.BytesIO(raw)) as z:
        members=z.infolist()
        if len(members)>1024 or sum(m.file_size for m in members)>MAX_EXPANDED:
            bad('INVALID_FILE','Excel 压缩包超过读取上限')
        names=set()
        for m in members:
            key=m.filename.casefold()
            if (key in names or '\\' in key or key.startswith('/') or '..' in key.split('/') or m.flag_bits&1 or
                    m.file_size>MAX_BYTES or m.file_size>max(1,m.compress_size)*300 or
                    any(tag in key for tag in ('vbaproject','externallink','embeddings/','activex','xl/connections','xl/querytables'))):
                bad('INVALID_FILE','Excel 含不支持的部件或超出安全读取范围')
            names.add(key)
            if key.endswith('.rels'):
                for node in _xml(z.read(m)).iter():
                    if _local(node.tag)=='Relationship' and node.get('TargetMode','').lower()=='external':
                        bad('INVALID_FILE','Excel 不支持外部关系')
        ct=_xml(z.read('[Content_Types].xml'))
        if (_local(ct.tag)!='Types' or any('macroenabled' in e.get('ContentType','').lower() for e in ct)
                or not any(e.get('PartName')=='/xl/workbook.xml' and e.get('ContentType')==
                           'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml' for e in ct)):
            bad('INVALID_FILE','Excel 内容类型不是标准 XLSX 工作簿')
        book=_xml(z.read('xl/workbook.xml'))
        if _local(book.tag)!='workbook':bad('INVALID_FILE','Excel 工作簿结构无效')
        for entry in book.iter():
            if _local(entry.tag)=='definedName':
                if (entry.get('name','').casefold()!='_xlnm._filterdatabase' or
                        not FILTER_RANGE.fullmatch((entry.text or '').strip())):
                    bad('INVALID_FILE','Excel 定义名称仅支持本表自动筛选范围')
        first=next((n for n in book.iter() if _local(n.tag)=='sheet'),None)
        if first is None:bad('INVALID_FILE','Excel 缺少首张工作表')
        links=_xml(z.read('xl/_rels/workbook.xml.rels'))
        rid=first.get('{'+REL+'}id')
        rel=next((e for e in links if e.get('Id')==rid and e.get('Type','').endswith('/worksheet')),None)
        if rel is None:bad('INVALID_FILE','Excel 首表引用无效')
        target=rel.get('Target','')
        path=posixpath.normpath(target.lstrip('/') if target.startswith('/') else posixpath.join('xl',target))
        if not path.startswith('xl/worksheets/'):bad('INVALID_FILE','Excel 首表位置无效')
        strings=[]
        if 'xl/sharedstrings.xml' in names:
            for n in _xml(z.read('xl/sharedStrings.xml')):
                if _local(n.tag)=='si':
                    strings.append(''.join(t.text or '' for t in n.iter() if _local(t.tag)=='t'))
        styles,fmts,dxfs=xlsx_styles(_xml(z.read('xl/styles.xml')) if 'xl/styles.xml' in names else None)
        rows={};count=0
        worksheet=_xml(z.read(path))
        if _local(worksheet.tag)!='worksheet':bad('INVALID_FILE','Excel 首表结构无效')
        defaults=xlsx_style_defaults(worksheet,dxfs)
        for c in worksheet.iter():
            if _local(c.tag)!='c':continue
            col,line=_column(c.get('r'));count+=1
            if count>MAX_CELLS:bad('INVALID_FILE','Excel 首表单元格过多')
            cells=rows.setdefault(line,{})
            if col in cells:bad('INVALID_FILE','Excel 单元格位置重复',line)
            kind=c.get('t','n')
            value=next((e.text or '' for e in c if _local(e.tag)=='v'),'')
            if kind=='s':
                if not re.fullmatch(r'[0-9]{1,8}',value) or int(value)>=len(strings):bad('INVALID_FILE','Excel 文本索引无效',line)
                value,kind=strings[int(value)],'text'
            elif kind=='inlineStr':
                value=''.join(n.text or '' for n in c.iter() if _local(n.tag)=='t');kind='text'
            elif kind=='str':kind='text'
            elif kind=='n':kind='number' if value else 'text'
            if xlsx_formula(c,line,col,defaults) and kind!='e':kind='formula'
            fmt,style=xlsx_cell_format(c,line,col,defaults,styles,fmts)
            if len(value)>32767:bad('INVALID_FILE','Excel 文本过长',line)
            cells[col]=(value,kind,fmt,style)
        epoch=any(_local(e.tag)=='workbookPr' and e.get('date1904') in ('true','1') for e in book.iter())
        return first.get('name',''),epoch,[(n,[cells.get(i,EMPTY) for i in range(max(cells,default=-1)+1)]) for n,cells in sorted(rows.items())]


def _balance_csv_text(raw):
    if raw.startswith((codecs.BOM_UTF32_LE,codecs.BOM_UTF32_BE)):
        bad('INVALID_FILE','余额 CSV 不支持 UTF-32 编码')
    if raw.startswith((codecs.BOM_UTF16_LE,codecs.BOM_UTF16_BE)):
        return raw.decode('utf-16')
    if raw.startswith(codecs.BOM_UTF8):
        return raw.decode('utf-8-sig')
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('gb18030')


def _source(raw,filename,balance):
    if not isinstance(raw,bytes) or not 0<len(raw)<=MAX_BYTES:
        bad('INVALID_FILE','文件为空或超出大小限制')
    try:
        if filename.lower().endswith('.xlsx'):return _open_workbook(raw)
        if filename.lower().endswith('.xls') and balance:return workbench_xls_table(raw)
        if not filename.lower().endswith('.csv'):
            bad('INVALID_FILE','余额表仅支持 CSV、XLS 或 XLSX' if balance else '仅支持 XLSX 或 UTF-8 CSV')
        rows=[];count=0
        content=_balance_csv_text(raw) if balance else raw.decode('utf-8-sig')
        reader=csv.reader(io.StringIO(content,newline=''),strict=True)
        previous_line=0
        for line in reader:
            n=previous_line+1
            previous_line=reader.line_num
            if len(rows)>MAX_ROWS or len(line)>256 or any(len(s)>32767 for s in line):
                bad('INVALID_FILE','CSV 超出行列或文本长度上限')
            count+=len(line)
            if count>MAX_CELLS:bad('INVALID_FILE','CSV 单元格过多')
            rows.append((n,[(v,'text','',0) for v in line]))
        return 'CSV',False,rows
    except WorkbenchError:raise
    except XlsReaderUnavailable as e:
        raise WorkbenchError(503,'XLS_READER_UNAVAILABLE',str(e)) from e
    except (ValueError,TypeError,KeyError,IndexError,BadZipFile,UnicodeError,csv.Error,OSError,RuntimeError,NotImplementedError,zlib.error) as e:
        raise WorkbenchError(422,'INVALID_FILE','表格容器、编码或列结构无效') from e


def _tables(raw,name,*,balance=False):
    sheet,epoch,records=_source(raw,name,balance)
    if not records or records[0][0]!=1:bad('INVALID_HEADER','缺少首行表头',1)
    cells=records[0][1]
    while cells and not cells[-1][0].strip():cells.pop()
    headers=[c[0].strip() for c in cells]
    if not headers or any(not v for v in headers) or len({heading(v) for v in headers})!=len(headers):
        bad('INVALID_HEADER','表头为空、缺列或重名',1)
    if any(c[1]!='text' for c in cells):bad('INVALID_HEADER','表头须为文本',1)
    def values():
        used=0
        for n,row in records[1:]:
            if not any(c[0].strip() or c[1] not in ('number','text') for c in row):continue
            if any(c[0].strip() or c[1] not in ('number','text') for c in row[len(headers):]):
                bad('INVALID_ROW','源行含表头以外的数据',n)
            used+=1
            if used>MAX_ROWS:bad('INVALID_FILE','表格超过最大数据行数')
            yield n,(row+[EMPTY]*len(headers))[:len(headers)]
    return sheet,epoch,headers,values()


def _text(cell,number,label,*,required=False):
    raw,kind,fmt,style=cell
    text=raw.strip()
    if kind not in ('text','number','date') or any(ord(c)<32 for c in text):
        bad('INVALID_ROW','单元格含错误、公式或不支持的值',number,label)
    if required and not text:bad('INVALID_ROW','必填字段为空',number,label)
    try:
        if kind=='text' and text:check_text_display(fmt,style)
        if kind in ('date','number'):
            return numeric_identifier(text,fmt,style)
    except ValueError as exc:
        bad('INVALID_ROW',str(exc),number,label)
    return text


def _num(cell,number,label,*,optional=False,rate=False,ratio=False):
    text,kind,fmt,fmt_id=cell
    text=text.strip()
    try:
        if kind in ('date','number'):
            percent=check_numeric('rate' if rate else 'amount',text,fmt,fmt_id)
            ratio=ratio or percent
        elif kind=='text':
            if text:check_text_display(fmt,fmt_id)
        else:raise ValueError('单元格含公式、错误值或不支持的类型')
    except ValueError as exc:
        bad('INVALID_ROW',str(exc),number,label)
    if not text and optional:return ''
    value=unicodedata.normalize('NFKC',text).strip()
    decorated=value.endswith('%')
    if decorated:
        if not rate or ratio:bad('INVALID_ROW','该列需要十进制数值',number,label)
        value=value[:-1].strip()
    if THOUSANDS.fullmatch(value):value=value.replace(',','')
    if len(value)>120 or not NUMBER.fullmatch(value):
        bad('INVALID_ROW','数值格式无效',number,label)
    decimal=Decimal(value)
    if decimal<0:bad('INVALID_ROW','金额或利率不能为负数',number,label)
    if not decimal:return '0'
    if decimal.adjusted()>60 or decimal.adjusted() < -90:bad('INVALID_ROW','数值超出范围',number,label)
    if rate and cell[1] in ('date','number'):
        # Excel stores IEEE double cells. Only snap very near a short decimal
        # (at most 12 significant digits); literal text and intentional longer rates stay exact.
        if len(decimal.as_tuple().digits)>15:
            with localcontext() as ctx:
                ctx.prec=140
                simple=decimal.quantize(Decimal(1).scaleb(decimal.adjusted()-11),rounding=ROUND_HALF_EVEN)
                if abs(simple-decimal)<=abs(decimal)*Decimal('3e-16'):decimal=simple
    return decimal_string(decimal,2 if ratio else 0)


def _day(cell,line,epoch):
    try:
        value=excel_business_day(cell,epoch)
        if re.fullmatch(r'[0-9]{8}',value):value=value[:4]+'-'+value[4:6]+'-'+value[6:]
        if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}',value):raise ValueError()
        return date.fromisoformat(value).isoformat()
    except (ValueError,OverflowError,InvalidOperation):bad('INVALID_ROW','生效时间不是有效自然日',line,'生效时间')


def parse_balance(raw,filename):
    sheet,epoch,headers,records=_tables(raw,filename,balance=True)
    aliases={heading(name):field for field,names in BALANCE_FIELDS.items() for name in names}
    preferred_investment={heading(name) for name in ('投资品名称','投资品种名称')}
    opening_header=heading('开户行')
    cols={}
    preferred_at=None
    opening_at=None
    for i,col in enumerate(headers):
        key=heading(col)
        if key in preferred_investment:
            if preferred_at is not None:bad('INVALID_HEADER','同一业务列有多个表头',1,col)
            preferred_at=i
            continue
        if key==opening_header:
            if opening_at is not None:bad('INVALID_HEADER','同一业务列有多个表头',1,col)
            opening_at=i
            continue
        field=aliases.get(key)
        if field:
            if field in cols:bad('INVALID_HEADER','同一业务列有多个表头',1,col)
            cols[field]=i
    # 核对只看投资品名称或开户行。两列同时存在时仍按投资品名称读取；存款行不参与读表。
    if preferred_at is not None:cols['investmentName']=preferred_at
    elif opening_at is not None:cols['investmentName']=opening_at
    for field in REQUIRED:
        if field not in cols:
            bad('INVALID_HEADER','缺少必需列',1,'开户行或投资品名称' if field=='investmentName' else BALANCE_FIELDS[field][0])
    output=[]
    for n,cells in records:
        item=dict(sourceRow=n,sheet=sheet)
        for field in BALANCE_FIELDS:
            if field not in cols:item[field]='';continue
            i=cols[field];cell=cells[i];col=headers[i]
            cell=(strip_balance_mark(cell[0]),*cell[1:])
            if field in ('amount','balanceRate','accruedInterest'):
                item[field]=_num(cell,n,col,optional=True,rate=field=='balanceRate')
            else:
                item[field]=_text(cell,n,col,required=field in REQUIRED)
                item[field]=strip_balance_mark(item[field]).strip()
                if field in REQUIRED and not item[field]:
                    bad('INVALID_ROW','必填字段为空',n,col)
        output.append(item)
    if not output:bad('NO_VALID_ROWS','余额表没有有效数据行')
    return output


def parse_history(raw,filename):
    sheet,epoch,headers,records=_tables(raw,filename)
    aliases={heading(name):field for field,names in HISTORY_FIELDS.items() for name in names}
    preferred={heading(name):field for field,name in HISTORY_PREFERRED.items()}
    preferred_cols={}
    fallback_cols={}
    for i,col in enumerate(headers):
        key=heading(col)
        field=preferred.get(key)
        if field:
            if field in preferred_cols:bad('INVALID_HEADER','同一业务列有多个表头',1,col)
            preferred_cols[field]=i
            continue
        field=aliases.get(key)
        if field:
            if field in fallback_cols:bad('INVALID_HEADER','同一业务列有多个表头',1,col)
            fallback_cols[field]=i
    cols={}
    for field in HISTORY_FIELDS:
        if field in preferred_cols:cols[field]=preferred_cols[field]
        elif field in fallback_cols:cols[field]=fallback_cols[field]
    for field in HISTORY_FIELDS:
        if field=='department':continue
        if field not in cols:bad('INVALID_HEADER','缺少必需列',1,HISTORY_REQUIRED[field])
    output=[]
    for n,cells in records:
        item=dict(sheet=sheet,sourceRow=n)
        for field in HISTORY_FIELDS:
            if field not in cols:
                item[field]=''
                continue
            i=cols[field];cell=cells[i];col=headers[i]
            cell=(strip_balance_mark(cell[0]),*cell[1:])
            required=field!='department'
            item[field]=strip_balance_mark(_text(cell,n,col,required=required)).strip()
            if required and not item[field]:bad('INVALID_ROW','必填字段为空',n,col)
        output.append(item)
    if not output:bad('NO_VALID_ROWS','历史表没有有效数据行')
    return output
