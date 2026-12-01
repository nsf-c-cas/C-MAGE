"""Explicit local-only MCP tools; scientific work never blocks the event loop."""
import asyncio
import logging
import signal
import threading
import anyio
import jsonschema
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool
from .config import JobError, Settings
from .files import encode
from .service import Service, response_size
from .store import Store


def tools():
    def tool(name, description, properties, required=None):
        return Tool(name=name, description=description, inputSchema=dict(type='object', properties=properties,
                    required=list(properties) if required is None else required, additionalProperties=False))
    job = {'job_id': {'type': 'string', 'maxLength': 43}}
    return [
        tool('get_server_status', 'Read preparation state, admission availability and safe failure code.', {}),
        tool('submit_local_extraction', 'Queue one PDF, figure PNG/JPEG, or molecule crop from the read-only input folder. '
             'Persist a UUID request_id; reuse it after response loss. Retained requests resolve to their immutable snapshot '
             'even if the source changed or was deleted. Use a new UUID to analyze changed input.',
             dict(relative_path={'type': 'string', 'minLength': 1, 'maxLength': 4096},
                  input_kind={'type': 'string', 'enum': ['pdf', 'figure', 'molecule']},
                  request_id={'type': 'string', 'maxLength': 36})),
        tool('get_job_status', 'Read durable job status without recomputing.', job),
        tool('get_job_result', 'Read summary and artifact paths relative to the host results folder. '
             'Only committed completed results are exposed; retention is user-managed.', job),
        tool('list_structures', 'Page stored structures, filtered before pagination. Confidence is a model score, '
             'not probability of correctness. Raw CXSMILES is preserved in result files.',
             job | dict(confidence_class={'type': 'string', 'enum': ['all', 'high', 'low', 'invalid']},
                        offset={'type': 'integer', 'minimum': 0}, limit={'type': 'integer', 'minimum': 1, 'maximum': 100}), ['job_id']),
        tool('cancel_job', 'Request cancellation; cancelling means child termination is still pending.', job),
    ]


def create_server(service):
    server = Server('C-MAGE', version='0.1.0', instructions='Local single-file chemical structure extraction. '
        'Poll get_server_status until ready, submit with a persistent UUID, then poll job status. '
        'Input and computation stay local; tool results may be sent to your LLM provider.')
    definitions = {tool.name: tool for tool in tools()}

    @server.list_tools()
    async def list_tools():
        return list(definitions.values())

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        cancellation = threading.Event()
        try:
            if name not in definitions:
                raise JobError('UNKNOWN_TOOL')
            try:
                jsonschema.validate(arguments, definitions[name].inputSchema)
            except jsonschema.ValidationError:
                raise JobError('INVALID_ARGUMENTS') from None
            functions = dict(get_server_status=service.store.server_status,
                             submit_local_extraction=service.store.submit,
                             get_job_status=service.store.status, get_job_result=service.result,
                             list_structures=service.structures, cancel_job=service.store.cancel)
            if name == 'submit_local_extraction':
                arguments = arguments | {'cancellation': cancellation}
            def invoke():
                return functions[name](**arguments)
            try:
                result = await anyio.to_thread.run_sync(invoke, abandon_on_cancel=True)
            finally:
                cancellation.set()
            if response_size(result) > service.cfg.response_bytes:
                raise JobError('RESPONSE_LIMIT')
        except JobError as error:
            result = error.response()
        except Exception:
            result = JobError('SERVICE_UNAVAILABLE', True).response()
        return CallToolResult(content=[TextContent(type='text', text=encode(result).decode('utf-8'))],
                              structuredContent=result, isError=not result['ok'])
    return server


async def main():
    logging.basicConfig(level=logging.CRITICAL)  # no tool arguments or library tracebacks on MCP stdout
    store = Store(Settings.environment())
    service = Service(store)
    server = create_server(service)
    service.start()
    try:
        async with stdio_server() as (read_stream, write_stream):
            # SIGTERM follows the same cleanup path as EOF.
            with anyio.CancelScope() as scope:
                loop = asyncio.get_running_loop()
                for signum in (signal.SIGTERM, signal.SIGINT):
                    loop.add_signal_handler(signum, scope.cancel)
                try:
                    await server.run(read_stream, write_stream, server.create_initialization_options())
                finally:
                    for signum in (signal.SIGTERM, signal.SIGINT):
                        loop.remove_signal_handler(signum)
    finally:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(service.close)


if __name__ == '__main__':
    try:
        anyio.run(main)
    except (JobError, OSError) as error:
        import sys
        print(error.code if isinstance(error, JobError) else 'STORE_UNAVAILABLE', file=sys.stderr)
        sys.exit(1)
