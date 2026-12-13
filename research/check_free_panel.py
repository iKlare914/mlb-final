"""Build historical listing intervals and read adjusted stock prices."""

import argparse
import csv
import gzip
import json
import sys
import tarfile
from array import array
from bisect import bisect_right
from collections import defaultdict
from datetime import date
from math import isfinite
from pathlib import Path

from openpyxl import load_workbook

from download_free_panel import ROOT, benchmark_days


BEGIN = "2018-01-01"
END = "2024-12-31"
BSE_OPEN = "2021-11-15"
BSE_TRANSFERS = {
    "832317.BJ": "2022-04-26",
    "833874.BJ": "2022-07-18",
    "833994.BJ": "2022-07-25",
}


def read_csv(path):
    with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def write_csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def date_string(value):
    text = str(value or "").strip()[:10]
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text if len(text) == 10 else ""


def excel_rows(path):
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = book.active
        sheet.reset_dimensions()
        rows = sheet.values
        header = next(rows)
        yield from (dict(zip(header, row)) for row in rows)
    finally:
        book.close()


def load_listings(root):
    codes = {
        row["o_code"]: row["n_code"]
        for row in read_csv(root / "dolt_bse_mapping/all.csv.gz")
    }
    listings = defaultdict(set)

    def register(code, start, end):
        end = end or "9999-12-31"
        if not start:
            raise ValueError(f"{code}: missing listing date")
        if start <= END and BEGIN < end:
            listings[codes.get(code, code)].add((start, end))

    sources = root / "reference"
    for filename in ("sse_main", "sse_star", "sse_delist"):
        data = json.loads((sources / f"{filename}.json").read_text())
        if len(data["result"]) != data["pageHelp"]["total"]:
            raise ValueError(f"{filename}: partial response")
        for row in data["result"]:
            code = row["A_STOCK_CODE"]
            if len(code) == 6 and code.isdigit() and not code.startswith("689"):
                register(code + ".SH", date_string(row["LIST_DATE"]), date_string(row["DELIST_DATE"]))

    for row in excel_rows(sources / "szse_list.xlsx"):
        code = str(row.get("A股代码") or "").strip()
        if code.isdigit():
            register(code.zfill(6) + ".SZ", date_string(row.get("A股上市日期")), None)
    for row in excel_rows(sources / "szse_delist.xlsx"):
        code = str(row.get("证券代码") or "").strip().zfill(6)
        if code.startswith(("00", "30")):
            register(code + ".SZ", date_string(row.get("上市日期")), date_string(row.get("终止上市日期")))

    for row in json.loads((sources / "em_ipo_all.json").read_text())["rows"]:
        code = row["SECUCODE"] or ""
        start = date_string(row["LISTING_DATE"])
        if code.endswith(".BJ") and start:
            register(code, max(start, BSE_OPEN), BSE_TRANSFERS.get(code))
    return codes, listings


def archive_series(path, listings, aliases):
    series = defaultdict(dict)
    calendar = None
    with tarfile.open(path, "r|gz") as archive:
        for member in archive:
            parts = member.name.split("/")
            if member.name.endswith("/calendars/day.txt"):
                calendar = archive.extractfile(member).read().decode().splitlines()
            if len(parts) != 4 or parts[1] != "features":
                continue
            field = parts[3].split(".")[0]
            if field not in ("open", "close", "factor", "adjclose"):
                continue
            symbol = parts[2].upper()
            code = f"{symbol[2:]}.{symbol[:2]}"
            if aliases.get(code, code) not in listings:
                continue
            values = array("f")
            values.frombytes(archive.extractfile(member).read())
            if sys.byteorder != "little":
                values.byteswap()
            series[code][field] = values
    if not calendar or not series:
        raise ValueError("archive calendar or stock features are missing")
    expected = [str(day) for day in benchmark_days(date.fromisoformat(BEGIN), date.fromisoformat(END))]
    if [day for day in calendar if BEGIN <= day <= END] != expected:
        raise ValueError("archive and benchmark trading calendars disagree")
    return calendar, series


def value_at(values, day_index):
    offset = day_index - int(values[0]) + 1
    value = values[offset] if 0 < offset < len(values) else None
    return value if value is not None and isfinite(value) and value > 0 else None


def quote_at(series, codes, day_index):
    for code in codes:
        columns = series.get(code)
        if columns and all(name in columns for name in ("open", "close", "factor", "adjclose")):
            entry = {name: value_at(values, day_index) for name, values in columns.items()}
            if all(entry.values()):
                factor = entry["factor"]
                return entry["open"] / factor, entry["close"] / factor, entry["adjclose"]
    return None


def supplemental_prices(root):
    return {
        path.name.removesuffix(".csv.gz"): {
            row["date"]: tuple(float(row[field]) for field in ("open", "close", "adjusted_close"))
            for row in read_csv(path)
        }
        for path in (root / "sina_price").glob("*.csv.gz")
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data/free_panel_2018_2024")
    args = parser.parse_args()
    root = args.data_dir
    _, listings = load_listings(root)
    write_csv(root / "listing_intervals.csv", [
        {"code": code, "list_date": start, "exclusive_delist_date": "" if end == "9999-12-31" else end}
        for code, intervals in sorted(listings.items()) for start, end in sorted(intervals)
    ])


if __name__ == "__main__":
    main()
