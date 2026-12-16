"""Authoritative hosted records (plan §6, §12.2, §13.1). Redis only ever carries a job_id.

Layout under JOBS_DIR:
  .locks/<kind>-<stripe>   stable striped lock files (bounded count, never deleted)
  uploads/<input_id>/      upload.json + received bytes until claimed
  claims/<input_id>.json   7-day input→job binding (no file names, no science data)
  <job_id>/                job.json, commit.json, input/, work/, logs/, staging/, public/
Lock order: admission → input → state. Never hold two locks of the same kind.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
import uuid
from ..config import JobError
from ..execution import directory_bytes

ID = re.compile(r'[A-Za-z0-9_-]{43}')
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
SCHEMA = 1
READABLE_SCHEMAS = (1,)     # add the previous version here whenever SCHEMA changes (§15.4)
STRIPES = 256
ACTIVE = ('queued', 'running', 'cancelling')
TERMINAL = ('completed', 'failed', 'cancelled', 'expired')
EXTENSIONS = {'application/pdf': '.pdf', 'image/png': '.png', 'image/jpeg': '.jpg'}
KINDS = {'application/pdf': ('pdf',), 'image/png': ('figure', 'molecule'), 'image/jpeg': ('figure', 'molecule')}
PUBLIC = ('structures.json', 'structures.csv', 'results.zip', 'preview.png',
          'Completed_HighConfidence_CMAGE.xlsx', 'Completed_LowConfidence_CMAGE.xlsx')
LOCK_WAIT = 10
log = logging.getLogger('cmage.hosted')

MESSAGES = {
    'INVALID_ARGUMENT': 'An argument has the wrong type or format.',
    'UNSUPPORTED_UI_VERSION': 'This upload panel is out of date. Refresh or reconnect the connector.',
    'UNSUPPORTED_MEDIA_TYPE': 'Choose a PDF, PNG or JPEG file.',
    'FILE_TOO_LARGE': 'The file exceeds the 25 MiB limit.',
    'ADMISSION_BUSY': 'Too many uploads are in progress. Retry in a few minutes.',
    'QUEUE_FULL': 'The analysis queue is full. Retry later; the uploaded file is kept for one hour.',
    'STORE_FULL': 'Server storage is temporarily full. Retry later.',
    'DISK_FULL': 'Server disk space is low. Retry later.',
    'SERVICE_UNAVAILABLE': 'The analysis service is temporarily unavailable. Retry later.',
    'SERVICE_DRAINING': 'The service is being updated. Retry in a few minutes.',
    'BUSY': 'The server is busy. Retry the same request.',
    'UPLOAD_NOT_FOUND': 'Upload not found. Start a new upload.',
    'UPLOAD_EXPIRED': 'The upload session expired. Start a new upload.',
    'UPLOAD_TOKEN_INVALID': 'The upload token is not valid for this upload.',
    'UPLOAD_IN_PROGRESS': 'This file is already being uploaded. Wait for it to finish.',
    'UPLOAD_INCOMPLETE': 'The upload has not finished. Finish uploading before starting the analysis.',
    'UPLOAD_REJECTED': 'This file was rejected. Upload a different file.',
    'SIZE_MISMATCH': 'The received size differs from the selected file. Retry the upload.',
    'CONTENT_CONFLICT': 'Different bytes were sent to a completed upload. Start a new upload.',
    'FORMAT_MISMATCH': 'The file contents do not match its type. Upload a real PDF, PNG or JPEG.',
    'ENCRYPTED_PDF': 'Encrypted PDFs are not supported.',
    'PAGE_LIMIT': 'The PDF must have 1 to 20 pages.',
    'PIXEL_LIMIT': 'The image or PDF pages are too large.',
    'MULTIFRAME_IMAGE': 'Animated or multi-frame images are not supported.',
    'IMAGE_MODE': 'Unsupported image mode. Re-save as an RGB PNG or JPEG.',
    'INVALID_FILE': 'The file could not be read. Check that it is not damaged.',
    'VALIDATION_TIMEOUT': 'Checking the file took too long. Try a smaller file.',
    'INPUT_NOT_FOUND': 'Input not found or expired. Upload the file again.',
    'INPUT_EXPIRED': 'The uploaded file expired before analysis. Upload it again.',
    'INPUT_KIND_MISMATCH': 'PDFs use mode pdf; images use figure or molecule.',
    'INPUT_KIND_CONFLICT': 'This input was already submitted with another mode. Upload it again for a different mode.',
    'INPUT_LOST': 'The uploaded input was lost before analysis. Upload it again.',
    'JOB_NOT_FOUND': 'Job not found.',
    'RECORD_CORRUPT': 'This job record is damaged and needs operator attention.',
    'QUEUE_TIMEOUT': 'The job waited too long in the queue and was not run.',
    'TIMEOUT': 'The analysis exceeded the time limit.',
    'RESOURCE_LIMIT': 'The analysis exceeded the memory limit. A new upload is needed to retry.',
    'JOB_BUDGET': 'The analysis exceeded its storage limit.',
    'WORKER_LOST': 'The analysis process ended unexpectedly; it is not rerun automatically. Upload again to retry.',
    'STAGE_FAILED': 'A processing stage failed.',
    'EXTRACTION_FAILED': 'The analysis failed.',
    'PUBLICATION_FAILED': 'Results could not be verified and were not published.',
    'INPUT_CHANGED': 'The stored input changed before analysis.',
    'CANCELLED': 'The job was cancelled.',
    'ARTIFACT_MISSING': 'Stored results are missing or damaged.',
    'INVALID_PAGINATION': 'offset must be >= 0 and limit between 1 and 100.',
    'CORRUPT_RESULT': 'Stored results are damaged.',
    'RESPONSE_LIMIT': 'The response would be too large; use a smaller limit.',
}


class ArgumentError(JobError):
    def __init__(self, field):
        super().__init__('INVALID_ARGUMENT')
        self.field = field


def response(error):
    """ok=false structured error without input values (plan §2.3, §14.3)."""
    code = error.code if isinstance(error, JobError) else 'SERVICE_UNAVAILABLE'
    retryable = error.retryable if isinstance(error, JobError) else True
    result = dict(ok=False, error=dict(code=code, message=MESSAGES.get(code, MESSAGES['EXTRACTION_FAILED']),
                                       retryable=retryable))
    if isinstance(error, ArgumentError):
        result['error']['field'] = error.field
    for key in ('job_id', 'mode', 'retry_after_seconds'):
        if getattr(error, key, None) is not None:
            result['error'][key] = getattr(error, key)
    return result


def fail(code, retryable=False, **extra):
    error = JobError(code, retryable)
    for key, value in extra.items():
        setattr(error, key, value)
    return error


def now():
    return datetime.now(timezone.utc).isoformat()


def epoch(text):
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise ValueError('timezone required')
    return value.timestamp()


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def require_id(value, field='job_id'):
    if type(value) is not str or not ID.fullmatch(value):
        raise ArgumentError(field)
    return value


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic(path, value):
    try:
        fd, name = tempfile.mkstemp(prefix='.tmp-', dir=path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(value, stream, allow_nan=False, sort_keys=True, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
            fsync_dir(path.parent)
        finally:
            if os.path.exists(name):
                os.unlink(name)
    except OSError as error:
        if error.errno in (errno.ENOSPC, errno.EDQUOT):
            raise JobError('DISK_FULL', True) from None
        raise


def read(path, limit=1024**2):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError:
        raise JobError('RECORD_CORRUPT') from None
    with os.fdopen(fd, 'rb') as stream:
        data = stream.read(limit + 1)
    try:
        if len(data) > limit:
            raise ValueError('too large')
        value = json.loads(data)
        if not isinstance(value, dict) or value.get('schema_version') not in READABLE_SCHEMAS:
            raise ValueError('schema')
        return value
    except ValueError:
        raise JobError('RECORD_CORRUPT') from None


def digest(path):
    with open(path, 'rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def remove(path):
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


class Store:
    def __init__(self, cfg):
        self.cfg, self.root = cfg, cfg.jobs
        if not self.root.is_dir() or self.root.is_symlink():
            raise RuntimeError('JOBS_DIR must be an existing directory')
        for name in ('.locks', 'uploads', 'claims'):
            path = self.root / name
            if path.is_symlink():
                raise RuntimeError('Unsafe storage layout')
            path.mkdir(exist_ok=True, mode=0o700)
        probe = self.root / ('.write-check-' + uuid.uuid4().hex)
        probe.write_bytes(b'')  # fails fast without write permission (plan §3)
        probe.unlink()

    # -- locks ---------------------------------------------------------------
    @contextmanager
    def lock(self, kind, key=None, blocking=True, wait=LOCK_WAIT):
        if kind in ('admission', 'worker'):
            name = kind
        else:
            if kind not in ('input', 'state', 'execution', 'dispatch', 'receive'):
                raise ValueError('lock kind')
            name = '%s-%d' % (kind, hashlib.sha256(key.encode()).digest()[0] % STRIPES)
        fd = os.open(self.root / '.locks' / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        acquired = False
        try:
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if not blocking:
                        break
                    if time.monotonic() >= deadline:
                        raise JobError('BUSY', True) from None
                    time.sleep(0.02)
            yield fd if acquired else None
        finally:
            if acquired:
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    # -- service state -------------------------------------------------------
    def draining(self):
        return (self.root / '.drain').exists()

    def worker_info(self):
        try:
            return read(self.root / '.worker.json')
        except JobError:
            return None

    def worker_available(self):
        info = self.worker_info()
        return bool(info and info.get('ready') and not info.get('stopping')
                    and time.time() - info['heartbeat'] <= self.cfg.heartbeat_stale)

    def free(self):
        return shutil.disk_usage(self.root).free

    # -- uploads -------------------------------------------------------------
    def upload_dir(self, input_id):
        return self.root / 'uploads' / require_id(input_id, 'input_id')

    def load_upload(self, input_id):
        return read(self.upload_dir(input_id) / 'upload.json')

    def save_upload(self, meta):
        atomic(self.upload_dir(meta['input_id']) / 'upload.json', meta)

    def uploads(self):
        result = []
        for entry in (self.root / 'uploads').iterdir():
            if ID.fullmatch(entry.name):
                try:
                    meta = read(entry / 'upload.json')
                except JobError:
                    meta = dict(input_id=entry.name, status='corrupt')
                result.append(meta or dict(input_id=entry.name, status='orphan'))
        return result

    def check_token(self, meta, token):
        expected = meta.get('token_sha256') or ''
        return hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), expected)

    def create_upload(self, filename, size, media_type):
        with self.lock('admission'):
            if self.draining():
                raise JobError('SERVICE_DRAINING', True)
            uploads = self.uploads()
            incomplete = sum(u['status'] in ('created', 'receiving') for u in uploads)
            if incomplete >= self.cfg.max_incomplete or len(uploads) >= self.cfg.max_live_uploads:
                log.warning('upload admission rejected: ADMISSION_BUSY')
                raise fail('ADMISSION_BUSY', True, retry_after_seconds=int(self.cfg.create_ttl))
            if self.record_count() >= self.cfg.max_records:
                raise JobError('STORE_FULL', True)
            if self.reserved() + size > self.cfg.store_budget:
                raise JobError('STORE_FULL', True)
            if self.free() < self.cfg.min_free + size:
                raise JobError('DISK_FULL', True)
            input_id, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            created = time.time()
            directory = self.upload_dir(input_id)
            directory.mkdir(mode=0o700)
            self.save_upload(dict(schema_version=SCHEMA, input_id=input_id, status='created', filename=filename,
                                  declared_size=size, declared_media_type=media_type,
                                  token_sha256=hashlib.sha256(token.encode()).hexdigest(),
                                  created_at=stamp(created), deadline=stamp(created + self.cfg.create_ttl)))
        return dict(ok=True, input_id=input_id, upload_token=token,
                    upload_url=f'{self.cfg.base_url}/uploads/{input_id}',
                    expires_at=stamp(created + self.cfg.create_ttl), max_bytes=self.cfg.max_input)

    def begin_put(self, input_id, token):
        """Authorize a PUT; returns ('receive'|'verify', meta). Caller holds no lock afterwards."""
        with self.lock('input', input_id):
            meta = self.load_upload(input_id)
            if meta is None or meta['status'] in ('corrupt', 'orphan'):
                raise JobError('UPLOAD_NOT_FOUND')
            if not self.check_token(meta, token):
                raise JobError('UPLOAD_TOKEN_INVALID')
            status = meta['status']
            if status in ('ready', 'claiming', 'claimed'):
                return 'verify', meta
            if status == 'rejected':
                raise fail(meta.get('error') or 'UPLOAD_REJECTED', mode=meta.get('mode'))
            if time.time() >= epoch(meta['deadline']):
                raise JobError('UPLOAD_EXPIRED')
            if status == 'created':
                started = time.time()
                meta.update(status='receiving', put_started_at=stamp(started),
                            deadline=stamp(started + self.cfg.upload_ttl))
            meta['progress_at'] = now()
            self.save_upload(meta)
            return 'receive', meta

    def progress(self, input_id):
        with self.lock('input', input_id):
            meta = self.load_upload(input_id)
            if meta and meta['status'] == 'receiving':
                meta['progress_at'] = now()
                self.save_upload(meta)

    def reject(self, input_id, code, mode=None):
        with self.lock('input', input_id):
            meta = self.load_upload(input_id)
            if meta and meta['status'] == 'receiving':
                for path in self.upload_dir(input_id).iterdir():
                    if path.name != 'upload.json':
                        remove(path)
                meta.update(status='rejected', error=code, mode=mode, rejected_at=now())
                self.save_upload(meta)

    def mark_ready(self, input_id, name, size, sha256, media_type):
        with self.lock('input', input_id):
            meta = self.load_upload(input_id)
            if meta is None or meta['status'] != 'receiving':
                raise JobError('UPLOAD_EXPIRED')
            meta.update(status='ready', stored_name=name, size=size, sha256=sha256, media_type=media_type,
                        ready_at=now())
            self.save_upload(meta)
            return meta

    # -- submission ----------------------------------------------------------
    def load_claim(self, input_id):
        return read(self.root / 'claims' / (require_id(input_id, 'input_id') + '.json'))

    def _existing(self, meta, input_id, input_kind):
        """① capability, state and mode; ② an existing reservation wins before any admission check."""
        if meta is None:
            claim = self.load_claim(input_id)
            if claim is None:
                raise JobError('INPUT_NOT_FOUND')
            if claim['input_kind'] != input_kind:
                raise JobError('INPUT_KIND_CONFLICT')
            return claim['job_id']
        status = meta['status']
        if status in ('claiming', 'claimed'):
            if meta['input_kind'] != input_kind:
                raise JobError('INPUT_KIND_CONFLICT')
            if status == 'claiming':
                self.complete_claim(meta)
            return meta['job_id']
        if status in ('created', 'receiving'):
            raise JobError('UPLOAD_INCOMPLETE', True)
        if status == 'rejected':
            raise JobError('UPLOAD_REJECTED')
        if status != 'ready':
            raise JobError('INPUT_NOT_FOUND')
        if time.time() >= epoch(meta['ready_at']) + self.cfg.ready_ttl:
            raise JobError('INPUT_EXPIRED')
        if input_kind not in KINDS[meta['media_type']]:
            raise JobError('INPUT_KIND_MISMATCH')
        return None

    def submit(self, input_id, input_kind, request_id):
        with self.lock('input', input_id):
            job_id = self._existing(self.load_upload(input_id), input_id, input_kind)
        if job_id:
            return job_id, True
        with self.lock('admission'):
            with self.lock('input', input_id):
                meta = self.load_upload(input_id)
                job_id = self._existing(meta, input_id, input_kind)
                if job_id:
                    return job_id, True
                # ③ limits apply only to new reservations; a rejected input stays ready.
                if self.draining():
                    raise JobError('SERVICE_DRAINING', True)
                if not self.worker_available():
                    raise JobError('SERVICE_UNAVAILABLE', True)
                if sum(self._status(i) in ACTIVE for i in self.ids()) >= self.cfg.max_queued:
                    raise JobError('QUEUE_FULL', True)
                if self.record_count() >= self.cfg.max_records:
                    raise JobError('STORE_FULL', True)
                # The ready upload is already reserved at its size; the job needs its full budget.
                if self.reserved() - meta['size'] + self.cfg.job_budget > self.cfg.store_budget:
                    raise JobError('STORE_FULL', True)
                if self.free() < self.cfg.min_free:
                    raise JobError('DISK_FULL', True)
                meta.update(status='claiming', job_id=secrets.token_urlsafe(32), input_kind=input_kind,
                            request_id=request_id, claimed_at=now())
                self.save_upload(meta)  # recovery reservation precedes any byte movement
                self.complete_claim(meta)
                return meta['job_id'], False

    def complete_claim(self, meta):
        """Idempotent: move bytes, persist queued job.json, persist the binding. Caller holds the input lock."""
        job_id, input_id = meta['job_id'], meta['input_id']
        directory = self.job_dir(job_id)
        with self.lock('state', job_id):
            directory.mkdir(mode=0o700, exist_ok=True)
            for name in ('input', 'work', 'logs'):
                sub = directory / name
                if sub.is_symlink():
                    raise JobError('RECORD_CORRUPT')
                sub.mkdir(mode=0o700, exist_ok=True)
            relative = 'input/input' + EXTENSIONS[meta['media_type']]
            target, source = directory / relative, self.upload_dir(input_id) / meta['stored_name']
            if not target.exists() and source.is_file() and not source.is_symlink():
                os.rename(source, target)
                fsync_dir(target.parent)
                fsync_dir(source.parent)
            lost = not target.is_file() or target.is_symlink() or digest(target) != meta['sha256']
            if not (directory / 'job.json').exists():
                created = time.time()
                record = dict(schema_version=SCHEMA, job_id=job_id, input_id=input_id, input_kind=meta['input_kind'],
                              request_id=meta['request_id'], input_file=relative, sha256=meta['sha256'],
                              size=meta['size'], status='queued', stage='queued', created_at=stamp(created),
                              queue_deadline=stamp(created + self.cfg.queue_timeout), started_at=None,
                              finished_at=None, expires_at=None, cancel_requested=False, error=None,
                              dispatch_state='pending', last_dispatch=0, task_id=str(uuid.uuid4()),
                              incarnation=None, attempt_id=None, stage_seconds={}, retained_bytes=None,
                              files_deleted=False, revision=0)
                atomic(directory / 'input' / 'display.json', dict(schema_version=SCHEMA, filename=meta.get('filename')))
                if lost:
                    self.finish(record, 'failed', 'INPUT_LOST')
                else:
                    self.save(record)
            atomic(self.root / 'claims' / (input_id + '.json'),
                   dict(schema_version=SCHEMA, input_id=input_id, job_id=job_id, input_kind=meta['input_kind'],
                        request_id=meta['request_id'], created_at=meta['claimed_at']))
        meta = {k: v for k, v in meta.items() if k != 'filename'}  # display data now lives with the job (24 h)
        meta['status'] = 'claimed'
        self.save_upload(meta)

    # -- jobs ----------------------------------------------------------------
    def job_dir(self, job_id):
        path = self.root / require_id(job_id)
        if path.is_symlink():
            raise JobError('RECORD_CORRUPT')
        return path

    def ids(self):
        return sorted(p.name for p in self.root.iterdir() if ID.fullmatch(p.name) and (p / 'job.json').exists())

    def record_count(self):
        return len(self.ids()) + sum(1 for p in (self.root / 'claims').iterdir() if p.suffix == '.json')

    def _status(self, job_id):
        try:
            return self.load(job_id)['status']
        except JobError:
            return 'corrupt'

    def load(self, job_id):
        record = read(self.job_dir(job_id) / 'job.json')
        if record is None:
            raise JobError('JOB_NOT_FOUND')
        if record.get('job_id') != job_id or record.get('status') not in ACTIVE + TERMINAL:
            raise JobError('RECORD_CORRUPT')
        return record

    def save(self, record):
        record['revision'] += 1
        atomic(self.job_dir(record['job_id']) / 'job.json', record)

    def finish(self, record, status, code=None):
        record['status'], record['stage'] = status, status
        if not record['finished_at']:
            record['finished_at'] = now()
            record['expires_at'] = stamp(epoch(record['finished_at']) + self.cfg.retention)
        record['error'] = {'code': code} if code else None
        if status != 'completed':
            for name in ('staging', 'public'):
                remove(self.job_dir(record['job_id']) / name)
        record['retained_bytes'] = directory_bytes(self.job_dir(record['job_id']))
        self.save(record)

    def reserved(self):
        """Admitted bytes: live uploads at declared size, active jobs at full budget, others as retained."""
        total = sum(u.get('declared_size', 0) for u in self.uploads() if u['status'] in ('created', 'receiving', 'ready'))
        for job_id in self.ids():
            try:
                record = self.load(job_id)
            except JobError:
                total += self.cfg.job_budget  # unknown contents are assumed full until cleaned
                continue
            if record['status'] in ACTIVE:
                total += self.cfg.job_budget
            elif not record['files_deleted']:
                total += record['retained_bytes'] if record['retained_bytes'] is not None else self.cfg.job_budget
        return total

    def expired(self, record):
        return record['files_deleted'] or bool(record['expires_at'] and time.time() >= epoch(record['expires_at']))

    def query(self, job_id):
        with self.lock('state', job_id):
            record = self.load(job_id)
        if self.expired(record):
            record['status'] = 'expired'
        return record

    def cancel(self, job_id):
        with self.lock('state', job_id):
            record = self.load(job_id)
            if self.expired(record):
                record['status'] = 'expired'
            accepted = record['status'] in ACTIVE and not record['cancel_requested']
            if accepted:
                record['cancel_requested'] = True
                if record['status'] == 'queued':
                    self.finish(record, 'cancelled')
                else:
                    record['status'] = 'cancelling'
                    self.save(record)
        return dict(ok=True, job_id=job_id, status=record['status'], cancel_accepted=accepted,
                    cancel_requested=record['cancel_requested'])

    def publication(self, record, full=False):
        """A verified commit, never public files alone, proves completion."""
        directory = self.job_dir(record['job_id'])
        try:
            commit = read(directory / 'commit.json')
            if commit is None:
                return None
            epoch(commit['completed_at'])
            if digest(directory / 'public/manifest.json') != commit['manifest_sha256']:
                return None
            manifest = read(directory / 'public/manifest.json')
            if manifest['input_sha256'] != record['sha256'] or not isinstance(manifest.get('files'), dict):
                return None
            if full:
                for name, expected in manifest['files'].items():
                    path = directory / 'public' / name
                    if path.is_symlink() or not path.resolve().is_relative_to((directory / 'public').resolve()):
                        return None
                    if digest(path) != expected:
                        return None
            return commit
        except (JobError, OSError, KeyError, ValueError, TypeError):
            return None

    def manifest(self, record):
        return read(self.job_dir(record['job_id']) / 'public/manifest.json')
