"""Run the Dec 17 Pump.fun paper-trading bot.

The grader starts this file as ``python3 -P -s main.py``. All of the
trading logic lives in strategy.py; vendor/makefun_bot.py is the kit's
``agent-fun/replay/v2`` protocol shim, shipped unchanged, and it drives
the loop: read a batch, ask the strategy for orders, send them back.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.join(_HERE, "vendor"))

import makefun_bot  # noqa: E402
from strategy import Strategy  # noqa: E402

BOT = Strategy()


def decide(state, batch):
    return BOT.on_batch(state, batch)


makefun_bot.run(decide)
