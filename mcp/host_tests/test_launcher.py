import importlib.util
from pathlib import Path
import subprocess
import sys
import pytest

spec = importlib.util.spec_from_file_location('launcher', Path(__file__).parents[1] / 'scripts/launch_local.py')
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


@pytest.fixture
def cfg(tmp_path):
    from types import SimpleNamespace
    inputs, results = tmp_path / 'input files', tmp_path / 'result files'
    inputs.mkdir()
    results.mkdir()
    return SimpleNamespace(inputs=inputs, results=results)


def test_separate_folders_spaces_equal_nested(cfg):
    assert launcher.folders(cfg.inputs, cfg.results) == (cfg.inputs, cfg.results)
    nested = cfg.results / 'nested'
    nested.mkdir()
    for a, b in [(cfg.inputs, cfg.inputs), (cfg.results, nested), (nested, cfg.results)]:
        with pytest.raises(ValueError, match='non-nested'):
            launcher.folders(a, b)


def test_invalid_docker_fails_with_restricted_path(cfg):
    result = subprocess.run([sys.executable, str(spec.origin), '--docker', '/nonexistent/docker',
            '--context', 'desktop-linux', '--image', 'sha256:' + '0' * 64,
            '--inputs', str(cfg.inputs), '--results', str(cfg.results)],
            env={'PATH': ''}, text=True, capture_output=True, timeout=5)
    assert result.returncode == 1
    assert not result.stdout
    assert 'absolute executable Docker path' in result.stderr


def test_identical_directory_alias_rejected(cfg, monkeypatch):
    monkeypatch.setattr(Path, 'samefile', lambda self, other: True)
    with pytest.raises(ValueError, match='non-nested'):
        launcher.folders(cfg.inputs, cfg.results)


@pytest.mark.parametrize('text,expected', [('', 'per_request'), ('CMAGE_MODEL_MODE=resident\n', 'resident'),
    ('CMAGE_RESULTS=/wrong\nSECRET=canary\nCMAGE_MODEL_MODE="per_request"\n', 'per_request')])
def test_model_mode_file(tmp_path, text, expected):
    path = tmp_path / '.env'
    assert launcher.model_mode(path) == 'per_request'
    path.write_text(text)
    assert launcher.model_mode(path) == expected


@pytest.mark.parametrize('text', ['CMAGE_MODEL_MODE=', 'CMAGE_MODEL_MODE=other',
                                  'CMAGE_MODEL_MODE=resident\nCMAGE_MODEL_MODE=per_request'])
def test_invalid_model_mode_file(tmp_path, text):
    path = tmp_path / '.env'
    path.write_text(text)
    with pytest.raises(ValueError, match='CMAGE_MODEL_MODE'):
        launcher.model_mode(path)


@pytest.mark.parametrize('value', ['0g', '-1g', 'unlimited', '1.5g', ''])
def test_invalid_memory(value):
    with pytest.raises(ValueError):
        launcher.memory_limit(value)


def test_memory_units():
    assert launcher.memory_limit('11g') == 11 * 1024**3
    assert launcher.memory_limit('512m') == 512 * 1024**2


@pytest.mark.parametrize('platform', ['linux/arm64', 'linux/amd64', 'linux/386', 'windows/amd64'])
@pytest.mark.parametrize('mode,limit,supported,vm_gib,error', [
    ('per_request', '8g', False, 14, None), ('resident', '11g', True, 14, None),
    ('resident', '11g', False, 14, 'Phase 1-1 image'),
    ('resident', '11g', True, 8, 'below the requested container limit')])
def test_launch_passes_mode_and_matching_memory_limits(cfg, monkeypatch, mode, limit, supported, vm_gib, error, platform):
    import json
    monkeypatch.setattr(launcher.host, 'WINDOWS', False)
    image = 'sha256:' + '0' * 64
    def check(docker, context, args):
        if args[0] == 'context':
            return json.dumps([{'Endpoints': {'docker': {'Host': 'unix:///test/docker.sock'}}}])
        if args[0] == 'info':
            return str(vm_gib * 1024**3)
        labels = {'org.cmage.local-mcp': '1'}
        if supported:
            labels['org.cmage.resident'] = '1'
        return json.dumps([{'Id': image, 'Os': platform.split('/')[0], 'Architecture': platform.split('/')[1], 'Config': {'Labels': labels}}])
    calls = []
    class Process:
        def __init__(self, command, **kwargs):
            calls.append(command)
        def wait(self, **kwargs):
            return 0
        def poll(self):
            return 0
        def terminate(self):
            pass
    monkeypatch.setattr(launcher, 'check', check)
    monkeypatch.setattr(launcher.subprocess, 'Popen', Process)
    monkeypatch.setattr(launcher.subprocess, 'run', lambda *a, **k: subprocess.CompletedProcess(a[0], 0))
    monkeypatch.setattr(sys, 'argv', ['launch_local.py', '--docker', sys.executable, '--context', 'local',
        '--image', image, '--inputs', str(cfg.inputs), '--results', str(cfg.results), '--model-mode', mode])
    monkeypatch.setattr(launcher.signal, 'signal', lambda *a: None)
    if not error and platform not in ('linux/arm64', 'linux/amd64'):
        error = 'must target linux/arm64 or linux/amd64'
    if error:
        with pytest.raises(ValueError, match=error):
            launcher.main()
        assert not calls
        return
    assert launcher.main() == 0
    command = calls[-1]
    assert command[command.index('--platform') + 1] == platform
    assert '--memory=' + limit in command and '--memory-swap=' + limit in command
    assert 'CMAGE_MODEL_MODE=' + mode in command
    assert '--network=none' in command and '--read-only' in command
