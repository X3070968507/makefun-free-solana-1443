#!/usr/bin/env python3
"""Gated cross-sectional momentum for the make.fun bars-replay/v1 harness.

Offline and deterministic: no network, no clock, no randomness. The bot reads
hello/batch/done JSON lines on stdin and answers each batch with one reply
line of orders on stdout, per agent-fun/bars-replay/v1.

Strategy (long only, hourly bars, 72h forward window):
  - Every REBALANCE_BARS bars, rank the universe by volatility-normalised
    momentum (a blend of 6h/12h/longer returns divided by recent hourly
    volatility), so a quiet steady riser outranks a noisy spike.
  - A symbol is only eligible when its trend is actually up: the return over
    the gate lookback must clear a positive threshold and the close must sit
    above its EMA. In a falling or choppy market nothing qualifies and the
    bot stays in cash instead of mirroring buy-and-hold's drawdown.
  - Hold at most TOP_K names, each sized at equity/TOP_K (never above the
    harness weight cap), so exposure concentrates in the strongest names
    rather than spreading evenly over losers too.
  - Hysteresis: a held name that slips just out of the target set is kept
    while it still ranks near the top and its score is not deeply negative,
    which cuts fee/impact churn from borderline rank flips.
  - A hard stop exits a position worth STOP_FRACTION under its cost
    (fees included), checked every bar, not only at rebalances.
  - Guardrail insurance: if by bar 36 too few trades have happened to meet
    the minimum-trades rule, the bot takes small positions in the
    highest-ranked names so the entry is not ranked below the guardrail.
  - Buys are capped so the estimated constant-product pool impact stays
    under a fixed budget, using the latest close's pool depth; a shallow
    pool gets a smaller order instead of paying away the edge in impact.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"

TOP_K = 5
REBALANCE_BARS = 12
FIRST_REBALANCE = 12
GATE_LOOKBACK = 16
GATE_RETURN = 0.0025
EMA_SPAN = 14
KEEP_RANK = 5
KEEP_SCORE_FLOOR = -0.5
STOP_FRACTION = 0.06
GUARD_BAR = 36
GUARD_MIN_TRADES = 8
GUARD_SIZE_FRACTION = 0.06
MAX_IMPACT_FRACTION = 0.0015
ENTRY_SLIPPAGE_BPS = 100
EXIT_SLIPPAGE_BPS = 300


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}
        self.latest = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}  # symbol -> (qty, cost_quote_units)
        self.trades_sent = 0
        self.next_rebalance = FIRST_REBALANCE
        self.order_seq = 0

    # -- account helpers -------------------------------------------------
    def value(self, symbol, qty):
        bar = self.latest.get(symbol)
        if bar is None or qty == 0:
            return 0
        meta = self.meta[symbol]
        return qty * int(bar["c"]) * 10 ** self.quote_scale // 10 ** (
            meta["qty_scale"] + meta["price_scale"]
        )

    def apply_batch(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.closes[symbol].append(int(bar["c"]))
                self.latest[symbol] = bar
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }

    # -- signals ---------------------------------------------------------
    def score_and_gate(self, symbol):
        """(volatility-normalised momentum score, trend gate passed) or None."""
        closes = self.closes[symbol]
        if len(closes) < 7:
            return None
        lookback = min(GATE_LOOKBACK, len(closes) - 1)
        if lookback < 6:
            return None

        def ret(bars):
            bars = min(bars, len(closes) - 1)
            return closes[-1] / closes[-1 - bars] - 1.0

        long_ret = ret(lookback)
        momentum = 0.5 * ret(6) + 0.3 * ret(12) + 0.2 * long_ret
        window = closes[-25:]
        hourly = [window[i] / window[i - 1] - 1.0 for i in range(1, len(window))]
        if len(hourly) > 2:
            mean = sum(hourly) / len(hourly)
            vol = math.sqrt(sum((r - mean) ** 2 for r in hourly) / len(hourly))
        else:
            vol = 0.01
        score = momentum / max(vol, 0.002)

        k = 2.0 / (EMA_SPAN + 1)
        ema = float(closes[0])
        for close in closes[1:]:
            ema += k * (close - ema)
        gate = long_ret > GATE_RETURN and closes[-1] > ema
        return score, gate

    # -- orders ----------------------------------------------------------
    def _order(self, side, symbol, amount):
        self.order_seq += 1
        self.trades_sent += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {
            "side": side,
            "client_id": "o%d" % self.order_seq,
            "symbol": symbol,
            key: str(amount),
            "max_slippage_bps": ENTRY_SLIPPAGE_BPS if side == "buy" else EXIT_SLIPPAGE_BPS,
        }

    def decide(self, seq):
        t = seq - self.warmup
        if t < 0:
            return []
        orders = []
        sold = set()

        # Hard stop, checked every bar.
        for symbol in sorted(self.positions):
            qty, cost = self.positions[symbol]
            if cost > 0 and self.value(symbol, qty) < cost * (1.0 - STOP_FRACTION):
                orders.append(self._order("sell", symbol, qty))
                sold.add(symbol)

        if t < self.next_rebalance:
            return orders
        self.next_rebalance = t + REBALANCE_BARS

        scored = {}
        for symbol in self.symbols:
            result = self.score_and_gate(symbol)
            if result is not None:
                scored[symbol] = result
        if not scored:
            return orders
        ranked = sorted(scored, key=lambda s: (-scored[s][0], s))
        target = [s for s in ranked if scored[s][1]][:TOP_K]

        # Hysteresis: keep near-miss holdings rather than churn.
        for symbol in sorted(self.positions):
            if (
                symbol not in target
                and symbol in ranked
                and ranked.index(symbol) < KEEP_RANK
                and scored[symbol][0] > KEEP_SCORE_FLOOR
                and len(target) < TOP_K
            ):
                target.append(symbol)

        # Minimum-trades guardrail insurance late in the window: projected
        # trades count what was sent plus the end-of-window flattening of
        # whatever will still be held; top it up with small positions in
        # the highest-ranked names not already targeted.
        guard_names = []
        if t >= GUARD_BAR:
            held_after = sum(1 for s in self.positions if s in target and s not in sold)
            projected = self.trades_sent + held_after
            for symbol in ranked:
                if projected >= GUARD_MIN_TRADES + 2:
                    break
                if symbol not in target and symbol not in self.positions:
                    guard_names.append(symbol)
                    projected += 2  # the buy and its eventual flattening sell

        for symbol in sorted(self.positions):
            if symbol not in target and symbol not in sold:
                orders.append(self._order("sell", symbol, self.positions[symbol][0]))
                sold.add(symbol)

        caps = self.hello["caps"]
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])
        per_name = min(self.equity // TOP_K, caps["max_weight_bps"] * self.equity // 10000)
        guard_size = int(self.equity * GUARD_SIZE_FRACTION)
        cash = self.cash  # sells in this reply do not fund its buys
        max_orders = caps["max_orders_per_bar"]
        buys = [(s, per_name) for s in target] + [(s, guard_size) for s in guard_names]
        for symbol, size in buys:
            if len(orders) >= max_orders:
                break
            if symbol in self.positions and symbol not in sold:
                continue
            bar = self.latest.get(symbol)
            if bar is None:
                continue
            amount = min(size, cash, self.impact_cap(bar))
            if amount >= max(min_notional, 1):
                orders.append(self._order("buy", symbol, amount))
                cash -= amount
        return orders[:max_orders]

    def impact_cap(self, bar):
        """Largest buy (quote units) whose estimated pool impact fits the budget.

        Impact fraction is amount x sum(1/depth) over the price path's hops,
        with amount in quote units and depths in raw USDC units per hop, so
        the cap is the budget divided by that sum. A missing or degenerate
        depth leaves the size uncapped rather than blocking the trade.
        """
        depths = [int(d) for d in bar.get("c_depth", []) if int(d) > 0]
        if not depths:
            return self.equity
        inv = sum(1.0 / d for d in depths)
        return int(MAX_IMPACT_FRACTION / inv)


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
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unsupported protocol: %r" % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            bot.apply_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": bot.decide(msg["seq"])}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    main()
