"""Deployment preflight and Compose hardening (plan §14.2, §15.1). Real Docker hosts are not exercised here."""
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace
import yaml

MCP = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('deploy_check', MCP / 'scripts' / 'hosted_deploy_check.py')
deploy_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy_check)


def fake(info='', swap='0', uid='10001'):
    def run(*args):
        if args[0] == 'info':
            return SimpleNamespace(returncode=0, stdout='Server Version: 29', stderr=info)
        out = swap if args[-1].endswith('swap.max') else uid
        return SimpleNamespace(returncode=0, stdout=out + '\n', stderr='')
    return run


def test_deploy_check_passes_and_fails(tmp_path):
    uid = os.getuid()
    assert deploy_check.checks(str(tmp_path), uid, 0, fake()) == []
    problems = deploy_check.checks(str(tmp_path / 'missing'), uid, 0,
                                   fake(info='WARNING: No swap limit support', swap='max', uid='0'))
    assert len(problems) == 6
    assert deploy_check.checks(str(tmp_path), uid + 1, 1 << 62, fake()) == [
        f'results folder is not owned by UID {uid + 1}', 'results volume has less free space than required']


def test_compose_hardening():
    services = yaml.safe_load((MCP / 'compose.hosted.yml').read_text())['services']
    for name, service in services.items():
        assert service['read_only'] and service['cap_drop'] == ['ALL'] and service['user'].split(':')[0] != '0', name
        assert 'no-new-privileges:true' in service['security_opt'], name
        assert ('proxy' in service['networks']) == (name == 'cmage-mcp'), name
        assert ('labels' in service) == (name in ('cmage-mcp', 'cmage-redis')), name
    worker = services['cmage-worker']
    assert worker['mem_limit'] == worker['memswap_limit'] and worker['environment']['CMAGE_PUBLIC_CROPS'] == 'reencode'
    assert worker['build']['target'] == 'worker' and services['cmage-mcp']['build']['target'] == 'control'
    assert (MCP / 'Dockerfile').read_text().rstrip().endswith('"-m", "cmage_mcp.session"]')  # default stage stays local


def test_env_examples_keep_healthcheck_hosts():
    # The container healthcheck calls http://127.0.0.1:8000/healthz through TrustedHost.
    for name in ('.env.local.example', '.env.production.example'):
        values = dict(line.split('=', 1) for line in (MCP / name).read_text().splitlines() if '=' in line and not line.startswith('#'))
        assert {'localhost', '127.0.0.1', 'cmage-mcp'} <= set(values['CMAGE_MCP_ALLOWED_HOSTS'].split(',')), name


def test_default_upload_origins_match_documented_host_sandboxes():
    import hashlib, json
    from cmage_mcp.hosted.http import origin_allowed
    values = dict(line.split('=', 1) for line in (MCP / '.env.production.example').read_text().splitlines()
                  if '=' in line and not line.startswith('#'))
    allowed = tuple(values['CMAGE_UPLOAD_ALLOWED_ORIGINS'].split(','))
    registry = json.loads((MCP.parents[1] / 'mcp-infra' / 'services.json').read_text())
    assert [s for s in registry if s['name'] == 'cmage'][0]['upload_origins'] == list(allowed)
    h = hashlib.sha256(b'https://cmage.example.com/mcp').hexdigest()[:32]  # host rule: first 32 hex of the URL hash
    for origin in (f'https://{h}.claudemcpcontent.com', f'https://mcp-endpoint-{h}.web-sandbox.oaiusercontent.com',
                   'https://example-com.web-sandbox.oaiusercontent.com'):  # last: ChatGPT's older origin
        assert origin_allowed(origin, allowed), origin
    for origin in ('null', 'https://claudemcpcontent.com', 'http://x.claudemcpcontent.com', 'https://evil.test',
                   'https://x.claudemcpcontent.com.evil.test', 'https://x.oaiusercontent.com'):
        assert not origin_allowed(origin, allowed), origin
