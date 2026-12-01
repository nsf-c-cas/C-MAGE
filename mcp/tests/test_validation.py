import pytest
from PIL import Image
from pypdf import PdfWriter
from cmage_mcp.validation import validate


@pytest.mark.parametrize('mode', ['RGB', 'RGBA', 'L'])
def test_supported_image_modes(tmp_path, mode):
    path = tmp_path / 'test.png'
    Image.new(mode, (50, 50)).save(path)
    assert validate(path, 'figure')['valid']


def test_image_format_mismatch_multiframe_and_palette(tmp_path):
    path = tmp_path / 'test.jpg'
    Image.new('RGB', (10, 10)).save(path, format='PNG')
    with pytest.raises(ValueError, match='FORMAT_MISMATCH'):
        validate(path, 'molecule')
    path = tmp_path / 'test.png'
    Image.new('P', (10, 10)).save(path)
    with pytest.raises(ValueError, match='IMAGE_MODE'):
        validate(path, 'figure')
    Image.new('RGB', (10, 10)).save(path, save_all=True, append_images=[Image.new('RGB', (10, 10), 'red')])
    with pytest.raises(ValueError, match='MULTIFRAME_IMAGE'):
        validate(path, 'figure')


def test_pdf_limits_encryption_and_raster_pixels(tmp_path):
    path = tmp_path / 'input.pdf'
    for pages, width, password, error in [(1, 100, None, None), (21, 100, None, 'PAGE_LIMIT'),
                                           (1, 100, 'password', 'ENCRYPTED_PDF'),
                                           (1, 100000, None, 'PIXEL_LIMIT')]:
        writer = PdfWriter()
        for _ in range(pages):
            writer.add_blank_page(width, 100)
        if password:
            writer.encrypt(password)
        writer.write(path)
        if error:
            with pytest.raises(ValueError, match=error):
                validate(path, 'pdf')
        else:
            assert validate(path, 'pdf')['valid']
