"""Local rate-letter extraction from spatial OCR evidence, never transaction truth."""
from datetime import date, timedelta
from functools import lru_cache
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unicodedata
from .ocr import _box, _join, _hidden
from .domain import NUMERIC_GLYPHS
from .rate_domain import PUBLIC_ALIASES, bank_key
from .rate_errors import RecognitionFailure
from .rate_temporary import ocr_directory
from . import rate_signatures as signatures

LABELS = {'holder': ('户名', '账户名称', '产品户名', '产品名称', '产品户名称', '理财产品名称'),
          'product_code': ('产品账号', '产品代码', '产品编码', '产品编号'),
          'account': ('账号', '银行账号', '账户账号'),
          'opening_bank': ('开户行', '开户银行'),
          'cnaps': ('大额支付系统行号', '大额行号', '行号')}
DATE = re.compile(r'(?<!\d)(\d{4})[年/.-](\d{1,2})[月/.-](\d{1,2})日?')
RATE_TOKEN = r'[-+A-Za-z0-9〇○零丨|.,，/\\]+(?:。[-+A-Za-z0-9〇○零丨|.,，/\\]+)?'
RATE = re.compile(r'(?<![-+A-Za-z0-9.,，/\\])(' + RATE_TOKEN + r')%')
BARE_TOKEN = r'[-+]?(?:[A-Za-z0-9〇○零丨|]|\.[0-9lIO])[A-Za-z0-9〇○零丨|.,，/\\+-]*(?:。[A-Za-z0-9〇○零丨|.,，/\\+-]+)?'
BARE_RATE = re.compile(r'(?:年利率|存款利率|利率)(?:为|:|：)?(' + BARE_TOKEN + r')(?![A-Za-z0-9.%])')
RATE_VALUE_VERB = r'(?:(?:调整|上调|下调|变更|改|调)[为至]|为)(?:年利率)?'
OTHER_TIME = re.compile(r'(?:其[他它]|其余)(?:时间|时段|期间)')
OTHER_TIME_RATE = rf'{OTHER_TIME.pattern}(?:(?:执行|适用)?(?:的)?(?:存款)?(?:年)?利率(?:为|按)?|(?:为|按照|按|执行)(?:年利率)?)[:：]?'
RATE_ASSERTION = rf'(?<![%的])(?:(?:执行(?:的)?(?:活期存款)?(?:年)?利率|年利率)(?:{RATE_VALUE_VERB})?|利率{RATE_VALUE_VERB})'
ASSERTED_PERCENT = re.compile(RATE_ASSERTION + r'([^，,。；;%][^。；;%]{0,119})%')
ASSERTED_BARE = re.compile(RATE_ASSERTION + r'([^，,。；;%]{1,120})(?!%)')
OTHER_PERCENT = re.compile(OTHER_TIME_RATE + r'([^，,。；;%][^，,。；;%]{0,119})%')
OTHER_BARE = re.compile(OTHER_TIME_RATE + r'([^，,。；;%]{1,120})(?!%)')
FOLLOWING_PERCENT = re.compile(r'按照([^，,。；;%][^。；;%]{0,119})%')


def compact(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value or '')))


def is_rate(lines):
    text = compact(''.join(str(line.get('text', '')) for line in lines))
    return bool(re.search(r'(?:同业)?活期存款利率(?:通知)?函', text))


def _tokens(page):
    answer = []
    for line in page.get('lines', []):
        try:
            x0, y0, x1, y1 = _box(line)
            value = str(line.get('text', '')).strip()
            if value and x1 > x0 and y1 > y0:
                answer.append({'text': value, 'clean': compact(value), 'x0': x0, 'x1': x1,
                    'y0': y0, 'y1': y1, 'x': (x0+x1)/2, 'y': (y0+y1)/2, 'h': y1-y0})
        except (ValueError, TypeError, KeyError):
            continue
    return sorted(answer, key=lambda t: (t['y'], t['x']))


def _lines(tokens):
    groups = []
    for t in tokens:
        if not groups or abs(t['y']-groups[-1][0]['y']) > max(4, min(t['h'], groups[-1][0]['h'])*.6):
            groups.append([])
        groups[-1].append(t)
    return [sorted(row, key=lambda t: t['x']) for row in groups]


def _label(token):
    text = token['clean'].rstrip(':：')
    for field, aliases in LABELS.items():
        for alias in aliases:
            if text == alias or text.startswith(alias+':') or text.startswith(alias+'：'):
                return field
    return None


def _join_tokens(tokens):
    return _join([(t['x0'], t['y'], t['text'], t['h']) for t in tokens]).strip()


_HOLDER_TOKEN = re.compile(r'[A-Za-z0-9]+')
_BANK_TAG = re.compile(r'(?:[\s\-‐‑–—/·]\s*([^\s()【】\[\]/‐‑–—-]+)|\(([^()]+)\)|【([^【】]+)】|\[([^\[\]]+)\])$')
_ASCII_WIDTH = str.maketrans({**{c:c-0xfee0 for c in range(0xff01,0xff5f)},0x3000:0x20})
_OTHER_CODE_CONTEXT = re.compile(r'参考|参照|其他产品|另一产品|曾用代码|旧代码|原代码|对手方代码|未知用途|他人备注')
_ORDINAL_SUFFIX = re.compile(r'^(?:期|号|类|型|级|档|款|份额|系列|季度|年|个月|天|日|风险等级|稳健型|%)')
_CODE_LABEL = re.compile(r'(?:产品代码|产品编码|产品编号|产品账号)\s*[:：]?\s*$')
_CLASS_LABEL = re.compile(r'(?:风险(?:评估)?(?:等级|评级|级别)|(?:产品|份额)(?:类别|级别)|份额分类)\s*(?:为\s*)?[:：]?\s*$')
NON_SIGNER_ROLE = re.compile(r'^(?:主送|抄送|抄报|转送|送达|呈送|致|收件人|收款方|存出方|交易对手|开户(?:行|银行|网点))(?:单位|机构|银行)?(?:[:：]|$)')
BANK = re.compile(r'[^:：,，。；;]{1,80}银行(?:[^:：,，。；;]{0,50}(?:分行|支行|营业部|营业室|有限公司))?')


@lru_cache(maxsize=1)
def _bank_tags():
    names = {bank_key(n) for n in (*PUBLIC_ALIASES,*PUBLIC_ALIASES.values())}
    with Path(__file__).with_name('refdata').joinpath('rate_inst_alias.jsonl').open(encoding='utf-8') as stream:
        for line in stream:
            alias,_,kind = json.loads(line)
            if kind == 'COLLOQUIAL':
                names.add(bank_key(alias))
    return names


def holder_product_code(holder):
    # Only examine the holder field; separate labels continue to take precedence.
    name = holder.translate(_ASCII_WIDTH).strip()
    tag = _BANK_TAG.search(name)
    if tag:
        label = bank_key(tag.group(tag.lastindex))
        if label in _bank_tags() or label.endswith(('银行','分行','支行','营业部')):
            name = name[:tag.start()]
    if _OTHER_CODE_CONTEXT.search(name):
        return ''
    codes = set()
    owned = set()
    for token in _HOLDER_TOKEN.finditer(name):
        value = token.group()
        if value.isalpha() or value.isdigit():
            continue
        # 1B类 and 第A1期 are classes/ordinals; 2025Q1 is a quarter label.
        after = name[token.end():].strip()
        before = name[:token.start()].rstrip()
        if (_CLASS_LABEL.search(before) or _ORDINAL_SUFFIX.match(after)
                or re.fullmatch(r'(?:19|20)[0-9]{2}[Qq][1-4]',value)):
            continue
        codes.add(value)
        # The code follows the name, is enclosed as a label, or has an explicit field role.
        # A single token near the beginning of unrelated prose is insufficient evidence.
        if (not after.strip(')】]》〉〕」』') or _CODE_LABEL.search(before)
                or (before.endswith(('(','【','[','《','〈','〔','「','『'))
                    and after.startswith((')','】',']','》','〉','〕','」','』')))
                or re.fullmatch(r'[\s\-‐‑–—/·(]*(?:人民币|美元|港币|欧元|USD|CNY|HKD|EUR)\)?',after,re.I)):
            owned.add(value)
    return owned.pop() if len(codes) == len(owned) == 1 else ''


def _account_fields(values, page):
    holder = values.get('holder', '').strip()
    # An explicit product field may be numeric and must retain leading zeros.
    cnaps = [line.strip() for line in values.get('cnaps', '').splitlines() if re.fullmatch(r'[0-9]{12}',line.strip())]
    product_code = compact(values.get('product_code', '')) or holder_product_code(holder)
    return {'holder': holder, 'product_code': product_code,
            'account': values.get('account', '').strip(), 'opening_bank': values.get('opening_bank', '').strip(),
            'cnaps': cnaps[0] if len(cnaps)==1 else '', 'source_page': page, 'segments': []}


def _body_boundary(tokens):
    """Stop account cells at actual prose/signing evidence, including unlabeled tables."""
    first_label = min((t['y0'] for t in tokens if _label(t)), default=0)
    return min((t['y0'] for t in tokens if t['y0'] > first_label and (
        re.search(r'上述账户|以上账户|前述账户|该账户|落款机构[:：]|(?:签署|签发|出具)?日期[:：]|法定代表人', t['clean'])
        or re.search(r'(?:执行|按照|年利率|利率为)', t['clean'])
        or re.match(r'^(?:自|于|从)\d{4}[年/.-]', t['clean']))),
        default=float('inf'))


def _stacked_cards(rows, page_index):
    """Recognize single-column cards whose values are printed underneath the labels."""
    found = []
    for i in range(len(rows)-4):
        if len(rows[i]) != 1:
            continue
        name = rows[i][0]
        if _label(name):
            continue
        above = rows[i-1][0] if i and len(rows[i-1]) == 1 else None
        labelled = (above and above['clean'].rstrip(':') in LABELS['holder']
                    and abs(name['x0']-above['x0']) <= max(name['h'],above['h']))
        # A cropped first label can leave a product name above a complete account card.
        if not labelled and (not re.search(r'\S(?:理财产品|理财计划|资产管理计划|证券投资基金)', name['clean'])
                             or re.search(r'^(?:致|收件人|抄送)|说明书|通知|合同|[:，,。；;]', name['clean'])):
            continue
        values = {'holder':name['text']}
        for j in range(i+1, len(rows)-1, 2):
            if len(rows[j]) != 1 or len(rows[j+1]) != 1:
                break
            label, value = rows[j][0], rows[j+1][0]
            field = _label(label)
            if (not field or field == 'holder' or label['clean'].rstrip(':') not in LABELS[field]
                    or _label(value) or abs(label['x0']-name['x0']) > max(label['h'],name['h'])
                    or abs(value['x0']-label['x0']) > max(value['h'],label['h'])):
                break
            if field in values:
                values = {}
                break
            values[field] = value['text']
        account = _account_fields(values, page_index)
        if (account['opening_bank'] and re.fullmatch(r'[0-9]{1,80}', compact(account['account']))
                and (labelled or account['cnaps'])):
            found.append((above if labelled else name, account))
    return found


def _accounts(page):
    tokens = _tokens(page)
    body_start = _body_boundary(tokens)
    rows = _lines([t for t in tokens if t['y'] < body_start])
    headers = []
    for row in rows:
        labels = [(t, _label(t)) for t in row if _label(t)]
        keys = {field for _, field in labels}
        if {'holder', 'account', 'opening_bank'} <= keys:
            headers.append(labels)
    accounts = []
    if headers:
        for header_index, header in enumerate(headers):
            header = sorted(header, key=lambda x: x[0]['x'])
            top = max(t['y1'] for t, _ in header)
            bottom = min(body_start, min((t['y0'] for t, _ in headers[header_index+1]), default=body_start)
                         if header_index+1 < len(headers) else body_start)
            edges = [0] + [(a[0]['x']+b[0]['x'])/2 for a,b in zip(header, header[1:])] + [float(page.get('width') or 10**9)]
            account_col = next(i for i, (_, key) in enumerate(header) if key == 'account')
            band = [t for t in tokens if top < t['y'] < bottom]
            anchors = [t for t in band if edges[account_col] <= t['x'] < edges[account_col+1]
                       and re.fullmatch(r'[0-9lIiOo〇○零bgqBSs\s\-—–]+', t['clean'])]
            anchors.sort(key=lambda t: t['y'])
            if not anchors:
                continue
            boundaries = [top] + [(a['y']+b['y'])/2 for a,b in zip(anchors,anchors[1:])] + [bottom]
            for a,b in zip(boundaries,boundaries[1:]):
                values = {}
                for i, (_, key) in enumerate(header):
                    values[key] = _join_tokens([t for t in band if a <= t['y'] < b and edges[i] <= t['x'] < edges[i+1]])
                if values.get('holder') or values.get('account'):
                    accounts.append(_account_fields(values, page.get('index', 0)))
        return accounts
    labels = [(t, _label(t)) for t in tokens if _label(t) and t['y'] < body_start]
    stacked = _stacked_cards(rows,page.get('index',0))
    prepared = {id(token):account for token,account in stacked}
    holders = sorted([t for t,key in labels if key == 'holder'] + [t for t,_ in stacked if not _label(t)],
                     key=lambda t:(t['y'],t['x']))
    for holder in holders:
        if id(holder) in prepared:
            accounts.append(prepared[id(holder)])
            continue
        # A card owns its horizontal lane. Two labels at the same height are
        # separate cards, not successive vertical fields of one account.
        peers = [t for t in holders if abs(t['y']-holder['y']) <= max(t['h'],holder['h'])*.7]
        # OCR boxes for several left-aligned labels may differ by a fraction of a glyph.
        # Adjacent cards must use the very same boundary so their fields cannot cross.
        left = holder['x0'] - max(4, holder['h']*.3)
        right = min((t['x0'] - max(4,t['h']*.3) for t in peers if t['x0'] > holder['x0']), default=float('inf'))
        bottom = min((t['y0'] for t in holders if t['y0'] > holder['y1']
                      and abs(t['x0']-holder['x0']) < max(t['h'],holder['h'])), default=body_start)
        card = [(t,key) for t,key in labels if left <= t['x0'] < right
                and holder['y0'] <= t['y0'] < bottom]
        inline_values = [next((token['clean'][len(alias)+1:] for alias in LABELS[key]
                              if token['clean'].startswith(alias+':') or token['clean'].startswith(alias+'：')), '')
                         for token,key in card]
        assigned = [[] for _ in card]
        ambiguous = False
        for value in tokens:
            if _label(value) or not holder['y0']-holder['h']*.3 <= value['y'] < bottom or value['x1'] > right:
                continue
            eligible = [j for j,(label,_) in enumerate(card)
                        if value['x0'] >= (label['x0'] if inline_values[j] else label['x1'])-4]
            # A value aligned with a label belongs to that row even when its
            # top edge precedes the label. Continuations in the gap keep the
            # preceding field; a midpoint must not cut an ordinary wrapped name.
            aligned = [j for j in range(len(card)) if min(value['y1'],card[j][0]['y1']) > max(value['y0'],card[j][0]['y0'])]
            if aligned:
                owner = max(aligned, key=lambda j: min(value['y1'],card[j][0]['y1'])-max(value['y0'],card[j][0]['y0']))
            else:
                preceding = [j for j in range(len(card)) if card[j][0]['y0'] <= value['y']]
                if not preceding:
                    continue
                owner = max(preceding, key=lambda j: card[j][0]['y0'])
            # Horizontal eligibility cannot move text backwards into an earlier
            # field whose label happens to be narrower.
            if owner not in eligible:
                continue
            ambiguous = ambiguous or len(aligned) > 1
            assigned[owner].append(value)
        values = {key: inline_values[j]+_join_tokens(assigned[j]) for j,(_,key) in enumerate(card)}
        account = _account_fields(values,page.get('index',0))
        if ambiguous:
            account['_field_warning'] = 'account_field_ambiguous: 文字跨越多个字段标签，请对照原函核对字段归属'
        accounts.append(account)
    return accounts


def _date(match):
    return date(*(int(v) for v in match.groups()))


def _rate_mentions(text):
    # An explicit declaration is evidence even when its value is "?" or
    # "待定". Prioritize the whole declared value over numeric-looking fragments.
    def overlaps(match, existing):
        return any(match.start() < other.end() and other.start() < match.end() for other,_ in existing)
    declared = []
    # The percentage sign on the following alternative cannot supply a
    # missing unit on the preceding declaration.
    boundaries = [0, *(m.start() for m in OTHER_TIME.finditer(text) if m.start()), len(text)]
    for start,end in zip(boundaries,boundaries[1:]):
        for regex,unit in ((OTHER_PERCENT,'percent'),(ASSERTED_PERCENT,'percent'),(FOLLOWING_PERCENT,'percent'),
                           (OTHER_BARE,'auto'),(ASSERTED_BARE,'auto')):
            for match in regex.finditer(text,start,end):
                if not overlaps(match,declared):
                    declared.append((match,unit))
    mentions = list(declared)
    for regex,unit in ((RATE,'percent'), (BARE_RATE,'auto')):
        for match in regex.finditer(text):
            if not overlaps(match, mentions):
                mentions.append((match,unit))
    return sorted(mentions, key=lambda item: item[0].start(1))


def _clause_scope(text, accounts, shared=False):
    """Return account indexes only when the clause supplies a reliable subject."""
    if re.search(r'(?:账户|账号|户名|适用范围).{0,8}(?:未指定|不明|待确认|未明确)', text):
        return []
    # Exact identifier boundaries prevent a truncated/extended number from
    # accidentally selecting a real account. Unknown identifiers block scope.
    numbers = re.findall(r'(?<!\d)\d{8,}(?!\d)', text)
    known = {compact(a['account']): i for i,a in enumerate(accounts)}
    if numbers:
        if any(number not in known for number in numbers):
            return []
        return sorted({known[number] for number in numbers})
    # A shorter holder printed inside another holder is not a second addressee.
    # Keep standalone occurrences even when the same names also overlap elsewhere.
    names = {}
    for i, account in enumerate(accounts):
        name = compact(account['holder'])
        if name and name in text:
            names.setdefault(name, []).append(i)
    if names:
        spans = []
        for name in names:
            spans.extend((m.start(), m.end(), name) for m in re.finditer(re.escape(name), text))
        holders = set()
        right = 0
        for start, end, name in sorted(spans, key=lambda span: (span[0], -span[1])):
            if end <= right:
                continue
            if start < right or len(names[name]) != 1:
                return []
            holders.add(names[name][0])
            right = end
        return sorted(holders)
    if re.search(r'账号|账户号|户名|账户名称|测试号',text):
        return []
    if re.search(r'上述账户|以上账户|前述账户|全部账户|所有账户',text):
        return list(range(len(accounts)))
    if len(accounts) == 1 or shared:
        return list(range(len(accounts)))
    return []


def _after_period(context):
    return re.fullmatch(r'[,。;]*此后(?:年利率|利率)?调整[为至]',context) is not None


def _following_other_time(previous, context, suffix, accounts):
    """An unqualified alternative immediately following one bounded period starts at its exclusive end."""
    if not previous or not previous.get('end_date_exclusive') or previous.get('requires_review'):
        return ''
    if not re.fullmatch(r'[,。.;:]*'+OTHER_TIME_RATE,context):
        return ''
    if re.search(r'如果|若|条件|支取|支用|提取|超[出过]|(?:高|低)于|限[于额]|仅限|未(?:再|重新)?(?:出具|签署|续签|签订)',
                 previous.get('raw_clause','')+suffix):
        return ''
    if (re.search(r'账号|账户|户名|产品|其中|\d{8,}',suffix)
            or any(a.get('holder') and compact(a['holder']) in suffix for a in (accounts or []))):
        return ''
    return previous['end_date_exclusive']


def _segments(text, accounts=None):
    text = compact(text)
    segments, warnings = [], []
    previous = 0
    shared = False
    for rate, unit in _rate_mentions(text):
        # A date in a completed unrelated sentence is not an effective date.
        prefix = re.split(r'[。；;]', text[previous:rate.start()])[-1]
        subject = text[previous:rate.start()]
        other = OTHER_TIME.match(rate.group()) is not None
        prior = segments[-1] if segments else None
        suffix = re.split(r'[。；;]', text[rate.end():], maxsplit=1)[0]
        next_start = _following_other_time(prior,text[previous:rate.start(1)],suffix,accounts) if other else ''
        if accounts is not None:
            # Inspect the trailing qualifier too (e.g. "适用账户未指定").
            scope = _clause_scope(subject + suffix, accounts, shared)
            if next_start:
                scope = prior['_scope']
            if re.search(r'上述账户|以上账户|前述账户|全部账户|所有账户', subject):
                shared = bool(scope) and len(scope) == len(accounts)
            elif re.search(r'\d{8,}|账号|户名|账户名称|测试号', subject):
                shared = False
        dates = list(DATE.finditer(prefix))
        segment = {'rate_raw': rate.group(1)+('%' if unit == 'percent' else ''),
                   'rate_unit': unit, 'effective_date': '',
                   'raw_clause': (prefix+rate.group(0))[-1200:]}
        if re.search(r'(?:未|没有)(?:再|重新)?(?:出具|签署|续签|签订)', prefix):
            segment.update(condition_kind='nonrenewal', requires_review=True)
        if unit == 'auto':
            warnings.append('rate_unit_ambiguous: 裸数利率未明确单位，须人工确认')
        try:
            if other:
                if not next_start or (accounts is not None and not scope):
                    raise ValueError('No preceding bounded rate for the same accounts')
                segment['effective_date'] = next_start
            elif len(dates)>=2 and re.search(r'至|到|[~～—]', prefix[dates[-2].end():dates[-1].start()]):
                start, end = _date(dates[-2]), _date(dates[-1])
                if re.match(r'\(?不含\)?', prefix[dates[-2].end():]):
                    start += timedelta(days=1)
                if not re.match(r'\(?不含\)?', prefix[dates[-1].end():]):
                    end += timedelta(days=1)
                if end <= start:
                    raise ValueError('Invalid period')
                segment.update(effective_date=start.strftime('%Y%m%d'),end_date_exclusive=end.strftime('%Y%m%d'))
            elif dates:
                start = _date(dates[-1])
                if re.match(r'\(?不含\)?', prefix[dates[-1].end():]):
                    start += timedelta(days=1)
                segment['effective_date'] = start.strftime('%Y%m%d')
            elif (segments and segments[-1].get('end_date_exclusive')
                  and (('到期' in prefix and ('次日' in prefix or '到期后' in prefix)) or _after_period(text[previous:rate.start(1)]))
                  and (accounts is None or (scope and scope == segments[-1].get('_scope')))):
                segment['effective_date'] = segments[-1]['end_date_exclusive']
            else:
                raise ValueError('Rate has no effective date')
        except ValueError:
            # Keep the incomplete clause. The domain validator must see it and
            # block comparison/export instead of silently extending an old rate.
            warnings.append('rate_date_unresolved: 利率缺少可确认的生效日期或区间无效')
        if accounts is not None:
            segment['_scope'] = scope
        segments.append(segment)
        previous = rate.end()
    if not segments:
        warnings.append('rates_missing: 未识别到明确利率段，请核对原函')
    return segments,warnings


def _section(page):
    tokens = _tokens(page)
    body_y = _body_boundary(tokens)
    last_label_y = max((t['y'] for t in tokens if _label(t) and t['y'] < body_y), default=0)
    body_rows = []
    section = {'accounts': _accounts(page), 'text': [], 'banks': [], 'closed': False,
               'title': False, 'continued': False, 'header': None, 'signed_date': ''}
    non_signer = False
    rows = _lines(tokens)
    for row in rows:
        value = _join_tokens(row)
        condensed = compact(value)
        signature_date = re.match(r'^(?:签署|签发|出具|发信|打印)?日期[:：]', condensed)
        if signature_date:
            section['signed_date'] = condensed.split(':',1)[-1].split('：',1)[-1]
            if row[0]['y'] > float(page.get('height') or 1)*.55:
                section['closed'] = True
            continue
        if re.fullmatch(r'\d{1,4}',condensed) and row[0]['y'] > float(page.get('height') or 1)*.85:
            continue
        body_rows.append((row[0]['y'], condensed))
        if re.fullmatch(r'(?:同业)?活期存款利率(?:通知)?函',condensed):
            section['title'] = True
        if re.search(r'续页|续表|接上页',condensed):
            section['continued'] = True
        labels = [(t, _label(t)) for t in row if _label(t)]
        if {'holder','account','opening_bank'} <= {key for _,key in labels}:
            section['header'] = [(key,round(t['x']/max(float(page.get('width') or 1),1),2)) for t,key in labels]
        bank = re.sub(r'^(?:落款机构|落款银行)[:：]', '', condensed)
        explicit_bank = bank != condensed
        if NON_SIGNER_ROLE.match(condensed):
            non_signer = True
            continue
        if non_signer and not explicit_bank and BANK.fullmatch(bank):
            continue
        non_signer = False
        if (explicit_bank or row[0]['y'] > body_y) and '银行' in bank and re.search(r'(?:银行|分行|支行|营业部|营业室|有限公司)$',bank) and len(bank)<100 and not _label(row[0]):
            section['banks'].append(bank)
            section['closed'] = True
    # Metadata, batch dates and account text are not interest-period evidence.
    # Prefer an actual account/rate paragraph; otherwise retain the rate line
    # with a missing date rather than borrowing an unrelated earlier date.
    starts = [y for y,value in body_rows if y > last_label_y and
              (re.search(r'上述账户|该账户|以上账户|前述账户', value)
               or re.match(r'^(?:本期|自\d{4}|于\d{4}|从\d{4}|\d{4}[年/.-])', value))]
    if not starts:
        starts = [y for y,value in body_rows if y > last_label_y and _rate_mentions(value)]
    begin = min(starts, default=float('inf'))
    section['text'] = ''.join(value for y,value in body_rows if y >= begin)
    section['has_rates'] = bool(_rate_mentions(section['text']))
    width,height=page.get('width') or 1,page.get('height') or 1
    def source_cell(t):
        left=max(0,100*t['x0']/width);top=max(0,100*t['y0']/height)
        right=min(100,100*t['x1']/width);bottom=min(100,100*t['y1']/height)
        box=dict(x=left,y=top,width=right-left,height=bottom-top) if right>left and bottom>top else None
        return signatures.cell(t['text'],left,page.get('index',0)+1,box)
    positioned=[[source_cell(t) for t in row] for row in rows]
    section['signerRows']=positioned
    proof=signatures.resolve_rows(positioned)
    if proof:
        section.update(signerEvidence=proof,banks=[proof['bank']] if proof['bank'] else [],closed=True)
    return section


def business_pages(pages):
    """Keep source OCR intact; ring inscriptions do not identify the signing bank."""
    filtered=[]
    for page in pages:
        excluded=set((page.get('seal_evidence') or {}).get('inscription_line_indices',()))
        filtered.append(dict(page,lines=[line for i,line in enumerate(page.get('lines',[])) if i not in excluded]) if excluded else page)
    return filtered


def parse_pages(pages):
    from .rate_pdf_layout import matrix_accounts, numbered_header, unmatched_anchors, restriction_terms, settlement_evidence
    pages = business_pages(pages)
    all_lines = [line for page in pages for line in page.get('lines',[])]
    result = {'is_template': is_rate(all_lines), 'institution': '', 'stamp_present': None,
              'signed_date': '', 'accounts': [], 'warnings': [], 'unresolved_clauses': []}
    if not result['is_template']:
        result['warnings'] = ['non_template: 非活期存款利率函，未提取业务数据']
        return result
    if pages and all(page.get('stamp_present') is False for page in pages):
        result['stamp_present'] = False
    matrix = matrix_accounts(pages)
    groups, footer_banks, previous = [], [], None
    notice = 0
    notice_had_title = notice_closed = False
    signer_rows=[]
    for page in pages:
        section = _section(page)
        signer_rows.extend(section['signerRows'])
        signature = page.get('signature_evidence', {})
        if ('date_candidates' not in signature and signature.get('printed_line') and
                signature.get('method')=='signature_red_separation_arc_v1' and signature.get('lines')):
            signature = dict(signature)
            _signature_dates(page,signature)
        if signature.get('date_candidates') is not None:
            section['signed_date'] = signature.get('signed_date', '')
            if signature.get('date_conflict'):
                result['warnings'].append('signed_date_conflict: 同一签署栏日期证据冲突，请人工核对')
        if signature.get('institution') and not section['banks'] and not section.get('signerEvidence'):
            section['banks'].append(signature['institution'])
        footer_banks.extend(section['banks'])
        if section['signed_date']:
            result['signed_date'] = section['signed_date']
        if page.get('stamp_present') is True:
            result['stamp_present'] = True
        current = groups[-1] if groups else None
        if section['title']:
            if not matrix and notice_had_title and notice_closed:
                notice += 1
            notice_had_title, notice_closed = True, False
        notice_closed = notice_closed or section['closed']
        # A new account/title establishes a new scope. A continued account table
        # needs explicit continuation or identical horizontal headers, and no
        # prior rate/body/closing evidence. Never carry dates across a new scope.
        table_continuation = bool(current and previous and not previous['closed'] and not current['has_rates']
            and section['accounts'] and not section['title']
            and (section['continued'] or (section['header'] and section['header']==previous['header'])))
        clause_continuation = bool(current and previous and not previous['closed'] and not section['accounts']
            and not section['title'] and (section['continued']
            or re.search(r'上述账户|本期|到期|执行.*利率|按照.*利率',section['text'])
            or (re.search(r'(?:利率|执行|按照)[^。；;]*$',previous['text']) and re.match(r'[0-9lIO.]+%',section['text']))))
        if not (table_continuation or clause_continuation or (matrix and current)):
            current = {'accounts': [], 'texts': [], 'has_rates': False, 'notice': notice}
            groups.append(current)
        if matrix:
            current['accounts'] = matrix
        else:
            current['accounts'].extend(section['accounts'])
        settlement = settlement_evidence(page)
        if settlement:
            if 'settlement_marks' in page:
                settlement['marks'] = page['settlement_marks']
            result['settlement'] = settlement
        text = '' if matrix and page is not pages[-1] else section['text']
        if text:
            current.setdefault('source_texts', []).append((page.get('index',0), text))
        current['has_rates'] = current['has_rates'] or section['has_rates']
        previous = section
    unique_banks = list(dict.fromkeys(footer_banks))
    proof=signatures.resolve_rows(signer_rows)
    if proof:
        if any(signatures.bank_name(value) and value!=proof['bank'] for value in unique_banks):
            proof=dict(proof,status='unresolved',bank='',page=None,box=None,textRange=None)
        result['signerEvidence']=proof
        unique_banks=[proof['bank']] if proof['bank'] else []
    if any(w.startswith('signed_date_conflict:') for w in result['warnings']):
        result['signed_date'] = ''
    if len(unique_banks)==1:
        result['institution'] = unique_banks[0]
    elif len(unique_banks)>1:
        result['warnings'].append('institution_conflict: 多页出现不同落款机构，请拆分或人工确认函件归属')
    principals = []
    notice_accounts = {}
    if notice:
        for group in groups:
            notice_accounts.setdefault(group['notice'], set()).update(a.get('account', '') for a in group['accounts'])
    for group_index, group in enumerate(groups):
        known = {}
        for page, text in group.get('source_texts', []):
            ordinary, conditions, amounts = restriction_terms(text, page, group['accounts'])
            # A signed closing followed by a new title bounds an otherwise
            # ambiguous rule to the accounts of its own notice. These are
            # candidates for review, not affirmative ownership of the rule.
            candidates = notice_accounts.get(group['notice'], set())
            if candidates and all(isinstance(a,str) and a.isascii() and a.isdigit() for a in candidates):
                for rule in (*conditions, *amounts):
                    if not rule['scope_accounts']:
                        rule['notice_candidates'] = sorted(candidates)
            group['texts'].append(ordinary)
            if conditions:
                result.setdefault('conditions', []).extend(conditions)
            principals.extend(amounts)
            if any(not entry['scope_accounts'] for entry in [*conditions,*amounts]):
                result['warnings'].append('condition_scope_unresolved: 条件适用账户需人工核对')
            if any(entry['condition_kind']=='unresolved' for entry in conditions):
                result['warnings'].append('condition_rate_unresolved: 触发分支利率需人工核对')
        for account in group['accounts']:
            warning = account.pop('_field_warning', None)
            if warning and warning not in result['warnings']:
                result['warnings'].append(warning)
        segments,warnings = _segments(''.join(group['texts']), group['accounts'])
        for segment in segments:
            matches = [(page, text) for page,text in group.get('source_texts', [])
                       if segment['raw_clause'] and segment['raw_clause'] in text]
            if len(matches) == 1:
                page, text = matches[0]
                segment['source_page'] = page
                if segment.get('end_date_exclusive'):
                    tail = text.split(segment['raw_clause'],1)[1]
                    adjustment = re.search(r'(?:在)?符合监管[^。]{0,240}(?:不予调整|进行调整)[。]?',tail)
                    if adjustment:
                        segment.update(condition_kind='base_period', adjustment_clause=adjustment[0])
        result['warnings'].extend(warnings)
        for i,segment in enumerate(segments):
            if not segment['_scope']:
                result['unresolved_clauses'].append({'id':f'scope-{group_index}-clause-{i}',
                    'raw_text':segment['raw_clause'], 'rate_raw':segment['rate_raw'],
                    'rate_unit':segment['rate_unit'], 'effective_date':segment['effective_date'],
                    'reason':'账户适用范围无法确认，须逐条人工归属并校正'})
        for account_index, account in enumerate(group['accounts']):
            key = tuple(compact(account[field]) for field in ('account','holder','opening_bank'))
            if key not in known:
                known[key] = account
                result['accounts'].append(account)
            for segment in segments:
                if account_index not in segment['_scope']:
                    continue
                assigned = {k:v for k,v in segment.items() if k != '_scope'}
                if assigned not in known[key]['segments']:
                    known[key]['segments'].append(assigned)
    if len(principals)==1:
        result['principal'] = principals[0]
    elif principals:
        result['principals'] = principals
    if not result['accounts']:
        result['warnings'].append('accounts_missing: 未定位可靠账户块，请对照原函补录')
    if pages and (numbered_header(pages[0]) or
                  (pages[0].get('numbered_table_candidate') and not pages[0].get('table_grid'))):
        missing = unmatched_anchors(pages, result['accounts'])
        result['accounts'].extend(missing)
        result['completeness'] = {'extracted':len(result['accounts']), 'verified': bool(matrix),
                                  'last_serial':matrix[-1]['serial'] if matrix else None}
        if missing:
            result['completeness'].update(verified=False, unconfirmed_rows=len(missing))
        if not result['completeness']['verified']:
            result['warnings'].append('table_incomplete: 表线、序号或跨页归属不完整，请逐页核对')
    if result['unresolved_clauses']:
        result['warnings'].append('rate_scope_unresolved: 存在未决利率条款，阻断核对通过与导出')
    if not result['institution']:
        result['warnings'].append('institution_unresolved: 落款银行机构未识别')
    return result


def _signature_dates(page, evidence):
    from .rate_seal import source_date_box
    printed = evidence.get('printed_line')
    if not printed:
        return
    evidence.pop('signed_date',None)
    evidence.pop('date_conflict',None)
    left, top, right, bottom = evidence['ring_box']
    a,b,c,d = printed['box']
    candidates, dates = [], {}
    for source, lines in [('page', page['lines']), ('crop', evidence['lines'])]:
        for line in lines:
            match = re.fullmatch(r'(?:签署|签发|出具)?日期[:：]('+DATE.pattern+r')', compact(line['text']))
            if not match:
                continue
            try:
                date_key = _date(DATE.fullmatch(match[1]))
            except ValueError:
                continue
            box = list(_box(line)) if source=='page' else source_date_box(evidence,line)
            if not box:
                continue
            cx, cy = (box[0]+box[2])/2, (box[1]+box[3])/2
            same_side = (left <= cx <= right and a-(d-b) <= cx <= c+(d-b)
                         and b <= cy <= bottom+(bottom-top)*.8)
            candidates.append({'source':source, 'raw':line['text'],'box':box,'on_signer_side':same_side})
            if same_side:
                dates.setdefault(date_key,match[1])
    evidence['date_candidates'] = candidates
    if len(dates)==1:
        evidence['signed_date'] = next(iter(dates.values()))
    elif dates:
        evidence['date_conflict'] = True


def _read_signature(image, page, seal, bridge, offline_ocr, temp):
    from .rate_seal import signature_crops
    rings = [c for c in seal['candidates'] if c['color']=='red' and c['ring']
             and c['box'][1] > image.height*.45]
    if len(rings) != 1:
        return
    section = _section(page)
    if section['signed_date'] and section['banks'] and seal['present']:
        return
    ring = rings[0]
    sheet, evidence = signature_crops(image, ring['box'])
    page['signature_evidence'] = evidence
    with tempfile.TemporaryDirectory(dir=temp) as directory:
        path = Path(directory)/'signature.png'
        sheet.save(path)
        try:
            proc = subprocess.run([offline_ocr.executable,str(bridge),str(offline_ocr.ppocr_module),
                                   str(path),directory],capture_output=True,timeout=25,**_hidden())
            if proc.returncode:
                raise ValueError
            lines = json.loads(proc.stdout)['pages'][0]['lines']
        except (ValueError, OSError, IndexError, KeyError, subprocess.TimeoutExpired):
            evidence['warning'] = 'signature_crop_unreadable'
            return
    evidence['lines'] = lines
    print_height = evidence['print_view_size'][1]
    banks, seal_text = set(), []
    for line in lines:
        value = compact(line['text'])
        y = _box(line)[1]
        if print_height <= y < evidence['date_view_top']:
            seal_text.append(value)
            continue
        if y < print_height and re.fullmatch(r'[\u3400-\u9fff]{2,35}银行[\u3400-\u9fff]{0,32}(?:有限公司|分行|支行|营业部)',value):
            banks.add(value)
    # Only printed text intersecting the signature ring can establish the signer.
    # Retain both readings when recovering the end of a clipped institution.
    left, top, right, bottom = ring['box']
    printed = [t for t in _tokens(page) if top <= t['y'] <= bottom and t['x1'] >= left
               and t['x0'] <= right and '银行' in t['clean']]
    if len(printed)==1:
        token = printed[0]
        evidence['printed_line'] = {'raw':token['text'], 'box':[token['x0'],token['y0'],token['x1'],token['y1']]}
        if token['clean'] in section['banks']:
            evidence['institution'] = token['clean']
        elif len(banks)==1 and next(iter(banks)).startswith(token['clean']):
            evidence['institution'] = banks.pop()
        _signature_dates(page,evidence)
    if re.search(r'银行|(?:合同|业务|财务|结算)专用章', ''.join(seal_text)):
        seal.update(present=True, box=ring['box'], method='local_red_ring_and_inscription')


def recognize(path, offline_ocr):
    path = Path(path)
    if path.suffix.lower() in ('.xls', '.xlsx'):
        from .rate_excel_letter import extract_workbook
        return extract_workbook(path.read_bytes(), path.suffix.lower()[1:])
    if offline_ocr.backend != 'ppocr' or not offline_ocr.ppocr_module:
        raise RecognitionFailure('ocr', 'OCR_NOT_CONFIGURED')
    if not path.is_file() or not 0 < path.stat().st_size <= 16*1024*1024:
        raise RecognitionFailure('input', 'INPUT_INVALID')
    from PIL import Image
    from .rate_seal import detect_rate_seal
    with ocr_directory() as temp:
        source = conversion = word_data = None
        original_pdf = path.suffix.lower() == '.pdf'
        if path.suffix.lower() == '.docx':
            from .rate_documents import convert_docx
            try:
                word_data = path.read_bytes()
                path, source, conversion = convert_docx(word_data, temp)
            except RecognitionFailure:
                raise
            except (TimeoutError, subprocess.TimeoutExpired):
                raise RecognitionFailure('conversion', 'CONVERSION_TIMEOUT') from None
            except ImportError:
                raise RecognitionFailure('conversion', 'DEPENDENCY_MISSING') from None
            except Exception:
                raise RecognitionFailure('conversion', 'CONVERSION_FAILED') from None
        bridge = Path(__file__).resolve().parent.parent/'scripts/rate-ppocr-bridge.cjs'
        try:
            process = subprocess.run([offline_ocr.executable,str(bridge),str(offline_ocr.ppocr_module),str(path),temp],
                capture_output=True,timeout=180,**_hidden())
        except (TimeoutError, subprocess.TimeoutExpired):
            raise RecognitionFailure('ocr', 'OCR_TIMEOUT') from None
        except OSError:
            raise RecognitionFailure('ocr', 'OCR_RUNTIME_MISSING') from None
        if process.returncode:
            raise RecognitionFailure('ocr', 'OCR_TIMEOUT' if process.returncode == 3 else 'OCR_FAILED')
        try:
            ocr = json.loads(process.stdout)
            if not isinstance(ocr, dict) or not isinstance(ocr.get('pages'), list):
                raise ValueError('Invalid OCR structure')
        except (ValueError, TypeError):
            raise RecognitionFailure('ocr', 'OCR_OUTPUT_INVALID') from None
        if source is not None:
            ocr['source'] = source
            ocr['conversion'] = conversion
        from .rate_pdf_layout import numbered_header, settlement_evidence, settlement_marks, table_grid
        pages = ocr['pages']
        numbered = bool(original_pdf and pages and is_rate(pages[0]['lines'])
                        and {'cnaps','account','opening_bank','holder'} <= {_label(t) for t in _tokens(pages[0])}
                        and _section(pages[0])['header'])
        for page in pages:
            preview = Path(page.pop('preview'))
            if preview.parent.resolve()!=Path(temp).resolve():
                raise ValueError('OCR页路径不合法')
            with Image.open(preview) as image:
                seal = detect_rate_seal(image, page['lines'])
                if numbered:
                    page['table_grid'] = table_grid(image)
                    if page is pages[0]:
                        numbered = numbered_header(page)
                        if numbered:
                            page['numbered_table_candidate'] = True
                if original_pdf and page is pages[-1] and is_rate(pages[0]['lines']):
                    _read_signature(image, page, seal, bridge, offline_ocr, temp)
                if original_pdf:
                    settlement = settlement_evidence(page)
                    if settlement:
                        page['settlement_marks'] = settlement_marks(image, settlement)
            page['seal_evidence'] = seal
            page['stamp_present'] = seal['present']
        result = parse_pages(pages)
        if word_data is not None:
            from .rate_word import extract
            result = extract(word_data, pages, result)
        return ocr,result
