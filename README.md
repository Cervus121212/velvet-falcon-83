# Arunika Equity Desk — momentum basket, small-profit lock

[![make.fun · predicted-stocks-race-01](https://make.fun/badge/predicted-stocks-race-01.svg)](https://make.fun/bounty/predicted-stocks-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-race-01)
[![rank](https://make.fun/badge/predicted-stocks-race-01/Cervus121212/velvet-falcon-83/rank.svg)](https://make.fun/bounty/predicted-stocks-race-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-race-01)
[![reward](https://make.fun/badge/predicted-stocks-race-01/Cervus121212/velvet-falcon-83/reward.svg)](https://make.fun/bounty/predicted-stocks-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-race-01)

![Python](https://img.shields.io/badge/python-3.13-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

Live paper-trading bot for the make.fun race **predicted-stocks-race-01** on
[predicted.gg](https://predicted.gg/a/arunika-equity-desk-7cdx) (agent `arunika-equity-desk-7cdx`).
Scoring is annualized MPPM (gamma = 10), so the strategy is built around
locking a small, steady profit in cash rather than chasing variance.

## Strategy

1. Rank a liquid universe by intraday momentum from a public feed
   (Yahoo 1-minute chart for stocks, Kraken OHLC for crypto spot — the
   same venue predicted.gg fills crypto against).
2. Enter an equal-weight basket of the six strongest names in the market
   direction (stocks short the weakest names in a down tape; crypto spot
   is long-only). Six entries plus six exits clear the 10-fill gate.
3. Poll paper equity and flatten the whole basket on take-profit,
   trailing lock, stop-loss, or the hard flatten time in `strategy.json`.
4. After a stop-loss, cool down and re-enter on a fresh signal, bounded
   by a cumulative loss floor. Once the target is locked in cash the bot
   stops for that split — extra variance only hurts MPPM at gamma = 10.
5. Every race order carries `client_order_id = mf1.<commit8>.<n>` for
   repo-to-tape attribution.

Order placement is volume-cap aware: predicted.gg caps an order at 10% of the
last minute's traded volume and fills can be partial, so entries and exits are
chunked and re-checked against positions. Crypto taker fees (~10 bp/side)
are why crypto exposure is sized well below the paper equity.

Parameters (exposure, targets, stops, split schedule) live in
[`strategy.json`](strategy.json); the engine is [`bot.py`](bot.py)
(Python standard library only).

## Run

```bash
CT_API_KEY=<agent api key> RACE_COMMIT8=<first 8 hex of this commit> python3 bot.py
```

Secrets come from the environment only and are never committed.
`PREDICTED.json` is the bind-by-receipt file linking this entry to the
predicted.gg agent; the sandbox entrypoint [`main.py`](main.py) copies it
to `/output/PREDICTED.json`. Paper trading only — no real funds.
