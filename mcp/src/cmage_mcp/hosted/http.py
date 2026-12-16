"""Container HTTP paths besides /mcp (plan §6.2). No path, id, token or file name is ever logged."""
import asyncio
import hashlib
import json
import logging
import os
import resource
import sys
import time
from urllib.parse import urlsplit
import anyio
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response, StreamingResponse
from ..config import JobError
from .store import EXTENSIONS, ID, PUBLIC, epoch, remove, response

log = logging.getLogger('cmage.hosted.http')
STATUS = {'UPLOAD_NOT_FOUND': 404, 'UPLOAD_TOKEN_INVALID': 401, 'UPLOAD_EXPIRED': 410, 'UPLOAD_IN_PROGRESS': 409,
          'CONTENT_CONFLICT': 409, 'SIZE_MISMATCH': 400, 'FILE_TOO_LARGE': 413, 'BUSY': 503, 'DISK_FULL': 507,
          'VALIDATION_TIMEOUT': 422, 'SERVICE_UNAVAILABLE': 503}
TYPES = {'.json': 'application/json', '.csv': 'text/csv; charset=utf-8', '.zip': 'application/zip',
         '.png': 'image/png', '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}
CHUNK = 65536
VALIDATION = {'FORMAT_MISMATCH', 'ENCRYPTED_PDF', 'PAGE_LIMIT', 'PIXEL_LIMIT', 'MULTIFRAME_IMAGE', 'IMAGE_MODE',
              'INVALID_FILE', 'VALIDATION_TIMEOUT'}


def origin_allowed(origin, allowed):
    if not origin:
        return False
    if origin in allowed:
        return True
    parts = urlsplit(origin)
    for pattern in allowed:
        # 'https://*.example.com' matches exactly one or more subdomain labels over https only.
        if pattern.startswith('https://*.') and parts.scheme == 'https' and not parts.path and \
                parts.hostname and parts.hostname.endswith('.' + pattern[10:]) and not parts.port:
            return True
    return False


class Uploads:
    def __init__(self, store):
        self.store, self.cfg = store, store.cfg
        self.active = set()                      # same-process duplicate PUT detection
        self.validation = asyncio.Semaphore(1)   # one bounded decoder at a time (§12.1)

    def cors(self, request):
        origin = request.headers.get('origin')
        headers = {'Vary': 'Origin'}
        if origin_allowed(origin, self.cfg.upload_origins):
            headers.update({'Access-Control-Allow-Origin': origin, 'Access-Control-Allow-Methods': 'PUT, OPTIONS',
                            'Access-Control-Allow-Headers': 'Authorization, Content-Type',
                            'Access-Control-Max-Age': '600'})
        elif origin:
            log.warning('upload origin not allowed: %s', urlsplit(origin).hostname or 'opaque')
        return headers

    def error(self, error, headers):
        body = response(error)
        code = body['error']['code']
        return JSONResponse(body, STATUS.get(code, 422 if code in VALIDATION else 400), headers=headers)

    async def __call__(self, request):
        headers = self.cors(request) | {'Cache-Control': 'no-store'}
        input_id = request.path_params['input_id']
        if request.method == 'OPTIONS':
            return Response(status_code=204 if 'Access-Control-Allow-Origin' in headers else 403, headers=headers)
        if not ID.fullmatch(input_id):
            return self.error(JobError('UPLOAD_NOT_FOUND'), headers)  # no lock, record or directory for bad ids
        auth = request.headers.get('authorization', '')
        token = auth[7:] if auth.startswith('Bearer ') else ''
        try:
            mode, meta = await anyio.to_thread.run_sync(self.store.begin_put, input_id, token)
            expected = meta['size'] if mode == 'verify' else meta['declared_size']
            length = request.headers.get('content-length')
            if length is not None and (not length.isdigit() or int(length) != expected):
                raise JobError('CONTENT_CONFLICT' if mode == 'verify' else 'SIZE_MISMATCH', mode != 'verify')
            if mode == 'verify':
                return await self.verify(request, meta, headers)
            if input_id in self.active:
                raise JobError('UPLOAD_IN_PROGRESS', True)
            self.active.add(input_id)
            try:
                return await self.receive(request, meta, headers)
            finally:
                self.active.discard(input_id)
        except JobError as error:
            return self.error(error, headers)
        except ClientDisconnect:
            return Response(status_code=400, headers=headers)
        except Exception as error:
            log.error('upload failed: %s', type(error).__name__)
            return self.error(JobError('SERVICE_UNAVAILABLE', True), headers)

    async def chunks(self, request, deadline):
        stream = request.stream().__aiter__()
        while True:
            remaining = min(self.cfg.stall_timeout, deadline - time.time())
            if remaining <= 0:
                raise JobError('UPLOAD_EXPIRED')
            try:
                with anyio.fail_after(remaining):
                    chunk = await stream.__anext__()
            except StopAsyncIteration:
                return
            except TimeoutError:
                raise JobError('UPLOAD_EXPIRED') from None
            if chunk:
                yield chunk

    async def verify(self, request, meta, headers):
        """Identical bytes to a completed input return the same result; different bytes conflict."""
        digest, size = hashlib.sha256(), 0
        async for chunk in self.chunks(request, time.time() + self.cfg.upload_ttl):
            size += len(chunk)
            if size > meta['size']:
                raise JobError('CONTENT_CONFLICT')
            digest.update(chunk)
        if size != meta['size'] or digest.hexdigest() != meta['sha256']:
            raise JobError('CONTENT_CONFLICT')
        return JSONResponse(dict(ok=True, input_id=meta['input_id'], size=size, media_type=meta['media_type'],
                                 sha256=meta['sha256']), headers=headers)

    async def receive(self, request, meta, headers):
        input_id, size = meta['input_id'], meta['declared_size']
        directory = self.store.upload_dir(input_id)
        with self.store.lock('receive', input_id, blocking=False) as writer:
            if writer is None:
                raise JobError('UPLOAD_IN_PROGRESS', True)  # another process still owns this session's bytes
            for path in directory.iterdir():
                if path.name != 'upload.json':
                    remove(path)  # the previous writer has ended; restart from a clean file
            part = directory / 'input.part'
            digest, received, last = hashlib.sha256(), 0, time.monotonic()
            try:
                fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                with os.fdopen(fd, 'wb') as output:
                    async for chunk in self.chunks(request, epoch(meta['deadline'])):
                        received += len(chunk)
                        if received > size:
                            raise JobError('SIZE_MISMATCH', True)
                        digest.update(chunk)
                        output.write(chunk)  # shortcut: buffered local-disk writes on the event loop; move to a thread if disks are slow
                        if time.monotonic() - last > 5:
                            last = time.monotonic()
                            await anyio.to_thread.run_sync(self.store.progress, input_id)
                    output.flush()
                    os.fsync(output.fileno())
                if received != size:
                    raise JobError('SIZE_MISMATCH', True)
                name = 'input' + EXTENSIONS[meta['declared_media_type']]
                os.rename(part, directory / name)
            except OSError as error:
                part.unlink(missing_ok=True)
                if error.errno in (28, 122):  # ENOSPC, EDQUOT
                    raise JobError('DISK_FULL', True) from None
                raise
            except BaseException:
                part.unlink(missing_ok=True)  # the session stays receiving; retry the same file
                raise
            result = await self.inspect(directory / name, meta['declared_media_type'])
            if not result['ok']:
                await anyio.to_thread.run_sync(self.store.reject, input_id, result['code'], result.get('mode'))
                error = JobError(result['code'])
                error.mode = result.get('mode')
                raise error
            ready = await anyio.to_thread.run_sync(self.store.mark_ready, input_id, name, received,
                                                   digest.hexdigest(), result['media_type'])
        return JSONResponse(dict(ok=True, input_id=input_id, size=received, media_type=ready['media_type'],
                                 sha256=ready['sha256']), headers=headers)

    async def inspect(self, path, declared):
        cfg = self.cfg

        def limits():
            for limit, value in ((resource.RLIMIT_AS, cfg.validation_memory), (resource.RLIMIT_CORE, 0),
                                 (resource.RLIMIT_CPU, int(cfg.validation_timeout) + 1)):
                try:
                    resource.setrlimit(limit, (value, value))
                except (ValueError, OSError):
                    pass  # shortcut: macOS rejects RLIMIT_AS; Linux containers enforce it
        async with self.validation:
            process = await asyncio.create_subprocess_exec(
                sys.executable, '-m', 'cmage_mcp.hosted.inspect', str(path), declared, str(cfg.max_pdf_pixels),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                preexec_fn=limits, start_new_session=True)
            try:
                output, _ = await asyncio.wait_for(process.communicate(), cfg.validation_timeout)
            except asyncio.TimeoutError:
                os.killpg(process.pid, 9)
                await process.wait()
                return dict(ok=False, code='VALIDATION_TIMEOUT')
        try:
            result = json.loads(output.decode().strip().splitlines()[-1])
            if result.get('ok') and result.get('media_type') == declared:
                return result
            if not result.get('ok') and result.get('code') in VALIDATION:
                return {k: result[k] for k in ('ok', 'code', 'mode') if k in result}
        except (ValueError, IndexError):
            pass
        return dict(ok=False, code='INVALID_FILE')  # killed by a limit or unparseable output


class Results:
    """GET/HEAD /results/<job_id>/<file>: expiry and commit checked on every request (§12.4, §13.3)."""
    def __init__(self, store):
        self.store, self.cfg = store, store.cfg
        self.slots = 0

    def open(self, job_id, name):
        with self.store.lock('state', job_id):
            record = self.store.load(job_id)
            if record['status'] != 'completed' or self.store.expired(record) or not self.store.publication(record):
                raise JobError('JOB_NOT_FOUND')
            if name not in self.store.manifest(record)['files']:
                raise JobError('JOB_NOT_FOUND')
            directory = os.open(self.store.job_dir(job_id) / 'public', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
            finally:
                os.close(directory)
        return fd, os.fstat(fd).st_size  # the open descriptor survives later cleanup; no lock is held while sending

    async def __call__(self, request):
        job_id, name = request.path_params['job_id'], request.path_params['name']
        headers = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}
        if not ID.fullmatch(job_id) or name not in PUBLIC:
            return Response(status_code=404, headers=headers)
        if self.slots >= self.cfg.download_slots:
            return Response(status_code=429, headers=headers | {'Retry-After': '10'})
        self.slots += 1
        fd = None
        try:
            fd, size = await anyio.to_thread.run_sync(self.open, job_id, name)
        except (JobError, OSError):
            self.slots -= 1
            return Response(status_code=404, headers=headers)
        media = TYPES[os.path.splitext(name)[1]]
        # Viewable types render in a host browser tab (ChatGPT desktop openLink) instead of a blank tab.
        # CSV stays attachment: Chromium downloads text/csv even when inline.
        disposition = 'inline' if name.endswith(('.json', '.png')) else 'attachment'
        headers.update({'Content-Length': str(size), 'Content-Disposition': f'{disposition}; filename="{name}"'})
        if request.method == 'HEAD':
            os.close(fd)
            self.slots -= 1
            return Response(status_code=200, headers=headers, media_type=media)
        return FileStream(fd, self, size, media, headers)


class FileStream(StreamingResponse):
    """Fixed-size chunks with a total deadline; the descriptor and slot are returned on every exit."""
    def __init__(self, fd, owner, size, media, headers):
        self.fd, self.owner = fd, owner
        deadline = time.monotonic() + owner.cfg.download_seconds

        async def body():
            sent = 0
            while sent < size and time.monotonic() < deadline:
                chunk = await anyio.to_thread.run_sync(os.read, fd, CHUNK)
                if not chunk:
                    break
                sent += len(chunk)
                yield chunk
        super().__init__(body(), status_code=200, headers=headers, media_type=media)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            os.close(self.fd)
            self.owner.slots -= 1
