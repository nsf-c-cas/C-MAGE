"""Supervised resident stage processes with descriptor-based job handoff."""
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import uuid
from .config import JobError
from .execution import directory_bytes, science_environment
from .files import Root, open_directory
from .worker import receive, send


class Worker:
    def __init__(self, stage, python, cfg, context, lost):
        self.stage, self.cfg, self.lost = stage, cfg, lost
        self.closing = False
        self.dead = False
        self.log_lock = threading.Lock()
        self.output = None
        self.written = 0
        self.directory = cfg.results / '.workers' / stage
        parent_fd = open_directory(cfg.results / '.workers')
        try:
            try:
                shutil.rmtree(stage, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
            os.mkdir(stage, 0o700, dir_fd=parent_fd)
            cwd_fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
        root = Root.from_fd(cwd_fd, self.directory)
        try:
            root.mkdir('work')
            self.lifecycle = os.fdopen(root.open('worker.log', os.O_WRONLY | os.O_CREAT | os.O_EXCL), 'wb')
        except BaseException:
            os.close(cwd_fd)
            raise
        finally:
            root.close()
        self.lifecycle_written = 0
        self.channel, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.channel.setblocking(False)
        inherited = tuple(fd for fd in (cwd_fd, child.fileno(), context.lease_fd) if fd is not None)
        self.process = None
        self.reader = None
        try:
            self.process = subprocess.Popen([
                sys.executable, '-m', 'cmage_mcp.child', str(cwd_fd), str(os.getpid()),
                python, '-m', 'cmage_mcp.worker', stage, str(cfg.source), str(cfg.models),
                str(child.fileno())], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, pass_fds=inherited, start_new_session=True,
                env=science_environment(self.directory, cwd_fd))
            self.reader = threading.Thread(target=self.drain, daemon=True)
            self.reader.start()
            self.metrics = self.reply(context)
            if self.metrics.get('ready') is not True or self.metrics.get('stage') != stage:
                raise JobError('WORKER_PROTOCOL')
        except BaseException:
            self.close()
            raise
        finally:
            child.close()
            os.close(cwd_fd)

    def drain(self):
        try:
            while not self.closing:
                if select.select([self.process.stdout], [], [], 0.1)[0]:
                    data = os.read(self.process.stdout.fileno(), 65536)
                    if not data:
                        break
                    with self.log_lock:
                        if self.output:
                            count = max(0, self.cfg.log_bytes - self.written)
                            self.output.write(data[:count])
                            self.written += min(count, len(data))
                        else:
                            count = max(0, self.cfg.log_bytes - self.lifecycle_written)
                            self.lifecycle.write(data[:count])
                            self.lifecycle.flush()
                            self.lifecycle_written += min(count, len(data))
                if self.process.poll() is not None:
                    break
        except OSError:
            pass
        finally:
            if not self.closing:
                self.dead = True
                self.lost()

    def reply(self, context, directory=None, directory_fd=None):
        while True:
            context.check()
            if directory is not None and directory_bytes(directory, dir_fd=directory_fd) > context.job_budget:
                raise JobError('JOB_BUDGET')
            if select.select([self.channel], [], [], 0.1)[0]:
                try:
                    value, _ = receive(self.channel)
                    return value
                except (ValueError, OSError):
                    raise JobError('WORKER_PROTOCOL') from None
            if self.dead or self.process.poll() is not None:
                raise JobError('WORKER_LOST')

    def execute(self, directory, context):
        fd = open_directory(directory)
        root = Root.from_fd(fd, directory)
        identity = dict(job_id=directory.name, stage=self.stage, attempt=uuid.uuid4().hex)
        try:
            with os.fdopen(root.open('logs/' + self.stage + '.log',
                                     os.O_WRONLY | os.O_CREAT | os.O_EXCL), 'wb') as output:
                with self.log_lock:
                    self.output, self.written = output, 0
                context.check()
                try:
                    try:
                        send(self.channel, identity, fd)
                    except OSError:
                        raise JobError('WORKER_LOST') from None
                    response = self.reply(context, '.', fd)
                    if any(type(response.get(k)) is not str or response[k] != v for k, v in identity.items()):
                        raise JobError('WORKER_PROTOCOL')
                    if response.get('ok') is not True:
                        raise JobError('STAGE_FAILED')
                    context.check()
                finally:
                    with self.log_lock:
                        self.output = None
        except BaseException:
            self.dead = True
            self.lost()
            self.close()
            raise
        finally:
            root.close()
            os.close(fd)

    def signal_group(self, signum):
        try:
            os.killpg(self.process.pid, signum)
        except ProcessLookupError:
            pass
        except PermissionError:
            # macOS can deny signalling an already reaped worker group.
            if self.process.poll() is None:
                raise

    def close(self):
        if self.channel.fileno() < 0:
            return
        self.closing = True
        if self.process:
            self.signal_group(signal.SIGTERM)
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.signal_group(signal.SIGKILL)
                self.process.wait(timeout=2)
            self.signal_group(signal.SIGKILL)
        if self.reader:
            self.reader.join(timeout=2)
        if self.process:
            self.process.stdout.close()
        self.channel.close()
        self.lifecycle.close()


class Residents:
    def __init__(self, cfg, pythons):
        self.cfg, self.pythons = cfg, pythons
        self.workers = {}
        self.store = None

    def lost(self):
        if self.store is not None:
            with self.store.state_lock:
                if not self.store.closed and self.store.readiness == 'ready':
                    self.store.readiness = 'preparing'
            self.store.wake.set()

    def prepare(self, context):
        root = Root(self.cfg.results)
        try:
            try:
                root.mkdir('.workers')
            except FileExistsError:
                pass
        finally:
            root.close()
        try:
            for stage, python in self.pythons.items():
                self.workers[stage] = Worker(stage, python, self.cfg, context, self.lost)
        except BaseException:
            self.close()
            raise

    def healthy(self):
        return len(self.workers) == len(self.pythons) and all(
            not worker.dead and worker.process.poll() is None for worker in self.workers.values())

    def repair(self, context):
        for stage, worker in list(self.workers.items()):
            if worker.dead or worker.process.poll() is not None:
                worker.close()
                self.workers[stage] = Worker(stage, self.pythons[stage], self.cfg, context, self.lost)
        if not self.healthy():
            raise JobError('WORKER_LOST')

    def close(self):
        for worker in self.workers.values():
            worker.close()
