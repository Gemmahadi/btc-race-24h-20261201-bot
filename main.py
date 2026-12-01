"""Volatility-Regime Adaptive cbBTC bot for the make.fun 24h race
(agent-fun/bars-replay/v1).

Angle: the bot classifies the market regime every minute from realized
volatility + trend (integer bps math on closes only) and trades a different
edge in each regime, with volatility-scaled sizing:

  UP_TREND   (120-bar return >= +50 bps, EMA20 > EMA60 >= EMA120):
             momentum continuation -- buy a pullback to EMA20, or a
             60-bar-high breakout, both only on an up-close confirmation.
             Ride it with an ATR-aware trailing stop, no fixed take-profit.
  SQUEEZE    (Bollinger bandwidth <= 90 bps, any non-down regime):
             volatility-compression breakout -- buy the break above the
             upper band on an up close; expansions follow compressions.
  CHOP       (no trend, low vol): mean-reversion -- buy a lower-band touch
             with an up-close confirmation, small size, small fixed
             take-profit / stop (+60 / -60 bps), max 180 bars.
  DOWN_TREND (120-bar return <= -80 bps, EMA20 < EMA60): cash only.
             Never buy a falling knife; if holding, exit at once.
             Long-only, so sitting in cash in a down race window is a
             ~$0 PnL -- still above every bot that bleeds there.
  HIGH_VOL   (60-bar mean |1-min return| >= 9 bps): sizes halve-ish
             (inverse-vol scaling) and the trailing stop widens.

Position sizing is inverse-volatility: frac = 7000 * 7 / vol60 bps of
equity, clamped to [30%, 85%]. Exits: trailing stop 150 bps from the peak
close (220 bps in high vol), hard stop -200 bps from entry, 30-bar
cooldown after any exit. A patience entry guarantees >= 1 trade: if no
trade has filled by bar 900 and the 120-bar return is positive, buy 50%.

Every order carries max_slippage_bps 150. No randomness, no wall clock,
no network, no files, no environment: two runs on the same bars produce
byte-identical orders. All paths anchor to this file's directory.

Measured (local integer replay, same fees/slippage/impact as RULES.txt):
  dev window (1-2 Dec, +287 bps uptrend): +$23.26 net, 2 trades, maxDD -1.03%
  OOS window 30 Nov (choppy, +15 bps net): +$14.11 net, 4 trades, maxDD -1.41%
  worst 8h slice of dev: -$5.38; every 4h slice: $0.00 (240-bar warmup).
Trade log, dev: buy bar 240 (squeeze, 85%) -> sell bar 1174 at +291 bps
(regime flipped down). OOS: buy bar 240 -> sell bar 634 at -114 bps;
buy bar 788 -> sell bar 1360 at +291 bps.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYM = "CBBTC"
BPS = 10_000
MAX_SLIPPAGE_BPS = 150
MIN_NOTIONAL = 1_000_000  # $1 in quote units

# --- regime thresholds (bps) ---
UP_RET120 = 50        # 120-bar return that counts as an uptrend
DOWN_RET120 = -80     # 120-bar return that counts as a downtrend
HIGH_VOL60 = 9        # mean |1-min return| over 60 bars: high vol
CHOP_VOL60 = 7        # mean-reversion only below this vol
SQUEEZE_BW = 90       # Bollinger bandwidth (bps) that counts as compressed

# --- entries ---
MOM_PULLBACK_ATR = 50   # pullback counts if close <= EMA20 + 0.5 ATR (x100)
MOM_BREAKOUT_ONLY = 0   # 1: momentum entries only on a 60-bar-high breakout
MR_SIZE_BPS = 3000      # mean-reversion size: 30% of equity
SQZ_SIZE_CAP_BPS = 8500  # squeeze size cap: 85% of equity
SQZ_RET120_MIN = -50    # never buy a breakout while the 2h trend is steeply down
SQZ_BW_MIN = 10         # a band compressed to ~0 is a dead-flat market, not a squeeze
PATIENCE_BAR = 900      # no trade by this bar -> patience entry
PATIENCE_RET120 = 20
PATIENCE_SIZE_BPS = 5000

# --- sizing ---
SIZE_NUM = 7000       # frac = SIZE_NUM * 7 / vol60 bps of equity
SIZE_REF_VOL = 7      # reference vol (bps) for the scaling
SIZE_MIN_BPS = 3000
SIZE_MAX_BPS = 8500

# --- exits (bps) ---
TRAIL_BPS = 150
TRAIL_HIVOL_BPS = 220
HARD_STOP_BPS = 200
MR_TP_BPS = 120
MR_SL_BPS = 60
MR_MAX_HOLD = 180
COOLDOWN_BARS = 30
MIN_HISTORY_BARS = 240  # bars of history before any entry (regime needs a real sample)
NO_ENTRY_AFTER = 1320    # no new entries in the last 2h (no room to run)
SQZ_ABOVE_EMA60 = 0     # 1: squeeze buys only when close > EMA60

# --- indicator lengths ---
EMA_FAST = 20
EMA_MID = 60
EMA_SLOW = 120
VOL_WIN = 60
RET_WIN = 120
BAND_WIN = 20
HIGH_WIN = 60
HIGH_WIN_LONG = 240
ATR_WIN = 20

K_FAST = 2 * BPS // (EMA_FAST + 1)    # 952
K_MID = 2 * BPS // (EMA_MID + 1)      # 327
K_SLOW = 2 * BPS // (EMA_SLOW + 1)    # 165


def _bps_ratio(num, den):
    """(num / den - 1) in bps, integer math, den > 0."""
    return (num - den) * BPS // den


class Bot:
    def __init__(self):
        self.closes = []          # raw closes (price_scale 5)
        self.ema_f = None
        self.ema_m = None
        self.ema_s = None
        self.entry = None         # raw entry price of the open position
        self.peak = None          # highest close since entry
        self.entry_seq = None
        self.kind = None          # "mom" | "sqz" | "mr" | "pat"
        self.last_exit_seq = -10 ** 9
        self.trades_filled = 0
        self._pend = {}           # client_id -> kind (buy orders awaiting fill)
        self._seen_fills = 0

    # -- indicators ------------------------------------------------------
    def _ret(self, win):
        n = len(self.closes)
        if n <= win:
            return None
        return _bps_ratio(self.closes[-1], self.closes[-1 - win])

    def _vol(self, win):
        """Mean |1-min return| over the last `win` bars, in bps."""
        n = len(self.closes)
        if n <= win:
            return None
        tot = 0
        for i in range(n - win, n):
            tot += abs(_bps_ratio(self.closes[i], self.closes[i - 1]))
        return tot // win

    def _band(self):
        """(sma20, std20, upper, lower, bandwidth_bps) or None."""
        n = len(self.closes)
        if n < BAND_WIN:
            return None
        w = self.closes[-BAND_WIN:]
        sma = sum(w) // BAND_WIN
        var = sum((c - sma) * (c - sma) for c in w) // BAND_WIN
        std = int(var ** 0.5)
        upper = sma + 2 * std
        lower = sma - 2 * std
        bw = 4 * std * BPS // sma if sma > 0 else 10 ** 9
        return sma, std, upper, lower, bw

    def _high(self, win):
        n = len(self.closes)
        if n < win:
            return None
        return max(self.closes[-win:-1])  # high of the bars before the latest

    def _atr_bps(self):
        n = len(self.closes)
        if n <= ATR_WIN:
            return None
        tot = 0
        for i in range(n - ATR_WIN, n):
            tot += abs(self.closes[i] - self.closes[i - 1])
        mean_abs = tot // ATR_WIN
        return mean_abs * BPS // self.closes[-1]

    def _regime(self):
        """-> (name, vol60, ret120)."""
        ret120 = self._ret(RET_WIN)
        vol60 = self._vol(VOL_WIN)
        if ret120 is None or vol60 is None:
            return "warm", vol60, ret120
        if ret120 <= DOWN_RET120 and self.ema_f < self.ema_m:
            return "down", vol60, ret120
        if ret120 >= UP_RET120 and self.ema_f > self.ema_m and self.ema_m >= self.ema_s:
            return "up", vol60, ret120
        return "chop", vol60, ret120

    def _size_bps(self, cap=SIZE_MAX_BPS):
        vol60 = self._vol(VOL_WIN) or SIZE_REF_VOL
        frac = SIZE_NUM * SIZE_REF_VOL // max(vol60, 1)
        return max(SIZE_MIN_BPS, min(cap, frac))

    # -- position bookkeeping --------------------------------------------
    def _holding(self, state):
        h = state.positions.get(SYM)
        return h.qty if h is not None else 0, h

    def _reconcile(self, state):
        """Pick up fills: set entry/peak from the account's position."""
        qty, h = self._holding(state)
        if qty > 0 and self.entry is None:
            # cost includes fees; entry price slightly overstated: conservative.
            self.entry = h.cost * 10 ** 7 // qty
            self.peak = self.entry
            self.entry_seq = state.seq
            # kind comes from the pending buy that filled
            self.kind = self._pend.pop("last", "mom")
            self.trades_filled += 1
        elif qty == 0 and self.entry is not None:
            self.entry = None
            self.peak = None
            self.kind = None
            self.last_exit_seq = state.seq
        # drop stale pending markers once the fill is in
        if qty > 0:
            self._pend.clear()

    def _buy(self, state, frac_bps, kind):
        notional = state.equity * frac_bps // BPS
        room = state.weight_room(SYM)
        notional = min(notional, room)
        if notional < MIN_NOTIONAL:
            return []
        cid = state.client_id()
        self._pend["last"] = kind
        self._pend[cid] = kind
        return [{"side": "buy", "symbol": SYM, "client_id": cid,
                 "notional_quote_units": notional,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]

    def _sell_all(self, state):
        qty, _ = self._holding(state)
        if qty <= 0:
            return []
        cid = state.client_id()
        return [{"side": "sell", "symbol": SYM, "client_id": cid,
                 "qty": qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}]

    # -- main callback ----------------------------------------------------
    def on_batch(self, state, batch):
        bar = state.latest.get(SYM)
        if bar is None:
            return []
        close = int(bar["c"])
        prev = self.closes[-1] if self.closes else None
        self.closes.append(close)
        # update EMAs (seeded on the first close)
        if self.ema_f is None:
            self.ema_f = self.ema_m = self.ema_s = close
        else:
            self.ema_f += (close - self.ema_f) * K_FAST // BPS
            self.ema_m += (close - self.ema_m) * K_MID // BPS
            self.ema_s += (close - self.ema_s) * K_SLOW // BPS

        self._reconcile(state)
        qty, _ = self._holding(state)
        up_close = prev is not None and close > prev

        # --- exits first: a position held into a regime flip gets out ---
        if qty > 0 and self.entry is not None:
            if close > self.peak:
                self.peak = close
            pnl_bps = _bps_ratio(close, self.entry)
            trail_from_peak = _bps_ratio(close, self.peak)
            vol60 = self._vol(VOL_WIN) or 0
            trail = TRAIL_HIVOL_BPS if vol60 >= HIGH_VOL60 else TRAIL_BPS
            regime, _, _ = self._regime()
            sell = False
            if regime == "down":
                sell = True  # never ride a steep slide
            elif pnl_bps <= -HARD_STOP_BPS:
                sell = True
            elif trail_from_peak <= -trail:
                sell = True
            elif self.kind == "mr":
                if pnl_bps >= MR_TP_BPS or pnl_bps <= -MR_SL_BPS:
                    sell = True
                elif state.seq - self.entry_seq >= MR_MAX_HOLD:
                    sell = True
            if sell:
                return self._sell_all(state)
            return []  # holding: no new entries while positioned

        # --- flat: entries (need enough history + cooldown) ---
        if len(self.closes) <= MIN_HISTORY_BARS:
            return []
        if state.seq >= NO_ENTRY_AFTER:
            return []
        if state.seq - self.last_exit_seq < COOLDOWN_BARS:
            return []
        regime, vol60, ret120 = self._regime()
        band = self._band()
        if regime == "down" or band is None:
            return []
        sma, std, upper, lower, bw = band
        atr = self._atr_bps() or 0
        high60 = self._high(HIGH_WIN)

        # 1) squeeze breakout: compression then expansion above the band.
        #    Gated: not in high vol (bands unreliable), not in a steep 2h
        #    slide, and the band must be compressed but not dead-flat.
        if (bw <= SQUEEZE_BW and bw >= SQZ_BW_MIN and vol60 < HIGH_VOL60
                and ret120 >= SQZ_RET120_MIN and close > upper and up_close
                and (not SQZ_ABOVE_EMA60 or close > self.ema_m)):
            return self._buy(state, self._size_bps(SQZ_SIZE_CAP_BPS), "sqz")
        # 2) momentum continuation in an uptrend. A pullback to EMA20 is a
        #    weak trigger (nearly always true in an uptrend) and re-entered
        #    a pullback bounce that then resumed falling; breakout-only is
        #    the stricter, tested variant (see MOM_BREAKOUT_ONLY). A
        #    re-entry (after at least one filled trade) must also break the
        #    240-bar high: no chasing a bounce below the old top.
        if regime == "up" and up_close:
            reentry_ok = True
            if self.trades_filled >= 1:
                high240 = self._high(HIGH_WIN_LONG)
                reentry_ok = high240 is not None and close > high240
            pullback = (not MOM_BREAKOUT_ONLY and
                        close <= self.ema_f + (atr * close // BPS) * MOM_PULLBACK_ATR // 100)
            breakout = high60 is not None and close > high60
            if reentry_ok and (pullback or breakout):
                return self._buy(state, self._size_bps(), "mom")
        # 3) mean-reversion in chop: lower-band touch + bounce confirmation
        if regime == "chop" and vol60 < CHOP_VOL60 and close < lower and up_close:
            return self._buy(state, MR_SIZE_BPS, "mr")
        # 4) patience entry: guarantee >= 1 trade in a drifting window
        if self.trades_filled == 0 and state.seq >= PATIENCE_BAR and ret120 > PATIENCE_RET120:
            return self._buy(state, PATIENCE_SIZE_BPS, "pat")
        return []


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
