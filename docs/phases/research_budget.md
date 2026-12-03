# Research budget and tracks (2026-11-29)

Status: CLOSED 2026-11-29 (tracker section 39). E1-E5 complete; no further experiments without owner-approved written question, rule and stop. Original: ACTIVE. Adopted from the owner's review of tracker section 37. Purpose: stop the cycle "find a candidate, find a weakness, add a feature, rerun, find another near miss".

## 1. Rules

1. Every experiment has ONE question, an answer rule fixed before any run, and a stopping condition. Written here first, then run.
2. No new candidates, parameters or features may be added after seeing results. A near miss is reported as a near miss; thresholds are not moved.
3. The pre-registered test in `spy_cash_validation_plan.md` and its result (tracker section 37) are NOT changed. New work is separate, labelled research, and cannot overturn a gate verdict by itself.
4. Fixed conventions for all experiments below: SPY 1993-01-29..2026-04-24; headline timing = fill at close t+1 (earns from t+2), delay0 (earns from t+1) reported alongside; 10 bps costs (25/50 sensitivity where stated); cash 0% and T-bill (^IRX) both shown; no date after 2026-04-24; stationary block bootstrap (not iid daily resampling).
5. Budget: five experiments (E1-E5), about 3-4 agent-days in total, run in parallel. After E1-E5 the main agent writes one decision note; no further experiments without the owner's approval.

## 2. Tracks

| Track | Objective | Status |
|---|---|---|
| B.5 stock selection | Demonstrate cross-sectional alpha | Closed; reopen only with new evidence (tracker 39) |
| B.4 risk engine | Demonstrate incremental risk-adjusted value | Unproven (book about equals scaled SPY, tracker 35) |
| SPY + cash | Establish a simple benchmark | Benchmark recorded; adoption undecided |
| Volatility targeting | Test dynamic exposure management | Open hypothesis, not validated |
| Trend following | Test drawdown management | Open hypothesis; E2-E4: protection not established on holdout |
| RL sizing | Demonstrate value over static sizing | Closed pending new evidence |

## 3. Experiments (question, answer rule, stop)

E1 Cash modelling. Q: does realistic cash yield change the ranking of SPY, V1 (each e), V2, V3 and the book, and the CAGR gap to SPY used in gate 3? Rule: report CAGR, Sharpe (CAGR/vol and excess over T-bill) and gap to SPY on full, 2008-2018, holdout under 0% and ^IRX; the ranking "changes" if any candidate's order vs SPY or vs the book flips. Stop: one table and a yes/no.
E2 Whipsaw and regime check (V3, V2 secondary). Q: does the filter protect capital beyond chance? Rule: protection is "more than chance" only if V3's full-period MaxDD is shallower than the 95th percentile of a timing-shifted null (the actual exposure series circularly shifted by random lags of at least one year, 2,000 draws; preserves duty cycle and turnover, breaks alignment). Also per-episode attribution (2000-02, 2008-09, 2020 crash and recovery, 2022, 2023 recovery, 2025-26) and false exits (exit followed by re-entry at or above the exit price). Stop: report; no rule changes.
E3 MA window surface (separate research, original test untouched). Q: is V3's protection a plateau or a spike at 200? Windows 150, 180, 200, 220, 250, off-exposure 0.25, same pipeline. Rule: "plateau supported" if at least 4 of 5 windows have full-period MaxDD at least 20 points shallower than SPY AND holdout MaxDD at least 8 points shallower AND Sharpe (CAGR/vol) at least SPY's. No window is selected; 200 stays the pre-registered rule whatever the outcome. Stop: one table.
E4 Statistical evidence. Q: which differences vs SPY are distinguishable from noise? Rule: stationary block bootstrap (expected block 21, 63, 126 trading days; 5,000 draws, seeded) on identical dates; CIs for CAGR, Sharpe, MaxDD, Calmar and for paired differences vs SPY, for SPY, V1 e=0.56, V2, V3; probability that MaxDD is shallower than SPY by at least 10 points; sub-period and calendar-year consistency; costs 10/25/50 and delay 0/1/2. A difference counts as "established" only if its 95% CI excludes zero at the block lengths 63 and 126. Stop: tables and per-candidate verdict.
E5 Survivorship split. Q1: does a simple scaled SPY beat the current book? Q2: does B.5 stock selection generate alpha beyond market exposure? Rule: time-series regression of excess returns on SPY excess returns (alpha, beta, Newey-West t, bootstrap CI) for B.5 picks fully invested and for the book, holdout and 2008-2018, using the existing survivorship-reduced series; because missing delisted names bias those returns upward, a null or negative alpha is robust to survivorship, a positive alpha is inconclusive. Q1 uses the same logic: if scaled SPY is at least as good as the book despite the upward bias, the conclusion is robust. Stop: two answers, each "robust to survivorship" or "inconclusive".

## 4. After E1-E5

Main agent writes one decision note (tracker section) combining E1-E5 with section 37. Owner then chooses: keep the existing system, adopt a SPY + cash variant under new pre-stated gates, or stop. No experiment is added unless the owner approves a written question and rule.

## 5. Reopening rule (adopted 2026-12-03, after the holistic EGM review)

Pattern found (tracker 36-40): each closure was followed by a reopening, with the same answer every time (no detectable stock alpha; the book is about 0.56 SPY plus cash). Rules from now on:
1. A closed question reopens only on NEW DATA or a stated MECHANISM, never a new variant of the same features or the same history.
2. Before a plan is approved, a pre-check must show its answer rule can be satisfied on numbers we already have or on cheap independent data (for stock selection: published long-history, survivorship-free factor returns).
3. At most ONE research plan or experiment is open at a time. No new plan is written while an older one is unclosed; stale "PLAN, not executed" statuses are swept.
4. No parallel agent worktrees without an owner-approved question, answer rule and stop condition.
5. Forward evidence (docs/phases/shadow_ledger.md) is the preferred route for small effects: backtests on this one history cannot detect effects under about 0.7 Sharpe.
