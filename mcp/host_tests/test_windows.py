"""Host-only tests collect on Windows without importing the Linux server."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import pytest


def script(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parents[1] / 'scripts' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


launcher = script('launch_local')
models = script('prepare_models')


@pytest.mark.parametrize('endpoint,windows,valid', [
    ('npipe:////./pipe/dockerDesktopLinuxEngine', True, True),
    ('npipe:////server/pipe/docker_engine', True, False),
    ('npipe:////./pipe/docker_engine/extra', True, False),
    ('unix:///var/run/docker.sock', False, True),
    ('unix:///var/run/docker.sock', True, False),
    ('tcp://127.0.0.1:2375', True, False), (None, True, False)])
def test_local_endpoints(endpoint, windows, valid):
    assert launcher.local_endpoint(endpoint, windows) == valid


@pytest.mark.parametrize('value', ['', '[]', 'null', '{}', '[null]', '[{}, {}]'])
def test_bad_inspections_fail_cleanly(monkeypatch, value):
    monkeypatch.setattr(launcher, 'check', lambda *a: value)
    with pytest.raises(ValueError, match='invalid inspection'):
        launcher.inspect_object('docker', 'local', ['context', 'inspect', 'local'])


@pytest.mark.parametrize('bom', [True, False])
@pytest.mark.parametrize('newline', ['\n', '\r\n'])
def test_mode_utf8_bom_and_newlines(tmp_path, bom, newline):
    path = tmp_path / '.env'
    path.write_bytes(('CMAGE_MODEL_MODE=resident' + newline).encode('utf-8-sig' if bom else 'utf-8'))
    assert launcher.model_mode(path) == 'resident'


def test_utf16_reports_format(tmp_path):
    path = tmp_path / '.env'
    path.write_bytes('CMAGE_MODEL_MODE=resident'.encode('utf-16'))
    with pytest.raises(ValueError, match='UTF-8'):
        launcher.model_mode(path)


@pytest.mark.parametrize('path', ['', ' ', '.', 'C:documents', r'\\server\share\files', r'\\?\C:\files'])
def test_windows_invalid_paths_before_filesystem(path):
    with pytest.raises(ValueError):
        launcher.host.windows_folder(path)


def test_synced_folder_component_comparison(tmp_path, monkeypatch):
    sync = tmp_path / 'OneDrive'
    monkeypatch.setattr(launcher.host, 'onedrive_roots', lambda: [sync])
    with pytest.raises(ValueError, match='OneDrive'):
        launcher.host.reject_synced_results(sync / 'results')
    launcher.host.reject_synced_results(tmp_path / 'OneDrive-other')


def tiny_lock(tmp_path):
    import hashlib
    lock = tmp_path / 'lock.json'
    names = ['visualheist/config.json', 'cxmolscribe/checkpoint.pth', 'decimer/mask_rcnn_molecule.h5']
    expected = dict(schema_version=1, source_commit='reviewed',
        revisions=dict(visualheist=dict(repository='test/base', revision='base'),
                       cxmolscribe=dict(repository='test/mol', revision='mol'),
                       decimer=dict(record='123', checksum='md5:abc')),
        files={name: hashlib.sha256(b'model').hexdigest() for name in names})
    lock.write_text(json.dumps(expected))
    return lock, expected


def test_prepare_interrupted_retry_verify_without_git(tmp_path, monkeypatch):
    lock, expected = tiny_lock(tmp_path)
    output = tmp_path / 'models'
    monkeypatch.setattr(models.subprocess, 'check_output', lambda *a, **k: 'source-commit')
    def metadata(url):
        if 'zenodo' in url:
            return {'files': [dict(key='mask_rcnn_molecule.h5', checksum='md5:abc', links={'self': 'test'})]}
        revision = 'base' if '/base/' in url else 'mol'
        name = 'config.json' if revision == 'base' else 'checkpoint.pth'
        return dict(sha=revision, siblings=[{'rfilename': name}, {'rfilename': r'C:\escape'}])
    monkeypatch.setattr(models, 'fetch_json', metadata)
    monkeypatch.setattr(models, 'download', lambda *a: (_ for _ in ()).throw(OSError('connection lost')))
    with pytest.raises(OSError):
        models.prepare(output, tmp_path, lock)
    assert not output.exists()
    assert not output.with_name('models.prepare.lock').exists()
    def download(url, path):
        assert path.resolve().is_relative_to(tmp_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'model')
    monkeypatch.setattr(models, 'download', download)
    models.prepare(output, tmp_path, lock)
    monkeypatch.setattr(models.subprocess, 'check_output', lambda *a, **k: pytest.fail('Git used for prepared snapshot'))
    models.prepare(output, tmp_path, lock)
    assert models.verify(output, lock)['files'] == expected['files']
    target = output / 'visualheist/config.json'
    target.write_bytes(b'changed')
    manifest = json.loads((output / 'manifest.json').read_text())
    manifest['files']['visualheist/config.json'] = '0' * 64
    (output / 'manifest.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        models.verify(output, lock)


@pytest.mark.parametrize('name', ['../outside', '/outside', r'C:\outside', r'..\outside', 'a//b'])
def test_model_lock_paths_before_download(tmp_path, name):
    lock, expected = tiny_lock(tmp_path)
    expected['files'] = {name: '0' * 64}
    lock.write_text(json.dumps(expected))
    with pytest.raises(ValueError, match='MODEL_PATH'):
        models.reviewed_lock(lock)


def test_stop_requires_ownership_label():
    calls = []
    def check(docker, context, args):
        calls.append(args)
        if args[0] == 'ps' and '--format' in args:
            return json.dumps('abc123def456')
        return ''
    assert launcher.host.stop_owned('docker', 'local', 'cmage-local-token', 'token', check)
    assert 'label=org.cmage.session=token' in calls[0]
    assert '-aq' not in calls[0] and '-q' not in calls[0]
    assert calls[1] == ['stop', '--time', '15', 'abc123def456']


@pytest.mark.skipif(os.name != 'nt', reason='Actual Windows process handles')
def test_parent_handle_windows():
    parent = launcher.host.ParentHandle(os.getpid())
    try:
        assert parent.alive()
    finally:
        parent.close()


def test_input_tree_rejects_symlink(tmp_path):
    folder = tmp_path / 'inputs'
    folder.mkdir()
    target = tmp_path / 'outside'
    target.mkdir()
    link = folder / 'alias'
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip('Symlink creation requires Windows developer mode or privileges')
    with pytest.raises(ValueError, match='junction'):
        launcher.host.check_input_tree(folder)


def test_session_heartbeat_recovery_keeps_live_owner(tmp_path, monkeypatch):
    if launcher.host.WINDOWS:
        monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    else:
        monkeypatch.setattr(launcher.host.Path, 'home', lambda: tmp_path)
    calls = []
    def check(docker, context, args):
        calls.append(args)
        return ''
    session = launcher.host.Session('docker', 'local', 'engine', check)
    assert (session.directory / 'record.json').is_file()
    session.recover('engine')
    assert not calls
    session.close(False)
    new = launcher.host.Session('docker', 'local', 'engine', check)
    try:
        assert any('label=org.cmage.session=' + session.token in args for args in calls)
        assert not session.directory.exists()
    finally:
        new.close(True)


@pytest.mark.parametrize('engine_os,record_failure', [('linux', False), ('windows', False), ('linux', True)])
def test_windows_run_preserves_exit_137_when_cleanup_times_out(tmp_path, monkeypatch, capsys, engine_os, record_failure):
    import threading
    host = launcher.host
    monkeypatch.setattr(host, 'WINDOWS', True)
    monkeypatch.setattr(launcher, 'folders', lambda *a: (tmp_path, tmp_path))
    monkeypatch.setattr(launcher.subprocess, 'CREATE_NO_WINDOW', 0x08000000, raising=False)
    image = 'sha256:' + 'a' * 64
    calls = []
    def check(docker, context, args):
        if args[0] == 'context':
            return json.dumps([{'Endpoints': {'docker': {'Host': 'npipe:////./pipe/docker_engine'}}}])
        if args[0] == 'info':
            return {'{{.MemTotal}}': str(14 * 1024**3), '{{.OSType}}': engine_os, '{{.ID}}': 'engine'}[args[-1]]
        return json.dumps([dict(Id=image, Os='linux', Architecture='amd64', Config={'Labels': {
            'org.cmage.local-mcp': '1', 'org.cmage.launcher-lease': '1'}})])
    class Session:
        token = 'a' * 32
        name = 'cmage-local-' + token
        directory = tmp_path
        done = threading.Event()
        def __init__(self, *args):
            (self.directory / 'ready').touch()
        def close(self, confirmed):
            assert not confirmed
            if record_failure:
                raise OSError('record locked')
    class Process:
        def __init__(self, command, **kwargs):
            calls.append(command)
            self.code = 137 if 'run' in command else 0
        def wait(self, **kwargs):
            return self.code
        def poll(self):
            return self.code
    monkeypatch.setattr(host, 'Session', Session)
    monkeypatch.setattr(host, 'stop_owned', lambda *a: (_ for _ in ()).throw(subprocess.TimeoutExpired('docker stop', 20)))
    monkeypatch.setattr(launcher, 'check', check)
    monkeypatch.setattr(launcher.subprocess, 'Popen', Process)
    monkeypatch.setattr(launcher.signal, 'signal', lambda *a: None)
    monkeypatch.setattr(sys, 'argv', ['launch', '--docker', sys.executable, '--context', 'local', '--image', image,
                                    '--inputs', str(tmp_path), '--results', str(tmp_path), '--model-mode', 'per_request'])
    if engine_os != 'linux':
        with pytest.raises(ValueError, match='Linux containers'):
            launcher.main()
        assert not calls
        return
    assert launcher.main() == 137
    command = calls[-1]
    assert command[command.index('--user') + 1] == '1000:1000'
    assert 'org.cmage.session=' + Session.token in command
    assert 'cleanup pending' in capsys.readouterr().err


def test_onedrive_registry_without_environment(tmp_path, monkeypatch):
    from types import SimpleNamespace
    root = tmp_path / 'synced'
    class Key:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
    def enum(key, index):
        if index:
            error = OSError('end')
            error.winerror = 259
            raise error
        return 'Business1'
    registry = SimpleNamespace(HKEY_CURRENT_USER=object(),
        OpenKey=lambda *args: Key(), EnumKey=enum,
        QueryValueEx=lambda *args: (str(root), 1))
    for name in ('OneDrive', 'OneDriveConsumer', 'OneDriveCommercial'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setitem(sys.modules, 'winreg', registry)
    assert launcher.host.onedrive_roots() == [root.resolve()]


@pytest.mark.skipif(os.name != 'nt', reason='Actual Windows process handles')
def test_parent_handle_observes_child_death():
    process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    handle = launcher.host.ParentHandle(process.pid)
    try:
        assert handle.alive()
        process.kill()
        process.wait(timeout=5)
        assert not handle.alive()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        handle.close()


def test_smoke_bounds_stalled_mcp_initialization(tmp_path, monkeypatch):
    import asyncio
    import time
    from types import SimpleNamespace
    from mcp.client.stdio import stdio_client, StdioServerParameters
    smoke = script('smoke_local')
    monkeypatch.setattr(smoke, 'CALL_TIMEOUT', 0.2)
    def stalled(_):
        return stdio_client(StdioServerParameters(command=sys.executable,
            args=['-c', 'import time; time.sleep(30)']))
    monkeypatch.setattr(smoke, 'stdio_client', stalled)
    args = SimpleNamespace(docker='unused', context='unused', image='unused', inputs=tmp_path,
                           results=tmp_path, model_mode='resident', sample=[])
    start = time.monotonic()
    with pytest.raises(Exception) as caught:
        asyncio.run(smoke.run(args))
    pending = [caught.value]
    messages = []
    while pending:
        error = pending.pop()
        if isinstance(error, BaseExceptionGroup):
            pending.extend(error.exceptions)
        else:
            messages.append(str(error).lower())
    assert any('timed out' in message or 'timeout' in message for message in messages)
    assert time.monotonic() - start < 6



def test_session_rejects_missing_localappdata(monkeypatch):
    monkeypatch.setattr(launcher.host, 'WINDOWS', True)
    monkeypatch.delenv('LOCALAPPDATA', raising=False)
    with pytest.raises(ValueError, match='LOCALAPPDATA'):
        launcher.host.Session('docker', 'local', 'engine', lambda *a: None)
