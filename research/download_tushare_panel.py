"""Download Tushare source tables over HTTPS and keep request-level provenance."""

import argparse
import csv
import gzip
import json
import time
from calendar import monthrange
from datetime import date, datetime, timezone
from pathlib import Path

import requests

from download_free_panel import ROOT, benchmark_days, last_day, quarter_ends
from tushare_auth import get_tushare_token


URL = "https://api.tushare.pro"
OUTPUT = ROOT / "data/tushare_panel_2018_2024"
FREE_ROOT = ROOT / "data/free_panel_2018_2024"
INCOME = "ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,n_income_attr_p,update_flag"
BALANCE = "ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,total_hldr_eqy_exc_min_int,update_flag"
VALUATION = "ts_code,trade_date,close,total_mv,pb,total_share"
DISCLOSURE = "ts_code,ann_date,end_date,actual_date,pre_date,modify_date"
SUSPENSION = "ts_code,trade_date,suspend_timing,suspend_type"
DAILY = "ts_code,trade_date,open,close,pre_close,vol"
ADJUSTMENT = "ts_code,trade_date,adj_factor"
ST = "ts_code,name,trade_date,type,type_name"
LIMIT = "ts_code,trade_date,pre_close,up_limit,down_limit"
START = date(2018, 1, 1)
END = date(2024, 12, 31)
EXECUTION_END = date(2025, 1, 7)


class TushareError(RuntimeError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


class Client:
    def __init__(self, token, log_path):
        self.token = token
        self.log_path = log_path
        self.session = requests.Session()
        self.last_request = 0

    def query(self, api, params, fields):
        for attempt in range(3):
            time.sleep(max(0, .5 - (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
            event = {
                "utc": datetime.now(timezone.utc).isoformat(),
                "url": URL, "api": api, "params": params, "fields": fields,
            }
            try:
                response = self.session.post(
                    URL, json={"api_name": api, "token": self.token, "params": params, "fields": fields},
                    timeout=(8, 35), allow_redirects=False,
                )
                event["http_status"] = response.status_code
                if response.status_code != 200:
                    raise requests.HTTPError(f"HTTP {response.status_code}")
                payload = response.json()
                code = payload.get("code")
                message = str(payload.get("msg") or "").replace(self.token, "[redacted]")
                event.update(code=code, message=message, request_id=payload.get("request_id"))
                if code != 0:
                    if any(word in message for word in ("每分钟", "频次", "访问太频繁")) and attempt < 2:
                        time.sleep(61)
                        continue
                    raise TushareError(code, message)
                data = payload.get("data") or {}
                columns = data.get("fields") or fields.split(",")
                if set(columns) != set(fields.split(",")) and data.get("items"):
                    raise ValueError(f"{api}: incomplete columns")
                rows = [dict(zip(columns, row, strict=True)) for row in data.get("items") or []]
                event["rows"] = len(rows)
                return rows
            except (requests.RequestException, ValueError) as error:
                event["error"] = f"{type(error).__name__}: {error}".replace(self.token, "[redacted]")
                if attempt == 2:
                    raise RuntimeError(event["error"]) from None
                time.sleep(2 ** attempt)
            finally:
                with self.log_path.open("a", encoding="utf-8") as log:
                    log.write(json.dumps(event, ensure_ascii=False) + "\n")
        raise RuntimeError(f"{api}: retry loop ended without a result")


def save_rows(target, fields, rows):
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".part")
    with gzip.open(temporary, "wt", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields.split(","))
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(target)


def read_rows(path):
    source = gzip.open if path.suffix == ".gz" else open
    with source(path, "rt", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def jobs():
    quarters = [day.strftime("%Y%m%d") for day in quarter_ends(START, END)]
    for quarter in reversed(quarters):
        yield "income_vip", f"{quarter}_2", {"period": quarter, "report_type": "2"}, INCOME
        yield "disclosure_date", quarter, {"end_date": quarter}, DISCLOSURE
        yield "balancesheet_vip", quarter, {"period": quarter, "report_type": "1"}, BALANCE
    days = benchmark_days(START, END)
    next_days = dict(zip(days, days[1:]))
    for day in last_day(days, lambda value: (value.year, value.month)):
        key = day.strftime("%Y%m%d")
        yield "daily_basic", key, {"trade_date": key}, VALUATION
        yield "stock_st", key, {"trade_date": key}, ST
        if day in next_days:
            execution = next_days[day].strftime("%Y%m%d")
            yield "stk_limit", execution, {"trade_date": execution}, LIMIT
    for year in range(START.year, EXECUTION_END.year + 1):
        for month in range(1, 13):
            start = date(year, month, 1)
            if start > EXECUTION_END:
                break
            end = min(date(year, month, monthrange(year, month)[1]), EXECUTION_END)
            yield "suspend_d", start.strftime("%Y%m"), {
                "start_date": start.strftime("%Y%m%d"), "end_date": end.strftime("%Y%m%d"),
            }, SUSPENSION


def paged_rows(client, api, params, fields, maximum):
    rows = client.query(api, {**params, "limit": maximum, "offset": 0}, fields)
    if len(rows) < maximum:
        return rows
    # Some endpoints return more than the requested limit. Advance past the actual response.
    previous = rows
    for _ in range(10):
        following = client.query(api, {**params, "limit": maximum, "offset": len(rows)}, fields)
        if following and following == previous:
            raise ValueError(f"{api}: endpoint ignored offset; full page may be incomplete")
        rows.extend(following)
        if len(following) < maximum:
            return rows
        previous = following
    raise ValueError(f"{api}: exceeded pagination limit")


def download(client, root):
    limits = {
        "income_vip": 5000, "disclosure_date": 6000, "balancesheet_vip": 5000,
        "daily_basic": 6000, "suspend_d": 5000, "stock_st": 1000, "stk_limit": 5800,
    }
    counters = {}
    failures = []
    disabled = set()
    for api, key, params, fields in jobs():
        if api in disabled:
            continue
        target = root / api / f"{key}.csv.gz"
        if target.exists():
            continue
        try:
            rows = paged_rows(client, api, params, fields, limits[api])
            save_rows(target, fields, rows)
        except TushareError as error:
            failures.append((api, key, str(error)))
            print(f"{api} {key}: {error.code} {error}", flush=True)
            if error.code == 40101:
                break
            if "权限" in str(error) or "积分" in str(error):
                disabled.add(api)
        except (RuntimeError, ValueError) as error:
            failures.append((api, key, str(error)))
            print(f"{api} {key}: {error}", flush=True)
        else:
            counters[api] = counters.get(api, 0) + 1
            if counters[api] % 10 == 0:
                print(f"{api}: {counters[api]} slices saved", flush=True)
    result = {"new_slices": counters, "disabled": sorted(disabled), "errors": failures}
    print(json.dumps(result, ensure_ascii=False), flush=True)
    (root / "download_status.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    if failures:
        raise SystemExit(f"Download incomplete. See {root / 'download_status.json'}")


def full_day_suspensions(root, aliases):
    suspended, resumed = set(), set()
    for path in (root / "suspend_d").glob("*.csv.gz"):
        for row in read_rows(path):
            code = aliases.get(row["ts_code"], row["ts_code"])
            key = row["trade_date"], code
            if row["suspend_type"] == "S" and not row["suspend_timing"]:
                suspended.add(key)
            if row["suspend_type"] == "R":
                resumed.add(key)
    return suspended - resumed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    args = parser.parse_args()
    root = args.output_dir
    root.mkdir(parents=True, exist_ok=True)
    client = Client(get_tushare_token(), root / "requests.jsonl")
    download(client, root)


if __name__ == "__main__":
    main()
