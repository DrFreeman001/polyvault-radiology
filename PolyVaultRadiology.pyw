"""Windowless desktop launcher for PolyVault Radiology."""

import multiprocessing
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from polyvault import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
