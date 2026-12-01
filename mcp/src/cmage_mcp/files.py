"""Descriptor-relative storage: no symlink traversal, atomic durable records."""
import hashlib
import json
import os
from pathlib import PurePosixPath
import stat
import uuid
from .config import JobError

NOFOLLOW = os.O_NOFOLLOW | os.O_CLOEXEC


def components(path):
    if not isinstance(path, str) or not path or '\x00' in path or '\\' in path:
        raise JobError('INVALID_PATH')
    parts = path.split('/')
    if any(p in ('', '.', '..') for p in parts) or PurePosixPath(path).is_absolute():
        raise JobError('INVALID_PATH')
    return parts


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')


def open_directory(path):
    path = str(path)
    if not path.startswith('/'):
        raise JobError('INVALID_PATH')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | NOFOLLOW)
    try:
        for part in path.split('/')[1:]:
            if not part:
                continue
            if part in ('.', '..'):
                raise JobError('INVALID_PATH')
            new = os.open(part, os.O_RDONLY | os.O_DIRECTORY | NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = new
        return fd
    except BaseException:
        os.close(fd)
        raise


class Root:
    def __init__(self, path):
        self.path = path
        self.fd = open_directory(path)

    @classmethod
    def from_fd(cls, fd, path):
        root = cls.__new__(cls)
        root.path, root.fd = path, os.dup(fd)
        return root

    def close(self):
        os.close(self.fd)

    def parent(self, path):
        parts = components(path)
        fd = os.dup(self.fd)
        try:
            for part in parts[:-1]:
                new = os.open(part, os.O_RDONLY | os.O_DIRECTORY | NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = new
            return fd, parts[-1]
        except BaseException:
            os.close(fd)
            raise

    def open(self, path, flags=os.O_RDONLY, mode=0o600):
        parent, name = self.parent(path)
        try:
            fd = os.open(name, flags | NOFOLLOW | os.O_NONBLOCK, mode, dir_fd=parent)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                os.close(fd)
                raise JobError('INVALID_FILE')
            return fd
        finally:
            os.close(parent)

    def mkdir(self, path):
        parent, name = self.parent(path)
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
            os.fsync(parent)
        finally:
            os.close(parent)

    def unlink(self, path):
        parent, name = self.parent(path)
        try:
            os.unlink(name, dir_fd=parent)
            os.fsync(parent)
        finally:
            os.close(parent)

    def read(self, path, limit=1024**2):
        with os.fdopen(self.open(path), 'rb') as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise JobError('RECORD_TOO_LARGE')
        return data

    def json(self, path, limit=1024**2):
        return json.loads(self.read(path, limit))

    def atomic(self, path, value):
        parent, name = self.parent(path)
        temp = '.tmp-' + uuid.uuid4().hex
        try:
            with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW,
                                   0o600, dir_fd=parent), 'wb') as stream:
                stream.write(encode(value))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            try:
                os.unlink(temp, dir_fd=parent)
            except FileNotFoundError:
                pass
            os.close(parent)

    def digest(self, path):
        digest = hashlib.sha256()
        with os.fdopen(self.open(path), 'rb') as stream:
            while chunk := stream.read(1024**2):
                digest.update(chunk)
        return digest.hexdigest()

    def usage(self, max_files=100_000):
        """Never follow user-added symlinks while accounting for retained data."""
        count, total = 0, 0
        for _, dirs, files, fd in os.fwalk('.', dir_fd=self.fd, follow_symlinks=False):
            for name in dirs + files:
                count += 1
                if count > max_files:
                    raise JobError('STORE_FULL', True)
                try:
                    total += os.stat(name, dir_fd=fd, follow_symlinks=False).st_size
                except FileNotFoundError:
                    pass  # concurrent atomic replacement/cleanup is normal
        return total
