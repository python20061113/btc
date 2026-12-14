# BTC 五分钟模拟器：策略 API v3（三盘统一规范，2026-12-06）

本文件描述当前软件 **历史回放盘（`btc_simulator_gui.py`）、实时纸面盘（`live_simulator.py`）、实时真金盘（`real_trader.py`）** 三盘完全统一的策略接口规范。

三盘共享同一套核心运行时与风控模块：
- [strategy_runtime.py](file:///C:/Users/Zhream-X/Desktop/btc_recorder_v2/strategy_runtime.py)：因果价格/现货/盘口视图、账户风控快照、状态管理；
- [execution_model.py](file:///C:/Users/Zhream-X/Desktop/btc_recorder_v2/execution_model.py)：统一决策相位（`STRATEGY_TICK_OFFSET_MS = 500`）、FOK 深度成交与手续费公式；
- [safety.py](file:///C:/Users/Zhream-X/Desktop/btc_recorder_v2/safety.py)：统一资金、延迟、单笔上限与单日止损护栏。

> **完全向后兼容**：所有旧版 API v2 策略无需修改即可直接运行；v3 新增了三盘一致的 **币安现货因果序列（`spot / spot_price / spot_basis`）** 与 **真实账户风控快照（`account`）**。

---

## 1. 可直接使用的数学库

```python
import math
import statistics
import numpy as np
import scipy
from scipy import stats, signal, optimize
```

策略只能使用软件通过 `context` 传入的因果数据，严禁读取未来数据或自行联网请求。

---

## 2. 策略文件结构

文件名以 `_` 开头不会被作为策略加载。每个策略文件必须提供：

```python
ENABLED = True
STRATEGY = {...}

def decide(context):
    ...
```

可选提供：

```python
def should_exit(context):
    ...

def position_size(context):
    ...
```

---

## 3. STRATEGY 必填配置

```python
STRATEGY = {
    "name": "策略显示名称",          # 唯一标识，改文件名不影响
    "mode": "momentum",             # 有 decide() 时填 momentum 即可
    "stake": 3.0,                   # 默认下单金额 (USDT)
    "entry_start": 60,              # 允许调用 decide() 的起始秒数 (0~299)
    "entry_end": 275,               # 允许调用 decide() 的结束秒数
    "lookback": 15,                 # 默认短周期冲量回看秒数
    "trend_lookback": 180,          # 趋势回看秒数
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.05,
    "max_entry_ask": 0.95,
    "max_spread": 0.03,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    # 推荐显式声明数据预热要求
    "continuous_lookback_seconds": 180,
    "history_lookback_seconds": 3600,
    "min_clean_rounds": 0,
}
```

---

## 4. `decide(context)` 与 `context` 完整字段（v3 三盘一致）

在 `entry_start <= elapsed <= entry_end` 期间，三盘均固定在每秒 `500ms` 相位最多调用一次。

### 4.1 返回值
```python
None
"up"
"down"
{
    "side": "up",                    # 只能是 "up" 或 "down"
    "amount": 3.0,                   # 可选，省略则用 STRATEGY["stake"]
    "order_type": "market",          # 可选："market"（默认 Taker FOK）或 "limit_post_only"（Maker 0%费率被动挂单）
    "limit_price": 0.62,             # 仅 limit_post_only 必填：严格低于 best_ask 的挂单价 (0.01~0.99)
    "ttl_seconds": 12.0,             # 仅 limit_post_only 可选：挂单最长存活秒数，超时自动撤单
    "cancel_remaining": 20.0,        # 仅 limit_post_only 可选：距离关盘 <= N 秒强制撤单（防尾盘操纵）
    "cancel_on_spot_shock_sigma": 1.4,  # 仅 limit_post_only 可选：挂单期间现货不利冲击 >= k*sigma*sqrt(age) 立即撤单
    "hold_to_settlement": True,      # True=持有到期结算，跳过普通卖出与时间退出
    "reason": "signal_reason",
    "metadata": {"score": 0.85},     # 会原样传递给 should_exit()
}
```

### 4.2 基础市场字段
- `api_version`：当前为 `3`。
- `capabilities`：包含 `"spot_price_series"`、`"account_risk_context"` 等全部能力名称。
- `params`：当前 `STRATEGY` 字典。
- `elapsed` / `remaining`：本局已过 / 剩余秒数。
- `reference`：当前 Chainlink BTC 参考价（结算依据）。
- `target`：本局目标价。
- `distance = reference - target`。
- `impulse` / `speed` / `trend` / `prior_trend` / `returns` / `volatility_per_s` / `twap_60`。
- `fee_rate_bps`：当前市场手续费率（bps），可能为 `None`。
- `up_ask / up_bid / down_ask / down_bid` 及对应 `_size`、`order_count`。
- `round`：`{"id", "start", "end", "target"}`。
- `data_quality`：`ready` 为 `False` 时平台自动拦截入场。

### 4.3 【v3 新增】币安现货因果数据（三盘完全一致）
历史盘取自数据库 `samples.spot_price`（严格截至当前 `ms`，绝不含未来值）；纸面盘与真金盘取自 `wss://data-stream.binance.vision/ws/btcusdt@trade` 实时流：
- `context["spot_price"]`：当前时刻币安 BTC/USDT 现货价（可能为 `None`）。
- `context["spot_basis"]`：`spot_price - reference`（现货领先/落后预言机的实时基差，可能为 `None`）。
- `context["spot"]`：与 `context["price"]` 同款的断安全 `PriceSeriesView` 对象，支持：
  - `.current` / `.at(seconds_ago)` / `.change(seconds)` / `.slope(window_seconds)`
  - `.mean(window)` / `.std(window)` / `.zscore(window)` / `.realized_volatility(window_seconds)`

### 4.4 【v3 新增】真实账户与日内风控快照（三盘完全一致）
策略**不再需要**自己用 `rounds.at_elapsed()` 猜历史盈亏（彻底消除滑点估算漂移与卡顿）：
```python
acct = context["account"]
acct["available_cash"]        # 当前可用现金 (USDT)
acct["daily_realized_pnl"]    # 北京时间当日真实已实现净盈亏 (USDT，含真实滑点与手续费)
acct["total_realized_pnl"]    # 本次会话累计已实现净盈亏 (USDT)
acct["daily_loss_limit"]      # safety.py 配置的单日亏损上限 (USDT，可能为 None)
acct["max_order_usdt"]        # safety.py 配置的单笔金额上限 (USDT，可能为 None)
acct["daily_remaining_risk"]  # 当日距离爆仓线剩余安全额度 = max(0, daily_loss_limit + daily_realized_pnl)
```

### 4.5 因果价格、盘口、历史局与手续费视图
- `context["price"]`：Chainlink 参考价 `PriceSeriesView`（断安全，断点后自动重新计时）。
- `context["book"]`：`BookSeriesView`（`.current` / `.snapshots(window)` / `.spread(side)` / `.imbalance(side)` / `.order_flow_imbalance(side, window)`）。
- `context["rounds"]`：`RoundHistoryView`（`.at_elapsed(elapsed, lookback_seconds)` 返回 `{"start", "target", "probe", "final", "distance", "lead", "winner", "stable"}`；`.stability(...)`）。
- `context["fees"]`：`FeeView`（`.buy_net_shares(budget, ask)`、`.break_even_probability(ask)`、`.maker_buy_net_shares(budget, limit_price)`、`.maker_break_even_probability(limit_price)`）。
- `context["state"]`：`round`（换局清空；引擎成交后自动维护 `_filled_entries` 与 `_filled_spent`）、`continuous`（断点清空）、`session`（全程保留）。

---

## 5. `should_exit(context)`

持仓且 `hold_to_settlement=False` 时每秒调用一次。除包含上述全部 v3 字段（含 `spot` 与 `account`）外，还额外提供：
- `net_profit` / `peak_net_profit` / `gross_cost` / `entry_elapsed`
- `position`：`side / shares / cost / age_seconds / drawdown_from_peak / hold_to_settlement / metadata`

返回 `None`、`{"action": "hold"}`、原因字符串或 `{"action": "sell", "reason": "..."}`。

---

## 6. 编写策略时的可选开关与注意事项

1. **自定义预热窗口**：策略只需在 `STRATEGY` 中配置自身实际依赖的 `continuous_lookback_seconds`（或 `trend_lookback`）与 `min_clean_rounds`（默认 `0`）；引擎会在满足该策略自身所需窗口后自动放行，**不需要**人为拉长无用的回看时间。
2. **单局反复进出（可选）**：默认每局最多开仓一次。如需单局平仓后再次进场，可在 `STRATEGY` 中显式声明 `"allow_reentry": True`（仅在 `safety.py` 的 `LIMITS["allow_reentry"] == True` 时生效，且仍受单局/单日风控上限约束）。
3. **三盘无缝通用**：只要只读取 `context` 提供的因果字段（`price` / `spot` / `book` / `rounds` / `account` / `data_quality`），同一份策略文件无需修改即可直接用于历史回测、实时模拟盘与真实交易盘。
