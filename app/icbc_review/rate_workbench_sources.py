"""Translate authenticated originals and existing OCR evidence to workbench drafts."""
from collections import defaultdict
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
import shutil
import threading
import math
import subprocess
import unicodedata
from urllib.parse import quote
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from . import rate_ocr, rate_word, rate_signatures as signatures
from .rate_workbench_native import inspect_native, word_layout
from .ocr import _box
from .rate_documents import WORD
from .rate_domain import business_warnings, normalize_rate
from .rate_errors import RecognitionFailure

W = '{' + WORD + '}'
_SEAL_LABELED = re.compile(r'(?:签署|签发|出具|发信|打印)?日期[:：](\d{4})[年/.\-](\d{1,2})[月/.\-](\d{1,2})日?')
_SEAL_BARE = re.compile(r'^(\d{4})[年/.\-](\d{1,2})[月/.\-](\d{1,2})日?$')


def _seal_iso(year, month, day):
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except (TypeError, ValueError):
        return ''


def _seal_from_chunk(text):
    """函最下面的落款时间。带「日期」的优先；没有标签时只看文末单独一行日期。"""
    compact = re.sub(r'\s+', '', text or '')
    labeled = []
    for match in _SEAL_LABELED.finditer(compact):
        found = _seal_iso(*match.groups())
        if found:
            labeled.append(found)
    unique = list(dict.fromkeys(labeled))
    if len(unique) == 1:
        return unique[0], False
    if len(unique) > 1:
        return '', True
    lines = [re.sub(r'\s+', '', line) for line in (text or '').splitlines() if line.strip()]
    bare = []
    for line in lines[-12:]:
        match = _SEAL_BARE.fullmatch(line)
        if not match:
            continue
        found = _seal_iso(*match.groups())
        if found:
            bare.append(found)
    unique = list(dict.fromkeys(bare))
    if len(unique) == 1:
        return unique[0], False
    if len(unique) > 1:
        return '', True
    return '', False


def seal_date_from_sources(texts, pages, signed_raw=''):
    chunks = []
    if texts:
        chunks.append('\n'.join(texts))
    for page in pages or []:
        if not isinstance(page, dict):
            continue
        if page.get('text'):
            chunks.append(page.get('text'))
        lines = page.get('lines') or []
        if lines:
            chunks.append('\n'.join((line.get('text') or '') if isinstance(line, dict) else str(line) for line in lines))
    if signed_raw:
        chunks.append(signed_raw)
    found = []
    conflict = False
    for chunk in chunks:
        value, bad = _seal_from_chunk(chunk)
        if bad:
            conflict = True
        elif value:
            found.append(value)
    unique = list(dict.fromkeys(found))
    if conflict or len(unique) > 1:
        return '', True
    if len(unique) == 1:
        return unique[0], False
    return '', False


def seal_date_from_draft(draft):
    if not isinstance(draft, dict):
        return ''
    pages = draft.get('previewPages') or []
    texts = [page.get('text') or '' for page in pages if isinstance(page, dict) and page.get('text')]
    return seal_date_from_sources(texts, [], '')[0]
ACCOUNT_KEYS = {'productName': 'holder', 'productCode': 'product_code',
                'bankAccount': 'account', 'paymentAccount': 'cnaps'}
SIGNER_LABEL = re.compile(r'^(?:(?:[甲乙丙丁]方\()?存入方\)?|存款行|落款银行|落款机构|出函行|出函银行|出具机构|通知行|签发银行|银行机构\(支行\))\s*[:：]\s*')
FIELD_TEXT = re.compile(r'开户行|存款行|落款|签署日期|生效|执行利率|年利率|账号|产品代码|存入方|开户银行|上述|本函|特此|具体如下|由此|出具日期|日期[:：]|[%％:：，,。；;\n\r]')
ECONOMIC_RESTRICTION = re.compile(r'提前支取|超(?:出|过).{0,15}(?:本金|余额)|(?:余额|本金).{0,12}(?:超过|高于|低于)|适用于部分|仅限部分')


def _bank_name(value):
    text=unicodedata.normalize('NFKC',str(value or '')).strip()
    text=SIGNER_LABEL.sub('',text,count=1)
    text=re.sub(r'\s*\((?:盖章|公章)\)\s*$','',text).strip()
    if not text or FIELD_TEXT.search(text):
        return ''
    name=re.sub(r'\s+','',text)
    return signatures.bank_name(name)


def _signer_value(candidate, texts, pages, structured_signer=None, *, find_native_signer=False):
    """Use an isolated signer value; account-opening fields cannot identify the issuing bank."""
    documents=[text for text in texts if text and text.strip()]
    documents.extend('\n'.join(line.get('text','') for line in page.get('lines',[])) for page in pages)
    labelled=set()
    proposed=_bank_name(candidate)
    printed_signature=any(proposed and _bank_name((page.get('signature_evidence') or {}).get('institution'))==proposed
                          for page in pages)
    standalone=set()
    excluded=set()
    for document in documents:
        lines=[unicodedata.normalize('NFKC',s).strip() for s in document.splitlines() if s.strip()]
        closing_context=False
        non_signer=False
        for i,line in enumerate(lines):
            label=SIGNER_LABEL.match(line)
            if label:
                value=line[label.end():] or (lines[i+1] if i+1<len(lines) else '')
                labelled.add(_bank_name(value))
            elif SIGNER_LABEL.fullmatch(line+':'):
                labelled.add(_bank_name(lines[i+1] if i+1<len(lines) else ''))
            role=rate_ocr.NON_SIGNER_ROLE.match(line)
            if role:
                excluded.add(_bank_name(line[role.end():]))
                non_signer=True
                continue
            value=_bank_name(line)
            if non_signer and value and not label:
                excluded.add(value)
                continue
            non_signer=False
            if re.search(r'(?:执行|适用|年利率|特此|上述账户|签署)',line):
                closing_context=True
            if not value or (not find_native_signer and value!=proposed):
                continue
            # A standalone issuer at the end of a document need not have a seal.
            # A payee or account-opening-bank field elsewhere is not signing evidence.
            prev=lines[i-1] if i else ''
            if (re.search(r'(?:开户(?:行|银行|网点)|交易对手|收款方|存出方|收件人|致)\s*[:：]?$',prev)
                    or re.match(r'^(?:致|呈送|收件人|收款方|交易对手|存出方)',line)):
                continue
            if (closing_context
                    or any(re.match(r'(?:签署|签发|出具|发信|打印)?日期[:：]',x) for x in lines[i+1:i+3])):
                standalone.add(value)
    if labelled:
        if len(labelled)!=1 or '' in labelled:
            return ''
        name=next(iter(labelled))
        return name if not proposed or proposed==name else ''
    if find_native_signer:
        return next(iter(standalone)) if len(standalone)==1 else ''
    return proposed if (printed_signature or proposed in standalone or
                        (proposed and proposed not in excluded and _bank_name(structured_signer)==proposed)) else ''


def physical_pdf_count(path, ocr=None):
    binary = shutil.which('pdfinfo')
    if binary:
        try:
            info = subprocess.run([binary,str(path)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=5)
            match = re.search(rb'^Pages:\s+(\d+)\s*$',info.stdout,re.M) if info.returncode==0 else None
            if match and 0 < int(match[1]) <= 200:
                return int(match[1])
        except (OSError,subprocess.TimeoutExpired):
            pass
    if ocr and getattr(ocr,'ppocr_module',None):
        script = Path(__file__).resolve().parents[1]/'scripts/rate-preview.cjs'
        try:
            proc = subprocess.run([ocr.executable,str(script),str(ocr.ppocr_module),str(path),'-','count'],
                                  stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=8)
            if proc.returncode==0 and proc.stdout.isdigit() and 0<int(proc.stdout)<=200:
                return int(proc.stdout)
        except (OSError,subprocess.TimeoutExpired):
            pass
    return None


def blank(path, source_id, ocr=None):
    kind = {'.doc': 'DOC','.docx': 'DOCX','.pdf': 'PDF'}.get(path.suffix.lower(),'IMAGE')
    info=inspect_native(path) if kind!='IMAGE' else {'policy':'MANUAL','pages':[]}
    count=len(info['pages']) or (physical_pdf_count(path,ocr) if kind=='PDF' else (1 if kind=='IMAGE' else None))
    return dict(sourceId=source_id,kind=kind,recognition='MANUAL',analysisPending=True,
                reviewPolicy=info['policy'],reviewRequired=info['policy']=='MANUAL',nativePostingGroupIds=[],
                bank='',accounts=[],segments=[],anchors=[],warnings=[],groups=[],unassigned=[],
                pageCount=count,previewPages=[dict(page=i+1,text=None) for i in range(count or 0)])


def document_pages(data):
    return [p['text'] for p in word_layout(data)]


def pdf_native_pages(path):
    # The existing PP-OCR pipeline remains available on installations without Poppler.
    binary = shutil.which('pdftotext')
    if not binary:
        return []
    pages = []
    with subprocess.Popen([binary,'-q','-bbox-layout','-f','1','-l','21','-enc','UTF-8',str(path),'-'],
                          stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL) as child:
        timeout = threading.Timer(20, child.kill)
        timeout.start()
        try:
            raw = child.stdout.read(8*1024*1024+1)
            if len(raw)>8*1024*1024:
                child.kill()
                return []
            if child.wait()!=0 or b'<!ENTITY' in raw.upper():
                return []
        finally:
            timeout.cancel()
    try:
        doc = ET.fromstring(raw)
        for index, node in enumerate(doc.findall('.//{*}page')):
            if index>=20:
                return []
            width, height = float(node.get('width')), float(node.get('height'))
            if not (0 < width < 100000 and 0 < height < 100000):
                return []
            lines = []
            for line in node.findall('.//{*}line'):
                words = [w.text or '' for w in line.findall('{*}word')]
                text = ' '.join(words)
                x,y,right,bottom = (float(line.get(key)) for key in ('xMin','yMin','xMax','yMax'))
                if text and all(math.isfinite(v) for v in (x,y,right,bottom)):
                    lines.append(dict(text=text,confidence=1,box=[dict(x=a,y=b) for a,b in
                                      ((x,y),(right,y),(right,bottom),(x,bottom))]))
            pages.append(dict(index=index,width=width,height=height,lines=lines))
    except (ET.ParseError,TypeError,ValueError):
        return []
    return pages if any(page['lines'] for page in pages) else []


def as_iso(value):
    if not value:
        return None
    try:
        s = str(value).replace('-', '')
        return date(int(s[:4]), int(s[4:6]), int(s[6:])).isoformat()
    except (ValueError, TypeError):
        return None


def object_id(source, lane, index):
    return sha256(f'{source}/{lane}/{index}'.encode()).hexdigest()[:32]


def label_fields(text_pages):
    # Native paragraphs with explicitly labelled accounts; tables are handled by rate_word.
    aliases = {label: key for key, labels in rate_ocr.LABELS.items() for label in labels}
    aliases['大额支付账号'] = 'cnaps'
    pattern = re.compile('^(' + '|'.join(sorted(map(re.escape, aliases), key=len, reverse=True)) + r')\s*[:：]\s*(.+)$')
    records, bank, current = [], '', {}
    terms = []
    banks=set()
    for page, text in enumerate(text_pages):
        lines=[value.strip() for value in text.splitlines() if value.strip()]
        paired=[]
        i=0
        while i<len(lines):
            label=lines[i].rstrip('：:').strip()
            issuer_label=SIGNER_LABEL.fullmatch(unicodedata.normalize('NFKC',label)+':')
            if (label in aliases or issuer_label) and i+1<len(lines):
                value=lines[i+1]
                next_is_field=(value.rstrip('：:') in aliases or pattern.match(value)
                               or SIGNER_LABEL.match(unicodedata.normalize('NFKC',value)+':'))
                if not next_is_field:
                    paired.append(label+'：'+value)
                    i+=2
                    continue
            paired.append(lines[i]);i+=1
        for line in paired:
            normalized=unicodedata.normalize('NFKC',line)
            bank_match = SIGNER_LABEL.match(normalized)
            if bank_match:
                bank = normalized[bank_match.end():].strip()
                banks.add(bank)
                continue
            m = pattern.fullmatch(line)
            if not m:
                if (not rate_ocr.NON_SIGNER_ROLE.match(normalized) and not _bank_name(line)
                        and not re.match(r'^(?:签署|签发|出具|发信|打印)?日期\s*[:：]', normalized)):
                    terms.append(line)
                continue
            field = aliases[m[1]]
            if field in current:
                records.append(current)
                current = {}
            current[field] = m[2].strip()
            current.setdefault('source_page', page)
    if current:
        records.append(current)
    accounts = [dict(holder=r.get('holder',''), account=r.get('account',''), cnaps=r.get('cnaps',''),
                     opening_bank=r.get('opening_bank',''), source_page=r['source_page'],
                     product_code=r.get('product_code') or rate_ocr.holder_product_code(r.get('holder','')),
                     segments=[]) for r in records if r.get('account') or r.get('holder')]
    # Keep paragraph boundaries and dates even if the declared rate has no
    # percent sign, is pending, or follows its effective date on another line.
    unresolved, warnings = rate_word._assign_terms(terms, accounts) if accounts else ([], [])
    if len(banks)>1:
        warnings.append('conflicting_native_signers: 原文出现多个落款行')
        bank=''
    if not banks:
        bank=_signer_value(None,text_pages,[],find_native_signer=True)
    result=dict(is_template=any('活期存款利率' in t for t in text_pages), stamp_present=None,
                institution=bank, accounts=accounts, unresolved_clauses=unresolved,
                warnings=warnings, conditions=[])
    proof=signatures.resolve_rows(row for page in text_pages for row in signatures.text_rows(page))
    if proof:
        result.update(institution=proof['bank'],signerEvidence=signatures.text_location(proof,text_pages))
    return result


def native_result(data, texts):
    # Account cells and explicit Word paragraphs retain their semantics even
    # when the package contains a corporate logo/seal in its header or footer.
    # Only the validated main story is used. Revisions, text boxes and nested
    # tables cannot establish a partial authoritative list.
    with ZipFile(BytesIO(data)) as archive:
        body=ET.fromstring(archive.read('word/document.xml')).find(W+'body')
    result=_native_fields(data,texts,body)
    if body is not None:
        rows=[]
        for block in body:
            if block.tag==W+'p':
                rows.append([signatures.cell(rate_word._text(block))])
            elif block.tag==W+'tbl':
                for row in block.findall(W+'tr'):
                    rows.append([signatures.cell(rate_word._text(cell),float(i)) for i,cell in enumerate(row.findall(W+'tc'))])
        proof=signatures.resolve_rows(rows)
        if proof:
            result.update(institution=proof['bank'],structuredSigner=proof['bank'],signerEvidence=signatures.text_location(proof,texts))
    return result


def _native_fields(data,texts,body):
    # Flattening a horizontal table puts the last header immediately before
    # the first data cell. A bank routing number can then look like an account.
    matrix = body is not None and any(
        {'holder','account'} <= {rate_word._label(rate_word._text(cell)) for cell in row.findall(W+'tc')}
        for table in body.iter(W+'tbl') for row in table.findall(W+'tr'))
    if matrix:
        paragraphs = '\n'.join(rate_word._text(p) for p in body.findall(W+'p'))
        fallback = label_fields([paragraphs])
        fallback['warnings'].append('账户表列未能可靠对应，请核对原表')
    else:
        fallback = label_fields(texts)
    if body is not None and any(block.tag==W+'tbl' for block in body):
        sections=[]
        forbidden={W+k for k in ('del','ins','moveFrom','moveTo','txbxContent','sdt')}
        good=not any(node.tag in forbidden for node in body.iter())
        for block in body:
            if block.tag==W+'p' and rate_word.TITLE.fullmatch(rate_ocr.compact(rate_word._text(block))):
                sections.append([])
            elif block.tag in (W+'p',W+'tbl') and sections:
                sections[-1].append(block)
            elif block.tag not in (W+'p',W+'sectPr'):
                good=False
        if good and sections:
            try:
                reads=[rate_word._letter(section) for section in sections]
            except (ValueError,KeyError,IndexError):
                reads=[]
            if reads and all(r[0] for r in reads):
                accts=[];unresolved=[];warnings=[]
                signature_bank=rate_word._consensus([r[3] for r in reads])
                signer=signature_bank or fallback.get('institution','')
                for people,clauses,issues,_,_ in reads:
                    for acc in people:
                        pages=[i for i,text in enumerate(texts) if acc.get('account') and acc['account'] in text]
                        if len(pages)==1:acc['source_page']=pages[0]
                        accts.append(acc)
                    unresolved.extend(clauses)
                    warnings.extend(issues)
                return dict(is_template=True,institution=signer,structuredSigner=signature_bank,accounts=accts,conditions=[],
                            warnings=warnings,unresolved_clauses=unresolved)
    try:
        result=rate_word.extract(data, [], fallback)
        return result if matrix or (result.get('accounts') and result.get('institution')) else fallback
    except (ValueError, KeyError, TypeError):
        return fallback


def text_box(line, page):
    if not page.get('width') or not page.get('height'):
        return None
    try:
        x, y, right, bottom = _box(line)
        left, top = max(0, 100*x/page['width']), max(0, 100*y/page['height'])
        width, height = min(100, 100*right/page['width'])-left, min(100, 100*bottom/page['height'])-top
        if width > 0 and height > 0:
            return dict(x=left,y=top,width=width,height=height)
    except (ValueError, KeyError, TypeError, IndexError):
        return None


def evidence_pattern(value, key):
    normalized = unicodedata.normalize('NFKC', str(value)).strip()
    if key and key.endswith('.effectiveDate') and re.fullmatch(r'[0-9]{8}', normalized):
        y, m, d = normalized[:4], int(normalized[4:6]), int(normalized[6:])
        return re.compile(rf'(?<![0-9])(?:{normalized}|{y}年\s*0?{m}月\s*0?{d}日?|{y}[-/.]0?{m}[-/.]0?{d})(?![0-9])')
    if re.fullmatch(r'[0-9A-Za-z.%]+', normalized):
        return re.compile(r'(?<![0-9A-Za-z.])'+re.escape(normalized)+r'(?![0-9A-Za-z.])')
    return re.compile(re.escape(normalized))


def seek(value, texts, pages, hint=None, key=None):
    """Bind a unique value on its evidenced page, keeping UTF-16 offsets in the original text."""
    if not value:
        return None
    pattern = evidence_pattern(value, key)
    hits = []
    if texts:
        for num, text in enumerate(texts):
            if type(hint) is int and num != hint:
                continue
            # Per-character NFKC can change length. Keep the map to original characters.
            expanded = [unicodedata.normalize('NFKC', char) for char in text]
            normalized = ''.join(expanded)
            for m in pattern.finditer(normalized):
                left = right = pos = 0
                for i, chunk in enumerate(expanded):
                    if pos <= m.start() < pos + len(chunk):
                        left=i
                    pos += len(chunk)
                    if pos >= m.end():
                        right=i+1
                        break
                start=len(text[:left].encode('utf-16-le'))//2
                end=start+len(text[left:right].encode('utf-16-le'))//2
                hits.append((num+1,None,dict(start=start,end=end)))
                if len(hits)>1:
                    return None
    else:
        for page in pages:
            if type(hint) is int and page.get('index') != hint:
                continue
            for line in page.get('lines', []):
                if pattern.search(unicodedata.normalize('NFKC',line.get('text',''))):
                    box = text_box(line, page)
                    if box:
                        hits.append((page['index']+1,box,None))
                        if len(hits)>1:
                            return None
    if len(hits) == 1:
        page, box, span = hits[0]
        return dict(fieldKey=key,page=page,box=box,textRange=span,origin='AUTO')


def recover_source_codes(group, preview_pages=None):
    """Project printed identifiers onto an unsaved recognition draft, never onto manual values."""
    anchors = group.get('anchors') or []
    by_key = {a['fieldKey']:a for a in anchors if a.get('fieldKey')}
    for account in group.get('accounts') or []:
        holder = account.get('productName') or ''
        code = account.get('productCode') or rate_ocr.holder_product_code(holder)
        if not code:
            continue
        account['productCode'] = code
        if preview_pages is None:
            continue
        field = account['accountId'] + '.productCode'
        source = by_key.get(account['accountId'] + '.productName')
        if field in by_key or not source or rate_ocr.holder_product_code(holder) != code:
            continue
        anchor = None
        pg = source.get('page')
        span = source.get('textRange')
        if source.get('box'):
            # Spatial OCR gives the box of the holder line, including its printed code.
            anchor = dict(source,fieldKey=field)
        elif span and type(pg) is int and 1 <= pg <= len(preview_pages):
            page = preview_pages[pg-1].get('text') or ''
            start,end = span.get('start'),span.get('end')
            if type(start) is int and type(end) is int and 0 <= start < end <= len(page.encode('utf-16-le'))//2:
                fragment = page.encode('utf-16-le')[2*start:2*end].decode('utf-16-le',errors='replace')
                if rate_ocr.compact(fragment) == rate_ocr.compact(holder):
                    anchor = seek(code,[fragment],[],key=field)
                    if anchor:
                        anchor['page'] = pg
                        anchor['textRange'] = {k:v+start for k,v in anchor['textRange'].items()}
        if anchor:
            group.setdefault('anchors',[]).append(anchor)
            by_key[field] = anchor


def _from_native(path, info):
    texts=[p['text'] for p in info['pages']]
    if path.suffix.lower()=='.docx':
        return native_result(path.read_bytes(),texts)
    labelled=label_fields(texts)
    if path.suffix.lower()=='.pdf' and info['pdfPages']:
        geometry=rate_ocr.parse_pages(info['pdfPages'])
        if geometry.get('accounts') and geometry.get('institution') and all(a.get('segments') for a in geometry['accounts']):
            return geometry
        if geometry.get('signerEvidence'):
            labelled.update(institution=geometry['institution'],signerEvidence=geometry['signerEvidence'])
        for field in ('conditions','principal','principals','settlement','unresolved_clauses'):
            if geometry.get(field):
                labelled[field]=geometry[field]
    return labelled


def _rejoin_word_accounts(result, native_accounts):
    """Repair OCR rows wrapped by Word using the account cells on that page."""
    printed=defaultdict(list)
    for account in native_accounts:
        if account.get('account') and account.get('holder') and account.get('opening_bank'):
            printed[rate_ocr.compact(account['account'])].append(account)
    rows=result.get('accounts',[])
    if not printed or len(rows)<2:
        return
    max_length=max(map(len,printed))
    rebuilt=[]
    i=0
    while i<len(rows):
        first=rows[i]
        number=rate_ocr.compact(first.get('account'))
        j=i+1
        while number.isdigit() and number not in printed and len(number)<max_length and j<len(rows):
            following=rows[j]
            part=rate_ocr.compact(following.get('account'))
            if not part.isdigit() or part in printed or following.get('source_page')!=first.get('source_page'):
                break
            number+=part
            j+=1
            candidates=printed.get(number,[])
            if len(candidates)!=1:
                continue
            source=candidates[0]
            pieces=rows[i:j]
            if source.get('source_page') not in (None,first.get('source_page')):
                continue
            if any(''.join(rate_ocr.compact(row.get(key)) for row in pieces)!=rate_ocr.compact(source.get(key))
                   for key in ('holder','opening_bank','product_code','cnaps')):
                continue
            if any(row.get('segments')!=first.get('segments') for row in pieces[1:]):
                continue
            first=dict(source,source_page=first.get('source_page'),segments=first.get('segments',[]))
            i=j-1
            break
        rebuilt.append(first)
        i+=1
    result['accounts']=rebuilt


def native_evidence(path, source_id, *, changed_guard_only=False):
    path=Path(path)
    info=inspect_native(path)
    texts=[p['text'] for p in info['pages']]
    flattened=unicodedata.normalize('NFKC',''.join(texts))
    compacted=re.sub(r'\s+','',flattened)
    # Only the generic balance/principal guard uses this view. Other terms and
    # all field, account and original-value checks use their original input.
    guard_text=re.sub(r'日(?:平)?均(?:账户)?(?:存款)?余额','',compacted)
    restricted=ECONOMIC_RESTRICTION.search(guard_text)
    if changed_guard_only and (info['policy']!='NATIVE_TEXT' or restricted or not ECONOMIC_RESTRICTION.search(compacted)):
        return None
    draft=blank(path,source_id)
    if info['policy']!='NATIVE_TEXT':
        return draft
    try:
        result=_from_native(path,info)
    except (ValueError,KeyError,IndexError,TypeError):
        result={'accounts':[], 'warnings':['原生字段布局待核实，可直接核对原件补录']}
    result=dict(result,warnings=business_warnings(result))
    # Native PDF uses page rectangles; the Word reader and its viewer share
    # exactly the same paragraph strings and UTF-16 offsets.
    word_text=texts if draft['kind'] in ('DOC','DOCX') else []
    converted=_assemble(draft,source_id,result,word_text,info['pdfPages'],False)
    literal_rates={Decimal(m[1]) for m in re.finditer(r'(?<![\d.])([0-9]+(?:\.[0-9]+)?)\s*%',flattened)}
    for group in converted['groups']:
        for seg in group['segments']:
            pct=seg.get('annualRatePct')
            if pct is not None and Decimal(pct) not in literal_rates:
                seg['annualRatePct']=None
                converted['warnings'].append('原生文本未校验到该百分数原值，请对照原件补录')
    def in_source(value):
        key=re.sub(r'\s+','',unicodedata.normalize('NFKC',str(value or '')))
        return bool(key and key in compacted)
    # Independent, already assigned groups may be certified only after the
    # last scope-only clause has been located and attributed. Economic or
    # extraction warnings never qualify for this deferral.
    deferred=bool(converted.get('postingEligibleAfterOwnership') and converted['unassigned'])
    blocked=bool(not result.get('is_template') or result.get('conditions') or result.get('principal')
                 or result.get('principals') or result.get('settlement') or restricted
                 or (result.get('completeness') or {}).get('verified') is False
                 or ((result.get('unresolved_clauses') or result.get('warnings')) and not deferred))
    trusted=[]
    partial={}
    for group in converted['groups']:
        accounts=group['accounts']
        if blocked or not accounts or not group['segments'] or not in_source(group['bank']):
            continue
        if any(not all(in_source(v) for v in (a['productName'],a['bankAccount'],
                               converted['openingBanks'].get(a['accountId']))) for a in accounts):
            continue
        if any(not s['effectiveDate'] or s['annualRatePct'] is None or
               (converted['segmentRules'][s['segmentId']]['conditionKind'] not in ('base_period','unconditional')
                and not converted['segmentRules'][s['segmentId']]['verifiedFallback']) for s in group['segments']):
            continue
        if any('附条件' in str(w) for w in converted['warnings']):
            continue
        if any(a.get('productCode') and not in_source(a['productCode']) for a in accounts):
            continue
        complete=[a['accountId'] for a in accounts if a.get('productCode')]
        if len(complete)==len(accounts):
            trusted.append(group['groupId'])
        elif complete and not deferred:
            partial[group['groupId']]=complete
    converted.update(reviewPolicy='NATIVE_TEXT',reviewRequired=False,
                     nativePostingGroupIds=[] if deferred else trusted,
                     postingEligible=bool(trusted) and not deferred)
    if deferred:
        converted['nativeGroupsAfterOwnership']=trusted
    if partial:
        converted['nativePartialAccounts']=partial
    return converted


def convert(path, sid, ocr):
    path=Path(path)
    draft=blank(path,sid,ocr)
    if draft['reviewPolicy']=='NATIVE_TEXT':
        return native_evidence(path,sid)
    texts,pages=[],[]
    info=inspect_native(path)
    if draft['kind'] in ('DOC','DOCX'):
        texts=[p['text'] for p in info['pages']]
    try:
        if draft['kind']=='DOC':
            # Legacy Word bytes never enter an Office automation or converter.
            result=label_fields(texts)
            draft['warnings'].append('请核对二进制 Word 原件中的扫描图像')
        else:
            evidence,result=rate_ocr.recognize(path,ocr)
            pages=rate_ocr.business_pages(evidence.get('pages',[]))
            if draft['kind']=='DOCX' and len(result.get('accounts',[]))>1 and any(texts):
                try:
                    native=native_result(path.read_bytes(),texts)
                except (ValueError,KeyError,IndexError,TypeError):
                    native={}
                _rejoin_word_accounts(result,native.get('accounts',[]))
    except (RecognitionFailure,OSError,RuntimeError,ValueError,subprocess.SubprocessError) as exc:
        result={}
        draft['warnings'].append(getattr(exc,'safe_message','光学识别未完成，请核对原件并补录'))
    fallback_only=False
    if not result.get('accounts') and any(p['text'] for p in info['pages']):
        recovered=_from_native(path,info)
        if recovered.get('accounts'):
            failed=result
            result=dict(recovered,stamp_present=failed.get('stamp_present'))
            if failed.get('signerEvidence'):
                proof=signatures.consensus([failed['signerEvidence'],recovered.get('signerEvidence')])
                result.update(institution=proof['bank'],signerEvidence=proof)
            for key in ('conditions','principals','principal','settlement','completeness'):
                if failed.get(key):result[key]=failed[key]
            result['warnings']=list(dict.fromkeys([*failed.get('warnings',[]),*recovered.get('warnings',[])]))
            result['unresolved_clauses']=[*failed.get('unresolved_clauses',[]),*recovered.get('unresolved_clauses',[])]
            fallback_only=True
    return _assemble(draft,sid,result,texts,pages,fallback_only)


_ORIGINAL_AGREEMENT=r'(?:原(?:有|先)?|旧|此前|先前|之前)(?:存款|同业|活期|利率|约定的|签署的|签订的|执行的){0,4}(?:函件?|协议|合同|约定|利率|标准)'
_RESTORE_AGREEMENT=re.compile(r'(?:期满|到期|届满|期结束|调整结束|调整期外|其他时段|其余时间)'
    r'[^。；;！？!?]{0,18}(?:恢复|仍按|仍依|仍以|继续按|继续依|继续执行|沿用|按原|执行原|恢复至)'
    r'[^。；;！？!?]{0,10}(?:原|此前|先前|之前)|(?:期满|到期|届满)(?:后|之日起|次日)?(?:按|依)'+_ORIGINAL_AGREEMENT)
_CANCEL_AGREEMENT=re.compile(_ORIGINAL_AGREEMENT+r'(?:全部|整体|全文|同时|一并|自动|即行|即刻|自即日起|自本函生效之日起|予以){0,3}(?:作废|废止|失效|撤销)|'
    r'(?:本|此|新)(?:利率|存款|同业活期存款)?(?:函件?|协议|合同)(?:对|将)?(?:全部|完全|整体|全面|全额)?(?:替代|取代|代替|替换)'+_ORIGINAL_AGREEMENT+r'|'
    +_ORIGINAL_AGREEMENT+r'(?:全部|整体|全文)?(?:由|以)(?:本|此|新)(?:函件?|协议|合同)(?:全部|整体|完全)?(?:替代|取代|代替|替换)|'
    r'(?:废止|撤销)'+_ORIGINAL_AGREEMENT)


def agreement_disposition(text):
    """Only affirmative terms about the prior agreement can retire it or require its return."""
    text=re.sub(r'\s+','',text)
    restore=bool(_RESTORE_AGREEMENT.search(text))
    replace=False
    for sentence in re.split(r'[。；;！？!?]',text):
        for match in _CANCEL_AGREEMENT.finditer(sentence):
            prefix=sentence[:match.start()]
            if re.search(r'(?:若|如果|假如|除非|是否)[^，,]{0,24}$|(?:不应|不能|不再|不予|不|未|不得|不可|禁止|并非)(?:以|将|予以|视为|认定为)?$',prefix):
                continue
            replace=True
    return 'conflicting' if restore and replace else 'resume' if restore else 'replace' if replace else ''


def _assemble(draft,sid,result,texts,pages,fallback_only):
    grouped = defaultdict(list)
    proof=result.get('signerEvidence')
    bank = proof['bank'] if proof else _signer_value(result.get('institution'),texts,pages,result.get('structuredSigner'))
    if proof:
        draft['signerEvidence']=proof
        if not bank:draft['warnings'].append('双方签署栏未能唯一确认存款行，请对照原件补录')
    if not bank and result.get('institution'):
        draft['warnings'].append('落款机构未能与独立签署字段核实，请核对原件')
    opening, rules = {}, {}
    conditional_hold = False
    for idx, record in enumerate(result.get('accounts', [])):
        aid = object_id(sid, 'account', idx)
        account = {k:record.get(v) or (None if k=='paymentAccount' else '') for k,v in ACCOUNT_KEYS.items()}
        account['accountId'] = aid
        opening[aid] = record.get('opening_bank', '')
        spans = []
        for seg in record.get('segments', []):
            pct = normalize_rate(seg.get('rate_raw'), seg.get('rate_unit', 'auto'))['value']
            start, end = as_iso(seg.get('effective_date')), as_iso(seg.get('end_date_exclusive'))
            # Preserve clause identity; distinct applicability must not be silently collapsed.
            kind = seg.get('condition_kind') or ''
            verified = bool(kind=='nonrenewal' and start and spans and spans[-1][2]==start and spans[-1][3]!='nonrenewal')
            held = (kind not in ('','base_period','nonrenewal') or
                    (kind=='nonrenewal' and not verified) or (seg.get('requires_review') and not verified))
            conditional_hold = conditional_hold or held
            spans.append((start,pct,end,kind,verified,seg.get('adjustment_clause') or ''))
        grouped[tuple(spans)].append((account,record))
    groups, ends = [], {}
    for gi,(spans, entries) in enumerate(grouped.items()):
        gid = object_id(sid,'group',gi)
        group = dict(groupId=gid, bank=bank, accounts=[], segments=[], anchors=[], segmentEnds={})
        if proof:
            anchor=(dict(fieldKey='bank',page=proof['page'],box=proof['box'],textRange=proof['textRange'],origin='AUTO')
                    if bank and proof['page'] and (proof['box'] or proof['textRange']) else None)
        else:
            anchor = seek(bank,texts,pages,key='bank')
        if anchor:
            group['anchors'].append(anchor)
        for account, record in entries:
            group['accounts'].append(account)
            for field in ACCOUNT_KEYS:
                anchor = seek(account[field],texts,pages,record.get('source_page'),account['accountId']+'.'+field)
                if anchor:
                    group['anchors'].append(anchor)
        for j,(start,pct,end,kind,verified,_) in enumerate(spans):
            segid = object_id(gid,'segment',j)
            rules[segid] = dict(conditionKind=kind or 'base_period',verifiedFallback=verified)
            group['segments'].append(dict(segmentId=segid,effectiveDate=start,annualRatePct=pct))
            if end:
                ends[segid] = group['segmentEnds'][segid] = end
            raw = entries[0][1]['segments'][j]
            for field,token in (('annualRatePct',raw.get('rate_raw')),('effectiveDate',raw.get('effective_date'))):
                a = seek(token,texts,pages,raw.get('source_page'),segid+'.'+field)
                if not a:
                    a = seek(raw.get('raw_clause'),texts,pages,raw.get('source_page'),segid+'.'+field)
                if a:
                    group['anchors'].append(a)
        groups.append(group)
    clauses, clause_rules = [], {}
    for idx,c in enumerate(result.get('unresolved_clauses', [])):
        cid = object_id(sid,'clause',idx)
        snippet = c.get('raw_text') or c.get('raw_clause') or ''
        start = as_iso(c.get('effective_date'))
        end = as_iso(c.get('end_date_exclusive'))
        rate = normalize_rate(c.get('rate_raw'),c.get('rate_unit','auto'))['value']
        # Only ownership may be resolved by assigning an account. A missing date,
        # unit, threshold or unverified fallback remains a separate business issue.
        # Legacy unresolved summaries may omit the exclusive end. Recover it from
        # the original clause if a single parsed segment agrees with the frozen values.
        extracted,_ = rate_ocr._segments(snippet)
        if len(extracted)==1:
            declared = extracted[0]
            parsed_rate = normalize_rate(declared.get('rate_raw'),declared.get('rate_unit','auto'))['value']
            if as_iso(declared.get('effective_date'))==start and parsed_rate==rate and not end:
                end=as_iso(declared.get('end_date_exclusive'))
        ordinary = c.get('condition_kind') in (None,'','base_period','unconditional')
        risk_words = re.search(r'(?:未.{0,6}(?:续签|签署|重签)|支取|支用|提前提取|超出|超过|本金|余额|条件利率)',snippet)
        if (ordinary and not risk_words and not c.get('requires_review') and not c.get('conditions')
                and rate is not None and start and (not c.get('end_date_exclusive') or (end and end>start))):
            clause_rules[cid] = dict(scopeOnly=True,conditionKind='base_period',verifiedFallback=False,
                                     effectiveDate=start,annualRatePct=rate,endDateExclusive=end)
        a = seek(snippet,texts,pages,c.get('source_page'),cid)
        hint = c.get('source_page')
        page = a['page'] if a else (hint+1 if not texts and hint in {p.get('index') for p in pages} and type(hint) is int else None)
        clauses.append(dict(clauseId=cid, page=page, text=snippet, reason=c.get('reason') or '适用账户待核',
                            box=a and a['box'], textRange=a and a['textRange']))
    warnings = business_warnings(result)
    scope_warnings = {'rate_scope_unresolved','OCR_SCOPE_UNRESOLVED'}
    remaining_warnings = [w for w in warnings if str(w).split(':',1)[0] not in scope_warnings]
    base_eligible = bool(bank and not fallback_only and not conditional_hold and result.get('is_template')
                         and not result.get('conditions') and not result.get('principals')
                         and not result.get('principal') and not result.get('settlement')
                         and (result.get('completeness') or {}).get('verified') is not False)
    draft.update(bank=bank, groups=groups, openingBanks=opening, segmentEnds=ends, segmentRules=rules, clauseRules=clause_rules,
                 analysisPending=False, unassigned=clauses, pageCount=len(texts) if texts else (draft.get('pageCount') or len(pages) or None),
                 postingEligible=base_eligible and not warnings and not clauses,
                 postingEligibleAfterOwnership=base_eligible and bool(clauses) and not remaining_warnings,
                 recognition='PARTIAL')
    if groups:
        draft.update({k:groups[0][k] for k in ('accounts','segments','anchors')})
    draft['previewPages'] = [dict(page=i+1,text=texts[i] if texts else None) for i in range(draft['pageCount'] or 0)]
    if not texts:
        for page,ocr_page in zip(draft['previewPages'],pages):
            clause=agreement_disposition('\n'.join(line.get('text','') for line in ocr_page.get('lines',[])))
            if clause:page['agreementDisposition']=clause
    draft['warnings'].extend(warnings)
    if conditional_hold:
        draft['warnings'].append('附条件条款或到期依据尚未核实，请对照原件复核')
    seal, conflict = seal_date_from_sources(texts, pages, result.get('signed_date') or '')
    draft['signedDate'] = seal
    if conflict:
        draft['warnings'].append('落款时间不一致，请核对原件')
    if not groups:
        draft['recognition'] = 'MANUAL'
    elif not draft['warnings'] and not clauses:
        draft['recognition'] = 'EXTRACTED'
    return draft


def preview(store, sid, ocr=None):
    path, _, _ = store.source_file(sid)
    draft = store.draft(sid)
    evidence = store.recognition_evidence(sid)
    kind = draft['kind']
    url = '/deposit/api/v1/sources/'+quote(sid,safe='')+'/content'
    info=inspect_native(path)
    word=kind in ('DOC','DOCX')
    word_pages=info['pages'] if word else []
    count=len(word_pages) if word else evidence.get('pageCount')
    if not count:
        count=(len(info['pages']) or physical_pdf_count(path,ocr)) if kind=='PDF' else 1
    if not count:
        count=1
    anchors=[a for g in draft.get('groups',[]) for a in g.get('anchors',[])] or draft.get('anchors',[])
    pages=[]
    for i in range(count):
        p=word_pages[i] if i<len(word_pages) else {}
        assets=['/deposit/api/v1/sources/'+quote(sid,safe='')+'/pages/'+str(i+1)+'/images/'+str(j+1)
                for j in range(len(p.get('images',[])))]
        pages.append(dict(page=i+1,text=p.get('text') or None,assetUrl=(assets[0] if assets else None) if word else url,
                          assetUrls=assets))
    return dict(kind=kind,pages=pages,anchors=anchors,unassigned=draft.get('unassigned',[]),pageHints=store.page_hints(sid))
