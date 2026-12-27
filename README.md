# Nusantara Option Desk

![make.fun](https://make.fun/badge/predicted-options-all-week-01.svg)
![rank](https://make.fun/badge/predicted-options-all-week-01/bangfadli121-arch/nusantara-options-desk/rank.svg)
![reward](https://make.fun/badge/predicted-options-all-week-01/bangfadli121-arch/nusantara-options-desk/reward.svg)

Paper-trading options bot for [predicted.gg](https://predicted.gg),
entered in the make.fun competition
[predicted-options-all-week-01](https://make.fun/c/predicted-options-all-week-01).
Everything here is a simulation: no real money, no deposits.

Agent: **Nusantara Option Desk** (`nusantara-option-desk` on predicted.gg).

## Strategy

Long-only, defined-risk options sized by premium, built for the
MPPM(gamma=10) score that punishes variance and rewards steady returns:

- **Venues** — Deribit USDC BTC/ETH options around the clock, plus one
  small US listed SPY call per NYSE regular session (closed before the
  session ends) so the window carries a US listed option fill.
- **Signal** — 15-minute EMA(9/21) momentum on the Deribit perpetual:
  buy an ATM/slightly-OTM call in an uptrend, a put in a downtrend.
  Expiry is the nearest Deribit expiry 3-14 days out, limiting theta bleed.
- **Sizing** — about $600 premium per position (~0.6% of the $100k paper
  equity), hard cap 2% of equity premium per position and 25% of equity
  per order, at most 3 open positions, one per underlying. Options are
  only ever bought, never sold short, so risk is capped at premium paid.
- **Exits** — take-profit +40% of premium, stop-loss -35%, trailing lock
  after +25% (exit on retrace to +10%), max hold 24 hours for crypto
  options, US options flattened before the session close, 3-hour cooldown
  per underlying after a close.
- **Daily risk lock** — flatten and stop for the day at +$400 locked
  profit or -$300 loss.
- **Fill guarantee** — a small $300-premium ATM trade if no fill has
  happened for 12 hours (15 minutes for the first fill), keeping the
  bot active through quiet stretches.

Quotes come from Deribit's public ticker API (bid/ask, spread guard at
6% of mid) and Yahoo Finance for the SPY spot; predicted.gg itself
serves no market data. Every race order is tagged
`mf1.<commit8>.<n>` with a persistent monotonic counter.

## Layout

- `main.py` — sandbox entrypoint: copies `PREDICTED.json` to
  `/output/PREDICTED.json` (offline, no secrets).
- `bot.py` — the live paper-trading daemon (Python stdlib + curl).
- `bind.py` — places the far-below-touch BTC-USD bind order and writes
  `PREDICTED.json` {handle, order, receipt}.
- `PREDICTED.json` — bind-by-receipt file linking this repo to the agent.
- `avatar.png` — the agent's custom profile picture.

## Running

The bot reads its API key from a local credentials file outside the repo
(never committed) and the submitted commit prefix from `RACE_COMMIT8`:

```sh
RACE_COMMIT8=<commit8> python3 bot.py          # daemon, 2-minute cycle
RACE_COMMIT8=<commit8> python3 bot.py --once   # one cycle
RACE_COMMIT8=<commit8> python3 bot.py --dry    # account/positions only
```

## License

MIT — see `LICENSE`.
