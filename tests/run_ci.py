"""Run the normal suite and expose failures as readable GitHub check annotations."""

import os
from pathlib import Path
import sys
import traceback
import unittest


ROOT = Path(__file__).resolve().parents[1]
MAX_TRACE = 12000


def escape_data(value):
    return str(value).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def emit_error(title, detail):
    title = escape_data(title[:300]).replace(":", "%3A").replace(",", "%2C")
    print(f"::error title={title}::{escape_data(detail[-MAX_TRACE:])}", flush=True)


def main():
    annotate = os.getenv("GITHUB_ACTIONS", "").lower() == "true"
    try:
        suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
        result = unittest.TextTestRunner(verbosity=1).run(suite)
    except Exception:
        detail = traceback.format_exc()
        print(detail, file=sys.stderr)
        if annotate:
            emit_error("Test runner error", detail)
        return 1
    if annotate:
        for test, detail in [*result.failures, *result.errors]:
            emit_error(f"Test failed: {test.id()}", detail)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
