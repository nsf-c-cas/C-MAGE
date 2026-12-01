"""Watch the control parent while retaining its execution lease in the stage group."""
import os
import signal
import subprocess
import sys
import time
from .execution import child_limits

child_limits()
os.fchdir(int(sys.argv[1]))
owner = int(sys.argv[2])
if os.getppid() != owner:
    os.killpg(os.getpgrp(), signal.SIGKILL)
process = subprocess.Popen(sys.argv[3:], close_fds=False)
while process.poll() is None:
    if os.getppid() != owner:
        os.killpg(os.getpgrp(), signal.SIGKILL)
    time.sleep(0.1)
sys.exit(process.returncode)
