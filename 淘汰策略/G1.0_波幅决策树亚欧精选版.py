# -*- coding: utf-8 -*-
"""G1.0_波幅决策树亚欧精选版
在 G3.0 滚动训练波幅分布决策树（_g_trees_20261214）基础上叠加实盘护栏：
1. 仅跑北京时间 08:00-21:00 亚欧盘，入场窗收紧至 120-260s，买价锁定热门校准带 [0.48, 0.76]；
2. 过滤 15s/180s 短长波比 > 2.0 的突发扫盘，要求 3 秒现货动量未反向（防 2.4s 延迟接飞刀）且成交置信度 fill >= 0.50；
3. 将原版 1-5U 仓位压缩重映射至适合小资金的 1.0-2.0U 区间。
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
    "G1.0_波幅决策树亚欧精选版",
    "G3",
    "6bc7f0e5353fce44705e907754cd773fd532861176d3b605e082f8cb6d81b2b1",
)
STRATEGY["version"] = "1.0"
STRATEGY["entry_start"] = 120
STRATEGY["entry_end"] = 260
STRATEGY["min_entry_ask"] = 0.48
STRATEGY["max_entry_ask"] = 0.76
STRATEGY["min_stake"] = 1.0
STRATEGY["max_stake"] = 2.0
STRATEGY["depth_multiplier"] = 1.2
STRATEGY["validation_status"] = "亚欧盘+热门带+防逆向小资金改版"
STRATEGY["engine_revision"] = "G3-AE-Guard-1.0"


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
    hour = _bjt_hour(context)
    if hour is None or not (8 <= hour < 21):
        return None
    el = context.get("elapsed")
    if not _finite(el) or not 120.0 <= el <= 260.0:
        return None
    if not any(0.48 <= float(context.get(k + "_ask") or 0.0) <= 0.76 for k in ("up", "down")):
        return None
    vr = _vol_ratio(context.get("price"), 15, 180)
    if _finite(vr) and float(vr) > 2.0:
        return None

    plan = _base_decide(context)
    if not plan:
        return None

    side = plan["side"]
    direction = 1.0 if side == "up" else -1.0
    ask = context.get(side + "_ask")
    depth = context.get(side + "_ask_size")
    if not _finite(ask) or not 0.48 <= float(ask) <= 0.76 or not _finite(depth):
        return None

    meta = plan.get("metadata") or {}
    if _finite(meta.get("fill")) and float(meta["fill"]) < 0.50:
        return None

    sp = context.get("spot")
    if sp is not None and sp.has_continuous(10):
        chg3 = sp.change(3)
        if _finite(chg3) and float(chg3) * direction < 0.0:
            return None

    raw_amt = float(plan.get("amount", 1.0))
    scaled = 1.0 + max(0.0, min(1.0, (raw_amt - 1.0) / 4.0))
    acct = context.get("account") or {}
    limits = [scaled, 2.0]
    for k in ("available_cash", "max_order_usdt"):
        if _finite(acct.get(k)):
            limits.append(float(acct[k]))
    if _finite(acct.get("daily_remaining_risk")):
        limits.append(max(0.0, float(acct["daily_remaining_risk"]) - 0.5))
    amount = math.floor((min(limits) + 1e-9) * 100.0) / 100.0
    if amount < 1.0 or float(depth) * float(ask) < 1.2 * amount:
        return None

    plan["amount"] = amount
    plan["reason"] = f"G1.0_ae_ask={float(ask):.2f}_fill={float(meta.get('fill', 0)):.2f}"
    return plan
