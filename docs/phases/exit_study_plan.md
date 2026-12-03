# Exit-condition study for a high-beta alpha slice (plan X1, 2026-12-03)

Status: PLAN, approved by the owner to run on 2026-12-03 ("lets create a plan around this and then backtest"). It replaces plan A1 (docs/phases/active_alpha_plan.md) as the ONE open research plan (research_budget.md section 5); A1 stays on hold. Taxes out of scope. Slice framing: this book is an experimental alpha slice of a larger portfolio (memory: owner context), so the drawdown-parity-with-SPY bar of A1 is replaced by (a) paired exit value against the same book without exits and (b) alpha against a beta-matched SPY. Slice size and maximum loss are NOT needed for the backtest; the owner has not stated them (assumed long-only US stocks, no leverage, daily monitoring, fills at next close).

## 1. Question (one)

Do stock-level exit rules add risk-adjusted value, net of slippage, to a high-beta stock book, beyond what chance exit timing would give? Entry skill is removed by construction (random entries), so any gain is attributable to the exit.

## 2. Fixed design (no tuning; every number below is final)

Window and data: signals and holdings from 2008-01 to 2026-04-24 (assert no later date; the sealed window 2026-05..11 is never read). Price panel and point-in-time S&P 500 membership as built for tracker sections 33-35 and the E5 run (survivorship-reduced: about 360 delisted names missing; branches via tags evidence/2026-12-03/e5-survivorship-split, trackA-book, selection-phase2-fixes, spycash-primary, selection-phase1-controls; follow scripts/run_E5_series.py and config/universes/sp500_pit_experiment.yaml for the panel; Tier B prices use the converted convention). SPY and ^IRX: the cached downloads in the spycash run. Cash earns ^IRX/100/252 daily (0% as sensitivity).

Cohorts: on the last NYSE session of every month t (the signal date), the eligible set is the point-in-time S&P 500 members on t with at least 240 valid daily returns in the 252 sessions ending t. For each eligible name, beta = cov(r_i, r_SPY)/var(r_SPY) over those 252 sessions (inclusive of t). High-beta = top 20% by beta (ceil). Draw 20 names at random without replacement from the high-beta set sorted alphabetically by ticker, with numpy default_rng([seed, yyyymm]) and rng.choice(len(set), 20, replace=False), for seeds 0..199. If the set has fewer than 20 names, take all. Entry: buy at the close of t+1 (first return earned on t+2); equal weight 1/20 per name, held at constant 1/20 for each name while alive (daily rebalanced within the cohort; drift ignored). Hold at most 252 sessions after the entry fill, then sell at that close (scheduled time exit).

Book: at any date, 12 monthly cohort slots, each with equal weight 1/12; a slot's daily return = sum over alive names of (1/20) x r_i + (1 - alive weight) x cash return. Slots not yet filled or skipped (R4) hold cash. Evaluation starts on the first date all 12 slots could be active (about 2009-01) and ends 2026-04-24.

Baseline B0: no exit rule (time exit only). Exit rules (applied per name, signal at close d, executed at close d+1, the name earns the return of d+1; proceeds go to cash until the slot's time exit; no re-entry within the cohort):
- R1: close < own 200-session simple moving average of close.
- R2: close <= 0.75 x highest close since the entry fill (25% trailing stop).
- R3: drawdown from the highest close since entry exceeds 2.5 x sigma63 x sqrt(63), where sigma63 is the daily-return standard deviation over the 63 sessions ending at the entry signal date t (volatility-scaled stop).
- R4: market regime: SPY close < its own 200-session SMA: all alive names in all slots exit at d+1, and new cohorts are not formed on a signal date t where SPY close < SMA200 (slot stays cash).
If a name's price series ends before its exit, it is closed at its last available close (no delisting return; counted and flagged).

Costs: 10 bps of traded weight on every entry and every exit (25 and 50 bps sensitivity). Timing sensitivity delay0: signal at close d, executed at close d, name earns through d; entry fill at close t.

Comparators: plain SPY; beta-matched SPY (SPY scaled by the book's lagged rolling 63-session beta, one-day lag, OLS window 63, winsorised to [0, 1.5], remainder in T-bills); B0.

Seed averaging: the headline series for each book is the mean over the 200 seeds of the daily book return (the expected random-entry book). All with-exit versus B0 comparisons are paired on the same cohorts and dates.

## 3. Metrics

CAGR, annualised volatility, Sharpe = CAGR/vol (repo convention), Sortino, MaxDD, Calmar, average time in market, exits per name, turnover; for each rule the paired differences versus B0 (delta CAGR, delta Sharpe, delta MaxDD (positive = shallower), delta Calmar); alpha of each book versus SPY (daily excess-over-cash regression, annualised, Newey-West lag 5) and versus beta-matched SPY.

## 4. Inference and nulls

Bootstrap: stationary block bootstrap on the seed-averaged daily paired-difference series, expected block 63 and 126 sessions, 5,000 draws, seeded; identical date indices across series.
Null for R1-R3 (exit-offset permutation): within each cohort, permute the realised exit offsets (sessions since the entry fill; "none" if the rule never fired) across the names of the cohort, so duty cycle is preserved and alignment with each name's own price path is broken. Null for R4 (E2 style): circularly shift the regime signal series by a random lag of at least 252 sessions. At least 500 replicates per rule; if feasible only with fewer seeds, use the first 50 seeds for the null and for the matched actual statistic, and report S and K (never fewer than 200 replicates).
Power report (computed first): bootstrap standard error of delta Sharpe per rule and the minimum detectable delta Sharpe = 3.34 x SE (98.75% two-sided confidence, 80% power). If it exceeds 0.30 the rule is labelled UNDERPOWERED and a miss means "not established".

## 5. Answer rule (fixed before running)

A rule R (R1-R4) "adds value" only if ALL hold:
1. delta Sharpe versus B0 has a 98.75% two-sided bootstrap CI that excludes zero on the positive side at BOTH block lengths 63 and 126 (Bonferroni for four rules).
2. delta MaxDD >= 0 (the exit book's maximum drawdown is no deeper than B0's) at the point estimate.
3. delta Sharpe is above the 95th percentile of that rule's null.
4. Conditions 1 and 3 still hold at 25 bps.
5. delta Sharpe > 0 in at least 2 of 3 sub-periods (2009-2013, 2014-2018, 2019-2026-04).
Reported but NOT part of the rule: delta CAGR cost, alpha versus beta-matched SPY, the other metrics, delay0 and 0%-cash views.
Outcomes: any rule passes: "exit value established on the survivorship-reduced universe (conditional)"; the next step needs an owner-approved written question (candidates: forward shadow ledger of the best rule in a separate ledger root; an entry study). No rule passes: STOP, report; do not add rules, change k, 12-month horizon, 20 names or the quintile. Survivorship direction: missing delisted names add large losses to B0 that exits might cut, so a null on this universe does NOT rule out exit value (inconclusive), while a pass is robust to that bias.

## 6. Method, checks, replication

Implementation by a subagent in its own worktree (scripts and tests committed, no attribution lines, no push); outputs under runs_X1/ (gitignored). Tests: no lookahead (corrupt prices after d and check signals at d unchanged), cohort draw reproducibility, exit timing (signal d, executed d+1), costs on traded weight, high-beta definition uses only data through t, no date after 2026-04-24, membership honoured at t only, time exit at 252 sessions, R4 cohort skipping, bootstrap calibration reused. A SECOND agent independently replicates the headline table (B0 and R1-R4 seed-averaged CAGR, Sharpe, MaxDD, delta Sharpe versus B0) from this written spec only, without seeing the first agent's code; tolerance 0.05 CAGR points, 0.01 Sharpe, 0.5 MaxDD points; differences must be reconciled by tracing, not by loosening. The main agent validates everything before reporting.

## 7. Budget and stop

About 3-4 agent-days including replication, then one decision note (tracker section 42). Stop after this study whatever the outcome unless the owner approves the next written question.
