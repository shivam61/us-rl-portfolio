# Forward shadow ledger (adopted 2026-12-03)

Status: ACTIVE once the ledger tool is merged and an epoch is initialised. Purpose: accrue clean out-of-sample evidence for a small, FROZEN set of rules, on live prices, with no money at risk and no production changes. Time is the only thing that adds power (tracker 35, 38; EGM review 2026-12-03).

## 1. Frozen rule set (version 1)

Definitions are the pre-registered ones in docs/phases/spy_cash_validation_plan.md (V0-V3; code reference: tag evidence/2026-12-03/spycash-primary, src/eval/spycash.py). No other rule is added and none is edited; a change restarts the clock (section 3).
- S0: SPY buy and hold (benchmark).
- S1a, S1b, S1c: SPY at exposure e = 0.40, 0.56, 0.80, remainder in T-bills, monthly rebalance. (Three points of the frontier; not a choice of e.)
- S2: volatility target, exposure = min(1, 10% / 63-day SPY volatility), monthly.
- S3: 200-day SMA trend filter, exposure 1.0 above and 0.25 below, month-end.
- S4: the current production book, only if a live allocation feed (latest.json stock weights) is supplied; otherwise recorded as "unavailable", never imputed.
Conventions: signal at close t, fill at close t+1, earns from t+2 (headline) with delay0 reported alongside; 10 bps on traded weight; cash earns ^IRX (0% shown alongside).

## 2. Ledger mechanics

- Append-only JSONL, one record per strategy per completed trading day: date, strategy id, config hash, target and held weights, SPY close and ^IRX used, NAV, previous record hash, record hash (hash chain). The ledger is self-contained: prices used are in the record.
- No backfill. The epoch starts at the close of the last completed trading day on the day it is initialised (NAV = 1.0 there). Nothing before that date is ever scored. The sealed research window (2026-05..11) is not part of the ledger.
- Idempotent daily update; refuses to write a date that is already recorded unless the record is identical; refuses if the config hash differs from the epoch's.
- Own price fetch (SPY, ^IRX) into the ledger's own folder; never writes into data/raw or any production path.

## 3. Changing anything restarts the clock

Any change to the rule set, definitions, costs or config hash starts a NEW EPOCH (new id, NAV reset, earlier epochs kept and labelled). No result is carried across epochs. Bug fixes that change a number also start a new epoch unless the fix is proven not to change any recorded weight or NAV.

## 4. Evaluation rule (fixed now, before any data)

- Descriptive reports (running return, volatility, drawdown vs SPY) may be printed any time and carry no decision.
- The ONLY decision points are month 24 and month 36 of an epoch, and never before at least 500 completed trading days.
- A rule (S1-S4) counts as "worth a capped slice of the book" only if ALL hold at the decision point: (a) its Sharpe (CAGR/vol, repo convention) minus that of the exposure-matched static SPY + T-bill (same average exposure over the epoch) has a one-sided 95% bootstrap lower bound above zero, with Bonferroni adjustment for the number of non-benchmark rules (stationary block bootstrap, expected block 63 days, 5,000 draws, seeded, daily net returns); (b) its maximum drawdown is no deeper than SPY's over the epoch; (c) its net CAGR is no worse than SPY's by more than the owner's stated gap X (owner has not yet stated X; until then (c) is reported, not applied).
- Passing means "eligible for a slice of at most 10% of the book under a separate owner decision". It does not replace the production system.
- If nothing passes at month 36, the ledger conclusion is "no rule shown to add value", and the production default is the simplest rule that met the owner's drawdown budget, or SPY + T-bills at the owner's chosen exposure.
- Alert, not rule: the daily report flags any strategy whose drawdown from its own peak is deeper than SPY's drawdown over the same days by more than 5 points.

## 5. Out of scope

Trading, order generation, production configs, taxes, new candidates, tuning from the ledger.
