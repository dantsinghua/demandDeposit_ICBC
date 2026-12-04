"""Read numbered, ruled account tables in page pixels. Coordinates are OCR pixels."""
from bisect import bisect_right
from collections import Counter
import math
import re
from statistics import median

from PIL import Image


def _projection(mask, horizontal):
    size = (1, mask.height) if horizontal else (mask.width, 1)
    return mask.resize(size, Image.Resampling.BOX).tobytes()


def _peaks(profile, floor):
    groups = []
    for pos, strength in enumerate(profile):
        if strength >= floor:
            if not groups or pos - groups[-1][-1] > 3:
                groups.append([])
            groups[-1].append(pos)
    return [int(median(group)) for group in groups]


def table_grid(image):
    """Deskew using long horizontal ink projections, then locate perpendicular rules."""
    gray = image.convert('L')
    gray.thumbnail((1100, 1600))
    mask = gray.point(lambda x: 255 if x < 180 else 0)
    small = mask.copy()
    small.thumbnail((560, 800), Image.Resampling.BOX)

    def rotate(im, angle):
        return im.rotate(angle, resample=Image.Resampling.BILINEAR)

    def score(im, angle):
        return sum(max(0, n - 65) ** 2 for n in _projection(rotate(im, angle), True))

    coarse = max((n / 4 for n in range(-12, 13)), key=lambda a: score(small, a))
    angle = max((coarse + n / 20 for n in range(-5, 6)), key=lambda a: score(mask, a))
    aligned = rotate(mask, angle)
    ys = _peaks(_projection(aligned, True), 91)
    if not 2 <= len(ys) <= 502:
        return None
    band = aligned.crop((0, ys[0], aligned.width, ys[-1]))
    xs = _peaks(_projection(band, False), 100)
    if not 5 <= len(xs) <= 12:
        return None
    return {'angle': round(angle, 3), 'width': gray.width, 'height': gray.height,
            'columns': xs, 'rows': ys}


def _positions(page):
    from .rate_ocr import _tokens
    g = page['table_grid']
    xs, ys = g['columns'], g['rows']
    angle = math.radians(g['angle'])
    c, s = math.cos(angle), math.sin(angle)
    for t in _tokens(page):
        dx = (t['x'] / page['width'] - .5) * g['width']
        dy = (t['y'] / page['height'] - .5) * g['height']
        x, y = g['width']/2 + c*dx + s*dy, g['height']/2 - s*dx + c*dy
        i, j = bisect_right(ys, y)-1, bisect_right(xs, x)-1
        yield i, j, y, x, t


def _cells(page):
    from .rate_ocr import compact
    xs, ys = page['table_grid']['columns'], page['table_grid']['rows']
    cells = [[[] for _ in xs[:-1]] for _ in ys[:-1]]
    for i, j, y, x, t in _positions(page):
        if 0 <= i < len(cells) and 0 <= j < len(xs)-1:
            cells[i][j].append((y, x, t['text']))
    return [[compact(''.join(t[2] for t in sorted(cell))) for cell in row] for row in cells]


def _header(row):
    from .rate_ocr import LABELS
    fields = [next((key for key, names in LABELS.items() if cell in names), None) for cell in row]
    required = {None, 'account', 'holder', 'opening_bank', 'cnaps'}
    if set(fields) not in (required, required | {'product_code'}) or len(fields) != len(set(fields)):
        return None
    index = fields.index(None)
    if row[index] not in ('', '序号', '编号'):
        return None
    fields[index] = 'serial'
    return fields


def numbered_header(page):
    """A four-field header alone cannot identify a numbered table."""
    if page.get('table_grid'):
        first_row = _cells(page)[0]
        fields = _header(first_row)
        if not fields:
            return False
        serial = fields.index('serial')
        return any(j == serial and i > 0 and re.fullmatch(r'[0-9]{1,4}', t['clean'])
                   for i,j,_,_,t in _positions(page)) or first_row[serial] in ('序号','编号')
    from .rate_ocr import _tokens
    return any(t['clean'] in ('序号','编号') for t in _tokens(page))


def unmatched_anchors(pages, accounts):
    """Audit OCR number lanes independently of the last detected horizontal rule."""
    from .rate_ocr import _account_fields, _lines
    if not pages[0].get('table_grid'):
        return []
    fields = _header(_cells(pages[0])[0])
    if not fields:
        return []
    consumed = Counter()
    existing = {}
    for a in accounts:
        if a.get('account'):
            existing[(a['source_page'],a['account'])] = a
        for k in ('serial','account'):
            if a.get(k):
                consumed[(a['source_page'],k,str(a[k]))] += 1
    missing = []
    for page in pages:
        if not page.get('table_grid') or len(page['table_grid']['columns']) != len(fields)+1:
            continue
        # The print lanes, including ink below the last rule, survive a broken
        # bottom border. Only a whole numeric token can be an independent anchor.
        candidates = []
        for i,j,_,_,t in _positions(page):
            if not (0 <= j < len(fields) and i >= 0):
                continue
            k = fields[j]
            if not ((k == 'serial' and re.fullmatch(r'[0-9]{1,4}', t['clean']))
                    or (k == 'account' and re.fullmatch(r'[0-9]{1,80}',t['clean']))):
                continue
            key = (page['index'], k, t['clean'])
            used = consumed[key] > 0
            if used:
                consumed[key] -= 1
            candidates.append(dict(t, field=k, used=used))
        for row in _lines(candidates):
            # Do not pair multiple numbers in an ambiguous OCR band by order.
            bands = [row] if len({t['field'] for t in row}) == len(row) else [[t] for t in row]
            for band in bands:
                unused = [t for t in band if not t['used']]
                if not unused:
                    continue
                values = {t['field']:t['clean'] for t in band}
                observed = existing.get((page['index'],values.get('account')))
                if observed and not observed.get('serial') and len(unused)==1 and unused[0]['field']=='serial':
                    observed.update(serial=int(unused[0]['clean']),row_unconfirmed=True)
                    continue
                a = _account_fields(values,page['index'])
                if 'serial' in values:
                    a['serial'] = int(values['serial'])
                a['anchor_evidence'] = [{'field':t['field'],'raw':t['text'],'box':[t['x0'],t['y0'],t['x1'],t['y1']]} for t in band]
                a['row_unconfirmed'] = True
                missing.append(a)
    return missing


def matrix_accounts(pages):
    """Require matching physical columns, continuous printed numbers and a single letter scope."""
    from .rate_ocr import _account_fields, _tokens
    if not pages or not all(p.get('table_grid') for p in pages):
        return None
    rows = []
    fields = widths = None
    for n, page in enumerate(pages):
        grid = page['table_grid']
        xs = grid['columns']
        ratios = [(x-xs[0])/(xs[-1]-xs[0]) for x in xs]
        cells = _cells(page)
        labels = _header(cells[0])
        if n == 0:
            fields, widths = labels, ratios
            if not fields:
                return None
        elif (any(re.fullmatch(r'(?:同业)?活期存款利率(?:通知)?函',t['clean']) for t in _tokens(page))
              or len(ratios) != len(widths) or max(abs(a-b) for a,b in zip(ratios,widths)) > .035):
            return None
        if n < len(pages)-1:
            # An intervening closing or interest paragraph terminates the table
            # even if the next page happens to have identical column widths.
            floor = grid['rows'][-1] / grid['height'] * page['height']
            if any(t['y'] > floor and re.search(r'银行|日期|签署|利率|上述账户|%',t['clean'])
                   for t in _tokens(page)):
                return None
        if labels and labels != fields:
            return None
        for physical, row in enumerate(cells):
            if physical == 0 and labels:
                continue
            values = dict(zip(fields, row))
            serial = values.pop('serial')
            if serial:
                if not re.fullmatch(r'[0-9]{1,4}',serial) or int(serial) != len(rows)+1 or not values['account'].isdigit():
                    return None
                rows.append({'serial': int(serial), 'raw_cells': [], 'source_page': page['index']})
            elif not (n and physical == 0 and rows and not values['account'] and not values['cnaps']
                      and (values['holder'] or values['opening_bank'])):
                return None
            rows[-1]['raw_cells'].append({'page': page['index'], 'row': physical, **values})
    if not rows:
        return None
    accounts = []
    for row in rows:
        values = {key: ''.join(cell[key] for cell in row['raw_cells']) for key in fields if key != 'serial'}
        account = _account_fields(values, row['source_page'])
        accounts.append({**account, **row})
    if len({a['account'] for a in accounts}) != len(accounts):
        return None
    return accounts


def restriction_terms(text, page, accounts=()):
    """Bind an event's rate to its trigger and its owner in this letter group."""
    from .rate_ocr import _clause_scope
    conditions = []
    principals = []
    sentences = re.findall(r'[^。；;]+[。；;]?', text)
    ordinary = []

    def owners(clause):
        if re.search(r'除.{1,60}外|部分(?:产品|账户)|其中一户|适用.{0,6}(?:不明|待定)', clause):
            return []
        return [accounts[i]['account'] for i in _clause_scope(clause, accounts) if accounts[i].get('account')]

    for sentence in sentences:
        for clause in re.split(r'[,，]',sentence):
            for amount in re.finditer(r'(?:存款金额|存款本金)(?:为)?(?:人民币)?(\d+(?:\.\d+)?)(亿|万)?元', clause):
                principals.append({'amount_raw': amount[0], 'number': amount[1], 'unit': (amount[2] or '')+'元',
                                   'source_page': page, 'raw_clause': sentence, 'scope_accounts':
                                   owners(clause if _has_subject(clause,accounts) else sentence)})
        if principals and re.search(r'日终.{0,8}余额.{0,8}(?:不得低于|不低于)', sentence):
            targets = [p for p in principals if p['raw_clause']==sentence or
                       (p['scope_accounts'] and p['scope_accounts']==owners(sentence))]
            if len(targets)==1:
                targets[0]['minimum_balance_clause'] = sentence
            else:
                conditions.append({'condition_kind':'minimum_balance','source_page':page,'requires_review':True,
                                   'raw_clause':sentence,'scope_accounts':owners(sentence)})
        withdraw = re.search(r'(?:提前)?(?:全额|部分)?支取',sentence)
        otherwise = sentence.find('否则',withdraw.end()) if withdraw else -1
        excess = re.search(r'(?:超出|超过|超额).{0,25}(?:余额|部分)', sentence)
        if '%' not in sentence or (otherwise < 0 and not excess):
            ordinary.append(sentence)
            if conditions and '支取顺序' in sentence and '%' not in sentence:
                previous = next((r for r in reversed(conditions) if r['condition_kind']=='early_withdrawal'), None)
                if previous and owners(sentence)==previous['scope_accounts']:
                    previous['raw_clause'] += sentence
            continue
        trigger = withdraw.start() if otherwise >= 0 else excess.start()
        start = 0
        if '%' in sentence[:trigger]:
            boundary = max(sentence.rfind(',',0,trigger),sentence.rfind('，',0,trigger))
            start = boundary+1 if boundary > sentence.rfind('%',0,trigger) else trigger
            ordinary.append(sentence[:start].rstrip(',，')+'。')
        raw = sentence[start:]
        if otherwise >= 0:
            branch = sentence[otherwise+2:]
            rule = {'condition_kind':'early_withdrawal','amount_scope':'full_withdrawal'
                    if '全额支取' in raw else 'withdrawal'}
        else:
            branch = sentence[excess.end():]
            rule = {'condition_kind':'excess_balance','amount_scope':'excess_only'}
        rates = re.findall(r'(?<![\d.])\d+(?:\.\d+)?%',branch)
        value = rates[0] if len(rates)==1 and branch.count('%')==1 else ''
        if not value:
            rule.update(condition_kind='unresolved', raw_sentence=sentence)
        elif otherwise >= 0:
            rule['otherwise_rate_raw'] = value
        # A leading explicit account can also govern a comma-joined event.
        # A narrower explicit subject in the event takes precedence.
        scope = owners(raw) if _has_subject(raw, accounts) else owners(sentence)
        conditions.append({**rule, 'raw_clause':raw, 'rate_raw':value, 'rate_unit':'percent',
                           'source_page':page, 'scope_accounts':scope, 'requires_review':True})
    return ''.join(ordinary), conditions, principals


def _has_subject(text, accounts):
    return (re.search(r'\d{8,}|账号|户名|上述账户|前述账户|以上账户|所有账户|全部账户',text)
            or any(a.get('holder') and a['holder'] in text for a in accounts))


def settlement_evidence(page):
    from .rate_ocr import _tokens, _lines
    rows = _lines(_tokens(page))
    begin = next((i for i,row in enumerate(rows) if any(re.search('利随本清|按季结息',t['clean']) for t in row)), None)
    if begin is None:
        return None
    lines = []
    for row in rows[begin:begin+4]:
        text = ''.join(t['clean'] for t in row)
        if lines and ('上述账户' in text or row[0]['y0'] - lines[-1]['box'][3] > 2.5*row[0]['h']):
            break
        lines.extend({'raw':t['text'], 'box':[t['x0'],t['y0'],t['x1'],t['y1']]} for t in row)
        if '支付存款利息' in text:
            break
    return {'raw_clause': ''.join(t['raw'] for t in lines), 'source_page': page['index'],
            'lines': lines, 'requires_review': True}


def settlement_marks(image, settlement):
    """Record visible shapes alongside the options, leaving their legal meaning open."""
    marks = []
    for line in settlement['lines']:
        options = list(re.finditer(r'利随本清|按季结息|其他', line['raw']))
        if not options:
            continue
        x, y, right, bottom = map(int, line['box'])
        if not (0 <= x < right <= image.width and 0 <= y < bottom <= image.height
                and (right-x)*(bottom-y) <= 400_000):
            continue
        ink = image.crop((x,y,right,bottom)).convert('L').point(lambda v: 255 if v<145 else 0)
        profile = _projection(ink, False)
        shapes = []
        for span in re.finditer(b'[^\x00]+', profile):
            left, end = span.span()
            glyph = ink.crop((left,0,end,ink.height))
            bounds = glyph.getbbox()
            if not bounds:
                continue
            glyph = glyph.crop(bounds)
            if not (.42*ink.height < glyph.width and .85 <= glyph.width/glyph.height <= 1.16):
                continue
            grid = glyph.resize((9,9), Image.Resampling.BOX)
            pix = grid.load()
            density = sum(grid.tobytes())/(81*255)
            border = sum(max(pix[u,0],pix[u,1])+max(pix[u,7],pix[u,8])
                         +max(pix[0,u],pix[1,u])+max(pix[7,u],pix[8,u]) for u in range(1,8))/(28*255)
            diagonal = sum(max(pix[u,u],pix[u,u-1])+max(pix[8-u,u],pix[8-u,u-1])
                           for u in range(2,7))/(10*255)
            symbol = '■' if density>.86 else '☒' if .28<density<.70 and border>.60 and diagonal>.65 else ''
            if symbol:
                shapes.append({'symbol':symbol, 'box':[x+left,y+bounds[1],x+end,y+bounds[3]]})
        if len(shapes) != len(options):
            continue
        for shape, option in zip(shapes, options):
            # Account for the width of the OCR-omitted square at each label.
            expected = x + ink.width*option.start()/max(1,len(line['raw']))
            if abs(shape['box'][0]-expected) <= 2*ink.height:
                marks.append({**shape, 'option':option[0]})
    return marks
