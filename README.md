# VRA — Volatility-Regime Adaptive cbBTC bot

Entry for make.fun `btc-race-24h-20261201-1800` (Race a BTC trading bot live
for 24 hours). Python 3.13, standard library only + the kit's vendored SDK
shim (`vendor/makefun_bars.py`, copied verbatim from the kit).

## Strategy

Every minute the bot classifies the market regime from realized volatility
+ trend (integer bps math on closes only) and trades a different edge per
regime, with volatility-scaled sizing:

- **UP_TREND** (120-bar return >= +50 bps, EMA20 > EMA60 >= EMA120):
  momentum continuation — buy a pullback to EMA20 or a 60-bar-high
  breakout, only on an up close. A re-entry must also break the 240-bar
  high (no chasing a bounce below the old top). Ride with an ATR-aware
  trailing stop, no fixed take-profit.
- **SQUEEZE** (Bollinger bandwidth <= 90 bps, any non-down regime):
  volatility-compression breakout — buy the break above the upper band on
  an up close. Gated: not in high vol (60-bar mean |1-min return| >= 9
  bps), not while the 120-bar return is <= -50 bps, and the band must be
  compressed but not dead-flat (bandwidth >= 10 bps).
- **CHOP** (no trend, low vol): mean-reversion — buy a lower-band touch
  with an up-close confirmation, 30% size, take-profit +120 / stop -60
  bps (2:1 payoff), max 180 bars.
- **DOWN_TREND** (120-bar return <= -80 bps, EMA20 < EMA60): cash only.
  Never buy a falling knife; if holding, exit at once. Long-only, so
  sitting in cash in a down race window is a ~$0 PnL — still above every
  bot that bleeds there.
- **Sizing** is inverse-volatility: `frac = 7000 * 7 / vol60` bps of
  equity, clamped to [30%, 85%]. Exits: trailing stop 150 bps from the
  peak close (220 bps in high vol), hard stop -200 bps from entry,
  30-bar cooldown after any exit. No new entries before bar 240 (the
  regime classifier needs a real sample) or after bar 1320 (late entries
  have no room to run). A patience entry guarantees >= 1 trade if no
  trade has filled by bar 900 and the 120-bar return is positive.

Every order carries `max_slippage_bps` 150. Deterministic: no randomness,
no wall clock, no network, no files, no environment.

## Measured results (local integer replay, same fees/slippage/impact as RULES.txt)

| Window | Net PnL | Trades | Max DD | Sharpe |
|---|---|---|---|---|
| Dev (1–2 Dec, +287 bps uptrend) | **+$23.26** | 2 | -1.03% | 1.37 |
| OOS 30 Nov (choppy, +15 bps) | **+$14.11** | 4 | -1.41% | 0.74 |
| Worst 8h slice of dev | -$5.38 | 2 | -0.54% | — |
| Every 4h slice of dev | $0.00 | 0 | 0.00% | — |

Dev trade log: buy bar 240 (squeeze, 85%) → sell bar 1174 at +291 bps
(regime flipped down). OOS: buy bar 240 → sell bar 634 at -114 bps;
buy bar 788 → sell bar 1360 at +291 bps. Two local runs produce
byte-identical order streams (determinism checked).

## How it differs from the earlier BTC race bots

- 30 Nov 3-leg drift-and-bounce: fixed-threshold dip buying, no vol
  measurement, no regime classification.
- 4h Paced Trend-Rider: core buy-and-hold + a satellite that churns
  purely to meet a trade-count guardrail.
- 23 Nov trend rider / 18 Nov EMA89 dip-buyer: single-signal bots.
- This bot: regime switching driven by realized volatility, squeeze
  breakouts, inverse-vol sizing, and a hard cash-only downtrend rule.
