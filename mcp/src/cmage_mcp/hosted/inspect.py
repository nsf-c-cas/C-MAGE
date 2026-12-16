"""Hosted validation entry point: runs as a limited subprocess, prints one small JSON line.

Format comes from the bytes, never the browser type (plan §15.5). Output holds only an allowed
code and, for IMAGE_MODE, the image mode; never file names, paths or exception text.
"""
import json
import math
import sys
import warnings
from pathlib import Path

SIGNATURES = ((b'%PDF-', 'application/pdf', 'pdf'), (b'\x89PNG\r\n\x1a\n', 'image/png', 'figure'),
              (b'\xff\xd8\xff', 'image/jpeg', 'figure'))
CODES = {'FORMAT_MISMATCH', 'ENCRYPTED_PDF', 'PAGE_LIMIT', 'PIXEL_LIMIT', 'MULTIFRAME_IMAGE', 'IMAGE_MODE'}


def sniff(path):
    with open(path, 'rb') as stream:
        head = stream.read(8)
    for magic, media_type, kind in SIGNATURES:
        if head.startswith(magic):
            return media_type, kind
    return None, None


def inspect(path, declared, max_pdf_pixels):
    from PIL import Image
    from ..validation import validate
    media_type, kind = sniff(path)
    if media_type is None or media_type != declared:
        return dict(ok=False, code='FORMAT_MISMATCH')
    try:
        if kind == 'pdf':
            from pypdf import PdfReader
            total = 0.0
            reader = PdfReader(path, strict=True)
            if not reader.is_encrypted:
                for page in reader.pages[:21]:
                    width, height = float(page.mediabox.width), float(page.mediabox.height)
                    if not (math.isfinite(width) and math.isfinite(height) and width > 0 and height > 0):
                        return dict(ok=False, code='PIXEL_LIMIT')
                    total += width * height * (200 / 72) ** 2  # VisualHeist render DPI
            validate(path, 'pdf')
            if total > max_pdf_pixels:  # hosted-only total (plan §12.1)
                return dict(ok=False, code='PIXEL_LIMIT')
        else:
            validate(path, kind)
    except ValueError as error:
        code = str(error) if str(error) in CODES else 'INVALID_FILE'
        result = dict(ok=False, code=code)
        if code == 'IMAGE_MODE':
            with Image.open(path) as image:
                result['mode'] = image.mode[:16]
        return result
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        return dict(ok=False, code='PIXEL_LIMIT')
    except Exception:
        return dict(ok=False, code='INVALID_FILE')
    return dict(ok=True, media_type=media_type)


if __name__ == '__main__':
    warnings.simplefilter('ignore')
    try:
        result = inspect(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]))
    except Exception:
        result = dict(ok=False, code='INVALID_FILE')
    print(json.dumps(result))
