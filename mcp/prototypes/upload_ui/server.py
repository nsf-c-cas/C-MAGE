"""Throwaway MCP Apps upload prototype for client compatibility tests.

No models, no job queue, no expiry cleanup: it only answers whether a shared MCP Apps UI
can pick a file, PUT its bytes to this server and call a tool afterwards in each client.
"""
import argparse
import hashlib
import hmac
import json
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

HERE = Path(__file__).resolve().parent
ID = re.compile(r'[A-Za-z0-9_-]{43}\Z')
MAX_BYTES = 25 * 1024**2
SESSION_SECONDS = 15 * 60
UI_URI = 'ui://cmage-proto/upload.html'
UI_MIME = 'text/html;profile=mcp-app'
MEDIA = {'application/pdf': ('pdf',), 'image/png': ('figure', 'molecule'), 'image/jpeg': ('figure', 'molecule')}


def bridge_script(bundle_path):
    """Inline the official ext-apps ESM bundle and expose its exports on window.McpApps."""
    code = bundle_path.read_text(encoding='utf-8')
    start = code.rindex('export{')
    names = []
    for item in code[start + 7:code.index('}', start)].split(','):
        local, _, exported = item.strip().partition(' as ')
        names.append(f'{exported or local}:{local}')
    code = code[:start] + 'window.McpApps={' + ','.join(names) + '};'
    return code.replace('</script', '<\\/script')


class Prototype:
    def __init__(self, base_url, data, bundle):
        self.base_url = base_url.rstrip('/')
        origin = urlsplit(self.base_url)
        self.origin = f'{origin.scheme}://{origin.netloc}'
        self.data = data
        data.mkdir(parents=True, exist_ok=True)
        html = (HERE / 'ui.html').read_text(encoding='utf-8')
        self.html = html.replace('<!--BRIDGE-->', '<script type="module">' + bridge_script(bundle) + '</script>')

    # --- storage -----------------------------------------------------------
    def meta_path(self, input_id):
        if not isinstance(input_id, str) or not ID.fullmatch(input_id):
            raise ValueError('INVALID_INPUT_ID')
        return self.data / input_id / 'meta.json'

    def load(self, input_id):
        path = self.meta_path(input_id)
        if not path.is_file():
            raise ValueError('UPLOAD_NOT_FOUND')
        return json.loads(path.read_text())

    def save(self, meta):
        path = self.meta_path(meta['input_id'])
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(meta, indent=1))
        tmp.replace(path)

    # --- tools -------------------------------------------------------------
    def create_upload(self, filename, size_bytes, media_type):
        if not isinstance(filename, str) or not 1 <= len(filename) <= 255:
            raise ValueError('INVALID_FILENAME')
        if type(size_bytes) is not int or not 1 <= size_bytes <= MAX_BYTES:
            raise ValueError('INVALID_SIZE')
        if media_type not in MEDIA:
            raise ValueError('UNSUPPORTED_MEDIA_TYPE')
        input_id, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        (self.data / input_id).mkdir()
        self.save(dict(input_id=input_id, filename=filename, size_bytes=size_bytes, media_type=media_type,
                       token_sha256=hashlib.sha256(token.encode()).hexdigest(), status='created',
                       expires_at=time.time() + SESSION_SECONDS))
        return dict(ok=True, input_id=input_id, upload_token=token,
                    upload_url=f'{self.base_url}/uploads/{input_id}', expires_in_seconds=SESSION_SECONDS)

    def submit_test_upload(self, input_id, input_kind):
        meta = self.load(input_id)
        if meta['status'] != 'ready':
            raise ValueError('UPLOAD_NOT_READY')
        if input_kind not in MEDIA[meta['media_type']]:
            raise ValueError('INPUT_KIND_MISMATCH')
        if meta.get('input_kind') not in (None, input_kind):
            raise ValueError('INPUT_KIND_CONFLICT')
        meta.setdefault('job_id', 'mock-' + secrets.token_urlsafe(8))
        meta['input_kind'] = input_kind
        self.save(meta)
        with open(self.data / input_id / 'input', 'rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        return dict(ok=True, job_id=meta['job_id'], input_id=input_id, input_kind=input_kind,
                    stored_size=meta['received_bytes'], stored_sha256=digest,
                    upload_origin_seen=meta.get('origin'), download_url=f'{self.base_url}/downloads/{input_id}',
                    note='Mock submission only; no extraction runs in this prototype.')

    # --- HTTP --------------------------------------------------------------
    def cors(self, request):
        origin = request.headers.get('origin')
        headers = {'Vary': 'Origin', 'Access-Control-Allow-Methods': 'PUT, OPTIONS',
                   'Access-Control-Allow-Headers': 'Authorization, Content-Type', 'Access-Control-Max-Age': '600'}
        # shortcut: reflects any Origin (sandboxed hosts may send "null"); the bearer token is the authority.
        if origin:
            headers['Access-Control-Allow-Origin'] = origin
        return headers

    async def upload(self, request):
        headers = self.cors(request)
        if request.method == 'OPTIONS':
            return Response(status_code=204, headers=headers)
        try:
            meta = self.load(request.path_params['input_id'])
        except ValueError as error:
            return JSONResponse({'ok': False, 'error': str(error)}, 404, headers=headers)
        auth = request.headers.get('authorization', '')
        token = auth[7:] if auth.startswith('Bearer ') else ''
        if not hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), meta['token_sha256']):
            return JSONResponse({'ok': False, 'error': 'INVALID_TOKEN'}, 401, headers=headers)
        if meta['status'] != 'created' or time.time() > meta['expires_at']:
            return JSONResponse({'ok': False, 'error': 'UPLOAD_CLOSED'}, 409, headers=headers)
        meta['status'] = 'receiving'
        self.save(meta)
        target = self.data / meta['input_id'] / 'input'
        digest, received = hashlib.sha256(), 0
        with open(target.with_suffix('.part'), 'wb') as stream:
            async for chunk in request.stream():
                received += len(chunk)
                if received > meta['size_bytes']:
                    break
                digest.update(chunk)
                stream.write(chunk)
        if received != meta['size_bytes']:
            target.with_suffix('.part').unlink()
            meta['status'] = 'created'
            self.save(meta)
            return JSONResponse({'ok': False, 'error': 'SIZE_MISMATCH', 'received': received}, 400, headers=headers)
        target.with_suffix('.part').replace(target)
        meta.update(status='ready', received_bytes=received, sha256=digest.hexdigest(),
                    origin=request.headers.get('origin'), user_agent=request.headers.get('user-agent', '')[:200])
        self.save(meta)
        return JSONResponse({'ok': True, 'input_id': meta['input_id'], 'size': received,
                             'sha256': meta['sha256'], 'origin_seen': meta['origin']}, headers=headers)

    async def download(self, request):
        try:
            meta = self.load(request.path_params['input_id'])
        except ValueError:
            return Response(status_code=404)
        if meta['status'] != 'ready':
            return Response(status_code=404)
        return FileResponse(self.data / meta['input_id'] / 'input', media_type=meta['media_type'],
                            filename='roundtrip-' + re.sub(r'[^A-Za-z0-9._-]', '_', meta['filename']),
                            headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


def tool(name, description, properties, meta=None):
    return types.Tool.model_validate(dict(name=name, description=description, _meta=meta, inputSchema=dict(
        type='object', properties=properties, required=list(properties), additionalProperties=False)))


def create_server(proto):
    server = Server('C-MAGE upload prototype', version='0.0.1')
    tools = [
        tool('open_upload_ui', 'Open the C-MAGE file upload panel (prototype). Use the panel to pick one PDF/PNG/JPEG.',
             {}, {'ui': {'resourceUri': UI_URI}, 'ui/resourceUri': UI_URI, 'openai/outputTemplate': UI_URI}),
        tool('create_upload', 'UI-only: open an upload session for one file.',
             dict(filename={'type': 'string', 'maxLength': 255}, size_bytes={'type': 'integer', 'minimum': 1},
                  media_type={'type': 'string', 'enum': list(MEDIA)}), {'ui': {'visibility': ['app']}}),
        tool('submit_test_upload', 'Mock-submit an uploaded input and report the stored size/SHA-256. No extraction runs.',
             dict(input_id={'type': 'string', 'maxLength': 43},
                  input_kind={'type': 'string', 'enum': ['pdf', 'figure', 'molecule']})),
    ]
    resource_meta = {'ui': {'csp': {'connectDomains': [proto.origin], 'resourceDomains': []}, 'prefersBorder': True},
                     'openai/widgetCSP': {'connect_domains': [proto.origin], 'resource_domains': []},
                     'openai/widgetDescription': 'Upload one file to the C-MAGE prototype.'}

    @server.list_tools()
    async def list_tools():
        return tools

    @server.list_resources()
    async def list_resources():
        return [types.Resource.model_validate(dict(uri=UI_URI, name='C-MAGE upload panel', mimeType=UI_MIME,
                                                   _meta=resource_meta))]

    @server.read_resource()
    async def read_resource(uri):
        if str(uri) != UI_URI:
            raise ValueError('Unknown resource')
        return [ReadResourceContents(content=proto.html, mime_type=UI_MIME, meta=resource_meta)]

    @server.call_tool()
    async def call_tool(name, arguments):
        try:
            if name == 'open_upload_ui':
                result = dict(ok=True, message='Upload panel opened. Pick a file in the panel.')
            else:
                result = getattr(proto, name)(**arguments)
        except (ValueError, TypeError, KeyError) as error:
            result = dict(ok=False, error=str(error))
        # The upload token is for the UI only; keep it out of the text the model reads.
        text = {k: v for k, v in result.items() if k != 'upload_token'}
        return types.CallToolResult(content=[types.TextContent(type='text', text=json.dumps(text))],
                                    structuredContent=result, isError=not result['ok'])
    return server


def build_app(proto):
    manager = StreamableHTTPSessionManager(app=create_server(proto), stateless=True)
    routes = Starlette(routes=[Route('/uploads/{input_id}', proto.upload, methods=['PUT', 'OPTIONS']),
                               Route('/downloads/{input_id}', proto.download, methods=['GET', 'HEAD'])])

    async def app(scope, receive, send):
        if scope['type'] == 'lifespan':
            async with manager.run():
                while (message := await receive())['type'] != 'lifespan.shutdown':
                    if message['type'] == 'lifespan.startup':
                        await send({'type': 'lifespan.startup.complete'})
                await send({'type': 'lifespan.shutdown.complete'})
        elif scope['type'] == 'http' and scope['path'] in ('/mcp', '/mcp/'):
            await manager.handle_request(scope, receive, send)
        else:
            await routes(scope, receive, send)
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--public-base-url', required=True, help='e.g. https://abcd.ngrok-free.app (no path)')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--data', type=Path, default=HERE / 'data')
    parser.add_argument('--bundle', type=Path, default=HERE / 'vendor/package/dist/src/app-with-deps.js')
    args = parser.parse_args()
    proto = Prototype(args.public_base_url, args.data, args.bundle)
    uvicorn.run(build_app(proto), host='127.0.0.1', port=args.port, log_level='info', proxy_headers=True)


if __name__ == '__main__':
    main()
