"""SDK-independent hosted tool logic. Arguments arrive untyped and are checked here (plan §2.3, §12.1)."""
from ..config import JobError
from ..files import Root
from ..results import page_structures
from .store import MESSAGES, PUBLIC, UUID, ArgumentError, require_id
from .tasks import dispatch

MEDIA_ALIASES = {'application/pdf': 'application/pdf', 'image/png': 'image/png',
                 'image/jpeg': 'image/jpeg', 'image/jpg': 'image/jpeg', 'image/pjpeg': 'image/jpeg'}
PREVIEW_ROWS = 10


def strict_int(value, field, low, high=None):
    if type(value) is not int or value < low or (high is not None and value > high):
        raise ArgumentError(field)
    return value


def choice(value, field, options):
    if type(value) is not str or value not in options:
        raise ArgumentError(field)
    return value


def row_text(row):
    """Public row view: no crop/prediction paths (per-row images exist only inside results.zip)."""
    return {key: row.get(key) for key in ('structure_id', 'CXSMILES', 'confidence', 'confidence_class',
                                          'provenance', 'warnings')}


class Service:
    def __init__(self, store, send=dispatch, ui_version=None):
        self.store, self.cfg, self.send, self.ui_version = store, store.cfg, send, ui_version

    def url(self, job_id, name):
        return f'{self.cfg.base_url}/results/{job_id}/{name}'

    # -- UI-only -------------------------------------------------------------
    def create_upload(self, filename, size_bytes, media_type, ui_version):
        if type(ui_version) is not str or len(ui_version) > 64:
            raise ArgumentError('ui_version')
        if ui_version != self.ui_version:
            raise JobError('UNSUPPORTED_UI_VERSION')
        if type(filename) is not str or not 1 <= len(filename) <= 255 or any(ord(c) < 32 or ord(c) == 127 for c in filename):
            raise ArgumentError('filename')
        strict_int(size_bytes, 'size_bytes', 1)
        if size_bytes > self.cfg.max_input:
            raise JobError('FILE_TOO_LARGE')
        if type(media_type) is not str:
            raise ArgumentError('media_type')
        media_type = MEDIA_ALIASES.get(media_type.lower())
        if media_type is None:
            raise JobError('UNSUPPORTED_MEDIA_TYPE')
        return self.store.create_upload(filename, size_bytes, media_type)

    # -- conversation and UI -------------------------------------------------
    def open_ui(self, job_id=None):
        result = dict(ok=True, ui='opened', job_id=None, upload_limits=dict(
            max_bytes=self.cfg.max_input, max_pages=self.cfg.max_pages, max_pixels=self.cfg.max_pixels,
            formats=['application/pdf', 'image/png', 'image/jpeg']))
        if job_id is not None:
            result.update(job_id=require_id(job_id), job=self.status(job_id))
        return result

    def submit(self, input_id, input_kind, request_id):
        require_id(input_id, 'input_id')
        choice(input_kind, 'input_kind', ('pdf', 'figure', 'molecule'))
        if type(request_id) is not str or not UUID.fullmatch(request_id.lower()):
            raise ArgumentError('request_id')
        job_id, reused = self.store.submit(input_id, input_kind, request_id.lower())
        record = self.store.query(job_id)
        dispatch_pending = False
        if record['status'] == 'queued' and record['dispatch_state'] != 'confirmed':
            record = self.send(self.store, record)
            dispatch_pending = record['status'] == 'queued' and record['dispatch_state'] != 'confirmed'
        return dict(ok=True, job_id=job_id, status='expired' if self.store.expired(record) else record['status'],
                    reused=reused, dispatch_pending=dispatch_pending)

    def status(self, job_id):
        record = self.store.query(require_id(job_id))
        error = record['error'] and dict(code=record['error']['code'],
                                         message=MESSAGES.get(record['error']['code'], ''))
        result = dict(ok=True, job_id=job_id, status=record['status'], created_at=record['created_at'],
                      finished_at=record['finished_at'], expires_at=record['expires_at'], error=error)
        if record['status'] != 'expired':  # after expiry only minimal state and timestamps (§13.1)
            result.update(stage=record['stage'], started_at=record['started_at'], input_kind=record['input_kind'],
                          cancel_requested=record['cancel_requested'],
                          worker_available=self.store.worker_available())
        return result

    def _published(self, job_id):
        """Expiry is judged when the request is accepted; failures expose nothing (§12.4, §13.1)."""
        status = self.status(job_id)
        if status['status'] != 'completed':
            return status, None
        record = self.store.query(job_id)
        if not self.store.publication(record):
            raise JobError('ARTIFACT_MISSING')
        return status, self.store.manifest(record)

    def result(self, job_id):
        status, manifest = self._published(job_id)
        if manifest is None:
            return status
        preview = self._page(job_id, manifest, 'all', 0, PREVIEW_ROWS, self.cfg.response_bytes // 2)
        return status | dict(summary=manifest['summary'], warnings=manifest['warnings'],
                             preview=preview['structures'], preview_truncated=preview['has_more'],
                             artifacts={name: self.url(job_id, name) for name in PUBLIC if name in manifest['files']},
                             note='Confidence is a model score, not a probability of correctness. '
                                  'Links and results expire at expires_at.')

    def structures(self, job_id, confidence_class='all', offset=0, limit=20):
        require_id(job_id)
        choice(confidence_class, 'confidence_class', ('all', 'high', 'low', 'invalid'))
        strict_int(offset, 'offset', 0)
        strict_int(limit, 'limit', 1, 100)
        status, manifest = self._published(job_id)
        if manifest is None:
            return status
        return self._page(job_id, manifest, confidence_class, offset, limit, self.cfg.response_bytes)

    def _page(self, job_id, manifest, confidence_class, offset, limit, budget):
        root = Root(self.store.root)
        try:
            return page_structures(root, job_id + '/public', job_id, manifest, confidence_class, offset, limit,
                                   budget, row_text, self.url(job_id, 'structures.json'))
        except (OSError, KeyError, ValueError):
            raise JobError('ARTIFACT_MISSING') from None  # deleted or damaged after the expiry check
        finally:
            root.close()

    def cancel(self, job_id):
        return self.store.cancel(require_id(job_id))

