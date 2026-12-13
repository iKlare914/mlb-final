"""Check factor inputs, monthly targets and model ledgers."""

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from build_factor_panel import PANEL_ROOT
from rank_factor_portfolios import MODELS, POSITIONS, factor_scores
from run_backtest import RECOVERY, RESULTS


def validate_panels(panel):
    summary = json.loads((panel / "summary.json").read_text())
    f = pd.read_csv(panel / "monthly_factors.csv.gz", low_memory=False, keep_default_na=False)
    assert not f.duplicated(["signal_date", "code"]).any()
    assert len(f) == summary["listed_stock_months"]
    assert f.signal_date.nunique() == summary["signal_dates"] == 84
    e = f[f.eligible == 1]
    assert len(e) == summary["eligible_stock_months"]
    assert (e.profit_announced < e.signal_date).all() and (e.profit_announced != "").all()
    assert (e.equity_announced < e.signal_date).all() and (e.equity_announced != "").all()
    assert (e.listing_sessions.astype(int) >= 252).all()
    assert (e.report_lag_quarters.astype(int) >= 0).all() and (e.report_lag_quarters.astype(int) <= 3).all()
    profit = e.single_quarter_profit_cny.astype(float)
    assert np.allclose(e.ep.astype(float), 4 * profit / e.market_cap_cny.astype(float))
    assert np.allclose(e.roe.astype(float), profit / e.parent_equity_cny.astype(float))
    assert np.allclose(e.bp.astype(float), 1 / e.pb.astype(float))
    # Recheck the plateau and slope independently on the whole eligible universe.
    ranked = e[["signal_date", "code", "size", "bp", "ep", "roe"]].copy()
    cols = ["size", "bp", "ep", "roe"]
    ranked[cols] = ranked[cols].astype(float)
    monthly = ranked.groupby("signal_date")
    ascending = monthly["size"].rank(method="average")
    u = (ascending - 1) / (monthly["size"].transform("size") - 1)
    ranked["size"] = np.where(u <= .25, 1, (1 - u) / .75)
    ranked[cols[1:]] = monthly[cols[1:]].rank(pct=True)
    toy = [dict(code=str(i), size=x, bp=x, ep=x, roe=x) for i,x in enumerate([1,2,3,4,4,6,7,8,9])]
    toy_scores = factor_scores(toy)["size"]
    np.testing.assert_allclose([toy_scores[str(i)] for i in (0,1,2,3,4,5,8)],
                               [1,1,1,.5625/.75,.5625/.75,.375/.75,0])
    picks = pd.read_csv(panel / "portfolio_targets.csv.gz")
    for model, fields in MODELS.items():
        expected = ranked[list(fields)].mean(axis=1)
        joined = picks[picks.model == model].merge(ranked[["signal_date", "code"]].assign(expected=expected),
                                                    on=["signal_date", "code"], validate="one_to_one")
        np.testing.assert_allclose(joined.score, joined.expected, atol=1e-12, rtol=0)
        thresholds = expected.groupby(ranked.signal_date).nlargest(POSITIONS).groupby(level=0).min()
        assert (joined.score >= joined.signal_date.map(thresholds) - 1e-12).all()
    assert set(picks.model) == set(MODELS)
    assert not picks.duplicated(["signal_date", "model", "code"]).any()
    assert (picks.groupby(["execution_date", "model"]).size() == POSITIONS).all()
    assert np.allclose(picks.groupby(["execution_date", "model"]).target_weight.sum(), 1)
    assert (picks.execution_date > picks.signal_date).all()
    assert picks.execution_date.nunique() == summary["execution_dates"] == 83
    assert len(picks.merge(e[["signal_date", "code"]], how="inner", on=["signal_date", "code"],
                           validate="many_to_one")) == len(picks) == 9960
    assert summary["missing_limits"] == summary["missing_limits_confirmed_suspension"]
    return summary


def validate_accounts(root):
    weekly = pd.read_csv(root / "weekly_comparison.csv")
    assert len(weekly) == 354 == weekly.date.nunique()
    assert weekly.date.is_monotonic_increasing and weekly.date.iloc[-1] == "2024-12-31"
    assert len(pd.read_csv(root / "factor_ic.csv")) == 82
    assert len(pd.read_csv(root / "bp_roe_summary.csv")) == 25
    coverage = pd.read_csv(root / "factor_test_coverage.csv")
    excluded = coverage.eligible - coverage.observed
    assert (excluded == coverage.entry_suspended + coverage.delisted_at_entry).all()
    distinct_terminals = set()
    for scenario in RECOVERY:
        for model in MODELS:
            folder = root / scenario / model
            assert not (folder / "missing_held_quotes.csv").exists()
            week = pd.read_csv(folder / "weekly.csv")
            assert week.date.equals(weekly.date)
            assert np.allclose(week.cash + week.holdings, week.nav)
            assert (week.nav > 0).all() and (week.cash >= -1e-11).all()
            orders = pd.read_csv(folder / "orders.csv")
            replay = pd.read_csv(folder / "rebalances.csv")
            assert len(replay) == 83
            assert np.allclose(replay.nav_before - replay.fee, replay.nav_after)
            executable = orders.status.isin(["filled", "cash_scaled"])
            assert (orders.loc[~executable, "filled_value"] == 0).all()
            assert np.allclose(orders.fee, .0015 * orders.filled_value)
            assert np.allclose(replay.set_index("day").fee, orders.groupby("execution_date").fee.sum())
            terminal = pd.read_csv(folder / "terminal.csv")
            expected = terminal.prior_value if scenario == "last_value" else 0
            assert np.allclose(terminal.recognized_cash, expected)
            if scenario == "main":
                distinct_terminals.update(terminal.code)
    return len(distinct_terminals)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", type=Path, default=PANEL_ROOT)
    parser.add_argument("--results", type=Path, default=RESULTS)
    args = parser.parse_args()
    summary = validate_panels(args.panel)
    count = validate_accounts(args.results)
    profile = pd.read_csv(args.results / "selection_profile.csv", index_col="model")
    assert set(profile.index) == set(MODELS) and profile.index.is_unique
    assert (profile.selections == summary["execution_dates"] * POSITIONS).all()
    for field in ("loss", "p5f1", "p5f5"):
        share = profile[field + "_share"]
        assert share.between(0, 1).all()
        assert np.allclose(share, profile[field + "_count"] / profile.selections)
    assert (profile.p5f1_share + profile.p5f5_share <= 1).all()
    audit = {"panel": summary, "weekly_observations": 354, "factor_periods": 82, "account_scenarios": len(MODELS) * len(RECOVERY),
             "main_distinct_terminal_securities": count, "unresolved_daily_quotes_in_accounts": 0}
    result = json.dumps(audit, ensure_ascii=False, indent=2)
    (args.results / "acceptance.json").write_text(result + "\n", encoding="utf-8")
    print(result)


if __name__ == "__main__":
    main()
