"""Build a traceable month-end factor panel and audit the separate execution inputs."""

import argparse
import csv
import json
import tarfile
from bisect import bisect_left, bisect_right
from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date
from math import isfinite
from pathlib import Path

from download_free_panel import ROOT, benchmark_days, last_day
from download_tushare_panel import (
    END, FREE_ROOT, OUTPUT as TUSHARE_ROOT, START, full_day_suspensions, read_rows, save_rows,
)


PANEL_ROOT = ROOT / "data/factor_panel_2018_2024"
PREFLIGHT_ROOT = ROOT / "data/preflight_checks"
MIN_LISTING_SESSIONS = 252
MAX_REPORT_LAG_QUARTERS = 3
CODE_CHANGES = {
    "001914.SZ": ("000043.SZ", "20191216"),
    "302132.SZ": ("300114.SZ", "20250217"),
}
FACTOR_FIELDS = (
    "signal_date,execution_date,code,exchange,list_date,listing_sessions,"
    "valuation_code,valuation_status,market_cap_cny,pb,size,bp,"
    "report_period,report_lag_quarters,profit_announced,equity_announced,profit_code,equity_code,"
    "single_quarter_profit_cny,parent_equity_cny,ep,roe,"
    "st_name,suspended_at_signal,eligible,exclusion_reasons"
)
EXECUTION_FIELDS = (
    "execution_date,code,exchange,limit_code,limit_status,pre_close,up_limit,down_limit,"
    "suspended,suspension_source"
)


def valid_number(value):
    if value in ("", None):
        return None
    numeric = float(value)
    return numeric if isfinite(numeric) else None


def compact_day(day):
    return day.replace("-", "")


def iso_day(day):
    return f"{day[:4]}-{day[4:6]}-{day[6:8]}"


class SecurityCodes:
    def __init__(self, free_root):
        mapping = read_rows(free_root / "dolt_bse_mapping/all.csv.gz")
        self.bse_old = {row["n_code"]: row["o_code"] for row in mapping}
        self.canonical = {row["o_code"]: row["n_code"] for row in mapping}
        self.canonical.update({old: new for new, (old, _) in CODE_CHANGES.items()})

    def normalize(self, code):
        return self.canonical.get(code, code)

    def preferred(self, code, day):
        if code in CODE_CHANGES:
            old, effective = CODE_CHANGES[code]
            return old if day < effective else code
        return self.bse_old.get(code, code)


def load_calendar(free_root):
    path = free_root / "reference/qlib_bin.tar.gz"
    with tarfile.open(path, "r|gz") as archive:
        for member in archive:
            if member.name.endswith("/calendars/day.txt"):
                calendar = archive.extractfile(member).read().decode().splitlines()
                days = [date.fromisoformat(day) for day in calendar]
                if days != sorted(set(days)):
                    raise ValueError("Archive calendar is duplicated or unordered")
                if [day for day in days if START <= day <= END] != benchmark_days(START, END):
                    raise ValueError("Archive and benchmark trading calendars disagree")
                return days
    raise ValueError("Missing price archive calendar")


def index_daily(rows, codes, day, value_fields):
    grouped = defaultdict(list)
    for row in rows:
        if row["trade_date"] != day:
            raise ValueError(f"Response date is not {day}")
        grouped[codes.normalize(row["ts_code"])].append(row)
    selected = {}
    for code, options in grouped.items():
        preferred = codes.preferred(code, day)
        preferred_rows = [row for row in options if row["ts_code"] == preferred]
        pool = preferred_rows or options
        values = {tuple(valid_number(row[key]) for key in value_fields) for row in pool}
        selected[code] = (pool[0], "available") if len(values) == 1 else (None, "conflicting_rows")
    return selected


def initial_financial_values(rows, value_field, release_field, disclosure, codes):
    grouped = defaultdict(list)
    for row in rows:
        value = valid_number(row[value_field])
        if row["update_flag"] != "0" or value is None or not row[release_field]:
            continue
        code = codes.normalize(row["ts_code"])
        released = max(row[release_field], row["ann_date"], disclosure.get(code, ""))
        grouped[code].append((value, released, row["ts_code"]))
    selected = {}
    for code, options in grouped.items():
        first_release = min(day for _, day, _ in options)
        preferred = codes.preferred(code, first_release)
        candidates = [entry for entry in options if entry[2] == preferred] or options
        if len({value for value, _, _ in candidates}) == 1:
            selected[code] = max(candidates, key=lambda entry: entry[1])
    return selected


def financial_pairs(tushare_root, codes):
    result = defaultdict(list)
    for path in sorted((tushare_root / "disclosure_date").glob("*.csv.gz"), reverse=True):
        period = path.name[:8]
        disclosure = defaultdict(str)
        for row in read_rows(path):
            code = codes.normalize(row["ts_code"])
            disclosure[code] = max(disclosure[code], row["actual_date"])
        profit = initial_financial_values(
            read_rows(tushare_root / "income_vip" / f"{period}_2.csv.gz"),
            "n_income_attr_p", "f_ann_date", disclosure, codes,
        )
        equity = initial_financial_values(
            read_rows(tushare_root / "balancesheet_vip" / path.name),
            "total_hldr_eqy_exc_min_int", "f_ann_date", disclosure, codes,
        )
        report_end = date.fromisoformat(iso_day(period))
        for code in profit.keys() & equity.keys():
            result[code].append((report_end, profit[code], equity[code]))
    return result


def confirmed_suspensions(tushare_root, codes):
    source = {key: "tushare" for key in full_day_suspensions(tushare_root, codes.canonical)}
    path = PREFLIGHT_ROOT / "baostock_residual_quote_probe.json"
    if path.exists():
        for probe in json.loads(path.read_text(encoding="utf-8")):
            code = codes.normalize(probe["code"])
            for row in probe.get("matched_rows", []):
                if row["tradestatus"] == "0":
                    source.setdefault((compact_day(row["date"]), code), "baostock")
    return source


def active_on(listings, day):
    return {
        row["code"]: row for row in listings
        if row["list_date"] <= day < (row["exclusive_delist_date"] or "9999-12-31")
    }


def completed_quarter(day):
    """Use the last calendar quarter-end at or before the signal date."""
    quarter = (day.month - 1) // 3
    end_month = 3 * (quarter + 1)
    end_day = monthrange(day.year, end_month)[1]
    return day.year * 4 + quarter - ((day.month, day.day) < (end_month, end_day))


def month_rows(day, execution, calendar, listings, valuation, st, known_stops, finance):
    day_key = day.strftime("%Y%m%d")
    end_index = bisect_right(calendar, day)
    recent_quarter = completed_quarter(day)
    for code, listing in sorted(listings.items()):
        row, valuation_status = valuation.get(code, (None, "absent"))
        cap = valid_number(row["total_mv"]) if row else None
        cap_cny = cap * 10000 if cap is not None and cap > 0 else None
        pb = valid_number(row["pb"]) if row else None
        period, profit, equity = next((
            entry for entry in finance.get(code, ())
            if 0 <= recent_quarter - completed_quarter(entry[0]) <= MAX_REPORT_LAG_QUARTERS
            and max(entry[1][1], entry[2][1]) < day_key
        ), (None, (None, "", ""), (None, "", "")))
        age = end_index - bisect_left(calendar, date.fromisoformat(listing["list_date"]))
        stopped = (day_key, code) in known_stops
        reasons = [
            reason for fail, reason in (
                (age < MIN_LISTING_SESSIONS, "listing_age"),
                (code in st, "risk_warning"),
                (stopped, "signal_suspension"),
                (valuation_status == "conflicting_rows", "valuation_conflict"),
                (cap_cny is None, "market_cap_missing"),
                (pb is None, "pb_missing"),
                (pb is not None and pb <= 0, "pb_non_positive"),
                (period is None, "verified_financial_pair_missing"),
                (equity[0] is not None and equity[0] <= 0, "reported_equity_non_positive"),
            ) if fail
        ]
        yield {
            "signal_date": day.isoformat(), "execution_date": execution, "code": code,
            "exchange": code.rsplit(".", 1)[1], "list_date": listing["list_date"],
            "listing_sessions": age, "valuation_code": row["ts_code"] if row else "",
            "valuation_status": valuation_status, "market_cap_cny": cap_cny, "pb": pb,
            "size": cap_cny, "bp": 1 / pb if pb is not None and pb > 0 else None,
            "report_period": period,
            "report_lag_quarters": recent_quarter - completed_quarter(period) if period else None,
            "profit_announced": iso_day(profit[1]) if profit[1] else "",
            "equity_announced": iso_day(equity[1]) if equity[1] else "",
            "profit_code": profit[2], "equity_code": equity[2],
            "single_quarter_profit_cny": profit[0], "parent_equity_cny": equity[0],
            "ep": 4 * profit[0] / cap_cny if cap_cny and profit[0] is not None else None,
            "roe": profit[0] / equity[0] if equity[0] is not None and equity[0] > 0 else None,
            "st_name": st.get(code, ""), "suspended_at_signal": int(stopped),
            "eligible": int(not reasons), "exclusion_reasons": "|".join(reasons),
        }


def limit_rows(day, listings, limits, known_stops):
    day_key = compact_day(day)
    for code in sorted(listings):
        row, status = limits.get(code, (None, "absent"))
        suspension = known_stops.get((day_key, code), "")
        up = valid_number(row["up_limit"]) if row else None
        down = valid_number(row["down_limit"]) if row else None
        if (code.endswith(".BJ") and day > "2021-11-15" and listings[code]["list_date"] == day
                and up == 99999.99 and down == 0):
            status = "no_price_limit"
        elif status == "available" and (up is None or down is None or up <= 0 or down <= 0):
            status = "missing_limit_value"
        yield {
            "execution_date": day, "code": code, "exchange": code.rsplit(".", 1)[1],
            "limit_code": row["ts_code"] if row else "", "limit_status": status,
            "pre_close": row["pre_close"] if row else "", "up_limit": up, "down_limit": down,
            "suspended": int(bool(suspension)), "suspension_source": suspension,
        }


def write_csv(path, fields, rows):
    temporary = path.with_suffix(".part")
    with temporary.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)


def build(tushare_root, free_root, out):
    calendar = load_calendar(free_root)
    codes = SecurityCodes(free_root)
    listings = read_rows(free_root / "listing_intervals.csv")
    finance = financial_pairs(tushare_root, codes)
    known_stops = confirmed_suspensions(tushare_root, codes)
    days = [day for day in calendar if START <= day <= END]
    following = dict(zip(days, days[1:]))
    signals, execution, coverage, exclusions, missing_limits = [], [], [], [], []
    for day in last_day(days, lambda value: (value.year, value.month)):
        key = day.strftime("%Y%m%d")
        next_day = following.get(day)
        active = active_on(listings, day.isoformat())
        val = index_daily(
            read_rows(tushare_root / "daily_basic" / f"{key}.csv.gz"),
            codes, key, ("total_mv", "pb"),
        )
        st_rows = read_rows(tushare_root / "stock_st" / f"{key}.csv.gz")
        if not st_rows or any(row["trade_date"] != key for row in st_rows):
            raise ValueError(f"Missing or invalid ST snapshot on {day}")
        st = {codes.normalize(row["ts_code"]): row["name"] for row in st_rows}
        month = list(month_rows(
            day, next_day.isoformat() if next_day else "", calendar, active,
            val, st, known_stops, finance,
        ))
        signals.extend(month)
        for exchange in ("SH", "SZ", "BJ"):
            group = [row for row in month if row["exchange"] == exchange]
            counts = Counter(reason for row in group for reason in row["exclusion_reasons"].split("|") if reason)
            coverage.append({
                "date": day.isoformat(), "exchange": exchange, "listed": len(group),
                "eligible": sum(row["eligible"] for row in group),
            })
            exclusions.extend({"date": day.isoformat(), "exchange": exchange, "reason": reason, "rows": count}
                              for reason, count in sorted(counts.items()))
        if next_day:
            day_key = next_day.strftime("%Y%m%d")
            limits = index_daily(
                read_rows(tushare_root / "stk_limit" / f"{day_key}.csv.gz"),
                codes, day_key, ("pre_close", "up_limit", "down_limit"),
            )
            day_rows = list(limit_rows(
                next_day.isoformat(), active_on(listings, next_day.isoformat()), limits, known_stops,
            ))
            execution.extend(day_rows)
            missing_limits.extend(
                row for row in day_rows if row["limit_status"] not in ("available", "no_price_limit")
            )
    summary = {
        "signal_dates": len({row["signal_date"] for row in signals}),
        "execution_dates": len({row["execution_date"] for row in execution}),
        "listed_stock_months": len(signals),
        "eligible_stock_months": sum(row["eligible"] for row in signals),
        "execution_rows": len(execution),
        "missing_limits": len(missing_limits),
        "missing_limits_confirmed_suspension": sum(row["suspended"] for row in missing_limits),
        "listing_day_without_price_limit": sum(row["limit_status"] == "no_price_limit" for row in execution),
        "known_stops": len(known_stops),
        "roe_formula": "single_quarter_profit_cny / parent_equity_cny",
        "minimum_listing_sessions": MIN_LISTING_SESSIONS,
        "maximum_report_lag_quarters": MAX_REPORT_LAG_QUARTERS,
    }
    out.mkdir(parents=True, exist_ok=True)
    save_rows(out / "monthly_factors.csv.gz", FACTOR_FIELDS, signals)
    save_rows(out / "execution_limits.csv.gz", EXECUTION_FIELDS, execution)
    write_csv(out / "monthly_coverage.csv", ("date", "exchange", "listed", "eligible"), coverage)
    write_csv(out / "monthly_exclusions.csv", ("date", "exchange", "reason", "rows"), exclusions)
    write_csv(out / "missing_execution_limits.csv", EXECUTION_FIELDS.split(","), missing_limits)
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tushare-dir", type=Path, default=TUSHARE_ROOT)
    parser.add_argument("--free-dir", type=Path, default=FREE_ROOT)
    parser.add_argument("--output-dir", type=Path, default=PANEL_ROOT)
    args = parser.parse_args()
    print(json.dumps(build(args.tushare_dir, args.free_dir, args.output_dir), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
