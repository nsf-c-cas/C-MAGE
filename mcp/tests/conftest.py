import json
import hashlib
from pathlib import Path
import sys
import os
import select
import subprocess
import time
import pytest
from PIL import Image
from cmage_mcp.config import Settings
from cmage_mcp.service import Service
from cmage_mcp.store import Store


class FakePipeline:
    """No scientific claims: exercise real processes, job persistence and transport."""
    def __init__(self, delay=0, preparation_delay=0):
        self.delay, self.preparation_delay = delay, preparation_delay
        self.calls = []

    def prepare(self, directory, context):
        context.run([sys.executable, '-c', f'import time; print("MODEL NOISE"); time.sleep({self.preparation_delay})'],
                    directory, directory / 'logs/fake-prepare.log')

    def extract(self, record, directory, context):
        self.calls.append(record['job_id'])
        context.report('cxmolscribe')
        context.run([sys.executable, '-c', f'import time; print("MODEL NOISE"); time.sleep({self.delay})'],
                    directory, directory / 'logs/fake.log')
        context.report('packaging')
        staging = directory / 'staging'
        staging.mkdir()
        rows = [dict(structure_id='s000001', CXSMILES='CCO', confidence=0.8431,
                     confidence_class='high', provenance={'page': None}, warnings=[], crop='crop.png', prediction=None)]
        for name in ('structures.json', 'structures.jsonl', 'structures.csv', 'results.zip',
                     'Completed_HighConfidence_CMAGE.xlsx', 'Completed_LowConfidence_CMAGE.xlsx'):
            (staging / name).write_text(json.dumps(rows[0]) + '\n' if name.endswith('jsonl') else 'fake artifact')
        (staging / 'crop.png').write_bytes((directory / record['input_file']).read_bytes())
        line = (staging / 'structures.jsonl').read_bytes()
        (staging / 'rows-index.jsonl').write_text(json.dumps(dict(structure_id='s000001', confidence_class='high', offset=0, length=len(line))) + '\n')
        files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in staging.iterdir()}
        (staging / 'manifest.json').write_text(json.dumps(dict(schema_version=1, input_sha256=record['sha256'],
               summary=dict(total=1, high=1, low=0, invalid=0), warnings=[], files=files)))


def wait_until(function, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = function()
        if result:
            return result
        time.sleep(0.02)
    raise AssertionError('deadline exceeded')


@pytest.fixture
def cfg(tmp_path):
    inputs, results = tmp_path / 'input files', tmp_path / 'result files'
    inputs.mkdir()
    results.mkdir()
    Image.new('RGB', (16, 16), 'white').save(inputs / 'molecule.png')
    return Settings(inputs=inputs, results=results, min_free=0)


@pytest.fixture
def service(cfg):
    store = Store(cfg)
    service = Service(store, FakePipeline())
    service.start()
    try:
        wait_until(lambda: store.readiness == 'ready')
        yield service
    finally:
        service.close()


class Client:
    def __init__(self, cfg, delay='0', command=None, readiness_timeout=10, request_timeout=10, stderr=subprocess.DEVNULL, wait_for_ready=True):
        self.cfg = cfg
        self.counter = 0
        self.request_timeout = request_timeout
        self.process = subprocess.Popen(command or [sys.executable, str(Path(__file__).with_name('stdio_fixture.py'))],
                env=dict(os.environ, CMAGE_INPUTS=str(cfg.inputs), CMAGE_RESULTS=str(cfg.results), TEST_STAGE_DELAY=delay),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr)
        try:
            self.request('initialize', dict(protocolVersion='2025-11-25', capabilities={},
                         clientInfo=dict(name='cmage-pytest', version='1')))
            self.send(dict(jsonrpc='2.0', method='notifications/initialized'))
            def ready():
                state = self.tool('get_server_status')
                assert state['status'] != 'failed', state
                return state['status'] == 'ready'
            if wait_for_ready:
                wait_until(ready, seconds=readiness_timeout)
        except BaseException:
            self.close(kill=True)
            raise

    def send(self, value):
        self.process.stdin.write((json.dumps(value) + '\n').encode())
        self.process.stdin.flush()

    def request(self, method, params):
        self.counter += 1
        self.send(dict(jsonrpc='2.0', id=self.counter, method=method, params=params))
        assert select.select([self.process.stdout], [], [], self.request_timeout)[0], 'stdio timeout'
        result = json.loads(self.process.stdout.readline())
        assert result['id'] == self.counter, result
        return result['result']

    def tool(self, name, **arguments):
        result = self.request('tools/call', dict(name=name, arguments=arguments))
        assert not result.get('isError'), result
        return result['structuredContent']

    def close(self, kill=False):
        if kill:
            self.process.kill()
        else:
            self.process.stdin.close()
        self.process.wait(timeout=15)
        if not self.process.stdin.closed:
            self.process.stdin.close()
        self.process.stdout.close()

