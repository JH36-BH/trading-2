#!/usr/bin/env python3
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk.engine import run
if __name__ == "__main__":
    once = "--once" in sys.argv
    n = None
    if "--loops" in sys.argv:
        n = int(sys.argv[sys.argv.index("--loops") + 1])
    run(once=once, max_loops=n)
