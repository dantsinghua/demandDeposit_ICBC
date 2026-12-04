"""Offline OCR with explicit layout evidence; no inferred financial values."""
import csv
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata

LEGACY_FIELDS = ('row_number', 'product_name', 'scale_yi', 'active_management',
                 'actual_manager', 'investment_advisor', 'holders_text', 'contact_name', 'contact_phone')
SPV_FIELDS = ('row_number', 'product_name', 'spv_code', *LEGACY_FIELDS[2:])


def _box(line):
    pts = line.get('box') or []
    if len(pts) < 4:
        raise ValueError('OCR 坐标缺失')
    xs, ys = [float(p['x']) for p in pts], [float(p['y']) for p in pts]
    if not all(math.isfinite(v) for v in xs + ys):
        raise ValueError('OCR 坐标无效')
    return min(xs), min(ys), max(xs), max(ys)


def _join(tokens):
    # Preserve line breaks while joining adjacent Chinese OCR tokens within a cell.
    groups = []
    for token in sorted(tokens, key=lambda t: (t[1], t[0])):
        if not groups or abs(token[1] - groups[-1][0][1]) > max(3, token[3] * .5):
            groups.append([])
        groups[-1].append(token)
    return '\n'.join(''.join(t[2] for t in sorted(g, key=lambda t: t[0])) for g in groups)


def _confirmed_data_start(lines, columns, rows, fields=LEGACY_FIELDS):
    """Find header anchors in distinct columns, not merely a ruled rectangle."""
    names = {'product_name': ('产品全称', '产品名称', '产品全'), 'scale_yi': ('产品规模', '最新产品规', '最新规模'),
             'active_management': ('是否主动',), 'actual_manager': ('实际管理人',), 'investment_advisor': ('投资顾问', '投资顾'),
             'contact_name': ('联系人',), 'contact_phone': ('联系电话',)}
    aliases = {fields.index(k): v for k, v in names.items() if k in fields}
    gap = rows[1] - rows[0]
    groups = {column: [] for column in aliases}
    for line in lines:
        try:
            x0, y0, x1, y1 = _box(line)
        except (KeyError, TypeError, ValueError):
            continue
        cy, cx = (y0+y1)/2, (x0+x1)/2
        if not max(0, rows[0]-5*gap) <= cy < rows[1]:
            continue
        for column in aliases:
            if columns[column] <= cx < columns[column+1]:
                text = re.sub(r'\W', '', str(line.get('text', '')))
                if text:
                    groups[column].append((x0, cy, text, y1-y0, y1))
                break
    hits = {}
    for column, tokens in groups.items():
        text, bottoms = '', []
        line_groups = []
        for token in sorted(tokens, key=lambda t: (t[1], t[0])):
            if not line_groups or abs(token[1] - line_groups[-1][0][1]) > max(3, token[3]*.5):
                line_groups.append([])
            line_groups[-1].append(token)
        for group in line_groups:
            for _, _, token, _, bottom in sorted(group, key=lambda t: t[0]):
                text += token
                bottoms.extend([bottom] * len(token))
        for alias in aliases[column]:
            offset = text.find(alias)
            if offset >= 0:
                hits[column] = max(bottoms[offset:offset+len(alias)])
                break
    if fields.index('product_name') not in hits or len(hits) < 3:
        return None
    bottom = max(hits.values())
    return next((y for y in rows[:-1] if y >= bottom-1), None)


def _footer_dates(text):
    from .domain import NUMERIC_GLYPHS
    glyphs = '0-9lIiOo〇○零bg'
    matches = re.finditer(r'(?<![0-9A-Za-z])(['+glyphs+r']{4})\s*[年/-]\s*(['+glyphs+r']{1,2})\s*[月/-]\s*(['+glyphs+r']{1,2})(?:日)?(?!\d)',
                          unicodedata.normalize('NFKC', text))
    raw_dates = list(dict.fromkeys(match.group(0) for match in matches))
    dates = [raw.translate(NUMERIC_GLYPHS) for raw in raw_dates]
    return {'signed_date_raw': ' / '.join(raw_dates), 'signed_date': ' / '.join(dates),
            'date_corrections': [{'raw': raw, 'value': corrected, 'rule': 'date_digit_glyph'}
                                 for raw, corrected in zip(raw_dates, dates) if raw != corrected]}


def parse_table(lines, width, height, grid=None):
    result = {'document_type': 'icbc_repo_due_diligence', 'products': [],
              'institution': '', 'signed_date': '', 'stamp_text': '', 'warnings': []}
    if not grid:
        # Without table geometry only an explicit bottom date label is evidence.
        # It never supplies products or a seal, and never consumes a body date.
        dated = []
        for line in lines:
            try:
                _, y0, _, y1 = _box(line)
            except (ValueError, TypeError, KeyError):
                continue
            text = str(line.get('text', ''))
            if (y0+y1)/2 > height*.82 and re.match(r'^\s*日期\s*[:：]', text):
                dated.append(text)
        result.update(_footer_dates('\n'.join(dated)))
        result['warnings'].append('layout_unresolved: 未定位可靠表格，请对照原图录入')
        return result
    grid = dict(grid)
    xs, ys = grid.get('columns', []), grid.get('rows', [])
    fields = tuple(grid.get('fields') or (SPV_FIELDS if len(xs) == 11 else LEGACY_FIELDS))
    # Legacy geometry-only callers have no confirmed fields. Resolve their
    # SPV variant only from every column header in the first ruled band.
    # A semantic locator's explicit mapping is never reinterpreted by body text.
    if grid.get('automatic') and not grid.get('fields') and len(ys) >= 2:
        physical = grid.get('physical_columns', [])
        if len(physical) >= len(SPV_FIELDS)+1:
            from .table_layout import _header_matches
            tokens = []
            for line in lines:
                try:
                    tokens.append((str(line.get('text', '')), *_box(line)))
                except (KeyError, TypeError, ValueError):
                    continue
            candidate = physical[:8] + physical[-3:]
            if _header_matches(tokens, candidate, SPV_FIELDS, ys[0], ys[1]):
                xs, fields = candidate, SPV_FIELDS
    if (len(xs) != len(fields)+1 or len(ys) < 2 or not all(math.isfinite(v) for v in xs + ys)
            or any(a >= b for a, b in zip(xs, xs[1:]))
            or any(a >= b for a, b in zip(ys, ys[1:]))
            or not (0 <= xs[0] < xs[-1] <= width and 0 <= ys[0] < ys[-1] <= height)):
        result['warnings'].append('layout_invalid: 表格边界无效')
        return result
    if grid.get('automatic'):
        start = _confirmed_data_start(lines, xs, ys, fields)
        if start is None:
            result['warnings'].append('layout_header_unconfirmed: 无法确认表头与产品区分界，请对照原图录入')
            return result
        ys = [y for y in ys if y >= start]
        result['warnings'].append('header_confirmed: 已根据表头坐标确定产品区，表头不计入产品')
    cells = [[[] for _ in fields] for _ in range(len(ys) - 1)]
    outside, footer = [], []
    for line in lines:
        text = str(line.get('text', '')).strip()
        if not text:
            continue
        try:
            x0, y0, x1, y1 = _box(line)
        except (KeyError, TypeError, ValueError):
            result['warnings'].append('invalid_box: ' + text)
            continue
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        c = next((i for i in range(len(fields)) if xs[i] <= cx < xs[i + 1]), None)
        r = next((i for i in range(len(ys) - 1) if ys[i] <= cy < ys[i + 1]), None)
        if c is None or r is None:
            outside.append((x0, cy, text, y1-y0))
            if cy > max(ys[-1], height*.82):
                footer.append((x0, cy, text, y1-y0))
            continue
        if not re.search(r'[\w\u4e00-\u9fff]', text):
            continue
        cells[r][c].append((x0, cy, text, y1 - y0))
        if float(line.get('confidence', 0)) < .85:
            result['warnings'].append(f'low_confidence: 第{r+1}行 {fields[c]}: {text}')
        if x0 < xs[c] - 2 or x1 > xs[c + 1] + 2 or y0 < ys[r] - 2 or y1 > ys[r+1] + 2:
            result['warnings'].append(f'cell_boundary: 第{r+1}行 {fields[c]}: {text}')
    for row_index, row in enumerate(cells):
        product = {field: _join(tokens) for field, tokens in zip(fields, row)}
        if any(product[k].strip() for k in fields[1:]):
            product['field_boxes'] = {field: [xs[i], ys[row_index], xs[i+1], ys[row_index+1]]
                                      for i, field in enumerate(fields)}
            result['products'].append(product)
            if not product['product_name'].strip():
                result['warnings'].append('missing_product_name: 存在产品全称未识别的行')
    if not result['products']:
        result['warnings'].append('no_product_recognized: 未识别到有效产品，请核对是否空白或无法辨认')
    if outside:
        result['warnings'].append('outside_table: 表格外原文，请核对签章和日期：\n' + _join(outside))
    footer_text = _join(footer)
    # R06: retain visible date text; do not impose calendar/freshness/expiry rules.
    result.update(_footer_dates(footer_text))
    stamp = re.search(r'机构盖章\s*[/／、]?\s*签字\s*[:：]?\s*(.*)', footer_text, re.S)
    if stamp:
        visible = re.split(r'日期\s*[:：]?|\d{4}\s*[年/-]', stamp.group(1), maxsplit=1)[0].strip()
        # A personal signature is not a business field. Only institution-like
        # text is retained here as a candidate; image evidence confirms a seal.
        if re.fullmatch(r'[\u4e00-\u9fffA-Za-z0-9（）()·\s]{2,100}(?:公司|银行|基金|信托)', visible):
            result['stamp_text'] = visible
            result['stamp_institution'] = visible
            result['institution'] = visible
    result['warnings'] = list(dict.fromkeys(result['warnings']))
    return result


def _centers(values):
    groups = []
    for v in values:
        if not groups or v > groups[-1][-1] + 2:
            groups.append([])
        groups[-1].append(v)
    return [round(sum(g)/len(g)) for g in groups]


def detect_grid(image):
    """Detect ruled rows/columns, then check compatibility with the target template."""
    gray = image.convert('L')
    scale = min(1, 1600 / max(gray.size))
    if scale < 1:
        gray = gray.resize((round(gray.width * scale), round(gray.height * scale)))
    w, h = gray.size
    pixels = gray.load()
    horizontal = _centers([y for y in range(h)
                           if sum(pixels[x, y] < 130 for x in range(w)) > w * .73])
    runs = []
    for start in range(len(horizontal) - 1):
        first_gap = horizontal[start+1] - horizontal[start]
        if not h*.012 < first_gap < h*.12:
            continue
        end = start + 1
        while end + 1 < len(horizontal) and .55 * first_gap <= horizontal[end+1] - horizontal[end] <= 1.8 * first_gap:
            end += 1
        if end - start >= 1:
            runs.append(horizontal[start:end+1])
    for rows in sorted(runs, key=len, reverse=True):
        top, bottom = rows[0] + 3, rows[-1] - 3
        if bottom <= top:
            continue
        xs = _centers([x for x in range(w)
                       if sum(pixels[x, y] < 130 for y in range(top, bottom)) > (bottom-top)*.72])
        if len(xs) < 10:
            continue
        # Extra subdivisions in the trustee region are combined, not counted as people.
        logical = xs[:7] + xs[-3:]
        span = logical[-1] - logical[0]
        ratios = [(x-logical[0])/span for x in logical] if span else []
        expected = (0, .039, .180, .232, .283, .371, .444, .817, .903, 1)
        # Textual header confirmation remains mandatory. Wider variants that add
        # SPV are resolved from their header in parse_table, not forced into nine cells.
        if not ratios or (any(abs(a-b) > .055 for a, b in zip(ratios, expected)) and len(xs) < 11):
            continue
        return {'automatic': True, 'columns': [x/scale for x in logical], 'rows': [y/scale for y in rows],
                'physical_columns': [x/scale for x in xs]}
    return None


class OfflineOcr:
    def __init__(self, backend='tesseract', executable=None, ppocr_module=None):
        if backend not in ('tesseract', 'ppocr'):
            raise ValueError('未知OCR后端')
        self.backend = backend
        self.executable = executable or ('node' if backend == 'ppocr' else 'tesseract')
        self.ppocr_module = ppocr_module

    def status(self):
        executable = shutil.which(self.executable)
        if not executable and Path(self.executable).is_file():
            executable = self.executable
        if not executable:
            return {'status': 'unavailable', 'backend': self.backend, 'reason': '未找到本地OCR执行程序'}
        if self.backend == 'ppocr' and not self.ppocr_module:
            return {'status': 'unconfigured', 'backend': 'ppocr', 'reason': '尚未配置农银 light-ocr 模块目录'}
        if self.backend == 'tesseract':
            try:
                probe = subprocess.run([executable, '--list-langs'], capture_output=True, timeout=10, **_hidden())
                if probe.returncode or b'chi_sim' not in probe.stdout or b'eng' not in probe.stdout:
                    return {'status': 'unavailable', 'backend': self.backend, 'reason': '缺少 chi_sim/eng 本地语言模型'}
            except (OSError, subprocess.TimeoutExpired):
                return {'status': 'unavailable', 'backend': self.backend, 'reason': 'OCR程序未能启动'}
        return {'status': 'configured', 'backend': self.backend, 'reason': '执行程序已配置，实际识别结果以任务状态为准'}

    def _recognize(self, path, timeout=180):
        if self.backend == 'ppocr':
            if not self.ppocr_module:
                raise RuntimeError('未配置 PP-OCR 模块')
            bridge = Path(__file__).resolve().parent.parent / 'scripts' / 'ppocr-bridge.cjs'
            proc = subprocess.run([self.executable, str(bridge), str(self.ppocr_module), str(path)],
                                  capture_output=True, timeout=timeout, **_hidden())
            if proc.returncode:
                raise RuntimeError('PP-OCR 启动或识别失败，请核对本地模块、模型及平台')
            result = json.loads(proc.stdout)
            return result['lines']
        proc = subprocess.run([self.executable, str(path), 'stdout', '-l', 'chi_sim+eng', '--psm', '11', 'tsv'],
                              capture_output=True, timeout=timeout, **_hidden())
        if proc.returncode:
            raise RuntimeError('Tesseract 识别失败，请核对执行程序及 chi_sim/eng 模型')
        lines = []
        for row in csv.DictReader(io.StringIO(proc.stdout.decode('utf-8')), delimiter='\t'):
            text = (row.get('text') or '').strip()
            if not text or row.get('level') != '5':
                continue
            x, y, w, h = [int(row[k]) for k in ('left', 'top', 'width', 'height')]
            lines.append({'text': text, 'confidence': max(0, float(row['conf']))/100,
                          'box': [{'x': x, 'y': y}, {'x': x+w, 'y': y},
                                  {'x': x+w, 'y': y+h}, {'x': x, 'y': y+h}]})
        return lines

    def recognize(self, path, *, deadline=None):
        from PIL import Image, ImageOps, ImageDraw
        def read_lines(image_path):
            if deadline is None:
                return self._recognize(image_path)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('回购PDF识别超过整份耗时限制')
            return self._recognize(image_path, timeout=min(180, remaining))

        with Image.open(path) as source:
            base = ImageOps.exif_transpose(source).convert('RGB')
        attempts = []
        with tempfile.TemporaryDirectory(prefix='icbc-ocr-') as tmp:
            for angle in (0, 90, 270, 180):
                im = base.rotate(angle, expand=True)
                header = im.crop((0, 0, im.width, max(1, round(im.height*.44))))
                header.thumbnail((1600, 900))
                header_path = Path(tmp) / f'header-{angle}.png'
                header.save(header_path)
                header_lines = read_lines(header_path)
                title_text = ''.join(l['text'] for l in header_lines).replace(' ', '')
                title = ('尽职调查' in title_text and ('回购' in title_text or '工银理财' in title_text))
                anchors = sum(term in title_text for term in ('产品全称', '产品规模', '主动管理', '投资顾问', '委托人', '联系电话'))
                if not title and anchors < 4:
                    attempts.append((0, angle, im.size, header_lines, None, False))
                    continue
                grid = detect_grid(im)
                cleaned = im.copy()
                if grid:
                    draw = ImageDraw.Draw(cleaned)
                    for y in grid['rows']:
                        draw.line((grid['columns'][0], y, grid['columns'][-1], y), fill='white', width=3)
                    for x in grid['physical_columns']:
                        draw.line((x, grid['rows'][0], x, grid['rows'][-1]), fill='white', width=3)
                image_path = Path(tmp) / f'orientation-{angle}.png'
                cleaned.save(image_path)
                lines = read_lines(image_path)
                # Header OCR alone is not used as a source of field values.
                # Confirm full-image rows/columns against its actual text boxes.
                from .table_layout import locate_table
                grid = locate_table(im, lines)
                text = ''.join(l['text'] for l in lines)
                title = title or anchors >= 4
                score = int(title)*10000 + sum(len(l['text'])*l['confidence'] for l in lines)
                attempts.append((score, angle, im.size, lines, grid, title))
                if title and grid:
                    break
        _, angle, (width, height), lines, grid, title = max(attempts, key=lambda a: a[0])
        result = parse_table(lines if title else [], width, height, grid if title else None)
        result['is_template'] = title
        if not title:
            result['document_type'] = 'unrecognized'
            result['warnings'] = ['non_template: 未匹配回购尽调表，已跳过业务识别']
        else:
            seal = detect_seal(base.rotate(angle, expand=True))
            result.update(stamp_present=seal['present'], stamp_institution='', stamp_text='', institution='')
            if seal['box']:
                with tempfile.TemporaryDirectory(prefix='icbc-seal-') as seal_tmp:
                    seal_image = base.rotate(angle, expand=True).crop(tuple(seal['box']))
                    seal_path = Path(seal_tmp) / 'seal.png'
                    seal_image.save(seal_path)
                    seal_lines = read_lines(seal_path)
                seal_text = ''.join(l['text'] for l in seal_lines)
                result['stamp_text'] = seal_text
                # Prefer a complete institution-bearing OCR line; never invent
                # sender identity from the document's fixed bank addressee.
                names = [l['text'] for l in seal_lines if re.search(r'(?:公司|银行|基金|信托)', l['text'])]
                if len(names) == 1:
                    result['stamp_institution'] = result['institution'] = names[0]
                seal['ocr_lines'] = seal_lines
            result['stamp_evidence'] = seal
            self._enrich_products(result, lines, grid)
        result['warnings'].insert(0, 'manual_review_required: 所有识别字段均需人工核对')
        ocr = {'backend': self.backend, 'orientation': angle, 'imageWidth': width, 'imageHeight': height,
               'lines': lines, 'text': '\n'.join(l['text'] for l in lines), 'grid': grid,
               'rotationTried': [a[1] for a in attempts]}
        return ocr, result

    @staticmethod
    def _enrich_products(result, lines, grid):
        for product in result['products']:
            product.setdefault('spv_code', '')
            product.setdefault('leverage_ratio', '')
            product['manager'] = product.get('actual_manager') or (
                result.get('stamp_institution', '') if product.get('active_management') == '是' else '')
            if product.get('actual_manager') and 'actual_manager' in product.get('field_boxes', {}):
                product['field_boxes']['manager'] = product['field_boxes']['actual_manager']
            confidences = {}
            for field, value in product.items():
                if not isinstance(value, str) or not value:
                    continue
                matching = [float(l.get('confidence', 0)) for l in lines
                            if l.get('text') and (str(l['text']) in value or value in str(l['text']))]
                confidences[field] = min(matching, default=0)
            if product['manager'] and product['manager'] == result.get('stamp_institution'):
                confidences['manager'] = min((float(l.get('confidence', 0)) for l in result.get('stamp_evidence', {}).get('ocr_lines', [])), default=0)
            product['field_confidence'] = confidences
            from .domain import REQUIRED_FIELDS
            product['confidence'] = min((confidences.get(k, 0) for k in REQUIRED_FIELDS), default=0)
            product['raw_fields'] = {k: v for k, v in product.items() if isinstance(v, str)}
        # Only an explicitly labeled leverage number is eligible. The printed
        # formula and the 20% trustee threshold never produce leverage values.
        for line in lines:
            text = str(line.get('text', ''))
            if re.search(r'[0-9]\s*[/÷×*+:：\-]\s*[0-9]', text):
                continue
            match = re.search(r'杠杆率\s*[:：=]?\s*([0-9lIOobg.。/\\]+(?:[%倍])?)', text)
            if not match:
                continue
            if len(result['products']) == 1:
                result['products'][0]['leverage_ratio'] = match.group(1)
                result['products'][0]['raw_fields']['leverage_ratio'] = match.group(1)
            else:
                result['warnings'].append('leverage_unassigned: 杠杆率需确认所属产品：' + match.group(1))


def detect_seal(image):
    """Conservative red-seal candidate in the signing area, not authenticity."""
    from collections import deque
    im = image.convert('RGB')
    scale = min(1, 900/max(im.size))
    im = im.resize((max(1, round(im.width*scale)), max(1, round(im.height*scale))))
    width, height = im.size
    pixels = im.load()
    red = set()
    for y in range(round(height*.62), height):
        for x in range(width):
            r, g, b = pixels[x, y]
            if r > 95 and r-g > 45 and r-b > 30:
                red.add((x, y))
    if len(red) < 60:
        return {'present': None, 'box': None, 'method': 'no_confirmed_red_seal', 'authenticity_checked': False}
    # Group nearby ink by a coarse grid, joining letters in the same seal.
    blocks = {(x//8, y//8) for x,y in red}
    groups = []
    while blocks:
        start = blocks.pop(); group = {start}; queue = deque([start])
        while queue:
            x,y = queue.popleft()
            for dx in (-1,0,1):
                for dy in (-1,0,1):
                    nxt=(x+dx,y+dy)
                    if nxt in blocks:
                        blocks.remove(nxt);group.add(nxt);queue.append(nxt)
        groups.append(group)
    for group in sorted(groups,key=len,reverse=True):
        ink=[(x,y) for x,y in red if (x//8,y//8) in group]
        left,top=min(x for x,y in ink),min(y for x,y in ink)
        right,bottom=max(x for x,y in ink)+1,max(y for x,y in ink)+1
        w,h=right-left,bottom-top
        if len(ink)>=90 and w>=28 and h>=25 and .5<=w/h<=2.2:
            box=[max(0,int((left-8)/scale)),max(0,int((top-8)/scale)),
                 min(image.width,int((right+8)/scale)),min(image.height,int((bottom+8)/scale))]
            return {'present': True,'box':box,'method':'red_seal_candidate','authenticity_checked':False}
    return {'present':None,'box':None,'method':'unconfirmed_colored_ink','authenticity_checked':False}


def _hidden():
    return {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
