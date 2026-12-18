# pumpfun-dec17

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/nrzt112233/pumpfun-dec17/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/nrzt112233/pumpfun-dec17/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

A deterministic paper-trading bot for make.fun's
[Pump.fun 6H Paper Sprint (Dec 17)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
competition. Paper money only; no real funds traded.

## Strategy

Most new bonding curves die flat, but the ones that catch a bid rise fast
in their first trades, and the demand shows up before the price does.
So the bot buys at birth:

- within the first 5 trades, once the opening buys already total
  **>= 6 SOL** (full size);
- while the price is still within **+50%** of its creation price;
- size is `min(0.15 SOL, 90% of the 1%-of-real-reserve cap)`, never under
  the 0.01 SOL round-trip minimum;
- exits are fast: take profit **+30%**, stop loss **-8%**, trailing stop
  **-10%** from the peak once up 10%, and above all an age-out after
  **2 slots** — a pure launch scalp, in on the opening burst and out
  before the dump. Sweeping the age-out over 20 / 10 / 8 / 5 / 3 / 2 / 1
  slots on the dev window improved the run monotonically down to 2 slots
  and fell again at 1.

Dev replay (kit `grade-local`): net **+0.0407 SOL** over 49 round trips
(44 distinct coins), max drawdown 0.0055, win rate 28.6% — above the
hold-cash baseline (0 SOL) and the equal-weight house baseline
(-0.0193 SOL on the same window).

All prices are exact rational ratios of reserves; nothing reads the clock,
the environment, or unseeded randomness, so two runs agree byte for byte.

## Run it

```sh
python3 -P -s main.py
```

## Layout

- `main.py` — entrypoint (run as `python3 -P -s main.py`)
- `strategy.py` — the strategy
- `vendor/makefun_bot.py` — the kit's `agent-fun/replay/v2` protocol shim,
  copied unchanged from the competition kit

---

<sub>Entered on [make.fun](https://make.fun/?ref=1qwprxvn&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)</sub>
