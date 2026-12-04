"""Read the main story from Word 97–2003 compound files without loading Microsoft Office."""
import re
import struct
from .rate_files import bounded_bytes

END, FREE = 0xfffffffe, 0xffffffff
MAX_TEXT = 2_000_000


def _numbers(data, at, fmt):
    try:
        return struct.unpack_from('<'+fmt,data,at)
    except (struct.error, OverflowError) as exc:
        raise ValueError('DOC 文档内部范围无效') from exc


class Compound:
    def __init__(self, data):
        bounded_bytes(data)
        if data[:8] != bytes.fromhex('d0cf11e0a1b11ae1') or data[28:30] != b'\xfe\xff':
            raise ValueError('请选择 Word 97–2003 二进制 DOC 文件')
        shift, mini = _numbers(data,30,'HH')
        if shift not in (9,12) or mini != 6:
            raise ValueError('DOC 存储版本无法识别')
        self.unit, self.data = 1 << shift, data
        self.count = len(data)//self.unit - 1
        nfat, directory = _numbers(data,44,'II')
        cut, first_mini, nmini, difat, ndifat = _numbers(data,56,'IIIII')
        if cut!=4096 or not 0<nfat<=self.count or max(nmini,ndifat)>self.count:
            raise ValueError('DOC 存储目录无效')
        fatsecs = list(_numbers(data,76,'109I'))
        seen = set()
        for _ in range(ndifat):
            if difat in seen:
                raise ValueError('DOC 存储链循环')
            seen.add(difat)
            section=self.sector(difat)
            entries=struct.unpack('<'+'I'*(self.unit//4),section)
            fatsecs.extend(entries[:-1])
            difat=entries[-1]
        fatsecs=[i for i in fatsecs if i!=FREE]
        if len(fatsecs)!=nfat or len(set(fatsecs))!=nfat:
            raise ValueError('DOC 扇区目录无效')
        self.fat = self.integers(b''.join(self.sector(i) for i in fatsecs))
        self.entries={}
        directory_bytes=self.read_big(directory)
        if len(directory_bytes)>2_000_000:
            raise ValueError('DOC 内部项目过多')
        for p in range(0,len(directory_bytes),128):
            entry=directory_bytes[p:p+128]
            n,kind=_numbers(entry,64,'HB')
            if not kind:
                continue
            if n<2 or n>64 or n%2:
                raise ValueError('DOC 内部项目名称无效')
            name=entry[:n-2].decode('utf-16le').lower()
            if name in {'vba','macros','_vba_project','objectpool','encryptedpackage','encryptioninfo','activex'}:
                raise ValueError('不接收含宏、嵌入对象或加密的 DOC')
            if name in ('root entry','worddocument','0table','1table','data'):
                if name in self.entries:
                    raise ValueError('DOC 存在重复的主文档部件')
                sector, size = _numbers(entry,116,'IQ')
                self.entries[name]=(sector,size)
        if 'root entry' not in self.entries or 'worddocument' not in self.entries:
            raise ValueError('文件不是受支持的 DOC')
        start,size=self.entries['root entry']
        self.ministream=self.read_big(start,size)
        self.minifat=self.integers(self.read_big(first_mini,nmini*self.unit))

    @staticmethod
    def integers(raw):
        return [item[0] for item in struct.iter_unpack('<I',raw)]

    def sector(self, number):
        if number>=self.count:
            raise ValueError('DOC 扇区越界')
        start=(number+1)*self.unit
        return self.data[start:start+self.unit]

    @staticmethod
    def chain(first, table, limit):
        seen=set()
        while first not in (END,FREE):
            if first in seen or first>=len(table) or len(seen)>=limit:
                raise ValueError('DOC 扇区链无效')
            seen.add(first)
            yield first
            first=table[first]

    def read_big(self,start,size=None):
        if size==0:
            return b''
        if size is not None and size>len(self.data):
            raise ValueError('DOC 流大小越界')
        raw=b''.join(self.sector(i) for i in self.chain(start,self.fat,self.count))
        if size is not None and len(raw)<size:
            raise ValueError('DOC 部件不完整')
        return raw[:size]

    def stream(self,name):
        if name not in self.entries:
            raise ValueError('DOC 缺少所需正文部件')
        start,size=self.entries[name]
        if size>=4096:
            return self.read_big(start,size)
        pieces=[]
        for i in self.chain(start,self.minifat,len(self.ministream)//64):
            if (i+1)*64>len(self.ministream):
                raise ValueError('DOC 小流越界')
            pieces.append(self.ministream[i*64:i*64+64])
        raw=b''.join(pieces)
        if len(raw)<size:
            raise ValueError('DOC 小流不完整')
        return raw[:size]


def read_doc(data):
    cf=Compound(data)
    word=cf.stream('worddocument')
    ident,version=_numbers(word,0,'HH')
    flags=_numbers(word,10,'H')[0]
    if ident!=0xa5ec or version<0xc1 or flags & 0x8100:
        raise ValueError('仅接受未加密的 Word 97–2003 DOC')
    table=cf.stream('1table' if flags&0x0200 else '0table')
    pos=34+2*_numbers(word,32,'H')[0]
    nlong=_numbers(word,pos,'H')[0]
    if nlong<4:
        raise ValueError('DOC 缺少主正文长度')
    length=_numbers(word,pos+2+12,'I')[0]
    pos+=2+4*nlong
    if _numbers(word,pos,'H')[0]<=33 or length>MAX_TEXT:
        raise ValueError('DOC 文本超过限制或索引无效')
    offset,size=_numbers(word,pos+2+33*8,'II')
    chunk=table[offset:offset+size]
    cur=0
    while cur<len(chunk) and chunk[cur]==1:
        cur+=3+_numbers(chunk,cur+1,'H')[0]
    if cur+5>len(chunk) or chunk[cur]!=2:
        raise ValueError('DOC 缺少可读取的正文索引')
    size=_numbers(chunk,cur+1,'I')[0]
    plc=chunk[cur+5:cur+5+size]
    if size!=len(plc) or size<4 or (size-4)%12:
        raise ValueError('DOC 正文位置索引无效')
    count=(size-4)//12
    cp=_numbers(plc,0,str(count+1)+'I')
    if cp[0] or cp[-1]<length or any(a>b for a,b in zip(cp,cp[1:])):
        raise ValueError('DOC 正文范围无效')
    parts=[]
    for i in range(count):
        if cp[i]>=length:break
        amount=min(length,cp[i+1])-cp[i]
        packed=_numbers(plc,4*(count+1)+8*i+2,'I')[0]
        compressed=bool(packed&0x40000000)
        bytepos=(packed&0x3fffffff)//(2 if compressed else 1)
        size=amount if compressed else 2*amount
        if bytepos+size>len(word):
            raise ValueError('DOC 正文超出指定范围')
        parts.append(word[bytepos:bytepos+size].decode('cp1252' if compressed else 'utf-16le',errors='replace'))
    # Fields show only their stored display result; never process an instruction.
    visible=[]
    fields=[]
    for c in ''.join(parts):
        if c=='\x13':
            fields.append(False)
        elif c=='\x14' and fields:
            fields[-1]=True
        elif c=='\x15' and fields:
            fields.pop()
        elif all(fields):
            visible.append(c)
    body=''.join(visible).replace('\r','\n').replace('\x0b','\n').replace('\x07','\n')
    pages=body.split('\x0c')
    return [re.sub(r'[\x00-\x08\x0e-\x1f]','',p).strip('\n') for p in pages], cf
