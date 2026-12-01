"""Opt-in host/Docker acceptance. Runs on Windows without Linux host imports."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import pytest

pytestmark = [pytest.mark.docker, pytest.mark.skipif(os.getenv('RUN_CMAGE_DOCKER_TESTS') != '1',
                                                   reason='Set RUN_CMAGE_DOCKER_TESTS=1')]


@pytest.fixture
def runtime():
    return dict(docker=os.environ['CMAGE_TEST_DOCKER'], context=os.environ['CMAGE_TEST_CONTEXT'],
                image=os.environ['CMAGE_TEST_IMAGE'])


def docker(runtime, *args):
    return subprocess.check_output([runtime['docker'], '--context', runtime['context'], *args], text=True, timeout=35).strip()


def test_mount_permissions_durability_and_exclusion(runtime, tmp_path):
    root = tmp_path.resolve() / 'NTFS 한글 store'
    root.mkdir()
    user = '1000:1000' if os.name == 'nt' else f'{os.getuid()}:{os.getgid()}'
    probe = '''import fcntl, os
from pathlib import Path
root = Path('/probe')
a = (root/'owner.lock').open('a+b')
b = (root/'owner.lock').open('a+b')
fcntl.flock(a, fcntl.LOCK_EX|fcntl.LOCK_NB)
try:
    fcntl.flock(b, fcntl.LOCK_EX|fcntl.LOCK_NB)
except BlockingIOError:
    pass
else:
    raise RuntimeError('Exclusive lock failed')
with (root/'temporary').open('wb') as f:
    f.write(b'durable')
    f.flush()
    os.fsync(f.fileno())
os.replace(root/'temporary', root/'result')
fd = os.open(root, os.O_RDONLY|os.O_DIRECTORY)
os.fsync(fd)
os.close(fd)
print('passed')
'''
    assert docker(runtime, 'run', '--rm', '--pull=never', '--network=none', '--read-only', '--user', user,
                  '--mount', f'type=bind,src={root},dst=/probe', '--entrypoint', '/opt/control/bin/python',
                  runtime['image'], '-c', probe) == 'passed'
    assert (root / 'result').read_bytes() == b'durable'


@pytest.mark.parametrize('forced', [False, True])
def test_sdk_client_exit_releases_container(runtime, tmp_path, forced):
    inputs, results = tmp_path.resolve() / 'inputs', tmp_path.resolve() / 'results'
    inputs.mkdir()
    results.mkdir()
    marker, close = tmp_path / 'ready', tmp_path / 'close'
    before = set(docker(runtime, 'ps', '-aq', '--filter', 'label=org.cmage.session').split())
    command = [sys.executable, str(Path(__file__).with_name('runtime_client.py'))]
    for key, value in dict(runtime, inputs=str(inputs), results=str(results), marker=str(marker), close=str(close)).items():
        command += ['--' + key, value]
    with (tmp_path / 'client.log').open('wb') as log:
        process = subprocess.Popen(command, stdout=log, stderr=log)
        owned = set()
        try:
            deadline = time.monotonic() + 90
            while not marker.exists():
                assert process.poll() is None, (tmp_path / 'client.log').read_text(errors='replace')
                assert time.monotonic() < deadline, 'MCP initialization timed out'
                time.sleep(0.1)
            owned = set(docker(runtime, 'ps', '-aq', '--filter', 'label=org.cmage.session').split()) - before
            assert len(owned) == 1, 'Run this acceptance suite without concurrent new sessions'
            if forced:
                process.kill()
            else:
                close.touch()
            process.wait(timeout=40)
            deadline = time.monotonic() + 50
            while owned & set(docker(runtime, 'ps', '-aq').split()):
                assert time.monotonic() < deadline, 'Session container survived client exit'
                time.sleep(0.5)
            # A second Linux owner must acquire the actual store lock after container removal.
            probe = "from cmage_mcp.store import Store; from cmage_mcp.config import Settings; s=Store(Settings()); s.recover(); s.release(); print('released')"
            user = '1000:1000' if os.name == 'nt' else f'{os.getuid()}:{os.getgid()}'
            assert docker(runtime, 'run', '--rm', '--network=none', '--user', user,
                '--mount', f'type=bind,src={inputs},dst=/inputs,readonly',
                '--mount', f'type=bind,src={results},dst=/results', '--entrypoint', '/opt/control/bin/python',
                runtime['image'], '-c', probe) == 'released'
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            for ident in owned & set(docker(runtime, 'ps', '-aq').split()):
                docker(runtime, 'stop', '--time', '15', ident)


def test_container_lease_stops_without_host_watchdog(runtime, tmp_path):
    inputs, results, lease = (tmp_path.resolve() / name for name in ('inputs', 'results', 'lease'))
    for folder in (inputs, results, lease):
        folder.mkdir()
    import threading
    done = threading.Event()
    def beat():
        count = 0
        while not done.is_set():
            count += 1
            path = lease / 'tick'
            path.write_text(str(count), encoding='ascii')
            path.replace(lease / 'heartbeat')
            done.wait(0.2)
    writer = threading.Thread(target=beat, daemon=True)
    writer.start()
    user = '1000:1000' if os.name == 'nt' else f'{os.getuid()}:{os.getgid()}'
    ident = None
    try:
        ident = docker(runtime, 'run', '-d', '--rm', '-i', '--network=none', '--read-only', '--user', user,
            '--env', 'CMAGE_LAUNCHER_LEASE=/run/cmage-launcher/heartbeat',
            '--tmpfs', '/tmp:rw,size=128m',
            '--mount', f'type=bind,src={inputs},dst=/inputs,readonly',
            '--mount', f'type=bind,src={results},dst=/results',
            '--mount', f'type=bind,src={lease},dst=/run/cmage-launcher,readonly', runtime['image'])
        time.sleep(3)
        assert docker(runtime, 'ps', '-q', '--filter', f'id={ident}')
        done.set()
        writer.join(timeout=3)
        deadline = time.monotonic() + 40
        while docker(runtime, 'ps', '-aq', '--filter', f'id={ident}'):
            assert time.monotonic() < deadline, 'Container survived loss of all host heartbeats'
            time.sleep(0.5)
    finally:
        done.set()
        writer.join(timeout=3)
        if ident and docker(runtime, 'ps', '-aq', '--filter', f'id={ident}'):
            docker(runtime, 'stop', '--time', '15', ident)
