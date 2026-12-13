"""复现 2018–2024 年 A 股多因子选股研究。"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

from research.tushare_auth import get_tushare_token

ROOT = Path(__file__).resolve().parent
SCRIPTS = ROOT / "research"


def run(script, *args, token=None):
    print(">>", script, *args, flush=True)
    env = dict(os.environ, PYTHONUTF8="1")
    env.pop("TUSHARE_TOKEN", None)
    if token:
        env["TUSHARE_TOKEN"] = token
    result = subprocess.run([sys.executable, SCRIPTS / script, *args], cwd=ROOT, env=env)
    if result.returncode:
        raise SystemExit(result.returncode)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", help="先下载原始数据，需要 Tushare 接口权限")
    parser.add_argument("--font", help="图表使用的中文字体名称")
    args = parser.parse_args()

    if args.download:
        token = get_tushare_token()
        for mode in ("benchmark", "exchange", "dolt", "archive", "sina"):
            run("download_free_panel.py", mode)
        run("download_tushare_panel.py", token=token)
        run("repair_execution_quotes.py", token=token)
    else:
        for name in (
            "free_panel_2018_2024/reference/qlib_bin.tar.gz",
            "tushare_panel_2018_2024/daily_basic/20180131.csv.gz",
            "preflight_checks/baostock_residual_quote_probe.json",
            "execution_quote_repairs/baostock_status.json",
        ):
            if not (ROOT / "data" / name).is_file():
                parser.error(f"缺少 data/{name}，请先运行 uv run python main.py --download")

    for script in (
        "check_free_panel.py",
        "build_factor_panel.py",
        "rank_factor_portfolios.py",
        "run_backtest.py",
        "analyze_study.py",
        "check_week_attribution.py",
    ):
        run(script)
    run("render_figures.py", *(["--font", args.font] if args.font else []))
    run("validate_study.py")


if __name__ == "__main__":
    main()
