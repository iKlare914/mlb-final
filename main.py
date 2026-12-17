"""复现 2018–2024 年 A 股多因子选股研究。"""

import argparse
import csv
import json
import os
import subprocess
import sys
from pathlib import Path

from research.tushare_auth import get_tushare_token

ROOT = Path(__file__).resolve().parent
SCRIPTS = ROOT / "research"


def run(script, *args, token=None, verbose=True):
    if verbose:
        print(">>", script, *args, flush=True)
    env = dict(os.environ, PYTHONUTF8="1")
    env.pop("TUSHARE_TOKEN", None)
    if token:
        env["TUSHARE_TOKEN"] = token
    if not verbose and script == "check_free_panel.py":
        env.setdefault(
            "PYTHONWARNINGS",
            "ignore:Workbook contains no default style:UserWarning:openpyxl.styles.stylesheet",
        )
    result = subprocess.run(
        [sys.executable, SCRIPTS / script, *args],
        cwd=ROOT,
        env=env,
        stdout=None if verbose else subprocess.PIPE,
        encoding="utf-8",
    )
    if result.returncode:
        if result.stdout:
            print(result.stdout, end="", file=sys.stderr)
        print(f"复现中止，{script} 运行失败（退出码 {result.returncode}）。", file=sys.stderr)
        raise SystemExit(result.returncode)


def print_summary(results):
    checks = json.loads((results / "acceptance.json").read_text(encoding="utf-8"))
    with (results / "performance.csv").open(encoding="utf-8", newline="") as file:
        main_rows = {row["model"]: row for row in csv.DictReader(file) if row["scenario"] == "main"}

    print("\n回测完成，全部校验通过。")
    print(
        f"{checks['panel']['execution_dates']} 次调仓  |  {checks['weekly_observations']} 周收益"
        f"  |  {checks['factor_periods']} 期月度因子检验"
    )
    print("\n主情景（退市持仓按零回收）")
    print("组合            期末净值    年化收益率    年化波动率    夏普比率    最大回撤")
    for model, name in (
        ("csi300", "沪深 300"),
        ("size_bp", "基准 B"),
        ("size_bp_ep", "模型 C"),
        ("size_bp_ep_roe", "模型 D"),
    ):
        row = main_rows[model]
        print(
            f"{name:<10}{float(row['terminal_nav']):12.3f}{float(row['annual_return']):14.2%}"
            f"{float(row['annual_volatility']):14.2%}{float(row['sharpe']):12.3f}"
            f"{float(row['max_drawdown']):12.2%}"
        )

    print(f"\n结果保存目录  {results}")
    print("  回测绩效（两种退市情景）  performance.csv")
    print("  每周净值与超额收益        weekly_comparison.csv")
    print("  因子 Rank IC 检验         factor_ic_summary.csv")
    print("  BP 与 ROE 交叉分组收益    bp_roe_summary.csv")
    print("  周收益差检验              statistics.json")
    print("  论文图表                  figures/")
    print("  回测校验报告              acceptance.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", help="先下载原始数据，需要 Tushare 接口权限")
    parser.add_argument("--font", help="图表使用的中文字体名称")
    parser.add_argument("--verbose", action="store_true", help="显示各复现脚本的详细输出")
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

    font_args = ("--font", args.font) if args.font else ()
    steps = (
        ("核对行情与上市记录", "check_free_panel.py"),
        ("构建月度因子面板", "build_factor_panel.py"),
        ("按因子得分选股", "rank_factor_portfolios.py"),
        ("回测两种退市情景下的组合表现", "run_backtest.py"),
        ("计算组合绩效并检验因子", "analyze_study.py"),
        ("核对单周收益归因", "check_week_attribution.py"),
        ("绘制论文图表", "render_figures.py", *font_args),
        ("校验数据与交易账本", "validate_study.py"),
    )
    for index, (label, script, *params) in enumerate(steps, 1):
        print(f"[{index}/{len(steps)}] {label}", flush=True)
        run(script, *params, verbose=args.verbose)
    print_summary(ROOT / "outputs" / "final")


if __name__ == "__main__":
    main()
