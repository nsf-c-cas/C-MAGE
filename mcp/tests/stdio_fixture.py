"""Test-only subprocess entry point: production MCP transport, fake scientific pipeline."""
import os
from cmage_mcp import server
from cmage_mcp.service import Service
from conftest import FakePipeline

RealService = Service
server.Service = lambda store: RealService(store, FakePipeline(delay=float(os.getenv('TEST_STAGE_DELAY', '0')),
                                              preparation_delay=float(os.getenv('TEST_PREPARE_DELAY', '0'))))
server.anyio.run(server.main)
