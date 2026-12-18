# -*- coding: utf-8 -*-
"""Q1_期权隐含偏离套利（API v3.1 · 复活精修版）：盘口隐含 Z 偏离 × 币安去偏现货确认 × 平滑仓位。

由原版 Q1 完成 4 项核心复活改造：
1. 严控负偏度与尾盘操纵：上限由 0.92 收紧至 0.78，入场截止由 275s 收紧至 265s（min_remaining=35s）；
2. 增加币安去偏现货同向确认与多尺度保守波动率，区分“真实领跑先知”与“假挂墙/波动体制切换”；
3. 增加含滑点手续费盈亏平衡与 L1 盘口深度校验，min_stake 提升至真金盘合规的 1.00U 并校验 available_cash；
4. 取消固定 5.0U 满仓重锤，改为随偏离强度 |z_diff| 在 1.50U ~ 3.50U 之间平滑缩放。
"""
import math
import statistics

ENABLED = True

_NORM_INV = statistics.NormalDist().inv_cdf

STRATEGY = {
    "name": "旧3.0_Q1期权隐含偏离套利",
    "series": "旧",
    "version": "1.0",
    "source_family": "Q1_期权隐含偏离套利",
    "category": "定价/现货",
    "mode": "momentum",
    "stake": 2.20,
    "entry_start": 120,
    "entry_end": 265,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.55,
    "max_entry_ask": 0.78,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # Q1 复活精修参数
    "min_remaining": 35.0,
    "z_diff_threshold": 0.80,
    "z_diff_full_scale": 1.60,
    "vol_window": 180,
    "slippage_buffer": 0.01,
    "min_stake": 1.00,
    "base_stake": 1.50,
    "max_stake": 3.50,
    "daily_safety_buffer": 0.50,
}


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, k, d=None):
    return d if obj is None else (obj.get(k, d) if isinstance(obj, dict) else getattr(obj, k, d))


def decide(context):
    if not _get(context.get("data_quality"), "ready", True):
        return None

    p = context["params"]
    acct = context.get("account") or {}
    rem_risk = acct.get("daily_remaining_risk")
    max_order = float(acct.get("max_order_usdt") or 5.0)
    avail_cash = acct.get("available_cash")
    safe_budget = (float(rem_risk) - float(p["daily_safety_buffer"])) if _finite(rem_risk) else float(p["max_stake"])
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
    if (
        not all(_finite(x) for x in (ref, target, remaining))
        or float(remaining) < float(p["min_remaining"])
        or price is None
        or fees is None
    ):
        return None

    ua = context.get("up_ask")
    ub = context.get("up_bid")
    if not _finite(ua) or not _finite(ub) or ua < ub or (ua - ub) > float(p["max_spread"]) + 1e-9:
        return None
    mid_up = 0.5 * (float(ua) + float(ub))
    if not (0.05 < mid_up < 0.95):
        return None

    spot_view = context.get("spot")
    spot_price = context.get("spot_price")
    vols = [
        price.realized_volatility(window_seconds=int(p["vol_window"]), min_samples=20),
        price.realized_volatility(window_seconds=30, min_samples=8),
    ]
    if spot_view is not None:
        vols.append(spot_view.realized_volatility(window_seconds=int(p["vol_window"]), min_samples=20))
        vols.append(spot_view.realized_volatility(window_seconds=30, min_samples=8))
    valid_vols = [float(v) for v in vols if _finite(v) and float(v) > 0.05]
    if not valid_vols:
        return None
    sig = max(valid_vols)
    denom = sig * math.sqrt(float(remaining))
    if denom <= 0:
        return None

    z_chain = (float(ref) - float(target)) / denom
    z_opt = _NORM_INV(mid_up)
    z_diff = z_opt - z_chain
    if abs(z_diff) < float(p["z_diff_threshold"]):
        return None

    side = "up" if z_diff > 0 else "down"
    direction = 1.0 if side == "up" else -1.0

    # 币安去偏现货同向确认：确保盘口偏离来自真实买盘而非假挂墙
    if _finite(spot_price) and spot_view is not None:
        pts_b = spot_view.points(60)
        diffs = []
        for st, sp in pts_b[::2]:
            if _finite(sp):
                rv = price.value_at_ms(st, max_age_ms=3000)
                if _finite(rv):
                    diffs.append(float(sp) - float(rv))
        basis_med = statistics.median(diffs) if len(diffs) >= 5 else context.get("spot_basis")
        fair_spot = (float(spot_price) - float(basis_med)) if _finite(basis_med) else float(spot_price)
        z_spot = (fair_spot - float(target)) / denom
        if (z_spot - z_chain) * direction <= 0.05 and z_spot * direction < 0.35:
            return None
        sp5 = spot_view.change(5)
        if _finite(sp5) and float(sp5) * direction < -0.50 * sig * math.sqrt(5.0):
            return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or ask < bid:
        return None
    if not (float(p["min_entry_ask"]) <= float(ask) <= float(p["max_entry_ask"])) or (float(ask) - float(bid)) > float(p["max_spread"]) + 1e-9:
        return None

    # 手续费 + 滑点合理性校验
    be_eff = fees.break_even_probability(min(0.99, float(ask) + float(p["slippage_buffer"])))
    if not _finite(be_eff) or be_eff >= 1.0:
        return None
    mid_side = mid_up if side == "up" else (1.0 - mid_up)
    if mid_side < float(be_eff) - 0.025:
        return None

    # 随偏离度平滑缩放仓位（1.50U ~ 3.50U）
    span = max(0.20, float(p["z_diff_full_scale"]) - float(p["z_diff_threshold"]))
    strength = max(0.0, min(1.0, (abs(z_diff) - float(p["z_diff_threshold"])) / span))
    desired = float(p["base_stake"]) + (float(p["max_stake"]) - float(p["base_stake"])) * strength
    stake = round(min(desired, safe_budget, max_order), 2)
    if stake < min_stake:
        return None

    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and float(ask_size) * float(ask) < 1.5 * stake:
        return None

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": True,
        "reason": f"Q1_v31_zd={z_diff:+.2f}_ask={ask:.2f}_s={stake:.2f}",
        "metadata": {
            "z_diff": round(z_diff, 3),
            "z_opt": round(z_opt, 3),
            "z_chain": round(z_chain, 3),
            "be_eff": round(float(be_eff), 4),
        },
    }
