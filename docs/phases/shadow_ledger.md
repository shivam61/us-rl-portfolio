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

## 6. Implementation amendments (rule set v1, from the build on branch feat/shadow-ledger, 2026-12-03)

Resolved ambiguities and conventions, now part of the spec:
1. S1 includes the 5-point drift band of spy_cash_validation_plan.md (not monthly-only). The drift test uses the PRE-fill drifted weight (reference behaviour), so a second small trade can follow a month-end fill the next day.
2. The epoch start is a rebalance date for every rule: start in cash, NAV 1.0, first fill at t0+1; the delay0 variant fills at t0 so its NAV is 1 minus the entry cost.
3. Month-end = last NYSE session (pandas_market_calendars), not price-derived. A session counts as completed 30 minutes after the NYSE close; a partial bar for an open session is never stored.
4. Cash accrues ^IRX percent / 100 / 252 per day, simple (reference convention). ^IRX values are percent.
5. Price basis: the store keeps the UNADJUSTED SPY close and dividend facts (ex_date, amount, observed_on). An adjusted close is never stored, because the source rewrites past adjusted closes at each dividend and a frozen adjusted series silently drops dividends (tested: max ex-day error 8e-3, cumulative log gap -0.60 over history).
6. SPY total return: ret_t = close_t / (close_{t-1} - dividend_t) - 1 (dividend_t is zero unless t is an ex-date); equals the yfinance adjusted-close convention exactly.
7. A dividend published after its ex-date is stored as a new fact with observed_on, credited as cash on the observation session (H_prev * d / (close_{ex-1} - d)) and flagged `late_dividends` with its original ex-date. Earlier records are never rewritten. Records carry spy_close, spy_dividend, late_credit, late_dividends.
8. Stored closes and dividends are append-only; revised source values are counted and ignored, never written.
9. Exposure-matched static comparator: constant mean exposure of the rule over the epoch, bought at the first close, no rebalance, 10 bps entry.
10. Drawdown alert: the strategy's current drawdown versus SPY's current drawdown, threshold 5 points. CAGR and Sharpe are shown only after 252 sessions.
11. Config hash changes only through a new rule-set version in code (FROZEN_V1); editing the YAML is refused outright. A hash change requires `init --new-epoch` (NAV resets, earlier epoch labelled superseded).
12. S4 (current book) needs an exported feed: the path guard forbids data/, artifacts/production, config/ and configs/, so latest.json must be copied elsewhere. Only its hash is recorded; stock-level scoring of S4 is NOT implemented, so S4 is recorded as unavailable or not_scored, never imputed.
13. Path guard: every file access sits under the ledger root; tracked .pyc files are never committed.

Verification status of the tool at acceptance: 71 tests pass (1 skipped); V0, V1 (e=0.56), V2 and V3 reproduce the reference spycash returns within 1e-9 (headline and 0%-cash) over 1993-2026-04-24. Not verified: delay0 on the last reference session 2026-04-24 (S2 differs 6e-5, S3 7e-4; cause not established, excluded from the assertion); no daily reference series exists for delay0 beyond the harness; S4 scoring; a real init and update on live data. A one-off live fetch into a temp folder succeeded (550 sessions, 8 dividend facts, 0 revisions, last 60 completed sessions matched the calendar).

## 7. Epoch 1 and the daily routine

Epoch 1 was initialised on 2026-12-03 (10:33 UTC) from the merged tool (exp/no-tlt 4094c40): start close 2026-12-02, NAV 1.0 in cash for S0, S1a-c, S2 and S3; S4 recorded as unavailable (no allocation feed exported). Config hash fc78944593b5, rule set v1. The 24-month clock for the first decision point therefore runs to about 2028-12-02 and no decision is allowed before 500 completed sessions (spec section 4).

Daily routine, from the repo root, after the US close plus 30 minutes:
1. `.venv/bin/python scripts/shadow_ledger.py update`  (fetches SPY and ^IRX into shadow_ledger/prices/, appends the newly completed sessions)
2. `.venv/bin/python scripts/shadow_ledger.py verify`  (must print VERIFY OK)
3. Commit shadow_ledger/ledger/ (the prices folder is gitignored) and push. Never edit ledger files by hand; a change of rules means `init --new-epoch` and restarts the clock.
`report` prints descriptive metrics only. To track the production book (S4) export its latest.json to a folder outside data/ and pass --book-allocations-dir (only the file hash is recorded; scoring is not implemented).
