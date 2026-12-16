"""Hosted worker: single-slot Celery supervisor and the §6.1 execution path.

Ports the order of local `Service.execute` (publication commit) and CASCADE `worker.py`
(global worker lock, restart reconciliation). Science runs through the shared `Pipeline.extract`.
"""
import logging
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from ..config import JobError
from ..execution import Execution, directory_bytes
from ..files import Root
from ..pipeline import Pipeline
from .settings import Settings
from .store import SCHEMA, Store, atomic, epoch, now, stamp

log = logging.getLogger('cmage.hosted.worker')


def oom_kills(path=Path('/sys/fs/cgroup/memory.events')):
    try:
        for line in path.read_text().splitlines():
            key, _, value = line.partition(' ')
            if key == 'oom_kill':
                return int(value)
    except (OSError, ValueError):
        pass
    return None


def publish(store, job_id, context):
    """Same verification order as local: manifest → hashes → rename → commit → completed."""
    root = Root(store.root)
    try:
        with store.lock('state', job_id):
            current = store.load(job_id)
            context.check()
            if current['status'] != 'running' or current['cancel_requested']:
                raise JobError('CANCELLED')
            manifest = root.json(job_id + '/staging/manifest.json')
            if manifest['schema_version'] != 1 or manifest['input_sha256'] != current['sha256']:
                raise JobError('PUBLICATION_FAILED')
            for name, checksum in manifest['files'].items():
                if root.digest(job_id + '/staging/' + name) != checksum:
                    raise JobError('PUBLICATION_FAILED')
            parent = os.open(job_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root.fd)
            try:
                os.rename('staging', 'public', src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
            finally:
                os.close(parent)
            context.check()
            completed = now()
            root.atomic(job_id + '/commit.json', dict(schema_version=1, completed_at=completed,
                        manifest_sha256=root.digest(job_id + '/public/manifest.json')))
            if not store.publication(current):
                raise JobError('PUBLICATION_FAILED')
            complete(store, current, completed)
    finally:
        root.close()


def complete(store, record, completed_at):
    record.update(status='completed', stage='completed', error=None, finished_at=completed_at,
                  expires_at=stamp(epoch(completed_at) + store.cfg.retention))
    record['retained_bytes'] = directory_bytes(store.job_dir(record['job_id']))
    store.save(record)


def execute_job(cfg, job_id, incarnation, pipeline=None):
    store = Store(cfg)
    directory = store.job_dir(job_id)
    with store.lock('execution', job_id, blocking=False) as lease:
        if lease is None:
            return 'busy'  # duplicate delivery while another attempt owns the job
        with store.lock('state', job_id):
            record = store.load(job_id)
            if record['status'] != 'queued':
                return record['status']  # terminal or already started: never rerun science
            if time.time() >= epoch(record['queue_deadline']):
                store.finish(record, 'failed', 'QUEUE_TIMEOUT')
                return 'failed'
            record.update(status='running', stage='validating', started_at=now(), incarnation=incarnation,
                          attempt_id=uuid.uuid4().hex, dispatch_state='confirmed')
            store.save(record)  # the start of the sole execution attempt
        stopping = threading.Event()
        context = Execution(time.monotonic() + cfg.job_timeout, lease_fd=lease, job_budget=cfg.job_budget,
                            log_bytes=cfg.log_bytes, stopping=stopping)
        clock = dict(stage='validating', at=time.monotonic())

        def account(current):
            seconds = round(time.monotonic() - clock['at'], 3)
            current['stage_seconds'][clock['stage']] = current['stage_seconds'].get(clock['stage'], 0) + seconds

        def report(stage):
            context.check()
            with store.lock('state', job_id):
                current = store.load(job_id)
                if current['status'] != 'running' or current['cancel_requested']:
                    context.cancel.set()
                    context.check()
                if stage != clock['stage']:
                    account(current)
                    clock.update(stage=stage, at=time.monotonic())
                current['stage'] = stage
                store.save(current)
        context.report = report
        done = threading.Event()

        def watch():
            # Cancellation is seen within cancel_poll seconds even inside a long stage (§6.1-4).
            while not done.wait(cfg.cancel_poll):
                try:
                    with store.lock('state', job_id):
                        if store.load(job_id)['cancel_requested']:
                            context.cancel.set()
                    info = store.worker_info()
                    if info and info.get('incarnation') == incarnation and info.get('stopping'):
                        stopping.set()
                except Exception:
                    log.warning('cancellation watch failed')
        watcher = threading.Thread(target=watch, name='cmage-cancel-watch', daemon=True)
        watcher.start()
        oom_before = oom_kills()
        try:
            (pipeline or Pipeline(cfg)).extract(record, directory, context)
            publish(store, job_id, context)
            return 'completed'
        except Exception as error:
            try:
                context.check()
            except JobError as interruption:
                error = interruption
            code = error.code if isinstance(error, JobError) else 'EXTRACTION_FAILED'
            if not isinstance(error, JobError):
                log.error('execution failed: %s', type(error).__name__)
            oom_after = oom_kills()
            # Exit 137 alone is not evidence; require a cgroup oom_kill increase (§14.2).
            if code == 'STAGE_FAILED' and oom_before is not None and oom_after is not None and oom_after > oom_before:
                code = 'RESOURCE_LIMIT'
            with store.lock('state', job_id):
                current = store.load(job_id)
                commit = store.publication(current)
                if commit:
                    complete(store, current, commit['completed_at'])  # a persisted commit wins
                    return 'completed'
                account(current)
                if current['cancel_requested'] and context.cancel.is_set():
                    store.finish(current, 'cancelled')
                    return 'cancelled'
                if stopping.is_set():
                    code = 'WORKER_LOST'
                store.finish(current, 'failed', code)
                return 'failed'
        finally:
            done.set()
            watcher.join()


def reconcile(store):
    """Fail started work of a previous worker only after its execution leases are free (§14.2)."""
    with store.lock('admission'):
        for job_id in store.ids():
            try:
                status = store.load(job_id)['status']
            except JobError:
                continue  # corrupt records are quarantined individually
            if status not in ('running', 'cancelling'):
                continue
            with store.lock('execution', job_id, blocking=False) as lease:
                if lease is None:
                    raise RuntimeError('A previous execution still holds its lease')
                with store.lock('state', job_id):
                    record = store.load(job_id)
                    if record['status'] not in ('running', 'cancelling'):
                        continue
                    commit = store.publication(record, full=True)
                    if commit:
                        complete(store, record, commit['completed_at'])
                    else:
                        store.finish(record, 'failed', 'WORKER_LOST')


def heartbeat(store, info, **changes):
    info.update(changes, heartbeat=time.time())
    atomic(store.root / '.worker.json', info)


def prepare(cfg, store, lease):
    """Verify hashes and load each model once in sequential subprocesses, then release memory (§13.4)."""
    scratch = store.root / '.prepare'
    shutil.rmtree(scratch, ignore_errors=True)
    for path in (scratch, scratch / 'work', scratch / 'logs'):
        path.mkdir(mode=0o700)
    try:
        Pipeline(cfg).prepare(scratch, Execution(time.monotonic() + cfg.preparation_timeout, lease_fd=lease))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def main():
    logging.basicConfig(level=logging.WARNING, format='%(levelname)s %(name)s %(message)s')
    cfg = Settings()
    if os.getuid() == 0:
        sys.exit('refusing to run as root')
    store = Store(cfg)
    incarnation = uuid.uuid4().hex
    stopped = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stopped.set())
    with store.lock('worker', blocking=False) as singleton:
        if singleton is None:
            sys.exit('another cmage worker supervisor owns the store')
        info = dict(schema_version=SCHEMA, incarnation=incarnation, started_at=now(), ready=False, stopping=False)
        heartbeat(store, info)
        child = None
        try:
            prepare(cfg, store, singleton)
            while True:
                try:
                    reconcile(store)
                    break
                except RuntimeError:
                    heartbeat(store, info)  # defer startup while a previous child still holds a lease
                    if stopped.wait(5):
                        return
            child = subprocess.Popen([sys.executable, '-m', 'celery', '-A', 'cmage_mcp.hosted.tasks:app', 'worker',
                                      '--pool=solo', '--concurrency=1', '--loglevel=WARNING', '--without-gossip',
                                      '--without-mingle', '--without-heartbeat'],
                                     env=dict(os.environ, CMAGE_WORKER_INCARNATION=incarnation))
            last = 0
            while not stopped.is_set() and child.poll() is None:
                if time.monotonic() - last >= cfg.heartbeat_interval:
                    heartbeat(store, info, ready=store.free() >= cfg.min_free)
                    last = time.monotonic()
                stopped.wait(1)
        finally:
            heartbeat(store, info, ready=False, stopping=True)  # running attempts see this within cancel_poll
            if child:
                child.send_signal(signal.SIGTERM)
                try:
                    child.wait(timeout=cfg.grace + cfg.cancel_poll + 15)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
        if child and child.returncode and not stopped.is_set():
            sys.exit('Celery execution process ended unexpectedly')


if __name__ == '__main__':
    main()
