"""Stable diagnostics without source text, local paths or underlying exceptions."""
MESSAGES = {
    'CONVERTER_UNAVAILABLE': 'LibreOffice转换组件缺失或不可用',
    'CONVERTER_PATH_REJECTED': 'LibreOffice本地路径检查失败：不允许UNC、网络盘或重解析点',
    'CONVERTER_NETWORK_POLICY_REQUIRED': 'LibreOffice离线策略未通过检查',
    'CONVERTER_ISOLATION_FAILED': 'LibreOffice转换器隔离初始化失败',
    'CONVERSION_TIMEOUT': 'DOCX转换超过90秒限制',
    'CONVERSION_FAILED': 'LibreOffice DOCX版式转换失败',
    'CONVERSION_OUTPUT_INVALID': 'DOCX转换结果无效或超过16MB',
    'DEPENDENCY_MISSING': '本地识别依赖缺失',
    'INPUT_INVALID': '原件无效或超过限制',
    'OCR_NOT_CONFIGURED': '本地PP-OCR模型未配置',
    'OCR_RUNTIME_MISSING': '本地OCR执行程序缺失或不可用',
    'OCR_TIMEOUT': 'OCR识别超过时间限制',
    'OCR_FAILED': '本地OCR识别失败',
    'OCR_OUTPUT_INVALID': 'OCR响应或页面证据无效',
    'RUNTIME_IO_FAILED': '本地运行资源读写失败',
    'TEMP_CLEANUP_FAILED': '识别临时文件清理失败，请检查文件占用或系统文件保护',
}


class RecognitionFailure(RuntimeError):
    def __init__(self, stage, code):
        if stage not in ('input', 'conversion', 'ocr', 'runtime') or code not in MESSAGES:
            raise ValueError('Invalid diagnostic')
        self.stage, self.code = stage, code
        self.safe_message = MESSAGES[code]
        super().__init__(self.safe_message)


def diagnostic(error):
    import subprocess
    if isinstance(error, RecognitionFailure):
        return error
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        return RecognitionFailure('ocr', 'OCR_TIMEOUT')
    if isinstance(error, ImportError):
        return RecognitionFailure('runtime', 'DEPENDENCY_MISSING')
    if isinstance(error, OSError):
        return RecognitionFailure('runtime', 'RUNTIME_IO_FAILED')
    return RecognitionFailure('ocr', 'OCR_FAILED')
