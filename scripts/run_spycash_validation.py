"""Primary validation runner for the SPY + cash plan (docs/phases/spy_cash_validation_plan.md sections 3-6).

Reads runs_spycash/data (yfinance SPY and ^IRX, from scripts/download_spycash_data.py) and the repo cache
(read-only) for the overlap check. Writes CSVs and a log under runs_spycash/. Never writes into data/.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.eval.bootstrap import align_monthly, paired_difference_bootstrap  # noqa: E402
from src.eval.spycash import (  # noqa: E402
    BOOK,
    CUTOFF,
    SUBPERIODS,
    WINDOWS,
    assert_pre_cutoff,
    clean_price_frame,
    metrics,
    monthly_series,
    run_candidate,
    window_slice,
)

OUT = ROOT / "runs_spycash"
DATA = OUT / "data"
CACHE_SPY = Path("/Users/shivamgupta/github/us-rl-portfolio/data/raw/SPY.parquet")
E_GRID = [0.4, 0.5, 0.56, 0.6, 0.7, 0.8]
N_BOOT = 5000
BLOCK = 6.0
SEED = 0

CANDS = [("V0 SPY B&H", "V0", {})]
CANDS += [(f"V1 e={e:.2f}", "V1", {"e": e}) for e in E_GRID]
CANDS += [("V2 vol63 t10", "V2", {"vol_window": 63, "target_vol": 0.10})]
CANDS += [("V3 MA200 off0.25", "V3", {"ma_window": 200, "off": 0.25})]

SCEN = {
    "base": dict(cash="zero", cost_bps=10.0, delay=1),
    "tbill": dict(cash="tbill", cost_bps=10.0, delay=1),
    "cost25": dict(cash="zero", cost_bps=25.0, delay=1),
    "cost50": dict(cash="zero", cost_bps=50.0, delay=1),
    "delay0": dict(cash="zero", cost_bps=10.0, delay=0),
    "delay2": dict(cash="zero", cost_bps=10.0, delay=2),
}


def load_inputs() -> tuple[pd.Series, pd.Series, pd.Series, dict]:
    spy_df = pd.read_parquet(DATA / "spy_yf_full.parquet")
    prices = clean_price_frame(spy_df, "adj_close")
    irx_df = pd.read_parquet(DATA / "irx_yf.parquet")
    irx = clean_price_frame(irx_df, "close")
    cache_df = pd.read_parquet(CACHE_SPY)
    cache_df = cache_df[cache_df.index <= CUTOFF]
    cache = clean_price_frame(cache_df, "adj_close")
    assert_pre_cutoff(prices.index)
    assert_pre_cutoff(irx.index)

    # overlap check against the repo cache (adj_close levels and daily returns)
    yf_c = prices.reindex(cache.index).dropna()
    cache_c = cache.reindex(yf_c.index)
    rcache = cache_c.pct_change().dropna()
    ryf = yf_c.pct_change().dropna()
    common = rcache.index.intersection(ryf.index)
    diff = (ryf[common] - rcache[common]).abs()
    lvl = (yf_c / cache_c - 1.0).abs()
    checks = {
        "yfinance_first_date": str(prices.index.min().date()),
        "yfinance_last_date": str(prices.index.max().date()),
        "yfinance_rows": int(len(prices)),
        "cache_overlap_days": int(len(yf_c)),
        "overlap_max_abs_level_rel_diff": float(lvl.max()),
        "overlap_max_abs_return_diff": float(diff.max()),
        "overlap_max_rel_return_diff_nearzero_caveat": float((diff / rcache[common].abs()).max()),
        "overlap_days_return_diff_gt_1e-6": int((diff > 1e-6).sum()),
        "overlap_days_return_diff_gt_1e-8": int((diff > 1e-8).sum()),
        "strict_1e-6_check_passed": bool(diff.max() < 1e-6),
        "irx_first_date": str(irx.index.min().date()),
        "irx_last_date": str(irx.index.max().date()),
        "irx_mean_yield_pct": float(irx.mean()),
        "max_date_used": str(CUTOFF.date()),
    }
    return prices, irx, cache, checks


def cash_series(irx: pd.Series, kind: str) -> pd.Series | None:
    return None if kind == "zero" else irx


def run_scenarios(prices: pd.Series, irx: pd.Series) -> dict:
    """nets[scenario][candidate] -> daily net return series."""
    nets: dict = {}
    for sname, sc in SCEN.items():
        nets[sname] = {}
        for cname, kind, params in CANDS:
            out = run_candidate(prices, kind, cash_yield=cash_series(irx, sc["cash"]),
                                cost_bps=sc["cost_bps"], delay=sc["delay"], **params)
            assert_pre_cutoff(out["net"].index)
            assert (out["expo"].between(-1e-12, 1 + 1e-12)).all()
            nets[sname][cname] = out
    return nets


def window_metrics(out: dict, irx: pd.Series, cash_kind: str, window: str) -> dict:
    net = window_slice(out["net"], window)
    expo = window_slice(out["expo"], window)
    turn = window_slice(out["turn"], window)
    cash = None
    if cash_kind == "tbill":
        cash = window_slice(irx.reindex(out["net"].index).ffill() / 100.0 / 252.0, window)
    else:
        cash = window_slice(pd.Series(0.0, index=out["net"].index), window)
    return metrics(net, cash, expo, turn)


def boot(a: pd.Series, b: pd.Series, window: str, metric: str) -> dict:
    ma = monthly_series(window_slice(a, window))
    mb = monthly_series(window_slice(b, window))
    x, y = align_monthly(ma, mb)
    return paired_difference_bootstrap(x, y, metric, n_boot=N_BOOT, mean_block=BLOCK, seed=SEED)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    prices, irx, cache, checks = load_inputs()
    log: list[str] = []

    def say(s: str = "") -> None:
        print(s)
        log.append(s)

    # ------------------------------------------------------------ SPY reproduction checks
    spy_net = run_candidate(prices, "V0", cost_bps=0.0)["net"]
    spy_cost = run_candidate(prices, "V0")["net"]
    cache_net = run_candidate(cache, "V0", cost_bps=0.0)["net"]
    rep = {}
    for label, series in [("SPY yf cost0", spy_net), ("SPY yf 10bps", spy_cost), ("SPY cache cost0", cache_net)]:
        m = metrics(window_slice(series, "holdout"), None, None, None)
        rep[label] = {"cagr": m["cagr"], "sharpe": m["sharpe"], "maxdd": m["maxdd"]}
    checks["spy_holdout_repro"] = rep
    say(f"SPY holdout reproduction (tracker 34: 17.2% / 0.88 / -33.7%): {json.dumps(rep, indent=1)}")
    e56 = run_candidate(prices, "V1", e=0.56)["net"]
    m56 = metrics(window_slice(e56, "holdout"), None, None, None)
    say(f"V1 e=0.56 holdout, 10bps, cash 0 (tracker 35: 9.8% / 0.90 / -19.9%): cagr {m56['cagr']:.4f} sharpe {m56['sharpe']:.3f} maxdd {m56['maxdd']:.4f}")
    checks["v1_e056_holdout"] = {"cagr": m56["cagr"], "sharpe": m56["sharpe"], "maxdd": m56["maxdd"]}

    # ------------------------------------------------------------ scenario runs
    nets = run_scenarios(prices, irx)

    # ------------------------------------------------------------ metric tables
    rows, cal_rows, sub_rows = [], [], []
    for sname, sc in SCEN.items():
        for cname, _, _ in CANDS:
            out = nets[sname][cname]
            for w in WINDOWS:
                m = window_metrics(out, irx, sc["cash"], w)
                rows.append({"scenario": sname, "candidate": cname, "window": w, **m})
            for w in SUBPERIODS:
                m = window_metrics(out, irx, sc["cash"], w)
                sub_rows.append({"scenario": sname, "candidate": cname, "subperiod": w, **m})
            if sname == "base":
                net = out["net"]
                cy = (1.0 + net).groupby(net.index.year).prod() - 1.0
                for y, v in cy.items():
                    cal_rows.append({"candidate": cname, "year": int(y), "return": float(v),
                                     "partial": bool(y == 2026)})
    res = pd.DataFrame(rows)
    subs = pd.DataFrame(sub_rows)
    cal = pd.DataFrame(cal_rows)

    # book reference rows (quoted numbers only, no series)
    book_rows = []
    for w, b in BOOK.items():
        book_rows.append({"candidate": "BOOK B.5+B.4 (quoted)", "window": w, "cagr": b["cagr"],
                          "vol": np.nan, "sharpe": b["sharpe"], "sortino": np.nan, "calmar": b["calmar"],
                          "maxdd": b["maxdd"], "turnover": np.nan, "avg_exposure": np.nan})
    base = res[res.scenario == "base"]
    prim = base[["candidate", "window", "cagr", "vol", "sharpe", "sortino", "calmar", "maxdd",
                 "turnover", "avg_exposure"]]
    prim = pd.concat([prim, pd.DataFrame(book_rows)], ignore_index=True)
    prim.to_csv(OUT / "primary_tables.csv", index=False, float_format="%.6f")
    res.to_csv(OUT / "all_scenarios_metrics.csv", index=False, float_format="%.6f")
    cal.to_csv(OUT / "calendar_years.csv", index=False, float_format="%.6f")
    subs.to_csv(OUT / "subperiods.csv", index=False, float_format="%.6f")

    # ------------------------------------------------------------ bootstrap vs SPY
    boot_rows = []
    spy_name = "V0 SPY B&H"
    stress_for_gate2 = ["base", "cost25", "delay2"]
    for sname in ["base", "cost25", "delay2"]:  # scenarios needed for gate 1/2/5 and gate 4 stress
        wins = ["full", "holdout", "2008-2018"] if sname == "base" else ["holdout", "2008-2018"]
        for cname, _, _ in CANDS[1:]:
            for w in wins:
                metrics_list = ["cagr", "sharpe", "calmar"] if sname == "base" else ["sharpe"]
                for mt in metrics_list:
                    b = boot(nets[sname][cname]["net"], nets[sname][spy_name]["net"], w, mt)
                    boot_rows.append({"scenario": sname, "candidate": cname, "window": w, "vs": "SPY",
                                      "metric": mt, "diff": b["point"], "se": b["se"],
                                      "ci_low": b["ci_low"], "ci_high": b["ci_high"], "n_months": b["n_months"]})
    boots = pd.DataFrame(boot_rows)
    boots.to_csv(OUT / "bootstrap_vs_spy.csv", index=False, float_format="%.6f")

    # ------------------------------------------------------------ gates
    def gate_block(sname: str) -> pd.DataFrame:
        out_rows = []
        sp = res[(res.scenario == sname) & (res.candidate == spy_name)].set_index("window")
        sp_sub = subs[(subs.scenario == sname) & (subs.candidate == spy_name)].set_index("subperiod")
        for cname, _, _ in CANDS[1:]:
            c = res[(res.scenario == sname) & (res.candidate == cname)].set_index("window")
            cs = subs[(subs.scenario == sname) & (subs.candidate == cname)].set_index("subperiod")
            g1 = bool(c.loc["full", "maxdd"] - sp.loc["full", "maxdd"] >= 0.10 and
                      c.loc["holdout", "maxdd"] - sp.loc["holdout", "maxdd"] >= 0.10)
            # gate 2: Sharpe (CAGR/vol, repo convention) >= book on holdout and 2008-2018, and
            # Sharpe >= SPY's within one bootstrap SE (monthly paired bootstrap) on the same windows
            g2_parts = {}
            for w, book_key in [("holdout", "holdout"), ("2008-2018", "2008-2018")]:
                bsel = boots[(boots.scenario == sname) & (boots.candidate == cname) & (boots.window == w) &
                             (boots.metric == "sharpe")]
                se = float(bsel.se.iloc[0]) if len(bsel) else float("nan")
                diff_m = float(bsel["diff"].iloc[0]) if len(bsel) else float("nan")
                g2_parts[w] = {
                    "sharpe_repo": float(c.loc[w, "sharpe"]),
                    "book": BOOK[book_key]["sharpe"],
                    "vs_book_ok": bool(c.loc[w, "sharpe"] >= BOOK[book_key]["sharpe"]),
                    "vs_spy_diff_monthly": diff_m,
                    "se": se,
                    "vs_spy_ok": bool(diff_m >= -se),
                }
            g2 = all(v["vs_book_ok"] and v["vs_spy_ok"] for v in g2_parts.values())
            n_shallow = int(sum(cs.loc[p, "maxdd"] > sp_sub.loc[p, "maxdd"] for p in SUBPERIODS))
            g5 = bool(n_shallow >= 3)
            out_rows.append({
                "scenario": sname, "candidate": cname,
                "g1_maxdd_10pt_full": bool(c.loc["full", "maxdd"] - sp.loc["full", "maxdd"] >= 0.10),
                "g1_maxdd_10pt_holdout": bool(c.loc["holdout", "maxdd"] - sp.loc["holdout", "maxdd"] >= 0.10),
                "g1": g1,
                "g2": g2,
                "g2_holdout_sharpe_repo": g2_parts["holdout"]["sharpe_repo"],
                "g2_holdout_vs_spy_diff_monthly": g2_parts["holdout"]["vs_spy_diff_monthly"],
                "g2_holdout_se": g2_parts["holdout"]["se"],
                "g2_2008_2018_sharpe_repo": g2_parts["2008-2018"]["sharpe_repo"],
                "g2_2008_2018_vs_spy_diff_monthly": g2_parts["2008-2018"]["vs_spy_diff_monthly"],
                "g2_2008_2018_se": g2_parts["2008-2018"]["se"],
                "g5_subperiods_shallower": n_shallow,
                "g5": g5,
                "cagr_gap_full": float(c.loc["full", "cagr"] - sp.loc["full", "cagr"]),
                "cagr_gap_holdout": float(c.loc["holdout", "cagr"] - sp.loc["holdout", "cagr"]),
            })
        return pd.DataFrame(out_rows)

    gates_base = gate_block("base")
    gates_stress = {s: gate_block(s) for s in ["cost25", "delay2"]}
    gate_table = gates_base[["candidate", "g1", "g1_maxdd_10pt_full", "g1_maxdd_10pt_holdout", "g2",
                             "g2_holdout_sharpe_repo", "g2_2008_2018_sharpe_repo", "g5_subperiods_shallower",
                             "g5", "cagr_gap_full", "cagr_gap_holdout"]].copy()
    gate_table["g4_cost25_same_gates_1_2_5"] = False
    gate_table["g4_delay2_same_gates_1_2_5"] = False
    gate_table["g4_stress_passes_1_2_5"] = False
    for i, row in gate_table.iterrows():
        cn = row.candidate
        base_outcome = (row.g1, row.g2, row.g5)
        for sname in ["cost25", "delay2"]:
            g = gates_stress[sname].set_index("candidate").loc[cn]
            outcome = (bool(g.g1), bool(g.g2), bool(g.g5))
            gate_table.loc[i, f"g4_{sname}_same_gates_1_2_5"] = outcome == base_outcome
        gcost = gates_stress["cost25"].set_index("candidate").loc[cn]
        gdel = gates_stress["delay2"].set_index("candidate").loc[cn]
        gate_table.loc[i, "g4_stress_passes_1_2_5"] = bool(
            gcost.g1 and gcost.g2 and gcost.g5 and gdel.g1 and gdel.g2 and gdel.g5)
    gate_table.to_csv(OUT / "gates.csv", index=False, float_format="%.4f")
    say("GATES (base: cash 0%, 10 bps, delay 1). G3 has no verdict; CAGR gaps shown.")
    say(gate_table.to_string(index=False, float_format=lambda v: f"{v:.4f}"))

    # ------------------------------------------------------------ V1 frontier, robustness surfaces
    fr = res[(res.scenario == "base") & (res.candidate.str.startswith("V1"))]
    fr_piv = fr.pivot_table(index="candidate", columns="window", values=["cagr", "maxdd", "sharpe"])
    fr_piv.to_csv(OUT / "frontier_v1.csv", float_format="%.6f")

    surf_rows = []
    for vw in [42, 63, 126]:
        for tv in [0.08, 0.10, 0.12]:
            out = run_candidate(prices, "V2", cost_bps=10.0, delay=1, vol_window=vw, target_vol=tv)
            for w in ["full", "holdout"]:
                m = window_metrics(out, irx, "zero", w)
                surf_rows.append({"family": "V2", "param_a": vw, "param_b": tv, "window": w, **m})
    for ma in [150, 200, 250]:
        for off in [0.0, 0.25, 0.5]:
            out = run_candidate(prices, "V3", cost_bps=10.0, delay=1, ma_window=ma, off=off)
            for w in ["full", "holdout"]:
                m = window_metrics(out, irx, "zero", w)
                surf_rows.append({"family": "V3", "param_a": ma, "param_b": off, "window": w, **m})
    surf = pd.DataFrame(surf_rows)
    surf.to_csv(OUT / "surfaces.csv", index=False, float_format="%.6f")

    # ------------------------------------------------------------ cash / cost / delay robustness CSV
    rob = res[res.scenario.isin(SCEN.keys()) & res.window.isin(["full", "holdout", "2008-2018", "2000-2002", "2008-2009"])]
    rob.to_csv(OUT / "robustness_tables.csv", index=False, float_format="%.6f")

    # ------------------------------------------------------------ console summary
    say("\nPRIMARY (base) full / holdout / 2008-2018 / 2000-2002 / 2008-2009 / 3y")
    keep = base[base.window.isin(["full", "holdout", "2008-2018", "2000-2002", "2008-2009", "3y"])]
    say(keep[["candidate", "window", "cagr", "vol", "sharpe", "sortino", "calmar", "maxdd", "maxdd_days",
              "turnover", "avg_exposure"]].to_string(index=False, float_format=lambda v: f"{v:.3f}"))
    say("\nBOOTSTRAP vs SPY (base)")
    say(boots[boots.scenario == "base"].to_string(index=False, float_format=lambda v: f"{v:.3f}"))
    say("\nSUB-PERIOD MaxDD (base)")
    sp_sub = subs[(subs.scenario == "base")].pivot_table(index="candidate", columns="subperiod", values="maxdd")
    say(sp_sub.to_string(float_format=lambda v: f"{v:.3f}"))

    checks_path = OUT / "data_checks.json"
    checks_path.write_text(json.dumps(checks, indent=2, default=str))
    (OUT / "run_log.txt").write_text("\n".join(log) + "\n")
    say(f"\nwrote {OUT}")


if __name__ == "__main__":
    main()
