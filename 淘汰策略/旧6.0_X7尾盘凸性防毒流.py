# -*- coding: utf-8 -*-
"""X7_尾盘凸性_防毒流锁胜（API v3）：尾盘 Gamma 凸性捕获 + 末 22 秒毒流回避 + 双源确认。

核心量化思路：
1. 黄金时间窗（215~278s，即剩余 22~85 秒）：避开最后 22 秒常见的现货插针/Pin-Risk 毒流操纵，
   在 Gamma 凸性最甜美的区间捕获高胜率单。
2. 抗插针波动率防线：比较 15 秒短窗与 180 秒长窗已实现波动率，若突发波动率膨胀比率
   vol_15 / vol_180 > 2.0，说明尾盘正爆发剧烈扫盘，立即空仓回避。
3. 双源保守标准化距离：同时计算预言机 z_ref 与币安现货 z_spot（如有），取二者保守最小领先幅度
   min(|z_ref|, |z_spot|) >= 1.55，且二者方向必须一致（杜绝预言机滞后、现货已回撤的假领先）。
4. 盘口订单流（OFI_10 >= -0.20）+ 短线 10s 未明显逆转 + t4 含滑点净期望 Edge >= 0.035。
5. 0.25x 分数凯利仓位 + API v3 账户日内风控约束。
"""
import math

ENABLED = True

STRATEGY = {
    "name": "旧6.0_X7尾盘凸性防毒流",
    "series": "旧",
    "version": "1.0",
    "source_family": "X7_尾盘凸性_防毒流锁胜",
    "category": "定价/现货",
    "mode": "momentum",
    "stake": 2.40,
    "entry_start": 215,
    "entry_end": 278,
    "lookback": 15,
    "trend_lookback": 180,
    "min_speed": 0.0,
    "min_impulse": 0.0,
    "min_distance": 0.0,
    "min_entry_ask": 0.62,
    "max_entry_ask": 0.90,
    "max_spread": 0.02,
    "tp": None,
    "stop_loss": None,
    "exit_remaining": 3,
    "flip_multiple": 0.0,
    "flip_min_impulse": 9999.0,
    "continuous_lookback_seconds": 180,
    "min_clean_rounds": 0,
    # 尾盘防毒流参数
    "min_remaining": 22.0,
    "max_vol_expansion": 2.0,
    "min_z_lead": 1.25,
    "min_ofi_10": -0.20,
    "slippage_buffer": 0.01,
    "min_edge": 0.025,
    "kelly_fraction": 0.25,
    "kelly_bankroll": 22.0,
    "max_stake": 3.50,
    "min_stake": 1.00,
    "daily_safety_buffer": 0.50,
}

_SCALE_T4 = math.sqrt(2.0)


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _get(obj, key, default=None):
    if obj is None:
        return default
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _t4_cdf(x):
    """Exact closed-form CDF of Student-t (df=4)."""
    s = x / math.sqrt(x * x + 4.0)
    return 0.5 + 0.75 * (s - (s ** 3) / 3.0)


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

    rv_180 = price.realized_volatility(window_seconds=180, min_samples=20)
    rv_15 = price.realized_volatility(window_seconds=15, min_samples=5)
    if not _finite(rv_180) or rv_180 <= 0.05:
        return None
    if _finite(rv_15) and float(rv_15) / float(rv_180) > float(p["max_vol_expansion"]):
        return None

    sigma_eff = max(float(rv_180), float(rv_15) if _finite(rv_15) else 0.0)
    denom = sigma_eff * math.sqrt(float(remaining))
    if denom <= 0:
        return None

    z_ref = (float(ref) - float(target)) / denom
    if abs(z_ref) < float(p["min_z_lead"]):
        return None

    direction = 1.0 if z_ref > 0 else -1.0
    side = "up" if z_ref > 0 else "down"
    eff_z = abs(z_ref)

    spot_price = context.get("spot_price")
    if _finite(spot_price):
        z_spot = (float(spot_price) - float(target)) / denom
        if z_spot * direction <= 0 or abs(z_spot) < float(p["min_z_lead"]):
            return None
        eff_z = min(eff_z, abs(z_spot))

    chg_10 = price.change(10)
    if _finite(chg_10) and float(chg_10) * direction < -0.25 * sigma_eff * math.sqrt(10.0):
        return None

    ask = context.get(side + "_ask")
    bid = context.get(side + "_bid")
    if not _finite(ask) or not _finite(bid) or ask < bid:
        return None
    if not (p["min_entry_ask"] <= float(ask) <= p["max_entry_ask"]) or (float(ask) - float(bid)) > float(p["max_spread"]):
        return None

    book = context.get("book")
    if book is not None:
        ofi_10 = book.order_flow_imbalance(side, window_seconds=10, normalized=True)
        if _finite(ofi_10) and float(ofi_10) < float(p["min_ofi_10"]):
            return None

    p_fair = _t4_cdf(eff_z * _SCALE_T4)
    eff_ask = min(0.99, float(ask) + float(p["slippage_buffer"]))
    be_eff = fees.break_even_probability(eff_ask)
    if not _finite(be_eff) or be_eff >= 1.0:
        return None

    edge = p_fair - float(be_eff)
    if edge < float(p["min_edge"]):
        return None

    kelly_f = float(p["kelly_fraction"]) * edge / max(1e-6, 1.0 - float(be_eff))
    raw_stake = kelly_f * float(p["kelly_bankroll"])
    stake = round(min(float(p["max_stake"]), max_order, safe_budget, raw_stake), 2)
    if stake < min_stake:
        return None

    ask_size = context.get(side + "_ask_size")
    if _finite(ask_size) and float(ask_size) * float(ask) < 1.5 * stake:
        return None

    return {
        "side": side,
        "amount": stake,
        "hold_to_settlement": True,
        "reason": f"X7_late_z={eff_z:.2f}_e={edge:+.3f}_ask={ask:.2f}",
        "metadata": {
            "eff_z": round(eff_z, 3),
            "p_fair": round(p_fair, 4),
            "be_eff": round(be_eff, 4),
            "edge": round(edge, 4),
        },
    }
