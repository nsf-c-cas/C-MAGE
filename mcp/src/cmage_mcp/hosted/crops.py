"""Hosted public crops: re-encoded PNG without metadata (EXIF may hold locations). Local output is unchanged."""
from PIL import Image


def clean_png(source, target):
    with Image.open(source) as image:
        image.load()
        image.info.clear()  # drops EXIF, ICC, text chunks; pixels and mode are unchanged
        image.save(target, format='PNG')
