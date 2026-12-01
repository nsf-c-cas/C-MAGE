import hashlib
import json
from pathlib import Path
from PIL import Image
from pypdf import PdfReader


def test_scientific_fixture_integrity_and_registered_coordinates():
    root = Path(__file__).resolve().parents[2]
    fixtures = root / 'mcp/tests/fixtures'
    meta = json.loads((fixtures / 'provenance.json').read_text())
    assert hashlib.sha256((root / meta['source']).read_bytes()).hexdigest() == meta['source_sha256']
    assert hashlib.sha256((fixtures / meta['crop']).read_bytes()).hexdigest() == meta['crop_sha256']
    assert hashlib.sha256((fixtures / meta['positive_pdf']).read_bytes()).hexdigest() == meta['positive_pdf_sha256']
    x0, y0, x1, y1 = meta['coordinates']['pixels']
    with Image.open(root / meta['source']) as original, Image.open(fixtures / meta['crop']) as candidate:
        source, crop = original.convert('RGB'), candidate.convert('RGB')
        assert crop.size == (x1 - x0, y1 - y0)
        count = 0
        for y in range(crop.height):
            for x in range(crop.width):
                rgb = crop.getpixel((x, y))
                if min(rgb) < 150:
                    assert source.getpixel((x0 + x, y0 + y))[::-1] == rgb
                    count += 1
        assert count == meta['registered_pixels']
    assert len(PdfReader(fixtures / 'positive.pdf').pages) == 1
