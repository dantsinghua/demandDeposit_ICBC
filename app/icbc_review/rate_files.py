"""Bounded local letter validation and spreadsheet I/O; no Office or network."""
from bisect import bisect_right
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import io
import posixpath
import re
import struct
import unicodedata
import warnings
import xml.etree.ElementTree as ET
from zipfile import ZipFile, BadZipFile, ZIP_DEFLATED

from .rate_excel_styles import (check_numeric, check_text_display, display_format, numeric_identifier,
                               biff_conditional_ranges, xlsx_styles, xlsx_style_defaults, xlsx_cell_format)
from .rate_domain import normalize_date, normalize_rate

MAX_BYTES = 16 * 1024 * 1024
MAX_EXPANDED = 64 * 1024 * 1024
MAX_ROWS = 20000
MAX_CELLS = 200000
NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
HEADERS = ('户名', '产品账号', '账号', '开户行', '利率%', '生效时间', '存款行')


def clean_filename(filename):
    if not isinstance(filename, str) or not filename.strip() or len(filename) > 240 or any(ord(c) < 32 for c in filename):
        raise ValueError('文件名无效')
    return filename.replace('\\', '/').rsplit('/', 1)[-1]


def bounded_bytes(data):
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
        raise ValueError('文件为空或超过16MB')


def validate_letter(data, filename):
    bounded_bytes(data)
    name = clean_filename(filename)
    suffix = name.lower().rsplit('.', 1)[-1]
    if suffix in ('xls', 'xlsx'):
        from .rate_excel_letter import extract_workbook
        extract_workbook(data, suffix)
        return suffix
    if name.lower().endswith('.docx') or data.startswith(b'PK\x03\x04'):
        from .rate_documents import validate_docx
        validate_docx(data)
        return 'docx'
    if data.startswith(b'%PDF-'):
        if not re.match(rb'%PDF-(?:1\.[0-7]|2\.0)', data) or b'%%EOF' not in data[-2048:] or re.search(rb'/Encrypt\b', data):
            raise ValueError('PDF不完整或已加密')
        return 'pdf'
    from PIL import Image
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if image.format not in ('PNG', 'JPEG', 'WEBP', 'BMP') or image.width * image.height > 40_000_000 or getattr(image, 'n_frames', 1) != 1:
                    raise ValueError('图片格式、帧数或尺寸不受支持')
                extension = {'PNG': 'png', 'JPEG': 'jpg', 'WEBP': 'webp', 'BMP': 'bmp'}[image.format]
                image.verify()
            with Image.open(io.BytesIO(data)) as image:
                image.load()
        return extension
    except (OSError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError('无法解码原件图片') from exc


def _xml(data):
    if b'\x00' in data or re.search(rb'<!\s*(?:DOCTYPE|ENTITY)', data, re.I):
        raise ValueError('XML不允许DTD或实体声明')
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError('Excel XML无效') from exc


def _local(tag):
    return tag.rsplit('}', 1)[-1]


def _column(ref):
    match = re.fullmatch(r'([A-Z]{1,3})([1-9]\d{0,6})', ref or '')
    if not match:
        raise ValueError('Excel单元格地址无效')
    col = 0
    for character in match[1]:
        col = col * 26 + ord(character) - 64
    if col > 256 or int(match[2]) > MAX_ROWS + 50:
        raise ValueError('Excel行列范围超过限制')
    return col - 1, int(match[2])


def _excel_date(raw, epoch1904=False):
    try:
        number = Decimal(raw)
        if not number.is_finite() or number != number.to_integral_value() or number < 0 or number > 2958465 or (not epoch1904 and number in (0,60)):
            raise ValueError('Excel日期存在歧义或含时间小数')
        base = datetime(1904, 1, 1) if epoch1904 else datetime(1899, 12, 31)
        days = int(number) - (1 if not epoch1904 and number > 60 else 0)
        return (base + timedelta(days=days)).strftime('%Y%m%d')
    except (InvalidOperation, OverflowError) as exc:
        raise ValueError('Excel日期无效') from exc


def excel_business_day(cell, epoch, *, allow_serial=True):
    raw,kind,fmt,fmt_id=cell
    value=raw.strip()
    if kind=='text':
        check_text_display(fmt,fmt_id)
    elif kind=='d':
        if re.fullmatch(r'\d{4}-\d\d-\d\dT00:00:00(?:\.0+)?',value):
            value=value[:10]
        if not re.fullmatch(r'\d{4}-\d\d-\d\d',value):
            raise ValueError('日期单元格不是 ISO 自然日')
        day=datetime.fromisoformat(value)
        base=datetime(1904,1,1) if epoch else datetime(1899,12,31)
        serial=(day-base).days+(not epoch and day>=datetime(1900,3,1))
        if display_format(fmt,fmt_id,str(serial))[0] not in ('plain','date'):
            raise ValueError('日期单元格未显示自然日')
    elif kind in ('date','number'):
        style,code=display_format(fmt,fmt_id,value)
        if style=='date':return _excel_date(value,epoch)
        if style!='plain' and not (style=='number' and re.fullmatch(r'0+',code)):
            raise ValueError('日期单元格未显示自然日或日期序号')
        value=re.sub(r'(?<=\d)\.0+$','',value)
    else:
        raise ValueError('日期单元格无效')
    if allow_serial and re.fullmatch(r'[0-9]{5}',value):
        return _excel_date(value,epoch)
    return value


def _format_flags(fmt, number_id=0):
    # Quoted literals and escaped percent signs are not unit evidence.
    stripped = re.sub(r'"[^"]*"|\\.', '', fmt).lower()
    return ('%' in stripped or number_id in (9, 10),
            number_id in (*range(14, 23), *range(45, 48)) or bool(re.search(r'y+|d+', stripped)))


def _numeric_percent_format(fmt, number_id, raw):
    # In legacy percent-headed editable tables escaped/literal percent signs
    # decorate a percent-points number. They never request multiplication.
    fmt=re.sub(r'"%[^"]*"|\\%', '', fmt)
    return check_numeric('rate',raw,fmt,number_id)


def _header(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value or '')))


def _extract_rows(sheets):
    rows, headers_found = [], False
    for name, cells, epoch1904 in sheets:
        header_row, mapping, header_unit = None, {}, 'auto'
        for rownum in sorted(cells)[:50]:
            found = {}
            for col, cell in cells[rownum].items():
                label = _header(cell['raw'])
                key = ('account' if label in ('账号', '银行账号', '银行账户', '账户账号') else
                       'rate' if label in ('利率', '利率%', '利率(%)', '年利率', '年利率%', '年利率(%)', '活期利率', '活期利率(%)') else
                       'effective_date' if label in ('生效时间', '生效日期', '起始日期') else None)
                if key:
                    if key in found:
                        raise ValueError('交易表存在重复字段表头')
                    found[key] = col
                    if key == 'rate':
                        header_unit = 'percent' if '%' in label else 'auto'
            if set(found) == {'account', 'rate', 'effective_date'}:
                header_row, mapping = rownum, found
                break
        if header_row is None:
            continue
        headers_found = True
        for rownum in sorted(cells):
            if rownum <= header_row:
                continue
            selected = {key: cells[rownum].get(col, {'raw': '', 'kind': 'text', 'format': '', 'format_id': 0}) for key, col in mapping.items()}
            if all(cell['raw'] in ('', None) for cell in selected.values()):
                continue
            row = {'source_row': rownum, 'source_sheet': name, 'unit': header_unit,
                   'source_values': {key: cell['raw'] for key, cell in selected.items()}}
            for key, cell in selected.items():
                raw = cell['raw']
                if cell['kind'] not in ('text', 'number', 'date'):
                    raise ValueError(f'第{rownum}行{key}包含错误值或非文本/数字')
                try:
                    value=str(raw) if raw is not None else ''
                    kind,fmt,fmt_id=cell['kind'],cell['format'],cell['format_id']
                    if kind=='text':check_text_display(fmt,fmt_id)
                    if key=='account' and kind!='text':
                        value=numeric_identifier(value,fmt,fmt_id)
                    elif key=='effective_date':
                        value=excel_business_day((value,kind,fmt,fmt_id),epoch1904,allow_serial=False)
                        value=normalize_date(value) or value
                    elif key=='rate' and kind!='text':
                        if check_numeric('rate',value,fmt,fmt_id):row['unit']='ratio'
                    row[key]=value
                except ValueError as exc:
                    label={'account':'账号','effective_date':'生效时间','rate':'利率'}[key]
                    raise ValueError(f'{name} 第{rownum}行 {label}：{exc}') from exc
            rows.append(row)
            if len(rows) > MAX_ROWS:
                raise ValueError('交易表超过20000行限制')
    if not headers_found or not rows:
        raise ValueError('交易表缺少账号/利率/生效时间表头，或没有交易记录')
    return rows


def _read_xlsx(data, raw_sheets=False):
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 1024 or len({entry.filename for entry in entries}) != len(entries):
                raise ValueError('Excel压缩包项目过多或重名')
            if sum(entry.file_size for entry in entries) > MAX_EXPANDED:
                raise ValueError('Excel解压体积超过64MB')
            parts = {}
            for entry in entries:
                name = entry.filename
                if '\\' in name or name.startswith('/') or '..' in name.split('/') or entry.flag_bits & 1:
                    raise ValueError('Excel压缩包路径或加密标记无效')
                if entry.file_size > 16 * 1024 * 1024 or entry.file_size > max(1, entry.compress_size) * 200:
                    raise ValueError('Excel压缩比或单项大小超过限制')
                if any(token in name.lower() for token in ('externallink', 'vbaproject', 'macrosheet', 'activex', 'embeddings/', 'connections', 'querytable')):
                    raise ValueError('Excel不允许外链、宏或嵌入对象')
                if name.endswith(('.xml', '.rels')):
                    root = _xml(archive.read(entry))
                    for element in root.iter():
                        tag = _local(element.tag)
                        if tag in ('f', 'definedName', 'externalReference', 'oleObject'):
                            raise ValueError('Excel不允许公式、外部引用或嵌入对象')
                        if tag == 'Relationship' and (element.get('TargetMode', '').lower() == 'external' or element.get('Target', '').startswith(('//', '\\\\')) or re.match(r'^[a-zA-Z][\w+.-]*:', element.get('Target', ''))):
                            raise ValueError('Excel不允许外链')
                        if 'macroenabled' in element.get('ContentType', '').lower():
                            raise ValueError('Excel不允许宏')
                    parts[name] = root
            if 'xl/workbook.xml' not in parts or 'xl/_rels/workbook.xml.rels' not in parts:
                raise ValueError('Excel缺少工作簿结构')
            workbook = parts['xl/workbook.xml']
            properties = next((element for element in workbook.iter() if _local(element.tag) == 'workbookPr'), None)
            epoch1904 = properties is not None and properties.get('date1904') in ('1', 'true')
            shared = [''.join(element.itertext()) for element in parts.get('xl/sharedStrings.xml', []) if _local(element.tag) == 'si']
            styles, formats, dxfs = xlsx_styles(parts.get('xl/styles.xml'))
            links = {element.get('Id'): element.get('Target') for element in parts['xl/_rels/workbook.xml.rels']}
            sheets, total_cells = [], 0
            for sheet in workbook.iter():
                if _local(sheet.tag) != 'sheet':
                    continue
                target = links.get(sheet.get('{' + REL + '}id'))
                if not target:
                    raise ValueError('Excel工作表关系缺失')
                path = posixpath.normpath(target.lstrip('/') if target.startswith('/') else posixpath.join('xl', target))
                if not path.startswith('xl/worksheets/') or path not in parts:
                    raise ValueError('Excel工作表路径无效')
                cells = {}
                defaults = xlsx_style_defaults(parts[path],dxfs)
                for cell in parts[path].iter():
                    if _local(cell.tag) != 'c':
                        continue
                    total_cells += 1
                    if total_cells > MAX_CELLS:
                        raise ValueError('Excel单元格超过限制')
                    col, rownum = _column(cell.get('r'))
                    if col in cells.setdefault(rownum, {}):
                        raise ValueError('Excel单元格地址重复')
                    kind = cell.get('t', 'n')
                    value = next((element.text or '' for element in cell if _local(element.tag) == 'v'), '')
                    if kind == 's':
                        try:
                            index = int(value)
                            if index < 0:
                                raise ValueError()
                            value = shared[index]
                        except (IndexError, ValueError) as exc:
                            raise ValueError('Excel共享文本索引无效') from exc
                        kind = 'text'
                    elif kind == 'inlineStr':
                        value = ''.join(element.text or '' for element in cell.iter() if _local(element.tag) == 't')
                        kind = 'text'
                    elif kind=='str':
                        kind = 'text'
                    elif kind == 'n':
                        kind = 'number' if value else 'text'
                    fmt,fmt_id=xlsx_cell_format(cell,rownum,col,defaults,styles,formats)
                    if kind=='d':
                        # Older consumers expect ISO calendar dates as text. Preserve their
                        # canonical date only after checking that the cell displays the day.
                        try:
                            value=excel_business_day((value,kind,fmt,fmt_id),epoch1904)
                            kind='text'
                        except ValueError:
                            kind='invalid'
                    cells[rownum][col] = {'raw': value, 'kind': kind, 'format': fmt, 'format_id': fmt_id}
                sheets.append((sheet.get('name', ''), cells, epoch1904))
            return sheets if raw_sheets else _extract_rows(sheets)
    except (BadZipFile, KeyError, OverflowError, ET.ParseError) as exc:
        raise ValueError('XLSX结构损坏或不受支持') from exc


class XlsReaderUnavailable(ValueError):
    """A supported binary workbook cannot be read because the local reader is missing."""


def _xls_filter_name(record, biff8):
    """A built-in _FilterDatabase backed by one local static range is data, not a calculation."""
    if len(record)<15:
        return False
    flags, _, name_length, formula_length = struct.unpack_from('<HBBH',record)
    if flags not in (0x20,0x21) or name_length!=1 or any(record[10:14]):
        return False
    if biff8:
        flags=record[14]
        if flags not in (0,1):
            return False
        name=record[15:16+flags]
        start=16+flags
    else:
        name=record[14:15]
        start=15
    expression=record[start:]
    if name not in (b'\r',b'\r\x00') or not expression or len(expression)!=formula_length:
        return False
    if not (expression[0] in (0x25,0x45,0x65) and len(expression)==9
            or expression[0] in (0x3b,0x5b,0x7b) and len(expression)==11):
        return False
    first,last,left,right=struct.unpack_from('<HHHH',expression,len(expression)-8)
    return first<=last and left<=right<256


def _read_xls(data, raw_sheets=False, *, workbench=False):
    bounded_bytes(data)
    if not data.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'):
        raise ValueError('XLS必须是有效OLE工作簿')
    try:
        import xlrd
        from xlrd.compdoc import CompDoc
    except ImportError as exc:
        raise XlsReaderUnavailable('本地XLS格式库xlrd未部署') from exc
    try:
        compound = CompDoc(data, logfile=io.StringIO())
        if any('vba' in node.name.lower() or node.name.lower() in ('macros', 'objectpool') for node in compound.dirlist):
            raise ValueError('XLS不允许宏或嵌入对象')
        stream = compound.get_named_stream('Workbook') or compound.get_named_stream('Book')
        if not stream:
            raise ValueError('XLS缺少工作簿流')
        offset, cell_count = 0, 0
        formulas = set()
        # xlrd maps undeclared custom format IDs to General. Retain BIFF8's
        # original XF format ID to detect that loss at the actual business cell.
        xf_formats=[]
        sheet_starts=[]
        numeric_cf_records=[]
        has_cf=False
        formula_area_count = 0
        first_sheet = None
        in_first = False
        parents = []
        biff8 = False
        while offset + 4 <= len(stream):
            record_offset = offset
            code, size = struct.unpack_from('<HH', stream, offset)
            offset += 4
            record = stream[offset:offset + size]
            if len(record) != size:
                raise ValueError('XLS记录损坏')
            if code in (0x0809,0x0409,0x0209,0x0009):
                if len(parents)>64:
                    raise ValueError('XLS工作表结构嵌套过深')
                parents.append(in_first)
                in_first = record_offset == first_sheet
                if record_offset==0 and len(record)>=2:
                    biff8 = struct.unpack_from('<H',record)[0] >= 0x0600
            elif code==0x000a:
                in_first=parents.pop() if parents else False
            if biff8 and code==0x00e0 and len(record)>=4:
                xf_formats.append(struct.unpack_from('<H',record,2)[0])
            if biff8 and code==0x0085 and len(record)>=6 and record[5]==0:
                sheet_starts.append(struct.unpack_from('<I',record)[0])
            if biff8 and code in (0x01b1,0x087a,0x087b):
                has_cf=True
                # xlrd 2.0.2 assumes no DXFNum block in legacy CF and asserts
                # on valid records containing one. Our range reader handles it.
                if code==0x01b1 and len(record)>=10 and struct.unpack_from('<I',record,6)[0] & (1<<25):
                    numeric_cf_records.append(record_offset)
            if code==0x0085 and len(record)>=6 and record[5]==0 and first_sheet is None:
                first_sheet=struct.unpack_from('<I',record)[0]
            if code in (0x002F,0x0023,0x0223) or (code in (0x0018,0x0218) and
                    not (workbench and _xls_filter_name(record,biff8))):
                raise ValueError('XLS不允许公式、命名公式、外链或加密')
            if code in (0x0006,0x0206,0x0406,0x0221,0x04BC) or workbench and code in (0x0236,0x0021):
                if not workbench:
                    raise ValueError('XLS不允许公式、命名公式、外链或加密')
                if in_first:
                    if len(record)<6:
                        raise ValueError('XLS公式位置无效')
                    if code in (0x0006,0x0206,0x0406):
                        row,col=struct.unpack_from('<HH',record)
                        if row>=MAX_ROWS+50 or col>=256:
                            raise ValueError('XLS公式单元格超过限制')
                        formulas.add((row,col))
                    else:
                        first,last,left,right=struct.unpack_from('<HHBB',record)
                        formula_area_count+=(last-first+1)*(right-left+1)
                        if first>last or left>right or last>=MAX_ROWS+50 or formula_area_count>MAX_CELLS:
                            raise ValueError('XLS共享公式范围无效')
                        formulas.update((r,col) for r in range(first,last+1) for col in range(left,right+1))
                    if len(formulas)>MAX_CELLS:
                        raise ValueError('XLS公式单元格超过限制')
            if code == 0x01AE and record[2:4] != b'\x01\x04':
                raise ValueError('XLS不允许外部工作簿')
            if code == 0x0085 and (len(record) < 6 or record[5] in (1, 6)):
                raise ValueError('XLS不允许宏表')
            if code == 0x0200 and len(record) >= 12 and (not workbench or in_first):
                last_row = struct.unpack_from('<I', record, 4)[0]
                last_col = struct.unpack_from('<H', record, 10)[0]
                if last_row > MAX_ROWS + 50 or last_col > 256:
                    raise ValueError('XLS声明的行列超过限制')
            if code in (0x0203, 0x0204, 0x0205, 0x0201, 0x027E, 0x00FD, 0x00BD, 0x00BE) and (not workbench or in_first):
                if len(record) < 6:
                    raise ValueError('XLS单元格记录损坏')
                rownum, col = struct.unpack_from('<HH', record)
                last_col = struct.unpack_from('<H', record, len(record) - 2)[0] if code in (0x00BD, 0x00BE) else col
                if rownum >= MAX_ROWS + 50 or not col <= last_col < 256:
                    raise ValueError('XLS单元格范围超过限制')
                cell_count += last_col - col + 1
                if cell_count > MAX_CELLS:
                    raise ValueError('XLS单元格超过限制')
            offset += size
        if workbench and (first_sheet is None or first_sheet+8>len(stream) or
                          struct.unpack_from('<H',stream,first_sheet)[0] not in (0x0809,0x0409,0x0209,0x0009) or
                          struct.unpack_from('<H',stream,first_sheet+6)[0]!=0x0010):
            raise ValueError('XLS缺少可核验的第一张工作表')
        reader_data=data
        if numeric_cf_records:
            reader_stream=bytearray(stream)
            for position in numeric_cf_records:
                struct.pack_into('<H',reader_stream,position,0xffff)
            reader_data=bytes(reader_stream)
        book = xlrd.open_workbook(file_contents=reader_data, formatting_info=True, on_demand=True, ragged_rows=True, logfile=io.StringIO())
        try:
            sheets, total = [], 0
            for sheet in ([book.sheet_by_index(0)] if workbench else book.sheets()):
                if sheet.nrows > MAX_ROWS + 50 or sheet.ncols > 256:
                    raise ValueError('XLS行列超过限制')
                if any(link.type != 'workbook' for link in sheet.hyperlink_list):
                    raise ValueError('XLS不允许外部或无法确认目标的超链接')
                cells = {}
                conditional=biff_conditional_ranges(stream,sheet_starts[sheet.number]) if has_cf else {}
                for rownum in range(sheet.nrows):
                    for col in range(sheet.row_len(rownum)):
                        cell = sheet.cell(rownum, col)
                        if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK) and not (
                                (raw_sheets and cell.ctype == xlrd.XL_CELL_BLANK) or
                                (workbench and (rownum,col) in formulas)):
                            continue
                        total += 1
                        if total > MAX_CELLS:
                            raise ValueError('XLS单元格超过限制')
                        kind = {xlrd.XL_CELL_TEXT: 'text', xlrd.XL_CELL_NUMBER: 'number', xlrd.XL_CELL_DATE: 'date'}.get(cell.ctype, 'invalid')
                        if raw_sheets and cell.ctype in (xlrd.XL_CELL_BOOLEAN, xlrd.XL_CELL_BLANK):
                            kind = 'b' if cell.ctype == xlrd.XL_CELL_BOOLEAN else 'text'
                        fmt_id = book.xf_list[cell.xf_index].format_key
                        if biff8 and cell.xf_index < len(xf_formats):
                            fmt_id=xf_formats[cell.xf_index]
                        if kind in ('number','date') and bisect_right(conditional.get(col,()),rownum+1)%2:
                            fmt_id=-2
                        fmt = book.format_map.get(fmt_id)
                        value=str(cell.value)
                        if workbench:
                            if cell.ctype==xlrd.XL_CELL_ERROR:
                                kind='e'
                                value=xlrd.error_text_from_code.get(cell.value,'#ERROR!')
                            elif (rownum,col) in formulas:
                                kind='formula'
                            elif kind in ('date','number') and cell.value.is_integer():
                                value=str(int(cell.value))
                        cells.setdefault(rownum + 1, {})[col] = {'raw': value, 'kind': kind,
                            'format': fmt.format_str if fmt else '', 'format_id': fmt_id}
                sheets.append((sheet.name, cells, book.datemode == 1))
            return sheets if raw_sheets else _extract_rows(sheets)
        finally:
            book.release_resources()
    except (ValueError, ImportError):
        raise
    except Exception as exc:
        raise ValueError('XLS文件损坏或格式不受支持') from exc


def workbench_xls_table(raw):
    """Return the verified first worksheet in the same cell shape as the balance XLSX reader."""
    sheet, cells, epoch1904 = _read_xls(raw,raw_sheets=True,workbench=True)[0]
    records=[]
    empty=('', 'text', '', 0)
    for n,row in sorted(cells.items()):
        values=[empty]*(max(row,default=-1)+1)
        for i,c in row.items():
            values[i]=(c['raw'],c['kind'],c['format'],c['format_id'])
        records.append((n,values))
    return sheet,epoch1904,records


def read_transactions(data, filename):
    bounded_bytes(data)
    name = clean_filename(filename).lower()
    if name.endswith('.xlsx'):
        return _read_xlsx(data)
    if name.endswith('.xls'):
        return _read_xls(data)
    raise ValueError('交易表只支持XLS或XLSX')


def _transaction_field(label):
    label = _header(label)
    if label in ('账号', '银行账号', '银行账户', '账户账号'):
        return 'account'
    if label in ('利率', '利率%', '利率(%)', '年利率', '年利率%', '年利率(%)', '活期利率', '活期利率(%)'):
        return 'rate'
    if label in ('生效时间', '生效日期', '起始日期'):
        return 'effective_date'
    return None


def transaction_values(row):
    """Validate working values without OCR glyph guesses or business comparison."""
    errors, normalized = [], {'unit': 'percent', 'source_row': row['source_row'], 'source_sheet': row['sheet']}
    for field in ('account', 'rate', 'effective_date'):
        ids = row['_mapping'][field]
        if len(ids) != 1:
            errors.append(f'{field}: 核心字段表头重复，不能猜测使用哪一列')
            normalized[field] = ''
            continue
        ident = ids[0]
        raw = row['cells'][ident]
        cell = row['_source_cells'][ident]
        edited = ident in row.get('_edited', [])
        try:
            if not edited and cell['kind'] not in ('text', 'number', 'date'):
                raise ValueError('Excel单元格含错误值或不支持的类型')
            value = unicodedata.normalize('NFKC', raw).strip()
            if not edited and cell['kind']=='text':
                check_text_display(cell['format'],cell['format_id'])
            if field == 'account':
                if not edited and cell['kind'] in ('number','date'):
                    value = numeric_identifier(raw,cell['format'],cell['format_id'])
                value = re.sub(r'[\s\-‐‑–—_]+', '', value)
                if not re.fullmatch('[0-9]{1,80}', value):
                    raise ValueError('账号缺失或不是可靠的数字文本')
            elif field == 'effective_date':
                if not edited:
                    value=excel_business_day((raw,cell['kind'],cell['format'],cell['format_id']),row['_epoch1904'],allow_serial=False)
                value = normalize_date(value)
                if not value:
                    raise ValueError('生效时间缺失或无法标准化')
            else:
                if not edited and ident in row.get('_rate_errors', {}):
                    raise ValueError(row['_rate_errors'][ident])
                value = _strict_rate(value, 'percent')
            normalized[field] = value
        except ValueError as exc:
            errors.append(f'{field}: {exc}')
            normalized[field] = ''
    row['read_warnings'] = []
    related = set(row.get('_informational', []))
    for ident, cell in row['_source_cells'].items():
        if cell['kind'] not in ('text', 'number', 'date', 'b') and ident not in row.get('_edited', []):
            target = row['read_warnings'] if ident in related else errors
            target.append(f'{ident}: Excel单元格含错误值或不支持的类型')
    row['read_errors'] = list(dict.fromkeys(errors))
    row['read_status'] = 'unrecognized' if errors else 'recognized'
    row['_normalized'] = normalized
    return row


def _strict_rate(raw, unit):
    value = unicodedata.normalize('NFKC', raw).strip()
    if not re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\s*%?', value):
        raise ValueError('利率缺失或不是可靠的数值')
    result = normalize_rate(value, unit)
    if result['status'] != 'valid':
        raise ValueError('利率数值超限或无效')
    return result['value']


def read_transaction_table(data, filename):
    """Full source columns for the editable panel; legacy batches keep their units."""
    bounded_bytes(data)
    name = clean_filename(filename).lower()
    if name.endswith('.xlsx'):
        sheets = _read_xlsx(data, raw_sheets=True)
    elif name.endswith('.xls'):
        sheets = _read_xls(data, raw_sheets=True)
    else:
        raise ValueError('交易表只支持XLS或XLSX')
    columns, rows, layouts = [], [], {}
    for sheet, cells, epoch1904 in sheets:
        if not any(cell['raw'] not in ('', None) for row in cells.values() for cell in row.values()):
            continue
        header_row, mapping = None, {}
        for number in sorted(cells)[:50]:
            found = {'account': [], 'rate': [], 'effective_date': []}
            for col, cell in cells[number].items():
                field = _transaction_field(cell['raw'])
                if field:
                    found[field].append(col)
            if all(found.values()):
                header_row, mapping = number, found
                break
        if header_row is None:
            raise ValueError(f'工作表{sheet}缺少账号/利率/生效时间表头')
        width = max((max(row, default=-1) for number, row in cells.items() if number >= header_row), default=-1) + 1
        names = tuple(str(cells[header_row].get(col, {}).get('raw', '')) for col in range(width))
        if names not in layouts:
            ids = []
            for original in names:
                ident = f'c{len(columns)}'
                is_rate = _transaction_field(original) == 'rate'
                columns.append({'id': ident, 'name': '利率(%)' if is_rate else original,
                                'original_name': original, 'is_rate': is_rate})
                ids.append(ident)
            layouts[names] = ids
        ids = layouts[names]
        for number in sorted(cells):
            if number <= header_row or not any(cell['raw'] not in ('', None) for cell in cells[number].values()):
                continue
            source = {ids[col]: cells[number].get(col, {'raw': '', 'kind': 'text', 'format': '', 'format_id': 0}) for col in range(width)}
            original = {ident: str(cell['raw']) if cell['raw'] is not None else '' for ident, cell in source.items()}
            row = {'cells': dict(original), 'original_cells': original, 'source_row': number, 'sheet': sheet,
                   '_mapping': {field: [ids[col] for col in indexes] for field, indexes in mapping.items()},
                   '_informational': [ids[col] for col in range(width) if _header(names[col]) == '关联方类型'],
                   '_source_cells': source, '_epoch1904': epoch1904, '_edited': [], '_rate_errors': {}}
            for col in mapping['rate']:
                ident, cell = ids[col], source[ids[col]]
                unit = 'percent' if '%' in _header(names[col]) else 'ratio'
                try:
                    if cell['kind'] in ('number', 'date') and _numeric_percent_format(cell['format'], cell['format_id'], original[ident]):
                        unit = 'ratio'
                    row['cells'][ident] = _strict_rate(original[ident], unit)
                except ValueError as exc:
                    row['_rate_errors'][ident] = str(exc)
            rows.append(transaction_values(row))
            if len(rows) > MAX_ROWS:
                raise ValueError('交易表超过20000行限制')
    if not rows:
        raise ValueError('交易表没有交易记录')
    # Bound the rectangular response, including dissimilar worksheet layouts.
    if len(columns) * len(rows) > MAX_CELLS:
        raise ValueError('合并工作表后的单元格超过限制')
    for row in rows:
        for column in columns:
            row['cells'].setdefault(column['id'], '')
            row['original_cells'].setdefault(column['id'], '')
    return {'columns': columns, 'rows': rows}


def write_xlsx(rows):
    """All seven cells are explicit strings, including leading-zero identifiers."""
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise ValueError('导出行数无效')
    if any('CONDITIONAL_RATE_REVIEW_REQUIRED' in row.get('issues', []) for row in rows):
        raise ValueError('CONDITIONAL_RATE_REVIEW_REQUIRED：七列导出无法保留金额或支取条件，请核对原件')
    if any(row.get('issues') or row.get('status') == 'needs_review' for row in rows):
        raise ValueError('当前有效函存在身份、版本或利率问题，请先复核再导出')
    worksheet = ET.Element('worksheet', xmlns=NS)
    sheet_data = ET.SubElement(worksheet, 'sheetData')
    values = [HEADERS] + [tuple(row.get(key, '') for key in ('holder', 'product_code', 'account', 'opening_bank', 'rate', 'effective_date', 'institution')) for row in rows]
    for rownum, values_row in enumerate(values, 1):
        row = ET.SubElement(sheet_data, 'row', r=str(rownum))
        for col, value in enumerate(values_row):
            text = str(value) if value is not None else ''
            if len(text) > 32767 or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', text):
                raise ValueError('导出单元格文字无效')
            cell = ET.SubElement(row, 'c', r=f'{chr(65 + col)}{rownum}', t='inlineStr')
            inline = ET.SubElement(cell, 'is')
            ET.SubElement(inline, 't', {'xml:space': 'preserve'}).text = text
    output = io.BytesIO()
    with ZipFile(output, 'w', compression=ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
        archive.writestr('_rels/.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        archive.writestr('xl/workbook.xml', '<workbook xmlns="' + NS + '" xmlns:r="' + REL + '"><sheets><sheet name="活期利率" sheetId="1" r:id="rId1"/></sheets></workbook>')
        archive.writestr('xl/_rels/workbook.xml.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        archive.writestr('xl/worksheets/sheet1.xml', ET.tostring(worksheet, encoding='utf-8', xml_declaration=True))
    return output.getvalue()
