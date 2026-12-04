"""Strict transaction exchange for the workbench. Amounts never pass through float."""
import csv
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
import io
import posixpath
import re
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED

from .rate_excel_styles import (check_numeric, check_text_display, numeric_identifier,
                               xlsx_styles, xlsx_style_defaults, xlsx_cell_format, xlsx_formula)
from .rate_files import (MAX_CELLS, MAX_EXPANDED, MAX_ROWS, NS, REL, XlsReaderUnavailable,
                         _column, excel_business_day, _local, _xml, bounded_bytes, workbench_xls_table, write_xlsx)

HEADERS = ('关联方类型', '账号', '利率', '生效时间')
XML_FORBIDDEN = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


class WorkbenchError(ValueError):
    def __init__(self, status, code, message, details=None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details or []


def _invalid(row, field, reason, code='INVALID_ROW'):
    raise WorkbenchError(422, code, reason, [dict(row=row, field=field, reason=reason)])


def decimal_string(number, shift=0):
    with localcontext() as context:
        context.prec = max(40, len(number.as_tuple().digits) + 2)
        value = format(number.scaleb(shift), 'f')
    return (value.rstrip('0').rstrip('.') if '.' in value else value) or '0'


def _rows_xlsx(raw):
    with ZipFile(io.BytesIO(raw)) as archive:
        members = archive.infolist()
        if len(members) > 1024 or len(members) != len(set(archive.namelist())) or sum(m.file_size for m in members) > MAX_EXPANDED:
            raise ValueError('Excel 工作簿超过限制或部件重名')
        def xml(path):
            entry = archive.getinfo(path)
            if entry.file_size > 16 * 1024 * 1024 or entry.flag_bits & 1:
                raise ValueError('Excel 部件过大或已加密')
            return _xml(archive.read(entry))
        workbook = xml('xl/workbook.xml')
        first = next((n for n in workbook.iter() if _local(n.tag) == 'sheet'), None)
        if first is None:
            raise ValueError('工作簿缺少工作表')
        key = first.get('{'+REL+'}id')
        rel = next((n for n in xml('xl/_rels/workbook.xml.rels') if n.get('Id') == key), None)
        if rel is None or rel.get('TargetMode','').lower() == 'external':
            raise ValueError('首表关联无效')
        target = rel.get('Target','')
        path = posixpath.normpath(target.lstrip('/') if target.startswith('/') else posixpath.join('xl', target))
        if not path.startswith('xl/worksheets/'):
            raise ValueError('首表路径无效')
        shared = []
        if 'xl/sharedStrings.xml' in archive.namelist():
            for item in xml('xl/sharedStrings.xml'):
                if _local(item.tag) == 'si':
                    shared.append(''.join(n.text or '' for n in item.iter() if _local(n.tag) == 't'))
        styles, formats, dxfs = xlsx_styles(xml('xl/styles.xml') if 'xl/styles.xml' in archive.namelist() else None)
        epoch1904 = any(_local(n.tag)=='workbookPr' and n.get('date1904') in ('1','true') for n in workbook.iter())
        sheet = xml(path)
        defaults = xlsx_style_defaults(sheet,dxfs)
        rows = {}
        count = 0
        for cell in sheet.iter():
            if _local(cell.tag) != 'c':
                continue
            count += 1
            if count > MAX_CELLS:
                raise ValueError('Excel 首表单元格过多')
            col, number = _column(cell.get('r'))
            cells = rows.setdefault(number, {})
            if col in cells:
                raise ValueError('Excel 出现重复单元格地址')
            kind = cell.get('t','n')
            raw_value = next((n.text or '' for n in cell if _local(n.tag) == 'v'), '')
            if kind == 'inlineStr':
                raw_value = ''.join(n.text or '' for n in cell.iter() if _local(n.tag) == 't')
                kind = 'text'
            elif kind == 's':
                if not raw_value.isdigit() or int(raw_value) >= len(shared):
                    raise ValueError('Excel 共享文本索引无效')
                raw_value, kind = shared[int(raw_value)], 'text'
            elif kind == 'str':
                kind = 'text'
            elif kind == 'n':
                kind = 'number' if raw_value else 'text'
            if xlsx_formula(cell,number,col,defaults) and kind!='e':
                kind = 'formula'
            fmt,fmt_id=xlsx_cell_format(cell,number,col,defaults,styles,formats)
            cells[col] = (raw_value,kind,fmt,fmt_id)
        for number, cells in sorted(rows.items()):
            nonempty = [col for col, (v, kind, _, _) in cells.items() if v or kind not in ('text','number')]
            if nonempty and max(nonempty) >= len(HEADERS):
                _invalid(number, None, '交易表含多余列', 'INVALID_HEADER' if number == 1 else 'INVALID_ROW')
            yield number, [cells.get(col, ('','text','',0)) for col in range(4)], epoch1904


def _rows_csv(raw):
    reader = csv.reader(io.StringIO(raw.decode('utf-8-sig'), newline=''), strict=True)
    for number, row in enumerate(reader, 1):
        if len(row) != 4 and any(value.strip() for value in row):
            _invalid(number, None, '交易表必须恰好四列', 'INVALID_HEADER' if number == 1 else 'INVALID_ROW')
        yield number, [(value,'text','',0) for value in row], False


def _rows_xls(raw):
    _,epoch1904,records=workbench_xls_table(raw)
    for number,cells in records:
        if any(v.strip() or k not in ('number','text') for v,k,_,_ in cells[4:]):
            _invalid(number,None,'交易表含多余列','INVALID_HEADER' if number==1 else 'INVALID_ROW')
        yield number,cells[:4]+[('','text','',0)]*max(0,4-len(cells)),epoch1904


def parse_file(raw, filename):
    try:
        bounded_bytes(raw)
        name = filename.lower()
        if name.endswith('.csv'):
            records = _rows_csv(raw)
        elif name.endswith('.xlsx'):
            records = _rows_xlsx(raw)
        elif name.endswith('.xls'):
            records = _rows_xls(raw)
        else:
            raise WorkbenchError(415, 'UNSUPPORTED_MEDIA_TYPE', '交易表仅支持 XLS、XLSX 或 UTF-8 CSV')
        header = next(records, None)
        if header is None or header[0] != 1 or tuple(v.strip() if kind=='text' else None for v,kind,_,_ in header[1]) != HEADERS:
            _invalid(1, None, '首行表头须依序为关联方类型、账号、利率、生效时间', 'INVALID_HEADER')
        result = []
        for ordinal, cells, epoch1904 in records:
            if not cells or not any(value.strip() or kind not in ('text','number') for value,kind,_,_ in cells):
                continue
            if len(cells) != 4:
                _invalid(ordinal, None, '交易表必须恰好四列')
            party, account, rate, start = (c[0].strip() for c in cells)
            for i in (1,2,3):
                value,kind,fmt,fmt_id=cells[i]
                if not value.strip():_invalid(ordinal,HEADERS[i],'必填字段为空')
                try:
                    if i==3:
                        start=excel_business_day(cells[i],epoch1904)
                    elif kind=='text':
                        check_text_display(fmt,fmt_id)
                    elif kind in ('date','number'):
                        if i==1:account=numeric_identifier(value,fmt,fmt_id)
                        else:check_numeric('rate',value,fmt,fmt_id)
                    else:raise ValueError('单元格含公式、错误值或不支持的类型')
                except ValueError as exc:
                    _invalid(ordinal,HEADERS[i],str(exc))
            if len(account)>256 or XML_FORBIDDEN.search(account):
                _invalid(ordinal,HEADERS[1],'账号文本无效')
            if len(rate) > 120 or not re.fullmatch(r'\+?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,2})?', rate):
                _invalid(ordinal, HEADERS[2], '利率须为非负十进制比例')
            amount = Decimal(rate)
            try:
                if re.fullmatch(r'[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2}', start):
                    day = date.fromisoformat(start if '-' in start else start[:4]+'-'+start[4:6]+'-'+start[-2:])
                else:
                    raise ValueError()
            except (ValueError, OverflowError):
                _invalid(ordinal, HEADERS[3], '生效时间不是有效自然日')
            if len(cells[0][0]) > 32767 or any(XML_FORBIDDEN.search(v) for v,_,_,_ in cells):
                _invalid(ordinal, None, '交易表字段包含不支持的字符或超出长度')
            result.append((ordinal, account, party, cells[0][0], cells[0][1], day.isoformat(),
                           decimal_string(amount), decimal_string(amount, 2), cells[2][0], 'ratio'))
            if len(result) > MAX_ROWS:
                raise ValueError('交易表超过行数上限')
        if not result:
            raise WorkbenchError(422, 'NO_VALID_ROWS', '交易表没有有效数据行')
        return result
    except WorkbenchError:
        raise
    except XlsReaderUnavailable as exc:
        raise WorkbenchError(503,'XLS_READER_UNAVAILABLE',str(exc)) from exc
    except (ValueError, TypeError, IndexError, OverflowError, KeyError, BadZipFile, ET.ParseError, csv.Error, UnicodeError, InvalidOperation, RuntimeError) as exc:
        raise WorkbenchError(422, 'INVALID_FILE', '交易表格式或编码无效') from exc


def tabular_xlsx(headers, rows):
    """Stream one sheet with text identifiers and a filter spanning every exported data row."""
    out = io.BytesIO()
    sheet_name = 'xl/worksheets/sheet1.xml'
    with ZipFile(io.BytesIO(write_xlsx([]))) as template, ZipFile(out, 'w', ZIP_DEFLATED) as archive:
        for name in template.namelist():
            if name != sheet_name:
                archive.writestr(name,template.read(name))
        with archive.open(sheet_name,'w') as xml:
            xml.write(('<worksheet xmlns="'+NS+'"><sheetData>').encode())
            from itertools import chain
            for number, values in enumerate(chain((headers,),rows),1):
                if number > 1048576:
                    raise WorkbenchError(422,'EXPORT_TOO_LARGE','单张 Excel 工作表超出行数，请按维护日筛选')
                row = ET.Element('row',r=str(number))
                for index, value in enumerate(values):
                    value = '' if value is None else str(value)
                    if len(value)>32767 or XML_FORBIDDEN.search(value):
                        raise WorkbenchError(422,'INVALID_EXPORT_VALUE','数据超出 Excel 单元格范围')
                    cell = ET.SubElement(row,'c',r=f'{chr(65+index)}{number}',t='inlineStr')
                    ET.SubElement(ET.SubElement(cell,'is'),'t',{'xml:space':'preserve'}).text = value
                xml.write(ET.tostring(row,encoding='utf-8'))
            xml.write(f'</sheetData><autoFilter ref="A1:{chr(64+len(headers))}{number}"/></worksheet>'.encode())
    return out.getvalue()


def template_xlsx(rows):
    return tabular_xlsx(HEADERS,rows)
