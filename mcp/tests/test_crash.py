"""Kill a real stdio owner; verify lease safety and durable recovery."""
import uuid
from cmage_mcp.config import JobError
from cmage_mcp.store import Store
from conftest import Client, wait_until




def test_crash_running_queued_recovery_and_response_loss(cfg):
    client = Client(cfg, delay='20')
    request = str(uuid.uuid4())
    first = client.tool('submit_local_extraction', relative_path='molecule.png', input_kind='molecule', request_id=request)
    wait_until(lambda: client.tool('get_job_status', job_id=first['job_id'])['status'] == 'running')
    second = client.tool('submit_local_extraction', relative_path='molecule.png', input_kind='molecule', request_id=str(uuid.uuid4()))
    assert second['status'] == 'queued'
    client.close(kill=True)
    # The dying science process retains the lease briefly; wait for actual ownership release.
    def released():
        try:
            store = Store(cfg)
        except JobError as error:
            assert error.code == 'STORE_IN_USE'
            return False
        store.release()
        return True
    wait_until(released)
    (cfg.inputs / 'molecule.png').unlink()
    restarted = Client(cfg)
    try:
        retry = restarted.tool('submit_local_extraction', relative_path='molecule.png', input_kind='molecule', request_id=request)
        assert retry['job_id'] == first['job_id']
        assert retry['error'] == 'WORKER_LOST'
        assert retry['status'] == 'failed'
        wait_until(lambda: restarted.tool('get_job_status', job_id=second['job_id'])['status'] == 'completed')
    finally:
        restarted.close()
