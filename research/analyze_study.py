"""Evaluate the weekly accounts and month-ahead factor tests."""

import argparse
import json
from collections import defaultdict
from math import ceil, erfc, sqrt
from pathlib import Path

import numpy as np
import pandas as pd

from build_factor_panel import PANEL_ROOT
from download_tushare_panel import FREE_ROOT, OUTPUT, read_rows
from rank_factor_portfolios import MODELS, percentiles, factor_scores
from run_backtest import RECOVERY, RESULTS, Prices, confirmed_stops, opening_halts


FACTORS = ("ep", "roe", "bp", "ep_residual")
MARKET = "csi300"


def metrics(returns):
    count = len(returns)
    nav = np.r_[1.0, np.cumprod(1 + returns)]
    sigma = returns.std(ddof=1)
    return {
        "weeks": count,
        "terminal_nav": nav[-1],
        "annual_return": nav[-1] ** (52 / count) - 1,
        "annual_volatility": sigma * sqrt(52),
        "sharpe": returns.mean() / sigma * sqrt(52),
        "max_drawdown": (1 - nav / np.maximum.accumulate(nav)).max(),
    }


def mean_hac(values, lags=4):
    values = np.asarray(values)
    n = len(values)
    mean = values.mean()
    centered = values - mean
    variance = centered @ centered / n
    for lag in range(1, lags + 1):
        variance += 2 * (1 - lag / (lags + 1)) * (centered[lag:] @ centered[:-lag]) / n
    error = sqrt(max(0, variance) / n)
    return {"periods": n, "mean": mean, "se": error, "ci_low": mean - 1.96 * error,
            "ci_high": mean + 1.96 * error, "p": erfc(abs(mean / error) / sqrt(2)) if error else None}


def evaluate_accounts(root):
    performance, phases, diagnostics = [], [], []
    main_weekly = None
    statistical_tests = {}
    for scenario in RECOVERY:
        accounts = {model: pd.read_csv(root / scenario / model / "weekly.csv", index_col="date")
                    for model in MODELS}
        dates = accounts["size_bp"].index
        benchmark = accounts["size_bp"][MARKET]
        nav = pd.DataFrame({MARKET: benchmark})
        for model, account in accounts.items():
            if not account.index.equals(dates) or not account[MARKET].equals(benchmark):
                raise ValueError(f"Weekly calendars differ for {scenario}, {model}")
            if not np.allclose(account["cash"] + account["holdings"], account["nav"]):
                raise ValueError(f"Weekly ledger does not reconcile for {scenario}, {model}")
            if account["cash"].min() < -1e-11 or (account["nav"] <= 0).any():
                raise ValueError(f"Invalid account in {scenario}, {model}")
            nav[model] = account["nav"]
            folder = root / scenario / model
            rebalances = pd.read_csv(folder / "rebalances.csv")
            orders = pd.read_csv(folder / "orders.csv")
            terminal = folder / "terminal.csv"
            diagnostics.append({"scenario": scenario, "model": model,
                                "rebalances": len(rebalances), "average_turnover": rebalances.turnover_two_sided.mean(),
                                "total_fee": rebalances.fee.sum(),
                                "average_cash_weight": (account.cash / account.nav).mean(),
                                "orders": len(orders), "unfilled": int((orders.filled_value == 0).sum()),
                                "terminal_events": len(pd.read_csv(terminal)) if terminal.exists() else 0})
        returns = nav.div(nav.shift(fill_value=1)) - 1
        for model in nav:
            result = {"scenario": scenario, "model": model, **metrics(returns[model])}
            for ref in (MARKET, "size_bp"):
                result[f"weekly_excess_{ref}"] = (returns[model] - returns[ref]).mean()
                result[f"annual_excess_{ref}"] = (nav[model].iloc[-1] / nav[ref].iloc[-1]) ** (52 / len(nav)) - 1
            performance.append(result)
        if scenario == "last_value":
            statistical_tests["last_value_D_vs_B"] = mean_hac(returns["size_bp_ep_roe"] - returns["size_bp"])
        if scenario == "main":
            main_weekly = pd.concat([nav.add_suffix("_nav"), returns.add_suffix("_return")], axis=1)
            for model in ("size_bp_ep", "size_bp_ep_roe"):
                for ref in (MARKET, "size_bp"):
                    delta = returns[model] - returns[ref]
                    main_weekly[f"{model}_excess_{ref}"] = delta
                    statistical_tests[f"{model}_vs_{ref}"] = mean_hac(delta)
            statistical_tests["size_bp_ep_roe_vs_size_bp_ep"] = mean_hac(returns["size_bp_ep_roe"] - returns["size_bp_ep"])
            for label, sample in (("2018–2020", returns.loc[:"2020-12-31"]),
                                  ("2021–2024", returns.loc["2021-01-01":])):
                for model in sample:
                    phases.append({"period": label, "model": model, **metrics(sample[model]),
                                   "annual_excess_size_bp": ((1 + sample[model]).prod()
                                   / (1 + sample["size_bp"]).prod()) ** (52 / len(sample)) - 1})
    pd.DataFrame(performance).to_csv(root / "performance.csv", index=False)
    pd.DataFrame(phases).to_csv(root / "phase_performance.csv", index=False)
    pd.DataFrame(diagnostics).to_csv(root / "execution_diagnostics.csv", index=False)
    main_weekly.to_csv(root / "weekly_comparison.csv")
    return statistical_tests


def group(rank, count):
    return ceil(rank * count)


def outcome(row, start, stop, prices, stops, open_stops, delisting):
    code = row["code"]
    if delisting[code] <= start:
        return None, "delisted_at_entry"
    if (start.replace("-", ""), code) in stops or (start, code) in open_stops:
        return None, "entry_suspended"
    first = prices.quote(start, code)
    if not first:
        return None, "missing_entry"
    if start < delisting[code] <= stop:
        return -1.0, "delisting"
    if (stop.replace("-", ""), code) not in stops and (stop, code) not in open_stops:
        final = prices.quote(stop, code)
        if final:
            return final.adjusted_open / first.adjusted_open - 1, "open"
        return None, "missing_exit"
    for idx in range(prices.indices[stop] - 1, prices.indices[start] - 1, -1):
        day = prices.calendar[idx]
        if (day.replace("-", ""), code) not in stops:
            final = prices.quote(day, code)
            if final:
                return final.adjusted_close / first.adjusted_open - 1, "last_close"
    return None, "missing_exit"


def compare_factors(panel, root):
    by_date = defaultdict(list)
    for row in read_rows(panel / "monthly_factors.csv.gz"):
        if row["eligible"] == "1" and row["execution_date"]:
            by_date[row["execution_date"]].append(row)
    prices = Prices({row["code"] for rows in by_date.values() for row in rows})
    stops = confirmed_stops(prices)
    open_stops = opening_halts(prices.codes, OUTPUT)
    delisting = {row["code"]: row["exclusive_delist_date"] or "9999-12-31"
                 for row in read_rows(FREE_ROOT / "listing_intervals.csv")}
    ic_rows, groups, matrix, coverage = [], [], [], []
    dates = sorted(by_date)
    for start, stop in zip(dates, dates[1:]):
        rows = by_date[start]
        ranks = factor_scores(rows)
        # Size adjustment uses ten uncapped groups, independent of portfolio scores.
        size_rank = percentiles(rows, "size")
        design = [[1, ranks["bp"][row["code"]], ranks["size"][row["code"]]] for row in rows]
        ep = np.array([ranks["ep"][row["code"]] for row in rows])
        coefficients = np.linalg.lstsq(design, ep, rcond=None)[0]
        residuals = dict(zip((row["code"] for row in rows), ep - design @ coefficients))
        observed, counts = [], defaultdict(int)
        for row in rows:
            result, status = outcome(row, start, stop, prices, stops, open_stops, delisting)
            counts[status] += 1
            if result is not None:
                observed.append({**row, "outcome": result, "ep_residual": residuals[row["code"]]})
        n = len(observed)
        opening = {"signal_date": rows[0]["signal_date"], "entry": start, "exit": stop}
        coverage.append({**opening, "eligible": len(rows), "observed": n, **counts})
        if n < 100:
            raise ValueError(f"Factor test coverage too low on {start}")
        return_ranks = percentiles(observed, "outcome")
        result = {**opening, "n": n}
        for field in FACTORS:
            factor_ranks = percentiles(observed, field)
            result[field] = np.corrcoef(list(factor_ranks.values()),
                                        [return_ranks[code] for code in factor_ranks])[0, 1]
        ic_rows.append(result)
        size_buckets = defaultdict(list)
        grouped = defaultdict(list)
        for row in observed:
            code = row["code"]
            size_buckets[group(size_rank[code], 10)].append(row["outcome"])
            grouped[group(ranks["ep"][code], 5)].append(row["outcome"])
        mean_size = {label: np.mean(values) for label, values in size_buckets.items()}
        adjusted = defaultdict(list)
        for row in observed:
            code = row["code"]
            cell = (group(ranks["bp"][code], 5), group(ranks["roe"][code], 5))
            adjusted[cell].append(row["outcome"] - mean_size[group(size_rank[code], 10)])
        groups.extend({**opening, "group": label, "n": len(values), "return": np.mean(values)}
                      for label, values in sorted(grouped.items()))
        matrix.extend({**opening, "bp": bp, "roe": roe, "n": len(values), "adjusted_return": np.mean(values)}
                      for (bp, roe), values in sorted(adjusted.items()))
    ic = pd.DataFrame(ic_rows)
    ic.to_csv(root / "factor_ic.csv", index=False)
    pd.DataFrame(groups).to_csv(root / "ep_groups.csv", index=False)
    cells = pd.DataFrame(matrix)
    cells.to_csv(root / "bp_roe_groups.csv", index=False)
    p5f5 = cells.loc[(cells.bp == 5) & (cells.roe == 5)]
    period = np.where(p5f5.entry < "2021-01-01", "2018–2020", "2021–2024")
    p5f5.groupby(period).adjusted_return.agg(["count", "mean"]).rename_axis("period").to_csv(
        root / "p5f5_by_period.csv")
    tests = {f"P{bp}F{roe}": mean_hac(cell["adjusted_return"])
             for (bp, roe), cell in cells.groupby(["bp", "roe"])}
    pd.DataFrame(tests).T.rename_axis("cell").to_csv(root / "bp_roe_summary.csv")
    pd.DataFrame(coverage).fillna(0).to_csv(root / "factor_test_coverage.csv", index=False)
    description = pd.DataFrame({field: {"mean": ic[field].mean(), "sd": ic[field].std(ddof=1),
                                        "positive": (ic[field] > 0).mean(), "months": len(ic),
                                        "cumulative": ic[field].sum(),
                                        "hac_p": mean_hac(ic[field])["p"]} for field in FACTORS}).T
    description.rename_axis("factor").to_csv(root / "factor_ic_summary.csv")


def selection_profile(panel, root):
    """Summarize target lists before fills, using all eligible names for each ranking."""
    monthly = defaultdict(list)
    for row in read_rows(panel / "monthly_factors.csv.gz"):
        if row["eligible"] == "1" and row["execution_date"]:
            monthly[row["signal_date"]].append(row)
    picks = defaultdict(list)
    for target in read_rows(panel / "portfolio_targets.csv.gz"):
        picks[target["signal_date"]].append(target)
    if picks.keys() != monthly.keys():
        raise ValueError("Target months differ from executable signals")

    records = []
    for date, rows in monthly.items():
        scores = factor_scores(rows)
        profits = {row["code"]: float(row["single_quarter_profit_cny"]) for row in rows}
        for target in picks[date]:
            code, model = target["code"], target["model"]
            ranks = {key: values[code] for key, values in scores.items()}
            score = sum(ranks[k] for k in MODELS[model]) / len(MODELS[model])
            if not np.isclose(score, float(target["score"]), rtol=0, atol=1e-12):
                raise ValueError(f"Inconsistent score for {model}, {date}, {code}")
            cheap = group(ranks["bp"], 5) == 5
            profitability = group(ranks["roe"], 5)
            records.append(dict(model=model, **ranks, loss=profits[code] < 0,
                                p5f1=cheap and profitability == 1, p5f5=cheap and profitability == 5))
    grouped = pd.DataFrame(records).groupby("model")
    profile = grouped[["size", "bp", "ep", "roe"]].mean().add_suffix("_score")
    profile["selections"] = grouped.size()
    for field in ("loss", "p5f1", "p5f5"):
        profile[field + "_count"] = grouped[field].sum()
        profile[field + "_share"] = grouped[field].mean()
    profile.to_csv(root / "selection_profile.csv")
    return profile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel-dir", type=Path, default=PANEL_ROOT)
    parser.add_argument("--output-dir", type=Path, default=RESULTS)
    args = parser.parse_args()
    selection_profile(args.panel_dir, args.output_dir)
    tests = evaluate_accounts(args.output_dir)
    compare_factors(args.panel_dir, args.output_dir)
    factors = pd.read_csv(args.panel_dir / "monthly_factors.csv.gz", low_memory=False)
    targets = pd.read_csv(args.panel_dir / "portfolio_targets.csv.gz")
    joint = targets.merge(factors[["signal_date", "code", "market_cap_cny", "ep", "roe", "bp"]],
                          on=["signal_date", "code"], validate="many_to_one")
    joint.groupby(["model", "signal_date"])[["market_cap_cny", "ep", "roe", "bp"]].median().to_csv(
        args.output_dir / "target_exposures.csv")
    (args.output_dir / "statistics.json").write_text(json.dumps(tests, indent=2) + "\n")


if __name__ == "__main__":
    main()
