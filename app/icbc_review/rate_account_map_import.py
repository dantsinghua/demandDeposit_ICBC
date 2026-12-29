"""Read an exported account-department sheet for batch updates."""
from .rate_balance_inputs import _tables
from .rate_excel_styles import numeric_identifier
from .rate_workbench_import import WorkbenchError

HEADERS = {
    'bankAccount': '银行账号',
    'productCode': '产品代码',
    'productName': '产品名称',
    'department': '部门',
}
REQUIRED = ('bankAccount', 'productCode', 'productName', 'department')
IDENTIFIERS = ('bankAccount', 'productCode')


def _bad(reason, row=None, field=None):
    raise WorkbenchError(422, 'INVALID_ROW' if row else 'INVALID_HEADER', reason,
                         [dict(row=row, field=field, reason=reason)])


def _heading(value):
    return ''.join(str(value or '').split())


def _cell_text(cell, row, label, identifier=False):
    raw, kind, fmt, style = cell
    text = str(raw or '').strip()
    if kind not in ('text', 'number', 'date'):
        _bad('单元格含错误、公式或不支持的值', row, label)
    if kind in ('number', 'date') and text:
        if not identifier:
            _bad('请将该列保存为文本', row, label)
        try:
            text = numeric_identifier(text, fmt, style)
        except ValueError as exc:
            _bad(str(exc), row, label)
    return text


def parse_account_map_file(raw, filename):
    name = str(filename or '')
    if not name.lower().endswith(('.xlsx', '.csv')):
        raise WorkbenchError(415, 'UNSUPPORTED_MEDIA_TYPE', '账号部门明细仅支持 XLSX 或 UTF-8 CSV')
    sheet, epoch, headers, records = _tables(raw, name, balance=False)
    found = {}
    for index, header in enumerate(headers):
        key = _heading(header)
        for field, label in HEADERS.items():
            if key == label:
                if field in found:
                    _bad('同一业务列有多个表头', 1, label)
                found[field] = index
    missing = [HEADERS[field] for field in REQUIRED if field not in found]
    if missing:
        _bad('缺少必需列：' + '、'.join(missing), 1)
    rows = []
    seen = {}
    for number, cells in records:
        values = {}
        empty = True
        for field in REQUIRED:
            index = found[field]
            cell = cells[index] if index < len(cells) else ('', 'text', '', 0)
            text = _cell_text(cell, number, HEADERS[field], identifier=field in IDENTIFIERS)
            values[field] = text
            if text:
                empty = False
        if empty:
            continue
        for field in REQUIRED:
            if not values[field]:
                _bad(HEADERS[field] + '不能为空', number, HEADERS[field])
        account = values['bankAccount']
        if account in seen:
            _bad('银行账号重复', number, '银行账号')
        seen[account] = number
        values['sourceRow'] = number
        rows.append(values)
    if not rows:
        raise WorkbenchError(422, 'NO_VALID_ROWS', '明细没有有效数据行')
    return rows
