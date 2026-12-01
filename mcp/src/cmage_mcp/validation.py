"""Bounded decoder subprocess; never import scientific models here."""
import sys
import warnings
from pathlib import Path
from PIL import Image
from pypdf import PdfReader


def validate(path, kind):
    path = Path(path)
    if kind == 'pdf':
        if path.suffix != '.pdf' or not path.read_bytes()[:5] == b'%PDF-':
            raise ValueError('FORMAT_MISMATCH')
        reader = PdfReader(path, strict=True)
        if reader.is_encrypted:
            raise ValueError('ENCRYPTED_PDF')
        if not 1 <= len(reader.pages) <= 20:
            raise ValueError('PAGE_LIMIT')
        # Bound raster allocation at VisualHeist's original 200 DPI.
        for page in reader.pages:
            if float(page.mediabox.width) * float(page.mediabox.height) * (200 / 72)**2 > 25_000_000:
                raise ValueError('PIXEL_LIMIT')
    else:
        Image.MAX_IMAGE_PIXELS = 25_000_000
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(path) as image:
                expected = 'PNG' if path.suffix == '.png' else 'JPEG'
                if image.format != expected:
                    raise ValueError('FORMAT_MISMATCH')
                if getattr(image, 'n_frames', 1) != 1:
                    raise ValueError('MULTIFRAME_IMAGE')
                if image.width * image.height > 25_000_000:
                    raise ValueError('PIXEL_LIMIT')
                if image.mode not in ('RGB', 'L', 'RGBA'):
                    raise ValueError('IMAGE_MODE')
                image.verify()
            with Image.open(path) as image:
                image.load()
    return {'valid': True}


if __name__ == '__main__':
    try:
        validate(sys.argv[1], sys.argv[2])
    except Exception:
        sys.exit(1)
