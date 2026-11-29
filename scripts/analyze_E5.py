"""E5 analysis: survivorship split. Pre-registered in docs/phases/research_budget.md (section 3, E5).

Inputs : runs_E5/series/{experiment,control}.csv (from scripts/run_E5_series.py), SPY and ^IRX from
         runs_E5/spycash_inputs/ (copied from runs_spycash), reference numbers from result.json (read-only).
Outputs: runs_E5/results/*.csv and a printed summary.

Stationary block bootstrap (Politis-Romano, expected block 63, 5000 draws, seed 20261129), applied to the
same resampled dates for every series in a comparison. Newey-West t (Bartlett, lag 5) for alpha.
"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path.cwd()
END = pd.Timestamp("2026-04-24")
B = 5000
BLOCK = 63
SEED = 20261129
LAG = 5
TD = 252
WINDOWS = {"holdout": ("2019-01-01", "2026-04-24"), "2008-2018": ("2008-01-01", "2018-12-31")}
REF = {
    "experiment": "/Users/shivamgupta/github/us-rl-portfolio/.claude/worktrees/agent-a88e253b6b67161cf/runs_trackA/out/experiment/result.json",
    "control": "/Users/shivamgupta/github/us-rl-portfolio/.claude/worktrees/agent-a88e253b6b67161cf/runs_trackA/out/control/result.json",
}


def load_series(label: str) -> pd.DataFrame:
    df = pd.read_csv(ROOT / "runs_E5" / "series" / f"{label}.csv", index_col="date", parse_dates=True)
    assert df.index.max() <= END, "date after 2026-04-24"
    return df


def load_rf() -> pd.Series:
    irx = pd.read_parquet(ROOT / "runs_E5" / "spycash_inputs" / "irx_yf.parquet")["Close"]
    irx.index = pd.to_datetime(irx.index)
    return irx / 100.0 / TD  # daily yield of the T-bill as known at the previous close


def sb_index(n: int, B: int, block: float, rng: np.random.Generator) -> np.ndarray:
    """Stationary bootstrap index matrix (B, n): wrap-around blocks with geometric lengths."""
    restart = rng.random((B, n)) < (1.0 / block)
    restart[:, 0] = True
    new = rng.integers(0, n, size=(B, n))
    t = np.broadcast_to(np.arange(n), (B, n))
    r = np.maximum.accumulate(np.where(restart, t, 0), axis=1)
    starts = np.take_along_axis(new, r, axis=1)
    return (starts + (t - r)) % n


def metrics(R: np.ndarray, rf: np.ndarray) -> dict:
    """R: (B, n) or (n,) daily returns; rf: same shape or (n,) daily cash return.
    Sharpe in the tracker convention: (CAGR - cash CAGR) / annualised vol (cash 0% gives CAGR / vol)."""
    R = np.atleast_2d(R)
    rf2 = np.broadcast_to(np.atleast_2d(rf), R.shape)
    n = R.shape[1]
    nav = np.cumprod(1 + R, axis=1)
    nav = np.concatenate([np.ones((R.shape[0], 1)), nav], axis=1)
    cagr = nav[:, -1] ** (TD / n) - 1
    rf_cagr = np.prod(1 + rf2, axis=1) ** (TD / n) - 1
    mdd = (nav / np.maximum.accumulate(nav, axis=1) - 1).min(axis=1)
    vol = R.std(axis=1, ddof=1) * np.sqrt(TD)
    sh = (cagr - rf_cagr) / vol
    cal = cagr / np.abs(mdd)
    return {"cagr": cagr, "sharpe": sh, "calmar": cal, "maxdd": mdd, "vol": vol}


def ols_alpha_beta(y: np.ndarray, x: np.ndarray):
    xm, ym = x.mean(axis=-1, keepdims=True), y.mean(axis=-1, keepdims=True)
    b = ((x - xm) * (y - ym)).sum(axis=-1) / ((x - xm) ** 2).sum(axis=-1)
    a = ym[..., 0] - b * xm[..., 0]
    return a, b


def newey_west_alpha(y: np.ndarray, x: np.ndarray, lag: int = LAG):
    X = np.column_stack([np.ones_like(x), x])
    beta = np.linalg.lstsq(X, y, rcond=None)[0]
    e = y - X @ beta
    XtX_inv = np.linalg.inv(X.T @ X)
    U = X * e[:, None]
    S = U.T @ U
    for l in range(1, lag + 1):
        w = 1 - l / (lag + 1)
        G = U[l:].T @ U[:-l]
        S += w * (G + G.T)
    V = XtX_inv @ S @ XtX_inv
    return beta, np.sqrt(V[0, 0]), np.sqrt(V[1, 1]), e


def regression_row(name: str, y: np.ndarray, x: np.ndarray, rng_seed: int) -> dict:
    a, b = ols_alpha_beta(y, x)
    beta_v, se_a, se_b, e = newey_west_alpha(y, x)
    r2 = 1 - (e ** 2).sum() / ((y - y.mean()) ** 2).sum()
    rng = np.random.default_rng(rng_seed)
    idx = sb_index(len(y), B, BLOCK, rng)
    ab = np.empty(B)
    bb = np.empty(B)
    for s in range(0, B, 500):
        ii = idx[s:s + 500]
        ab[s:s + 500], bb[s:s + 500] = ols_alpha_beta(y[ii], x[ii])
    ci = np.percentile(ab * TD, [2.5, 97.5])
    ir_boot = None
    return {
        "series": name, "n": len(y),
        "alpha_ann_pct": 100 * a * TD, "alpha_t_NW": a / se_a,
        "alpha_boot_CI_lo": ci[0] * 100, "alpha_boot_CI_hi": ci[1] * 100,
        "beta": b, "beta_NW_t": b / se_b, "beta_boot_CI_lo": np.percentile(bb, 2.5), "beta_boot_CI_hi": np.percentile(bb, 97.5),
        "R2": r2, "resid_mean_x1e6": e.mean() * 1e6,
        "ir_boot_lo": None, "ir_boot_hi": None,
    }


def ir_beta_scaled(yraw, xraw, yex, xex, seed):
    """IR of picks over beta-scaled SPY: mean and std of (raw picks - b * raw SPY), b = excess-return OLS beta."""
    a, b = ols_alpha_beta(yex, xex)
    act = yraw - b * xraw
    point = act.mean() / act.std(ddof=1) * np.sqrt(TD)
    rng = np.random.default_rng(seed)
    idx = sb_index(len(yex), B, BLOCK, rng)
    out = np.empty(B)
    for s0 in range(0, B, 500):
        ii = idx[s0:s0 + 500]
        _, bb = ols_alpha_beta(yex[ii], xex[ii])
        A = yraw[ii] - bb[:, None] * xraw[ii]
        out[s0:s0 + 500] = A.mean(axis=1) / A.std(axis=1, ddof=1) * np.sqrt(TD)
    return point, np.percentile(out, [2.5, 97.5])


def q1_full(book_r: np.ndarray, spy_r: np.ndarray, rf: np.ndarray, mode: str, avg_beta: float, start: int):
    """Scaled SPY over the full series (so rolling betas use history before each window, no lookahead).
    Exposure e_t = avg_beta (const; entry cost charged at window start) or e_t = max(0, rolling 63d OLS beta
    of the book on SPY through t-1), with fallback avg_beta while fewer than 63 days (dyn).
    Return_t = e_t * SPY_t + (1 - e_t) * cash_t - 10 bps * |change in e_t|."""
    n = len(spy_r)
    if mode == "const":
        e = np.full(n, avg_beta)
        turn = np.zeros(n)
        turn[start] = avg_beta
    else:
        cov = pd.Series(book_r).rolling(BLOCK).cov(pd.Series(spy_r))
        var = pd.Series(spy_r).rolling(BLOCK).var()
        b_t = (cov / var).replace([np.inf, -np.inf], np.nan).to_numpy()
        e_lag = np.concatenate([[np.nan], b_t[:-1]])
        e = np.where(np.isnan(e_lag), avg_beta, np.maximum(np.nan_to_num(e_lag), 0.0))
        turn = np.abs(np.diff(np.concatenate([[0.0], e])))
    r = e * spy_r + (1 - e) * rf - turn * 10 / 10000
    return r, e


def paired_block(sr, br, rf, seed):
    rng = np.random.default_rng(seed)
    idx = sb_index(len(sr), B, BLOCK, rng)
    keys = ["sharpe", "calmar", "cagr", "maxdd"]
    diffs = {k: np.empty(B) for k in keys}
    for s in range(0, B, 500):
        ii = idx[s:s + 500]
        ms = metrics(sr[ii], rf[ii])
        mb = metrics(br[ii], rf[ii])
        for k in keys:
            diffs[k][s:s + 500] = ms[k] - mb[k]
    return diffs


def main() -> None:
    rf_irx = load_rf()
    rf_prev = rf_irx.sort_index().shift(1)
    rows = []
    q1_rows = []
    for label in ["experiment", "control"]:
        ref = json.loads(Path(REF[label]).read_text())
        df = load_series(label)
        for view in ["cash0", "tbill"]:
            for wname, (ws, we) in WINDOWS.items():
                d = df.loc[ws:we].dropna()
                if view == "cash0":
                    rf = np.zeros(len(d))
                else:
                    rf = rf_prev.reindex(d.index, method="ffill").fillna(0).to_numpy()
                spy_r, book_r, pk_r = d["spy"].to_numpy(), d["book"].to_numpy(), d["picks"].to_numpy()
                seed = SEED
                for nm, y in [("picks", pk_r), ("book", book_r)]:
                    row = regression_row(nm, y - rf, spy_r - rf, seed)
                    ir_pt, ci_ir = ir_beta_scaled(y, spy_r, y - rf, spy_r - rf, seed)
                    row.update({"universe": label, "view": view, "window": wname,
                                "ir_vs_beta_scaled_spy": ir_pt, "ir_boot_lo": ci_ir[0], "ir_boot_hi": ci_ir[1]})
                    rows.append(row)
                # reference numbers (tracker convention) for reproduction
                ref_book = ref["b5b4"]["10"][wname]["cagr"] if wname in ref["b5b4"]["10"] else None
                ref_picks = ref["drift"]["picks"]["10"][wname]["cagr"]
                avg_beta = ref["b5b4"]["10"][wname]["avg_beta"]
                # SPY-on-SPY check
                sp = regression_row("spy_on_spy", spy_r - rf, spy_r - rf, seed)
                rows.append({**sp, "universe": label, "view": view, "window": wname, "ir_vs_beta_scaled_spy": np.nan,
                             "ir_boot_lo": np.nan, "ir_boot_hi": np.nan})
                rows[-1]["_ref_book_cagr"] = ref_book
                rows[-1]["_ref_picks_cagr"] = ref_picks
                rows[-1]["_my_picks_cagr"] = float(metrics(pk_r, rf)["cagr"][0])
                rows[-1]["_my_book_cagr"] = float(metrics(book_r, rf)["cagr"][0])
                # Q1 scaled SPY
                mask = np.asarray((df.index >= pd.Timestamp(ws)) & (df.index <= pd.Timestamp(we)))
                start = int(np.argmax(mask))
                rf_full = np.zeros(len(df)) if view == "cash0" else rf_prev.reindex(df.index, method="ffill").fillna(0).to_numpy()
                for mode in ["const", "dyn"]:
                    r_full, e_full = q1_full(df["book"].to_numpy(), df["spy"].to_numpy(), rf_full, mode, avg_beta, start)
                    sr, e = r_full[mask], e_full[mask]
                    assert len(sr) == len(d) and (df.index[mask] == d.index).all()
                    diffs = paired_block(sr, book_r, rf, SEED + 1)
                    rec = {"universe": label, "view": view, "window": wname, "scaling": mode,
                           "avg_beta_ref": avg_beta, "mean_e": float(np.mean(e)),
                           "neg_beta_days": int(np.sum(np.nan_to_num(e) < 0)) if mode == "dyn" else 0}
                    for k in ["cagr", "sharpe", "calmar", "maxdd"]:
                        rec[f"scaled_{k}"] = float(metrics(sr, rf)[k][0])
                        rec[f"book_{k}"] = float(metrics(book_r, rf)[k][0])
                        ci = np.percentile(diffs[k], [2.5, 97.5])
                        rec[f"diff_{k}"] = rec[f"scaled_{k}"] - rec[f"book_{k}"]
                        rec[f"diff_{k}_CI_lo"] = ci[0]
                        rec[f"diff_{k}_CI_hi"] = ci[1]
                    q1_rows.append(rec)

    reg = pd.DataFrame(rows)
    q1 = pd.DataFrame(q1_rows)
    out = ROOT / "runs_E5" / "results"
    out.mkdir(parents=True, exist_ok=True)
    reg.to_csv(out / "regression.csv", index=False, float_format="%.6g")
    q1.to_csv(out / "q1_paired.csv", index=False, float_format="%.6g")
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 40)
    cols = ["universe", "view", "window", "series", "alpha_ann_pct", "alpha_t_NW", "alpha_boot_CI_lo", "alpha_boot_CI_hi",
            "beta", "R2", "ir_vs_beta_scaled_spy", "ir_boot_lo", "ir_boot_hi", "resid_mean_x1e6"]
    print(reg[cols].round(4).to_string(index=False))
    print()
    print(q1.round(4).to_string(index=False))


if __name__ == "__main__":
    main()
