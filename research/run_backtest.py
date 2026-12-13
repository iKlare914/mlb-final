"""Simulate scheduled open-to-open rebalances and retain a weekly capital ledger."""

import argparse
import csv
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from math import isclose
from pathlib import Path
from statistics import median

from build_factor_panel import PANEL_ROOT, SecurityCodes, confirmed_suspensions
from check_free_panel import archive_series, quote_at, supplemental_prices
from download_free_panel import BENCHMARK, ROOT
from download_tushare_panel import FREE_ROOT, OUTPUT, read_rows
from rank_factor_portfolios import MODELS


RESULTS = ROOT / "outputs/final"
REPAIRS = ROOT / "data/execution_quote_repairs"
END_DATE = "2024-12-31"
EPSILON = 1e-12
FEE = .0015
RECOVERY = {"main": 0, "last_value": 1}


@dataclass(frozen=True)
class Quote:
    open: float
    close: float
    adjusted_close: float
    source: str

    @property
    def adjusted_open(self):
        return self.adjusted_close * self.open / self.close


class Prices:
    def __init__(self, code_set, free_dir=FREE_ROOT):
        self.codes = SecurityCodes(free_dir)
        calendar, self.series = archive_series(
            free_dir / "reference/qlib_bin.tar.gz", code_set, self.codes.canonical,
        )
        self.calendar = calendar
        self.indices = {day: idx for idx, day in enumerate(calendar)}
        self.identities = defaultdict(list)
        for old, new in self.codes.canonical.items():
            self.identities[new].append(old)
        self.sina = supplemental_prices(free_dir)
        self.sina_scales = {}
        for code, days in self.sina.items():
            overlaps = []
            for day, (_, close, adj) in days.items():
                if day not in self.indices:
                    continue
                archived = self.archive_quote(day, code)
                if archived and abs(archived.close - close) < .011:
                    overlaps.append(archived.adjusted_close / adj)
            if overlaps and max(overlaps) / min(overlaps) <= 1.005:
                self.sina_scales[code] = median(overlaps)
            elif not any(alias in self.series for alias in (code, *self.identities[code])):
                self.sina_scales[code] = 1.0
        self.repairs = self.repaired_quotes()

    def repaired_quotes(self):
        candidates = defaultdict(dict)
        for path in sorted(REPAIRS.glob("daily_*.csv.gz")):
            day = path.name[6:14]
            iso = f"{day[:4]}-{day[4:6]}-{day[6:]}"
            factors = {row["ts_code"]: float(row["adj_factor"])
                       for row in read_rows(REPAIRS / f"adj_factor_{day}.csv.gz") if row["adj_factor"]}
            for row in read_rows(path):
                raw_code = row["ts_code"]
                if raw_code in factors and row["open"] and row["close"] and float(row["close"]) > 0:
                    code = self.codes.normalize(raw_code)
                    candidates[code][iso] = (float(row["open"]), float(row["close"]),
                                             float(row["close"]) * factors[raw_code])
        accepted = {}
        for code, quotes in candidates.items():
            anchors = []
            for day, (_, closing, adjusted) in quotes.items():
                base = self.archive_quote(day, code)
                if base and abs(base.close - closing) < .011:
                    anchors.append(base.adjusted_close / adjusted)
            if len(anchors) >= 2 and max(anchors)/min(anchors) < 1.005:
                scale = median(anchors)
                for day, (opening, closing, adjusted) in quotes.items():
                    accepted[day, code] = Quote(opening, closing, adjusted * scale, f"tushare_aligned:{code}")
        return accepted

    def archive_quote(self, day, code):
        preferred = self.codes.preferred(code, day.replace("-", ""))
        for alias in dict.fromkeys((preferred, code, *self.identities[code])):
            values = quote_at(self.series, (alias,), self.indices[day])
            if values:
                return Quote(*values, f"qlib:{alias}")
        return None

    def quote(self, day, code):
        archived = self.archive_quote(day, code)
        if archived:
            return archived
        extras = self.sina.get(code, {}).get(day)
        if extras and code in self.sina_scales:
            opening, closing, adjusted = extras
            return Quote(opening, closing, adjusted * self.sina_scales[code], f"sina:{code}")
        return self.repairs.get((day, code))


def confirmed_stops(price_source):
    stops = confirmed_suspensions(OUTPUT, price_source.codes)
    path = REPAIRS / "baostock_status.json"
    if path.exists():
        for case in json.loads(path.read_text(encoding="utf-8")):
            if any(row["tradestatus"] == "0" for row in case["rows"]):
                stops.setdefault((case["day"].replace("-", ""), case["code"]), "baostock")
    return stops


@dataclass
class Account:
    cash: float = 1.0
    units: dict = field(default_factory=dict)
    marks: dict = field(default_factory=dict)

    def value(self):
        return self.cash + sum(units * self.marks[code][0] for code, units in self.units.items())

    def order(self, day, code, gross, quote, fee):
        units = self.units.get(code, 0.0) + gross / quote.adjusted_open
        if units < -EPSILON:
            raise ValueError(f"Trading exceeded available holdings on {day}, {code}")
        if units <= EPSILON:
            self.units.pop(code, None)
        else:
            self.units[code] = units
            self.marks[code] = (quote.adjusted_open, quote.source)
        self.cash -= gross + abs(gross) * fee


def csv_output(path, rows):
    if not rows:
        return
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def opening_halts(codes, root):
    result = set()
    for path in sorted((root / "suspend_d").glob("*.csv.gz")):
        for row in read_rows(path):
            if row["suspend_type"] != "S":
                continue
            intervals = row["suspend_timing"].split(",") if row["suspend_timing"] else []
            if any(interval.split("-")[0] <= "09:30" < interval.split("-")[-1]
                   for interval in intervals):
                date = row["trade_date"]
                result.add((f"{date[:4]}-{date[4:6]}-{date[6:]}", codes.normalize(row["ts_code"])))
    return result


def check_source(day, code, old, quote):
    if old and old[1] != quote.source:
        return {"day": day, "code": code, "kind": "price_source_changed",
                "prior_source": old[1], "current_source": quote.source}
    return None


def rebalance(account, day, weights, signed_fee, quotations, limits, paused, events):
    orders = []
    before = account.value()
    for code in sorted(account.units.keys() | weights.keys()):
        quote = quotations.get(code)
        current = account.units.get(code, 0) * account.marks.get(code, (0, ""))[0]
        desired = weights.get(code, 0) * before - current
        if abs(desired) < EPSILON:
            continue
        operator = "buy" if desired > 0 else "sell"
        limit = limits.get((day, code))
        reason = ""
        if code in paused:
            reason = "suspended_at_open"
        elif limit is None:
            reason = "outside_listed_universe"
        elif quote is None:
            reason = "opening_quote_missing"
        elif limit["limit_status"] == "available":
            up, down = float(limit["up_limit"]), float(limit["down_limit"])
            if quote.open > up + .011 or quote.open < down - .011:
                reason = "quote_inconsistent_with_limit"
            elif operator == "buy" and quote.open >= up - .0001:
                reason = "opened_at_upper_limit"
            elif operator == "sell" and quote.open <= down + .0001:
                reason = "opened_at_lower_limit"
        elif limit["limit_status"] != "no_price_limit":
            reason = "limit_unavailable"
        orders.append((code, desired, operator, reason, quote))

    accepted_sales = [order for order in orders if order[2] == "sell" and not order[3]]
    accepted_buys = [order for order in orders if order[2] == "buy" and not order[3]]
    filled = {}
    for code, gross, _, _, quote in accepted_sales:
        account.order(day, code, gross, quote, signed_fee)
        filled[code] = gross
    demand = sum(order[1] * (1 + signed_fee) for order in accepted_buys)
    scale = min(1.0, max(account.cash, 0) / demand) if demand else 1.0
    for code, requested, _, _, quote in accepted_buys:
        if scale > EPSILON:
            gross = requested * scale
            account.order(day, code, gross, quote, signed_fee)
            filled[code] = gross
    transaction_cost = sum(abs(gross) * signed_fee for gross in filled.values())
    after = account.value()
    if account.cash < -EPSILON or not isclose(after, before - transaction_cost, abs_tol=1e-10):
        raise ValueError(f"Rebalance value check failed on {day}")
    for code, requested, operator, reason, quote in orders:
        amount = filled.get(code, 0.0)
        events["orders"].append({
            "execution_date": day, "code": code, "side": operator, "requested_value": abs(requested),
            "filled_value": abs(amount), "raw_open": quote.open if quote else None,
            "adjusted_open": quote.adjusted_open if quote else None,
            "price_source": quote.source if quote else "", "fee": abs(amount) * signed_fee,
            "status": reason or ("cash_scaled" if abs(amount) + EPSILON < abs(requested) else "filled"),
        })
    events["rebalances"].append({
        "day": day, "nav_before": before, "nav_after": after, "fee": transaction_cost,
        "turnover_two_sided": sum(abs(gross) for gross in filled.values()) / before,
        "cash": account.cash, "positions": len(account.units),
    })


def run(weights, prices, market, fee, terminal_fraction, execution, last_listing, stops, open_stops):
    account = Account()
    events = defaultdict(list)
    first = min(weights)
    days = [day for day in prices.calendar if first <= day <= END_DATE]
    if days != [day for day in market if first <= day <= END_DATE]:
        raise ValueError("Benchmark trading dates disagree")
    anchor = float(market[first]["open"])
    week_days = {}
    for day in days:
        week_days[date.fromisoformat(day).isocalendar()[:2]] = day
    week_ends = set(week_days.values())
    for day in days:
        for code in sorted(tuple(account.units)):
            if day >= last_listing[code]:
                prior = account.units.pop(code) * account.marks[code][0]
                recovered = prior * terminal_fraction
                account.cash += recovered
                events["terminal"].append({
                    "day": day, "code": code, "prior_value": prior, "recognized_cash": recovered,
                    "recovery_fraction": terminal_fraction,
                })
        day_key = day.replace("-", "")
        holding = account.units.keys() | weights.get(day, {}).keys()
        paused = {code for code in holding if (day_key, code) in stops or (day, code) in open_stops}
        quotes = {code: prices.quote(day, code) for code in holding}
        if day in weights:
            for code in account.units:
                quote = quotes[code]
                if quote and code not in paused:
                    switched = check_source(day, code, account.marks.get(code), quote)
                    if switched:
                        events["source_changes"].append(switched)
                    account.marks[code] = (quote.adjusted_open, quote.source)
            rebalance(account, day, weights[day], fee, quotes, execution, paused, events)
        for code in account.units:
            quote = quotes.get(code) or prices.quote(day, code)
            if (day_key, code) in stops:
                continue
            if quote:
                switched = check_source(day, code, account.marks.get(code), quote)
                if switched:
                    events["source_changes"].append(switched)
                account.marks[code] = (quote.adjusted_close, quote.source)
            else:
                events["missing_held_quotes"].append({
                    "day": day, "code": code, "value_at_prior_mark": account.units[code] * account.marks[code][0],
                })
        if day in week_ends:
            events["weekly"].append({
                "date": day, "nav": account.value(), "csi300": float(market[day]["close"]) / anchor,
                "cash": account.cash, "holdings": account.value() - account.cash, "positions": len(account.units),
            })
    return events


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel-dir", type=Path, default=PANEL_ROOT)
    parser.add_argument("--output-dir", type=Path, default=RESULTS)
    args = parser.parse_args()
    targets = read_rows(args.panel_dir / "portfolio_targets.csv.gz")
    weights = {model: defaultdict(dict) for model in MODELS}
    for row in targets:
        weights[row["model"]][row["execution_date"]][row["code"]] = float(row["target_weight"])
    prices = Prices({row["code"] for row in targets})
    stops = confirmed_stops(prices)
    open_stops = opening_halts(prices.codes, OUTPUT)
    last_listing = {row["code"]: row["exclusive_delist_date"] or "9999-12-31"
                    for row in read_rows(FREE_ROOT / "listing_intervals.csv")}
    execution = {(row["execution_date"], row["code"]): row
                 for row in read_rows(args.panel_dir / "execution_limits.csv.gz")}
    market = {row["date"]: row for row in read_rows(BENCHMARK)}
    for label, terminal_fraction in RECOVERY.items():
        for model, weight in weights.items():
            events = run(weight, prices, market, FEE, terminal_fraction, execution, last_listing, stops, open_stops)
            target = args.output_dir / label / model
            target.mkdir(parents=True, exist_ok=True)
            for name in ("orders", "rebalances", "weekly", "terminal", "source_changes", "missing_held_quotes"):
                path = target / f"{name}.csv"
                if events[name]:
                    csv_output(path, events[name])
                elif path.exists():
                    path.unlink()
            print(label, model, json.dumps({name: len(rows) for name, rows in events.items()}), flush=True)


if __name__ == "__main__":
    main()
