"""Build-time source fingerprint, including compatibility changes outside mcp/."""
import hashlib
import json
from pathlib import Path

if __name__ == '__main__':
    files = {}
    for label, root in [('science', Path('/opt/cmage')), ('adapter', Path('/opt/adapter'))]:
        for path in sorted(root.rglob('*')):
            if path.is_file() and '__pycache__' not in path.parts:
                with path.open('rb') as stream:
                    files[label + '/' + path.relative_to(root).as_posix()] = hashlib.file_digest(stream, 'sha256').hexdigest()
    print(json.dumps(dict(schema_version=1, files=files)))
