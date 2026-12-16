"""Supervised result rendering and packaging in the CXMolScribe environment."""
import csv
import hashlib
import json
import os
from pathlib import Path
import shutil
import resource
import time
import zipfile
from PIL import Image as PILImage
from openpyxl import Workbook
from openpyxl.drawing.image import Image as SheetImage
from rdkit import Chem
from rdkit.Chem import Draw
from .science import write


def safe_cell(value):
    return "'" + value if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@', '\t', '\r')) else value


def package():
    info = json.loads(Path('work/input.json').read_text())
    rows = json.loads(Path('work/predictions.json').read_text())
    output = Path('staging')
    output.mkdir()
    (output / 'crops').mkdir()
    (output / 'predictions').mkdir()
    for row in rows:
        ident = row['structure_id']
        crop = 'crops/' + ident + '.png'
        if os.environ.get('CMAGE_PUBLIC_CROPS') == 'reencode':  # hosted only (plan §5.3)
            from .hosted.crops import clean_png
            clean_png(row['crop'], output / crop)
        else:
            shutil.copyfile(row['crop'], output / crop)
        row['crop'] = crop
        row['prediction'] = None
        if row['confidence_class'] != 'invalid':
            try:
                mol = Chem.MolFromSmiles(row['CXSMILES'])
                if mol is None:
                    raise ValueError()
                path = 'predictions/' + ident + '.png'
                Draw.MolToImage(mol).save(output / path)
                row['prediction'] = path
            except Exception:
                row['warnings'].append('RENDER_FAILED')
    counts = {key: sum(r['confidence_class'] == key for r in rows) for key in ('high', 'low', 'invalid')}
    summary = dict(total=len(rows), **counts)
    write(output / 'structures.json', dict(schema_version=1, summary=summary, structures=rows))
    with (output / 'structures.jsonl').open('xb') as stream, (output / 'rows-index.jsonl').open('x', encoding='utf-8') as index:
        for row in rows:
            data = (json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
            index.write(json.dumps(dict(structure_id=row['structure_id'], confidence_class=row['confidence_class'],
                             offset=stream.tell(), length=len(data))) + '\n')
            stream.write(data)
    with (output / 'structures.csv').open('x', newline='', encoding='utf-8') as stream:
        writer = csv.writer(stream)
        writer.writerow(['structure_id', 'CXSMILES', 'confidence', 'confidence_class', 'figure_id', 'segment_id'])
        for row in rows:
            writer.writerow([safe_cell(row[k]) for k in ('structure_id', 'CXSMILES', 'confidence', 'confidence_class')]
                            + [row['provenance']['figure_id'], row['provenance']['segment_id']])
    for cls, label in [('high', 'High'), ('low', 'Low')]:
        book = Workbook()
        sheet = book.active
        sheet.title = 'Structures'
        sheet.append(['structure_id', 'crop', 'prediction', 'CXSMILES', 'confidence', 'classification'])
        for row in (row for row in rows if row['confidence_class'] == cls):
            # Excel cells are limited to 32767 characters. JSON/CSV retain the complete string.
            text = row['CXSMILES']
            if len(text) > 32760:
                text = text[:32700] + ' [truncated; see structures.json]'
            sheet.append([row['structure_id'], row['crop'], row['prediction'], safe_cell(text), row['confidence'], cls])
            line = sheet.max_row
            for column, key in [('B', 'crop'), ('C', 'prediction')]:
                if row[key]:
                    image = SheetImage(output / row[key])
                    image.width, image.height = 100, 75
                    sheet.add_image(image, f'{column}{line}')
            sheet.row_dimensions[line].height = 60
        book.save(output / f'Completed_{label}Confidence_CMAGE.xlsx')
    if rows:
        preview = PILImage.new('RGB', (600, 160 * min(len(rows), 10)), 'white')
        for i, row in enumerate(rows[:10]):
            for x, key in [(0, 'crop'), (300, 'prediction')]:
                if row[key]:
                    with PILImage.open(output / row[key]) as image:
                        image.thumbnail((300, 160))
                        preview.paste(image.convert('RGB'), (x, i * 160))
        preview.save(output / 'preview.png')
    metrics = {p.stem: json.loads(p.read_text()) for p in Path('work').glob('*-metrics.json')}
    write(output / 'provenance.json', dict(schema_version=1, input_sha256=info['sha256'],
          input_kind=info['input_kind'], model_mode=info.get('model_mode', 'per_request'), model_manifest=info['model_manifest'], source_commit=info['source_commit'],
          software_manifest=info.get('software_manifest'), rendering_dpi=200, segmentation_expand=True, metrics=metrics))
    with zipfile.ZipFile(output / 'results.zip', 'x', compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(output.rglob('*')):
            if path.is_file() and path.name != 'results.zip':
                archive.write(path, path.relative_to(output).as_posix())
    files = {}
    for path in sorted(output.rglob('*')):
        if path.is_file():
            with path.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            files[path.relative_to(output).as_posix()] = digest
    write(output / 'manifest.json', dict(schema_version=1, input_sha256=info['sha256'],
          summary=summary, warnings=['EMPTY_RESULT'] if not rows else [], files=files))
    for path in output.rglob('*'):
        if path.is_file():
            with path.open('rb') as stream:
                os.fsync(stream.fileno())
    for path in [output / 'crops', output / 'predictions', output]:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        os.fsync(fd)
        os.close(fd)


if __name__ == '__main__':
    started = time.monotonic()
    package()
    write('work/packaging-metrics.json', dict(seconds=time.monotonic() - started,
          peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss))
