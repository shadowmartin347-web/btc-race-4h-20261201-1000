"""BTC scalp race bot for make.fun btc-race-4h-20261201-1000.

Long-only cbBTC/USDC on 1-minute bars (agent-fun/bars-replay/v1), Python 3.13
stdlib only, speaking the protocol through the vendored kit shim.

Design (all integer math, no clock, no network, no randomness, so two runs
on the same data produce the same orders):

* The dev window is a slow grind, not a scalping tape: 1-minute returns
  average ~0 bps with ~7.5 bps of noise, while a full-size round trip costs
  ~26 bps (4 bps fee + 2 bps slippage + pool impact per fill). Chasing
  every wiggle pays the pool; the only profit engine is riding the rare
  sustained 1-hour drift, wide stops so a pullback cannot shake it out.
* Trend ride: buy with the whole cash balance only when the 60-bar return
  is >= +70 bps, the close sits above its 30-bar EMA, and the 15-bar
  return is >= +10 bps. Exit on a -120 bps stop vs cost, a -200 bps
  trailing stop from peak position value, or when the 60-bar return fades
  below -60 bps. Five-bar cooldown after a trend exit. Race only: no new
  ride opens after race bar 150.
* Guardrail filler (race window only): the race ranks only entries with
  >= 20 filled trades. Past race bar 100/160/200 with the race trade count
  below 12/16/20, top up with minimum-size ($100) round trips (TP/SL
  +/-12 bps, max 4 bars held; never start one after race bar 232, so its
  sell can still fill). No NEW trend entries after race bar 150 — a late
  ride would hog the single position slot the filler needs, and 1-minute
  momentum that late is usually a local top. A trend position still held
  at race bar 170 with fewer than 18 trades is banked so the filler can
  finish.
* Windows are told apart by bar time alone (public schedule): the dev
  window ends 2026-12-01T10:00:00Z, the race runs 2026-12-02T10:15-14:15Z.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"

# Race window opens 2026-12-02T10:15:00Z (first race bar closes 10:16 UTC).
RACE_START_MS = 1796206500000
# Dev window ends 2026-12-01T10:00:00Z; anything at/after RACE_START_MS is race.
MIN_NOTIONAL = 100_000_000  # $100 in quote units (1 USDC = 1_000_000 units)
FILLER_NOTIONAL = 100_000_000

# Trend ride parameters (basis points).
TREND_RET60_MIN = 70
TREND_RET15_MIN = 10
TREND_RET240_MIN = None
TREND_SL_BPS = 120
TREND_TRAIL_BPS = 200
TREND_FADE_RET60 = -60
TREND_COOLDOWN_BARS = 5
EMA_PERIOD = 30

# Filler parameters (race window only).
FILLER_TP_BPS = 12
FILLER_SL_BPS = 12
FILLER_MAX_BARS = 4
FILLER_CHECKPOINTS = ((100, 12), (160, 16), (200, 20))
FILLER_LAST_BAR = 232  # never start a filler buy after this race bar:
# a buy needs its fill bar plus a sell decision plus a sell fill bar.
BANK_AT_RACE_BAR = 170
BANK_BELOW_TRADES = 18
# No NEW trend entries late in the race: a ride opened after this race
# bar would hog the single position slot the filler needs to reach 20
# trades, and 1-minute momentum that late is usually a local top.
TREND_RACE_LAST_ENTRY_BAR = 150

MAX_SLIPPAGE_TREND = 150
MAX_SLIPPAGE_FILLER = 100


def _bps(numerator, denominator):
    """(numerator / denominator - 1) in bps, integer math, truncating."""
    if denominator <= 0:
        return 0
    return (numerator - denominator) * 10_000 // denominator


class Bot:
    def __init__(self):
        self.closes = []          # closes, oldest first (raw price ints)
        self.bar_times = []       # close time (ms) per bar, parallel to closes
        self.ema_scaled = None   # EMA(30) of closes, scaled x1000
        self.mode = "flat"        # "flat" | "trend" | "filler"
        self.pending_buy = None   # (client_id, kind) of a buy awaiting its fill
        self.pending_sell = None  # client_id of a sell awaiting its fill
        self.entry_cost = 0       # cost_quote_units of the open position
        self.entry_price = 0      # fill price of the open position
        self.peak_value = 0       # peak position value at a close, quote units
        self.filler_bars = 0      # bars the filler position has been held
        self.cooldown_until = -1  # bar index before which no new trend entry
        self.race_trades = 0      # filled trades on the race window
        self.race_bars = 0        # race-window bars seen so far
        self.rejected = 0         # rejected fills seen (diagnostic counter)

    # -- helpers ---------------------------------------------------------
    def _in_race(self, t_ms):
        return t_ms >= RACE_START_MS

    def _ret(self, n):
        """Return over the last n bars in bps, or None if not enough bars."""
        if len(self.closes) <= n:
            return None
        return _bps(self.closes[-1], self.closes[-1 - n])

    # -- main callback ---------------------------------------------------
    def on_batch(self, state, batch):
        # 1. Fold in this batch's fills (they answer last batch's orders).
        for fill in batch.get("fills", []):
            if fill.get("status") == "rejected":
                self.rejected += 1
                if self.pending_buy and fill.get("client_id") == self.pending_buy[0]:
                    self.pending_buy = None
                if self.pending_sell == fill.get("client_id"):
                    self.pending_sell = None
                continue
            if fill.get("status") != "filled":
                continue
            if str(fill.get("client_id", "")).startswith("_flatten_"):
                continue
            if self._in_race(batch["t"]):
                self.race_trades += 1
            if self.pending_buy and fill.get("client_id") == self.pending_buy[0]:
                kind = self.pending_buy[1]
                self.pending_buy = None
                self.mode = kind
                holding = state.positions.get(SYMBOL)
                if holding is not None:
                    self.entry_cost = holding.cost
                    self.peak_value = state.value(SYMBOL, holding.qty)
                self.entry_price = int(fill["price"])
                self.filler_bars = 0
            if self.pending_sell == fill.get("client_id"):
                self.pending_sell = None

        # 2. Position state is authoritative: a closed position resets mode.
        holding = state.positions.get(SYMBOL)
        if holding is None:
            if self.mode == "trend":
                self.cooldown_until = len(self.closes) + TREND_COOLDOWN_BARS
            if self.mode != "flat":
                self.mode = "flat"
                self.entry_cost = 0
                self.entry_price = 0
                self.peak_value = 0

        # 3. Append this batch's bar and update indicators.
        for bar in batch.get("bars", []):
            if bar.get("symbol") != SYMBOL:
                continue
            close = int(bar["c"])
            self.closes.append(close)
            self.bar_times.append(int(bar["t"]))
            if self._in_race(int(bar["t"])):
                self.race_bars += 1
            if self.ema_scaled is None:
                self.ema_scaled = close * 1000
            else:
                self.ema_scaled = (close * 1000 * 2 + self.ema_scaled * (EMA_PERIOD - 1)) // (EMA_PERIOD + 1)

        if state.warming_up:
            return []
        if self.pending_buy is not None or self.pending_sell is not None:
            return []  # one in-flight order at a time; wait for its fill
        if not self.closes:
            return []

        close = self.closes[-1]
        bar_index = len(self.closes)
        in_race = self._in_race(self.bar_times[-1])

        # 4. Manage an open position.
        if holding is not None:
            value = state.value(SYMBOL, holding.qty)
            if value > self.peak_value:
                self.peak_value = value
            if self.mode == "filler":
                self.filler_bars += 1
                if close * 10_000 >= self.entry_price * (10_000 + FILLER_TP_BPS):
                    return [self._sell(state, holding, MAX_SLIPPAGE_FILLER)]
                if close * 10_000 <= self.entry_price * (10_000 - FILLER_SL_BPS):
                    return [self._sell(state, holding, MAX_SLIPPAGE_FILLER)]
                if self.filler_bars >= FILLER_MAX_BARS:
                    return [self._sell(state, holding, MAX_SLIPPAGE_FILLER)]
                return []
            # Trend position: stops, trailing stop, fade, late-race bank.
            if self.entry_cost > 0 and value * 10_000 <= self.entry_cost * (10_000 - TREND_SL_BPS):
                return [self._sell(state, holding, MAX_SLIPPAGE_TREND)]
            if self.peak_value > 0 and value * 10_000 <= self.peak_value * (10_000 - TREND_TRAIL_BPS):
                return [self._sell(state, holding, MAX_SLIPPAGE_TREND)]
            ret60 = self._ret(60)
            if ret60 is not None and ret60 < TREND_FADE_RET60:
                return [self._sell(state, holding, MAX_SLIPPAGE_TREND)]
            if in_race and self.race_bars >= BANK_AT_RACE_BAR and self.race_trades < BANK_BELOW_TRADES:
                return [self._sell(state, holding, MAX_SLIPPAGE_TREND)]
            return []

        # 5. Flat: trend entry first (the profit engine), filler second.
        # No new trend entries late in the race (see TREND_RACE_LAST_ENTRY_BAR).
        ret60 = self._ret(60)
        ret15 = self._ret(15)
        ret240 = self._ret(240)
        drift_ok = TREND_RET240_MIN is None or (
            ret240 is not None and ret240 >= TREND_RET240_MIN
        )
        trend_window_open = not (in_race and self.race_bars >= TREND_RACE_LAST_ENTRY_BAR)
        if (
            trend_window_open
            and ret60 is not None
            and ret15 is not None
            and ret60 >= TREND_RET60_MIN
            and ret15 >= TREND_RET15_MIN
            and drift_ok
            and self.ema_scaled is not None
            and close * 1000 > self.ema_scaled
            and bar_index > self.cooldown_until
            and state.cash >= MIN_NOTIONAL
        ):
            return [self._buy(state, state.cash, "trend", MAX_SLIPPAGE_TREND)]

        if in_race:
            target = 0
            for checkpoint_bar, checkpoint_trades in FILLER_CHECKPOINTS:
                if self.race_bars >= checkpoint_bar:
                    target = checkpoint_trades
            if (
                target
                and self.race_trades < target
                and self.race_bars <= FILLER_LAST_BAR
                and state.cash >= FILLER_NOTIONAL
            ):
                return [self._buy(state, FILLER_NOTIONAL, "filler", MAX_SLIPPAGE_FILLER)]

        return []

    # -- order builders ---------------------------------------------------
    def _buy(self, state, notional, kind, slippage):
        cid = state.client_id()
        self.pending_buy = (cid, kind)
        return {
            "side": "buy",
            "client_id": cid,
            "symbol": SYMBOL,
            "notional_quote_units": int(notional),
            "max_slippage_bps": slippage,
        }

    def _sell(self, state, holding, slippage):
        cid = state.client_id()
        self.pending_sell = cid
        return {
            "side": "sell",
            "client_id": cid,
            "symbol": SYMBOL,
            "qty": int(holding.qty),
            "max_slippage_bps": slippage,
        }


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
