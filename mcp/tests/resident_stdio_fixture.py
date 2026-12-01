"""Production MCP transport and supervisor with a silent test worker."""
import json
from pathlib import Path
from cmage_mcp import resident, server
from cmage_mcp.service import Service
from test_resident import ResidentFakePipeline

popen = resident.subprocess.Popen


def start(command, **kwargs):
    command = list(command)
    if 'cmage_mcp.worker' in command:
        index = command.index('cmage_mcp.worker')
        command[index - 1:index + 1] = [str(Path(__file__).with_name('resident_fixture.py'))]
    return popen(command, **kwargs)


class SilentPipeline(ResidentFakePipeline):
    def extract(self, record, directory, context):
        (directory / 'work/input.json').write_text(json.dumps(dict(action='delay')))
        context.report('cxmolscribe')
        self.residents.workers['cxmolscribe'].execute(directory, context)


resident.subprocess.Popen = start
server.Service = lambda store: Service(store, SilentPipeline(store.cfg))
server.anyio.run(server.main)
