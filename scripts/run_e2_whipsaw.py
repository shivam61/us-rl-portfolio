"""E2 whipsaw and regime check for the V3 (200-day trend) filter, V2 secondary.

Pre-registered in docs/phases/research_budget.md section 3 (E2). Candidates and conventions are the
ones in src/eval/spycash.py: signal at close t, fill at close t+1 (earns from t+2) as the headline,
delay0 reported alongside; 10 bps on traded weight; cash 0% (T-bill shown for the actual series).

Null (timing-shifted): V3's daily execution-target series after the fill delay (the exposure targets
V3 actually trades, one per month-end) is circularly shifted by a random lag L >= 252 trading days
(L uniform on [252, M-252], M = number of trading days). The shifted events are run through the same
engine (same drift and 10 bps cost on traded weight). Shifting preserves the number of switches, the
duty cycle and the turnover of the target sequence, and breaks alignment with SPY.

Outputs go to runs_E2/ (gitignored). Nothing after SPY_CUTOFF enters any result (asserted).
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
    assert_pre_cutoff,
    clean_price_frame,
    daily_cash_return,
    metrics,
    run_candidate,
    simple_returns,
    trend_exposure,
    vol_target_exposure,
)

OUT = ROOT / "runs_E2"
DATA = OUT / "data"
SEED = 20261129
N_DRAWS = 2000
MIN_LAG = 252
COST_BPS = 10.0
HOLDOUT_START = pd.Timestamp("2019-01-01")
WHIPSAW_WINDOW = 21

EPISODES = [
    ("2000-03..2002-12", "2000-03-01", "2002-12-31"),
    ("2008-01..2009-12", "2008-01-01", "2009-12-31"),
    ("2011-07..2011-12", "2011-07-01", "2011-12-31"),
    ("2015-08..2016-06", "2015-08-01", "2016-06-30"),
    ("2018-10..2019-03", "2018-10-01", "2019-03-31"),
    ("2020-02..2020-03 crash", "2020-02-01", "2020-03-31"),
    ("2020-04..2020-12 recovery", "2020-04-01", "2020-12-31"),
    ("2022", "2022-01-01", "2022-12-31"),
    ("2023", "2023-01-01", "2023-12-31"),
    ("2025-01..2026-04-24", "2025-01-01", "2026-04-24"),
]


# ---------------------------------------------------------------- engine (mirrors spycash.simulate)

def run_engine(ret: np.ndarray, cash: np.ndarray, exec_: dict[int, float], init_h: float = 0.0,
               cost_bps: float = COST_BPS) -> dict:
    """Same mechanics as spycash.simulate, but driven by execution events {day: target weight}.

    Day d uses ret[d]; an event at day d trades at the close of d (after the day-d return) and the new
    weight earns from day d+1. Trade cost = cost * |new - drifted old weight|.
    Returns arrays aligned to days 1..n-1 (net, held exposure earning that day, traded weight).
    """
    n = len(ret)
    cost = cost_bps / 1e4
    net = np.zeros(n)
    expo = np.zeros(n)
    turn = np.zeros(n)
    h = 0.0
    entry = 0.0
    if init_h:
        entry = cost * init_h
        turn[1] += init_h
        h = float(init_h)
    for d in range(1, n):
        r = ret[d]
        c = cash[d]
        gross = h * r + (1.0 - h) * c
        expo[d] = h
        h_post = h * (1.0 + r) / (1.0 + gross)
        cost_d = 0.0
        if d in exec_:
            new = float(exec_[d])
            trade = abs(new - h_post)
            cost_d = cost * trade
            turn[d] += trade
            h = new
        else:
            h = h_post
        net[d] = gross - cost_d
    net[1] -= entry
    if np.any(expo[1:] < -1e-12) or np.any(expo[1:] > 1.0 + 1e-12):
        raise ValueError("held exposure left [0, 1]")
    return {"net": net[1:], "expo": expo[1:], "turn": turn[1:]}


def exec_events(target: np.ndarray, delay: int) -> np.ndarray:
    """Event array over days 0..n-1: value executed at that day's close (NaN if none)."""
    n = len(target)
    ev = np.full(n, np.nan)
    for d in np.where(~np.isnan(target))[0]:
        if d + delay < n:
            ev[d + delay] = target[d]
    return ev


def events_to_dict(ev: np.ndarray) -> dict[int, float]:
    return {int(d): float(v) for d, v in enumerate(ev) if not np.isnan(v)}


def null_events(ev: np.ndarray, lag: int) -> np.ndarray:
    """Circularly shift the execution-event series over days 1..n-1 by `lag` trading days."""
    out = np.full(len(ev), np.nan)
    p = ev[1:]
    m = len(p)
    out[1:] = np.roll(p, lag % m)
    return out


# ---------------------------------------------------------------- fast metrics (same definitions as spycash.metrics)

def arr_metrics(x: np.ndarray) -> dict:
    n = len(x)
    total = float(np.prod(1.0 + x))
    cagr = total ** (TRADING_DAYS / n) - 1.0
    vol = float(x.std(ddof=1) * np.sqrt(TRADING_DAYS))
    nav = np.concatenate([[1.0], np.cumprod(1.0 + x)])
    mdd = float((nav / np.maximum.accumulate(nav) - 1.0).min())
    return {"cagr": cagr, "vol": vol, "sharpe": cagr / vol if vol > 0 else float("nan"), "maxdd": mdd}


def mdd_of(x: np.ndarray) -> float:
    nav = np.concatenate([[1.0], np.cumprod(1.0 + x)])
    return float((nav / np.maximum.accumulate(nav) - 1.0).min())


def assert_all_pre_cutoff(dates: pd.DatetimeIndex) -> None:
    assert_pre_cutoff(dates)


# ---------------------------------------------------------------- data

def load() -> tuple[pd.Series, pd.Series]:
    spy = clean_price_frame(pd.read_parquet(DATA / "spy_yf_full.parquet"), "adj_close")
    irx = clean_price_frame(pd.read_parquet(DATA / "irx_yf.parquet"), "close")
    assert_pre_cutoff(spy.index)
    assert_pre_cutoff(irx.index)
    return spy, irx


def candidate_events(prices: pd.Series, cand: str, delay: int = 1) -> np.ndarray:
    if cand == "V3":
        tgt = trend_exposure(prices, 200, 0.25, 1.0)
    elif cand == "V2":
        tgt = vol_target_exposure(prices, 63, 0.10, 0.0, 1.0)
    else:
        raise ValueError(cand)
    return exec_events(tgt, delay)


def state_series(ev: np.ndarray) -> np.ndarray:
    """Target in force at each day's close (0 before the first event), forward-filled from events."""
    s = pd.Series(ev).ffill().fillna(0.0).to_numpy()
    return s


def switch_positions(ev: np.ndarray) -> list[tuple[int, float, float]]:
    """(day, prev, new) for executed targets that change the target value (first event is an entry)."""
    out = []
    prev = None
    for d in np.where(~np.isnan(ev))[0]:
        v = float(ev[d])
        if prev is not None and abs(v - prev) > 1e-12:
            out.append((int(d), prev, v))
        prev = v
    return out


def first_event_pos(ev: np.ndarray) -> int:
    return int(np.where(~np.isnan(ev))[0][0])


# ---------------------------------------------------------------- main

def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    checks: dict = {}
    log: list[str] = []

    def say(s: str = "") -> None:
        print(s)
        log.append(s)

    prices, irx = load()
    dates = prices.index
    n = len(prices)
    M = n - 1
    dates_r = dates[1:]
    assert_all_pre_cutoff(dates)
    checks["max_date_used"] = str(dates.max().date())
    checks["n_days"] = int(n)

    ret = simple_returns(prices)
    cash0 = daily_cash_return(None, dates)
    cash_tb = daily_cash_return(irx, dates)

    ev3 = candidate_events(prices, "V3", 1)
    ev2 = candidate_events(prices, "V2", 1)
    ev3_d0 = candidate_events(prices, "V3", 0)
    ev2_d0 = candidate_events(prices, "V2", 0)

    # ------------------------------------------------ reproduction against spycash.run_candidate
    base3 = run_engine(ret, cash0, events_to_dict(ev3))
    ref3 = run_candidate(prices, "V3", cost_bps=COST_BPS, delay=1)
    base2 = run_engine(ret, cash0, events_to_dict(ev2))
    ref2 = run_candidate(prices, "V2", cost_bps=COST_BPS, delay=1)
    d3 = np.max(np.abs(base3["net"] - ref3["net"].to_numpy()))
    d2 = np.max(np.abs(base2["net"] - ref2["net"].to_numpy()))
    checks["engine_matches_spycash_V3_maxabs"] = float(d3)
    checks["engine_matches_spycash_V2_maxabs"] = float(d2)
    assert d3 < 1e-12 and d2 < 1e-12, "event engine does not reproduce spycash V2/V3"

    # ------------------------------------------------ null: circular shift of the event series
    rng = np.random.default_rng(SEED)
    lags = rng.integers(MIN_LAG, M - MIN_LAG + 1, size=N_DRAWS)
    hold_mask = (dates_r >= HOLDOUT_START) & (dates_r <= CUTOFF)
    v3_full = arr_metrics(base3["net"])
    v3_hold = arr_metrics(base3["net"][hold_mask])
    v2_full = arr_metrics(base2["net"])
    v2_hold = arr_metrics(base2["net"][hold_mask])

    # lag-0 null must reproduce the actual V3 and V2
    lag0_3 = run_engine(ret, cash0, events_to_dict(null_events(ev3, 0)))["net"]
    lag0_2 = run_engine(ret, cash0, events_to_dict(null_events(ev2, 0)))["net"]
    checks["null_lag0_V3_maxdd_full"] = arr_metrics(lag0_3)["maxdd"]
    checks["null_lag0_V3_maxdd_holdout"] = arr_metrics(lag0_3[hold_mask])["maxdd"]
    checks["null_lag0_V3_equals_actual"] = bool(np.max(np.abs(lag0_3 - base3["net"])) < 1e-12)
    checks["null_lag0_V2_equals_actual"] = bool(np.max(np.abs(lag0_2 - base2["net"])) < 1e-12)
    assert checks["null_lag0_V3_equals_actual"] and checks["null_lag0_V2_equals_actual"]

    rows = []
    exp_bounds_ok = True
    for k, L in enumerate(lags):
        r3 = run_engine(ret, cash0, events_to_dict(null_events(ev3, int(L))))
        r2 = run_engine(ret, cash0, events_to_dict(null_events(ev2, int(L))))
        exp_bounds_ok &= bool(np.all((r3["expo"] >= 0) & (r3["expo"] <= 1)) and
                              np.all((r2["expo"] >= 0) & (r2["expo"] <= 1)))
        a3, h3 = arr_metrics(r3["net"]), arr_metrics(r3["net"][hold_mask])
        a2, h2 = arr_metrics(r2["net"]), arr_metrics(r2["net"][hold_mask])
        rows.append({"draw": k, "lag": int(L),
                     "v3_full_cagr": a3["cagr"], "v3_full_sharpe": a3["sharpe"], "v3_full_maxdd": a3["maxdd"],
                     "v3_hold_cagr": h3["cagr"], "v3_hold_sharpe": h3["sharpe"], "v3_hold_maxdd": h3["maxdd"],
                     "v2_full_cagr": a2["cagr"], "v2_full_sharpe": a2["sharpe"], "v2_full_maxdd": a2["maxdd"],
                     "v2_hold_cagr": h2["cagr"], "v2_hold_sharpe": h2["sharpe"], "v2_hold_maxdd": h2["maxdd"]})
    checks["null_exposure_bounds_ok"] = exp_bounds_ok
    assert exp_bounds_ok
    draws = pd.DataFrame(rows)
    draws.to_csv(OUT / "null_draws.csv", index=False, float_format="%.6f")
    checks["null_seed"] = SEED
    checks["null_draws"] = N_DRAWS
    checks["null_lag_range"] = [MIN_LAG, int(M - MIN_LAG)]
    checks["null_lag_min_drawn"] = int(lags.min())
    checks["null_lag_max_drawn"] = int(lags.max())

    def summarize(prefix: str, actual: dict, hold: dict, tag: str) -> list[dict]:
        out = []
        for win, act in [("full", actual), ("holdout", hold)]:
            for met in ["maxdd", "cagr", "sharpe"]:
                col = f"{prefix}_{'full' if win == 'full' else 'hold'}_{met}"
                vals = draws[col].to_numpy()
                a = act[met]
                beats = float(np.mean(vals < a))  # share of null draws worse than actual
                out.append({"candidate": tag, "window": win, "metric": met, "actual": a,
                            "null_p5": float(np.quantile(vals, 0.05)), "null_p50": float(np.median(vals)),
                            "null_p95": float(np.quantile(vals, 0.95)),
                            "share_null_worse_than_actual": beats,
                            "share_null_at_least_as_good": 1.0 - beats})
        return out

    summ = summarize("v3", v3_full, v3_hold, "V3") + summarize("v2", v2_full, v2_hold, "V2")
    summ_df = pd.DataFrame(summ)

    # answer rule: MaxDD protection beyond chance iff actual MaxDD > 95th percentile of null MaxDD
    verdicts = {}
    for tag, pref in [("V3", "v3"), ("V2", "v2")]:
        for win in ["full", "holdout"]:
            col = f"{pref}_{'full' if win == 'full' else 'hold'}_maxdd"
            p95 = float(np.quantile(draws[col].to_numpy(), 0.95))
            act = (v3_full if tag == "V3" else v2_full)["maxdd"] if win == "full" else \
                  (v3_hold if tag == "V3" else v2_hold)["maxdd"]
            verdicts[f"{tag}_{win}"] = {"actual_maxdd": act, "null_p95_maxdd": p95,
                                        "beyond_chance": bool(act > p95),
                                        "share_null_maxdd_worse": float(np.mean(draws[col] < act))}
    checks["answer_rule_verdicts"] = verdicts
    summ_df.to_csv(OUT / "null_summary.csv", index=False, float_format="%.6f")

    # ------------------------------------------------ scenario metrics for the actual series
    scen = {}
    scen["V3 base (d1,10bps)"] = base3
    scen["V3 delay0"] = run_engine(ret, cash0, events_to_dict(ev3_d0))
    scen["V3 cost0"] = run_engine(ret, cash0, events_to_dict(ev3), cost_bps=0.0)
    scen["V3 tbill"] = run_engine(ret, cash_tb, events_to_dict(ev3))
    scen["V2 base (d1,10bps)"] = base2
    scen["V2 delay0"] = run_engine(ret, cash0, events_to_dict(ev2_d0))
    scen["V2 tbill"] = run_engine(ret, cash_tb, events_to_dict(ev2))
    scen["V2 cost0"] = run_engine(ret, cash0, events_to_dict(ev2), cost_bps=0.0)
    scen_rows = []
    spy_ret = ret[1:]
    scen["SPY B&H"] = {"net": spy_ret, "expo": np.ones(M), "turn": np.zeros(M)}
    for name, res in scen.items():
        for win, mask in [("full", np.ones(M, bool)), ("holdout", hold_mask)]:
            m = arr_metrics(res["net"][mask])
            scen_rows.append({"series": name, "window": win, **m,
                              "avg_exposure": float(res["expo"][mask].mean())})
    scen_df = pd.DataFrame(scen_rows)
    scen_df.to_csv(OUT / "actual_scenarios.csv", index=False, float_format="%.6f")
    say("ACTUAL SERIES (cash 0% unless tbill)")
    say(scen_df.to_string(index=False, float_format=lambda v: f"{v:.4f}"))

    # ------------------------------------------------ lookahead check
    checks["lookahead_test"] = lookahead_check(prices)

    # ------------------------------------------------ V3 daily frame
    D = pd.DataFrame({"spy_ret": spy_ret, "v3_net": base3["net"], "v3_expo": base3["expo"],
                      "v2_net": base2["net"], "v2_expo": base2["expo"]}, index=dates_r)
    st3 = state_series(ev3)  # per day index 0..n-1
    # state in force for the return on day d (set by events at or before d-1)
    state_for_ret = st3[:-1]  # aligned to days 1..n-1 -> index d-1 holds state at d-1
    D["v3_state"] = state_for_ret
    D["spy_px"] = prices.to_numpy()[1:]

    # ------------------------------------------------ episodes
    ep_rows = []
    for label, s, e in EPISODES:
        m = (dates_r >= pd.Timestamp(s)) & (dates_r <= pd.Timestamp(e))
        sub = D[m]
        spy_tot = float(np.prod(1 + sub.spy_ret) - 1)
        v3_tot = float(np.prod(1 + sub.v3_net) - 1)
        sw = [p for p, _, _ in switch_positions(ev3) if pd.Timestamp(s) <= dates[p] <= pd.Timestamp(e)]
        ep_rows.append({"episode": label, "start": str(sub.index.min().date()), "end": str(sub.index.max().date()),
                        "days": int(m.sum()), "spy_ret": spy_tot, "v3_ret": v3_tot,
                        "v3_minus_spy": v3_tot - spy_tot, "v3_avg_exposure": float(sub.v3_expo.mean()),
                        "v3_maxdd": mdd_of(sub.v3_net.to_numpy()), "spy_maxdd": mdd_of(sub.spy_ret.to_numpy()),
                        "v3_switches": len(sw)})
    ep_df = pd.DataFrame(ep_rows)
    ep_df.to_csv(OUT / "episodes.csv", index=False, float_format="%.6f")
    say("\nEPISODES")
    say(ep_df.to_string(index=False, float_format=lambda v: f"{v:.3f}"))

    # ------------------------------------------------ round trips
    rt_rows = []
    events = [(int(d), float(ev3[d])) for d in np.where(~np.isnan(ev3))[0]]
    open_exit = None
    prev = None
    for d, v in events:
        if prev is not None and abs(v - prev) > 1e-12:
            if prev == 1.0 and v == 0.25:
                open_exit = d
            elif prev == 0.25 and v == 1.0 and open_exit is not None:
                x = open_exit
                spy_w = float(prices.iloc[d] / prices.iloc[x] - 1)
                v3_w = float(np.prod(1 + base3["net"][x:d]) - 1)  # days x+1..d
                rt_rows.append({"exit_date": str(dates[x].date()), "exit_px": float(prices.iloc[x]),
                                "reentry_date": str(dates[d].date()), "reentry_px": float(prices.iloc[d]),
                                "days_out": d - x, "spy_ret_window": spy_w, "v3_ret_window": v3_w,
                                "v3_minus_spy": v3_w - spy_w,
                                "false_exit": bool(prices.iloc[d] >= prices.iloc[x]),
                                "decade": f"{(dates[x].year // 10) * 10}s"})
                open_exit = None
        prev = v
    rt = pd.DataFrame(rt_rows)
    rt.to_csv(OUT / "round_trips.csv", index=False, float_format="%.6f")
    open_str = None
    if open_exit is not None:
        open_str = str(dates[open_exit].date())
    say("\nROUND TRIPS (closed)")
    say(f"open exit at end (no re-entry by {dates.max().date()}): {open_str}")
    if len(rt):
        fe = rt[rt.false_exit]
        te = rt[~rt.false_exit]
        lost = float((-fe.v3_minus_spy).sum())
        avoided = float(te.v3_minus_spy.sum())
        say(f"round trips: {len(rt)}; false exits {len(fe)}; true exits {len(te)}")
        say(f"return lost on false exits (sum of SPY window minus V3 window): {-fe.v3_minus_spy.sum():.4f}")
        say(f"drawdown avoided on true exits (sum of V3 window minus SPY window): {te.v3_minus_spy.sum():.4f}")
        say(f"net (avoided - lost): {avoided - (-fe.v3_minus_spy.sum()):.4f}")
        bydec = rt.groupby("decade").agg(n=("false_exit", "size"), false_exits=("false_exit", "sum"))
        say(bydec.to_string())
    checks["round_trips"] = {"n": int(len(rt)), "false_exits": int(rt.false_exit.sum()) if len(rt) else 0,
                             "open_exit_at_end": open_str}

    # ------------------------------------------------ whipsaw statistics
    sw = switch_positions(ev3)
    sw_pos = np.array([p for p, _, _ in sw])
    yrs = pd.Series(dates[sw_pos].year).value_counts().sort_index() if len(sw_pos) else pd.Series(dtype=int)
    gaps = np.diff(sw_pos) if len(sw_pos) > 1 else np.array([])
    near = 0
    for i, p in enumerate(sw_pos):
        others = np.delete(sw_pos, i)
        if np.any(np.abs(others - p) <= WHIPSAW_WINDOW):
            near += 1
    # max switches in any 21-trading-day window
    maxcl = 0
    for p in sw_pos:
        maxcl = max(maxcl, int(np.sum((sw_pos >= p) & (sw_pos <= p + WHIPSAW_WINDOW))))
    drag_full = arr_metrics(base3["net"])["cagr"] - arr_metrics(run_engine(ret, cash0, events_to_dict(ev3), cost_bps=0.0)["net"])["cagr"]
    cost0 = run_engine(ret, cash0, events_to_dict(ev3), cost_bps=0.0)["net"]
    drag_hold = arr_metrics(base3["net"][hold_mask])["cagr"] - arr_metrics(cost0[hold_mask])["cagr"]
    wh = {"switches_total": int(len(sw_pos)), "switches_per_year_by_calendar_year":
          {int(k): int(v) for k, v in yrs.items()},
          "longest_state_streak_trading_days": int(gaps.max()) if len(gaps) else None,
          "switches_within_21d_of_another": int(near),
          "max_switches_in_any_21d_window": maxcl,
          "cost_drag_cagr_full_pts": float(100 * drag_full),
          "cost_drag_cagr_holdout_pts": float(100 * drag_hold)}
    checks["whipsaw"] = wh
    say("\nWHIPSAW " + json.dumps(wh, indent=1))
    pd.Series({int(k): int(v) for k, v in yrs.items()}, name="switches").to_csv(OUT / "switches_by_year.csv")

    # ------------------------------------------------ recovery cost by episode
    rec_rows = []
    for label, s, e in EPISODES:
        m = (dates_r >= pd.Timestamp(s)) & (dates_r <= pd.Timestamp(e))
        sub = D[m]
        row = {"episode": label}
        for lvl, name in [(0.25, "at_0.25"), (1.0, "at_1.0")]:
            mm = np.isclose(sub.v3_state.to_numpy(), lvl)
            r = sub.spy_ret.to_numpy()[mm]
            row[f"{name}_days"] = int(mm.sum())
            row[f"{name}_spy_ann"] = float(np.prod(1 + r) ** (TRADING_DAYS / len(r)) - 1) if len(r) else float("nan")
        rec_rows.append(row)
    rec_df = pd.DataFrame(rec_rows)
    rec_df.to_csv(OUT / "recovery_cost.csv", index=False, float_format="%.6f")
    say("\nRECOVERY COST (SPY annualised return on days V3 held state 0.25 vs 1.0)")
    say(rec_df.to_string(index=False, float_format=lambda v: f"{v:.3f}"))

    # ------------------------------------------------ SPY drawdowns >= 15%
    dd_rows = drawdown_episodes(prices, ev3, base3["expo"], dates)
    dd_df = pd.DataFrame(dd_rows)
    dd_df.to_csv(OUT / "spy_drawdowns_15pct.csv", index=False, float_format="%.6f")
    say("\nSPY DRAWDOWNS >= 15%")
    say(dd_df.to_string(index=False, float_format=lambda v: f"{v:.3f}"))

    (OUT / "checks.json").write_text(json.dumps(checks, indent=2, default=str))
    (OUT / "run_log.txt").write_text("\n".join(log) + "\n")
    say(f"\nwrote {OUT}")


def lookahead_check(prices: pd.Series) -> dict:
    """Corrupt prices after a random day T; signals and exposure up to T must be unchanged."""
    rng = np.random.default_rng(7)
    n = len(prices)
    res = {}
    for trial in range(3):
        T = int(rng.integers(300, n - 50))
        bad = prices.copy()
        bad.iloc[T + 1:] = bad.iloc[T + 1:].to_numpy() * rng.uniform(0.5, 1.5, size=n - T - 1)
        for cand in ["V3", "V2"]:
            ev_a = candidate_events(prices, cand, 1)
            ev_b = candidate_events(bad, cand, 1)
            ra = run_engine(simple_returns(prices), daily_cash_return(None, prices.index), events_to_dict(ev_a))
            rb = run_engine(simple_returns(bad), daily_cash_return(None, prices.index), events_to_dict(ev_b))
            ok_ev = np.allclose(np.nan_to_num(ev_a[: T + 1], nan=-9), np.nan_to_num(ev_b[: T + 1], nan=-9))
            ok_expo = np.allclose(ra["expo"][:T], rb["expo"][:T])
            res[f"{cand}_T{trial}"] = {"T": T, "events_unchanged_to_T": bool(ok_ev),
                                        "exposure_unchanged_to_T": bool(ok_expo)}
            assert ok_ev and ok_expo, f"lookahead detected for {cand}"
    return res


def drawdown_episodes(prices: pd.Series, ev3: np.ndarray, expo_ret: np.ndarray, dates: pd.DatetimeIndex) -> list[dict]:
    px = prices.to_numpy()
    n = len(px)
    st = state_series(ev3)
    peak_val = np.maximum.accumulate(px)
    dd = px / peak_val - 1.0
    rows = []
    i = 0
    while i < n:
        if dd[i] < 0:
            p = i - 1
            while p > 0 and dd[p] < 0:
                p -= 1
            j = i
            while j < n and dd[j] < 0:
                j += 1
            seg = slice(p, j)
            t = p + int(np.argmin(dd[seg]))
            depth = float(dd[t])
            if depth <= -0.15:
                exits = [int(d) for d in np.where(~np.isnan(ev3))[0]
                         if p <= d < t and abs(ev3[d] - 0.25) < 1e-12]
                held = float(expo_ret[t - 1]) if t - 1 < len(expo_ret) and t >= 1 else float("nan")
                rows.append({"peak_date": str(dates[p].date()), "trough_date": str(dates[t].date()),
                             "recovery_date": str(dates[j].date()) if j < n else "not recovered",
                             "depth": depth, "peak_to_trough_days": t - p,
                             "v3_derisked_before_trough": bool(any(st[d] < 1.0 for d in range(p, t))),
                             "first_v3_exit_date": str(dates[exits[0]].date()) if exits else None,
                             "v3_state_at_trough": float(st[t]),
                             "v3_held_exposure_at_trough": held})
            i = j
        else:
            i += 1
    return rows


if __name__ == "__main__":
    main()
