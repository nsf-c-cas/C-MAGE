"""Hosted deployment preflight (plan §14.2, §15.1, §15.2). Run on the Docker host after `compose up`; exit 1 on any failure.

    python3 mcp/scripts/hosted_deploy_check.py --results /opt/mcp-workspace/mcp-results/cmage
"""
import argparse
import os
import shutil
import subprocess
import sys


def docker(*args):
    return subprocess.run(['docker', *args], capture_output=True, text=True, timeout=30)


def checks(results, uid, min_free, run=docker):
    problems = []
    info = run('info')
    if info.returncode or 'No swap limit support' in info.stderr + info.stdout:
        problems.append('docker info reports no swap limit support: memswap_limit would be ignored')
    swap = run('exec', 'cmage-worker', 'cat', '/sys/fs/cgroup/memory.swap.max')
    if swap.returncode or swap.stdout.strip() != '0':
        problems.append('cmage-worker memory.swap.max is not 0')
    for name in ('cmage-mcp', 'cmage-worker', 'cmage-maintenance'):
        user = run('exec', name, 'id', '-u')
        if user.returncode or user.stdout.strip() in ('', '0'):
            problems.append(f'{name} is not running as a non-root user')
    if not os.path.isdir(results):
        problems.append('results folder is missing')
    else:
        if os.stat(results).st_uid != uid:
            problems.append(f'results folder is not owned by UID {uid}')
        if shutil.disk_usage(results).free < min_free:
            problems.append('results volume has less free space than required')
    return problems


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--results', required=True)
    parser.add_argument('--uid', type=int, default=10001)
    parser.add_argument('--min-free-gib', type=float, default=12)  # 10 GiB store budget + 2 GiB MIN_FREE
    args = parser.parse_args()
    problems = checks(args.results, args.uid, int(args.min_free_gib * 1024**3))
    for problem in problems:
        print('FAIL', problem)
    print('OK' if not problems else f'{len(problems)} problem(s)')
    sys.exit(1 if problems else 0)


if __name__ == '__main__':
    main()
