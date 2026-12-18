"""Launch-scalp paper-trading strategy for the Pump.fun 6H Paper Sprint
(Dec 17 round).

Idea, calibrated on the kit's dev window (128k events, 1222 new curves):
most new bonding curves die flat, but the ones that catch a bid rise fast
in their first trades, and the demand shows up before the price does.
The first few trades separate the runners from the dead coins: coins
whose opening buys already total >= 6 SOL within their first 5 trades
are the ones worth riding, while the price is still within +50% of
creation -- the same demand signal read before the price has run away.

The edge is small and the fees are not: a 0.15 SOL buy pays ~125 bps of
protocol + creator fees plus a fixed tx fee each way, so a round trip
needs roughly +3% just to break even. Two things keep the run above
water on the dev window:

1. Entries are full size only (0.15 SOL, capped at 90% of the harness's
   1%-of-real-reserve per-batch buy cap, never under the 0.01 SOL
   round-trip minimum). Half-size entries were tried and lost more: the
   fee is mostly proportional, so a smaller ticket keeps the fee and
   shrinks the win.
2. Exits are fast. Take profit +30%, stop loss -8%, trailing stop -10%
   from the peak once up 10% -- but the binding exit is the age-out:
   a position is sold once it is more than 2 slots old. Sweeps over
   the age-out (20 / 10 / 8 / 5 / 3 / 2 / 1 slots) showed the run
   improving monotonically down to 2 slots and falling again at 1:
   at 2 slots the bot is a pure launch scalp -- in on the opening
   burst, out before the dump -- and the win rate rises to ~29% with
   the winners (the few real runners) paying for the losers.

Two mechanics the strategy has to respect, learned on the dev replay:

1. A coin whose real reserves collapse to ~0 leaves a position that
   cannot be sold at all: a full sell pays out more quote than the
   curve holds, so the harness refuses it for size, and the dead slot
   blocks new entries until the run flattens. So exits drain a
   position in chunks sized so each chunk's quote stays under the real
   reserves, freeing the slot over a few batches instead of never.
2. The reserves the harness judges an order against are the recorded
   reserves shifted by the bot's own net flow into the curve. The
   protocol shim's curves mix recorded and shifted values, so this
   strategy keeps its own recorded reserves per mint plus its own net
   flow (from its fills), and recomputes the shifted reserves exactly
   the way the harness does, for pricing, sizing and exits.

Dev replay (kit ``grade-local``): net **+0.0407 SOL** over 49 round
trips (44 distinct coins), max drawdown 0.0055, win rate 28.6% -- above
the hold-cash baseline (0 SOL) and the equal-weight house baseline
(-0.0193 SOL on the same window).

All prices are exact rational ratios of reserves (Fraction), all
iteration follows first-seen order, and nothing reads the clock, the
environment or unseeded randomness, so two runs agree byte for byte.
"""

from fractions import Fraction

LAMPORTS_PER_SOL = 1_000_000_000
TARGET_BUY_LAMPORTS = 150_000_000  # 0.15 SOL
MIN_BUY_LAMPORTS = 10_000_000  # 0.01 SOL, the round-trip minimum
MAX_POSITIONS = 5

MIN_TRADES = 3
# Launch entry: within the first LAUNCH_TRADES_MAX trades, once the
# opening buys already total LAUNCH_VOL, while the price is still
# within LAUNCH_CAP of the creation price.
LAUNCH_TRADES_MAX = 5
LAUNCH_VOL_LAMPORTS = 6_000_000_000  # 6 SOL of buys in the opening trades
LAUNCH_CAP_NUM = 150  # price <= 150% of creation price
LAUNCH_CAP_DEN = 100
# Full size from LAUNCH_VOL_FULL; below it the entry takes TIER2_SIZE
# of the usual size. Tuned to equal LAUNCH_VOL, so every entry that
# clears the volume bar is full size.
LAUNCH_VOL_FULL_LAMPORTS = 6_000_000_000
TIER2_SIZE_NUM = 1
TIER2_SIZE_DEN = 4
# Minimum real SOL reserve a coin must have before it is bought.
MIN_REAL_RESERVE_LAMPORTS = 0  # 0 = off
# Minimum cumulative buy volume (lamports of quote) since creation.
MIN_BUY_VOLUME_LAMPORTS = 0  # 0 = off

TAKE_PROFIT_NUM = 130  # +30%
TAKE_PROFIT_DEN = 100
STOP_LOSS_NUM = 92  # -8%
STOP_LOSS_DEN = 100
TRAIL_ARM_NUM = 110  # trailing stop arms once up 10%
TRAIL_ARM_DEN = 100
TRAIL_DROP_NUM = 90  # sell when 10% under the peak
TRAIL_DROP_DEN = 100
MAX_AGE_SLOTS = 2  # age out: the launch scalp exits fast

BUY_SLIPPAGE_BPS = 500
SELL_SLIPPAGE_BPS = 1000
# An exit sell's curve quote stays under this share of the real
# reserves, so it is never refused for size.
SELL_RESERVE_SHARE_NUM = 90
SELL_RESERVE_SHARE_DEN = 100


def _shifted(rec, off):
    """Recorded reserves shifted by the bot's net flow, exactly as the
    harness's offsetReserves does: the shift is scaled down alike when
    it would take a real reserve below zero."""
    vq, vt, rq, rt = rec
    oq, ot = off
    num, den = 1, 1
    if ot > rt:
        num, den = rt, ot
    if oq < 0 and rq * den < num * -oq:
        num, den = rq, -oq

    def scale(x):
        if num == den:
            return x
        return (x * num) // den if x >= 0 else -((-x * num) // den)

    q, t = scale(oq), scale(ot)
    return (vq + q, vt - t, rq + q, rt - t)


def _price(res):
    """SOL per token as an exact Fraction, or None when unknowable."""
    vq, vt, _rq, _rt = res
    if vt <= 0 or vq <= 0:
        return None
    return Fraction(vq, vt)


class Strategy:
    def __init__(self):
        # mint -> creation price (Fraction), first seen at CreateEvent or first trade
        self.create_price = {}
        # mint -> [buys, sells] seen so far
        self.flow = {}
        # mint -> [vq, vt, rq, rt] recorded reserves, latest known
        self.rec = {}
        # mint -> [quote, tokens] net flow of the bot's own fills
        self.offset = {}
        # mint -> highest price (Fraction) seen since creation
        self.peak_price = {}
        # mint -> cumulative buy quote (lamports) since creation
        self.buy_volume = {}
        # mint -> {"entry": Fraction, "slot": int, "peak": Fraction}
        self.entries = {}
        # mints with a buy awaiting its fill
        self.pending_buy_mints = set()
        # mints with a sell awaiting its fill
        self.pending_sells = set()

    # -- bookkeeping ---------------------------------------------------
    def _record_events(self, batch):
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                vt = int(event["virtual_token_reserves"])
                vq = int(event["virtual_quote_reserves"])
                if mint not in self.create_price and vt > 0 and vq > 0:
                    self.create_price[mint] = Fraction(vq, vt)
                self.rec[mint] = [vq, vt, int(event["real_token_reserves"]), 0]
                continue
            if kind == "TradeEvent":
                counts = self.flow.setdefault(mint, [0, 0])
                if event["is_buy"]:
                    counts[0] += 1
                    self.buy_volume[mint] = self.buy_volume.get(mint, 0) + int(
                        event["quote_amount"]
                    )
                else:
                    counts[1] += 1
                rec = [
                    int(event["virtual_quote_reserves"]),
                    int(event["virtual_token_reserves"]),
                    int(event["real_quote_reserves"]),
                    int(event["real_token_reserves"]),
                ]
                self.rec[mint] = rec
                price_now = _price(rec)
                if price_now is not None:
                    if mint not in self.create_price:
                        self.create_price[mint] = price_now
                    peak = self.peak_price.get(mint)
                    if peak is None or price_now > peak:
                        self.peak_price[mint] = price_now

    def _shifted_reserves(self, mint):
        rec = self.rec.get(mint)
        if rec is None:
            return None
        return _shifted(rec, self.offset.get(mint, [0, 0]))

    # -- fills ---------------------------------------------------------
    def _apply_fills(self, state, batch):
        for fill in batch["fills"]:
            mint = fill["mint"]
            cid = fill["client_id"]
            if fill["side"] == "buy" and mint in self.pending_buy_mints:
                self.pending_buy_mints.discard(mint)
                if fill["status"] == "filled":
                    tokens = int(fill["token_amount"])
                    quote = int(fill["quote_lamports"])
                    fee = int(fill["fee_lamports"])
                    if tokens > 0 and quote > 0:
                        price = Fraction(quote, tokens)
                        self.entries[mint] = {
                            "entry": price,
                            "slot": int(fill["slot"]),
                            "peak": price,
                        }
                    off = self.offset.setdefault(mint, [0, 0])
                    off[0] += quote - fee  # curve quote the buy moved
                    off[1] += tokens
            elif fill["side"] == "sell":
                if mint in self.pending_sells:
                    self.pending_sells.discard(mint)
                if fill["status"] == "filled" and not cid.startswith("_writeoff"):
                    # A harness close (_complete/_flatten) moves the
                    # curve like a sell; a writeoff does not.
                    tokens = int(fill["token_amount"])
                    quote = int(fill["quote_lamports"])
                    fee = int(fill["fee_lamports"])
                    off = self.offset.setdefault(mint, [0, 0])
                    off[0] -= quote + fee
                    off[1] -= tokens

    # -- exits ---------------------------------------------------------
    def _exits(self, state, batch):
        orders = []
        for mint, holding in state.positions.items():
            if mint in self.pending_sells:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            res = self._shifted_reserves(mint)
            if res is None:
                continue
            price = _price(res)
            if price is None:
                continue
            entry = self.entries.get(mint)
            if entry is None:
                # Fall back to the position's cost basis.
                tokens = holding.token_amount
                if tokens <= 0:
                    continue
                entry_price = Fraction(holding.cost_lamports, tokens)
                entry = {"entry": entry_price, "slot": state.slot, "peak": entry_price}
                self.entries[mint] = entry
            if price > entry["peak"]:
                entry["peak"] = price
            base = entry["entry"]
            sell = False
            if price * TAKE_PROFIT_DEN >= base * TAKE_PROFIT_NUM:
                sell = True  # +30% take profit
            elif price * STOP_LOSS_DEN <= base * STOP_LOSS_NUM:
                sell = True  # -8% stop loss
            elif state.slot - entry["slot"] > MAX_AGE_SLOTS:
                sell = True  # age out: the scalp exits fast
            elif (
                entry["peak"] * TRAIL_ARM_DEN >= base * TRAIL_ARM_NUM
                and price * TRAIL_DROP_DEN <= entry["peak"] * TRAIL_DROP_NUM
            ):
                sell = True  # trailing stop, 10% under the peak
            if sell:
                # Size the sell so its curve quote stays under the real
                # reserves: a full sell of a big position on a thin curve
                # is refused for size, and the slot stays blocked. Sell
                # what fits (q(t) = t*vq/(vt+t) <= share*rq  ->  t <=
                # share*rq*vt/(vq-share*rq)); the rest drains next batch.
                # A chunk whose proceeds would not even cover its tx fee
                # several times over is not worth sending: leave the dust
                # for the run's flatten instead of bleeding fees on it.
                tokens = holding.token_amount
                vq, vt, rq, _rt = res
                share_q = (rq * SELL_RESERVE_SHARE_NUM) // SELL_RESERVE_SHARE_DEN
                if vq > share_q and vt > 0 and rq > 0:
                    room = (share_q * vt) // (vq - share_q)
                    if room < tokens:
                        tokens = room
                if tokens <= 0:
                    continue
                q_out = (tokens * vq) // (vt + tokens) if vt + tokens > 0 else 0
                if q_out <= 5 * state.tx_fee_lamports():
                    continue
                orders.append(
                    {
                        "side": "sell",
                        "mint": mint,
                        "token_amount": tokens,
                        "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    }
                )
                self.pending_sells.add(mint)
        return orders

    # -- entries -------------------------------------------------------
    def _entries(self, state, batch):
        orders = []
        if state.committed_position_count() >= MAX_POSITIONS:
            return orders
        free_cash = state.free_cash_lamports()
        tx_fee = state.tx_fee_lamports()
        for event in batch["events"]:
            if event["event"] != "TradeEvent":
                continue
            mint = event["mint"]
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            counts = self.flow.get(mint, [0, 0])
            if state.committed_position_count() >= MAX_POSITIONS:
                break
            if mint in state.positions or mint in self.pending_sells:
                continue
            if mint in self.pending_buy_mints:
                continue
            if any(
                p.order["mint"] == mint and p.order["side"] == "buy"
                for p in state.pending.values()
            ):
                continue
            if curve.trades < MIN_TRADES:
                continue
            res = self._shifted_reserves(mint)
            if res is None:
                continue
            if res[2] < MIN_REAL_RESERVE_LAMPORTS:
                continue  # too thin to ever sell out of again
            if counts[0] <= counts[1]:
                continue  # need buy pressure, not just a price print
            price = _price(res)
            if price is None:
                continue
            p0 = self.create_price.get(mint)
            if p0 is None:
                continue
            # Launch entry: within the first trades, once the opening
            # buys already total LAUNCH_VOL, while the price is still
            # within LAUNCH_CAP of creation.
            if curve.trades > LAUNCH_TRADES_MAX:
                continue  # the launch window has passed
            if self.buy_volume.get(mint, 0) < LAUNCH_VOL_LAMPORTS:
                continue  # the opening tape shows too little demand
            if price * LAUNCH_CAP_DEN > p0 * LAUNCH_CAP_NUM:
                continue  # already ran away; do not chase the top
            size_num, size_den = 1, 1  # full size unless a tier says otherwise
            if self.buy_volume.get(mint, 0) < LAUNCH_VOL_FULL_LAMPORTS:
                size_num, size_den = TIER2_SIZE_NUM, TIER2_SIZE_DEN
            if self.buy_volume.get(mint, 0) < MIN_BUY_VOLUME_LAMPORTS:
                continue  # the move rode on too little real demand
            cap = (res[2] * 100) // 10_000  # 1% of real reserves
            size = min(TARGET_BUY_LAMPORTS, (cap * 9) // 10)
            size = (size * size_num) // size_den
            if size < MIN_BUY_LAMPORTS:
                continue
            if free_cash < size + tx_fee:
                continue
            orders.append(
                {
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": size,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                }
            )
            self.pending_buy_mints.add(mint)
            free_cash -= size + tx_fee
            if len(orders) >= 16:
                break
        return orders

    def on_batch(self, state, batch):
        self._record_events(batch)
        self._apply_fills(state, batch)
        orders = self._exits(state, batch)
        orders.extend(self._entries(state, batch))
        return orders
