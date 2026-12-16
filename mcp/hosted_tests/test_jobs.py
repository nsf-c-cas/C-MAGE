"""Submission, worker execution path, recovery and expiry (plan §6, §6.1, §12.2, §12.3, §13.1, §14.2)."""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
import pytest
from conftest import FakePipeline, all_text, beat, jpeg, pdf, png, uploaded, wait_until
from cmage_mcp.config import JobError
from cmage_mcp.hosted import maintenance, worker
from cmage_mcp.hosted.store import epoch, stamp


def rid():
    return str(uuid.uuid4())


def run(store, job_id, pipeline=None):
    return worker.execute_job(store.cfg, job_id, 'test', pipeline or FakePipeline())


def test_submit_retry_and_input_binding(service, store, sender, ready_input):
    first = service.submit(ready_input, 'figure', rid())
    assert first['status'] == 'queued' and not first['reused'] and sender.sent == [first['job_id']]
    beat(store, fresh=False)  # response lost, then the worker stops: the reservation still resolves
    again = service.submit(ready_input, 'figure', rid())
    assert again['job_id'] == first['job_id'] and again['reused']
    with pytest.raises(JobError, match='INPUT_KIND_CONFLICT'):
        service.submit(ready_input, 'molecule', rid())
    record = store.load(first['job_id'])
    assert record['input_id'] == ready_input and (store.job_dir(first['job_id']) / record['input_file']).is_file()
    assert 'filename' not in json.dumps(record) and 'filename' not in json.dumps(store.load_upload(ready_input))


def test_submit_rejections_keep_input_ready(service, store, client):
    created = service.create_upload('a.pdf', 10, 'application/pdf', service.ui_version)
    with pytest.raises(JobError, match='UPLOAD_INCOMPLETE'):
        service.submit(created['input_id'], 'pdf', rid())
    created, _ = uploaded(service, client, pdf(), media='application/pdf', name='a.pdf')
    with pytest.raises(JobError, match='INPUT_KIND_MISMATCH'):
        service.submit(created['input_id'], 'molecule', rid())
    beat(store, fresh=False)
    with pytest.raises(JobError) as error:
        service.submit(created['input_id'], 'pdf', rid())
    assert error.value.code == 'SERVICE_UNAVAILABLE' and error.value.retryable
    beat(store)
    (store.root / '.drain').write_text('{"schema_version": 1}')
    with pytest.raises(JobError, match='SERVICE_DRAINING'):
        service.submit(created['input_id'], 'pdf', rid())
    (store.root / '.drain').unlink()
    assert store.load_upload(created['input_id'])['status'] == 'ready'
    with pytest.raises(JobError) as bad:
        service.submit(created['input_id'], 'pdf', 'not-a-uuid')
    assert bad.value.field == 'request_id'
    with pytest.raises(JobError, match='INPUT_NOT_FOUND'):
        service.submit('B' * 43, 'pdf', rid())


def test_queue_full(tmp_path, sender):
    from conftest import make_cfg
    from cmage_mcp.hosted.service import Service
    from cmage_mcp.hosted.store import Store
    store = Store(make_cfg(tmp_path, max_queued=1))
    beat(store)
    service = Service(store, send=sender, ui_version='v')
    ids = []
    for _ in range(2):
        created = store.create_upload('a.png', len(png()), 'image/png')
        store.begin_put(created['input_id'], created['upload_token'])
        directory = store.upload_dir(created['input_id'])
        (directory / 'input.png').write_bytes(png())
        import hashlib
        store.mark_ready(created['input_id'], 'input.png', len(png()), hashlib.sha256(png()).hexdigest(), 'image/png')
        ids.append(created['input_id'])
    service.submit(ids[0], 'figure', rid())
    with pytest.raises(JobError, match='QUEUE_FULL'):
        service.submit(ids[1], 'figure', rid())
    assert store.load_upload(ids[1])['status'] == 'ready'


def test_interrupted_claim_recovers_same_job(service, store, ready_input):
    meta = store.load_upload(ready_input)
    meta.update(status='claiming', job_id='J' * 43, input_kind='figure', request_id=rid(), claimed_at=stamp(time.time()))
    store.save_upload(meta)  # crash right after the reservation, before any byte moved
    maintenance.tick(store)
    record = store.load('J' * 43)
    assert record['status'] == 'queued' and store.load_upload(ready_input)['status'] == 'claimed'
    assert service.submit(ready_input, 'figure', rid())['job_id'] == 'J' * 43


def test_lost_input_fails_instead_of_running(service, store, ready_input):
    meta = store.load_upload(ready_input)
    (store.upload_dir(ready_input) / meta['stored_name']).unlink()
    meta.update(status='claiming', job_id='K' * 43, input_kind='figure', request_id=rid(), claimed_at=stamp(time.time()))
    store.save_upload(meta)
    maintenance.tick(store)
    assert store.load('K' * 43)['error']['code'] == 'INPUT_LOST'


def test_dispatch_failure_is_resent_with_same_job(service, store, sender, ready_input):
    sender.fail = True
    result = service.submit(ready_input, 'figure', rid())
    assert result['dispatch_pending'] and store.load(result['job_id'])['dispatch_state'] == 'uncertain'
    sender.fail = False
    record = store.load(result['job_id'])
    record['last_dispatch'] = 0
    store.save(record)
    from cmage_mcp.hosted import tasks
    original, sent = tasks.app.send_task, []
    tasks.app.send_task = lambda name, args, task_id, retry: sent.append((args, task_id))
    try:
        maintenance.tick(store)
    finally:
        tasks.app.send_task = original
    assert sent == [([result['job_id'], 1], record['task_id'])]
    assert store.load(result['job_id'])['dispatch_state'] == 'confirmed'


def test_worker_completes_and_publishes(service, store, client, ready_input):
    job_id = service.submit(ready_input, 'figure', rid())['job_id']
    pipeline = FakePipeline()
    assert run(store, job_id, pipeline) == 'completed'
    assert run(store, job_id, pipeline) == 'completed' and pipeline.calls == [job_id]  # duplicate delivery
    record = store.load(job_id)
    assert record['status'] == 'completed' and record['expires_at'] and set(record['stage_seconds'])
    assert store.publication(record, full=True)
    result = service.result(job_id)
    assert result['summary']['total'] == 1 and result['preview'][0]['CXSMILES'] == 'CCO'
    assert 'crop' not in result['preview'][0]
    assert result['artifacts']['results.zip'] == f'http://localhost/cmage/results/{job_id}/results.zip'
    page = service.structures(job_id, 'high', 0, 5)
    assert page['total_filtered'] == 1 and not page['has_more']
    download = client.get(f'/results/{job_id}/structures.json')
    assert download.status_code == 200 and download.headers['cache-control'] == 'no-store'
    assert download.headers['x-content-type-options'] == 'nosniff' and download.headers['content-disposition'] == 'inline; filename="structures.json"'
    assert json.loads(download.content)['structures'][0]['CXSMILES'] == 'CCO'
    head = client.head(f'/results/{job_id}/results.zip')
    assert head.status_code == 200 and head.content == b''
    assert head.headers['content-disposition'] == 'attachment; filename="results.zip"'
    for path in (f'/results/{job_id}/manifest.json', f'/results/{job_id}/crops', f'/results/{job_id}/..%2Fjob.json',
                 '/results/short/results.zip'):
        assert client.get(path).status_code == 404
    with pytest.raises(JobError) as bad:
        service.structures(job_id, 'all', 0, '12')
    assert bad.value.field == 'limit'


def test_cancel_queued_and_running(service, store, ready_input, client):
    job_id = service.submit(ready_input, 'figure', rid())['job_id']
    cancelled = service.cancel(job_id)
    assert cancelled['cancel_accepted'] and cancelled['status'] == 'cancelled'
    assert run(store, job_id) == 'cancelled'  # delayed delivery after cancellation never runs
    created, _ = uploaded(service, client, png(size=(20, 20)))
    job_id = service.submit(created['input_id'], 'figure', rid())['job_id']
    outcome = {}
    thread = threading.Thread(target=lambda: outcome.update(r=run(store, job_id, FakePipeline(delay=30))))
    thread.start()
    wait_until(lambda: store.load(job_id)['stage'] == 'cxmolscribe')
    started = time.monotonic()
    assert service.cancel(job_id)['status'] == 'cancelling'
    thread.join(15)
    assert outcome['r'] == 'cancelled' and time.monotonic() - started < 10  # seen within the poll interval
    record = store.load(job_id)
    assert record['status'] == 'cancelled' and not (store.job_dir(job_id) / 'public').exists()
    assert not service.cancel(job_id)['cancel_accepted']


def test_queue_timeout_never_runs(service, store, ready_input):
    job_id = service.submit(ready_input, 'figure', rid())['job_id']
    record = store.load(job_id)
    record['queue_deadline'] = stamp(time.time() - 1)
    store.save(record)
    pipeline = FakePipeline()
    assert run(store, job_id, pipeline) == 'failed' and pipeline.calls == []
    assert store.load(job_id)['error']['code'] == 'QUEUE_TIMEOUT'


class BrokenManifest(FakePipeline):
    def extract(self, record, directory, context):
        super().extract(record, directory, context)
        (directory / 'staging/structures.csv').write_text('tampered')


def test_unverified_artifacts_are_not_published(service, store, ready_input):
    job_id = service.submit(ready_input, 'figure', rid())['job_id']
    assert run(store, job_id, BrokenManifest()) == 'failed'
    record = store.load(job_id)
    assert record['error']['code'] == 'PUBLICATION_FAILED'
    assert not (store.job_dir(job_id) / 'public').exists() and not (store.job_dir(job_id) / 'staging').exists()
    assert service.result(job_id)['status'] == 'failed' and 'artifacts' not in service.result(job_id)


def test_crash_between_rename_and_commit_publishes_nothing(service, store, ready_input, monkeypatch):
    job_id = service.submit(ready_input, 'figure', rid())['job_id']
    from cmage_mcp.files import Root
    original = Root.atomic

    def fail_commit(self, path, value):
        if path.endswith('commit.json'):
            raise OSError('disk gone')
        return original(self, path, value)
    monkeypatch.setattr(Root, 'atomic', fail_commit)
    assert run(store, job_id) == 'failed'
    assert not (store.job_dir(job_id) / 'public').exists()


def test_commit_survives_failed_record_write(service, store, ready_input, monkeypatch):
    job_id = service.submit(ready_input, 'figure', rid())['job_id']
    monkeypatch.setattr(worker, 'complete', lambda *a: (_ for _ in ()).throw(OSError('record write failed')))
    with pytest.raises(OSError):
        run(store, job_id)  # the failure path's own completion also fails: the job stays running
    monkeypatch.undo()
    assert store.load(job_id)['status'] == 'running'
    worker.reconcile(store)
    assert store.load(job_id)['status'] == 'completed'


def test_reconcile_waits_for_live_lease_then_marks_lost(service, store, ready_input):
    job_id = service.submit(ready_input, 'figure', rid())['job_id']
    record = store.load(job_id)
    record.update(status='running', stage='decimer', started_at=stamp(time.time()))
    store.save(record)
    # A surviving science child of a dead worker still holds the execution lease.
    holder = subprocess.Popen([sys.executable, '-c', f'''
import sys, time
from cmage_mcp.hosted.store import Store
from conftest import make_cfg
from pathlib import Path
store = Store(make_cfg(Path({str(store.root.parent)!r})))
with store.lock("execution", {job_id!r}):
    print("held", flush=True); time.sleep(30)
'''], cwd=os.path.dirname(__file__), stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == 'held'
        with pytest.raises(RuntimeError):
            worker.reconcile(store)
        assert run(store, job_id) == 'busy'
        assert store.load(job_id)['status'] == 'running'
    finally:
        holder.kill()
        holder.wait()
    worker.reconcile(store)
    assert store.load(job_id)['error']['code'] == 'WORKER_LOST'
    assert run(store, job_id) == 'failed'  # redelivery after start never reruns science


class Failing(FakePipeline):
    def extract(self, record, directory, context):
        context.report('decimer')
        context.run([sys.executable, '-c', 'import sys; sys.exit(137)'], directory, directory / 'logs/x.log')


def test_resource_limit_needs_oom_evidence(service, store, client, monkeypatch):
    counts = iter([3, 3])
    monkeypatch.setattr(worker, 'oom_kills', lambda: next(counts))
    created, _ = uploaded(service, client, png())
    job_id = service.submit(created['input_id'], 'figure', rid())['job_id']
    run(store, job_id, Failing())
    assert store.load(job_id)['error']['code'] == 'STAGE_FAILED'  # exit 137 alone is not OOM evidence
    counts = iter([3, 4])
    monkeypatch.setattr(worker, 'oom_kills', lambda: next(counts))
    created, _ = uploaded(service, client, png(size=(18, 18)))
    job_id = service.submit(created['input_id'], 'figure', rid())['job_id']
    run(store, job_id, Failing())
    assert store.load(job_id)['error']['code'] == 'RESOURCE_LIMIT'


def test_expiry_hides_everything_even_without_maintenance(service, store, client, ready_input):
    canary = 'CANARY-' + uuid.uuid4().hex
    pipeline = FakePipeline(rows=[dict(structure_id='s000001', CXSMILES=canary, confidence=0.5, confidence_class='low',
                                       provenance={}, warnings=[], crop='crops/s000001.png', prediction=None)])
    job_id = service.submit(ready_input, 'figure', rid())['job_id']
    run(store, job_id, pipeline)
    assert canary in json.dumps(service.result(job_id))
    record = store.load(job_id)
    record['expires_at'] = stamp(time.time() - 1)  # clock moved; maintenance has not run
    store.save(record)
    for result in (service.status(job_id), service.result(job_id), service.structures(job_id),
                   service.open_ui(job_id)):
        text = json.dumps(result)
        assert canary not in text and 'expired' in text and 'artifacts' not in text and 'stage' not in result
    for name in ('structures.json', 'results.zip'):
        assert client.get(f'/results/{job_id}/{name}').status_code == 404
        assert client.head(f'/results/{job_id}/{name}').status_code == 404
    assert canary.encode() in all_text(store.job_dir(job_id))  # files still exist until cleanup
    maintenance.tick(store)
    assert canary.encode() not in all_text(store.root)
    assert store.load(job_id)['files_deleted']
    assert service.submit(ready_input, 'figure', rid())['job_id'] == job_id  # no new computation
    record = store.load(job_id)
    record['finished_at'] = stamp(time.time() - store.cfg.records - 1)
    store.save(record)
    maintenance.tick(store)
    assert not store.job_dir(job_id).exists() and store.load_claim(ready_input) is None


def test_download_slots(service, store, client, ready_input):
    job_id = service.submit(ready_input, 'figure', rid())['job_id']
    run(store, job_id)
    from cmage_mcp.hosted import http
    results = http.Results(store)
    results.slots = store.cfg.download_slots
    import asyncio
    from starlette.requests import Request
    request = Request(dict(type='http', method='GET', path_params=dict(job_id=job_id, name='results.zip'),
                           headers=[], query_string=b''))
    assert asyncio.run(results(request)).status_code == 429


def test_corrupt_and_unknown_records_are_isolated(service, store, client, ready_input):
    job_id = service.submit(ready_input, 'figure', rid())['job_id']
    run(store, job_id)
    (store.root / ('Z' * 43)).mkdir()
    (store.root / ('Z' * 43) / 'job.json').write_text('{"schema_version": 99}')
    (store.root / ('Y' * 43)).mkdir()
    (store.root / ('Y' * 43) / 'job.json').write_text('{not json')
    maintenance.tick(store)
    worker.reconcile(store)
    assert service.status(job_id)['status'] == 'completed'
    with pytest.raises(JobError, match='RECORD_CORRUPT'):
        service.status('Z' * 43)


def test_jpeg_molecule_input_round_trip(service, store, client):
    created, response = uploaded(service, client, jpeg(), media='image/jpeg', name='m.jpeg')
    job_id = service.submit(created['input_id'], 'molecule', rid())['job_id']
    assert store.load(job_id)['input_file'] == 'input/input.jpg'


def test_records_carry_no_science_or_names(service, store, client, ready_input):
    job_id = service.submit(ready_input, 'figure', rid())['job_id']
    run(store, job_id)
    for path in (store.job_dir(job_id) / 'job.json', store.root / 'claims' / (ready_input + '.json')):
        text = path.read_text()
        assert 'CCO' not in text and 'a.png' not in text
    assert epoch(store.load(job_id)['expires_at']) - epoch(store.load(job_id)['finished_at']) == store.cfg.retention
