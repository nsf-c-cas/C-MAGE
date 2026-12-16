"""Anonymous Streamable HTTP MCP server (FastMCP 2.13.0.2) with the shared MCP Apps upload UI.

Errors follow CASCADE: `ok=false` structured content without isError (plan §2.3, §4.1). Tool arguments
are typed Any and checked by the hosted validator so SDK errors never echo input values (§14.3).
"""
import hashlib
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any
os.environ.setdefault('FASTMCP_LOG_LEVEL', 'WARNING')  # before fastmcp configures its logger
import anyio
from fastmcp import FastMCP
from fastmcp.resources import TextResource
from fastmcp.server.middleware import Middleware as ToolMiddleware
from fastmcp.tools.tool import ToolResult
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.types import TextContent
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse
from ..config import JobError
from ..files import encode
from ..results import response_size
from .http import Results, Uploads
from .service import Service
from .settings import Settings
from .store import ArgumentError, Store, response

log = logging.getLogger('cmage.hosted.server')
# The SDK warns with the requested tool name (caller-controlled text) for unknown tools.
logging.getLogger('mcp.server.lowlevel.server').setLevel(logging.ERROR)
HERE = Path(__file__).parent
BUNDLE = HERE / 'ui/ext-apps-2.0.4-app-with-deps.js'
MIME = 'text/html;profile=mcp-app'
CONTRACT = 'tools-1'  # bump when create_upload/submit arguments or results change (§14.5)


def bridge_script(code):
    """Inline the official ext-apps ESM bundle and expose its exports on window.McpApps."""
    start = code.rindex('export{')
    names = []
    for item in code[start + 7:code.index('}', start)].split(','):
        local, _, exported = item.strip().partition(' as ')
        names.append(f'{exported or local}:{local}')
    return (code[:start] + 'window.McpApps={' + ','.join(names) + '};').replace('</script', '<\\/script')


def build_ui(cfg):
    """Versioned resource: any HTML, CSP, base URL or contract change yields a new ui:// URI."""
    template = (HERE / 'ui/upload.html').read_text(encoding='utf-8')
    bundle = BUNDLE.read_text(encoding='utf-8')
    csp = {'connectDomains': [cfg.origin], 'resourceDomains': []}
    version = hashlib.sha256('\0'.join([template, bundle, json.dumps(csp, sort_keys=True), cfg.base_url,
                                        CONTRACT]).encode()).hexdigest()[:16]
    config = json.dumps(dict(version=version, base_url=cfg.base_url, max_bytes=cfg.max_input)).replace('<', '\\u003c')
    html = template.replace('<!--CONFIG-->', '<script type="application/json" id="cmage-config">' + config + '</script>')
    html = html.replace('<!--BRIDGE-->', '<script type="module">' + bridge_script(bundle) + '</script>')
    meta = {'ui': {'csp': csp, 'prefersBorder': True},
            'openai/widgetCSP': {'connect_domains': csp['connectDomains'], 'resource_domains': []},
            'openai/widgetDescription': 'Upload one PDF, PNG or JPEG and track the C-MAGE analysis.'}
    return f'ui://cmage/upload-{version}.html', version, html, meta


class UiResource(TextResource):
    """FastMCP 2.13 rejects the MCP Apps MIME parameter at registration; report it on listing."""
    def to_mcp_resource(self, **overrides):
        return super().to_mcp_resource(**overrides | {'mimeType': MIME})


class CmageMCP(FastMCP):
    """FastMCP 2.13 drops resource-content _meta and the MIME parameter on read; hosts read the CSP there."""
    ui_uri, ui_meta = None, None

    async def _read_resource_mcp(self, uri):
        contents = await super()._read_resource_mcp(uri)
        if str(uri) == self.ui_uri:
            return [ReadResourceContents(content=c.content, mime_type=MIME, meta=self.ui_meta) for c in contents]
        return contents


def tool_result(data, hide=()):
    text = {k: v for k, v in data.items() if k not in hide}
    return ToolResult(content=[TextContent(type='text', text=encode(text).decode('utf-8'))], structured_content=data)


class ArgumentGuard(ToolMiddleware):
    """Unknown tools or argument names never reach SDK validation, whose errors echo values (§14.3)."""
    def __init__(self, parameters):
        self.parameters = parameters

    async def on_call_tool(self, context, call_next):
        name, arguments = context.message.name, context.message.arguments or {}
        if name not in self.parameters or not isinstance(arguments, dict) or not set(arguments) <= self.parameters[name]:
            return tool_result(response(ArgumentError('arguments')))
        try:
            return await call_next(context)
        except Exception as error:
            log.error('tool failure: %s', type(error).__name__)
            return tool_result(response(JobError('SERVICE_UNAVAILABLE', True)))


def create_server(cfg=None, service=None, store=None):
    cfg = cfg or Settings()
    store = store or (service.store if service else Store(cfg))
    uri, version, html, meta = build_ui(cfg)
    service = service or Service(store, ui_version=version)
    service.ui_version = version
    mcp = CmageMCP('C-MAGE', version='0.2.0', mask_error_details=True, instructions=(
        'Extract chemical structures (CXSMILES) from one PDF, figure image or single-molecule image. '
        'Call open_upload_ui so the user can pick and upload a file in the panel; the panel submits the analysis. '
        'Then use get_job_status, get_job_result and list_structures with the job_id. Anonymous research '
        'prototype: anyone who knows a job_id can view or cancel that job; results expire after 24 hours. '
        'Confidence is a model score, not a probability of correctness.'))
    mcp.ui_uri, mcp.ui_meta = uri, meta
    ui_link = {'ui': {'resourceUri': uri}, 'ui/resourceUri': uri, 'openai/outputTemplate': uri}

    async def invoke(function, *args, hide=()):
        try:
            data = await anyio.to_thread.run_sync(function, *args)
            if response_size(data) > cfg.response_bytes:
                raise JobError('RESPONSE_LIMIT')
        except JobError as error:
            data = response(error)
        except Exception as error:
            log.error('tool failure: %s', type(error).__name__)  # never arguments or messages (§13.2)
            data = response(JobError('SERVICE_UNAVAILABLE', True))
        return tool_result(data, hide)

    mcp.add_resource(UiResource(uri=uri, name='C-MAGE upload panel', mime_type='text/html', meta=meta, text=html))

    @mcp.tool(meta=ui_link)
    async def open_upload_ui(job_id: Any = None) -> ToolResult:
        """Show the C-MAGE upload panel. The user picks one PDF, PNG or JPEG (max 25 MiB, PDF max 20 pages) and
        starts the analysis there. Pass an existing job_id (43-character string) to reopen its status/result
        screen without resubmitting. Job listing is not provided."""
        return await invoke(service.open_ui, job_id)

    @mcp.tool(meta={'ui': {'visibility': ['app']}})
    async def create_upload(filename: Any = None, size_bytes: Any = None, media_type: Any = None,
                            ui_version: Any = None) -> ToolResult:
        """UI only: open a short-lived upload session for one file."""
        return await invoke(service.create_upload, filename, size_bytes, media_type, ui_version, hide=('upload_token',))

    @mcp.tool
    async def submit_extraction(input_id: Any = None, input_kind: Any = None, request_id: Any = None) -> ToolResult:
        """Start the analysis of an uploaded input. input_id: 43-character string from the upload panel;
        input_kind: "pdf" for PDFs, "figure" (figure/table image) or "molecule" (single-molecule image) for images;
        request_id: a UUID string; reuse the same values after a lost response. Resubmitting the same input returns
        the existing job_id."""
        return await invoke(service.submit, input_id, input_kind, request_id)

    @mcp.tool
    async def get_job_status(job_id: Any = None) -> ToolResult:
        """Read status (queued, running, cancelling, completed, failed, cancelled, expired), current stage,
        UTC timestamps, safe error code and worker_available. job_id: 43-character string."""
        return await invoke(service.status, job_id)

    @mcp.tool
    async def get_job_result(job_id: Any = None) -> ToolResult:
        """Read totals, up to 10 text previews (structure_id, CXSMILES, confidence, class), download URLs and
        expiry. Failed, cancelled and expired jobs return their status only. job_id: 43-character string."""
        return await invoke(service.result, job_id)

    @mcp.tool
    async def list_structures(job_id: Any = None, confidence_class: Any = 'all', offset: Any = 0,
                              limit: Any = 20) -> ToolResult:
        """Page stored structures. confidence_class: "all", "high", "low" or "invalid"; offset: integer >= 0;
        limit: integer 1-100. Large rows are replaced by a placeholder; the full CXSMILES is in structures.json."""
        return await invoke(service.structures, job_id, confidence_class, offset, limit)

    @mcp.tool
    async def cancel_job(job_id: Any = None) -> ToolResult:
        """Request cancellation of a queued or running job. cancel_accepted means the request was recorded;
        status "cancelling" means termination is still in progress. job_id: 43-character string."""
        return await invoke(service.cancel, job_id)

    mcp.add_middleware(ArgumentGuard(dict(
        open_upload_ui={'job_id'}, create_upload={'filename', 'size_bytes', 'media_type', 'ui_version'},
        submit_extraction={'input_id', 'input_kind', 'request_id'}, get_job_status={'job_id'},
        get_job_result={'job_id'}, list_structures={'job_id', 'confidence_class', 'offset', 'limit'},
        cancel_job={'job_id'})))
    uploads, results = Uploads(store), Results(store)

    @mcp.custom_route('/uploads/{input_id}', methods=['PUT', 'OPTIONS'])
    async def upload_route(request):
        return await uploads(request)

    @mcp.custom_route('/results/{job_id}/{name}', methods=['GET', 'HEAD'])
    async def result_route(request):
        return await results(request)

    @mcp.custom_route('/healthz', methods=['GET'])
    async def health(_):
        return JSONResponse({'ok': True})  # liveness only: never Redis, disk or models (§14.1)

    @mcp.custom_route('/readyz', methods=['GET'])
    async def ready(_):
        def checks():
            import redis
            try:
                redis_ok = bool(redis.Redis.from_url(cfg.broker, socket_timeout=1, socket_connect_timeout=1).ping())
            except Exception:
                redis_ok = False
            return dict(redis=redis_ok, worker=store.worker_available(), disk=store.free() >= cfg.min_free,
                        admission=not store.draining())
        state = await anyio.to_thread.run_sync(checks)
        return JSONResponse(dict(ready=all(state.values()), **state), status_code=200 if all(state.values()) else 503)
    return mcp


class McpOrigins:
    """DNS-rebinding guard for /mcp only; uploads have their own CORS allowlist."""
    def __init__(self, app, allowed):
        self.app, self.allowed = app, allowed

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http' and scope['path'].rstrip('/') == '/mcp':
            values = [v.decode('latin-1') for k, v in scope['headers'] if k.lower() == b'origin']
            if values and (len(values) != 1 or values[0] not in self.allowed):
                return await JSONResponse({'error': 'Invalid Origin'}, status_code=403)(scope, receive, send)
        await self.app(scope, receive, send)


def http_app(mcp, cfg):
    return mcp.http_app(path='/mcp', stateless_http=True, middleware=[
        Middleware(TrustedHostMiddleware, allowed_hosts=list(cfg.mcp_hosts)),
        Middleware(McpOrigins, allowed=set(cfg.mcp_origins))])


def main():
    import uvicorn
    logging.basicConfig(level=logging.WARNING, format='%(levelname)s %(name)s %(message)s')
    if os.getuid() == 0:
        sys.exit('refusing to run as root')
    cfg = Settings()
    uvicorn.run(http_app(create_server(cfg), cfg), host='0.0.0.0', port=8000, proxy_headers=False,
                access_log=False, log_level='warning', timeout_graceful_shutdown=30)


if __name__ == '__main__':
    main()
