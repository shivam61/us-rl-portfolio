# Active strategy plan: can a rules-based stock book beat SPY net of costs? (2026-11-29)

Status: PLAN, awaiting owner approval to run A1. Reopens part of tracker section 39 as ONE experiment under docs/phases/research_budget.md rules (one question, answer rule fixed before running, stop condition). Taxes are out of scope (owner decision 2026-11-29). RL and production changes are out of scope.

## 1. Objective (owner, 2026-11-29)

Active stock strategy that, net of commissions and slippage:
- beats SPY by at least 3 CAGR points a year, AND
- has a maximum drawdown no worse than SPY's over the same window, AND
- shows that the gain is selection or timing skill, not extra beta.

## 2. Expectation stated up front

Low prior of passing. Tracker 33-38: no detectable selection alpha, and the old B.5 picked the highest-volatility names, which the published low-volatility anomaly suggests is the weakest end of the market (literature, not tested here). A fail is a valid result and ends this plan.

## 3. Fixed conventions

- Window: 2008-01-02 to 2026-04-24 (assert no later date). Signals need 252 days of history, so the first picks are in 2008-01.
- Universe: point-in-time S&P 500 (corrected mask, Tier A/B ingest, tracker 33-35; branches worktree-agent-a88e253b6b67161cf, -adadaabefb4028f45). Survivorship-reduced, about 360 delisted names missing, so returns are an UPPER BOUND.
- Costs: 10 bps per side slippage and zero commission as base; 25 and 50 bps as sensitivity. Fill at close t+1 (earns from t+2), delay0 reported alongside. Turnover reported.
- Cash earns ^IRX (T-bill); 0% as sensitivity.
- Statistics: stationary block bootstrap on daily returns, expected blocks 63 and 126, 5,000 draws, seeded (src/eval/bootstrap.py, tracker E4 conventions).
- No parameter search. Signal definitions below are fixed from the literature and are not tuned.

## 4. A1: the single primary question

Q: Does a fixed-rule composite stock book beat a beta-matched SPY by at least 3 points a year net of costs, with no deeper drawdown than SPY, over 2008-01 to 2026-04-24?

Book (fixed before running):
- Signals (all price-based, no lookahead): 12-1 month momentum (return t-252..t-21), low volatility (negative 252d volatility), 52-week-high proximity (close / 252d max). Fundamental quality is EXCLUDED until point-in-time fundamentals are verified.
- Composite: equal-weight average of the three cross-sectional percentile ranks, among point-in-time members.
- Holdings: top 20 by composite, equal weight, fully invested in stocks (no cash timing in A1). Monthly rebalance with hold bands: a holding is sold only if its rank falls below the top 40%; vacancies are filled from the top of the list.
- Singles (momentum alone, low-vol alone, 52w-high alone) are reported as DIAGNOSTICS only, not tested for pass/fail (avoids multiplicity).

Comparators:
- Plain SPY (the owner's headline comparison).
- Beta-matched SPY: SPY scaled to the book's lagged rolling 63-day beta, remainder in T-bills.
- Random-pick null: 1,000 draws of 20 random point-in-time members under the same hold-band and turnover rule.

Answer rule (all required):
1. Net CAGR minus plain SPY CAGR >= +3.0 points over the full window.
2. Book MaxDD no deeper than SPY's MaxDD over the full window.
3. Alpha vs SPY (daily regression, Newey-West lag 5) >= +3.0 points a year, and the 95% bootstrap CI lower bound > 0 at BOTH block lengths 63 and 126.
4. Result holds in at least 2 of 3 sub-periods (2008-2012, 2013-2018, 2019-2026-04) on the sign of alpha.
5. Survives 25 bps slippage with rules 1 and 3 still met.

Outcomes:
- All met: "passes on survivorship-reduced data (conditional)". Go to section 6 (data purchase gate). No claim of skill yet.
- Any not met: STOP. Report as a negative result. B.5 and all variants stay closed. No sizing, rotation or timing experiment follows.

Power note: earlier tests could resolve only large effects (about 0.7 Sharpe over 7 years). The 18-year window improves this but a true 3-point alpha may still be hard to confirm. The CI rule means a real but small effect can be reported as "not established". That is accepted.

## 5. Later stages (only if A1 passes; each its own written question)

- A2 sizing: inverse-volatility weights capped at 5% per name versus equal weight, paired on identical dates.
- A3 exposure rule: 200-day trend rule moving the equity share between a high and low setting versus a fixed share at the same average exposure (E2-E4 showed protection resting on about three crashes).
- A4 sealed window 2026-05..11: one shot, only after A1-A3 are frozen, plus a forward shadow ledger on live prices.

## 6. Data gate (only if A1 passes)

A positive A1 on a survivorship-reduced universe is inconclusive because missing delisted names bias returns upward (tracker E5 logic). If A1 passes, the owner decides on survivorship-free data (docs/phases/survivorship_data_plan.md: Norgate about USD 630 a year, Sharadar or EODHD) before A2. If A1 fails, the failure is robust to this bias and no data is bought.

## 7. Method and checks

- Implementation: new script on a worktree branch from origin/exp/no-tlt merged with the survivorship-ingest and spy-cash branches; commits without attribution lines; outputs under runs_A1/ (gitignored).
- Tests: no lookahead (truncation and future corruption on signals), point-in-time membership honoured, costs applied on traded weight, hold-band logic, dates asserted at or before 2026-04-24, bootstrap calibration reused.
- Independent replication of the headline numbers by a second agent from the written spec only (the gate-6 pattern of the SPY+cash validation).
- Main agent validates results against the spec before reporting.

## 8. Budget and stop

About 2 to 3 agent-days for A1 and its replication, then one decision note (tracker section 40). Stop after A1 whatever the outcome unless the owner approves A2 in writing.

## 9. Owner approvals needed

1. Approve running A1 under these rules (reopens part of section 39).
2. Confirm the three fixed signals and the 12-1 / 252d definitions (no tuning).
3. Confirm 10 bps slippage as base and +3 points / no deeper drawdown as the bar.
