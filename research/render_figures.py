"""Render the figures used by the technical report."""

import argparse
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.colors import TwoSlopeNorm

from run_backtest import RESULTS


LABELS = {"csi300": "沪深 300", "size_bp": "基准 B（Size + BP）", "size_bp_ep": "模型 C（Size + BP + EP）",
          "size_bp_ep_roe": "模型 D（Size + BP + EP + ROE）"}
COLORS = ("#687384", "#9b4f21", "#188171", "#203e78")


def chart(xlabel, ylabel):
    fig, ax = plt.subplots(figsize=(7, 3.25), layout="constrained")
    ax.set(xlabel=xlabel, ylabel=ylabel)
    ax.spines[["right", "top"]].set_visible(False)
    ax.grid(axis="y", color="#dce3ea", linewidth=.65)
    ax.set_axisbelow(True)
    return fig, ax


def selection_chart(root, font):
    """Horizontal bars show the share of the 40 monthly selections in each category."""
    data = pd.read_csv(root / "selection_profile.csv", index_col="model")
    fields = ["loss_share", "p5f1_share", "p5f5_share"]
    labels = ["单季亏损", "低估值、弱盈利（P5F1）", "低估值、强盈利（P5F5）"]
    with plt.rc_context({"font.family": font, "font.size": 10}):
        fig, ax = plt.subplots(figsize=(7, 3.25), layout="constrained")
        y = np.arange(3)
        for offset, (model, label, color) in enumerate(zip(
                list(LABELS)[1:], ("基准 B", "模型 C", "模型 D"), COLORS[1:])):
            values = 100 * data.loc[model, fields].to_numpy()
            bars = ax.barh(y + (offset - 1) * .24, values, height=.205, color=color, label=label)
            ax.bar_label(bars, labels=[f"{v:.2f}%" if v else "0%" for v in values], padding=4, fontsize=9)
        ax.set_yticks(y, labels)
        ax.set_xticks(range(0, 51, 10), [f"{x}%" for x in range(0, 51, 10)])
        ax.set_xlim(0, 54)
        ax.invert_yaxis()
        ax.spines[:].set_visible(False)
        ax.tick_params(length=0, pad=5)
        ax.grid(axis="x", color="#dce3ea", linewidth=.6)
        ax.set_axisbelow(True)
        fig.legend(loc="outside upper center", ncol=3, frameon=False, fontsize=9)
        fig.savefig(root / "figures" / "selection_profile.png", dpi=240)
        plt.close(fig)


def render(root, font):
    plt.rcParams.update({"font.family": font, "font.size": 10, "axes.unicode_minus": False})
    output = root / "figures"
    output.mkdir(parents=True, exist_ok=True)

    selection_chart(root, font)

    weekly = pd.read_csv(root / "weekly_comparison.csv", parse_dates=["date"])
    fig, ax = chart("交易周", "组合净值，初始为 1")
    dates = pd.DatetimeIndex([pd.Timestamp("2018-02-01"), *weekly.date])
    for (key, label), color in zip(LABELS.items(), COLORS):
        ax.plot(dates, np.r_[1, weekly[f"{key}_nav"]], label=label, color=color, lw=1.45)
    ax.set_xticks(pd.date_range(dates[0].normalize().replace(month=1, day=1), dates[-1], freq="YS"))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    ax.axhline(1, lw=.75, color="#9ca4ad")
    fig.legend(loc="outside lower center", ncol=2, frameon=False, fontsize=9)
    fig.savefig(output / "weekly_nav.png", dpi=220)
    plt.close(fig)

    ic = pd.read_csv(root / "factor_ic.csv", parse_dates=["entry"])
    fig, ax = chart("持有期起点", "累计月度 Rank IC")
    for (key, label), color in zip((("bp", "BP"), ("roe", "ROE"), ("ep", "EP"),
                                   ("ep_residual", "残差 EP")), COLORS):
        ax.plot(ic.entry, ic[key].cumsum(), label=label, color=color, lw=1.5)
    ax.set_xticks(pd.date_range(ic.entry.iloc[0].replace(month=1, day=1), ic.entry.iloc[-1], freq="YS"))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    ax.axhline(0, lw=.75, color="#9ca4ad")
    fig.legend(loc="outside lower center", ncol=4, frameon=False, fontsize=9)
    fig.savefig(output / "factor_ic.png", dpi=220)
    plt.close(fig)

    matrix = pd.read_csv(root / "bp_roe_groups.csv")
    vals = 100 * matrix.groupby(["roe", "bp"]).adjusted_return.mean().unstack()
    fig, ax = plt.subplots(figsize=(5.8, 3.5), layout="constrained")
    limit = abs(vals.to_numpy()).max()
    heat = ax.imshow(vals.to_numpy(), origin="lower", cmap="RdBu",
                     norm=TwoSlopeNorm(vmin=-limit, vcenter=0, vmax=limit), aspect="auto")
    for row in range(5):
        for col in range(5):
            value = vals.iloc[row, col]
            ax.text(col, row, f"{value:.2f}%", ha="center", va="center",
                    color="white" if abs(value) > limit * .6 else "#162237")
    ax.set_xticks(range(5), [f"P{i}" for i in vals.columns])
    ax.set_yticks(range(5), [f"F{i}" for i in vals.index])
    ax.set_xlabel("BP 分组，P1 高估至 P5 低估")
    ax.set_ylabel("ROE 分组，F1 弱至 F5 强")
    fig.colorbar(heat, ax=ax, location="bottom", label="月均调整收益（%）", shrink=.75, aspect=35)
    fig.savefig(output / "bp_roe.png", dpi=220)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=RESULTS)
    parser.add_argument("--font", default="Noto Sans CJK SC")
    args = parser.parse_args()
    render(args.results, args.font)


if __name__ == "__main__":
    main()
