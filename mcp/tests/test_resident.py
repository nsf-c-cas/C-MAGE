from dataclasses import replace
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time
import uuid
import pytest
from cmage_mcp import resident
from cmage_mcp.config import JobError, Settings
from cmage_mcp.execution import Execution
from cmage_mcp.files import open_directory
from cmage_mcp.service import Service
from cmage_mcp.store import Store
from cmage_mcp.worker import PACKET_BYTES, receive, send
from conftest import FakePipeline, wait_until


@pytest.fixture
def fake_workers(monkeypatch):
    popen = resident.subprocess.Popen
    fixture = str(Path(__file__).with_name('resident_fixture.py'))
    def start(command, **kwargs):
        command = list(command)
        if 'cmage_mcp.worker' in command:
            index = command.index('cmage_mcp.worker')
            command[index - 1:index + 1] = [fixture]
        return popen(command, **kwargs)
    monkeypatch.setattr(resident.subprocess, 'Popen', start)


def context(seconds=10, **kwargs):
    return Execution(time.monotonic() + seconds, **kwargs)


def job(tmp_path, name, action='normal'):
    directory = tmp_path / name
    directory.mkdir()
    (directory / 'work').mkdir()
    (directory / 'logs').mkdir()
    (directory / 'work/input.json').write_text(json.dumps(dict(action=action)))
    return directory


@pytest.fixture
def pool(cfg, fake_workers):
    cfg = replace(cfg, model_mode='resident', log_bytes=1024)
    pool = resident.Residents(cfg, {'cxmolscribe': sys.executable})
    pool.prepare(context())
    try:
        yield pool
    finally:
        pool.close()


def test_worker_preloads_once_reuses_model_and_restores_cwd(pool, tmp_path):
    worker = pool.workers['cxmolscribe']
    pid = worker.metrics['pid']
    assert worker.metrics['model_loads'] == 1
    for name in ('first', 'second'):
        directory = job(tmp_path, name)
        worker.execute(directory, context())
        observed = json.loads((directory / 'work/observed.json').read_text())
        assert observed['pid'] == pid
        assert observed['tmp'] == str(directory / 'work')
        metrics = json.loads((directory / 'work/cxmolscribe-metrics.json').read_text())
        assert metrics['rss_scope'] == 'worker_lifetime'
    assert pool.healthy()


def test_noisy_worker_does_not_block_and_logs_are_bounded(pool, tmp_path):
    worker = pool.workers['cxmolscribe']
    directory = job(tmp_path, 'noise', 'noise')
    worker.execute(directory, context())
    assert (directory / 'logs/cxmolscribe.log').stat().st_size <= 1024
    worker.execute(job(tmp_path, 'next'), context())


@pytest.mark.parametrize('action,code', [('error', 'STAGE_FAILED'), ('delay', 'TIMEOUT'), ('disk', 'JOB_BUDGET')])
def test_failure_terminates_worker_and_replacement_handles_next_job(pool, tmp_path, action, code):
    worker = pool.workers['cxmolscribe']
    with pytest.raises(JobError, match=code):
        worker.execute(job(tmp_path, action, action), context(0.5, job_budget=8192))
    assert worker.process.poll() is not None
    pool.repair(context())
    replacement = pool.workers['cxmolscribe']
    assert replacement.metrics['pid'] != worker.metrics['pid']
    replacement.execute(job(tmp_path, 'next'), context())


def test_cancellation_stops_silent_command(pool, tmp_path):
    cancel = threading.Event()
    timer = threading.Timer(0.2, cancel.set)
    timer.start()
    try:
        with pytest.raises(JobError, match='CANCELLED'):
            pool.workers['cxmolscribe'].execute(job(tmp_path, 'delay', 'delay'), context(cancel=cancel))
    finally:
        timer.join()
    assert not pool.healthy()


def test_protocol_rejects_missing_or_extra_descriptors_and_oversized_packet(tmp_path):
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    fd = open_directory(tmp_path)
    try:
        send(left, {'a': 1})
        with pytest.raises(ValueError, match='WORKER_PROTOCOL'):
            receive(right, directory=True)
        send(left, {'a': 1}, fd)
        with pytest.raises(ValueError, match='WORKER_PROTOCOL'):
            receive(right)
        left.send(b' ' * (PACKET_BYTES + 1))
        with pytest.raises(ValueError, match='WORKER_PROTOCOL'):
            receive(right)
    finally:
        os.close(fd)
        left.close()
        right.close()


def test_directory_descriptor_survives_rename(tmp_path):
    directory = job(tmp_path, 'original')
    fd = open_directory(directory)
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        send(left, {'job_id': 'job'}, fd)
        directory.rename(tmp_path / 'renamed')
        directory.mkdir()
        _, received = receive(right, directory=True)
        try:
            out = os.open('marker', os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=received)
            os.close(out)
        finally:
            os.close(received)
        assert (tmp_path / 'renamed/marker').exists()
        assert not (directory / 'marker').exists()
    finally:
        os.close(fd)
        left.close()
        right.close()


def test_settings_validate_mode(monkeypatch):
    monkeypatch.setenv('CMAGE_MODEL_MODE', 'resident')
    assert Settings.environment().model_mode == 'resident'
    monkeypatch.setenv('CMAGE_MODEL_MODE', '')
    with pytest.raises(ValueError, match='CMAGE_MODEL_MODE'):
        Settings.environment()


class ResidentFakePipeline(FakePipeline):
    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self.residents = resident.Residents(cfg, {'cxmolscribe': sys.executable})

    def prepare(self, directory, context):
        self.residents.prepare(context)

    def extract(self, record, directory, context):
        (directory / 'work/input.json').write_text('{}')
        context.report('cxmolscribe')
        self.residents.workers['cxmolscribe'].execute(directory, context)
        super().extract(record, directory, context)


def test_service_idle_worker_loss_replacement_and_store_reopen(cfg, fake_workers):
    cfg = replace(cfg, model_mode='resident')
    store = Store(cfg)
    pipeline = ResidentFakePipeline(cfg)
    service = Service(store, pipeline)
    service.start()
    try:
        wait_until(lambda: store.readiness == 'ready')
        old = pipeline.residents.workers['cxmolscribe']
        os.kill(old.process.pid, 9)
        wait_until(lambda: pipeline.residents.workers['cxmolscribe'] is not old)
        wait_until(lambda: store.readiness == 'ready')
        assert store.server_status()['model_mode'] == 'resident'
        request = str(uuid.uuid4())
        record = store.submit('molecule.png', 'molecule', request)
        wait_until(lambda: store.status(record['job_id'])['status'] == 'completed')
    finally:
        service.close()
    assert all(w.process.poll() is not None for w in pipeline.residents.workers.values())
    reopened = Store(replace(cfg, model_mode='per_request'))
    try:
        reopened.recover()
        assert reopened.submit('molecule.png', 'molecule', request)['job_id'] == record['job_id']
    finally:
        reopened.release()


@pytest.mark.parametrize('failure', ['fail-', 'stall-'])
def test_partial_preparation_failure_reaps_earlier_workers(cfg, fake_workers, tmp_path, failure):
    (tmp_path / (failure + 'third')).touch()
    cfg = replace(cfg, source=tmp_path, model_mode='resident')
    pool = resident.Residents(cfg, {name: sys.executable for name in ('first', 'second', 'third')})
    with pytest.raises(JobError):
        pool.prepare(context(0.6))
    assert len(pool.workers) == 2
    assert all(w.process.poll() is not None for w in pool.workers.values())


def test_shutdown_interrupts_silent_inference(cfg, fake_workers):
    class Silent(ResidentFakePipeline):
        def extract(self, record, directory, context):
            (directory / 'work/input.json').write_text('{"action":"delay"}')
            context.report('cxmolscribe')
            self.residents.workers['cxmolscribe'].execute(directory, context)
    cfg = replace(cfg, model_mode='resident')
    store = Store(cfg)
    pipeline = Silent(cfg)
    service = Service(store, pipeline)
    service.start()
    wait_until(lambda: store.readiness == 'ready')
    record = store.submit('molecule.png', 'molecule', str(uuid.uuid4()))
    wait_until(lambda: store.status(record['job_id'])['stage'] == 'cxmolscribe')
    started = time.monotonic()
    service.close()
    assert time.monotonic() - started < 5
    assert pipeline.residents.workers['cxmolscribe'].process.poll() is not None
    reopened = Store(cfg)
    try:
        reopened.recover()
        assert reopened.status(record['job_id'])['status'] == 'cancelled'
    finally:
        reopened.release()


@pytest.mark.parametrize('shutdown', ['eof', 'sigterm'])
def test_real_stdio_shutdown_with_outstanding_command(cfg, monkeypatch, shutdown):
    import signal
    from conftest import Client
    monkeypatch.setenv('CMAGE_MODEL_MODE', 'resident')
    client = Client(cfg, command=[sys.executable, str(Path(__file__).with_name('resident_stdio_fixture.py'))])
    try:
        record = client.tool('submit_local_extraction', relative_path='molecule.png', input_kind='molecule',
                             request_id=str(uuid.uuid4()))
        wait_until(lambda: client.tool('get_job_status', job_id=record['job_id'])['stage'] == 'cxmolscribe')
        if shutdown == 'sigterm':
            client.process.send_signal(signal.SIGTERM)
        client.close()
        reopened = Store(cfg)
        try:
            reopened.recover()
            assert reopened.status(record['job_id'])['status'] == 'cancelled'
        finally:
            reopened.release()
    finally:
        if client.process.poll() is None:
            client.close(kill=True)


def test_worker_workspace_symlink_cannot_write_outside_results(cfg, fake_workers, tmp_path):
    external = tmp_path / 'canary'
    external.mkdir()
    (cfg.results / '.workers').symlink_to(external, target_is_directory=True)
    pool = resident.Residents(cfg, {'cxmolscribe': sys.executable})
    with pytest.raises(OSError):
        pool.prepare(context())
    assert not list(external.iterdir())


def test_current_reply_identity_mismatch_retires_worker(pool, tmp_path, monkeypatch):
    actual = resident.receive
    def stale(channel):
        value, fd = actual(channel)
        return value | {'job_id': 'previous-job'}, fd
    monkeypatch.setattr(resident, 'receive', stale)
    with pytest.raises(JobError, match='WORKER_PROTOCOL'):
        pool.workers['cxmolscribe'].execute(job(tmp_path, 'current'), context())
    assert pool.workers['cxmolscribe'].process.poll() is not None


def test_worker_loss_before_running_write_keeps_job_queued(cfg, fake_workers):
    cfg = replace(cfg, model_mode='resident')
    store = Store(cfg)
    store.readiness = 'ready'
    record = store.submit('molecule.png', 'molecule', str(uuid.uuid4()))
    pipeline = ResidentFakePipeline(cfg)
    service = Service(store, pipeline)
    try:
        service.execute(record['job_id'])
        assert store.status(record['job_id'])['status'] == 'queued'
        assert store.readiness == 'preparing'
        assert not pipeline.calls
    finally:
        store.close()
        store.release()


def test_failed_replacement_closes_admission_but_expires_queue(cfg, fake_workers, tmp_path):
    cfg = replace(cfg, model_mode='resident', source=tmp_path, preparation_timeout=1)
    store = Store(cfg)
    pipeline = ResidentFakePipeline(cfg)
    service = Service(store, pipeline)
    service.start()
    try:
        wait_until(lambda: store.readiness == 'ready')
        # Reserve directly while holding state, so dispatch cannot race with test setup.
        with store.state_lock:
            record = store.submit('molecule.png', 'molecule', str(uuid.uuid4()))
            value = store.load(record['job_id'])
            value['created_at'] = '1999-12-31T23:59:59+00:00'
            value['queue_deadline'] = '2000-01-01T00:00:00+00:00'
            store.save(value)
            (tmp_path / 'fail-cxmolscribe').touch()
            pipeline.residents.workers['cxmolscribe'].dead = True
            store.readiness = 'preparing'
        store.wake.set()
        wait_until(lambda: store.readiness == 'failed')
        wait_until(lambda: store.status(record['job_id'])['status'] == 'failed')
        assert store.status(record['job_id'])['error'] == 'QUEUE_TIMEOUT'
        assert not store.server_status()['admission_available']
    finally:
        service.close()


def test_renamed_job_still_obeys_disk_budget(pool, tmp_path, monkeypatch):
    actual = resident.send
    directory = job(tmp_path, 'original', 'disk')
    def renamed(channel, value, fd=None):
        directory.rename(tmp_path / 'moved')
        directory.mkdir()
        actual(channel, value, fd)
    monkeypatch.setattr(resident, 'send', renamed)
    with pytest.raises(JobError, match='JOB_BUDGET'):
        pool.workers['cxmolscribe'].execute(directory, context(job_budget=8192))
    assert (tmp_path / 'moved/work/file0').is_file()
    assert not list(directory.iterdir())


def test_preload_timeout_keeps_queries_responsive(cfg, fake_workers, tmp_path):
    cfg = replace(cfg, model_mode='resident', source=tmp_path, preparation_timeout=0.8)
    (tmp_path / 'stall-cxmolscribe').touch()
    store = Store(cfg)
    service = Service(store, ResidentFakePipeline(cfg))
    service.start()
    try:
        started = time.monotonic()
        assert store.server_status()['status'] == 'preparing'
        with pytest.raises(JobError, match='NOT_READY'):
            store.submit('molecule.png', 'molecule', str(uuid.uuid4()))
        assert time.monotonic() - started < 0.5
        wait_until(lambda: store.readiness == 'failed')
        assert store.preparation_error == 'TIMEOUT'
    finally:
        service.close()


def test_queue_maintenance_write_failure_keeps_server_queryable(cfg, monkeypatch):
    store = Store(cfg)
    service = Service(store, FakePipeline())
    def fail():
        raise OSError('test queue record write failure')
    monkeypatch.setattr(service, 'maintenance', fail)
    service.start()
    try:
        wait_until(lambda: store.readiness == 'failed')
        assert service.thread.is_alive()
        assert store.server_status()['error'] == 'STORE_REQUIRES_REPAIR'
    finally:
        service.close()


def test_real_stdio_owner_crash_preserves_lease_and_does_not_replay(cfg, monkeypatch):
    from conftest import Client
    monkeypatch.setenv('CMAGE_MODEL_MODE', 'resident')
    client = Client(cfg, command=[sys.executable, str(Path(__file__).with_name('resident_stdio_fixture.py'))])
    request = str(uuid.uuid4())
    try:
        first = client.tool('submit_local_extraction', relative_path='molecule.png', input_kind='molecule', request_id=request)
        wait_until(lambda: client.tool('get_job_status', job_id=first['job_id'])['stage'] == 'cxmolscribe')
        second = client.tool('submit_local_extraction', relative_path='molecule.png', input_kind='molecule', request_id=str(uuid.uuid4()))
        client.close(kill=True)
        def lease_available():
            try:
                store = Store(cfg)
            except JobError as error:
                assert error.code == 'STORE_IN_USE'
                return False
            store.release()
            return True
        wait_until(lease_available)
        store = Store(cfg)
        try:
            store.recover()
            (cfg.inputs / 'molecule.png').unlink()
            existing = store.submit('molecule.png', 'molecule', request)
            assert existing['job_id'] == first['job_id']
            assert existing['error'] == 'WORKER_LOST'
            assert store.status(second['job_id'])['status'] == 'queued'
        finally:
            store.release()
    finally:
        if client.process.poll() is None:
            client.close(kill=True)


def test_required_worker_loss_after_running_write_fails_once(cfg, fake_workers):
    class LoseOnce(ResidentFakePipeline):
        lost = False
        def extract(self, record, directory, context):
            if not self.lost:
                self.lost = True
                self.residents.workers['cxmolscribe'].dead = True
            super().extract(record, directory, context)
    cfg = replace(cfg, model_mode='resident')
    store = Store(cfg)
    pipeline = LoseOnce(cfg)
    service = Service(store, pipeline)
    service.start()
    try:
        wait_until(lambda: store.readiness == 'ready')
        first = store.submit('molecule.png', 'molecule', str(uuid.uuid4()))
        wait_until(lambda: store.status(first['job_id'])['status'] == 'failed')
        assert store.status(first['job_id'])['error'] == 'WORKER_LOST'
        assert not (cfg.results / 'jobs' / first['job_id'] / 'work/observed.json').exists()
        wait_until(lambda: store.readiness == 'ready')
        second = store.submit('molecule.png', 'molecule', str(uuid.uuid4()))
        wait_until(lambda: store.status(second['job_id'])['status'] == 'completed')
        assert pipeline.calls == [second['job_id']]
    finally:
        service.close()
