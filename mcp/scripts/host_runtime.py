"""Host-only Windows paths, session ownership, and Docker cleanup."""
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import uuid

WINDOWS = os.name == 'nt'


def windows_folder(value):
    from pathlib import PureWindowsPath
    path = PureWindowsPath(value)
    if not value.strip() or not path.is_absolute() or path.drive.startswith('\\\\'):
        raise ValueError('Use an absolute local Windows drive path for input and results folders.')
    resolved = Path(value).resolve(strict=True)
    if str(resolved).startswith('\\\\'):
        raise ValueError('Remote or device paths are not supported.')
    import ctypes
    if ctypes.windll.kernel32.GetDriveTypeW(resolved.anchor) != 3:
        raise ValueError('Use a fixed local drive for input and results folders.')
    filesystem = ctypes.create_unicode_buffer(64)
    if not ctypes.windll.kernel32.GetVolumeInformationW(resolved.anchor, None, 0, None, None, None, filesystem, len(filesystem)):
        raise OSError('Cannot identify the Windows filesystem')
    if filesystem.value.upper() != 'NTFS':
        raise ValueError('Windows support currently requires local NTFS folders.')
    return resolved


def check_input_tree(inputs):
    count = 0
    def failed(error):
        raise error
    for directory, folders, files in os.walk(inputs, followlinks=False, onerror=failed):
        for name in folders + files:
            count += 1
            if count > 100_000:
                raise ValueError('Input tree is too large to validate; select a smaller folder.')
            path = Path(directory) / name
            if path.is_symlink() or getattr(path.lstat(), 'st_file_attributes', 0) & 0x400:
                raise ValueError('Input tree contains a junction, symlink, or reparse point; use a regular local copy.')


def onedrive_roots():
    import winreg
    roots = []
    for name in ('OneDrive', 'OneDriveConsumer', 'OneDriveCommercial'):
        if os.environ.get(name):
            roots.append(Path(os.environ[name]).resolve())
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\OneDrive\Accounts') as accounts:
            index = 0
            while True:
                try:
                    name = winreg.EnumKey(accounts, index)
                except OSError as error:
                    if getattr(error, 'winerror', None) != 259:
                        raise
                    break
                index += 1
                try:
                    with winreg.OpenKey(accounts, name) as account:
                        value, _ = winreg.QueryValueEx(account, 'UserFolder')
                        if isinstance(value, str) and value:
                            roots.append(Path(value).resolve())
                except FileNotFoundError:
                    continue
    except FileNotFoundError:
        pass
    return roots


def reject_synced_results(results):
    if any(results == root or results.is_relative_to(root) for root in onedrive_roots()):
        raise ValueError('Choose a results folder outside OneDrive synchronization roots; original inputs are retained there.')


class ParentHandle:
    """Keep the original Windows process object, including across PID reuse."""
    def __init__(self, pid):
        import ctypes
        from ctypes import wintypes
        self.api = ctypes.WinDLL('kernel32', use_last_error=True)
        self.api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.api.OpenProcess.restype = wintypes.HANDLE
        self.api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.api.WaitForSingleObject.restype = wintypes.DWORD
        self.api.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = self.api.OpenProcess(0x00100000, False, pid)
        if not self.handle:
            raise OSError('Cannot watch launcher process')

    def alive(self):
        result = self.api.WaitForSingleObject(self.handle, 0)
        if result not in (0, 258):
            raise OSError('Cannot query launcher process')
        return result == 258

    def close(self):
        self.api.CloseHandle(self.handle)


def file_lock(stream):
    if WINDOWS:
        import msvcrt
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def stop_owned(docker, context, name, token, check):
    data = json.loads(check(docker, context, ['ps', '-a', '--filter', f'name=^{name}$',
                      '--filter', f'label=org.cmage.session={token}', '--format', '{{json .ID}}']) or 'null')
    if data is None:
        return True
    if not isinstance(data, str) or not re.fullmatch('[0-9a-f]{12,64}', data):
        raise ValueError('Invalid container ownership response')
    check(docker, context, ['stop', '--time', '15', data])
    return not check(docker, context, ['ps', '-aq', '--filter', f'id={data}'])


def remove_session(directory):
    # Remove only known control files, never result data or unexpected contents.
    for name in ('heartbeat.tmp', 'heartbeat', 'ready', 'record.json', 'owner.lock'):
        (directory / name).unlink(missing_ok=True)
    directory.rmdir()


class Session:
    def __init__(self, docker, context, engine, check):
        self.check, self.docker, self.context = check, docker, context
        if WINDOWS:
            value = os.environ.get('LOCALAPPDATA', '')
            if not value or not Path(value).is_absolute():
                raise ValueError('LOCALAPPDATA must identify an absolute local Windows directory.')
            base = Path(value)
        else:
            base = Path.home() / '.local/state'
        self.root = base / 'cmage-mcp/sessions'
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.recover(engine)
        self.token = uuid.uuid4().hex
        self.name = 'cmage-local-' + self.token
        self.directory = self.root / self.token
        self.directory.mkdir(mode=0o700)
        self.lock = (self.directory / 'owner.lock').open('w+b')
        self.lock.write(b'1')
        self.lock.flush()
        file_lock(self.lock)
        self.done = threading.Event()
        self.thread = None
        record = dict(engine=engine, name=self.name, token=self.token)
        (self.directory / 'record.json').write_text(json.dumps(record), encoding='utf-8')
        self.beat()
        self.thread = threading.Thread(target=self.heartbeat, daemon=True)
        self.thread.start()

    def beat(self):
        temporary = self.directory / 'heartbeat.tmp'
        temporary.write_text(uuid.uuid4().hex, encoding='ascii')
        temporary.replace(self.directory / 'heartbeat')

    def heartbeat(self):
        while not self.done.wait(1):
            try:
                self.beat()
            except OSError:
                return

    def recover(self, engine):
        for directory in self.root.iterdir():
            if not directory.is_dir() or directory.is_symlink() or not re.fullmatch('[0-9a-f]{32}', directory.name):
                continue
            try:
                with (directory / 'owner.lock').open('r+b') as owner:
                    try:
                        file_lock(owner)
                    except OSError:
                        continue
                    record = json.loads((directory / 'record.json').read_text(encoding='utf-8'))
                    if record.get('engine') != engine:
                        continue
                    token = directory.name
                    if record.get('token') != token or record.get('name') != 'cmage-local-' + token:
                        raise ValueError('Invalid launcher recovery record')
                    confirmed = stop_owned(self.docker, self.context, record['name'], token, self.check)
                if confirmed:
                    # A delayed create now has no heartbeat directory and cannot start server work.
                    remove_session(directory)
            except FileNotFoundError:
                continue

    def close(self, confirmed):
        self.done.set()
        if self.thread:
            self.thread.join(timeout=3)
        self.lock.close()
        if confirmed:
            remove_session(self.directory)
