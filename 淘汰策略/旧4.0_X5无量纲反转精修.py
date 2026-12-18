# -*- coding: utf-8 -*-
"""X5_无量纲反转_P3V6精修（API v3）：无量纲化 P3_V5 衰竭反杀 + 现货止跌确认 + 原生风控。

相比旧版 P3_V5 的核心升级：
1. 彻底消除美元绝对阈值：用双窗波动率 sigma_eff = max(rv_150, rv_30) 将距离与短线动量
   全部无量纲化（z ∈ [0.55, 1.55]、15s/5s 反转冲量与 20s 斜率均按 sigma 比例度量），
   无论是 BTC=47,000 还是 BTC=100,000 都能自适应。
2. 币安现货止跌/止涨共振（spot.change(5) * dir >= 0）：避免在现货仍在加速推进时逆势接飞刀。
3. 剔除低效宽点差：限定高赔率低价区 ask ∈ [0.24, 0.42]、max_spread <= 0.02、盘口一档深度 >= 1.5x。
4. 废弃旧版手工猜结算盈亏代码：直接接入 API v3 context["account"] 的真实日内盈亏与剩余风控额度，
   保留两段式“生存 -> 重炮”仓位切换（日内净赚 >= 3.0U 切 4.20U 重炮，平时 2.00U 生存仓）。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "旧4.0_X5无量纲反转精修",
    "series": "旧",
    "version": "1.0",
    "source_family": "X5_无量纲反转_P3V6精修",
    "category": "反转/回归",
    "mode": "momentum",
    "stake": 2.00,
    "entry_start": 130,
    "entry_end": 225,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.24,
    "max_entry_ask": 0.42,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 150,
    "min_clean_rounds": 0,
    # 无量纲反杀参数
    "vol_long_window": 150,
    "vol_short_window": 30,
    "min_z_dist": 0.55,
    "max_z_dist": 1.55,
    "min_rev_15_sigma": 0.90,
    "min_rev_5_sigma": 0.35,
    "min_slope_20_sigma": 0.12,
    "depth_multiplier": 1.5,
    # API v3 两段式仓位与风控
    "base_stake": 2.00,
    "cannon_stake": 4.20,
    "cannon_trigger_pnl": 3.00,
    "min_stake": 1.00,
    "daily_safety_buffer": 0.50,
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    acct = context.get("account") or {}
    daily_pnl = float(acct.get("daily_realized_pnl") or 0.0)
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    avail_cash = acct.get("available_cash")
    safe_budget = (float(rem_risk) - float(p["daily_safety_buffer"])) if _finite(rem_risk) else float(p["cannon_stake"])
    if _finite(avail_cash):
        safe_budget = min(safe_budget, float(avail_cash))
    min_stake = float(p["min_stake"])
    if safe_budget + 1e-9 < min_stake:
        return None

    ref = context.get("reference")
    target = context.get("target")
    remaining = context.get("remaining")
    price = context.get("price")
    fees = context.get("fees")
    if not all(_finite(x) for x in (ref, target, remaining)) or remaining <= 5.0 or price is None or fees is None:
        return None

    rv_long = price.realized_volatility(window_seconds=int(p["vol_long_window"]), min_samples=20)
    rv_short = price.realized_volatility(window_seconds=int(p["vol_short_window"]), min_samples=8)
    valid_vols = [float(v) for v in (rv_long, rv_short) if _finite(v) and v > 0.05]
    if not valid_vols:
        return None
    sigma_eff = max(valid_vols)

    denom = sigma_eff * math.sqrt(float(remaining))
    if denom <= 0:
        return None
    z = (float(ref) - float(target)) / denom
    if not (float(p["min_z_dist"]) <= abs(z) <= float(p["max_z_dist"])):
        return None

    # 偏离上方且短期显著转头向下 -> 买跌；反之买涨
    side = "down" if z > 0 else "up"
    direction = -1.0 if z > 0 else 1.0

    chg_15 = price.change(15)
    chg_5 = price.change(5)
    slope_20 = price.slope(20)
    if not all(_finite(x) for x in (chg_15, chg_5, slope_20)):
        return None

    if float(chg_15) * direction < float(p["min_rev_15_sigma"]) * sigma_eff * math.sqrt(15.0):
        return None
    if float(chg_5) * direction < float(p["min_rev_5_sigma"]) * sigma_eff * math.sqrt(5.0):
        return None
    if float(slope_20) * direction < float(p["min_slope_20_sigma"]) * sigma_eff:
        return None

    # 若具备币安现货流，要求现货近 5 秒也不再继续逆势冲刺
    spot_view = context.get("spot")
    if spot_view is not None:
        spot_chg5 = spot_view.change(5)
        if _finite(spot_chg5) and float(spot_chg5) * direction < 0.0:
            return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or ask < bid:
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or (float(ask) - float(bid)) > float(p["max_spread"]):
        return None

    be_prob = fees.break_even_probability(float(ask))
    if not _finite(be_prob) or be_prob >= 1.0:
        return None

    desired = float(p["cannon_stake"]) if daily_pnl >= float(p["cannon_trigger_pnl"]) else float(p["base_stake"])
    stake = round(min(desired, max_order, safe_budget, 5.0), 2)
    if stake < min_stake:
        return None

    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and float(ask_size) * float(ask) < float(p["depth_multiplier"]) * stake:
        return None

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": True,
        "reason": f"X5_rev_z={z:+.2f}_ask={ask:.2f}_s={stake:.2f}",
        "metadata": {
            "z_dist": round(z, 3),
            "sigma_eff": round(sigma_eff, 3),
            "chg_15": round(float(chg_15), 2),
            "chg_5": round(float(chg_5), 2),
            "daily_pnl": round(daily_pnl, 3),
        },
    }
