# 基于估值与盈利能力的 A 股多因子选股研究

参考华创金工[《估值因子研究——拙能胜巧》](https://mp.weixin.qq.com/s/1lOQkMexsDpUguiKS6SXxg)，检验加入 EP 和 ROE 后，选股组合相对基准 B 和沪深 300 的表现如何变化。

## 快速开始

### 1. 安装 uv

macOS / Linux

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Windows（PowerShell）

```powershell
winget install --id=astral-sh.uv -e
```

安装后重新打开终端，运行 `uv --version` 确认安装成功。更多方式见 [uv 官方安装说明](https://docs.astral.sh/uv/getting-started/installation/)。

### 2. 创建环境

```bash
git clone https://github.com/iKlare914/mlb-final.git
cd mlb-final
uv sync --locked
```

项目使用 Python 3.11 及以上版本。`uv sync --locked` 按 `uv.lock` 创建或更新 `.venv`，后续用 `uv run` 即可运行，无需手动激活环境。

### 3. 运行研究

**首次运行**需要联网，并准备有 `income_vip`、`balancesheet_vip` 等[接口权限](https://tushare.pro/document/2)的 Tushare Token。将项目根目录的 [`.env.example`](.env.example) 复制为 `.env`，填入自己的 Token。

```dotenv
TUSHARE_TOKEN=你的实际Token
```

下载时自动读取 `.env`。同名系统环境变量优先，两处均未配置时会提示输入。

```bash
uv run python main.py --download
```

**已有完整原始数据**时，直接重算并校验结果。

```bash
uv run python main.py
```

> **数据版本说明**
>
> 数据提供方可能补录或修订历史数据。即使代码和回测区间相同，在不同时间下载的数据也可能有所差异，导致选股名单、组合收益等结果与论文不完全一致。若需使用同一批数据复跑，请保留首次下载的原始数据，后续运行 `uv run python main.py`。

## 回测设置

2018–2024 年沪深京 A 股。每月末按因子得分的算术平均值选前 40 只，下一交易日开盘等权调仓，按周计算收益。

| 组合 | 因子 | 结果中的名称 |
| --- | --- | --- |
| 基准 B | Size + BP | `size_bp` |
| 模型 C | Size + BP + EP | `size_bp_ep` |
| 模型 D | Size + BP + EP + ROE | `size_bp_ep_roe` |

- 市值最小的 25% 得满分，其余按市值排名线性降至 0。BP、EP 和 ROE 均按升序排名除以股票数计分。
- 买卖各收取 0.15% 费用。退市时未能卖出的持仓按零回收（`main`），另按最后估值回收（`last_value`）作对照。

## 查看结果

运行时，终端会显示各步进度。校验通过后，终端会列出主情景下四个组合的结果、结果目录 `outputs/final/` 的完整路径和主要文件名。需要查看各脚本的详细输出时，运行 `uv run python main.py --verbose`。

| 文件 | 内容 |
| --- | --- |
| `performance.csv`、`weekly_comparison.csv` | 组合表现、每周净值与超额收益 |
| `factor_ic_summary.csv`、`bp_roe_summary.csv` | 因子 Rank IC 与交叉分组收益 |
| `statistics.json`、`figures/` | 周收益差检验与论文图表 |
| `acceptance.json` | 回测校验报告 |

使用论文样本时，应得到 83 次调仓、354 周收益和 82 期月度因子检验结果。

## 数据来源

仓库不含论文和原始数据。沪深 300 行情来自 BaoStock，个股行情采用 [Qlib 历史归档](https://github.com/chenditc/investment_data/releases/tag/2026-11-18)，财务数据和交易限制来自 Tushare。上市区间与行情缺口通过交易所、东方财富、DoltHub 和新浪财经等来源核对。
