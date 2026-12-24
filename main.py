#!/usr/bin/env python3
"""Clean hourly Solana paper bot: volatility-targeted momentum rotation.

Temperament: stay invested only while the tape pays for it. Every six
hours the bot ranks the universe by risk-adjusted momentum (blended 6h
and 12h returns divided by realised hourly volatility), keeps the best
three names that are actually trending up, and sizes them inversely to
their volatility so a wild memecoin never gets a major's weight. Total
exposure itself is volatility-targeted: quiet tape, more invested;
violent tape, mostly cash. That cash option is the whole edge against
buy-and-hold, which must ride every drawdown at full size.

- Starter book: on the first tradable bar (no history yet when there is
  no warm-up) it buys the liquid majors SOL/JITOSOL/WETH at 20% each,
  so a straight-up first day is not watched from the sidelines. The
  first rotation replaces whatever the ranking does not want.
- Ranking: score = (0.5*ret6 + 0.5*ret12) / (vol12 + 0.2%), eligible
  only when ret12 > 0 and the close sits above its 12h EMA. If nothing
  is eligible the target book is empty: all cash.
- Sizing: inverse-volatility weights inside a total exposure of
  clamp(1.2% / mean vol of the picks, 45%, 90%), each name capped at
  35% of equity and at the harness weight cap.
- Rebalance every 6 bars, and only on real change: a name leaving the
  top three is sold whole, a name more than 10 points overweight is
  trimmed, underweight names are topped up. Sells settle at the next
  open, so buys that depend on the proceeds wait one bar.
- Risk brakes: a position 4% under its entry close is cut (12h
  cooldown); equity 6% under its peak halves every position once per
  12h and halves rotation exposure too, so the next rotation cannot
  simply buy the brake back; 10% under the peak exits everything and
  rotations stay in cash while that drawdown lasts (re-buying into a
  live 10% brake would just be sold again next bar, burning fees).
  Drawdown guardrail is 25% -- these brakes trip long before it.
- Activity floor: the guardrail needs >= 8 trades in 72h. Rotations
  normally clear that easily; if *filled* trades (counted from the
  harness fills, not submitted orders, which may be rejected) are
  still under 10 by tradable hour 48, a small 6% buy is made each bar
  until they are not -- best-ranked unheld name first, and in a tape
  where nothing ranks (the all-cash bear case that otherwise strands
  the bot under the guardrail) the liquid majors as fallback.

Paper money only: orders go to the replay harness, never a real
wallet. Deterministic: no clock, no randomness, sorted iteration, and
the wire protocol (agent-fun/bars-replay/v1) is spoken directly with
the standard library -- one JSON line in, one reply line out.
"""

import json
import math
import sys

MAJORS = ("SOL", "JITOSOL", "WETH")
STARTER_WEIGHT = 0.20
TOP_N = 3
REBALANCE_EVERY = 6
MIN_HISTORY = 13
NAME_CAP = 0.35
STOP_LOSS = 0.04
COOLDOWN_BARS = 12
SLIPPAGE_BPS = 300


class Bot:
    def __init__(self, hello):
        self.hello = hello
        caps = hello.get("caps", {})
        fees = hello.get("fees", {})
        self.max_orders = int(caps.get("max_orders_per_bar", 10))
        self.max_positions = int(caps.get("max_open_positions", 10))
        self.max_weight = int(caps.get("max_weight_bps", 10000)) / 10000.0
        self.min_notional = int(fees.get("min_notional_quote_units", 0))
        self.quote_scale = int(hello.get("capital", {}).get("quote_scale", 6))
        self.warmup = int(hello.get("warmup_bars", 0))
        self.symbols = {s["symbol"]: s for s in hello.get("symbols", [])}
        self.closes = {}        # symbol -> [close, ...] in price_scale units
        self.entry_close = {}   # symbol -> close when first seen held
        self.cooldown = {}      # symbol -> first seq it may be re-bought
        self.pending = None     # target weights to buy on the next bar
        self.started = False
        self.orders_sent = 0
        self.filled_trades = 0   # harness-confirmed fills, not submissions
        self.drawdown = 0.0      # current drawdown from peak equity
        self.last_activity = None
        self.peak_equity = 0
        self.last_brake = -10 ** 9
        self.next_rebalance = None

    # -- market maths -------------------------------------------------
    def value(self, symbol, qty, close):
        s = self.symbols.get(symbol)
        if s is None or close is None:
            return 0
        return qty * close * 10 ** self.quote_scale // 10 ** (
            int(s["qty_scale"]) + int(s["price_scale"]))

    @staticmethod
    def ret(closes, span):
        if len(closes) <= span or closes[-1 - span] <= 0:
            return None
        return closes[-1] / closes[-1 - span] - 1.0

    @staticmethod
    def vol(closes, span=12):
        window = closes[-(span + 1):]
        if len(window) < 3:
            return 0.01
        rets = [window[i] / window[i - 1] - 1.0
                for i in range(1, len(window)) if window[i - 1] > 0]
        if not rets:
            return 0.01
        mu = sum(rets) / len(rets)
        return math.sqrt(sum((r - mu) ** 2 for r in rets) / len(rets))

    @staticmethod
    def ema(closes, span=12):
        k = 2.0 / (span + 1)
        out = float(closes[0])
        for c in closes[1:]:
            out = c * k + out * (1.0 - k)
        return out

    def ranking(self, seq):
        """Eligible symbols, best risk-adjusted momentum first."""
        scored = []
        for sym in sorted(self.closes):
            closes = self.closes[sym]
            if len(closes) < MIN_HISTORY or seq < self.cooldown.get(sym, -1):
                continue
            r6, r12 = self.ret(closes, 6), self.ret(closes, 12)
            if r6 is None or r12 is None or r12 <= 0:
                continue
            if closes[-1] <= self.ema(closes):
                continue
            v = self.vol(closes)
            scored.append(((0.5 * r6 + 0.5 * r12) / (v + 0.002), sym, v))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return scored

    def target_weights(self, seq):
        if self.drawdown >= 0.10:
            return {}  # live 10% brake: stay cash, do not churn re-entries
        picks = self.ranking(seq)[:min(TOP_N, self.max_positions)]
        if not picks:
            return {}
        mean_vol = sum(v for _, _, v in picks) / len(picks)
        exposure = min(0.90, max(0.45, 0.012 / max(mean_vol, 0.004)))
        if self.drawdown >= 0.06:
            exposure *= 0.5  # match the halving brake, never buy it back
        inv = {sym: 1.0 / max(v, 0.002) for _, sym, v in picks}
        total = sum(inv.values())
        cap = min(NAME_CAP, self.max_weight)
        return {sym: min(cap, exposure * w / total) for sym, w in inv.items()}

    # -- order helpers ------------------------------------------------
    def buy(self, orders, symbol, notional, cash_left):
        notional = int(min(notional, cash_left))
        if notional <= 0 or notional < self.min_notional:
            return cash_left
        if len(orders) >= self.max_orders:
            return cash_left
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": str(notional),
                       "max_slippage_bps": SLIPPAGE_BPS})
        return cash_left - notional

    def sell(self, orders, symbol, qty):
        if qty <= 0 or len(orders) >= self.max_orders:
            return
        orders.append({"side": "sell", "symbol": symbol, "qty": str(int(qty)),
                       "max_slippage_bps": SLIPPAGE_BPS})

    def buys_toward(self, orders, target, held_value, equity, cash):
        for sym in sorted(target, key=lambda s: -target[s]):
            want = target[sym] * equity - held_value.get(sym, 0)
            if want > 0.03 * equity:  # ignore dust top-ups
                cash = self.buy(orders, sym, want, cash)
        return cash

    def activity_floor(self, orders, seq, positions, held_value, cash, equity):
        """Guardrail rescue: >= 8 filled trades, with buffer, by hour 72.

        Counts only harness-confirmed fills: a submitted order that was
        rejected (weight cap, slippage, no bar) is not a trade, and
        counting submissions could strand the bot under the guardrail
        while believing it was safe. Timing is in tradable hours
        (seq - warmup), not raw seq. In a bear tape nothing ranks and
        the book sits in cash -- exactly when rotations stop generating
        trades -- so fall back to liquid majors with a live price,
        outside any stop-loss cooldown. If every name is already held
        (or the position cap is full), trim the smallest holding
        instead: a small sell counts just as well and cuts risk.
        """
        if seq - self.warmup < 48 or self.filled_trades >= 10 or equity <= 0:
            return cash
        candidates = [sym for _, sym, _v in self.ranking(seq)
                      if sym not in positions]
        for sym in MAJORS + tuple(sorted(self.closes)):
            closes = self.closes.get(sym, [])
            if (sym not in candidates and sym not in positions and closes
                    and closes[-1] > 0
                    and seq >= self.cooldown.get(sym, -1)):
                candidates.append(sym)
        if candidates and len(positions) < self.max_positions:
            # If last bar's pick is still unheld it was likely rejected;
            # try the next name instead of repeating a refused order.
            pick = (candidates[1] if len(candidates) > 1
                    and candidates[0] == self.last_activity
                    else candidates[0])
            size = max(0.06 * equity, self.min_notional)
            size = min(size, 0.9 * self.max_weight * equity)
            before = len(orders)
            cash = self.buy(orders, pick, size, cash)
            if len(orders) > before:
                self.last_activity = pick
            return cash
        held = [(held_value.get(sym, 0), sym) for sym in sorted(positions)
                if positions[sym] > 0]
        if held:
            sym = min(held)[1]
            self.sell(orders, sym, max(1, positions[sym] // 4))
        return cash

    # -- main decision ------------------------------------------------
    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            self.closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
        for fill in batch.get("fills", []) or []:
            if (fill.get("status") == "filled"
                    and not str(fill.get("client_id", "")).startswith("_flatten")):
                self.filled_trades += 1
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        if seq < self.warmup:
            return []
        self.peak_equity = max(self.peak_equity, equity)
        held_value = {}
        for sym, qty in positions.items():
            closes = self.closes.get(sym, [])
            close = closes[-1] if closes else None
            held_value[sym] = self.value(sym, qty, close)
            if sym not in self.entry_close and close:
                self.entry_close[sym] = close
        for sym in list(self.entry_close):
            if sym not in positions:
                del self.entry_close[sym]

        orders = []

        # Drawdown brakes first: they override every other plan.
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        self.drawdown = drawdown
        if positions and drawdown >= 0.10:
            for sym in sorted(positions):
                self.sell(orders, sym, positions[sym])
                self.cooldown[sym] = seq + COOLDOWN_BARS
            self.pending = None
            self.orders_sent += len(orders)
            return orders
        if positions and drawdown >= 0.06 and seq - self.last_brake >= 12:
            self.last_brake = seq
            self.pending = None  # queued buys must not undo the brake
            for sym in sorted(positions):
                self.sell(orders, sym, positions[sym] // 2)
            self.orders_sent += len(orders)
            return orders

        # Per-position stop-loss.
        stopped = set()
        for sym in sorted(positions):
            closes = self.closes.get(sym, [])
            entry = self.entry_close.get(sym)
            if closes and entry and closes[-1] <= entry * (1.0 - STOP_LOSS):
                self.sell(orders, sym, positions[sym])
                self.cooldown[sym] = seq + COOLDOWN_BARS
                stopped.add(sym)
        if stopped:
            self.pending = None
            self.orders_sent += len(orders)
            return orders

        # Starter book of majors while history is still too short.
        if not self.started:
            have_history = any(len(c) >= MIN_HISTORY
                               for c in self.closes.values())
            majors_ready = [sym for sym in MAJORS
                            if self.closes.get(sym)
                            and self.closes[sym][-1] > 0]
            if (not have_history and not positions and not majors_ready
                    and seq - self.warmup < REBALANCE_EVERY):
                return []  # empty/gapped first bar: retry, do not burn start
            self.started = True
            self.next_rebalance = seq + REBALANCE_EVERY
            if not have_history and not positions:
                weight = min(STARTER_WEIGHT, self.max_weight)
                for sym in majors_ready[:self.max_positions]:
                    cash = self.buy(orders, sym, weight * equity, cash)
                self.orders_sent += len(orders)
                return orders

        # Buys queued by yesterday's sells (proceeds have now landed).
        if self.pending is not None:
            target, self.pending = self.pending, None
            cash = self.buys_toward(orders, target, held_value, equity, cash)
            if not orders:
                cash = self.activity_floor(orders, seq, positions,
                                           held_value, cash, equity)
            self.orders_sent += len(orders)
            return orders

        # Scheduled rotation.
        if self.next_rebalance is None:
            self.next_rebalance = seq + REBALANCE_EVERY
        if seq >= self.next_rebalance:
            self.next_rebalance = seq + REBALANCE_EVERY
            target = self.target_weights(seq)
            sold = False
            for sym in sorted(positions):
                weight = held_value[sym] / equity if equity else 0.0
                if sym not in target:
                    self.sell(orders, sym, positions[sym])
                    sold = True
                elif weight > target[sym] + 0.10 and held_value[sym] > 0:
                    excess = (weight - target[sym]) * equity
                    qty = positions[sym] * excess // held_value[sym]
                    self.sell(orders, sym, qty)
                    sold = True
            if sold:
                self.pending = target
            else:
                cash = self.buys_toward(orders, target, held_value,
                                        equity, cash)
            if not orders:
                cash = self.activity_floor(orders, seq, positions,
                                           held_value, cash, equity)
            self.orders_sent += len(orders)
            return orders

        # Activity floor: never sleep through the trade-count guardrail.
        cash = self.activity_floor(orders, seq, positions, held_value,
                                   cash, equity)
        self.orders_sent += len(orders)
        return orders


def main():
    bot = None
    counter = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            for order in orders:
                counter += 1
                order["client_id"] = "o%d" % counter
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
