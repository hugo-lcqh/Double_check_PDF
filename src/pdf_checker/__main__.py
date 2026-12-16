"""Allow invoking the Double Check PDF CLI via ``python -m pdf_checker``."""

from __future__ import annotations

import multiprocessing

from pdf_checker.cli import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
