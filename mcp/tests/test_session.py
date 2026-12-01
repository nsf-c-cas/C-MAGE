"""The container lease shuts down even when every host-side helper dies."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import pytest
from cmage_mcp.session import supervise


def test_no_fresh_tick_never_starts_server(tmp_path):
    heartbeat = tmp_path / 'heartbeat'
    heartbeat.write_text('old')
    output = tmp_path / 'started'
    assert supervise([sys.executable, '-c', f'from pathlib import Path; Path({str(output)!r}).touch()'],
                     heartbeat, startup_timeout=0.15) == 1
    assert not output.exists()


def test_lost_lease_terminates_server(tmp_path):
    heartbeat = tmp_path / 'heartbeat'
    heartbeat.write_text('first')
    tick = threading.Timer(0.1, lambda: heartbeat.write_text('second'))
    tick.start()
    started = time.monotonic()
    try:
        code = supervise([sys.executable, '-c', 'import time; time.sleep(30)'], heartbeat,
                         startup_timeout=1, lease_timeout=0.25, stop_timeout=1)
        assert code == 143
        assert time.monotonic() - started < 3
    finally:
        tick.join()


def test_lease_preserves_server_exit_code(tmp_path):
    heartbeat = tmp_path / 'heartbeat'
    heartbeat.write_text('first')
    tick = threading.Timer(0.1, lambda: heartbeat.write_text('second'))
    tick.start()
    try:
        assert supervise([sys.executable, '-c', 'raise SystemExit(137)'], heartbeat,
                         startup_timeout=1, lease_timeout=1) == 137
    finally:
        tick.join()
