"""Local limits; paths are deployment configuration, never tool arguments."""
from dataclasses import dataclass
from pathlib import Path
import os


@dataclass(frozen=True)
class Settings:
    inputs: Path = Path('/inputs')
    results: Path = Path('/results')
    source: Path = Path('/opt/cmage')
    models: Path = Path('/models')
    model_mode: str = 'per_request'
    max_input: int = 25 * 1024**2
    max_pixels: int = 25_000_000
    max_pages: int = 20
    max_queued: int = 10
    max_records: int = 10_000
    store_budget: int = 10 * 1024**3
    job_budget: int = 1024**3
    min_free: int = 2 * 1024**3
    validation_timeout: float = 60
    preparation_timeout: float = 900
    job_timeout: float = 3600
    queue_timeout: float = 3600
    log_bytes: int = 1024**2
    response_bytes: int = 1024**2

    def __post_init__(self):
        if self.model_mode not in ('per_request', 'resident'):
            raise ValueError('Invalid CMAGE_MODEL_MODE')

    @classmethod
    def environment(cls):
        return cls(model_mode=os.environ.get('CMAGE_MODEL_MODE', 'per_request'), **{key: Path(os.environ['CMAGE_' + key.upper()])
                      for key in ('inputs', 'results', 'source', 'models')
                      if 'CMAGE_' + key.upper() in os.environ})


class JobError(Exception):
    def __init__(self, code, retryable=False):
        self.code, self.retryable = code, retryable
        super().__init__(code)

    def response(self):
        return dict(ok=False, error=dict(code=self.code, retryable=self.retryable))
