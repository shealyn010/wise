"""The MCP server template (templates/mcp-server) must keep working: run its own tests in a fresh process."""
import subprocess
import sys
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "mcp-server"


def test_the_template_server_passes_its_own_tests():
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(TEMPLATE),
                        "-o", "asyncio_default_fixture_loop_scope=function", "test_server.py"],
                       cwd=TEMPLATE, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
