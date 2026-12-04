"""Page images for authenticated documents. Cache only inside this service instance."""
from collections import OrderedDict
import hashlib
import io
from pathlib import Path
import subprocess
import threading

from PIL import Image, ImageOps
from .ocr import _hidden
from .rate_documents import convert_docx
from .rate_errors import RecognitionFailure
from .rate_temporary import ocr_directory


class PreviewUnavailable(Exception):
    pass


class PreviewBusy(Exception):
    pass


class LetterPreview:
    _limit = 32 * 1024 * 1024

    def __init__(self, ocr=None):
        self.ocr = ocr
        self.lock = threading.Lock()
        self.cache = OrderedDict()
        self.size = 0

    def _cached(self, key):
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        return None

    def _remember(self, key, count, data):
        if len(data) <= self._limit:
            while self.cache and self.size + len(data) > self._limit:
                _, (_, expired) = self.cache.popitem(last=False)
                self.size -= len(expired)
            self.cache[key] = count, data
            self.size += len(data)
        return count, data

    def page(self, source, digest, number):
        if type(number) is not int or not 1 <= number <= 200:
            raise ValueError('预览页码超出范围')
        if not self.lock.acquire(timeout=2):
            raise PreviewBusy('正在准备其他原件，请稍后再试')
        try:
            if not source.is_file():
                raise FileNotFoundError(source)
            key = digest, number
            if not 0 < source.stat().st_size <= 16 * 1024 * 1024:
                raise PreviewUnavailable('原件大小异常')
            raw = source.read_bytes()
            if hashlib.sha256(raw).hexdigest() != digest:
                raise PreviewUnavailable('原件校验失败')
            cached = self._cached(key)
            if cached:
                return cached
            if source.suffix in ('.xls', '.xlsx'):
                raise PreviewUnavailable('请下载 Excel 原件核对工作表，单元格来源保存在识别证据中')
            if source.suffix not in ('.pdf', '.docx'):
                if number != 1:
                    raise ValueError('图片原件只有一页')
                with Image.open(io.BytesIO(raw)) as image:
                    if image.width * image.height > 32 * 1024 * 1024:
                        raise PreviewUnavailable('原图尺寸过大')
                    image = ImageOps.exif_transpose(image)
                    image.thumbnail((1800, 1800))
                    png = io.BytesIO()
                    image.convert('RGB').save(png, 'PNG')
                return self._remember(key, 1, png.getvalue())
            if not self.ocr or not self.ocr.ppocr_module:
                raise PreviewUnavailable('未配置本地原件渲染组件')
            with ocr_directory() as tmp:
                pdf = Path(tmp) / 'document.pdf'
                if source.suffix == '.docx':
                    pdf_key = digest, 'converted'
                    saved = self._cached(pdf_key)
                    if saved:
                        pdf.write_bytes(saved[1])
                    else:
                        pdf, _, _ = convert_docx(raw, tmp)
                        self._remember(pdf_key, 0, pdf.read_bytes())
                else:
                    pdf.write_bytes(raw)
                image_file = Path(tmp) / 'view.png'
                bridge = Path(__file__).resolve().parents[1] / 'scripts' / 'rate-preview.cjs'
                rendered = subprocess.run([self.ocr.executable, str(bridge), str(self.ocr.ppocr_module),
                                           str(pdf), str(image_file), str(number)],
                                          stdin=subprocess.DEVNULL, capture_output=True, timeout=25, **_hidden())
                if rendered.returncode:
                    if rendered.stderr.strip() == b'BAD_PAGE':
                        raise ValueError('预览页码超出范围')
                    raise PreviewUnavailable('无法渲染此页，可下载原件查看')
                if not rendered.stdout.strip().isdigit() or not image_file.is_file():
                    raise PreviewUnavailable('预览组件未生成页面')
                count = int(rendered.stdout.strip())
                if not number <= count <= 200 or not 0 < image_file.stat().st_size <= 16 * 1024 * 1024:
                    raise PreviewUnavailable('预览组件返回无效页面')
                return self._remember(key, count, image_file.read_bytes())
        except RecognitionFailure as exc:
            raise PreviewUnavailable(exc.safe_message) from None
        except (subprocess.TimeoutExpired, OSError, RuntimeError) as exc:
            if isinstance(exc, FileNotFoundError) and not source.is_file():
                raise
            raise PreviewUnavailable('预览转换未完成，可下载原件查看') from None
        finally:
            self.lock.release()
