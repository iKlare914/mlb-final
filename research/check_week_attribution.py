"""Reconcile the largest weekly moves to marked holdings when no trade occurred."""

import argparse
from collections import defaultdict
from math import isclose
from pathlib import Path

from download_tushare_panel import read_rows
from rank_factor_portfolios import MODELS
from run_backtest import RESULTS, Prices, csv_output


def check(root, start, end):
    accounts = root / "main"
    orders = {model: read_rows(accounts / model / "orders.csv") for model in MODELS}
    prices = Prices({row["code"] for trades in orders.values() for row in trades})
    output = []
    for model, trades in orders.items():
        units = defaultdict(float)
        for row in trades:
            gross = float(row["filled_value"])
            if not gross:
                continue
            day = row["execution_date"]
            if start < day <= end:
                raise ValueError(f"{model} traded during the interval")
            if day <= start:
                side = 1 if row["side"] == "buy" else -1
                units[row["code"]] += side * gross / float(row["adjusted_open"])
        terminal = accounts / model / "terminal.csv"
        if terminal.exists():
            for row in read_rows(terminal):
                if start < row["day"] <= end:
                    raise ValueError(f"{model} has a terminal event in the interval")
                if row["day"] <= start:
                    units.pop(row["code"], None)
        nav = {r["date"]: float(r["nav"]) for r in read_rows(accounts / model / "weekly.csv")}
        initial = nav[start]
        contribution = defaultdict(float)
        for code, shares in units.items():
            if abs(shares) < 1e-10:
                continue
            first, last = prices.quote(start, code), prices.quote(end, code)
            if not first or not last:
                raise ValueError(f"{model} has an unavailable endpoint quote for {code}")
            contribution[code.rsplit(".", 1)[-1]] += shares * (last.adjusted_close - first.adjusted_close) / initial
        observed = nav[end] / initial - 1
        if not isclose(sum(contribution.values()), observed, abs_tol=1e-10):
            raise ValueError(f"{model} marked holdings do not reconcile to the weekly ledger")
        output.append({"model": model, "start": start, "end": end, "observed": observed,
                       **{board: contribution[board] for board in ("SH", "SZ", "BJ")}})
    csv_output(root / "week_attribution.csv", output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=RESULTS)
    parser.add_argument("--start", default="2023-11-17")
    parser.add_argument("--end", default="2023-11-24")
    args = parser.parse_args()
    check(args.results, args.start, args.end)


if __name__ == "__main__":
    main()
