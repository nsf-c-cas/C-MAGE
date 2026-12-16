"""Browser tests of the upload panel with a mock host bridge (plan §7, §9.3, §12.5, §14.4).

Opt-in: RUN_CMAGE_UI_TESTS=1 uv run --project mcp --extra hosted --group ui pytest -q -m ui mcp/hosted_tests
(once: uv run --project mcp --extra hosted --group ui playwright install chromium). Real host clients are separate.
"""
import hashlib
import json
import os
import re
import pytest
from conftest import make_cfg, png

pytestmark = pytest.mark.ui
if not os.environ.get('RUN_CMAGE_UI_TESTS'):
    pytest.skip('set RUN_CMAGE_UI_TESTS=1 for browser UI tests', allow_module_level=True)
from playwright.sync_api import expect, sync_playwright  # noqa: E402  missing Playwright fails an opt-in run

BASE = 'http://localhost/cmage'
JOB = 'J' * 43
INPUT = 'I' * 43
XSS = '<img src=x onerror="window.pwned=1">'

FAKE_BRIDGE = '''<script>
window.McpApps = { App: class {
  constructor() { window.__app = this; }
  async connect() {}
  async callServerTool(p) { return { structuredContent: JSON.parse(await window.pyTool(JSON.stringify(p))) }; }
  async updateModelContext(p) { window.__context = p; return {}; }
  async sendMessage(p) { return {}; }
  async openLink(p) { window.__opened = (window.__opened || []).concat([p.url]); return {}; }
}};
</script>'''


class Host:
    """Fake MCP server behind the bridge; records every tool call."""
    def __init__(self, preview=None, artifacts=None, final='completed'):
        self.calls, self.polls, self.final = [], 0, final
        self.preview = preview or [dict(structure_id='s000001', CXSMILES=XSS, confidence=0.9, confidence_class='high')]
        self.artifacts = artifacts or {'results.zip': f'{BASE}/results/{JOB}/results.zip',
                                       'preview.png': 'javascript:alert(1)',
                                       'structures.csv': f'https://evil.test/results/{JOB}/structures.csv'}

    def __call__(self, raw):
        call = json.loads(raw)
        name, args = call['name'], call['arguments']
        self.calls.append(name)
        if name == 'create_upload':
            return json.dumps(dict(ok=True, input_id=INPUT, upload_token='T', upload_url=f'{BASE}/uploads/{INPUT}'))
        if name == 'submit_extraction':
            return json.dumps(dict(ok=True, job_id=JOB, status='queued'))
        if name == 'get_job_status':
            self.polls += 1
            status = 'running' if self.polls < 2 else self.final
            return json.dumps(dict(ok=True, job_id=JOB, status=status, stage='decimer', cancel_requested=False,
                                   worker_available=True, error=dict(code='TIMEOUT', message=XSS) if status == 'failed' else None))
        if name == 'get_job_result':
            return json.dumps(dict(ok=True, status='completed', summary=dict(total=1, high=1, low=0, invalid=0),
                                   preview=self.preview, artifacts=self.artifacts, expires_at='2030-01-01T00:00:00+00:00'))
        return json.dumps(dict(ok=False, error=dict(code='X', message='unexpected')))


def page_html(tmp_path):
    from cmage_mcp.hosted.server import build_ui
    html = build_ui(make_cfg(tmp_path))[2]
    start = html.index('<script type="module">', html.index('id="cmage-config"'))
    end = html.index('</script>', start) + len('</script>')
    return html[:start] + FAKE_BRIDGE + html[end:]


@pytest.fixture
def browser():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        yield browser
        browser.close()


def ok_put(route, attempt):
    body = route.request.post_data_buffer or b''
    route.fulfill(status=200, content_type='application/json', body=json.dumps(
        dict(ok=True, input_id=INPUT, size=len(body), media_type='image/png', sha256=hashlib.sha256(body).hexdigest())))


def open_panel(browser, tmp_path, host, put=ok_put, viewport=None):
    """Serves the panel from the public origin (a same-origin PUT, like a host sandbox with CORS allowed)."""
    page = browser.new_page(viewport=viewport or {'width': 800, 'height': 900})
    page.expose_function('pyTool', host)
    html, puts, external = page_html(tmp_path), [], []

    def route(route):
        request = route.request
        if request.url == f'{BASE}/panel':
            return route.fulfill(status=200, content_type='text/html', body=html)
        if request.url == f'{BASE}/uploads/{INPUT}' and request.method == 'PUT':
            puts.append(request.headers.get('authorization'))
            return put(route, len(puts))
        external.append(request.url)
        return route.abort()
    page.route('**/*', route)
    page.goto(f'{BASE}/panel')
    page.puts, page.external = puts, external
    return page


def pick(page, tmp_path, name, data=None):
    path = tmp_path / name
    path.write_bytes(data or png())
    page.set_input_files('#file', str(path))


def test_full_flow_renders_untrusted_text_verbatim(browser, tmp_path):
    host = Host()
    page = open_panel(browser, tmp_path, host)
    pick(page, tmp_path, '<b onmouseover=alert(1)>x<b>.PNG')
    expect(page.locator('#fileinfo')).to_contain_text('<b onmouseover=alert(1)>x<b>.PNG')
    expect(page.locator('#start')).to_be_disabled()  # images need an explicit mode
    page.check('input[value=molecule]')
    page.locator('#start').dblclick()
    expect(page.locator('#summary')).to_contain_text('1 structures', timeout=15000)
    assert host.calls.count('create_upload') == 1 and host.calls.count('submit_extraction') == 1
    assert page.puts == ['Bearer T']
    expect(page.locator('#preview td.smiles')).to_have_text(XSS)
    assert page.evaluate('window.pwned') is None and page.locator('#preview img').count() == 0
    assert page.locator('#links button').all_text_contents() == ['results.zip']  # unsafe URLs dropped
    page.locator('#links button').click()
    assert page.evaluate('window.__opened') == [f'{BASE}/results/{JOB}/results.zip']
    assert JOB in json.dumps(page.evaluate('window.__context'))
    polls = host.polls
    page.wait_for_timeout(4000)
    assert host.polls == polls  # polling stops at a terminal state
    assert page.external == []  # no request besides the upload


def test_failed_job_message_is_text(browser, tmp_path):
    page = open_panel(browser, tmp_path, Host(final='failed'))
    pick(page, tmp_path, 'doc.pdf', b'%PDF-1.4')
    expect(page.locator('#kinds')).to_be_hidden()  # PDF mode is fixed
    page.click('#start')
    expect(page.locator('#jobmsg')).to_have_text(XSS, timeout=15000)
    assert page.evaluate('window.pwned') is None


def test_network_failure_offers_retry_in_same_session(browser, tmp_path):
    host = Host()

    def put(route, attempt):
        if attempt == 1:
            return route.abort()  # e.g. Nginx 413/429 without CORS: the browser sees no status
        return ok_put(route, attempt)
    page = open_panel(browser, tmp_path, host, put=put)
    pick(page, tmp_path, 'fig.jpg')
    page.check('input[value=figure]')
    page.click('#start')
    expect(page.locator('#uploadmsg')).to_contain_text('Retry', timeout=10000)
    page.click('#retry')
    expect(page.locator('#summary')).to_contain_text('1 structures', timeout=15000)
    assert host.calls.count('create_upload') == 1 and len(page.puts) == 2


def test_reopen_with_job_id_never_submits(browser, tmp_path):
    host = Host()
    page = open_panel(browser, tmp_path, host)
    page.evaluate(f'window.__app.ontoolresult({{structuredContent: {{ok: true, job_id: "{JOB}"}}}})')
    expect(page.locator('#summary')).to_contain_text('1 structures', timeout=15000)
    assert 'submit_extraction' not in host.calls and 'create_upload' not in host.calls


def test_keyboard_and_small_screen(browser, tmp_path):
    page = open_panel(browser, tmp_path, Host(), viewport={'width': 360, 'height': 700})
    page.keyboard.press('Tab')
    assert page.evaluate('document.activeElement.id') == 'file'
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
    pick(page, tmp_path, 'm.png')
    page.focus('input[value=figure]')
    page.keyboard.press('Space')
    expect(page.locator('#start')).to_be_enabled()
    for region in ('#fileinfo', '#uploadmsg', '#jobmsg'):
        assert page.get_attribute(region, 'aria-live') == 'polite'
