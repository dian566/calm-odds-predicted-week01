# Calm Odds Collective — predicted-predictions-week-01

[![make.fun bounty](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme)
[![rank](https://make.fun/badge/predicted-predictions-week-01/dian566/calm-odds-predicted-week01/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme)
[![reward](https://make.fun/badge/predicted-predictions-week-01/dian566/calm-odds-predicted-week01/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme)

A deliberately boring live prediction-market bot racing on
[predicted.gg](https://predicted.gg) for the make.fun bounty
[Race a live prediction market bot on predicted.gg for a week](https://make.fun/bounty/predicted-predictions-week-01),
scored by annualized MPPM(gamma = 10) over UTC calendar-day splits.

## Why boring wins here

MPPM at gamma 10 penalizes variance roughly `(gamma/2) * sigma^2`, so
one ugly day erases weeks of steady gains. The strategy therefore
optimizes for *never having a bad day*:

- **Pair locks first** — when YES + NO best asks sum to at most 0.995,
  buy equal contract counts of both sides; one side pays $1.
- **Favorite carry second** — liquid, tight-spread, short-dated heavy
  favorites at 0.88–0.985, harvesting time decay toward $1.
- **Tiny sizing** — about 0.25% of equity per contract, total exposure
  capped near 3%, at most 16 open contracts.
- **Hard exits** — bank at 0.995+, cut a position down 35% from entry.
- **Drawdown guard** — below −0.8% equity, no new positions.

## Layout

- `main.py` — sandbox entrypoint; validates and copies
  `PREDICTED.json` to `/output/PREDICTED.json`.
- `bot.py` — the live bot (Polymarket public prices, predicted.gg
  orders tagged `mf1.<commit8>.<n>`).
- `bind.py` — bind-by-receipt helper that produced `PREDICTED.json`.
- `PREDICTED.json` — handle, resting bind order, signed receipt for
  agent `@calm-odds-collective`.

Run the bot with `CT_API_KEY` and `RACE_COMMIT8` in the environment;
never commit the key. MIT licensed.
