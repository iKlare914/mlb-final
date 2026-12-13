"""Rank a common month-end universe for the three planned portfolio specifications."""

import argparse
from collections import defaultdict
from itertools import groupby
from pathlib import Path

from build_factor_panel import PANEL_ROOT
from download_tushare_panel import read_rows, save_rows


MODELS = {
    "size_bp": ("size", "bp"),
    "size_bp_ep": ("size", "bp", "ep"),
    "size_bp_ep_roe": ("size", "bp", "ep", "roe"),
}
POSITIONS = 40
FIELDS = "signal_date,execution_date,model,position_rank,code,score,target_weight"


def average_ranks(rows, field):
    direction = -1 if field == "size" else 1
    ordered = sorted((direction * float(row[field]), row["code"]) for row in rows)
    ranks = {}
    seen = 0
    for _, tied in groupby(ordered, key=lambda entry: entry[0]):
        codes = [code for _, code in tied]
        average_rank = seen + (len(codes) + 1) / 2
        ranks.update(dict.fromkeys(codes, average_rank))
        seen += len(codes)
    return ranks


def percentiles(rows, field):
    return {code: rank / len(rows) for code, rank in average_ranks(rows, field).items()}


def score_size(p):
    """Ascending size percentile. Ties use their average rank."""
    return min(1.0, (1 - p) / .75)


def factor_scores(rows):
    """Use an endpoint-normalized ascending size rank, before applying the 25% cap."""
    n = len(rows)
    if n < 2:
        raise ValueError("Size scoring requires at least two stocks")
    scores = {k: percentiles(rows, k) for k in ("bp", "ep", "roe")}
    # For a descending average rank r, n - r is the zero-based ascending rank.
    scores["size"] = {code: score_size((n - rank) / (n - 1))
                      for code, rank in average_ranks(rows, "size").items()}
    return scores


def targets(panel):
    eligible = defaultdict(list)
    for row in panel:
        if row["eligible"] == "1" and row["execution_date"]:
            eligible[row["signal_date"]].append(row)
    for signal, rows in sorted(eligible.items()):
        execution_days = {row["execution_date"] for row in rows}
        if len(execution_days) != 1 or len({row["code"] for row in rows}) != len(rows):
            raise ValueError(f"Incorrect signal or execution keys on {signal}")
        if len(rows) < POSITIONS:
            raise ValueError(f"Insufficient eligible candidates on {signal}")
        execution_day = execution_days.pop()
        ranks = factor_scores(rows)
        for model, fields in MODELS.items():
            scores = [(sum(ranks[field][row["code"]] for field in fields) / len(fields), row["code"])
                      for row in rows]
            ordered = sorted(scores, key=lambda entry: (-entry[0], entry[1]))
            for rank, (score, code) in enumerate(ordered[:POSITIONS], start=1):
                yield {
                    "signal_date": signal, "execution_date": execution_day, "model": model,
                    "position_rank": rank, "code": code, "score": score, "target_weight": 1 / POSITIONS,
                }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel-dir", type=Path, default=PANEL_ROOT)
    root = parser.parse_args().panel_dir
    result = list(targets(read_rows(root / "monthly_factors.csv.gz")))
    save_rows(root / "portfolio_targets.csv.gz", FIELDS, result)
    print(f"{len(result)} target positions on {len({r['execution_date'] for r in result})} execution dates")


if __name__ == "__main__":
    main()
