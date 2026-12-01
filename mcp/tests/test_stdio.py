import asyncio
import os
from pathlib import Path
import sys
import time
import uuid
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def tool(session, name, **arguments):
    result = await session.call_tool(name, arguments)
    return result, result.structuredContent


async def ready(session):
    for _ in range(200):
        _, status = await tool(session, 'get_server_status')
        if status['status'] == 'ready':
            return
        assert status['status'] != 'failed', status
        await asyncio.sleep(0.05)
    raise AssertionError('server not ready')


def parameters(cfg, **env):
    return StdioServerParameters(command=sys.executable, args=[str(Path(__file__).with_name('stdio_fixture.py'))],
            env=dict(os.environ, CMAGE_INPUTS=str(cfg.inputs), CMAGE_RESULTS=str(cfg.results), **env))


async def test_real_stdio_discovery_submit_results_errors_and_restart(cfg):
    request = str(uuid.uuid4())
    async with stdio_client(parameters(cfg)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            definitions = await session.list_tools()
            assert {t.name for t in definitions.tools} == {'get_server_status', 'submit_local_extraction',
                   'get_job_status', 'get_job_result', 'list_structures', 'cancel_job'}
            await ready(session)
            result, bad = await tool(session, 'submit_local_extraction', relative_path='../secret.png',
                                    input_kind='molecule', request_id=request)
            assert result.isError and bad['error']['code'] == 'INVALID_PATH'
            _, job = await tool(session, 'submit_local_extraction', relative_path='molecule.png',
                                input_kind='molecule', request_id=request)
            assert job['ok'], job
            for _ in range(100):
                _, status = await tool(session, 'get_job_status', job_id=job['job_id'])
                if status['status'] in ('completed', 'failed'):
                    break
                await asyncio.sleep(0.05)
            assert status['status'] == 'completed', status
            _, result = await tool(session, 'get_job_result', job_id=job['job_id'])
            assert result['summary']['total'] == 1
            for relative in result['artifacts'].values():
                assert (cfg.results / relative).is_file()
            _, page = await tool(session, 'list_structures', job_id=job['job_id'])
            assert page['structures'][0]['CXSMILES'] == 'CCO'
            assert (cfg.results / page['structures'][0]['crop']).is_file()
    (cfg.inputs / 'molecule.png').unlink()
    async with stdio_client(parameters(cfg)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            await ready(session)
            _, retry = await tool(session, 'submit_local_extraction', relative_path='molecule.png',
                                  input_kind='molecule', request_id=request)
            assert retry['job_id'] == job['job_id']
            assert retry['completed_at'] == status['completed_at']


async def test_slow_preparation_responsive_and_eof_shutdown(cfg):
    async with stdio_client(parameters(cfg, TEST_PREPARE_DELAY='1', TEST_STAGE_DELAY='20')) as (read, write):
        async with ClientSession(read, write) as session:
            start = time.monotonic()
            await session.initialize()
            _, status = await tool(session, 'get_server_status')
            assert status['status'] == 'preparing'
            assert time.monotonic() - start < 1
            result, failure = await tool(session, 'submit_local_extraction', relative_path='molecule.png',
                                         input_kind='molecule', request_id=str(uuid.uuid4()))
            assert result.isError and failure['error']['code'] == 'NOT_READY'
            await ready(session)
            _, job = await tool(session, 'submit_local_extraction', relative_path='molecule.png',
                                input_kind='molecule', request_id=str(uuid.uuid4()))
            _, cancelled = await tool(session, 'cancel_job', job_id=job['job_id'])
            assert cancelled['cancel_accepted']
    async with stdio_client(parameters(cfg)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            await ready(session)
            _, status = await tool(session, 'get_job_status', job_id=job['job_id'])
            assert status['status'] == 'cancelled'
