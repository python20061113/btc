# -*- coding: utf-8 -*-
"""G2.0_波幅决策树稳健全天版
在 G3.0 滚动波幅决策树基础上做 24 小时体制自适应风控版：
1. 入场窗 110-262s、买价锁定 [0.48, 0.78]、成交概率 fill >= 0.52、短长波比 <= 1.9、现货 3s 未明显急跌(>= -1.0)；
2. 美盘时段（21:00-04:00 BJT）自动提门槛至 edge >= 0.085 且单笔封顶 1.20U；非美盘封顶 2.00U；
3. 解决原版 1-5U 在 10-20U 小本金账户里单笔过大、容易击穿 5U 日损线的问题。
"""
import math
from hashlib import sha256
from pathlib import Path

_root = Path(__file__).resolve().parent / "_g_trees_20261214"
_src = (_root / "runtime.py").read_bytes()
if sha256(_src).hexdigest() != "9fba8424e8a784e2dbcbf376823a274c8a64217dc7d3153abc3ca5f109bf37ec":
    raise ValueError("G 模型运行文件校验失败")
_env = {"__name__": "_g_trees_20261214", "__file__": str(_root / "runtime.py")}
exec(compile(_src, _env["__file__"], "exec"), _env)

ENABLED = True
STRATEGY, _base_decide, should_exit = _env["setup"](
    _root,
    "G2.0_波幅决策树稳健全天版",
    "G3",
    "6bc7f0e5353fce44705e907754cd773fd532861176d3b605e082f8cb6d81b2b1",
)
STRATEGY["version"] = "2.0"
STRATEGY["entry_start"] = 110
STRATEGY["entry_end"] = 262
STRATEGY["min_entry_ask"] = 0.48
STRATEGY["max_entry_ask"] = 0.78
STRATEGY["min_stake"] = 1.0
STRATEGY["max_stake"] = 2.0
STRATEGY["depth_multiplier"] = 1.2
STRATEGY["validation_status"] = "24h体制自适应+小资金限仓改版"
STRATEGY["engine_revision"] = "G3-24h-Guard-2.0"


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _bjt_hour(context):
    st = (context.get("round") or {}).get("start")
    return int((float(st) + 28800.0) // 3600) % 24 if _finite(st) else None


def _vol_ratio(pv, short_w=15, long_w=180):
    if pv is None:
        return None
    if hasattr(pv, "volatility_ratio"):
        return pv.volatility_ratio(short_window=short_w, long_window=long_w, short_min_samples=5, long_min_samples=20)
    rs = pv.realized_volatility(window_seconds=short_w, min_samples=5)
    rl = pv.realized_volatility(window_seconds=long_w, min_samples=20)
    return (float(rs) / float(rl)) if _finite(rs) and _finite(rl) and rl > 0 else None


def decide(context):
    el = context.get("elapsed")
    if not _finite(el) or not 110.0 <= el <= 262.0:
        return None
    if not any(0.48 <= float(context.get(k + "_ask") or 0.0) <= 0.78 for k in ("up", "down")):
        return None
    vr = _vol_ratio(context.get("price"), 15, 180)
    if _finite(vr) and float(vr) > 1.9:
        return None

    plan = _base_decide(context)
    if not plan:
        return None

    side = plan["side"]
    direction = 1.0 if side == "up" else -1.0
    ask = context.get(side + "_ask")
    depth = context.get(side + "_ask_size")
    if not _finite(ask) or not 0.48 <= float(ask) <= 0.78 or not _finite(depth):
        return None

    meta = plan.get("metadata") or {}
    if _finite(meta.get("fill")) and float(meta["fill"]) < 0.52:
        return None

    hour = _bjt_hour(context)
    is_us = hour is not None and (hour >= 21 or hour < 4)
    if is_us and _finite(meta.get("edge")) and float(meta["edge"]) < 0.085:
        return None

    sp = context.get("spot")
    if sp is not None and sp.has_continuous(10):
        chg3 = sp.change(3)
        if _finite(chg3) and float(chg3) * direction < -1.0:
            return None

    raw_amt = float(plan.get("amount", 1.0))
    scaled = 1.0 + max(0.0, min(1.0, (raw_amt - 1.0) / 4.0))
    cap_u = 1.2 if is_us else 2.0
    acct = context.get("account") or {}
    limits = [scaled, cap_u]
    for k in ("available_cash", "max_order_usdt"):
        if _finite(acct.get(k)):
            limits.append(float(acct[k]))
    if _finite(acct.get("daily_remaining_risk")):
        limits.append(max(0.0, float(acct["daily_remaining_risk"]) - 0.5))
    amount = math.floor((min(limits) + 1e-9) * 100.0) / 100.0
    if amount < 1.0 or float(depth) * float(ask) < 1.2 * amount:
        return None

    plan["amount"] = amount
    plan["reason"] = f"G2.0_{'US' if is_us else 'AE'}_ask={float(ask):.2f}"
    return plan
