"""PyInstaller GUI frozen entry point for ``DoubleCheckPDF.exe``."""

from __future__ import annotations

import multiprocessing

if __name__ == "__main__":
    multiprocessing.freeze_support()
    from pdf_checker.launcher import main

    raise SystemExit(main())
