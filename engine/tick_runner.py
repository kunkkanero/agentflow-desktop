"""Lightweight local tick runner for bounded goal & iteration state machines.

No extra model client or heavy daemon required. Friends who do not use an
external dispatcher can run `--once` or `--watch` while an authorized goal is
active, and it exits cleanly once all tracked iterations reach ACCEPTED/BLOCKED.
"""
from __future__ import annotations
import argparse
import json
import sys
import time
from pathlib import Path

ENGINE_DIR = Path(__file__).resolve().parent
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))

import desktop_iterations as iterations


def run_once():
    return iterations.service(ENGINE_DIR)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--watch', action='store_true', help='Poll until all active iterations reach terminal states')
    parser.add_argument('--interval', type=float, default=5.0, help='Seconds between ticks in --watch mode (default: 5)')
    parser.add_argument('--max-ticks', type=int, default=360, help='Bounded safety cap on watch ticks (default: 360)')
    args = parser.parse_args()

    if not args.watch:
        print(json.dumps(run_once(), ensure_ascii=False, indent=2))
        return

    for tick_num in range(1, max(1, args.max_ticks) + 1):
        outcomes = run_once()
        active = [o for o in outcomes if o.get('status') not in iterations.TERMINAL]
        print(json.dumps({'tick': tick_num, 'outcomes': outcomes}, ensure_ascii=False), flush=True)
        if not active:
            break
        time.sleep(max(1.0, args.interval))


if __name__ == '__main__':
    main()
