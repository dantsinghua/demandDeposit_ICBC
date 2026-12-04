"""Strict passive DOCX intake and bounded, offline LibreOffice rendering."""
import hashlib
import io
import os
from pathlib import Path
import posixpath
import re
import shutil
import stat
import struct
import subprocess
import sys
import time
import unicodedata
import warnings
import xml.etree.ElementTree as ET
import zlib
from zipfile import BadZipFile, ZipFile, ZIP_STORED, ZIP_DEFLATED

from .rate_files import MAX_BYTES, MAX_EXPANDED, bounded_bytes
from .rate_errors import RecognitionFailure

MAX_MEMBERS = 1024
CONVERSION_TIMEOUT = 90
DOCX_MIME = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
WORD = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
OFFICE = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
PACKAGE = 'http://schemas.openxmlformats.org/package/2006/relationships'
TYPES = 'http://schemas.openxmlformats.org/package/2006/content-types'
MAIN_TYPE = DOCX_MIME + '.main+xml'
REL_TYPES = {OFFICE + name for name in (
    'officeDocument', 'styles', 'stylesWithEffects', 'settings', 'webSettings',
    'fontTable', 'theme', 'numbering', 'header', 'footer', 'footnotes', 'endnotes',
    'comments', 'customXml', 'customXmlProps', 'image', 'extended-properties',
    'custom-properties')}
REL_TYPES.update({PACKAGE + '/metadata/core-properties', PACKAGE + '/metadata/thumbnail'})
ACTIVE = ('vba', 'macro', 'activex', 'embeddings', 'oleobject', 'attachedtemplate',
          'afchunk', 'altchunk', 'externallink', 'javascript')
ACTIVE_TAGS = {'object', 'oleobject', 'control', 'altchunk', 'subdoc', 'attachedtemplate',
               'movie', 'sound', 'audio', 'video', 'webvideo', 'script', 'event-listener',
               'mailmerge', 'odso', 'connectstring', 'datasource'}


def _xml(data):
    if b'\x00' in data or re.search(rb'<!\s*(?:DOCTYPE|ENTITY)', data, re.I):
        raise ValueError('DOCX不允许DTD、实体声明或非UTF-8 XML')
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError('DOCX XML损坏') from exc


def _local(tag):
    return tag.rsplit('}', 1)[-1].lower()


def _part_name(name):
    # No alternate separators, URI encoding, Windows drive names or aliases.
    if (not name or name != name.strip() or name.startswith('/')
            or any(c in name for c in '\\:%?#') or any(ord(c) < 32 for c in name)
            or any(p in ('', '.', '..') for p in name.split('/'))):
        raise ValueError('DOCX压缩包路径无效')
    return unicodedata.normalize('NFC', name).casefold()


def _target(owner, target):
    if (not target or target.startswith(('/', '\\')) or target != target.strip()
            or any(c in target for c in '\\:%?#') or any(ord(c) < 32 for c in target)):
        raise ValueError('DOCX不允许外部或异常关系目标')
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(owner), target))
    _part_name(resolved)
    return resolved


def _check_image(data):
    from PIL import Image
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if (image.format not in ('PNG', 'JPEG', 'GIF', 'BMP', 'TIFF', 'WEBP')
                        or image.width * image.height > 40_000_000
                        or getattr(image, 'n_frames', 1) != 1):
                    raise ValueError('DOCX嵌入图片格式、帧数或像素超过限制')
                pixels = image.width * image.height
                image.verify()
            with Image.open(io.BytesIO(data)) as image:
                image.load()
            return pixels
    except (OSError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError('DOCX嵌入图片损坏') from exc


def validate_docx(data):
    """Validate every ZIP part before a converter sees it; never extract the ZIP."""
    bounded_bytes(data)
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if not entries or len(entries) > MAX_MEMBERS:
                raise ValueError('DOCX压缩包成员数超过1024或为空')
            if sum(e.file_size for e in entries) > MAX_EXPANDED:
                raise ValueError('DOCX解压总量超过64MiB')
            names, parts, roots, total = set(), {}, {}, 0
            for entry in entries:
                name = entry.filename
                key = _part_name(name[:-1] if entry.is_dir() else name)
                if key in names or entry.orig_filename != name:
                    raise ValueError('DOCX压缩包存在重复或异常路径')
                names.add(key)
                if (entry.flag_bits & 0x41 or stat.S_ISLNK(entry.external_attr >> 16)
                        or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)):
                    raise ValueError('DOCX不允许加密、链接或特殊压缩成员')
                offset = entry.header_offset
                if offset < 0 or data[offset:offset + 4] != b'PK\x03\x04' or offset + 30 > len(data):
                    raise ValueError('DOCX成员头损坏')
                flags, compression = struct.unpack_from('<HH', data, offset + 6)
                if flags != entry.flag_bits or compression != entry.compress_type:
                    raise ValueError('DOCX本地头与中央目录标记不一致')
                if any(token in key for token in ACTIVE):
                    raise ValueError('DOCX不允许宏、OLE或活动内容')
                if entry.is_dir():
                    if entry.file_size:
                        raise ValueError('DOCX目录成员含数据')
                    continue
                with archive.open(entry) as stream:
                    value = stream.read(min(entry.file_size, MAX_EXPANDED - total) + 1)
                total += len(value)
                if len(value) != entry.file_size or total > MAX_EXPANDED:
                    raise ValueError('DOCX实际解压体积异常')
                parts[name] = value
                if name.lower().endswith(('.xml', '.rels')):
                    roots[name] = _xml(value)
    except (BadZipFile, KeyError, RuntimeError, NotImplementedError, EOFError, zlib.error) as exc:
        raise ValueError('DOCX压缩包损坏或不受支持') from exc

    content = roots.get('[Content_Types].xml')
    document = roots.get('word/document.xml')
    if (content is None or content.tag != '{' + TYPES + '}Types'
            or document is None or document.tag != '{' + WORD + '}document'
            or document.find('{' + WORD + '}body') is None):
        raise ValueError('DOCX缺少有效正文或内容类型')
    defaults, overrides = {}, {}
    for item in content:
        kind = item.get('ContentType', '')
        if any(token in kind.lower() for token in ACTIVE):
            raise ValueError('DOCX内容类型含宏或活动内容')
        if item.tag == '{' + TYPES + '}Default':
            key = item.get('Extension', '').lower()
            if not key or key in defaults:
                raise ValueError('DOCX内容类型重复或无效')
            defaults[key] = kind
        elif item.tag == '{' + TYPES + '}Override':
            name = item.get('PartName', '')
            if not name.startswith('/'):
                raise ValueError('DOCX内容类型路径无效')
            key = name[1:]
            _part_name(key)
            if key in overrides or key not in parts:
                raise ValueError('DOCX内容类型路径重复或缺失')
            overrides[key] = kind
        else:
            raise ValueError('DOCX内容类型结构无效')
    if overrides.get('word/document.xml') != MAIN_TYPE:
        raise ValueError('只接受无宏DOCX正文')
    images, image_pixels = [], 0
    for name, value in parts.items():
        if name == '[Content_Types].xml':
            continue
        kind = overrides.get(name, defaults.get(name.rsplit('.', 1)[-1].lower(), ''))
        if name in roots:
            if not (kind.endswith('+xml') or kind == 'application/xml'):
                raise ValueError('DOCX XML内容类型不匹配')
        elif kind in ('image/png', 'image/jpeg', 'image/gif', 'image/bmp', 'image/tiff', 'image/webp'):
            image_pixels += _check_image(value)
            if image_pixels > 80_000_000:
                raise ValueError('DOCX嵌入图片总像素超过限制')
            images.append(name)
        else:
            raise ValueError('DOCX含不支持的二进制、字体或活动内容')

    main_links, embedded = [], set()
    for name, root in roots.items():
        for element in root.iter():
            tag = _local(element.tag)
            if tag in ACTIVE_TAGS or 'macro' in tag:
                raise ValueError('DOCX不允许嵌入对象、模板或活动内容')
            # Fields can fetch remote files or execute DDE. Only page counters
            # are needed for passive letter layout; do not evaluate other fields.
            if tag in ('instrtext', 'fldsimple'):
                instruction = (element.text or '') if tag == 'instrtext' else element.get('{' + WORD + '}instr', '')
                if not re.fullmatch(r'\s*(?:PAGE|NUMPAGES)(?:\s+\\\*\s+(?:MERGEFORMAT|Arabic))?\s*', instruction, re.I):
                    raise ValueError('DOCX不允许动态域、DDE或文件引用')
            for attr, value in element.attrib.items():
                local = _local(attr)
                # DrawingML supplemental-font "script" names a writing system
                # (Hans/Jpan/etc.), not executable code. Keep this exception
                # confined to the qualified font element and plain attribute.
                if (element.tag == '{http://schemas.openxmlformats.org/drawingml/2006/main}font'
                        and attr == 'script' and re.fullmatch(r'[A-Za-z]{4}', value)):
                    continue
                if (local in ('href', 'src', 'link', 'macro', 'script', 'onload', 'onerror')
                        or attr == '{http://www.w3.org/XML/1998/namespace}base'):
                    # VML imagedata o:relid is handled through package relations;
                    # direct src/href and DrawingML r:link are never trusted.
                    raise ValueError('DOCX不允许直接外链或链接图片')
        if not name.lower().endswith('.rels'):
            continue
        if root.tag != '{' + PACKAGE + '}Relationships':
            raise ValueError('DOCX关系结构无效')
        if name == '_rels/.rels':
            owner = ''
        else:
            folder, basename = posixpath.split(name)
            if posixpath.basename(folder) != '_rels':
                raise ValueError('DOCX关系路径无效')
            owner = posixpath.join(posixpath.dirname(folder), basename[:-5])
            if owner not in parts:
                raise ValueError('DOCX关系缺少所属部件')
        ids = set()
        for relation in root:
            ident, kind = relation.get('Id'), relation.get('Type', '')
            if (relation.tag != '{' + PACKAGE + '}Relationship' or not ident or ident in ids
                    or relation.get('TargetMode', 'Internal') != 'Internal' or kind not in REL_TYPES):
                raise ValueError('DOCX不允许外部、重复或活动关系')
            ids.add(ident)
            target = _target(owner, relation.get('Target', ''))
            if target not in parts:
                raise ValueError('DOCX关系目标不存在')
            if kind == OFFICE + 'image':
                if target not in images:
                    raise ValueError('DOCX图片关系目标无效')
                embedded.add(target)
            if kind == OFFICE + 'officeDocument':
                main_links.append((owner, target))
    if main_links != [('', 'word/document.xml')]:
        raise ValueError('DOCX主文档关系缺失或重复')
    texts = [''.join(node.text or '' for node in paragraph.iter('{' + WORD + '}t'))
             for paragraph in document.iter('{' + WORD + '}p')]
    raw_text = '\n'.join(texts)
    return {'format': 'docx', 'sha256': hashlib.sha256(data).hexdigest(),
            'bytes': len(data), 'expanded_bytes': total, 'members': len(entries),
            'table_count': sum(1 for _ in document.iter('{' + WORD + '}tbl')),
            'embedded_image_count': len(embedded), 'text': raw_text[:100_000],
            'text_truncated': len(raw_text) > 100_000, 'text_role': 'auxiliary_only'}


def _windows_local_file(executable):
    """Check metadata from volume down before following any path component."""
    import ctypes
    from ctypes import wintypes
    import ntpath
    value = str(executable)
    if not re.match(r'^[A-Za-z]:[\\/]', value) or value.startswith(('\\\\', '//')):
        raise RecognitionFailure('conversion', 'CONVERTER_PATH_REJECTED')
    value = ntpath.normpath(value)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel.GetDriveTypeW.restype = wintypes.UINT
    kernel.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    kernel.GetFileAttributesW.restype = wintypes.DWORD
    volume = value[:3]
    if kernel.GetDriveTypeW(volume) not in (2, 3, 5, 6):
        raise RecognitionFailure('conversion', 'CONVERTER_PATH_REJECTED')
    cursor = volume
    components = value[3:].split('\\')
    for part in [None, *components]:
        if part is not None:
            cursor = ntpath.join(cursor, part)
        attributes = kernel.GetFileAttributesW(cursor)
        if attributes == 0xFFFFFFFF:
            raise RecognitionFailure('conversion', 'CONVERTER_UNAVAILABLE')
        if attributes & 0x400:
            raise RecognitionFailure('conversion', 'CONVERTER_PATH_REJECTED')
    if attributes & 0x10:
        raise RecognitionFailure('conversion', 'CONVERTER_UNAVAILABLE')
    return Path(value)


def _libreoffice():
    configured = os.environ.get('ICBC_LIBREOFFICE', '').strip()
    executable = Path(configured) if configured else None
    if executable is None and sys.platform == 'win32':
        # Packaged module: runtime/app/icbc_review/rate_documents.py.
        executable = Path(__file__).absolute().parents[2] / 'tools/libreoffice/program/soffice.exe'
    if executable is None and sys.platform == 'linux':
        found = shutil.which('soffice') or shutil.which('libreoffice')
        executable = Path(found) if found else None
    if executable is not None and sys.platform == 'win32':
        executable = _windows_local_file(executable)
    if executable is None or not executable.is_absolute() or not executable.is_file():
        raise RecognitionFailure('conversion', 'CONVERTER_UNAVAILABLE')
    # Launchers hand off to soffice.bin. Run the binary directly so the owned
    # PID is the converter, not a shell or an existing desktop Office instance.
    if sys.platform == 'win32':
        executable = _windows_local_file(executable.parent / 'soffice.bin')
    else:
        executable = executable.resolve().parent / 'soffice.bin'
    if not executable.is_file():
        raise RecognitionFailure('conversion', 'CONVERTER_UNAVAILABLE')
    return executable


def _offline_exec(command):
    """Linux child-only entry: inherited seccomp policy survives exec and fork.

    No preexec_fn in the threaded server, privileged namespace, Docker socket,
    or host firewall mutation. Fail closed on unsupported architectures.
    """
    import ctypes
    import platform
    import resource
    import signal

    architecture = {'x86_64': (0xC000003E, 41, 53), 'aarch64': (0xC00000B7, 198, 199)}
    arch, socket_call, socketpair_call = architecture[platform.machine()]

    class Filter(ctypes.Structure):
        _fields_ = [('code', ctypes.c_ushort), ('jt', ctypes.c_ubyte),
                    ('jf', ctypes.c_ubyte), ('k', ctypes.c_uint32)]

    class Program(ctypes.Structure):
        _fields_ = [('length', ctypes.c_ushort), ('filter', ctypes.POINTER(Filter))]

    # seccomp_data offsets: arch=4, nr=0, args[0]=16. Permit only AF_UNIX
    # sockets; deny io_uring (which can otherwise create sockets) and x32 ABI.
    instructions = [(0x20, 0, 0, 4), (0x15, 1, 0, arch), (0x06, 0, 0, 0x80000000),
                    (0x20, 0, 0, 0), (0x35, 6, 0, 0x40000000),
                    (0x15, 3, 0, socket_call), (0x15, 2, 0, socketpair_call),
                    (0x15, 3, 0, 425), (0x06, 0, 0, 0x7FFF0000),
                    (0x20, 0, 0, 16), (0x15, 1, 0, 1),
                    (0x06, 0, 0, 0x00050001), (0x06, 0, 0, 0x7FFF0000)]
    filters = (Filter * len(instructions))(*(Filter(*row) for row in instructions))
    program = Program(len(filters), filters)
    libc = ctypes.CDLL(None, use_errno=True)
    # Keep the converter bound to its owning service even if that service exits.
    # The service is legitimately PID 1 inside a container. Compare against the
    # parent's explicit identity rather than mistaking every PPID 1 for an orphan.
    owner = int(os.environ.get('ICBC_CONVERTER_PARENT_PID', os.getppid()))
    for option, arg in ((1, signal.SIGKILL), (38, 1)):
        if libc.prctl(option, arg, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), 'conversion isolation unavailable')
    if owner <= 0 or os.getppid() != owner:
        raise RuntimeError('conversion owner exited')
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(CONVERSION_TIMEOUT + 10)
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_BYTES, MAX_BYTES))
    if libc.prctl(22, 2, ctypes.byref(program), 0, 0) != 0:
        raise OSError(ctypes.get_errno(), 'conversion seccomp unavailable')
    os.execve(command[0], command, os.environ)


def _windows_network_blocked(executable):
    # Read-only check; provisioning machine firewall policy belongs to deployment.
    script = r'''$ErrorActionPreference = 'Stop'
$p = $env:ICBC_CONVERTER_BINARY
if (@(Get-NetFirewallProfile -PolicyStore ActiveStore | Where-Object { $_.Enabled -ne $true }).Count) { exit 2 }
$rules = @(Get-NetFirewallApplicationFilter -PolicyStore ActiveStore | Where-Object { $_.Program -ieq $p } | Get-NetFirewallRule | Where-Object { $_.Enabled -eq 'True' -and $_.Direction -eq 'Outbound' -and $_.Action -eq 'Block' -and $_.Profile -eq 'Any' })
foreach ($rule in $rules) {
  $address = $rule | Get-NetFirewallAddressFilter
  $port = $rule | Get-NetFirewallPortFilter
  $interface = $rule | Get-NetFirewallInterfaceFilter
  $interfaceType = $rule | Get-NetFirewallInterfaceTypeFilter
  $service = $rule | Get-NetFirewallServiceFilter
  $security = $rule | Get-NetFirewallSecurityFilter
  if ($address.RemoteAddress -eq 'Any' -and $address.LocalAddress -eq 'Any' -and $port.Protocol -eq 'Any' -and $port.LocalPort -eq 'Any' -and $port.RemotePort -eq 'Any' -and $interface.InterfaceAlias -eq 'Any' -and $interfaceType.InterfaceType -eq 'Any' -and $service.Service -eq 'Any' -and $security.LocalUser -eq 'Any' -and $security.RemoteUser -eq 'Any' -and $security.RemoteMachine -eq 'Any') { exit 0 }
}
exit 3'''
    env = dict(os.environ, ICBC_CONVERTER_BINARY=str(executable))
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
                            env=env, capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise RecognitionFailure('conversion', 'CONVERTER_NETWORK_POLICY_REQUIRED')


def convert_docx(data, directory):
    """Return a temporary PDF and evidence. Caller owns a private temp directory."""
    started = time.monotonic()
    source = validate_docx(data)
    executable = _libreoffice()
    root = Path(directory).resolve() / 'docx-conversion'
    root.mkdir(mode=0o700)  # refuse reuse, including a preexisting symlink
    profile = root / 'profile'
    (profile / 'user').mkdir(parents=True, mode=0o700)
    # Fresh profile never inherits user macros, extensions, templates or credentials.
    (profile / 'user' / 'registrymodifications.xcu').write_text('''<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop><prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Writer/Content/Update"><prop oor:name="Link" oor:op="fuse"><value>2</value></prop><prop oor:name="Field" oor:op="fuse"><value>false</value></prop><prop oor:name="Chart" oor:op="fuse"><value>false</value></prop></item>
</oor:items>''', encoding='utf-8')
    original = root / 'source.docx'
    original.write_bytes(data)
    output = root / 'output'
    output.mkdir()
    command = [str(executable), '-env:UserInstallation=' + profile.as_uri(),
               '--headless', '--nologo', '--nodefault', '--nofirststartwizard', '--norestore',
               '--convert-to', 'pdf:writer_pdf_Export', '--outdir', str(output), str(original)]
    env = dict(os.environ, SAL_USE_VCLPLUGIN='svp')
    if sys.platform == 'linux':
        command = [sys.executable, '-B', '-m', 'icbc_review.rate_documents', '--offline-convert', *command]
        env = {'PATH': os.defpath, 'LANG': 'C.UTF-8', 'HOME': str(root), 'TMPDIR': str(root),
               'SAL_USE_VCLPLUGIN': 'svp', 'PYTHONPATH': str(Path(__file__).resolve().parent.parent),
               'ICBC_CONVERTER_PARENT_PID': str(os.getpid())}
        isolation = 'linux_seccomp_no_network'
    elif os.name == 'nt':
        _windows_network_blocked(executable)
        isolation = 'verified_windows_outbound_block'
    else:
        raise RuntimeError('DOCX离线转换仅支持Linux或受控Windows环境')
    # The desktop host reads shutdown commands on stdin throughout conversion.
    # Give the converter its own EOF so it cannot block on that control pipe.
    kwargs = {'creationflags': subprocess.CREATE_NO_WINDOW, 'stdin': subprocess.DEVNULL} if os.name == 'nt' else {}
    # LibreOffice's EXITHELPER_NORMAL_RESTART (81) requests a normal restart of
    # the binary after creating a fresh profile. Both attempts share one budget.
    # https://github.com/LibreOffice/core/blob/master/include/desktop/exithelper.h
    for attempt in range(2):
        remaining = CONVERSION_TIMEOUT - (time.monotonic() - started)
        if remaining <= 0:
            raise RecognitionFailure('conversion', 'CONVERSION_TIMEOUT')
        try:
            with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, **kwargs) as process:
                try:
                    process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    try:
                        if os.name == 'nt':
                            subprocess.run(['taskkill.exe', '/PID', str(process.pid), '/T', '/F'],
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, **kwargs)
                    finally:
                        if process.poll() is None:
                            process.kill()
                        process.wait(timeout=10)
                    raise RecognitionFailure('conversion', 'CONVERSION_TIMEOUT') from None
                if process.returncode == 81 and attempt == 0:
                    continue
                if process.returncode:
                    raise RecognitionFailure('conversion', 'CONVERTER_ISOLATION_FAILED' if process.returncode == 3 and sys.platform == 'linux' else 'CONVERSION_FAILED')
                break
        except OSError as exc:
            raise RecognitionFailure('conversion', 'CONVERTER_UNAVAILABLE') from exc
    pdf = output / 'source.pdf'
    if pdf.is_symlink() or not pdf.is_file() or not 0 < pdf.stat().st_size <= MAX_BYTES:
        raise RecognitionFailure('conversion', 'CONVERSION_OUTPUT_INVALID')
    converted = pdf.read_bytes()
    from .rate_files import validate_letter
    if validate_letter(converted, 'source.pdf') != 'pdf':
        raise RecognitionFailure('conversion', 'CONVERSION_OUTPUT_INVALID')
    conversion = {'engine': 'libreoffice', 'target_format': 'pdf',
                  'sha256': hashlib.sha256(converted).hexdigest(), 'bytes': len(converted),
                  'elapsed_seconds': round(time.monotonic() - started, 3),
                  'timeout_seconds': CONVERSION_TIMEOUT, 'network_isolation': isolation,
                  'rendering': 'writer_pdf_Export', 'layout_preservation': 'rendered_not_verified'}
    return pdf, source, conversion


if __name__ == '__main__':
    if sys.platform != 'linux' or len(sys.argv) < 3 or sys.argv[1] != '--offline-convert':
        raise SystemExit(2)
    try:
        _offline_exec(sys.argv[2:])
    except Exception:
        # No document contents, local environment or credentials in child errors.
        raise SystemExit(3) from None
