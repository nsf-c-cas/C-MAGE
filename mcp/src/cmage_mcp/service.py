"""One dispatcher; publication and cancellation serialize under the state lock."""
from datetime import datetime, timezone
import json
import os
import shutil
import threading
import time
from .config import JobError
from .execution import Execution
from .files import encode
from .pipeline import Pipeline
from .store import now, parsed


def response_size(value):
    text = encode(value).decode('utf-8')
    return len(encode({'jsonrpc': '2.0', 'id': 'x' * 256, 'result': {
        'content': [{'type': 'text', 'text': text}], 'structuredContent': value, 'isError': False}})) + 4096


class Service:
    def __init__(self, store, pipeline=None):
        self.store = store
        self.cfg = store.cfg
        self.pipeline = pipeline or Pipeline(self.cfg)
        self.residents = getattr(self.pipeline, 'residents', None)
        if self.residents:
            self.residents.store = store
        self.thread = threading.Thread(target=self.worker, name='cmage-dispatcher', daemon=False)

    def start(self):
        self.thread.start()

    def worker(self):
        store = self.store
        preparation = None
        try:
            store.recover()
            preparation = '.prepare'
            # Previous preparation is private and never a job reservation.
            try:
                shutil.rmtree(self.cfg.results / preparation)
            except FileNotFoundError:
                pass
            store.root.mkdir(preparation)
            store.root.mkdir(preparation + '/work')
            store.root.mkdir(preparation + '/logs')
            context = Execution(time.monotonic() + self.cfg.preparation_timeout,
                                store.stop, lease_fd=store.lock_fd)
            self.pipeline.prepare(self.cfg.results / preparation, context)
            metrics = {}
            for stage in ('visualheist', 'decimer', 'cxmolscribe'):
                try:
                    metrics[stage] = store.root.json(f'.prepare/work/{stage}-metrics.json')
                except FileNotFoundError:
                    pass
            if self.residents:
                metrics = {stage: worker.metrics for stage, worker in self.residents.workers.items()}
            store.root.atomic('preparation.json', dict(schema_version=1, model_mode=self.cfg.model_mode, completed_at=now(), metrics=metrics))
            shutil.rmtree(self.cfg.results / preparation)
            preparation = None
            with store.state_lock:
                if self.residents and not self.residents.healthy():
                    raise JobError('WORKER_LOST')
                store.readiness = 'ready'
        except Exception as error:
            if self.residents:
                self.residents.close()
            with store.state_lock:
                store.readiness = 'failed'
                store.preparation_error = error.code if isinstance(error, JobError) else 'PREPARATION_FAILED'
        while not store.stop.is_set():
            try:
                self.maintenance()
            except Exception:
                with store.state_lock:
                    store.readiness = 'failed'
                    store.preparation_error = 'STORE_REQUIRES_REPAIR'
            if store.readiness == 'ready':
                with store.state_lock:
                    candidates = sorted((r for r in store.jobs.values() if r['status'] == 'queued'),
                                        key=lambda r: r['created_at'])
                if candidates:
                    try:
                        self.execute(candidates[0]['job_id'])
                    except Exception:
                        with store.state_lock:
                            store.readiness = 'failed'
                            store.preparation_error = 'STORE_REQUIRES_REPAIR'
                    continue
            store.wake.wait(0.2)
            store.wake.clear()

    def maintenance(self, active_context=None):
        store = self.store
        with store.state_lock:
            for record in list(store.jobs.values()):
                if record['status'] == 'queued' and parsed(record['queue_deadline']) <= datetime.now(timezone.utc):
                    store.finish(record, 'failed', 'QUEUE_TIMEOUT')
            if not self.residents or store.closed or store.readiness == 'failed':
                return
            if self.residents.healthy():
                return
            store.readiness = 'preparing'
        try:
            deadline = time.monotonic() + self.cfg.preparation_timeout
            if active_context:
                deadline = min(deadline, active_context.deadline)
            context = Execution(deadline, active_context.cancel if active_context else store.stop,
                                lease_fd=store.lock_fd, stopping=store.stop)
            self.residents.repair(context)
            with store.state_lock:
                if not store.closed:
                    store.readiness = 'ready'
                    store.preparation_error = None
        except Exception as error:
            with store.state_lock:
                interrupted = active_context and isinstance(error, JobError) and error.code in ('CANCELLED', 'TIMEOUT')
                store.readiness = 'preparing' if interrupted else 'failed'
                store.preparation_error = None if interrupted else (error.code if isinstance(error, JobError) else 'PREPARATION_FAILED')

    def execute(self, job_id):
        store = self.store
        with store.state_lock:
            record = store.load(job_id)
            if self.residents and not self.residents.healthy() and store.readiness == 'ready':
                store.readiness = 'preparing'
            if record['status'] != 'queued' or store.closed or store.readiness != 'ready':
                return
            if parsed(record['queue_deadline']) <= datetime.now(timezone.utc):
                store.finish(record, 'failed', 'QUEUE_TIMEOUT')
                return
            context = Execution(time.monotonic() + self.cfg.job_timeout, lease_fd=store.lock_fd,
                                job_budget=self.cfg.job_budget, log_bytes=self.cfg.log_bytes, stopping=store.stop)
            store.contexts[job_id] = context
            record.update(status='running', stage='validating', started_at=now())
            store.save(record)  # this durable write is the start of the sole execution attempt
        def report(stage):
            context.check()
            if self.residents and stage in self.residents.workers:
                worker = self.residents.workers[stage]
                if worker.dead or worker.process.poll() is not None:
                    raise JobError('WORKER_LOST')
            if stage != 'validating':
                self.maintenance(context)
            context.check()
            if self.residents and not self.residents.healthy() and stage != 'packaging':
                raise JobError('WORKER_LOST')
            with store.state_lock:
                current = store.load(job_id)
                if current['status'] != 'running':
                    context.cancel.set()
                    context.check()
                current['stage'] = stage
                store.save(current)
        context.report = report
        try:
            self.pipeline.extract(record, self.cfg.results / f'jobs/{job_id}', context)
            with store.state_lock:
                current = store.load(job_id)
                context.check()
                if current['status'] != 'running':
                    raise JobError('CANCELLED')
                base = f'jobs/{job_id}'
                # Preflight every required artifact before making the commit.
                manifest = store.root.json(base + '/staging/manifest.json')
                if manifest['schema_version'] != 1 or manifest['input_sha256'] != record['sha256']:
                    raise JobError('PUBLICATION_FAILED')
                for name, checksum in manifest['files'].items():
                    if store.root.digest(base + '/staging/' + name) != checksum:
                        raise JobError('PUBLICATION_FAILED')
                parent = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=store.root.fd)
                try:
                    os.rename('staging', 'public', src_dir_fd=parent, dst_dir_fd=parent)
                    os.fsync(parent)
                finally:
                    os.close(parent)
                context.check()
                completed_at = now()
                store.root.atomic(base + '/commit.json', dict(schema_version=1, completed_at=completed_at,
                                  manifest_sha256=store.root.digest(base + '/public/manifest.json')))
                if not store.publication(current):
                    raise JobError('PUBLICATION_FAILED')
                current.update(status='completed', stage='completed', completed_at=completed_at, error=None)
                store.save(current)
        except Exception as error:
            try:
                context.check()
            except JobError as interruption:
                error = interruption
            with store.state_lock:
                current = store.load(job_id)
                # A persisted commit wins even if the subsequent job.json write failed.
                commit = store.publication(current)
                if commit:
                    current.update(status='completed', stage='completed', error=None,
                                   completed_at=commit['completed_at'])
                    store.save(current)
                else:
                    code = error.code if isinstance(error, JobError) else 'EXTRACTION_FAILED'
                    store.finish(current, 'cancelled' if context.cancel.is_set() else 'failed', code)
        finally:
            with store.state_lock:
                store.contexts.pop(job_id, None)

    def close(self):
        self.store.close()
        with self.store.idle:
            self.store.idle.wait_for(lambda: self.store.active_submissions == 0)
        self.thread.join()
        if self.residents:
            self.residents.close()
        self.store.release()

    def manifest(self, job_id):
        record = self.store.load(job_id)
        if record['status'] != 'completed':
            return None
        if not self.store.publication(record):
            raise JobError('ARTIFACT_MISSING')
        return self.store.root.json(self.store.job_path(job_id, 'public/manifest.json'))

    def result(self, job_id):
        manifest = self.manifest(job_id)
        status = self.store.status(job_id)
        if manifest is None:
            return status
        files = manifest['files']
        visible = ('structures.json', 'structures.csv', 'results.zip', 'preview.png',
                   'Completed_HighConfidence_CMAGE.xlsx', 'Completed_LowConfidence_CMAGE.xlsx')
        return status | dict(summary=manifest['summary'], warnings=manifest['warnings'],
            artifacts={name: f'jobs/{job_id}/public/{name}' for name in visible if name in files},
            retention='User-managed; no automatic expiry')

    def structures(self, job_id, confidence_class='all', offset=0, limit=20):
        if confidence_class not in ('all', 'high', 'low', 'invalid') or type(offset) != int or type(limit) != int or offset < 0 or not 1 <= limit <= 100:
            raise JobError('INVALID_PAGINATION')
        manifest = self.manifest(job_id)
        if manifest is None:
            return self.store.status(job_id)
        total = manifest['summary']['total' if confidence_class == 'all' else confidence_class]
        response = dict(ok=True, job_id=job_id, structures=[], total_filtered=total,
                        next_offset=None, has_more=False)
        filtered = 0
        rows_path = self.store.job_path(job_id, 'public/structures.jsonl')
        index_path = self.store.job_path(job_id, 'public/rows-index.jsonl')
        with os.fdopen(self.store.root.open(rows_path), 'rb') as stream, os.fdopen(self.store.root.open(index_path), 'rb') as index:
            while line := index.readline(1025):
                if len(line) > 1024:
                    raise JobError('CORRUPT_RESULT')
                entry = json.loads(line)
                if confidence_class != 'all' and entry['confidence_class'] != confidence_class:
                    continue
                filtered += 1
                if filtered <= offset:
                    continue
                if len(response['structures']) >= limit:
                    break
                placeholder = dict(structure_id=entry['structure_id'], truncated=True,
                                   full_result=f'jobs/{job_id}/public/structures.json')
                if entry['length'] > self.cfg.response_bytes:
                    row = placeholder
                else:
                    stream.seek(entry['offset'])
                    row = json.loads(stream.read(entry['length']))
                    for key in ('crop', 'prediction'):
                        reference = row.get(key)
                        if reference:
                            if reference not in manifest['files']:
                                raise JobError('CORRUPT_RESULT')
                            row[key] = f'jobs/{job_id}/public/{reference}'
                candidate = response | {'structures': response['structures'] + [row]}
                if response_size(candidate) > self.cfg.response_bytes:
                    if response['structures']:
                        break
                    row = placeholder
                response['structures'].append(row)
        advanced = min(total, offset + len(response['structures']))
        response.update(next_offset=advanced if advanced < total else None, has_more=advanced < total)
        if response_size(response) > self.cfg.response_bytes:
            raise JobError('RESPONSE_LIMIT')
        return response
