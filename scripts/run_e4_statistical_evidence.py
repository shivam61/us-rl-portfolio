"""E4 statistical evidence for SPY + cash candidates (docs/phases/research_budget.md, E4).

Pre-registered: candidates and parameters are those of src/eval/spycash.py (V0 SPY, V1 e=0.56, V2 vol63/10%,
V3 MA200/0.25). Paired stationary block bootstrap (expected blocks 21, 63, 126 trading days; monthly series with
a 6-month block for comparison), 5,000 draws, fixed seed, identical date indices for all strategies.
A difference is "established" only if its 95% CI excludes zero at both block 63 and block 126 (daily).

Inputs are read from runs_E4/data, a copy of the spycash data (read-only source). Outputs go to runs_E4/.
No date after 2026-04-24 may enter any result (asserted).
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.eval.e4_stats import (  # noqa: E402
    ci95,
    check_cutoff,
    excludes_zero,
    in_year_maxdd,
    metric_point,
    monthly_from_daily,
    paired_bootstrap,
)
from src.eval.spycash import (  # noqa: E402
    CUTOFF,
    SUBPERIODS,
    clean_price_frame,
    run_candidate,
    window_slice,
)

OUT = ROOT / "runs_E4"
DATA = OUT / "data"
SRC_DATA = Path("/Users/shivamgupta/github/us-rl-portfolio/.claude/worktrees/agent-a554d0a6b28e69cca/runs_spycash/data")
SRC_FILES = ["spy_yf_full.parquet", "irx_yf.parquet"]

SEED = 4
N_DRAWS = 5000
BLOCKS = [21.0, 63.0, 126.0]
MONTHLY_BLOCK = 6.0
WINDOWS = ["full", "2008-2018", "holdout"]
CANDS = [
    ("SPY", "V0", {}),
    ("V1 e=0.56", "V1", {"e": 0.56}),
    ("V2 vol63 t10", "V2", {"vol_window": 63, "target_vol": 0.10}),
    ("V3 MA200 off0.25", "V3", {"ma_window": 200, "off": 0.25}),
]
SPY = "SPY"
SCEN = {
    "base": dict(cash="zero", cost_bps=10.0, delay=1),
    "tbill": dict(cash="tbill", cost_bps=10.0, delay=1),
    "cost25": dict(cash="zero", cost_bps=25.0, delay=1),
    "cost50": dict(cash="zero", cost_bps=50.0, delay=1),
    "delay0": dict(cash="zero", cost_bps=10.0, delay=0),
    "delay2": dict(cash="zero", cost_bps=10.0, delay=2),
}


def load_inputs():
    DATA.mkdir(parents=True, exist_ok=True)
    for f in SRC_FILES:
        if not (DATA / f).exists():
            shutil.copy2(SRC_DATA / f, DATA / f)  # copy only; the source is never written
    spy = clean_price_frame(pd.read_parquet(DATA / "spy_yf_full.parquet"), "adj_close")
    irx = clean_price_frame(pd.read_parquet(DATA / "irx_yf.parquet"), "close")
    check_cutoff(spy.index, irx.index)
    return spy, irx


def run_all(spy: pd.Series, irx: pd.Series) -> dict:
    nets = {}
    for sname, sc in SCEN.items():
        cash = None if sc["cash"] == "zero" else irx
        nets[sname] = {}
        for cname, kind, params in CANDS:
            out = run_candidate(spy, kind, cash_yield=cash, cost_bps=sc["cost_bps"], delay=sc["delay"], **params)
            check_cutoff(out["net"].index)
            assert (out["expo"].between(-1e-12, 1 + 1e-12)).all()
            nets[sname][cname] = out["net"]
    return nets


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    spy, irx = load_inputs()
    nets = run_all(spy, irx)
    log: list[str] = []

    def say(s: str = "") -> None:
        print(s)
        log.append(s)

    names = [c[0] for c in CANDS]
    lvl_rows, diff_rows = [], []
    ver_rows = []

    # ------------------------------------------------ daily paired bootstrap, all scenarios and windows
    for sname in SCEN:
        for w in WINDOWS:
            series = {n: window_slice(nets[sname][n], w).to_numpy() for n in names}
            idx_dates = window_slice(nets[sname][SPY], w).index
            check_cutoff(idx_dates)
            pt = {n: metric_point(series[n], 252) for n in names}
            boot_by_block = {}
            for blk in BLOCKS:
                b = paired_bootstrap(series, SPY, mean_block=blk, periods=252, n_draws=N_DRAWS, seed=SEED)
                boot_by_block[blk] = b
                for n in names:
                    for m in ("cagr", "sharpe", "maxdd", "calmar"):
                        lo, hi = ci95(b["levels"][n][m])
                        lvl_rows.append({"scenario": sname, "window": w, "kind": "daily", "block": int(blk),
                                         "series": n, "metric": m, "point": pt[n][m], "ci_low": lo,
                                         "ci_high": hi, "boot_se": float(np.nanstd(b["levels"][n][m], ddof=1))})
                        if n == SPY:
                            continue
                        dlo, dhi = ci95(b["diffs"][n][m])
                        d = b["diffs"][n][m]
                        diff_rows.append({"scenario": sname, "window": w, "kind": "daily", "block": int(blk),
                                          "candidate": n, "metric": m, "point": pt[n][m] - pt[SPY][m],
                                          "ci_low": dlo, "ci_high": dhi, "excl_zero": excludes_zero(dlo, dhi),
                                          "p_diff_gt0": float(np.mean(d > 0)),
                                          "p_maxdd_shallower_10pt": float(np.mean(d >= 0.10)) if m == "maxdd" else np.nan})
            # verdicts (rule: excludes zero at both 63 and 126)
            for n in names[1:]:
                for m in ("cagr", "sharpe", "maxdd", "calmar"):
                    row = {"scenario": sname, "window": w, "candidate": n, "metric": m,
                           "point": pt[n][m] - pt[SPY][m]}
                    for blk in BLOCKS:
                        dlo, dhi = ci95(boot_by_block[blk]["diffs"][n][m])
                        row[f"ci_{int(blk)}"] = f"[{dlo:+.4f}, {dhi:+.4f}]"
                        row[f"excl0_{int(blk)}"] = excludes_zero(dlo, dhi)
                    row["established"] = bool(row["excl0_63"] and row["excl0_126"])
                    ver_rows.append(row)
            say(f"done daily {sname} {w}")

    # ------------------------------------------------ monthly series, 6-month block (comparison only)
    for w in ["full", "2008-2018", "holdout"]:
        mser = {n: monthly_from_daily(window_slice(nets["base"][n], w)) for n in names}
        arr = {n: mser[n].to_numpy() for n in names}
        b = paired_bootstrap(arr, SPY, mean_block=MONTHLY_BLOCK, periods=12, n_draws=N_DRAWS, seed=SEED)
        for n in names:
            pm = metric_point(arr[n], 12)
            for m in ("cagr", "sharpe", "maxdd", "calmar"):
                lo, hi = ci95(b["levels"][n][m])
                lvl_rows.append({"scenario": "base", "window": w, "kind": "monthly", "block": 6, "series": n,
                                 "metric": m, "point": pm[m], "ci_low": lo, "ci_high": hi,
                                 "boot_se": float(np.nanstd(b["levels"][n][m], ddof=1))})
                if n != SPY:
                    dlo, dhi = ci95(b["diffs"][n][m])
                    d = b["diffs"][n][m]
                    diff_rows.append({"scenario": "base", "window": w, "kind": "monthly", "block": 6,
                                      "candidate": n, "metric": m, "point": pm[m] - metric_point(arr[SPY], 12)[m],
                                      "ci_low": dlo, "ci_high": dhi, "excl_zero": excludes_zero(dlo, dhi),
                                      "p_diff_gt0": float(np.mean(d > 0)),
                                      "p_maxdd_shallower_10pt": float(np.mean(d >= 0.10)) if m == "maxdd" else np.nan})

    lvl = pd.DataFrame(lvl_rows)
    dif = pd.DataFrame(diff_rows)
    ver = pd.DataFrame(ver_rows)
    lvl.to_csv(OUT / "level_cis.csv", index=False, float_format="%.6f")
    dif.to_csv(OUT / "paired_diff_cis.csv", index=False, float_format="%.6f")
    ver.to_csv(OUT / "verdicts.csv", index=False, float_format="%.6f")

    # ------------------------------------------------ sub-periods (base, point estimates)
    sub_rows = []
    for sn, (s0, s1) in SUBPERIODS.items():
        ser = {n: nets["base"][n].loc[pd.Timestamp(s0): pd.Timestamp(s1)] for n in names}
        check_cutoff(ser[SPY].index)
        ps = {n: metric_point(ser[n].to_numpy(), 252) for n in names}
        for n in names:
            sub_rows.append({"subperiod": sn, "candidate": n, "cagr": ps[n]["cagr"], "sharpe": ps[n]["sharpe"],
                             "maxdd": ps[n]["maxdd"], "calmar": ps[n]["calmar"],
                             "maxdd_shallower_than_spy": (n != SPY) and ps[n]["maxdd"] > ps[SPY]["maxdd"],
                             "cagr_higher_than_spy": (n != SPY) and ps[n]["cagr"] > ps[SPY]["cagr"]})
    sub = pd.DataFrame(sub_rows)
    sub.to_csv(OUT / "subperiods.csv", index=False, float_format="%.6f")

    # ------------------------------------------------ calendar years (base)
    cy = pd.DataFrame({n: nets["base"][n].groupby(nets["base"][n].index.year).apply(
        lambda s: float(np.prod(1 + s.to_numpy()) - 1)) for n in names})
    dd = pd.DataFrame({n: in_year_maxdd(nets["base"][n]) for n in names})
    cal = []
    for y in cy.index:
        row = {"year": int(y), "partial": bool(y in (1993, 2026))}
        for n in names:
            row[f"ret_{n}"] = cy.loc[y, n]
            row[f"mdd_{n}"] = dd.loc[y, n]
        cal.append(row)
    cal = pd.DataFrame(cal)
    cal.to_csv(OUT / "calendar_years.csv", index=False, float_format="%.6f")
    full_years = cal[~cal.partial]
    share_rows = []
    for n in names[1:]:
        share_rows.append({"candidate": n, "years": len(full_years),
                           "share_higher_return": float((full_years[f"ret_{n}"] > full_years[f"ret_{SPY}"]).mean()),
                           "share_shallower_inyear_mdd": float((full_years[f"mdd_{n}"] > full_years[f"mdd_{SPY}"]).mean())})
    shares = pd.DataFrame(share_rows)
    shares.to_csv(OUT / "calendar_year_shares.csv", index=False, float_format="%.4f")

    # ------------------------------------------------ data checks
    checks = {
        "max_date_used": str(CUTOFF.date()),
        "series_max_date": {n: str(nets["base"][n].index.max().date()) for n in names},
        "series_min_date": {n: str(nets["base"][n].index.min().date()) for n in names},
        "n_daily_full": int(len(window_slice(nets["base"][SPY], "full"))),
        "n_daily_holdout": int(len(window_slice(nets["base"][SPY], "holdout"))),
        "n_draws": N_DRAWS, "seed": SEED, "blocks_daily": BLOCKS, "block_monthly": MONTHLY_BLOCK,
        "post_cutoff_rows": 0,
    }
    (OUT / "data_checks.json").write_text(json.dumps(checks, indent=2))
    say(json.dumps(checks, indent=1))
    (OUT / "run_log.txt").write_text("\n".join(log) + "\n")
    say(f"wrote {OUT}")


if __name__ == "__main__":
    main()
