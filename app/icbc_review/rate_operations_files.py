"""Balance input, branch identities and the three operations workbooks."""
import csv
import io
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from decimal import Decimal
from zipfile import ZIP_DEFLATED, ZipFile

from .rate_domain import PUBLIC_ALIASES, bank_key
from .rate_excel_styles import check_numeric, check_text_display, numeric_identifier
from .rate_files import (HEADERS, MAX_CELLS, MAX_ROWS, NS,
                         _read_xls, _read_xlsx, bounded_bytes, clean_filename, write_xlsx)

# 法人全称由监管总局的法人名单核对。辖区及具体支行仍取函件/余额原文。
LEGAL_NAMES_SOURCE = 'https://big5.nfra.gov.cn/chinese/docfile/2025/86c58b1ad810422c8fa6c6d0107f1626.pdf'
SYSTEM_BANKS_SOURCE = 'https://jrjg.ln.gov.cn/lnsdfjrjddlj/ywzq/yxybx/2026022614471054721/index.shtml'
MARKET_NAMES_SOURCE = 'https://www.chinamoney.com.cn/dqs/cm-s-notice-query/fileDownLoad.do?contentId=3234268&mode=save&priority=0'
# 货币网披露文件第5、6页及系统重要性银行名单。口语短名由本地
# rate_inst_alias.jsonl 补充；外部材料只说明法人，不证明任何支行层级。
SUZHOU_NAMES_SOURCE = 'https://www.suzhou.gov.cn/szsrmzf/zfbgswj/201211/0WA4KRY81IC9KL5PAF4Q4ETIDTONBKB3.shtml'
FUTIAN_NAMES_SOURCE = 'https://www.szft.gov.cn/bmxx_qt/gsl/xqjj/jrcs/content/post_4201467.html'
FIELDS = ('department', 'holder', 'product_code', 'account', 'opening_bank', 'rate', 'effective_date', 'institution')
QUARTER_FIELDS = tuple(f for f in FIELDS if f != 'holder') + ('updated_label',)
FORMAL_HEADERS = tuple('产品代码' if h == '产品账号' else h for h in HEADERS)
REPORTS = {'letter-results': (('部门', *FORMAL_HEADERS), FIELDS),
           'ledger': (('利率维护日', '部门', *FORMAL_HEADERS), ('business_date', *FIELDS)),
           'quarter': (('部门', '产品代码', '账号', '开户行', '利率%', '生效时间', '存款行', '是否更新'), QUARTER_FIELDS)}
BALANCE = ('投资组合代码', '投资品名称', '投资品类型', '币种', '投资品余额(元)', '投资品利率(%)')
MONEY = re.compile(r'[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?')


class BranchNames:
    """Expand a legal prefix and retain the entire branch path, including its city."""
    def __init__(self, matcher):
        self.names = defaultdict(set)
        for key, ids in matcher.names.items():
            for ident in ids:
                row = matcher.rows[ident]
                if row['level'] == 'HQ' and len(key) >= 2:
                    self.names[key].add(bank_key(row['name']))
        for alias, legal in PUBLIC_ALIASES.items():
            self.names[bank_key(alias)].add(legal)
        self.lengths = sorted({len(k) for k in self.names}, reverse=True)
        self.matcher = matcher

    def resolve(self, raw):
        key = bank_key(raw)
        if '支行' not in key:
            return ''
        found = set()
        for part in re.split(r'[^\w\u3400-\u9fff]+', key):
            start = 0
            while (stop := part.find('支行', start)) >= 0:
                block = part[start:stop + 2]
                start = stop + 2
                candidates = []
                for pos in range(len(block) - 2):
                    for size in self.lengths:
                        if size > len(block) - pos - 3:
                            continue
                        legal = self.names.get(block[pos:pos + size])
                        if legal:
                            for name in legal:
                                candidates.append(name + block[pos + size:])
                            break
                    if candidates:
                        break
                if candidates:
                    found.update(candidates)
                else:
                    match = self.matcher.match(block)
                    if match.get('matched') and '支行' in match['name']:
                        found.add(bank_key(match['name']))
                    else:
                        # A literal full bank plus branch can be absent from the seed.
                        if re.fullmatch(r'[\u3400-\u9fff]{2,25}银行[\u3400-\u9fff\w]{1,40}支行', block):
                            found.add(block)
                        else:
                            return ''
        return found.pop() if len(found) == 1 else ''


def _xlsx_rows(data, reader):
    for sheet, cells, _ in reader(data, raw_sheets=True):
        headers = None
        for number, record in sorted(cells.items()):
            row = [''] * (max(record, default=-1) + 1)
            for col, cell in record.items():
                raw,kind,fmt,fmt_id=(cell[k] for k in ('raw','kind','format','format_id'))
                label=headers[col] if headers and col<len(headers) else ''
                try:
                    if kind=='text':
                        if raw:check_text_display(fmt,fmt_id)
                    elif kind not in ('number','date'):
                        raise ValueError('不可读取的单元格')
                    elif label in ('投资组合代码','银行账号','产品账号','产品代码'):
                        raw=numeric_identifier(raw,fmt,fmt_id)
                    elif label==BALANCE[-1] or label in (BALANCE[-2],'应计利息余额(元)'):
                        role='rate' if label==BALANCE[-1] else 'amount'
                        if check_numeric(role,raw,fmt,fmt_id):
                            raw=format(Decimal(raw)*100,'f')
                        elif re.fullmatch(r'-?\d+\.0',raw):
                            raw=raw[:-2]
                    elif kind=='number':
                        if re.fullmatch(r'-?\d+\.0',raw):raw=raw[:-2]
                    elif kind!='date':
                        raise ValueError('不可读取的单元格')
                except ValueError as exc:
                    raise ValueError(f'{sheet} 第{number}行 {label or col+1}：{exc}') from exc
                row[col]=raw
            if headers is None and any(v.strip() for v in row):
                headers=[v.strip().replace('（','(').replace('）',')') for v in row]
            yield sheet, number, row


def _csv_rows(data):
    try:
        content = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        content = data.decode('gb18030')
    reader = csv.reader(io.StringIO(content, newline=''), strict=True)
    try:
        for row in reader:
            yield 'CSV', reader.line_num, row
    except csv.Error as exc:
        raise ValueError(f'CSV 第{reader.line_num}行格式有误') from exc


def cell_text(raw):
    return raw.strip().removeprefix("'").strip()


def file_rows(data, filename):
    bounded_bytes(data)
    extension = clean_filename(filename).lower().rsplit('.', 1)[-1]
    if extension == 'csv':
        records = _csv_rows(data)
    elif extension in ('xlsx', 'xls'):
        records = _xlsx_rows(data, _read_xlsx if extension == 'xlsx' else _read_xls)
    else:
        raise ValueError('此入口支持 CSV、XLS、XLSX')
    return records


def mapping_rows(data, filename):
    headers, result = {}, []
    for sheet, line, values in file_rows(data,filename):
        if not any(v.strip() for v in values):
            continue
        if sheet not in headers:
            keys = ['产品代码' if v.strip() == '产品账号' else v.strip() for v in values]
            if not {'户名','产品代码'} <= set(keys) or len(keys) != len(set(keys)):
                raise ValueError(f'{sheet} 产品对照缺少户名、产品代码或表头重复')
            headers[sheet] = keys
            continue
        keys = headers[sheet]
        if len(values)>len(keys) or len(result)>=MAX_ROWS:
            raise ValueError('产品对照行列超限')
        raw = dict(zip(keys,values))
        result.append(dict(holder=cell_text(raw.get('户名','')),account=cell_text(raw.get('银行账号','')),
                           product_code=cell_text(raw.get('产品代码','')),sheet=sheet,source_row=line))
    return result


def balance_rows(data, filename, branches):
    records = file_rows(data,filename)
    extension = clean_filename(filename).lower().rsplit('.',1)[-1]
    headers, rows, counts = {}, [], Counter()
    total_cells = 0
    for sheet, line, values in records:
        total_cells += len(values)
        if total_cells > MAX_CELLS or len(rows) >= MAX_ROWS:
            raise ValueError('余额表超过行列限制')
        if not any(v.strip() for v in values):
            counts['blank'] += 1
            continue
        if sheet not in headers:
            names = [v.strip().replace('（','(').replace('）',')') for v in values]
            if not set(BALANCE) <= set(names) or len(set(names)) != len(names):
                raise ValueError(f'{sheet} 余额表缺少必需列或含重复表头')
            headers[sheet] = names
            continue
        names = headers[sheet]
        if len(values) > len(names) or (extension == 'csv' and len(values) != len(names)):
            raise ValueError(f'{sheet} 第{line}行列数不符')
        raw = dict(zip(names, values + [''] * (len(names) - len(values))))
        product, name, kind, currency, amount, rate = (cell_text(raw[k]) for k in BALANCE)
        branch = branches.resolve(name)
        issues = []
        if not MONEY.fullmatch(amount) or len(amount) > 32:
            issues.append('BALANCE_INVALID')
            amount = None
        else:
            amount = Decimal(amount.replace(',', ''))
            if amount < 0:
                issues.append('BALANCE_NEGATIVE')
        if not branch:
            issues.append('BRANCH_REQUIRED')
        if not product or not currency:
            issues.append('BALANCE_IDENTITY_REQUIRED')
        if rate:
            try:
                rate = percent(rate)
            except ValueError:
                issues.append('BALANCE_RATE_INVALID')
        status = ('out_of_scope' if kind != '同业存款' else 'error' if issues else
                  'zero' if amount == 0 else 'positive')
        rows.append(dict(raw=raw, sheet=sheet, source_row=line, product_code=product,
                         branch=branch, currency=currency, rate=rate, amount=format(amount,'f') if amount is not None else None,
                         department=cell_text(raw.get('组合所属处室','')), status=status, issues=issues))
        counts[status] += 1
    if not headers:
        raise ValueError('余额表没有表头')
    return rows, dict(counts, total=len(rows))


def percent(raw):
    if not isinstance(raw, str) or not re.fullmatch(r'[+-]?(?:\d{1,12}(?:\.\d{1,16})?|\.\d{1,16})%?', raw.strip()):
        raise ValueError('利率须为明确的百分数')
    n = Decimal(raw.strip().rstrip('%'))
    return '0' if n == 0 else format(n.normalize(), 'f')


def report_xlsx(kind, items):
    headers, fields = REPORTS[kind]
    if len(items) > MAX_ROWS:
        raise ValueError('超过导出行数，请缩小筛选范围')
    sheet = ET.Element('worksheet', xmlns=NS)
    data = ET.SubElement(sheet, 'sheetData')
    for number, values in enumerate((headers, *(tuple((item.get('institution_display') or item.get(k)) if k == 'institution' and k not in item.get('annotation', {}).get('fields', {}) else item.get(k) for k in fields) for item in items)), 1):
        row = ET.SubElement(data, 'row', r=str(number))
        for col, value in enumerate(values):
            value = '' if value is None else str(value)
            if len(value) > 32767 or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', value):
                raise ValueError('导出单元格无效')
            cell = ET.SubElement(row, 'c', r=f'{chr(65+col)}{number}', t='inlineStr')
            ET.SubElement(ET.SubElement(cell, 'is'), 't', {'xml:space':'preserve'}).text = value
    ET.SubElement(sheet, 'autoFilter', ref=f'A1:{chr(64+len(headers))}{len(items)+1}')
    out = io.BytesIO()
    with ZipFile(io.BytesIO(write_xlsx([]))) as template, ZipFile(out, 'w', ZIP_DEFLATED) as archive:
        for name in template.namelist():
            archive.writestr(name, ET.tostring(sheet, encoding='utf-8') if name == 'xl/worksheets/sheet1.xml' else template.read(name))
    return out.getvalue()

