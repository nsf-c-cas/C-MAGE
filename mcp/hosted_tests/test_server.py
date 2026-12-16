"""FastMCP contract: metadata, app-only upload tool, structured errors, no input echo (plan §2.3, §4, §14.3, §14.5)."""
import json
import logging
import subprocess
import sys
import pytest
from fastmcp import Client
from conftest import make_cfg
from cmage_mcp.hosted.server import build_ui, create_server

CANARY = 'CANARY-7f3c9e'


@pytest.fixture
def mcp(store, service):
    return create_server(store.cfg, service=service)


async def test_tool_and_resource_metadata(mcp, store):
    async with Client(mcp) as client:
        tools = {t.name: t for t in await client.list_tools()}
        assert set(tools) == {'open_upload_ui', 'create_upload', 'submit_extraction', 'get_job_status',
                              'get_job_result', 'list_structures', 'cancel_job'}
        uri = tools['open_upload_ui'].meta['ui']['resourceUri']
        assert tools['open_upload_ui'].meta['openai/outputTemplate'] == uri == tools['open_upload_ui'].meta['ui/resourceUri']
        assert tools['create_upload'].meta['ui']['visibility'] == ['app']
        resource = (await client.list_resources())[0]
        assert str(resource.uri) == uri and resource.mimeType == 'text/html;profile=mcp-app'
        content = (await client.read_resource(uri))[0]
        assert content.mimeType == 'text/html;profile=mcp-app'
        assert content.meta['ui']['csp']['connectDomains'] == [store.cfg.origin] == ['http://localhost']
        assert 'resourceDomains' in content.meta['ui']['csp'] and not content.meta['ui']['csp']['resourceDomains']
        assert '<script src=' not in content.text and 'window.McpApps' in content.text
        assert 'innerHTML' not in content.text.split('<!--BRIDGE-->')[0]


async def test_upload_token_only_in_structured_content(mcp, service):
    async with Client(mcp) as client:
        result = await client.call_tool('create_upload', dict(filename='a.png', size_bytes=10, media_type='image/png',
                                                              ui_version=service.ui_version))
        assert result.structured_content['upload_token'] and not result.is_error
        assert 'upload_token' not in result.content[0].text
        assert result.structured_content['upload_url'].startswith('http://localhost/cmage/uploads/')


async def test_errors_are_structured_and_never_echo_inputs(mcp, caplog, capfd):
    caplog.set_level(logging.WARNING)  # the deployed log level; INFO/DEBUG are never enabled
    calls = [('get_job_status', dict(job_id=CANARY)), ('get_job_status', dict(job_id=12)),
             ('get_job_status', dict(job_id='A' * 43, extra=CANARY)), (CANARY, {}),
             ('submit_extraction', dict(input_id=CANARY, input_kind='pdf', request_id=CANARY)),
             ('create_upload', dict(filename=CANARY, size_bytes=CANARY, media_type=CANARY, ui_version=CANARY)),
             ('list_structures', dict(job_id='A' * 43, limit='12')), ('cancel_job', {CANARY: CANARY})]
    async with Client(mcp) as client:
        for name, arguments in calls:
            result = await client.call_tool(name, arguments, raise_on_error=False)
            assert not result.is_error and result.structured_content['ok'] is False
            assert result.structured_content['error']['code'] in ('INVALID_ARGUMENT', 'UNSUPPORTED_UI_VERSION')
            assert CANARY not in json.dumps(result.structured_content) and CANARY not in result.content[0].text
    output = capfd.readouterr()
    server_logs = [r.getMessage() for r in caplog.records if r.name != 'client']  # 'client' is the test's own SDK client
    assert not any(CANARY in line for line in server_logs) and CANARY not in output.out and CANARY not in output.err


async def test_unknown_job_is_not_a_call_error(mcp):
    async with Client(mcp) as client:
        result = await client.call_tool('get_job_result', dict(job_id='A' * 43))
        assert result.structured_content['error']['code'] == 'JOB_NOT_FOUND' and not result.is_error


def test_ui_version_tracks_html_csp_and_base_url(tmp_path):
    a = build_ui(make_cfg(tmp_path))
    b = build_ui(make_cfg(tmp_path, base_url='http://127.0.0.1/cmage'))
    assert a[0] != b[0] and a[0] == f'ui://cmage/upload-{a[1]}.html'
    assert b[3]['ui']['csp']['connectDomains'] == ['http://127.0.0.1']


def test_http_health_and_host_origin_guards(client):
    assert client.get('/healthz').json() == {'ok': True}
    ready = client.get('/readyz')
    assert ready.status_code == 503 and ready.json()['redis'] is False  # no Redis here: liveness still OK
    assert client.post('/mcp', json={}, headers={'Origin': 'https://evil.test'}).status_code == 403
    assert client.get('/healthz', headers={'Host': 'evil.test'}).status_code == 400


def test_local_server_never_imports_hosted_dependencies():
    code = ('import sys, cmage_mcp.server, cmage_mcp.session, cmage_mcp.service, cmage_mcp.store; '
            'assert not any(m.split(".")[0] in ("fastmcp", "celery", "redis") or m.startswith("cmage_mcp.hosted") '
            'for m in sys.modules), sorted(m for m in sys.modules if "hosted" in m or "fastmcp" in m)')
    subprocess.run([sys.executable, '-c', code], check=True)
