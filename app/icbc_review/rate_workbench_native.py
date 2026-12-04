"""Server-owned review policy derived solely from the original document's visible native content."""
from functools import lru_cache
from io import BytesIO
import base64
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from .rate_documents import WORD, validate_docx
from .rate_workbench_doc import read_doc

W='{'+WORD+'}'
PDFIUM_MODULE=None


def configure_pdfium(ocr):
    global PDFIUM_MODULE
    module=getattr(ocr,'ppocr_module',None)
    if module:
        PDFIUM_MODULE=Path(module).resolve()
        _inspect.cache_clear()


def pdfium_library():
    configured=os.getenv('ICBC_PDFIUM_LIBRARY')
    if configured:
        p=Path(configured)
        return p if p.is_absolute() and p.is_file() else None
    parents=Path(__file__).resolve().parents
    package=parents[4]/'.runtime/ppocr/node_modules/@arcships/light-ocr' if len(parents)>4 else None
    modules=[PDFIUM_MODULE,Path(os.environ['ICBC_TEST_OCR_MODULE']) if os.getenv('ICBC_TEST_OCR_MODULE') else None,package]
    if sys.platform=='win32':
        names=['light-ocr-win32-x64/pdfium/pdfium.dll']
    else:
        names=['light-ocr-linux-x64-gnu/pdfium/libpdfium.so','light-ocr-linux-arm64-gnu/pdfium/libpdfium.so']
    for mod in modules:
        if mod:
            for name in names:
                p=mod.parent/name
                if p.is_file():return p
    if os.name!='nt':
        for name in ('/usr/lib/libreoffice/program/libpdfiumlo.so','/usr/lib/x86_64-linux-gnu/libpdfium.so','/usr/lib/libpdfium.so'):
            if Path(name).is_file():return Path(name)
    return None


def pdf_info(path):
    lib=pdfium_library()
    if not lib:return []
    try:
        result=subprocess.run([sys.executable,'-I','-B',str(Path(__file__).with_name('rate_workbench_pdf.py')),str(lib),str(path)],
            stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=25,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if result.returncode or len(result.stdout)>16*1024*1024:return []
        return json.loads(result.stdout)
    except (ValueError,OSError,subprocess.TimeoutExpired):
        return []


def substantive(text):
    chars=''.join(text.split())
    if not chars:return False
    if re.fullmatch(r'(?i)(?:第|page|p\.?|[-—])?\d+(?:(?:页?[/共]|of)\d+)?页?[-—]?',chars):
        return False
    words=re.findall(r'[\u3400-\u9fff]|[A-Za-z]+',text)
    return len(words)>=6 or (len(words)>=2 and len(chars)>=10)


def _scan_policy(text, coverage, unread_image=False):
    # Complete native fields establish nothing about a second, raster clause.
    if unread_image or coverage >= 0.18:
        return 'MANUAL'
    return 'NATIVE_TEXT' if substantive(text) else 'EMPTY'


def _small_mark(image):
    """Recognize a small isolated graphic; unreadable images need optical review."""
    from PIL import Image, ImageChops, ImageDraw, ImageOps
    from .rate_seal import detect_rate_seal
    image.thumbnail((192,192))
    preview=image.convert('RGBA')
    rgb=Image.new('RGB',preview.size,'white')
    rgb.paste(preview,mask=preview.getchannel('A'))
    # Ignore the anti-aliased paper around a mark. Text and a mark plus text
    # have detached ink, including when letters are reversed out of a dark box.
    red,green,blue=rgb.split()
    mask=ImageChops.darker(ImageChops.darker(red,green),blue).point(
        lambda value: 255 if value < 218 else 0)
    box=mask.getbbox()
    if box is None:
        return True
    corners=((0,0),(rgb.width-1,0),(0,rgb.height-1),(rgb.width-1,rgb.height-1))
    if any(min(rgb.getpixel(point))<218 for point in corners):
        return False
    # A colored circular stamp can contain detached pieces of its inscription.
    # Separately printed black text, or ink beyond its ring, is not a stamp.
    small=rgb.crop(box)
    if .65 <= small.width/max(1,small.height) <= 1.55:
        ink=[(r,g,b) for r,g,b in small.getdata() if min(r,g,b)<218]
        if ink and all(r>g+24 and r>b+16 for r,g,b in ink):
            for candidate in detect_rate_seal(small,[])['candidates']:
                if candidate['ring'] and candidate['box']==[0,0,small.width,small.height]:
                    return True
    # A single graphic without enclosed lettering is a mark. Ordinary text
    # images contain multiple components, independent of the image's shape.
    mask=ImageOps.expand(mask.crop(box),border=1,fill=0)
    point=next((i for i,value in enumerate(mask.getdata()) if value),None)
    if point is None:
        return True
    ImageDraw.floodfill(mask,(point%mask.width,point//mask.width),128)
    if mask.getextrema()[1]==255:
        return False
    ImageDraw.floodfill(mask,(0,0),128)
    # Allow one hole (e.g. an outline logo), but not reverse-printed words.
    hole=next((i for i,value in enumerate(mask.getdata()) if value==0),None)
    if hole is not None:
        ImageDraw.floodfill(mask,(hole%mask.width,hole//mask.width),128)
    return mask.getextrema()[0]==128


def word_layout(data):
    validate_docx(data)
    with ZipFile(BytesIO(data)) as z:
        root=ET.fromstring(z.read('word/document.xml'))
        relpath='word/_rels/document.xml.rels'
        rels={}
        if relpath in z.namelist():
            rels={r.get('Id'):posixpath.normpath(posixpath.join('word',r.get('Target',''))) for r in ET.fromstring(z.read(relpath))
                  if r.get('Type','').endswith('/image') and not r.get('TargetMode')}
        pages=[dict(parts=[],images=[],coverage=0,unread_image=False)]
        marks={}
        size=root.find('.//'+W+'pgSz')
        try:
            page_area=float(size.get(W+'w'))*float(size.get(W+'h'))*635**2 if size is not None else 8.5*11*914400**2
            if not page_area>0:raise ValueError()
        except (TypeError,ValueError): page_area=8.5*11*914400**2
        def nextpage():
            pages.append(dict(parts=[],images=[],coverage=0,unread_image=False))
        for para in root.iter(W+'p'):
            before=para.find(W+'pPr/'+W+'pageBreakBefore')
            if before is not None and before.get(W+'val','1') not in ('0','false','off') and (pages[-1]['parts'] or pages[-1]['images']):
                nextpage()
            for n in para.iter():
                page=pages[-1]
                if n.tag==W+'t':page['parts'].append(n.text or '')
                elif n.tag==W+'br' and n.get(W+'type')=='page':nextpage()
                elif n.tag in (W+'br',W+'tab'):page['parts'].append('\n' if n.tag==W+'br' else '\t')
                elif n.tag in (W+'drawing',W+'pict'):
                    ids=[]
                    for item in n.iter():
                        tag=item.tag.split('}')[-1]
                        if tag in ('blip','imagedata'):
                            rid=next((v for k,v in item.attrib.items() if k.split('}')[-1] in ('embed','id')),None)
                            if rid in rels and rels[rid] in z.namelist():ids.append(rels[rid])
                    for name in ids:
                        if name not in page['images']:page['images'].append(name)
                    extent=next((e for e in n.iter() if e.tag.endswith('}extent') and e.get('cx')),None)
                    if ids:
                        try:area=int(extent.get('cx'))*int(extent.get('cy'))/page_area
                        except (AttributeError,TypeError,ValueError):
                            area=0.5
                            for shape in n.iter():
                                style=shape.get('style','')
                                dims=[re.search(r'(?:^|;)\s*'+key+r'\s*:\s*([0-9.]+)\s*(pt|in|cm|mm|px)',style,re.I) for key in ('width','height')]
                                if all(dims):
                                    factors={'pt':12700,'in':914400,'cm':360000,'mm':36000,'px':9525}
                                    try:area=float(dims[0][1])*factors[dims[0][2].lower()]*float(dims[1][1])*factors[dims[1][2].lower()]/page_area
                                    except ValueError:pass
                                    break
                        page['coverage']+=max(0,area)
                        for name in ids:
                            if not 0 < area <= .04:
                                page['unread_image']=True
                            elif not page['unread_image']:
                                if name not in marks:
                                    from PIL import Image
                                    with Image.open(BytesIO(z.read(name))) as image:
                                        marks[name]=_small_mark(image)
                                page['unread_image']=not marks[name]
            pages[-1]['parts'].append('\n')
    return [dict(text=''.join(p['parts']).strip('\n'),raster=min(1,p['coverage']),images=p['images'],
                 unread_image=p['unread_image']) for p in pages]


def _doc_images(cf):
    # Only inspect the Word drawing stream; stdout, network and Office are never involved.
    if 'data' not in cf.entries:return []
    from PIL import Image
    import warnings
    data=cf.stream('data')
    assets=[]
    for match in re.finditer(b'\x89PNG\r\n\x1a\n|\xff\xd8\xff',data):
        if len(assets)>=100:break
        start=match.start()
        if match.group().startswith(b'\x89'):
            end=data.find(b'IEND\xaeB\x60\x82',start+8)
            end=end+8 if end>=0 else -1
        else:
            end=data.find(b'\xff\xd9',start+2)
            end=end+2 if end>=0 else -1
        if end<0:continue
        asset=data[start:end]
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('error',Image.DecompressionBombWarning)
                with Image.open(BytesIO(asset)) as image:
                    if image.width*image.height>40000000:continue
                    image.verify()
            assets.append(asset)
        except (OSError,ValueError,Image.DecompressionBombError,Image.DecompressionBombWarning):continue
    return assets


def _empty():
    return dict(policy='MANUAL',pages=[],pdfPages=[])


@lru_cache(maxsize=6)
def _inspect(pathstr,size,mtime):
    path=Path(pathstr)
    if not 0<size<=16*1024*1024:return _empty()
    suffix=path.suffix.lower()
    if suffix=='.pdf':
        raw=pdf_info(path)
        if not raw:return _empty()
        pages=[]
        for p in raw:
            ptext='\n'.join(r[0] for r in p['lines'])
            unread=p.get('unreadImage',bool(p['raster']))
            if not unread and p.get('smallImages'):
                from PIL import Image
                unread=any(not _small_mark(Image.frombytes('RGB',(w,h),base64.b64decode(raw)))
                           for w,h,raw in p['smallImages'])
            pages.append(dict(text=ptext,raster=p['raster'],images=[],unread_image=unread))
        pdfpages=[]
        for i,p in enumerate(raw):
            lines=[dict(text=t,confidence=1,box=[dict(x=xx,y=yy) for xx,yy in ((x,y),(r,y),(r,b),(x,b))])
                   for t,x,y,r,b in p['lines']]
            pdfpages.append(dict(index=i,width=p['width'],height=p['height'],lines=lines))
    elif suffix=='.docx':
        pages=word_layout(path.read_bytes())
        pdfpages=[]
    elif suffix=='.doc':
        texts,cf=read_doc(path.read_bytes())
        imgs=_doc_images(cf)
        pages=[dict(text=t,raster=0,images=[]) for t in texts]
        if imgs and not any(substantive(t) for t in texts):
            pages=[dict(text='',raster=1,images=[i]) for i in range(len(imgs))]
        elif imgs:
            # Word 97 has no dependable display rectangle without layout. Large
            # bitmaps plus a caption alone cannot establish a native business page.
            from PIL import Image
            unread=False
            for asset in imgs:
                with Image.open(BytesIO(asset)) as im:
                    if (min(im.size)>=440 and max(im.size)>=700) or not _small_mark(im):unread=True
            for p in pages:
                if not substantive(p['text']) or unread:p['raster']=1
        pdfpages=[]
    else:return _empty()
    states={_scan_policy(p['text'],p['raster'],p.get('unread_image',False)) for p in pages}
    policy='NATIVE_TEXT' if 'NATIVE_TEXT' in states and 'MANUAL' not in states else 'MANUAL'
    return dict(policy=policy,pages=pages,pdfPages=pdfpages)


def inspect_native(path):
    p=Path(path)
    st=p.stat()
    return _inspect(str(p.resolve()),st.st_size,st.st_mtime_ns)


def review_policy(path):
    return inspect_native(path)['policy']


def word_asset(path,number,part=1):
    pages=inspect_native(path)['pages']
    if not 1<=number<=len(pages) or not 1<=part<=len(pages[number-1]['images']):raise KeyError('page')
    item=pages[number-1]['images'][part-1]
    if path.suffix.lower()=='.docx':
        with ZipFile(path) as z:data=z.read(item)
    else:
        _,cf=read_doc(path.read_bytes())
        data=_doc_images(cf)[item]
    from PIL import Image
    with Image.open(BytesIO(data)) as image:
        if image.width*image.height>40_000_000:raise ValueError('原件图像超过上限')
        image.thumbnail((2200,3000))
        out=BytesIO()
        image.convert('RGB').save(out,format='PNG')
    return out.getvalue()
