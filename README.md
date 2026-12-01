# BTC Scalp Race — 4h (btc-race-4h-20261201-1000)

[![make.fun](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?ref=ye9vf8mj)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/ayangg88/btc-race-4h-20261201-1000/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?ref=ye9vf8mj)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/ayangg88/btc-race-4h-20261201-1000/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?ref=ye9vf8mj)

A deterministic Python bot for make.fun's **BTC scalp race on 1-minute bars**:
it races a trading bot live for 4 hours on CBBTC, starting from $1,000 USDC,
long only, in $100 lots.

[Enter this bounty on make.fun](https://make.fun/bounty/btc-race-4h-20261201-1000?ref=ye9vf8mj)

## Strategy

Three $100-lot sleeves, all integer math, byte-deterministic (no wall clock,
no floats in decisions, `batch.seq` for bar counting):

- **CORE (6 lots)** — rides trends. No take-profit, −60 bp stop, 360-bar max
  hold. A 2-loss-in-90-bars filter freezes trend buying for 120 bars after
  the second pullback stop (a single stop does not freeze it), and a ramp
  blocks a 4th+ lot until the EMA8/EMA21 spread has held ≥15 bp for 10 bars,
  so an opening bull trap cannot size up early.
- **CYCLER (2 lots)** — +80 bp take-profit, −60 bp stop, 60-bar hold; turns
  over inside a trend for steady realisation.
- **SCALP (2 lots)** — buys a dip (close ≥8 bp under EMA8) with an uptick,
  +50 bp take-profit, −30 bp stop, 60-bar hold, own 30-bar cooldown; trades
  in any regime so the race trade count stays alive in quiet/down stretches.
- **Trend entries** need close above EMA240, the 120-bar high within 60 bp,
  and either a dip or a confirmed spread (≥5 bp, or ≥3 bp for 5 bars).
- **PACER** — the race needs 20 filled trades per 240 bars. The bot counts
  fills over the last 120 bars; behind a 1-per-10-bars pace it relaxes the
  scalp (dip alone qualifies, 20-bar hold) until the pace recovers.

## Local dev grade (official `grade-local`, process driver)

On the kit's frozen 24h dev window (1,440 bars):

| metric | value |
| --- | --- |
| Net PnL | **+$10.31** |
| Trades | 139 |
| Fees | $6.65 |
| Net PnL at 2x fees | +$3.65 |
| Max drawdown | 0.96% |
| Per-6h-block PnL | −$3.26 / −$1.05 / +$14.63 / +$0.55 |
| Per-6h-block trades | 27 / 34 / 42 / 36 |
| Determinism | two runs reproduce (official `l1.reproduced: true`) |

Race-window robustness: on 21 fresh-start 240-bar slices of the dev window,
the bot clears 20 trades in 20/21 slices (median 22 trades), so the
≥20-trades race guardrail holds in all but the quietest stretch. The
worst 6-hour block has 27 trades — below the 38/360 rule of thumb in the
build brief, because trades cluster inside blocks; the rolling 240-bar
windows are the faithful race measure (85% ≥ 20 trades).

## How to run

```bash
# The bot speaks agent-fun/bars-replay/v1 on stdin/stdout (NDJSON).
python3 main.py < bars.ndjson > actions.ndjson
```

`main.py` is stdlib only. `vendor/makefun_bars.py` is the kit SDK shim,
copied byte-for-byte. No network, no wall clock, deterministic.

## Files

- `main.py` — the bot (single file, all parameters in `PARAMS` at the top)
- `vendor/makefun_bars.py` — kit SDK shim (unmodified)
- `.makefun/freshness.json` — drand anchor for this entry
