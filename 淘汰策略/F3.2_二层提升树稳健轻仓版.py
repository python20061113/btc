# -*- coding: utf-8 -*-
"""F3.2_二层提升树稳健轻仓版
基于今日表现靠前的 F3.1_尾盘二层提升树动态版（_ml_20261214）增强：
1. 锁定 [0.48, 0.78] 热门校准带，叠加短长波比 <= 2.0 与 3 秒现货未反向防飞刀；
2. 24 小时运行但分时段限仓：美盘(21-04 BJT)封顶 1.00U，其余时段 1.00-2.00U 动态调仓；
3. 降低 depth_multiplier 至 1.2，减轻 F3.1 盘口 FOK 取消率。
"""
import math
from hashlib import sha256
from pathlib import Path

_dir = Path(__file__).resolve().parent / "_ml_20261214"
_runtime = _dir / "runtime.py"
_src = _runtime.read_bytes()
if sha256(_src).hexdigest() != "872d81e8d8275c9eccf167b6f8af3410ed72ef42859de7d4ee48764da899a8f9":
    raise ValueError("F 系列动态版推理代码校验失败")
_env = {"__name__": "_ml_dynamic_20261214", "__file__": str(_runtime)}
exec(compile(_src, str(_runtime), "exec"), _env)

ENABLED = True
STRATEGY, _base_decide, should_exit = _env["setup"](
    _dir,
    "F3.1",
    [
        "9b5a98265e75b3ef4332046ce558b6575794c38835f5159ca734add57f3a6d5b",
        "479a8782658cb9b8fa9b2a287bd64d1d155d8ced46a923362df6fcb145a60214",
        "dad2911c0033062085f23053b3c476ce454783bc2898edc2f86c82c1fd676783",
    ],
)
STRATEGY["name"] = "F3.2_二层提升树稳健轻仓版"
STRATEGY["version"] = "3.2"
STRATEGY["min_entry_ask"] = 0.48
STRATEGY["max_entry_ask"] = 0.78
STRATEGY["min_stake"] = 1.0
STRATEGY["max_stake"] = 2.0
STRATEGY["depth_multiplier"] = 1.2
STRATEGY["validation_status"] = "分时段限仓+热门带+防逆向改版"
STRATEGY["engine_revision"] = "F3.2/24h-Guard"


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
    if not _finite(el) or int(el) not in (180, 195, 210, 225, 240, 255):
        return None
    if not any(0.48 <= float(context.get(k + "_ask") or 0.0) <= 0.78 for k in ("up", "down")):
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
    if not _finite(ask) or not 0.48 <= float(ask) <= 0.78 or not _finite(depth):
        return None

    sp = context.get("spot")
    if sp is not None and sp.has_continuous(10):
        chg3 = sp.change(3)
        if _finite(chg3) and float(chg3) * direction < 0.0:
            return None

    hour = _bjt_hour(context)
    is_us = hour is not None and (hour >= 21 or hour < 4)
    cap_u = 1.0 if is_us else 2.0

    raw_amt = float(plan.get("amount", 1.0))
    scaled = min(cap_u, max(1.0, raw_amt))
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
    plan["reason"] = f"F3.2_{'US' if is_us else 'AE'}_ask={float(ask):.2f}"
    return plan
