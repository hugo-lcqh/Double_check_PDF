"""Allow invoking the Double Check PDF CLI via ``python -m pdf_checker``."""

from __future__ import annotations

from pdf_checker.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
