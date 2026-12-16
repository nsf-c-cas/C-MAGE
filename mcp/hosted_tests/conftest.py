"""Hosted fixtures. Run with: uv run --project mcp --extra hosted pytest -q mcp/hosted_tests"""
import hashlib
import io
import json
import os
import sys
import time
import pytest
from PIL import Image

import fastmcp  # noqa: E402,F401  the hosted extra is required; a missing extra fails, never skips

from cmage_mcp.hosted.service import Service          # noqa: E402
from cmage_mcp.hosted.settings import Settings        # noqa: E402
from cmage_mcp.hosted.store import Store, atomic      # noqa: E402

ORIGIN = 'https://sandbox.example-host.test'


def png(size=(16, 16), mode='RGB', **save):
    buffer = io.BytesIO()
    Image.new(mode, size, 'white' if mode != 'I;16' else 1).save(buffer, format='PNG', **save)
    return buffer.getvalue()


def jpeg(mode='RGB', exif=None):
    buffer = io.BytesIO()
    image = Image.new(mode, (16, 16), 'white' if mode == 'RGB' else (0, 0, 0, 0))
    image.save(buffer, format='JPEG', **({'exif': exif} if exif else {}))
    return buffer.getvalue()


def pdf(pages=1, width=612, height=792):
    from pypdf import PdfWriter
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=width, height=height)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


class Sender:
    """Stands in for Redis/Celery dispatch; records job ids and can fail like a lost broker."""
    def __init__(self):
        self.sent, self.fail = [], False

    def __call__(self, store, record):
        from cmage_mcp.hosted import tasks
        original = tasks.app.send_task

        def send(name, args, task_id, retry):
            if self.fail:
                raise ConnectionError('broker down')
            self.sent.append(args[0])
        tasks.app.send_task = send
        try:
            return tasks.dispatch(store, record)
        finally:
            tasks.app.send_task = original


class FakePipeline:
    """No scientific claims: real subprocess supervision, real publication files."""
    def __init__(self, delay=0, rows=None):
        self.delay, self.calls = delay, []
        self.rows = rows if rows is not None else [dict(structure_id='s000001', CXSMILES='CCO', confidence=0.9,
                                                       confidence_class='high', provenance={'page': None},
                                                       warnings=[], crop='crops/s000001.png', prediction=None)]

    def extract(self, record, directory, context):
        self.calls.append(record['job_id'])
        context.report('validating')
        context.report('cxmolscribe')
        context.run([sys.executable, '-c', f'import time; time.sleep({self.delay})'], directory,
                    directory / 'logs/fake.log')
        context.report('packaging')
        staging = directory / 'staging'
        staging.mkdir()
        (staging / 'crops').mkdir()
        (staging / 'crops/s000001.png').write_bytes(png())
        lines = [json.dumps(r).encode() + b'\n' for r in self.rows]
        (staging / 'structures.jsonl').write_bytes(b''.join(lines))
        offset, index = 0, []
        for row, line in zip(self.rows, lines):
            index.append(json.dumps(dict(structure_id=row['structure_id'], confidence_class=row['confidence_class'],
                                         offset=offset, length=len(line))))
            offset += len(line)
        (staging / 'rows-index.jsonl').write_text(''.join(i + '\n' for i in index))
        summary = dict(total=len(self.rows), **{k: sum(r['confidence_class'] == k for r in self.rows)
                                                for k in ('high', 'low', 'invalid')})
        (staging / 'structures.json').write_text(json.dumps(dict(schema_version=1, summary=summary, structures=self.rows)))
        for name in ('structures.csv', 'results.zip', 'Completed_HighConfidence_CMAGE.xlsx',
                     'Completed_LowConfidence_CMAGE.xlsx', 'preview.png'):
            (staging / name).write_text('artifact ' + name)
        files = {p.relative_to(staging).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in staging.rglob('*') if p.is_file()}
        (staging / 'manifest.json').write_text(json.dumps(dict(schema_version=1, input_sha256=record['sha256'],
                                                               summary=summary, warnings=[], files=files)))


def make_cfg(tmp_path, **overrides):
    jobs = tmp_path / 'jobs'
    jobs.mkdir(exist_ok=True)
    values = dict(jobs=jobs, min_free=0, base_url='http://localhost/cmage', ingress_prefix='/cmage',
                  upload_origins=(ORIGIN, 'https://*.wild.test'), mcp_hosts=('testserver', 'localhost'),
                  mcp_origins=('http://localhost',), cancel_poll=0.2, heartbeat_stale=60)
    values.update(overrides)
    return Settings(**values)


def beat(store, fresh=True):
    atomic(store.root / '.worker.json', dict(schema_version=1, incarnation='test', ready=True, stopping=False,
                                             heartbeat=time.time() - (0 if fresh else 3600)))


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(tmp_path)


@pytest.fixture
def store(cfg):
    store = Store(cfg)
    beat(store)
    return store


@pytest.fixture
def sender():
    return Sender()


@pytest.fixture
def service(store, sender):
    from cmage_mcp.hosted.server import build_ui
    return Service(store, send=sender, ui_version=build_ui(store.cfg)[1])


@pytest.fixture
def client(store, service):
    from starlette.testclient import TestClient
    from cmage_mcp.hosted.server import create_server, http_app
    app = http_app(create_server(store.cfg, service=service), store.cfg)
    with TestClient(app) as client:
        yield client


def uploaded(service, client, data, media='image/png', name='a.png'):
    created = service.create_upload(name, len(data), media, service.ui_version)
    response = client.put(created['upload_url'].replace('http://localhost/cmage', ''), content=data,
                          headers={'Authorization': 'Bearer ' + created['upload_token'], 'Origin': ORIGIN})
    return created, response


@pytest.fixture
def ready_input(service, client):
    created, response = uploaded(service, client, png())
    assert response.status_code == 200, response.text
    return created['input_id']


def wait_until(function, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := function():
            return result
        time.sleep(0.05)
    raise AssertionError('deadline exceeded')


def all_text(root):
    """Every byte stored under root (records, indexes, leftovers) for exposure checks."""
    return b''.join(p.read_bytes() for p in root.rglob('*') if p.is_file() and not p.is_symlink())


os.environ.setdefault('CMAGE_WORKER_INCARNATION', 'test')
