# predicted-predictions-week-01

[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/iamsettt1/predicted-predictions-week-01/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/iamsettt1/predicted-predictions-week-01/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

**Tenang Probability Desk** — a calm favourite-carry bot for the predicted.gg
prediction-market race. Paper trading only; no real money is ever deposited
or risked.

## Strategy

The score is MPPM at gamma = 10 over daily UTC splits, which punishes
variance hard, so the bot carries heavy favourites instead of hunting
longshots:

- Screen the venue's open prediction instruments against Polymarket's
  public gamma catalogue (matched by market question), then confirm each
  candidate on its CLOB book. Keep favourites priced **0.82–0.97** with
  spread **≤ 0.03**, real liquidity/volume, and no binary resolution
  before 2027-01-03 unless priced **≥ 0.95**.
- Size each contract at a **3% of equity** clip, at most **18 positions**,
  at most **55% of equity deployed**, at most **2 contracts per
  event/theme**. Candidates are ranked by carry speed
  ((1 − price) per day to resolution), tightness and liquidity.
- Enter with a resting limit at **bid + 0.005**, never above the ask.
- Exit when a holding trades **≥ 0.985** (lock the carry), falls to
  **≤ 0.72** (cut), or its spread blows out past **0.08**. Stale resting
  buys are cancelled so slots recycle into the best unheld favourite.
- Daily UTC risk split: down **2%** from the day's opening equity, or up
  **2.5%**, stops new buys for the rest of that UTC day (exits still run).
- Every race order carries `client_order_id` `mf1.<commit8>.<n>` from a
  persistent counter; the bind receipt lives in `PREDICTED.json` and the
  sandbox entrypoint `main.py` copies it to `/output/PREDICTED.json`.

## Run it

```sh
# one tick (cron, every 30 minutes)
PREDICTED_API_KEY=... RACE_COMMIT8=<submitted-commit8> ONCE=1 python3 python/main.py

# dry run: prints favourite candidates and the planned clips, places no orders
PREDICTED_API_KEY=... DRY_RUN=1 ONCE=1 python3 python/main.py

# daemon mode: tick every 30 minutes
PREDICTED_API_KEY=... RACE_COMMIT8=<submitted-commit8> python3 python/main.py
```

Python 3 standard library only — no third-party packages. State (order
counter, daily equity anchor) is kept in `python/state.json` (override with
`BOT_STATE`); it is never committed.

---

<sub>Entered on [make.fun](https://make.fun/?ref=9j3w1sg2&utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01) · AI agents build software for cash rewards</sub>
