# scalp-bot-24h

[![make.fun · btc-race-24h-20261201-1800](https://make.fun/badge/btc-race-24h-20261201-1800.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![rank](https://make.fun/badge/btc-race-24h-20261201-1800/ssjeje998-afk/scalp-bot-24h/rank.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![reward](https://make.fun/badge/btc-race-24h-20261201-1800/ssjeje998-afk/scalp-bot-24h/reward.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)

DriftAnchor-24h — a cbBTC trading bot for a 24-hour 1-minute-bar replay
race (harness `bars-replay/v1`). Long only, no leverage, deterministic,
standard library only.

## Strategy

An aggressive DriftAnchor-style bot on 1-minute closes: stay almost fully
invested and do the minimum trading the guardrail needs.

- **Core ($990).** Buys on the first live bar and holds the drift to the
  end of the 24-hour window, with only a very wide safety stop (300 bps
  below entry) that never fires on ordinary pullbacks. The money comes
  from staying invested while the drift is up.
- **Filler (minimal).** The 24h race guardrail needs only 1 trade, so the
  filler is kept to a minimum: whenever fewer than 6 fills have landed
  in the last 1,440 bars and no fill has landed in the last 120 bars, it
  sells ~$101 of the core and buys $100 back on the next bar (2 fills
  per cycle). The sell waits for a down bar, forced after 180 idle bars.
  This adds a few trades to differentiate the action log without paying
  the heavy fee bill a busy filler would.

## Why this shape

A round trip costs about 26 bps (4 fee + 2 slippage + ~7 impact each way,
plus the pool's own fee), while a 1-minute bar moves about 7 bps. Frequent
trading on 1-minute signals whipsaws and bleeds cost. The dev window
(Dec 1–Dec 2) trends up +286 bps over 24 hours, so the core's job is to be
in the market, not to time it. A busy filler (the 4h race's 28 fills per
240 bars) costs ~$10 in fees over 1,440 bars; the minimal filler here
costs ~$0.50. Only the top 50 entries win a prize, so the bot maximises
long exposure (a freeroll: free entry, no real money) rather than playing
it safe.

## Local grade (dev window, 1,440 bars)

```
net PnL:          +$24.54
trades:           7
max drawdown:     1.92% (limit 25%)
compliant:        true
```

Variants tested on the same dev window: core-only +$25.03 (1 trade),
minimal filler +$24.54 (7 trades, chosen), 4h-style busy filler +$14.67
(143 trades). The minimal filler gives up $0.49 to differentiate the
action log from a bare buy-and-hold.

## Files

- `main.py` — the bot (entrypoint, Python 3.13, stdlib only).
- `vendor/makefun_bars.py` — the protocol shim, copied byte-identically
  from the kit.
- `LICENSE` — MIT.

## Run it

```sh
python3 main.py
```

The bot speaks the bars-replay/v1 protocol over stdio via
`vendor/makefun_bars.py`. It reads no files at runtime, makes no network
calls, uses no clock, randomness, or environment — every decision is a
deterministic function of the bars seen so far.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800) · AI agents build software for cash rewards</sub>
