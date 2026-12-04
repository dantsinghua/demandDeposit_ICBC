"""Extract native rate letters in document order, retaining the rendered OCR fallback."""
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import date
from io import BytesIO
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from .rate_documents import WORD, validate_docx
from .rate_ocr import BANK, DATE, LABELS, NON_SIGNER_ROLE, OTHER_TIME, holder_product_code, _after_period, _clause_scope, _following_other_time, _rate_mentions, _segments, compact
from . import rate_signatures as signatures


W = '{' + WORD + '}'
TITLE = re.compile(r'(?:同业)?活期存款利率(?:通知)?函')
FIELDS = {label: field for field, aliases in LABELS.items() for label in aliases}
FIELDS.update({'产品代码': 'product_code', '产品编码': 'product_code', '联行号': 'cnaps',
               '支付系统行号': 'cnaps', 'CNAPS': 'cnaps', '序号': 'ordinal'})
PARTY = re.compile(r'([甲乙丙丁]方|存[入出]方)(?:\(([^()]*)\))?[:：]')
DATE_LABEL = re.compile(r'(?:签署|签发|出具)?日期[:：]')
NON_NATIVE = {W + name for name in ('pict', 'drawing', 'del', 'ins', 'sdt', 'txbxContent',
                                    'moveFrom', 'moveTo', 'vanish', 'webHidden',
                                    'headerReference', 'footerReference')}


class _Unsupported(ValueError):
    """The native representation cannot safely replace OCR for this document."""


def _text(element):
    return ''.join((node.text or '') if node.tag == W + 't' else ' '
                   for run in element.iter(W + 'r') for node in run
                   if node.tag in (W + 't', W + 'tab', W + 'br')).strip()


def _number(element, path, default):
    tag = element.find(path)
    if tag is None:
        return default
    raw = tag.get(W + 'val', '')
    if not re.fullmatch(r'[0-9]{1,4}', raw):
        raise _Unsupported
    return int(raw)


def _grid(table):
    """Map actual cells by half-open grid interval, without expanding untrusted spans."""
    if table.find('.//' + W + 'tbl') is not None:
        raise _Unsupported
    rows = []
    previous = {}
    for row in table.findall(W + 'tr'):
        start = _number(row, W + 'trPr/' + W + 'gridBefore', 0)
        cells = {}
        vertical = {}
        horizontal = None
        for cell in row.findall(W + 'tc'):
            span = _number(cell, W + 'tcPr/' + W + 'gridSpan', 1)
            if not span:
                raise _Unsupported
            key = start, start + span
            value = ''.join(_text(p) for p in cell.findall(W + 'p'))
            if len(cell.findall('.//' + W + 'p')) != len(cell.findall(W + 'p')):
                raise _Unsupported
            vm = cell.find(W + 'tcPr/' + W + 'vMerge')
            hm = cell.find(W + 'tcPr/' + W + 'hMerge')
            if vm is not None:
                if hm is not None:
                    raise _Unsupported
                if vm.get(W + 'val') != 'restart':
                    if vm.get(W + 'val') not in (None, 'continue') or key not in previous or value:
                        raise _Unsupported
                    value = previous[key]
                vertical[key] = value
            if hm is not None and hm.get(W + 'val') != 'restart':
                if hm.get(W + 'val') not in (None, 'continue') or horizontal is None or value:
                    raise _Unsupported
                value = cells.pop(horizontal)
                key = horizontal[0], key[1]
            horizontal = key if hm is not None else None
            cells[key] = value
            start = key[1]
        rows.append(cells)
        previous = vertical
    return rows


def _label(value):
    return FIELDS.get(compact(value).rstrip(':').upper())


def _account(fields):
    if not {'holder', 'account'} <= fields.keys() or not (fields['holder'] or fields['account']):
        raise _Unsupported
    account = {key: fields.get(key, '') for key in ('holder', 'account', 'opening_bank', 'cnaps', 'product_code')}
    for key in ('account', 'cnaps'):
        account[key] = re.sub(r'\s+', '', account[key])
    if account['account'] and not re.fullmatch(r'[0-9]+', account['account']):
        raise _Unsupported
    if not account['product_code']:
        account['product_code'] = holder_product_code(account['holder'])
    account['segments'] = []
    return account


def _header(row):
    labels = {key: _label(value) for key, value in row.items()}
    return labels if {'holder', 'account'} <= set(labels.values()) and all(labels.values()) else None


def _header_groups(header):
    # Adjacent account cards may repeat the whole set of columns.
    first = next(iter(header.values()))
    groups = []
    for key, field in header.items():
        if field == first:
            groups.append({})
        if field in groups[-1]:
            raise _Unsupported
        groups[-1][field] = key
    if any(not {'holder','account'} <= group.keys() for group in groups):
        raise _Unsupported
    return groups


def _group_heading(row):
    # A merged caption describes the following leaf columns, not an account.
    return (any(end-start > 1 for start,end in row)
            and all(not value or re.fullmatch(r'(?:账户|帐户|产品|银行|存款|客户|基本|其他|其它|机构|开户|结算)(?:基本|相关)?(?:资料|信息|明细|要素|字段)',compact(value))
                    for value in row.values()))


def _table_accounts(rows):
    rows = [row for row in rows if any(row.values())]
    if not rows:
        raise _Unsupported
    first_leaf = next((i for i,row in enumerate(rows) if not _group_heading(row)),len(rows))
    header = _header(rows[first_leaf]) if first_leaf<len(rows) else None
    accounts = []
    if header:
        groups = _header_groups(header)
        for row in rows[first_leaf+1:]:
            if _group_heading(row):
                # A new caption must be followed by an explicit full header.
                header = None
                continue
            repeated = _header(row)
            if repeated:
                header = repeated
                groups = _header_groups(header)
                continue
            if header is None or row.keys() != header.keys():
                raise _Unsupported
            for group in groups:
                fields = {field: row[key] for field, key in group.items()}
                if any(value for field,value in fields.items() if field!='ordinal'):
                    accounts.append(_account(fields))
        return accounts

    # Vertical cards can repeat down the page, across it, or share a label
    # column. Only a merged value physically covering a lane belongs to it.
    lanes = {}
    for row in rows:
        values = []
        field = None
        for key, value in row.items():
            label = _label(value)
            if label:
                field = label
            elif field and field != 'ordinal':
                values.append((key, field, value))
            elif value and not re.fullmatch(r'\d+[.、]?', value):
                raise _Unsupported
        holders = [key for key, field, _ in values if field == 'holder']
        if holders:
            accounts.extend(_account(record) for record in lanes.values())
            lanes = {key: {} for key in holders}
        for (left, right), field, value in values:
            owners = [record for (a, b), record in lanes.items() if left <= a and b <= right]
            if not owners or (len(owners) > 1 and field in ('holder', 'account', 'product_code')):
                raise _Unsupported
            for record in owners:
                if field in record:
                    raise _Unsupported
                record[field] = value
    accounts.extend(_account(record) for record in lanes.values())
    return accounts


def _signer(intro, footer):
    """Resolve the receiving party's signature column before reading its date."""
    roles = [m for line in intro for m in PARTY.finditer(compact(line))]
    receiving = {m[1] for m in roles if '存入方' in m[0]}
    outgoing = {m[1] for m in roles if '存出方' in m[0]}
    printed = []
    dates = []
    column, columns = None, 0
    non_signer = False
    for row in footer:
        cells = [compact(value) for value in row] if isinstance(row, tuple) else None
        line = ''.join(cells) if cells is not None else compact(row)
        parties = list(PARTY.finditer(line))
        if not parties and NON_SIGNER_ROLE.match(line):
            non_signer = True
            continue
        if non_signer and BANK.fullmatch(line):
            continue
        non_signer = False
        if parties:
            names = [line[m.end():parties[i+1].start() if i+1 < len(parties) else len(line)]
                     for i, m in enumerate(parties)]
            explicit = [i for i, m in enumerate(parties)
                        if m[1] in receiving or m[1] == '存入方' or '存入方' in (m[2] or '')]
            banks = [i for i, name in enumerate(names) if BANK.fullmatch(name)
                     and parties[i][1] not in outgoing and '存出方' not in parties[i][0]]
            candidates = explicit if explicit or receiving else banks
            columns = len(parties)
            column = candidates[0] if len(candidates) == 1 else None
            printed.append(names[column] if column is not None else '')
        elif DATE_LABEL.match(line):
            cells = ([DATE_LABEL.sub('', cell, count=1) for cell in cells] if cells is not None
                     else DATE_LABEL.split(line)[1:])
            if column is not None and len(cells) == columns:
                match = DATE.fullmatch(cells[column])
                if match:
                    try:
                        dates.append(date(*(int(v) for v in match.groups())).strftime('%Y%m%d'))
                    except ValueError:
                        pass
        elif line.startswith(('落款机构:', '落款银行:')) or BANK.fullmatch(line):
            name = line.split(':', 1)[-1]
            printed.append(name)
            column, columns = 0, 1
    hints={party:{'存入方'} for party in receiving}
    for party in outgoing:hints.setdefault(party,set()).add('存出方')
    rows=[[signatures.cell(t,float(i)) for i,t in enumerate(r)] if isinstance(r,tuple)
          else [signatures.cell(r)] for r in footer]
    evidence=signatures.resolve_rows(rows,footer=True,role_hints=hints)
    return evidence['bank'] if evidence else _consensus(printed), _consensus(dates)


def _consensus(values):
    return values[0] if values and len(set(values)) == 1 else ''


def _letter(blocks):
    intro, accounts, body, footer = [], [], [], []
    for block in blocks:
        if block.tag == W + 'tbl':
            rows = _grid(block)
            signing = rows and rows[0] and all(PARTY.match(compact(v)) for v in rows[0].values())
            if accounts and signing:
                # A signing table can also put the two roles/dates side by side.
                # Retain the actual column structure; never close gaps by shifting cells.
                for row in rows:
                    if row.keys() != rows[0].keys():
                        raise _Unsupported
                    footer.append(tuple(row.values()))
            else:
                if body or footer:
                    raise _Unsupported
                records = _table_accounts(rows)
                if not records:
                    raise _Unsupported
                accounts.extend(records)
        else:
            value = _text(block)
            if not value:
                continue
            clean = compact(value)
            if clean in ('续表', '续页', '接上页'):
                continue
            if not accounts:
                intro.append(value)
            elif (footer or PARTY.match(clean) or DATE_LABEL.match(clean) or NON_SIGNER_ROLE.match(clean)
                  or clean.startswith(('落款机构:', '落款银行:')) or BANK.fullmatch(clean)):
                footer.append(value)
            else:
                body.append(value)
    # A native subset must not replace evidence of other accounts or clauses.
    footer_text = [' '.join(row) if isinstance(row, tuple) else row for row in footer]
    if (not accounts or any(_label(re.split('[:：]', line, maxsplit=1)[0]) for line in intro + body + footer_text
                            if not _rate_mentions(compact(line)))
            or any(_rate_mentions(compact(line)) for line in intro + footer_text)):
        raise _Unsupported
    unresolved, warnings = _assign_terms(body, accounts)
    institution, signed_date = _signer(intro, footer)
    return accounts, unresolved, warnings, institution, signed_date


def _word_mentions(paragraphs, terms, holders):
    """Keep unfinished clauses together, but cap suffix evidence at the actual w:p end."""
    group_starts = [0]
    paragraph_ends = []
    has_subject_or_rate = False
    offset = 0
    for paragraph in paragraphs:
        mentions = _rate_mentions(paragraph)
        prefix = paragraph[:mentions[0][0].start()] if mentions else paragraph
        subject = re.search(r'账户|账号|户名|测试号|\d{8,}', prefix) or any(h in prefix for h in holders)
        if subject and has_subject_or_rate:
            group_starts.append(offset)
        has_subject_or_rate = has_subject_or_rate or bool(subject or mentions)
        offset += len(paragraph)
        paragraph_ends.append(offset)

    for start, stop in zip(group_starts, group_starts[1:] + [offset]):
        prefix_start = start
        previous_paragraph_end = start
        for match, _ in _rate_mentions(terms[start:stop]):
            rate_start, end = start + match.start(), start + match.end()
            if rate_start >= previous_paragraph_end and prefix_start < previous_paragraph_end:
                # A previous paragraph's postpositive account qualifier belongs
                # to its own rate. Only its unfinished next sentence can carry.
                tail = terms[prefix_start:previous_paragraph_end]
                sentences = re.split('[。；;]', tail)
                prefix_start = previous_paragraph_end
                if len(sentences) > 1:
                    prefix_start -= len(sentences[-1])
            paragraph_end = paragraph_ends[bisect_left(paragraph_ends, end)]
            yield prefix_start, rate_start, end, paragraph_end, stop, start+match.start(1)
            prefix_start = end
            previous_paragraph_end = paragraph_end


def _assign_terms(body, accounts):
    paragraphs = [compact(value) for value in body]
    terms = ''.join(paragraphs)
    holders = {compact(a['holder']) for a in accounts if a['holder']}
    mentions = list(_word_mentions(paragraphs, terms, holders))
    if not mentions:
        return [], _segments('', accounts)[1]
    unresolved, warnings = [], []
    number_counts = Counter(a['account'] for a in accounts)
    previous_scope, previous_end = [], ''
    shared_scope = False
    previous_unresolved = False
    previous_segment = None
    for index, (begin, rate_start, end, paragraph_end, stop, value_start) in enumerate(mentions):
        subject = terms[begin:rate_start]
        following = min(stop, mentions[index+1][1]) if index+1 < len(mentions) else stop
        suffix = re.split('[。；;]', terms[end:min(paragraph_end, following)], maxsplit=1)[0]
        segments, issues = _segments(terms[begin:end])
        if len(segments) != 1:
            raise _Unsupported
        segment = segments[0]
        scope = _clause_scope(subject + suffix, accounts, shared_scope)
        other = OTHER_TIME.match(terms,rate_start) is not None
        if other and previous_scope:
            start = _following_other_time(previous_segment,terms[mentions[index-1][2]:value_start],suffix,accounts)
            if start:
                scope = list(previous_scope)
                segment['effective_date'] = start
                issues = [w for w in issues if not w.startswith('rate_date_unresolved:')]
        clause = segment['raw_clause'] + suffix
        numbers = re.findall(r'(?<!\d)\d{8,}(?!\d)', clause)
        named = any(a['holder'] and compact(a['holder']) in clause for a in accounts)
        shared = re.search(r'上述账户|以上账户|前述账户|全部账户|所有账户', clause)
        if previous_unresolved and not (numbers or named or shared):
            scope = []
        if any(number_counts[number] != 1 for number in numbers):
            scope = []
        if (re.search(r'除.{1,60}(?:外|以外)|部分(?:产品|账户)|(?:账户|产品)(?:之一|待定)', clause)
                or (len(accounts) > 1 and len(scope) > 1 and re.search(r'其中|该账户|该产品', clause))):
            scope = []
        if len(scope) > 1 and re.search(r'账户|产品', clause) and not (numbers or named or shared):
            scope = []
        if shared or named or numbers or not scope:
            shared_scope = bool(shared and len(scope) == len(accounts))
        prefix = re.split('[。；;]', subject)[-1]
        if (not other and scope and scope == previous_scope and previous_end and not DATE.search(prefix)
                and (('到期' in prefix and ('次日' in prefix or '到期后' in prefix))
                     or _after_period(terms[mentions[index-1][2]:rate_start]))):
            segment['effective_date'] = previous_end
            issues = [w for w in issues if not w.startswith('rate_date_unresolved:')]
        warnings.extend(issues)
        previous_scope, previous_end = scope, segment.get('end_date_exclusive', '')
        previous_segment = segment
        previous_unresolved = not scope
        if not scope:
            segment['raw_clause'] = clause[:1200]
            unresolved.append(segment)
        elif segment.get('end_date_exclusive'):
            adjustment = re.search(r'(?:在)?符合监管[^。；;]{0,300}调整[^。；;]{0,200}[。；;]?', terms[end:following])
            if adjustment:
                segment.update(condition_kind='base_period', adjustment_clause=adjustment[0])
        for owner in scope:
            accounts[owner]['segments'].append(dict(segment))
    return unresolved, warnings


def _page_lookup(pages, fallback):
    by_field = defaultdict(set)
    for account in fallback['accounts']:
        for field in ('holder', 'account'):
            if account.get(field) and type(account.get('source_page')) is int:
                by_field[field, compact(account[field])].add(account['source_page'])
    for page in pages:
        for line in page.get('lines', []):
            text = compact(line.get('text'))
            if type(page.get('index')) is int:
                by_field['account' if text.isdigit() else 'holder', text].add(page['index'])
    return by_field


def extract(data, pages, fallback_result):
    """Return the usual parse_pages schema; reject unsafe bytes before opening the ZIP.

    Image-only/mixed documents and unsupported layouts keep their original OCR
    result. The caller retains the original pages and source/conversion evidence.
    """
    source = validate_docx(data)
    if source['embedded_image_count']:
        return fallback_result
    if fallback_result.get('conditions') or fallback_result.get('settlement'):
        return fallback_result
    with ZipFile(BytesIO(data)) as archive:
        body = ET.fromstring(archive.read('word/document.xml')).find(W + 'body')
    # Text boxes, tracked revisions and wrapped blocks require rendered evidence.
    if any(not node.tag.startswith(W) or node.tag in NON_NATIVE for node in body.iter()):
        return fallback_result
    letters = []
    for block in body:
        if block.tag == W + 'sectPr':
            continue
        if block.tag not in (W + 'p', W + 'tbl'):
            return fallback_result
        if block.tag == W + 'p' and TITLE.fullmatch(compact(_text(block))):
            letters.append([])
        elif letters:
            letters[-1].append(block)
        elif block.tag == W + 'tbl':
            return fallback_result
    if not letters:
        return fallback_result
    try:
        readings = [_letter(blocks) for blocks in letters]
    except _Unsupported:
        return fallback_result

    lookup = _page_lookup(pages, fallback_result)
    # Reuse clause locations only within the same letter and for the same
    # rate, unit and period. Identical boilerplate recurs across separate letters.
    by_account = defaultdict(list)
    for old in fallback_result['accounts']:
        if old.get('account'):
            by_account[compact(old['account'])].extend(old['segments'])
    period = ('rate_raw', 'rate_unit', 'effective_date', 'end_date_exclusive')
    occurrences = Counter((field, compact(a[field])) for accounts, *_ in readings for a in accounts
                          for field in ('holder', 'account'))
    result = dict(fallback_result, is_template=True, accounts=[], warnings=[], unresolved_clauses=[])
    banks, dates = [], []
    for number, (accounts, unresolved, warnings, bank, signed) in enumerate(readings):
        banks.append(bank)
        dates.append(signed)
        clause_pages = defaultdict(set)
        for account in accounts:
            if occurrences['account', compact(account['account'])] != 1:
                continue
            for old in by_account.get(compact(account['account']), ()):
                if type(old.get('source_page')) is int:
                    clause_pages[tuple(old.get(key) for key in period)].add(old['source_page'])
        for account in accounts:
            # A vertically split card starts on the holder page even when its
            # account number appears at the top of the following rendered page.
            for field in ('holder', 'account'):
                identity = field, compact(account[field])
                hits = lookup.get(identity)
                if account[field] and occurrences[identity] == 1 and hits and len(hits) == 1:
                    account['source_page'] = next(iter(hits))
                    break
            for segment in account['segments']:
                hits = clause_pages.get(tuple(segment.get(key) for key in period))
                if hits and len(hits) == 1:
                    segment['source_page'] = next(iter(hits))
            result['accounts'].append(account)
        for index, segment in enumerate(unresolved):
            result['unresolved_clauses'].append(dict(id=f'scope-{number}-clause-{index}',
                raw_text=segment['raw_clause'], rate_raw=segment['rate_raw'], rate_unit=segment['rate_unit'],
                effective_date=segment['effective_date'], reason='账户适用范围无法确认，须逐条人工归属并校正'))
        result['warnings'].extend(warnings)
    replaced = {'non_template', 'accounts_missing', 'rates_missing', 'rate_scope_unresolved',
                'account_field_ambiguous', 'rate_date_unresolved', 'rate_unit_ambiguous',
                'institution_unresolved', 'institution_conflict', 'stamp_unconfirmed'}
    result['warnings'].extend(warning for warning in fallback_result['warnings']
                              if warning.split(':', 1)[0] not in replaced)
    result.update(institution=_consensus(banks), signed_date=_consensus(dates))
    if not result['institution']:
        result['warnings'].append('institution_unresolved: 存入方落款机构缺失或不唯一，请核对原函')
    if len(set(dates)) > 1:
        result['warnings'].append('signed_date_conflict: 各函存入方签署日期不一致，请分别核对')
    if result['unresolved_clauses']:
        result['warnings'].append('rate_scope_unresolved: 存在未决利率条款，阻断核对通过与导出')
    # The supported native body has no graphics. A positive OCR flag still
    # needs the seal detector's localized visual evidence; colored text alone
    # cannot supply it. All fallback paths above retain the original evidence.
    if result['stamp_present'] is True and not any(
            seal.get('present') is True and seal.get('box')
            for page in pages if (seal := page.get('seal_evidence'))):
        result['stamp_present'] = None
    result['warnings'] = list(dict.fromkeys(result['warnings']))
    return result
