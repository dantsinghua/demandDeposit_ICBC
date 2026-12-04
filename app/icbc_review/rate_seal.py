"""Whole-page rate-letter seal evidence; image presence, never authenticity."""
from collections import deque
import math
import re

from .ocr import _box


def _components(ink):
    blocks = {}
    for x, y in ink:
        blocks.setdefault((x // 5, y // 5), []).append((x, y))
    while blocks:
        start, points = blocks.popitem()
        queue = deque([start])
        while queue:
            x, y = queue.popleft()
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    neighbor = (x + dx, y + dy)
                    found = blocks.pop(neighbor, None)
                    if found is not None:
                        points.extend(found)
                        queue.append(neighbor)
        yield points


def _shapes(ink, scale, size, color):
    candidates = []
    for points in _components(ink):
        if len(points) < 70:
            continue
        left = min(x for x, _ in points)
        top = min(y for _, y in points)
        right = max(x for x, _ in points) + 1
        bottom = max(y for _, y in points) + 1
        width, height = right - left, bottom - top
        if width < 24 or height < 24 or not .45 <= width / height <= 2.7:
            continue
        # A ring must have ink around most angles, not just a red dot, a
        # rectangular text box, or a bank name printed in red.
        angles, rim = set(), 0
        for x, y in points:
            nx = (2 * (x - left) + 1) / width - 1
            ny = (2 * (y - top) + 1) / height - 1
            radius = nx * nx + ny * ny
            if .72 <= radius <= 1.16:
                rim += 1
                angles.add(int((math.atan2(ny, nx) + math.pi) * 32 / (2 * math.pi)) % 32)
        coverage = len(angles) / 32
        ring = coverage >= .75 and rim / len(points) >= .45
        box = [max(0, int(left / scale)), max(0, int(top / scale)),
               min(size[0], math.ceil(right / scale)), min(size[1], math.ceil(bottom / scale))]
        candidates.append({'box': box, 'color': color, 'ring': ring,
                           'angular_coverage': round(coverage, 3),
                           'rim_fraction': round(rim / len(points), 3)})
    return candidates


def _ink_text(image, lines, candidate):
    """Require the OCR text to be inside, and actually touch the candidate ink."""
    x0, y0, x1, y1 = candidate['box']
    values, red_inscriptions = [], []
    for index,line in enumerate(lines):
        a, b, c, d = _box(line)
        if not (x0 <= (a + c) / 2 <= x1 and y0 <= (b + d) / 2 <= y1):
            continue
        area = max(1, (c - a) * (d - b))
        if max(0, min(c, x1) - max(a, x0)) * max(0, min(d, y1) - max(b, y0)) < area * .8:
            continue
        if candidate['color'] == 'red':
            crop = image.crop((max(0, int(a)), max(0, int(b)), min(image.width, int(c)), min(image.height, int(d))))
            colors = list(crop.getdata())
            red = sum(r > 95 and r - g > 45 and r - blue > 30 for r, g, blue in colors)
            dark = sum(min(r, g, blue) < 160 for r, g, blue in colors)
            if red < 10 or red / max(1, dark) < .35:
                continue
            # Printed black text can overlap a red stamp. Only separate ink-only
            # inscriptions; the source OCR and its geometry remain available.
            if red >= .98 * max(1,dark) and re.search(r'银行|公章|专用章',str(line.get('text',''))):
                red_inscriptions.append(index)
        values.append(str(line.get('text', '')))
    return ''.join(values), red_inscriptions


def detect_rate_seal(image, lines):
    """Return True/False/None with visual and co-located OCR evidence.

    False means neither full-page color nor monochrome scan found a plausible
    seal. Poor image resolution, unrecognized ink and seal wording without a
    supported outline remain unknown. No result authenticates a bank seal.
    """
    image = image.convert('RGB')
    scale = min(1, 900 / max(image.size))
    small = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))))
    red, dark = [], []
    for y in range(small.height):
        for x in range(small.width):
            r, g, b = small.getpixel((x, y))
            if r > 95 and r - g > 45 and r - b > 30:
                red.append((x, y))
            if max(r, g, b) < 235 and max(r, g, b) - min(r, g, b) <= 30:
                dark.append((x, y))
    candidates = _shapes(red, scale, image.size, 'red') + _shapes(dark, scale, image.size, 'monochrome')
    evidence = {'present': None, 'box': None, 'method': 'full_page_shape_and_text',
                'authenticity_checked': False, 'scanned_colors': ['red', 'monochrome'],
                'candidates': candidates}
    inscriptions = set()
    for candidate in candidates:
        if not candidate['ring']:
            continue
        candidate['text'], inscribed = _ink_text(image, lines, candidate)
        if re.search(r'银行|(?:业务|合同|财务|结算)专用章|公章', candidate['text']):
            inscriptions.update(inscribed)
            if not evidence['present']:
                evidence.update(present=True, box=candidate['box'])
    if evidence['present']:
        if inscriptions:
            evidence['inscription_line_indices']=sorted(inscriptions)
        return evidence
    wording = ''.join(str(line.get('text', '')) for line in lines)
    uncertain = candidates or re.search(r'公章|专用章|测试章', wording)
    if not uncertain and min(image.size) >= 600:
        evidence.update(present=False, method='full_page_no_seal_candidate')
    return evidence


def signature_crops(image, box):
    """Separate print and red seal ink in a bounded region around a detected ring."""
    from PIL import Image, ImageChops
    left, top, right, bottom = box
    w, h = right-left, bottom-top
    region = (max(0, left-w), max(0, top-h//5),
              min(image.width, right+w), min(image.height, bottom+h//2))
    crop = image.crop(region).convert('RGB')
    crop.thumbnail((1200, 680))
    red, green, blue = crop.split()
    excess = ImageChops.subtract(red, ImageChops.darker(green, blue))
    print_ink = ImageChops.lighter(red, excess.point(lambda v: 255 if v > 14 else 0))
    print_ink = print_ink.point(lambda v: 255 if v >= 170 else min(255, int(v*.8)))
    ring = image.crop(box).convert('RGB').resize((280, 280))
    red, green, blue = ring.split()
    seal_ink = ImageChops.subtract(red, ImageChops.darker(green, blue)).point(
        lambda v: 255-max(0,min(255,(v-12)*5)))
    # Straighten the upper circular inscription so the ordinary horizontal OCR
    # detector can read it. Keep the unwarped red-only view for central wording.
    arc = Image.new('L', (700, 80), 255)
    src, dst = seal_ink.load(), arc.load()
    for x in range(arc.width):
        a = math.radians(-205 + 230*x/(arc.width-1))
        for y in range(arc.height):
            radius = 132 - y*.75
            dst[x,y] = src[round(139.5 + radius*math.cos(a)), round(139.5 + radius*math.sin(a))]
    date_region = (max(0,left-round(.65*w)), max(0,top+int(.60*h)),
                   min(image.width,right+round(.7*w)), min(image.height,bottom+int(.25*h)))
    date_strip = image.crop(date_region).convert('RGB').getchannel('R')
    date_strip = date_strip.resize((min(1200, date_strip.width*2),
                                    min(360, date_strip.height*2)), Image.Resampling.LANCZOS)
    date_top = print_ink.height+420
    sheet = Image.new('L', (max(print_ink.width, arc.width, date_strip.width), date_top+date_strip.height), 255)
    sheet.paste(print_ink, (0,0))
    sheet.paste(seal_ink, (0, print_ink.height+20))
    sheet.paste(arc, (0, print_ink.height+320))
    sheet.paste(date_strip, (0,date_top))
    return sheet, {'print_box': list(region), 'ring_box': list(box),
                   'print_view_size': list(print_ink.size), 'arc_degrees': [-205,25],
                   'date_box': list(date_region), 'date_view_top': date_top,
                   'date_view_size': list(date_strip.size),
                   'method': 'signature_red_separation_arc_v1'}


def source_date_box(evidence, line):
    """Invert only the two Cartesian views. Seal-only/arc/padding pixels have no date role."""
    x0, y0, x1, y1 = _box(line)
    if y0 >= evidence['date_view_top']:
        box = evidence['date_box']
        # Older retained montages used the same bounded twofold resize.
        width,height = evidence.get('date_view_size', (min(1200,(box[2]-box[0])*2),
                                                       min(360,(box[3]-box[1])*2)))
        y0 -= evidence['date_view_top']
        y1 -= evidence['date_view_top']
    else:
        box = evidence['print_box']
        width,height = evidence['print_view_size']
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
        return None
    sx, sy = (box[2]-box[0])/width, (box[3]-box[1])/height
    return [box[0]+x0*sx,box[1]+y0*sy,box[0]+x1*sx,box[1]+y1*sy]
