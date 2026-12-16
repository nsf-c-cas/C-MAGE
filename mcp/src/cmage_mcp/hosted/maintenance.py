"""Repeatable recovery and cleanup, independent of the analysis queue (plan §6.2).

Never infers process loss from its own PID namespace: lost running work is the worker's job.
"""
import logging
import os
import sys
import time
from ..config import JobError
from .settings import Settings
from .store import ACTIVE, ID, Store, atomic, epoch, remove
from .tasks import dispatch

log = logging.getLogger('cmage.hosted.maintenance')
FILES = ('input', 'work', 'logs', 'staging', 'public', 'commit.json')


def uploads(store, now):
    cfg = store.cfg
    for meta in store.uploads():
        input_id = meta['input_id']
        try:
            with store.lock('input', input_id):
                meta = store.load_upload(input_id) or dict(input_id=input_id, status='orphan')
                status = meta['status']
                if status == 'claiming':
                    store.complete_claim(meta)
                    continue
                if status == 'created':
                    stale = now >= epoch(meta['deadline'])
                elif status == 'receiving':
                    stale = now >= epoch(meta['deadline']) or now >= epoch(meta['progress_at']) + cfg.stall_timeout
                elif status == 'ready':
                    stale = now >= epoch(meta['ready_at']) + cfg.ready_ttl
                elif status == 'claimed':
                    stale = now >= epoch(meta['claimed_at']) + cfg.ready_ttl  # binding lives on in claims/
                elif status == 'rejected':
                    stale = now >= epoch(meta['rejected_at']) + cfg.ready_ttl
                else:
                    stale = True  # orphan or corrupt session data holds no reservation
                if not stale:
                    continue
                with store.lock('receive', input_id, blocking=False) as writer:
                    if writer is None:
                        continue  # the writer has not ended yet; never pull files from under it
                    remove(store.upload_dir(input_id))
        except JobError as error:
            log.warning('upload maintenance skipped: %s', error.code)


def jobs(store, now, cleanup):
    cfg = store.cfg
    records = []
    for job_id in store.ids():
        try:
            records.append(store.load(job_id))
        except JobError as error:
            log.warning('job record quarantined: %s', error.code)  # blocks only that job (§15.4)
    executing = any(r['status'] in ('running', 'cancelling') for r in records)
    for record in records:
        job_id = record['job_id']
        try:
            if record['status'] == 'queued':
                if now >= epoch(record['queue_deadline']):
                    with store.lock('state', job_id):
                        latest = store.load(job_id)
                        if latest['status'] == 'queued':
                            store.finish(latest, 'failed', 'QUEUE_TIMEOUT')
                elif now - record['last_dispatch'] > 10 and (record['dispatch_state'] != 'confirmed' or
                                                             (not executing and now - record['last_dispatch'] > 60)):
                    dispatch(store, record)  # same job_id and task id; duplicates are no-ops
                continue
            if record['status'] in ACTIVE or not cleanup:
                continue
            with store.lock('execution', job_id, blocking=False) as lease:
                if lease is None:
                    continue
                with store.lock('state', job_id):
                    latest = store.load(job_id)
                    directory = store.job_dir(job_id)
                    if latest['status'] != 'completed':
                        for name in ('staging', 'public'):
                            remove(directory / name)  # leftovers of a terminal attempt (§13.5)
                    if not latest['files_deleted'] and store.expired(latest):
                        for name in FILES:
                            remove(directory / name)
                        latest.update(files_deleted=True, retained_bytes=0)
                        store.save(latest)  # space is released only after actual deletion
                    if latest['finished_at'] and now >= epoch(latest['finished_at']) + cfg.records:
                        claim = store.root / 'claims' / (latest['input_id'] + '.json')
                        claim.unlink(missing_ok=True)
                        remove(directory)
        except JobError as error:
            log.warning('job maintenance skipped: %s', error.code)
    # Bindings whose job is gone (e.g. record retention passed during an interrupted run).
    for claim in (store.root / 'claims').iterdir():
        if claim.suffix == '.json' and ID.fullmatch(claim.stem):
            try:
                data = store.load_claim(claim.stem)
                if data and not (store.root / data['job_id'] / 'job.json').exists() and \
                        now >= epoch(data['created_at']) + cfg.records:
                    claim.unlink(missing_ok=True)
            except JobError:
                pass


def tick(store, cleanup=True):
    now = time.time()
    uploads(store, now)
    jobs(store, now, cleanup)


def main():
    logging.basicConfig(level=logging.WARNING, format='%(levelname)s %(name)s %(message)s')
    if os.getuid() == 0:
        sys.exit('refusing to run as root')
    store = Store(Settings())
    next_cleanup = 0
    while True:
        try:
            current = time.monotonic()
            cleanup = current >= next_cleanup
            tick(store, cleanup=cleanup)
            if cleanup:
                next_cleanup = current + store.cfg.interval
        except Exception as error:
            log.error('maintenance tick failed: %s', type(error).__name__)
            atomic(store.root / '.maintenance-error.json', dict(schema_version=1, error=type(error).__name__))
        time.sleep(min(store.cfg.interval, 10))  # dispatch recovery stays prompt regardless of cleanup interval


if __name__ == '__main__':
    main()
