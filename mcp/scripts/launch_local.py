#!/usr/bin/env python3
"""Desktop stdio launcher, with bounded Docker preflight and an independent watchdog."""
import argparse
import json
import os
import re
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import importlib.util
import uuid


# Load beside this script even when imported by a test or launched from another cwd.
_spec = importlib.util.spec_from_file_location('cmage_host_runtime', Path(__file__).with_name('host_runtime.py'))
host = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(host)


def check(docker, context, args):
    try:
        return subprocess.check_output([docker, '--context', context, *args], stdin=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, timeout=20, text=True, encoding='utf-8').strip()
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f'Docker {args[0]} preflight failed: check executable, local context, daemon, and prepared image.') from None


def folders(inputs, results):
    if host.WINDOWS:
        inputs, results = host.windows_folder(str(inputs)), host.windows_folder(str(results))
        host.reject_synced_results(results)
        host.check_input_tree(inputs)
    else:
        inputs, results = Path(inputs).expanduser().resolve(strict=True), Path(results).expanduser().resolve(strict=True)
    if any(',' in str(path) for path in (inputs, results)):
        raise ValueError('Docker bind-mount folder names cannot contain commas.')
    if not inputs.is_dir() or not results.is_dir():
        raise ValueError('Input and results folders must already exist.')
    if inputs.samefile(results) or inputs.is_relative_to(results) or results.is_relative_to(inputs):
        raise ValueError('Input and results folders must be separate, non-nested directories.')
    probe = results / ('.cmage-write-' + uuid.uuid4().hex)
    try:
        with probe.open('xb'):
            pass
    finally:
        probe.unlink(missing_ok=True)
    return inputs, results


def watchdog(parent, docker, context, name, directory=None):
    handle = host.ParentHandle(parent) if host.WINDOWS else None
    try:
        if directory:
            (Path(directory) / 'ready').touch()
        while (handle.alive() if handle is not None else os.getppid() == parent):
            time.sleep(0.25)
        if directory:
            token = Path(directory).name
            for _ in range(10):
                try:
                    host.stop_owned(docker, context, name, token, check)
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass
                time.sleep(1)
        else:
            subprocess.run([docker, '--context', context, 'stop', '--time', '15', name],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    finally:
        if handle:
            handle.close()


def inspect_object(docker, context, args):
    try:
        value = json.loads(check(docker, context, args))
        if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
            raise ValueError()
        return value[0]
    except (ValueError, TypeError):
        raise ValueError(f'Docker {args[0]} returned an invalid inspection response.') from None


def local_endpoint(value, windows):
    if not isinstance(value, str):
        return False
    if windows:
        return bool(re.fullmatch(r'npipe:/{4}\./pipe/[A-Za-z0-9_.-]+', value))
    return value.startswith('unix:///')


def model_mode(path):
    mode = 'per_request'
    found = False
    if not path.exists():
        return mode
    try:
        content = path.read_text(encoding='utf-8-sig')
    except UnicodeError:
        raise ValueError('Save mcp/.env as UTF-8, with an optional BOM.') from None
    for line in content.splitlines():
        key, separator, value = line.strip().partition('=')
        if separator and key.strip() == 'CMAGE_MODEL_MODE':
            if found:
                raise ValueError('Duplicate CMAGE_MODEL_MODE')
            mode, found = value.strip().strip('"\''), True
    if mode not in ('per_request', 'resident'):
        raise ValueError('CMAGE_MODEL_MODE must be per_request or resident')
    return mode


def memory_limit(value):
    match = re.fullmatch(r'([1-9][0-9]*)([mg])', value)
    if not match:
        raise ValueError('Memory must be a positive integer with m or g suffix')
    return int(match[1]) * 1024 ** (2 if match[2] == 'm' else 3)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == '--watchdog':
        watchdog(int(sys.argv[2]), *sys.argv[3:])
        return
    parser = argparse.ArgumentParser()
    parser.add_argument('--docker', required=True, type=Path)
    parser.add_argument('--context', required=True)
    parser.add_argument('--image', required=True, help='Prepared immutable sha256 image ID')
    parser.add_argument('--inputs', required=True)
    parser.add_argument('--results', required=True)
    parser.add_argument('--model-mode', choices=['per_request', 'resident'])
    parser.add_argument('--memory', help='Container limit, e.g. 11g; defaults to 8g per_request or 11g resident')
    args = parser.parse_args()
    mode = args.model_mode or model_mode(Path(__file__).resolve().parents[1] / '.env')
    limit = args.memory or ('11g' if mode == 'resident' else '8g')
    limit_bytes = memory_limit(limit)
    docker = str(args.docker)
    if not args.docker.is_absolute() or not os.access(docker, os.X_OK):
        raise ValueError('Use an absolute executable Docker path.')
    if not args.inputs.strip() or not args.results.strip():
        raise ValueError('Input and results paths cannot be empty.')
    inputs, results = folders(args.inputs, args.results)
    context_data = inspect_object(docker, args.context, ['context', 'inspect', args.context])
    try:
        endpoint = context_data['Endpoints']['docker']['Host']
    except (KeyError, TypeError):
        raise ValueError('Docker context has no valid endpoint.') from None
    if not local_endpoint(endpoint, host.WINDOWS):
        raise ValueError('Only a local Docker endpoint is supported (Unix socket or Windows named pipe).')
    if host.WINDOWS and check(docker, args.context, ['info', '--format', '{{.OSType}}']) != 'linux':
        raise ValueError('Switch Docker Desktop to Linux containers.')
    try:
        memory = int(check(docker, args.context, ['info', '--format', '{{.MemTotal}}']))
    except ValueError:
        raise ValueError('Docker returned invalid engine memory.') from None
    if memory < limit_bytes:
        raise ValueError('Docker VM memory is below the requested container limit; raise Docker Desktop resources.')
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', args.image):
        raise ValueError('Use the prepared immutable sha256 image ID, not a mutable tag.')
    image = inspect_object(docker, args.context, ['image', 'inspect', args.image])
    config = image.get('Config')
    labels = config.get('Labels') if isinstance(config, dict) else None
    if image.get('Id') != args.image or not isinstance(labels, dict) or labels.get('org.cmage.local-mcp') != '1':
        raise ValueError('Image is not a prepared C-MAGE local MCP image.')
    if mode == 'resident' and labels.get('org.cmage.resident') != '1':
        raise ValueError('Resident mode requires an updated launcher and Phase 1-1 image ID.')
    platform = str(image.get('Os', '')) + '/' + str(image.get('Architecture', ''))
    if platform not in ('linux/arm64', 'linux/amd64'):
        raise ValueError('Prepared image must target linux/arm64 or linux/amd64.')
    lease = labels.get('org.cmage.launcher-lease') == '1'
    if host.WINDOWS and not lease:
        raise ValueError('Windows requires a rebuilt image with launcher lease support.')
    session = None
    if lease:
        engine = check(docker, args.context, ['info', '--format', '{{.ID}}'])
        if not engine or len(engine) > 256:
            raise ValueError('Docker returned an invalid engine ID.')
        session = host.Session(docker, args.context, engine, check)
    name = session.name if session else 'cmage-local-' + uuid.uuid4().hex
    command = [docker, '--context', args.context, 'run', '--rm', '-i', '--pull=never',
               '--name', name, '--label', f'org.cmage.launcher-pid={os.getpid()}', '--platform', platform, '--network=none', '--read-only',
               '--cpus=2', '--memory=' + limit, '--memory-swap=' + limit, '--pids-limit=256',
               '--env', 'CMAGE_MODEL_MODE=' + mode,
               '--security-opt=no-new-privileges', '--cap-drop=ALL', '--stop-timeout=15',
               '--user', '1000:1000' if host.WINDOWS else f'{os.getuid()}:{os.getgid()}',
               '--tmpfs', '/tmp:rw,nosuid,nodev,size=128m',
               '--mount', f'type=bind,src={inputs},dst=/inputs,readonly',
               '--mount', f'type=bind,src={results},dst=/results', args.image]
    if session:
        command[-1:-1] = ['--label', 'org.cmage.session=' + session.token,
                          '--env', 'CMAGE_LAUNCHER_LEASE=/run/cmage-launcher/heartbeat',
                          '--mount', f'type=bind,src={session.directory},dst=/run/cmage-launcher,readonly']
    guard = process = None
    confirmed = False
    code = 1
    def terminate(*_):
        raise KeyboardInterrupt()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, terminate)
    try:
        guard_command = [sys.executable, str(Path(__file__).resolve()), '--watchdog',
                         str(os.getpid()), docker, args.context, name]
        if session:
            guard_command.append(str(session.directory))
        options = {'creationflags': subprocess.CREATE_NO_WINDOW} if host.WINDOWS else {'start_new_session': True}
        guard = subprocess.Popen(guard_command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, close_fds=True, **options)
        if session:
            deadline = time.monotonic() + 5
            while not (session.directory / 'ready').exists():
                if guard.poll() is not None or time.monotonic() >= deadline:
                    raise ValueError('Launcher watchdog failed to become ready.')
                time.sleep(0.05)
        process = subprocess.Popen(command)  # inherits MCP stdin/stdout; no TTY
        code = process.wait()
        return code
    finally:
        if session:
            session.done.set()  # container supervisor also handles loss of the entire host process tree
        try:
            if session:
                confirmed = host.stop_owned(docker, args.context, name, session.token, check)
            else:
                result = subprocess.run([docker, '--context', args.context, 'stop', '--time', '15', name],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
                confirmed = result.returncode == 0
        except (OSError, ValueError, subprocess.SubprocessError):
            print('Container cleanup pending; reconnect to recover this session.', file=sys.stderr)
        finally:
            for child in (process, guard):
                if child:
                    try:
                        if child.poll() is None:
                            child.terminate()
                        child.wait(timeout=5)
                    except (OSError, subprocess.SubprocessError):
                        try:
                            child.kill()
                            child.wait(timeout=5)
                        except (OSError, subprocess.SubprocessError):
                            print('Host child cleanup failed.', file=sys.stderr)
            if session:
                try:
                    session.close(confirmed and process is not None and process.poll() is not None)
                except OSError:
                    print('Session record cleanup pending; reconnect to recover.', file=sys.stderr)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(str(error) if isinstance(error, ValueError) else 'Local launcher failed; check Docker and folder permissions.', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
