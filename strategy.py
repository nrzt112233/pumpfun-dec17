"""A launch-scalp bot for the Pump.fun 6H Paper Sprint, Dec 17 round.

What the bot bets on: a fresh bonding curve either catches a bid in its
first handful of trades or it never does. On the kit's dev window (about
128k events, 1222 new curves) the coins whose opening buys already add
up to 6 SOL inside their first five trades are the only ones worth
touching, and only while their price has not yet run more than 50% past
where the curve was created. The demand arrives before the price does,
so the bot buys the demand, not the move.

Why the holding period is two slots: the round trip is expensive. A
0.15 SOL buy pays 95 bps protocol plus 30 bps creator on the quote, and
the same again on the way out, plus a fixed 5,000 + 100,000 lamports of
tx fees per order -- about 3% of the ticket before the price has moved
at all. A sweep of the maximum holding time over 20, 10, 8, 5, 3, 2 and
1 slots on the dev window improved the result at every step down to 2
slots and got worse again at 1: at 2 slots the bot is a pure opening
scalp, in on the burst and gone before the dump, with a 28.6% win rate
and the few genuine runners paying for the losers. Take profit sits at
+30% and the stop loss at -8%, with a trailing stop 10% below the peak
once the trade is 10% up, but in practice the two-slot age-out does
most of the exiting.

Two pieces of plumbing matter more than the signal:

* A curve whose real reserves have collapsed to almost nothing cannot
  be sold out of: a full sell would pay out more quote than the curve
  holds, the harness refuses it for size, and the slot stays occupied
  until the run ends. Exits therefore sell in chunks, each chunk sized
  so the quote it draws stays under 90% of the real reserves, and the
  rest drains over the following batches.
* The harness judges orders against the recorded reserves shifted by
  the bot's own net flow into the curve. The shim hands the bot a mix
  of recorded and shifted numbers, so the bot tracks the recorded
  reserves itself, tracks its own net flow from its fills, and rebuilds
  the shifted reserves with the same scaling the harness uses, for
  pricing, sizing and exits alike.

Dev replay (kit ``grade-local``): net **+0.0407 SOL** across 49 round
trips on 44 distinct coins, worst drawdown 0.0055, 28.6% of trips
profitable -- above holding cash (0 SOL) and above the equal-weight
house baseline (-0.0193 SOL on the same window).

Determinism: prices are exact fractions of reserve ratios, every loop
follows first-seen order, and the code never reads the clock, the
environment, or unseeded randomness, so two runs agree byte for byte.
"""

from fractions import Fraction

LAMPORTS_PER_SOL = 10**9
TICKET_LAMPORTS = 150_000_000  # 0.15 SOL per entry
FLOOR_LAMPORTS = 10_000_000  # 0.01 SOL: smallest round trip worth doing
MAX_OPEN = 5

# A curve must have printed this many trades before it can be bought.
MIN_TAPE = 3
# The launch window: buy inside the first OPEN_TRADES trades, once the
# opening buys total at least OPEN_BUY_SOL, while the price is no more
# than OPEN_CAP above the creation price.
OPEN_TRADES = 5
OPEN_BUY_SOL = 6
OPEN_CAP_NUM = 150
OPEN_CAP_DEN = 100
# Entries at or above FULL_SOL take the full ticket; between OPEN_BUY_SOL
# and FULL_SOL they take SMALL_SHARE of it. Both bars sit at 6 SOL, so
# every entry that qualifies is a full ticket.
FULL_SOL = 6
SMALL_SHARE_NUM = 1
SMALL_SHARE_DEN = 4
# Reserve floors, both off (0): the launch filter already keeps the bot
# off curves too thin to exit.
MIN_REAL_LAMPORTS = 0
MIN_BUY_LAMPORTS = 0

# Exits, as fractions of the entry price.
WIN_NUM = 130  # take profit at +30%
WIN_DEN = 100
LOSS_NUM = 92  # stop loss at -8%
LOSS_DEN = 100
TRAIL_ON_NUM = 110  # trailing stop arms once 10% up
TRAIL_ON_DEN = 100
TRAIL_OFF_NUM = 90  # ...and fires 10% below the peak
TRAIL_OFF_DEN = 100
# The scalp's real exit: sell once the position is older than this many
# slots past its fill.
MAX_HOLD_SLOTS = 2

BUY_SLIP_BPS = 500
SELL_SLIP_BPS = 1000
# Each exit chunk's quote stays under this share of the real reserves.
EXIT_SHARE_NUM = 90
EXIT_SHARE_DEN = 100


def _apply_offset(book, drift):
    """Shift recorded reserves by the bot's net flow, the way the
    harness's offsetReserves does: the shift is scaled down in the same
    proportion when it would push a real reserve below zero."""
    vq, vt, rq, rt = book
    oq, ot = drift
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


def _quote_per_token(res):
    """SOL per token as an exact Fraction, or None if the curve cannot
    be priced from these reserves."""
    vq, vt, _rq, _rt = res
    if vt <= 0 or vq <= 0:
        return None
    return Fraction(vq, vt)


class Strategy:
    """Keeps the tape per mint and decides one batch at a time."""

    def __init__(self):
        # mint -> price at creation (Fraction), from the CreateEvent or
        # the first trade seen
        self.born_price = {}
        # mint -> [buy trades, sell trades] so far
        self.tape = {}
        # mint -> [vq, vt, rq, rt] recorded reserves, latest seen
        self.books = {}
        # mint -> [quote, tokens] the bot's own net flow, from its fills
        self.drift = {}
        # mint -> highest price (Fraction) since creation
        self.high_water = {}
        # mint -> buy quote (lamports) since creation
        self.bought_lamports = {}
        # mint -> {"entry": Fraction, "slot": int, "peak": Fraction}
        self.open_entries = {}
        # mints with a buy order still awaiting its fill
        self.awaiting_buy = set()
        # mints with a sell order still awaiting its fill
        self.awaiting_sell = set()

    def on_batch(self, state, batch):
        self._note_events(batch)
        self._note_fills(state, batch)
        orders = self._close_positions(state, batch)
        orders.extend(self._open_positions(state, batch))
        return orders

    # -- tape ----------------------------------------------------------
    def _note_events(self, batch):
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                vt = int(event["virtual_token_reserves"])
                vq = int(event["virtual_quote_reserves"])
                if mint not in self.born_price and vt > 0 and vq > 0:
                    self.born_price[mint] = Fraction(vq, vt)
                self.books[mint] = [vq, vt, int(event["real_token_reserves"]), 0]
                continue
            if kind == "TradeEvent":
                tally = self.tape.setdefault(mint, [0, 0])
                if event["is_buy"]:
                    tally[0] += 1
                    self.bought_lamports[mint] = self.bought_lamports.get(
                        mint, 0
                    ) + int(event["quote_amount"])
                else:
                    tally[1] += 1
                self.books[mint] = [
                    int(event["virtual_quote_reserves"]),
                    int(event["virtual_token_reserves"]),
                    int(event["real_quote_reserves"]),
                    int(event["real_token_reserves"]),
                ]
                now = _quote_per_token(self.books[mint])
                if now is not None:
                    if mint not in self.born_price:
                        self.born_price[mint] = now
                    high = self.high_water.get(mint)
                    if high is None or now > high:
                        self.high_water[mint] = now

    def _live_reserves(self, mint):
        book = self.books.get(mint)
        if book is None:
            return None
        return _apply_offset(book, self.drift.get(mint, [0, 0]))

    # -- fills ---------------------------------------------------------
    def _note_fills(self, state, batch):
        for fill in batch["fills"]:
            mint = fill["mint"]
            cid = fill["client_id"]
            if fill["side"] == "buy" and mint in self.awaiting_buy:
                self.awaiting_buy.discard(mint)
                if fill["status"] == "filled":
                    tokens = int(fill["token_amount"])
                    quote = int(fill["quote_lamports"])
                    fee = int(fill["fee_lamports"])
                    if tokens > 0 and quote > 0:
                        self.open_entries[mint] = {
                            "entry": Fraction(quote, tokens),
                            "slot": int(fill["slot"]),
                            "peak": Fraction(quote, tokens),
                        }
                    flow = self.drift.setdefault(mint, [0, 0])
                    flow[0] += quote - fee  # quote the buy moved
                    flow[1] += tokens
            elif fill["side"] == "sell":
                if mint in self.awaiting_sell:
                    self.awaiting_sell.discard(mint)
                if fill["status"] == "filled" and not cid.startswith("_writeoff"):
                    # A harness close (_complete/_flatten) moves the
                    # curve like a sell; a writeoff does not.
                    tokens = int(fill["token_amount"])
                    quote = int(fill["quote_lamports"])
                    fee = int(fill["fee_lamports"])
                    flow = self.drift.setdefault(mint, [0, 0])
                    flow[0] -= quote + fee
                    flow[1] -= tokens

    # -- exits ---------------------------------------------------------
    def _close_positions(self, state, batch):
        orders = []
        for mint, holding in state.positions.items():
            if mint in self.awaiting_sell:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            res = self._live_reserves(mint)
            if res is None:
                continue
            price = _quote_per_token(res)
            if price is None:
                continue
            entry = self.open_entries.get(mint)
            if entry is None:
                # No fill on record: fall back to the cost basis.
                tokens = holding.token_amount
                if tokens <= 0:
                    continue
                basis = Fraction(holding.cost_lamports, tokens)
                entry = {"entry": basis, "slot": state.slot, "peak": basis}
                self.open_entries[mint] = entry
            if price > entry["peak"]:
                entry["peak"] = price
            base = entry["entry"]
            close = False
            if price * WIN_DEN >= base * WIN_NUM:
                close = True  # +30% take profit
            elif price * LOSS_DEN <= base * LOSS_NUM:
                close = True  # -8% stop loss
            elif state.slot - entry["slot"] > MAX_HOLD_SLOTS:
                close = True  # age out: the scalp exits fast
            elif (
                entry["peak"] * TRAIL_ON_DEN >= base * TRAIL_ON_NUM
                and price * TRAIL_OFF_DEN <= entry["peak"] * TRAIL_OFF_NUM
            ):
                close = True  # trailing stop, 10% under the peak
            if close:
                # Sell only what fits under the real reserves, so the
                # order is never refused for size: for q(t) =
                # t*vq/(vt+t) <= share*rq, t <= share*rq*vt/(vq-share*rq).
                # Whatever is left drains on the next batches. And a
                # chunk whose proceeds would not cover its own tx fee
                # several times over is not worth sending: leave the
                # dust for the run's flatten instead of bleeding fees.
                tokens = holding.token_amount
                vq, vt, rq, _rt = res
                share_q = (rq * EXIT_SHARE_NUM) // EXIT_SHARE_DEN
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
                        "max_slippage_bps": SELL_SLIP_BPS,
                    }
                )
                self.awaiting_sell.add(mint)
        return orders

    # -- entries -------------------------------------------------------
    def _open_positions(self, state, batch):
        orders = []
        if state.committed_position_count() >= MAX_OPEN:
            return orders
        cash = state.free_cash_lamports()
        tx_fee = state.tx_fee_lamports()
        for event in batch["events"]:
            if event["event"] != "TradeEvent":
                continue
            mint = event["mint"]
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            tally = self.tape.get(mint, [0, 0])
            if state.committed_position_count() >= MAX_OPEN:
                break
            if mint in state.positions or mint in self.awaiting_sell:
                continue
            if mint in self.awaiting_buy:
                continue
            if any(
                p.order["mint"] == mint and p.order["side"] == "buy"
                for p in state.pending.values()
            ):
                continue
            if curve.trades < MIN_TAPE:
                continue
            res = self._live_reserves(mint)
            if res is None:
                continue
            if res[2] < MIN_REAL_LAMPORTS:
                continue  # too thin to ever sell out of again
            if tally[0] <= tally[1]:
                continue  # need buy pressure, not just a price print
            price = _quote_per_token(res)
            if price is None:
                continue
            born = self.born_price.get(mint)
            if born is None:
                continue
            # The launch window has passed, the opening tape is too
            # thin, or the price already ran away: do not chase.
            if curve.trades > OPEN_TRADES:
                continue
            bought = self.bought_lamports.get(mint, 0)
            if bought < OPEN_BUY_SOL * LAMPORTS_PER_SOL:
                continue
            if price * OPEN_CAP_DEN > born * OPEN_CAP_NUM:
                continue
            if bought < MIN_BUY_LAMPORTS:
                continue
            share_num, share_den = 1, 1  # full ticket by default
            if bought < FULL_SOL * LAMPORTS_PER_SOL:
                share_num, share_den = SMALL_SHARE_NUM, SMALL_SHARE_DEN
            # One batch's buys are capped at 1% of the real reserves.
            cap = (res[2] * 100) // 10_000
            size = min(TICKET_LAMPORTS, (cap * 9) // 10)
            size = (size * share_num) // share_den
            if size < FLOOR_LAMPORTS:
                continue
            if cash < size + tx_fee:
                continue
            orders.append(
                {
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": size,
                    "max_slippage_bps": BUY_SLIP_BPS,
                }
            )
            self.awaiting_buy.add(mint)
            cash -= size + tx_fee
            if len(orders) >= 16:
                break
        return orders
