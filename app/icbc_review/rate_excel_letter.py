"""Read native cells from an uploaded bank letter, independent of transaction inputs."""
import re
import unicodedata
from .rate_domain import normalize_date
from .rate_files import (_excel_date, _format_flags, _numeric_percent_format, _read_xls,
                         _read_xlsx, _strict_rate, bounded_bytes)
from .rate_ocr import LABELS, _account_fields, _segments

COLUMNS = {label: field for field, labels in LABELS.items() for label in labels}
COLUMNS.update({
    '利率': 'rate', '利率%': 'rate', '利率(%)': 'rate', '年利率': 'rate', '年利率%': 'rate',
    '生效日期': 'effective_date', '生效时间': 'effective_date', '起始日期': 'effective_date',
    '截止日期(不含)': 'end_date_exclusive', '截止日(不含)': 'end_date_exclusive',
    '存款行': 'institution', '落款银行': 'institution', '落款机构': 'institution',
    '适用条件': 'condition', '条件': 'condition',
})


def _label(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value))).rstrip(':')


def _text(cell, field, epoch):
    raw = str(cell['raw']).strip()
    kind = cell['kind']
    if kind not in ('text', 'number', 'date'):
        raise ValueError('函件字段含无法读取的单元格')
    if field in ('effective_date', 'end_date_exclusive') and raw:
        if kind == 'date' or kind == 'number' and _format_flags(cell['format'], cell['format_id'])[1]:
            return _excel_date(raw, epoch)
        day = normalize_date(raw.removesuffix('.0') if kind == 'number' else raw)
        if not day:
            raise ValueError('函件日期无效')
        return day
    if kind == 'number' and field in ('account', 'product_code', 'cnaps'):
        if not re.fullmatch(r'\d{1,15}(?:\.0+)?', raw):
            raise ValueError('数字标识符精度不可确认，须用文本保存')
        digits = raw.split('.')[0]
        if re.fullmatch('0+', cell['format']):
            return digits.zfill(len(cell['format']))
        if cell['format'] not in ('', 'General', '@'):
            raise ValueError('标识符格式无法无损读取，须用文本保存')
        return digits
    return raw


def _segment(values, cell, label):
    start = values.get('effective_date', '')
    end = values.get('end_date_exclusive', '')
    raw = values.get('rate', '')
    if not start or not raw or end and end <= start:
        raise ValueError('利率段缺失或起止区间无效')
    unit = 'percent' if '%' in label or raw.endswith(('%', '％')) else 'auto'
    if cell['kind'] == 'number' and _numeric_percent_format(cell['format'], cell['format_id'], raw):
        unit = 'ratio'
    segment = {'effective_date': start, 'rate_raw': raw, 'rate_unit': unit}
    if unit != 'auto':
        segment.update(rate_raw=_strict_rate(raw, unit), rate_unit='percent')
    if end:
        segment['end_date_exclusive'] = end
    if values.get('condition'):
        segment.update(raw_clause=values['condition'], requires_review=True,
                       condition_kind='nonrenewal' if '未续签' in values['condition'] else 'conditional')
    return segment


def extract_workbook(data, extension):
    bounded_bytes(data)
    sheets = (_read_xls if extension == 'xls' else _read_xlsx)(data, raw_sheets=True)
    accounts, institutions, evidence, warnings = {}, set(), [], []
    for sheet_no, (sheet, rows, epoch) in enumerate(sheets):
        fields, current_people, terms, row_evidence = {}, {}, [], []
        header_rate = ''
        for line, cells in sorted(rows.items()):
            used = {col: c for col, c in cells.items() if str(c['raw']).strip()}
            if not used:
                continue
            labels = {col: _label(c['raw']) for col, c in used.items()}
            columns = {col: COLUMNS[s] for col, s in labels.items() if s in COLUMNS}
            if {'holder', 'account'} <= set(columns.values()):
                if len(set(columns.values())) != len(columns):
                    raise ValueError(f'{sheet} 第{line}行重复的函件字段')
                fields = columns
                header_rate = next((labels[c] for c, k in fields.items() if k == 'rate'), '')
                continue
            text = ' '.join(str(c['raw']).strip() for c in used.values())
            if len(used) <= 2 and re.match(r'^(?:存款行|落款机构|落款银行)\s*[:：\s]', text):
                institutions.add(re.split(r'[:：\s]+', text, maxsplit=1)[1].strip())
                continue
            if len(used) == 1 and re.search('上述账户|以上账户|前述账户|全部账户|所有账户', text):
                terms.append((line,text))
                continue
            if not fields:
                if '利率函' in text and len(used)==1:
                    continue
                raise ValueError(f'{sheet} 第{line}行未找到银行函户名和账号表头')
            try:
                values = {field: _text(used[col], field, epoch) for col,field in fields.items() if col in used}
                if not values.get('holder') or not re.fullmatch(r'[0-9]{1,80}', values.get('account','')):
                    raise ValueError('户名或银行账号不完整')
                parsed = _account_fields(values, sheet_no)
                key = parsed['account']
                if key in accounts and any(accounts[key][k] != parsed[k] for k in ('holder','opening_bank','product_code')):
                    raise ValueError('同一账号的户名、开户行或产品代码不一致')
                person = accounts.setdefault(key,parsed)
                current_people[key] = person
                if values.get('institution'):
                    institutions.add(values['institution'])
                if 'rate' in values or 'effective_date' in values:
                    rc = next((used[c] for c,k in fields.items() if k=='rate' and c in used), None)
                    if not rc:
                        raise ValueError('本行缺少利率')
                    seg = _segment(values,rc,header_rate)
                    seg.update(source_sheet=sheet,source_row=line)
                    if seg['rate_unit']=='auto':
                        warnings.append(f'{sheet} 第{line}行利率单位待确认')
                    person['segments'].append(seg)
                row_evidence.append({'row':line,'values':values})
            except ValueError as exc:
                raise ValueError(f'{sheet} 第{line}行：{exc}') from exc
        if terms and not current_people:
            raise ValueError(f'{sheet} 共同条款未关联到账户名单')
        for line, text in terms:
            segments, issues = _segments(text, list(current_people.values()))
            if not segments or any(len(s.get('_scope',[])) != len(current_people) for s in segments):
                raise ValueError(f'{sheet} 第{line}行共同条款适用范围不明确')
            warnings.extend(issues)
            for person in current_people.values():
                for s in segments:
                    person['segments'].append({**{k:v for k,v in s.items() if k!='_scope'},'source_sheet':sheet,'source_row':line})
        if row_evidence:
            evidence.append({'sheet':sheet,'rows':row_evidence,'common_clauses':terms})
    if not accounts or len(accounts)>500 or any(len(a['segments'])>200 for a in accounts.values()):
        raise ValueError('银行函须含1–500个账户，每个账户最多200个利率段')
    if len(institutions)>1:
        raise ValueError('同一银行函含不同落款机构，请按签发机构分开上传')
    if any(not a['segments'] for a in accounts.values()):
        warnings.append('部分账户缺少利率段，须核对原件')
    return ({'source_format':extension,'sheets':evidence}, {
        'is_template':True,'institution':next(iter(institutions),''),'stamp_present':None,
        'signed_date':'','accounts':list(accounts.values()),'warnings':list(dict.fromkeys(warnings)),
        'unresolved_clauses':[],
    })
