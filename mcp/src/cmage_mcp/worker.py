"""Bounded local worker protocol and resident science-environment entry point."""
import array
import gc
import json
import os
from pathlib import Path
import resource
import socket
import stat
import sys
import tempfile
import time
from .science import checked_models, load, run, write

PACKET_BYTES = 1024


def send(channel, value, directory_fd=None):
    data = json.dumps(value, allow_nan=False).encode()
    if len(data) > PACKET_BYTES:
        raise ValueError('WORKER_PROTOCOL')
    ancillary = [] if directory_fd is None else [
        (socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array('i', [directory_fd]))]
    channel.sendmsg([data], ancillary)


def receive(channel, directory=False):
    data, ancillary, flags, _ = channel.recvmsg(PACKET_BYTES, socket.CMSG_SPACE(16))
    descriptors = []
    try:
        for level, kind, raw in ancillary:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                values = array.array('i')
                values.frombytes(raw[:len(raw) - len(raw) % values.itemsize])
                descriptors.extend(values)
        if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or not data:
            raise ValueError('WORKER_PROTOCOL')
        value = json.loads(data)
        if not isinstance(value, dict) or len(descriptors) != int(directory):
            raise ValueError('WORKER_PROTOCOL')
        if directory and not stat.S_ISDIR(os.fstat(descriptors[0]).st_mode):
            raise ValueError('WORKER_PROTOCOL')
        if directory:
            os.set_inheritable(descriptors[0], False)
        return value, descriptors.pop() if directory else None
    finally:
        for fd in descriptors:
            os.close(fd)


def main():
    stage, source, models, socket_fd = sys.argv[1:]
    channel = socket.socket(fileno=int(socket_fd))
    home = os.open('.', os.O_RDONLY | os.O_DIRECTORY)
    checked_models(Path(models))
    started = time.monotonic()
    library = load(stage, Path(source), Path(models))
    if stage == 'visualheist':
        model = library._create_model(library.BASE_MODEL_ID)
        library._create_model = lambda _: model
    send(channel, dict(ready=True, stage=stage, pid=os.getpid(), model_loads=1,
                       seconds=time.monotonic() - started))
    while True:
        command, fd = receive(channel, directory=True)
        identity = {key: command[key] for key in ('job_id', 'stage', 'attempt')}
        if command['stage'] != stage or any(not isinstance(v, str) or not v for v in identity.values()):
            os.close(fd)
            raise ValueError('WORKER_PROTOCOL')
        started = time.monotonic()
        try:
            os.fchdir(fd)
            # tempfile caches its first directory independently of TMPDIR.
            os.environ['TMPDIR'] = str(Path.cwd() / 'work')
            tempfile.tempdir = None
            run(stage, Path(source), Path(models), library=library)
            write(Path('work') / (stage + '-metrics.json'), dict(
                seconds=time.monotonic() - started,
                peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                rss_scope='worker_lifetime', model_loads=1, worker_pid=os.getpid(),
                python=sys.version.split()[0]))
        except Exception:
            # Framework state after an exception is discarded with this process.
            send(channel, identity | dict(ok=False, error='STAGE_FAILED'))
            return
        finally:
            os.fchdir(home)
            os.close(fd)
            os.environ['TMPDIR'] = str(Path.cwd() / 'work')
            tempfile.tempdir = None
            gc.collect()
        send(channel, identity | dict(ok=True))


if __name__ == '__main__':
    main()
