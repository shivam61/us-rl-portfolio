"""Holdout acceptance check for a 2-dim (equity-only) PPO checkpoint.

Read-only with respect to the repo: rolls PortfolioEnvV2 over the holdout window with the
deterministic policy (same loaders, costs and metric helpers as run_rl_backtest_v2.py), and writes
per-rebalance rows plus a summary JSON to --out-dir. Also reads the training log for the
validation-Sharpe spread across episodes.

Usage
-----
.venv/bin/python scripts/eval_two_sleeve_holdout.py \
    --model-path data/scratch_rl/two_sleeve_v2/models/rl_e_ppo_best.zip \
    --train-log data/scratch_rl/two_sleeve_v2/reports/phase_e5_training_log.csv \
    --out-dir data/scratch_rl/two_sleeve_v2/holdout
"""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
from stable_baselines3 import PPO

import run_rl_backtest_v2 as bt

NON_TRADABLE = {"SPY", "TLT", "GLD", "UUP"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/base.yaml")
    ap.add_argument("--universe", default="config/universes/sp500.yaml")
    ap.add_argument("--model-path", required=True)
    ap.add_argument("--train-log", default=None)
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()

    repo = bt.REPO_ROOT
    model_path = Path(args.model_path)
    model_path = model_path if model_path.is_absolute() else repo / model_path
    out_dir = Path(args.out_dir)
    out_dir = out_dir if out_dir.is_absolute() else repo / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    model = PPO.load(str(model_path))
    action_dim = int(model.action_space.shape[0])
    bt._env_mod.DEFAULT_ACTION_DIM = action_dim

    inputs = bt.load_inputs(args.config, args.universe, bt.TREND_ASSETS)
    validation_end = bt.recommended_end_for_universe(inputs["universe_config"].name, inputs["prices"].index.max())
    beta_frame = bt.rolling_beta_matrix(inputs["prices"], inputs["universe_config"].benchmark)
    stress_series = bt.build_stress_series(inputs)
    b5_weights_df, _diag, ctrl = bt.build_promoted_weights(inputs, validation_end, beta_frame, stress_series)
    sector = pd.read_parquet(repo / "data" / "features" / "sector_features.parquet")

    env = bt.PortfolioEnvV2(
        inputs, b5_weights_df, start_date=bt.HOLDOUT_START, end_date=bt.HOLDOUT_END,
        rebalance_dates=ctrl, cost_bps=0.0, sector_features_df=sector,
    )
    obs, _ = env.reset()
    rows, done = [], False
    step_turnover = {}
    while not done:
        action, _ = model.predict(obs, deterministic=True)
        obs, _r, terminated, truncated, info = env.step(action)
        done = terminated or truncated
        w = env._current_weights
        non = sorted(t for t in w.index if t in NON_TRADABLE and abs(float(w[t])) > 1e-12)
        rows.append({
            "date": info["date"],
            "equity_frac": info["equity_frac"],
            "cash_frac": info["cash_frac"],
            "stock_sum": float(w.abs().sum()),
            "n_stocks": int((w.abs() > 1e-12).sum()),
            "non_tradable_held": ";".join(non),
            "turnover": info["turnover"],
        })
        cur = pd.Timestamp(info["date"])
        idx = env.prices.index
        first = idx.searchsorted(cur, side="right")
        if first < len(idx):
            step_turnover[idx[first]] = info["turnover"]
    reb = pd.DataFrame(rows)
    reb["gap"] = (reb["stock_sum"] - reb["equity_frac"]).abs()
    reb.to_csv(out_dir / "holdout_rebalances.csv", index=False)

    # Same daily-return convention as run_rl_backtest_v2._run_env_policy_v2.
    nav = env._nav_series
    raw_ret = nav.pct_change().dropna()
    daily_to = pd.Series(0.0, index=raw_ret.index)
    for d, to in step_turnover.items():
        if d in daily_to.index:
            daily_to[d] = to
    m = bt._cost_adjusted_metrics(raw_ret, daily_to, bt.B1_COST_BPS, bt.HOLDOUT_START, bt.HOLDOUT_END)
    cs = bt._cost_sensitivity(raw_ret, daily_to)
    sharpe50 = float(cs.loc[cs["cost_bps"] == 50.0, "sharpe"].iloc[0]) if (cs["cost_bps"] == 50.0).any() else np.nan
    years = (pd.Timestamp(bt.HOLDOUT_END) - pd.Timestamp(bt.HOLDOUT_START)).days / 365.25
    max_date = max(pd.Timestamp(d) for d in reb["date"])
    assert max_date <= pd.Timestamp(bt.HOLDOUT_END), f"result date {max_date.date()} after holdout end"

    summary = {
        "model_path": str(model_path),
        "action_dim": action_dim,
        "n_rebalances": int(len(reb)),
        "first_date": str(reb["date"].iloc[0]), "last_date": str(reb["date"].iloc[-1]),
        "cagr": float(m["cagr"]), "sharpe": float(m["sharpe"]), "max_dd": float(m["max_dd"]),
        "calmar": float(m["cagr"] / abs(m["max_dd"])) if m["max_dd"] else np.nan,
        "sharpe_50bps": sharpe50,
        "avg_equity_frac": float(reb["equity_frac"].mean()),
        "std_equity_frac": float(reb["equity_frac"].std(ddof=1)),
        "min_equity_frac": float(reb["equity_frac"].min()),
        "max_equity_frac": float(reb["equity_frac"].max()),
        "annual_turnover": float(reb["turnover"].sum() / years),
        "max_stock_vs_equity_gap": float(reb["gap"].max()),
        "any_non_tradable_held": bool((reb["non_tradable_held"] != "").any()),
    }
    if args.train_log:
        log_path = Path(args.train_log)
        log_path = log_path if log_path.is_absolute() else repo / log_path
        lg = pd.read_csv(log_path)
        v = lg["val_sharpe"].astype(float)
        summary["train_val_sharpe"] = {
            "n": int(len(v)), "min": float(v.min()), "max": float(v.max()),
            "std": float(v.std(ddof=1)), "n_distinct_4dp": int(v.round(4).nunique()),
        }
    (out_dir / "holdout_summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
