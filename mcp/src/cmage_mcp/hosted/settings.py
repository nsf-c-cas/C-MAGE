"""Hosted operating limits (plan §4.3); conservative service settings, not scientific limits."""
from dataclasses import dataclass, field
import os
from pathlib import Path
from urllib.parse import urlsplit


def _env(name, default, kind=str):
    return field(default_factory=lambda: kind(os.environ.get(name, default)))


def _list(name, default=''):
    return field(default_factory=lambda: tuple(v.strip() for v in os.environ.get(name, default).split(',') if v.strip()))


@dataclass(frozen=True)
class Settings:
    jobs: Path = _env('JOBS_DIR', '/data/jobs', Path)
    broker: str = _env('CELERY_BROKER_URL', 'redis://cmage-redis:6379/0')
    deployment: str = _env('CMAGE_DEPLOYMENT', 'local')            # local | production
    base_url: str = _env('PUBLIC_BASE_URL', 'http://localhost/cmage')
    ingress_prefix: str = _env('INGRESS_PREFIX', '/cmage')         # '' in production
    public_hostname: str = _env('PUBLIC_HOSTNAME', '')             # services.json hostname (production)
    upload_origins: tuple = _list('UPLOAD_ALLOWED_ORIGINS')
    mcp_hosts: tuple = _list('MCP_ALLOWED_HOSTS', 'localhost,127.0.0.1,cmage-mcp')
    mcp_origins: tuple = _list('MCP_ALLOWED_ORIGINS', 'http://localhost')
    # Science execution (same adapters as local Phase 1).
    source: Path = _env('CMAGE_SOURCE', '/opt/cmage', Path)
    models: Path = _env('CMAGE_MODELS', '/models', Path)
    model_mode: str = _env('CMAGE_MODEL_MODE', 'per_request')
    # Inputs and uploads.
    max_input: int = _env('MAX_UPLOAD_BYTES', str(25 * 1024**2), int)
    max_pixels: int = 25_000_000
    max_pdf_pixels: int = _env('MAX_PDF_TOTAL_PIXELS', '100000000', int)
    max_pages: int = 20
    create_ttl: float = _env('UPLOAD_CREATED_TTL_SECONDS', '120', float)
    upload_ttl: float = _env('UPLOAD_SESSION_SECONDS', '900', float)
    stall_timeout: float = _env('UPLOAD_STALL_SECONDS', '300', float)
    ready_ttl: float = _env('READY_INPUT_SECONDS', '3600', float)
    max_incomplete: int = _env('MAX_INCOMPLETE_UPLOADS', '20', int)
    max_live_uploads: int = _env('MAX_LIVE_UPLOADS', '100', int)
    validation_timeout: float = _env('VALIDATION_TIMEOUT_SECONDS', '60', float)
    validation_memory: int = _env('VALIDATION_MEMORY_BYTES', str(1024**3), int)
    # Jobs.
    max_queued: int = _env('MAX_QUEUED_JOBS', '10', int)
    max_records: int = _env('MAX_RECORDS', '10000', int)
    job_timeout: float = _env('JOB_TIMEOUT_SECONDS', '3600', float)
    queue_timeout: float = _env('QUEUE_TIMEOUT_SECONDS', '3600', float)
    grace: float = _env('CANCEL_GRACE_SECONDS', '10', float)
    cancel_poll: float = _env('CANCEL_POLL_SECONDS', '2', float)
    heartbeat_interval: float = _env('HEARTBEAT_SECONDS', '15', float)
    heartbeat_stale: float = _env('HEARTBEAT_STALE_SECONDS', '60', float)
    preparation_timeout: float = _env('PREPARATION_TIMEOUT_SECONDS', '900', float)
    store_budget: int = _env('STORE_BUDGET_BYTES', str(10 * 1024**3), int)
    job_budget: int = _env('JOB_BUDGET_BYTES', str(1024**3), int)
    min_free: int = _env('MIN_FREE_BYTES', str(2 * 1024**3), int)
    log_bytes: int = 1024**2
    response_bytes: int = 1024**2
    # Retention and maintenance.
    retention: float = _env('RESULT_RETENTION_SECONDS', '86400', float)
    records: float = _env('RECORD_RETENTION_SECONDS', '604800', float)
    interval: float = _env('CLEANUP_INTERVAL_SECONDS', '300', float)
    download_slots: int = _env('MAX_DOWNLOADS', '4', int)
    download_seconds: float = _env('DOWNLOAD_SECONDS', '300', float)

    def __post_init__(self):
        if self.model_mode != 'per_request':
            raise ValueError('Hosted supports only CMAGE_MODEL_MODE=per_request')
        if self.records <= self.retention or min(self.job_timeout, self.queue_timeout, self.retention,
                                                 self.interval, self.create_ttl, self.upload_ttl) <= 0:
            raise ValueError('Invalid timing settings')
        if min(self.max_queued, self.max_incomplete, self.max_live_uploads, self.download_slots) < 1:
            raise ValueError('Limits must be positive')
        if any('*' in v for v in self.mcp_hosts + self.mcp_origins):
            raise ValueError('Explicit MCP Host/Origin allowlists are required')
        object.__setattr__(self, 'origin', public_origin(self))

    @property
    def visibility_timeout(self):
        return int(self.job_timeout + self.grace + 600)


def public_origin(cfg):
    """Validate PUBLIC_BASE_URL once; upload/result URLs and CSP all derive from it (plan §14.5)."""
    url = urlsplit(cfg.base_url)
    if cfg.deployment not in ('local', 'production'):
        raise ValueError('CMAGE_DEPLOYMENT must be local or production')
    if url.scheme not in ('http', 'https') or not url.hostname or url.query or url.fragment or url.username:
        raise ValueError('PUBLIC_BASE_URL must be an absolute http(s) URL without query or credentials')
    if cfg.base_url.endswith('/'):
        raise ValueError('PUBLIC_BASE_URL must not end with a slash')
    if url.path != cfg.ingress_prefix:
        raise ValueError('PUBLIC_BASE_URL path must equal INGRESS_PREFIX')
    if cfg.deployment == 'production':
        if url.scheme != 'https':
            raise ValueError('Production PUBLIC_BASE_URL must use https')
        if not cfg.public_hostname or url.hostname != cfg.public_hostname:
            raise ValueError('PUBLIC_BASE_URL host must equal PUBLIC_HOSTNAME')
    return f'{url.scheme}://{url.netloc}'
