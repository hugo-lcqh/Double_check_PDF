"""PyInstaller console CLI frozen entry point for ``pdfcheck.exe``."""

from __future__ import annotations

import multiprocessing

if __name__ == "__main__":
    multiprocessing.freeze_support()
    from pdf_checker.cli import main

    raise SystemExit(main())
