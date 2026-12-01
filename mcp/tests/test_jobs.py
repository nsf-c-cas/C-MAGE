from dataclasses import replace
import hashlib
import json
import os
import shutil
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
import pytest
from cmage_mcp.config import JobError
from cmage_mcp.execution import Execution
from cmage_mcp.files import Root
from cmage_mcp.service import Service, response_size
from cmage_mcp.store import Store
from conftest import FakePipeline, wait_until


def submit(service, request=None):
    return service.store.submit('molecule.png', 'molecule', request or str(uuid.uuid4()))


def completed(service, job_id):
    return wait_until(lambda: service.store.status(job_id)['status'] in ('completed', 'failed', 'cancelled'))


def test_complete_retry_deleted_source_conflict_and_results(service):
    request = str(uuid.uuid4())
    job = submit(service, request)
    completed(service, job['job_id'])
    assert service.store.status(job['job_id'])['status'] == 'completed'
    (service.cfg.inputs / 'molecule.png').unlink()
    service.store.readiness = 'failed'
    assert submit(service, request)['job_id'] == job['job_id']
    with pytest.raises(JobError, match='REQUEST_CONFLICT'):
        service.store.submit('changed.png', 'molecule', request)
    assert service.pipeline.calls == [job['job_id']]
    assert service.result(job['job_id'])['summary']['high'] == 1
    page = service.structures(job['job_id'])
    assert page['structures'][0]['CXSMILES'] == 'CCO'
    assert page['next_offset'] is None
    assert service.structures(job['job_id'], 'invalid')['structures'] == []
    (service.cfg.results / f"jobs/{job['job_id']}/public/results.zip").unlink()
    with pytest.raises(JobError, match='ARTIFACT_MISSING'):
        service.result(job['job_id'])


@pytest.mark.parametrize('path', ['', '../molecule.png', '/etc/passwd', 'a/../../x', 'a//b', 'a/./b', 'x\x00.png'])
def test_invalid_paths(service, path):
    with pytest.raises(JobError, match='INVALID_PATH'):
        service.store.submit(path, 'molecule', str(uuid.uuid4()))


def test_symlink_directory_fifo_wrong_type(service, tmp_path):
    external = tmp_path / 'outside'
    external.mkdir()
    (external / 'secret.png').write_text('DO NOT READ')
    (service.cfg.inputs / 'link').symlink_to(external, target_is_directory=True)
    os.mkfifo(service.cfg.inputs / 'pipe.png')
    for path in ('link/secret.png', 'pipe.png'):
        with pytest.raises(JobError):
            service.store.submit(path, 'molecule', str(uuid.uuid4()))
    assert (external / 'secret.png').read_text() == 'DO NOT READ'
    assert not list((service.cfg.results / 'jobs').iterdir())


def test_input_size_format_and_cleanup(service):
    for data in (b'', b'not png', b'x' * (25 * 1024**2 + 1)):
        (service.cfg.inputs / 'bad.png').write_bytes(data)
        with pytest.raises(JobError):
            service.store.submit('bad.png', 'molecule', str(uuid.uuid4()))
    assert not list((service.cfg.results / 'jobs').iterdir())


def test_exclusive_store(cfg):
    first = Store(cfg)
    try:
        with pytest.raises(JobError, match='STORE_IN_USE'):
            Store(cfg)
    finally:
        first.release()
    second = Store(cfg)
    second.release()


def test_same_key_concurrency(service):
    request = str(uuid.uuid4())
    def run():
        try:
            return submit(service, request)['job_id']
        except JobError as error:
            assert error.code == 'ADMISSION_BUSY'
    with ThreadPoolExecutor(8) as pool:
        values = list(pool.map(lambda _: run(), range(8)))
    ids = set(filter(None, values))
    assert len(ids) == 1
    completed(service, next(iter(ids)))
    assert len(service.pipeline.calls) == 1


def test_cancel_queue_running_shutdown(cfg):
    store = Store(cfg)
    service = Service(store, FakePipeline(delay=10))
    service.start()
    wait_until(lambda: store.readiness == 'ready')
    running = submit(service)['job_id']
    wait_until(lambda: store.status(running)['status'] == 'running')
    queued = submit(service)['job_id']
    assert store.cancel(queued)['status'] == 'cancelled'
    assert store.cancel(running)['cancel_accepted']
    completed(service, running)
    assert store.status(running)['status'] == 'cancelled'
    service.close()
    assert len(service.pipeline.calls) <= 1


def test_queue_capacity_and_responding_queries(cfg):
    store = Store(replace(cfg, max_queued=1))
    store.readiness = 'ready'
    try:
        job = store.submit('molecule.png', 'molecule', str(uuid.uuid4()))
        with pytest.raises(JobError, match='QUEUE_FULL'):
            store.submit('molecule.png', 'molecule', str(uuid.uuid4()))
        assert store.status(job['job_id'])['status'] == 'queued'
        assert store.cancel(job['job_id'])['status'] == 'cancelled'
    finally:
        store.close()
        store.release()


def test_recovery_commit_preserves_time_and_started_not_recomputed(service):
    job_id = submit(service)['job_id']
    completed(service, job_id)
    original = service.store.status(job_id)['completed_at']
    record = service.store.load(job_id)
    record['status'] = 'running'
    record.pop('completed_at')
    service.store.save(record)
    service.store.recover()
    assert service.store.status(job_id)['completed_at'] == original
    assert service.store.status(job_id)['status'] == 'completed'


def test_lost_started_and_orphan_index(cfg):
    store = Store(cfg)
    store.readiness = 'ready'
    request = str(uuid.uuid4())
    job = store.submit('molecule.png', 'molecule', request)
    record = store.load(job['job_id'])
    record['status'] = 'running'
    store.save(record)
    store.release()  # simulate interrupted owner, not a clean close
    restarted = Store(cfg)
    try:
        restarted.recover()
        assert restarted.status(job['job_id'])['error'] == 'WORKER_LOST'
        assert restarted.submit('molecule.png', 'molecule', request)['job_id'] == job['job_id']
    finally:
        restarted.release()


def test_corrupt_job_isolated_and_cannot_rerun(service):
    job_id = submit(service)['job_id']
    completed(service, job_id)
    service.store.root.atomic('jobs/' + job_id + '/job.json', {'schema_version': 99})
    with pytest.raises(JobError, match='STORE_REQUIRES_REPAIR'):
        service.store.recover()
    with pytest.raises(JobError, match='CORRUPT_JOB'):
        service.store.status(job_id)


def test_no_commit_no_publication(service):
    job_id = submit(service)['job_id']
    completed(service, job_id)
    service.store.root.unlink(f'jobs/{job_id}/commit.json')
    with pytest.raises(JobError, match='ARTIFACT_MISSING'):
        service.result(job_id)


def test_root_no_follow_atomic_and_queries(cfg, tmp_path):
    root = Root(cfg.results)
    canary = tmp_path / 'canary'
    canary.write_text('secret')
    (cfg.results / 'record').symlink_to(canary)
    with pytest.raises(OSError):
        root.read('record')
    root.atomic('record', {'safe': True})
    assert canary.read_text() == 'secret'
    assert root.json('record') == {'safe': True}
    (cfg.results / 'directory').symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(OSError):
        root.atomic('directory/canary', {'unsafe': True})
    assert canary.read_text() == 'secret'
    root.close()


def test_timeout_and_bounded_noisy_logs(cfg):
    directory = cfg.results / 'process'
    directory.mkdir()
    (directory / 'work').mkdir()
    context = Execution(time.monotonic() + 0.5, log_bytes=1024)
    with pytest.raises(JobError, match='TIMEOUT'):
        context.run([sys.executable, '-c', 'import os,time; os.write(1,b"x"*100000); time.sleep(20)'],
                    directory, directory / 'bounded.log')
    assert (directory / 'bounded.log').stat().st_size <= 1024


def test_oversized_rows_progress_and_escaping(service):
    job_id = submit(service)['job_id']
    completed(service, job_id)
    record = service.store.load(job_id)
    path = service.cfg.results / f'jobs/{job_id}/public/structures.jsonl'
    rows = [dict(structure_id=f's{i:06d}', CXSMILES=('\\"한' * 300000 if i == 0 else 'CCO'),
                 confidence_class='high') for i in range(3)]
    path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows))
    index_path = path.with_name('rows-index.jsonl')
    cursor, entries = 0, []
    for row in rows:
        length = len((json.dumps(row, ensure_ascii=False) + '\n').encode())
        entries.append(dict(structure_id=row['structure_id'], confidence_class='high', offset=cursor, length=length))
        cursor += length
    index_path.write_text(''.join(json.dumps(entry) + '\n' for entry in entries))
    manifest = service.store.root.json(f'jobs/{job_id}/public/manifest.json')
    manifest['files']['rows-index.jsonl'] = hashlib.sha256(index_path.read_bytes()).hexdigest()
    manifest['summary'] = dict(total=3, high=3, low=0, invalid=0)
    manifest['files']['structures.jsonl'] = hashlib.sha256(path.read_bytes()).hexdigest()
    service.store.root.atomic(f'jobs/{job_id}/public/manifest.json', manifest)
    service.store.root.atomic(f'jobs/{job_id}/commit.json', dict(schema_version=1,
        completed_at=record['completed_at'], manifest_sha256=service.store.root.digest(f'jobs/{job_id}/public/manifest.json')))
    page = service.structures(job_id, limit=1)
    assert page['structures'][0]['truncated']
    assert response_size(page) <= service.cfg.response_bytes
    following = service.structures(job_id, offset=page['next_offset'])
    assert following['next_offset'] is None
    assert [r['structure_id'] for r in page['structures'] + following['structures']] == [r['structure_id'] for r in rows]


def test_recovery_unreserved_and_orphan_index(cfg):
    store = Store(cfg)
    store.readiness = 'ready'
    job = store.submit('molecule.png', 'molecule', str(uuid.uuid4()))
    # Simulate crash after snapshot but before job.json reservation.
    orphan = 'A' * 43
    store.root.mkdir('jobs/' + orphan)
    store.root.mkdir('jobs/' + orphan + '/input')
    store.root.atomic('jobs/' + orphan + '/input/partial', {})
    store.release()
    restarted = Store(cfg)
    try:
        restarted.recover()
        assert not (cfg.results / 'jobs' / orphan).exists()
        assert restarted.status(job['job_id'])['status'] == 'queued'
        request = restarted.load(job['job_id'])['request_id']
        restarted.root.unlink(f"jobs/{job['job_id']}/job.json")
        with pytest.raises(JobError, match='STORE_REQUIRES_REPAIR'):
            restarted.recover()
        with pytest.raises(JobError, match='JOB_UNAVAILABLE'):
            restarted.submit('molecule.png', 'molecule', request)
    finally:
        restarted.release()


def test_admission_cancel_and_write_failure_cleanup(service, monkeypatch):
    cancellation = threading.Event()
    cancellation.set()
    with pytest.raises(JobError, match='CANCELLED'):
        service.store.submit('molecule.png', 'molecule', str(uuid.uuid4()), cancellation)
    assert not list((service.cfg.results / 'jobs').iterdir())
    actual = service.store.root.atomic
    def fail(path, value):
        if path.endswith('job.json'):
            raise OSError(28, 'No space left on device')
        return actual(path, value)
    monkeypatch.setattr(service.store.root, 'atomic', fail)
    with pytest.raises(JobError, match='DISK_FULL'):
        submit(service)
    assert not list((service.cfg.results / 'jobs').iterdir())


def test_spawn_failure_releases_slot_and_stale_dispatch(cfg):
    class FailingOnce(FakePipeline):
        def extract(self, record, directory, context):
            if not self.calls:
                self.calls.append(record['job_id'])
                context.run(['/nonexistent/python'], directory, directory / 'logs/spawn.log')
            else:
                super().extract(record, directory, context)
    store = Store(cfg)
    service = Service(store, FailingOnce())
    service.start()
    try:
        wait_until(lambda: store.readiness == 'ready')
        failed = submit(service)['job_id']
        completed(service, failed)
        assert store.status(failed)['status'] == 'failed'
        second = submit(service)['job_id']
        completed(service, second)
        assert store.status(second)['status'] == 'completed'
        service.execute(second)
        service.execute(failed)
        assert service.pipeline.calls == [failed, second]
    finally:
        service.close()


def test_input_replacement_race_cannot_read_canary(service, tmp_path, monkeypatch):
    canary = tmp_path / 'secret.png'
    canary.write_bytes(b'CANARY')
    original = service.store.inputs.open
    def replaced(path, *args, **kwargs):
        fd = original(path, *args, **kwargs)
        source = service.cfg.inputs / path
        if not source.is_symlink():
            source.unlink()
            source.symlink_to(canary)
        return fd
    monkeypatch.setattr(service.store.inputs, 'open', replaced)
    with pytest.raises(JobError):
        submit(service)
    assert canary.read_bytes() == b'CANARY'
    assert not list((service.cfg.results / 'jobs').iterdir())


def test_growing_source_and_low_disk_preserve_results(service, monkeypatch):
    source = service.cfg.inputs / 'molecule.png'
    actual = shutil.disk_usage
    calls = []
    def usage(path):
        calls.append(1)
        if len(calls) == 2:
            with source.open('ab') as stream:
                stream.write(b'changed-during-copy')
        return actual(path)
    monkeypatch.setattr(shutil, 'disk_usage', usage)
    with pytest.raises(JobError, match='INPUT_CHANGED'):
        submit(service)
    assert not list((service.cfg.results / 'jobs').iterdir())
    monkeypatch.setattr(shutil, 'disk_usage', lambda _: SimpleDisk(free=0))
    with pytest.raises(JobError, match='DISK_FULL'):
        submit(service)


class SimpleDisk:
    def __init__(self, free):
        self.free = free


def test_capacity_status_and_unsupported_schema(cfg):
    store = Store(replace(cfg, max_queued=1))
    store.readiness = 'ready'
    try:
        assert store.server_status()['admission_available']
        record = store.submit('molecule.png', 'molecule', str(uuid.uuid4()))
        status = store.server_status()
        assert status['status'] == 'ready' and not status['admission_available']
        assert status['admission_error'] == 'QUEUE_FULL'
        store.cancel(record['job_id'])
        assert store.server_status()['admission_available']
    finally:
        store.close()
        store.release()


@pytest.mark.parametrize('after_commit', [False, True])
def test_publication_write_crash_boundary(cfg, monkeypatch, after_commit):
    store = Store(cfg)
    service = Service(store, FakePipeline())
    actual = store.root.atomic
    def interrupted(path, value):
        if path.endswith('/commit.json'):
            if after_commit:
                actual(path, value)
            raise OSError('injected publication interruption')
        return actual(path, value)
    monkeypatch.setattr(store.root, 'atomic', interrupted)
    service.start()
    try:
        wait_until(lambda: store.readiness == 'ready')
        job_id = submit(service)['job_id']
        completed(service, job_id)
        if after_commit:
            assert store.status(job_id)['status'] == 'completed'
            assert service.result(job_id)['summary']['total'] == 1
        else:
            assert store.status(job_id)['status'] == 'failed'
            assert 'artifacts' not in service.result(job_id)
        assert service.pipeline.calls == [job_id]
    finally:
        service.close()


def test_corrupt_job_does_not_hide_healthy_committed_results(cfg):
    store = Store(cfg)
    service = Service(store, FakePipeline())
    service.start()
    wait_until(lambda: store.readiness == 'ready')
    healthy = submit(service)['job_id']
    completed(service, healthy)
    broken = submit(service)['job_id']
    completed(service, broken)
    service.close()
    (cfg.results / f'jobs/{broken}/job.json').write_text('{truncated')
    reopened = Store(cfg)
    service = Service(reopened, FakePipeline())
    service.start()
    try:
        wait_until(lambda: reopened.readiness == 'failed')
        assert reopened.preparation_error == 'STORE_REQUIRES_REPAIR'
        assert service.result(healthy)['summary']['total'] == 1
        assert not reopened.server_status()['admission_available']
    finally:
        service.close()


def test_replaced_public_and_job_paths_never_read_canary(service, tmp_path):
    job_id = submit(service)['job_id']
    completed(service, job_id)
    canary = tmp_path / 'canary.txt'
    canary.write_text('PRIVATE CANARY')
    artifact = service.cfg.results / f'jobs/{job_id}/public/results.zip'
    artifact.unlink()
    artifact.symlink_to(canary)
    with pytest.raises(JobError, match='ARTIFACT_MISSING'):
        service.result(job_id)
    job = service.cfg.results / f'jobs/{job_id}'
    job.rename(job.with_name(job_id + '-saved'))
    job.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(JobError, match='CORRUPT_JOB'):
        service.result(job_id)
    assert canary.read_text() == 'PRIVATE CANARY'


def test_log_symlink_rejected_without_canary_write(cfg, tmp_path):
    directory = cfg.results / 'process'
    directory.mkdir()
    (directory / 'work').mkdir()
    canary = tmp_path / 'canary'
    canary.write_text('PRIVATE CANARY')
    (directory / 'logs').symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(OSError):
        Execution(time.monotonic() + 2).run([sys.executable, '-c', 'print("noise")'], directory, directory / 'logs/canary')
    assert canary.read_text() == 'PRIVATE CANARY'


def test_store_budget_reserves_queued_output_space(cfg):
    store = Store(replace(cfg, store_budget=3 * 1024**3 + 512 * 1024**2))
    store.readiness = 'ready'
    try:
        for _ in range(3):
            store.submit('molecule.png', 'molecule', str(uuid.uuid4()))
        with pytest.raises(JobError, match='STORE_FULL'):
            store.submit('molecule.png', 'molecule', str(uuid.uuid4()))
    finally:
        store.close()
        store.release()


def test_reservation_survives_post_replace_write_error(service, monkeypatch):
    import errno
    request = str(uuid.uuid4())
    actual = service.store.root.atomic
    def fail(path, value):
        actual(path, value)
        if path.endswith('/job.json') and value['status'] == 'queued':
            raise OSError(errno.ENOSPC, 'injected post-replace sync failure')
    with monkeypatch.context() as patch:
        patch.setattr(service.store.root, 'atomic', fail)
        with pytest.raises(JobError, match='DISK_FULL'):
            submit(service, request)
    original = service.store.index[request]
    (service.cfg.inputs / 'molecule.png').unlink()
    assert submit(service, request)['job_id'] == original
    completed(service, original)
    assert len(service.store.jobs) == 1
    assert service.pipeline.calls == [original]
