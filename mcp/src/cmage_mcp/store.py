"""Exclusive local store, durable retry index and file-backed queue."""
from datetime import datetime, timezone, timedelta
import fcntl
import errno
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import threading
import time
import uuid
from .config import JobError
from .files import Root, components
from .execution import Execution

ID = re.compile(r'[A-Za-z0-9_-]{43}\Z')
TERMINAL = {'completed', 'failed', 'cancelled'}


def now():
    return datetime.now(timezone.utc).isoformat()


def parsed(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError('timezone required')
    return result


class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = Root(cfg.results)
        self.inputs = Root(cfg.inputs)
        self.lock_fd = self.root.open('.owner.lock', os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.root.close()
            self.inputs.close()
            os.close(self.lock_fd)
            raise JobError('STORE_IN_USE') from None
        self.state_lock = threading.RLock()
        self.admission = threading.Lock()
        self.idle = threading.Condition(self.state_lock)
        self.active_submissions = 0
        self.requests = [threading.Lock() for _ in range(64)]
        self.validation = threading.Lock()
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.jobs = {}
        self.index = {}
        self.contexts = {}
        self.readiness = 'preparing'
        self.preparation_error = None
        self.closed = False
        self.quarantine = 0
        for name in ('jobs', 'requests'):
            try:
                self.root.mkdir(name)
            except FileExistsError:
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.root.fd)
                os.close(fd)

    def job_path(self, job_id, tail='job.json'):
        if not isinstance(job_id, str) or not ID.fullmatch(job_id):
            raise JobError('INVALID_JOB_ID')
        return f'jobs/{job_id}/{tail}'

    def save(self, record):
        self.root.atomic(self.job_path(record['job_id']), record)
        self.jobs[record['job_id']] = record

    def load(self, job_id):
        path = self.job_path(job_id)
        try:
            record = self.root.json(path)
        except FileNotFoundError:
            raise JobError('JOB_UNAVAILABLE') from None
        except (OSError, ValueError, JobError):
            raise JobError('CORRUPT_JOB') from None
        if not self.valid_record(record, job_id):
            raise JobError('CORRUPT_JOB')
        return record

    def valid_record(self, record, job_id):
        try:
            return (record['schema_version'] == 1 and record['job_id'] == job_id
                    and record['status'] in TERMINAL | {'queued', 'running', 'cancelling'}
                    and record['input_kind'] in ('pdf', 'figure', 'molecule')
                    and record['input_file'] in ('input/source.pdf', 'input/source.png', 'input/source.jpg', 'input/source.jpeg')
                    and str(uuid.UUID(record['request_id'])) == record['request_id']
                    and bool(components(record['relative_path']))
                    and bool(re.fullmatch('[0-9a-f]{64}', record['sha256']))
                    and parsed(record['queue_deadline']) >= parsed(record['created_at']))
        except (KeyError, TypeError, ValueError, JobError):
            return False

    def recover(self):
        """Only the owner reconciles; one corrupt job cannot hide healthy results."""
        self.jobs.clear()
        self.index.clear()
        self.quarantine = 0
        requests_fd = os.open('requests', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.root.fd)
        try:
            names = os.listdir(requests_fd)
            if len(names) > self.cfg.max_records:
                raise JobError('STORE_FULL')
            for name in names:
                if name.startswith('.tmp-'):
                    self.root.unlink('requests/' + name)
                    continue
                try:
                    request = str(uuid.UUID(name.removesuffix('.json')))
                    value = self.root.json('requests/' + name)
                    if name != request + '.json' or value['schema_version'] != 1 or not ID.fullmatch(value['job_id']):
                        raise ValueError()
                    self.index[request] = value['job_id']
                except (ValueError, KeyError, TypeError, OSError, JobError):
                    self.quarantine += 1
        finally:
            os.close(requests_fd)
        jobs_fd = os.open('jobs', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.root.fd)
        try:
            names = os.listdir(jobs_fd)
            if len(names) > self.cfg.max_records:
                raise JobError('STORE_FULL')
            for job_id in names:
                try:
                    try:
                        record = self.load(job_id)
                    except JobError as error:
                        if error.code == 'JOB_UNAVAILABLE' and job_id not in self.index.values():
                            self.remove_unreserved(job_id)
                            continue
                        raise
                    request = record['request_id']
                    if request in self.index and self.index[request] != job_id:
                        raise JobError('DUPLICATE_RECORD')
                    self.jobs[job_id] = record
                    self.index[request] = job_id
                    commit = self.publication(record)
                    if commit:
                        record.update(status='completed', stage='completed',
                                      completed_at=commit['completed_at'], error=None)
                        self.save(record)
                    elif record['status'] in ('running', 'cancelling', 'completed'):
                        self.finish(record, 'failed', 'WORKER_LOST' if record['status'] != 'completed' else 'ARTIFACT_MISSING')
                    elif record['status'] == 'queued' and parsed(record['queue_deadline']) <= datetime.now(timezone.utc):
                        self.finish(record, 'failed', 'QUEUE_TIMEOUT')
                    self.root.atomic(f'requests/{request}.json', dict(schema_version=1, job_id=job_id))
                except (OSError, ValueError, JobError, KeyError, TypeError):
                    self.quarantine += 1
        finally:
            os.close(jobs_fd)
        if self.quarantine:
            raise JobError('STORE_REQUIRES_REPAIR')

    def publication(self, record):
        """A verified commit, never public files alone, proves completion."""
        try:
            commit = self.root.json(self.job_path(record['job_id'], 'commit.json'))
            if commit['schema_version'] != 1:
                return None
            parsed(commit['completed_at'])
            manifest_path = self.job_path(record['job_id'], 'public/manifest.json')
            if self.root.digest(manifest_path) != commit['manifest_sha256']:
                return None
            manifest = self.root.json(manifest_path)
            if not isinstance(manifest, dict) or not isinstance(manifest.get('files'), dict):
                return None
            if manifest['schema_version'] != 1 or manifest['input_sha256'] != record['sha256']:
                return None
            if not {'structures.json', 'structures.jsonl', 'rows-index.jsonl', 'structures.csv', 'results.zip',
                    'Completed_HighConfidence_CMAGE.xlsx', 'Completed_LowConfidence_CMAGE.xlsx'} <= set(manifest['files']):
                return None
            for name, checksum in manifest['files'].items():
                components(name)
                if self.root.digest(self.job_path(record['job_id'], 'public/' + name)) != checksum:
                    return None
            return commit
        except (OSError, ValueError, JobError, KeyError, TypeError):
            return None

    def finish(self, record, status, error=None):
        record.update(status=status, stage=status, error=error, completed_at=now())
        self.save(record)

    def existing(self, request, path, kind):
        if request not in self.index:
            return None
        record = self.load(self.index[request])
        if record['relative_path'] != path or record['input_kind'] != kind:
            raise JobError('REQUEST_CONFLICT')
        return self.status(record['job_id'])

    def submit(self, relative_path, input_kind, request_id, cancellation=None):
        with self.state_lock:
            if self.closed:
                raise JobError('CLIENT_CLOSED')
            self.active_submissions += 1
        try:
            return self._submit(relative_path, input_kind, request_id, cancellation)
        finally:
            with self.idle:
                self.active_submissions -= 1
                self.idle.notify_all()

    def _submit(self, relative_path, input_kind, request_id, cancellation=None):
        try:
            request = str(uuid.UUID(request_id))
        except (ValueError, TypeError, AttributeError):
            raise JobError('INVALID_REQUEST_ID') from None
        components(relative_path)
        if input_kind not in ('pdf', 'figure', 'molecule'):
            raise JobError('INVALID_INPUT_KIND')
        lock = self.requests[uuid.UUID(request).int % len(self.requests)]
        if not lock.acquire(blocking=False):
            raise JobError('ADMISSION_BUSY', True)
        try:
            with self.state_lock:
                existing = self.existing(request, relative_path, input_kind)
                if existing:
                    return existing
            if not self.validation.acquire(blocking=False):
                raise JobError('ADMISSION_BUSY', True)
            try:
                with self.admission:
                    self.capacity()
                return self.snapshot(relative_path, input_kind, request, cancellation)
            finally:
                self.validation.release()
        finally:
            lock.release()

    def capacity(self):
        if self.closed or self.readiness != 'ready':
            raise JobError(self.preparation_error or 'NOT_READY', self.readiness == 'preparing')
        with self.state_lock:
            if sum(r['status'] == 'queued' for r in self.jobs.values()) >= self.cfg.max_queued:
                raise JobError('QUEUE_FULL', True)
            if len(self.index) >= self.cfg.max_records:
                raise JobError('STORE_FULL', True)
            pending = sum(r['status'] in ('queued', 'running', 'cancelling') for r in self.jobs.values())
        reserved = self.cfg.job_budget * (1 + pending)
        if self.root.usage() + reserved > self.cfg.store_budget:
            raise JobError('STORE_FULL', True)
        if shutil.disk_usage(self.cfg.results).free < self.cfg.min_free + reserved:
            raise JobError('DISK_FULL', True)

    def snapshot(self, path, kind, request, cancellation):
        suffix = Path(path).suffix.lower()
        if suffix not in ({'.pdf'} if kind == 'pdf' else {'.png', '.jpg', '.jpeg'}):
            raise JobError('FORMAT_MISMATCH')
        job_id = secrets.token_urlsafe(32)
        base = f'jobs/{job_id}'
        context = Execution(time.monotonic() + self.cfg.validation_timeout,
                            cancellation or threading.Event(), lease_fd=self.lock_fd, stopping=self.stop)
        admitted = False
        try:
            self.root.mkdir(base)
            for directory in ('input', 'work', 'logs'):
                self.root.mkdir(f'{base}/{directory}')
            snapshot = f'{base}/input/source{suffix}'
            digest = hashlib.sha256()
            with os.fdopen(self.inputs.open(path), 'rb') as source:
                before = os.fstat(source.fileno())
                if not 0 < before.st_size <= self.cfg.max_input:
                    raise JobError('INPUT_SIZE')
                with os.fdopen(self.root.open(snapshot, os.O_WRONLY | os.O_CREAT | os.O_EXCL), 'wb') as dest:
                    total = 0
                    while chunk := source.read(min(65536, self.cfg.max_input + 1 - total)):
                        context.check()
                        total += len(chunk)
                        if total > self.cfg.max_input:
                            raise JobError('INPUT_SIZE')
                        if shutil.disk_usage(self.cfg.results).free < self.cfg.min_free:
                            raise JobError('DISK_FULL', True)
                        dest.write(chunk)
                        digest.update(chunk)
                    dest.flush()
                    os.fsync(dest.fileno())
                input_fd, _ = self.root.parent(snapshot)
                try:
                    os.fsync(input_fd)
                finally:
                    os.close(input_fd)
                after = os.fstat(source.fileno())
                with os.fdopen(self.inputs.open(path), 'rb') as current:
                    current_stat = os.fstat(current.fileno())
                signature = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                if signature(before) != signature(after) or signature(after) != signature(current_stat):
                    raise JobError('INPUT_CHANGED')
                if total != before.st_size:
                    raise JobError('INPUT_CHANGED')
            context.run([sys.executable, '-m', 'cmage_mcp.validation',
                         f'input/source{suffix}', kind], self.cfg.results / base,
                        self.cfg.results / base / 'logs/validation.log')
            context.check()
            with self.admission, self.state_lock:
                self.capacity()
                context.check()
                record = dict(schema_version=1, job_id=job_id, request_id=request,
                              relative_path=path, input_kind=kind, sha256=digest.hexdigest(),
                              input_file=f'input/source{suffix}', status='queued', stage='queued',
                              created_at=now(), queue_deadline=(datetime.now(timezone.utc)
                              + timedelta(seconds=self.cfg.queue_timeout)).isoformat(), error=None)
                self.save(record)
                admitted = True  # job.json is the durable reservation; recovery rebuilds index.
                self.index[request] = job_id
                self.root.atomic(f'requests/{request}.json', dict(schema_version=1, job_id=job_id))
                self.wake.set()
            return self.status(job_id)
        except JobError:
            raise
        except OSError as error:
            if error.errno in (errno.ENOSPC, errno.EDQUOT):
                raise JobError('DISK_FULL', True) from None
            raise JobError('INPUT_UNAVAILABLE') from None
        except ValueError:
            raise JobError('INPUT_UNAVAILABLE') from None
        finally:
            if not admitted:
                # atomic() can publish job.json before its directory fsync reports failure.
                # Preserve that reservation and make same-session retries resolve it too.
                try:
                    saved = self.load(job_id)
                except JobError as error:
                    if error.code == 'JOB_UNAVAILABLE':
                        self.remove_unreserved(job_id)
                    else:
                        self.readiness = 'failed'
                        self.preparation_error = 'STORE_REQUIRES_REPAIR'
                else:
                    with self.state_lock:
                        self.jobs[job_id] = saved
                        self.index[request] = job_id
                    self.wake.set()

    def remove_unreserved(self, job_id):
        # rmtree's fd-based implementation does not traverse directory symlinks.
        parent = os.open('jobs', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.root.fd)
        try:
            shutil.rmtree(job_id, dir_fd=parent)
        except (FileNotFoundError, OSError):
            pass
        finally:
            os.close(parent)

    def status(self, job_id):
        with self.state_lock:
            record = self.load(job_id)
            return {key: record[key] for key in ('job_id', 'status', 'stage', 'created_at', 'error')} | {
                'ok': True, 'sha256': record['sha256'],
                'completed_at': record.get('completed_at'), 'started_at': record.get('started_at')}

    def server_status(self):
        available = self.readiness == 'ready' and not self.closed
        admission_error = None
        if available:
            try:
                self.capacity()
            except JobError as error:
                available, admission_error = False, error.code
            except OSError:
                available, admission_error = False, 'STORE_UNAVAILABLE'
        return dict(ok=True, status=self.readiness, model_mode=self.cfg.model_mode, admission_available=available,
                    admission_error=admission_error, error=self.preparation_error, quarantined_jobs=self.quarantine,
                    recovery_action=('Inspect ' + ('.workers/<stage>/worker.log' if self.cfg.model_mode == 'resident' else '.prepare/logs') + ', verify prepared image/models, then reconnect'
                                     if self.readiness == 'failed' else None))

    def cancel(self, job_id):
        with self.state_lock:
            record = self.load(job_id)
            if record['status'] in TERMINAL or self.publication(record):
                return self.status(job_id) | {'cancel_accepted': False}
            if record['status'] == 'queued':
                self.finish(record, 'cancelled', 'CANCELLED')
            else:
                record['status'] = 'cancelling'
                self.save(record)
                if job_id in self.contexts:
                    self.contexts[job_id].cancel.set()
            return self.status(job_id) | {'cancel_accepted': True}

    def close(self):
        with self.state_lock:
            self.closed = True
            self.stop.set()
            for context in self.contexts.values():
                context.cancel.set()
            for record in list(self.jobs.values()):
                if record['status'] == 'queued':
                    self.finish(record, 'cancelled', 'CLIENT_CLOSED')
        self.wake.set()

    def release(self):
        os.close(self.lock_fd)
        self.inputs.close()
        self.root.close()
