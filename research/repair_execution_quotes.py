"""Recreate the targeted status checks and the cross-vendor quote repairs."""

import argparse
import json
from pathlib import Path

import baostock as bs

from build_factor_panel import PREFLIGHT_ROOT, SecurityCodes
from download_tushare_panel import ADJUSTMENT, DAILY, FREE_ROOT, Client, save_rows
from run_backtest import REPAIRS
from tushare_auth import get_tushare_token


def query_status(code, days):
    symbol, exchange = code.split(".")
    fields = ("date", "code", "open", "close", "volume", "tradestatus", "isST")
    rs = bs.query_history_k_data_plus(
        f"{exchange.lower()}.{symbol}", ",".join(fields), start_date=min(days), end_date=max(days),
        frequency="d", adjustflag="3",
    )
    rows = []
    requested = set(days)
    while rs.error_code == "0" and rs.next():
        row = dict(zip(fields, rs.get_row_data()))
        if row["date"] in requested:
            rows.append(row)
    if rs.error_code != "0":
        raise RuntimeError(f"{code}: {rs.error_msg}")
    return rows


def write_json(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".part")
    temp.write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n")
    temp.replace(path)


def fetch_status(plan):
    residual = PREFLIGHT_ROOT / "baostock_residual_quote_probe.json"
    terminal = REPAIRS / "baostock_status.json"
    if residual.exists() and terminal.exists():
        return
    login = bs.login()
    if login.error_code != "0":
        raise RuntimeError(login.error_msg)
    try:
        if not residual.exists():
            write_json(residual, [{"code": code, "matched_rows": query_status(code, dates)}
                                  for code, dates in plan["residual"].items()])
        if not terminal.exists():
            write_json(terminal, [{**case, "rows": query_status(case["code"], [case["day"]])}
                                  for case in plan["terminal"]])
    finally:
        bs.logout()


def fetch_quotes(plan):
    client = Client(get_tushare_token(), REPAIRS / "requests.jsonl")
    codes = SecurityCodes(FREE_ROOT)
    targets = {codes.normalize(code) for code in plan["north_codes"]}
    for day in ("20240625", "20240626", "20240627"):
        for api, fields in (("daily", DAILY), ("adj_factor", ADJUSTMENT)):
            path = REPAIRS / f"{api}_{day}.csv.gz"
            if not path.exists():
                rows = client.query(api, {"trade_date": day}, fields)
                save_rows(path, fields, [r for r in rows if codes.normalize(r["ts_code"]) in targets])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("status", "quotes", "all"), default="all", nargs="?")
    mode = parser.parse_args().mode
    plan = json.loads(Path(__file__).with_name("quote_checks.json").read_text())
    REPAIRS.mkdir(parents=True, exist_ok=True)
    if mode in ("status", "all"):
        fetch_status(plan)
    if mode in ("quotes", "all"):
        fetch_quotes(plan)


if __name__ == "__main__":
    main()
