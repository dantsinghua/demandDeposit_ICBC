"""Resolve Excel display formats before interpreting a cell as a business field."""

import re
from bisect import bisect_right
from decimal import Decimal, InvalidOperation
from functools import lru_cache


# Standard Excel number formats can be referenced without a numFmt record.
BUILTIN = {
    0: 'General',
    1: '0',
    2: '0.00',
    3: '#,##0',
    4: '#,##0.00',
    5: '$#,##0_);($#,##0)',
    6: '$#,##0_);[Red]($#,##0)',
    7: '$#,##0.00_);($#,##0.00)',
    8: '$#,##0.00_);[Red]($#,##0.00)',
    9: '0%',
    10: '0.00%',
    11: '0.00E+00',
    12: '# ?/?',
    13: '# ??/??',
    14: 'm/d/yy',
    15: 'd-mmm-yy',
    16: 'd-mmm',
    17: 'mmm-yy',
    18: 'h:mm AM/PM',
    19: 'h:mm:ss AM/PM',
    20: 'h:mm',
    21: 'h:mm:ss',
    22: 'm/d/yy h:mm',
    37: '#,##0_);(#,##0)',
    38: '#,##0_);[Red](#,##0)',
    39: '#,##0.00_);(#,##0.00)',
    40: '#,##0.00_);[Red](#,##0.00)',
    41: '_(* #,##0_);_(* (#,##0);_(* "-"_);_(@_)',
    42: '_($* #,##0_);_($* (#,##0);_($* "-"_);_(@_)',
    43: '_(* #,##0.00_);_(* (#,##0.00);_(* "-"??_);_(@_)',
    44: '_($* #,##0.00_);_($* (#,##0.00);_($* "-"??_);_(@_)',
    45: 'mm:ss',
    46: '[h]:mm:ss',
    47: 'mmss.0',
    48: '##0.0E+0',
    49: '@',
}
# zh-CN display strings for regional built-ins, per ISO 29500 numFmt.
# If only year/month or month/day are displayed, no complete date is visible.
BUILTIN.update(
    {
        27: 'yyyy年m月',
        28: 'm月d日',
        29: 'm月d日',
        30: 'm-d-yy',
        31: 'yyyy年m月d日',
        32: 'h时mm分',
        33: 'h时mm分ss秒',
        34: '上午/下午h时mm分',
        35: '上午/下午h时mm分ss秒',
        36: 'yyyy年m月',
        50: 'yyyy年m月',
        51: 'm月d日',
        52: 'yyyy年m月',
        53: 'm月d日',
        54: 'm月d日',
        55: '上午/下午h时mm分',
        56: '上午/下午h时mm分ss秒',
        57: 'yyyy年m月',
        58: 'm月d日',
    }
)

# Excel separates positive, negative, zero and text sections with unescaped
# semicolons. Keep literal tokens intact so a currency/unit label cannot vanish.
TOKEN = re.compile(r'"[^"]*"|\\.|_.|\*.|\[[^\]]*\]|[^"\\_*\[;]+|;', re.S)
COLOR = re.compile(r'Black|Blue|Cyan|Green|Magenta|Red|White|Yellow|Color(?:[1-9]|[1-4][0-9]|5[0-6])', re.I)
CURRENCY = re.compile(r'[$¥￥€£₩₹]|CNY|RMB|USD|EUR|HKD|GBP|JPY|人民币|元', re.I)
NUMBER = re.compile(r'[+-]?\(?[0#]+(?:,[0#]{3})*(?:\.[0#]+)?(?:[Ee][+-]?[0#]+)?(%?)\)?')
DATE_FIELD = re.compile(r'am/pm|a/p|a{3,4}|y+|m+|d+|h+|s+|e+|g+|b+|\[(?:h+|m+|s+)\]', re.IGNORECASE)
DATE_SEPARATORS = re.compile(r'[年月日时分秒点上午下午/.,:\s\-()0]*')


def _date_kind(code):
    if not DATE_SEPARATORS.fullmatch(DATE_FIELD.sub('', code)):
        return None
    fields = DATE_FIELD.findall(code.lower())
    if not any(f[0] in 'ymdhs[' for f in fields):
        return None
    # Single/double m is a minute after hours or before seconds. Named months
    # use mmm/mmmm; mmmmm only prints an initial shared by several months.
    month = any(
        field in ('mmm', 'mmmm') or (
            field in ('m', 'mm')
            and not (i and fields[i - 1].strip('[]').startswith('h'))
            and not (i + 1 < len(fields) and fields[i + 1].strip('[]').startswith('s'))
        )
        for i, field in enumerate(fields)
    )
    day = 'd' in fields or 'dd' in fields  # ddd/dddd print the weekday.
    return 'date' if day and month and any(f.startswith('y') for f in fields) else 'time_or_partial_date'


@lru_cache(maxsize=512)
def _sections(fmt):
    if not fmt or len(fmt) > 1024:
        raise ValueError('Excel 数字格式缺失或过长')
    sections = [[]]
    pos = 0
    for m in TOKEN.finditer(fmt):
        if m.start() != pos:
            raise ValueError('Excel 数字格式不完整')
        pos = m.end()
        if m[0] == ';':
            sections.append([])
        else:
            sections[-1].append(m[0])
    if pos != len(fmt) or len(sections) > 4:
        raise ValueError('Excel 数字格式不完整或段数无效')
    return sections


def _active(fmt, raw):
    if len(raw) > 120:
        raise ValueError('Excel 数值过长')
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError('Excel 数值无效') from exc
    if not value.is_finite():
        raise ValueError('Excel 数值无效')
    sections = _sections(fmt)
    if any(t.startswith(('[<', '[>', '[=')) for section in sections[:3] for t in section):
        raise ValueError('Excel 条件格式的显示单位无法确认')
    idx = 1 if value < 0 and len(sections) > 1 else 2 if value == 0 and len(sections) > 2 else 0
    return sections[idx], value


def check_text_display(fmt, fmt_id):
    sections = _sections(fmt or BUILTIN.get(fmt_id, ''))
    if len(sections) == 4 or any('@' in t for t in sections[0]):
        selected = sections[3] if len(sections) == 4 else sections[0]
        code = ''.join(t for t in selected if not t.startswith(('_', '*')) and not COLOR.fullmatch(t.strip('[]')))
        if code.strip() != '@':
            raise ValueError('文本单元格的显示格式隐藏或改变了原值')


def display_format(fmt, fmt_id, raw):
    """Classify only the section Excel displays for this particular number."""
    if fmt_id == -2:
        raise ValueError('条件格式可能改变此单元格的显示单位')
    fmt = fmt or BUILTIN.get(fmt_id, '')
    tokens, value = _active(fmt, raw)
    code = []
    date_code = []
    money = False
    literal_units = []
    for token in tokens:
        if token.startswith('_') or token.startswith('*') and token[1:].isspace():
            continue
        if token.startswith('*'):
            raise ValueError('Excel 重复填充字符可能改变显示数值')
        if token.startswith('['):
            tag = token[1:-1]
            if COLOR.fullmatch(tag):
                continue
            locale = re.fullmatch(r'\$([^-]*)(?:-(?:[0-9a-f]+|[a-z]{2,3}(?:-[a-z0-9]{2,8})*))?', tag, re.I)
            if locale:
                if locale[1] and not CURRENCY.fullmatch(locale[1]):
                    raise ValueError('Excel 格式含无法确认的货币或单位')
                money |= bool(locale[1])
                continue
            if not re.fullmatch(r'[hms]+', tag, re.I):
                raise ValueError('Excel 数字格式含未知标记')
        if token.startswith(('"', '\\')):
            literal = token[1:-1] if token.startswith('"') else token[1:]
            if CURRENCY.fullmatch(literal.strip()):
                money = True
            elif re.fullmatch(r'[\s/.:年月日时分秒()\-]*', literal):
                code.append(literal)
            else:
                literal_units.append(literal)
            continue
        code.append(token)
        date_code.append(token)
    effective = ''.join(code).strip()
    # A quoted/escaped field letter, a locale tag or a padding character
    # never supplies a calendar component. Keep field runs on each side distinct.
    date_kind = _date_kind(' '.join(date_code))
    if date_kind and not money and all(re.fullmatch(r'[ymdhst]+', s, re.IGNORECASE) for s in literal_units):
        return date_kind, effective
    if literal_units:
        raise ValueError('Excel 显示包含额外文字或单位')
    if effective.lower() in ('general', '@') and not money:
        return 'plain', effective
    if date_kind and money:
        raise ValueError('Excel 混用日期和货币单位')
    effective = re.sub(r'\s+', '', effective)
    if CURRENCY.search(effective):
        money = True
        effective = CURRENCY.sub('', effective)
    if not value and re.fullmatch(r'-\?*', effective) and len(_sections(fmt)) >= 3:
        if display_format(fmt, fmt_id, '1')[0] in ('plain', 'number', 'currency'):
            return 'accounting', effective
    match = NUMBER.fullmatch(effective)
    if match and value > 0 and effective.startswith(('-', '(')):
        raise ValueError('Excel 显示符号与数值符号不符')
    if match and not value and '0' not in effective:
        raise ValueError('Excel 数字格式隐藏零值')
    if not match or money and match[1]:
        raise ValueError('Excel 数字格式隐藏或缩放数值，或其单位无法确认')
    return ('currency' if money else 'percent' if match[1] else 'number'), effective


def numeric_identifier(raw, fmt, fmt_id):
    kind, code = display_format(fmt, fmt_id, raw)
    if not re.fullmatch(r'[0-9]{1,15}(?:\.0+)?', raw):
        raise ValueError('数值标识精度无法确认，请保存为文本')
    digits = raw.partition('.')[0]
    if kind == 'plain':
        return digits
    if kind == 'number' and re.fullmatch(r'0{1,256}', code):
        return digits.zfill(len(code))
    raise ValueError('数值标识显示格式无法无损还原，请使用文本')


def check_numeric(role, raw, fmt, fmt_id):
    kind, _ = display_format(fmt, fmt_id, raw)
    allowed = ('plain', 'number', 'percent') if role == 'rate' else ('plain', 'number', 'currency', 'accounting')
    if kind not in allowed:
        raise ValueError('利率单元格的显示单位无效' if role == 'rate' else '金额单元格的显示单位无效')
    return kind == 'percent'


def _name(node):
    return node.tag.rsplit('}', 1)[-1]


def conditional_ranges(rectangles):
    """Index source rows by column without materializing whole-column cell ranges."""
    by_col = {}
    entries = 0
    for first, last, left, right in rectangles:
        if first > last or left > right:
            raise ValueError('Excel 条件格式范围无效')
        for col in range(left, min(256, right + 1)):
            entries += 1
            if entries > 200000:
                raise ValueError('Excel 条件格式范围过多')
            by_col.setdefault(col, []).append((first, last))
    for col, spans in by_col.items():
        merged = []
        for first, last in sorted(spans):
            if merged and first <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(last, merged[-1][1]))
            else:
                merged.append((first, last))
        by_col[col] = [p for first, last in merged for p in (first, last + 1)]
    return by_col


def _a1(address):
    m = re.fullmatch(r'\$?([A-Z]{1,3})\$?([1-9]\d{0,6})', address)
    if not m:
        raise ValueError('Excel 条件格式范围无效')
    col = 0
    for c in m[1]:
        col = col * 26 + ord(c) - 64
    return int(m[2]), col - 1


def _number_rule(rule, dxfs):
    if any(_name(n) == 'numFmt' for n in rule.iter()):
        return True
    if 'dxfId' not in rule.attrib:
        return False
    index = int(rule.get('dxfId'))
    return not 0 <= index < len(dxfs) or dxfs[index]


def xlsx_styles(root):
    """Resolve cell XF number formats including inheritance from a named style."""
    if root is None:
        return [0], dict(BUILTIN), []
    formats = dict(BUILTIN)
    elements = {_name(x): x for x in root}
    for n in elements.get('numFmts', ()):
        if _name(n) == 'numFmt':
            formats[int(n.get('numFmtId'))] = n.get('formatCode', '')
    parents = [int(x.get('numFmtId', '0')) for x in elements.get('cellStyleXfs', ())]
    styles = []
    for xf in elements.get('cellXfs', ()):
        fmt = xf.get('numFmtId')
        if fmt is None or xf.get('applyNumberFormat') in ('0', 'false'):
            parent = int(xf.get('xfId', '0'))
            if parents and not 0 <= parent < len(parents):
                raise ValueError('Excel 父样式索引无效')
            fmt = parents[parent] if parents else 0
        styles.append(int(fmt))
    dxfs = [any(_name(n) == 'numFmt' for n in dxf) for dxf in elements.get('dxfs', ())]
    return styles or [0], formats, dxfs


def xlsx_style_defaults(sheet, dxfs):
    """Column and row defaults apply when no style is specified for the cell."""
    columns = {}
    rows = {}
    rectangles = []
    formulas = []
    for n in sheet.iter():
        tag = _name(n)
        if tag == 'col' and 'style' in n.attrib:
            first, last = int(n.get('min')), int(n.get('max'))
            if not 1 <= first <= last <= 16384:
                raise ValueError('Excel 列样式范围无效')
            for col in range(first - 1, min(256, last)):
                columns[col] = n.get('style')
        elif tag == 'row' and 's' in n.attrib and n.get('customFormat', '1') not in ('0', 'false'):
            rows[int(n.get('r'))] = n.get('s')
        elif tag == 'f' and 'ref' in n.attrib:
            start, _, end = n.get('ref').partition(':')
            first, left = _a1(start)
            last, right = _a1(end or start)
            formulas.append((first, last, left, right))
        elif tag == 'conditionalFormatting' and any(
            _number_rule(rule, dxfs) for rule in n if _name(rule) == 'cfRule'
        ):
            sqref = n.get('sqref') or next((x.text for x in n if _name(x) == 'sqref'), None)
            if not sqref:
                raise ValueError('Excel 缺少条件格式范围')
            for ref in sqref.split():
                start, _, end = ref.partition(':')
                first, left = _a1(start)
                last, right = _a1(end or start)
                rectangles.append((first, last, left, right))
    return rows, columns, conditional_ranges(rectangles), conditional_ranges(formulas)


def xlsx_formula(cell, row, col, defaults):
    return any(_name(n) == 'f' for n in cell) or bisect_right(defaults[3].get(col, ()), row) % 2


def xlsx_cell_format(cell, row, col, defaults, styles, formats):
    rows, columns, conditional, _ = defaults
    if cell.get('t', 'n') in ('n', 'd') and bisect_right(conditional.get(col, ()), row) % 2:
        return '', -2
    index = cell.get('s', rows.get(row, columns.get(col, '0')))
    if not re.fullmatch(r'[0-9]{1,10}', index):
        return '', -1
    style = int(index)
    if not 0 <= style < len(styles):
        return '', -1
    fmt_id = styles[style]
    return formats.get(fmt_id, ''), fmt_id


def biff_conditional_ranges(stream, start):
    """Read BIFF8 CondFmt/CF and their later extensions for one worksheet."""
    from struct import unpack_from

    pos = start
    depth = 0
    refs = ()
    by_id = {}
    changed = set()
    while pos + 4 <= len(stream):
        code, size = unpack_from('<HH', stream, pos)
        end = pos + 4 + size
        if end > len(stream):
            raise ValueError('XLS 条件格式记录损坏')
        if code in (0x0809, 0x0409, 0x0209, 0x0009):
            depth += 1
        if code == 0x000A:
            depth -= 1
            if depth == 0:
                break
        if depth == 1 and code in (0x01B0, 0x0879, 0x087B, 0x01B1, 0x087A):
            data = stream[pos + 4 : end]
            if code in (0x01B0, 0x0879):
                header = 12 if code == 0x0879 else 0
                ident = unpack_from('<H', data, header + 2)[0] >> 1
                count = unpack_from('<H', data, header + 12)[0]
                if not 0 < count <= 1026 or len(data) < header + 14 + 8 * count:
                    raise ValueError('XLS 条件格式范围无效')
                refs = tuple(unpack_from('<4H', data, header + 14 + 8 * i) for i in range(count))
                by_id[ident] = refs
            else:
                if code == 0x01B1:
                    off = 6
                elif code == 0x087B:
                    is_cf12, ident = unpack_from('<IH', data, 12)
                    refs = by_id.get(ident, ())
                    off = 30 if not is_cf12 and data[25] and unpack_from('<I', data, 26)[0] else None
                else:
                    off = 22 if unpack_from('<I', data, 18)[0] else None
                if off is not None and unpack_from('<I', data, off)[0] & (1 << 25):
                    if not refs:
                        raise ValueError('XLS 条件格式缺少范围')
                    changed.update(refs)
                    if len(changed) > 20000:
                        raise ValueError('XLS 条件格式范围过多')
        pos = end
    return conditional_ranges((lo + 1, hi + 1, left, right) for lo, hi, left, right in changed)
