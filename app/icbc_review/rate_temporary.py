"""Owned temporary OCR files with bounded Windows sharing-lock cleanup."""
from contextlib import contextmanager
import logging
import os
import tempfile
import time

from .rate_errors import RecognitionFailure

LOG = logging.getLogger('icbc_rate_temporary')
CLEANUP_SECONDS = 5


@contextmanager
def ocr_directory():
    directory = tempfile.TemporaryDirectory(prefix='icbc-rate-ocr-')
    primary = None
    try:
        yield directory.name
    except BaseException as exc:
        primary = exc
        raise
    finally:
        deadline = time.monotonic() + CLEANUP_SECONDS
        while True:
            try:
                directory.cleanup()
                break
            except Exception as exc:
                remaining = deadline - time.monotonic()
                if isinstance(exc, OSError) and os.name == 'nt' and getattr(exc, 'winerror', None) in (32, 33) and remaining > 0:
                    time.sleep(min(.1, remaining))
                    continue
                LOG.error('temporary_cleanup_failed stage=runtime code=TEMP_CLEANUP_FAILED type=%s', type(exc).__name__)
                if primary is None:
                    raise RecognitionFailure('runtime', 'TEMP_CLEANUP_FAILED') from None
                break
