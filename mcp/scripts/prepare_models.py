#!/usr/bin/env python3
"""Prepare or verify the reviewed immutable model snapshot."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import subprocess
import tempfile
import urllib.request

LOCK = Path(__file__).resolve().parents[1] / 'locks/model-manifest.json'


def fetch_json(url):
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.load(response)


def download(url, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=120) as response, path.open('xb') as output:
        shutil.copyfileobj(response, output, 1024**2)


def reviewed_lock(path=LOCK):
    expected = json.loads(path.read_text(encoding='utf-8'))
    if expected.get('schema_version') != 1 or not isinstance(expected.get('files'), dict) or not expected['files']:
        raise ValueError('MODEL_LOCK')
    for name in expected['files']:
        parts = PurePosixPath(name).parts
        if not parts or name != '/'.join(parts) or any(p in ('', '.', '..') for p in name.split('/')) or '\\' in name or PurePosixPath(name).is_absolute() or PureWindowsPath(name).drive:
            raise ValueError('MODEL_PATH')
    return expected


def verify(root, lock=LOCK):
    expected = reviewed_lock(lock)
    manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
    if manifest.get('schema_version') != 1 or any(manifest.get(k) != expected[k] for k in ('files', 'revisions')):
        raise ValueError('MODEL_MANIFEST')
    files = {}
    for path in root.rglob('*'):
        if path.is_symlink():
            raise ValueError('MODEL_PATH')
        if path.is_file() and path != root / 'manifest.json':
            with path.open('rb') as stream:
                files[path.relative_to(root).as_posix()] = hashlib.file_digest(stream, 'sha256').hexdigest()
    if files != expected['files']:
        raise ValueError('Prepared model snapshot differs from reviewed lock; do not build the runtime image.')
    return manifest


def prepare(root, source, lock=LOCK):
    expected = reviewed_lock(lock)
    if root.exists():
        verify(root, lock)
        print('Verified existing model snapshot:', root)
        return
    commit = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True, timeout=20).strip()
    root.parent.mkdir(parents=True, exist_ok=True)
    owner_path = root.with_name(root.name + '.prepare.lock')
    # Serialize our own publishers without ever replacing a prepared directory.
    owner = owner_path.open('x')
    try:
        if root.exists():
            verify(root, lock)
            return
        with tempfile.TemporaryDirectory(prefix='.' + root.name + '-prepare-', dir=root.parent) as temporary:
            staging = Path(temporary)
            for directory in ('visualheist', 'cxmolscribe'):
                ref = expected['revisions'][directory]
                metadata = fetch_json(f"https://huggingface.co/api/models/{ref['repository']}/revision/{ref['revision']}")
                if metadata.get('sha') != ref['revision']:
                    raise ValueError('MODEL_REVISION')
                siblings = {row['rfilename'] for row in metadata['siblings']}
                for relative in expected['files']:
                    prefix = directory + '/'
                    if not relative.startswith(prefix):
                        continue
                    name = relative[len(prefix):]
                    if name not in siblings:
                        raise ValueError('MODEL_MISSING')
                    download(f"https://huggingface.co/{ref['repository']}/resolve/{ref['revision']}/{name}", staging / relative)
            ref = expected['revisions']['decimer']
            record = fetch_json(f"https://zenodo.org/api/records/{ref['record']}")
            entry = next(row for row in record['files'] if row['key'] == 'mask_rcnn_molecule.h5')
            if entry['checksum'] != ref['checksum']:
                raise ValueError('DECIMER_CHECKSUM')
            download(entry['links']['self'], staging / 'decimer/mask_rcnn_molecule.h5')
            manifest = dict(expected, source_commit=commit)
            (staging / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
            verify(staging, lock)
            if root.exists():
                raise ValueError('Model destination appeared during preparation; existing destination preserved.')
            staging.rename(root)
    finally:
        owner.close()
        owner_path.unlink(missing_ok=True)
    print('Prepared verified model snapshot:', root)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--source', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--verify', action='store_true', help='Verify an existing snapshot against the reviewed lock, without Git or downloads')
    args = parser.parse_args()
    if args.verify:
        verify(args.output.resolve())
        print('Verified model snapshot:', args.output.resolve())
    else:
        prepare(args.output.resolve(), args.source.resolve())
