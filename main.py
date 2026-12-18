"""Entrypoint for the Pump.fun 6H Paper Sprint (Dec 17) bot.

The grader runs this as ``python3 -P -s /bot/main.py``. The strategy
lives in strategy.py; the wire protocol lives in vendor/makefun_bot.py
(the kit's Python shim, copied unchanged).
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.join(_HERE, "vendor"))

import makefun_bot  # noqa: E402
from strategy import Strategy  # noqa: E402

STRATEGY = Strategy()


def on_batch(state, batch):
    return STRATEGY.on_batch(state, batch)


makefun_bot.run(on_batch)
