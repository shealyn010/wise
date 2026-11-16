import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_markdown_renderer_js():
    r = subprocess.run(["node", "--test", "tests/js/markdown.test.mjs"], cwd=ROOT, capture_output=True, text=True,
                       encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
