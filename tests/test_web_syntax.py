"""Every front-end script parses (a broken app.js leaves a blank page, and no other test loads it)."""
import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parent.parent / "web"


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
@pytest.mark.parametrize("script", sorted(p.name for p in WEB.glob("*.js")))
def test_script_parses(script):
    r = subprocess.run(["node", "--check", str(WEB / script)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
