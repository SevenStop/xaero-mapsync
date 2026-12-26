#!/usr/bin/env python3
"""
Merge two Xaero's World Map region files.

    python merge_xaero.py --base a.zip --patch b.zip --output merged.zip

The code lives in server/merge_regions.py; this is a shortcut to it.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / 'server'))

from merge_regions import *  # noqa: E402,F401,F403
from merge_regions import main  # noqa: E402

if __name__ == '__main__':
    main()
