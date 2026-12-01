"""Explicit opt-in: production stdio/Docker, one connection, separate public-input jobs."""
import csv
import io
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid
import zipfile
import pytest
from cmage_mcp.config import Settings
from conftest import Client, wait_until

RUN = os.getenv('RUN_CMAGE_MODEL_TESTS') == '1'
pytestmark = [pytest.mark.model, pytest.mark.skipif(not RUN, reason='Set RUN_CMAGE_MODEL_TESTS=1')]
ROOT = Path(__file__).resolve().parents[2]
CASES = [('test_page.pdf', 'pdf', True), ('example_figure_01.png', 'figure', True),
         ('example_figure_02.png', 'figure', True), ('example_figure_03.png', 'figure', False),
         ('molecule.png', 'molecule', True), ('positive.pdf', 'pdf', True)]


BASELINES = {}
BASELINE_WARNINGS = {}


@pytest.fixture(scope='module', params=['per_request', 'resident'])
def model_session(tmp_path_factory, request):
    image = os.environ['CMAGE_TEST_IMAGE']  # missing opt-in prerequisites fail
    directory = tmp_path_factory.mktemp('local_model_session')
    inputs, results = directory / 'inputs', directory / 'results'
    inputs.mkdir()
    results.mkdir()
    for filename, _, _ in CASES:
        if filename == 'test_page.pdf':
            source = ROOT / 'cxmolscribe-wd/DECIMER-Image-Segmentation/Validation/test_page.pdf'
        elif filename.startswith('example_figure_'):
            source = ROOT / 'examples/stage2_input' / filename
        else:
            source = ROOT / 'mcp/tests/fixtures' / filename
        assert source.is_file(), 'Required positive/empty fixture candidate is missing'
        shutil.copyfile(source, inputs / filename)
    cfg = Settings(inputs=inputs, results=results)
    command = [sys.executable, str(ROOT / 'mcp/scripts/launch_local.py'),
        '--docker', os.getenv('CMAGE_TEST_DOCKER', '/usr/local/bin/docker'),
        '--context', os.getenv('CMAGE_TEST_CONTEXT', 'desktop-linux'), '--image', image,
        '--inputs', str(inputs), '--results', str(results)]
    command += ['--model-mode', request.param]
    started = time.monotonic()
    with (results / 'launcher.log').open('ab') as diagnostics:
        client = Client(cfg, command=command, readiness_timeout=1000, request_timeout=90, stderr=diagnostics)
        try:
            startup_seconds = time.monotonic() - started
            docker = command[command.index('--docker') + 1]
            docker_command = [docker, '--context', command[command.index('--context') + 1]]
            container = subprocess.check_output(docker_command + [
                'ps', '-q', '--filter', f'label=org.cmage.launcher-pid={client.process.pid}'], text=True).strip()
            assert container
            def memory():
                values = subprocess.check_output(docker_command + ['exec', container, 'cat',
                    '/sys/fs/cgroup/memory.current', '/sys/fs/cgroup/memory.peak',
                    '/sys/fs/cgroup/pids.current', '/sys/fs/cgroup/pids.peak'], text=True).split()
                return dict(zip(['current_bytes', 'peak_bytes', 'tasks', 'peak_tasks'], map(int, values)))
            measurements_path = results / 'mode-measurements.json'
            measurements_path.write_text(json.dumps(dict(
                mode=request.param, startup_seconds=startup_seconds, ready_memory=memory())))
            client.docker_command = docker_command
            client.container = container
            client.memory = memory
            client.model_mode = request.param
            assert len(client.request('tools/list', {})['tools']) == 6
            try:
                yield client, results
            finally:
                measurements = json.loads(measurements_path.read_text())
                measurements['final_memory'] = memory()
                measurements_path.write_text(json.dumps(measurements, indent=2))
        finally:
            client.close()


@pytest.mark.parametrize('filename,kind,positive', CASES)
def test_real_offline_models(model_session, filename, kind, positive):
    client, results = model_session
    started = time.monotonic()
    job = client.tool('submit_local_extraction', relative_path=filename, input_kind=kind,
                       request_id=str(uuid.uuid4()))
    for _ in range(3700):
        status = client.tool('get_job_status', job_id=job['job_id'])
        if status['status'] in ('completed', 'failed', 'cancelled'):
            break
        time.sleep(1)
    assert status['status'] == 'completed', status
    result = client.tool('get_job_result', job_id=job['job_id'])
    if positive:
        assert result['summary']['total'] > 0
    data = json.loads((results / f"jobs/{job['job_id']}/public/structures.json").read_text())
    assert data['summary']['total'] == len(data['structures'])
    assert sum(data['summary'][k] for k in ('high', 'low', 'invalid')) == len(data['structures'])
    for row in data['structures']:
        assert math.isfinite(row['confidence'])
        assert row['confidence_class'] == ('invalid' if row['CXSMILES'] == '<invalid>'
             else 'high' if row['confidence'] >= 0.8431 else 'low')
        assert row['provenance']['page'] is None
    canonical = [(r['CXSMILES'], r['confidence_class'], r['confidence'], r['provenance'], r['warnings']) for r in data['structures']]
    if filename in BASELINES:
        baseline = BASELINES[filename]
        assert [r[:2] for r in canonical] == [r[:2] for r in baseline]
        assert [r[2] for r in canonical] == pytest.approx([r[2] for r in baseline], abs=1e-6)
        assert [r[3:] for r in canonical] == [r[3:] for r in baseline]
        assert result['warnings'] == BASELINE_WARNINGS[filename]
    else:
        BASELINES[filename] = canonical
        BASELINE_WARNINGS[filename] = result['warnings']
    metrics_path = results / 'mode-measurements.json'
    measurements = json.loads(metrics_path.read_text())
    measurements.setdefault('jobs', []).append(dict(filename=filename, job_id=job['job_id'],
        seconds=time.monotonic() - started, memory=client.memory()))
    metrics_path.write_text(json.dumps(measurements, indent=2))
    provenance = json.loads((results / f"jobs/{job['job_id']}/public/provenance.json").read_text())
    assert provenance['model_mode'] == client.model_mode
    page = client.tool('list_structures', job_id=job['job_id'])
    for row in page['structures']:
        for key in ('crop', 'prediction'):
            if row.get(key):
                assert (results / row[key]).is_file()
    with (results / result['artifacts']['structures.csv']).open(newline='', encoding='utf-8') as stream:
        assert len(list(csv.DictReader(stream))) == data['summary']['total']
    if data['summary']['total'] == 0:
        assert 'EMPTY_RESULT' in result['warnings']
        assert 'preview.png' not in result['artifacts']
        assert not (results / f"jobs/{job['job_id']}/work/cxmolscribe-metrics.json").exists()
    with zipfile.ZipFile(results / result['artifacts']['results.zip']) as archive:
        assert archive.testzip() is None
        assert 'structures.json' in archive.namelist()
        assert not any(name.startswith(('input/', 'logs/', '/')) for name in archive.namelist())
        for label in ('High', 'Low'):
            with zipfile.ZipFile(io.BytesIO(archive.read(f'Completed_{label}Confidence_CMAGE.xlsx'))) as book:
                assert book.testzip() is None


@pytest.mark.parametrize('repeat', range(2))
def test_repeated_pdf_reuses_loaded_workers(model_session, repeat):
    client, results = model_session
    test_real_offline_models(model_session, 'positive.pdf', 'pdf', True)
    if client.model_mode == 'resident':
        pids = {}
        for directory in (results / 'jobs').iterdir():
            for metric in (directory / 'work').glob('*-metrics.json'):
                value = json.loads(metric.read_text())
                if value.get('rss_scope') == 'worker_lifetime':
                    assert value['model_loads'] == 1
                    pids.setdefault(metric.name, set()).add(value['worker_pid'])
        assert len(pids) == 3
        assert all(len(values) == 1 for values in pids.values())


def test_real_resident_idle_worker_replacement(model_session):
    client, results = model_session
    if client.model_mode != 'resident':
        pytest.skip('Resident worker recovery only')
    preparation = json.loads((results / 'preparation.json').read_text())
    old_pid = preparation['metrics']['cxmolscribe']['pid']
    subprocess.run(client.docker_command + ['exec', client.container, 'kill', '-9', str(old_pid)], check=True)
    wait_until(lambda: client.tool('get_server_status')['status'] == 'preparing', seconds=10)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        status = client.tool('get_server_status')
        assert status['status'] != 'failed', status
        if status['status'] == 'ready':
            # This new extraction also checks worker PID and actual output after recovery.
            break
        time.sleep(0.2)
    else:
        raise AssertionError('Resident worker replacement deadline exceeded')
    test_real_offline_models(model_session, 'molecule.png', 'molecule', True)
    measured = json.loads((results / 'mode-measurements.json').read_text())
    latest = results / 'jobs' / measured['jobs'][-1]['job_id']
    metrics = json.loads((latest / 'work/cxmolscribe-metrics.json').read_text())
    assert metrics['worker_pid'] != old_pid
