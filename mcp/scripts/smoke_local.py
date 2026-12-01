#!/usr/bin/env python3
"""Exercise the prepared runtime over actual MCP stdio; no fake science."""
import argparse
from datetime import timedelta
import asyncio
import json
import os
from pathlib import Path
import sys
import time
import uuid
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

CALL_TIMEOUT = 30


async def run(args):
    launcher = Path(__file__).with_name('launch_local.py')
    params = StdioServerParameters(command=sys.executable, args=[str(launcher), '--docker', args.docker,
        '--context', args.context, '--image', args.image, '--inputs', str(args.inputs.resolve()),
        '--results', str(args.results.resolve())] + (['--model-mode', args.model_mode] if args.model_mode else []))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=CALL_TIMEOUT)) as session:
            await session.initialize()
            definitions = await session.list_tools()
            print('Discovered:', ', '.join(tool.name for tool in definitions.tools), flush=True)
            async def call(name, **arguments):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(name)
                response = await session.call_tool(name, arguments,
                    read_timeout_seconds=timedelta(seconds=min(CALL_TIMEOUT, remaining)))
                result = response.structuredContent
                if response.isError or not isinstance(result, dict):
                    raise RuntimeError(result)
                return result
            deadline = time.monotonic() + 1000
            while time.monotonic() < deadline:
                state = await call('get_server_status')
                if state['status'] == 'failed':
                    raise RuntimeError(state)
                if state['status'] == 'ready':
                    if args.model_mode and state['model_mode'] != args.model_mode:
                        raise RuntimeError('Unexpected model mode')
                    break
                await asyncio.sleep(1)
            else:
                raise TimeoutError('preparation')
            print('Ready', flush=True)
            for path, kind in args.sample:
                started = time.monotonic()
                deadline = started + 3700
                request = str(uuid.uuid4())
                print(json.dumps(dict(sample=path, request_id=request)), flush=True)
                job = await call('submit_local_extraction', relative_path=path, input_kind=kind,
                                 request_id=request)
                ident = job['job_id']
                previous = None
                while time.monotonic() - started < 3700:
                    state = await call('get_job_status', job_id=ident)
                    if state['stage'] != previous:
                        print(path, ident, state['stage'], flush=True)
                        previous = state['stage']
                    if state['status'] in ('completed', 'failed', 'cancelled'):
                        break
                    await asyncio.sleep(1)
                result = await call('get_job_result', job_id=ident)
                print(json.dumps(dict(sample=path, elapsed=time.monotonic() - started, result=result)), flush=True)
                if result['status'] != 'completed':
                    raise RuntimeError(result)
                page = await call('list_structures', job_id=ident)
                for row in page.get('structures', []):
                    for key in ('crop', 'prediction'):
                        if row.get(key):
                            artifact = args.results.resolve() / row[key]
                            assert artifact.resolve().is_relative_to(args.results.resolve())
                            assert artifact.is_file(), row[key]
                print('Rows:', json.dumps(page), flush=True)
                structures = json.loads((args.results.resolve() / f'jobs/{ident}/public/structures.json').read_text(encoding='utf-8'))
                if len(structures['structures']) != result['summary']['total']:
                    raise RuntimeError('Incomplete structures artifact')


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser()
    parser.add_argument('--docker', default='/usr/local/bin/docker')
    parser.add_argument('--context', default='desktop-linux')
    parser.add_argument('--image', required=True)
    parser.add_argument('--model-mode', choices=['per_request', 'resident'])
    parser.add_argument('--inputs', type=Path, required=True)
    parser.add_argument('--results', type=Path, required=True)
    parser.add_argument('--sample', nargs=2, action='append', required=True, metavar=('RELATIVE_PATH', 'KIND'))
    asyncio.run(run(parser.parse_args()))
