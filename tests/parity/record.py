"""(Re)record the parity goldens from the current code: `python tests/parity/record.py [scenario ...]`.

It runs test_parity through pytest with WISP_UPDATE_GOLDENS=1, so the scenarios see exactly the fixtures and
environment the test sees. Goldens are the legacy loop's behaviour: in this mode test_parity records the
[legacy] runs and skips the [langgraph] ones."""
import os
import sys
from pathlib import Path

import pytest

if __name__ == "__main__":
    os.environ["WISP_UPDATE_GOLDENS"] = "1"
    os.environ["WISP_LANGGRAPH_LOOP"] = "0"
    here = Path(__file__).parent
    args = [str(here / "test_parity.py"), "-q", "-p", "no:cacheprovider"]
    if names := sys.argv[1:]:
        args += ["-k", " or ".join(names)]
    sys.exit(pytest.main(args, plugins=[]))
