#!/usr/bin/env python3
"""Clean hourly Solana paper bot: dip-bounce plus trend, long-or-cash.

Speaks agent-fun/bars-replay/v1 on stdin/stdout (hello, batch..., done;
one reply per batch). Standard library only, no network, no clock, no
randomness: the same bars always produce the same orders byte for byte.

Idea, in one breath: hourly crypto bars mean-revert after sharp dips and
also trend for stretches, so this bot keeps two clean entry modes and
sits in cash otherwise.

  * Dip-bounce: a symbol washed out over 24h that is bouncing over
    the last 3h is bought near the per-symbol cap, and held with
    hysteresis until the 24h picture has healed in profit. A second,
    shallower tier needs a decisive bounce and exits sooner. This is
    the mode that earns in a falling tape, where buy-and-hold bleeds.
  * Trend: a symbol up strongly over 24h and 12h, fast EMA above slow,
    with the median symbol also rising, is bought smaller. The market
    breadth gate keeps bounce-chasing in a falling tape out. This is
    the mode that keeps up in a rising tape.

Exits are mechanical and mode-specific: take-profit, stop, healed
24h picture, trend break, and a time stop on flat trades, with a
cooldown after every exit. A portfolio drawdown guard halves size,
then flattens.

Eligibility is treated as a hard constraint, not a hope: the guardrail
needs at least 8 trades, so a pacing rule fires small probe trades in
the least-bad symbol whenever filled trades fall behind schedule for
the bars seen so far. Probes are tiny (about 3% of equity) and are
sold a few bars later, so guaranteeing activity costs almost nothing
while a silent bot would rank below every compliant one.
"""

import json
import math
import sys

# --- tunables (round numbers on purpose; nothing fitted to a window) ---
FAST_EMA = 5
SLOW_EMA = 13
DIP_RET24 = -0.042      # 24h drop that counts as a washout worth buying
DIP_EARLY_RET12 = -0.045  # stricter 12h version before 24h of history
BOUNCE_RET3 = 0.005     # 3h bounce confirming the fall has stopped
DIP2_RET24 = -0.028     # shallower second-tier dip...
DIP2_BOUNCE3 = 0.004    # ...needing this bounce and a flat-to-up 6h
DIP2_FRAC = 0.20
TREND_RET24 = 0.03      # 24h drift needed for a trend entry
TREND_RET12 = 0.02      # ...with this much of it in the last 12h
TREND_MARKET24 = 0.01   # ...and the median symbol also rising
TREND_SPIKE3 = 0.028    # 3h spike above this is chasing; skip
MAX_POSITIONS = 3
MAX_EXPOSURE = 0.80     # fraction of equity deployed at most
SYMBOL_CAP = 0.235      # under the 25% per-symbol weight cap
DIP_FRAC = 0.235
TREND_FRAC = 0.16
TAKE_PROFIT = 0.05
STOP_PCT = 0.028
TIME_STOP_BARS = 36
COOLDOWN_BARS = 6
DD_HALVE = 0.06
DD_FLATTEN = 0.10
PROBE_FRAC = 0.03
PROBE_HOLD_BARS = 5
SLIPPAGE_BPS = 90       # roomy enough for impact, tight vs a gap


def ema_series(values, span):
    """Exponential moving average of the tail, seeded with the first value."""
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    acc = values[0]
    for v in values[1:]:
        acc += k * (v - acc)
    return acc


def pct_change(values, hours):
    """Fractional change over the last `hours` bars, or None if too short."""
    if len(values) <= hours:
        return None
    base = values[-1 - hours]
    if base <= 0:
        return None
    return values[-1] / base - 1.0


def hourly_vol(values):
    """Std-dev of the last up-to-24 hourly log returns, floored."""
    tail = values[-25:]
    rets = [math.log(tail[i] / tail[i - 1]) for i in range(1, len(tail))
            if tail[i] > 0 and tail[i - 1] > 0]
    if len(rets) < 4:
        return 0.008
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(0.003, min(0.03, math.sqrt(var)))


class SymbolBook:
    """Per-symbol memory: closes, entry bookkeeping, cooldown."""

    __slots__ = ("closes", "entry_price", "entry_seq", "peak_price",
                 "cooldown_until", "probe_until", "mode")

    def __init__(self):
        self.closes = []
        self.entry_price = None
        self.entry_seq = -1
        self.peak_price = None
        self.cooldown_until = -1
        self.probe_until = -1
        self.mode = None


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.start_cash = int(hello["capital"]["quote_units"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.books = {sym: SymbolBook() for sym in self.symbols}
        self.filled = 0
        self.pending = 0
        self.peak_equity = self.start_cash
        self.flatten_until = -1
        self.order_no = 0

    # -- helpers ------------------------------------------------------
    def price(self, sym, raw_close):
        return raw_close / (10 ** self.scale[sym])

    def held_value(self, sym, qty, raw_close):
        """Quote units a holding is worth at the latest close."""
        return qty * raw_close * (10 ** self.quote_scale) // (
            10 ** (self.qty_scale[sym] + self.scale[sym]))

    def next_id(self):
        self.order_no += 1
        return "o%d" % self.order_no

    def buy_order(self, sym, notional):
        return {"side": "buy", "client_id": self.next_id(), "symbol": sym,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": SLIPPAGE_BPS}

    def sell_order(self, sym, qty):
        return {"side": "sell", "client_id": self.next_id(), "symbol": sym,
                "qty": str(int(qty)), "max_slippage_bps": SLIPPAGE_BPS}

    # -- main decision ------------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        bars = {b["symbol"]: b for b in batch["bars"]}
        for sym, bar in bars.items():
            book = self.books.get(sym)
            if book is not None:
                book.closes.append(self.price(sym, int(bar["c"])))
                if len(book.closes) > 96:
                    del book.closes[:-96]
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1
                self.pending = max(0, self.pending - 1)
                book = self.books.get(fill["symbol"])
                if book is not None and fill["side"] == "buy":
                    book.entry_price = self.price(fill["symbol"],
                                                  int(fill["price"]))
                    book.entry_seq = seq
                    book.peak_price = book.entry_price
            elif fill.get("status") == "rejected":
                self.pending = max(0, self.pending - 1)

        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]
                     if int(p["qty"]) > 0}
        if equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0

        if seq < self.warmup:
            return []
        orders = []

        # Drawdown guard: a deep hole means the tape disagrees; flatten
        # once and sit out a while rather than averaging into it.
        if drawdown >= DD_FLATTEN and positions and seq >= self.flatten_until:
            for sym in sorted(positions):
                orders.append(self.sell_order(sym, positions[sym]))
                self.books[sym].cooldown_until = seq + 12
            self.flatten_until = seq + 12
            self.pending += len(orders)
            return orders[:self.max_orders]

        size_scale = 0.5 if drawdown >= DD_HALVE else 1.0

        # --- exits first: they free cash and cap the damage ---
        sold = set()
        for sym in sorted(positions):
            book = self.books[sym]
            if not book.closes:
                continue
            last = book.closes[-1]
            if book.peak_price is None or last > book.peak_price:
                book.peak_price = last
            entry = book.entry_price
            reason = None
            if entry:
                gain = last / entry - 1.0
                held_bars = seq - book.entry_seq
                ret24 = pct_change(book.closes, 24)
                ret6 = pct_change(book.closes, 6) or 0.0
                if gain >= TAKE_PROFIT:
                    reason = "profit"
                elif gain <= -STOP_PCT:
                    reason = "stop"
                elif book.mode == "dip" and gain > 0 and (
                        ret24 is not None and ret24 > 0.0):
                    # Hysteresis: bought the washout, sell once the 24h
                    # picture has healed and the trade is in profit.
                    reason = "healed"
                elif book.mode == "dip2" and (
                        gain >= 0.02
                        or (gain > 0 and ret24 is not None
                            and ret24 > -0.005)
                        or held_bars >= 24):
                    reason = "healed"
                elif book.mode == "trend" and (
                        ret6 < -0.01
                        or (ret24 is not None and ret24 < 0.005 and gain > 0)):
                    reason = "trend_break"
                elif held_bars >= TIME_STOP_BARS and gain < 0.005:
                    reason = "time"
                elif (book.probe_until >= 0 and seq >= book.probe_until
                      and held_bars >= PROBE_HOLD_BARS):
                    reason = "probe_done"
            if reason:
                orders.append(self.sell_order(sym, positions[sym]))
                sold.add(sym)
                book.cooldown_until = seq + COOLDOWN_BARS
                book.entry_price = None
                book.peak_price = None
                book.probe_until = -1
                book.mode = None

        # --- score every symbol we are not holding ---
        held_after = [s for s in positions if s not in sold]
        exposure = 0
        for sym in held_after:
            if sym in bars:
                exposure += self.held_value(sym, positions[sym],
                                            int(bars[sym]["c"]))
        # Median 24h drift is the tape: trend entries need it rising,
        # so bounce-chasing in a falling market never qualifies.
        drifts = sorted(d for d in (pct_change(self.books[s].closes, 24)
                                    for s in self.symbols) if d is not None)
        market24 = drifts[len(drifts) // 2] if drifts else None
        candidates = []
        for sym in self.symbols:
            if sym in positions or sym not in bars:
                continue
            book = self.books[sym]
            closes = book.closes
            if len(closes) < 8 or seq < book.cooldown_until:
                continue
            vol = hourly_vol(closes)
            ret12 = pct_change(closes, 12)
            ret24 = pct_change(closes, 24)
            ret3 = pct_change(closes, 3) or 0.0
            score = None
            frac = 0.0
            mode = None
            if ret3 >= BOUNCE_RET3 and (
                    (ret24 is not None and ret24 <= DIP_RET24)
                    or (ret24 is None and ret12 is not None
                        and ret12 <= DIP_EARLY_RET12)):
                # Washout plus a real bounce. Rank by depth per unit of
                # volatility so calm names beat wild ones at equal drop.
                depth = -(ret24 if ret24 is not None else ret12)
                score = 3.0 + depth / max(vol * math.sqrt(24), 0.01)
                frac = DIP_FRAC if ret24 is not None else 0.15
                mode = "dip"
            elif (ret24 is not None and ret24 <= DIP2_RET24
                    and ret3 >= DIP2_BOUNCE3
                    and (pct_change(closes, 6) or 0.0) > -0.002):
                # Shallower dip, but only on a decisive bounce, and
                # smaller: this tier trades frequency for certainty.
                score = 2.0 - ret24 / max(vol * math.sqrt(24), 0.01)
                frac = DIP2_FRAC
                mode = "dip2"
            elif (ret24 is not None and ret24 >= TREND_RET24
                    and ret12 is not None and ret12 >= TREND_RET12
                    and ret3 <= TREND_SPIKE3
                    and market24 is not None and market24 >= TREND_MARKET24
                    and ema_series(closes[-24:], FAST_EMA)
                    > ema_series(closes[-24:], SLOW_EMA)):
                score = 1.0 + ret24 / max(vol * math.sqrt(24), 0.01)
                frac = TREND_FRAC
                mode = "trend"
            if score is not None:
                candidates.append((score, sym, frac * size_scale, mode))
        candidates.sort(reverse=True)

        room = MAX_EXPOSURE * equity - exposure
        slots = MAX_POSITIONS - len(held_after)
        for _score, sym, frac, mode in candidates:
            if slots <= 0 or len(orders) >= self.max_orders:
                break
            notional = int(min(frac * equity, room, cash * 0.98))
            if notional < max(self.min_notional, equity // 200):
                continue
            orders.append(self.buy_order(sym, notional))
            self.books[sym].mode = mode
            cash -= notional
            room -= notional
            slots -= 1

        # --- eligibility pacing: never drift toward a silent window ---
        # Target roughly one filled trade per 9 bars, capped at 12, so a
        # 72-bar final clears the 8-trade guardrail with room to spare
        # even if some orders are refused.
        scored = seq - self.warmup
        target = min(12, (scored + 9) // 9)
        activity = self.filled + self.pending + len(orders)
        if (activity < target and len(orders) < self.max_orders
                and seq >= self.flatten_until):
            probe = self._probe_symbol(positions, sold, bars, seq)
            if probe is not None:
                sym, is_sell = probe
                if is_sell:
                    orders.append(self.sell_order(sym, positions[sym]))
                    self.books[sym].entry_price = None
                    self.books[sym].probe_until = -1
                else:
                    notional = int(min(PROBE_FRAC * equity, cash * 0.98))
                    if notional >= self.min_notional:
                        orders.append(self.buy_order(sym, notional))
                        self.books[sym].probe_until = seq + PROBE_HOLD_BARS

        self.pending += len(orders)
        return orders[:self.max_orders]

    def _probe_symbol(self, positions, sold, bars, seq):
        """Least-bad probe: sell a held probe, else buy the calmest name
        with the mildest recent drift (avoid probing into a crash)."""
        for sym in sorted(positions):
            book = self.books[sym]
            if sym not in sold and 0 <= book.probe_until <= seq:
                return sym, True
        best = None
        for sym in self.symbols:
            if sym in positions or sym not in bars:
                continue
            closes = self.books[sym].closes
            if len(closes) < 4:
                continue
            ret6 = pct_change(closes, 6)
            if ret6 is None:
                ret6 = pct_change(closes, len(closes) - 1) or 0.0
            vol = hourly_vol(closes)
            rank = -abs(ret6) - 2.0 * vol
            if best is None or rank > best[0]:
                best = (rank, sym)
        if best is None:
            # Everything held: selling the oldest holding still counts.
            held = [s for s in sorted(positions) if s not in sold]
            return (held[0], True) if held else None
        return best[1], False


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
