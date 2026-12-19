#!/usr/bin/env python3
from pathlib import Path
import sys

src = Path(__file__).resolve().parent / "src"
if str(src) not in sys.path:
    sys.path.insert(0, str(src))

from swaypie.cli import cli

if __name__ == "__main__":
    cli()
