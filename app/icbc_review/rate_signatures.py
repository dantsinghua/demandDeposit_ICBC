"""Resolve the bank printed in a two-party signature block, keeping its source position."""
from collections import defaultdict
import re
import unicodedata


PARTY = re.compile(r'([甲乙]方)(?=[(:]|$|盖章|签章|签字|签名|单位全称)')
SIGN = re.compile(r'(?:签章|盖章|签字|签名|公章|印鉴|单位章|单位公章)')
ROLE = re.compile(r'存入方|存出方')
ISSUER = re.compile(r'^(?:存入方|存款行|落款银行|落款机构|出函行|出函银行|出具机构|通知行|签发银行)[:：]')
END = re.compile(r'^(?:(?:签署|签章|签字|签发|签订|盖章|出具)?日期|(?:19|20)\d{2}[年./-]|法定代表人|授权代表|负责人|经办|复核|开户|抄送|抄报|主送|收件|收款|交易对手|清算|托管|见证|联络|联系人|备注|地址|电话)')
COMPANY = re.compile(r'理财(?:子)?(?:有限责任|股份有限|有限)?公司|(?:资产管理|基金管理|证券|保险|信托)(?:股份)?(?:有限责任|有限)?公司')
BANK = re.compile(r'(?:[\u3400-\u9fffA-Za-z0-9()·]{1,70}银行(?:[\u3400-\u9fffA-Za-z0-9()·]{0,55}(?:分行|支行|营业部|营业室|分理处|有限公司))?|(?:工行|建行|农行|中行|交行|邮储|招行|农信社)[\u3400-\u9fff]{1,36}(?:支行|分行|营业部))')
BRANCH = re.compile(r'[\u3400-\u9fffA-Za-z0-9·]{0,40}(?:分行|支行|营业部|营业室|分理处)')
METHOD = 'two_party_signature_v1'


def compact(text):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC',str(text or '')))


def bank_name(text):
    name=compact(text)
    if COMPANY.search(name) or name.count('银行')>1 or re.search(r'开户|收款|抄送|出具|日期|签署',name):
        return ''
    return name if BANK.fullmatch(name) else ''


def _value(text):
    # Only strip role designations and signature instructions at the edges.
    text=text.strip(':;，,、')
    while text.startswith('('):
        m=re.match(r'^\(([^()]*)\)[:;，,]*',text)
        if not m or not (SIGN.search(m[1]) or ROLE.search(m[1])):
            break
        text=text[m.end():]
    text=re.sub(r'^(?:(?:存[入出]方|单位(?:全称|名称)|(?:签署|签约)单位|签章|盖章|签字|签名)[:：])+','',text)
    return re.sub(r'\((?:加盖)?(?:签章|盖章|公章|签字|签名)\)$','',text).strip(':')


def cell(text, x=None, page=None, box=None):
    return (text,x,page,box)


def text_rows(text):
    # Real tab stops are useful in old Word, unlike ordinary line breaks.
    return [[cell(part,float(i) if '\t' in line else None) for i,part in enumerate(line.split('\t'))]
            for line in text.splitlines() if line.strip()]


def _position(parts):
    pages={p for _,p,_ in parts if p}
    page=next(iter(pages)) if len(pages)==1 else None
    boxes=[b for _,p,b in parts if p==page and b]
    if not page or not boxes:
        return page,None
    left=min(b['x'] for b in boxes); top=min(b['y'] for b in boxes)
    right=max(b['x']+b['width'] for b in boxes); bottom=max(b['y']+b['height'] for b in boxes)
    return page,dict(x=left,y=top,width=right-left,height=bottom-top)


def _result(bank='',parts=()):
    page,box=_position(parts)
    return dict(method=METHOD,status='unique' if bank else 'unresolved',bank=bank,page=page,box=box,textRange=None)


def consensus(results):
    values=[item for item in results if item is not None]
    if not values:
        return None
    if all(item['bank']==values[0]['bank'] and item['status']=='unique' for item in values):
        return next((item for item in values if item.get('box') or item.get('textRange')),values[0])
    return _result()


def _decide(fields,roles,unbound):
    receiving={party for party,role in roles.items() if '存入方' in role}
    outgoing={party for party,role in roles.items() if '存出方' in role}
    if len(fields)!=2 or len(receiving)>1 or receiving & outgoing:
        return _result()
    banks=[]
    targets=receiving if receiving else set(fields)-outgoing
    for party,parts in fields.items():
        if party not in targets:
            continue
        printed=''.join(text for text,_,_ in parts)
        name=bank_name(printed)
        if name:
            banks.append((name,parts))
        elif '银行' in printed and not COMPANY.search(printed):
            # Incomplete bank text on one side does not prove that the other
            # side is the only bank.
            return _result()
    if not receiving and not outgoing:
        # A flat stream can lose column coordinates. Only complete, isolated
        # institution names in the same signing block may establish a unique bank.
        for part in unbound:
            name=bank_name(part[0])
            if name:banks.append((name,[part]))
            elif '银行' in part[0] and not COMPANY.search(part[0]):return _result()
    if len({name for name,_ in banks})!=1:
        return _result()
    return _result(*banks[0])


def resolve_rows(rows, *, footer=False, role_hints=None):
    """Rows contain real grid/geometry positions or None for flat native text."""
    results=[]
    fields={};role_map=defaultdict(set); positions={};unbound=[]
    active=False
    hints=defaultdict(set)
    for party,values in (role_hints or {}).items():hints[party].update(values)
    explicit_banks=set()
    had_terms=footer
    last_party=None
    def finish():
        if len(fields)==2:
            results.append(_decide(fields,role_map,unbound))
        fields.clear();positions.clear();unbound.clear();role_map.clear()
    for row in rows:
        cells=[(compact(raw),x,page,box) for raw,x,page,box in row if compact(raw)]
        if not cells:continue
        line=''.join(t for t,_,_,_ in cells)
        if re.fullmatch(r'(?:同业)?活期存款利率(?:通知)?函',line):
            finish();active=False;had_terms=footer;last_party=None;hints.clear()
            continue
        if re.search(r'执行.{0,8}利率|年利率|\d(?:\.\d+)?%',line):
            finish();active=False;had_terms=True;last_party=None
            continue
        if re.match(r'^(?:抄送|抄报|主送|收件人|收款方|开户(?:行|银行|网点))',line):
            finish();active=False;last_party=None
            continue
        marked=any(PARTY.search(t) for t,_,_,_ in cells)
        if not had_terms and not SIGN.search(line) and marked:
            for t,_,_,_ in cells:
                markers=list(PARTY.finditer(t))
                for i,mark in enumerate(markers):
                    label=t[mark.end():markers[i+1].start() if i+1<len(markers) else None].partition(':')[0]
                    hints[mark[1]].update(ROLE.findall(label))
        if had_terms:
            for t,_,_,_ in cells:
                label=ISSUER.match(t)
                if label and (name:=bank_name(_value(t[label.end():]))):
                    explicit_banks.add(name)
        if (marked or active) and len(set(fields) | set(re.findall(r'[甲乙丙丁]方(?=[(:]|$)',line)))>2:
            results.append(_result())
        if marked and (had_terms or SIGN.search(line)):
            active=True
        if not active:
            continue
        if not marked and all(END.match(t) or (':' in t and not t.startswith(':')) for t,_,_,_ in cells):
            finish();active=False;last_party=None
            continue
        current=None
        for t,x,page,box in cells:
            matches=list(PARTY.finditer(t))
            if matches:
                for i,mark in enumerate(matches):
                    party=mark[1]
                    fields.setdefault(party,[])
                    role_map[party].update(hints[party])
                    positions[party]=x
                    fragment=t[mark.end():matches[i+1].start() if i+1<len(matches) else None]
                    role_map[party].update(ROLE.findall(fragment[:fragment.find(':')+1] or fragment))
                    value=_value(fragment)
                    if value:fields[party].append((value,page,box))
                    current=last_party=party
                continue
            if END.match(t) or (':' in t and not t.startswith(':')):
                continue
            value=_value(t)
            if not value:continue
            owner=current
            if owner is None and x is not None:
                # Continuation lines belong to the column whose start precedes
                # the printed value. Do not compress away a missing column.
                columns=sorted((pos,p) for p,pos in positions.items() if pos is not None)
                if len(columns)==2 and columns[0][0]!=columns[1][0]:
                    midpoint=(columns[0][0]+columns[1][0])/2
                    owner=columns[1][1] if x>=midpoint else columns[0][1]
                elif len(fields)==1:
                    owner=last_party
            if owner is None and len(fields)==1:owner=last_party
            if owner is None and last_party and fields[last_party] and BRANCH.fullmatch(value):
                if '银行' in fields[last_party][-1][0]:owner=last_party
            if owner is None and last_party and not fields[last_party] and any(fields.values()):
                owner=last_party
            if owner:
                fields[owner].append((value,page,box))
            else:
                unbound.append((value,page,box))
    finish()
    proof=consensus(results)
    if proof and explicit_banks and explicit_banks!={proof['bank']}:
        return _result()
    return proof


def text_location(evidence,texts):
    if not evidence or not evidence['bank'] or evidence.get('box') or evidence.get('textRange'):
        return evidence
    hits=[]
    for page,text in enumerate(texts,1):
        chunks=[];offsets=[];utf16=0
        for char in text:
            start=utf16;utf16+=len(char.encode('utf-16-le'))//2
            for c in compact(char):
                chunks.append(c);offsets.append((start,utf16))
        joined=''.join(chunks)
        last_rate=joined.rfind('%')
        before_roles=[m.start() for m in PARTY.finditer(joined) if m.start()>last_rate]
        if not before_roles:continue
        start=before_roles[0]
        for m in re.finditer(re.escape(evidence['bank']),joined[start:]):
            lo=start+m.start();hi=start+m.end()
            # Exclude copies and account fields printed after a signature.
            prior=joined[start:lo]
            if re.search(r'(?:开户(?:行|银行)|抄送|抄报|收件人)[:：]?$',prior):continue
            hits.append((page,dict(start=offsets[lo][0],end=offsets[hi-1][1])))
    if len(hits)==1:
        page,span=hits[0]
        return dict(evidence,page=page,textRange=span)
    return evidence
