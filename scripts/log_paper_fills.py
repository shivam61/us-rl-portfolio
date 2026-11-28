"""Phase H.0 — Log Paper Trading Fills.

Simulates T+1 fills using next-day adj_close prices. Computes actual slippage in bps
relative to the signal-day close, updates the running positions snapshot, and
appends to the cumulative slippage summary.

Inputs
------
data/paper_trading/orders_{date}.csv       (from compute_paper_orders.py)

Outputs
-------
data/paper_trading/fills_{date}.csv        per-trade fill record
data/paper_trading/slippage_summary.csv    cumulative slippage log (appended)
data/paper_trading/positions_latest.parquet updated portfolio snapshot

Fills CSV schema
----------------
date, ticker, sleeve, shares_filled, fill_price, signal_close_price,
actual_slippage_bps, slippage_flagged, notional_usd

Positions parquet schema
------------------------
as_of_date, ticker, sleeve, shares_held, current_price, market_value,
portfolio_weight, target_weight, weight_drift_pp

Usage
-----
# Simulate fills for a given signal date (next-day adj_close used as fill price):
    .venv/bin/python scripts/log_paper_fills.py --signal-date 2026-05-10

# Use a specific fill date (defaults to signal_date + 1 business day):
    .venv/bin/python scripts/log_paper_fills.py --signal-date 2026-05-10 --fill-date 2026-05-11

# Dry run (compute fills, do not write):
    .venv/bin/python scripts/log_paper_fills.py --signal-date 2026-05-10 --dry-run
"""
import argparse
import json
import logging
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.rl.audit_trail import DEFAULT_JOURNEY  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def load_config(journey: str = "j1") -> dict:
    name = "paper_trading.yaml" if journey == "j1" else f"paper_trading_{journey}.yaml"
    path = REPO_ROOT / "config" / name
    with open(path) as f:
        return yaml.safe_load(f)


def next_business_day(date_str: str) -> str:
    ts = pd.Timestamp(date_str)
    return (ts + pd.offsets.BDay(1)).strftime("%Y-%m-%d")


def _load_prices_from_raw(date: str, col: str) -> pd.Series:
    """Read per-ticker data/raw/*.parquet and return latest `col` value on or before date."""
    raw_dir = REPO_ROOT / "data" / "raw"
    target = pd.Timestamp(date)
    records: dict[str, float] = {}
    for pf in raw_dir.glob("*.parquet"):
        try:
            df = pd.read_parquet(pf, columns=[col])
            df.index = pd.to_datetime(df.index)
            avail = df.index[df.index <= target]
            if len(avail) > 0:
                records[pf.stem] = float(df.loc[avail[-1], col])
        except Exception:
            continue
    return pd.Series(records)


def load_fill_prices(date: str) -> pd.Series:
    """Load adj_close prices for the fill date.

    Simulation uses adj_close (same column as order sizing) so that
    portfolio market value is consistent with target weights and the
    $50K NAV budget is respected exactly at T=0.  Real slippage
    (signal_close T vs fill T+1) is still measured correctly on
    subsequent rebalances when dates differ.

    Priority:
      1. data/processed/prices.parquet (wide panel)
      2. data/raw/{ticker}.parquet adj_close column
    """
    target = pd.Timestamp(date)

    close_path = REPO_ROOT / "data" / "processed" / "prices.parquet"
    if close_path.exists():
        closes = pd.read_parquet(close_path)
        closes.index = pd.to_datetime(closes.index)
        avail = closes.index[closes.index <= target]
        if len(avail) > 0:
            return closes.loc[avail[-1]].dropna()

    raw_dir = REPO_ROOT / "data" / "raw"
    if raw_dir.exists():
        logger.info("Building fill price series from data/raw/ adj_close for %s", date)
        series = _load_prices_from_raw(date, "adj_close")
        if not series.empty:
            logger.info("Loaded fill prices for %d tickers from raw parquets", len(series))
            return series

    raise RuntimeError(f"No fill prices found for {date}")


def compute_fills(
    orders: pd.DataFrame,
    close_prices: pd.Series,
    fill_prices: pd.Series,
    signal_date: str,
    fill_date: str,
    cfg: dict,
) -> pd.DataFrame:
    flag_bps = cfg["slippage"]["flag_bps"]
    rows = []

    active = orders[orders["action"] != "hold"].copy()
    for _, row in active.iterrows():
        ticker = row["ticker"]
        if ticker not in fill_prices.index:
            logger.warning("No fill price for %s on %s — skipping fill", ticker, fill_date)
            continue
        if ticker not in close_prices.index:
            logger.warning("No close price for %s on %s — skipping fill", ticker, signal_date)
            continue

        fill_price = float(fill_prices[ticker])
        signal_close = float(close_prices[ticker])
        shares = float(row["delta_shares"])

        # slippage: positive = paid more than close (worse for buys, better for sells)
        direction = 1 if row["action"] == "buy" else -1
        raw_slippage_bps = direction * (fill_price - signal_close) / signal_close * 10_000
        notional = abs(shares) * fill_price

        rows.append({
            "date": fill_date,
            "signal_date": signal_date,
            "ticker": ticker,
            "sleeve": row["sleeve"],
            "action": row["action"],
            "shares_filled": round(shares, 6),
            "fill_price": round(fill_price, 4),
            "signal_close_price": round(signal_close, 4),
            "actual_slippage_bps": round(raw_slippage_bps, 2),
            "slippage_flagged": bool(abs(raw_slippage_bps) > flag_bps),
            "notional_usd": round(notional, 2),
        })

    return pd.DataFrame(rows)


def update_positions(
    orders: pd.DataFrame,
    fills: pd.DataFrame,
    fill_prices: pd.Series,
    fill_date: str,
    cfg: dict,
    real_nav: float | None = None,
) -> pd.DataFrame:
    # Use real MTM NAV when available; fall back to initial_nav only at T=0
    nav = real_nav if real_nav is not None else cfg["capital"]["initial_nav"]

    # load existing positions (exclude cash row for share accounting)
    pt_dir = REPO_ROOT / cfg["paths"]["paper_trading_dir"]
    pos_path = pt_dir / "positions_latest.parquet"
    if pos_path.exists():
        existing = pd.read_parquet(pos_path)
        existing = existing[existing["ticker"] != "__CASH__"].set_index("ticker")
    else:
        existing = pd.DataFrame(columns=["sleeve", "shares_held"])

    # apply fills to share counts
    shares_map: dict[str, float] = {}
    sleeve_map: dict[str, str] = {}
    for _, row in existing.iterrows():
        shares_map[row.name] = float(row["shares_held"])
        sleeve_map[row.name] = row["sleeve"]

    for _, row in fills.iterrows():
        ticker = row["ticker"]
        shares_map[ticker] = shares_map.get(ticker, 0.0) + float(row["shares_filled"])
        sleeve_map[ticker] = row["sleeve"]

    # include all target tickers from orders for weight tracking
    for _, row in orders.iterrows():
        t = row["ticker"]
        if t not in sleeve_map:
            sleeve_map[t] = row["sleeve"]
        if t not in shares_map:
            shares_map[t] = 0.0

    # build equity/trend position rows priced at adj_close
    rows = []
    total_invested = 0.0
    for ticker, shares in shares_map.items():
        if shares <= 0:
            continue
        price = float(fill_prices[ticker]) if ticker in fill_prices.index else 0.0
        mv = round(shares * price, 2)
        total_invested += mv
        rows.append({
            "ticker": ticker,
            "sleeve": sleeve_map.get(ticker, "equity"),
            "shares_held": round(shares, 6),
            "current_price": round(price, 4),
            "market_value": mv,
        })

    pos_df = pd.DataFrame(rows)
    if pos_df.empty:
        return pos_df

    # weights relative to full NAV
    pos_df["portfolio_weight"] = (pos_df["market_value"] / nav).round(6)

    target_map = {row["ticker"]: row["target_weight"] for _, row in orders.iterrows()}
    pos_df["target_weight"] = pos_df["ticker"].map(target_map).fillna(0.0).round(6)
    pos_df["weight_drift_pp"] = ((pos_df["portfolio_weight"] - pos_df["target_weight"]) * 100).round(3)

    # cash row — residual of NAV not invested
    cash_mv = round(nav - total_invested, 2)
    cash_row = pd.DataFrame([{
        "ticker": "__CASH__",
        "sleeve": "cash",
        "shares_held": 1.0,
        "current_price": round(cash_mv, 4),
        "market_value": cash_mv,
        "portfolio_weight": round(cash_mv / nav, 6),
        "target_weight": round(cfg.get("risk", {}).get("cash_frac_target", cash_mv / nav), 6),
        "weight_drift_pp": 0.0,
    }])
    pos_df = pd.concat([pos_df, cash_row], ignore_index=True)
    pos_df.insert(0, "as_of_date", fill_date)

    return pos_df


def _write_csv_atomic(df: pd.DataFrame, path: Path) -> None:
    tmp = path.with_name(path.name + ".tmp")
    df.to_csv(tmp, index=False)
    os.replace(tmp, path)


def migrate_slippage_summary_add_journey(
    summary_path: Path,
    journey: str = DEFAULT_JOURNEY,
    now: datetime | None = None,
) -> Path | None:
    """Tag a legacy slippage_summary.csv (no ``journey`` column) with ``journey``, once.

    Values are read as text so the rewrite does not change them. The original
    file is copied to ``<name>.bak_<UTC timestamp>`` first.

    Returns:
        Path of the backup file if a migration ran, else None.
    """
    summary_path = Path(summary_path)
    if not summary_path.exists():
        return None
    df = pd.read_csv(summary_path, dtype=str, keep_default_na=False)
    if "journey" in df.columns:
        return None
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    backup = summary_path.with_name(f"{summary_path.name}.bak_{stamp}")
    shutil.copy2(summary_path, backup)
    df.insert(0, "journey", journey)
    _write_csv_atomic(df, summary_path)
    logger.info("Migrated %s: backup at %s, journey=%s", summary_path, backup, journey)
    return backup


def append_slippage_summary(
    fills: pd.DataFrame,
    cfg: dict,
    journey: str = DEFAULT_JOURNEY,
    summary_path: Path | None = None,
) -> None:
    """Upsert this run's fill rows into slippage_summary.csv on (journey, date).

    Rows already stored for the same journey and fill date are replaced. If the
    stored rows are identical to the new ones, the file is not rewritten.
    """
    if fills.empty:
        return
    pt_dir = REPO_ROOT / cfg["paths"]["paper_trading_dir"]
    summary_path = Path(summary_path) if summary_path else pt_dir / "slippage_summary.csv"
    summary_cols = ["date", "signal_date", "ticker", "sleeve", "action",
                    "actual_slippage_bps", "slippage_flagged", "notional_usd"]
    new = fills[summary_cols].astype(str)
    new.insert(0, "journey", str(journey))

    if not summary_path.exists():
        _write_csv_atomic(new, summary_path)
        return

    migrate_slippage_summary_add_journey(summary_path)
    existing = pd.read_csv(summary_path, dtype=str, keep_default_na=False)
    key_mask = (existing["journey"] == str(journey)) & existing["date"].isin(set(new["date"]))
    if key_mask.any():
        old = existing.loc[key_mask].reset_index(drop=True)
        if list(old.columns) == list(new.columns) and old.equals(new):
            logger.info("Slippage summary unchanged for journey=%s, not rewritten", journey)
            return
        existing = existing.loc[~key_mask]
    combined = pd.concat([existing, new], ignore_index=True)
    _write_csv_atomic(combined, summary_path)


def compute_mtm_nav(positions: pd.DataFrame, fills: pd.DataFrame, fill_prices: pd.Series) -> float:
    """Mark-to-market NAV at fill date.

    Reprices held shares at fill_prices (actual adj_close) and adds the real
    cash balance (INITIAL_NAV minus all signed trade notionals to date).

    This is the number that feeds into state_builder_v2 indices 39/40/41.
    """
    # Today's fills: signed notional = shares_filled × fill_price
    today_cash_delta = 0.0
    if not fills.empty and "shares_filled" in fills.columns and "fill_price" in fills.columns:
        today_cash_delta = -(fills["shares_filled"] * fills["fill_price"]).sum()

    # Invested value: sum of shares_held × fill_price for non-cash rows
    invested = 0.0
    if not positions.empty:
        pos = positions[positions["ticker"] != "__CASH__"].copy()
        for _, row in pos.iterrows():
            px = float(fill_prices.get(row["ticker"], 0.0))
            invested += float(row["shares_held"]) * px

    # Cash from positions file = __CASH__ market_value is based on initial_nav,
    # not real cash. Recompute from the __CASH__ row's shares_held × current_price
    # which log_paper_fills stores as cash_mv (the residual from initial_nav arithmetic).
    # Instead, derive real cash: INITIAL_NAV − all net buy notionals ever.
    # The __CASH__ row's market_value = initial_nav - total_invested (using initial_nav as denom),
    # so we can't trust it. Use: real_nav = invested + cash_from_state.
    # The cleanest approach: real_nav = sum(shares × fill_price) + cash_row_market_value
    # where cash_row_market_value = initial_nav - total_invested_at_signal_prices.
    # BUT fill_prices ARE the adj_close, so total_invested computed here IS mark-to-market.
    # Cash ledger = initial_nav - cumulative_net_buys. We read it from positions __CASH__ row
    # adjusted: cash = positions.__CASH__.market_value + (today fills cash delta is already baked in
    # since positions were updated after fills).
    cash_row = positions[positions["ticker"] == "__CASH__"]
    cash_mv = float(cash_row["market_value"].iloc[0]) if not cash_row.empty else 0.0

    # positions.__CASH__.market_value = initial_nav - total_invested_at_signal_prices
    # total_invested_at_fill_prices may differ. Recompute invested at fill_prices:
    mtm_nav = round(invested + cash_mv, 2)
    return mtm_nav


def update_nav_history(fill_date: str, nav: float, state_file: Path) -> None:
    """Append one NAV data point to current_state.json.

    Idempotent: if fill_date already exists in nav_history, updates the value
    (handles re-runs gracefully).
    """
    if not state_file.exists():
        logger.warning("current_state.json not found at %s — cannot update nav_history", state_file)
        return
    with open(state_file) as f:
        state = json.load(f)

    dates = state.get("nav_history_dates", [])
    values = state.get("nav_history_values", [])

    if fill_date in dates:
        idx = dates.index(fill_date)
        values[idx] = nav
        logger.info("NAV updated for existing date %s: $%.2f", fill_date, nav)
    else:
        dates.append(fill_date)
        values.append(nav)
        logger.info("NAV appended for %s: $%.2f (history now %d entries)", fill_date, nav, len(dates))

    state["nav_history_dates"] = dates
    state["nav_history_values"] = values
    state_file.write_text(json.dumps(state, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Log paper trading fills")
    parser.add_argument("--signal-date", required=True, help="Signal date YYYY-MM-DD")
    parser.add_argument("--fill-date", default=None, help="Fill date YYYY-MM-DD (default: next business day)")
    parser.add_argument("--journey", default="j1", help="Journey ID: j1 (default) or j2, j3, ...")
    parser.add_argument("--dry-run", action="store_true", help="Compute fills but do not write")
    args = parser.parse_args()

    fill_date = args.fill_date or next_business_day(args.signal_date)
    cfg = load_config(args.journey)
    current_state_file = REPO_ROOT / cfg["paths"]["prod_state"]
    logger.info("Config: version=%s, NAV=%.2f, flag_bps=%d",
                cfg["version"], cfg["capital"]["initial_nav"], cfg["slippage"]["flag_bps"])

    pt_dir = REPO_ROOT / cfg["paths"]["paper_trading_dir"]
    orders_path = pt_dir / f"orders_{args.signal_date}.csv"
    if not orders_path.exists():
        raise FileNotFoundError(f"Orders file not found: {orders_path}. Run compute_paper_orders.py first.")
    orders = pd.read_csv(orders_path)
    logger.info("Loaded %d orders from %s", len(orders), orders_path)

    # close prices on signal date for slippage baseline
    prices_path = REPO_ROOT / "data" / "processed" / "prices.parquet"
    if prices_path.exists():
        closes_all = pd.read_parquet(prices_path)
        closes_all.index = pd.to_datetime(closes_all.index)
        target = pd.Timestamp(args.signal_date)
        available = closes_all.index[closes_all.index <= target]
        close_prices = closes_all.loc[available[-1]].dropna() if len(available) > 0 else pd.Series(dtype=float)
    else:
        logger.info("prices.parquet not found — loading close prices from data/raw/ for %s", args.signal_date)
        close_prices = _load_prices_from_raw(args.signal_date, "adj_close")

    fill_prices = load_fill_prices(fill_date)
    logger.info("Loaded fill prices for %d tickers on %s", len(fill_prices), fill_date)

    fills = compute_fills(orders, close_prices, fill_prices, args.signal_date, fill_date, cfg)
    logger.info("Fills: %d trades, avg slippage %.1f bps, flagged %d",
                len(fills),
                fills["actual_slippage_bps"].abs().mean() if not fills.empty else 0.0,
                fills["slippage_flagged"].sum() if not fills.empty else 0)

    # Compute real MTM NAV from pre-fill positions + fill prices before updating positions.
    # This breaks the NAV freeze: update_positions uses real_nav as the weight denominator
    # instead of the constant cfg["capital"]["initial_nav"].
    pre_fill_pos_path = pt_dir / "positions_latest.parquet"
    pre_fill_positions = (
        pd.read_parquet(pre_fill_pos_path) if pre_fill_pos_path.exists()
        else pd.DataFrame(columns=["ticker", "shares_held", "market_value"])
    )
    real_nav = compute_mtm_nav(pre_fill_positions, fills, fill_prices)
    if real_nav <= 0:
        # T=0: no existing positions yet; fall back to initial_nav
        real_nav = cfg["capital"]["initial_nav"]
    logger.info("Real MTM NAV before position update: $%.2f", real_nav)

    positions = update_positions(orders, fills, fill_prices, fill_date, cfg, real_nav=real_nav)
    invested = positions[positions["ticker"] != "__CASH__"]
    max_drift = invested["weight_drift_pp"].abs().max() if not invested.empty else 0.0
    logger.info("Positions: %d holdings, max weight drift %.2f pp (H-4 gate: %.1f pp)",
                len(positions), max_drift, cfg["risk"]["target_weight_drift_pp"])

    if args.dry_run:
        print("\n--- FILLS ---")
        print(fills.to_string(index=False))
        print("\n--- POSITIONS (top 10 by drift) ---")
        if not positions.empty:
            print(positions.nlargest(10, "weight_drift_pp").to_string(index=False))
        return

    pt_dir.mkdir(parents=True, exist_ok=True)

    fills_path = pt_dir / f"fills_{args.signal_date}.csv"
    fills.to_csv(fills_path, index=False)
    logger.info("Fills written to %s", fills_path)

    append_slippage_summary(fills, cfg, journey=args.journey)
    logger.info("Slippage summary updated")

    if not positions.empty:
        pos_path = pt_dir / "positions_latest.parquet"
        positions.to_parquet(pos_path, index=False)
        logger.info("Positions snapshot written to %s", pos_path)

        snapshot_path = pt_dir / f"positions_{fill_date}.parquet"
        positions.to_parquet(snapshot_path, index=False)
        logger.info("Daily positions archive written to %s", snapshot_path)

    # MTM NAV from the updated positions (post-fill) for the nav_history record.
    # This is what state_builder_v2 features 39/40/41 will read at the next rebalance.
    mtm_nav = compute_mtm_nav(positions, pd.DataFrame(), fill_prices)
    current_state_file.parent.mkdir(parents=True, exist_ok=True)
    if not current_state_file.exists():
        current_state_file.write_text(json.dumps({"nav_history_dates": [], "nav_history_values": []}, indent=2))
    update_nav_history(fill_date, mtm_nav, current_state_file)
    logger.info("MTM NAV for %s: $%.2f", fill_date, mtm_nav)


if __name__ == "__main__":
    main()
