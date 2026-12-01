"""Container-side host lease, surviving Windows client Job Object termination."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def heartbeat(path):
    try:
        return path.read_text(encoding='ascii')
    except OSError:
        return None


def supervise(command, path, startup_timeout=6, lease_timeout=15, stop_timeout=15):
    # Require a fresh tick before starting work, including delayed Docker create requests.
    value = heartbeat(path)
    deadline = time.monotonic() + startup_timeout
    while True:
        time.sleep(0.1)
        fresh = heartbeat(path)
        if fresh and fresh != value:
            value = fresh
            break
        if time.monotonic() >= deadline:
            print('Launcher lease unavailable.', file=sys.stderr)
            return 1
    stopping = False
    def stop(*_):
        nonlocal stopping
        stopping = True
    previous = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGINT)}
    process = None
    try:
        process = subprocess.Popen(command)
        last = time.monotonic()
        while process.poll() is None:
            fresh = heartbeat(path)
            if fresh and fresh != value:
                value, last = fresh, time.monotonic()
            if stopping or time.monotonic() - last >= lease_timeout:
                process.terminate()
                try:
                    process.wait(timeout=stop_timeout)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                break
            time.sleep(0.1)
        return process.returncode if process.returncode >= 0 else 128 - process.returncode
    finally:
        if process and process.poll() is None:
            process.kill()
            process.wait()
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def main():
    command = [sys.executable, '-m', 'cmage_mcp.server']
    lease = os.environ.get('CMAGE_LAUNCHER_LEASE')
    if not lease:
        os.execv(sys.executable, command)
    return supervise(command, Path(lease))


if __name__ == '__main__':
    sys.exit(main())
