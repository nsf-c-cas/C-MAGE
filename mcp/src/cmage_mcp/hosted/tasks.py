"""Single-slot Celery dispatch. Messages carry only job_id and a schema version (plan §13.1, §15.4)."""
import os
import time
from celery import Celery
from ..config import JobError
from .store import SCHEMA

TIMEOUT = float(os.environ.get('JOB_TIMEOUT_SECONDS', '3600')) + float(os.environ.get('CANCEL_GRACE_SECONDS', '10'))
VISIBILITY = int(TIMEOUT) + 600  # longer than any execution so messages are not redelivered mid-run
app = Celery('cmage', broker=os.environ.get('CELERY_BROKER_URL', 'redis://cmage-redis:6379/0'))
app.conf.update(task_acks_late=True, task_reject_on_worker_lost=True, worker_prefetch_multiplier=1,
                task_ignore_result=True, result_backend=None, broker_connection_timeout=2,
                broker_connection_retry_on_startup=True, worker_hijack_root_logger=False,
                broker_transport_options={'visibility_timeout': VISIBILITY, 'socket_timeout': 2,
                                          'socket_connect_timeout': 2},
                task_serializer='json', accept_content=['json'])


def dispatch(store, record):
    """Send the same task id again after an uncertain send; the execution lock removes duplicates."""
    job_id = record['job_id']
    with store.lock('dispatch', job_id):
        with store.lock('state', job_id):
            current = store.load(job_id)
            if current['status'] != 'queued':
                return current
        try:
            app.send_task('cmage.execute', args=[job_id, SCHEMA], task_id=current['task_id'], retry=False)
            sent = 'confirmed'
        except Exception:
            sent = 'uncertain'
        with store.lock('state', job_id):
            current = store.load(job_id)
            current['last_dispatch'] = time.time()
            if current['status'] == 'queued':
                current['dispatch_state'] = sent
            store.save(current)
            return current


@app.task(name='cmage.execute')
def execute(job_id, schema_version=SCHEMA):
    from .settings import Settings
    from .worker import execute_job
    if schema_version != SCHEMA:
        raise JobError('RECORD_CORRUPT')  # reject unknown message formats without touching records
    execute_job(Settings(), job_id, os.environ['CMAGE_WORKER_INCARNATION'])
