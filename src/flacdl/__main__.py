"""Allow ``python -m flacdl``."""

from __future__ import annotations

import sys

from flacdl.main import main

if __name__ == "__main__":
    sys.exit(main())
