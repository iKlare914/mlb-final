"""Download the benchmark, exchange references and historical quotes."""

import argparse
import csv
import gzip
import hashlib
import json
import time
from bisect import bisect_right
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests


ROOT = Path(__file__).resolve().parents[1]
BENCHMARK = ROOT / "data/free_panel_2018_2024/baostock_csi300_2018_2024.csv"
# Reuse benchmark data from earlier runs without moving the original file.
legacy = ROOT / "research/data_samples/data_retry_20261119" / BENCHMARK.name
if not BENCHMARK.exists() and legacy.exists():
    BENCHMARK = legacy

ARCHIVE_SHA256 = "78efd30b9f438918f90853de11f3496eac66a5cea00493233cde0ba5dc6d0b5b"
VALUE_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
RELEASE_URL = "https://github.com/chenditc/investment_data/releases/download/2026-11-18/"
DOLT_URL = "https://www.dolthub.com/api/v1alpha1/chenditc/investment_data/master"
SZSE_REPORT = "https://www.szse.cn/api/report/ShowReport"
SSE_STOCK_LIST = "https://query.sse.com.cn/sseQuery/commonQuery.do"
SSE_DELIST = "https://query.sse.com.cn/commonQuery.do"
SINA_DAILY = "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_/CN_MarketDataService.getKLineData"
SINA_FACTOR = "https://finance.sina.com.cn/realstock/company/{symbol}/hfq.js"


def benchmark_days(start, end):
    with BENCHMARK.open(encoding="utf-8-sig", newline="") as handle:
        return [
            day for row in csv.DictReader(handle)
            if start <= (day := date.fromisoformat(row["date"])) <= end
        ]


def download_benchmark(start, end):
    import baostock as bs

    login = bs.login()
    if login.error_code != "0":
        raise RuntimeError(f"BaoStock login failed: {login.error_msg}")
    fields = ("date", "code", "open", "close")
    try:
        result = bs.query_history_k_data_plus(
            "sh.000300", ",".join(fields), start_date=start.isoformat(), end_date=end.isoformat(),
            frequency="d", adjustflag="3",
        )
        rows = []
        while result.error_code == "0" and result.next():
            rows.append(result.get_row_data())
        if result.error_code != "0" or not rows:
            raise RuntimeError(f"BaoStock benchmark download failed: {result.error_msg}")
        if any(not row[2] or not row[3] for row in rows):
            raise ValueError("Benchmark open or close is missing")
    finally:
        bs.logout()
    BENCHMARK.parent.mkdir(parents=True, exist_ok=True)
    temporary = BENCHMARK.with_suffix(".part")
    with temporary.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(fields)
        writer.writerows(rows)
    temporary.replace(BENCHMARK)


def last_day(days, key):
    return list({key(day): day for day in days}.values())


def quarter_ends(start, end):
    # Include a year of prehistory for the first signal and the last report of the ending year.
    return [
        day for year in range(start.year - 1, end.year + 1)
        for month in (3, 6, 9, 12)
        if (day := date(year, month, monthrange(year, month)[1])) <= end
    ]


def http_json(url, params, log):
    for attempt in range(3):
        try:
            response = requests.get(url, params=params, timeout=(7, 22))
            log.append({"url": response.url, "http_status": response.status_code})
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as error:
            log.append({"request_error": str(error)})
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def write_rows(path, fields, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fields)
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)


def sina_price(code, start, end, log):
    number, exchange = code.lower().split(".")
    symbol = exchange + number
    params = {"symbol": symbol, "scale": 240, "ma": "no", "datalen": 1023}
    prices_response = requests.get(SINA_DAILY, params=params, timeout=(7, 18))
    factors_response = requests.get(SINA_FACTOR.format(symbol=symbol), timeout=(7, 18))
    for response in (prices_response, factors_response):
        log.append({"url": response.url, "http_status": response.status_code})
        response.raise_for_status()
    price_payload = prices_response.text.split("var _(", 1)[1].lstrip()
    factor_payload = factors_response.text.split("=", 1)[1].lstrip()
    raw, _ = json.JSONDecoder().raw_decode(price_payload)
    factors, _ = json.JSONDecoder().raw_decode(factor_payload)
    schedule = sorted((row["d"], float(row["f"])) for row in factors["data"])
    factor_dates = [day for day, _ in schedule]
    rows = []
    for row in raw:
        day = row["day"]
        if str(start) <= day <= str(end):
            idx = bisect_right(factor_dates, day) - 1
            if idx < 0 or schedule[idx][1] <= 0:
                raise ValueError(f"{code}: no valid adjustment factor on {day}")
            factor = schedule[idx][1]
            rows.append({
                "date": day, "open": row["open"], "close": row["close"], "volume": row["volume"],
                "adj_factor": factor, "adjusted_close": float(row["close"]) * factor,
            })
    if not rows or [r["date"] for r in rows] != sorted({r["date"] for r in rows}):
        raise ValueError(f"{code}: missing or duplicated Sina date keys")
    return list(rows[0]), rows


def dolt_query(sql, log):
    result = http_json(DOLT_URL, {"q": sql}, log)
    if result.get("query_execution_status") != "Success":
        raise ValueError(result.get("query_execution_message") or "DoltHub query failed")
    return result["rows"]


def dolt_table(table, key, condition, log):
    count = int(dolt_query(f"SELECT COUNT(*) AS n FROM {table} WHERE {condition}", log)[0]["n"])
    if not count:
        raise ValueError(f"{table}: no rows")
    rows = []
    while len(rows) < count:
        after = f" AND {key} > '{rows[-1][key]}'" if rows else ""
        sql = f"SELECT * FROM {table} WHERE {condition}{after} ORDER BY {key} LIMIT 500"
        page = dolt_query(sql, log)
        if not page:
            raise ValueError(f"{table}: received {len(rows)}, expected {count}")
        rows.extend(page)
    keys = [row[key] for row in rows]
    if len(rows) != count or len(set(keys)) != count:
        raise ValueError(f"{table}: count or key mismatch")
    return list(rows[0]), rows


def download_archive(root):
    reference = root / "reference"
    reference.mkdir(exist_ok=True)
    path = reference / "qlib_bin.tar.gz"
    source = path if path.exists() else path.with_suffix(".partial")
    if not path.exists():
        with requests.get(RELEASE_URL + path.name, timeout=(15, 45), stream=True) as response:
            response.raise_for_status()
            with source.open("wb") as handle:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    handle.write(chunk)
    with source.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != ARCHIVE_SHA256:
            raise ValueError(f"Unexpected checksum for {source}")
    if source != path:
        source.replace(path)
    print(f"{path}: {path.stat().st_size} verified bytes", flush=True)


def download_exchange_reference(root):
    reference = root / "reference"
    reference.mkdir(exist_ok=True)
    sh_params = {
        "sqlId": "COMMON_SSE_CP_GPJCTPZ_GPLB_GP_L", "isPagination": "true",
        "type": "inParams", "pageHelp.cacheSize": 1, "pageHelp.beginPage": 1,
        "pageHelp.pageSize": 10000, "pageHelp.pageNo": 1, "pageHelp.endPage": 1,
    }
    sh_headers = {"Referer": "https://www.sse.com.cn/assortment/stock/list/share/"}
    jobs = [
        ("sse_main.json", SSE_STOCK_LIST, {**sh_params, "STOCK_TYPE": "1", "COMPANY_STATUS": "2,4,5,7,8"}, sh_headers),
        ("sse_star.json", SSE_STOCK_LIST, {**sh_params, "STOCK_TYPE": "8", "COMPANY_STATUS": "2,4,5,7,8"}, sh_headers),
        ("sse_delist.json", SSE_DELIST, {**sh_params, "STOCK_TYPE": "1,8", "COMPANY_STATUS": "3"}, sh_headers),
        ("szse_list.xlsx", SZSE_REPORT, {"SHOWTYPE": "xlsx", "CATALOGID": "1110", "TABKEY": "tab1"}, {}),
        ("szse_delist.xlsx", SZSE_REPORT, {"SHOWTYPE": "xlsx", "CATALOGID": "1793_ssgs", "TABKEY": "tab2"}, {}),
    ]
    log = []
    for name, url, params, headers in jobs:
        path = reference / name
        if path.exists():
            continue
        response = requests.get(url, params=params, headers=headers, timeout=(7, 22))
        response.raise_for_status()
        if name.endswith(".json"):
            body = response.json()
            if not body.get("result") or len(body["result"]) != int(body["pageHelp"]["total"]):
                raise ValueError(f"{name}: listing response incomplete")
        elif not response.content.startswith(b"PK"):
            raise ValueError(f"{name}: expected an Excel workbook")
        path.write_bytes(response.content)
        log.append({"file": name, "url": response.url, "http_status": response.status_code})
    if log:
        (reference / "exchange_download.json").write_text(json.dumps(log, indent=2) + "\n")

    ipo = reference / "em_ipo_all.json"
    if not ipo.exists():
        params = {
            "reportName": "RPTA_APP_IPOAPPLY",
            "columns": "SECUCODE,SECURITY_CODE,LISTING_DATE,TRADE_MARKET,SECURITY_NAME_ABBR",
            "pageSize": 5000, "sortTypes": 1, "sortColumns": "SECUCODE",
            "source": "WEB", "client": "WEB",
        }
        rows, calls = [], []
        for page in range(1, 31):
            body = http_json(VALUE_URL, {**params, "pageNumber": page}, calls)
            result = body.get("result") or {}
            if not body.get("success") or not result.get("data"):
                raise ValueError(f"IPO list page {page}: {body.get('message')}")
            rows.extend(result["data"])
            calls[-1]["rows"] = len(result["data"])
            if page == result["pages"]:
                break
        if len(rows) != result["count"]:
            raise ValueError("IPO listing response incomplete")
        ipo.write_text(json.dumps({"requests": calls, "rows": rows}, ensure_ascii=False) + "\n")


def run_job(root, family, name, fetch, args):
    path = root / family / f"{name}.csv.gz"
    if path.exists():
        return None
    item = {
        "family": family, "key": name, "utc": datetime.now(timezone.utc).isoformat(),
        "file": str(path.relative_to(root)), "requests": [],
    }
    try:
        fields, rows = fetch(*args, item["requests"])
        if not rows:
            raise ValueError("no records")
        write_rows(path, fields, rows)
        item["rows"] = len(rows)
    except Exception as error:
        item["error"] = f"{type(error).__name__}: {error}"
    return item


def save_progress(root, mode, results):
    saved = errors = 0
    with (root / f"{mode}.jsonl").open("a", encoding="utf-8") as handle:
        for item in results:
            if item is None:
                continue
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")
            handle.flush()
            if "error" in item:
                errors += 1
            else:
                saved += 1
            if (saved + errors) % 25 == 0:
                print(f"{mode}: {saved} saved, {errors} failed", flush=True)
    print(f"{mode}: {saved} saved, {errors} failed", flush=True)
    if errors:
        raise SystemExit(f"Download incomplete. See {root / (mode + '.jsonl')}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("benchmark", "sina", "dolt", "archive", "exchange"))
    parser.add_argument("--output-dir", type=Path, default=ROOT / "data/free_panel_2018_2024")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2018, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2024, 12, 31))
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    root = args.output_dir
    root.mkdir(parents=True, exist_ok=True)
    if args.mode == "benchmark":
        if not BENCHMARK.exists():
            download_benchmark(args.start, args.end)
        return
    if args.mode == "archive":
        download_archive(root)
        return
    if args.mode == "exchange":
        download_exchange_reference(root)
        return
    if args.mode == "dolt":
        job = run_job(root, "dolt_bse_mapping", "all", dolt_table, ("ts_bse_mapping", "o_code", "1=1"))
        save_progress(root, args.mode, [job])
        return

    plan = json.loads(Path(__file__).with_name("quote_checks.json").read_text(encoding="utf-8"))
    jobs = (
        ("sina_price", code, sina_price, (code, args.start, args.end + timedelta(days=7)))
        for code in plan["sina_codes"]
    )
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        save_progress(root, args.mode, pool.map(lambda job: run_job(root, *job), jobs))


if __name__ == "__main__":
    main()
