"""Shared cancellable execution context and bounded subprocess supervisor."""
from dataclasses import dataclass, field
import os
from pathlib import Path
import resource
import selectors
import signal
import subprocess
import sys
import threading
import time
from .config import JobError
from .files import Root, open_directory


def child_limits():
    resource.setrlimit(resource.RLIMIT_FSIZE, (1024**3, 1024**3))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


@dataclass
class Execution:
    deadline: float
    cancel: threading.Event = field(default_factory=threading.Event)
    report: object = lambda stage: None
    lease_fd: int | None = None
    job_budget: int = 1024**3
    log_bytes: int = 1024**2
    stopping: threading.Event | None = None

    def check(self):
        if self.cancel.is_set() or (self.stopping is not None and self.stopping.is_set()):
            raise JobError('CANCELLED')
        if time.monotonic() >= self.deadline:
            raise JobError('TIMEOUT')

    def run(self, command, cwd, log, env=None):
        self.check()
        started = time.monotonic()
        # cwd is pinned by a directory descriptor, never re-resolved after spawn.
        cwd_fd = open_directory(cwd)
        root = Root.from_fd(cwd_fd, cwd)
        inherited = tuple(fd for fd in (cwd_fd, self.lease_fd) if fd is not None)
        child_env = science_environment(cwd, cwd_fd, env)
        process = None
        try:
            process = subprocess.Popen([sys.executable, '-m', 'cmage_mcp.child', str(cwd_fd), str(os.getpid()), *command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, env=child_env,
                                       pass_fds=inherited, start_new_session=True)
            # Open logs exclusively; an existing symlink must never be followed.
            with os.fdopen(root.open(log.relative_to(cwd).as_posix(), os.O_WRONLY | os.O_CREAT | os.O_EXCL), 'wb') as output:
                selector = selectors.DefaultSelector()
                selector.register(process.stdout, selectors.EVENT_READ)
                written = 0
                try:
                    while True:
                        self.check()
                        if directory_bytes(cwd) > self.job_budget:
                            raise JobError('JOB_BUDGET')
                        for key, _ in selector.select(0.1):
                            chunk = os.read(key.fd, 65536)
                            if not chunk:
                                selector.unregister(key.fileobj)
                                continue
                            remaining = max(0, self.log_bytes - written)
                            output.write(chunk[:remaining])
                            written += min(len(chunk), remaining)
                        if process.poll() is not None and not selector.get_map():
                            break
                finally:
                    selector.close()
            self.check()
            if process.returncode:
                raise JobError('STAGE_FAILED')
        finally:
            if process is not None:
                # Also kill surviving descendants after the stage leader exits.
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.stdout.close()
            root.close()
            os.close(cwd_fd)
        return dict(seconds=round(time.monotonic() - started, 3))


def directory_bytes(path, dir_fd=None):
    total = 0
    for _, _, files, fd in os.fwalk(path, follow_symlinks=False, dir_fd=dir_fd):
        for name in files:
            try:
                total += os.stat(name, dir_fd=fd, follow_symlinks=False).st_size
            except FileNotFoundError:
                pass  # supervised writers atomically replace stage manifests
    return total


def science_environment(directory, directory_fd, env=None):
    child_env = dict(os.environ, CMAGE_DEVICE='cpu', CUDA_VISIBLE_DEVICES='-1',
                         OMP_NUM_THREADS='2', MKL_NUM_THREADS='2',
                         TF_NUM_INTRAOP_THREADS='2', TF_NUM_INTEROP_THREADS='2',
                         HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1',
                         TMPDIR=(f'/proc/self/fd/{directory_fd}/work' if Path('/proc').exists() else str(directory / 'work')), PYTHONDONTWRITEBYTECODE='1')
    child_env.update(env or {})
    return child_env
