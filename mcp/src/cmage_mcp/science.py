"""Science-environment entry point; called only in supervised subprocesses."""
import argparse
from functools import partial
import hashlib
import json
import math
import os
from pathlib import Path
import resource
import sys
import time
from unittest.mock import patch


def write(path, value):
    path = Path(path)
    temp = path.with_suffix('.tmp')
    with temp.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


def checked_models(root):
    manifest = json.loads((root / 'manifest.json').read_text())
    if manifest['schema_version'] != 1:
        raise ValueError('MODEL_SCHEMA')
    for relative, expected in manifest['files'].items():
        path = root / relative
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError('MODEL_PATH')
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            while chunk := stream.read(1024**2):
                digest.update(chunk)
        if digest.hexdigest() != expected:
            raise ValueError('MODEL_HASH')
    for required in ('visualheist/config.json', 'visualheist/preprocessor_config.json',
                     'visualheist/model.safetensors', 'decimer/mask_rcnn_molecule.h5',
                     'cxmolscribe/swin_base_char_aux_1m.pth'):
        if required not in manifest['files']:
            raise ValueError('MODEL_MISSING')
    return manifest


def load(stage, source, models):
    if stage == 'visualheist':
        sys.path.insert(0, str(source / 'MERMaid/src'))
        import visualheist.methods_visualheist as vh
        import torch
        from transformers import AutoModelForCausalLM, AutoProcessor
        def local_model(_):
            with patch('transformers.dynamic_module_utils.get_imports', vh.fixed_get_imports):
                model = AutoModelForCausalLM.from_pretrained(str(models / 'visualheist'),
                           trust_remote_code=True, local_files_only=True, device_map='cpu')
                processor = AutoProcessor.from_pretrained(str(models / 'visualheist'),
                           trust_remote_code=True, local_files_only=True)
            return model, processor
        vh._create_model = local_model
        return vh
    if stage == 'decimer':
        os.environ['CMAGE_DECIMER_MODEL'] = str(models / 'decimer/mask_rcnn_molecule.h5')
        sys.path.insert(0, str(source / 'cxmolscribe-wd/DECIMER-Image-Segmentation'))
        import decimer_segmentation as decimer
        return decimer
    if stage == 'cxmolscribe':
        sys.path.insert(0, str(source / 'cxmolscribe-wd/MolScribe'))
        import torch
        from molscribe import MolScribe
        # PyTorch >=2.6 changed the default. Only a verified, immutable checkpoint is deserialized.
        with patch('torch.load', partial(torch.load, weights_only=False)):
            return MolScribe(str(models / 'cxmolscribe/swin_base_char_aux_1m.pth'),
                             torch.device('cpu'), num_workers=0)
    raise ValueError('STAGE')


def run(stage, source, models, prepare=False, library=None):
    if library is None:
        checked_models(models)  # before third-party imports
        library = load(stage, source, models)
    if prepare:
        if stage == 'visualheist':
            library._create_model(library.BASE_MODEL_ID)
        return
    if stage == 'visualheist':
        info = json.loads(Path('work/input.json').read_text())
        out = Path('work/figures')
        out.mkdir()
        library._pdf_to_figures_and_tables(info['input_file'], str(out), large_model=False)
        figures = [dict(figure_id=f'f{i:06d}', path=str(path), page=None, bounding_box=None)
                   for i, path in enumerate(sorted(out.glob('*.png')), 1)]
        write('work/figures.json', figures)
    elif stage == 'decimer':
        from PIL import Image
        figures = json.loads(Path('work/figures.json').read_text())
        out = Path('work/segments')
        out.mkdir()
        segments = []
        for figure in figures:
            crops = library.segment_chemical_structures_from_file(figure['path'], expand=True)
            if crops is None:
                raise ValueError('SEGMENT_RESPONSE')
            for crop in crops:
                segment_id = f's{len(segments) + 1:06d}'
                path = out / (segment_id + '.png')
                Image.fromarray(crop).save(path)
                segments.append(dict(figure_id=figure['figure_id'], segment_id=segment_id,
                                     path=str(path), page=None, bounding_box=None))
        write('work/segments.json', segments)
    else:
        segments = json.loads(Path('work/segments.json').read_text())
        rows = []
        for segment in segments:
            prediction = library.predict_image_file(segment['path'], return_confidence=True)
            smiles, confidence = prediction['smiles'], prediction['confidence']
            if not isinstance(smiles, str) or not isinstance(confidence, (int, float)) or not math.isfinite(confidence):
                raise ValueError('INCOMPLETE_PREDICTION')
            rows.append(dict(structure_id=segment['segment_id'], CXSMILES=smiles,
                             confidence=confidence, confidence_class=('invalid' if smiles == '<invalid>'
                             else 'high' if confidence >= 0.8431 else 'low'),
                             provenance=dict(document_id='document', figure_id=segment['figure_id'],
                                             segment_id=segment['segment_id'], page=None, bounding_box=None),
                             crop=segment['path'], warnings=[]))
        if len(rows) != len(segments):
            raise ValueError('ROW_COUNT')
        write('work/predictions.json', rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('stage', choices=['visualheist', 'decimer', 'cxmolscribe'])
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--models', type=Path, required=True)
    parser.add_argument('--prepare', action='store_true')
    args = parser.parse_args()
    start = time.monotonic()
    run(args.stage, args.source, args.models, args.prepare)
    # Stage metrics are separate from untrusted library output.
    write(Path('work') / (args.stage + '-metrics.json'),
          dict(seconds=time.monotonic() - start,
               peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
               python=sys.version.split()[0]))


if __name__ == '__main__':
    main()
