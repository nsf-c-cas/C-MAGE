"""Production launcher ownership and death handling, separate from inference tests."""
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time
import pytest

pytestmark = [pytest.mark.docker, pytest.mark.skipif(os.getenv('RUN_CMAGE_DOCKER_TESTS') != '1',
                                                   reason='Set RUN_CMAGE_DOCKER_TESTS=1')]


@pytest.mark.parametrize('mode', ['per_request', 'resident'])
def test_launcher_sigkill_stops_owned_container(cfg, mode):
    docker = os.getenv('CMAGE_TEST_DOCKER', '/usr/local/bin/docker')
    context = os.getenv('CMAGE_TEST_CONTEXT', 'desktop-linux')
    image = os.environ['CMAGE_TEST_IMAGE']
    def containers():
        return set(subprocess.check_output([docker, '--context', context, 'ps', '-aq',
                   '--filter', f'label=org.cmage.launcher-pid={process.pid}'], text=True, timeout=20).split())
    command = [sys.executable, str(Path(__file__).parents[1] / 'scripts/launch_local.py'),
               '--docker', docker, '--context', context, '--image', image,
               '--inputs', str(cfg.inputs), '--results', str(cfg.results), '--model-mode', mode]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    owned = set()
    try:
        message = dict(jsonrpc='2.0', id=1, method='initialize', params=dict(protocolVersion='2025-11-25',
                       capabilities={}, clientInfo=dict(name='pytest', version='1')))
        process.stdin.write((json.dumps(message) + '\n').encode())
        process.stdin.flush()
        assert select.select([process.stdout], [], [], 90)[0], 'MCP initialization timeout'
        response = json.loads(process.stdout.readline())
        assert response['id'] == 1 and 'result' in response
        owned = containers()
        assert len(owned) == 1
        process.kill()
        process.wait(timeout=5)
        for _ in range(100):
            if not (owned & containers()):
                break
            time.sleep(0.25)
        assert not (owned & containers()), 'Launcher watchdog left its container alive'
        # Stable ownership lock must be immediately reusable after confirmed termination.
        from cmage_mcp.store import Store
        store = Store(cfg)
        store.release()
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=40)
        for ident in containers():
            subprocess.run([docker, '--context', context, 'stop', '--time', '10', ident], timeout=25)
        process.stdin.close()
        process.stdout.close()
        process.stderr.close()


def test_resident_preload_oom_preserves_failure_or_recoverable_store(cfg):
    from conftest import Client, wait_until
    from cmage_mcp.store import Store
    docker = os.getenv('CMAGE_TEST_DOCKER', '/usr/local/bin/docker')
    context = os.getenv('CMAGE_TEST_CONTEXT', 'desktop-linux')
    command = [sys.executable, str(Path(__file__).parents[1] / 'scripts/launch_local.py'),
               '--docker', docker, '--context', context, '--image', os.environ['CMAGE_TEST_IMAGE'],
               '--inputs', str(cfg.inputs), '--results', str(cfg.results),
               '--model-mode', 'resident', '--memory', '512m']
    started = str(int(time.time()))
    client = Client(cfg, command=command, wait_for_ready=False, request_timeout=90)
    try:
        container = subprocess.check_output([docker, '--context', context, 'ps', '-q',
            '--filter', f'label=org.cmage.launcher-pid={client.process.pid}'], text=True).strip()
        assert container
        try:
            wait_until(lambda: client.tool('get_server_status')['status'] == 'failed', seconds=120)
        except (json.JSONDecodeError, BrokenPipeError):
            # At this deliberately low limit the kernel may kill PID 1 as well as a worker.
            assert client.process.wait(timeout=30) == 137
            events = subprocess.check_output([docker, '--context', context, 'events',
                '--since', started, '--until', str(time.time()), '--filter', f'container={container}',
                '--filter', 'event=oom', '--format', '{{.Action}}'], text=True, timeout=20)
            assert 'oom' in events.splitlines()
            try:
                client.process.stdin.close()
            except BrokenPipeError:
                pass
        else:
            assert not client.tool('get_server_status')['admission_available']
            events = subprocess.check_output([docker, '--context', context, 'exec', container,
                'cat', '/sys/fs/cgroup/memory.events'], text=True)
            counters = dict(line.split() for line in events.splitlines())
            assert int(counters['oom_kill']) > 0
    finally:
        client.close()
    store = Store(cfg)
    try:
        store.recover()
        assert not store.jobs
    finally:
        store.release()


def test_launcher_env_file_selects_resident_without_forwarding_other_values(cfg, tmp_path):
    import shutil
    from conftest import Client
    profile = tmp_path / 'launcher profile'
    scripts = profile / 'scripts'
    scripts.mkdir(parents=True)
    script = scripts / 'launch_local.py'
    shutil.copyfile(Path(__file__).parents[1] / 'scripts/launch_local.py', script)
    shutil.copyfile(Path(__file__).parents[1] / 'scripts/host_runtime.py', scripts / 'host_runtime.py')
    (profile / '.env').write_text('CMAGE_MODEL_MODE=resident\nCMAGE_RESULTS=/wrong/path\nSECRET=pytest_dummy_secret\n')
    docker = os.getenv('CMAGE_TEST_DOCKER', '/usr/local/bin/docker')
    context = os.getenv('CMAGE_TEST_CONTEXT', 'desktop-linux')
    command = [sys.executable, str(script), '--docker', docker, '--context', context,
               '--image', os.environ['CMAGE_TEST_IMAGE'], '--inputs', str(cfg.inputs), '--results', str(cfg.results)]
    client = Client(cfg, command=command, wait_for_ready=False, request_timeout=90)
    try:
        assert client.tool('get_server_status')['model_mode'] == 'resident'
        container = subprocess.check_output([docker, '--context', context, 'ps', '-q',
            '--filter', f'label=org.cmage.launcher-pid={client.process.pid}'], text=True).strip()
        environment = json.loads(subprocess.check_output([docker, '--context', context, 'inspect',
            '--format', '{{json .Config.Env}}', container], text=True))
        assert 'CMAGE_MODEL_MODE=resident' in environment
        assert not any('pytest_dummy_secret' in value or value.startswith('CMAGE_RESULTS=') for value in environment)
        assert (cfg.results / '.owner.lock').exists()
    finally:
        client.close()
