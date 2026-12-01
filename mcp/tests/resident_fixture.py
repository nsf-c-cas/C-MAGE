"""Real worker loop with test-only model operations; no scientific inference."""
from pathlib import Path
from types import SimpleNamespace
import json
import os
import time
from cmage_mcp import worker

worker.checked_models = lambda _: {}
def load(stage, source, models):
    if (source / ('stall-' + stage)).exists():
        time.sleep(30)
    if (source / ('fail-' + stage)).exists():
        raise ValueError('test preload failure')
    return SimpleNamespace(_create_model=lambda _: object(), BASE_MODEL_ID='test')


worker.load = load


def extract(stage, source, models, library=None):
    info = json.loads(Path('work/input.json').read_text())
    action = info.get('action', 'normal')
    if action == 'error':
        raise ValueError('test stage failure')
    if action == 'delay':
        time.sleep(30)
    if action == 'disk':
        for i in range(10):
            Path(f'work/file{i}').write_bytes(b'x' * 4096)
        time.sleep(30)
    if action == 'noise':
        os.write(1, b'x' * (2 * 1024**2))
    Path('work/observed.json').write_text(json.dumps(dict(stage=stage, pid=os.getpid(),
        cwd=str(Path.cwd()), tmp=os.environ['TMPDIR'])))


worker.run = extract
worker.main()
