"""Real SDK process used to test abrupt client-tree termination on either host OS."""
import argparse
import asyncio
from datetime import timedelta
from pathlib import Path
import sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main(args):
    launcher = Path(__file__).parents[1] / 'scripts/launch_local.py'
    params = StdioServerParameters(command=sys.executable, args=[str(launcher), '--docker', args.docker,
        '--context', args.context, '--image', args.image, '--inputs', args.inputs,
        '--results', args.results, '--model-mode', 'per_request'])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=90)) as session:
            await session.initialize()
            await session.list_tools()
            Path(args.marker).touch()
            while not Path(args.close).exists():
                await asyncio.sleep(0.1)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for name in ('docker', 'context', 'image', 'inputs', 'results', 'marker', 'close'):
        parser.add_argument('--' + name, required=True)
    asyncio.run(main(parser.parse_args()))
