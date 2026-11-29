# Plan: final validation of a SPY + cash strategy (before any adoption)

Status: PLAN (2026-11-29), not executed. Owner decision 2026-11-29: stop the B.5 stock-selection improvement programme; preserve the existing production system unchanged; move toward a simpler SPY + cash strategy ONLY after this validation passes. Evidence: tracker sections 33-35.

## 1. Decision and scope

- Stopped: selection Phase 3 (signal audit and candidates K1-K4). The programme is closed; rev 2 plan (`selection_improvement_plan.md`) is superseded for Phase 3.
- Preserved: B.5 picks, B.4 engine, the equity-only mix, RL shadow logging and every production config and script stay as they are. No merge of the Phase 1 or Phase 2 experiment branches, and no change to the four unpushed production fix branches (WP0, WP1, WP6, WP9), until the owner decides. Phase 2's PIT-aware score fix is correct and opt-in but is NOT merged under this decision.
- Not in scope: building or switching production to SPY + cash. This plan only decides whether it is worth building.

## 2. Why this is plausible (and what it does not prove)

Tracker section 35: holding SPY at the book's average beta (0.56) with the rest in cash gave holdout 9.8% CAGR / Sharpe 0.90 / Calmar 0.49 / MaxDD -19.9%, matching the full B.5+B.4 book (9.1% / 0.74 / 0.43 / -21.0%) with one instrument. It does not prove a SPY + cash strategy is good: it has lower return than SPY (17.2%), the holdout is one reused history, and cash was assumed to earn 0%.

## 3. Candidates (pre-registered; parameters fixed before any run)

- V0 SPY buy and hold (reference).
- V1 static exposure e in {0.4, 0.5, 0.56, 0.6, 0.7, 0.8}, remainder cash, rebalanced monthly or when exposure drifts more than 5 points. Reported as a frontier (CAGR vs MaxDD), not optimised; the owner picks e.
- V2 volatility-targeted SPY: exposure = min(1, 10% / trailing 63-day annualised volatility), floor 0, no leverage, recomputed monthly.
- V3 trend filter: exposure 1.0 when SPY close is above its 200-day average, 0.25 otherwise (checked at month end).
- Reference book: B.5+B.4 holdout 9.1% / 0.74 / 0.43 / -21.0% (10 bps, equity-only).
Signals computed at close t, filled at close t+1. Costs 10 bps per unit turnover (25 and 50 bps sensitivities). No tuning of 63, 10%, 200 or 0.25.

## 4. Data

SPY daily adjusted close from 1993-01-29 to 2026-04-24 (the repo cache starts 2006; pull the earlier history from yfinance and check it against the cache for the overlap within 1e-6). Cash: 0% (conservative baseline used in all prior comparisons) AND a T-bill series (FRED DTB3 or yfinance ^IRX, public) as the realistic case. The sealed window 2026-05..11 is not used; no data after 2026-04-24 enters any result.

## 5. Evaluation

Windows: full 1993-2026-04; 2000-2002; 2008-2009; 2008-2018; holdout 2019-01-01..2026-04-24; 3y 2023-04-25..2026-04-24; calendar-year table. Metrics: CAGR, vol, Sharpe (CAGR/vol and excess-over-T-bill), Sortino, Calmar, MaxDD and its duration, worst month and year, turnover, share of time invested. Inference: paired stationary block bootstrap (6-month blocks, 5,000 draws; reuse src/eval/bootstrap.py from branch worktree-agent-ae5ea90a232e534a2) for differences vs SPY and vs the book.
Robustness: costs 25 and 50 bps; two-day delay; cash 0% vs T-bill; V2/V3 parameter surface (vol window 42/63/126, target 8/10/12%, MA 150/200/250) reported as a map, not selected from; sub-decade stability.

## 6. Gates (all required for any adoption step; Gate 0 objective B)

1. MaxDD at least 10 points shallower than SPY on the full period AND on the holdout.
2. Sharpe (CAGR/vol) at least equal to SPY's within one bootstrap SE, and at least equal to the book on holdout and 2008-2018.
3. CAGR gap vs SPY no larger than X points, X stated by the owner (the frontier table lets the owner choose; no default is assumed).
4. Survives 25 bps costs and a two-day delay with the same gate outcomes.
5. In at least 3 of 4 sub-periods (1993-2002, 2003-2010, 2011-2018, 2019-2026-04) the MaxDD is shallower than SPY's.
6. Independent replication (section 7) matches the primary results within 0.05 CAGR points and 0.01 Sharpe.
Then, and only then, one read of the sealed window 2026-05..11, reported and not tuned on.

## 7. Independent replication (the 'final validation')

A second agent implements V0-V3 from this spec alone, without seeing the first agent's code, and the two result tables are compared cell by cell. Any mismatch beyond tolerance is investigated before any conclusion.

## 8. Outcomes

| Outcome | Action | Decider |
|---|---|---|
| All gates pass | Write an adoption plan (new mode in the production signal, paper trading, WP-style gates); production switch still needs owner approval | Owner |
| Gates 1-2 pass, gate 3 fails for every e | Owner chooses whether the lower-return book is acceptable, else keep B.5+B.4 as is | Owner |
| Gate 1 or 2 fails | SPY + cash is not better than the book; keep the existing system and record the null | Owner |
| Replication mismatch | Resolve first; no conclusion | Main agent |

## 9. Effort and risks

About 2-3 agent-days (harness, runs, replication, comparison). Risks: one reused path of history (full-history 1993+ helps); in-sample choice of e (frontier, owner picks); cash yield assumption; tax and operational points are out of scope; SPY + cash may simply be a worse return than SPY for the same risk of regret, which is a product choice and not a statistics problem.
