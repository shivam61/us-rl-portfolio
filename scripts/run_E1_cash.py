"""E1 cash-modelling experiment (docs/phases/research_budget.md section 3, E1).

Question: does realistic cash yield change the ranking of SPY, V1 (e grid), V2, V3 and the B.5+B.4 book,
and the CAGR gap to SPY used in gate 3? Cash is 0% and the 13-week T-bill (^IRX, percent annual, /100/252
daily). Uses src/eval/spycash.py candidates unchanged. The book series is read from runs_E1/book/book_daily.csv
(written by scripts/run_E1_book.py) when present; the book table is skipped otherwise.

Outputs (runs_E1/): metrics_long.csv, table_full.csv, rankings.csv, gap_and_gate.csv, checks.json, log.txt
Never reads or writes outside runs_E1/ except the read-only inputs copied into runs_E1/inputs/.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.eval.spycash import (  # noqa: E402
    CUTOFF,
    TRADING_DAYS,
    WINDOWS,
    assert_pre_cutoff,
    clean_price_frame,
    max_drawdown_info,
    run_candidate,
    window_slice,
)

OUT = ROOT / "runs_E1"
INP = OUT / "inputs"
BOOK_CSV = OUT / "book" / "book_daily.csv"
E_GRID = [0.4, 0.5, 0.56, 0.6, 0.7, 0.8]
WIN = ["full", "2008-2026", "2008-2018", "holdout", "3y"]
# The book's daily series starts in 2008 (its own tracker "full" window is 2008-2026), so the book has
# no 1993-2026 numbers; 2008-2026 is the like-for-like window for every candidate.
BOOK_WIN = ["2008-2026", "2008-2018", "holdout", "3y"]
COST_BPS = 10.0
LOG: list[str] = []


def say(s: str = "") -> None:
    print(s)
    LOG.append(s)


def load() -> tuple[pd.Series, pd.Series, dict]:
    spy_df = pd.read_parquet(INP / "spy_yf_full.parquet")
    irx_df = pd.read_parquet(INP / "irx_yf.parquet")
    prices = clean_price_frame(spy_df, "adj_close")
    irx = clean_price_frame(irx_df, "close")
    assert_pre_cutoff(prices.index)
    assert_pre_cutoff(irx.index)
    # T-bill coverage checks on the SPY calendar
    gaps = []
    obs = irx.index
    for a, b in zip(obs[:-1], obs[1:]):
        bd = int(np.busday_count(a.date(), b.date()))
        if bd > 5:
            gaps.append({"from": str(a.date()), "to": str(b.date()), "business_days": bd})
    spy_before_irx = prices.index[prices.index < irx.index.min()]
    checks = {
        "spy_first": str(prices.index.min().date()), "spy_last": str(prices.index.max().date()),
        "spy_rows": int(len(prices)),
        "irx_first": str(irx.index.min().date()), "irx_last": str(irx.index.max().date()),
        "irx_rows": int(len(irx)),
        "irx_gaps_over_5_business_days": gaps,
        "spy_dates_before_irx_start": int(len(spy_before_irx)),
        "irx_min_pct": float(irx.min()), "irx_max_pct": float(irx.max()), "irx_mean_pct": float(irx.mean()),
        "irx_units_check": "values are percent annual (mean ~2.5 over 1993-2026 is consistent with % units)",
        "max_date_used": str(CUTOFF.date()),
    }
    return prices, irx, checks


def cash_daily(irx: pd.Series, index: pd.DatetimeIndex) -> pd.Series:
    """Daily T-bill return on the SPY calendar: percent annual / 100 / 252, forward-filled over gaps."""
    y = irx.reindex(index).ffill().bfill()
    return y / 100.0 / TRADING_DAYS


def metrics(net: pd.Series, cash: pd.Series | None) -> dict:
    """Spec metrics. Sharpe = CAGR/vol (repo convention). Sharpe_xs = mean daily excess / std * sqrt(252)."""
    net = net.dropna()
    n = len(net)
    total = float(np.prod(1.0 + net.to_numpy()) - 1.0)
    cagr = (1.0 + total) ** (TRADING_DAYS / n) - 1.0
    vol = float(net.std(ddof=1) * np.sqrt(TRADING_DAYS))
    mdd, _ = max_drawdown_info(net)
    if cash is None:
        ex = net
    else:
        ex = net - cash.reindex(net.index).fillna(0.0)
    sx = float(ex.mean() / ex.std(ddof=1) * np.sqrt(TRADING_DAYS)) if ex.std(ddof=1) > 0 else float("nan")
    return {
        "cagr": cagr, "vol": vol, "sharpe": cagr / vol, "sharpe_xs": sx,
        "calmar": cagr / abs(mdd), "maxdd": mdd, "years": n / TRADING_DAYS,
    }


def window_net(s: pd.Series, w: str) -> pd.Series:
    if w == "2008-2026":
        return s.loc[pd.Timestamp("2008-01-01"): CUTOFF]
    return window_slice(s, w)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    prices, irx, checks = load()
    cash_all = cash_daily(irx, prices.index)
    say(f"inputs: SPY {checks['spy_first']}..{checks['spy_last']} ({checks['spy_rows']} rows); "
        f"IRX {checks['irx_first']}..{checks['irx_last']} ({checks['irx_rows']} rows); "
        f"IRX gaps >5 bdays: {len(checks['irx_gaps_over_5_business_days'])}")

    # ---------------- candidates (spycash engine, unchanged), headline delay 1 and delay 0
    cands: dict[str, dict] = {}
    for delay in [1, 0]:
        for cash_kind in ["zero", "tbill"]:
            cy = None if cash_kind == "zero" else irx
            key = (delay, cash_kind)
            cands[key] = {}
            cands[key]["SPY"] = run_candidate(prices, "V0", cash_yield=cy, cost_bps=COST_BPS, delay=delay)
            for e in E_GRID:
                cands[key][f"V1 e={e:.2f}"] = run_candidate(prices, "V1", e=e, cash_yield=cy,
                                                            cost_bps=COST_BPS, delay=delay)
            cands[key]["V2 vol63 t10"] = run_candidate(prices, "V2", vol_window=63, target_vol=0.10,
                                                      cash_yield=cy, cost_bps=COST_BPS, delay=delay)
            cands[key]["V3 MA200 off0.25"] = run_candidate(prices, "V3", ma_window=200, off=0.25,
                                                          cash_yield=cy, cost_bps=COST_BPS, delay=delay)
            for name, o in cands[key].items():
                assert_pre_cutoff(o["net"].index)
                ex = o["expo"]
                assert ex.between(-1e-12, 1 + 1e-12).all(), f"exposure outside [0,1] in {name}"

    # ---------------- book (optional, from runs_E1/book)
    book_avail = BOOK_CSV.exists()
    book = None
    if book_avail:
        bdf = pd.read_csv(BOOK_CSV, index_col=0, parse_dates=True)
        assert_pre_cutoff(bdf.index)
        book = bdf  # columns: net_zero, gross, net_tbill (net_tbill = net + T-bill on 1-gross)
        checks["book_rows"] = int(len(bdf))
        checks["book_first"] = str(bdf.index.min().date())
        checks["book_last"] = str(bdf.index.max().date())
        assert (bdf["gross"].between(-1e-12, 1 + 1e-12)).all(), "book gross outside [0,1]"
    else:
        say("book series not found: book rows skipped")

    # ---------------- V1 e=1.0 equals SPY check (T-bill)
    e1 = run_candidate(prices, "V1", e=1.0, cash_yield=irx, cost_bps=COST_BPS, delay=1)["net"]
    spy_tb = cands[(1, "tbill")]["SPY"]["net"]
    d = (e1 - spy_tb).abs()
    checks["v1_e1_vs_spy_tbill_max_abs_daily_diff"] = float(d.max())
    checks["v1_e1_vs_spy_tbill_days_diff_gt_1e-10"] = int((d > 1e-10).sum())

    # ---------------- metric table
    rows = []
    for (delay, cash_kind), cset in cands.items():
        cy_series = None if cash_kind == "zero" else cash_all
        for name, o in cset.items():
            for w in WIN:
                net = window_net(o["net"], w)
                cash = None if cy_series is None else window_net(cy_series, w)
                rows.append({"delay": delay, "cash": cash_kind, "candidate": name, "window": w,
                             **metrics(net, cash)})
        if book is not None and delay == 1:
            col = "net_zero" if cash_kind == "zero" else "net_tbill"
            for w in BOOK_WIN:
                net = window_net(book[col], w)
                cash = None if cy_series is None else window_net(cy_series, w)
                rows.append({"delay": 1, "cash": cash_kind, "candidate": "BOOK B.5+B.4",
                             "window": w, **metrics(net, cash)})
    res = pd.DataFrame(rows)
    res.to_csv(OUT / "metrics_long.csv", index=False, float_format="%.6f")

    # ---------------- headline (delay 1) tables
    head = res[res.delay == 1]
    for cash_kind in ["zero", "tbill"]:
        t = head[head.cash == cash_kind].pivot_table(index="candidate", columns="window",
                                                     values=["cagr", "vol", "sharpe", "sharpe_xs", "calmar", "maxdd"])
        t.to_csv(OUT / f"table_{cash_kind}.csv", float_format="%.4f")

    # ---------------- gap to SPY and gate-2 style Sharpe vs book
    gap_rows = []
    for delay in [1, 0]:
        for cash_kind in ["zero", "tbill"]:
            sub = res[(res.delay == delay) & (res.cash == cash_kind)]
            spy = sub[sub.candidate == "SPY"].set_index("window")
            for name in sub.candidate.unique():
                c = sub[sub.candidate == name].set_index("window")

                def gap(w: str) -> float:
                    return float(c.loc[w, "cagr"] - spy.loc[w, "cagr"]) if w in c.index else float("nan")

                gap_rows.append({"delay": delay, "cash": cash_kind, "candidate": name,
                                 "cagr_gap_full": gap("full"), "cagr_gap_2008_2026": gap("2008-2026"),
                                 "cagr_gap_holdout": gap("holdout"), "cagr_gap_2008_2018": gap("2008-2018"),
                                 "cagr_gap_3y": gap("3y")})
    gaps = pd.DataFrame(gap_rows)
    gaps.to_csv(OUT / "gap_to_spy.csv", index=False, float_format="%.5f")

    # ---------------- rankings: order by metric; flips vs SPY and vs book (delay 1)
    rank_rows = []
    for w in WIN:
        for metric in ["sharpe", "sharpe_xs", "calmar", "cagr"]:
            for cash_kind in ["zero", "tbill"]:
                sub = head[(head.cash == cash_kind) & (head.window == w)].set_index("candidate")
                order = sub[metric].sort_values(ascending=False)
                for rank, (name, v) in enumerate(order.items(), start=1):
                    rank_rows.append({"window": w, "metric": metric, "cash": cash_kind, "rank": rank,
                                      "candidate": name, "value": v})
    ranks = pd.DataFrame(rank_rows)
    ranks.to_csv(OUT / "rankings.csv", index=False, float_format="%.4f")

    # flip detection: for each (window, metric, candidate), sign of (cand - SPY) and (cand - BOOK)
    flips = []
    for w in WIN:
        for metric in ["sharpe", "sharpe_xs", "calmar", "cagr"]:
            piv = head[head.window == w].pivot_table(index="candidate", columns="cash", values=metric)
            ref_names = ["SPY"] + (["BOOK B.5+B.4"] if book is not None else [])
            for ref in ref_names:
                if ref not in piv.index:
                    continue
                for name in piv.index:
                    if name == ref:
                        continue
                    z = piv.loc[name, "zero"] - piv.loc[ref, "zero"]
                    t = piv.loc[name, "tbill"] - piv.loc[ref, "tbill"]
                    flips.append({"window": w, "metric": metric, "candidate": name, "vs": ref,
                                  "diff_zero": z, "diff_tbill": t, "flip": bool(np.sign(z) != np.sign(t))})
    flips = pd.DataFrame(flips)
    flips.to_csv(OUT / "flips.csv", index=False, float_format="%.5f")
    say(f"flips (any metric/window, vs SPY or book, delay 1): {int(flips.flip.sum())} of {len(flips)} comparisons")

    # ---------------- checks
    checks["exposure_range_ok"] = True
    checks["book_available"] = book_avail
    e56 = head[(head.candidate == "V1 e=0.56")]
    checks["v1_e056_holdout_cagr_zero"] = float(e56[(e56.cash == "zero") & (e56.window == "holdout")].cagr.iloc[0])
    checks["v1_e056_holdout_cagr_tbill"] = float(e56[(e56.cash == "tbill") & (e56.window == "holdout")].cagr.iloc[0])
    checks["v1_e056_full_cagr_zero"] = float(e56[(e56.cash == "zero") & (e56.window == "full")].cagr.iloc[0])
    checks["v1_e056_full_cagr_tbill"] = float(e56[(e56.cash == "tbill") & (e56.window == "full")].cagr.iloc[0])
    checks["max_date_in_results"] = str(max(o["net"].index.max() for cset in cands.values() for o in cset.values()).date())
    assert checks["max_date_in_results"] <= str(CUTOFF.date())
    (OUT / "checks.json").write_text(json.dumps(checks, indent=1, default=str))
    (OUT / "log.txt").write_text("\n".join(LOG) + "\n")
    say("done")


if __name__ == "__main__":
    main()
