#!/usr/bin/env python3
"""Run every test, several at a time:  python tests/run_all.py"""

import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent


def test_ids(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from test_ids(item)
        else:
            yield item.id()


def run(group):
    return subprocess.run([sys.executable, '-m', 'unittest', *group], cwd=HERE,
                          capture_output=True, text=True, errors='replace')


if __name__ == '__main__':
    sys.path.insert(0, str(HERE))
    ids = list(test_ids(unittest.defaultTestLoader.discover(str(HERE))))
    workers = min(6, os.cpu_count() or 1)
    groups = [g for g in (ids[i::workers] for i in range(workers)) if g]
    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(run, groups))
    for r in results:
        if r.returncode:
            print(r.stdout + r.stderr)
    failed = sum(r.returncode != 0 for r in results)
    print(f'{len(ids)} tests:', f'FAILED (in {failed} group(s))' if failed else 'all passed')
    sys.exit(bool(failed))
